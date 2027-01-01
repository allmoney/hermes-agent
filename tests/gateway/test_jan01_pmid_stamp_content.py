"""jan01: JAN01_PMID_STAMP_CONTENT — штамп pmid матчится по content и ретраится.

Живой случай 01.01: `stamp_platform_message_id(session, mid, None)` брал самую
свежую user-строку с NULL pmid — а строка ЭТОГО хода агентом ещё не записана
(agent_persisted=True), поэтому mid=223267 уехал на строку 12:00, а строка
12:09 («найди мне самые дешевые билеты…») осталась с NULL. Реконсилер по
pm-якорю такой ход не закрывает → элемент спула висит pending.

Контракт: вызов идёт с content (persist_user_message/message_text) и
повторяется, пока строка не появится.
"""
from __future__ import annotations

import inspect

from gateway.run import GatewayRunner


def test_stamp_passes_content_and_retries():
    src = inspect.getsource(GatewayRunner._handle_message_with_agent)
    assert "JAN01_PMID_STAMP_CONTENT" in src
    idx = src.index("JAN01_PMID_STAMP_CONTENT")
    tail = src[idx:idx + 2000]
    assert "stamp_platform_message_id(" in tail
    assert "_stamp_content" in tail
    assert "for _attempt in range(5)" in tail
    assert "await asyncio.sleep(0.2)" in tail


def test_stamp_content_is_not_none_literal():
    """Регресс-замок: третьим аргументом не должен снова стать None."""
    src = inspect.getsource(GatewayRunner._handle_message_with_agent)
    idx = src.index("JAN01_PMID_STAMP_CONTENT")
    tail = src[idx:idx + 2000]
    call = tail[tail.index("stamp_platform_message_id("):]
    call = call[:call.index(")")]
    assert "None" not in call.split(",")[-1], "content снова None — pmid уедет на чужую строку"
