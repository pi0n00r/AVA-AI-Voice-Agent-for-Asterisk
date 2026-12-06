"""Remote-PBX delivery contract for uploaded outbound prompts."""

from __future__ import annotations

import hashlib
import hmac
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlencode, urlsplit, urlunsplit

from dotenv import dotenv_values


MEDIA_ROOT = Path("/mnt/asterisk_media/ai-generated")
_SAFE_FILENAME = re.compile(r"^[A-Za-z0-9_.-]+\.ulaw$", re.IGNORECASE)
_SHA256_HEX = re.compile(r"^[0-9a-f]{64}$")
_LOOPBACK_HOSTS = {"127.0.0.1", "::1", "localhost", "starter_asterisk"}
_PROBE_SCOPE = "probe"
_MAX_PROBE_LIFETIME_SECONDS = 300
_MAX_CONFIGURED_UPLOAD_BYTES = 1024 * 1024 * 1024
# The Engine waits 30 seconds for voicemail playback completion. Leave ten
# seconds for the PBX to fetch and begin HTTP media before that live boundary.
REMOTE_PROMPT_MAX_SECONDS = 20
START_QUALIFICATION_TIMEOUT_SECONDS = 50
START_QUALIFICATION_CLEANUP_RESERVE_SECONDS = 10


class RemoteMediaConfigurationError(ValueError):
    """The selected remote-media mode is incomplete or inconsistent."""


@dataclass(frozen=True)
class MediaConfiguration:
    mode: str
    base_url: str | None
    signing_key: str | None
    upload_max_bytes: int
    revision: str


def _project_env() -> dict[str, str | None]:
    root = (os.getenv("PROJECT_ROOT") or "/app/project").strip() or "/app/project"
    env_path = Path(root) / ".env"
    if not env_path.exists():
        return {}
    try:
        with env_path.open("r", encoding="utf-8") as stream:
            return dict(dotenv_values(stream=stream))
    except (OSError, UnicodeDecodeError) as exc:
        raise RemoteMediaConfigurationError(
            f"Cannot read live project configuration at {env_path}."
        ) from exc


def setting(name: str, default: str = "", *, live: bool = True) -> str:
    """Read live project config first, unless a startup snapshot is required."""
    value = _project_env().get(name) if live else None
    if value is None:
        value = os.getenv(name)
    return str(value if value is not None else default).strip()


def asterisk_is_remote() -> bool:
    return _media_mode(_project_env()) != "local"


def remote_media_mode() -> str:
    """Return local, shared, http, or unconfigured for the current topology."""
    return _media_mode(_project_env())


def _media_mode(values: dict[str, str | None]) -> str:
    raw_mode = values.get("AAVA_REMOTE_MEDIA_MODE")
    if raw_mode is None:
        raw_mode = os.getenv("AAVA_REMOTE_MEDIA_MODE", "")
    mode = str(raw_mode or "").strip().lower()
    if mode not in {"", "local", "shared", "http"}:
        raise RemoteMediaConfigurationError(
            "AAVA_REMOTE_MEDIA_MODE must be 'local', 'shared', or 'http'."
        )
    if mode:
        return mode
    host = str(os.getenv("ASTERISK_HOST", "127.0.0.1")).strip().strip("[]").lower()
    return "unconfigured" if host not in _LOOPBACK_HOSTS else "local"


def validate_filename(filename: str) -> str:
    name = str(filename or "")
    if not _SAFE_FILENAME.fullmatch(name) or Path(name).name != name or ".." in name:
        raise ValueError("Invalid outbound media filename")
    return name


def media_path(filename: str) -> Path:
    return MEDIA_ROOT / validate_filename(filename)


def upload_max_bytes() -> int:
    raw_value = setting("AAVA_VM_UPLOAD_MAX_BYTES", "12582912")
    try:
        value = int(raw_value)
    except (TypeError, ValueError) as exc:
        raise RemoteMediaConfigurationError(
            "AAVA_VM_UPLOAD_MAX_BYTES must be a positive integer."
        ) from exc
    if value < 1 or value > _MAX_CONFIGURED_UPLOAD_BYTES:
        raise RemoteMediaConfigurationError(
            "AAVA_VM_UPLOAD_MAX_BYTES must be between 1 and 1073741824 bytes."
        )
    return value


def remote_prompt_max_bytes() -> int:
    return REMOTE_PROMPT_MAX_SECONDS * 8000


def media_configuration_revision() -> str:
    """Return a non-secret revision for the live prompt-delivery contract."""
    return media_configuration_snapshot().revision


