"""Exercise the trusted GitHub Actions step without network access or deployment credentials."""

import json
import runpy
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = yaml.safe_load((ROOT / ".github/workflows/alpha.yml").read_text())
REPO = "example/plugin"
MAIN, PR, OTHER = "a" * 40, "b" * 40, "c" * 40
HOSTS = ["sakura", "penny", "hermie"]


def pull(*labels, number=42, sha=PR, repo=REPO):
    return {
        "number": number,
        "labels": [{"name": label} for label in labels],
        "head": {"sha": sha, "repo": {"full_name": repo} if repo else None},
    }


@pytest.fixture
def deploy(tmp_path, monkeypatch):
    step = WORKFLOW["jobs"]["deploy"]["steps"][0]
    assert step["shell"] == "python"
    script = tmp_path / "workflow.py"
    script.write_text(step["run"])
    event = tmp_path / "event.json"
    monkeypatch.setenv("GITHUB_REPOSITORY", REPO)
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    monkeypatch.setenv("PATH", str(tmp_path))

    def run(
        action,
        pages,
        *,
        label="",
        labels=(),
        latest=None,
        fail_host=None,
        finished=OTHER,
        completed_at="2026-11-22T16:12:26Z",
        attempt=1,
    ):
        monkeypatch.setenv("GITHUB_RUN_ATTEMPT", str(attempt))
        if action == "push":
            payload = {"ref": "refs/heads/main", "after": OTHER}
        elif action == "deployment_status":
            payload = {
                "action": "created",
                "deployment": {"sha": finished, "environment": "sakura", "task": "deploy"},
                "deployment_status": {"state": "success", "created_at": completed_at},
            }
        else:
            payload = {"action": action, "label": {"name": label}, "pull_request": pull(*labels, sha=OTHER)}
        event.write_text(json.dumps(payload))
        requests = []
        history = latest or {}

        def get(command):
            assert command[:2] == ["gh", "api"]
            path = command[2].removeprefix(f"repos/{REPO}/")
            if path == "pulls?state=open&sort=updated&direction=desc&per_page=100":
                assert command[3:] == ["--paginate", "--slurp"]
                return json.dumps(pages)
            if path == "git/ref/heads/main":
                return json.dumps({"object": {"sha": MAIN}})
            for index, host in enumerate(HOSTS):
                if path == f"deployments?environment={host}&per_page=1":
                    if host not in history:
                        return "[]"
                    sha, state = history[host]
                    age = timedelta(hours=1) if state == "missing" else timedelta()
                    created = datetime.now(UTC) - age
                    return json.dumps([{"id": index, "sha": sha, "created_at": created.isoformat()}])
                if path == f"deployments/{index}/statuses?per_page=1":
                    state = history[host][1]
                    if state in ("new", "missing"):
                        return "[]"
                    return json.dumps([{"state": state, "created_at": "2026-11-22T16:06:57Z"}])
            pytest.fail(f"Unexpected API request {command}")

        def post(command, *, input, text, check):
            assert command == ["gh", "api", f"repos/{REPO}/deployments", "--silent", "--input", "-"]
            assert text and check
            request = json.loads(input)
            assert request["required_contexts"] == [] and request["auto_merge"] is False
            assert request["transient_environment"] is True and request["production_environment"] is False
            host = request["environment"]
            if host == fail_host:
                raise subprocess.CalledProcessError(1, command)
            requests.append((host, request["ref"]))

        with monkeypatch.context() as patch:
            patch.setattr(subprocess, "check_output", get)
            patch.setattr(subprocess, "run", post)
            try:
                runpy.run_path(str(script))
            except SystemExit as exc:
                assert exc.code == (f"Could not request deployments for {fail_host}" if fail_host else 0)
            else:
                assert not fail_host
        return requests

    return run


def test_main_skips_only_hosts_with_open_same_repo_prs(deploy):
    pages = [
        [pull("alpha:penny", repo="fork/plugin"), pull("alpha:hermie", repo=None)],
        [pull("alpha:sakura")],
    ]
    assert deploy("push", [[]]) == [(host, MAIN) for host in HOSTS]
    assert deploy("push", pages) == [("penny", MAIN), ("hermie", MAIN)]
    assert deploy("push", [[pull("alpha:sakura", "alpha:penny", "alpha:hermie")]]) == []


def test_label_events_only_affect_the_changed_host(deploy):
    pages = [[pull("alpha:hermie", "alpha:penny")]]
    assert deploy("labeled", pages, label="alpha:penny") == [("penny", PR)]
    assert deploy("unlabeled", pages, label="alpha:sakura") == [("sakura", MAIN)]
    assert deploy("unlabeled", pages, label="alpha:unknown") == []
    assert deploy("labeled", pages, label="other", labels=["alpha:penny"]) == []
    assert deploy("labeled", pages, label="alpha:sakura") == []


