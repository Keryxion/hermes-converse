"""Public Web and Android authorization-code registrations, with Authlib's S256 exchange."""
from dataclasses import dataclass, field
import re
import secrets
import time
import uuid
from urllib.parse import urlencode, urlsplit

from aiohttp import web
from authlib.oauth2.rfc6749.errors import InvalidRequestError, InvalidScopeError, UnsupportedResponseTypeError
from authlib.oauth2.rfc6749.grants import AuthorizationCodeGrant

CLIENT_LABELS = {"arya-web": "Arya Web", "arya-android": "Arya Android",
                 "arya-ios": "Arya iOS", "arya-macos": "Arya macOS"}
NATIVE_CALLBACKS = {f"arya-{platform}": f"https://arya.keryxion.dev/{platform}/callback"
                    for platform in ("android", "ios", "macos")}



def callback_url(value):
    # Registration is operator-controlled. Reject ambiguous URL forms across browser and server parsers.
    if not isinstance(value, str) or not value.startswith("https://") or re.search(r"[\\\s?#@*\x00-\x1f\x7f]", value):
        return ""
    try:
        parts = urlsplit(value)
        if parts.hostname and parts.path.startswith("/") and parts.port != 0:
            return value
    except ValueError:
        pass
    return ""


@dataclass
class CodeClient:
    client_id: str
    redirect_uris: tuple[str, ...]

    def get_client_id(self):
        return self.client_id

    def check_endpoint_auth_method(self, method, endpoint):
        return method == "none" and endpoint == "token"

    def check_grant_type(self, grant_type):
        return grant_type == "authorization_code"


@dataclass
class Code:
    client_id: str
    redirect_uri: str
    code_challenge: str
    state: str
    issuer: str
    expires: float
    # The signed-in dashboard can revoke this grant even if the client loses the token response.
    credential_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    code_challenge_method = "S256"

    def get_redirect_uri(self):
        return self.redirect_uri

    def get_scope(self):
        return ""


class VoiceCodeGrant(AuthorizationCodeGrant):
    TOKEN_ENDPOINT_AUTH_METHODS = ["none"]

    def query_authorization_code(self, code, client):
        record = self.server.owner.browser.codes.get(code)
        if (record and record.expires > time.monotonic() and record.client_id == client.client_id
                and record.redirect_uri in client.redirect_uris):
            return record

    def authenticate_user(self, authorization_code):
        return {"label": CLIENT_LABELS[authorization_code.client_id],
                "identity": authorization_code.credential_id}

    def delete_authorization_code(self, authorization_code):
        self.server.owner.browser.codes.pop(self.request.form["code"], None)


class BrowserGrants:
    def __init__(self, settings):
        self.settings = settings
        self.requests = {}
        self.codes = {}

    def client(self, client_id):
        if client_id == "arya-web":
            value = self.settings("web_redirect_uri", "")
            candidates = value.split() if isinstance(value, str) else []
        elif client_id in NATIVE_CALLBACKS:
            callback = NATIVE_CALLBACKS[client_id]
            if client_id == "arya-android":
                callback = self.settings("android_redirect_uri", "") or callback
            candidates = [callback]
        else:
            return None
        uris = tuple(uri for uri in candidates if callback_url(uri))
        return CodeClient(client_id, uris) if uris else None

    def begin(self, fields, issuer):
        client = self.client(fields.get("client_id"))
        if not client:
            raise InvalidRequestError("The client_id has no registered callback on this Hermes profile.")
        redirect_uri = fields.get("redirect_uri")
        if redirect_uri not in client.redirect_uris:
            raise InvalidRequestError(f"The redirect_uri must exactly match the registered callback for {client.client_id}: {', '.join(client.redirect_uris)}")
        state = fields.get("state", "")
        error = None
        if fields.get("response_type") != "code":
            error = UnsupportedResponseTypeError(fields.get("response_type", ""))
        elif fields.get("scope"):
            error = InvalidScopeError()
        elif (fields.get("code_challenge_method") != "S256"
              or not re.fullmatch(r"[A-Za-z0-9_-]{43}", fields.get("code_challenge", ""))
              or not re.fullmatch(r"[!-~]{1,512}", state)):
            error = InvalidRequestError()
        if error:
            error.redirect_uri = redirect_uri
            error.state = state
            raise error
        now = time.monotonic()
        for records in (self.requests, self.codes):
            for key in [key for key, value in records.items() if value.expires <= now]:
                del records[key]
        if len(self.requests) + len(self.codes) >= 256:
            raise web.HTTPTooManyRequests(headers={"Cache-Control": "no-store", "Retry-After": "60"})
        handle = secrets.token_urlsafe(32)
        self.requests[handle] = Code(client.client_id, redirect_uri, fields["code_challenge"],
                                     fields["state"], issuer, now + 600)
        return handle

    def consent(self, action, handle, approved):
        record = self.requests.get(handle) if isinstance(handle, str) else None
        client = self.client(record.client_id) if record else None
        if not record or record.expires <= time.monotonic() or not client or record.redirect_uri not in client.redirect_uris:
            raise web.HTTPBadRequest(text="Unknown or expired sign-in request")
        if action == "inspect_login":
            return {"client": CLIENT_LABELS[record.client_id], "redirect_uri": record.redirect_uri,
                    "credential_id": record.credential_id}
        if type(approved) is not bool:
            raise web.HTTPBadRequest(text="Missing decision")
        self.requests.pop(handle)
        params = {"state": record.state, "iss": record.issuer}
        if approved:
            code = secrets.token_urlsafe(32)
            record.expires = time.monotonic() + 300
            self.codes[code] = record
            params["code"] = code
        else:
            params["error"] = "access_denied"
        return {"location": record.redirect_uri + "?" + urlencode(params)}
