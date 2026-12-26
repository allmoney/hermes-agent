# HANDOFF_PATCH_NOV06_SILENT_DELETION
"""Gateway response filtering helpers.

These helpers operate at the gateway boundary: they decide whether a completed
agent turn should be delivered to the chat, not what should be persisted in the
conversation history.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any

# Canonical model-emitted control token for intentional silence.
SILENT_REPLY_TOKEN = "NO_REPLY"

# Exact whole-response markers that mean "the agent intentionally chose not to
# reply".  Keep this list small and explicit; arbitrary empty output remains an
# error/empty-response path, not silence.
LIVE_GATEWAY_SILENT_MARKERS = frozenset({
    "[SILENT]",
    "SILENT",
    "NO_REPLY",
    "NO REPLY",
    # HANDOFF_PATCH_OCT14_RU_SILENT_SYNONYMS
    # Pooled models told to "always answer in Russian" sometimes TRANSLATE the
    # sentinel instead of transliterating it: `[SILENT]` -> `[ТИХО]` (delivered
    # verbatim to the user by cron job 971f4658e2d3 on 2026-10-14 23:30 MSK).
    # The Cyrillic fold only maps letter-by-letter look-alikes ([СИЛЕНТ] ->
    # [SILENT]); a genuine Russian word has no look-alike mapping, so the
    # marker never matched.  Add the actual Russian synonyms to the marker set.
    # Safe because a marker must be the WHOLE response (or one whole line) and
    # the 64-char cap rejects real prose that merely contains the word.
    "[ТИХО]",
    "ТИХО",
    "[ТИХИЙ]",
    "[ТИХАЯ]",
    "[МОЛЧАНИЕ]",
    "МОЛЧАНИЕ",
    "[МОЛЧУ]",
    "[ЗАТИШЬЕ]",
    "ЗАТИШЬЕ",
    "[НЕТ ОТВЕТА]",
    "НЕТ ОТВЕТА",
    # HANDOFF_PATCH_NOV05_RU_SKIP_SYNONYM
    # Same failure mode one week later, different word: coroutine job
    # f3e65383a735 answered "[правило сработало: пустой вывод, rc=0]\n\n
    # [ПРОПУСК]" at 05:02Z and it WAS delivered to telegram:210540672
    # (agent.log: "delivered ... via live adapter", response_len=50).
    # "[ПРОПУСК]" is the model translating "skip" rather than emitting the
    # sentinel.  Add it to the marker set.  Safety is unchanged: a marker must
    # own a whole line and sit under the 64-char cap, so "[ПРОПУСК] продолжаю
    # проверку заявок" in a real report is still delivered.
    "[ПРОПУСК]",
    "[ПРОПУЩЕНО]",
    # HANDOFF_PATCH_NOV06_RU_SKIP_EMPTY
    # Two more translated sentinels reached the operator: job
    # freelance-auto-respond delivered "[скип]" (lowercase, 19:43) and
    # "[ПУСТО]" (21:26) instead of a Latin sentinel.  A lowercase
    # marker is not in the set and "[скип]" is a real Russian word with no
    # look-alike mapping, so neither the fold nor the RU-synonym path matched.
    # Add both.  Safety unchanged: a marker must own a whole line and sit under
    # the 64-char cap, so "[скип] ..." inside a real report is still delivered.
    "[скип]",
    "[СКИП]",
    "[СКИПАТЬ]",
    "[ПУСТО]",
    # HANDOFF_PATCH_NOV07_PAUZA_MARKER
    # Same lane, next translation: freelance-auto-respond emitted "[ПАУЗА]"
    # (2026-11-07 18:49) as its "nothing this tick" answer.  Bracketed, so the
    # intent is unambiguous, and the operator got it as a status message.
    "[ПАУЗА]",
    # HANDOFF_PATCH_NOV08_GLUKHO_MARKER
    # Same lane, next translation: freelance-auto-respond (job f3e65383a735)
    # answered "[ГЛУХО]" at 2026-11-08 14:22 instead of a sentinel — the model
    # translated "silence" into another Russian synonym.  Bracketed and whole-
    # response, so intent is unambiguous; the operator got it as a status
    # message.  Safety unchanged: a marker must own a whole line under the
    # 64-char cap, so "[ГЛУХО] продолжаю проверку заявок" is still delivered.
    "[ГЛУХО]",
    # HANDOFF_PATCH_NOV16_LATIN_TRANSLIT
    # nov16: the same job answered "[PROPUSK]" (LATIN letters, transliterated)
    # and it WAS delivered — audit of cron output found it in the 17:43 run.
    # The set above only had Cyrillic spellings, so the transliteration slipped
    # through every path.  Marker must still own a whole line under the
    # 64-char cap, so a real report is unaffected.
    "[PROPUSK]",
    "[TIKHO]",
    "[GLUKHO]",
    "[PAUZA]",
    "[MOLCHU]",
    "[SKIP]",
    "[PUSTO]",
    # HANDOFF_PATCH_DEC20_END_MARKER
    # fb-daily-scan (job 81b3c51cb712) завершил ночной тик ответом "[END]" —
    # маркер конца, которого не было в наборе.  Он не короткий bracketed-токен
    # (см. _is_short_bracketed_only: "END" — не sentinel-stem), поэтому ответ
    # ушёл в Telegram как обычный текст 13.12 07:26 и породил /q-запись
    # 8211b7ecfa9a («почему такое пришло? Просто [END].»).
    #
    # HANDOFF_PATCH_DEC26_END_WHOLE_RESPONSE_ONLY
    # Но "[END]" в ОБЩЕМ наборе — регрессия, замер 26.12:
    #   is_autonomous_silence_response("Свежая верификация прошла.\n[END]") == True
    #   is_autonomous_silence_response("Отчёт завершён. [END]")            == True
    # Правило «маркер отдельной последней строкой» (_is_token(lines[-1])) и
    # правило «маркер завершает текст» (_silence_marker_terminates_message)
    # сворачивали в тишину ЦЕЛЫЙ отчёт, у которого модель просто дописала
    # [END] в конце — то есть текст не доходил до Telegram.  Комментарий
    # 20.12 утверждал обратное («реальный отчёт с [END] внутри по-прежнему
    # доставляется»); это верно только для [END] в середине, а не в хвосте.
    # [END] — не sentinel тишины, а украшение конца ответа: он означает
    # «тик без содержания» ТОЛЬКО когда весь ответ — это он один.
    # Перенесён в _WHOLE_RESPONSE_ONLY_MARKERS ниже.
})

# HANDOFF_PATCH_DEC26_END_WHOLE_RESPONSE_ONLY
# Маркеры, которые считаются тишиной ТОЛЬКО когда весь ответ состоит из них.
# Внутри настоящего отчёта (в конце строки, отдельной последней строкой) они
# ничего не глушат: отчёт доставляется.  Проверено замером 26.12 на обоих
# матчерах (cron is_autonomous_silence_response и интерактивный strict).
_WHOLE_RESPONSE_ONLY_MARKERS = frozenset({
    "[END]",
    "END",
})


# Cyrillic -> Latin folding for silence markers.  Models occasionally render
# the ASCII sentinel in Cyrillic look-alike letters ("[\u0421\u0418\u041b\u0415\u041d\u0422]"
# for "[SILENT]"); str.upper() cannot fold across alphabets, so the marker was
# delivered to the user verbatim instead of suppressing the tick.
# HANDOFF_PATCH_SEP18_CYRILLIC_SILENT
_CYRILLIC_TO_LATIN = str.maketrans({
    "\u0410": "A", "\u0411": "B", "\u0412": "V", "\u0413": "G", "\u0414": "D",
    "\u0415": "E", "\u0401": "E", "\u0416": "ZH", "\u0417": "Z", "\u0418": "I",
    "\u0419": "I", "\u041a": "K", "\u041b": "L", "\u041c": "M", "\u041d": "N",
    "\u041e": "O", "\u041f": "P", "\u0420": "R", "\u0421": "S", "\u0422": "T",
    "\u0423": "U", "\u0424": "F", "\u0425": "H", "\u0426": "C", "\u0427": "CH",
    "\u0428": "SH", "\u0429": "SCH", "\u042a": "", "\u042b": "Y", "\u042c": "",
    "\u042d": "E", "\u042e": "YU", "\u042f": "YA",
})


# HANDOFF_PATCH_SEP19_RU_SUFFIX
# Russified marker stems: a model may append a Russian grammatical ending
# to the sentinel word ("[\u0421\u0418\u041b\u0415\u041d\u0422\u041d\u041e]",
# "[\u0421\u0418\u041b\u0415\u041d\u0422\u041d\u041e\u0415]").  Every such ending begins
# with Cyrillic "\u041d", which the fold renders as a glued Latin "N..." run
# after the stem, so the marker never matched.  Strip a short (<=3 letters)
# "N..." run directly after the stem before any comparison; longer runs
# (e.g. English "SILENTNIGHT") are preserved.
_SILENT_RU_SUFFIX_RE = re.compile(r"\b(SILENT)N[A-Z]{0,3}\b")


# HANDOFF_PATCH_OCT18_LATIN_PREFIX_SILENT
# Latin-script drift around the sentinel's own letters.  A pooled model (the
# notfair-repo-tracker lane, 2026-10-18) doubled the marker's first letter and
# delivered a bare "[SSILENT]" to the user.  The three existing folds cover
# look-alike SCRIPTS (Cyrillic, CJK) and a Russified SUFFIX, but every one of
# them leaves a Latin misspelling of the stem intact, so "[SSILENT]" missed the
# marker set entirely.
#
# One token rule instead of a pass per typo: a word whose ONLY letters are "S"
# plus the stem "ILENT" reduces to "SILENT".  Covers the doubled/short prefix
# ("SSILENT", "SSSILENT"), the trailing "S" ("SILENTS"), the two together
# ("SSILENTS") and every mix -- while any OTHER letter keeps the word intact, so
# "SILENTLY", "SILENTNESS" and "SILENTNIGHT" are untouched.  Anchored with \b so
# it only ever sees a whole word.
_SILENT_LATIN_TOKEN_RE = re.compile(r"\b[A-Z]*ILENT[A-Z]*\b")

# HANDOFF_PATCH_OCT31_SILENT_STEM_TYPO
# The prefix fold above repairs a doubled/short "S"; it cannot repair a typo
# INSIDE the stem.  A pooled model delivered "[SOLENT]" (I->O) on 2026-10-26;
# "[SLIENT]" (transposition), "[SILNET]" (transposition) and "[SILENCE]" (wrong
# suffix) fail identically.  Measured against the live detector: all four were
# False while "[SSILENT]" was already True.  The job prompt forbids the typo
# three times over, so this is a filter gap, not an instruction gap.
#
# Rule: a WHOLE bracketed token is a misspelt sentinel when it is one edit of
# "SILENT" (substitution or adjacent transposition -- the forms actually
# observed).  Bracket anchoring is what keeps the fold safe: the interactive
# path demands the marker be the entire response and the autonomous path a
# whole line, so "SILENTLY" in real prose never arrives here as a bracketed
# token and stays untouched.
_BRACKETED_SILENT_TOKEN_RE = re.compile(r"\[[ \t]*([A-Z]{4,9})[ \t]*\]")

# HANDOFF_PATCH_DEC07_FORMATTING_ONLY: пустая разметка — не сообщение.
# 2026-12-07 02:47 крон dzen-article-writer вернул ровно ">" (модель начала
# цитату и оборвалась). Фильтр видел непустую строку и доставил в Telegram
# пустую цитату. Правило: если в тексте нет ни одной буквы/цифры, а только
# markdown-разметка и пунктуация — доставлять нечего.
_FORMATTING_ONLY_RE = re.compile(r"^[\s>#*_`~|\-–—•·….,:;!?()\[\]{}\"'«»/\\]+$")

# HANDOFF_PATCH_DEC07_NARRATION_ONLY: нарация модели — не отчёт.
# 2026-12-07 05:05 крон ai-budget-ux-audit доставил в Telegram «4: Let me
# retry.» — обрывок собственного плана модели (промпт такие фразы запрещает).
# Правило узкое: короткая фраза (<= 8 слов) без ссылок, путей, чисел и
# markdown-структуры, которая начинается с «Let me / I'll / Сейчас / Проверю».
_STEP_PREFIX_RE = re.compile(r"^\s*(?:шаг\s*)?\d{1,2}\s*[:.)]\s*", re.I)
_NARRATION_START_RE = re.compile(
    r"^(?:let me|let's|i'll|i will|i'm going to|now i|next,?\s*i|"
    r"сейчас|сейчас\s+проверю|проверю|приступаю|начинаю)\b",
    re.I,
)
_REPORT_SIGNAL_RE = re.compile(r"(https?://|/root/|\b\d+[.,]\d+\b|^#{1,3}\s|\n\s*[-*•]\s|\n\s*\d+[.)]\s)", re.M)


def _is_narration_fragment(text: str) -> bool:
    """True when the whole final answer is a model's progress narration."""
    body = _STEP_PREFIX_RE.sub("", text.strip())
    if not body or len(body.split()) > 8:
        return False
    if _REPORT_SIGNAL_RE.search(body):
        return False
    return bool(_NARRATION_START_RE.match(body))


