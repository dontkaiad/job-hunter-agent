"""Topic-gated vacancies are scored only as a stable sample; the rest skip the model.

Case 0005 follow-up. A vacancy extracted as ``heuristic:topic`` (no AI/ML/LLM word) gets the Haiku
score only when a hash of its id falls in the sample share (0.28 in production); the others move
extracted -> rejected with no model call, NO score and the journal reason
``pipeline.SKIP_REASON_TOPIC``. They must not count as scored anywhere.
"""
import os
import subprocess
import sys

import pytest

from job_hunter import add_by_url, config, pipeline, run, scoring, states, store
from job_hunter.pipeline import SKIP_REASON_TOPIC, Deps
from job_hunter.states import EXTRACTED, REJECTED

OFF_TOPIC = "Senior accountant for a Warsaw office, Excel and ledgers, full time position. Apply @hr_acme"
AI_POST = "Remote Senior Python engineer building LLM RAG agents with Claude API and FastAPI. Apply @hr_acme"
LOW = {"relevance_score": 10, "insufficient_content": False, "reasoning": "wrong domain"}


class ToolLLM:
    """Fake client: scripted scoring results; every call is counted."""

    def __init__(self, result=LOW):
        self.result, self.calls = result, 0

    def complete(self, *a, **k):  # the extract step must not call a model for these cards
        raise AssertionError("text path used")

    def complete_tool(self, system, user, tool, **kw):
        self.calls += 1
        return dict(self.result)


def _deps(client, fx, share, **kw):
    return Deps(llm_client=client, fx=fx, use_llm_extract=False, topic_gate_enforce=True,
                min_persist_score=25, topic_score_sample_share=share, **kw)


def _topic_item(conn, deps, mid="1", text=OFF_TOPIC, channel="@c"):
    iid = store.insert_item(conn, raw_text=text, source_channel=channel, source_message_id=mid)
    pipeline.advance_by_id(conn, iid, deps=deps)          # T1: topic gate -> heuristic extract
    it = store.get_item(conn, iid)
    assert it.state == EXTRACTED and it.extract_mode == "heuristic:topic", (it.state, it.extract_mode)
    return iid


def _transitions(conn, iid):
    return [(t["from_state"], t["to_state"], t["reason"]) for t in store.list_transitions(conn, iid)]


# --- the sample: pure, stable, close to the share ------------------------------------------------

def test_default_share_is_028_and_the_config_default_follows_it():
    assert scoring.TOPIC_SCORE_SAMPLE_SHARE == 0.28
    assert config.load_config({}).topic_score_sample_share == scoring.TOPIC_SCORE_SAMPLE_SHARE


def test_sample_share_is_close_to_the_requested_share_on_a_large_set():
    n = 50_000
    for share in (0.10, 0.28, 0.5):
        got = sum(scoring.topic_score_in_sample(i, share) for i in range(1, n + 1)) / n
        assert abs(got - share) < 0.01, (share, got)


def test_sample_decision_is_stable_for_one_id():
    first = [scoring.topic_score_in_sample(i, 0.28) for i in range(1, 400)]
    assert first == [scoring.topic_score_in_sample(i, 0.28) for i in range(1, 400)]


def test_sample_decision_is_stable_between_processes_not_random_not_hash_seeded():
    code = ("from job_hunter import scoring; "
            "print(''.join('1' if scoring.topic_score_in_sample(i, 0.28) else '0' for i in range(1, 300)))")
    outs = set()
    for seed in ("0", "1", "12345"):
        env = dict(os.environ, PYTHONHASHSEED=seed)
        r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env,
                           cwd=os.path.join(os.path.dirname(__file__), ".."))
        assert r.returncode == 0, r.stderr
        outs.add(r.stdout.strip())
    assert len(outs) == 1
    here = "".join("1" if scoring.topic_score_in_sample(i, 0.28) else "0" for i in range(1, 300))
    assert outs == {here}


def test_share_one_scores_everything_and_zero_nothing():
    assert all(scoring.topic_score_in_sample(i, 1.0) for i in range(1, 300))
    assert not any(scoring.topic_score_in_sample(i, 0.0) for i in range(1, 300))
    assert all(scoring.topic_score_in_sample(i, 5) for i in range(1, 50))      # out of range clamps up
    assert not any(scoring.topic_score_in_sample(i, -1) for i in range(1, 50))  # and down


def test_raising_the_share_only_adds_cards_to_the_sample():
    small = {i for i in range(1, 2000) if scoring.topic_score_in_sample(i, 0.10)}
    large = {i for i in range(1, 2000) if scoring.topic_score_in_sample(i, 0.28)}
    assert small < large


@pytest.mark.parametrize("raw,expected", [("", 0.28), ("1", 1.0), ("0", 0.0), ("0.5", 0.5), (" 0.1 ", 0.1),
                                          ("abc", 0.28), ("2", 0.28), ("-0.1", 0.28)])
def test_env_share_parsing(raw, expected):
    assert config.load_config({"TOPIC_SCORE_SAMPLE_SHARE": raw}).topic_score_sample_share == expected


# --- the pipeline ------------------------------------------------------------------------------

