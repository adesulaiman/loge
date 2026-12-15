from collections.abc import Iterable, Sequence
from datetime import datetime, timedelta, timezone
from typing import Any
from unittest.mock import MagicMock

import pytest
import requests

from onyx.configs.constants import DocumentSource
from onyx.connectors.exceptions import CredentialExpiredError
from onyx.connectors.models import Document, HierarchyNode, SlimDocument, TextSection
from onyx.connectors.svn.client import (
    SvnClient,
    SvnNotFoundError,
    SvnRevision,
    WebDavSvnClient,
    _Entry,
)
from onyx.connectors.svn.connector import SvnConnector

URL = "https://svn.example.com/svn/repo/trunk"
NOW = datetime(2026, 1, 10, tzinfo=timezone.utc)

TREE: dict[str, list[_Entry]] = {
    "": [
        _Entry(name="docs", is_dir=True),
        _Entry(name="scripts", is_dir=True),
        _Entry(name="README.md", is_dir=False, size=5),
    ],
    "docs": [_Entry(name="guide.md", is_dir=False, size=5)],
    "scripts": [
        _Entry(name="secure", is_dir=True),
        _Entry(name="run.sh", is_dir=False, size=5),
    ],
    "scripts/secure": [_Entry(name="wipe.sh", is_dir=False, size=5)],
}


class FakeClient(SvnClient):
    def __init__(self) -> None:
        self.root_path = "/trunk"
        self.listed: list[str] = []
        self.revisions = [
            SvnRevision(
                number=3,
                author="bob",
                date=NOW,
                message="Change wipe\n\nlong text",
                changes=[("M", "/trunk/scripts/secure/wipe.sh")],
            ),
            SvnRevision(
                number=2,
                author="alice",
                date=NOW - timedelta(days=2),
                message="Add guide",
                changes=[("A", "/trunk/docs/guide.md"), ("A", "/branches/x/a")],
            ),
            SvnRevision(
                number=1,
                author="alice",
                date=NOW - timedelta(days=5),
                message="Remove script",
                changes=[("D", "/trunk/scripts/old.sh")],
            ),
        ]

    def connect(self) -> int:
        return 3

    def _list_directory(self, revision: int, directory: str) -> list[_Entry]:
        del revision
        self.listed.append(directory)
        return TREE[directory]

    def read_file(self, path: str, revision: int) -> bytes:
        del revision
        if path == "scripts/old.sh":
            raise SvnNotFoundError(path)
        return f"text of {path}".encode()

    def log(self, start: int, end: int, limit: int) -> list[SvnRevision]:
        items = [r for r in self.revisions if end <= r.number <= start]
        return items[:limit]


def _connector(**kwargs: Any) -> tuple[SvnConnector, FakeClient]:
    connector = SvnConnector(repo_url=URL, **kwargs)
    connector.load_credentials({"svn_username": "a", "svn_password": "b"})
    client = FakeClient()
    connector._client = client
    return connector, client


def _by_id(
    batches: Iterable[Sequence[Document | HierarchyNode]],
) -> dict[str, Document]:
    return {d.id: d for batch in batches for d in batch if isinstance(d, Document)}


def _docs(connector: SvnConnector) -> dict[str, Document]:
    return _by_id(connector.load_from_state())


def _slim_ids(connector: SvnConnector) -> list[str]:
    return sorted(
        s.id
        for batch in connector.retrieve_all_slim_docs()
        for s in batch
        if isinstance(s, SlimDocument)
    )


def test_latest_mode_indexes_files_only() -> None:
    connector, _ = _connector()
    docs = _docs(connector)
    assert sorted(d.semantic_identifier for d in docs.values()) == [
        "README.md",
        "docs/guide.md",
        "scripts/run.sh",
        "scripts/secure/wipe.sh",
    ]
    doc = docs[f"{URL}/docs/guide.md"]
    assert doc.source == DocumentSource.SVN
    section = doc.sections[0]
    assert isinstance(section, TextSection)
    assert section.text == "text of docs/guide.md"
    assert doc.metadata["revision"] == "3"


