"""DEC16: ответ из очереди цитирует СВОЁ сообщение, а не соседнее.

Живой регресс (16.12): элемент простоял в FIFO ~67 минут. При флаше
`_queued_first_reply_anchor(event_message_id, queue_anchor)` отдавал
`event_message_id` — session-level id, который к этому моменту указывал на
БОЛЕЕ НОВОЕ входящее, — и бабл старой задачи приклеивался к чужому вопросу.
Аудит: `requested=204386 ... send_enter(meta_reply=204393)`.

Контракт нового хелпера: `user_reply_to` → `queue_anchor` → `None`.
Третьего источника нет: лучше отправить без цитаты, чем подписать ответ
чужой задачей.
"""

import inspect

from gateway.run import _queued_item_reply_anchor


def test_item_anchor_wins_over_neighbour_message():
    """Старый элемент (204386) не переклеивается на новое сообщение (204393)."""
    assert _queued_item_reply_anchor("204386") == "204386"


def test_missing_item_anchor_means_no_quote():
    """Нет anchor'а у элемента — уходит без цитаты, а не под соседний вопрос."""
    assert _queued_item_reply_anchor(None) is None


def test_user_explicit_reply_wins():
    """Явный reply пользователя сильнее anchor'а очереди (DEC11_USER_REPLY_WINS)."""
    assert _queued_item_reply_anchor("204386", "204399") == "204399"


def test_wiring_queued_delivery_uses_item_anchor():
    """Проводка: в точке флаша вызывается хелпер элемента, а не сессионный."""
    import gateway.run as run_module

    source = inspect.getsource(run_module)
    assert "HANDOFF_PATCH_DEC16_QUEUED_ITEM_ANCHOR" in source
    # JAN01: результат хелпера кладётся в _first_own_anchor (без pending-fallback).
    assert "_first_own_anchor = _queued_item_reply_anchor(" in source
    assert "reply_to_message_id=_first_own_anchor" in source
    # Сессионный приоритет в этой ветке больше не используется.
    idx = source.index("_first_own_anchor = _queued_item_reply_anchor(")
    window = source[max(0, idx - 900):idx]
    assert "_queued_first_reply_anchor(" not in window
