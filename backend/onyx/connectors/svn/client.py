"""Read-only Subversion clients.

`WebDavSvnClient` speaks the HTTP protocol of mod_dav_svn (Subversion 1.7+) in
pure Python. `SvnCliClient` runs the `svn` command, for `svn://` and
`svn+ssh://` URLs and for servers the WebDAV client cannot use.
"""

import subprocess
import tempfile
import time
from abc import ABC, abstractmethod
from collections import deque
from collections.abc import Callable
from datetime import datetime
from urllib.parse import quote, unquote, urlsplit
from xml.etree.ElementTree import Element

import requests
from defusedxml import ElementTree
from pydantic import BaseModel

from onyx.connectors.cross_connector_utils.miscellaneous_utils import time_str_to_utc
from onyx.utils.logger import setup_logger
from onyx.utils.retry_after import parse_retry_after_seconds
from onyx.utils.retry_wrapper import retry_builder

logger = setup_logger()

REQUEST_TIMEOUT_SECONDS = 60
REQUEST_ATTEMPTS = 5
MAX_RATE_LIMIT_WAIT_SECONDS = 120
COMMAND_TIMEOUT_SECONDS = 300
LOG_PAGE_SIZE = 200


class SvnError(Exception):
    """A Subversion request failed."""


class SvnAuthError(SvnError):
    """The server rejected the credentials (401)."""


class SvnForbiddenError(SvnError):
    """The user cannot read the path (403)."""


class SvnNotFoundError(SvnError):
    """The path or revision does not exist."""


class SvnUnsupportedServerError(SvnError):
    """The server is not a Subversion HTTP server the WebDAV client can use."""


class SvnFile(BaseModel):
    path: str
    size: int | None = None


class SvnListing(BaseModel):
    files: list[SvnFile]
    # Directories that could not be listed, so `files` is incomplete.
    failed_directories: list[tuple[str, str]] = []


class SvnRevision(BaseModel):
    number: int
    author: str | None = None
    date: datetime | None = None
    message: str = ""
    # (action, repository-absolute path), action is one of A, M, D, R.
    changes: list[tuple[str, str]] = []


class _Entry(BaseModel):
    name: str
    is_dir: bool
    size: int | None = None


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _children(element: Element, name: str) -> list[Element]:
    return [child for child in element if _local(child.tag) == name]


def _text(element: Element, name: str) -> str | None:
    for child in _children(element, name):
        return child.text or ""
    return None


def _parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return time_str_to_utc(value)
    except ValueError:
        return None


def _relative_to(path: str, root: str) -> str | None:
    """`path` below the repository-absolute `root`, or None if outside it."""
    base = root.rstrip("/")
    if path == base or path == root:
        return ""
    if path.startswith(base + "/"):
        return path[len(base) + 1 :]
    return None


class SvnClient(ABC):
    """Reads one folder of a repository. Paths are relative to that folder."""

    # Repository-absolute path of the folder, for example "/trunk". Set by connect().
    root_path: str = "/"

    @abstractmethod
    def connect(self) -> int:
        """Check access, set `root_path` and return the HEAD revision."""

    @abstractmethod
    def _list_directory(self, revision: int, directory: str) -> list[_Entry]:
        """Entries directly inside `directory`. Raises if it cannot be read."""

    @abstractmethod
    def read_file(self, path: str, revision: int) -> bytes: ...

    @abstractmethod
    def log(self, start: int, end: int, limit: int) -> list[SvnRevision]:
        """Revisions from `start` to `end`, in that direction (newest first when
        start > end). Returns at most `limit` revisions."""

    def relative_path(self, repository_path: str) -> str | None:
        return _relative_to(repository_path, self.root_path)

    def list_files(
        self, revision: int, needs_directory: Callable[[str], bool]
    ) -> SvnListing:
        """Walk the folder breadth first. A subdirectory that fails is reported
        in the result. A failure of the root raises."""
        result = SvnListing(files=[])
        queue: deque[str] = deque([""])
        while queue:
            current = queue.popleft()
            try:
                entries = self._list_directory(revision, current)
            except (SvnAuthError, SvnForbiddenError):
                raise
            except SvnError as e:
                if not current:
                    raise
                logger.warning("Cannot list Subversion directory %s: %s", current, e)
                result.failed_directories.append((current, str(e)))
                continue
            for entry in entries:
                path = f"{current}/{entry.name}" if current else entry.name
                if entry.is_dir:
                    if needs_directory(path):
                        queue.append(path)
                else:
                    result.files.append(SvnFile(path=path, size=entry.size))
        return result


