"""OAuth protocol and credential security through real aiohttp requests; approval through the gateway plugin."""
import asyncio
import json
import logging
import os
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
import time

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer, make_mocked_request
import jwt
import pytest
import pytest_asyncio

from hermes_converse.device_credentials import CredentialStore, IDLE_SECONDS
from hermes_converse import device_oauth
from hermes_converse.device_oauth import OAUTH_PREFIX, DeviceOAuth

DASHBOARD = "https://voice.example/dashboard"
TLS = {"X-Forwarded-Proto": "https"}
GRANT = "urn:ietf:params:oauth:grant-type:device_code"


@pytest_asyncio.fixture
async def oauth(tmp_path):
    service = DeviceOAuth(store=CredentialStore(tmp_path / "credentials.db"), public_url=lambda: DASHBOARD)
    app = web.Application()
    service.wire(app)
    async with TestClient(TestServer(app)) as client:
        yield service, client


async def codes(client, **fields):
    response = await client.post(OAUTH_PREFIX + "/device_authorization", headers=TLS,
                                 data={"client_id": "arya", **fields})
    assert response.status == 200, await response.text()
    assert response.headers["Cache-Control"] == "no-store"
    return await response.json()


async def poll(client, code, **fields):
    return await client.post(OAUTH_PREFIX + "/token", headers=TLS,
                             data={"grant_type": GRANT, "client_id": "arya", "device_code": code, **fields})


async def decide(service, code, approved=True, label="Kitchen"):
    try:
        await service.manage("decide", {"user_code": code, "approved": approved, "label": label})
        return True
    except web.HTTPConflict:
        return False
    except web.HTTPBadRequest:
        return None


def ready(service, code):
    service.pending[code]["next_poll"] = 0


async def test_standard_device_flow_single_use_and_secret_logs(oauth, caplog):
    service, client = oauth
    caplog.set_level(logging.DEBUG)
    data = await codes(client)
    assert data["expires_in"] == 900 and data["interval"] == 5
    assert "verification_uri_complete" not in data
    assert data["verification_uri"] == DASHBOARD + "/dashboard-plugins/hermes-converse/dist/device.html"
    code = data["device_code"]
    ready(service, code)
    response = await poll(client, code)
    assert response.status == 400
    assert (await response.json())["error"] == "authorization_pending"
    response = await poll(client, code)
    assert (await response.json())["error"] == "slow_down"
    assert service.pending[code]["interval"] == 10
    assert await decide(service, data["user_code"]) is True
    # Approval does not let clients skip the polling interval.
    assert (await (await poll(client, code)).json())["error"] == "slow_down"
    ready(service, code)
    response = await poll(client, code)
    assert response.status == 200, await response.text()
    token = await response.json()
    assert set(token) == {"access_token", "token_type"}
    assert token["token_type"] == "Bearer"
    claims = jwt.decode(token["access_token"], options={"verify_signature": False})
    assert "exp" not in claims
    assert await service.validate(token["access_token"]) == claims["sub"]
    assert (await (await poll(client, code)).json())["error"] == "invalid_grant"
    rows = await asyncio.to_thread(service.store.list)
    assert rows[0]["label"] == "Kitchen"
    assert token["access_token"] not in json.dumps(rows)
    assert token["access_token"] not in caplog.text
    assert data["user_code"] not in caplog.text
    assert code not in caplog.text


@pytest.mark.parametrize("terminal", ["denied", "expired"])
async def test_terminal_grants(oauth, terminal):
    service, client = oauth
    data = await codes(client)
    code = data["device_code"]
    if terminal == "denied":
        assert await decide(service, data["user_code"], False) is True
    else:
        service.pending[code]["expires_at"] = time.time() - 1
    response = await poll(client, code)
    assert response.status == 400
    assert (await response.json())["error"] == ("access_denied" if terminal == "denied" else "expired_token")


