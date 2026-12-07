"""A spoken turn may end in silence through Hermes's real reply shaping (#190).

Only agent inference is replaced, so Hermes itself decides whether a silence marker stands.
"""
from __future__ import annotations

import asyncio
from queue import Queue
from types import SimpleNamespace

import pytest

QUESTION = "and that's the weather tonight"


@pytest.mark.parametrize("reply,typed,said", [
    ("[SILENT]", False, None),
    ("NO_REPLY", False, None),
    ("Four.", False, "Four."),
    ("(empty)", False, "didn't produce a reply"),  # a failed model response is still reported
    ("[SILENT]", True, "silence marker"),  # a typed message was addressed to the assistant
], ids=["silent", "no-reply", "answered", "empty-failure", "typed"])
async def test_hermes_lets_only_a_spoken_turn_stay_silent(tmp_path, monkeypatch, reply, typed, said):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HERMES_DISABLE_LAZY_INSTALLS", "1")
    from gateway.config import GatewayConfig, Platform, PlatformConfig
    from gateway.run import GatewayRunner
    from gateway.session_authority import initialize_session_authority
    from gateway.session_results import execution_result
    from hermes_converse.conversation import ConversationHub
    from hermes_converse.platform_adapter import ConverseAdapter, GatewayTurns

    runner = GatewayRunner(GatewayConfig())
    hub = ConversationHub()
    adapter = ConverseAdapter(PlatformConfig(enabled=True), hub, approval_choice=lambda: "deny")
    adapter.gateway_runner = runner
    runner.adapters = {Platform("converse"): adapter}
    await asyncio.wait_for(initialize_session_authority(
        runner, profile_id="default", instance_id="voice-silence"), 10)
    runner._wire_adapter_handlers(adapter)
    await adapter.connect()
    source = adapter.source_for(chat_id="quiet", title="Arya: Quiet", recipient_id="quiet",
                                device_name="Quiet")
    key = await adapter.bind(source)
    hub.attach(source.chat_id, SimpleNamespace(stopped=False, transcripts=Queue()))
    turns = GatewayTurns(adapter, source, key, settle_timeout=0.05)

    async def agent(**_kwargs):
        result = {"final_response": reply, "messages": [], "completed": True, "api_calls": 1}
        captured = execution_result.get()
        if captured is not None:
            captured["result"] = result
        return result

    monkeypatch.setattr(runner, "_run_agent", agent)
    spoken: list[str] = []
    try:
        result = await asyncio.wait_for(
            turns.run_turn(text=QUESTION, on_delta=spoken.append, typed=typed), 10)
        assert result.status == "completed" and result.error is None
        heard = "".join(spoken)
        if said is None:
            assert heard == ""
        else:
            assert said in heard
        assert hub.attachment(source.chat_id).session.transcripts.qsize() == 0
    finally:
        await adapter.cancel_background_tasks()
        await adapter.disconnect()
