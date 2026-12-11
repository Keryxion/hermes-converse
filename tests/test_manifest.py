"""The manifest must describe the plugin Hermes actually loads.

Dependency metadata has to parse and keep the supported-platform fallback, and the declared
capabilities have to match what ``register()`` registers: ``hermes plugins validate`` compares the
two and fails catalog admission on any difference, and ``hermes plugins info``, the catalog index
and the dashboard's plugin list all report the manifest rather than the live registrations.
"""
import re
from pathlib import Path

from packaging.requirements import Requirement
import pytest
import yaml

from tests.support.plugin_ctx import recording_ctx

MANIFEST_PATH = Path(__file__).resolve().parents[1] / 'plugin.yaml'


@pytest.fixture(scope='module')
def manifest():
    return yaml.safe_load(MANIFEST_PATH.read_text())


@pytest.fixture(scope='module')
def requirements(manifest):
    return {requirement.name: requirement for requirement in
            map(Requirement, manifest['python_dependencies'])}


@pytest.fixture(scope='module')
def registered():
    """What the plugin's own ``register()`` registers, the way the validator's probe collects it."""
    import hermes_converse

    ctx = recording_ctx()
    hermes_converse.register(ctx)
    return ctx


def test_provides_tools_matches_registrations(manifest, registered):
    """PR #241 replaced the ``mute`` tool with ``controls`` and left ``mute`` in the manifest."""
    assert set(manifest['provides_tools']) == set(registered.tools)


def test_provides_hooks_matches_registrations(manifest, registered):
    assert set(manifest['provides_hooks']) == set(registered.hooks)


def test_manifest_version_matches_changelog(manifest):
    """The published install command pins a commit SHA, and ``docs/releasing.md`` resolves that SHA
    through the changelog's top entry. A ``plugin.yaml`` version that drifts from it leaves two
    different answers to "which version is this?"."""
    changelog = (MANIFEST_PATH.parent / 'CHANGELOG.md').read_text()
    released = re.findall(r'^## (\S+) — ', changelog, re.MULTILINE)
    assert released, 'CHANGELOG.md has no "## <version> — <date>" entry'
    assert str(manifest['version']) == released[0]


def test_declared_capabilities_have_no_duplicates(manifest):
    """The validator compares sets, so a repeated entry would hide behind a passing match."""
    for key in ('provides_tools', 'provides_hooks'):
        declared = manifest[key]
        assert len(declared) == len(set(declared)), f'{key} repeats an entry'


@pytest.mark.parametrize('system,machine,include_onnx', [
    ('linux', 'x86_64', True),
    ('linux', 'aarch64', True),
    ('darwin', 'arm64', True),
    ('darwin', 'x86_64', False),
    ('android', 'aarch64', False),
    ('android', 'x86_64', False),
    ('win32', 'AMD64', True),
])
def test_smart_turn_dependency_platforms(requirements, system, machine, include_onnx):
    environment = {'sys_platform': system, 'platform_machine': machine}
    assert requirements['onnxruntime'].marker.evaluate(environment) is include_onnx
    # The feature extractor and model downloader remain available on every platform.
    for name in ('transformers', 'huggingface_hub'):
        marker = requirements[name].marker
        assert marker is None or marker.evaluate(environment)