def _within_one_edit_of_silent(word: str) -> bool:
    """True when ``word`` is a misspelling of the sentinel that may be folded.

    Accepted: one substitution ("SOLENT"), one adjacent transposition
    ("SLIENT", "SILNET"), one DELETED letter ("SLENT", nov06), or the sentinel
    plus an EXTRA SUFFIX ("SILENCE" -- the model treats the marker as a word and
    appends a noun ending).  The accepted suffix list is closed on purpose: a
    free insertion rule would also swallow real bracketed words of the same
    length.  Deletion is closed the same way -- the reinserted letter must be
    part of the stem.

    Rejected: anything shorter than one-below the stem, the doubled-prefix forms
    ("SSILENT", already owned by ``_SILENT_LATIN_TOKEN_RE``), and suffixes
    outside the list.
    """
    if word == "SILENT":
        return True
    # "[SILENCE]": the model treats the marker as an English word and writes the
    # real noun.  "SILENT" -> "SILENCE" is a substitution in the LAST stem letter
    # (T->C) plus an added "E", so it is neither a pure substitution nor a pure
    # suffix.  Closed list: only the observed noun forms.
    if word in {"SILENCE", "SILENCES"}:
        return True
    if len(word) == len("SILENT") - 1:
        # HANDOFF_PATCH_NOV06_SILENT_DELETION: a DROPPED letter ("[SLENT]" for
        # "SILENT", live nov06 20:22 from freelance-auto-respond). The
        # substitution and transposition rules below are length-preserving, so
        # a deletion fell through and the typo was delivered to the operator.
        # Closed rule: reinserting one stem letter must reproduce the sentinel.
        return any(
            word[:i] + c + word[i:] == "SILENT"
            for i in range(len(word) + 1)
            for c in set("SILENT")
        )
    if len(word) != len("SILENT"):
        return False
    diffs = [i for i in range(len(word)) if word[i] != "SILENT"[i]]
    if len(diffs) == 1:
        return True
    if len(diffs) == 2 and diffs[1] == diffs[0] + 1:
        i, j = diffs
        return word[i] == "SILENT"[j] and word[j] == "SILENT"[i]
    return False


