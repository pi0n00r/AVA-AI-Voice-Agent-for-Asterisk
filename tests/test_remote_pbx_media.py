import asyncio
import importlib.util
import json
import logging
import os
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

if importlib.util.find_spec("fastapi") is None:
    pytest.skip("fastapi not installed; remote PBX media tests skipped", allow_module_level=True)

from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient

from admin_ui.backend.api import outbound, pbx_media
from services import remote_pbx_media


@pytest.fixture
def media_env(tmp_path, monkeypatch):
    monkeypatch.setattr(remote_pbx_media, "MEDIA_ROOT", tmp_path / "media")
    monkeypatch.setenv("PROJECT_ROOT", str(tmp_path))
    monkeypatch.setenv("AAVA_VM_UPLOAD_MAX_BYTES", "12582912")
    for name in (
        "AAVA_REMOTE_MEDIA_MODE",
        "AAVA_PBX_MEDIA_BASE_URL",
        "AAVA_PBX_MEDIA_SIGNING_KEY",
    ):
        monkeypatch.delenv(name, raising=False)
    return tmp_path / "media"


@pytest.fixture(autouse=True)
def probe_cleanup_state():
    outbound._pending_probe_cleanup.clear()
    yield
    outbound._pending_probe_cleanup.clear()


def test_same_host_upload_keeps_asterisk_local_sound_uri(media_env, monkeypatch):
    monkeypatch.setenv("ASTERISK_HOST", "127.0.0.1")
    assert remote_pbx_media.remote_media_mode() == "local"
    assert (
        remote_pbx_media.media_uri_for_filename("outbound-consent-fixture.ulaw")
        == "sound:ai-generated/outbound-consent-fixture"
    )


def test_remote_upload_requires_explicit_delivery_mode(media_env, monkeypatch):
    monkeypatch.setenv("ASTERISK_HOST", "pbx.example.invalid")
    with pytest.raises(remote_pbx_media.RemoteMediaConfigurationError, match="not configured"):
        remote_pbx_media.media_uri_for_filename("outbound-consent-fixture.ulaw")


def test_remote_shared_mode_preserves_pbx_sound_uri(media_env, monkeypatch):
    monkeypatch.setenv("ASTERISK_HOST", "pbx.example.invalid")
    monkeypatch.setenv("AAVA_REMOTE_MEDIA_MODE", "shared")
    assert (
        remote_pbx_media.media_uri_for_filename("outbound-vm-fixture.ulaw")
        == "sound:ai-generated/outbound-vm-fixture"
    )


def test_explicit_media_mode_overrides_ari_hostname_topology(media_env, monkeypatch):
    monkeypatch.setenv("ASTERISK_HOST", "127.0.0.1")
    monkeypatch.setenv("AAVA_REMOTE_MEDIA_MODE", "http")
    assert remote_pbx_media.asterisk_is_remote() is True
    assert remote_pbx_media.remote_media_mode() == "http"

    monkeypatch.setenv("ASTERISK_HOST", "192.0.2.10")
    monkeypatch.setenv("AAVA_REMOTE_MEDIA_MODE", "local")
    assert remote_pbx_media.asterisk_is_remote() is False
    assert remote_pbx_media.remote_media_mode() == "local"


def test_probe_uses_admin_startup_ari_snapshot_not_unsaved_runtime_switch(
    media_env, monkeypatch
):
    (media_env.parent / ".env").write_text(
        "ASTERISK_HOST=pbx-b.example.invalid\n"
        "ASTERISK_ARI_PORT=9999\n"
        "ASTERISK_ARI_USERNAME=pbx-b\n"
        "ASTERISK_ARI_PASSWORD=pbx-b-secret\n"
    )
    monkeypatch.setenv("ASTERISK_HOST", "pbx-a.example.invalid")
    monkeypatch.setenv("ASTERISK_ARI_PORT", "8088")
    monkeypatch.setenv("ASTERISK_ARI_SCHEME", "http")
    monkeypatch.setenv("ASTERISK_ARI_USERNAME", "pbx-a")
    monkeypatch.setenv("ASTERISK_ARI_PASSWORD", "pbx-a-secret")

    snapshot = outbound._ari_connection_snapshot()

    assert snapshot["base_url"] == "http://pbx-a.example.invalid:8088/ari"
    assert snapshot["username"] == "pbx-a"


def test_probe_and_engine_share_remote_https_ari_binding(media_env, monkeypatch):
    from src.config.security import inject_asterisk_credentials

    monkeypatch.setenv("ASTERISK_HOST", "pbx.example.invalid")
    monkeypatch.setenv("ASTERISK_ARI_PORT", "9443")
    monkeypatch.setenv("ASTERISK_ARI_SCHEME", "https")
    monkeypatch.setenv("ASTERISK_ARI_SSL_VERIFY", "false")
    monkeypatch.setenv("ASTERISK_ARI_USERNAME", "fixture-user")
    monkeypatch.setenv("ASTERISK_ARI_PASSWORD", "fixture-password")
    engine_config = {"asterisk": {"app_name": "fixture"}}

    inject_asterisk_credentials(engine_config)
    snapshot = outbound._ari_connection_snapshot()

    assert snapshot["base_url"] == (
        f"{engine_config['asterisk']['scheme']}://"
        f"{engine_config['asterisk']['host']}:"
        f"{engine_config['asterisk']['port']}/ari"
    )
    assert snapshot["ssl_verify"] is engine_config["asterisk"]["ssl_verify"]
    assert snapshot["username"] == engine_config["asterisk"]["username"]
    assert snapshot["password"] == engine_config["asterisk"]["password"]


