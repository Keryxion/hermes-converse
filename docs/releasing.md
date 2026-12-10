# Releasing

The current version is the top entry in [CHANGELOG.md](../CHANGELOG.md): **0.1.0**, commit
`08c8d1fa79b43e1fdb567a4739893018ad6dfe8a`.

## How `hermes plugins install` picks a revision

This decides everything below, so it is written down rather than assumed. Read in
`NousResearch/hermes-agent` at commit `e2e06d0864289a75ac50aa615334c4a21319f5dd`:

- `hermes_cli/subcommands/plugins.py` declares the only pinning flag, and it is a commit SHA:

  ```
  plugins_install.add_argument(
      "--ref", metavar="COMMIT_SHA",
      help="Install exactly one immutable 40-character Git commit SHA")
  ```

- `hermes_cli/plugins_cmd_git.py` enforces that:

  ```python
  _EXACT_COMMIT_RE = re.compile(r"^[0-9a-fA-F]{40}$")

  def _normalize_exact_revision(ref: str) -> str:
      """Lowercase a full 40-hex commit SHA; anything else is a PluginOperationError."""
      if not isinstance(ref, str) or not _EXACT_COMMIT_RE.fullmatch(ref):
          raise _pc().PluginOperationError("--ref must be a full 40-character commit SHA.")
  ```

  so `--ref v0.1.0` is refused.

- With no `--ref`, `_clone_plugin_repo` in the same file clones the default branch and takes its tip:

  ```python
  clone_args = ["clone", "--depth", "1", *partial, *no_checkout, git_url, str(tmp_clone)]
  ```

  No tag, no release, no ref argument — `git clone --depth 1` of `main`.

- `hermes_cli/plugins_cmd.py::_resolve_git_url` turns `owner/repo` into
  `https://github.com/owner/repo.git` by splitting on `/` only. There is no `@` handling, so
  `Keryxion/hermes-converse@v0.1.0` becomes the repository name `hermes-converse@v0.1.0` and the
  clone fails with "Repository not found".

- Nothing on the plugin install path calls the GitHub Releases API. The only `releases/latest` reader
  in `hermes_cli` is `source_releases.py`, which updates Hermes Agent itself.

So: **a commit SHA is the only version a customer can name.** A tag is still worth cutting — it is
what makes the SHA findable, reviewable and quotable — but the published install command has to
carry the SHA.

A pin holds. `hermes_cli/plugins_auto_update.py` skips a pinned record, and
`hermes_cli/plugins_cmd_update.py` raises `Plugin '<name>' is pinned to <revision>` rather than
pulling, so a pinned customer does not silently drift onto a later `main`. Moving a pin is a
deliberate reinstall — `plugins_cmd_install.py` refuses an existing directory without `--force`, and
refuses a pinned one without an explicit `--ref`:

```bash
hermes plugins install Keryxion/hermes-converse --force --ref <newer SHA>
```

which replaces the plugin's code and carries the user's own untracked files across
(`"install --force --ref is the documented way to move a pin, so a reinstall of the same source is
an update: it replaces the plugin's code, never the user's state."`). Edits to tracked plugin files
are the exception: the installer stashes them under `plugins-backup/<plugin>-<old sha>` instead of
carrying them into the new checkout, and tells you to re-apply them by hand. Carried files also win
over same-path files in the new revision, so if the new release adds a file where you keep an
untracked one, your copy shadows the pinned code — check for and resolve such collisions before
reinstalling.

## Cutting a version

1. Bump `version` in `plugin.yaml` if the previous version has already shipped, and add the entry to
   `CHANGELOG.md` — `tests/test_manifest.py` holds the two equal. Land the bump on `main` through a
   pull request before picking a SHA: the tagged commit must already declare the version it is
   tagged with, or the release ships a manifest that contradicts its own tag. The entry's tagged SHA
   and suite results do not exist yet; step 4 fills them in after tagging.
2. Pick the bump commit on `main` once its **Test** run is green. The tag must never point at a red
   commit: the published install command sends every new customer to exactly this one.

   `Test` is the unit suite, and green there is not the whole story. The live client-contract suite
   (`.crow/arya-test.yaml`, `Keryxion/arya-test` against penny) runs only on a deployment, so a plain
   `main` commit has usually never seen it — check
   `gh api "repos/Keryxion/hermes-converse/deployments?environment=penny"` for the commit before you
   claim a version is validated. A deployment record only proves the deploy happened: the suite's
   own result is the Crow pipeline run of `.crow/arya-test.yaml` for that commit, and the report the
   suite posts as a comment on the deployed pull request. Prefer a commit the live suite has
   actually run green against. When there is none, cut the tag anyway rather than leave `/start/`
   tracking `main`, but say in the changelog entry which suites ran and how each ended — a failed
   live suite is recorded as failed, not merely as run. That is what v0.1.0 does.
3. Tag and release that commit:

   ```bash
   git tag -a v<version> <sha> -m "hermes-converse <version>"
   git push origin v<version>
   gh release create v<version> --verify-tag --title "hermes-converse <version>" --notes-file <notes>
   ```

   The release notes carry the install command with the new SHA
   (`hermes plugins install Keryxion/hermes-converse --ref <sha>`). A commit cannot contain its own
   SHA, so the tagged snapshot's README still names the previous pin — the release notes are the
   authoritative install command for the version they name.
4. Update the pin everywhere a customer reads it, labels included: this file's current-version
   header, `README.md` (the SHA, the `v<version>` tag link, the snapshot date, and the notes on what
   the pin lacks), the install command on <https://keryxion.dev/start/> (in
   `Keryxion/keryxion.dev`, `site/start/index.html`), and the `CHANGELOG.md` entry — record the
   tagged SHA and each suite's result (step 2's Test run, and the live suite only if it actually
   ran — a failure is recorded as a failure). On the site the merge is the publication.
5. Check that the `requires_hermes` floor quoted on `/start/` and in `README.md`'s Requirements
   paragraph both still match `plugin.yaml` at the new tag.