def _normalise_latin_silent_stem(text: str) -> str:
    """Collapse Latin misspellings of the sentinel stem onto ``SILENT``.

    Runs AFTER the script folds so that a Cyrillic "[СИЛЕНТ]" (already folded to
    "[SILENT]") is not re-processed, and BEFORE marker comparison.  Only the
    stem's own letters are touched -- the surrounding brackets, if any, are
    preserved so ``[SILENT`` still does not canonicalise to ``SILENT``.
    """
    def _collapse(token: str) -> str:
        # Every letter is an "S" or part of the stem -> the sentinel misspelt.
        return "SILENT" if token.strip("S") == "ILENT" else token

    # nov04: stray tildes/dashes hugging the sentinel inside the brackets
    # ("[~SILENT]") must not leak into the comparison. Bracket-restricted, so
    # ordinary prose is untouched. Lives in the shared fold because a bracketed
    # sentinel is unambiguous in BOTH lanes; only the interactive lane's exact
    # match is what makes it strict, and that is unchanged for real prose.
    text = re.sub(r"\[\s*[~_-]*\s*(SILENT)\s*[~_-]*\s*\]", "[SILENT]", text)

    # Inner-bracket punctuation first ("[SSILENT!]", "[SILENTS.]"): the edge
    # stripper in _strip_edge_silence_punctuation only trims OUTSIDE the
    # brackets, so "!" would otherwise survive into the comparison.
    collapsed = re.sub(r"\[(\s*[A-Z!?\s]*SILENT[A-Z!?.\s]*)\]",
                       lambda m: "[" + m.group(1).strip(" \t!?.") + "]", text)
    collapsed = _SILENT_LATIN_TOKEN_RE.sub(
        lambda m: _collapse(m.group(0)), collapsed)
    # HANDOFF_PATCH_OCT31_SILENT_STEM_TYPO: one-edit typos INSIDE the stem.
    collapsed = _BRACKETED_SILENT_TOKEN_RE.sub(
        lambda m: "[SILENT]" if _within_one_edit_of_silent(m.group(1)) else m.group(0),
        collapsed)
    # Whitespace inside the brackets: "[SILENT ]" / "[ SILENT ]" -> "[SILENT]".
    # Restricted to a bracketed sentinel so "[ SILENT" alone is untouched.
    return re.sub(r"\[\s*SILENT\s*\]", "[SILENT]", collapsed)


# HANDOFF_PATCH_SEP22_CJK_SILENT
# Chinese -> Latin folding for silence markers.  A pooled model rendered the
# sentinel as Chinese ("[静默]" for "[SILENT]"; delivered verbatim to the user
# by cron job 7d81124f23b4 on 2026-09-21 20:40).  The Cyrillic fold cannot map
# Chinese script, so the same seam now folds the marker stem after the Cyrillic
# table.  Keyed on the exact stem characters; ordinary Chinese prose passes
# through untouched (only whole-marker matching consumes the fold).
_SILENT_CJK_TO_LATIN = str.maketrans({
    "静": "SILENT",
    # nov04: the table only knew 静默 ("silence"). A pooled model answering the
    # freelance cron wrote 沉默 ("silent/speechless") — the far more common word
    # — and the fold produced "[沉]", so `[沉默]` reached the operator as a cron
    # alert instead of being suppressed. Fold every spelling of the stem onto
    # the sentinel on the same seam.
    "沉": "SILENT",
    "靜": "SILENT",
    "默": "",
})


def _fold_silence_marker_script(text: str) -> str:
    """Upper-case and fold Cyrillic/Chinese markers so they match across scripts."""
    folded = _SILENT_RU_SUFFIX_RE.sub(r"\1", text.upper().translate(_CYRILLIC_TO_LATIN))
    # HANDOFF_PATCH_OCT18_LATIN_PREFIX_SILENT: script folds cannot repair a Latin
    # misspelling of the stem itself, so normalise it on the same seam.
    return _normalise_latin_silent_stem(folded.translate(_SILENT_CJK_TO_LATIN))


def _canonical_silence_candidate(text: str) -> str:
    return " ".join(_fold_silence_marker_script(text.strip()).split())


def _strip_edge_silence_punctuation(text: str) -> str:
    """Strip stray edge punctuation without erasing marker structure.

    Models sometimes emit ``.NO_REPLY`` or ``*NO_REPLY*`` instead of the exact
    marker. Keep square brackets structural so malformed ``[SILENT`` does not
    become ``SILENT``.
    """
    start = 0
    end = len(text)
    while start < end and text[start] not in "[]" and unicodedata.category(text[start]).startswith("P"):
        start += 1
    while end > start and text[end - 1] not in "[]" and unicodedata.category(text[end - 1]).startswith("P"):
        end -= 1
    return text[start:end].strip()


def _canonical_silence_candidates(text: str) -> tuple[str, ...]:
    exact = _canonical_silence_candidate(text)
    stripped = _strip_edge_silence_punctuation(text.strip())
    if stripped == text.strip():
        return (exact,)
    fallback = _canonical_silence_candidate(stripped)
    return (exact, fallback)


# HANDOFF_PATCH_OCT14_RU_SILENT_SYNONYMS
# Genuine Russian silence markers ("ТИХО", "ЗАТИШЬЕ") must be matched BEFORE
# the Cyrillic->Latin fold: that fold is a PER-LETTER transliteration table
# (С->S, И->I, ...) intended for look-alike spellings of the Latin sentinel
# ([СИЛЕНТ]).  Applied to a real Russian word it produces garbage ("ТИХО" ->
# "TIHO") which never equals a marker, and it also breaks "НЕТ ОТВЕТА"
# ("НЕТ" -> "NET").  So compare a whitespace-normalised, upper-cased, edge-
# punctuation-stripped form against the marker set first; only then fall back
# to the script-fold path for the ASCII/Cyrillic-look-alike forms.
def _ru_silence_candidate(text: str) -> str:
    stripped = _strip_edge_silence_punctuation(text.strip())
    return " ".join(stripped.upper().split())