def test_probe_and_engine_share_default_host_when_yaml_names_remote_host(
    media_env, monkeypatch
):
    from src.config.security import inject_asterisk_credentials

    for name in (
        "ASTERISK_HOST",
        "ASTERISK_ARI_PORT",
        "ASTERISK_ARI_SCHEME",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ASTERISK_ARI_USERNAME", "fixture-user")
    monkeypatch.setenv("ASTERISK_ARI_PASSWORD", "fixture-password")
    engine_config = {
        "asterisk": {
            "host": "yaml-pbx.example.invalid",
            "username": "yaml-user",
            "password": "yaml-secret",
        }
    }

    inject_asterisk_credentials(engine_config)
    snapshot = outbound._ari_connection_snapshot()

    assert engine_config["asterisk"]["host"] == "127.0.0.1"
    assert snapshot["base_url"] == "http://127.0.0.1:8088/ari"


@pytest.mark.asyncio
async def test_http_mode_serves_only_the_exact_signed_file(media_env, monkeypatch):
    monkeypatch.setenv("ASTERISK_HOST", "pbx.example.invalid")
    monkeypatch.setenv("AAVA_REMOTE_MEDIA_MODE", "http")
    monkeypatch.setenv("AAVA_PBX_MEDIA_BASE_URL", "http://ava.example.invalid:3003/api/pbx-media")
    monkeypatch.setenv("AAVA_PBX_MEDIA_SIGNING_KEY", "fixture-signing-key-with-at-least-32-bytes")
    media_env.mkdir()
    (media_env / "outbound-consent-fixture.ulaw").write_bytes(b"prompt")

    uri = remote_pbx_media.media_uri_for_filename("outbound-consent-fixture.ulaw")
    parsed = urlsplit(uri[6:])
    signature = parse_qs(parsed.query)["signature"][0]
    assert remote_pbx_media.signed_filename_from_uri(uri) == "outbound-consent-fixture.ulaw"
    assert "fixture-signing-key" not in uri

    app = FastAPI()
    app.include_router(pbx_media.router)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://ava.example.invalid") as client:
        response = await client.get(f"{parsed.path}?signature={signature}")
        assert response.status_code == 200
        assert response.content == b"prompt"
        assert response.headers["content-type"].startswith("audio/basic")
        assert response.headers["cache-control"] == "no-cache, must-revalidate"
        denied = await client.get(f"{parsed.path}?signature={'0' * 64}")
        assert denied.status_code == 404
        non_ascii = await client.get(f"{parsed.path}?signature={'a' * 63}%C3%A9")
        assert non_ascii.status_code == 404
        duplicate = await client.get(
            f"{parsed.path}?signature={signature}&%73ignature={signature}"
        )
        assert duplicate.status_code == 404

        symlink_name = "outbound-consent-alias.ulaw"
        (media_env / symlink_name).symlink_to(media_env / "outbound-consent-fixture.ulaw")
        symlink_uri = remote_pbx_media.media_uri_for_filename(symlink_name)
        symlink_url = urlsplit(symlink_uri[6:])
        symlink_denied = await client.get(f"{symlink_url.path}?{symlink_url.query}")
        assert symlink_denied.status_code == 404

        default_name = "aava-consent-default.ulaw"
        (media_env / default_name).write_bytes(b"default")
        default_url = urlsplit(remote_pbx_media.media_uri_for_filename(default_name)[6:])
        default_response = await client.get(f"{default_url.path}?{default_url.query}")
        assert default_response.status_code == 200
        assert default_response.headers["cache-control"] == "no-cache, must-revalidate"


@pytest.mark.asyncio
async def test_real_admin_app_serves_valid_signed_media_without_ui_jwt(
    media_env, monkeypatch, tmp_path
):
    import auth
    import settings

    users_path = tmp_path / "config" / "users.json"
    monkeypatch.setattr(auth, "USERS_PATH", str(users_path))
    monkeypatch.setattr(
        auth, "FIRST_RUN_PASSWORD_PATH", str(tmp_path / "config" / ".first-run-password")
    )
    monkeypatch.setattr(settings, "PROJECT_ROOT", str(tmp_path))
    monkeypatch.setattr(settings, "ENV_PATH", str(tmp_path / ".env"))
    monkeypatch.setenv("AGENTS_DB_PATH", str(tmp_path / "data" / "agents.db"))
    monkeypatch.setenv("ASTERISK_HOST", "pbx.example.invalid")
    monkeypatch.setenv("AAVA_REMOTE_MEDIA_MODE", "http")
    monkeypatch.setenv("AAVA_PBX_MEDIA_BASE_URL", "http://ava.example.invalid:3003/api/pbx-media")
    monkeypatch.setenv("AAVA_PBX_MEDIA_SIGNING_KEY", "fixture-signing-key-with-at-least-32-bytes")
    media_env.mkdir()
    (media_env / "main-app-fixture.ulaw").write_bytes(b"main-app-prompt")
    media_uri = remote_pbx_media.media_uri_for_filename("main-app-fixture.ulaw")
    media_url = urlsplit(media_uri[6:])

    backend_main = Path(__file__).resolve().parents[1] / "admin_ui" / "backend" / "main.py"
    spec = importlib.util.spec_from_file_location("aava_admin_main_for_media_test", backend_main)
    assert spec is not None and spec.loader is not None
    main = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(main)
    async with AsyncClient(
        transport=ASGITransport(app=main.app), base_url="http://ava.example.invalid"
    ) as client:
        response = await client.get(f"{media_url.path}?{media_url.query}")

    assert response.status_code == 200
    assert response.content == b"main-app-prompt"
    assert response.headers["content-type"].startswith("audio/basic")


@pytest.mark.asyncio
async def test_http_mode_accepts_short_lived_probe_uri_then_rejects_expiry(
    media_env, monkeypatch
):
    monkeypatch.setenv("ASTERISK_HOST", "pbx.example.invalid")
    monkeypatch.setenv("AAVA_REMOTE_MEDIA_MODE", "http")
    monkeypatch.setenv("AAVA_PBX_MEDIA_BASE_URL", "http://ava.example.invalid:3003/api/pbx-media")
    monkeypatch.setenv("AAVA_PBX_MEDIA_SIGNING_KEY", "fixture-signing-key-with-at-least-32-bytes")
    monkeypatch.setattr(remote_pbx_media.time, "time", lambda: 1_000_000)
    media_env.mkdir()
    (media_env / "prompt.ulaw").write_bytes(b"prompt")
    probe_uri = remote_pbx_media.probe_media_uri_for_filename(
        "prompt.ulaw", lifetime_seconds=60
    )
    probe_url = urlsplit(probe_uri[6:])
    assert remote_pbx_media.signed_filename_from_uri(probe_uri) == "prompt.ulaw"
    assert (
        remote_pbx_media.signed_filename_from_uri(probe_uri, allow_probe=False)
        is None
    )

    app = FastAPI()
    app.include_router(pbx_media.router)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://ava.example.invalid"
    ) as client:
        accepted = await client.get(f"{probe_url.path}?{probe_url.query}")
        assert accepted.status_code == 200
        monkeypatch.setattr(remote_pbx_media.time, "time", lambda: 1_000_061)
        expired = await client.get(f"{probe_url.path}?{probe_url.query}")
        assert expired.status_code == 404


