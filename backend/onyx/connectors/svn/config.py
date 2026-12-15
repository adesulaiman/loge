from typing import Annotated, Literal

from pydantic import field_validator

from onyx.configs.app_configs import INDEX_BATCH_SIZE
from onyx.connectors.connector_config import ConnectorConfig
from onyx.connectors.field_policy import (
    FieldClass,
    FieldPolicy,
    ScopeExclude,
    ScopeInclude,
    ScopeOrdered,
    ScopeToggle,
)

# Document ids are the repository URL plus a path or a revision number.
_REPO_URL = FieldPolicy(FieldClass.IDENTITY)
_DOCUMENT_TYPE_TOGGLE = FieldPolicy(
    FieldClass.SCOPE, scope=ScopeToggle(widens_when=True)
)


class SvnConnectorConfig(ConnectorConfig):
    repo_url: Annotated[str, _REPO_URL]
    batch_size: Annotated[int, FieldPolicy(FieldClass.COSMETIC)] = INDEX_BATCH_SIZE
    access_method: Annotated[
        Literal["auto", "webdav", "cli"], FieldPolicy(FieldClass.COSMETIC)
    ] = "auto"
    verify_ssl: Annotated[bool, FieldPolicy(FieldClass.COSMETIC)] = True
    include_code_files: Annotated[bool, _DOCUMENT_TYPE_TOGGLE] = True
    include_history: Annotated[bool, _DOCUMENT_TYPE_TOGGLE] = False
    # 0 means every revision.
    history_max_revisions: Annotated[
        int,
        FieldPolicy(
            FieldClass.SCOPE,
            scope=ScopeOrdered(widens_when_larger=True, unbounded=(0,)),
        ),
    ] = 5000
    include_paths: Annotated[
        str | None,
        FieldPolicy(FieldClass.SCOPE, scope=ScopeInclude(empty_means_all=True)),
    ] = None
    exclude_paths: Annotated[
        str | None, FieldPolicy(FieldClass.SCOPE, scope=ScopeExclude())
    ] = None

    @field_validator("repo_url", mode="before")
    @classmethod
    def _strip_url(cls, value: object) -> object:
        return value.strip().rstrip("/") if isinstance(value, str) else value

    @field_validator("include_paths", "exclude_paths", mode="before")
    @classmethod
    def _blank_to_none(cls, value: object) -> object:
        if not isinstance(value, str):
            return value
        return value.strip() or None
