"""Client trace export: ``ready.trace_export`` and ``POST /v1/audio/converse/traces`` against a real
collector stand-in over HTTP. Only the host's monitoring configuration is supplied by the test."""

from __future__ import annotations

import asyncio
import json

import pytest
from aiohttp import ClientTimeout, web
from aiohttp.test_utils import TestServer

from hermes_converse import trace_relay, tracing
from hermes_converse.trace_relay import (MAX_ATTRIBUTES, MAX_BODY, MAX_EVENTS, MAX_FORWARDS, MAX_SPANS,
                                         sanitize)
from tests.support.fake_hermes import FakeHermes
from tests.test_route import (API_KEY, VOICE_PROTOCOL, Harness, _collect_turn, _end, _FakeStreamer,
                              _key_protocol, _patch_speech, _speech_then_silence_pcm, _start_msg)

PATH = "/v1/audio/converse/traces"
AUTH = {"Authorization": f"Bearer {API_KEY}"}
COLLECTOR_SECRET = "-".join(("fixture", "collector", "secret"))
TRACE, SPAN, PARENT = "5b8efff798038103d269b633813fc60c", "eee19b7ec3c1b174", "eee19b7ec3c1b173"


def _attr(key, **value):
    return {"key": key, "value": value}


def _span(**over):
    span = {"traceId": TRACE, "spanId": SPAN, "parentSpanId": PARENT, "name": "turn", "kind": 3, "flags": 1,
            "startTimeUnixNano": "1794142800100000000", "endTimeUnixNano": 1794142801100000000,
            "attributes": [_attr("device_name", stringValue="Den Echo"),
                           _attr("session.id", stringValue="socket-9"), _attr("turn_id", stringValue="t1"),
                           _attr("playback.drained", boolValue=True),
                           _attr("quiet_seconds", intValue="12"), _attr("wake.volume", doubleValue=0.5)],
            "events": [{"name": "state.changed", "timeUnixNano": "1794142800200000000",
                        "attributes": [_attr("state.previous", stringValue="listening")]}],
            "status": {"code": 2, "message": "URLError: https://user:pw@example.invalid/x"}}
    span.update(over)
    return span


def _export(*spans, kind="esp32", resource=(), scope="arya"):
    return {"resourceSpans": [{
        "resource": {"attributes": [_attr("service.name", stringValue="arya-esp32"),
                                    *([_attr("client.kind", stringValue=kind)] if kind else []), *resource]},
        "scopeSpans": [{"scope": {"name": scope, "attributes": [_attr("build.host", stringValue="laptop")]},
                        "spans": list(spans or [_span()])}]}]}


def _spans(request):
    return [span for group in request["resourceSpans"] for scope in group["scopeSpans"]
            for span in scope["spans"]]


# ── what may leave the server ─────────────────────────────────────────────────────────────


def test_a_well_formed_span_passes_with_its_metadata():
    clean, kept, rejected = sanitize(_export())
    assert (kept, rejected) == (1, 0)
    (span,) = _spans(clean)
    assert span == {
        "traceId": TRACE, "spanId": SPAN, "parentSpanId": PARENT, "name": "turn", "kind": 3, "flags": 1,
        "startTimeUnixNano": "1794142800100000000", "endTimeUnixNano": "1794142801100000000",
        "attributes": [_attr("device_name", stringValue="Den Echo"),
                       _attr("session.id", stringValue="socket-9"), _attr("turn_id", stringValue="t1"),
                       _attr("playback.drained", boolValue=True),
                       _attr("quiet_seconds", intValue="12"), _attr("wake.volume", doubleValue=0.5)],
        "events": [{"name": "state.changed", "timeUnixNano": "1794142800200000000",
                    "attributes": [_attr("state.previous", stringValue="listening")]}],
        "status": {"code": 2}}  # the status message never leaves
    assert clean["resourceSpans"][0]["scopeSpans"][0]["scope"] == {"name": "arya"}


def test_a_resource_keeps_only_its_service_and_client_kind():
    clean, _, _ = sanitize(_export(resource=[
        _attr("device.id", stringValue="A1B2C3D4-0000-4000-8000-000000000001"),
        _attr("host.name", stringValue="dens-iphone"), _attr("service.version", stringValue="1.4.2")]))
    assert clean["resourceSpans"][0]["resource"]["attributes"] == [
        _attr("service.name", stringValue="arya-esp32"), _attr("client.kind", stringValue="esp32"),
        _attr("service.version", stringValue="1.4.2")]