@pytest.mark.asyncio
async def test_remote_http_campaign_gate_requires_local_file_and_pbx_module(media_env, monkeypatch):
    monkeypatch.setenv("ASTERISK_HOST", "pbx.example.invalid")
    monkeypatch.setenv("AAVA_REMOTE_MEDIA_MODE", "http")
    monkeypatch.setenv("AAVA_PBX_MEDIA_BASE_URL", "http://ava.example.invalid:3003/api/pbx-media")
    monkeypatch.setenv("AAVA_PBX_MEDIA_SIGNING_KEY", "fixture-signing-key-with-at-least-32-bytes")
    media_env.mkdir()
    uri = remote_pbx_media.media_uri_for_filename("outbound-consent-fixture.ulaw")

    async def module_running(_resource):
        return {"name": "res_http_media_cache.so", "status": "Running"}

    async def retrieval_passes(_media_uri, **_kwargs):
        parsed_probe = urlsplit(_media_uri[6:])
        probe_query = parse_qs(parsed_probe.query)
        assert probe_query["scope"] == ["probe"]
        assert "expires" in probe_query
        assert remote_pbx_media.signed_filename_from_uri(
            _media_uri, allow_probe=True
        ) == "outbound-consent-fixture.ulaw"
        assert remote_pbx_media.signed_filename_from_uri(
            _media_uri, allow_probe=False
        ) is None
        return None

    monkeypatch.setattr(outbound, "_ari_get_json", module_running)
    monkeypatch.setattr(outbound, "_probe_http_media_on_pbx", retrieval_passes)
    with pytest.raises(HTTPException, match="missing from Ava"):
        await outbound._assert_remote_media_available(uri)

    (media_env / "outbound-consent-fixture.ulaw").write_bytes(b"prompt")
    await outbound._assert_remote_media_available(uri)

    async def module_stopped(_resource):
        return {"name": "res_http_media_cache.so", "status": "Not Running"}

    monkeypatch.setattr(outbound, "_ari_get_json", module_stopped)
    with pytest.raises(HTTPException, match="not running"):
        await outbound._assert_remote_media_available(uri)


@pytest.mark.asyncio
async def test_remote_http_campaign_gate_rejects_oversized_legacy_media_before_ari(
    media_env, monkeypatch
):
    monkeypatch.setenv("ASTERISK_HOST", "pbx.example.invalid")
    monkeypatch.setenv("AAVA_REMOTE_MEDIA_MODE", "http")
    monkeypatch.setenv("AAVA_PBX_MEDIA_BASE_URL", "http://ava.example.invalid:3003/api/pbx-media")
    monkeypatch.setenv("AAVA_PBX_MEDIA_SIGNING_KEY", "fixture-signing-key-with-at-least-32-bytes")
    media_env.mkdir()
    filename = "legacy-long.ulaw"
    (media_env / filename).write_bytes(
        b"x" * (remote_pbx_media.remote_prompt_max_bytes() + 1)
    )
    uri = remote_pbx_media.media_uri_for_filename(filename)
    called = False

    async def probe(*_args, **_kwargs):
        nonlocal called
        called = True

    monkeypatch.setattr(outbound, "_probe_http_media_on_pbx", probe)

    with pytest.raises(HTTPException, match="20 seconds"):
        await outbound._assert_remote_media_available(uri)
    assert called is False


