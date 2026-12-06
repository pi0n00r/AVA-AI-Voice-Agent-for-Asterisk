"""Token-checked media fetch used by a remote Asterisk host."""

import logging
import os
import stat
from urllib.parse import unquote_plus

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import Response

from services import remote_pbx_media


router = APIRouter(prefix="/api/pbx-media", include_in_schema=False)


def _redact_media_signature_target(target: str) -> str:
    path, separator, query = target.partition("?")
    if not separator:
        return target
    redacted_parts = []
    for part in query.split("&"):
        raw_key, equals, _raw_value = part.partition("=")
        try:
            is_signature = unquote_plus(raw_key).lower() == "signature"
        except ValueError:
            is_signature = False
        redacted_parts.append(
            f"{raw_key}=[REDACTED]" if is_signature else part
        )
    return f"{path}?{'&'.join(redacted_parts)}"


class _MediaSignatureAccessLogFilter(logging.Filter):
    """Keep the signed media credential out of Uvicorn request targets."""

    installed_marker = "aava-media-signature-redaction"

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if not isinstance(args, tuple) or len(args) < 3:
            return True
        target = args[2]
        if not isinstance(target, str) or "/api/pbx-media/" not in target:
            return True
        redacted = _redact_media_signature_target(target)
        if redacted != target:
            updated = list(args)
            updated[2] = redacted
            record.args = tuple(updated)
        return True


def _install_access_log_filter() -> None:
    access_logger = logging.getLogger("uvicorn.access")
    if any(
        getattr(item, "installed_marker", None)
        == _MediaSignatureAccessLogFilter.installed_marker
        for item in access_logger.filters
    ):
        return
    access_logger.addFilter(_MediaSignatureAccessLogFilter())


_install_access_log_filter()


def _open_regular_media(path) -> int:
    descriptor: int | None = None
    try:
        flags = (
            os.O_RDONLY
            | getattr(os, "O_CLOEXEC", 0)
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_NONBLOCK", 0)
        )
        descriptor = os.open(path, flags)
        opened = os.fstat(descriptor)
        linked = os.stat(path, follow_symlinks=False)
        if (
            not stat.S_ISREG(opened.st_mode)
            or not stat.S_ISREG(linked.st_mode)
            or (opened.st_dev, opened.st_ino) != (linked.st_dev, linked.st_ino)
        ):
            raise OSError("media path is not the opened regular file")
        return descriptor
    except OSError:
        if descriptor is not None:
            os.close(descriptor)
        raise


@router.get("/{filename}")
def fetch_outbound_media(
    filename: str,
    request: Request,
    signature: str = Query(...),
    scope: str | None = Query(None),
    expires: int | None = Query(None),
):
    try:
        configuration = remote_pbx_media.media_configuration_snapshot()
        mode = configuration.mode
    except remote_pbx_media.RemoteMediaConfigurationError:
        mode = "unconfigured"
        configuration = None
    if mode != "http":
        raise HTTPException(status_code=404, detail="Remote media serving is disabled")
    query_items = request.query_params.multi_items()
    query_keys = [key for key, _value in query_items]
    expected_keys = {"signature"} if scope is None and expires is None else {
        "signature", "scope", "expires"
    }
    if (
        set(query_keys) != expected_keys
        or any(query_keys.count(key) != 1 for key in expected_keys)
        or not remote_pbx_media.signature_matches(
            filename,
            signature,
            expires=expires,
            scope=scope,
            configuration=configuration,
        )
    ):
        raise HTTPException(status_code=404, detail="Media file not found")
    try:
        path = remote_pbx_media.media_path(filename)
    except ValueError:
        raise HTTPException(status_code=404, detail="Media file not found")
    try:
        root = remote_pbx_media.MEDIA_ROOT.resolve(strict=True)
        if path.is_symlink() or path.parent.resolve(strict=True) != root:
            raise OSError("media path is not a direct regular file")
        max_bytes = configuration.upload_max_bytes
        descriptor = _open_regular_media(path)
        with os.fdopen(descriptor, "rb", closefd=True) as handle:
            chunks = []
            total = 0
            while total <= max_bytes:
                chunk = handle.read(min(64 * 1024, max_bytes + 1 - total))
                if not chunk:
                    break
                chunks.append(chunk)
                total += len(chunk)
            content = b"".join(chunks)
    except OSError:
        raise HTTPException(status_code=404, detail="Media file not found")
    except (ValueError, remote_pbx_media.RemoteMediaConfigurationError):
        raise HTTPException(status_code=404, detail="Media file not found")
    if len(content) > max_bytes:
        raise HTTPException(status_code=413, detail="Media file is too large")
    return Response(
        content=content,
        media_type="audio/basic",
        # Campaign Start is a live PBX-to-Ava route check. Asterisk may retain
        # the bytes, but it must revalidate this origin before replaying them.
        headers={"Cache-Control": "no-cache, must-revalidate"},
    )