def test_content_shaped_values_are_dropped_and_the_span_kept():
    span = _span(
        attributes=[_attr("turn_id", stringValue="t1"),
                    _attr("transcript", stringValue="turn the hallway light off and then " * 5),
                    _attr("frames", arrayValue={"values": [{"stringValue": "a"}]}),
                    _attr("blob", bytesValue="AAAA"), _attr("nested", kvlistValue={"values": []}),
                    _attr("exception.message", stringValue="boom"), _attr("nan", doubleValue=float("nan")),
                    _attr("k" * 65, stringValue="x"),
                    {"key": "two", "value": {"stringValue": "a", "intValue": 1}},
                    "not an attribute", _attr("flag", boolValue="yes")],
        events=[{"name": "exception", "timeUnixNano": "1",
                 "attributes": [_attr("exception.type", stringValue="E")]},
                {"name": "no time"}, {"name": "quiet.received", "timeUnixNano": 5, "attributes": "junk"}],
        links=[{"traceId": TRACE, "spanId": SPAN}], traceState="vendor=secret")
    clean, kept, rejected = sanitize(_export(span))
    (out,) = _spans(clean)
    assert (kept, rejected) == (1, 0)
    assert out["attributes"] == [_attr("turn_id", stringValue="t1")]
    assert out["events"] == [{"name": "quiet.received", "timeUnixNano": "5", "attributes": []}]
    assert "links" not in out and "traceState" not in out


def test_attributes_and_events_are_capped():
    span = _span(attributes=[_attr(f"a{i}", intValue=i) for i in range(MAX_ATTRIBUTES + 10)],
                 events=[{"name": "e", "timeUnixNano": i} for i in range(MAX_EVENTS + 10)])
    (out,) = _spans(sanitize(_export(span))[0])
    assert len(out["attributes"]) == MAX_ATTRIBUTES and len(out["events"]) == MAX_EVENTS


@pytest.mark.parametrize("over", [
    {"traceId": "0" * 32}, {"traceId": "xyz"}, {"traceId": "W47/95gDgQPSabYzgT/GDA=="},
    {"spanId": SPAN + "00"},
    {"parentSpanId": "nope"}, {"name": ""}, {"name": "n" * 65}, {"name": 7}, {"startTimeUnixNano": "soon"},
    {"endTimeUnixNano": "1"}, {"endTimeUnixNano": True}, {"startTimeUnixNano": -1},
])
def test_a_malformed_span_is_rejected_and_the_rest_kept(over):
    clean, kept, rejected = sanitize(_export(_span(**over), _span(), "not a span"))
    assert (kept, rejected) == (1, 2)
    assert [span["name"] for span in _spans(clean)] == ["turn"]


@pytest.mark.parametrize("kind", [None, "android", "ESP32", ""])
def test_a_resource_without_a_known_client_kind_is_rejected(kind):
    clean, kept, rejected = sanitize(_export(_span(), _span(), kind=kind))
    assert (kept, rejected) == (0, 2) and clean == {"resourceSpans": []}


def test_spans_beyond_the_limit_are_rejected():
    clean, kept, rejected = sanitize(_export(*[_span() for _ in range(MAX_SPANS + 3)]))
    assert (kept, rejected) == (MAX_SPANS, 3) and len(_spans(clean)) == MAX_SPANS


@pytest.mark.parametrize("payload", [[], {}, {"resourceSpans": {}}, "x", None])
def test_not_an_export_request(payload):
    with pytest.raises(ValueError):
        sanitize(payload)


def test_odd_shapes_inside_a_request_do_not_raise():
    clean, kept, rejected = sanitize({"resourceSpans": [
        None, {"resource": None, "scopeSpans": "x"},
        {"scopeSpans": [None, {"spans": None}, {"spans": [_span()]}]},
        {"resource": {"attributes": [_attr("client.kind", stringValue="ios")]},
         "scopeSpans": [{"scope": "odd", "spans": [_span()]}]}]})
    assert (kept, rejected) == (1, 1)
    assert clean["resourceSpans"][0]["scopeSpans"][0]["scope"] == {}


# ── the host's destination ────────────────────────────────────────────────────────────────