async def test_concurrent_redemption(oauth):
    service, client = oauth
    data = await codes(client)
    assert await decide(service, data["user_code"]) is True
    ready(service, data["device_code"])
    responses = await asyncio.gather(poll(client, data["device_code"]), poll(client, data["device_code"]))
    assert sorted(r.status for r in responses) == [200, 400]
    assert len(await asyncio.to_thread(service.store.list)) == 1


async def test_disconnected_poll_cannot_redeem_a_code_twice(oauth, monkeypatch):
    from authlib.oauth2.rfc6749 import OAuth2Request
    from authlib.oauth2.rfc6749.requests import BasicOAuth2Payload

    service, client = oauth
    data = await codes(client)
    assert await decide(service, data["user_code"]) is True
    ready(service, data["device_code"])
    oauth_request = OAuth2Request("POST", "https://voice.example" + OAUTH_PREFIX + "/token")
    oauth_request.payload = BasicOAuth2Payload({"client_id": "arya", "grant_type": GRANT,
                                               "device_code": data["device_code"]})

    async def parsed(request, *, token):
        return oauth_request

    monkeypatch.setattr(service, "_oauth_request", parsed)
    original = service.store.issue
    started = asyncio.Event()
    loop = asyncio.get_running_loop()

    def slow_database(label, **kwargs):
        loop.call_soon_threadsafe(started.set)
        time.sleep(0.05)  # simulate a short database write already running when HTTP disconnects
        return original(label, **kwargs)

    monkeypatch.setattr(service.store, "issue", slow_database)
    request = make_mocked_request("POST", OAUTH_PREFIX + "/token")
    first = asyncio.create_task(service.token(request))
    await asyncio.wait_for(started.wait(), timeout=2)
    first.cancel()
    second = asyncio.create_task(service.token(request))
    with pytest.raises(asyncio.CancelledError):
        await first
    response = await second
    assert response.status == 400 and json.loads(response.text)["error"] == "invalid_grant"
    assert len(await asyncio.to_thread(service.store.list)) == 1


@pytest.mark.parametrize("fields,error", [
    ({"client_id": "wrong"}, "invalid_client"),
    ({"client_id": ""}, "invalid_client"),
    ({"client_secret": "unnecessary"}, "invalid_client"),
    ({"scope": "admin"}, "invalid_scope"),
])
async def test_authorization_client_validation(oauth, fields, error):
    _, client = oauth
    response = await client.post(OAUTH_PREFIX + "/device_authorization", headers=TLS,
                                 data={"client_id": "arya", **fields})
    assert response.status == 400
    assert (await response.json())["error"] == error


@pytest.mark.parametrize("fields,error", [
    ({"client_id": "wrong"}, "invalid_client"),
    ({"device_code": "unknown"}, "invalid_grant"),
    ({"device_code": ""}, "invalid_request"),
    ({"grant_type": "refresh_token"}, "unsupported_grant_type"),
])
async def test_token_validation(oauth, fields, error):
    _, client = oauth
    data = await codes(client)
    response = await poll(client, data["device_code"], **fields)
    assert response.status == 400
    assert (await response.json())["error"] == error


async def test_duplicate_parameters_and_json_are_refused(oauth):
    _, client = oauth
    response = await client.post(OAUTH_PREFIX + "/device_authorization", headers=TLS,
                                 data=[("client_id", "arya"), ("client_id", "wrong")])
    assert response.status == 400 and (await response.json())["error"] == "invalid_request"
    response = await client.post(OAUTH_PREFIX + "/device_authorization", headers=TLS,
                                 json={"client_id": "arya"})
    assert response.status == 400


async def test_chunked_request_bodies_are_bounded(oauth):
    _, client = oauth

    async def body(parts):
        for part in parts:
            yield part
            await asyncio.sleep(0)

    headers = {**TLS, "Content-Type": "application/x-www-form-urlencoded"}
    response = await client.post(OAUTH_PREFIX + "/device_authorization", headers=headers,
                                 data=body([b"client_", b"id=arya"]))
    assert response.status == 200
    response = await client.post(OAUTH_PREFIX + "/device_authorization", headers=headers,
                                 data=body([b"client_id=arya&ignored=", b"x" * 8192]))
    assert response.status == 400 and (await response.json())["error"] == "invalid_request"
    response = await client.post(OAUTH_PREFIX + "/device_authorization", headers=headers, data=b"\xff")
    assert response.status == 400


