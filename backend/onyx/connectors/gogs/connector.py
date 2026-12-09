"""Gogs connector: repository files and issues through the Gogs REST API v1.

Gogs has no pull request API, so pull requests are not indexed.
"""

import itertools
import re
import time
from collections import deque
from collections.abc import Iterable, Iterator
from datetime import datetime, timezone
from typing import Any, TypeVar
from urllib.parse import quote

import requests
from pydantic import BaseModel
from typing_extensions import override

from onyx.configs.app_configs import INDEX_BATCH_SIZE
from onyx.configs.constants import DocumentSource
from onyx.connectors.cross_connector_utils.git_indexable_files import (
    BRANCH_MODE_ALL,
    BRANCH_MODE_SINGLE,
    is_indexable_path,
)
from onyx.connectors.cross_connector_utils.miscellaneous_utils import time_str_to_utc
from onyx.connectors.exceptions import (
    ConnectorValidationError,
    CredentialExpiredError,
    InsufficientPermissionsError,
    UnexpectedValidationError,
)
from onyx.connectors.interfaces import (
    CheckpointedConnector,
    CheckpointOutput,
    GenerateDocumentsOutput,
    GenerateSlimDocumentOutput,
    LoadConnector,
    PollConnector,
    SecondsSinceUnixEpoch,
    SlimConnector,
)
from onyx.connectors.models import (
    BasicExpertInfo,
    ConnectorCheckpoint,
    ConnectorFailure,
    ConnectorMissingCredentialError,
    Document,
    DocumentFailure,
    EntityFailure,
    SlimDocument,
    TextSection,
)
from onyx.indexing.indexing_heartbeat import IndexingHeartbeatInterface
from onyx.utils.logger import setup_logger
from onyx.utils.retry_after import parse_retry_after_seconds
from onyx.utils.retry_wrapper import retry_builder

T = TypeVar("T")

logger = setup_logger()

REQUEST_TIMEOUT_SECONDS = 30
ISSUE_STATES = ("open", "closed")
# Gogs ends an issue list with an empty page. This stops a server that ignores
# `page` and repeats the same page.
MAX_ISSUE_PAGES = 10_000
# Attempts for a request that fails with a network error, HTTP 429 or HTTP 5xx.
REQUEST_ATTEMPTS = 6
DEFAULT_RATE_LIMIT_WAIT_SECONDS = 30
MAX_RATE_LIMIT_WAIT_SECONDS = 300


class _TransientHTTPError(requests.HTTPError):
    """An HTTP status that can succeed on a later attempt."""


class _FileListing(BaseModel):
    # Blob entries `{path, size}`.
    files: list[dict[str, Any]]
    # Directories that could not be listed, so `files` is incomplete.
    failed_directories: list[tuple[str, str]] = []


def _is_shallow(tree: dict[str, Any]) -> bool:
    """True if a "recursive" tree response does not hold the full tree."""
    if tree.get("truncated"):
        return True
    entries = tree.get("tree") or []
    # Some Gogs servers ignore `recursive` and return only the top level.
    return any(e.get("type") == "tree" for e in entries) and not any(
        "/" in e.get("path", "") for e in entries
    )


def _batch(items: Iterable[T], batch_size: int) -> Iterator[list[T]]:
    it = iter(items)
    while True:
        chunk = list(itertools.islice(it, batch_size))
        if not chunk:
            break
        yield chunk


def _parse_prefixes(value: str | list[str] | None) -> list[str]:
    """Normalize comma or newline separated folder prefixes."""
    if not value:
        return []
    parts = re.split(r"[,\n]", value) if isinstance(value, str) else value
    return [p.strip().strip("/") for p in parts if p and p.strip().strip("/")]


def _under(path: str, prefix: str) -> bool:
    return path == prefix or path.startswith(prefix + "/")


def _author(user: dict[str, Any] | None) -> BasicExpertInfo | None:
    if not user:
        return None
    name = user.get("full_name") or user.get("username") or user.get("login")
    return BasicExpertInfo(display_name=name) if name else None


def _decode(content: bytes) -> str:
    try:
        return content.decode("utf-8")
    except UnicodeDecodeError:
        return content.decode("latin-1")


