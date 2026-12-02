"""scripts/squash_merge.sh: the merge refuses unless CI finished with success, and what it does when it does merge.

A fake `gh` (a shell stub driven by files) stands in for GitHub; git is real, with a local bare repository as
`origin`. Nothing here touches the network or the real repository.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "squash_merge.sh"
IDENT = {"GIT_AUTHOR_NAME": "Kai Lark", "GIT_AUTHOR_EMAIL": "noreply@heylark.dev",
         "GIT_COMMITTER_NAME": "Kai Lark", "GIT_COMMITTER_EMAIL": "noreply@heylark.dev"}

GH_STUB = """#!/usr/bin/env bash
D="$GH_STUB_DIR"
echo "$*" >> "$D/gh_calls.log"
case "$1 $2" in
  "pr view")
    if [[ "$*" == *statusCheckRollup* ]]; then cat "$D/view_after.json"
    elif [[ "$*" == *baseRefName* ]]; then cat "$D/view_main.json"
    else cat "$D/view_mergeable.json"; fi ;;
  "pr checks") cat "$D/checks_out.txt"; exit "$(cat "$D/checks_rc")" ;;
  "pr close") echo "$*" >> "$D/closed.log" ;;
  "run list") cat "$D/runs.json" ;;
  *) echo "unexpected gh call: $*" >&2; exit 99 ;;