def _is_whole_response_only_marker(text: str) -> bool:
    """True when `text` IS exactly a whole-response-only marker ("[END]").

    Deliberately separate from :func:`_is_silence_marker`: the tokens in
    :data:`_WHOLE_RESPONSE_ONLY_MARKERS` mean silence ONLY as the entire
    response.  As the last line of a real report they are decoration, and
    swallowing that report is far worse than delivering the token.
    """
    if _ru_silence_candidate(text) in _WHOLE_RESPONSE_ONLY_MARKERS:
        return True
    return any(
        candidate in _WHOLE_RESPONSE_ONLY_MARKERS
        for candidate in _canonical_silence_candidates(text)
    )


def _is_silence_marker(text: str) -> bool:
    """True if `text` canonicalises to a known silence marker.

    Tries the fold-free Russian-word form first (so real Russian synonyms are
    not mangled by the per-letter transliteration), then the script-fold form
    used for Cyrillic/CJK look-alikes of the ASCII sentinel.
    """
    if _ru_silence_candidate(text) in LIVE_GATEWAY_SILENT_MARKERS:
        return True
    return any(
        candidate in LIVE_GATEWAY_SILENT_MARKERS
        for candidate in _canonical_silence_candidates(text)
    )


# HANDOFF_PATCH_DEC05_ABORTED_TURN_SILENCE
# Модель, у которой оборвалась генерация, добивает ход шаблоном вида
# "<Имя> interrupted for a new task." (живой случай: scout-pipeline 05.12 07:27,
# ответ «Berry interrupted for a new task.» ушёл в Telegram как отчёт).
# Это не отчёт и не находка — доставлять нечего. Узко: только короткая строка
# (<=120) с явной фразой обрыва, чтобы настоящий отчёт с таким словосочетанием
# внутри остался доставленным.
_ABORTED_TURN_RE = re.compile(
    r"(?i)^\s*(?:[A-Za-zА-Яа-яЁё0-9 _-]{0,24}\s+)?interrupted\s+(?:for|by)\s+a\s+new\s+task[\s.!…]*$"
    r"|^\s*no\s+reply[\s.!…]*$"
    r"|^\s*\[?system:\s*empty\s+message\s+content\s+sanitised.*$"
)


def is_intentional_silence_response(response: Any) -> bool:
    """Return True only when ``response`` is exactly a silence marker.

    Substantive prose that merely mentions ``NO_REPLY`` or ``[SILENT]`` must be
    delivered normally.  A blank response is also not silence; blank output is
    handled by the empty-response failure path.
    """
    if not isinstance(response, str):
        return False
    stripped = response.strip()
    if not stripped:
        return False
    if len(stripped) > 64:
        # HANDOFF_PATCH_DEC05_ABORTED_TURN_SILENCE: обрыв генерации длиннее
        # маркерного капа (имя модели + фраза), но это тоже «доставлять нечего».
        if len(stripped) <= 120 and _ABORTED_TURN_RE.search(stripped):
            return True
        return False
    if _ABORTED_TURN_RE.search(stripped):
        return True
    # HANDOFF_PATCH_DEC26_END_WHOLE_RESPONSE_ONLY: bare "[END]" / "END" stays
    # suppressed when it IS the whole response (the dec20 guarantee, restored
    # after the marker left the general set), but only as the whole response --
    # a report merely ending with it is delivered.
    if _is_whole_response_only_marker(stripped):
        return True
    return _is_silence_marker(stripped)


_TRAILER_LINE_RE = re.compile(r"^\s*(?:🤖|🧑)")

# HANDOFF_PATCH_NOV05_SHORT_MARKER_SURROGATES
# The sentinel list above only ever covers forms already SEEN, so every new
# model invents a fresh one-word surrogate and it reaches the chat.  Measured
# on job f3e65383a735 (freelance-auto-respond, LLM lane) on 2026-11-05 alone:
# "[PROCESSOR]" (delivered, response_len=11), "[СОН]", "[任务完成]", and
# "[правило сработало: пустой вывод, rc=0]" -- plus "[Silent]", "[ SILENT ]".
# Each was a planned SILENCE for an empty rc=0 tick.
#
# Rule: an autonomous tick whose ENTIRE response is one short bracketed token
# is a silence surrogate.  Cron silence is a control signal, never content --
# a real report is prose, so anything that is nothing but "[...]" and fits the
# marker cap carries no report a human can act on.  Length-capped (64, same as
# the marker cap) and bracket-anchored so a report that merely CONTAINS a
# bracketed word ("Отправлено 3 отклика: [SENT] ...") stays delivered.
_SHORT_BRACKET_ONLY_RE = re.compile(r"^\[[^\[\]]{1,40}\]$")

# Words that LOOK like a one-word surrogate but are real English prose.  The
# established stem-typo fold deliberately keeps them (they are legitimately
# bracketed words, not sentinels), so the surrogate rule must not re-swallow
# them.  Anything whose inner text starts with the sentinel stem but is a real
# word ("SILENTLY", "SILENTX", "SILENCE") is excluded.
_SENTINEL_STEM_PREFIX_RE = re.compile(r"^(?:S+ILENT|SILEN|SILENT)[A-Z]+$")
# nov08: the sentinel stem carrying a NEGATION prefix ("NOTSILENT", "NOSILENT",
# "NONSILENT") means the opposite of silence. Kept separate from the prefix rule
# above, which is anchored at the start and therefore cannot see a stem in the
# tail. Deliberately narrow: only an explicit negator directly before the stem,
# so unrelated words that merely contain these letters are untouched.
_SENTINEL_NEGATED_RE = re.compile(r"^(?:NO|NOT|NON|N'T)A?(?:S+ILENT|SILEN|SILENT)[A-Z]*$")
# HANDOFF_PATCH_NOV08_SENTINEL_NEGATION

# HANDOFF_PATCH_NOV05_SERVICE_CODES
# _is_short_bracketed_only() was built for surrogates of the sentinel -- a model
# answering "[ПРОПУСК]" or "[СОН]" instead of "[SILENT]".  But it accepts ANY
# short bracketed token, so a cron job whose whole reply is "[ERR]" or "[FAIL]"
# was swallowed as silence: the tick that most needs an alert became the one
# thing never delivered.  Measured 2026-11-05: all 12 service words below were
# suppressed.  Service codes are verdicts, never surrogates, so they are
# delivered.  Real surrogates stay suppressed (see the docstring).
_SERVICE_CODE_RE = re.compile(
    r"^(?:"
    r"OK|OKAY|DONE|ERR|ERROR|FAIL|FAILED|FAILURE|WARN|WARNING|CRITICAL|"
    r"FATAL|SUCCESS|SUCCEEDED|PASS|PASSED|INFO|DEBUG|NOTICE|ALERT|EMERGENCY"
    r")$"
)

# HANDOFF_PATCH_NOV05_FIXED_CLEAN
# Explicit structural verdict markers for the git-drift autopilot (variant B,
# requested 2026-11-05).  The agent ends its report with [FIXED] when it
# committed a remediation and [CLEAN] when it only ran checks and found no
# drift.  [CLEAN] is exactly the silent class: zero work, nothing to deliver
# (4 such deliveries in 24h out of 41).  [FIXED] is real work and MUST be
# delivered -- measured live before this patch: _is_short_bracketed_only
# swallowed BOTH tokens, so the marker carried no information at all.  [CLEAN]
# stays swallowed by the generic short-bracket rule; only [FIXED] needs the
# exemption below.  Decide on the agent's declared verdict, not on prose.
_WORK_DONE_CODE_RE = re.compile(r"^(?:FIXED|REMEDIATED|APPLIED|PATCHED)$")


