"""RFC 8628 through Authlib, with aiohttp transport. Codes are approved in the Hermes dashboard."""
from __future__ import annotations

import asyncio
from collections import deque
import contextlib
import ipaddress
import logging
import time
from urllib.parse import parse_qsl, urlencode

from aiohttp import web
from yarl import URL
from authlib.oauth2.rfc6749 import AuthorizationServer, OAuth2Request
from authlib.oauth2.rfc6749.errors import InvalidGrantError, InvalidScopeError, OAuth2Error
from authlib.oauth2.rfc6749.requests import BasicOAuth2Payload
from authlib.oauth2.rfc8628 import DeviceAuthorizationEndpoint, DeviceCodeGrant, DeviceCredentialDict
from authlib.oauth2.rfc8628.device_code import DEVICE_CODE_GRANT_TYPE
from authlib.oauth2.rfc8628.errors import SlowDownError

from authlib.oauth2.rfc7636 import CodeChallenge

from .code_grant import BrowserGrants, VoiceCodeGrant
from .device_credentials import CredentialStore

OAUTH_PREFIX = "/v1/audio/oauth"
DEVICE_PAGE = "/dashboard-plugins/hermes-converse/dist/device.html"
# Both Hermes UIs serve plugin assets. Only the classic dashboard routes plugin tabs.
LOGIN_PAGE = "/dashboard-plugins/hermes-converse/dist/login.html"
logger = logging.getLogger(__name__)
NO_STORE = {"Cache-Control": "no-store", "Pragma": "no-cache"}


async def _read_body(request, limit):
    body = bytearray()
    while chunk := await request.content.read(min(4096, limit + 1 - len(body))):
        body.extend(chunk)
        if len(body) > limit:
            raise web.HTTPBadRequest(text='{"error":"invalid_request"}', content_type="application/json",
                                     headers=NO_STORE)
    return bytes(body)


async def _oauth_work(function, *args):
    # A disconnected HTTP caller must not release the grant lock while its
    # short worker transaction is still issuing a token and consuming the code.
    task = asyncio.create_task(asyncio.to_thread(function, *args))
    cancelled = False
    while True:
        try:
            result = await asyncio.shield(task)
            break
        except asyncio.CancelledError:
            if task.cancelled():
                raise
            cancelled = True
    if cancelled:
        raise asyncio.CancelledError
    return result


class _TokenLogFilter(logging.Filter):
    def filter(self, record):
        # Authlib's grant debug log includes the entire issued bearer token.
        if record.msg == "Issue token %r to %r":
            record.msg, record.args = "Voice OAuth token issued", ()
        return True


logging.getLogger("authlib.oauth2.rfc8628.device_code").addFilter(_TokenLogFilter())


logging.getLogger("authlib.oauth2.rfc6749.grants.authorization_code").addFilter(_TokenLogFilter())


class _Request(OAuth2Request):
    @property
    def form(self):
        return self.payload.data


class _Client:
    def get_allowed_scope(self, scope):
        return None if scope else ""

    def get_client_id(self):
        return "arya"

    def check_endpoint_auth_method(self, method, endpoint):
        return method == "none"

    def check_grant_type(self, grant_type):
        return grant_type == DEVICE_CODE_GRANT_TYPE


class _DeviceEndpoint(DeviceAuthorizationEndpoint):
    CLIENT_AUTH_METHODS = ["none"]
    EXPIRES_IN = 900

    def create_endpoint_response(self, request):
        status, data, headers = super().create_endpoint_response(request)
        # Use manual code entry; avoid putting even the short user code in URLs/access logs.
        data.pop("verification_uri_complete", None)
        return status, data, headers

    def get_verification_uri(self):
        return self.server.verification_uri

    def generate_user_code(self):
        while True:
            code = super().generate_user_code()
            if not any(c["user_code"] == code for c in self.server.owner.pending.values()):
                return code

    def save_device_credential(self, client_id, scope, data):
        self.server.owner.pending[data["device_code"]] = DeviceCredentialDict(
            client_id=client_id, scope=scope, user_code=data["user_code"],
            expires_at=time.time() + self.EXPIRES_IN, next_poll=time.monotonic() + self.INTERVAL,
            interval=self.INTERVAL, decision=None, label="Arya voice client")


