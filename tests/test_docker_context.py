"""The image is built from an allowlist (.dockerignore). CI tests run from the checkout, so a file the
app needs but the list forgot would only break after the deploy; these checks catch it earlier."""
import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
LINES = [l.strip() for l in (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()]
RULES = [l for l in LINES if l and not l.startswith("#")]
ALLOW = [l[1:] for l in RULES if l.startswith("!")]
DENY_AFTER = [l for l in RULES[1:] if not l.startswith("!")]


def _regex(pattern):
    out = re.escape(pattern).replace(r"\*\*/", "(?:.*/)?").replace(r"\*", "[^/]*")
    return re.compile(out + r"\Z")


def allowed(path):
    return any(_regex(p).match(path) for p in ALLOW) and not any(_regex(p).match(path) for p in DENY_AFTER)


def test_everything_is_excluded_first():
    assert RULES[0] == "*" and DENY_AFTER == ["**/*.local.json"] and RULES[-1] == DENY_AFTER[0]


def test_every_file_the_app_and_the_dashboard_need_is_listed():
    try:
        tracked = subprocess.run(["git", "ls-files"], cwd=ROOT, capture_output=True, text=True, check=True).stdout.split()
    except (OSError, subprocess.CalledProcessError):
        pytest.skip("not a git checkout")
    needed = [f for f in tracked if f.startswith(("job_hunter/", "migrations/", "evals/", "scripts/", "frontend/src/"))
              or f in ("requirements.txt", "docker-entrypoint.sh", "config/profile.example.yaml",
                       "config/competencies.example.yaml", "frontend/package.json", "frontend/package-lock.json",
                       "frontend/index.html", "frontend/vite.config.js")]
    assert len(needed) > 80
    assert [f for f in needed if not allowed(f)] == []


@pytest.mark.parametrize("path", [
    ".env", "config/profile.local.yaml", "config/profile.local.yaml.bak", "config/competencies.local.yaml",
    "backups/pipeline_20260101.sql", "job_hunter/notes.txt", "job_hunter/profile.py.bak", "scripts/dump.sql",
    "data/job_hunter.db", "evals/private.yaml", "frontend/src/assets/photo.png", "notes.md",
    "evals/synthetic/real.local.json", "evals/results/run.local.json",
])
def test_private_files_and_copies_are_not_listed(path):
    assert not allowed(path)
