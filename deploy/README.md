# Alpha deploys

Each push to `main` deploys its latest commit to Sakura, Penny and Hermie unless
an open PR in this repository holds that host's label (`alpha:sakura`, `alpha:penny`
or `alpha:hermie`). Forks cannot deploy or reserve a host.

Adding a label deploys the PR head to that host. Pushing to the PR or reopening
it updates all its labeled hosts. If several open PRs hold a host's label, the
most recently updated PR wins. Removing the label or closing the PR returns
the host to the remaining owner or to the latest `main` if none remains.

GitHub Actions checks the latest deployment for each host. It skips the same SHA
while queued, pending, in progress or successful. A deployment with no status
counts as pending for five minutes. Re-run the workflow to retry a failed
request or one that still has no status after five minutes. A host can return
to the same `main` commit after running an alpha SHA.

If an older Crow job reports success after the latest deployment succeeded
or in the same second, GitHub Actions requests the latest SHA again if it
still matches the host's current PR or `main`. This uses the times Crow
reported success. They can differ from the order of the actual restarts.

1. `.github/workflows/alpha.yml` creates a GitHub deployment for the selected SHA and host.
2. Crow receives the deployment webhook and runs `.crow/alpha.yaml` on its docker agent.
3. That step ssh's to `hermes@<host>` with a key whose `authorized_keys` entry forces
   `~/.local/bin/hermes-converse-alpha` (this directory's `hermes-converse-alpha`).
4. The command fetches the commit into `~/.hermes/plugins/hermes-converse`, checks it out,
   restarts `hermes-gateway`, and goes back to the previous commit if
   `/v1/audio/converse` does not answer 400 within two minutes. It does not install
   changed `python_dependencies`; it warns instead.

Crow reports progress on the GitHub deployment for each host. Each host logs its
deploys to `~/.hermes/plugins/hermes-converse/.git/alpha-deploy.log`.

## Setup

- Crow secrets on `Keryxion/hermes-converse`, event `deployment`:
  `alpha_ssh_key` (private key), `alpha_ssh_config` (`Host sakura penny hermie` with
  `HostName`, `User hermes`, `IdentityFile ~/.ssh/alpha`), `alpha_known_hosts`.
- On each host, install `hermes-converse-alpha` as `~/.local/bin/hermes-converse-alpha` and add
  `restrict,command="/home/hermes/.local/bin/hermes-converse-alpha" <public key>` to
  `~/.ssh/authorized_keys`. Reinstall it there when this script changes.
- To add a host, create its label and update the `hosts` list in `alpha.yml`, the
  `environment` list in `.crow/alpha.yaml`, the SSH config secret and known_hosts.