async def test_tls_origin_and_one_decision_per_code(oauth):
    service, client = oauth
    assert (await client.post(OAUTH_PREFIX + "/device_authorization", data={"client_id": "arya"})).status == 403
    response = await client.post(OAUTH_PREFIX + "/device_authorization", data={"client_id": "arya"},
                                 headers={**TLS, "Origin": "https://evil.example"})
    assert response.status == 403
    data = await codes(client)
    assert service.pending[data["device_code"]]["decision"] is None
    assert await decide(service, "WRNG-CODE") is None
    assert await decide(service, data["user_code"]) is True
    assert await decide(service, data["user_code"], False) is False
    assert service.pending[data["device_code"]]["label"] == "Kitchen"


@pytest.mark.parametrize("url", ["", "http://voice.example/dashboard"])
async def test_no_dashboard_address_no_codes(tmp_path, url):
    service = DeviceOAuth(store=CredentialStore(tmp_path / "credentials.db"), public_url=lambda: url)
    app = web.Application()
    service.wire(app)
    async with TestClient(TestServer(app)) as client:
        response = await client.post(OAUTH_PREFIX + "/device_authorization", headers=TLS, data={"client_id": "arya"})
        assert response.status == 503 and service.pending == {}


async def test_dashboard_routes_decide_list_and_revoke(oauth, monkeypatch):
    from contextlib import asynccontextmanager
    import importlib.util
    from pathlib import Path
    from types import SimpleNamespace
    from fastapi import HTTPException
    from hermes_cli import gateway_client, gateway_runtime

    service, http = oauth
    spec = importlib.util.spec_from_file_location(
        "converse_dashboard_api", Path(device_oauth.__file__).parent / "dashboard" / "plugin_api.py")
    api = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(api)
    endpoint = object()
    monkeypatch.setattr(gateway_runtime, "discover_gateway_endpoint", lambda home: SimpleNamespace(endpoint=endpoint))
    monkeypatch.setenv("API_SERVER_KEY", "test-dashboard-key")

    async def rpc(method, **params):
        assert method == "plugin.hermes-converse.devices.manage"
        return await service.management_rpc(params)

    @asynccontextmanager
    async def connect(**kwargs):
        assert kwargs == {"endpoint": endpoint}
        yield SimpleNamespace(rpc=rpc)

    monkeypatch.setattr(gateway_client, "connect_gateway", connect)
    data = await codes(http)
    assert (await service.management_rpc({"action": "credentials"}))["status_code"] == 403
    with pytest.raises(HTTPException) as unknown:
        await api.check(api.UserCode(user_code="WRNG-CODE"))
    assert unknown.value.status_code == 400
    assert await api.check(api.UserCode(user_code=data["user_code"])) == {"status": "pending"}
    ready(service, data["device_code"])
    assert (await (await poll(http, data["device_code"])).json())["error"] == "authorization_pending"
    assert await api.decide(api.Decision(user_code=data["user_code"].lower(), approved=True)) == {"status": "approved"}
    with pytest.raises(HTTPException) as conflict:
        await api.decide(api.Decision(user_code=data["user_code"], approved=False))
    assert conflict.value.status_code == 409
    ready(service, data["device_code"])
    token = (await (await poll(http, data["device_code"])).json())["access_token"]
    row, = (await api.credentials())["credentials"]
    assert row["label"] == "Arya voice client"
    assert (await service.management_rpc({"action": "revoke", "key": token, "id": row["id"]}))["status_code"] == 403
    assert await api.revoke(row["id"]) == {"status": "revoked"}
    assert await service.validate(token) is None


def test_forwarding_headers_only_trusted_on_loopback():
    request = make_mocked_request("POST", OAUTH_PREFIX + "/token", headers=TLS)
    request._cache["remote"] = "203.0.113.5"
    with pytest.raises(web.HTTPForbidden):
        DeviceOAuth._secure(request)