@pytest.mark.asyncio
async def test_http_probe_fetches_on_isolated_bridge_and_cleans_up(monkeypatch):
    calls = []
    websocket_kwargs = {}

    class Events:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def receive(self):
            play_resource = next(
                resource for method, resource, _kwargs in calls
                if method == "POST" and "/play/" in resource
            )
            playback_id = play_resource.rsplit("/", 1)[1]
            return SimpleNamespace(
                type=outbound.aiohttp.WSMsgType.TEXT,
                data=json.dumps(
                    {
                        "type": "PlaybackFinished",
                        "playback": {"id": playback_id, "state": "done"},
                    }
                ),
            )

    class Session:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        def ws_connect(self, *_args, **_kwargs):
            websocket_kwargs.update(_kwargs)
            return Events()

    async def ari_request(method, resource, **kwargs):
        calls.append((method, resource, kwargs))
        return {}

    monkeypatch.setattr(outbound, "_ari_request_json", ari_request)
    monkeypatch.setattr(outbound.aiohttp, "ClientSession", Session)
    monkeypatch.setattr(outbound, "_ari_credentials", lambda: ("fixture", "fixture"))
    await outbound._probe_http_media_on_pbx(
        "sound:http://ava.example.invalid:3003/api/pbx-media/prompt.ulaw?signature=fixture"
    )

    assert [method for method, _resource, _kwargs in calls] == [
        "POST", "POST", "DELETE", "DELETE"
    ]
    assert calls[0][1].startswith("bridges/aava-media-probe-")
    assert "/play/aava-media-probe-" in calls[1][1]
    assert calls[1][2]["json_body"]["media"].startswith("sound:http://")
    assert calls[1][2].get("params") is None
    assert calls[-2][1].startswith("playbacks/aava-media-probe-")
    assert calls[-1][1].startswith("bridges/aava-media-probe-")
    assert len({id(kwargs["connection"]) for _method, _resource, kwargs in calls}) == 1
    assert "api_key" not in websocket_kwargs["params"]
    assert websocket_kwargs["auth"].login == "fixture"
    assert websocket_kwargs["auth"].password == "fixture"


@pytest.mark.asyncio
async def test_http_probe_cleans_generated_ids_after_ambiguous_play_failure(monkeypatch):
    calls = []

    class Events:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

    class Session:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        def ws_connect(self, *_args, **_kwargs):
            return Events()

    async def ari_request(method, resource, **kwargs):
        calls.append((method, resource, kwargs))
        if method == "POST" and "/play/" in resource:
            raise HTTPException(status_code=409, detail="ambiguous fixture failure")
        return {}

    monkeypatch.setattr(outbound, "_ari_request_json", ari_request)
    monkeypatch.setattr(outbound.aiohttp, "ClientSession", Session)
    monkeypatch.setattr(outbound, "_ari_credentials", lambda: ("fixture", "fixture"))

    with pytest.raises(HTTPException, match="ambiguous fixture failure"):
        await outbound._probe_http_media_on_pbx(
            "sound:http://ava.example.invalid:3003/api/pbx-media/prompt.ulaw?signature=fixture"
        )

    assert [method for method, _resource, _kwargs in calls][-2:] == ["DELETE", "DELETE"]
    assert calls[-2][1].startswith("playbacks/aava-media-probe-")
    assert calls[-1][1].startswith("bridges/aava-media-probe-")


@pytest.mark.asyncio
async def test_remote_gate_rejects_mode_mismatch_and_rotated_signature(media_env, monkeypatch):
    monkeypatch.setenv("ASTERISK_HOST", "pbx.example.invalid")
    monkeypatch.setenv("AAVA_REMOTE_MEDIA_MODE", "http")
    monkeypatch.setenv("AAVA_PBX_MEDIA_BASE_URL", "http://ava.example.invalid:3003/api/pbx-media")
    monkeypatch.setenv("AAVA_PBX_MEDIA_SIGNING_KEY", "fixture-signing-key-with-at-least-32-bytes")
    uri = remote_pbx_media.media_uri_for_filename("outbound-consent-fixture.ulaw")

    monkeypatch.setenv("AAVA_PBX_MEDIA_SIGNING_KEY", "rotated-signing-key-with-at-least-32-bytes")
    with pytest.raises(HTTPException, match="invalid signature"):
        await outbound._assert_remote_media_available(uri)

    monkeypatch.setenv("AAVA_REMOTE_MEDIA_MODE", "shared")
    with pytest.raises(HTTPException, match="incompatible with shared"):
        await outbound._assert_remote_media_available(uri)

    monkeypatch.setenv("AAVA_REMOTE_MEDIA_MODE", "local")
    with pytest.raises(HTTPException, match="incompatible with local"):
        await outbound._assert_remote_media_available(uri)

    monkeypatch.setenv("AAVA_REMOTE_MEDIA_MODE", "htp")
    with pytest.raises(HTTPException, match="must be 'local', 'shared', or 'http'"):
        await outbound._assert_remote_media_available("sound:ai-generated/prompt")


@pytest.mark.asyncio
async def test_old_ava_origin_is_not_accepted_as_external_media(media_env, monkeypatch):
    monkeypatch.setenv("ASTERISK_HOST", "pbx.example.invalid")
    monkeypatch.setenv("AAVA_REMOTE_MEDIA_MODE", "http")
    monkeypatch.setenv("AAVA_PBX_MEDIA_BASE_URL", "http://old-ava.invalid:3003/api/pbx-media")
    monkeypatch.setenv("AAVA_PBX_MEDIA_SIGNING_KEY", "fixture-signing-key-with-at-least-32-bytes")
    old_uri = remote_pbx_media.media_uri_for_filename("prompt.ulaw")

    monkeypatch.setenv("AAVA_PBX_MEDIA_BASE_URL", "http://new-ava.invalid:3003/api/pbx-media")
    with pytest.raises(HTTPException, match="does not match the active"):
        await outbound._assert_remote_media_available(old_uri)


@pytest.mark.asyncio
async def test_local_mode_preserves_third_party_http_prompt_support(
    media_env, monkeypatch
):
    monkeypatch.setenv("ASTERISK_HOST", "127.0.0.1")
    monkeypatch.setenv("AAVA_REMOTE_MEDIA_MODE", "local")
    observed = []

    async def module_running():
        return None

    async def probe(media_uri, **_kwargs):
        observed.append(media_uri)

    monkeypatch.setattr(outbound, "_assert_http_media_module", module_running)
    monkeypatch.setattr(outbound, "_probe_http_media_on_pbx", probe)
    uri = "sound:https://media.example.invalid/consent.ulaw"

    await outbound._assert_remote_media_available(uri)

    assert observed == [uri]


