from fastapi import Request

from onyx.auth.pat import generate_pat, get_hashed_pat_from_request, hash_pat
from onyx.auth.utils import extract_tenant_from_auth_header


def _request(token: str) -> Request:
    return Request(
        {"type": "http", "headers": [(b"authorization", f"Bearer {token}".encode())]}
    )


def test_new_tokens_use_loge_prefix() -> None:
    assert generate_pat().startswith("loge_pat_")


def test_new_and_old_prefixes_authenticate() -> None:
    for token in ("loge_pat_secret", "onyx_pat_secret"):
        assert get_hashed_pat_from_request(_request(token)) == hash_pat(token)


def test_tenant_is_read_from_both_prefixes() -> None:
    for token in ("loge_pat_tenant.secret", "onyx_pat_tenant.secret"):
        assert extract_tenant_from_auth_header(_request(token)) == "tenant"


def test_unknown_prefix_is_rejected() -> None:
    assert get_hashed_pat_from_request(_request("other_pat_secret")) is None