def _is_short_bracketed_only(text: str) -> bool:
    """True when the whole reply is a single short bracketed token.

    Covers one-word surrogates in any script ("[PROCESSOR]", "[СОН]",
    "[任务完成]") and short bracketed notes ("[правило сработало: пустой
    вывод, rc=0]").  Newlines/trailing punctuation are tolerated; a trailer
    line is stripped first, mirroring the wrapped-marker path.

    Deliberately does NOT fire on a bracketed REAL word built from the sentinel
    stem ("[SILENTLY]", "[SILENTX]") -- those are prose that the established
    latin-fold tests pin as delivered, and re-swallowing them would trade one
    noise class for a silence class.
    """
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    lines = [ln for ln in lines if not _TRAILER_LINE_RE.match(ln) and "ДАЛЬНЕЙШИЕ ШАГИ" not in ln]
    if not lines:
        return False
    joined = " ".join(lines)
    if len(joined) > 64:
        return False
    candidate = joined.strip().rstrip(".!…:;—-")
    match = _SHORT_BRACKET_ONLY_RE.match(candidate)
    if not match:
        return False
    inner = candidate[1:-1].strip()
    if not inner:
        return False
    # A real word derived from the sentinel stem ("SILENTLY", "SILENTX") is
    # prose, not a surrogate.  Checked in upper case after stripping the
    # leading glyph noise ("~", "!", spaces) models sometimes prepend.
    probe = inner.lstrip("~!*_- \t").upper()
    if _SENTINEL_STEM_PREFIX_RE.match(probe):
        return False
    # nov08: a word that NEGATES the sentinel ("[NOTSILENT]", "[NOSILENT]") is
    # the opposite of silence — it says "not silent", i.e. deliver. The prefix
    # rule above only catches words that START with the stem, so "NOTSILENT"
    # (stem in the tail) fell through to the swallow and a real "I am not
    # silent" reply vanished. Live regression: test_silent_stem_typo_oct31.py
    # ::test_real_prose_is_still_delivered[[NOTSILENT]].
    if _SENTINEL_NEGATED_RE.match(probe):
        return False
    # A service code ("ERR", "FAIL", "CRITICAL") is a verdict the operator must
    # see, not a stand-in for silence.  Delivered.
    if _SERVICE_CODE_RE.match(probe):
        return False
    # A work-done marker ("FIXED") is the agent's own declared verdict that it
    # changed something.  [CLEAN] deliberately falls through to the swallow.
    if _WORK_DONE_CODE_RE.match(probe):
        return False
    if probe.isdigit():
        # "[500]" / "[404]" -- an HTTP status standing alone is a signal.
        return False
    return True


def _silence_marker_terminates_message(text: str) -> bool:
    """True when a silence marker ENDS the message (a trailer may follow).

    nov04: models wrap the sentinel in an explanatory bracket or append the
    mandated ДАЛЬНЕЙШИЕ ШАГИ trailer, so the marker is neither the whole
    response nor the first/last line.  Delivered examples from the freelance
    cron (job f3e65383a735, 2026-11-04):

        [ИСПОЛЬЗУЙ [SILENT] — пустой вывод, rc=0, ...]: [SILENT]
        Вывод пустой (rc=0) — тик без заявок.\\n\\n[SILENT]\\n🤖 ДАЛЬНЕЙШИЕ ШАГИ: ...

    Both were delivered although the marker is plainly the model's whole
    message.  A marker that TERMINATES the text, or occupies its own line
    with at most a trailer after it, is silence.  A marker merely *mentioned*
    mid-sentence in prose stays a delivered report, so the check is anchored
    to the end / to a dedicated line rather than searching the raw text.
    """
    tail = text.rstrip().rstrip(".!…:;—-")
    for match in re.finditer(r"\[[^\[\]]{1,40}\]", tail):
        if match.end() == len(tail) and _is_silence_marker(match.group(0)):
            return True
    lines = [ln for ln in text.splitlines() if ln.strip()]
    for idx, line in enumerate(lines):
        if not _is_silence_marker(line):
            continue
        # Nothing but a ДАЛЬНЕЙШИЕ ШАГИ / 🧑 trailer may follow.
        rest = [ln for ln in lines[idx + 1 :] if ln.strip()]
        if all(_TRAILER_LINE_RE.match(ln) or "ДАЛЬНЕЙШИЕ ШАГИ" in ln for ln in rest):
            return True
    return False


# HANDOFF_PATCH_NOV07_EMPTY_OUTPUT_NORM
# A cron script that finds nothing prints nothing, and the wrapper keeps the
# tick silent on empty stdout (``cron-alert-tail.sh``).  Models nevertheless
# narrate that emptiness -- "вывод пуст, rc=0", "нет строк [SENT]" -- and the
# wrapper sees NON-empty stdout, so it appends the ДАЛЬНЕЙШИЕ ШАГИ tail and
# ships a status report about nothing.  Measured 2026-11-07: all four shipped
# wordings were delivered as reports.
#
# The rule is a conjunction, deliberately narrow: the text must SAY the output
# was empty AND must carry no verdict token.  A single ``[SENT]``, ``[ERR]``,
# ``[FAIL]`` or a number of processed items keeps the message delivered -- a
# tick that sent something, or one that broke, is never silent.
_EMPTY_OUTPUT_WORDING_RE = re.compile(
    r"(?:вывод\w*\s+пуст|пустой\s+вывод|нет\s+строк\s*\[|"
    r"ни\s+одной\s+строки|нет\s+новых\s+заявок|кандидатов\s+нет)",
    re.IGNORECASE,
)

# Tokens that prove the tick produced or failed at real work.  Presence of any
# one of them cancels the silence rule regardless of the empty-output wording.
# A NEGATED mention is the empty-output note itself, not proof of work:
#   "нет строк [SENT]"            "нет строк [SENT] и [ERR]"
#   "без [SENT]"                  "ни одной строки [SENT], ни [ERR]"
# The negation governs a CONJUNCTION, so the whole series is consumed by one
# match rather than peeling pairs off -- a per-pair sub() left the second
# "[ERR]" of "нет строк [SENT] и [ERR]" standing and cancelled the silence.
# nov16: models routinely backtick the verdict tokens when quoting tool output
# (``строк `[SENT]` и `[ERR]` нет``).  The bare-bracket pattern did not match
# the backticked spelling, so the postfix-negation strip missed the whole
# series, one ``[SENT]`` survived, and an empty tick was delivered as a report
# (job f3e65383a735, 2026-11-14 23:49, message reproduced verbatim below).
# Allow the common markdown wrappers around each token.
# HANDOFF_PATCH_NOV16_BACKTICKED_VERDICT
_NEGATABLE = (
    r"[`\*_~]*\[(?:\*\*|__)?(?:SENT|ERR|FAIL|ERROR|FAILED|WARN|CRITICAL|FATAL)"
    r"(?:\*\*|__)?\][`\*_~]*"
)
_CONJ = r"(?:\s*(?:,|и|and|или|or|/)\s*)"
_NEG_HEAD = r"(?:нет|без|не\s+было|отсутству\w*|ни\s+одной|ни)"
_NEG_SERIES_RE = re.compile(
    _NEG_HEAD + r"\s*(?:строк\w*|строки)?\s*" + _NEGATABLE + r"?"
    + r"(?:" + _CONJ + _NEGATABLE + r")*",
    re.IGNORECASE,
)
# A verdict token survives only when no negation governed it.
_REAL_VERDICT_RE = re.compile(
    _NEG_HEAD + r"\s*(?:строк\w*|строки)?\s*" + _NEGATABLE
    + r"(?:" + _CONJ + _NEGATABLE + r")*"
    + r"|" + _NEGATABLE,
    re.IGNORECASE,
)
# Tokens that are negated get removed first; whatever verdict is left is real.
_STRIP_NEGATED_RE = re.compile(
    _NEG_HEAD + r"\s*(?:строк\w*|строки)?\s*" + _NEGATABLE
    + r"(?:" + _CONJ + _NEGATABLE + r")*",
    re.IGNORECASE,
)

