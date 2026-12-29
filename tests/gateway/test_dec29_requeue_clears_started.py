"""dec29: ``requeue_items`` возвращал элемент в ledger с durable-меткой «начата».

Замер 28.12 21:5x UTC по `queued_prompts.json`: 164 записи — 46 served, 135 с
`metadata.queue_started_at`, 12 pending.  У 106 «начатых» последнее событие в
audit — `started`, ни одного `requeued_after_failure`: `clear_started` для них
не вызывался ни разу.  При этом метки ставились волнами в момент рестарта
(carry_over_requeue / restore_into_runner звали mark_started в цикле по пачке),
а `requeue_items` (возврат слайса в ledger при carry-over) метку не снимал:
52 случая `carried_back` поверх `started`.

Контракт: элемент, вернувшийся в ledger, — не «в работе»; `queue_started_at`
снимается там же, где запись возвращается в очередь, иначе панель /q рисует 🔒
у задач, которые просто ждут, а janitor (`DEC17_SPOOL_STARTED_GUARD`) считает
их занятыми и не убирает.

Маркер: DEC29_REQUEUE_CLEARS_STARTED.
"""

import time

import pytest

from gateway import queued_prompt_spool as spool


SESSION_KEY = "agent:main:telegram:dm:210540672"


@pytest.fixture()
def ledger(tmp_path, monkeypatch):
    monkeypatch.setattr(spool, "_path", lambda: tmp_path / "queued_prompts.json")
    return tmp_path


def _src(message_id=1):
    return {"platform": "telegram", "chat_id": "210540672", "message_id": str(message_id)}


def test_requeue_items_drops_ghost_started_mark(ledger):
    item_id = spool.enqueue(session_key=SESSION_KEY, text="задача в работе", source=_src())
    assert spool.mark_dispatched(item_id) is True
    assert spool._read()[0]["metadata"].get("queue_started_at")

    moved = spool.take_session(SESSION_KEY)
    assert len(moved) == 1
    # take_session отдаёт слайс наружу; requeue возвращает его в ledger
    assert spool.requeue_items(moved) == 1

    left = spool._read()[0]
    assert "queue_started_at" not in (left.get("metadata") or {}), \
        "вернувшийся в очередь элемент не должен оставаться «начатым»"
    assert left["metadata"].get("requeued_at"), "факт возврата в очередь должен быть виден"


def test_requeue_items_keeps_other_metadata(ledger):
    item_id = spool.enqueue(session_key=SESSION_KEY, text="задача с якорем", source=_src(77))
    spool.mark_dispatched(item_id)
    moved = spool.take_session(SESSION_KEY)
    spool.requeue_items(moved)

    md = spool._read()[0]["metadata"]
    assert md.get("queue_reply_anchor"), "якорь ответа не должен потеряться"
    assert md.get("queue_id") == item_id or md.get("queue_id") is None


def test_requeue_items_does_not_treat_requeue_as_retry(ledger):
    item_id = spool.enqueue(session_key=SESSION_KEY, text="задача без retry", source=_src(2))
    spool.mark_dispatched(item_id)
    moved = spool.take_session(SESSION_KEY)
    spool.requeue_items(moved)

    md = spool._read()[0]["metadata"]
    assert int(md.get("requeue_count") or 0) == 0, \
        "carry-over — не провал хода, reset-счётчик retry не растёт"


def test_requeue_items_without_started_mark_is_unchanged(ledger):
    item_id = spool.enqueue(session_key=SESSION_KEY, text="просто ждёт", source=_src(3))
    moved = spool.take_session(SESSION_KEY)
    assert spool.requeue_items(moved) == 1
    left = spool._read()[0]
    assert left["id"] == item_id
    assert "queue_started_at" not in (left.get("metadata") or {})
