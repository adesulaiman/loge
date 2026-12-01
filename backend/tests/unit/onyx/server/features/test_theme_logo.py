import io
from unittest.mock import MagicMock, patch

import pytest
from fastapi import UploadFile
from starlette.datastructures import Headers

from onyx.error_handling.exceptions import OnyxError
from onyx.server.features.theme import api
from onyx.server.features.theme.store import (
    THEME_LOGO_FILE_ID,
    THEME_OWNER_LOGO_FILE_ID,
)


def _upload(content_type: str, size: int = 10) -> UploadFile:
    return UploadFile(
        file=io.BytesIO(b"x" * size),
        filename="logo",
        headers=Headers({"content-type": content_type}),
    )


def test_owner_logo_does_not_replace_app_logo() -> None:
    file_store = MagicMock()
    with patch.object(api, "get_default_file_store", return_value=file_store):
        api.put_theme_owner_logo(_upload("image/png"), MagicMock())

    assert file_store.save_file.call_args.kwargs["file_id"] == THEME_OWNER_LOGO_FILE_ID
    assert THEME_OWNER_LOGO_FILE_ID != THEME_LOGO_FILE_ID


@pytest.mark.parametrize(
    "upload",
    [_upload("image/svg+xml"), _upload("image/png", api.MAX_LOGO_BYTES + 1)],
)
def test_owner_logo_rejects_unsafe_upload(upload: UploadFile) -> None:
    file_store = MagicMock()
    with patch.object(api, "get_default_file_store", return_value=file_store):
        with pytest.raises(OnyxError):
            api.put_theme_owner_logo(upload, MagicMock())

    file_store.save_file.assert_not_called()
