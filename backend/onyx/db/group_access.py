"""Group read access to connectors.

A data-access group of a PRIVATE connector may read its documents. Search
compares ``group:<name>`` entries on the document and on the user, so every
change to the links or to a group name must re-sync the affected documents.
"""

from collections.abc import Collection
from datetime import datetime, timezone
from uuid import UUID

from sqlalchemy import and_, delete, select, tuple_, update
from sqlalchemy.orm import Session, selectinload

from onyx.db.enums import AccessType, ConnectorCredentialPairStatus
from onyx.db.models import (
    ConnectorCredentialPair,
    Document,
    DocumentByConnectorCredentialPair,
    User__UserGroup,
    UserGroup,
    UserGroup__CCPairDataAccess,
)
from onyx.db.user_group import (
    assert_group_config_is_editable,
    assert_not_shared_with_default_group,
)
from onyx.error_handling.error_codes import OnyxErrorCode
from onyx.error_handling.exceptions import OnyxError

_ASSIGNABLE_ACCESS_TYPES = (AccessType.PUBLIC, AccessType.PRIVATE)


def fetch_group_names_for_user(db_session: Session, user_id: UUID) -> list[str]:
    stmt = (
        select(UserGroup.name)
        .join(User__UserGroup, User__UserGroup.user_group_id == UserGroup.id)
        .where(
            User__UserGroup.user_id == user_id,
            UserGroup.is_up_for_deletion.is_(False),
        )
    )
    return list(db_session.scalars(stmt).all())


def fetch_group_names_for_documents(
    db_session: Session, document_ids: list[str]
) -> dict[str, set[str]]:
    """Maps each document to the data-access groups of its PRIVATE connectors."""
    stmt = (
        select(DocumentByConnectorCredentialPair.id, UserGroup.name)
        .join(
            ConnectorCredentialPair,
            and_(
                DocumentByConnectorCredentialPair.connector_id
                == ConnectorCredentialPair.connector_id,
                DocumentByConnectorCredentialPair.credential_id
                == ConnectorCredentialPair.credential_id,
            ),
        )
        .join(
            UserGroup__CCPairDataAccess,
            UserGroup__CCPairDataAccess.cc_pair_id == ConnectorCredentialPair.id,
        )
        .join(UserGroup, UserGroup.id == UserGroup__CCPairDataAccess.user_group_id)
        .where(
            DocumentByConnectorCredentialPair.id.in_(document_ids),
            ConnectorCredentialPair.access_type == AccessType.PRIVATE,
            ConnectorCredentialPair.status != ConnectorCredentialPairStatus.DELETING,
            UserGroup.is_up_for_deletion.is_(False),
        )
    )
    group_names: dict[str, set[str]] = {}
    for document_id, name in db_session.execute(stmt).tuples():
        group_names.setdefault(document_id, set()).add(name)
    return group_names


def fetch_data_access_cc_pairs(
    db_session: Session, group_id: int
) -> list[ConnectorCredentialPair]:
    stmt = (
        select(ConnectorCredentialPair)
        .join(
            UserGroup__CCPairDataAccess,
            UserGroup__CCPairDataAccess.cc_pair_id == ConnectorCredentialPair.id,
        )
        .where(UserGroup__CCPairDataAccess.user_group_id == group_id)
        .options(
            selectinload(ConnectorCredentialPair.connector),
            selectinload(ConnectorCredentialPair.credential),
        )
        .order_by(ConnectorCredentialPair.name)
    )
    return list(db_session.scalars(stmt).all())


def _data_access_cc_pair_ids(db_session: Session, group_id: int) -> set[int]:
    return set(
        db_session.scalars(
            select(UserGroup__CCPairDataAccess.cc_pair_id).where(
                UserGroup__CCPairDataAccess.user_group_id == group_id
            )
        ).all()
    )


def _mark_cc_pair_documents_modified__no_commit(
    db_session: Session, cc_pair_ids: Collection[int]
) -> None:
    if not cc_pair_ids:
        return
    document_ids = select(DocumentByConnectorCredentialPair.id).where(
        tuple_(
            DocumentByConnectorCredentialPair.connector_id,
            DocumentByConnectorCredentialPair.credential_id,
        ).in_(
            select(
                ConnectorCredentialPair.connector_id,
                ConnectorCredentialPair.credential_id,
            ).where(ConnectorCredentialPair.id.in_(cc_pair_ids))
        )
    )
    db_session.execute(
        update(Document)
        .where(Document.id.in_(document_ids))
        .values(last_modified=datetime.now(timezone.utc))
    )


def mark_group_documents_modified__no_commit(
    db_session: Session, group_id: int
) -> None:
    _mark_cc_pair_documents_modified__no_commit(
        db_session, _data_access_cc_pair_ids(db_session, group_id)
    )


def set_group_data_access__no_commit(
    db_session: Session, group_id: int, cc_pair_ids: Collection[int]
) -> None:
    """Replaces the connectors the group may read.

    An added connector becomes PRIVATE. A removed connector stays PRIVATE, so a
    change here never makes documents public.
    """
    current = _data_access_cc_pair_ids(db_session, group_id)
    wanted = set(cc_pair_ids)
    added = wanted - current
    removed = current - wanted
    if not added and not removed:
        return

    assert_group_config_is_editable(db_session, group_id, "share connectors with")
    assert_not_shared_with_default_group(db_session, [group_id])

    if added:
        pairs = db_session.scalars(
            select(ConnectorCredentialPair).where(ConnectorCredentialPair.id.in_(added))
        ).all()
        invalid = added - {
            pair.id
            for pair in pairs
            if pair.access_type in _ASSIGNABLE_ACCESS_TYPES
            and pair.status != ConnectorCredentialPairStatus.DELETING
        }
        if invalid:
            raise OnyxError(
                OnyxErrorCode.INVALID_INPUT,
                f"Connector(s) cannot be restricted to a group: {sorted(invalid)}",
            )
        for pair in pairs:
            pair.access_type = AccessType.PRIVATE
            db_session.add(
                UserGroup__CCPairDataAccess(user_group_id=group_id, cc_pair_id=pair.id)
            )

    if removed:
        db_session.execute(
            delete(UserGroup__CCPairDataAccess).where(
                UserGroup__CCPairDataAccess.user_group_id == group_id,
                UserGroup__CCPairDataAccess.cc_pair_id.in_(removed),
            )
        )

    db_session.flush()
    _mark_cc_pair_documents_modified__no_commit(db_session, added | removed)
