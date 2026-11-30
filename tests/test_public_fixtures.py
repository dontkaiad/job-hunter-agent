"""The repository is public: eval results and fixtures name no real host, employer or channel (CLAUDE.md)."""
import json
import re
from pathlib import Path

import pytest

from evals.common import anonymize_hosts

EVALS = Path(__file__).resolve().parent.parent / "evals"
NAMES = re.compile(r"https?://|t\.me/|(?<![\w.])@[A-Za-z]\w{3,}|\b[a-z0-9-]+\.(?:com|ai|io|it|co|ru|in|net|org|app|me)\b",
                   re.IGNORECASE)


def _strings(value):
    if isinstance(value, dict):
        for key, item in value.items():
            yield str(key)
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)
    elif isinstance(value, str):
        yield value


@pytest.mark.parametrize("path", sorted((EVALS / "results").glob("*.json")), ids=lambda p: p.name)
def test_a_saved_result_names_no_host_or_channel(path):
    if path.name.endswith(".local.json"):
        pytest.skip("real data, gitignored")
    found = [s for s in _strings(json.loads(path.read_text(encoding="utf-8"))) if NAMES.search(s)]
    assert found == []


@pytest.mark.parametrize("path", sorted((EVALS / "synthetic").glob("*.json")), ids=lambda p: p.name)
def test_a_synthetic_fixture_uses_invented_handles(path):
    if path.name.endswith(".local.json"):
        pytest.skip("real data, gitignored")
    text = " ".join(_strings(json.loads(path.read_text(encoding="utf-8"))))
    handles = re.findall(r"(?<![\w.])@(\w{3,})", text)
    assert [h for h in handles if not h.startswith(("example", "author"))] == []


def test_hosts_are_numbered_by_their_counts_not_their_names():
    saved, real = anonymize_hosts({"zeta.example": {"ok": 3}, "alpha.example": {"failed": 1}, "mid.example": {"ok": 2}})
    assert saved == {"host_1": {"ok": 3}, "host_2": {"ok": 2}, "host_3": {"failed": 1}}
    assert real == {"host_1": "zeta.example", "host_2": "mid.example", "host_3": "alpha.example"}
    assert "example" not in json.dumps(saved)


def test_nothing_to_anonymise():
    assert anonymize_hosts({}) == ({}, {})