@pytest.mark.asyncio
async def test_probe_scoped_uri_cannot_be_saved_as_campaign_media(media_env, monkeypatch):
    monkeypatch.setenv("ASTERISK_HOST", "pbx.example.invalid")
    monkeypatch.setenv("AAVA_REMOTE_MEDIA_MODE", "http")
    monkeypatch.setenv("AAVA_PBX_MEDIA_BASE_URL", "http://ava.example.invalid:3003/api/pbx-media")
    monkeypatch.setenv("AAVA_PBX_MEDIA_SIGNING_KEY", "fixture-signing-key-with-at-least-32-bytes")
    media_env.mkdir()
    (media_env / "prompt.ulaw").write_bytes(b"prompt")

    with pytest.raises(HTTPException, match="invalid signature"):
        await outbound._assert_remote_media_available(
            remote_pbx_media.probe_media_uri_for_filename("prompt.ulaw")
        )


@pytest.mark.asyncio
async def test_start_qualification_rejects_live_media_configuration_rotation(
    media_env, monkeypatch
):
    monkeypatch.setenv("ASTERISK_HOST", "pbx.example.invalid")
    monkeypatch.setenv("AAVA_REMOTE_MEDIA_MODE", "http")
    monkeypatch.setenv("AAVA_PBX_MEDIA_BASE_URL", "http://ava.example.invalid:3003/api/pbx-media")
    monkeypatch.setenv("AAVA_PBX_MEDIA_SIGNING_KEY", "fixture-signing-key-with-at-least-32-bytes")

    async def rotate_key(_media_uri, **_kwargs):
        monkeypatch.setenv(
            "AAVA_PBX_MEDIA_SIGNING_KEY",
            "rotated-signing-key-with-at-least-32-bytes",
        )

    monkeypatch.setattr(outbound, "_assert_remote_media_available", rotate_key)
    with pytest.raises(HTTPException, match="configuration changed"):
        await outbound._qualify_start_media(["sound:fixture"], None)


@pytest.mark.asyncio
async def test_start_qualification_has_one_request_deadline(media_env, monkeypatch):
    monkeypatch.setenv("ASTERISK_HOST", "127.0.0.1")
    monkeypatch.setenv("AAVA_REMOTE_MEDIA_MODE", "local")
    monkeypatch.setattr(
        remote_pbx_media, "START_QUALIFICATION_TIMEOUT_SECONDS", 0.01
    )

    async def never_finishes(_media_uri, **_kwargs):
        await asyncio.sleep(10)

    monkeypatch.setattr(outbound, "_assert_remote_media_available", never_finishes)
    with pytest.raises(HTTPException, match="request deadline"):
        await outbound._qualify_start_media(["sound:fixture"], None)


@pytest.mark.asyncio
async def test_start_qualification_probes_each_distinct_uri_once(media_env, monkeypatch):
    monkeypatch.setenv("ASTERISK_HOST", "127.0.0.1")
    monkeypatch.setenv("AAVA_REMOTE_MEDIA_MODE", "local")
    observed = []

    async def observe(media_uri, **_kwargs):
        observed.append(media_uri)

    monkeypatch.setattr(outbound, "_assert_remote_media_available", observe)
    await outbound._qualify_start_media(
        ["sound:fixture", "sound:fixture", "sound:other"], None
    )

    assert observed == ["sound:fixture", "sound:other"]


@pytest.mark.asyncio
async def test_shared_snapshot_still_runs_shared_probe_after_live_mode_flip(
    media_env, monkeypatch
):
    monkeypatch.setenv("ASTERISK_HOST", "pbx.example.invalid")
    monkeypatch.setenv("AAVA_REMOTE_MEDIA_MODE", "shared")
    media_env.mkdir()
    (media_env / "prompt.ulaw").write_bytes(b"prompt")
    configuration = remote_pbx_media.media_configuration_snapshot()
    monkeypatch.setenv("AAVA_REMOTE_MEDIA_MODE", "local")
    observed = []

    async def probe(media_uri, **_kwargs):
        observed.append(media_uri)

    monkeypatch.setattr(outbound, "_probe_http_media_on_pbx", probe)
    await outbound._assert_remote_media_available(
        "sound:ai-generated/prompt", configuration=configuration
    )

    assert observed == ["sound:ai-generated/prompt"]


@pytest.mark.asyncio
async def test_revision_check_rejects_fifo_without_waiting_for_writer(
    media_env, monkeypatch
):
    monkeypatch.setenv("AAVA_REMOTE_MEDIA_MODE", "shared")
    media_env.mkdir()
    fifo = media_env / "prompt.ulaw"
    os.mkfifo(fifo)

    with pytest.raises(HTTPException, match="regular file"):
        await asyncio.wait_for(
            asyncio.to_thread(
                outbound._regular_media_revision,
                fifo,
                max_bytes=remote_pbx_media.remote_prompt_max_bytes(),
            ),
            timeout=1,
        )


def test_shared_revision_limit_is_not_the_http_upload_limit(media_env, monkeypatch):
    monkeypatch.setenv("ASTERISK_HOST", "pbx.example.invalid")
    monkeypatch.setenv("AAVA_REMOTE_MEDIA_MODE", "shared")
    monkeypatch.setenv("AAVA_VM_UPLOAD_MAX_BYTES", "5")
    media_env.mkdir()
    (media_env / "prompt.ulaw").write_bytes(b"123456")

    assert outbound._media_content_revisions(
        ["sound:ai-generated/prompt"],
        remote_pbx_media.media_configuration_snapshot(),
    )


