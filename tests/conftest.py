"""Test bootstrap: an isolated Hermes home, the Hermes checkout on the path, and the plugin
directory importable as the ``hermes_converse`` package (the loader imports it the same way,
under ``hermes_plugins.hermes_converse``)."""

from __future__ import annotations

import importlib.util
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# Before any Hermes module is imported: they resolve HERMES_HOME at import time.
os.environ["HERMES_HOME"] = tempfile.mkdtemp(prefix="hermes-converse-tests-")

# The Hermes checkout: HERMES_AGENT_ROOT when Hermes is not already importable.
# It goes first even when already listed: ``python -m pytest`` puts this repository ahead of it, and
# our ``speech.py`` would then stand in for Hermes's ``speech`` package.
_agent_root = os.environ.get("HERMES_AGENT_ROOT")
if _agent_root:
    sys.path[:] = [_agent_root, *(p for p in sys.path if p != _agent_root)]


# Hermes keeps moved modules importable under their old names from its entry points, which these
# tests do not start. Older releases have nothing to install.
try:
    from hermes_agent.compat import install as _install_moved_modules
except ImportError:
    pass
else:
    _install_moved_modules()


def _load_plugin_package() -> None:
    if "hermes_converse" in sys.modules:
        return
    spec = importlib.util.spec_from_file_location(
        "hermes_converse", ROOT / "__init__.py", submodule_search_locations=[str(ROOT)])
    module = importlib.util.module_from_spec(spec)
    sys.modules["hermes_converse"] = module
    spec.loader.exec_module(module)


_load_plugin_package()


# Most audio fixtures are modulated noise for the energy detector. Keep ordinary tests
# offline and exercise the missing-model fallback; Silero-specific tests inject a session.
import pytest


@pytest.fixture(autouse=True)
def _offline_silero(monkeypatch):
    monkeypatch.setattr('hermes_converse.speech_detector.load_silero_session',
                        lambda: (None, 'model omitted in offline tests'))
    monkeypatch.setattr('hermes_converse.silero_vad.load_silero_session',
                        lambda: (None, 'model omitted in offline tests'))


@pytest.fixture(autouse=True, scope="session")
def _converse_platform():
    """``Platform("converse")`` resolves only for a registered plugin platform."""
    try:
        from gateway.platform_registry import PlatformEntry, platform_registry
    except ImportError:  # no Hermes checkout: the tests that need it skip themselves
        yield
        return
    platform_registry.register(PlatformEntry(
        name="converse", label="Converse", adapter_factory=lambda config: None, check_fn=lambda: True,
        trusted_inbound=True, source="builtin"))  # unscoped: visible to every profile scope
    yield
    platform_registry.unregister("converse")
