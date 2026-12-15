"""Subversion connector: files at HEAD and, optionally, the revision history.

Latest mode indexes every text file at the HEAD revision of one repository
folder. History mode also indexes one document per revision (author, date,
message and changed paths). Folder filters apply to both, so a revision shows
only the paths the connector may index.
"""

import itertools
from collections.abc import Iterable, Iterator
from datetime import datetime, timezone
from typing import Any, Literal, TypeVar
from urllib.parse import quote

from typing_extensions import override

from onyx.configs.app_configs import INDEX_BATCH_SIZE
from onyx.configs.constants import DocumentSource
from onyx.connectors.cross_connector_utils.git_indexable_files import is_indexable_path
from onyx.connectors.cross_connector_utils.path_filters import PathFilter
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
    ConnectorFailure,
    ConnectorMissingCredentialError,
    Document,
    DocumentFailure,
    SlimDocument,
    TextSection,
)
from onyx.connectors.svn.client import (
    LOG_PAGE_SIZE,
    SvnAuthError,
    SvnClient,
    SvnError,
    SvnForbiddenError,
    SvnNotFoundError,
    SvnRevision,
    SvnUnsupportedServerError,
    build_client,
)
from onyx.indexing.indexing_heartbeat import IndexingHeartbeatInterface
from onyx.utils.logger import setup_logger

T = TypeVar("T")

logger = setup_logger()

# Changed paths shown in one revision document.
MAX_PATHS_IN_REVISION = 200


def _batch(items: Iterable[T], batch_size: int) -> Iterator[list[T]]:
    it = iter(items)
    while True:
        chunk = list(itertools.islice(it, batch_size))
        if not chunk:
            break
        yield chunk


def _decode(content: bytes) -> str:
    try:
        return content.decode("utf-8")
    except UnicodeDecodeError:
        return content.decode("latin-1")


