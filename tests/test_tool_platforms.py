"""converse_voice is on for voice conversations only; announce is on every platform (#237)."""

from types import SimpleNamespace

import hermes_converse
from hermes_converse.voice_tools import register_converse_tool
from tests.support.plugin_ctx import recording_ctx


def test_only_announce_is_on_every_platform():
    seen = {}
    ctx = recording_ctx()
    ctx.register_tool = lambda *, name, **kw: seen.update({name: kw})
    hermes_converse.register(ctx)
    announce = seen.pop("announce")
    assert announce["toolset"] == "converse_global" and not announce.get("default_platforms")
    # Hermes scopes a toolset only when every tool in it names platforms.
    assert seen and {(kw["toolset"], kw.get("default_platforms")) for kw in seen.values()} == {
        ("converse_voice", ("converse",))}


def test_a_hermes_without_default_platforms_still_registers_the_tool():
    registered = []

    def register_tool(*, name, toolset, **kw):  # the pre-default_platforms signature
        registered.append((name, toolset))

    register_converse_tool(SimpleNamespace(register_tool=register_tool), name="x")
    assert registered == [("x", "converse_voice")]