def media_configuration_snapshot() -> MediaConfiguration:
    """Read one coherent media-delivery contract from the live project config."""
    values = _project_env()
    mode = _media_mode(values)
    raw_limit = values.get("AAVA_VM_UPLOAD_MAX_BYTES")
    if raw_limit is None:
        raw_limit = os.getenv("AAVA_VM_UPLOAD_MAX_BYTES", "12582912")
    try:
        max_bytes = int(str(raw_limit).strip())
    except (TypeError, ValueError) as exc:
        raise RemoteMediaConfigurationError(
            "AAVA_VM_UPLOAD_MAX_BYTES must be a positive integer."
        ) from exc
    if max_bytes < 1 or max_bytes > _MAX_CONFIGURED_UPLOAD_BYTES:
        raise RemoteMediaConfigurationError(
            "AAVA_VM_UPLOAD_MAX_BYTES must be between 1 and 1073741824 bytes."
        )

    base: str | None = None
    key: str | None = None
    revision_values = [mode, str(REMOTE_PROMPT_MAX_SECONDS)]
    if mode == "http":
        raw_base = values.get("AAVA_PBX_MEDIA_BASE_URL")
        if raw_base is None:
            raw_base = os.getenv("AAVA_PBX_MEDIA_BASE_URL", "")
        raw_key = values.get("AAVA_PBX_MEDIA_SIGNING_KEY")
        if raw_key is None:
            raw_key = os.getenv("AAVA_PBX_MEDIA_SIGNING_KEY", "")
        base, key = _normalize_http_configuration(
            str(raw_base or "").strip(), str(raw_key or "").strip()
        )
        revision_values.extend(
            [
                base,
                hashlib.sha256(key.encode("utf-8")).hexdigest(),
                str(max_bytes),
            ]
        )
    revision = hashlib.sha256(
        "\n".join(revision_values).encode("utf-8")
    ).hexdigest()
    return MediaConfiguration(mode, base, key, max_bytes, revision)


def _normalize_http_configuration(raw_base: str, key: str) -> tuple[str, str]:
    if not raw_base:
        raise RemoteMediaConfigurationError(
            "AAVA_PBX_MEDIA_BASE_URL is required when AAVA_REMOTE_MEDIA_MODE=http."
        )
    if len(key) < 32:
        raise RemoteMediaConfigurationError(
            "AAVA_PBX_MEDIA_SIGNING_KEY must contain at least 32 characters."
        )

    try:
        parsed = urlsplit(raw_base)
        # Accessing port performs urllib's numeric/range validation.
        parsed.port
    except ValueError as exc:
        raise RemoteMediaConfigurationError(
            "AAVA_PBX_MEDIA_BASE_URL must be a valid absolute http(s) URL."
        ) from exc
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise RemoteMediaConfigurationError(
            "AAVA_PBX_MEDIA_BASE_URL must be an absolute http(s) URL."
        )
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise RemoteMediaConfigurationError(
            "AAVA_PBX_MEDIA_BASE_URL must not contain credentials, query text, or a fragment."
        )
    path = parsed.path.rstrip("/")
    if not path:
        raise RemoteMediaConfigurationError(
            "AAVA_PBX_MEDIA_BASE_URL must include the media endpoint path."
        )
    base = urlunsplit((parsed.scheme, parsed.netloc, path, "", ""))
    return base, key


def _http_configuration(
    configuration: MediaConfiguration | None = None,
) -> tuple[str, str]:
    snapshot = configuration or media_configuration_snapshot()
    if snapshot.mode != "http" or not snapshot.base_url or not snapshot.signing_key:
        raise RemoteMediaConfigurationError(
            "HTTP remote media delivery is not configured."
        )
    return snapshot.base_url, snapshot.signing_key


def signature_for(
    filename: str,
    *,
    expires: int | None = None,
    scope: str | None = None,
    configuration: MediaConfiguration | None = None,
) -> str:
    name = validate_filename(filename)
    _base, key = _http_configuration(configuration)
    if expires is None and scope is None:
        payload = name
    elif expires is not None and scope == _PROBE_SCOPE:
        payload = f"{scope}\n{int(expires)}\n{name}"
    else:
        raise ValueError("Invalid media signature scope")
    return hmac.new(
        key.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256
    ).hexdigest()


def signature_matches(
    filename: str,
    supplied: str,
    *,
    expires: int | str | None = None,
    scope: str | None = None,
    configuration: MediaConfiguration | None = None,
) -> bool:
    candidate = str(supplied or "")
    if not _SHA256_HEX.fullmatch(candidate):
        return False
    try:
        parsed_expires = int(expires) if expires is not None else None
        if parsed_expires is not None or scope is not None:
            now = int(time.time())
            if (
                scope != _PROBE_SCOPE
                or parsed_expires is None
                or parsed_expires < now
                or parsed_expires > now + _MAX_PROBE_LIFETIME_SECONDS
            ):
                return False
        expected = signature_for(
            filename,
            expires=parsed_expires,
            scope=scope,
            configuration=configuration,
        )
    except (RemoteMediaConfigurationError, TypeError, ValueError):
        return False
    return hmac.compare_digest(expected, candidate)


