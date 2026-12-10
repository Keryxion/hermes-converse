"""``POST /v1/audio/converse/traces`` — client trace export, relayed to the host's collector.

A client posts OTLP/HTTP JSON with the credential it connected with. The server keeps the
collector's address and credentials to itself: it checks the caller, reduces the batch to bounded
span metadata, and forwards it to the host's opted-in monitoring OTLP destination with the host's
own headers. Nothing here is on a voice path; every wait is bounded and a failing collector costs
the caller one short request.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import time
from typing import Any, Awaitable, Callable, Optional

from aiohttp import ClientError, ClientSession, ClientTimeout, web

from .tracing import monitoring_otlp

logger = logging.getLogger(__name__)

ROUTE_PATH = "/v1/audio/converse/traces"
MAX_BODY = 256 * 1024
MAX_SPANS = 512
MAX_ATTRIBUTES = 32
MAX_EVENTS = 32
MAX_NAME = 64
MAX_TEXT = 128
MAX_FORWARDS = 4  # batches in flight to the collector, across every client
FORWARD_TIMEOUT = ClientTimeout(total=5)
RETRY_AFTER = "30"
CLIENT_KINDS = frozenset({"ios", "macos", "esp32", "echo"})
RESOURCE_KEYS = frozenset({"service.name", "service.version", "client.kind"})
_HEX = re.compile(r"[0-9a-f]+\Z")
_WARN_EVERY = 60.0


def _name(raw: Any) -> Optional[str]:
    return raw if isinstance(raw, str) and 0 < len(raw) <= MAX_NAME else None


def _hex_id(raw: Any, length: int) -> Optional[str]:
    if not isinstance(raw, str) or len(raw) != length:
        return None
    raw = raw.lower()
    return raw if _HEX.match(raw) and raw.strip("0") else None


def _uint(raw: Any, bits: int = 64) -> Optional[int]:
    """OTLP/JSON carries 64-bit integers as numbers or as decimal strings."""
    if isinstance(raw, str) and raw.isascii() and raw.isdigit() and len(raw) <= 20:
        raw = int(raw)
    if isinstance(raw, bool) or not isinstance(raw, int):
        return None
    return raw if 0 <= raw < 2 ** bits else None


def _value(raw: Any) -> Optional[dict[str, Any]]:
    """A string, boolean or number; arrays, maps, bytes and long text are dropped."""
    if not isinstance(raw, dict) or len(raw) != 1:
        return None
    (kind, value), = raw.items()
    if kind == "stringValue" and isinstance(value, str) and len(value) <= MAX_TEXT:
        return {kind: value}
    if kind == "boolValue" and isinstance(value, bool):
        return {kind: value}
    if kind == "intValue" and not isinstance(value, bool):
        try:
            number = int(value) if isinstance(value, (int, str)) and len(str(value)) <= 20 else None
        except ValueError:
            number = None
        if number is not None and -2 ** 63 <= number < 2 ** 63:
            return {kind: str(number)}
    if (kind == "doubleValue" and isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value)):
        return {kind: value}
    return None


def _attributes(raw: Any, allowed: Optional[frozenset[str]] = None) -> list[dict[str, Any]]:
    kept: dict[str, dict[str, Any]] = {}
    for item in raw if isinstance(raw, list) else ():
        if len(kept) >= MAX_ATTRIBUTES:
            break
        key = _name(item.get("key")) if isinstance(item, dict) else None
        value = _value(item.get("value")) if key else None
        if value is None or key.startswith("exception.") or (allowed is not None and key not in allowed):
            continue
        kept[key] = value
    return [{"key": key, "value": value} for key, value in kept.items()]


def _events(raw: Any) -> list[dict[str, Any]]:
    kept = []
    for item in raw if isinstance(raw, list) else ():
        if len(kept) >= MAX_EVENTS:
            break
        name = _name(item.get("name")) if isinstance(item, dict) else None
        at = _uint(item.get("timeUnixNano")) if name else None
        if at is None or name == "exception":
            continue
        kept.append({"name": name, "timeUnixNano": str(at),
                     "attributes": _attributes(item.get("attributes"))})
    return kept


def _span(raw: Any) -> Optional[dict[str, Any]]:
    if not isinstance(raw, dict):
        return None
    name = _name(raw.get("name"))
    trace_id, span_id = _hex_id(raw.get("traceId"), 32), _hex_id(raw.get("spanId"), 16)
    start, end = _uint(raw.get("startTimeUnixNano")), _uint(raw.get("endTimeUnixNano"))
    if None in (name, trace_id, span_id, start, end) or end < start:
        return None
    span = {"traceId": trace_id, "spanId": span_id, "name": name, "startTimeUnixNano": str(start),
            "endTimeUnixNano": str(end), "attributes": _attributes(raw.get("attributes")),
            "events": _events(raw.get("events"))}
    if raw.get("parentSpanId"):
        parent = _hex_id(raw["parentSpanId"], 16)
        if parent is None:
            return None
        span["parentSpanId"] = parent
    kind, flags = _uint(raw.get("kind"), 3), _uint(raw.get("flags"), 32)
    if kind is not None and kind <= 5:
        span["kind"] = kind
    if flags is not None:
        span["flags"] = flags
    status = raw.get("status")
    code = _uint(status.get("code"), 2) if isinstance(status, dict) else None
    if code in (1, 2):  # the code only: a status message is free text
        span["status"] = {"code": code}
    return span


def sanitize(payload: Any) -> tuple[dict[str, Any], int, int]:
    """Reduce an OTLP/JSON ``ExportTraceServiceRequest`` to what may leave the server.

    Returns ``(request, kept, rejected)``. A resource keeps its service name, version and
    ``client.kind``; a span keeps its IDs, name, kind, times, flags, status code, and string,
    boolean and number attributes and events within the limits. Links, trace state, status
    messages, exception events and every other field are dropped. A malformed span, a span beyond
    ``MAX_SPANS``, and every span of a resource without a known ``client.kind`` is rejected.
    """
    groups = payload.get("resourceSpans") if isinstance(payload, dict) else None
    if not isinstance(groups, list):
        raise ValueError("not an OTLP trace export")
    kept = rejected = 0
    resources = []
    for group in groups:
        scopes = group.get("scopeSpans") if isinstance(group, dict) else None
        offered = [(scope, span) for scope in (scopes if isinstance(scopes, list) else ())
                   if isinstance(scope, dict)
                   for span in (scope.get("spans") if isinstance(scope.get("spans"), list) else ())]
        resource = group.get("resource") if isinstance(group, dict) else None
        attributes = _attributes(resource.get("attributes") if isinstance(resource, dict) else None,
                                 RESOURCE_KEYS)
        kind = next((a["value"].get("stringValue") for a in attributes if a["key"] == "client.kind"), None)
        if kind not in CLIENT_KINDS:
            rejected += len(offered)
            continue
        clean_scopes: dict[int, dict[str, Any]] = {}
        for scope, raw in offered:
            span = _span(raw) if kept < MAX_SPANS else None
            if span is None:
                rejected += 1
                continue
            kept += 1
            if id(scope) not in clean_scopes:
                described = scope.get("scope")
                scope_name = _name(described.get("name")) if isinstance(described, dict) else None
                clean_scopes[id(scope)] = {"scope": {"name": scope_name} if scope_name else {}, "spans": []}
            clean_scopes[id(scope)]["spans"].append(span)
        if clean_scopes:
            resources.append({"resource": {"attributes": attributes},
                              "scopeSpans": list(clean_scopes.values())})
    return {"resourceSpans": resources}, kept, rejected


class TraceRelay:
    """The export route: who may post is the route's own credential check, passed in."""

    def __init__(self, *, authorized: Callable[[web.Request], Awaitable[bool]], enabled: Callable[[], bool],
                 destination: Callable[[], Optional[tuple[str, dict[str, str]]]] = monitoring_otlp) -> None:
        self._authorized, self._enabled, self._lookup = authorized, enabled, destination
        self._in_flight = 0
        self._warned = -_WARN_EVERY

    async def _destination(self) -> Optional[tuple[str, dict[str, str]]]:
        if not self._enabled():
            return None
        try:
            return await asyncio.to_thread(self._lookup)
        except Exception:
            logger.debug("converse: no trace collector", exc_info=True)
            return None

    async def available(self) -> bool:
        """Whether ``ready`` offers the export path: the setting is on and the host has a collector."""
        return await self._destination() is not None

    def _warn(self, what: str) -> None:
        # Never the collector's address, headers, response body or exception text; and not per batch.
        now = time.monotonic()
        if now - self._warned >= _WARN_EVERY:
            self._warned = now
            logger.warning("converse: client trace export failed (%s)", what)

    async def handle(self, request: web.Request) -> web.StreamResponse:
        if not self._enabled():
            raise web.HTTPNotFound()
        if not await self._authorized(request):
            raise web.HTTPUnauthorized()
        destination = await self._destination()
        if destination is None:
            raise web.HTTPNotFound()
        if (request.content_type != "application/json"
                or request.headers.get("Content-Encoding", "identity").strip().lower() != "identity"):
            raise web.HTTPUnsupportedMediaType()
        if (request.content_length or 0) > MAX_BODY:
            raise web.HTTPRequestEntityTooLarge(max_size=MAX_BODY, actual_size=request.content_length or 0)
        body = bytearray()
        async for chunk in request.content.iter_chunked(64 * 1024):
            body += chunk
            if len(body) > MAX_BODY:
                raise web.HTTPRequestEntityTooLarge(max_size=MAX_BODY, actual_size=len(body))
        try:
            clean, kept, rejected = sanitize(json.loads(body))
        except (ValueError, RecursionError):
            raise web.HTTPBadRequest() from None
        if kept:
            if self._in_flight >= MAX_FORWARDS:
                raise web.HTTPTooManyRequests(headers={"Retry-After": RETRY_AFTER})
            self._in_flight += 1
            try:
                rejected += await self._forward(destination, clean)
            finally:
                self._in_flight -= 1
        return web.json_response({"partialSuccess": {"rejectedSpans": rejected}} if rejected else {})

    async def _forward(self, destination: tuple[str, dict[str, str]], clean: dict[str, Any]) -> int:
        """Post the batch to the collector; the number of spans the collector itself rejected."""
        endpoint, headers = destination
        try:
            async with ClientSession(timeout=FORWARD_TIMEOUT) as http:
                async with http.post(endpoint, data=json.dumps(clean, separators=(",", ":")).encode(),
                                     headers={**headers, "Content-Type": "application/json"},
                                     allow_redirects=False) as response:
                    status = response.status
                    answer = await response.content.read(64 * 1024)
        except (ClientError, TimeoutError, OSError, ValueError) as exc:
            self._warn(type(exc).__name__)
            raise web.HTTPServiceUnavailable(headers={"Retry-After": RETRY_AFTER}) from None
        if status in (429, 503):
            self._warn(f"collector answered {status}")
            raise web.HTTPServiceUnavailable(headers={"Retry-After": RETRY_AFTER})
        if not 200 <= status < 300:
            self._warn(f"collector answered {status}")
            raise web.HTTPBadGateway()
        try:
            partial = json.loads(answer).get("partialSuccess") or {}
            return _uint(partial.get("rejectedSpans")) or 0
        except (ValueError, AttributeError):
            return 0  # an empty or non-JSON success body is a full success