def _host_config(monkeypatch, otlp):
    # Only the monitoring section is supplied; everything else Hermes reads from its config stays real.
    from hermes_cli import config
    real = config.load_config_readonly
    monkeypatch.setattr(config, "load_config_readonly",
                        lambda: {**real(), "monitoring": {"export": {"otlp": otlp}}})


def test_destination_is_the_hosts_monitoring_otlp_export(monkeypatch):
    monkeypatch.setenv("CONVERSE_TEST_COLLECTOR_AUTH", COLLECTOR_SECRET)
    monkeypatch.delenv("UNSET_TEST_HEADER", raising=False)
    _host_config(monkeypatch, {"enabled": True, "endpoint": "http://collector.invalid:4318/v1/traces",
                               "headers_env": {"Authorization": "CONVERSE_TEST_COLLECTOR_AUTH",
                                               "Missing": "UNSET_TEST_HEADER"}})
    assert tracing.monitoring_otlp() == ("http://collector.invalid:4318/v1/traces",
                                         {"Authorization": COLLECTOR_SECRET})


@pytest.mark.parametrize("otlp", [{}, {"enabled": False, "endpoint": "http://collector.invalid/v1/traces"},
                                  {"enabled": True},
                                  {"enabled": "yes", "endpoint": "http://collector.invalid"}])
def test_no_destination_without_the_hosts_opt_in(monkeypatch, otlp):
    _host_config(monkeypatch, otlp)
    assert tracing.monitoring_otlp() is None


# ── the route ─────────────────────────────────────────────────────────────────────────────


class Collector:
    """An OTLP/HTTP receiver: records what arrives and answers as scripted."""

    def __init__(self):
        self.requests: list[tuple[dict, dict]] = []
        self.status, self.answer = 200, "{}"
        self.release: asyncio.Event | None = None  # set to hold every request until released
        self.arrived = asyncio.Semaphore(0)

    async def handle(self, request):
        self.requests.append((dict(request.headers), await request.json()))
        self.arrived.release()
        if self.release is not None:
            await self.release.wait()
        return web.Response(status=self.status, text=self.answer, content_type="application/json")


class Relayed:
    """The route harness with the host's collector configured as a live local receiver."""

    def __init__(self, monkeypatch, *, settings=None, fake=None, configured=True):
        self.collector = Collector()
        app = web.Application()
        app.router.add_post("/v1/traces", self.collector.handle)
        self.server = TestServer(app)
        self.harness = Harness(fake or FakeHermes(API_KEY), settings)
        self._monkeypatch, self._configured = monkeypatch, configured

    async def __aenter__(self):
        await self.server.start_server()
        self.endpoint = str(self.server.make_url("/v1/traces"))
        self._monkeypatch.setenv("CONVERSE_TEST_COLLECTOR_AUTH", COLLECTOR_SECRET)
        _host_config(self._monkeypatch, {"enabled": self._configured, "endpoint": self.endpoint,
                                         "headers_env": {"Authorization": "CONVERSE_TEST_COLLECTOR_AUTH"}})
        self.client = await self.harness.__aenter__()
        return self

    async def __aexit__(self, *exc):
        if self.collector.release is not None:
            self.collector.release.set()
        await self.harness.__aexit__(*exc)
        await self.server.close()

    async def post(self, payload=None, *, headers=AUTH, data=None, content_type="application/json"):
        body = data if data is not None else json.dumps(payload if payload is not None else _export())
        return await self.client.post(PATH, data=body, headers={**headers, "Content-Type": content_type})

    async def ready(self):
        ws = await self.client.ws_connect("/v1/audio/converse")
        await ws.send_str(_start_msg(API_KEY))
        try:
            return await ws.receive_json(timeout=5)
        finally:
            await _end(ws)


async def test_ready_offers_the_export_path_when_the_host_has_a_collector(monkeypatch):
    async with Relayed(monkeypatch) as relayed:
        ready = await relayed.ready()
    assert ready["type"] == "ready" and ready["trace_export"] == PATH
    # The collector's address and credential stay on the server.
    assert relayed.endpoint not in json.dumps(ready) and COLLECTOR_SECRET not in json.dumps(ready)


@pytest.mark.parametrize("settings,configured", [({}, False), ({"client_trace_export": False}, True),
                                                 ({"client_trace_export": "off"}, True)])
