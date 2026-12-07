import json
from typing import Any
from unittest.mock import MagicMock

import pytest
import requests

from onyx.configs.constants import DocumentSource
from onyx.connectors.exceptions import (
    ConnectorValidationError,
    CredentialExpiredError,
)
from onyx.connectors.models import Document, SlimDocument
from onyx.connectors.redmine.connector import RedmineConnector

BASE = "https://redmine.example.com"


def _response(payload: Any = None, status: int = 200) -> requests.Response:
    response = requests.Response()
    response.status_code = status
    response._content = json.dumps(payload if payload is not None else {}).encode()
    response.url = BASE
    return response


ISSUE = {
    "id": 7,
    "subject": "Login fails",
    "description": "Cannot log in",
    "project": {"name": "Web"},
    "tracker": {"name": "Bug"},
    "status": {"name": "New"},
    "priority": {"name": "High"},
    "author": {"name": "Ana"},
    "assigned_to": {"name": "Budi"},
    "created_on": "2026-01-01T10:00:00Z",
    "updated_on": "2026-01-02T10:00:00Z",
}


def _connector(
    routes: dict[str, Any], **kwargs: Any
) -> tuple[RedmineConnector, list[tuple[str, dict[str, Any]]]]:
    connector = RedmineConnector(**kwargs)
    connector.load_credentials({"redmine_url": f"{BASE}/", "redmine_api_key": "k"})
    session = MagicMock()
    calls: list[tuple[str, dict[str, Any]]] = []

    def get(url: str, params: dict[str, Any] | None = None, **_: Any) -> Any:
        path = url.removeprefix(BASE)
        calls.append((path, params or {}))
        handler = routes.get(path)
        if handler is None:
            return _response(status=404)
        return handler(params or {}) if callable(handler) else _response(handler)

    session.get.side_effect = get
    connector._session = session
    return connector, calls


def _docs(connector: RedmineConnector) -> list[Document]:
    return [
        doc
        for batch in connector.load_from_state()
        for doc in batch
        if isinstance(doc, Document)
    ]


def test_issue_document_includes_comments() -> None:
    connector, calls = _connector(
        {
            "/issues.json": {"issues": [ISSUE], "total_count": 1},
            "/issues/7.json": {
                "issue": {
                    "journals": [
                        {"notes": "Fixed in main", "user": {"name": "Budi"}},
                        {"notes": "", "user": {"name": "Budi"}},
                    ]
                }
            },
        }
    )
    [doc] = _docs(connector)
    assert doc.id == f"{BASE}/issues/7"
    assert doc.source == DocumentSource.REDMINE
    assert doc.semantic_identifier == "#7 Login fails"
    text = doc.sections[0].text or ""
    assert "Cannot log in" in text and "Budi: Fixed in main" in text
    assert doc.metadata["tracker"] == "Bug"


def test_comments_off_skips_issue_detail_calls() -> None:
    connector, calls = _connector(
        {"/issues.json": {"issues": [ISSUE], "total_count": 1}},
        include_comments=False,
    )
    assert len(_docs(connector)) == 1
    assert all(path == "/issues.json" for path, _ in calls)


def test_pagination_follows_total_count() -> None:
    pages = {0: [dict(ISSUE, id=1), dict(ISSUE, id=2)], 2: [dict(ISSUE, id=3)]}
    connector, calls = _connector(
        {
            "/issues.json": lambda p: _response(
                {"issues": pages.get(p["offset"], []), "total_count": 3}
            )
        },
        include_comments=False,
    )
    # The next offset is the count of items read so far.
    assert [d.id for d in _docs(connector)] == [f"{BASE}/issues/{i}" for i in (1, 2, 3)]


def test_poll_sends_update_window() -> None:
    connector, calls = _connector(
        {"/issues.json": {"issues": [], "total_count": 0}}, project="web"
    )
    list(connector.poll_source(1_767_261_600, 1_767_348_000))
    _, params = calls[0]
    assert params["updated_on"].startswith("><2026-")
    assert params["project_id"] == "web"
    assert params["status_id"] == "*"


def test_wiki_pages_are_indexed() -> None:
    connector, calls = _connector(
        {
            "/projects/web/wiki/index.json": {
                "wiki_pages": [{"title": "Home", "updated_on": "2026-01-02T10:00:00Z"}]
            },
            "/projects/web/wiki/Home.json": {
                "wiki_page": {"text": "Welcome", "author": {"name": "Ana"}}
            },
        },
        project="web",
        include_issues=False,
        include_wiki=True,
    )
    [doc] = _docs(connector)
    assert doc.id == f"{BASE}/projects/web/wiki/Home"
    assert doc.metadata["type"] == "WikiPage"


def test_slim_ids_do_not_fetch_issue_detail() -> None:
    connector, calls = _connector(
        {"/issues.json": {"issues": [ISSUE], "total_count": 1}}
    )
    slim = [s for batch in connector.retrieve_all_slim_docs() for s in batch]
    assert slim == [SlimDocument(id=f"{BASE}/issues/7")]
    assert all(path == "/issues.json" for path, _ in calls)


@pytest.mark.parametrize(
    ("status", "error"),
    [(401, CredentialExpiredError), (404, ConnectorValidationError)],
)
def test_validation_maps_http_errors(status: int, error: type[Exception]) -> None:
    connector, calls = _connector(
        {"/projects/web.json": lambda _: _response(status=status)}
    )
    connector.project = "web"
    with pytest.raises(error):
        connector.validate_connector_settings()
