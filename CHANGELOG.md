# Changelog

A version is the `version` field in `plugin.yaml`, tagged `v<version>` on a commit whose Test run is
green. See [releasing](docs/releasing.md) for how a version is cut and how a customer installs one.

## 0.1.0 — 2026-11-28

Tag [v0.1.0](https://github.com/Keryxion/hermes-converse/releases/tag/v0.1.0), commit
`08c8d1fa79b43e1fdb567a4739893018ad6dfe8a`
([green Test run](https://github.com/Keryxion/hermes-converse/actions/runs/46193876925)).

First named version. The plugin's behaviour is unchanged by the tag; what changes is that there is
now a version to install instead of only "whatever is on `main` right now":

```bash
hermes plugins install Keryxion/hermes-converse --ref 08c8d1fa79b43e1fdb567a4739893018ad6dfe8a
```

A pinned install stays on that commit — Hermes's auto-updater skips pinned plugins and
`hermes plugins update` refuses them until the pin is moved on purpose.

What "green" covers here: the **Test** workflow, which is the unit suite. The live client-contract
suite (`Keryxion/arya-test`, which runs only against a gateway the plugin has been deployed to) has
never been run against this commit, so it is not evidence either way for this version.
