import json
from typing import Any
from unittest.mock import MagicMock

import pytest
import requests

from onyx.configs.constants import DocumentSource
from onyx.connectors.exceptions import (
    CredentialExpiredError,
    UnexpectedValidationError,
)
from onyx.connectors.gogs.connector import REQUEST_ATTEMPTS, GogsConnector
from onyx.connectors.models import ConnectorFailure, Document, SlimDocument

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


@pytest.fixture(autouse=True)
def _no_retry_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("time.sleep", lambda _: None)


def _entry(path: str, kind: str) -> dict[str, Any]:
    return {"path": path, "type": kind, "size": 1}


def _nested_routes() -> dict[str, requests.Response]:
    return {
        API: _response({"default_branch": "main"}),
        f"{API}/contents/": _response(
            [_entry("README.md", "file"), _entry("web", "dir")]
        ),
        f"{API}/contents/web": _response([_entry("web/app.py", "file")]),
        f"{API}/raw/main/README.md": _response(None, content=b"a"),
        f"{API}/raw/main/web/app.py": _response(None, content=b"b"),
    }


def _names(connector: GogsConnector) -> list[str]:
    return sorted(d.semantic_identifier for d in _docs(connector))


def _run_checkpoint(connector: GogsConnector) -> list[Document | ConnectorFailure]:
    output = connector.load_from_checkpoint(0, 1, connector.build_dummy_checkpoint())
    return [i for i in output if isinstance(i, (Document, ConnectorFailure))]


def _slim_ids(connector: GogsConnector) -> list[str]:
    return sorted(
        item.id
        for batch in connector.retrieve_all_slim_docs()
        for item in batch
        if isinstance(item, SlimDocument)
    )


@pytest.mark.parametrize(
    "tree",
    [
        {"tree": [_entry("README.md", "blob"), _entry("web", "tree")]},
        {"tree": [_entry("web/x.py", "blob")], "truncated": True},
    ],
)
def test_incomplete_tree_falls_back_to_contents(tree: dict[str, Any]) -> None:
    routes = _nested_routes() | {f"{API}/git/trees/main": _response(tree)}
    assert _names(_connector(routes)) == ["README.md", "web/app.py"]


def test_recursive_tree_is_used_directly() -> None:
    routes = _nested_routes() | {
        f"{API}/git/trees/main": _response(
            {"tree": [_entry("web", "tree"), _entry("web/app.py", "blob")]}
        )
    }
    connector = _connector(routes)
    assert _names(connector) == ["web/app.py"]
    session = connector._session
    assert isinstance(session, MagicMock)
    assert not any("/contents/" in c.args[0] for c in session.get.call_args_list)


def test_root_only_repository() -> None:
    routes = _nested_routes() | {
        f"{API}/git/trees/main": _response({"tree": [_entry("README.md", "blob")]})
    }
    assert _names(_connector(routes)) == ["README.md"]


def test_missing_trees_endpoint_walks_all_directories() -> None:
    assert _names(_connector(_nested_routes())) == ["README.md", "web/app.py"]


@pytest.mark.parametrize("status", [429, 500])
def test_transient_error_is_retried(status: int) -> None:
    connector = _connector(_nested_routes())
    session = connector._session
    assert isinstance(session, MagicMock)
    route = session.get.side_effect
    failures = [_response(None, status)]

    def flaky(url: str, **kwargs: Any) -> Any:
        if url.endswith("/contents/web") and failures:
            return failures.pop()
        return route(url, **kwargs)

    session.get.side_effect = flaky
    assert _names(connector) == ["README.md", "web/app.py"]
    assert not failures


def test_failed_directory_is_reported_and_blocks_pruning() -> None:
    routes = _nested_routes() | {f"{API}/contents/web": _response(None, 500)}
    connector = _connector(routes)
    items = _run_checkpoint(connector)
    failures = [i for i in items if isinstance(i, ConnectorFailure)]
    assert [f.failed_entity.entity_id for f in failures if f.failed_entity] == [
        f"{BASE}/acme/app/src/main/web"
    ]
    assert len([i for i in items if isinstance(i, Document)]) == 1
    session = connector._session
    assert isinstance(session, MagicMock)
    web_calls = [
        c for c in session.get.call_args_list if c.args[0].endswith("/contents/web")
    ]
    assert len(web_calls) == REQUEST_ATTEMPTS
    with pytest.raises(UnexpectedValidationError):
        _slim_ids(connector)


def test_failed_file_is_reported_and_kept_by_pruning() -> None:
    routes = _nested_routes() | {f"{API}/raw/main/web/app.py": _response(None, 500)}
    connector = _connector(routes)
    failed = [
        i.failed_document.document_id
        for i in _run_checkpoint(connector)
        if isinstance(i, ConnectorFailure) and i.failed_document
    ]
    assert failed == [f"{BASE}/acme/app/src/main/web/app.py"]
    assert failed[0] in _slim_ids(connector)


def test_all_branches_mode_lists_every_branch() -> None:
    routes = _nested_routes() | {
        f"{API}/branches": _response([{"name": "main"}, {"name": "dev"}]),
        f"{API}/raw/dev/README.md": _response(None, content=b"a"),
        f"{API}/raw/dev/web/app.py": _response(None, content=b"b"),
    }
    connector = _connector(routes, branch_mode="all")
    ids = sorted(d.id for d in _docs(connector))
    assert len(ids) == 4
    assert _slim_ids(connector) == ids


_TREE = {
    "tree": [
        {"path": "README.md", "type": "blob", "size": 5},
        {"path": "scripts/public/a.sh", "type": "blob", "size": 5},
        {"path": "scripts/secure/b.sh", "type": "blob", "size": 5},
        {"path": "scripts/secure-notes.md", "type": "blob", "size": 5},
    ]
}


def _path_routes() -> dict[str, requests.Response]:
    routes = {
        API: _response({"default_branch": "main"}),
        f"{API}/git/trees/main": _response(_TREE),
    }
    for entry in _TREE["tree"]:
        routes[f"{API}/raw/main/{entry['path']}"] = _response(None, content=b"x")
    return routes


def test_exclude_paths_skips_folder_not_name_prefix() -> None:
    docs = _docs(_connector(_path_routes(), exclude_paths="scripts/secure/"))
    assert sorted(d.semantic_identifier for d in docs) == [
        "README.md",
        "scripts/public/a.sh",
        "scripts/secure-notes.md",
    ]


def test_include_paths_limits_to_listed_folders() -> None:
    docs = _docs(_connector(_path_routes(), include_paths="scripts/secure, README.md"))
    assert sorted(d.semantic_identifier for d in docs) == [
        "README.md",
        "scripts/secure/b.sh",
    ]


def test_exclude_wins_over_include() -> None:
    docs = _docs(
        _connector(
            _path_routes(), include_paths="scripts", exclude_paths="scripts/secure"
        )
    )
    assert sorted(d.semantic_identifier for d in docs) == [
        "scripts/public/a.sh",
        "scripts/secure-notes.md",
    ]


def test_contents_walk_skips_excluded_directories() -> None:
    routes = {
        API: _response({"default_branch": "main"}),
        f"{API}/contents/": _response(
            [
                {"type": "dir", "path": "secure"},
                {"type": "dir", "path": "open"},
            ]
        ),
        f"{API}/contents/open": _response(
            [{"type": "file", "path": "open/a.md", "size": 1}]
        ),
        f"{API}/raw/main/open/a.md": _response(None, content=b"x"),
    }
    docs = _docs(_connector(routes, exclude_paths="secure"))
    assert [d.semantic_identifier for d in docs] == ["open/a.md"]