class _DeviceGrant(DeviceCodeGrant):
    TOKEN_ENDPOINT_AUTH_METHODS = ["none"]

    def query_device_credential(self, device_code):
        credential = self.server.owner.pending.get(device_code)
        if credential is None:
            raise InvalidGrantError()
        return credential

    def query_user_grant(self, user_code):
        for credential in self.server.owner.pending.values():
            if credential["user_code"] == user_code and credential["decision"] is not None:
                return credential, credential["decision"]
        return None

    def should_slow_down(self, credential):
        now = time.monotonic()
        early = now < credential["next_poll"]
        if early:
            credential["interval"] += 5
        credential["next_poll"] = now + credential["interval"]
        return early

    def validate_device_credential(self, credential):
        # Authlib checks the pending interval only before approval. Enforce it for
        # approved grants too, without masking terminal denial/expiry responses.
        if not credential.is_expired() and credential["decision"] is True:
            if self.should_slow_down(credential):
                raise SlowDownError()
        return super().validate_device_credential(credential)


class _Server(AuthorizationServer):
    def __init__(self, owner):
        super().__init__()
        self.owner = owner
        self.verification_uri = ""
        self.register_endpoint(_DeviceEndpoint)
        self.register_grant(_DeviceGrant)
        self.register_grant(VoiceCodeGrant, [CodeChallenge(required=True)])
        self.register_token_generator("default", self._generate)

    def query_client(self, client_id):
        return _Client() if client_id == "arya" else self.owner.browser.client(client_id)

    def validate_requested_scope(self, scope):
        if scope:
            raise InvalidScopeError()

    def _generate(self, **kwargs):
        user = kwargs["user"]
        token = self.owner.store.issue(user["label"], identity=user.get("identity"))
        return {"access_token": token, "token_type": "Bearer"}

    def save_token(self, token, request):
        # Serialization by DeviceOAuth.lock makes redemption single-use.
        if request.payload.grant_type == DEVICE_CODE_GRANT_TYPE:
            self.owner.pending.pop(request.payload.data["device_code"], None)

    def create_oauth2_request(self, request):
        return request

    def handle_response(self, status, body, headers):
        return status, body, headers

    def send_signal(self, *args, **kwargs):
        pass


def _dashboard_public_url():
    from hermes_cli.dashboard_auth.prefix import resolve_public_url
    return resolve_public_url()


