from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock
from uuid import uuid4

from onyx.db.models import PersonalAccessToken
from onyx.db.pat import revoke_all_user_pats


def _pat(expires_at: datetime | None) -> PersonalAccessToken:
    pat = PersonalAccessToken()
    pat.expires_at = expires_at
    pat.is_revoked = False
    return pat


def test_revoke_all_user_pats_expires_each_token() -> None:
    pats = [_pat(None), _pat(datetime.now(timezone.utc) + timedelta(days=5))]
    session = MagicMock()
    session.scalars.return_value.all.return_value = pats

    count = revoke_all_user_pats(session, uuid4())

    assert count == 2
    assert all(p.is_revoked for p in pats)
    assert all(
        p.expires_at is not None and p.expires_at <= datetime.now(timezone.utc)
        for p in pats
    )


def test_revoke_all_user_pats_none_active() -> None:
    session = MagicMock()
    session.scalars.return_value.all.return_value = []

    assert revoke_all_user_pats(session, uuid4()) == 0