def test_outside_the_sample_no_model_call_no_score_and_a_journal_row(conn, fake_fx):
    client = ToolLLM()
    deps = _deps(client, fake_fx, 0.0)
    iid = _topic_item(conn, deps)
    res = pipeline.advance_by_id(conn, iid, deps=deps)
    it = store.get_item(conn, iid)
    assert client.calls == 0
    assert res.status == "moved" and res.transition == "T29" and res.extra == {"score_skipped": True}
    assert it.state == REJECTED and it.relevance_score is None and it.extract_mode == "heuristic:topic"
    last = _transitions(conn, iid)[-1]
    assert last == (EXTRACTED, REJECTED, SKIP_REASON_TOPIC)
    assert SKIP_REASON_TOPIC == "score skipped: topic gate, outside the sample"


def test_a_skipped_card_is_not_counted_as_scored_anywhere(conn, fake_fx):
    client = ToolLLM()
    deps = _deps(client, fake_fx, 0.0)
    iid = _topic_item(conn, deps)
    pipeline.advance_by_id(conn, iid, deps=deps)
    st = deps.score_stats
    assert (st.attempted, st.failed, st.deferred, st.heuristic_kept, st.insufficient) == (0, 0, 0, 0, 0)
    assert (st.topic_score_skipped, st.topic_score_sampled) == (1, 0)
    assert not [t for t in _transitions(conn, iid) if t[1] == "scored"]        # never 'scored'
    # the score-based queries (dashboard filters, analytics: relevance_score >= 25) do not see it
    assert iid not in [i.id for i in store.list_pipeline(conn, min_score=0)]
    assert iid not in [i.id for i in store.list_pipeline(conn, max_score=101)]
    assert conn.execute("SELECT count(*) AS n FROM work_items WHERE relevance_score >= 25").fetchone()["n"] == 0
    # ops text: its own line, the scoring counters stay at zero
    text = run.parked_info_text(st)
    assert "topic gate: score skipped 1, scored as sample 0" in text


def test_inside_the_sample_the_card_is_scored_as_before(conn, fake_fx):
    client = ToolLLM()
    deps = _deps(client, fake_fx, 1.0)
    iid = _topic_item(conn, deps)
    pipeline.advance_by_id(conn, iid, deps=deps)       # T2: scored by Haiku
    assert client.calls == 1
    assert store.get_item(conn, iid).relevance_score == 10
    assert deps.score_stats.attempted == 1
    assert (deps.score_stats.topic_score_skipped, deps.score_stats.topic_score_sampled) == (0, 1)
    assert _transitions(conn, iid)[-1][1] == "scored"


def test_share_one_is_exactly_the_old_behaviour_through_to_the_kept_rejected_row(conn, fake_fx):
    client = ToolLLM()
    deps = _deps(client, fake_fx, 1.0)
    iid = _topic_item(conn, deps)
    for _ in range(2):
        pipeline.advance_by_id(conn, iid, deps=deps)   # extracted -> scored -> rejected (kept, heuristic)
    it = store.get_item(conn, iid)
    assert it.state == REJECTED and it.relevance_score == 10
    reasons = [t[2] for t in _transitions(conn, iid)]
    assert any(r.startswith("score=10") for r in reasons)
    assert any("kept" in r and "heuristic:topic" in r for r in reasons)
    assert SKIP_REASON_TOPIC not in reasons


def test_the_decision_follows_the_hash_card_by_card(conn, fake_fx):
    client = ToolLLM()
    deps = _deps(client, fake_fx, 0.28)
    ids = [_topic_item(conn, deps, mid=str(i), text=OFF_TOPIC + f" #{i}") for i in range(1, 41)]
    for iid in ids:
        pipeline.advance_by_id(conn, iid, deps=deps)
    want_in = {i for i in ids if scoring.topic_score_in_sample(i, 0.28)}
    got_skipped = {i for i in ids if _transitions(conn, i)[-1][2] == SKIP_REASON_TOPIC}
    assert got_skipped == set(ids) - want_in
    assert client.calls == len(want_in) and 0 < len(want_in) < len(ids)
    assert deps.score_stats.topic_score_skipped == len(got_skipped)
    assert deps.score_stats.topic_score_sampled == len(want_in)
    # a second pass changes nothing: skipped cards are in 'rejected' (no auto step), sampled ones move on
    calls = client.calls
    for iid in got_skipped:
        assert pipeline.advance_by_id(conn, iid, deps=deps).status == "needs_human"
    assert client.calls == calls


def test_non_topic_cards_are_scored_as_before_even_at_share_zero(conn, fake_fx):
    client = ToolLLM({"relevance_score": 82, "insufficient_content": False, "reasoning": "fit"})
    deps = Deps(llm_client=client, fx=fake_fx, use_llm_extract=False, topic_gate_enforce=True,
                min_persist_score=25, topic_score_sample_share=0.0)
    iid = store.insert_item(conn, raw_text=AI_POST, source_channel="@c", source_message_id="9")
    pipeline.advance_by_id(conn, iid, deps=deps)
    assert store.get_item(conn, iid).extract_mode != "heuristic:topic"
    pipeline.advance_by_id(conn, iid, deps=deps)
    assert client.calls == 1 and store.get_item(conn, iid).relevance_score == 82
    assert deps.score_stats.topic_score_skipped == 0