def probe_media_uri_for_filename(
    filename: str,
    *,
    lifetime_seconds: int = 120,
    configuration: MediaConfiguration | None = None,
) -> str:
    """Build a short-lived URI used only by the no-call PBX playback probe."""
    name = validate_filename(filename)
    base, key = _http_configuration(configuration)
    lifetime = max(1, min(int(lifetime_seconds), _MAX_PROBE_LIFETIME_SECONDS))
    expires = int(time.time()) + lifetime
    payload = f"{_PROBE_SCOPE}\n{expires}\n{name}"
    signature = hmac.new(
        key.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    query = urlencode(
        {
            "scope": _PROBE_SCOPE,
            "expires": str(expires),
            "signature": signature,
        }
    )
    return f"sound:{base}/{quote(name, safe='')}?{query}"


def media_delivery_for_filename(
    filename: str, *, configuration: MediaConfiguration | None = None
) -> tuple[str, str]:
    """Build an Asterisk URI and return the mode used to build it."""
    name = validate_filename(filename)
    snapshot = configuration or media_configuration_snapshot()
    mode = snapshot.mode
    if mode in {"local", "shared"}:
        return f"sound:ai-generated/{name[:-5]}", mode
    if mode == "http":
        base, key = _http_configuration(snapshot)
        signature = hmac.new(
            key.encode("utf-8"), name.encode("utf-8"), hashlib.sha256
        ).hexdigest()
        return f"sound:{base}/{quote(name, safe='')}?signature={signature}", mode
    raise RemoteMediaConfigurationError(
        "Remote PBX media delivery is not configured. Set AAVA_REMOTE_MEDIA_MODE "
        "to 'shared' or 'http' before uploading or starting a campaign."
    )


def media_uri_for_filename(filename: str) -> str:
    """Build the Asterisk URI matching the configured delivery topology."""
    uri, _mode = media_delivery_for_filename(filename)
    return uri


def signed_filename_from_uri(
    media_uri: str,
    *,
    allow_probe: bool = True,
    configuration: MediaConfiguration | None = None,
) -> str | None:
    """Return the local filename when *media_uri* is one of our signed URLs."""
    uri = str(media_uri or "").strip()
    if not uri.startswith("sound:"):
        return None
    try:
        snapshot = configuration or media_configuration_snapshot()
        base, _key = _http_configuration(snapshot)
    except RemoteMediaConfigurationError:
        return None
    try:
        parsed = urlsplit(uri[6:])
    except ValueError:
        return None
    if not uri_targets_media_endpoint(uri, configuration=snapshot):
        return None
    configured = urlsplit(base)
    suffix = parsed.path[len(configured.path.rstrip("/") + "/") :]
    if "/" in suffix:
        return None
    name = unquote(suffix)
    query = parse_qs(parsed.query, keep_blank_values=True)
    probe_signature = set(query) != {"signature"}
    allowed = {"signature"} if not probe_signature else {
        "signature", "scope", "expires"
    }
    if set(query) != allowed or any(len(values) != 1 for values in query.values()):
        return None
    if probe_signature and not allow_probe:
        return None
    if not signature_matches(
        name,
        query["signature"][0],
        expires=query.get("expires", [None])[0],
        scope=query.get("scope", [None])[0],
        configuration=snapshot,
    ):
        return None
    return validate_filename(name)


def uri_targets_media_endpoint(
    media_uri: str, *, configuration: MediaConfiguration | None = None
) -> bool:
    """Return whether a sound URI points at Ava's configured media endpoint."""
    uri = str(media_uri or "").strip()
    if not uri.startswith("sound:"):
        return False
    try:
        base, _key = _http_configuration(configuration)
    except RemoteMediaConfigurationError:
        return False
    try:
        parsed = urlsplit(uri[6:])
        configured = urlsplit(base)
    except ValueError:
        return False
    return (
        parsed.scheme == configured.scheme
        and parsed.netloc == configured.netloc
        and parsed.path.startswith(configured.path.rstrip("/") + "/")
    )


def looks_like_ava_media_uri(media_uri: str) -> bool:
    """Recognize an Ava-managed URI even when its saved origin is now stale."""
    uri = str(media_uri or "").strip()
    if not uri.startswith(("sound:http://", "sound:https://")):
        return False
    try:
        parsed = urlsplit(uri[6:])
    except ValueError:
        return False
    if "/api/pbx-media/" not in parsed.path:
        return False
    name = unquote(parsed.path.rsplit("/", 1)[-1])
    try:
        validate_filename(name)
    except ValueError:
        return False
    query = parse_qs(parsed.query, keep_blank_values=True)
    return "signature" in query
