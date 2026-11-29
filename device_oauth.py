"""RFC 8628 through Authlib, with aiohttp transport and profile-local approval hooks."""
from __future__ import annotations

import asyncio
from collections import deque
import contextlib
import ipaddress
import json
import logging
from pathlib import Path
import time
from urllib.parse import parse_qsl

from aiohttp import ClientSession, web
from authlib.oauth2.rfc6749 import AuthorizationServer, OAuth2Request
from authlib.oauth2.rfc6749.errors import InvalidGrantError, InvalidScopeError
from authlib.oauth2.rfc6749.requests import BasicOAuth2Payload
from authlib.oauth2.rfc8628 import DeviceAuthorizationEndpoint, DeviceCodeGrant, DeviceCredentialDict
from authlib.oauth2.rfc8628.device_code import DEVICE_CODE_GRANT_TYPE
from authlib.oauth2.rfc8628.errors import SlowDownError

from .auth import verify_api_key
from .device_credentials import CredentialStore

OAUTH_PREFIX = "/v1/audio/oauth"
DEVICE_PAGE = "/v1/audio/device"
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


class _Client:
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
        self.register_token_generator("default", self._generate)

    def query_client(self, client_id):
        return _Client() if client_id == "arya" else None

    def validate_requested_scope(self, scope):
        if scope:
            raise InvalidScopeError()

    def _generate(self, **kwargs):
        return {"access_token": self.owner.store.issue(kwargs["user"]["label"]), "token_type": "Bearer"}

    def save_token(self, token, request):
        # Serialization by DeviceOAuth.lock makes redemption single-use.
        self.owner.pending.pop(request.payload.data["device_code"], None)

    def create_oauth2_request(self, request):
        return request

    def handle_response(self, status, body, headers):
        return status, body, headers

    def send_signal(self, *args, **kwargs):
        pass


