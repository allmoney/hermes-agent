"""dec13: мусорный ответ не доставляется и не закрывает задачу в /q.

HANDOFF_PATCH_DEC13_CJK_GARBAGE: живой случай — 13 дек 07:33:56 UTC ключ
991334 (ernie-5.5-flash-preview:free,
crowllm.com) ответил на русскую задачу 10 333 символами китайско-русской
каши с HTTP 200. Старый детектор (повтор токена / низкое разнообразие) слеп
к такому тексту: там нет повторов, лексика разнообразна.
"""

import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from gateway.response_filters import (  # noqa: E402
    DEGENERATE_REPLY_PREFIX,
    is_degenerate_model_output,
    is_degenerate_reply_notice,
)

GARBAGE = (
    "明白了。`fb-daily-scan` 的 `[END]` 是正常的 job footer，不等于报错或断路。"
    "我继续检查近期经验中的下沉缩写项，确定是否触发ный提示已生效。同时，需要补充具体的"
    "集群容错动作是否按配置执行。在此基础上，我们把任务优先级和经验下沉项合并，按当前"
    "（12:00）规则安排任务时分与下一线执行策略。"
) * 6

PROSE = (
    "Проверил живым замером. Очередь держит семь элементов, пять из них вернулись "
    "после переоткрытия. Спул пишет журнал в outcomes.jsonl, каждый serve имеет "
    "причину и идентификатор сессии. Патч ядра активируется рестартом шлюза, "
    "поэтому проверка будет после перезапуска процесса."
) * 6


def test_cjk_garbage_detected():
    assert len(GARBAGE) > 600
    assert is_degenerate_model_output(GARBAGE) is True


def test_prose_not_flagged():
    assert is_degenerate_model_output(PROSE) is False


def test_chinese_prompt_does_not_poison_translation():
    """Перевод на китайский по китайскому промпту — легитимный ответ."""
    short = "这是翻译结果。" * 20
    assert is_degenerate_model_output(short) is False


def test_reply_notice_recognised():
    assert is_degenerate_reply_notice(DEGENERATE_REPLY_PREFIX + " (xx).") is True
    assert is_degenerate_reply_notice("Обычный ответ модели") is False


def _db_with(tmp_path, user_text, answer):
    from hermes_state import SessionDB

    st = SessionDB(db_path=tmp_path / "s.db")
    st.create_session("s1", source="cli")
    st.append_message("s1", "user", user_text, timestamp=100.0)
    st.append_message("s1", "assistant", answer, finish_reason="stop", timestamp=110.0)
    return st


def test_markdown_rules_are_not_garbage():
    """HANDOFF_PATCH_DEC13_MARKDOWN_NOT_MUSOR: `***` и ``` — разметка, не мусор.

    Живой ответ 13.12 (msg 4982369, 3351 симв.): 87× «* * * *» и 60× «` ` ` `»
    давали 57% текста в одной 4-грамме — нормальный отчёт уходил в заглушку.
    """
    words = ("проверил сканер очередь ключи пул ответ метрика версия страница "
             "сборщик записал строку обновил таблицу увидел ошибку починил "
             "модуль тест прогон результат зелёный отчёт вывод замер живой").split()
    body = ("Отчёт по сканеру\n\n| a | b |\n| --- | --- |\n" + "***\n" * 40
            + "```\ncode line\n```\n" * 20
            + " ".join(f"{words[i % len(words)]}{i}" for i in range(120)))
    assert len(body) > 600
    assert is_degenerate_model_output(body) is False


def test_repeated_service_token_still_garbage():
    """Bracket-повтор (421× «(Fact.)») остаётся мусором — ветка не задета."""
    body = "Ответ модели: " + "(Fact.) " * 421
    assert is_degenerate_model_output(body) is True


def test_answer_for_user_text_returns_body(tmp_path):
    st = _db_with(tmp_path, "задача", GARBAGE)
    assert st.answer_for_user_text("s1", "задача") == GARBAGE
    assert st.answer_for_user_text("s1", "другая задача") is None
    st.close()


def test_answer_for_user_text_none_when_interleaved(tmp_path):
    """Между вопросом и ответом лёг новый user — это не ответ на вопрос."""
    st = _db_with(tmp_path, "задача", PROSE)
    st.append_message("s1", "user", "другое", timestamp=105.0)
    assert st.answer_for_user_text("s1", "задача") is None
    st.close()
