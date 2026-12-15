"""Redmine connector: issues (with comments) and wiki pages through the REST API.

Authentication uses the `X-Redmine-API-Key` header. The REST API must be
enabled in Redmine under Administration > Settings > API.
"""

import itertools
import time
from collections.abc import Iterable, Iterator
from datetime import datetime, timezone
from typing import Any, Literal, TypeVar
from urllib.parse import quote

import requests
from typing_extensions import override

from onyx.configs.app_configs import INDEX_BATCH_SIZE
from onyx.configs.constants import DocumentSource
from onyx.connectors.cross_connector_utils.miscellaneous_utils import time_str_to_utc
from onyx.connectors.exceptions import (
    ConnectorValidationError,
    CredentialExpiredError,
    InsufficientPermissionsError,
    UnexpectedValidationError,
)
from onyx.connectors.interfaces import (
    GenerateDocumentsOutput,
    GenerateSlimDocumentOutput,
    LoadConnector,
    PollConnector,
    SecondsSinceUnixEpoch,
    SlimConnector,
)
from onyx.connectors.models import (
    BasicExpertInfo,
    ConnectorMissingCredentialError,
    Document,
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
# Redmine allows at most 100 items per page.
PAGE_SIZE = 100
# Stops a server that ignores `offset` and repeats the same page.
MAX_PAGES = 100_000
REQUEST_ATTEMPTS = 6
DEFAULT_RATE_LIMIT_WAIT_SECONDS = 30
MAX_RATE_LIMIT_WAIT_SECONDS = 300
_STATUS_QUERY = {"all": "*", "open": "open", "closed": "closed"}


class _TransientHTTPError(requests.HTTPError):
    """An HTTP status that can succeed on a later attempt."""


def _batch(items: Iterable[T], batch_size: int) -> Iterator[list[T]]:
    it = iter(items)
    while True:
        chunk = list(itertools.islice(it, batch_size))
        if not chunk:
            break
        yield chunk


def _parse_time(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    return time_str_to_utc(value)


def _redmine_time(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _person(user: dict[str, Any] | None) -> BasicExpertInfo | None:
    name = (user or {}).get("name")
    return BasicExpertInfo(display_name=name) if name else None


def _name(value: dict[str, Any] | None) -> str:
    return (value or {}).get("name", "")


class RedmineConnector(LoadConnector, PollConnector, SlimConnector):
    def __init__(
        self,
        project: str | None = None,
        batch_size: int = INDEX_BATCH_SIZE,
        status_filter: Literal["all", "open", "closed"] = "all",
        include_issues: bool = True,
        include_wiki: bool = False,
        include_comments: bool = True,
    ) -> None:
        self.project = (project or "").strip() or None
        self.batch_size = batch_size
        self.status_filter = status_filter if status_filter in _STATUS_QUERY else "all"
        self.include_issues = include_issues
        self.include_wiki = include_wiki
        self.include_comments = include_comments
        self.base_url: str | None = None
        self._session: requests.Session | None = None

    @override
    def load_credentials(self, credentials: dict[str, Any]) -> dict[str, Any] | None:
        self.base_url = credentials["redmine_url"].strip().rstrip("/")
        session = requests.Session()
        session.headers["X-Redmine-API-Key"] = credentials["redmine_api_key"]
        self._session = session
        return None

    # ---- HTTP helpers -------------------------------------------------

    def _get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        if self._session is None or self.base_url is None:
            raise ConnectorMissingCredentialError("Redmine")
        session = self._session
        url = f"{self.base_url}{path}"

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
        def request() -> Any:
            response = session.get(url, params=params, timeout=REQUEST_TIMEOUT_SECONDS)
            status = response.status_code
            if status == 429:
                wait = parse_retry_after_seconds(response.headers.get("Retry-After"))
                if wait is None:
                    wait = DEFAULT_RATE_LIMIT_WAIT_SECONDS
                time.sleep(min(wait, MAX_RATE_LIMIT_WAIT_SECONDS))
            if status == 429 or status >= 500:
                raise _TransientHTTPError(
                    f"Redmine returned HTTP {status} for {url}", response=response
                )
            response.raise_for_status()
            return response.json()

        return request()

    def _pages(self, path: str, key: str, params: dict[str, Any]) -> Iterator[Any]:
        """Yield the items under `key`, page by page."""
        offset = 0
        for _ in range(MAX_PAGES):
            data = self._get(path, {**params, "limit": PAGE_SIZE, "offset": offset})
            items = data.get(key) or []
            yield from items
            offset += len(items)
            total = data.get("total_count")
            if not items or (isinstance(total, int) and offset >= total):
                return

    # ---- Issues -------------------------------------------------------

    def _issue_url(self, issue_id: int) -> str:
        assert self.base_url is not None
        return f"{self.base_url}/issues/{issue_id}"

    def _iter_issues(
        self, start: datetime | None = None, end: datetime | None = None
    ) -> Iterator[dict[str, Any]]:
        params: dict[str, Any] = {
            "status_id": _STATUS_QUERY[self.status_filter],
            "sort": "updated_on:asc",
        }
        if self.project:
            params["project_id"] = self.project
        if start is not None and end is not None:
            params["updated_on"] = f"><{_redmine_time(start)}|{_redmine_time(end)}"
        elif start is not None:
            params["updated_on"] = f">={_redmine_time(start)}"
        elif end is not None:
            params["updated_on"] = f"<={_redmine_time(end)}"
        yield from self._pages("/issues.json", "issues", params)

    def _issue_text(self, issue: dict[str, Any]) -> str:
        parts = [issue.get("description") or ""]
        if self.include_comments:
            detail = self._get(
                f"/issues/{issue['id']}.json", {"include": "journals"}
            ).get("issue", {})
            for journal in detail.get("journals") or []:
                note = (journal.get("notes") or "").strip()
                if note:
                    author = _name(journal.get("user")) or "Unknown"
                    parts.append(f"{author}: {note}")
        return "\n\n".join(part for part in parts if part)

    def _issue_document(self, issue: dict[str, Any]) -> Document:
        url = self._issue_url(issue["id"])
        author = _person(issue.get("author"))
        assignee = _person(issue.get("assigned_to"))
        metadata: dict[str, str | list[str]] = {
            "type": "Issue",
            "project": _name(issue.get("project")),
            "tracker": _name(issue.get("tracker")),
            "status": _name(issue.get("status")),
            "priority": _name(issue.get("priority")),
        }
        return Document(
            id=url,
            sections=[TextSection(link=url, text=self._issue_text(issue))],
            source=DocumentSource.REDMINE,
            semantic_identifier=f"#{issue['id']} {issue.get('subject', '')}".strip(),
            doc_updated_at=_parse_time(issue.get("updated_on")),
            doc_created_at=_parse_time(issue.get("created_on")),
            primary_owners=[author] if author else [],
            secondary_owners=[assignee] if assignee else [],
            metadata={key: value for key, value in metadata.items() if value},
        )

    # ---- Wiki ---------------------------------------------------------

    def _project_ids(self) -> list[str]:
        if self.project:
            return [self.project]
        return [
            p["identifier"]
            for p in self._pages("/projects.json", "projects", {})
            if p.get("identifier")
        ]

    def _wiki_url(self, project: str, title: str) -> str:
        assert self.base_url is not None
        return f"{self.base_url}/projects/{quote(project)}/wiki/{quote(title)}"

    def _wiki_index(self, project: str) -> list[dict[str, Any]]:
        try:
            data = self._get(f"/projects/{quote(project)}/wiki/index.json")
        except requests.HTTPError as e:
            # A project without the wiki module answers 403 or 404.
            if e.response is not None and e.response.status_code in (403, 404):
                return []
            raise
        return data.get("wiki_pages") or []

    def _iter_wiki_documents(
        self, start: datetime | None, end: datetime | None
    ) -> Iterator[Document]:
        for project in self._project_ids():
            for entry in self._wiki_index(project):
                updated = _parse_time(entry.get("updated_on"))
                if updated is not None and (
                    (start is not None and updated < start)
                    or (end is not None and updated > end)
                ):
                    continue
                title = entry["title"]
                page = self._get(
                    f"/projects/{quote(project)}/wiki/{quote(title)}.json"
                ).get("wiki_page", {})
                url = self._wiki_url(project, title)
                author = _person(page.get("author"))
                yield Document(
                    id=url,
                    sections=[TextSection(link=url, text=page.get("text") or "")],
                    source=DocumentSource.REDMINE,
                    semantic_identifier=title,
                    doc_updated_at=_parse_time(page.get("updated_on")) or updated,
                    doc_created_at=_parse_time(page.get("created_on")),
                    primary_owners=[author] if author else [],
                    metadata={"type": "WikiPage", "project": project},
                )

    # ---- Connector interface ------------------------------------------

    def validate_connector_settings(self) -> None:
        if self._session is None or self.base_url is None:
            raise ConnectorMissingCredentialError("Redmine")
        path = (
            f"/projects/{quote(self.project)}.json"
            if self.project
            else "/issues.json?limit=1"
        )
        try:
            response = self._session.get(
                f"{self.base_url}{path}", timeout=REQUEST_TIMEOUT_SECONDS
            )
        except requests.RequestException as e:
            raise UnexpectedValidationError(
                f"Cannot reach Redmine at {self.base_url}: {e}"
            )
        if response.status_code == 401:
            raise CredentialExpiredError("Invalid Redmine API key (HTTP 401).")
        if response.status_code == 403:
            raise InsufficientPermissionsError(
                "The Redmine API key cannot access this resource (HTTP 403)."
            )
        if response.status_code == 404:
            raise ConnectorValidationError(
                f"Project {self.project} not found, or the API key cannot see it "
                "(HTTP 404). Check that the REST API is enabled in Redmine."
            )
        if not response.ok:
            raise UnexpectedValidationError(
                f"Unexpected Redmine response (HTTP {response.status_code})."
            )

    def _fetch(
        self, start: datetime | None = None, end: datetime | None = None
    ) -> Iterator[Document]:
        if self.include_issues:
            for issue in self._iter_issues(start, end):
                yield self._issue_document(issue)
        if self.include_wiki:
            yield from self._iter_wiki_documents(start, end)

    def _document_batches(self, items: Iterator[Document]) -> GenerateDocumentsOutput:
        for batch in _batch(items, self.batch_size):
            yield list(batch)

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
        if self.include_issues:
            for issue in self._iter_issues():
                yield self._issue_url(issue["id"])
        if self.include_wiki:
            for project in self._project_ids():
                for entry in self._wiki_index(project):
                    yield self._wiki_url(project, entry["title"])

    @override
    def retrieve_all_slim_docs(
        self,
        start: SecondsSinceUnixEpoch | None = None,
        end: SecondsSinceUnixEpoch | None = None,
        callback: IndexingHeartbeatInterface | None = None,
    ) -> GenerateSlimDocumentOutput:
        """List all document ids for pruning, without fetching issue detail."""
        for batch in _batch(self._slim_ids(), self.batch_size):
            yield [SlimDocument(id=doc_id) for doc_id in batch]