# HANDOFF_PATCH_NOV15_SILENT_POSTFIX_NEGATION
# The head rules only match a PREFIX negation ("нет строк [SENT]").  Models just
# as often put the negation AFTER the series -- the wording that shipped to the
# operator from job f3e65383a735 on 2026-11-15:
#
#     "Вывод пустой, exit_code 0, строк [SENT] и [ERR] нет."
#
# _STRIP_NEGATED_RE left it untouched, so _BARE_VERDICT_RE found a live "[SENT]"
# and the whole note was reclassified as a report: _is_empty_output_note()
# returned False and a tick that did nothing was delivered anyway.  A postfix
# negation governs the same conjunction the prefix one does, so the same series
# is stripped, anchored to the end of the clause.
_NEG_HEAD_POST = r"(?:нет|нету|отсутству\w*|не\s+было)"
# nov16: the trailing silence marker may itself be markdown-decorated.  The
# wording that reached the operator from job f3e65383a735 on 2026-11-14:
#
#     [OUTPUT]
#     Вывод пустой, exit_code 0, строк `[SENT]` и `[ERR]` нет.
#
#     [**SILENT**]
#
# The bare-token tail failed to match `[**SILENT**]`, so `[SENT]` survived the
# strip, `_BARE_VERDICT_RE` found it, and the note was reclassified as a
# report and delivered.  Models wrap the token in `*`, `_`, backticks or
# markdown link brackets; allow any of those around the keyword.  The same
# tolerance is applied to the backticked verdict spellings in the series.
_MD_WRAP = r"(?:[\*_`~]*|\[[\*_`~]*)" 
_SILENT_TAIL = _MD_WRAP + r"(?:SILENT|ТИХО|МОЛЧУ)" + r"[\*_`~]*(?:\])?"
_STRIP_NEGATED_POST_RE = re.compile(
    _NEGATABLE + r"(?:" + _CONJ + _NEGATABLE + r")*"
    + r"\s*(?:строк\w*\s*)?" + _NEG_HEAD_POST
    + r"\s*\.?(?:\s*\[?" + _SILENT_TAIL + r")?\s*$",
    re.IGNORECASE,
)
_BARE_VERDICT_RE = re.compile(_NEGATABLE, re.IGNORECASE)

def _is_empty_output_note(text: str) -> bool:
    """True when the whole reply merely narrates that the tick produced nothing.

    Sits after every established marker rule, so a real ``[SILENT]`` is
    decided earlier; this only catches prose.  Capped at 400 characters: an
    empty-output note is a line or two, while a report that happens to mention
    an empty field among other findings is longer and stays delivered.
    """
    if len(text) > 400:
        return False
    if _BARE_VERDICT_RE.search(
        _STRIP_NEGATED_RE.sub(" ", _STRIP_NEGATED_POST_RE.sub(" ", text))
    ):
        return False
    return bool(_EMPTY_OUTPUT_WORDING_RE.search(text))


#: Max words a same-line note may carry and still count as "silence".
#: "No changes detected" (3), "тик без заявок" (3), "пусто, rc=0" (2) fit;
#: a real status sentence does not.
SILENT_PREFIX_NOTE_MAX_WORDS = 6

#: Verbs that mark a REPORT (the agent is doing/has done work), not a note
#: about absence.  A same-line tail carrying one of these is a delivered
#: message even when it follows the marker.
_SILENT_REPORT_VERBS = (
    "проверя", "запуска", "обрабатыва", "собира", "пишу", "дела", "нашёл",
    "нашел", "нашла", "обновля", "анализиру", "тестиру", "исправля",
    "checking", "running", "processing", "collecting", "writing", "found",
    "updating", "analyzing", "testing", "fixing", "working",
)


def _silent_prefix_note(remainder: str) -> bool:
    """True when text after a same-line ``[SILENT]`` is a note about ABSENCE.

    The distinction the prefix rule must make (nov12): "``[SILENT] No changes
    detected``" is the model explaining WHY it stayed silent and may be
    suppressed; "``[SILENT] проверяю заявки``" is the model reporting that it
    is actively working — suppressing that hides a live status line from the
    operator.  Length is the reliable signal (a note is a few words; a report
    is a sentence), with an explicit verb guard for the mid-length cases.
    """
    words = remainder.strip(" .!:;—-").split()
    if not words or len(words) > SILENT_PREFIX_NOTE_MAX_WORDS:
        return False
    low = remainder.lower()
    return not any(verb in low for verb in _SILENT_REPORT_VERBS)


