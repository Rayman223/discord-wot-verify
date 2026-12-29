import sqlite3
from unittest.mock import patch

import pytest

from wot_verify.security import States
from wot_verify.store import Store


@pytest.fixture
def store(tmp_path):
    db = Store(str(tmp_path / "test.sqlite3"))
    yield db
    db.close()


def test_one_use_and_tampering(store):
    states = States("x" * 32, 123, store)
    token = states.issue(456)
    with pytest.raises(ValueError):
        states.consume(token.replace("456", "789"))
    assert states.consume(token) == 456
    with pytest.raises(ValueError):
        states.consume(token)


def test_expiry_new_link_and_server_binding(store):
    states = States("x" * 32, 123, store)
    token = states.issue(456)
    with pytest.raises(ValueError):
        States("x" * 32, 999, store).consume(token)
    with patch("wot_verify.security.time.time", return_value=2**40), pytest.raises(ValueError):
        states.consume(token)
    new = states.issue(456)
    with pytest.raises(ValueError):
        states.consume(token)
    assert states.consume(new) == 456


def test_unique_both_sides_unlink_invalidates_challenges(store):
    store.link(1, "eu", 10, "Player")
    store.link(1, "eu", 10, "Player")  # Safe retry of the same identity.
    for args in [(2, "eu", 10, "Player"), (1, "eu", 20, "Other")]:
        with pytest.raises(ValueError, match="already_linked"):
            store.link(*args)
    states = States("x" * 32, 123, store)
    token = states.issue(1)
    store.unlink(1)
    with pytest.raises(ValueError):
        states.consume(token)
    store.link(2, "eu", 10, "Player")
    assert store.by_account("eu", 10)["discord_id"] == 2


def test_migrations_restart_and_monthly_due(tmp_path):
    path = str(tmp_path / "test.sqlite3")
    db = Store(path)
    db.link(1, "eu", 10, "Player")
    assert len(db.sync_batches("eu")[0]) == 1
    db.mark_synced(1, "NewName")
    assert not db.sync_batches("eu")[0]
    db.close()
    db = Store(path)
    assert db.get(1)["nickname"] == "NewName"
    assert db.db.execute("SELECT count(*) FROM migrations").fetchone()[0] == 15
    with pytest.raises(sqlite3.IntegrityError):
        db.db.execute("INSERT INTO links VALUES (2, 'eu', 10, 'Duplicate', 0)")
    db.close()


def test_signed_channel_and_legacy_links(store):
    states = States("x" * 32, 123, store)
    token = states.issue(456, 789)
    assert states.consume_details(token) == (456, 789)
    token = states.issue(456)
    payload = token.rsplit(".", 2)[0]  # Simulate a link issued before channel context existed.
    legacy = f"{payload}.{states.signature(payload)}"
    assert states.consume_details(legacy) == (456, 0)


@pytest.mark.parametrize("version", [4, 11, 12, 13, 14])
def test_upgrade_existing_database_preserves_links_and_is_idempotent(tmp_path, version):
    from pathlib import Path

    import wot_verify

    path = str(tmp_path / "upgrade.sqlite3")
    connection = sqlite3.connect(path)
    root = Path(wot_verify.__file__).parent / "migrations"
    connection.execute("CREATE TABLE migrations (name TEXT PRIMARY KEY)")
    for migration in sorted(root.glob("*.sql"))[:version]:
        connection.executescript(migration.read_text())
        connection.execute("INSERT INTO migrations VALUES (?)", (migration.name,))
    connection.execute("INSERT INTO links VALUES (7, 'eu', 100, 'Player', 123)")
    if version == 11:
        connection.execute("INSERT INTO audit_failures VALUES (7, 86, 456)")
    if version == 12:
        connection.execute("INSERT INTO sync_issues VALUES (7, 'clan', 'rank_lost', 0)")
    if version == 13:
        connection.execute("INSERT INTO sync_issues VALUES (7, 'discord', 'hierarchy', 4000000000)")
        connection.execute("INSERT INTO links VALUES (8, 'eu', 101, 'Other', 123)")
        connection.execute("INSERT INTO sync_issues VALUES (8, 'technical', 'wg_clan', 4000000000)")
        connection.execute("INSERT INTO clan_sync_reviews VALUES (8, 'rank_lost')")
        connection.execute("INSERT INTO audit_failures VALUES (8, 2, 456)")
    connection.commit()
    connection.close()
    for _ in range(2):
        db = Store(path)
        assert db.get(7)["synced_at"] == 123
        assert db.db.execute("SELECT count(*) FROM migrations").fetchone()[0] == 15
        assert not db.skipped_contact_tags()
        if version == 13:
            assert {row["discord_id"] for row in db.sync_batches("eu")[0]} == {7, 8}
            assert [tuple(r) for r in db.db.execute("SELECT * FROM sync_issues")] == [
                (8, "technical", "wg_clan", 0)
            ]
            assert tuple(db.db.execute("SELECT * FROM audit_failures").fetchone()) == (8, 2, 456)
            assert (
                db.db.execute(
                    "SELECT clan_reason FROM clan_sync_reviews WHERE discord_id=8"
                ).fetchone()[0]
                == "rank_lost"
            )
        if version == 12:
            assert not db.record_clan_review(7, "rank_lost")
            assert not db.db.execute("SELECT * FROM sync_issues").fetchall()
        if version == 11:
            assert tuple(db.db.execute("SELECT * FROM audit_failures").fetchone()) == (7, 86, 456)
            assert not db.db.execute("SELECT * FROM sync_issues").fetchall()
        db.close()


def test_clan_review_clears_technical_issue_without_deferring_retry(store):
    store.link(7, "eu", 100, "Player")
    store.reserve_contact(7, "eu", 42)
    store.sync_failure_notice(7, 4_000_100, "wg_clan")
    assert store.record_clan_review(7, "rank_lost")
    assert store.sync_batches("eu")[0][0]["discord_id"] == 7
    assert not store.record_clan_review(7, "rank_lost")
    assert not store.db.execute("SELECT * FROM sync_issues").fetchall()


def test_retry_hashes_and_bindings_survive_restart(tmp_path):
    path = str(tmp_path / "retry.sqlite3")
    db = Store(path)
    db.link(7, "eu", 100, "Player")
    cookie, csrf, lifetime = db.issue_retry(7, "eu", 100, 42)
    assert 0 < lifetime <= 600
    saved = dict(db.db.execute("SELECT * FROM retry_sessions").fetchone())
    assert cookie not in str(saved)
    assert csrf not in str(saved)
    db.close()
    db = Store(path)
    row = db.consume_retry(cookie, csrf)
    assert (row["discord_id"], row["account_id"], row["channel_id"]) == (7, 100, 42)
    with pytest.raises(ValueError, match="invalid_state"):
        db.consume_retry(cookie, csrf)
    db.close()
