"""v2 schema + data-access helpers, on SQLite and (optionally) Postgres."""

from datetime import datetime, timedelta, timezone

import pytest
from conftest import make_sub

from jobhunt import db
from jobhunt.classify import Classification
from jobhunt.models import Job

NOW = datetime(2026, 11, 1, 12, 0, tzinfo=timezone.utc)


def _job(i, **kw):
    return Job(source="gh", company="Acme", external_id=str(i), title=f"SWE Intern {i}",
               url=f"https://x/{i}", location="Toronto, ON", **kw)


def _count(conn, table):
    return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


def test_version_and_idempotent_init(conn):
    assert db.schema_version(conn) == 6
    db.init_schema(conn)
    assert _count(conn, "schema_version") == 1
    assert _count(conn, "rate_limits") == 0


def test_sqlite_pragmas(conn):
    if conn.is_postgres:
        pytest.skip("sqlite only")
    assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 30000


def test_old_tables_gone(conn):
    names = {"users", "destinations", "prefs"}
    if conn.is_postgres:
        rows = conn.execute("SELECT table_name FROM information_schema.tables "
                            "WHERE table_schema = current_schema()").fetchall()
    else:
        rows = conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    assert not names & {r[0] for r in rows}


def test_connect_picks_backend_from_database_url(monkeypatch, tmp_path):
    assert db.is_postgres_url("postgresql://h/d") and not db.is_postgres_url("x.db")
    monkeypatch.chdir(tmp_path)
    c = db.connect()
    assert c.backend == "sqlite" and (tmp_path / "jobhunt_v2.db").exists()
    c.close()


def test_default_path_is_v2():
    assert db.DEFAULT_DB_PATH.name == "jobhunt_v2.db"


def test_insert_new_postings_returns_only_new(conn):
    a, b = _job(1), _job(2)
    assert [j.uid for j in db.insert_new_postings(conn, [a])] == [a.uid]
    assert [j.uid for j in db.insert_new_postings(conn, [a, b])] == [b.uid]
    assert db.insert_new_postings(conn, [a, b]) == []


def test_upsert_tags_roundtrip_and_update(conn):
    j = _job(1)
    db.insert_new_postings(conn, [j])
    db.upsert_tags(conn, j.uid, Classification(eligible=False, reject_reason="x"))
    db.upsert_tags(conn, j.uid, Classification(
        eligible=True, categories=["swe"], level="coop", countries=["CA"], cities=["toronto"],
        remote=True))
    rows = conn.execute("SELECT * FROM posting_tags").fetchall()
    assert len(rows) == 1
    t = db.tags_from_row(rows[0])
    assert t.eligible and t.level == "coop" and t.countries == ["CA"] and t.remote


def test_level_check_constraint(conn):
    j = _job(1)
    db.insert_new_postings(conn, [j])
    with pytest.raises(Exception) as e:
        db.upsert_tags(conn, j.uid, Classification(level="fulltime"))
    assert "IntegrityError" in type(e.value).__name__ or "Check" in type(e.value).__name__
    conn.rollback()


def test_cascade_delete(conn):
    j = _job(1)
    db.insert_new_postings(conn, [j])
    db.upsert_tags(conn, j.uid, Classification(eligible=True))
    sid = make_sub(conn)
    db.reserve_delivery(conn, sid, j.uid)
    conn.execute("DELETE FROM postings WHERE uid=?", (j.uid,))
    assert _count(conn, "posting_tags") == 0 and _count(conn, "deliveries") == 0
    j2 = _job(2)
    db.insert_new_postings(conn, [j2])
    db.reserve_delivery(conn, sid, j2.uid)
    assert db.remove_subscriber(conn, sid)
    assert _count(conn, "deliveries") == 0 and _count(conn, "postings") == 1


def test_subscribers_crud(conn):
    s1 = make_sub(conn, 1, countries=("US",), levels=("coop",))
    s2 = make_sub(conn, 2)
    s3 = make_sub(conn, 3, status="pending")
    assert db.add_subscriber(conn, "h", "e", ["CA"], ["coop"]) is not None
    # duplicate webhook hash -> None, no error
    from jobhunt import crypto, webhooks
    dup = crypto.webhook_hash(webhooks.normalize(__import__("conftest").hook_url(1)))
    assert db.add_subscriber(conn, dup, "e2", ["CA"], ["coop"]) is None
    db.disable_subscriber(conn, s2, "gone")
    assert [s.id for s in db.list_active_subscribers(conn)] == [s1]
    got = db.get_subscriber(conn, s1)
    assert got.countries == ["US"] and got.levels == ["coop"] and got.activated_at
    assert db.get_subscriber(conn, s2).disabled_reason == "gone"
    assert db.get_subscriber(conn, s3).activated_at is None
    assert db.activate_subscriber(conn, s3) and not db.activate_subscriber(conn, s3)
    assert db.get_subscriber(conn, s3).status == "active"
    assert not db.activate_subscriber(conn, s2)  # disabled stays disabled