async def test_ready_omits_the_export_path_and_the_route_is_absent(monkeypatch, settings, configured):
    async with Relayed(monkeypatch, settings=settings, configured=configured) as relayed:
        ready = await relayed.ready()
        response = await relayed.post()
    assert ready["type"] == "ready" and "trace_export" not in ready
    assert response.status == 404 and relayed.collector.requests == []


async def test_ready_omits_the_export_path_when_host_configuration_cannot_be_read(monkeypatch):
    async with Relayed(monkeypatch) as relayed:
        def broken():
            raise RuntimeError("config unreadable")
        monkeypatch.setattr("hermes_cli.config.load_config_readonly", broken)
        ready = await relayed.ready()
        response = await relayed.post()
    assert ready["type"] == "ready" and "trace_export" not in ready and response.status == 404


async def test_export_is_relayed_with_the_collectors_own_credential(monkeypatch):
    async with Relayed(monkeypatch) as relayed:
        response = await relayed.post(_export(resource=[_attr("device.id", stringValue="hardware-serial-1")]))
        assert response.status == 200 and await response.json() == {}
    ((headers, body),) = relayed.collector.requests
    assert headers["Authorization"] == COLLECTOR_SECRET and headers["Content-Type"] == "application/json"
    sent = json.dumps(body)
    assert API_KEY not in json.dumps(headers) + sent  # the device's key goes no further than this server
    assert "hardware-serial-1" not in sent and "URLError" not in sent
    assert body == sanitize(_export())[0]


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer wrong-key"}, {"Authorization": API_KEY},
                                     {"Authorization": f"Basic {API_KEY}"}])
async def test_export_needs_the_connection_credential(monkeypatch, headers):
    async with Relayed(monkeypatch) as relayed:
        response = await relayed.post(headers=headers)
    assert response.status == 401 and relayed.collector.requests == []


async def test_the_key_in_the_url_is_not_a_credential(monkeypatch):
    async with Relayed(monkeypatch) as relayed:
        response = await relayed.client.post(f"{PATH}?key={API_KEY}", json=_export())
    assert response.status == 401 and relayed.collector.requests == []


@pytest.mark.parametrize("data,content_type,status", [
    (b"\x0a\x00", "application/x-protobuf", 415), ("{not json", "application/json", 400),
    ('{"resourceSpans": 3}', "application/json", 400), ("[]", "application/json", 400),
    ("[" * 100_000, "application/json", 400), ("x" * (MAX_BODY + 1), "application/json", 413),
])
async def test_unusable_requests_are_refused_before_the_collector(monkeypatch, data, content_type, status):
    async with Relayed(monkeypatch) as relayed:
        response = await relayed.post(data=data, content_type=content_type)
    assert response.status == status and relayed.collector.requests == []


async def test_compressed_bodies_are_refused(monkeypatch):
    async with Relayed(monkeypatch) as relayed:
        response = await relayed.post(headers={**AUTH, "Content-Encoding": "gzip"})
    assert response.status == 415 and relayed.collector.requests == []