def test_history_adds_one_document_per_revision_in_scope() -> None:
    connector, _ = _connector(include_code_files=False, include_history=True)
    docs = _docs(connector)
    assert sorted(docs) == [f"{URL}#r1", f"{URL}#r2", f"{URL}#r3"]
    assert docs[f"{URL}#r3"].semantic_identifier == "r3: Change wipe"
    section = docs[f"{URL}#r2"].sections[0]
    assert isinstance(section, TextSection) and section.text is not None
    text = section.text
    # The path outside the folder is not shown.
    assert "A docs/guide.md" in text
    assert "branches" not in text
    owners = docs[f"{URL}#r2"].primary_owners
    assert owners is not None and owners[0].display_name == "alice"


def test_history_limit_keeps_newest_revisions() -> None:
    connector, _ = _connector(
        include_code_files=False, include_history=True, history_max_revisions=1
    )
    assert list(_docs(connector)) == [f"{URL}#r3"]


def test_excluded_folder_is_hidden_from_files_and_history() -> None:
    connector, client = _connector(include_history=True, exclude_paths="scripts/secure")
    docs = _docs(connector)
    assert not any("secure" in doc_id for doc_id in docs)
    assert f"{URL}#r3" not in docs
    assert "scripts/secure" not in client.listed


def test_included_folder_limits_listing_and_history() -> None:
    connector, client = _connector(include_history=True, include_paths="docs")
    docs = _docs(connector)
    assert sorted(docs) == [f"{URL}#r2", f"{URL}/docs/guide.md"]
    assert "scripts" not in client.listed


def test_poll_reads_only_files_changed_in_window() -> None:
    connector, _ = _connector(include_history=True)
    start = (NOW - timedelta(days=3)).timestamp()
    docs = _by_id(connector.poll_source(start, NOW.timestamp()))
    assert sorted(docs) == [
        f"{URL}#r2",
        f"{URL}#r3",
        f"{URL}/docs/guide.md",
        f"{URL}/scripts/secure/wipe.sh",
    ]


def test_poll_skips_deleted_and_missing_files() -> None:
    connector, _ = _connector()
    start = (NOW - timedelta(days=6)).timestamp()
    ids = set(_by_id(connector.poll_source(start, NOW.timestamp())))
    assert f"{URL}/scripts/old.sh" not in ids


def test_slim_ids_match_document_ids() -> None:
    connector, _ = _connector(include_history=True, exclude_paths="docs")
    assert _slim_ids(connector) == sorted(_docs(connector))


# ---- WebDAV client, with responses captured from mod_dav_svn ------------------

