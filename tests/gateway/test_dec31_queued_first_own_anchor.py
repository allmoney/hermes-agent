"""DEC31: первый ответ завершившегося хода цитирует СВОЮ задачу, а не следующую.

Живой случай 01.01 (чат 210540672): ход обслуживал «поправь всё» (223218),
в очереди уже стоял следующий элемент — «цитируешь не ту задачу…» (223225).
В точке флаша `_queued_delivery_args(pending_event, ...)` отдавал anchor
СЛЕДУЮЩЕГО элемента, и ответ на 223218 ушёл с цитатой 223225:

    {"kind":"request","requested":"223225",
     "origin":"queued_first(queue_id='1f7d3f2d…',anchor='223225',event_mid='223225')"}

Контракт: anchor первого ответа — `event_message_id` (сообщение, которое
обслуживал завершившийся ход); pending anchor — только fallback, когда своего
нет. `_queued_item_reply_anchor` по-прежнему решает приоритет user_reply_to.
"""

import inspect

from gateway.run import _queued_item_reply_anchor


def test_own_anchor_wins_over_next_item():
    """Ответ на 223218 цитирует 223218, даже если в очереди уже 223225."""
    assert _queued_item_reply_anchor("223218") == "223218"


def test_explicit_user_reply_still_wins():
    assert _queued_item_reply_anchor("223218", "223300") == "223300"


def test_no_anchor_means_no_quote():
    assert _queued_item_reply_anchor(None) is None


def test_wiring_prefers_completed_turn_anchor():
    """Проводка: в точке флаша первым идёт event_message_id (JAN01: без pending-fallback)."""
    import gateway.run as run_module

    source = inspect.getsource(run_module)
    assert "DEC31_QUEUED_FIRST_OWN_ANCHOR" in source
    assert "JAN01_NO_NEIGHBOUR_ANCHOR" in source
    # Свой anchor хода — единственный источник; anchor следующего элемента
    # очереди в выборе цитаты не участвует (см. test_jan01_no_neighbour_anchor).
    assert "_first_own_anchor = _queued_item_reply_anchor(" in source
    assert source.count("reply_to_message_id=_first_own_anchor") >= 2
