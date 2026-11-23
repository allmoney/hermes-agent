"""Trigram fallback: short tokens must not cancel the whole path (nov23).

Bug this pins down: ``_trigram_eligible_tokens`` used ``all(...)``, so a single
token shorter than 3 characters cancelled the trigram fallback. The assumption
behind it — documented in the old docstring as "a single short token makes the
whole MATCH return nothing" — was never measured and is FALSE.

Measured on SQLite 3.53.1 against the live state DB:

    "зоны"               -> 1583 rows
    "зоны" "M6"          -> 1583 rows   (identical; M6 silently dropped)
    "слепые"             ->  479 rows
    "слепые" "M6" "M7"   ->  479 rows   (identical)

So FTS5 ignores an unmatchable short term inside an implicit conjunction. The
``all`` gate therefore blocked a fallback that would have worked, on realistic
queries such as:

    "слепые зоны M6 M7 M8 SSE мета-тест гейт красных тестов"  (M6/M7/M8)
    "telegram перестал отвечать не отвечаю"                    (не)
    "12 шагов статья Solana мемы чеклист инварианты"           (12)

The fix is two-part: ``any(...)`` to decide eligibility, and an explicit
``_drop_short_trigram_tokens`` so behaviour does not lean on FTS5's undocumented
tolerance. This test covers both, and fails on the old ``all`` implementation.
"""

import pytest

from hermes_state import SessionDB


class TestTrigramEligibleTokens:
    """Eligibility: at least ONE token must be long enough to produce trigrams."""

    def test_short_token_does_not_cancel_fallback(self):
        # The regression. On the old `all(...)` gate this was False.
        assert SessionDB._trigram_eligible_tokens("слепые зоны M6 M7 M8 SSE") is True

    def test_two_char_word_does_not_cancel_fallback(self):
        assert SessionDB._trigram_eligible_tokens("telegram перестал отвечать не отвечаю") is True

    def test_numeric_prefix_does_not_cancel_fallback(self):
        assert SessionDB._trigram_eligible_tokens("12 шагов статья Solana") is True

    def test_quoted_short_token_measured_by_inner_length(self):
        # '"ab"' strips to 'ab' (2 chars) -> too short, but the long term counts.
        assert SessionDB._trigram_eligible_tokens('"ab" something') is True

    def test_all_short_tokens_still_rejected(self):
        # Nothing would survive the drop -> MATCH would be unconstrained. Must
        # stay False, otherwise the fallback degenerates into "return everything".
        assert SessionDB._trigram_eligible_tokens("a b c не") is False

    def test_only_operators_rejected(self):
        assert SessionDB._trigram_eligible_tokens("AND OR NOT") is False

    def test_empty_query_rejected(self):
        assert SessionDB._trigram_eligible_tokens("") is False
        assert SessionDB._trigram_eligible_tokens("   ") is False

    def test_plain_long_query_still_eligible(self):
        assert SessionDB._trigram_eligible_tokens("telegram gateway error") is True


class TestDropShortTrigramTokens:
    """The drop helper must remove only unmatchable terms, never operators."""

    def test_drops_short_mid_tokens(self):
        out = SessionDB._drop_short_trigram_tokens("зоны M6 M7 M8 SSE")
        assert "M6" not in out and "M7" not in out and "M8" not in out
        assert "зоны" in out and "SSE" in out

    def test_keeps_exactly_three_char_tokens(self):
        # Boundary: 3 chars is the minimum a trigram can match.
        assert SessionDB._drop_short_trigram_tokens("abc") == "abc"
        assert SessionDB._drop_short_trigram_tokens("ab") == ""

    def test_preserves_inner_boolean_operators(self):
        out = SessionDB._drop_short_trigram_tokens("alpha OR ab OR gamma")
        assert "OR" in out
        assert "ab" not in out.split()
        assert "alpha" in out and "gamma" in out

    def test_no_dangling_operator_at_edges(self):
        # Dropping the operand of a leading/trailing operator must not leave it.
        for q in ("NOT ab alpha", "alpha ab NOT", "OR ab alpha beta OR ab"):
            out = SessionDB._drop_short_trigram_tokens(q)
            toks = out.split()
            if toks:
                assert toks[0].upper() not in {"AND", "OR", "NOT"}, (q, out)
                assert toks[-1].upper() not in {"AND", "OR", "NOT"}, (q, out)

    def test_all_short_yields_empty_string(self):
        assert SessionDB._drop_short_trigram_tokens("a b не 12") == ""

    def test_result_is_matchable(self):
        # The dropped query must still constrain on the surviving terms.
        out = SessionDB._drop_short_trigram_tokens("слепые зоны M6 M7 M8 SSE")
        assert out.split() == ["слепые", "зоны", "SSE"]


@pytest.fixture()
def db(tmp_path):
    """Small on-disk DB with the trigram index, mirroring the live schema."""
    d = SessionDB(db_path=tmp_path / "state.db")
    d.create_session(session_id="sess-trigram", source="cli", model="m")
    yield d
    try:
        d.close()
    except Exception:
        pass


class TestTrigramFallbackEndToEnd:
    """The fallback must actually fire for a short-token query (measured, not assumed)."""

    def test_describe_path_is_not_a_dead_end_for_short_tokens(self, db):
        # Sanity: the routing describer must not classify a short-token Latin
        # query as something that skips the substring indexes.
        assert db._describe_search_path("слепые зоны M6") in {"fts5", "trigram", "like_scan"}

    def test_short_token_query_returns_hits(self, db):
        # End-to-end regression. Two conditions make the trigram leg the ONLY
        # possible source of hits:
        #   1. "concat" is not a token in the stored row ("concatenate" is), so
        #      the exact unicode61 MATCH returns zero — trigram substring
        #      matching is what recovers it;
        #   2. the query carries the 2-char token "M6", which is exactly what
        #      the old `all(...)` gate tripped on, cancelling the fallback.
        db.append_message(
            "sess-trigram",
            role="user",
            content="concatenate helper for the audit",
        )
        rows = db.search_messages("concat M6", limit=10)
        assert rows, "trigram fallback did not fire for a query with a short token"

    def test_same_query_without_short_token_also_works(self, db):
        # Control: proves the recovery above comes from the substring leg and
        # not from some unrelated widening — the long-token-only form must hit
        # as well, on both the old and the new gate.
        db.append_message(
            "sess-trigram",
            role="user",
            content="concatenate helper for the audit",
        )
        assert db.search_messages("concat", limit=10)

    def test_before_fix_this_query_would_be_blocked(self, db):
        # Directly asserts the gate decision the old code got wrong.
        assert SessionDB._trigram_eligible_tokens("слепые зоны M6") is True
        dropped = SessionDB._drop_short_trigram_tokens("слепые зоны M6")
        assert dropped.split() == ["слепые", "зоны"]

    def test_no_fallback_for_purely_short_query(self, db):
        # Guard against degenerate widening: nothing matchable -> no rows, no raise.
        db.append_message("sess-trigram", role="user", content="anything at all")
        rows = db.search_messages("a b", limit=10)
        assert isinstance(rows, list)
        assert rows == []
