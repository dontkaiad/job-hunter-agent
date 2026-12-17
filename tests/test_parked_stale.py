"""Cards parked by age (``work_items.parked_stale``) never reach the model through the harvest backlog.

A long outage (an empty credit balance) leaves a queue the pipeline would clear in one go and pay for. Parking
keeps the state, ``updated_at`` and the journal untouched and is undone by clearing the tag.
"""
import pytest

from job_hunter import run, store

CUTOFF = "2026-12-13T21:00:00+00:00"          # 14 Dec 00:00 Moscow
OLD, NEW = "2026-12-10T08:00:00+00:00", "2026-12-14T08:00:00+00:00"
TAG = "2026-12-17-pre-14dec"


def _card(conn, mid, *, state="discovered", created=OLD, defer=None, extract_failed=False, score_failed=False,
          parked=None):
    item_id = store.insert_item(conn, raw_text=f"Python LLM engineer {mid}", source_channel="@c",
                                source_message_id=mid, state=state)
    conn.execute(
        "UPDATE work_items SET created_at = %s, defer_reason = %s, extract_failed = %s, score_failed = %s, "
        "parked_stale = %s WHERE id = %s",
        (created, defer, extract_failed, score_failed, parked, item_id),
    )
    conn.commit()
    return item_id


def test_a_parked_card_is_not_in_the_harvest_backlog(conn):
    parked_d = _card(conn, "1", parked=TAG)
    parked_e = _card(conn, "2", state="extracted", parked=TAG)
    live_d = _card(conn, "3", created=NEW)
    live_e = _card(conn, "4", state="extracted", created=NEW)
    got = lambda st, **kw: {i.id for i in store.list_by_state(conn, st, **kw)}  # noqa: E731
    assert got("discovered", include_score_failed=False) == {live_d}
    assert got("extracted", include_score_failed=False) == {live_e}
    assert run.items_to_process(conn, []) == {live_d, live_e}
    # The default view (dashboard, tests) still lists everything: parking hides nothing from a person.
    assert got("discovered") == {parked_d, live_d} and got("extracted") == {parked_e, live_e}


def test_new_ids_of_this_run_are_still_processed(conn):
    fresh = _card(conn, "9", created=NEW)
    assert fresh in run.items_to_process(conn, [fresh])


def test_the_rule_parks_exactly_the_old_discovered_and_unparked_extracted(conn):
    parks = [
        _card(conn, "a"),                                            # old discovered
        _card(conn, "b", state="extracted"),                         # old topic/ordinary extracted
        _card(conn, "c", state="extracted", defer="link_only"),      # old link_only
    ]
    leaves = [
        _card(conn, "d", created=NEW),                               # accepted from 14 Dec
        _card(conn, "e", state="extracted", created=NEW),
        _card(conn, "f", state="extracted", defer="insufficient"),   # hash-guarded, not re-scored on its own
        _card(conn, "g", extract_failed=True),                       # already skipped by the harvest
        _card(conn, "h", state="extracted", score_failed=True),
        _card(conn, "i", state="surfaced"),                          # a person's queue, not the harvest's
        _card(conn, "j", state="rejected"),
        _card(conn, "k", parked="auto-age"),                         # keeps its own tag
    ]
    before = {r["id"]: (r["state"], r["updated_at"]) for r in conn.execute(
        "SELECT id, state, updated_at FROM work_items").fetchall()}
    n_journal = conn.execute("SELECT count(*) AS n FROM state_transitions").fetchone()["n"]

    assert store.park_stale_before(conn, CUTOFF, TAG, expect=len(parks)) == sorted(parks)

    tagged = {r["id"] for r in conn.execute("SELECT id FROM work_items WHERE parked_stale = %s", (TAG,)).fetchall()}
    assert tagged == set(parks)
    assert conn.execute("SELECT parked_stale AS p FROM work_items WHERE id = %s", (leaves[-1],)).fetchone()["p"] == "auto-age"
    # Not a state move: state and updated_at are as they were and the journal did not grow.
    after = {r["id"]: (r["state"], r["updated_at"]) for r in conn.execute(
        "SELECT id, state, updated_at FROM work_items").fetchall()}
    assert after == before
    assert conn.execute("SELECT count(*) AS n FROM state_transitions").fetchone()["n"] == n_journal
    # Idempotent: a second run finds nothing.
    assert store.park_stale_before(conn, CUTOFF, TAG, expect=0) == []


def test_a_wrong_count_writes_nothing(conn):
    _card(conn, "a")
    _card(conn, "b")
    with pytest.raises(ValueError, match="expected 3"):
        store.park_stale_before(conn, CUTOFF, TAG, expect=3)
    assert conn.execute("SELECT count(*) AS n FROM work_items WHERE parked_stale IS NOT NULL").fetchone()["n"] == 0


def test_clearing_the_tag_puts_the_batch_back(conn):
    ids = [_card(conn, "a"), _card(conn, "b", state="extracted")]
    store.park_stale_before(conn, CUTOFF, TAG)
    assert run.items_to_process(conn, []) == set()
    conn.execute("UPDATE work_items SET parked_stale = NULL WHERE parked_stale = %s", (TAG,))
    conn.commit()
    assert run.items_to_process(conn, []) == set(ids)


def test_init_db_adds_the_column_to_an_existing_table(conn):
    conn.execute("ALTER TABLE work_items DROP COLUMN parked_stale")
    conn.commit()
    store.init_db(conn)
    cols = {r["column_name"] for r in conn.execute(
        "SELECT column_name FROM information_schema.columns WHERE table_name = 'work_items'").fetchall()}
    assert "parked_stale" in cols
