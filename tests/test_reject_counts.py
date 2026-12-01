"""reject_counts: one row per (UTC day, reason), numbers only, bumped where a card is refused or deleted.

A card scored below min_persist is deleted together with its journal, so without this table the reason
it left is lost. The counter rides on the same transaction as the move / the deletion, never blocks
it, and carries no id, text, company or channel.
"""
from __future__ import annotations

import pytest

from _llm_extract import llm_extracts_salary_of
from job_hunter import pipeline, store
from job_hunter.pipeline import Deps
from test_geo import _FACTS_COUNTRY, _run as run_geo
from test_topic_score_skip import ToolLLM, _deps as topic_deps, _topic_item

GOOD_POST = ("Remote Senior Python engineer building LLM RAG agents with Claude API and "
             "FastAPI. Salary 250000-350000 RUB. Contact @hr_acme")
LOW_PAY_POST = "Remote AI Prompt Engineer, RAG. Salary 80000-90000 RUB. @hr"


def _counts(conn):
    return {r["reason"]: r["n"] for r in conn.execute("SELECT reason, n FROM reject_counts").fetchall()}


def _insert(conn, text=GOOD_POST, mid="1", channel="@c", link=None):
    return store.insert_item(conn, raw_text=text, source_channel=channel, source_message_id=mid, source_link=link)


def _judge(fake_llm, score):
    fake_llm.set_for("hiring-fit JUDGE", '{"relevance_score": %d, "Обоснование": "r"}' % score)


# --- one test per reason -------------------------------------------------------------------------


def test_below_persist_is_deleted_and_counted(conn, fake_llm, fake_fx):
    _judge(fake_llm, 10)
    deps = Deps(llm_client=fake_llm, fx=fake_fx, use_llm_extract=False, min_persist_score=25)
    iid = _insert(conn)
    pipeline.run_to_gate(conn, iid, deps=deps)
    assert store.get_item(conn, iid) is None            # gone with its journal...
    assert _counts(conn) == {"threshold_persist": 1}    # ...and still counted


def test_between_persist_and_surface_is_kept_and_counted(conn, fake_llm, fake_fx):
    _judge(fake_llm, 40)
    deps = Deps(llm_client=fake_llm, fx=fake_fx, use_llm_extract=False, min_persist_score=25)
    iid = _insert(conn)
    pipeline.run_to_gate(conn, iid, deps=deps)
    assert store.get_item(conn, iid).state == "rejected"
    assert _counts(conn) == {"threshold_surface": 1}


def test_salary_guard_counted(conn, fake_llm, fake_fx):
    _judge(fake_llm, 88)
    llm_extracts_salary_of(fake_llm, LOW_PAY_POST)
    deps = Deps(llm_client=fake_llm, fx=fake_fx, use_llm_extract=True, salary_guard=True)
    iid = _insert(conn, LOW_PAY_POST)
    pipeline.run_to_gate(conn, iid, deps=deps)
    assert store.get_item(conn, iid).state == "rejected"
    assert _counts(conn) == {"salary": 1}


def test_office_guard_counted(conn, fake_llm, fake_fx):
    deps = Deps(llm_client=fake_llm, fx=fake_fx, use_llm_extract=True)
    fake_llm.set_for("strict JSON", '{"title":"Senior Python Engineer","stack":["python","llm"],'
                                    '"remote":false,"relocation":false,"location":"Moscow office"}')
    _judge(fake_llm, 95)
    iid = _insert(conn, "Office Python Senior LLM role in Moscow. @hr")
    pipeline.run_to_gate(conn, iid, deps=deps)
    assert store.get_item(conn, iid).state == "rejected"
    assert _counts(conn) == {"office": 1}


def test_old_residency_guard_counted(conn, fake_llm, fake_fx):
    deps = Deps(llm_client=fake_llm, fx=fake_fx, use_llm_extract=True, residency_guard=True)
    fake_llm.set_for("strict JSON", '{"title":"Senior Python Engineer","stack":["python","llm"],'
                                    '"remote":true,"relocation":false,"remote_location_restricted":true}')
    _judge(fake_llm, 95)
    iid = _insert(conn, "Remote Python Senior LLM role, residents of one country only. @hr")
    pipeline.run_to_gate(conn, iid, deps=deps)
    assert store.get_item(conn, iid).state == "rejected"
    assert _counts(conn) == {"residency": 1}


def test_geo_cut_counted(conn, fake_fx):
    item, _deps, _ = run_geo(conn, fake_fx, _FACTS_COUNTRY)
    assert item.state == "rejected" and item.geo_verdict == "ineligible"
    assert _counts(conn) == {"geo": 1}


