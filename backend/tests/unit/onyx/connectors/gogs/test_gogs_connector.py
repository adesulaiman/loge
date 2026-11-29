import json
from typing import Any
from unittest.mock import MagicMock

import pytest
import requests

from onyx.configs.constants import DocumentSource
from onyx.connectors.exceptions import CredentialExpiredError
from onyx.connectors.gogs.connector import GogsConnector
from onyx.connectors.models import Document

BASE = "https://git.example.com"
API = f"{BASE}/api/v1/repos/acme/app"


def _response(
    payload: Any = None, status: int = 200, content: bytes = b""
) -> requests.Response:
    response = requests.Response()
    response.status_code = status
    response._content = content if payload is None else json.dumps(payload).encode()
    response.url = BASE
    return response


def _connector(routes: dict[str, requests.Response], **kwargs: Any) -> GogsConnector:
    connector = GogsConnector(repo_owner="acme", repo_name="app", **kwargs)
    connector.load_credentials({"gogs_url": f"{BASE}/", "gogs_access_token": "t"})
    session = MagicMock()

    def get(url: str, params: dict[str, Any] | None = None, **_: Any) -> Any:
        key = (
            url
            if not params or "page" not in params
            else f"{url}?page={params['page']}&state={params['state']}"
        )
        if key not in routes:
            return _response([], 200) if "issues" in url else _response(None, 404)
        return routes[key]

    session.get.side_effect = get
    connector._session = session
    return connector


def _docs(connector: GogsConnector) -> list[Document]:
    return [
        d
        for batch in connector.load_from_state()
        for d in batch
        if isinstance(d, Document)
    ]


def test_indexes_text_files_and_skips_binaries() -> None:
    routes = {
        API: _response({"default_branch": "main"}),
        f"{API}/git/trees/main": _response(
            {
                "tree": [
                    {"path": "README.md", "type": "blob", "size": 5},
                    {"path": "src/app.py", "type": "blob", "size": 9},
                    {"path": "logo.png", "type": "blob", "size": 100},
                    {"path": "src", "type": "tree"},
                ]
            }
        ),
        f"{API}/raw/main/README.md": _response(None, content=b"hello"),
        f"{API}/raw/main/src/app.py": _response(None, content=b"print(1)"),
    }
    docs = _docs(_connector(routes))
    assert sorted(d.semantic_identifier for d in docs) == ["README.md", "src/app.py"]
    assert all(d.source == DocumentSource.GOGS for d in docs)
    assert docs[0].id == f"{BASE}/acme/app/src/main/README.md"


def test_falls_back_to_contents_api_without_trees() -> None:
    routes = {
        API: _response({"default_branch": "main"}),
        f"{API}/contents/": _response([{"type": "file", "path": "a.md", "size": 1}]),
        f"{API}/raw/main/a.md": _response(None, content=b"x"),
    }
    docs = _docs(_connector(routes))
    assert [d.semantic_identifier for d in docs] == ["a.md"]


def test_issues_are_indexed_per_state() -> None:
    issue = {
        "id": 1,
        "number": 7,
        "title": "Bug",
        "body": "It breaks",
        "state": "open",
        "user": {"username": "ana"},
        "created_at": "2024-01-01T00:00:00Z",
        "updated_at": "2024-01-02T00:00:00Z",
    }
    routes = {f"{API}/issues?page=1&state=open": _response([issue])}
    docs = _docs(_connector(routes, include_code_files=False, include_issues=True))
    assert len(docs) == 1
    assert docs[0].id == f"{BASE}/acme/app/issues/7"
    assert docs[0].sections[0].text == "It breaks"


def test_validate_maps_401_to_credential_error() -> None:
    connector = _connector({API: _response(None, 401)})
    with pytest.raises(CredentialExpiredError):
        connector.validate_connector_settings()
