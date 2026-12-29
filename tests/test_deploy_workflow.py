"""Runs the deploy workflow's last step for real, with stand-ins for az, curl and sleep."""

import os
import re
import subprocess
from pathlib import Path

import pytest
import yaml

WORKFLOW = Path(__file__).resolve().parents[1] / ".github/workflows/deploy.yml"
SHA = "c5cf259"
IMAGE = "ghcr.io/me/app"
NEW, OLD = f"{IMAGE}:{SHA}", f"{IMAGE}:b361bb4"
EXPRESSIONS = {
    "github.repository": "me/app",
    "github.sha": SHA,
    "vars.APP_URL": "https://app.test",
    "vars.CONTAINER_APP_NAME": "api",
    "vars.RESOURCE_GROUP": "rg",
}


def render(text: str) -> str:
    return re.sub(r"\$\{\{\s*(\S+)\s*\}\}", lambda m: EXPRESSIONS[m[1]], text)


def run_check(tmp_path, states: list[str], health: str = "200") -> subprocess.CompletedProcess:
    """`states`: what `az containerapp show` prints on each call; the last one repeats."""
    job = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]["deploy"]
    step = job["steps"][-1]
    assert "/health" in step["run"] + str(step.get("env")) and "run" in step
    (tmp_path / "states").write_text("\n".join(states) + "\n", encoding="utf-8")
    fakes = {
        "az": f"""case "$*" in *"containerapp show"*) ;; *) echo '{{}}'; exit 0;; esac
n=$(($(cat {tmp_path}/n 2>/dev/null || echo 0) + 1)); echo $n > {tmp_path}/n
line=$(sed -n "${{n}}p" {tmp_path}/states); echo "${{line:-$(tail -1 {tmp_path}/states)}}" """,
        "curl": f"""echo "$*" >> {tmp_path}/curl.log
case "$*" in *http_code*) printf {health};; esac
[ {health} = 200 ] || exit 28""",
        "sleep": "exit 0",
    }
    for name, body in fakes.items():
        (tmp_path / name).write_text(f"#!/bin/bash\n{body}\n", encoding="utf-8")
        (tmp_path / name).chmod(0o755)
    env = {k: render(str(v)) for k, v in {**job.get("env", {}), **step.get("env", {})}.items()}
    return subprocess.run(
        ["bash", "-e", "-c", render(step["run"])],
        check=False,
        capture_output=True,
        text=True,
        timeout=60,
        env={**env, "GITHUB_SHA": SHA, "PATH": f"{tmp_path}{os.pathsep}/usr/bin{os.pathsep}/bin"},
    )


def test_passes_when_the_new_revision_is_ready(tmp_path):
    result = run_check(tmp_path, [f"api--14 api--14 {NEW}"])
    assert result.returncode == 0, result.stdout + result.stderr


def test_waits_for_a_cold_start(tmp_path):
    result = run_check(tmp_path, [f"api--14 api--13 {NEW}"] * 3 + [f"api--14 api--14 {NEW}"])
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize(
    "state",
    [
        f"api--14 api--13 {NEW}",  # the new revision couldn't pull its image; the old one answers
        f"api--14 none {NEW}",  # nothing has ever been ready
        f"api--13 api--13 {OLD}",  # the update didn't take
    ],
)
def test_fails_while_the_old_revision_answers(tmp_path, state):
    result = run_check(tmp_path, [state])
    assert result.returncode == 1
    assert "::error::" in result.stdout


def test_fails_when_the_ready_revision_does_not_answer(tmp_path):
    result = run_check(tmp_path, [f"api--14 api--14 {NEW}"], health="000")
    assert result.returncode == 1


def test_a_health_request_cannot_hang(tmp_path):
    run_check(tmp_path, [f"api--14 api--14 {NEW}"])
    calls = (tmp_path / "curl.log").read_text(encoding="utf-8").splitlines()
    assert calls and all("--max-time" in c for c in calls)
