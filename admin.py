"""``GET /v1/audio/admin``: one WebSocket for software that manages the devices (specs/admin.md).

An admin connection is sent every device and each change to one, and can announce on devices
and set their mute, volume, model and reasoning level. A device's mute and volume are the device's
own last reports, kept only while it is attached.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import ipaddress
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from aiohttp import ClientSession, ClientTimeout, web

from .auth import verify_api_key
from .model_selection import parse_model_selection, public_model_catalog
from .named import DeviceStore, normalize_name

logger = logging.getLogger(__name__)

ROUTE_PATH = "/v1/audio/admin"
REMOVE_AFTER = 30 * 86400  # seconds unattached before a device is removed
PURGE_INTERVAL = 3600.0  # seconds between removals of devices that have ended
SET_TIMEOUT = 2.0  # seconds a `set` waits for the device's report
MODEL_TIMEOUT = 5.0  # seconds a `set` waits for a model or reasoning change
HTTP_TIMEOUT = ClientTimeout(total=30, connect=5)


class BadRequest(Exception):
    pass


@dataclass(eq=False)
class _Attached:
    """One attached device: its hub attachment, voice socket, and what it last reported."""
    attachment: Any
    ws: Any
    muted: Optional[bool] = None
    volume: Optional[float] = None
    current_model: Optional[dict] = None
    reports: dict = field(default_factory=lambda: {"muted": 0, "volume": 0})
    waiters: list[asyncio.Future] = field(default_factory=list)  # `set` requests awaiting its next report


def _report(frame: dict) -> dict:
    """The valid fields of a device's ``controls`` frame."""
    report = {}
    if isinstance(frame.get("muted"), bool):
        report["muted"] = frame["muted"]
    if _is_level(frame.get("volume")):
        report["volume"] = frame["volume"]
    return report


