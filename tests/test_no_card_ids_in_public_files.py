"""A card id must not appear in the public repository's results, write-ups or scripts.

A card id (a ``work_items.id``, a sample id) points to a real posting in the private database. CLAUDE.md
(«No card ids in public scripts and baselines») says where ids may live: arguments, queries, ``*.local.json``,
the terminal. This test closes the gap for the three places they leaked before: ``evals/results/``, ``docs/``
and ``scripts/``. Every tracked text file there is read; the detector is PURE and has its own tests on made-up
numbers, so no real id is needed anywhere.

What counts as an id here is deliberately narrow (a card id is 5 digits or more today):
  1. a key or a word for an id followed by such a number:  "id": 98765   item_id=98765   --ids 98765 98766
     IDS = [98765, ...]   ids 98765, 98766
  2. three or more such numbers in a row:  98765 98766 98767  /  98765, 98766, 98767
What it does NOT catch: a lone 5-digit number with no word for an id next to it, an id written with a
separator («98 765»), an id of 4 digits or fewer, an id spelled in words, and any other file or folder
(tests, ``evals/synthetic``, root documents). It is a net for the usual leak, not a proof.
"""
from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import List, Tuple

ROOT = Path(__file__).resolve().parent.parent
SCOPE = ("evals/results/", "docs/", "scripts/")
TEXT_SUFFIXES = {".json", ".md", ".py", ".sh", ".txt", ".yaml", ".yml", ".sql"}

# A number that is a whole token: not inside a longer word or hex run, not a decimal part, not a
# thousands-grouped amount («12,345»), not a date or a range piece («2026-12-03», «10000-20000»).
_NUM = r"(?<![\w.,-])\d{5,}(?!\w|[.,]\d|-\d)"
# «id», «ids», «item_id», «--ids»; not «valid», «provides», «uid».
_ID_WORD = r"(?<![A-Za-z0-9])(?:ids?|[a-z]+_ids?|--ids?)(?![A-Za-z0-9])"
_AFTER_WORD = r"[\"'`]?\s*(?:[:=]\s*)?[\[({]?\s*[\"']?"
KEYED = re.compile(_ID_WORD + _AFTER_WORD + _NUM, re.I)
LISTED = re.compile(_NUM + r"(?:\s*[,\s]\s*" + _NUM + r"){2,}")


def find_card_ids(text: str) -> List[Tuple[int, str]]:
    """(line number, kind) of every place in ``text`` that looks like a card id. PURE."""
    found: List[Tuple[int, str]] = []
    for number, line in enumerate(text.splitlines(), 1):
        if KEYED.search(line):
            found.append((number, "id word + number"))
        elif LISTED.search(line):
            found.append((number, "list of 5+ digit numbers"))
    return found


def _tracked_files() -> List[str]:
    out = subprocess.run(["git", "ls-files", *SCOPE], cwd=ROOT, check=True, capture_output=True, text=True).stdout
    return [p for p in out.splitlines() if Path(p).suffix in TEXT_SUFFIXES]


def test_no_card_ids_in_results_docs_and_scripts():
    files = _tracked_files()
    assert files, "the scope is empty: the guard would pass vacuously"
    leaks = []
    for path in files:
        for line, kind in find_card_ids((ROOT / path).read_text(encoding="utf-8", errors="replace")):
            leaks.append(f"{path}:{line} ({kind})")      # the number itself is not printed
    assert not leaks, ("a card id is in a public file; use an argument, a query, a case number or a "
                       "*.local.json file (CLAUDE.md, «No card ids in public scripts and baselines»):\n"
                       + "\n".join(leaks))


# --- the detector, on made-up numbers -------------------------------------------------------------

import pytest  # noqa: E402


@pytest.mark.parametrize("text", [
    '      "id": 98765,',
    '"item_id": 98765',
    '"sample_id":98765',
    "IDS = [98765, 98766]",
    "ids = (98765,",
    "python -m evals.x run --ids 98765 98766 --runs 5",
    "--ids=98765",
    "work_item id=98765: missing",
    "the ids 98765, 98766 and 98767 were repaired",
    "id 987654 is long",
    "(ids: 98765)",
    "98765 98766 98767",
    "see 98765, 98766, 98767 above",
])
def test_the_detector_finds_a_card_id(text):
    assert find_card_ids(text), text


@pytest.mark.parametrize("text", [
    # dates, versions, hashes
    "run on 2026-12-03 at commit 49b4733",
    "sha256 0033a564d939ca1ac36b4eebaed21a22f1fadc93ce81a10ad5e1dc957ef7e153",
    "version 1.12345 and 3.14159",
    # money, tokens, sizes, ports, counts
    "salary 250000 RUB, floor 300000 rub",
    "tokens_total: input 135605, output 10524",
    '"input": 135605, "cache_write": 0, "output": 10524',
    "cost $12345.67 for 16384 bytes on port 55432",
    "250 320 cache-read tokens, 8344 written",
    "a thousands amount 12,345 and 123,456,789",
    "range 10000-20000 and 10000–20000",
    # short ids and non-ids
    '"id": 123, "id": 9999',
    "the id column and the ids of the cards",
    "uid 10001 runs the app; valid 12345; provides 12345",
    "n = 21, 17 of 62, 11505th place",
    # two five-digit numbers are not a list, and numbers separated by words are not adjacent
    "between 12345 and 23456",
    "12345, 23456",
    "",
])
def test_the_detector_leaves_ordinary_numbers_alone(text):
    assert find_card_ids(text) == [], text


def test_a_leak_report_names_the_line_not_the_number():
    report = find_card_ids("line one\nids 98765 98766\n")
    assert report == [(2, "id word + number")]