def test_fail_count_rules(conn):
    sid = make_sub(conn)
    for _ in range(4):
        assert db.subscriber_failed(conn, sid) is False
    assert db.get_subscriber(conn, sid).fail_count == 4
    db.subscriber_ok(conn, sid)
    s = db.get_subscriber(conn, sid)
    assert s.fail_count == 0 and s.last_ok_at
    for _ in range(4):
        db.subscriber_failed(conn, sid)
    assert db.subscriber_failed(conn, sid) is True
    assert db.get_subscriber(conn, sid).status == "disabled"


def test_reserve_delivery_semantics(conn):
    j = _job(1)
    db.insert_new_postings(conn, [j])
    sid = make_sub(conn)
    assert db.reserve_delivery(conn, sid, j.uid) is True
    assert db.reserve_delivery(conn, sid, j.uid) is False  # fresh pending
    assert db.blocked_uids(conn, sid) == {j.uid}
    db.mark_failed(conn, sid, [j.uid])
    assert db.blocked_uids(conn, sid) == set()
    assert db.reserve_delivery(conn, sid, j.uid) is True  # failed -> retry
    db.mark_sent(conn, sid, [j.uid])
    assert db.reserve_delivery(conn, sid, j.uid) is False
    assert db.delivery_status(conn, sid, j.uid) == "sent"
    row = conn.execute("SELECT sent_at, attempts FROM deliveries").fetchone()
    assert row["sent_at"] is not None and row["attempts"] == 2


def test_skip_company_deliveries(conn):
    jobs = [_job(i) for i in (1, 2, 3)]
    other = Job(source="gh", company="Other", external_id="9", title="SWE Intern 9",
                url="https://x/9", location="Toronto, ON")
    db.insert_new_postings(conn, jobs + [other])
    only, a, b, c = (make_sub(conn, n) for n in (1, 2, 3, 4))
    paused = make_sub(conn, 5, status="paused")
    uids = [j.uid for j in jobs]
    db.reserve_delivery(conn, only, uids[0])  # only's row: must stay pending
    db.reserve_delivery(conn, a, uids[0])  # pending -> sent
    db.reserve_delivery(conn, b, uids[1])
    db.mark_failed(conn, b, [uids[1]])  # failed -> sent
    db.reserve_delivery(conn, c, uids[2])
    db.mark_sent(conn, c, [uids[2]])  # already sent: keeps sent_at
    sent_at = conn.execute("SELECT sent_at FROM deliveries WHERE subscriber_id=?", (c,)).fetchone()[0]

    dry = db.skip_company_deliveries(conn, "Acme", only)
    assert dry == {"postings": 3, "eligible": 0, "subscribers": 3, "inserts": 6, "upgrades": 2}
    assert _count(conn, "deliveries") == 4
    assert db.skip_company_deliveries(conn, "Acme", only, apply=True) == dry

    rows = conn.execute("SELECT subscriber_id, uid, status, sent_at FROM deliveries").fetchall()
    assert len(rows) == 3 * 3 + 1
    for r in rows:
        if r["subscriber_id"] == only:
            assert r["status"] == "pending"
        else:
            assert r["status"] == "sent" and r["uid"] in uids
            assert (r["sent_at"] == sent_at) if (r["subscriber_id"], r["uid"]) == (c, uids[2]) \
                else r["sent_at"] is None
    assert not [r for r in rows if r["subscriber_id"] == paused]
    again = db.skip_company_deliveries(conn, "Acme", only, apply=True)
    assert again["inserts"] == 0 and again["upgrades"] == 0
    assert db.blocked_uids(conn, a) == set(uids)


def test_stale_pending_becomes_retryable(conn):
    j = _job(1)
    db.insert_new_postings(conn, [j])
    sid = make_sub(conn)
    assert db.reserve_delivery(conn, sid, j.uid, now=NOW)
    # 59 min later: still in flight
    later = NOW + timedelta(minutes=59)
    assert db.blocked_uids(conn, sid, now=later) == {j.uid}
    assert not db.reserve_delivery(conn, sid, j.uid, now=later)
    # 61 min later: crashed run, claimable again
    later = NOW + timedelta(minutes=61)
    assert db.blocked_uids(conn, sid, now=later) == set()
    assert db.reserve_delivery(conn, sid, j.uid, now=later)
    assert conn.execute("SELECT attempts FROM deliveries").fetchone()[0] == 2