OPTIONS_HEADERS = {
    "SVN-Youngest-Rev": "4",
    "SVN-Repository-Root": "/svn/repo",
    "SVN-Rev-Root-Stub": "/svn/repo/!svn/rvr",
}
PROPFIND = b"""<?xml version="1.0" encoding="utf-8"?>
<D:multistatus xmlns:D="DAV:" xmlns:ns0="DAV:">
<D:response xmlns:lp1="DAV:" xmlns:g0="DAV:">
<D:href>/svn/repo/!svn/rvr/4/trunk/scripts/</D:href>
<D:propstat><D:prop><lp1:resourcetype><D:collection/></lp1:resourcetype></D:prop>
<D:status>HTTP/1.1 200 OK</D:status></D:propstat></D:response>
<D:response xmlns:lp1="DAV:" xmlns:g0="DAV:">
<D:href>/svn/repo/!svn/rvr/4/trunk/scripts/secure/</D:href>
<D:propstat><D:prop><lp1:resourcetype><D:collection/></lp1:resourcetype></D:prop>
<D:status>HTTP/1.1 200 OK</D:status></D:propstat></D:response>
<D:response xmlns:lp1="DAV:" xmlns:g0="DAV:">
<D:href>/svn/repo/!svn/rvr/4/trunk/scripts/run%20it.sh</D:href>
<D:propstat><D:prop><lp1:resourcetype/><lp1:getcontentlength>12</lp1:getcontentlength></D:prop>
<D:status>HTTP/1.1 200 OK</D:status></D:propstat></D:response>
</D:multistatus>"""
LOG = b"""<?xml version="1.0" encoding="utf-8"?>
<S:log-report xmlns:S="svn:" xmlns:D="DAV:">
<S:log-item>
<S:deleted-path node-kind="file">/trunk/scripts/public/a.sh</S:deleted-path>
<D:version-name>4</D:version-name>
<S:date>2026-12-15T11:02:54.295275Z</S:date>
<D:comment>Remove public script</D:comment>
<D:creator-displayname>alice</D:creator-displayname>
</S:log-item>
<S:log-item>
<S:modified-path node-kind="file">/trunk/scripts/secure/wipe.sh</S:modified-path>
<D:version-name>3</D:version-name>
<D:comment>Change secure wipe</D:comment>
<D:creator-displayname>alice</D:creator-displayname>
<S:date>2026-12-15T11:02:54.252431Z</S:date>
</S:log-item>
</S:log-report>"""


def _response(
    status: int = 200, content: bytes = b"", headers: dict[str, str] | None = None
) -> requests.Response:
    response = requests.Response()
    response.status_code = status
    response._content = content
    response.headers.update(headers or {})
    return response


def _webdav(responses: dict[str, requests.Response]) -> WebDavSvnClient:
    client = WebDavSvnClient(URL, "alice", "secret")
    session = MagicMock()

    def request(method: str, url: str, **_: Any) -> requests.Response:
        return responses[f"{method} {url}"]

    session.request.side_effect = request
    client._session = session
    return client


ROOT = "https://svn.example.com"


def test_webdav_connect_reads_head_and_folder() -> None:
    client = _webdav(
        {
            f"OPTIONS {URL}": _response(headers=OPTIONS_HEADERS),
            f"PROPFIND {ROOT}/svn/repo/!svn/rvr/4/trunk": _response(207),
        }
    )
    assert client.connect() == 4
    assert client.root_path == "/trunk"


def test_webdav_rejects_server_without_svn_headers() -> None:
    client = _webdav({f"OPTIONS {URL}": _response()})
    with pytest.raises(Exception, match="not a Subversion HTTP server"):
        client.connect()


def test_webdav_maps_401_to_auth_error() -> None:
    client = _webdav({f"OPTIONS {URL}": _response(401)})
    connector = SvnConnector(repo_url=URL)
    connector.load_credentials({})
    connector._client = client
    with pytest.raises(CredentialExpiredError):
        connector.validate_connector_settings()


def test_webdav_lists_entries_and_decodes_names() -> None:
    client = _webdav(
        {
            f"OPTIONS {URL}": _response(headers=OPTIONS_HEADERS),
            f"PROPFIND {ROOT}/svn/repo/!svn/rvr/4/trunk": _response(207),
            f"PROPFIND {ROOT}/svn/repo/!svn/rvr/4/trunk/scripts": _response(
                207, PROPFIND
            ),
        }
    )
    client.connect()
    entries = client._list_directory(4, "scripts")
    assert [(e.name, e.is_dir, e.size) for e in entries] == [
        ("secure", True, None),
        ("run it.sh", False, 12),
    ]


def test_webdav_parses_log_items() -> None:
    client = _webdav({f"REPORT {URL}": _response(207, LOG)})
    revisions = client.log(4, 1, 10)
    assert [r.number for r in revisions] == [4, 3]
    assert revisions[0].changes == [("D", "/trunk/scripts/public/a.sh")]
    assert revisions[1].author == "alice"
    assert revisions[1].message == "Change secure wipe"
    assert revisions[1].date is not None