# ---------------------------------------------------------------------------
# WebDAV over HTTP(S)
# ---------------------------------------------------------------------------

_OPTIONS_BODY = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<D:options xmlns:D="DAV:"><D:activity-collection-set/></D:options>'
)
_PROPFIND_BODY = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<propfind xmlns="DAV:"><prop><resourcetype/><getcontentlength/></prop></propfind>'
)
_LOG_BODY = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<S:log-report xmlns:S="svn:">'
    "<S:start-revision>{start}</S:start-revision>"
    "<S:end-revision>{end}</S:end-revision>"
    "<S:limit>{limit}</S:limit>"
    "<S:discover-changed-paths/>"
    "<S:revprop>svn:author</S:revprop>"
    "<S:revprop>svn:date</S:revprop>"
    "<S:revprop>svn:log</S:revprop>"
    "<S:path></S:path>"
    "</S:log-report>"
)
_CHANGE_ACTIONS = {
    "added-path": "A",
    "modified-path": "M",
    "deleted-path": "D",
    "replaced-path": "R",
}


class _TransientHTTPError(requests.HTTPError):
    """An HTTP status that can succeed on a later attempt."""


class WebDavSvnClient(SvnClient):
    def __init__(
        self,
        url: str,
        username: str | None,
        password: str | None,
        verify_ssl: bool = True,
    ) -> None:
        self._url = url.rstrip("/")
        parts = urlsplit(self._url)
        self._origin = f"{parts.scheme}://{parts.netloc}"
        self._session = requests.Session()
        self._session.verify = verify_ssl
        if username:
            self._session.auth = (username, password or "")
        self._rev_stub: str | None = None

    def _request(
        self,
        method: str,
        url: str,
        body: str | None = None,
        headers: dict[str, str] | None = None,
    ) -> requests.Response:
        @retry_builder(
            tries=REQUEST_ATTEMPTS,
            delay=1,
            max_delay=30,
            exceptions=(
                requests.ConnectionError,
                requests.Timeout,
                requests.exceptions.ChunkedEncodingError,
                _TransientHTTPError,
            ),
        )
        def send() -> requests.Response:
            response = self._session.request(
                method,
                url,
                data=body.encode("utf-8") if body is not None else None,
                headers=headers,
                timeout=REQUEST_TIMEOUT_SECONDS,
            )
            status = response.status_code
            if status == 429:
                wait = parse_retry_after_seconds(response.headers.get("Retry-After"))
                if wait:
                    time.sleep(min(wait, MAX_RATE_LIMIT_WAIT_SECONDS))
            if status == 429 or status >= 500:
                raise _TransientHTTPError(
                    f"Subversion server returned HTTP {status} for {url}",
                    response=response,
                )
            return response

        try:
            response = send()
        except requests.RequestException as e:
            raise SvnError(f"Cannot reach the Subversion server: {e}") from e
        if response.status_code == 401:
            raise SvnAuthError("The Subversion server rejected the credentials.")
        if response.status_code == 403:
            raise SvnForbiddenError(f"Access to {url} is forbidden.")
        if response.status_code == 404:
            raise SvnNotFoundError(f"{url} was not found.")
        if not response.ok:
            raise SvnError(f"Subversion server returned HTTP {response.status_code}.")
        return response

    def connect(self) -> int:
        response = self._request(
            "OPTIONS", self._url, _OPTIONS_BODY, {"Content-Type": "text/xml"}
        )
        youngest = response.headers.get("SVN-Youngest-Rev")
        stub = response.headers.get("SVN-Rev-Root-Stub")
        root = response.headers.get("SVN-Repository-Root")
        if not (youngest and stub and root and youngest.isdigit()):
            raise SvnUnsupportedServerError(
                "The server is not a Subversion HTTP server (mod_dav_svn 1.7 or newer)."
            )
        self._rev_stub = stub.rstrip("/")
        path = unquote(urlsplit(self._url).path)
        relative = _relative_to(path, unquote(root))
        if relative is None:
            raise SvnUnsupportedServerError("The URL is outside the repository root.")
        self.root_path = "/" + relative if relative else "/"
        # OPTIONS succeeds for a path that does not exist, so read the folder.
        self._request(
            "PROPFIND",
            self._revision_url(int(youngest)),
            _PROPFIND_BODY,
            {"Depth": "0", "Content-Type": "text/xml"},
        )
        return int(youngest)

    def _revision_url(self, revision: int, relative: str = "") -> str:
        if self._rev_stub is None:
            raise SvnError("Not connected.")
        base = f"{self._origin}{self._rev_stub}/{revision}"
        folder = self.root_path.rstrip("/")
        url = base + quote(folder)
        return f"{url}/{quote(relative)}" if relative else url

    def _list_directory(self, revision: int, directory: str) -> list[_Entry]:
        response = self._request(
            "PROPFIND",
            self._revision_url(revision, directory),
            _PROPFIND_BODY,
            {"Depth": "1", "Content-Type": "text/xml"},
        )
        try:
            tree = ElementTree.fromstring(response.content)
        except ElementTree.ParseError as e:
            raise SvnError(f"Unreadable directory listing: {e}") from e
        assert self._rev_stub is not None
        prefix = unquote(
            f"{self._rev_stub}/{revision}{self.root_path.rstrip('/')}"
        ).rstrip("/")
        entries: list[_Entry] = []
        for item in _children(tree, "response"):
            href = _text(item, "href")
            if href is None:
                continue
            full = unquote(urlsplit(href).path).rstrip("/")
            relative = _relative_to(full, prefix)
            if relative is None or relative == directory or not relative:
                continue
            name = relative[len(directory) + 1 :] if directory else relative
            is_dir = False
            size: int | None = None
            for stat in _children(item, "propstat"):
                for prop in _children(stat, "prop"):
                    for kind in _children(prop, "resourcetype"):
                        is_dir = bool(_children(kind, "collection"))
                    length = _text(prop, "getcontentlength")
                    if length and length.strip().isdigit():
                        size = int(length)
            entries.append(_Entry(name=name, is_dir=is_dir, size=size))
        return entries

    def read_file(self, path: str, revision: int) -> bytes:
        return self._request("GET", self._revision_url(revision, path)).content

    def log(self, start: int, end: int, limit: int) -> list[SvnRevision]:
        response = self._request(
            "REPORT",
            self._url,
            _LOG_BODY.format(start=start, end=end, limit=limit),
            {"Content-Type": "text/xml"},
        )
        try:
            tree = ElementTree.fromstring(response.content)
        except ElementTree.ParseError as e:
            raise SvnError(f"Unreadable log: {e}") from e
        revisions: list[SvnRevision] = []
        for item in _children(tree, "log-item"):
            number = _text(item, "version-name")
            if number is None or not number.strip().isdigit():
                continue
            author = _text(item, "creator-displayname")
            date = _text(item, "date")
            message = _text(item, "comment")
            for revprop in _children(item, "revprop"):
                name = revprop.get("name")
                if name == "svn:author":
                    author = revprop.text
                elif name == "svn:date":
                    date = revprop.text
                elif name == "svn:log":
                    message = revprop.text
            changes: list[tuple[str, str]] = []
            for tag, action in _CHANGE_ACTIONS.items():
                changes.extend(
                    (action, unquote(changed.text))
                    for changed in _children(item, tag)
                    if changed.text
                )
            revisions.append(
                SvnRevision(
                    number=int(number),
                    author=author or None,
                    date=_parse_time(date),
                    message=message or "",
                    changes=changes,
                )
            )
        return revisions


