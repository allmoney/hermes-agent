"""Regression tests for issue #47237.

When the gateway persists a user message after a transient provider
failure (429/timeout/auth error), subsequent retries of the same
Telegram message must not stack duplicate user turns in the transcript.
The dedupe guard checks has_platform_message_id before persisting.
"""

from gateway.session import SessionStore
from hermes_state import SessionDB


class TestHasPlatformMessageId:
    """SessionDB.has_platform_message_id and SessionStore wrapper."""

    def _make_db(self, tmp_path):
        db = SessionDB(tmp_path / "state.db")
        db.create_session("s1", "cli")
        return db


    def test_returns_false_for_different_session(self, tmp_path):
        db = self._make_db(tmp_path)
        db.create_session("s2", "cli")
        db.append_message(
            session_id="s1",
            role="user",
            content="hello",
            platform_message_id="msg-123",
        )
        assert not db.has_platform_message_id("s2", "msg-123")


    def test_session_store_wrapper_proxies_to_db(self, tmp_path):
        db = self._make_db(tmp_path)
        db.append_message(
            session_id="s1",
            role="user",
            content="hello",
            platform_message_id="msg-456",
        )
        store = SessionStore.__new__(SessionStore)
        store._db = db
        assert store.has_platform_message_id("s1", "msg-456")
        assert not store.has_platform_message_id("s1", "msg-000")


class TestDedupeOnTransientFailure:
    """The gateway's transient-failure path must not persist duplicates."""

    @staticmethod
    def _make_db(tmp_path):
        db = SessionDB(tmp_path / "state.db")
        db.create_session("s1", "cli")
        return db

    def test_duplicate_message_id_skipped(self, tmp_path):
        """When has_platform_message_id returns True, the append is skipped."""
        db = self._make_db(tmp_path)
        db.append_message(
            session_id="s1",
            role="user",
            content="hello",
            platform_message_id="msg-789",
        )
        store = SessionStore.__new__(SessionStore)
        store._db = db

        # Simulate a second attempt to persist the same message
        assert store.has_platform_message_id("s1", "msg-789")
        # The gateway code checks this before calling append_to_transcript,
        # so the second append should never fire.


class TestStampPlatformMessageId:
    """OCT15_PMID_STAMP: when the agent persists the turn itself the gateway's
    own stamping path is skipped, so platform_message_id stayed NULL and the
    dedupe guard never matched — a re-delivered message became a brand-new task
    ("#third lap"). The stamp closes that hole with an UPDATE, never an INSERT.
    """

    @staticmethod
    def _make_db(tmp_path):
        db = SessionDB(tmp_path / "state.db")
        db.create_session("s1", "cli")
        return db

    @staticmethod
    def _store(db):
        store = SessionStore.__new__(SessionStore)
        store._db = db
        return store

    def _user_row_without_pmid(self, db):
        """Mimic the agent flush: a user row written with no platform_message_id."""
        db.append_message(session_id="s1", role="user", content="почини тройной круг")
        rows = db._conn.execute(
            "SELECT id, platform_message_id FROM messages "
            "WHERE session_id='s1' AND role='user' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        assert rows[1] is None
        return rows[0]

    def test_stamp_fills_null_and_enables_dedupe(self, tmp_path):
        db = self._make_db(tmp_path)
        self._user_row_without_pmid(db)
        assert self._store(db).stamp_platform_message_id(
            "s1", "128999", "почини тройной круг"
        )
        # the dedupe guard now matches -> a re-delivery is skipped
        assert db.has_platform_message_id("s1", "128999")

    def test_stamp_is_idempotent_and_never_inserts(self, tmp_path):
        db = self._make_db(tmp_path)
        self._user_row_without_pmid(db)
        before = db._conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]

        store = self._store(db)
        assert store.stamp_platform_message_id("s1", "128999", "почини тройной круг")
        # second delivery of the same message: no-op, and crucially no new row
        assert not store.stamp_platform_message_id("s1", "128999", "почини тройной круг")

        assert db._conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == before
        assert (
            db._conn.execute(
                "SELECT COUNT(*) FROM messages WHERE platform_message_id='128999'"
            ).fetchone()[0]
            == 1
        )

    def test_stamp_refuses_unrelated_row_on_content_mismatch(self, tmp_path):
        db = self._make_db(tmp_path)
        self._user_row_without_pmid(db)
        assert not self._store(db).stamp_platform_message_id(
            "s1", "777777", "СОВСЕМ ДРУГОЙ ТЕКСТ"
        )
        assert not db.has_platform_message_id("s1", "777777")

    def test_stamp_noop_without_db(self):
        store = SessionStore.__new__(SessionStore)
        store._db = None
        assert not store.stamp_platform_message_id("s1", "128999", "x")

