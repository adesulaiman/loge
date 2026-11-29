"""Gogs connector: repository files and issues through the Gogs REST API v1.

Gogs has no pull request API, so pull requests are not indexed.
"""

import itertools
from collections import deque
from collections.abc import Iterable, Iterator
from datetime import datetime, timezone
from typing import Any, TypeVar
from urllib.parse import quote

import requests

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
    GenerateDocumentsOutput,
    LoadConnector,
    PollConnector,
    SecondsSinceUnixEpoch,
)
from onyx.connectors.models import (
    BasicExpertInfo,
    ConnectorMissingCredentialError,
    Document,
    HierarchyNode,
    TextSection,
)
from onyx.utils.logger import setup_logger

T = TypeVar("T")

logger = setup_logger()

REQUEST_TIMEOUT_SECONDS = 30
ISSUE_STATES = ("open", "closed")
# Gogs ends an issue list with an empty page. This stops a server that ignores
# `page` and repeats the same page.
MAX_ISSUE_PAGES = 10_000


def _batch(items: Iterable[T], batch_size: int) -> Iterator[list[T]]:
    it = iter(items)
    while True:
        chunk = list(itertools.islice(it, batch_size))
        if not chunk:
            break
        yield chunk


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


class GogsConnector(LoadConnector, PollConnector):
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
        self.base_url: str | None = None
        self._session: requests.Session | None = None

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
        response = self._session.get(
            url, params=params, timeout=REQUEST_TIMEOUT_SECONDS
        )
        response.raise_for_status()
        return response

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

    def _list_files(self, branch: str) -> Iterator[dict[str, Any]]:
        """Yield blob entries `{path, size}` at the tip of `branch`."""
        try:
            tree = self._get(
                f"{self._repo_api}/git/trees/{quote(branch, safe='')}",
                params={"recursive": 1},
            ).json()
        except requests.HTTPError as e:
            if e.response is None or e.response.status_code != 404:
                raise
            # Older Gogs has no git trees endpoint; walk the contents API.
            yield from self._list_files_via_contents(branch)
            return
        for entry in tree.get("tree") or []:
            if entry.get("type") == "blob":
                yield {"path": entry["path"], "size": entry.get("size")}

    def _list_files_via_contents(self, branch: str) -> Iterator[dict[str, Any]]:
        queue: deque[str] = deque([""])
        while queue:
            current = queue.popleft()
            listing = self._get(
                f"{self._repo_api}/contents/{quote(current)}", params={"ref": branch}
            ).json()
            for entry in listing if isinstance(listing, list) else []:
                if entry.get("type") == "dir":
                    queue.append(entry["path"])
                elif entry.get("type") == "file":
                    yield {"path": entry["path"], "size": entry.get("size")}

    def _file_document(self, branch: str, path: str) -> Document | None:
        assert self.base_url is not None
        raw = self._get(
            f"{self._repo_api}/raw/{quote(branch, safe='')}/{quote(path)}"
        ).content
        file_url = (
            f"{self.base_url}/{self.repo_owner}/{self.repo_name}/src/{branch}/{path}"
        )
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

    def _fetch_code_files(self) -> GenerateDocumentsOutput:
        for branch in self._resolve_branches():
            logger.info(
                "Indexing Gogs tip for %s/%s branch %s",
                self.repo_owner,
                self.repo_name,
                branch,
            )
            files = (
                f
                for f in self._list_files(branch)
                if is_indexable_path(
                    f["path"], f["size"] if isinstance(f["size"], int) else None
                )
            )
            for file_batch in _batch(files, self.batch_size):
                docs: list[Document | HierarchyNode] = []
                for entry in file_batch:
                    try:
                        doc = self._file_document(branch, entry["path"])
                    except requests.RequestException as e:
                        logger.warning("Skipping Gogs file %s: %s", entry["path"], e)
                        continue
                    if doc is not None:
                        docs.append(doc)
                if docs:
                    yield docs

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

    def _issue_document(self, issue: dict[str, Any]) -> Document:
        assert self.base_url is not None
        url = (
            f"{self.base_url}/{self.repo_owner}/{self.repo_name}"
            f"/issues/{issue['number']}"
        )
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
    ) -> GenerateDocumentsOutput:
        def in_window(issue: dict[str, Any]) -> bool:
            updated = _parse_time(issue.get("updated_at"))
            if updated is None:
                return True
            if start is not None and updated < start:
                return False
            return end is None or updated <= end

        for state in self._states():
            issues = (i for i in self._iter_issues(state) if in_window(i))
            for issue_batch in _batch(issues, self.batch_size):
                yield [self._issue_document(i) for i in issue_batch]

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
    ) -> GenerateDocumentsOutput:
        if self.include_code_files:
            yield from self._fetch_code_files()
        if self.include_issues:
            yield from self._fetch_issues(start, end)

    def load_from_state(self) -> GenerateDocumentsOutput:
        return self._fetch()

    def poll_source(
        self, start: SecondsSinceUnixEpoch, end: SecondsSinceUnixEpoch
    ) -> GenerateDocumentsOutput:
        return self._fetch(
            datetime.fromtimestamp(start, tz=timezone.utc),
            datetime.fromtimestamp(end, tz=timezone.utc),
        )


def _parse_time(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    return time_str_to_utc(value)