async def test_a_chunked_body_over_the_limit_is_refused(monkeypatch):
    async def body():
        for _ in range(MAX_BODY // 65536 + 2):
            yield b" " * 65536

    async with Relayed(monkeypatch) as relayed:
        response = await relayed.post(data=body())
    assert response.status == 413 and relayed.collector.requests == []


async def test_rejections_here_and_at_the_collector_are_reported_together(monkeypatch):
    async with Relayed(monkeypatch) as relayed:
        relayed.collector.answer = json.dumps(
            {"partialSuccess": {"rejectedSpans": "2", "errorMessage": "collector detail"}})
        response = await relayed.post(_export(_span(), _span(), _span(), _span(traceId="bad")))
        assert response.status == 200
        assert await response.json() == {"partialSuccess": {"rejectedSpans": 3}}
    assert len(_spans(relayed.collector.requests[0][1])) == 3


async def test_a_batch_with_nothing_to_keep_is_answered_without_the_collector(monkeypatch):
    async with Relayed(monkeypatch) as relayed:
        response = await relayed.post(_export(kind="android"))
        assert response.status == 200 and await response.json() == {"partialSuccess": {"rejectedSpans": 1}}
        empty = await relayed.post({"resourceSpans": []})
        assert empty.status == 200 and await empty.json() == {}
    assert relayed.collector.requests == []


@pytest.mark.parametrize("collector_status,status,retry", [
    (500, 502, None), (401, 502, None), (302, 502, None), (429, 503, "30"), (503, 503, "30")])
async def test_a_refusing_collector_is_reported_without_its_answer(monkeypatch, caplog, collector_status,
                                                                   status, retry):
    async with Relayed(monkeypatch) as relayed:
        relayed.collector.status, relayed.collector.answer = collector_status, "collector detail: tenant 42"
        response = await relayed.post()
        text = await response.text()
    assert response.status == status and response.headers.get("Retry-After") == retry
    for secret in ("collector detail", relayed.endpoint, COLLECTOR_SECRET):
        assert secret not in text and secret not in caplog.text
    assert f"collector answered {collector_status}" in caplog.text


async def test_an_unreachable_collector_is_unavailable_not_an_error_page(monkeypatch, caplog):
    async with Relayed(monkeypatch) as relayed:
        await relayed.server.close()  # the port now refuses connections
        first, second = await relayed.post(), await relayed.post()
        text = await first.text()
    assert first.status == second.status == 503 and first.headers["Retry-After"] == "30"
    assert relayed.endpoint not in text and relayed.endpoint not in caplog.text
    assert caplog.text.count("client trace export failed") == 1  # not once per batch


async def test_a_hung_collector_costs_a_bounded_wait(monkeypatch):
    monkeypatch.setattr(trace_relay, "FORWARD_TIMEOUT", ClientTimeout(total=0.3))
    async with Relayed(monkeypatch) as relayed:
        relayed.collector.release = asyncio.Event()
        async with asyncio.timeout(3):
            response = await relayed.post()
    assert response.status == 503 and response.headers["Retry-After"] == "30"


async def test_exports_beyond_the_in_flight_limit_are_turned_away_at_once(monkeypatch):
    async with Relayed(monkeypatch) as relayed:
        relayed.collector.release = asyncio.Event()
        held = [asyncio.create_task(relayed.post()) for _ in range(MAX_FORWARDS)]
        for _ in held:
            await asyncio.wait_for(relayed.collector.arrived.acquire(), 3)
        async with asyncio.timeout(1):
            extra = await relayed.post()
        assert extra.status == 429 and extra.headers["Retry-After"] == "30"
        assert len(relayed.collector.requests) == MAX_FORWARDS
        relayed.collector.release.set()
        assert [r.status for r in await asyncio.gather(*held)] == [200] * MAX_FORWARDS
        relayed.collector.release = None
        assert (await relayed.post()).status == 200  # the slots are free again


async def test_voice_is_unaffected_while_the_collector_hangs(monkeypatch):
    monkeypatch.setattr(trace_relay, "FORWARD_TIMEOUT", ClientTimeout(total=120))  # stuck for the whole turn
    fake = FakeHermes(API_KEY, deltas=("Turn it ", "on."))
    streamer = _FakeStreamer([b"\x01\x02\x03\x04", b"\x05\x06"])
    _patch_speech(monkeypatch, streamer, transcript="turn it on")
    async with Relayed(monkeypatch, fake=fake) as relayed:
        relayed.collector.release = asyncio.Event()
        held = [asyncio.create_task(relayed.post()) for _ in range(MAX_FORWARDS)]
        for _ in held:
            await asyncio.wait_for(relayed.collector.arrived.acquire(), 3)
        ws = await relayed.client.ws_connect("/v1/audio/converse",
                                             protocols=(VOICE_PROTOCOL, _key_protocol()))
        try:
            await ws.send_str(_start_msg())
            ready = await ws.receive_json(timeout=10)
            for block in _speech_then_silence_pcm():
                await ws.send_bytes(block)
            frames, pcm = await _collect_turn(ws, timeout=20)
        finally:
            await _end(ws)
        assert ready["trace_export"] == PATH
        assert pcm == [b"\x01\x02\x03\x04", b"\x05\x06"] and frames[-1]["type"] == "turn_done"
        assert {"thinking", "speaking"} <= {frame["type"] for frame in frames}
        assert not any(task.done() for task in held)  # every export slot was stuck throughout
        assert (await relayed.post()).status == 429
        relayed.collector.release.set()
        assert [r.status for r in await asyncio.gather(*held)] == [200] * MAX_FORWARDS