# ---------------------------------------------------------------------------
# `svn` command
# ---------------------------------------------------------------------------


class SvnCliClient(SvnClient):
    def __init__(
        self,
        url: str,
        username: str | None,
        password: str | None,
        verify_ssl: bool = True,
    ) -> None:
        self._url = url.rstrip("/")
        self._username = username
        self._password = password
        self._verify_ssl = verify_ssl
        # `svn` writes a runtime config folder. The image user may have no home.
        self._config_dir = tempfile.TemporaryDirectory(prefix="onyx-svn-")

    def _run(self, args: list[str]) -> bytes:
        command = [
            "svn",
            "--non-interactive",
            "--no-auth-cache",
            "--config-dir",
            self._config_dir.name,
        ]
        stdin: bytes | None = None
        if self._username:
            command += ["--username", self._username]
            if self._password:
                command.append("--password-from-stdin")
                stdin = (self._password + "\n").encode("utf-8")
        if not self._verify_ssl:
            command.append(
                "--trust-server-cert-failures=unknown-ca,cn-mismatch,expired,"
                "not-yet-valid,other"
            )
        try:
            done = subprocess.run(
                command + args,
                input=stdin,
                capture_output=True,
                timeout=COMMAND_TIMEOUT_SECONDS,
                check=False,
                env={"LC_ALL": "C", "PATH": "/usr/local/bin:/usr/bin:/bin"},
            )
        except FileNotFoundError as e:
            raise SvnError(
                "The `svn` command is not installed in this deployment."
            ) from e
        except subprocess.TimeoutExpired as e:
            raise SvnError("The `svn` command timed out.") from e
        if done.returncode != 0:
            message = done.stderr.decode("utf-8", errors="replace").strip()
            lowered = message.lower()
            if "authentication" in lowered or "authorization failed" in lowered:
                raise SvnAuthError(message)
            if "forbidden" in lowered or "e170001" in lowered:
                raise SvnForbiddenError(message)
            if any(
                code in lowered
                for code in ("e160013", "w160013", "non-existent", "path not found")
            ):
                raise SvnNotFoundError(message)
            raise SvnError(message or f"svn exited with {done.returncode}")
        return done.stdout

    @staticmethod
    def _target(url: str, revision: int | None = None) -> str:
        # A trailing `@` stops svn from reading an `@` in the path as a peg revision.
        return f"{url}@{revision}" if revision is not None else f"{url}@"

    def _xml(self, args: list[str]) -> Element:
        try:
            return ElementTree.fromstring(self._run(args))
        except ElementTree.ParseError as e:
            raise SvnError(f"Unreadable svn output: {e}") from e

    def connect(self) -> int:
        info = self._xml(
            ["info", "--xml", "--revision", "HEAD", self._target(self._url)]
        )
        entry = _children(info, "entry")
        if not entry:
            raise SvnError("svn info returned no entry.")
        revision = entry[0].get("revision")
        root = _text(_children(entry[0], "repository")[0], "root")
        if revision is None or not revision.isdigit() or root is None:
            raise SvnError("svn info did not report a revision and repository root.")
        relative = _relative_to(
            unquote(urlsplit(self._url).path), unquote(urlsplit(root).path)
        )
        if relative is None:
            raise SvnError("The URL is outside the repository root.")
        self.root_path = "/" + relative if relative else "/"
        return int(revision)

    def _list_directory(self, revision: int, directory: str) -> list[_Entry]:
        url = f"{self._url}/{quote(directory)}" if directory else self._url
        listing = self._xml(
            ["list", "--xml", "--revision", str(revision), self._target(url, revision)]
        )
        entries: list[_Entry] = []
        for lst in _children(listing, "list"):
            for entry in _children(lst, "entry"):
                name = _text(entry, "name")
                if not name:
                    continue
                size = _text(entry, "size")
                entries.append(
                    _Entry(
                        name=name,
                        is_dir=entry.get("kind") == "dir",
                        size=int(size) if size and size.isdigit() else None,
                    )
                )
        return entries

    def read_file(self, path: str, revision: int) -> bytes:
        url = f"{self._url}/{quote(path)}"
        return self._run(
            ["cat", "--revision", str(revision), self._target(url, revision)]
        )

    def log(self, start: int, end: int, limit: int) -> list[SvnRevision]:
        tree = self._xml(
            [
                "log",
                "--xml",
                "--verbose",
                "--revision",
                f"{start}:{end}",
                "--limit",
                str(limit),
                self._target(self._url),
            ]
        )
        revisions: list[SvnRevision] = []
        for entry in _children(tree, "logentry"):
            number = entry.get("revision")
            if number is None or not number.isdigit():
                continue
            changes: list[tuple[str, str]] = []
            for paths in _children(entry, "paths"):
                for changed in _children(paths, "path"):
                    action = changed.get("action") or "M"
                    if changed.text:
                        changes.append((action, changed.text))
            revisions.append(
                SvnRevision(
                    number=int(number),
                    author=_text(entry, "author") or None,
                    date=_parse_time(_text(entry, "date")),
                    message=_text(entry, "msg") or "",
                    changes=changes,
                )
            )
        return revisions


def build_client(
    method: str,
    url: str,
    username: str | None,
    password: str | None,
    verify_ssl: bool,
) -> SvnClient:
    """`method` is `webdav`, `cli` or `auto` (WebDAV for http and https)."""
    scheme = urlsplit(url).scheme.lower()
    if method == "webdav" or (method == "auto" and scheme in ("http", "https")):
        return WebDavSvnClient(url, username, password, verify_ssl)
    return SvnCliClient(url, username, password, verify_ssl)