@pytest.mark.parametrize("action", ["synchronize", "reopened"])
def test_only_current_labels_and_current_head_deploy(deploy, action):
    labels = ["alpha:sakura", "alpha:penny", "alpha:hermie"]
    pages = [[pull("alpha:sakura", "alpha:hermie"), pull("alpha:penny", number=8, sha=OTHER)]]
    assert deploy(action, pages, labels=labels) == [("sakura", PR), ("hermie", PR)]
    assert deploy(action, [[]], labels=labels) == []


@pytest.mark.parametrize("action", ["labeled", "synchronize", "reopened"])
def test_delayed_event_does_not_displace_the_latest_owner(deploy, action):
    pages = [[pull("alpha:sakura", number=8, sha=OTHER), pull("alpha:sakura")]]
    assert deploy(action, pages, label="alpha:sakura", labels=["alpha:sakura"]) == [("sakura", OTHER)]


def test_close_restores_main_or_most_recent_remaining_pr(deploy):
    pages = [[pull("alpha:sakura", number=8, sha=OTHER), pull("alpha:sakura", number=9)]]
    assert deploy("closed", pages, labels=["alpha:sakura", "alpha:hermie"]) == [
        ("sakura", OTHER),
        ("hermie", MAIN),
    ]
    assert deploy("unlabeled", pages, label="alpha:sakura") == [("sakura", OTHER)]


@pytest.mark.parametrize("state", ["success", "queued", "in_progress", "pending", "new"])
def test_deduplicate_only_the_latest_sha_per_host(deploy, state):
    latest = {"sakura": (MAIN, state), "penny": (PR, state)}
    assert deploy("push", [[]], latest=latest) == [("penny", MAIN), ("hermie", MAIN)]
    assert deploy("closed", [[]], labels=["alpha:sakura"], latest=latest) == []
    assert deploy("labeled", [[pull("alpha:penny")]], label="alpha:penny", latest=latest) == []


@pytest.mark.parametrize("state", ["failure", "error", "inactive", "missing"])
def test_retry_failed_or_unacknowledged_deployment(deploy, state):
    assert deploy("unlabeled", [[]], label="alpha:penny", latest={"penny": (MAIN, state)}) == [
        ("penny", MAIN)
    ]


def test_late_success_restores_only_the_latest_still_wanted_sha(deploy):
    latest = {"sakura": (MAIN, "success")}
    assert deploy("deployment_status", [[]], latest=latest) == [("sakura", MAIN)]
    assert deploy("deployment_status", [[]], latest=latest, finished=MAIN) == []
    assert deploy("deployment_status", [[]], latest=latest, completed_at="2026-11-22T16:00:00Z") == []
    owners = [[pull("alpha:sakura")]]
    assert deploy("deployment_status", owners, latest=latest) == []
    assert deploy("deployment_status", owners, latest={"sakura": (PR, "success")}) == [("sakura", PR)]


@pytest.mark.parametrize("state", ["pending", "new", "missing", "failure"])
def test_late_success_does_not_repeat_a_pending_or_failed_request(deploy, state):
    assert deploy("deployment_status", [[]], latest={"sakura": (MAIN, state)}) == []


def test_late_success_in_the_same_second_reasserts_the_current_sha(deploy):
    latest = {"sakura": (MAIN, "success")}
    assert deploy("deployment_status", [[]], latest=latest, completed_at="2026-11-22T16:06:57Z") == [
        ("sakura", MAIN)
    ]


@pytest.mark.parametrize(
    "state,retry", [("missing", True), ("failure", True), ("new", False), ("pending", False)]
)
def test_rerun_of_a_correction_can_retry_that_request(deploy, state, retry):
    latest = {"sakura": (MAIN, state)}
    expected = [("sakura", MAIN)] if retry else []
    assert deploy("deployment_status", [[]], latest=latest, attempt=2) == expected


def test_one_failed_request_does_not_skip_other_hosts(deploy):
    assert deploy("push", [[]], fail_host="penny") == [("sakura", MAIN), ("hermie", MAIN)]


def test_workflow_trust_boundary():
    events = WORKFLOW.get("on", WORKFLOW.get(True))
    assert events["push"] == {"branches": ["main"]}
    assert "deployment_status" in events
    assert set(events["pull_request_target"]["types"]) == {
        "labeled",
        "unlabeled",
        "synchronize",
        "reopened",
        "closed",
    }
    assert WORKFLOW["permissions"] == {"contents": "read", "pull-requests": "read", "deployments": "write"}
    job = WORKFLOW["jobs"]["deploy"]
    assert job["if"].split(" || ") == [
        "github.event_name == 'push'",
        "(github.event_name == 'pull_request_target' && github.event.pull_request.head.repo.full_name == github.repository)",
        "(github.event_name == 'deployment_status' && github.event.deployment_status.state == 'success')",
    ]
    assert job["concurrency"] == {"group": "alpha-deployments", "queue": "max"}
    assert not any("uses" in step for step in job["steps"])
    crow = yaml.safe_load((ROOT / ".crow/alpha.yaml").read_text())
    assert crow["skip_clone"] is True
    assert crow["when"] == [{"event": "deployment", "environment": HOSTS}]