class GogsConnector(
    CheckpointedConnector[ConnectorCheckpoint],
    SlimConnector,
    LoadConnector,
    PollConnector,
):
    def __init__(
        self,
        repo_owner: str,
        repo_name: str,
        batch_size: int = INDEX_BATCH_SIZE,
        state_filter: str = "all",
        include_issues: bool = False,
        include_code_files: bool = True,
        branch_mode: str = BRANCH_MODE_SINGLE,
        branch: str | None = None,
        include_paths: str | None = None,
        exclude_paths: str | None = None,
    ) -> None:
        self.repo_owner = repo_owner.strip().strip("/")
        self.repo_name = repo_name.strip().strip("/")
        self.batch_size = batch_size
        self.state_filter = state_filter
        self.include_issues = include_issues
        self.include_code_files = include_code_files
        mode = (branch_mode or BRANCH_MODE_SINGLE).strip().lower()
        self.branch_mode = (
            BRANCH_MODE_ALL if mode == BRANCH_MODE_ALL else BRANCH_MODE_SINGLE
        )
        self.branch = (branch or "").strip() or None
        self.include_paths = _parse_prefixes(include_paths)
        self.exclude_paths = _parse_prefixes(exclude_paths)
        self.base_url: str | None = None
        self._session: requests.Session | None = None

    @override
    def load_credentials(self, credentials: dict[str, Any]) -> dict[str, Any] | None:
        self.base_url = credentials["gogs_url"].strip().rstrip("/")
        session = requests.Session()
        session.headers["Authorization"] = f"token {credentials['gogs_access_token']}"
        self._session = session
        return None

    # ---- HTTP helpers -------------------------------------------------

    @property
    def _repo_api(self) -> str:
        assert self.base_url is not None
        return (
            f"{self.base_url}/api/v1/repos/"
            f"{quote(self.repo_owner)}/{quote(self.repo_name)}"
        )

    def _get(self, url: str, params: dict[str, Any] | None = None) -> requests.Response:
        if self._session is None:
            raise ConnectorMissingCredentialError("Gogs")
        session = self._session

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
        def request() -> requests.Response:
            response = session.get(url, params=params, timeout=REQUEST_TIMEOUT_SECONDS)
            status = response.status_code
            if status == 429:
                wait = parse_retry_after_seconds(response.headers.get("Retry-After"))
                if wait is None:
                    wait = DEFAULT_RATE_LIMIT_WAIT_SECONDS
                time.sleep(min(wait, MAX_RATE_LIMIT_WAIT_SECONDS))
            if status == 429 or status >= 500:
                raise _TransientHTTPError(
                    f"Gogs returned HTTP {status} for {url}", response=response
                )
            response.raise_for_status()
            return response

        return request()

    # ---- Repository metadata -----------------------------------------

    def _default_branch(self) -> str | None:
        return self._get(self._repo_api).json().get("default_branch") or None

    def _resolve_branches(self) -> list[str]:
        if self.branch_mode == BRANCH_MODE_ALL:
            names = sorted(
                {b["name"] for b in self._get(f"{self._repo_api}/branches").json()}
            )
            if names:
                return names
            default = self._default_branch()
            return [default] if default else []
        branch = self.branch or self._default_branch()
        return [branch] if branch else []

    # ---- Files --------------------------------------------------------

    def _list_files(self, branch: str) -> _FileListing:
        """List the blobs at the tip of `branch`, in all directories."""
        method = "trees API"
        try:
            tree = self._get(
                f"{self._repo_api}/git/trees/{quote(branch, safe='')}",
                params={"recursive": 1},
            ).json()
        except requests.HTTPError as e:
            if e.response is None or e.response.status_code != 404:
                raise
            # Older Gogs has no git trees endpoint.
            tree = None

        if tree is None or _is_shallow(tree):
            method = "contents API"
            listing = self._list_files_via_contents(branch)
        else:
            listing = _FileListing(
                files=[
                    {"path": entry["path"], "size": entry.get("size")}
                    for entry in tree.get("tree") or []
                    if entry.get("type") == "blob"
                ]
            )
        logger.info(
            "Listed %s files on Gogs branch %s with the %s (%s directories failed)",
            len(listing.files),
            branch,
            method,
            len(listing.failed_directories),
        )
        return listing

    def _list_files_via_contents(self, branch: str) -> _FileListing:
        """Walk the contents API. A subdirectory that fails is reported in the
        result. A failure of the root, or of authentication, raises."""
        result = _FileListing(files=[])
        queue: deque[str] = deque([""])
        while queue:
            current = queue.popleft()
            try:
                listing = self._get(
                    f"{self._repo_api}/contents/{quote(current)}",
                    params={"ref": branch},
                ).json()
                if not isinstance(listing, list):
                    raise ValueError("the response is not a directory listing")
            except (requests.RequestException, ValueError) as e:
                status = (
                    e.response.status_code
                    if isinstance(e, requests.HTTPError) and e.response is not None
                    else None
                )
                if not current or status in (401, 403):
                    raise
                logger.warning("Cannot list Gogs directory %s: %s", current, e)
                result.failed_directories.append((current, str(e)))
                continue
            for entry in listing:
                if entry.get("type") == "dir":
                    if self._directory_needed(entry["path"]):
                        queue.append(entry["path"])
                elif entry.get("type") == "file":
                    result.files.append(
                        {"path": entry["path"], "size": entry.get("size")}
                    )
        return result

    def _web_url(self, branch: str, path: str) -> str:
        assert self.base_url is not None
        return f"{self.base_url}/{self.repo_owner}/{self.repo_name}/src/{branch}/{path}"

    def _path_selected(self, path: str) -> bool:
        if any(_under(path, p) for p in self.exclude_paths):
            return False
        return not self.include_paths or any(
            _under(path, p) for p in self.include_paths
        )

    def _directory_needed(self, directory: str) -> bool:
        """False when nothing below `directory` can be selected."""
        if any(_under(directory, p) for p in self.exclude_paths):
            return False
        return not self.include_paths or any(
            _under(directory, p) or _under(p, directory) for p in self.include_paths
        )

    def _indexable_paths(self, listing: _FileListing) -> list[str]:
        return [
            f["path"]
            for f in listing.files
            if self._path_selected(f["path"])
            and is_indexable_path(
                f["path"], f["size"] if isinstance(f["size"], int) else None
            )
        ]

    def _file_document(self, branch: str, path: str) -> Document:
        raw = self._get(
            f"{self._repo_api}/raw/{quote(branch, safe='')}/{quote(path)}"
        ).content
        file_url = self._web_url(branch, path)
        return Document(
            # Id includes the branch so the same path on two tips is two documents.
            id=file_url,
            sections=[TextSection(link=file_url, text=_decode(raw))],
            source=DocumentSource.GOGS,
            semantic_identifier=path,
            doc_updated_at=datetime.now(tz=timezone.utc),
            primary_owners=[],
            metadata={
                "type": "CodeFile",
                "object_type": "File",
                "path": path,
                "branch": branch,
            },
        )

    def _fetch_code_files(self) -> Iterator[Document | ConnectorFailure]:
        for branch in self._resolve_branches():
            logger.info(
                "Indexing Gogs tip for %s/%s branch %s",
                self.repo_owner,
                self.repo_name,
                branch,
            )
            listing = self._list_files(branch)
            for directory, error in listing.failed_directories:
                yield ConnectorFailure(
                    failed_entity=EntityFailure(
                        entity_id=self._web_url(branch, directory)
                    ),
                    failure_message=f"Cannot list directory {directory}: {error}",
                )
            for path in self._indexable_paths(listing):
                try:
                    yield self._file_document(branch, path)
                except requests.RequestException as e:
                    logger.warning("Cannot fetch Gogs file %s: %s", path, e)
                    url = self._web_url(branch, path)
                    yield ConnectorFailure(
                        failed_document=DocumentFailure(
                            document_id=url, document_link=url
                        ),
                        failure_message=f"Cannot fetch file {path}: {e}",
                        exception=e,
                    )

    # ---- Issues -------------------------------------------------------

    def _states(self) -> tuple[str, ...]:
        return ISSUE_STATES if self.state_filter == "all" else (self.state_filter,)

    def _iter_issues(self, state: str) -> Iterator[dict[str, Any]]:
        seen_first: int | None = None
        for page in range(1, MAX_ISSUE_PAGES + 1):
            issues = self._get(
                f"{self._repo_api}/issues", params={"state": state, "page": page}
            ).json()
            if not issues:
                return
            if seen_first is not None and issues[0].get("id") == seen_first:
                return
            seen_first = issues[0].get("id")
            yield from issues

    def _issue_url(self, issue: dict[str, Any]) -> str:
        assert self.base_url is not None
        return (
            f"{self.base_url}/{self.repo_owner}/{self.repo_name}"
            f"/issues/{issue['number']}"
        )

    def _issue_document(self, issue: dict[str, Any]) -> Document:
        url = self._issue_url(issue)
        author = _author(issue.get("user"))
        return Document(
            id=url,
            sections=[TextSection(link=url, text=issue.get("body") or "")],
            source=DocumentSource.GOGS,
            semantic_identifier=issue["title"],
            doc_updated_at=_parse_time(issue.get("updated_at")),
            doc_created_at=_parse_time(issue.get("created_at")),
            primary_owners=[author] if author else [],
            metadata={"state": issue.get("state", ""), "type": "Issue"},
        )

    def _fetch_issues(
        self, start: datetime | None, end: datetime | None
    ) -> Iterator[Document]:
        def in_window(issue: dict[str, Any]) -> bool:
            updated = _parse_time(issue.get("updated_at"))
            if updated is None:
                return True
            if start is not None and updated < start:
                return False
            return end is None or updated <= end

        for state in self._states():
            for issue in self._iter_issues(state):
                if in_window(issue):
                    yield self._issue_document(issue)

    # ---- Connector interface ------------------------------------------

    def validate_connector_settings(self) -> None:
        if self._session is None:
            raise ConnectorMissingCredentialError("Gogs")
        try:
            response = self._session.get(
                self._repo_api, timeout=REQUEST_TIMEOUT_SECONDS
            )
        except requests.RequestException as e:
            raise UnexpectedValidationError(
                f"Cannot reach Gogs at {self.base_url}: {e}"
            )
        if response.status_code == 401:
            raise CredentialExpiredError("Invalid Gogs access token (HTTP 401).")
        if response.status_code == 403:
            raise InsufficientPermissionsError(
                "The Gogs token cannot access this repository (HTTP 403)."
            )
        if response.status_code == 404:
            raise ConnectorValidationError(
                f"Repository {self.repo_owner}/{self.repo_name} not found, or the "
                "token cannot see it (HTTP 404)."
            )
        if not response.ok:
            raise UnexpectedValidationError(
                f"Unexpected Gogs response (HTTP {response.status_code})."
            )

    def _fetch(
        self, start: datetime | None = None, end: datetime | None = None
    ) -> Iterator[Document | ConnectorFailure]:
        if self.include_code_files:
            yield from self._fetch_code_files()
        if self.include_issues:
            yield from self._fetch_issues(start, end)

    def _document_batches(
        self, items: Iterator[Document | ConnectorFailure]
    ) -> GenerateDocumentsOutput:
        documents = (item for item in items if isinstance(item, Document))
        for batch in _batch(documents, self.batch_size):
            yield list(batch)

    @override
    def load_from_checkpoint(
        self,
        start: SecondsSinceUnixEpoch,
        end: SecondsSinceUnixEpoch,
        checkpoint: ConnectorCheckpoint,
    ) -> CheckpointOutput[ConnectorCheckpoint]:
        # One step covers the whole repository.
        yield from self._fetch(
            datetime.fromtimestamp(start, tz=timezone.utc),
            datetime.fromtimestamp(end, tz=timezone.utc),
        )
        return ConnectorCheckpoint(has_more=False)

    @override
    def build_dummy_checkpoint(self) -> ConnectorCheckpoint:
        return ConnectorCheckpoint(has_more=True)

    @override
    def validate_checkpoint_json(self, checkpoint_json: str) -> ConnectorCheckpoint:
        return ConnectorCheckpoint.model_validate_json(checkpoint_json)

    @override
    def load_from_state(self) -> GenerateDocumentsOutput:
        return self._document_batches(self._fetch())

    @override
    def poll_source(
        self, start: SecondsSinceUnixEpoch, end: SecondsSinceUnixEpoch
    ) -> GenerateDocumentsOutput:
        return self._document_batches(
            self._fetch(
                datetime.fromtimestamp(start, tz=timezone.utc),
                datetime.fromtimestamp(end, tz=timezone.utc),
            )
        )

    def _slim_ids(self) -> Iterator[str]:
        if self.include_code_files:
            for branch in self._resolve_branches():
                listing = self._list_files(branch)
                # Pruning deletes what the listing omits, so it must be complete.
                if listing.failed_directories:
                    raise UnexpectedValidationError(
                        f"Incomplete Gogs listing of branch {branch}: "
                        f"{len(listing.failed_directories)} directories failed."
                    )
                for path in self._indexable_paths(listing):
                    yield self._web_url(branch, path)
        if self.include_issues:
            for state in self._states():
                for issue in self._iter_issues(state):
                    yield self._issue_url(issue)

    @override
    def retrieve_all_slim_docs(
        self,
        start: SecondsSinceUnixEpoch | None = None,
        end: SecondsSinceUnixEpoch | None = None,
        callback: IndexingHeartbeatInterface | None = None,
    ) -> GenerateSlimDocumentOutput:
        """List all document ids for pruning, without file downloads."""
        for batch in _batch(self._slim_ids(), self.batch_size):
            yield [SlimDocument(id=doc_id) for doc_id in batch]


def _parse_time(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    return time_str_to_utc(value)