class DeviceOAuth:
    def __init__(self, *, store=None, public_url=None, settings=lambda key, default: default):
        self.store = store or CredentialStore()
        self.public_url = public_url or _dashboard_public_url
        self.browser = BrowserGrants(settings)
        self.pending = {}
        self.lock = asyncio.Lock()
        self.server = _Server(self)
        self.sockets = {}  # credential ID -> authenticated sockets
        self.attempts = {}
        self.loop = None

    def wire(self, app):
        app.router.add_get(OAUTH_PREFIX + "/authorize", self.browser_authorize)
        app.router.add_post(OAUTH_PREFIX + "/device_authorization", self.authorize)
        app.router.add_post(OAUTH_PREFIX + "/token", self.token)
        app.cleanup_ctx.append(self.lifecycle)

    async def lifecycle(self, app):
        self.loop = asyncio.get_running_loop()
        task = asyncio.create_task(self._keep_connected_active())
        yield
        self.loop = None
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        for identity in list(self.sockets):
            await self._close_sockets(identity)
        self.pending.clear()
        self.browser.requests.clear()
        self.browser.codes.clear()
        await asyncio.to_thread(self.store.close)

    async def _keep_connected_active(self):
        while True:
            await asyncio.sleep(60)
            async with self.lock:
                for identity in list(self.sockets):
                    if not await asyncio.to_thread(self.store.touch, identity):
                        await self._close_sockets(identity)

    @staticmethod
    def _secure(request, *, check_origin=True):
        # A local TLS-terminating proxy must overwrite X-Forwarded-Proto and preserve Host.
        # Never trust forwarding headers sent directly by remote clients.
        try:
            local_proxy = ipaddress.ip_address(request.remote or "").is_loopback
        except ValueError:
            local_proxy = False
        if not request.secure and not (local_proxy and request.headers.get("X-Forwarded-Proto") == "https"):
            raise web.HTTPForbidden(text="HTTPS required", headers=NO_STORE)
        origin = request.headers.get("Origin")
        if check_origin and origin and origin != f"https://{request.host}":
            raise web.HTTPForbidden(text="Origin refused", headers=NO_STORE)

    def _limit(self, peer, action, count):
        now = time.monotonic()
        # Bound memory even when exposed directly to many distinct source addresses.
        for key in list(self.attempts):
            if not self.attempts[key] or now - self.attempts[key][-1] >= 60:
                del self.attempts[key]
        key = (peer, action)
        if key not in self.attempts and len(self.attempts) >= 1024:
            raise web.HTTPTooManyRequests(headers={**NO_STORE, "Retry-After": "60"})
        attempts = self.attempts.setdefault(key, deque())
        while attempts and now - attempts[0] >= 60:
            attempts.popleft()
        if len(attempts) >= count:
            raise web.HTTPTooManyRequests(headers={**NO_STORE, "Retry-After": "60"})
        attempts.append(now)

    async def _oauth_request(self, request, *, token=False):
        self._secure(request, check_origin=not token)
        if request.content_type != "application/x-www-form-urlencoded":
            raise web.HTTPBadRequest(text='{"error":"invalid_request"}', content_type="application/json",
                                     headers=NO_STORE)
        raw = await _read_body(request, 8192)
        try:
            pairs = parse_qsl(raw.decode("utf-8"), keep_blank_values=True, max_num_fields=32)
        except (ValueError, UnicodeError):
            raise web.HTTPBadRequest(text='{"error":"invalid_request"}', content_type="application/json",
                                     headers=NO_STORE) from None
        if len({key for key, _ in pairs}) != len(pairs):
            raise web.HTTPBadRequest(text='{"error":"invalid_request"}', content_type="application/json",
                                     headers=NO_STORE)
        oauth = _Request("POST", f"https://{request.host}{request.path}", headers=dict(request.headers))
        oauth.payload = BasicOAuth2Payload({k: v for k, v in pairs if v})
        return oauth

    def _respond(self, result):
        status, body, headers = result
        headers = {k: v for k, v in headers if k.lower() != "content-type"}
        return web.json_response(body, status=status, headers={**headers, **NO_STORE})

    async def browser_authorize(self, request):
        self._secure(request)
        self._limit(request.remote, "authorize", 10)
        base = await asyncio.to_thread(self.public_url)
        if not base or not base.startswith("https://"):
            return web.json_response({"error": "temporarily_unavailable"}, status=503, headers=NO_STORE)
        query = request.query
        if len(query) != len(set(query)) or len(request.query_string) > 4096:
            return web.json_response({"error": "invalid_request"}, status=400, headers=NO_STORE)
        async with self.lock:
            try:
                handle = await _oauth_work(self.browser.begin, query, f"https://{request.host}")
            except OAuth2Error as error:
                if not error.redirect_uri:
                    return web.json_response(dict(error.get_body()), status=400, headers=NO_STORE)
                params = {"error": error.error, "iss": f"https://{request.host}"}
                if error.state:
                    params["state"] = error.state
                raise web.HTTPFound(location=error.redirect_uri + "?" + urlencode(params),
                                    headers={**NO_STORE, "Referrer-Policy": "no-referrer"}) from None
        raise web.HTTPFound(location=base.rstrip("/") + LOGIN_PAGE + "?login=" + handle,
                            headers={**NO_STORE, "Referrer-Policy": "no-referrer"})

    async def authorize(self, request):
        oauth = await self._oauth_request(request)
        self._limit(request.remote, "authorize", 10)
        base = await asyncio.to_thread(self.public_url)
        if not base or not base.startswith("https://"):
            logger.warning("converse: voice clients cannot be linked until dashboard.public_url is set")
            raise web.HTTPServiceUnavailable(text='{"error":"temporarily_unavailable"}',
                                             content_type="application/json", headers=NO_STORE)
        async with self.lock:
            # Retain expired entries briefly so polling returns expired_token, then reclaim them.
            now = time.time()
            self.pending = {k: v for k, v in self.pending.items() if v["expires_at"] + 900 > now}
            if len(self.pending) >= 256:
                raise web.HTTPTooManyRequests(headers={**NO_STORE, "Retry-After": "60"})
            self.server.verification_uri = base.rstrip("/") + DEVICE_PAGE
            result = await _oauth_work(self.server.create_endpoint_response, "device_authorization", oauth)
        return self._respond(result)

    async def token(self, request):
        oauth = await self._oauth_request(request, token=True)
        origin = request.headers.get("Origin")
        if origin and origin != f"https://{request.host}":
            data = oauth.payload
            client = await asyncio.to_thread(self.browser.client, data.client_id)
            allowed = None
            if client and data.grant_type == "authorization_code" and data.redirect_uri in client.redirect_uris:
                if data.client_id == "arya-android":
                    allowed = "https://localhost"
                elif data.client_id == "arya-web":
                    allowed = str(URL(data.redirect_uri).origin())
            if origin != allowed:
                raise web.HTTPForbidden(headers=NO_STORE)
        self._limit(request.remote, "token", 120)
        async with self.lock:
            result = await _oauth_work(self.server.create_token_response, oauth)
        return self._respond(result)

    async def manage(self, action, params):
        """Run credential management on the event loop that owns pending grants and sockets."""
        async with self.lock:
            if action in ("inspect_login", "decide_login"):
                return await _oauth_work(self.browser.consent, action, params.get("handle"), params.get("approved"))
            if action == "credentials":
                return {"credentials": await asyncio.to_thread(self.store.list)}
            if action == "revoke":
                identity = params.get("id")
                if not isinstance(identity, str):
                    raise web.HTTPBadRequest(text="Missing credential ID")
                # A disconnected client can request cleanup before its exchange acquires the lock.
                for code, pending in list(self.browser.codes.items()):
                    if pending.credential_id == identity:
                        del self.browser.codes[code]
                await asyncio.to_thread(self.store.revoke, identity)
                await self._close_sockets(identity)
                return {"status": "revoked"}
            if action not in ("check", "decide"):
                raise web.HTTPBadRequest(text="Unknown action")
            self._limit("dashboard", "decide", 10)
            code, label, approved = params.get("user_code"), params.get("label"), params.get("approved")
            if not isinstance(code, str) or len(code) > 16:
                raise web.HTTPBadRequest(text="Invalid code")
            if action == "decide" and (type(approved) is not bool
                    or not isinstance(label, str) or not label.strip() or len(label) > 100
                    or any(ord(c) < 32 for c in label)):
                raise web.HTTPBadRequest(text="Invalid code, decision or label")
            code = code.strip().upper()
            for grant in self.pending.values():
                if grant["user_code"] == code and not grant.is_expired():
                    if grant["decision"] is not None:
                        raise web.HTTPConflict(text="Code already decided")
                    if action == "check":
                        return {"status": "pending"}
                    grant.update(decision=approved, label=label.strip())
                    return {"status": "approved" if approved else "denied"}
            raise web.HTTPBadRequest(text="Unknown or expired code")

    async def management_rpc(self, params, *, session_id=None):
        # Hermes dispatches plugin RPC in a worker loop. Only the API-server loop owns live grants.
        # session:control also admits non-dashboard peers. Require the dashboard backend's profile key.
        import hmac
        from hermes_cli.config import get_env_value
        key = await asyncio.to_thread(get_env_value, "API_SERVER_KEY")
        candidate = params.get("key")
        if not key or not isinstance(candidate, str) or not hmac.compare_digest(key.encode(), candidate.encode()):
            return {"error": "Permission denied", "status_code": 403}
        loop = self.loop
        if loop is None or not loop.is_running():
            return {"error": "Voice gateway unavailable", "status_code": 503}
        try:
            future = asyncio.run_coroutine_threadsafe(self.manage(params.get("action"), params), loop)
            return await asyncio.wrap_future(future)
        except web.HTTPException as exc:
            return {"error": exc.reason if exc.status == 429 else exc.text, "status_code": exc.status}

    async def _close_sockets(self, identity):
        sockets = self.sockets.pop(identity, set())
        for ws in sockets:
            # The connection owner must close after its receive pump has stopped.
            # Closing here races that owner's normal teardown/HTTP finalization.
            ws._voice_revoked = True
            ws._voice_request_task.cancel()

        async def closed(ws):
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(ws._voice_closed.wait(), timeout=3)
        await asyncio.gather(*(closed(ws) for ws in sockets))

    async def validate(self, candidate):
        if not isinstance(candidate, str) or len(candidate) > 8192 or candidate.count(".") != 2:
            return None
        async with self.lock:
            return await asyncio.to_thread(self.store.validate, candidate)

    async def attach(self, ws, candidate):
        async with self.lock:
            identity = await asyncio.to_thread(self.store.validate, candidate)
            if identity is not None:
                ws._voice_revoked = False
                ws._voice_request_task = asyncio.current_task()
                ws._voice_closed = asyncio.Event()
                self.sockets.setdefault(identity, set()).add(ws)
            return identity

    def detach(self, ws, identity):
        sockets = self.sockets.get(identity)
        if sockets is not None:
            sockets.discard(ws)
            if not sockets:
                self.sockets.pop(identity, None)