def test_local_revision_limit_is_not_the_upload_ingestion_limit(
    media_env, monkeypatch
):
    monkeypatch.setenv("ASTERISK_HOST", "127.0.0.1")
    monkeypatch.setenv("AAVA_REMOTE_MEDIA_MODE", "local")
    monkeypatch.setenv("AAVA_VM_UPLOAD_MAX_BYTES", "5")
    media_env.mkdir()
    (media_env / "prompt.ulaw").write_bytes(b"123456")

    assert outbound._media_content_revisions(
        ["sound:ai-generated/prompt"],
        remote_pbx_media.media_configuration_snapshot(),
    )


@pytest.mark.asyncio
async def test_failed_probe_cleanup_is_retried_with_same_resource(monkeypatch):
    calls = []

    async def delete_resource(_method, resource, **_kwargs):
        calls.append(resource)
        if len(calls) == 1:
            raise HTTPException(status_code=409, detail="temporary ARI outage")

    monkeypatch.setattr(outbound, "_ari_request_json", delete_resource)
    deadline = asyncio.get_running_loop().time() + 2
    assert await outbound._cleanup_probe_resource(
        "bridges/fixture", connection={}, deadline=deadline
    )
    assert calls == ["bridges/fixture", "bridges/fixture"]
    assert "bridges/fixture" not in outbound._pending_probe_cleanup


@pytest.mark.asyncio
async def test_stale_cleanup_snapshot_cannot_requeue_resolved_resource(monkeypatch):
    async def unavailable(*_args, **_kwargs):
        raise HTTPException(status_code=409, detail="temporary ARI outage")

    monkeypatch.setattr(outbound, "_ari_request_json", unavailable)
    resource = "bridges/already-resolved"
    outbound._pending_probe_cleanup.discard(resource)
    deadline = asyncio.get_running_loop().time() + 0.1

    assert not await outbound._cleanup_probe_resource(
        resource,
        connection={},
        deadline=deadline,
        register=False,
    )
    assert resource not in outbound._pending_probe_cleanup


@pytest.mark.asyncio
async def test_probe_registers_both_resources_before_cancelable_cleanup(monkeypatch):
    cleanup_started = asyncio.Event()
    release_cleanup = asyncio.Event()
    observed_resources = ()

    class Events:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

    class Session:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        def ws_connect(self, *_args, **_kwargs):
            return Events()

    async def fail_play(method, resource, **_kwargs):
        if method == "POST" and "/play/" in resource:
            raise HTTPException(status_code=409, detail="fixture play failure")
        return {}

    async def held_cleanup(resources, **_kwargs):
        nonlocal observed_resources
        observed_resources = resources
        assert all(item in outbound._pending_probe_cleanup for item in resources)
        cleanup_started.set()
        await release_cleanup.wait()
        outbound._pending_probe_cleanup.difference_update(resources)
        return True

    monkeypatch.setattr(outbound.aiohttp, "ClientSession", Session)
    monkeypatch.setattr(
        outbound,
        "_ari_connection_snapshot",
        lambda: {
            "base_url": "http://pbx.invalid/ari",
            "events_url": "ws://pbx.invalid/ari/events",
            "username": "fixture",
            "password": "fixture",
            "ssl_verify": True,
        },
    )
    monkeypatch.setattr(outbound, "_ari_request_json", fail_play)
    monkeypatch.setattr(outbound, "_cleanup_probe_resources", held_cleanup)
    task = asyncio.create_task(
        outbound._probe_http_media_on_pbx("sound:http://fixture.invalid/prompt.ulaw")
    )
    try:
        await asyncio.wait_for(cleanup_started.wait(), timeout=1)
        task.cancel()
        release_cleanup.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=1)
    finally:
        release_cleanup.set()
        if not task.done():
            task.cancel()
            try:
                await asyncio.wait_for(task, timeout=1)
            except (asyncio.CancelledError, asyncio.TimeoutError):
                pass

    assert len(observed_resources) == 2
    assert any(resource.startswith("playbacks/") for resource in observed_resources)
    assert any(resource.startswith("bridges/") for resource in observed_resources)
    assert not outbound._pending_probe_cleanup


@pytest.mark.asyncio
async def test_start_qualification_rejects_prompt_replaced_at_same_uri(
    media_env, monkeypatch
):
    monkeypatch.setenv("ASTERISK_HOST", "127.0.0.1")
    monkeypatch.setenv("AAVA_REMOTE_MEDIA_MODE", "local")
    media_env.mkdir()
    prompt = media_env / "prompt.ulaw"
    prompt.write_bytes(b"first")

    async def replace_prompt(_media_uri, **_kwargs):
        prompt.write_bytes(b"second")

    monkeypatch.setattr(outbound, "_assert_remote_media_available", replace_prompt)
    with pytest.raises(HTTPException, match="recording changed"):
        await outbound._qualify_start_media(
            ["sound:ai-generated/prompt"], None
        )


