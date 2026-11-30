"""The plugin context a test gives ``register_tools``.

Hermes hands the plugin one context object that registers tools *and* hooks, and
``voice_tools.register_tools`` uses both. A test that wants only the tools still has to accept the
hooks: a context missing ``register_hook`` makes the registration raise, and the tool the test was
about is never registered. Build the stand-in here so one plugin-side registration never has to be
mirrored into several test files.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Callable


def tool_ctx(registry: Any) -> SimpleNamespace:
    """A context registering the plugin's tools into *registry* and collecting its hooks.

    The hooks land in ``ctx.hooks``, name -> callbacks in registration order, the way Hermes keeps
    them (``hermes_cli.plugins_dispatch.track_hook`` appends, so two plugins sharing a hook name
    both run).
    """
    hooks: dict[str, list[Callable]] = {}
    return SimpleNamespace(
        register_tool=registry.register,
        register_hook=lambda name, fn, **kw: hooks.setdefault(name, []).append(fn),
        hooks=hooks)


def recording_ctx() -> SimpleNamespace:
    """A context for the whole of ``hermes_converse.register()``, recording what it registers.

    ``tool_ctx`` covers one registration function. This one accepts every ``ctx`` call ``register()``
    makes — platform, API-server handler and CLI command as well as tools and hooks — so a test can
    ask what the *plugin* registers rather than what one module does. Tool names land in
    ``ctx.tools`` and hook names in ``ctx.hooks``, both in registration order.

    ``register_platform`` must accept the real keyword arguments: ``platform_adapter`` swallows
    ``TypeError`` from it and only logs, so a stand-in with the wrong signature would silently
    register nothing and still look fine.
    """
    tools: list[str] = []
    hooks: list[str] = []
    return SimpleNamespace(
        register_tool=lambda *, name, **kw: tools.append(name),
        register_hook=lambda name, fn, **kw: hooks.append(name),
        register_platform=lambda **kw: None,
        register_rpc=lambda name, fn: None,
        register_platform_handler=lambda *a, **kw: None,
        register_cli_command=lambda **kw: None,
        get_config=lambda key, default=None: default,
        set_config=lambda key, value: None,
        tools=tools, hooks=hooks)