class SvnConnector(LoadConnector, PollConnector, SlimConnector):
    def __init__(
        self,
        repo_url: str,
        batch_size: int = INDEX_BATCH_SIZE,
        access_method: Literal["auto", "webdav", "cli"] = "auto",
        verify_ssl: bool = True,
        include_code_files: bool = True,
        include_history: bool = False,
        history_max_revisions: int = 5000,
        include_paths: str | None = None,
        exclude_paths: str | None = None,
    ) -> None:
        self.repo_url = repo_url.strip().rstrip("/")
        self.batch_size = batch_size
        self.access_method = access_method
        self.verify_ssl = verify_ssl
        self.include_code_files = include_code_files
        self.include_history = include_history
        self.history_max_revisions = max(history_max_revisions, 0)
        self.path_filter = PathFilter(include_paths, exclude_paths)
        self._username: str | None = None
        self._password: str | None = None
        self._client: SvnClient | None = None
        self._has_credentials = False

    @override
    def load_credentials(self, credentials: dict[str, Any]) -> dict[str, Any] | None:
        self._username = (credentials.get("svn_username") or "").strip() or None
        self._password = credentials.get("svn_password") or None
        self._client = build_client(
            self.access_method,
            self.repo_url,
            self._username,
            self._password,
            self.verify_ssl,
        )
        self._has_credentials = True
        return None

    # ---- Access --------------------------------------------------------

    def _connect(self) -> tuple[SvnClient, int]:
        """Check access and return the client with the HEAD revision."""
        if not self._has_credentials or self._client is None:
            raise ConnectorMissingCredentialError("Subversion")
        try:
            return self._client, self._client.connect()
        except SvnUnsupportedServerError:
            if self.access_method != "auto":
                raise
        # The server is not mod_dav_svn: use the `svn` command instead.
        client = build_client(
            "cli", self.repo_url, self._username, self._password, self.verify_ssl
        )
        head = client.connect()
        self._client = client
        return client, head

    # ---- Files ---------------------------------------------------------

    def _file_url(self, path: str) -> str:
        return f"{self.repo_url}/{quote(path)}"

    def _file_ids_and_failures(
        self, client: SvnClient, head: int
    ) -> tuple[list[str], list[tuple[str, str]]]:
        listing = client.list_files(head, self.path_filter.needs_directory)
        paths = [
            f.path
            for f in listing.files
            if self.path_filter.selects(f.path) and is_indexable_path(f.path, f.size)
        ]
        return paths, listing.failed_directories

    def _file_document(self, client: SvnClient, path: str, head: int) -> Document:
        url = self._file_url(path)
        return Document(
            id=url,
            sections=[
                TextSection(link=url, text=_decode(client.read_file(path, head)))
            ],
            source=DocumentSource.SVN,
            semantic_identifier=path,
            doc_updated_at=datetime.now(tz=timezone.utc),
            primary_owners=[],
            metadata={
                "type": "CodeFile",
                "object_type": "File",
                "path": path,
                "revision": str(head),
            },
        )

    def _file_documents(
        self, client: SvnClient, paths: Iterable[str], head: int
    ) -> Iterator[Document | ConnectorFailure]:
        for path in paths:
            try:
                yield self._file_document(client, path, head)
            except SvnNotFoundError:
                # Removed or renamed since the listing.
                continue
            except (SvnAuthError, SvnForbiddenError):
                raise
            except SvnError as e:
                logger.warning("Cannot fetch Subversion file %s: %s", path, e)
                url = self._file_url(path)
                yield ConnectorFailure(
                    failed_document=DocumentFailure(document_id=url, document_link=url),
                    failure_message=f"Cannot fetch file {path}: {e}",
                    exception=e,
                )

    def _fetch_code_files(
        self, client: SvnClient, head: int
    ) -> Iterator[Document | ConnectorFailure]:
        paths, failed = self._file_ids_and_failures(client, head)
        for directory, error in failed:
            url = self._file_url(directory)
            yield ConnectorFailure(
                failed_document=DocumentFailure(document_id=url, document_link=url),
                failure_message=f"Cannot list directory {directory}: {error}",
            )
        yield from self._file_documents(client, paths, head)

    # ---- Revisions -----------------------------------------------------

    def _revision_id(self, number: int) -> str:
        return f"{self.repo_url}#r{number}"

    def _iter_revisions(self, client: SvnClient, head: int) -> Iterator[SvnRevision]:
        """Every revision that touches the folder, newest first."""
        start = head
        while start >= 1:
            page = client.log(start, 1, LOG_PAGE_SIZE)
            if not page:
                return
            yield from page
            start = page[-1].number - 1

    def _scoped_changes(
        self, client: SvnClient, revision: SvnRevision
    ) -> list[tuple[str, str]]:
        """Changed paths inside the folder that the filters select."""
        changes: list[tuple[str, str]] = []
        for action, repository_path in revision.changes:
            relative = client.relative_path(repository_path)
            if relative and self.path_filter.selects(relative):
                changes.append((action, relative))
        return changes

    def _revision_document(
        self, revision: SvnRevision, changes: list[tuple[str, str]]
    ) -> Document:
        number = revision.number
        shown = [f"{a} {p}" for a, p in changes[:MAX_PATHS_IN_REVISION]]
        if len(changes) > MAX_PATHS_IN_REVISION:
            shown.append(f"... and {len(changes) - MAX_PATHS_IN_REVISION} more")
        lines = [f"Revision r{number}"]
        if revision.author:
            lines.append(f"Author: {revision.author}")
        if revision.date:
            lines.append(f"Date: {revision.date.isoformat()}")
        text = "\n".join(lines) + f"\n\n{revision.message}\n\nChanged paths:\n"
        text += "\n".join(shown)
        title = (
            revision.message.strip().splitlines()[0] if revision.message.strip() else ""
        )
        return Document(
            id=self._revision_id(number),
            sections=[TextSection(link=self.repo_url, text=text)],
            source=DocumentSource.SVN,
            semantic_identifier=f"r{number}: {title}" if title else f"r{number}",
            doc_updated_at=revision.date,
            doc_created_at=revision.date,
            primary_owners=(
                [BasicExpertInfo(display_name=revision.author)]
                if revision.author
                else []
            ),
            metadata={"type": "Revision", "revision": str(number)},
        )

    def _revision_documents(
        self, client: SvnClient, revisions: Iterable[SvnRevision]
    ) -> Iterator[Document]:
        for revision in revisions:
            changes = self._scoped_changes(client, revision)
            if changes:
                yield self._revision_document(revision, changes)

    def _limited(self, revisions: Iterator[SvnRevision]) -> Iterator[SvnRevision]:
        if not self.history_max_revisions:
            return revisions
        return itertools.islice(revisions, self.history_max_revisions)

    # ---- Connector interface -------------------------------------------

    @override
    def validate_connector_settings(self) -> None:
        try:
            self._connect()
        except ConnectorMissingCredentialError:
            raise
        except SvnAuthError as e:
            raise CredentialExpiredError(f"Subversion rejected the login: {e}")
        except SvnForbiddenError as e:
            raise InsufficientPermissionsError(
                f"The Subversion user cannot read this URL: {e}"
            )
        except SvnNotFoundError as e:
            raise ConnectorValidationError(f"Repository URL not found: {e}")
        except SvnError as e:
            raise UnexpectedValidationError(str(e))

    def _fetch_all(self) -> Iterator[Document | ConnectorFailure]:
        client, head = self._connect()
        if self.include_code_files:
            yield from self._fetch_code_files(client, head)
        if self.include_history:
            yield from self._revision_documents(
                client, self._limited(self._iter_revisions(client, head))
            )

    def _fetch_window(
        self, start: datetime, end: datetime
    ) -> Iterator[Document | ConnectorFailure]:
        client, head = self._connect()
        revisions: list[SvnRevision] = []
        for revision in self._iter_revisions(client, head):
            if revision.date is not None and revision.date < start:
                break
            if revision.date is None or revision.date <= end:
                revisions.append(revision)
        if self.include_history:
            yield from self._revision_documents(client, revisions)
        if self.include_code_files:
            # Re-read only the files that the window's revisions changed.
            changed = sorted(
                {
                    path
                    for revision in revisions
                    for action, path in self._scoped_changes(client, revision)
                    if action != "D" and is_indexable_path(path, None)
                }
            )
            yield from self._file_documents(client, changed, head)

    def _document_batches(
        self, items: Iterator[Document | ConnectorFailure]
    ) -> GenerateDocumentsOutput:
        documents = (item for item in items if isinstance(item, Document))
        for batch in _batch(documents, self.batch_size):
            yield list(batch)

    @override
    def load_from_state(self) -> GenerateDocumentsOutput:
        return self._document_batches(self._fetch_all())

    @override
    def poll_source(
        self, start: SecondsSinceUnixEpoch, end: SecondsSinceUnixEpoch
    ) -> GenerateDocumentsOutput:
        return self._document_batches(
            self._fetch_window(
                datetime.fromtimestamp(start, tz=timezone.utc),
                datetime.fromtimestamp(end, tz=timezone.utc),
            )
        )

    def _slim_ids(self) -> Iterator[str]:
        client, head = self._connect()
        if self.include_code_files:
            paths, failed = self._file_ids_and_failures(client, head)
            # Pruning deletes what the listing omits, so it must be complete.
            if failed:
                raise UnexpectedValidationError(
                    f"Incomplete Subversion listing: {len(failed)} directories failed."
                )
            for path in paths:
                yield self._file_url(path)
        if self.include_history:
            for revision in self._limited(self._iter_revisions(client, head)):
                if self._scoped_changes(client, revision):
                    yield self._revision_id(revision.number)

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