def test_default_media_uri_preserves_existing_extension_case(media_env, monkeypatch):
    monkeypatch.setenv("ASTERISK_HOST", "pbx.example.invalid")
    monkeypatch.setenv("AAVA_REMOTE_MEDIA_MODE", "http")
    monkeypatch.setenv("AAVA_PBX_MEDIA_BASE_URL", "http://ava.example.invalid:3003/api/pbx-media")
    monkeypatch.setenv("AAVA_PBX_MEDIA_SIGNING_KEY", "fixture-signing-key-with-at-least-32-bytes")
    media_env.mkdir()
    (media_env / "Aava-Consent-Default.ULAW").write_bytes(b"prompt")

    uri = outbound._qualified_default_media_uri("sound:ai-generated/Aava-Consent-Default")

    assert urlsplit(uri[6:]).path.endswith("/Aava-Consent-Default.ULAW")

    (media_env / "aava-consent-default.ulaw").symlink_to(
        media_env / "Aava-Consent-Default.ULAW"
    )
    assert (
        outbound._qualified_default_media_uri(
            "sound:ai-generated/aava-consent-default"
        )
        is None
    )

    oversized = media_env / "oversized.ulaw"
    oversized.write_bytes(
        b"x" * (remote_pbx_media.remote_prompt_max_bytes() + 1)
    )
    assert (
        outbound._qualified_default_media_uri("sound:ai-generated/oversized")
        is None
    )


def test_signed_preview_reads_the_exact_signed_filename(media_env, monkeypatch):
    monkeypatch.setenv("ASTERISK_HOST", "pbx.example.invalid")
    monkeypatch.setenv("AAVA_REMOTE_MEDIA_MODE", "http")
    monkeypatch.setenv("AAVA_PBX_MEDIA_BASE_URL", "http://ava.example.invalid:3003/api/pbx-media")
    monkeypatch.setenv("AAVA_PBX_MEDIA_SIGNING_KEY", "fixture-signing-key-with-at-least-32-bytes")
    media_env.mkdir()
    (media_env / "Promo.ULAW").write_bytes(b"uppercase")
    (media_env / "Promo.ulaw").write_bytes(b"lowercase")

    uri = remote_pbx_media.media_uri_for_filename("Promo.ULAW")

    assert outbound._read_media_ulaw(uri) == b"uppercase"


@pytest.mark.asyncio
async def test_remote_shared_campaign_gate_plays_exact_sound_uri(media_env, monkeypatch):
    monkeypatch.setenv("ASTERISK_HOST", "pbx.example.invalid")
    monkeypatch.setenv("AAVA_REMOTE_MEDIA_MODE", "shared")
    media_env.mkdir()
    (media_env / "outbound-consent-fixture.ulaw").write_bytes(b"prompt")
    observed = []

    async def probe(media_uri, **kwargs):
        observed.append((media_uri, kwargs["timeout_seconds"]))

    monkeypatch.setattr(outbound, "_probe_http_media_on_pbx", probe)
    await outbound._assert_remote_media_available(
        "sound:ai-generated/outbound-consent-fixture"
    )

    assert observed[0][0] == "sound:ai-generated/outbound-consent-fixture"
    assert observed[0][1] == pytest.approx(10.0)

    (media_env / "outbound-consent-fixture.ulaw").unlink()
    with pytest.raises(HTTPException, match="missing from Ava"):
        await outbound._assert_remote_media_available(
            "sound:ai-generated/outbound-consent-fixture"
        )


def test_http_configuration_rejects_invalid_port_and_signature(media_env, monkeypatch):
    monkeypatch.setenv("ASTERISK_HOST", "pbx.example.invalid")
    monkeypatch.setenv("AAVA_REMOTE_MEDIA_MODE", "http")
    monkeypatch.setenv("AAVA_PBX_MEDIA_SIGNING_KEY", "fixture-signing-key-with-at-least-32-bytes")
    monkeypatch.setenv(
        "AAVA_PBX_MEDIA_BASE_URL",
        "http://ava.example.invalid:not-a-port/api/pbx-media",
    )

    with pytest.raises(remote_pbx_media.RemoteMediaConfigurationError, match="valid absolute"):
        remote_pbx_media.media_uri_for_filename("prompt.ulaw")

    monkeypatch.setenv(
        "AAVA_PBX_MEDIA_BASE_URL",
        "http://ava.example.invalid:3003/api/pbx-media",
    )
    assert not remote_pbx_media.signature_matches("prompt.ulaw", "e" * 63 + "é")
    with pytest.raises(ValueError, match="Invalid outbound media filename"):
        remote_pbx_media.validate_filename(" prompt.ulaw")


def test_media_configuration_rejects_unbounded_limit_and_invalid_utf8(
    media_env, monkeypatch
):
    monkeypatch.setenv("AAVA_VM_UPLOAD_MAX_BYTES", str(2**80))
    with pytest.raises(
        remote_pbx_media.RemoteMediaConfigurationError,
        match="between 1 and 1073741824",
    ):
        remote_pbx_media.upload_max_bytes()

    monkeypatch.setenv("AAVA_VM_UPLOAD_MAX_BYTES", "12582912")
    (media_env.parent / ".env").write_bytes(b"AAVA_REMOTE_MEDIA_MODE=local\n\xff")
    with pytest.raises(
        remote_pbx_media.RemoteMediaConfigurationError,
        match="Cannot read live project configuration",
    ):
        remote_pbx_media.media_configuration_snapshot()


def test_http_media_revision_includes_effective_serving_limit(media_env, monkeypatch):
    monkeypatch.setenv("ASTERISK_HOST", "pbx.example.invalid")
    monkeypatch.setenv("AAVA_REMOTE_MEDIA_MODE", "http")
    monkeypatch.setenv("AAVA_PBX_MEDIA_BASE_URL", "http://ava.example.invalid:3003/api/pbx-media")
    monkeypatch.setenv("AAVA_PBX_MEDIA_SIGNING_KEY", "fixture-signing-key-with-at-least-32-bytes")
    monkeypatch.setenv("AAVA_VM_UPLOAD_MAX_BYTES", "100000")
    before = remote_pbx_media.media_configuration_revision()

    monkeypatch.setenv("AAVA_VM_UPLOAD_MAX_BYTES", "50000")

    assert remote_pbx_media.media_configuration_revision() != before