esac
"""


def _git(cwd, *args, env=None):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True,
                          env={**os.environ, **IDENT, **(env or {})}).stdout.strip()


class Sandbox:
    def __init__(self, tmp: Path):
        self.tmp = tmp
        self.stub = tmp / "stub"
        self.stub.mkdir()
        gh = self.stub / "gh"
        gh.write_text(GH_STUB)
        gh.chmod(0o755)
        self.origin = tmp / "origin.git"
        self.work = tmp / "work"
        _git(tmp, "init", "-q", "--bare", "-b", "main", str(self.origin))
        _git(tmp, "clone", "-q", str(self.origin), str(self.work))
        (self.work / "a.txt").write_text("one\n")
        _git(self.work, "add", "a.txt")
        _git(self.work, "commit", "-q", "-m", "base")
        _git(self.work, "push", "-q", "origin", "HEAD:main")
        _git(self.work, "checkout", "-q", "-b", "feature")
        (self.work / "b.txt").write_text("feature\n")
        _git(self.work, "add", "b.txt")
        _git(self.work, "commit", "-q", "-m", "feature work")
        _git(self.work, "push", "-q", "origin", "feature")
        _git(self.work, "checkout", "-q", "main")
        self.head = _git(self.work, "rev-parse", "origin/feature")
        self.main_before = _git(self.work, "rev-parse", "origin/main")
        self.set(rollup=[{"name": "pytest", "conclusion": "SUCCESS", "status": "COMPLETED"}])

    def set(self, *, state="OPEN", draft=False, mergeable="MERGEABLE", rollup=None, checks_out="pytest\tpass\n",
            checks_rc=0, after_head=None, base="main"):
        (self.stub / "view_main.json").write_text(json.dumps({
            "state": state, "isDraft": draft, "mergeable": mergeable, "headRefName": "feature",
            "headRefOid": self.head, "baseRefName": base}))
        (self.stub / "view_mergeable.json").write_text(json.dumps({"mergeable": mergeable}))
        if rollup is not None:
            self.rollup = rollup
        (self.stub / "view_after.json").write_text(json.dumps({
            "headRefOid": after_head or self.head, "statusCheckRollup": self.rollup}))
        (self.stub / "checks_out.txt").write_text(checks_out)
        (self.stub / "checks_rc").write_text(str(checks_rc))
        (self.stub / "runs.json").write_text("[]")

    def run(self, *args, env=None):
        full_env = {**os.environ, **IDENT, **(env or {}), "GH_STUB_DIR": str(self.stub),
                    "PATH": f"{self.stub}:{os.environ['PATH']}"}
        # never wait for a deploy in a test: if a guard is broken the run must end, not hang for 20 minutes
        return subprocess.run(["bash", str(SCRIPT), "--no-wait-deploy", *args], cwd=self.work, capture_output=True,
                              text=True, env=full_env, timeout=60)

    def origin_main(self):
        return _git(self.work, "--git-dir", str(self.origin), "rev-parse", "main")

    def gh_calls(self):
        p = self.stub / "gh_calls.log"
        return p.read_text() if p.exists() else ""


@pytest.fixture
def sb(tmp_path):
    if shutil.which("python3") is None:
        pytest.skip("python3 is needed by the script")
    return Sandbox(tmp_path)


def _stopped(r, sb, needle):
    assert r.returncode == 1, (r.stdout, r.stderr)
    assert needle in r.stderr, r.stderr
    assert "Nothing was merged" in r.stderr
    assert sb.origin_main() == sb.main_before, "main must be untouched"
    assert not (sb.stub / "closed.log").exists(), "the PR must not be closed"


# --- what stops the merge --------------------------------------------------------------------------


def test_failed_checks_stop_the_merge(sb):
    sb.set(checks_out="pytest\tfail\n", checks_rc=1)
    _stopped(sb.run("7", "feat: x", "--no-wait-deploy"), sb, "did not finish with success")


def test_pending_checks_stop_the_merge(sb):
    sb.set(checks_out="pytest\tpending\n", checks_rc=8)
    _stopped(sb.run("7", "feat: x"), sb, "did not finish with success")


def test_no_checks_at_all_stop_the_merge(sb):
    sb.set(checks_out="no checks reported on the 'feature' branch\n", checks_rc=1)
    _stopped(sb.run("7", "feat: x"), sb, "no checks are reported")


def test_a_check_that_is_not_a_success_stops_even_when_the_exit_code_is_zero(sb):
    sb.set(rollup=[{"name": "pytest", "conclusion": "SUCCESS"}, {"name": "lint", "conclusion": "SKIPPED"}])
    _stopped(sb.run("7", "feat: x"), sb, "lint: SKIPPED")


def test_an_empty_rollup_stops(sb):
    sb.set(rollup=[])
    _stopped(sb.run("7", "feat: x"), sb, "no check results")


def test_commits_pushed_while_waiting_stop_the_merge(sb):
    sb.set(after_head="f" * 40)
    _stopped(sb.run("7", "feat: x"), sb, "new commits were pushed")


@pytest.mark.parametrize("kw,needle", [
    ({"mergeable": "CONFLICTING"}, "not mergeable"),
    ({"state": "CLOSED"}, "not open"),
    ({"draft": True}, "draft"),
    ({"base": "other"}, "does not target"),
])
def test_a_pr_that_cannot_be_merged_stops(sb, kw, needle):
    sb.set(**kw)
    _stopped(sb.run("7", "feat: x"), sb, needle)


def test_a_wrong_identity_stops_before_anything_is_asked_of_github(sb):
    r = sb.run("7", "feat: x", env={"GIT_AUTHOR_EMAIL": "someone@example.com"})
    assert r.returncode == 1 and "GIT_AUTHOR_IDENT" in r.stderr
    assert sb.gh_calls() == "", "no GitHub call before the identity is right"
    assert sb.origin_main() == sb.main_before


@pytest.mark.parametrize("subject,body,needle", [
    ("feat: x", "Co-Authored-By: someone", "Co-Authored-By"),
    ("feat: x Generated with a tool", "", "Co-Authored-By or"),
    ("feat: closes #21", "", "issue-closing keyword"),
    ("feat: x", "This fixes #3 for good", "issue-closing keyword"),
])
def test_a_forbidden_message_stops(sb, subject, body, needle):
    r = sb.run("7", subject, body)
    assert r.returncode == 1 and needle in r.stderr
    assert sb.origin_main() == sb.main_before


def test_a_squash_that_conflicts_stops_and_pushes_nothing(sb):
    # main moves after the branch was cut and touches the same file
    _git(sb.work, "checkout", "-q", "-b", "other", "main")
    (sb.work / "b.txt").write_text("clash\n")
    _git(sb.work, "add", "b.txt")
    _git(sb.work, "commit", "-q", "-m", "clash")
    _git(sb.work, "push", "-q", "origin", "other:main")
    _git(sb.work, "checkout", "-q", "main")
    before = _git(sb.work, "--git-dir", str(sb.origin), "rev-parse", "main")
    r = sb.run("7", "feat: x", "--no-wait-deploy")
    assert r.returncode == 1 and "does not apply cleanly" in r.stderr
    assert sb.origin_main() == before
    assert not (sb.stub / "closed.log").exists()


# --- what a merge does -----------------------------------------------------------------------------


def test_dry_run_checks_everything_and_merges_nothing(sb):
    r = sb.run("--dry-run", "7", "feat: x")
    assert r.returncode == 0 and "DRY RUN OK" in r.stdout, (r.stdout, r.stderr)
    assert sb.origin_main() == sb.main_before and not (sb.stub / "closed.log").exists()


def test_a_green_pr_is_squashed_with_the_owner_identity_and_the_pr_is_closed(sb):
    (sb.work / "scratch.txt").write_text("uncommitted work of the caller\n")
    r = sb.run("--no-wait-deploy", "7", "feat: x", "Body line.")
    assert r.returncode == 0, (r.stdout, r.stderr)
    new = sb.origin_main()
    assert new != sb.main_before
    assert _git(sb.work, "--git-dir", str(sb.origin), "rev-list", "--count", f"{sb.main_before}..{new}") == "1"
    parents = _git(sb.work, "--git-dir", str(sb.origin), "log", "-1", "--format=%P", new).split()
    assert parents == [sb.main_before], "a squash: one commit, one parent"
    fmt = _git(sb.work, "--git-dir", str(sb.origin), "log", "-1", "--format=%an <%ae>|%cn <%ce>|%s", new)
    assert fmt == "Kai Lark <noreply@heylark.dev>|Kai Lark <noreply@heylark.dev>|feat: x (#7)"
    assert _git(sb.work, "--git-dir", str(sb.origin), "show", f"{new}:b.txt") == "feature"
    closed = (sb.stub / "closed.log").read_text()
    assert f"pr close 7 --comment Squashed into {new[:7]} on main." in closed
    assert "issue" not in sb.gh_calls(), "the script never touches issues"
    assert (sb.work / "scratch.txt").read_text() == "uncommitted work of the caller\n"
    wt = sb.work / ".git" / "worktrees"
    assert not wt.exists() or not list(wt.glob("*")), "the throwaway worktree is removed"


def test_the_script_documents_the_rules_it_enforces():
    text = SCRIPT.read_text()
    for needle in ("gh pr checks", "--watch", "no checks reported", "Co-Authored-By", "closing an issue is the owner"):
        assert needle in text, needle
    assert os.access(SCRIPT, os.X_OK), "the script must be executable"