def _is_level(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value <= 1


def client_address(request: web.Request) -> Optional[str]:
    """The IP address a connection came from: the first of ``X-Forwarded-For``, else the peer."""
    for candidate in (request.headers.get("X-Forwarded-For", "").split(",")[0].strip(), request.remote):
        with contextlib.suppress(ValueError):
            return str(ipaddress.ip_address(candidate or ""))
    return None


def _model_command(model: Any, provider: Any, reasoning: Any) -> Optional[dict]:
    """The ``/model`` or ``/reasoning`` command a `set` asks for; None when it asks for neither."""
    if model is None and provider is None and reasoning is None:
        return None
    try:
        parse_model_selection({"model": model, "provider": provider})
    except ValueError:
        raise BadRequest from None
    # The words are joined into one command line: none may add words or flags of its own.
    if any(value is not None and (value.split() != [value] or value.startswith("-")) for value in (model, provider)):
        raise BadRequest
    if reasoning is not None and not (isinstance(reasoning, str) and re.fullmatch(r"[a-z]{1,20}", reasoning)):
        raise BadRequest
    if model is None:
        return {"type": "command", "name": "reasoning", "args": [reasoning]}
    if model == "reset":
        if provider is not None or reasoning is not None:
            raise BadRequest
        return {"type": "command", "name": "model", "args": ["reset"]}
    args = [model, *(["--provider", provider] if provider else []),
            *(["--reasoning", reasoning] if reasoning else []), "--session"]
    return {"type": "command", "name": "model", "args": args}


class Admin:
    def __init__(self, devices: DeviceStore, hub: Any, base_url: Callable[[], str],
                 model_options: Optional[Callable] = None) -> None:
        self._devices, self._hub, self._base_url = devices, hub, base_url
        self._model_options = model_options
        self._attached: dict[str, _Attached] = {}  # device_name -> its voice connection
        self._seen: dict[str, dict] = {}  # device_name -> its stored last_attached and address
        self._sockets: set[web.WebSocketResponse] = set()
        self._tasks: set[asyncio.Task] = set()
        self._device_locks: dict[str, asyncio.Lock] = {}
        self._purger: Optional[asyncio.Task] = None  # the hourly removal

    # ── the voice route's side ──

    def device_lock(self, name: str) -> asyncio.Lock:
        return self._device_locks.setdefault(name, asyncio.Lock())

    def _removed(self, name: str) -> None:
        self._seen.pop(name, None)
        for ws in self._sockets:
            self._send(ws, {"type": "device_removed", "device_name": name})

    async def _forget(self, frame: dict, *, expired_before: Optional[float] = None) -> dict:
        name = frame.get("device_name")
        if not isinstance(name, str) or not name.strip():
            raise BadRequest
        name = normalize_name(name)
        async with self.device_lock(name):
            if expired_before is not None:
                settings = (await asyncio.to_thread(self._devices.settings)).get(name, {})
                last = settings.get("last_attached")
                if not settings.get("temporary") or not isinstance(last, (int, float)) or last >= expired_before:
                    return {}
            chats = await asyncio.to_thread(self._devices.owned_chats, name)
            if name in self._attached or any(self._hub.attachment(chat) for chat in chats):
                return {"error": "attached"}
            try:
                if not chats or self._hub.gateway is None:
                    raise RuntimeError("session ownership unavailable; cannot verify deletion")
                async def cleanup():
                    for chat in chats:
                        if self._hub.countdowns is not None:
                            self._hub.countdowns.forget(chat)
                        await self._hub.gateway.forget_chat(chat)
                    await asyncio.to_thread(self._devices.forget, name)
                # Cancellation must not release the device lock while a DB worker still deletes.
                task = asyncio.create_task(cleanup())
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    await task
                    raise
            except Exception:
                logger.warning("converse: device cleanup failed", exc_info=True)
                return {"error": "failed"}
            self._removed(name)
            return {"device_name": name}

    def attach(self, device_name: str, attachment: Any, ws: Any, address: Optional[str],
               current_model: Optional[dict] = None) -> None:
        self._attached[device_name] = _Attached(attachment, ws, current_model=current_model)
        self._seen[device_name] = {"address": address}
        self._record(device_name)
        self._changed(device_name)

    def _record(self, device_name: str) -> None:
        """Keep when the device was last attached, and from where, for while it is away."""
        seen = self._seen.setdefault(device_name, {})
        seen["last_attached"] = time.time()

        async def record() -> None:
            with contextlib.suppress(Exception):  # the store closes at shutdown
                await asyncio.to_thread(self._devices.update_settings, device_name, **seen)
        self._spawn(record())

    def _devices_frame(self) -> dict:
        return {"type": "devices",
                "devices": [self._device(name) for name in sorted({*self._seen, *self._attached})]}

    async def _load(self) -> None:
        """Learn the stored devices this process has not seen attach."""
        for name, settings in (await asyncio.to_thread(self._devices.settings)).items():
            self._seen.setdefault(name, settings)

    async def purge(self) -> None:
        """Remove the devices that have ended, and tell admin connections of each."""
        settings = await asyncio.to_thread(self._devices.settings)
        for name, values in settings.items():
            last = values.get("last_attached")
            if values.get("temporary") and isinstance(last, (int, float)) and last < time.time() - 3600:
                await self._forget({"device_name": name}, expired_before=time.time() - 3600)
        # Use the same lock as setup and explicit deletion, including across DB awaits.
        removed = []
        for name in settings:
            async with self.device_lock(name):
                chats = await asyncio.to_thread(self._devices.owned_chats, name)
                attached = set()
                if name in self._attached or any(self._hub.attachment(chat) for chat in chats):
                    attached.add(name)
                removed.extend(await asyncio.to_thread(
                    self._devices.remove_stale, time.time() - REMOVE_AFTER, attached, only=name))
        for name in removed:
            if name in self._attached:  # it attached while the pass ran: it is a new device now
                continue
            self._seen.pop(name, None)
            for ws in self._sockets:
                self._send(ws, {"type": "device_removed", "device_name": name})
        if removed:
            logger.info("converse: removed devices unattached for 30 days: %s", removed)

    async def run_purge(self, app: Any = None) -> None:
        """Start the removal, at startup and then hourly; an ``on_startup`` hook. The pass at
        startup is what a server restarted more often than hourly would otherwise never get."""
        async def hourly() -> None:
            while True:
                try:
                    await self.purge()
                except Exception:
                    logger.exception("converse: removing ended devices failed")
                await asyncio.sleep(PURGE_INTERVAL)
        self._purger = asyncio.ensure_future(hourly())

    async def close(self, app: Any = None) -> None:
        if self._purger is not None:
            self._purger.cancel()

    def detach(self, device_name: str, attachment: Any) -> None:
        entry = self._attached.get(device_name)
        if entry is not None and entry.attachment is attachment:
            del self._attached[device_name]
            self._settle(entry)
            self._record(device_name)
            self._changed(device_name)

    def reported(self, device_name: str, attachment: Any, frame: dict) -> None:
        """A ``controls`` frame from the device: its mute and volume as they now are."""
        entry = self._attached.get(device_name)
        if entry is None or entry.attachment is not attachment:
            return
        report = _report(frame)
        for key in report:
            entry.reports[key] += 1
        changed = any(getattr(entry, key) != value for key, value in report.items())
        for key, value in report.items():
            setattr(entry, key, value)
        self._settle(entry)
        if changed:
            self._changed(device_name)

    def model_reported(self, device_name: str, attachment: Any, current_model: dict) -> None:
        """The device's model and reasoning level as read after a command."""
        entry = self._attached.get(device_name)
        if entry is not None and entry.attachment is attachment and entry.current_model != current_model:
            entry.current_model = current_model
            self._changed(device_name)

    @staticmethod
    def _settle(entry: _Attached) -> None:
        for waiter in entry.waiters:
            if not waiter.done():
                waiter.set_result(None)
        entry.waiters.clear()

    # ── frames to admin connections ──

    def _device(self, device_name: str) -> dict:
        entry = self._attached.get(device_name)
        return {"device_name": device_name, "attached": entry is not None,
                "muted": entry.muted if entry else None, "volume": entry.volume if entry else None,
                "address": self._seen.get(device_name, {}).get("address"),
                "current_model": entry.current_model if entry else None}

    def _changed(self, device_name: str) -> None:
        for ws in self._sockets:
            self._send(ws, {"type": "device", **self._device(device_name)})

    def _send(self, ws: web.WebSocketResponse, frame: dict) -> None:
        """Queue *frame* in call order without waiting on the socket: a slow admin connection
        never holds up a device's connection or another admin's."""
        async def send() -> None:
            with contextlib.suppress(Exception):
                await ws.send_json(frame)
        self._spawn(send())

    def _spawn(self, coro: Any) -> None:
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    # ── the admin socket ──

    async def handle(self, request: web.Request) -> web.StreamResponse:
        scheme, _, key = request.headers.get("Authorization", "").partition(" ")
        async with ClientSession(timeout=HTTP_TIMEOUT) as http:
            if scheme.lower() != "bearer" or not await verify_api_key(self._base_url(), key.strip(), http=http):
                raise web.HTTPUnauthorized()
        ws = web.WebSocketResponse(heartbeat=30.0)
        await ws.prepare(request)
        await self._load()
        # No await between the list and joining the set: every later change follows it.
        self._send(ws, self._devices_frame())
        self._sockets.add(ws)
        try:
            async for msg in ws:
                if msg.type != web.WSMsgType.TEXT:
                    continue
                try:
                    frame = json.loads(msg.data)
                except (ValueError, TypeError):
                    continue
                if isinstance(frame, dict) and isinstance(frame.get("request_id"), str):
                    self._spawn(self._request(ws, frame, key.strip()))  # a `set` waiting on a device holds up nothing
        finally:
            self._sockets.discard(ws)
        return ws

    async def _request(self, ws: web.WebSocketResponse, frame: dict, key: str) -> None:
        try:
            if frame.get("type") == "models":
                outcome = await self._models(key)
            else:
                handler = {"announce": self._announce, "set": self._set, "forget": self._forget}.get(frame.get("type"))
                if handler is None:
                    raise BadRequest
                outcome = await handler(frame)
        except BadRequest:
            outcome = {"error": "bad_request"}
        except Exception:
            logger.exception("converse admin: %s failed", frame.get("type"))
            return
        self._send(ws, {"type": "result", "request_id": frame["request_id"], **outcome})

    async def _models(self, key: str) -> dict:
        try:
            async with ClientSession(timeout=HTTP_TIMEOUT) as http:
                return public_model_catalog(await self._model_options(self._base_url(), key, http))
        except Exception:
            logger.warning("converse admin: model catalog unavailable", exc_info=True)
            return {"error": "failed"}

    async def _announce(self, frame: dict) -> dict:
        message, target = frame.get("message"), frame.get("target", sorted(self._attached))
        if not isinstance(message, str) or not message.strip():
            raise BadRequest
        if isinstance(target, str):
            target = [target]
        if not isinstance(target, list) or not all(isinstance(name, str) for name in target):
            raise BadRequest
        announced, skipped = [], []
        for name in dict.fromkeys(normalize_name(name) for name in target):
            entry = self._attached.get(name)
            accepted = entry is not None and self._hub.announce(entry.attachment.conversation_id, message.strip())
            (announced if accepted else skipped).append(name)
        return {"announced": announced, "skipped": skipped}

    async def controls(self, name: str, attachment: Any, wanted: dict) -> dict:
        """Read the last reports, or send controls and await a device report."""
        entry = self._attached.get(name)
        if entry is None or entry.attachment is not attachment:
            return {"result": "not_attached"}
        if wanted:
            previous = entry.reports.copy()
            await self._send_controls(entry, wanted)
            if self._attached.get(name) is not entry:
                return {"result": "not_attached"}
            return {"muted": entry.muted, "volume": entry.volume,
                    "reported": all(entry.reports[key] > previous[key] for key in wanted)}
        return {"muted": entry.muted, "volume": entry.volume}

    async def _send_controls(self, entry: _Attached, wanted: dict) -> None:
        waiter = asyncio.get_running_loop().create_future()
        entry.waiters.append(waiter)
        try:
            with contextlib.suppress(Exception):
                await entry.ws.send_json({"type": "controls", **wanted})
            await asyncio.wait([waiter], timeout=SET_TIMEOUT)
        finally:
            if waiter in entry.waiters:
                entry.waiters.remove(waiter)

    async def _set(self, frame: dict) -> dict:
        name = frame.get("device_name")
        wanted = {key: frame[key] for key in ("muted", "volume") if key in frame}
        command = _model_command(frame.get("model"), frame.get("provider"), frame.get("reasoning"))
        if (not isinstance(name, str) or not (wanted or command)
                or not isinstance(wanted.get("muted", False), bool) or not _is_level(wanted.get("volume", 0))):
            raise BadRequest
        name = normalize_name(name)
        entry = self._attached.get(name)
        if entry is None:
            await self._load()
            return {"error": "not_attached" if name in self._seen else "unknown_device"}
        outcome = {}
        if command is not None:
            change = getattr(entry.attachment, "change_model", None)
            task = change(command) if change else None
            if task is None:
                return {"error": "change_pending" if change else "not_attached"}
        if wanted:
            await self._send_controls(entry, wanted)
        if command is not None:
            # A change waits for the running turn; past this it is answered as still pending.
            await asyncio.wait([task], timeout=MODEL_TIMEOUT)
            if not task.done():
                outcome["pending"] = True
                # Sent even when nothing changed: it is how the admin learns the wait is over.
                task.add_done_callback(lambda _: self._changed(name))
            elif task.cancelled() or task.result() is None:
                return {"error": "not_attached"}
            elif "error" in task.result():
                # Any mute or volume in the same request has already gone to the device.
                return {"error": task.result()["error"], "device": self._device(name)}
            else:
                outcome["reply"] = task.result()["reply"]
        return {"device": self._device(name), **outcome}