async def test_dashboard_code_guess_limit(oauth):
    service, _ = oauth
    for _ in range(10):
        assert await decide(service, "UNKNOWN") is None
    with pytest.raises(web.HTTPTooManyRequests):
        await decide(service, "UNKNOWN")


async def test_capacity_limits(oauth):
    service, client = oauth
    for _ in range(10):
        await codes(client)
    response = await client.post(OAUTH_PREFIX + "/device_authorization", headers=TLS, data={"client_id": "arya"})
    assert response.status == 429 and response.headers["Retry-After"] == "60"
    service.attempts.clear()
    service.pending.update({str(i): {"expires_at": time.time() + 900} for i in range(256)})
    response = await client.post(OAUTH_PREFIX + "/device_authorization", headers=TLS, data={"client_id": "arya"})
    assert response.status == 429


def test_credential_persistence_profile_isolation_and_revocation(tmp_path):
    path = tmp_path / "credentials.db"
    store = CredentialStore(path)
    token = store.issue("Kitchen")
    identity = store.validate(token)
    assert identity
    assert os.stat(path).st_mode & 0o777 == 0o600
    store.close()
    store = CredentialStore(path)
    assert store.validate(token) == identity
    other = CredentialStore(tmp_path / "other-profile.db")
    assert other.validate(token) is None
    other.close()
    assert token.encode() not in path.read_bytes()
    store.revoke(identity)
    assert store.validate(token) is None
    store.close()


@pytest.mark.parametrize("change", ["signature", "algorithm", "issuer", "audience", "subject", "issued", "jti", "expired"])
def test_jwt_validation(tmp_path, change):
    store = CredentialStore(tmp_path / "credentials.db")
    token = store.issue("Kitchen")
    claims = jwt.decode(token, options={"verify_signature": False})
    key = bytes.fromhex(store._metadata()["signing_key"])
    algorithm = "HS256"
    if change == "signature":
        key = b"x" * 32
    elif change == "algorithm":
        algorithm = "HS384"
    elif change == "issuer":
        claims["iss"] = "another-profile"
    elif change == "audience":
        claims["aud"] = "admin"
    elif change == "subject":
        claims["sub"] = "unknown-credential"
    elif change == "issued":
        claims["iat"] = int(time.time()) + 3600
    elif change == "jti":
        del claims["jti"]
    else:
        claims["exp"] = int(time.time()) - 1
    assert store.validate(jwt.encode(claims, key, algorithm=algorithm)) is None
    store.close()


def test_idle_revocation_preserves_unknown_attributes(tmp_path):
    store = CredentialStore(tmp_path / "credentials.db")
    token = store.issue("Kitchen")
    identity = store.validate(token)
    db = store._connection()
    attrs = {"label": "Kitchen", "created_at": 0, "last_used_at": int(time.time()) - 120, "future": True}
    db.execute("UPDATE credentials SET attributes=? WHERE id=?", (json.dumps(attrs), identity))
    db.commit()
    assert store.validate(token) == identity
    raw, = db.execute("SELECT attributes FROM credentials WHERE id=?", (identity,)).fetchone()
    assert json.loads(raw)["future"] is True
    attrs["last_used_at"] = int(time.time()) - IDLE_SECONDS
    db.execute("UPDATE credentials SET attributes=? WHERE id=?", (json.dumps(attrs), identity))
    db.commit()
    assert store.validate(token) is None and store.list() == []
    store.close()


async def test_restart_discards_only_pending_grants(tmp_path):
    path = tmp_path / "credentials.db"
    first = DeviceOAuth(store=CredentialStore(path))
    token = await asyncio.to_thread(first.store.issue, "Kitchen")
    app = web.Application()
    first.public_url = lambda: DASHBOARD
    first.wire(app)
    async with TestClient(TestServer(app)) as http:
        unfinished = await codes(http)
    await asyncio.to_thread(first.store.close)
    second = DeviceOAuth(store=CredentialStore(path))
    assert second.pending == {}
    assert await decide(second, unfinished["user_code"]) is None
    assert await second.validate(token)
    await asyncio.to_thread(second.store.close)