def test_duplicate_is_counted_as_dedup_not_as_a_threshold(conn, fake_llm, fake_fx):
    _judge(fake_llm, 85)
    deps = Deps(llm_client=fake_llm, fx=fake_fx, use_llm_extract=False, min_persist_score=25)
    first = _insert(conn, mid="1", channel="@a", link="https://example.test/job/1")
    pipeline.run_to_gate(conn, first, deps=deps)
    assert store.get_item(conn, first).state == "surfaced" and _counts(conn) == {}
    second = _insert(conn, mid="2", channel="@b", link="https://example.test/job/1")
    pipeline.run_to_gate(conn, second, deps=deps)
    assert store.get_item(conn, second) is None
    assert _counts(conn) == {"dedup": 1}


def test_duplicate_is_dedup_also_when_min_persist_is_off(conn, fake_llm, fake_fx):
    """The kept-as-rejected branch must not label a duplicate «threshold_surface»."""
    _judge(fake_llm, 85)
    deps = Deps(llm_client=fake_llm, fx=fake_fx, use_llm_extract=False, min_persist_score=0)
    pipeline.run_to_gate(conn, _insert(conn, mid="1", channel="@a", link="https://example.test/job/1"), deps=deps)
    second = _insert(conn, mid="2", channel="@b", link="https://example.test/job/1")
    pipeline.run_to_gate(conn, second, deps=deps)
    assert store.get_item(conn, second).state == "rejected"
    assert _counts(conn) == {"dedup": 1}


def test_topic_gate_skip_counted_as_other(conn, fake_fx):
    deps = topic_deps(ToolLLM(), fake_fx, 0.0)
    iid = _topic_item(conn, deps)
    pipeline.advance_by_id(conn, iid, deps=deps)
    assert store.get_item(conn, iid).state == "rejected"
    assert _counts(conn) == {"other": 1}


# --- the counter itself --------------------------------------------------------------------------


def test_a_surfaced_card_counts_nothing(conn, fake_llm, fake_fx):
    _judge(fake_llm, 85)
    deps = Deps(llm_client=fake_llm, fx=fake_fx, use_llm_extract=False, min_persist_score=25)
    pipeline.run_to_gate(conn, _insert(conn), deps=deps)
    assert _counts(conn) == {}


def test_same_day_same_reason_accumulates_and_a_new_day_is_a_new_row(conn, monkeypatch):
    monkeypatch.setattr(store, "now_iso", lambda: "2026-12-01T23:59:59+00:00")
    store.count_reject(conn, "geo")
    store.count_reject(conn, "geo")
    store.count_reject(conn, "salary")
    monkeypatch.setattr(store, "now_iso", lambda: "2026-12-02T00:00:01+00:00")
    store.count_reject(conn, "geo")
    conn.commit()
    rows = {(r["day"], r["reason"]): r["n"]
            for r in conn.execute("SELECT day, reason, n FROM reject_counts").fetchall()}
    assert rows == {("2026-12-01", "geo"): 2, ("2026-12-01", "salary"): 1, ("2026-12-02", "geo"): 1}


def test_unknown_reason_is_counted_as_other(conn):
    store.count_reject(conn, "something new")
    conn.commit()
    assert _counts(conn) == {"other": 1}


def test_the_table_holds_only_numbers(conn):
    """No item id, text, company or channel column: day, reason and a count, nothing else."""
    cols = [r["column_name"] for r in conn.execute(
        "SELECT column_name FROM information_schema.columns WHERE table_name = 'reject_counts' "
        "ORDER BY ordinal_position").fetchall()]
    assert cols == ["day", "reason", "n"]


def test_a_failing_counter_never_blocks_the_rejection(conn, fake_llm, fake_fx):
    conn.execute("DROP TABLE reject_counts")
    conn.commit()
    _judge(fake_llm, 40)
    deps = Deps(llm_client=fake_llm, fx=fake_fx, use_llm_extract=False, min_persist_score=25)
    iid = _insert(conn)
    pipeline.run_to_gate(conn, iid, deps=deps)
    assert store.get_item(conn, iid).state == "rejected"
    assert [t["to_state"] for t in store.list_transitions(conn, iid)][-1] == "rejected"


def test_a_rolled_back_move_does_not_count(conn, fake_llm, fake_fx):
    """The counter shares the transaction: a move that fails (the card changed state under us) counts nothing."""
    iid = _insert(conn)
    conn.commit()
    with pytest.raises(store.StateConflict):
        store.update_state(conn, iid, "rejected", from_state="surfaced", kind="deterministic",
                           actor="system", reason="x", reject_reason="geo")
    assert _counts(conn) == {}


def test_retention_cleanups_do_not_count(conn, fake_fx):
    item, _deps, _ = run_geo(conn, fake_fx, _FACTS_COUNTRY)
    before = _counts(conn)
    conn.execute("UPDATE work_items SET updated_at = '2020-01-01T00:00:00+00:00' WHERE id = %s", (item.id,))
    conn.commit()
    assert store.purge_expired_geo_cut(conn) == 1
    assert _counts(conn) == before == {"geo": 1}