def test_prune_postings_cascades(conn):
    old, new = _job(1), _job(2)
    db.insert_new_postings(conn, [old], seen_at=db.to_iso(NOW - timedelta(days=91)))
    db.insert_new_postings(conn, [new], seen_at=db.to_iso(NOW - timedelta(days=89)))
    for j in (old, new):
        db.upsert_tags(conn, j.uid, Classification(eligible=True))
    sid = make_sub(conn)
    db.reserve_delivery(conn, sid, old.uid)
    db.reserve_delivery(conn, sid, new.uid)
    assert db.prune_postings(conn, now=NOW) == 1
    assert [r[0] for r in conn.execute("SELECT uid FROM postings").fetchall()] == [new.uid]
    assert _count(conn, "posting_tags") == 1 and _count(conn, "deliveries") == 1


def test_stats_24h(conn):
    j1, j2 = _job(1), _job(2)
    db.insert_new_postings(conn, [j1, j2])
    db.insert_new_postings(conn, [_job(3)], seen_at=db.to_iso(datetime.now(timezone.utc) - timedelta(days=3)))
    sid = make_sub(conn)
    make_sub(conn, 2, status="pending")
    db.reserve_delivery(conn, sid, j1.uid)
    db.mark_sent(conn, sid, [j1.uid])
    db.reserve_delivery(conn, sid, j2.uid)
    db.mark_failed(conn, sid, [j2.uid])
    assert db.stats_24h(conn) == {
        "active_subscribers": 1, "pending_subscribers": 1, "disabled_subscribers": 0,
        "signups_24h": 2, "activations_24h": 1,
        "postings_24h": 2, "sent_24h": 1, "failed_24h": 1,
    }


def test_prune_keeps_postings_still_on_board(conn):
    """Open (re-seen) postings survive the prune, so they are never re-alerted."""
    j = _job(1)
    db.insert_new_postings(conn, [j], seen_at=db.to_iso(NOW - timedelta(days=100)))
    db.touch_postings(conn, [j.uid], now=NOW - timedelta(days=2))
    assert db.prune_postings(conn, now=NOW) == 0
    assert db.insert_new_postings(conn, [j], seen_at=db.to_iso(NOW)) == []
    # gone from the board for 90+ days -> pruned
    assert db.prune_postings(conn, now=NOW + timedelta(days=95)) == 1


def test_init_schema_skip_path_keeps_data(conn):
    sid = make_sub(conn)
    db.init_schema(conn)
    db.init_schema(conn)
    assert db.get_subscriber(conn, sid) is not None
    assert _count(conn, "schema_version") == 1


def test_prune_pending_subscribers(conn):
    old_p, new_p, old_a = make_sub(conn, 1, status="pending"), make_sub(conn, 2, status="pending"), make_sub(conn, 3)
    for sid, days in ((old_p, 8), (new_p, 6), (old_a, 30)):
        conn.execute("UPDATE subscribers SET created_at=? WHERE id=?",
                     (db.to_iso(NOW - timedelta(days=days)), sid))
    conn.commit()
    assert db.prune_pending_subscribers(conn, now=NOW) == 1
    assert sorted(r[0] for r in conn.execute("SELECT id FROM subscribers").fetchall()) == [new_p, old_a]


def test_insert_new_postings_bulk_order_dupes_and_chunks(conn):
    jobs = [_job(i) for i in range(1100)]
    db.insert_new_postings(conn, jobs[::3])
    new = db.insert_new_postings(conn, jobs + [jobs[1]])  # in-batch duplicate too
    assert [j.uid for j in new] == [j.uid for j in jobs if j not in jobs[::3]]
    assert conn.execute("SELECT COUNT(*) FROM postings").fetchone()[0] == 1100


def test_upsert_tags_many_one_commit_and_updates(conn):
    js = [_job(i) for i in range(3)]
    db.insert_new_postings(conn, js)
    db.upsert_tags_many(conn, [(j.uid, Classification(eligible=False, reject_reason="x")) for j in js])
    db.upsert_tags_many(conn, [(js[0].uid, Classification(eligible=True, level="coop"))])
    db.upsert_tags_many(conn, [])
    rows = {r["uid"]: r for r in conn.execute("SELECT * FROM posting_tags")}
    assert len(rows) == 3
    assert rows[js[0].uid]["eligible"] == 1 and rows[js[0].uid]["level"] == "coop"
    assert rows[js[1].uid]["reject_reason"] == "x"


def test_terms_round_trip(conn):
    j = _job(1)
    db.insert_new_postings(conn, [j], seen_at=db.to_iso(NOW))
    db.upsert_tags(conn, j.uid, Classification(eligible=True, level="internship",
                                               terms=["Summer 2027", "Fall 2027"]))
    row = conn.execute("SELECT * FROM posting_tags WHERE uid = ?", (j.uid,)).fetchone()
    assert db.tags_from_row(row).terms == ["Summer 2027", "Fall 2027"]
    (cand,) = db.candidate_rows(conn, db.to_iso(NOW - timedelta(days=1)))
    assert db.tags_from_row(cand).terms == ["Summer 2027", "Fall 2027"]