@pytest.mark.parametrize("browser", [False, True])
@pytest.mark.parametrize("background_reader", [False, True])
async def test_voice_jwt_ready_catalog_download_and_revocation(tmp_path, monkeypatch, browser, background_reader):
    import hermes_cli.inventory as inventory
    from tests.test_route import Harness
    from tests.test_arbitrate_integration import _patch

    fake = _patch(monkeypatch)
    inventory_calls = []

    def build(context, **kwargs):
        inventory_calls.append(kwargs)
        return {"model": "agent", "provider": "litellm", "providers": [
            {"slug": "litellm", "name": "LiteLLM", "models": ["agent"], "api_key": "private"}]}

    monkeypatch.setattr(inventory, "load_picker_context", lambda: object())
    monkeypatch.setattr(inventory, "build_model_options_payload", build)
    harness = Harness(fake)
    harness.route._oauth.store = CredentialStore(tmp_path / "credentials.db")
    token = await asyncio.to_thread(harness.route._oauth.store.issue, "Kitchen")
    identity = await harness.route._oauth.validate(token)
    other_token = await asyncio.to_thread(harness.route._oauth.store.issue, "Other")
    model = tmp_path / "wake.onnx"
    model.write_bytes(b"wake-model")
    monkeypatch.setattr(harness.route._wake_words, "file", lambda slug, filename: model)
    async with harness as client:
        sockets = []
        for name, key in (("Kitchen", token), ("Den", token), ("Other", other_token)):
            protocols = ("hermes-voice-v1", "hermes-key." + key) if browser else ()
            ws = await client.ws_connect("/v1/audio/converse", protocols=protocols)
            await ws.send_json({"type": "start", "assistant_name": "Arya", "device_name": name,
                                "models": True, **({} if browser else {"key": key})})
            response = await ws.receive_json(timeout=3)
            assert response["type"] == "ready"
            assert response["model_catalog"]["providers"] == [
                {"slug": "litellm", "name": "LiteLLM", "models": ["agent"]}]
            assert "private" not in json.dumps(response)
            sockets.append(ws)
        assert inventory_calls == [{"include_unconfigured": False, "refresh": False}] * 3
        response = await client.get("/v1/audio/wake/hey_arya/wake.onnx", headers={"Authorization": f"Bearer {token}"})
        assert response.status == 200 and await response.read() == b"wake-model"

        async def receive_revocation(ws):
            assert (await ws.receive_json(timeout=3)) == {"type": "error", "error": "unauthorized"}
            assert (await ws.receive(timeout=3)).type == web.WSMsgType.CLOSE
            assert ws.close_code == 4401

        readers = [asyncio.create_task(receive_revocation(ws)) for ws in sockets[:2]] if background_reader else []
        revoked = asyncio.create_task(harness.route._oauth.manage("revoke", {"id": identity}))
        if readers:
            await asyncio.gather(*readers)
        else:
            for ws in sockets[:2]:
                await receive_revocation(ws)
        assert await revoked
        assert not sockets[2].closed
        assert await harness.route._oauth.validate(other_token)
        response = await client.get("/v1/audio/wake/hey_arya/wake.onnx", headers={"Authorization": f"Bearer {token}"})
        assert response.status == 401
        if browser:
            from aiohttp import WSServerHandshakeError
            with pytest.raises(WSServerHandshakeError) as error:
                await client.ws_connect("/v1/audio/converse", protocols=("hermes-voice-v1", "hermes-key." + token))
            assert error.value.status == 401
        else:
            ws = await client.ws_connect("/v1/audio/converse")
            await ws.send_json({"type": "start", "key": token, "assistant_name": "Arya", "device_name": "Kitchen"})
            assert (await ws.receive_json())["error"] == "unauthorized"
            assert (await ws.receive()).data == 4401
        await sockets[2].close()


