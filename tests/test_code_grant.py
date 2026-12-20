from urllib.parse import parse_qs, urlsplit

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
import pytest
import pytest_asyncio
from yarl import URL

from hermes_converse.device_credentials import CredentialStore
from hermes_converse.device_oauth import DeviceOAuth, OAUTH_PREFIX

# RFC 7636 Appendix B
VERIFIER = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"
CHALLENGE = "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"
TLS = {"X-Forwarded-Proto": "https"}
WEB = "https://Client.Example:443/callback"  # browser Origin omits the default port
PREVIEW = "https://preview.example/"
ANDROID = "https://client.example/app/callback"


@pytest_asyncio.fixture
async def server(tmp_path):
    settings = {"web_redirect_uri": f"{WEB} {PREVIEW}", "android_redirect_uri": ANDROID}
    oauth = DeviceOAuth(store=CredentialStore(tmp_path / "credentials.db"), settings=settings.get,
                        public_url=lambda: "https://dashboard.example/dashboard")
    app = web.Application()
    oauth.wire(app)
    async with TestClient(TestServer(app)) as client:
        yield oauth, client


async def start(client, **changes):
    fields = {"client_id": "arya-web", "redirect_uri": WEB, "response_type": "code", "state": "random-state",
              "code_challenge": CHALLENGE, "code_challenge_method": "S256", **changes}
    return await client.get(OAUTH_PREFIX + "/authorize", params=fields, headers=TLS, allow_redirects=False)


async def exchange(client, code, origin, **changes):
    data = {"grant_type": "authorization_code", "client_id": "arya-web", "redirect_uri": WEB,
            "code_verifier": VERIFIER, "code": code, **changes}
    return await client.post(OAUTH_PREFIX + "/token", headers={**TLS, **({"Origin": origin} if origin else {})}, data=data)


@pytest.mark.parametrize("fields", [
    {"redirect_uri": WEB + "/extra"}, {"redirect_uri": WEB + "?x=1"}, {"client_id": "unknown"},
    {"client_id": "arya-android"},
])
async def test_bad_requests_stay_at_gateway(server, fields):
    _, client = server
    response = await start(client, **fields)
    assert response.status == 400 and "Location" not in response.headers
    body = await response.json()
    assert body["error"] == "invalid_request"
    if fields.get("client_id") == "unknown":
        assert "client_id" in body["error_description"]
    else:
        expected = ANDROID if fields.get("client_id") == "arya-android" else WEB
        assert "redirect_uri" in body["error_description"] and expected in body["error_description"]


@pytest.mark.parametrize("fields,error", [
    ({"state": ""}, "invalid_request"), ({"code_challenge_method": "plain"}, "invalid_request"),
    ({"code_challenge_method": ""}, "invalid_request"), ({"code_challenge": ""}, "invalid_request"),
    ({"response_type": "token"}, "unsupported_response_type"), ({"scope": "admin"}, "invalid_scope"),
])
async def test_authorization_errors_return_to_registered_callback(server, fields, error):
    service, client = server
    response = await start(client, **fields)
    assert response.status == 302 and not service.browser.requests
    location = response.headers["Location"]
    assert str(URL(location).with_query(None)) == str(URL(WEB))
    assert parse_qs(urlsplit(location).query)["error"] == [error]


@pytest.mark.parametrize("client_id,callback,origin", [("arya-web", WEB, "https://client.example"),
                                                       ("arya-web", PREVIEW, "https://preview.example"),
                                                       ("arya-android", ANDROID, "https://localhost"),
                                                       ("arya-ios", "https://arya.keryxion.dev/ios/callback", None),
                                                       ("arya-macos", "https://arya.keryxion.dev/macos/callback", None)])