def is_autonomous_silence_response(response: Any) -> bool:
    """Loose silence matcher for autonomous lanes (cron, webhook).

    Autonomous lanes instruct the agent to emit ``[SILENT]`` when a tick
    produced nothing worth a human's attention, and models reliably bracket
    the marker with a short note explaining why they stayed quiet.  Unlike
    :func:`is_intentional_silence_response` (the interactive-chat rule, which
    demands the response be EXACTLY a marker), this suppresses when a marker
    is the whole response, sits on its own first or last line, opens the
    response, or owns any bracketed segment of it (the documented
    ``[SILENT] No changes detected`` pattern and the nov04 wrappers above).
    A token buried mid-sentence in a genuine report is still delivered.

    Shares :data:`LIVE_GATEWAY_SILENT_MARKERS` so the interactive and
    autonomous marker sets can never drift apart.
    """
    if not isinstance(response, str):
        return False
    stripped = response.strip()
    if not stripped:
        return False

    # HANDOFF_PATCH_DEC26_END_WHOLE_RESPONSE_ONLY
    # "end of answer" decoration ("[END]", "END") is silence ONLY as the whole
    # response.  It must never reach the line/terminator rules below, where a
    # trailing "\n[END]" would fold an entire real report into silence.
    if _is_whole_response_only_marker(stripped):
        return True

    def _is_token(line: str) -> bool:
        return _is_silence_marker(line)

    # Whole response is exactly a token.
    if _is_token(stripped):
        return True
    # Marker on its own first or last line (leading/trailing note on a
    # separate line — e.g. "2 deals filtered\n\n[SILENT]").
    #
    # HANDOFF_PATCH_NOV12_SILENT_LINE_NOT_REPORT: same defect as the prefix
    # rule below, one line up.  "[SILENT]\nпроверяю заявки" put the marker on
    # a dedicated first line with a REAL report underneath, and the line rule
    # folded the whole thing as silence.  Silence-first is only silence when
    # the remaining lines read as a note about absence or as the mandated
    # trailer; a body of report text means the agent is reporting, and the
    # marker was a mis-emitted prefix.
    lines = [ln for ln in stripped.splitlines() if ln.strip()]
    if lines:
        if _is_token(lines[-1]):
            # Marker last: whatever precedes it is the note it explains.
            return True
        if _is_token(lines[0]):
            body = " ".join(lines[1:]).strip()
            if not body:
                return True
            if all(
                _TRAILER_LINE_RE.match(ln) or "ДАЛЬНЕЙШИЕ ШАГИ" in ln
                for ln in lines[1:]
            ):
                return True
            if _silent_prefix_note(body):
                return True
    # Bracketed sentinel used as a same-line prefix — the documented pattern
    # "``[SILENT] No changes detected``".  Restricted to the bracketed form so
    # a bare word like "Silent retry succeeded" is NOT swallowed.
    #
    # HANDOFF_PATCH_NOV12_SILENT_PREFIX_NOT_REPORT: the prefix rule accepted
    # ANY text after the marker, so a real status line — "[SILENT] проверяю
    # заявки", i.e. the model announcing it IS doing work — was folded as
    # silence and never delivered to the operator (verified 2026-11-12 on the
    # live filter).  Everything after the marker must therefore look like a
    # note about ABSENCE, not like a report: at most
    # SILENT_PREFIX_NOTE_MAX_WORDS words, and no report verbs.  The documented
    # "No changes detected" / "тик без заявок" notes still qualify; a sentence
    # about what the agent is doing does not.
    folded_prefix = _fold_silence_marker_script(stripped)
    if folded_prefix.startswith("[SILENT]"):
        remainder = stripped[len("[SILENT]"):].strip()
        if not remainder:
            return True
        if _silent_prefix_note(remainder):
            return True
    # nov04: the marker terminates the text or owns a dedicated line, but a
    # note on the same line or the ДАЛЬНЕЙШИЕ ШАГИ trailer follows it.
    if _silence_marker_terminates_message(stripped):
        return True
    # nov05: whole reply is a short bracketed token the marker set has not
    # seen yet ("[PROCESSOR]", "[СОН]", "[任务完成]").  Placed LAST so every
    # established rule keeps priority and diagnostics stay unambiguous.
    if _is_short_bracketed_only(stripped):
        return True
    # HANDOFF_PATCH_NOV07_EMPTY_OUTPUT_NORM
    if _is_empty_output_note(stripped):
        return True
    # HANDOFF_PATCH_DEC07_FORMATTING_ONLY
    if _FORMATTING_ONLY_RE.match(stripped):
        return True
    # HANDOFF_PATCH_DEC07_NARRATION_ONLY
    if _is_narration_fragment(stripped):
        return True
    return False


def is_intentional_silence_agent_result(agent_result: dict | None, response: Any) -> bool:
    """Silence markers suppress delivery only for successful agent turns."""
    if not isinstance(agent_result, dict):
        return False
    if agent_result.get("failed"):
        return False
    return is_intentional_silence_response(response)


def is_partial_silence_marker(text: Any) -> bool:
    """Return True while ``text`` could still resolve to a silence marker.

    The streaming path accumulates the reply delta-by-delta and must decide,
    before the whole response is known, whether to show what it has so far.
    A buffer whose canonical form is a non-empty *prefix* of a silence marker
    (e.g. ``"NO"`` on the way to ``"NO_REPLY"``, or an exact marker that has
    not yet been terminated by stream-end) is held back so a raw marker is
    never edited onto the screen and then belatedly retracted.

    Anything that has already diverged from every marker (ordinary prose) —
    and anything longer than the marker cap — returns False so normal
    streaming resumes immediately.  This is the streaming counterpart to
    :func:`is_intentional_silence_response`, sharing the same marker set and
    canonicalization so the two never drift.
    """
    if not isinstance(text, str):
        return False
    stripped = text.strip()
    if not stripped or len(stripped) > 64:
        return False
    for candidate in _canonical_silence_candidates(stripped):
        if candidate and any(marker.startswith(candidate) for marker in LIVE_GATEWAY_SILENT_MARKERS):
            return True
    # HANDOFF_PATCH_DEC26_END_WHOLE_RESPONSE_ONLY: a whole-response-only marker
    # must be held back too, otherwise the stream shows "[END" on screen and the
    # final whole-response suppression retracts it.
    for candidate in _canonical_silence_candidates(stripped):
        if candidate and any(marker.startswith(candidate) for marker in _WHOLE_RESPONSE_ONLY_MARKERS):
            return True
    # Russian-word form (fold-free) — a partial "[ТИХ" must also be held back.
    ru = _ru_silence_candidate(stripped)
    if ru and any(marker.startswith(ru) for marker in LIVE_GATEWAY_SILENT_MARKERS):
        return True
    return False


# ---------------------------------------------------------------------------
# HANDOFF_PATCH_SEP18_RAW_TOOLCALL_FILTER
#
# Raw tool-call text leaked into delivered chat messages: models without a
# native tool_calls channel (pool / bridged providers) emit the preamble prose
# and the call itself as CONTENT, so the streaming delivery path sent
# "preamble + bare JSON tool call" to the user as a chat message.  Strip the
# block together with the preamble that introduced it; when nothing
# user-visible remains, the send paths' existing empty-text guards suppress
# the message entirely.
# ---------------------------------------------------------------------------

# A tool call starts with a JSON object whose first key names the tool.
_RAW_TOOLCALL_START_RE = re.compile(
    r'\{\s*"(?:name|tool|function|tool_call|tool_calls)"\s*:', re.IGNORECASE
)

# Keys that make a JSON object a tool call rather than an arbitrary payload.
_RAW_TOOLCALL_ARG_KEYS = ('"arguments"', '"parameters"', '"args"', '"input"')

# Tagged variants some providers emit instead of structured calls.
_TOOLCALL_OPEN_TAG_RE = re.compile(
    r'<{1,2}\s*(?:tool_call|tool_calls|tool-call)\s*>{1,2}', re.IGNORECASE
)
_TOOLCALL_CLOSE_TAG_RE = re.compile(
    r'<{1,2}\s*/\s*(?:tool_call|tool_calls|tool-call)\s*>{1,2}', re.IGNORECASE
)


