"""A card id must not appear in the public repository's results, write-ups or scripts.

A card id (a ``work_items.id``, a sample id) points to a real posting in the private database. CLAUDE.md
(«No card ids in public scripts and baselines») says where ids may live: arguments, queries, ``*.local.json``,
the terminal. This test closes the gap for the places they leaked before: ``evals/results/``, ``evals/synthetic/``, ``docs/``,
``scripts/`` and ``tests/``. Every tracked text file there is read; the detector is PURE and has its own tests on made-up
numbers, so no real id is needed anywhere.

What counts as an id here is deliberately narrow (a card id is 5 digits or more today):
  1. a key or a word for an id followed by such a number:  "id": 98765   item_id=98765   --ids 98765 98766
     IDS = [98765, ...]   ids 98765, 98766
  2. three or more such numbers in a row:  98765 98766 98767  /  98765, 98766, 98767
Two kinds of id are NOT card ids and are let through (the tests need them):
  - a key whose last word before ``_id`` / ``_ids`` names another entity: actor, user, superuser, tg,
    telegram, chat, owner (``TEST_SUPERUSER_ID = ...``, ``superuser_ids={...}``, ``actor_id=...``, ``tg_id = ...``);
    ``user_item_id`` is still a card id, since the word right before ``_id`` is ``item``;
  - a placeholder: 6 or more digits that are all the same digit (a made-up «non-existent» id). 5 digits are
    NOT let through: a real card id can be 11111.
This file itself holds made-up ids as examples and is the one file left out of the scan.

What it does NOT catch: a lone 5-digit number with no word for an id next to it, an id written with a
separator («98 765»), an id of 4 digits or fewer, an id spelled in words, a phrase like «id range (N-N)», and
any other file or folder (root documents, code). It is a net for the usual leak, not a proof.
"""
from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import List, Tuple

ROOT = Path(__file__).resolve().parent.parent
SCOPE = ("evals/results/", "evals/synthetic/", "docs/", "scripts/", "tests/")
SELF = "tests/test_no_card_ids_in_public_files.py"
NON_CARD_ENTITIES = frozenset({"actor", "user", "superuser", "tg", "telegram", "chat", "owner"})
TEXT_SUFFIXES = {".json", ".md", ".py", ".sh", ".txt", ".yaml", ".yml", ".sql"}

# A number that is a whole token: not inside a longer word or hex run, not a decimal part, not a
# thousands-grouped amount («12,345»), not a date or a range piece («2026-12-03», «10000-20000»).
_NUM = r"(?<![\w.,-])\d{5,}(?!\w|[.,]\d|-\d)"
# «id», «ids», «item_id», «--ids»; not «valid», «provides», «uid».
_ID_WORD = r"(?<![A-Za-z0-9])(?P<word>(?:[A-Za-z0-9]+_)*ids?|--ids?)(?![A-Za-z0-9])"
_AFTER_WORD = r"[\"'`]?\s*(?:[:=]\s*)?[\[({]?\s*[\"']?"
KEYED = re.compile(_ID_WORD + _AFTER_WORD + r"(?P<num>" + _NUM + ")", re.I)
LISTED = re.compile(_NUM + r"(?:\s*[,\s]\s*" + _NUM + r"){2,}")


def _not_a_card_id(match: "re.Match[str]") -> bool:
    """A key for another entity (``actor_id``, ``superuser_ids``) or a placeholder number. PURE."""
    pieces = match.group("word").lower().split("_")
    if len(pieces) >= 2 and pieces[-2] in NON_CARD_ENTITIES:
        return True
    num = match.group("num")
    return len(num) >= 6 and len(set(num)) == 1


def find_card_ids(text: str) -> List[Tuple[int, str]]:
    """(line number, kind) of every place in ``text`` that looks like a card id. PURE."""
    found: List[Tuple[int, str]] = []
    for number, line in enumerate(text.splitlines(), 1):
        if any(not _not_a_card_id(m) for m in KEYED.finditer(line)):
            found.append((number, "id word + number"))
        elif LISTED.search(line):
            found.append((number, "list of 5+ digit numbers"))
    return found


def _tracked_files() -> List[str]:
    out = subprocess.run(["git", "ls-files", *SCOPE], cwd=ROOT, check=True, capture_output=True, text=True).stdout
    return [p for p in out.splitlines() if Path(p).suffix in TEXT_SUFFIXES and p != SELF]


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


@pytest.mark.parametrize("text", [
    "TEST_SUPERUSER_ID = 111111111",
    "authorize(conn, 222222222, 'app', superuser_ids={222222222})",
    "tg_id = 12345",
    "telegram_user_id: 987654321",
    "actor_id=123456",
    "owner_id = 98765",
    "chat_id: 98765",
    "# ID 999999 does not exist",
    '"id": 555555',
    "item_id = 7777777",
])
def test_ids_of_other_entities_and_placeholders_are_let_through(text):
    assert find_card_ids(text) == [], text


@pytest.mark.parametrize("text", [
    "user_item_id = 98765",                 # the word right before _id is «item»: a card
    "superuser_card_id: 98765",
    '"id": 11111',                          # five identical digits: a real card id can look like this
    "id 123456",
    "ids = [98765, 111111]",                # one real-looking id among placeholders still counts
    "actor_id=111111, item_id=98765",       # an exempt key does not hide a card id on the same line
])
def test_the_exemptions_do_not_hide_a_card_id(text):
    assert find_card_ids(text), text


def test_a_leak_report_names_the_line_not_the_number():
    report = find_card_ids("line one\nids 98765 98766\n")
    assert report == [(2, "id word + number")]