async def test_revocation_while_conversation_setup_is_waiting(tmp_path, monkeypatch):
    from tests.test_route import Harness
    from tests.test_arbitrate_integration import _patch

    harness = Harness(_patch(monkeypatch))
    harness.route._oauth.store = CredentialStore(tmp_path / "credentials.db")
    token = await asyncio.to_thread(harness.route._oauth.store.issue, "Waiting client")
    identity = await harness.route._oauth.validate(token)
    entered, release = asyncio.Event(), asyncio.Event()

    async def gateway_wait():
        entered.set()
        await release.wait()
        return None

    monkeypatch.setattr(harness.route, "_gateway", gateway_wait)
    try:
        async with harness as client:
            ws = await client.ws_connect("/v1/audio/converse")
            await ws.send_json({"type": "start", "key": token, "assistant_name": "Arya", "device_name": "Waiting"})
            await asyncio.wait_for(entered.wait(), timeout=3)
            revoked = asyncio.create_task(harness.route._oauth.manage("revoke", {"id": identity}))
            assert (await ws.receive_json(timeout=3)) == {"type": "error", "error": "unauthorized"}
            assert (await ws.receive(timeout=3)).type == web.WSMsgType.CLOSE
            assert ws.close_code == 4401
            assert await asyncio.wait_for(revoked, timeout=3)
    finally:
        release.set()


@pytest.mark.parametrize("choice", ["Approve", "Deny"])
async def test_webapp_device_page(oauth, choice):
    playwright = pytest.importorskip("playwright.async_api")
    service, client = oauth
    service.public_url = lambda: "https://voice.example/nested/ui"
    data = await codes(client)
    destination = data["verification_uri"]
    assets = Path(__file__).parents[1] / "dashboard" / "dist"
    mount = "/nested/ui"
    signed_in = False
    requests = []

    async def serve(route):
        request = route.request
        requests.append(request.url)
        path = urlsplit(request.url).path
        if path in (mount + "/dashboard-plugins/hermes-converse/dist/device.html",
                    mount + "/dashboard-plugins/hermes-converse/dist/device.js"):
            await route.fulfill(path=assets / Path(path).name)
        elif path == mount + "/login":
            await route.fulfill(content_type="text/html", body="Test sign-in")
        elif path.startswith(mount + "/api/plugins/hermes-converse/"):
            if not signed_in:
                await route.fulfill(status=401, json={})
                return
            try:
                result = await service.manage(Path(path).name, request.post_data_json or {})
            except web.HTTPException as exc:
                await route.fulfill(status=exc.status, json={})
            else:
                await route.fulfill(json=result)
        else:
            await route.abort()

    async with playwright.async_playwright() as pw:
        browser = await pw.chromium.launch()
        try:
            page = await browser.new_page(viewport={"width": 360, "height": 720})
            page.set_default_timeout(5000)
            await page.route("**/*", serve)
            await page.goto(destination, wait_until="commit")
            await page.wait_for_url("https://voice.example/nested/ui/login?*")
            next_path, = parse_qs(urlsplit(page.url).query)["next"]
            assert urlsplit(next_path).path == urlsplit(destination).path
            signed_in = True
            await page.goto("https://voice.example" + next_path)
            field = page.locator("#voice-code")
            await field.fill(data["user_code"].replace("-", "").lower())
            await page.get_by_role("button", name="Continue").click()
            await page.get_by_text(data["user_code"], exact=True).wait_for()
            assert service.pending[data["device_code"]]["decision"] is None
            await page.locator("#voice-label").fill("Kitchen")
            await page.get_by_role("button", name=choice).click()
            message = "Approved. Return to your voice client." if choice == "Approve" else "Request denied."
            await page.get_by_text(message, exact=True).wait_for()
            assert all(data["user_code"] not in url and data["device_code"] not in url for url in requests)
            ready(service, data["device_code"])
            response = await poll(client, data["device_code"])
            if choice == "Approve":
                assert response.status == 200
                assert (await service.manage("credentials", {}))["credentials"][0]["label"] == "Kitchen"
            else:
                assert (await response.json())["error"] == "access_denied"
        finally:
            await browser.close()