def test_live_project_env_read_failure_does_not_fall_back_to_startup_value(
    media_env, monkeypatch
):
    env_path = media_env.parent / ".env"
    env_path.write_text("AAVA_REMOTE_MEDIA_MODE=http\n")
    monkeypatch.setenv("AAVA_REMOTE_MEDIA_MODE", "shared")

    original_open = Path.open

    def deny_env_open(path, *args, **kwargs):
        if path == env_path:
            raise PermissionError("fixture denial")
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", deny_env_open)

    with pytest.raises(remote_pbx_media.RemoteMediaConfigurationError, match="Cannot read"):
        remote_pbx_media.remote_media_mode()


@pytest.mark.asyncio
async def test_library_upload_returns_the_mode_used_to_build_its_uri(monkeypatch):
    class Upload:
        filename = "prompt.ulaw"

        async def read(self):
            return b"prompt"

    monkeypatch.setattr(
        outbound,
        "_persist_ulaw",
        lambda _prefix, _data: ("sound:ai-generated/prompt", "shared"),
    )
    monkeypatch.setattr(
        remote_pbx_media,
        "remote_media_mode",
        lambda: (_ for _ in ()).throw(AssertionError("mode must not be reread")),
    )

    response = await outbound.upload_recording_to_library(file=Upload())

    assert response == {
        "media_uri": "sound:ai-generated/prompt",
        "delivery_mode": "shared",
    }


def test_http_mode_rejects_converted_media_larger_than_fetch_limit(
    media_env, monkeypatch
):
    monkeypatch.setenv("ASTERISK_HOST", "pbx.example.invalid")
    monkeypatch.setenv("AAVA_REMOTE_MEDIA_MODE", "http")
    monkeypatch.setenv("AAVA_PBX_MEDIA_BASE_URL", "http://ava.example.invalid:3003/api/pbx-media")
    monkeypatch.setenv("AAVA_PBX_MEDIA_SIGNING_KEY", "fixture-signing-key-with-at-least-32-bytes")
    monkeypatch.setenv("AAVA_VM_UPLOAD_MAX_BYTES", "5")

    with pytest.raises(HTTPException) as exc:
        outbound._persist_ulaw("fixture", b"123456")

    assert exc.value.status_code == 413
    assert not media_env.exists()


def test_remote_mode_rejects_prompt_longer_than_request_gate(media_env, monkeypatch):
    monkeypatch.setenv("ASTERISK_HOST", "pbx.example.invalid")
    monkeypatch.setenv("AAVA_REMOTE_MEDIA_MODE", "shared")
    payload = b"x" * (remote_pbx_media.remote_prompt_max_bytes() + 1)

    with pytest.raises(HTTPException) as exc:
        outbound._persist_ulaw("fixture", payload)

    assert exc.value.status_code == 413
    assert "20 seconds" in exc.value.detail
    assert not media_env.exists()


@pytest.mark.asyncio
async def test_http_recording_list_marks_oversized_existing_file_unready(
    media_env, monkeypatch
):
    monkeypatch.setenv("ASTERISK_HOST", "pbx.example.invalid")
    monkeypatch.setenv("AAVA_REMOTE_MEDIA_MODE", "http")
    monkeypatch.setenv("AAVA_PBX_MEDIA_BASE_URL", "http://ava.example.invalid:3003/api/pbx-media")
    monkeypatch.setenv("AAVA_PBX_MEDIA_SIGNING_KEY", "fixture-signing-key-with-at-least-32-bytes")
    monkeypatch.setenv("AAVA_VM_UPLOAD_MAX_BYTES", "5")
    media_env.mkdir()
    (media_env / "oversized.ulaw").write_bytes(b"123456")
    monkeypatch.setattr(outbound, "_media_dir", lambda: str(media_env))

    rows = await outbound.list_recordings()

    assert len(rows) == 1
    assert rows[0].delivery_ready is False
    assert "exceeds" in str(rows[0].delivery_error)


def test_uvicorn_access_log_redacts_media_signature():
    record = logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        __file__,
        1,
        '%s - "%s %s HTTP/%s" %d',
        (
            "127.0.0.1:1",
            "GET",
            "/api/pbx-media/prompt.ulaw?signature=" + "a" * 64 + "&fixture=1",
            "1.1",
            200,
        ),
        None,
    )

    pbx_media._MediaSignatureAccessLogFilter().filter(record)
    rendered = record.getMessage()

    assert "a" * 64 not in rendered
    assert "signature=[REDACTED]" in rendered
    assert "fixture=1" in rendered

    encoded = logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        __file__,
        1,
        '%s - "%s %s HTTP/%s" %d',
        (
            "127.0.0.1:1",
            "GET",
            "/api/pbx-media/prompt.ulaw?%73ignature=first&signature=second",
            "1.1",
            404,
        ),
        None,
    )
    pbx_media._MediaSignatureAccessLogFilter().filter(encoded)
    encoded_rendered = encoded.getMessage()
    assert "first" not in encoded_rendered
    assert "second" not in encoded_rendered
    assert encoded_rendered.count("[REDACTED]") == 2


@pytest.mark.asyncio
async def test_remote_upload_refuses_before_writing_when_mode_is_unset(media_env, monkeypatch):
    monkeypatch.setenv("ASTERISK_HOST", "pbx.example.invalid")
    app = FastAPI()
    app.include_router(outbound.router)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://fixture") as client:
        response = await client.post(
            "/outbound/recordings/upload?kind=consent",
            files={"file": ("prompt.ulaw", b"prompt", "application/octet-stream")},
        )
    assert response.status_code == 409
    assert "not configured" in response.json()["detail"]
    assert not media_env.exists()