class DeviceOAuth:
    def __init__(self, base_url_resolver, *, store=None):
        self.store = store or CredentialStore()
        self.base_url = base_url_resolver
        self.pending = {}
        self.lock = asyncio.Lock()
        self.server = _Server(self)
        self.sockets = {}  # credential ID -> authenticated sockets
        self.attempts = {}

    def wire(self, app):
        app.router.add_post(OAUTH_PREFIX + "/device_authorization", self.authorize)
        app.router.add_post(OAUTH_PREFIX + "/token", self.token)
        app.router.add_get(DEVICE_PAGE, self.page)
        app.router.add_get(DEVICE_PAGE + ".js", self.script)
        app.router.add_post(DEVICE_PAGE, self.decide)
        app.router.add_get(DEVICE_PAGE + "/credentials", self.credentials)
        app.router.add_delete(DEVICE_PAGE + "/credentials/{id}", self.revoke)
        app.cleanup_ctx.append(self.lifecycle)

    async def lifecycle(self, app):
        task = asyncio.create_task(self._keep_connected_active())
        yield
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        for identity in list(self.sockets):
            await self._close_sockets(identity)
        await asyncio.to_thread(self.store.close)

    async def _keep_connected_active(self):
        while True:
            await asyncio.sleep(60)
            async with self.lock:
                for identity in list(self.sockets):
                    if not await asyncio.to_thread(self.store.touch, identity):
                        await self._close_sockets(identity)

    @staticmethod
    def _secure(request):
        # A local TLS-terminating proxy must overwrite X-Forwarded-Proto and preserve Host.
        # Never trust forwarding headers sent directly by remote clients.
        try:
            local_proxy = ipaddress.ip_address(request.remote or "").is_loopback
        except ValueError:
            local_proxy = False
        if not request.secure and not (local_proxy and request.headers.get("X-Forwarded-Proto") == "https"):
            raise web.HTTPForbidden(text="HTTPS required", headers=NO_STORE)
        origin = request.headers.get("Origin")
        if origin and origin != f"https://{request.host}":
            raise web.HTTPForbidden(text="Origin refused", headers=NO_STORE)

    def _limit(self, request, action, count):
        now = time.monotonic()
        # Bound memory even when exposed directly to many distinct source addresses.
        for key in list(self.attempts):
            if not self.attempts[key] or now - self.attempts[key][-1] >= 60:
                del self.attempts[key]
        key = (request.remote, action)
        if key not in self.attempts and len(self.attempts) >= 1024:
            raise web.HTTPTooManyRequests(headers={**NO_STORE, "Retry-After": "60"})
        attempts = self.attempts.setdefault(key, deque())
        while attempts and now - attempts[0] >= 60:
            attempts.popleft()
        if len(attempts) >= count:
            raise web.HTTPTooManyRequests(headers={**NO_STORE, "Retry-After": "60"})
        attempts.append(now)

    async def _oauth_request(self, request):
        self._secure(request)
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
        oauth = OAuth2Request("POST", f"https://{request.host}{request.path}", headers=dict(request.headers))
        oauth.payload = BasicOAuth2Payload({k: v for k, v in pairs if v})
        return oauth

    def _respond(self, result):
        status, body, headers = result
        headers = {k: v for k, v in headers if k.lower() != "content-type"}
        return web.json_response(body, status=status, headers={**headers, **NO_STORE})

    async def authorize(self, request):
        oauth = await self._oauth_request(request)
        self._limit(request, "authorize", 10)
        async with self.lock:
            # Retain expired entries briefly so polling returns expired_token, then reclaim them.
            now = time.time()
            self.pending = {k: v for k, v in self.pending.items() if v["expires_at"] + 900 > now}
            if len(self.pending) >= 256:
                raise web.HTTPTooManyRequests(headers={**NO_STORE, "Retry-After": "60"})
            self.server.verification_uri = f"https://{request.host}{DEVICE_PAGE}"
            result = await _oauth_work(self.server.create_endpoint_response, "device_authorization", oauth)
        return self._respond(result)

    async def token(self, request):
        oauth = await self._oauth_request(request)
        self._limit(request, "token", 120)
        async with self.lock:
            result = await _oauth_work(self.server.create_token_response, oauth)
        return self._respond(result)

    async def _admin(self, request):
        self._secure(request)
        self._limit(request, "admin", 10)
        if request.method != "GET" and request.headers.get("X-Converse-Device") != "1":
            raise web.HTTPForbidden(headers=NO_STORE)
        scheme, _, key = request.headers.get("Authorization", "").partition(" ")
        async with ClientSession() as http:
            if scheme.lower() != "bearer" or not await verify_api_key(self.base_url(), key, http=http):
                raise web.HTTPUnauthorized(headers=NO_STORE)

    async def page(self, request):
        self._secure(request)
        text = await asyncio.to_thread(Path(__file__).with_name("device.html").read_text)
        return web.Response(text=text, content_type="text/html", headers={**NO_STORE,
            "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; "
                                       "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
            "Referrer-Policy": "no-referrer", "X-Content-Type-Options": "nosniff"})

    async def script(self, request):
        self._secure(request)
        text = await asyncio.to_thread(Path(__file__).with_name("device.js").read_text)
        return web.Response(text=text, content_type="application/javascript", headers={**NO_STORE,
            "X-Content-Type-Options": "nosniff"})

    async def decide(self, request):
        await self._admin(request)
        try:
            data = json.loads(await _read_body(request, 2048))
        except (ValueError, UnicodeError):
            raise web.HTTPBadRequest(headers=NO_STORE)
        if not isinstance(data, dict):
            raise web.HTTPBadRequest(headers=NO_STORE)
        code, label, approved = data.get("user_code"), data.get("label", "Arya voice client"), data.get("approved")
        if (not isinstance(code, str) or len(code) > 16 or type(approved) is not bool
                or not isinstance(label, str) or not label.strip() or len(label) > 100
                or any(ord(c) < 32 for c in label)):
            raise web.HTTPBadRequest(headers=NO_STORE)
        code = code.strip().upper()
        async with self.lock:
            for credential in self.pending.values():
                if credential["user_code"] == code and not credential.is_expired():
                    if credential["decision"] is not None:
                        raise web.HTTPConflict(text="Code already decided", headers=NO_STORE)
                    credential.update(decision=approved, label=label.strip())
                    return web.json_response({"status": "approved" if approved else "denied"}, headers=NO_STORE)
        raise web.HTTPBadRequest(text="Unknown or expired code", headers=NO_STORE)

    async def credentials(self, request):
        await self._admin(request)
        async with self.lock:
            rows = await asyncio.to_thread(self.store.list)
        return web.json_response({"credentials": rows}, headers=NO_STORE)

    async def revoke(self, request):
        await self._admin(request)
        identity = request.match_info["id"]
        async with self.lock:
            await asyncio.to_thread(self.store.revoke, identity)
            await self._close_sockets(identity)
        return web.json_response({"status": "revoked"}, headers=NO_STORE)

    async def _close_sockets(self, identity):
        sockets = self.sockets.pop(identity, set())
        async def close(ws):
            # A peer that stopped reading cannot hold up administrative requests.
            with contextlib.suppress(TimeoutError, ConnectionError, RuntimeError):
                async with asyncio.timeout(0.1):
                    await ws.send_json({"type": "error", "error": "unauthorized"})
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(ws.close(code=4401, message=b"unauthorized"), timeout=1)
        tasks = []
        for ws in sockets:
            ws._voice_close_task = asyncio.create_task(close(ws))
            tasks.append(ws._voice_close_task)
        await asyncio.gather(*tasks)

    async def validate(self, candidate):
        if not isinstance(candidate, str) or len(candidate) > 8192 or candidate.count(".") != 2:
            return None
        async with self.lock:
            return await asyncio.to_thread(self.store.validate, candidate)

    async def attach(self, ws, candidate):
        async with self.lock:
            identity = await asyncio.to_thread(self.store.validate, candidate)
            if identity is not None:
                self.sockets.setdefault(identity, set()).add(ws)
            return identity

    def detach(self, ws, identity):
        sockets = self.sockets.get(identity)
        if sockets is not None:
            sockets.discard(ws)
            if not sockets:
                self.sockets.pop(identity, None)