async def test_code_binding_single_use_and_revocation(server, client_id, callback, origin):
    service, client = server
    fields = {"client_id": client_id, "redirect_uri": callback}
    response = await start(client, **fields)
    assert response.status == 302
    dest = urlsplit(response.headers["Location"])
    assert dest.netloc == "dashboard.example" and dest.path == "/dashboard/link"
    handle, = parse_qs(dest.query)["login"]
    details = await service.manage("inspect_login", {"handle": handle})
    assert details["redirect_uri"] == callback
    params = {"handle": handle, "approved": True}
    location = (await service.manage("decide_login", params))["location"]
    with pytest.raises(web.HTTPBadRequest):
        await service.manage("decide_login", params)
    assert location.startswith(callback + "?")
    auth = parse_qs(urlsplit(location).query)
    assert auth["state"] == ["random-state"] and auth["iss"] == ["https://" + client.make_url("/").raw_authority]
    code, = auth["code"]
    assert (await exchange(client, code, "https://other.example", **fields)).status == 403
    if callback == PREVIEW:
        assert (await exchange(client, code, "https://client.example", **fields)).status == 403
        other = await exchange(client, code, "https://client.example", redirect_uri=WEB)
        assert (await other.json())["error"] == "invalid_grant"
    wrong_callback = {**fields, "redirect_uri": callback + "/other"}
    assert (await exchange(client, code, origin, **wrong_callback)).status == (403 if origin else 400)
    for invalid in ({"code_verifier": ""}, {"code_verifier": "x"*43}):
        assert (await exchange(client, code, origin, **{**fields, **invalid})).status == 400
    r = await exchange(client, code, origin, **fields)
    assert r.status == 200, await r.text()
    token = await r.json()
    assert set(token) == {"access_token", "token_type"} and token["token_type"] == "Bearer"
    identity = await service.validate(token["access_token"])
    assert identity == details["credential_id"]
    await service.manage("revoke", {"id": identity})
    assert await service.validate(token["access_token"]) is None
    assert (await (await exchange(client, code, origin, **fields)).json())["error"] == "invalid_grant"


async def test_denial_expiration_and_client_matching(server):
    service, client = server
    async def handle():
        resp = await start(client)
        return parse_qs(urlsplit(resp.headers["Location"]).query)["login"][0]
    decision = await service.manage("decide_login", {"handle": await handle(), "approved": False})
    assert parse_qs(urlsplit(decision["location"]).query)["error"] == ["access_denied"]
    assert not service.browser.codes
    stale = await handle()
    service.browser.requests[stale].expires = 0
    with pytest.raises(web.HTTPBadRequest):
        await service.manage("inspect_login", {"handle": stale})
    approved = await service.manage("decide_login", {"handle": await handle(), "approved": True})
    code = parse_qs(urlsplit(approved["location"]).query)["code"][0]
    wrong = await exchange(client, code, "https://localhost", client_id="arya-android", redirect_uri=ANDROID)
    assert (await wrong.json())["error"] == "invalid_grant"
    service.browser.codes[code].expires = 0
    assert (await (await exchange(client, code, "https://client.example")).json())["error"] == "invalid_grant"


async def test_revoke_before_exchange_only_cancels_the_selected_code(server):
    service, client = server

    async def approve():
        response = await start(client)
        handle, = parse_qs(urlsplit(response.headers["Location"]).query)["login"]
        details = await service.manage("inspect_login", {"handle": handle})
        decision = await service.manage("decide_login", {"handle": handle, "approved": True})
        code, = parse_qs(urlsplit(decision["location"]).query)["code"]
        return details["credential_id"], code

    identity, code = await approve()
    other, second = await approve()
    assert identity != other
    assert (await service.manage("credentials", {}))["credentials"] == []
    await service.manage("revoke", {"id": identity})
    assert (await exchange(client, code, "https://client.example")).status == 400
    assert (await exchange(client, second, "https://client.example")).status == 200
    assert [row["id"] for row in (await service.manage("credentials", {}))["credentials"]] == [other]

@pytest.mark.parametrize("platform", ["android", "ios", "macos"])
def test_native_registration_without_profile_settings(platform):
    from hermes_converse.code_grant import BrowserGrants
    registration = BrowserGrants({}.get).client(f"arya-{platform}")
    assert registration.redirect_uris == (f"https://arya.keryxion.dev/{platform}/callback",)
