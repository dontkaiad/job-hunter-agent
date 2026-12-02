"""«Visa sponsorship offered» needs a phrase of HELP in the posting.

The model reads «we can consider H-1B transfers» or «US work authorization required» as an offer. Code
checks the text itself: the extract's ``visa_sponsorship_explicit`` and the geo guard's ``visa_sponsorship``
are believed only with a phrase of help, and an unbacked ``true`` becomes «unknown», never «no visa».
All texts here are made up.
"""
from __future__ import annotations

import pytest

from job_hunter import extract, geo
from job_hunter.schema_extract import ExtractResult

ELIG = geo.parse_eligibility({"home_markets": [{"names": ["freedonia"], "excluded_as": ["Freedonia"]}]})


@pytest.mark.parametrize("text", [
    "We sponsor visas for the right person.",
    "Visa sponsorship is available.",
    "Visa support and relocation assistance included.",
    "We handle the visa for you.",
    "The company will cover your work permit.",
    "We provide visa help after the offer.",
    "We provide visas.",
    "Work permit provided.",
    "Relocation package for the right candidate.",
    "We can help you relocate to the office city.",
    "Спонсируем визу и релокацию.",
    "Поможем с визой и переездом.",
    "Оформляем рабочую визу за счёт компании.",
    "Релокационный пакет и визовая поддержка.",
])
def test_phrases_that_say_the_employer_helps_with_a_visa(text):
    assert geo.mentions_visa_sponsorship(text) is True


@pytest.mark.parametrize("text", [
    "Applicants must hold valid US work authorization; we can consider H-1B transfers.",
    "H-1B transfers are considered.",
    "A visa is required to work here.",
    "Candidates must have a work permit.",
    "Please provide proof of your work permit.",
    "Visa status will be checked at the interview.",
    "Remote within the UK.",
    "визуализация данных, ревизия кода",
    "", None,
])
def test_conditions_and_bare_words_are_not_help(text):
    assert geo.mentions_visa_sponsorship(text) is False


# --- the extract --------------------------------------------------------------------------------


def _extracted(visa):
    return ExtractResult(title="Engineer", stack=["python"], remote=True, visa_sponsorship_explicit=visa,
                         source_channel="@c")


def test_extract_drops_a_visa_claim_the_text_does_not_back():
    text = "Hybrid in Freedonia. US work authorization required; we can consider H-1B transfers."
    out = extract.reconcile(_extracted(True), text)
    assert out.visa_sponsorship_explicit is None          # unknown, not «no visa»


def test_extract_keeps_a_visa_claim_the_text_backs():
    out = extract.reconcile(_extracted(True), "Hybrid in Freedonia. We sponsor visas.")
    assert out.visa_sponsorship_explicit is True


def test_extract_on_an_empty_text_drops_the_claim():
    assert extract.reconcile(_extracted(True), "").visa_sponsorship_explicit is None


@pytest.mark.parametrize("value", [False, None])
def test_extract_never_changes_a_denial_or_an_unknown(value):
    assert extract.reconcile(_extracted(value), "No visa help at all.").visa_sponsorship_explicit is value


# --- the geo guard ------------------------------------------------------------------------------


def _facts(**kw):
    base = {"relocation_offered": None, "visa_sponsorship": "offered", "remote_scope": "unspecified",
            "onsite": "hybrid", "employer_country": "Elbonia"}
    return geo.parse_facts({**base, **kw})


def test_guard_does_not_believe_a_visa_offer_backed_only_by_an_h1b_condition():
    text = "Hybrid. US work authorization required; we can consider H-1B transfers."
    out = geo.confirm_relocation(_facts(), text)
    assert out.visa_sponsorship is None
    assert geo.decide(out, ELIG)[0] == geo.INELIGIBLE      # hybrid abroad without help: cut


def test_guard_believes_a_visa_offer_with_a_phrase_of_help():
    out = geo.confirm_relocation(_facts(), "Hybrid. We sponsor visas.")
    assert out.visa_sponsorship == "offered"
    assert geo.decide(out, ELIG)[0] == geo.ELIGIBLE


def test_guard_leaves_the_relocation_claim_to_the_broad_word_list():
    """relocation_offered keeps the old test: any word about relocation or a visa backs it."""
    facts = _facts(relocation_offered=True, visa_sponsorship=None)
    assert geo.confirm_relocation(facts, "Hybrid. H-1B transfers considered.").relocation_offered is True
    assert geo.confirm_relocation(facts, "Hybrid, no more words.").relocation_offered is None


def test_guard_never_drops_a_denial():
    facts = _facts(visa_sponsorship="not_offered", relocation_offered=False)
    out = geo.confirm_relocation(facts, "nothing")
    assert (out.relocation_offered, out.visa_sponsorship) == (False, "not_offered")
