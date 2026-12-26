"""DEC11_QUEUE_SPOOL_AFTER_TURN: спул — источник истины, in-memory FIFO — проекция.

Регресс (dec11): четыре `/q`-задачи лёгли в `queued_prompts.json` в 08:10–08:29,
in-memory проекция умерла вместе с invalidated run generation (stale-holder
lease break, #64934), и до рестарта гейтвея их никто не подхватывал — в audit
у всех четырёх было только `enqueued`.

Правка: сузить `restore_into_runner` до одной сессии, чтобы пост-турн дренаж
мог поднять голову FIFO из спула, не обходя остальные сессии.
"""

import json

import gateway.queued_prompt_spool as spool


def _item(item_id, session_key, text):
    return {
        "id": item_id,
        "session_key": session_key,
        "text": text,
        "source": {
            "platform": "telegram",
            "chat_id": "210540672",
            "chat_type": "dm",
            "user_id": "1",
            "thread_id": None,
            "message_id": "200600",
        },
        "metadata": {"queue_id": item_id},
        "created_at": 1796976600.0,
        "platform_message_id": "200600",
    }


def _isolate(tmp_path, items):
    p = tmp_path / "queued_prompts.json"
    p.write_text(json.dumps(items), encoding="utf-8")
    spool._path = lambda: p
    spool._started.clear()
    return p


class _Adapter:
    def __init__(self):
        self._pending_messages = {}


class _Runner:
    def __init__(self):
        self.session_store = None
        self.enqueued = []
        self.adapter = _Adapter()

    def _adapter_for_source(self, source):
        return self.adapter

    def _enqueue_fifo(self, session_key, event, adapter):
        self.enqueued.append((session_key, event, adapter))
        slot = adapter._pending_messages
        slot[session_key] = event


def test_restore_is_scoped_to_one_session(tmp_path):
    """Спорная сессия восстанавливается, соседняя не трогается."""
    _isolate(
        tmp_path,
        [
            _item("a" * 32, "agent:main:telegram:dm:1", "чужая задача"),
            _item("b" * 32, "agent:main:telegram:dm:2", "наша задача"),
        ],
    )
    runner = _Runner()
    restored = spool.restore_into_runner(runner, session_key="agent:main:telegram:dm:2")
    assert restored == 1
    assert list(runner.adapter._pending_messages) == ["agent:main:telegram:dm:2"]
    assert [e[0] for e in runner.enqueued] == ["agent:main:telegram:dm:2"]


def test_spool_only_head_is_recovered_after_projection_loss(tmp_path):
    """Элемент есть только в спуле → restore поднимает его в слот."""
    _isolate(tmp_path, [_item("c" * 32, "agent:main:telegram:dm:3", "потерянная задача")])
    runner = _Runner()
    assert runner.adapter._pending_messages == {}
    restored = spool.restore_session_into_runner(runner, "agent:main:telegram:dm:3")
    assert restored == 1
    event = runner.adapter._pending_messages["agent:main:telegram:dm:3"]
    assert event.text == "потерянная задача"
    assert event.metadata["queue_id"] == "c" * 32


def test_second_restore_does_not_duplicate(tmp_path):
    """Повторный restore идемпотентен: элемент не попадает в очередь дважды."""
    _isolate(tmp_path, [_item("d" * 32, "agent:main:telegram:dm:4", "задача")])
    runner = _Runner()
    assert spool.restore_session_into_runner(runner, "agent:main:telegram:dm:4") == 1
    assert spool.restore_session_into_runner(runner, "agent:main:telegram:dm:4") == 0
    assert len(runner.enqueued) == 1


def test_unrelated_session_returns_zero(tmp_path):
    """Нет элементов этой сессии → restore ничего не делает."""
    _isolate(tmp_path, [_item("e" * 32, "agent:main:telegram:dm:5", "задача")])
    runner = _Runner()
    assert spool.restore_session_into_runner(runner, "agent:main:telegram:dm:9") == 0
    assert runner.enqueued == []
