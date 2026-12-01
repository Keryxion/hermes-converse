"""The converse toolset is on for voice conversations only, not every Hermes platform (#237)."""

from types import SimpleNamespace

import hermes_converse
from hermes_converse.voice_tools import register_converse_tool
from tests.support.plugin_ctx import recording_ctx


def test_every_registered_tool_names_the_converse_platform():
    seen = {}
    ctx = recording_ctx()
    ctx.register_tool = lambda *, name, **kw: seen.update({name: kw})
    hermes_converse.register(ctx)
    assert seen
    # Hermes scopes a toolset only when every tool in it names platforms.
    assert {name: kw.get("default_platforms") for name, kw in seen.items()} == {
        name: ("converse",) for name in seen}


def test_a_hermes_without_default_platforms_still_registers_the_tool():
    registered = []

    def register_tool(*, name, toolset, **kw):  # the pre-default_platforms signature
        registered.append((name, toolset))

    register_converse_tool(SimpleNamespace(register_tool=register_tool), name="x")
    assert registered == [("x", "converse")]