def test_migrates_v2_database(tmp_path):
    import sqlite3

    path = tmp_path / "old.db"
    raw = sqlite3.connect(path)
    raw.executescript(
        "CREATE TABLE schema_version (version INTEGER NOT NULL); INSERT INTO schema_version VALUES (2);"
        "CREATE TABLE postings (uid TEXT PRIMARY KEY, source TEXT NOT NULL, company TEXT NOT NULL,"
        " title TEXT NOT NULL, url TEXT NOT NULL, location_raw TEXT, posted_at TEXT, posted_note TEXT,"
        " first_seen_at TEXT NOT NULL, last_seen_at TEXT);"
        "CREATE TABLE posting_tags (uid TEXT PRIMARY KEY REFERENCES postings(uid) ON DELETE CASCADE,"
        " eligible INTEGER NOT NULL, reject_reason TEXT, categories TEXT NOT NULL DEFAULT '[]',"
        " level TEXT, countries TEXT NOT NULL DEFAULT '[]', cities TEXT NOT NULL DEFAULT '[]',"
        " remote INTEGER NOT NULL DEFAULT 0, location_opaque INTEGER NOT NULL DEFAULT 0,"
        " classified_at TEXT NOT NULL, rules_version INTEGER NOT NULL);"
        "INSERT INTO postings VALUES ('u','s','c','t','url',NULL,NULL,NULL,'2026-01-01',NULL);"
        "INSERT INTO posting_tags VALUES ('u',1,NULL,'[]',NULL,'[]','[]',0,0,'2026-01-01',2);"
    )
    raw.commit()
    raw.close()
    c = db.connect(path)
    assert db.schema_version(c) == 6
    assert db.tags_from_row(c.execute("SELECT * FROM posting_tags").fetchone()).terms == []
    db.init_schema(c)  # idempotent
    assert db.schema_version(c) == 6
    c.close()


def test_migrates_v3_database_adds_grad_date(tmp_path):
    import sqlite3

    path = tmp_path / "v3.db"
    raw = sqlite3.connect(path)
    raw.executescript(
        "CREATE TABLE schema_version (version INTEGER NOT NULL); INSERT INTO schema_version VALUES (3);"
        "CREATE TABLE subscribers (id INTEGER PRIMARY KEY AUTOINCREMENT, webhook_hash TEXT NOT NULL UNIQUE,"
        " webhook_enc TEXT NOT NULL, manage_token_hash TEXT UNIQUE, status TEXT NOT NULL DEFAULT 'pending',"
        " disabled_reason TEXT, countries TEXT NOT NULL DEFAULT '[\"CA\",\"US\"]',"
        " levels TEXT NOT NULL DEFAULT '[\"internship\",\"coop\"]', created_at TEXT NOT NULL,"
        " activated_at TEXT, last_ok_at TEXT, fail_count INTEGER NOT NULL DEFAULT 0,"
        " verify_count INTEGER NOT NULL DEFAULT 0, verify_window_start TEXT);"
        "INSERT INTO subscribers (webhook_hash, webhook_enc, created_at) VALUES ('h','e','2026-01-01');"
    )
    raw.commit()
    raw.close()
    c = db.connect(path)
    assert db.schema_version(c) == 6
    (s,) = db.list_subscribers(c)
    assert s.grad_date is None
    db.set_grad_date(c, s.id, "2028-04")
    assert db.get_subscriber(c, s.id).grad_date == "2028-04"
    db.set_grad_date(c, s.id, None)
    assert db.get_subscriber(c, s.id).grad_date is None
    assert db.list_feedback(c) == []  # v5 table created on upgrade
    assert s.updates_opt_out is False  # v6 column added on upgrade
    db.set_updates_opt_out(c, s.id, True)
    assert db.get_subscriber(c, s.id).updates_opt_out is True
    db.init_schema(c)  # idempotent
    assert db.schema_version(c) == 6
    c.close()


def test_add_subscriber_grad_date(conn):
    sid = db.add_subscriber(conn, "h1", "e", ["CA"], ["coop"], grad_date="2027-12")
    assert db.get_subscriber(conn, sid).grad_date == "2027-12"


def test_meta_set_get_overwrites(conn):
    assert db.get_meta(conn, "last_scan_at") is None
    db.set_meta(conn, "last_scan_at", "a")
    db.set_meta(conn, "last_scan_at", "b")
    assert db.get_meta(conn, "last_scan_at") == "b"