def test_a_manual_add_by_url_card_is_never_skipped(conn, fake_fx):
    assert pipeline._MANUAL_SOURCE == add_by_url.MANUAL_SOURCE
    client = ToolLLM()
    deps = _deps(client, fake_fx, 0.0)
    iid = _topic_item(conn, deps, channel=add_by_url.MANUAL_SOURCE)
    pipeline.advance_by_id(conn, iid, deps=deps)
    assert client.calls == 1 and store.get_item(conn, iid).relevance_score == 10
    assert deps.score_stats.topic_score_skipped == 0


def test_without_a_model_client_the_old_manual_review_path_is_unchanged(conn, fake_fx):
    deps = _deps(None, fake_fx, 0.0)
    iid = _topic_item(conn, deps)
    pipeline.advance_by_id(conn, iid, deps=deps)
    it = store.get_item(conn, iid)
    assert it.state != REJECTED and deps.score_stats.topic_score_skipped == 0


def test_an_already_parked_card_is_left_alone(conn, fake_fx):
    client = ToolLLM()
    deps = _deps(client, fake_fx, 0.0)
    iid = _topic_item(conn, deps)
    conn.execute("UPDATE work_items SET defer_reason = 'insufficient', defer_input_hash = 'x' WHERE id = %s", (iid,))
    conn.commit()
    pipeline.advance_by_id(conn, iid, deps=deps)
    assert store.get_item(conn, iid).state != REJECTED
    assert deps.score_stats.topic_score_skipped == 0


def test_the_free_prefilter_drop_still_comes_first(conn, fake_fx):
    client = ToolLLM()
    deps = _deps(client, fake_fx, 0.0)
    iid = store.insert_item(conn, raw_text="ищу работу python разработчик, резюме в личке всем привет",
                            source_channel="@c", source_message_id="3")
    pipeline.advance_by_id(conn, iid, deps=deps)
    conn.execute("UPDATE work_items SET extract_mode = 'heuristic:topic' WHERE id = %s", (iid,))
    conn.commit()
    pipeline.advance_by_id(conn, iid, deps=deps)       # junk: prefilter-drop (score 0, no model), as before
    reasons = [t[2] for t in _transitions(conn, iid)]
    assert any("prefilter-drop" in r for r in reasons) and SKIP_REASON_TOPIC not in reasons
    assert client.calls == 0 and deps.score_stats.topic_score_skipped == 0


# --- what happens to the skipped card next -----------------------------------------------------

def test_a_skipped_card_is_kept_30_days_then_expired_like_a_scored_topic_card(conn, fake_fx):
    deps = _deps(ToolLLM(), fake_fx, 0.0)
    iid = _topic_item(conn, deps)
    pipeline.advance_by_id(conn, iid, deps=deps)
    assert store.purge_expired_heuristic(conn, 30) == 0                  # fresh: kept
    conn.execute("UPDATE work_items SET updated_at = '2026-01-01T00:00:00+00:00' WHERE id = %s", (iid,))
    conn.commit()
    assert store.purge_expired_heuristic(conn, 30) == 1                  # old: expired
    assert store.get_item(conn, iid) is None


def test_the_operator_can_still_approve_a_skipped_card(conn, fake_fx):
    deps = _deps(ToolLLM(), fake_fx, 0.0)
    iid = _topic_item(conn, deps)
    pipeline.advance_by_id(conn, iid, deps=deps)
    res = pipeline.advance_by_id(conn, iid, decision=states.DECISION_APPROVE, deps=deps)
    assert res.status == "moved" and store.get_item(conn, iid).state == states.APPROVED


def test_t29_is_in_the_transition_table():
    t29 = [t for t in states.allowed_transitions(EXTRACTED) if t.name == "T29"]
    assert len(t29) == 1 and t29[0].to_state == REJECTED and t29[0].kind == states.KIND_DETERMINISTIC


# --- the golden-set frame must not treat a skipped card as scored --------------------------------

def test_golden_frame_excludes_skipped_cards_but_keeps_scored_rejects():
    from evals import golden_eval

    def row(i, score, state="rejected"):
        return {"id": i, "state": state, "source_channel": "@c", "source_link": f"l{i}", "raw_text": "Some long vacancy text " * 5,
                "fetched_text": None, "primary_url_key": f"k{i}", "created_at": "2026-11-10", "relevance_score": score}

    sel = golden_eval.select_frame([row(1, None), row(2, 12.0), row(3, 70.0, "surfaced")], set(), set())
    assert [f["item_id"] for f in sel["frame"]] == [2, 3]
    assert sel["excluded"] == {"score skipped (topic gate, outside the sample)": 1}
    # rows that carry no score column behave exactly as before
    legacy = {k: v for k, v in row(4, None).items() if k != "relevance_score"}
    assert [f["item_id"] for f in golden_eval.select_frame([legacy], set(), set())["frame"]] == [4]
