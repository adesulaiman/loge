from typing import Annotated, Any, Literal

from pydantic import field_validator

from onyx.configs.app_configs import INDEX_BATCH_SIZE
from onyx.connectors.connector_config import ConnectorConfig
from onyx.connectors.field_policy import (
    FieldClass,
    FieldPolicy,
    ScopeOpaque,
    ScopeToggle,
)

_DOCUMENT_TYPE_TOGGLE = FieldPolicy(
    FieldClass.SCOPE, scope=ScopeToggle(widens_when=True)
)
# Journals change the text of an issue document.
_BEHAVIOR = FieldPolicy(FieldClass.BEHAVIOR)


class RedmineConnectorConfig(ConnectorConfig):
    # Project identifier or numeric id. Blank means every visible project.
    project: Annotated[
        str | None, FieldPolicy(FieldClass.SCOPE, scope=ScopeOpaque())
    ] = None
    batch_size: Annotated[int, FieldPolicy(FieldClass.COSMETIC)] = INDEX_BATCH_SIZE
    status_filter: Annotated[
        Literal["all", "open", "closed"],
        FieldPolicy(FieldClass.SCOPE, scope=ScopeOpaque()),
    ] = "all"
    include_issues: Annotated[bool, _DOCUMENT_TYPE_TOGGLE] = True
    include_wiki: Annotated[bool, _DOCUMENT_TYPE_TOGGLE] = False
    include_comments: Annotated[bool, _BEHAVIOR] = True

    @field_validator("project", mode="before")
    @classmethod
    def _strip_blank_to_none(cls, value: Any) -> Any:
        if not isinstance(value, str):
            return value
        return value.strip() or None

    @field_validator("status_filter", mode="before")
    @classmethod
    def _normalize_status_filter(cls, value: Any) -> Any:
        if value is None or value == "":
            return "all"
        if isinstance(value, str):
            return value.strip().lower()
        return value
