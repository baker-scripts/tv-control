"""The release job's pin step, run as a script on throwaway compose files. No push leaves the temp dir."""

import json
import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
IMAGE = "ghcr.io/baker-scripts/tv-control"
# A git hook exports GIT_DIR and friends; inherited, they would aim these git calls at the real repo.
ENV = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
OLD = f"    image: {IMAGE}:2020.01.01@sha256:{'a' * 64}\n"
NEW = f"    image: {IMAGE}:2020.02.02@sha256:{'b' * 64}\n"
OTHER = f"    image: ghcr.io/example/other:1.0@sha256:{'c' * 64}\n"


def pin_step() -> str:
    out = subprocess.run(
        [
            "yq",
            "-o=json",
            ".jobs.bump-deploy-repo.steps",
            str(ROOT / ".github/workflows/ci.yml"),
        ],
        capture_output=True,
        check=True,
    ).stdout
    return str(next(s["run"] for s in json.loads(out) if "run" in s))


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, env=ENV, capture_output=True, check=True, text=True
    ).stdout


def run_step(
    tmp: Path, files: dict[str, str], listed: str
) -> tuple[subprocess.CompletedProcess[str], Path]:
    origin, deploy, stubs = tmp / "origin.git", tmp / "deploy", tmp / "stubs"
    git(tmp, "init", "-q", "--bare", str(origin))
    git(tmp, "init", "-q", "-b", "base", str(deploy))
    for name, text in files.items():
        (deploy / name).write_text(text)
    git(deploy, "add", "-A")
    git(
        deploy,
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@localhost",
        "commit",
        "-qm",
        "seed",
    )
    git(deploy, "remote", "add", "origin", str(origin))
    stubs.mkdir()
    gh = stubs / "gh"
    gh.write_text('#!/bin/sh\necho "$@" >>"$GH_LOG"\n')
    gh.chmod(0o755)
    env = ENV | {
        "PATH": f"{stubs}:{os.environ['PATH']}",
        "GH_LOG": str(tmp / "gh.log"),
        "IMAGE": IMAGE,
        "TAG": "2020.02.02",
        "DIGEST": f"sha256:{'b' * 64}",
        "TARGET_REPO": "example/deploy",
        "TARGET_BASE": "base",
        "TARGET_FILE": listed,
        "GITHUB_SERVER_URL": "https://example.invalid",
        "GITHUB_REPOSITORY": "example/app",
        "GITHUB_SHA": "0" * 40,
    }
    done = subprocess.run(
        ["bash", "-c", pin_step()],
        cwd=deploy,
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )
    return done, deploy


@pytest.mark.parametrize("listed", ["one.yml two.yml", "one.yml\ntwo.yml\n"])
def test_every_listed_file_is_pinned_in_one_pr(tmp_path: Path, listed: str) -> None:
    done, deploy = run_step(
        tmp_path, {"one.yml": OTHER + OLD, "two.yml": OLD + OTHER}, listed
    )
    assert done.returncode == 0, done.stdout + done.stderr
    assert (deploy / "one.yml").read_text() == OTHER + NEW
    assert (deploy / "two.yml").read_text() == NEW + OTHER
    assert git(deploy, "diff", "--name-only", "base", "HEAD").split() == [
        "one.yml",
        "two.yml",
    ]
    assert len((tmp_path / "gh.log").read_text().split("pr create")) == 2


def test_one_file_form(tmp_path: Path) -> None:
    done, deploy = run_step(tmp_path, {"one.yml": OLD, "two.yml": OLD}, "one.yml")
    assert done.returncode == 0, done.stdout + done.stderr
    assert git(deploy, "diff", "--name-only", "base", "HEAD").split() == ["one.yml"]


@pytest.mark.parametrize(
    ("second", "listed"),
    [
        (OTHER, "one.yml two.yml"),
        (OLD + OLD, "one.yml two.yml"),
        (OLD, "one.yml gone.yml"),
        (OLD, " "),
    ],
)
def test_a_bad_list_fails_and_changes_nothing(
    tmp_path: Path, second: str, listed: str
) -> None:
    done, deploy = run_step(tmp_path, {"one.yml": OLD, "two.yml": second}, listed)
    assert done.returncode != 0
    assert "::error::" in done.stdout
    assert git(deploy, "status", "--porcelain") == ""
    assert git(tmp_path / "origin.git", "branch", "--list") == ""
    assert not (tmp_path / "gh.log").exists()