def _json_object_end(text: str, start: int) -> int | None:
    """Return the index just past the JSON object opening at ``start``.

    String-aware brace matcher: braces inside string literals and escaped
    quotes do not count.  Returns ``None`` when the object never closes —
    which is what a tool call looks like mid-stream, so callers treat that as
    "runs to the end of the buffer".
    """
    depth = 0
    in_string = False
    escaped = False
    for index in range(start, len(text)):
        char = text[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return index + 1
    return None


def _is_tool_call_payload(blob: str) -> bool:
    """True when ``blob`` carries tool arguments, i.e. it is a call not data."""
    lowered = blob.lower()
    return any(key in lowered for key in _RAW_TOOLCALL_ARG_KEYS)


def strip_raw_tool_call_preamble(text: str) -> str:
    """Drop a raw tool-call block and the preamble that introduced it.

    Returns whatever follows the block — usually nothing, in which case the
    caller's empty-text guard suppresses the message.  Text that is neither a
    tool call nor attached to one is returned unchanged, so ordinary prose and
    code samples survive.
    """
    if not text or ("{" not in text and "<" not in text):
        return text

    cut: int | None = None

    tagged = _TOOLCALL_OPEN_TAG_RE.search(text)
    if tagged:
        closing = _TOOLCALL_CLOSE_TAG_RE.search(text, tagged.end())
        cut = closing.end() if closing else len(text)

    if cut is None:
        for match in _RAW_TOOLCALL_START_RE.finditer(text):
            end = _json_object_end(text, match.start())
            blob = text[match.start():end] if end is not None else text[match.start():]
            if not _is_tool_call_payload(blob):
                continue
            # Unterminated object == still streaming: hold the whole tail back.
            cut = end if end is not None else len(text)
            break

    if cut is None:
        return text

    # Consume the closing fence of a ```json-wrapped call so the stripped
    # message does not begin with a dangling fence marker.
    tail = text[cut:]
    if text[:cut].count("```") % 2 == 1:
        fence_at = len(tail) - len(tail.lstrip())
        if tail[fence_at:].startswith("```"):
            line_end = tail.find("\n", fence_at)
            cut += len(tail) if line_end == -1 else line_end + 1

    return text[cut:].strip()


# ---------------------------------------------------------------------------
# HANDOFF_PATCH_OCT14_RU_SILENT_SYNONYMS
#
# 2026-10-14 23:30 MSK: cron job `fl-ru-project-monitor` (971f4658e2d3) delivered
# a bare `[ТИХО]` to the user's Telegram DM instead of suppressing the tick.
# The prompt already forbade translating the sentinel, but the pooled model
# translated it anyway (third such translation: [ЗАТИШЬЕ] aug17, [静默] sep22,
# now [ТИХО]).
#
# Root cause: `_fold_silence_marker_script` is a PER-LETTER Cyrillic->Latin
# transliteration table meant for look-alike spellings of the ASCII sentinel
# ([СИЛЕНТ] -> [SILENT]).  A genuine Russian WORD has no look-alike mapping:
# "ТИХО" folds to "TIHO" (and "НЕТ ОТВЕТА" to "NET OTVETA"), which never equals
# any marker, so the response was delivered.
#
# Fix: add the real Russian silence words to LIVE_GATEWAY_SILENT_MARKERS and
# match them FOLD-FREE via `_ru_silence_candidate` / `_is_silence_marker`
# before falling back to the script-fold path.  Safe because a marker must be
# the WHOLE response (or one whole line) and the 64-char cap rejects real prose
# that merely contains the word.
#
# protected by: server-config/cron/check-bundled-patches.sh
# backup generation: gateway_response_filters.py.oct14-ru-silent-synonyms
# test: tests/gateway/test_response_filters.py::test_russian_translated_silence_marker_is_suppressed
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# HANDOFF_PATCH_DEC13_DEGENERATE_OUTPUT
#
# 2026-12-13: a pooled model (ernie-5.5-flash-preview:free, crowllm.com)
# returned HTTP 200 with an 8 KB body dominated by one repeated token
# ("(Fact.)" x421, plus zh/ru fragments). The gateway delivered it to Telegram
# verbatim and the turn counted as a successful answer. This detector runs at
# the chat boundary: degenerate repetition is infrastructure failure, not prose.
# Thresholds are deliberately conservative (>=600 chars, >=25 repeats and
# >=25% of the body) so a legitimate report that quotes a phrase a few times is
# never suppressed.
# ---------------------------------------------------------------------------
_DEGEN_BRACKET_TOKEN_RE = re.compile(r"\(([A-Za-z\u0400-\u04FF .\-]{2,24})\)")

# dec13: script-mixing garbage detector (CJK answer to a non-CJK task).
_CJK_CHAR_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
_CYRILLIC_CHAR_RE = re.compile(r"[\u0400-\u04FF]")

# dec13: what the gateway substitutes for a suppressed garbage answer. The
# queue must recognise this notice: it is a warning to the user, NOT a reply
# that fulfils the task.
DEGENERATE_REPLY_PREFIX = "⚠️ Модель вернула нечитаемый ответ"


def is_degenerate_reply_notice(text: Any) -> bool:
    """True when ``text`` is the gateway's own garbage-suppression notice."""
    return str(text or "").strip().startswith(DEGENERATE_REPLY_PREFIX)


def is_degenerate_model_output(text: Any, *, min_len: int = 600, user_text: Any = None) -> bool:
    """True when a long response is dominated by a repeated short token/ngram.

    HANDOFF_PATCH_DEC13_CJK_GARBAGE: live dec13 07:33:56 — key 991334
    (ernie-5.5-flash-preview:free, crowllm.com) answered a Russian task with
    10 333 chars of mixed Chinese/Russian word salad (1186 CJK, «明白了…
    确定是否触发ный提示»). No repeated token, no low uniq ratio: the n-gram
    detector is blind to it. Script mixing is the signal.
    """
    body = str(text or "").strip()
    if len(body) < min_len:
        return False

    # HANDOFF_PATCH_DEC13_CJK_GARBAGE: a long answer written in a script the
    # user did not use is garbage, not prose. 40+ CJK chars at >=7% of the body
    # with no CJK in the prompt; or heavy mixing of CJK with Cyrillic (the
    # signature of a broken backend, not a translation). CJK carries no spaces,
    # so this test must run BEFORE the word-count gate below.
    _cjk = len(_CJK_CHAR_RE.findall(body))
    _prompt_cjk = bool(_CJK_CHAR_RE.search(str(user_text or "")))
    if _cjk >= 40 and not _prompt_cjk:
        if _cjk / len(body) >= 0.07:
            return True
        _cyr = len(_CYRILLIC_CHAR_RE.findall(body))
        if _cyr >= 40 and _cjk / len(body) >= 0.03:
            return True

    words = re.findall(r"\S+", body)
    if len(words) < 80:
        return False

    from collections import Counter

    tokens = _DEGEN_BRACKET_TOKEN_RE.findall(body)
    if tokens:
        token, count = Counter(tokens).most_common(1)[0]
        occupied = count * (len(token) + 2)
        if count >= 25 and occupied / len(body) >= 0.25:
            return True

    norm = [w.lower() for w in words]
    # HANDOFF_PATCH_DEC13_MARKDOWN_NOT_MUSOR: markdown-разметка — не «повтор
    # служебных токенов». Живой ответ 3351 симв. (606 слов) содержал 87×
    # «* * * *» (разделители таблиц) и 60× «` ` ` `» (code fences); 4-грамма
    # набирала 57% текста, и нормальный технический отчёт уходил в заглушку
    # «модель вернула нечитаемый ответ». Считаем повторы только по словам,
    # в которых есть буква или цифра.
    norm_words = [w for w in norm if re.search(r"[0-9a-zа-яё]", w)]
    if len(norm_words) >= 120:
        quads = Counter(tuple(norm_words[i:i + 4]) for i in range(len(norm_words) - 3))
        if quads:
            _phrase, count = quads.most_common(1)[0]
            if count >= 20 and (count * 4) / len(norm_words) >= 0.25:
                return True

    uniq = len(set(norm))
    if len(norm) >= 400 and uniq / len(norm) < 0.06:
        return True
    return False
