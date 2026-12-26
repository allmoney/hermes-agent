from gateway.response_filters import (
    is_autonomous_silence_response,
    is_intentional_silence_agent_result,
    is_intentional_silence_response,
)


def test_exact_silence_tokens_are_intentional_silence():
    for token in ("[SILENT]", " SILENT ", "NO_REPLY", "no reply"):
        assert is_intentional_silence_response(token)


def test_autonomous_silence_accepts_marker_with_own_line_note():
    """The loose rule for cron/webhook lanes: marker + explanation suppresses."""
    assert is_autonomous_silence_response("[SILENT]")
    assert is_autonomous_silence_response("[SILENT]\n\nNothing new this tick.")
    assert is_autonomous_silence_response("2 deals filtered\n\n[SILENT]")
    assert is_autonomous_silence_response("no_reply\nduplicate inbound, already handled")
    assert is_autonomous_silence_response("[SILENT] No changes detected")


def test_cjk_silence_marker_is_suppressed():
    # HANDOFF_PATCH_SEP22_CJK_SILENT: a pooled model rendered the sentinel as
    # Chinese ("[静默]"), delivered verbatim by a cron lane on 2026-09-21; the
    # cross-script fold must suppress it like the Cyrillic look-alikes.
    assert is_autonomous_silence_response("[静默]")
    assert is_autonomous_silence_response("静默")
    assert is_autonomous_silence_response("[静默] No changes detected")
    assert is_intentional_silence_response("[静默]")
    assert not is_autonomous_silence_response("报告完成，刷新了模型列表。")
    assert not is_autonomous_silence_response("[SILENTLY]")


def test_russian_translated_silence_marker_is_suppressed():
    # HANDOFF_PATCH_OCT14_RU_SILENT_SYNONYMS: a pooled model told to answer in
    # Russian TRANSLATED the sentinel ("[SILENT]" -> "[ТИХО]") instead of
    # transliterating it, and the Cyrillic per-letter fold turned "ТИХО" into
    # the non-matching "TIHO", so cron job 971f4658e2d3 delivered a bare
    # "[ТИХО]" to the user on 2026-10-14 23:30 MSK.  Russian words must match
    # BEFORE the fold.
    for token in ("[ТИХО]", "ТИХО", "  [тихо]  ", "[ЗАТИШЬЕ]", "ЗАТИШЬЕ",
                  "[МОЛЧАНИЕ]", "[МОЛЧУ]", "НЕТ ОТВЕТА", "[НЕТ ОТВЕТА]"):
        assert is_autonomous_silence_response(token), token
        assert is_intentional_silence_response(token), token
    # marker on its own line, with a note on another line
    assert is_autonomous_silence_response("2 deals filtered\n\n[ТИХО]")
    # real prose mentioning the word must still be delivered
    assert not is_autonomous_silence_response(
        "Тихо: монитор вернул пустой список, поэтому ничего не отправляю"
    )
    assert not is_autonomous_silence_response(
        "Обнаружено 3 новых проекта, вот отчёт по каждому из них"
    )
    assert not is_intentional_silence_response(
        "Тихо, но проект всё же нашёлся — держи ссылку"
    )


def test_latin_prefix_duplicate_silent_marker_is_suppressed():
    # HANDOFF_PATCH_OCT18_LATIN_PREFIX_SILENT: a pooled model in the
    # notfair-repo-tracker lane doubled the sentinel's first letter and
    # delivered a bare "[SSILENT]" (2026-10-18), the fourth sentinel-drift
    # incident.  The Cyrillic/CJK folds and the sep19 Russified-suffix rule all
    # leave a Latin misspelling of the stem intact, so it missed the marker set.
    for token in ("[SSILENT]", "[SSSILENT]", "SSILENT", "[SSILENT!]",
                  "[SSILENT.]", "[SSILENTS]", "[SSSILENTSS]", "SSILENTS"):
        assert is_autonomous_silence_response(token), token
        assert is_intentional_silence_response(token), token
    # trailing Latin "S" and bracketed whitespace, same typo family
    for token in ("SILENTS", "[SILENTS]", "[SILENT ]", "[ SILENT ]"):
        assert is_autonomous_silence_response(token), token
        assert is_intentional_silence_response(token), token
    # Marker on its own line, note on another; and a bracketed marker used as a
    # same-line prefix.  Only the AUTONOMOUS path accepts the prefix form (it is
    # what lets "[SILENT] No changes detected" suppress a cron delivery); the
    # intentional path is deliberately strict and matches the exact marker only.
    # Both must behave identically for the misspelt and the correct stem.
    assert is_autonomous_silence_response("[SSILENT]\n\nNothing new this tick.")
    assert is_autonomous_silence_response("[SSILENT] No changes detected")
    assert is_autonomous_silence_response("[SSILENT] No changes detected") == \
        is_autonomous_silence_response("[SILENT] No changes detected")


def test_latin_silent_normalisation_keeps_real_words():
    # The token rule only collapses words built from "S"+"ILENT" alone; any
    # other letter must keep the word intact, or ordinary prose would vanish.
    for prose in ("SILENTLY", "SILENTNIGHT", "SILENCE", "[SILENTLY]",
                  "[SILENTX]", "SSILENTY", "SSILENT report: 3 projects found",
                  "SILENTS are golden in this library",
                  "Отчёт: SILENTS мы не нашли", "Обычный отчёт без маркера"):
        assert not is_intentional_silence_response(prose), prose
        assert not is_autonomous_silence_response(prose), prose


