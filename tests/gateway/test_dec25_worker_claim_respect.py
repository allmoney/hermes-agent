"""DEC25_WORKER_CLAIM_RESPECT: гейтвей уступает элементы, захваченные воркером.

Зачем. Воркер q-worker.py и шлюз читают один спул. Если шлюз при
восстановлении подхватит запись, которую воркер уже исполняет, задача
выполнится дважды. Проверяем: свежий захват — уступить, протухший — забрать,
без захвата — забрать.
"""
import json
import time

from gateway import queued_prompt_spool as spool

_SK = "agent:main:telegram:dm:1"


def _item(iid, meta=None):
    return {
        "id": iid,
        "text": "задача " + iid,
        "source": {
            "platform": "telegram",
            "chat_id": "210540672",
            "chat_type": "dm",
            "user_id": "1",
            "thread_id": None,
            "message_id": "200600",
        },
        "platform_message_id": "200600",
        "session_key": _SK,
        "created_at": 1796976600.0,
        "metadata": meta or {},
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
        adapter._pending_messages[session_key] = event


def test_fresh_worker_claim_is_respected(tmp_path):
    """Свежий захват воркера: шлюз запись не берёт (иначе дубль)."""
    _isolate(tmp_path, [_item("a" * 32, {"claimed_by": "w1", "claimed_at": time.time()})])
    assert spool.restore_into_runner(_Runner()) == 0


def test_stale_worker_claim_is_taken(tmp_path):
    """Протухший захват: упавший воркер не блокирует запись навсегда."""
    meta = {"claimed_by": "w1", "claimed_at": time.time() - 99999}
    _isolate(tmp_path, [_item("b" * 32, meta)])
    assert spool.restore_into_runner(_Runner()) == 1


def test_item_without_claim_is_taken(tmp_path):
    """Обычная запись восстанавливается как раньше."""
    _isolate(tmp_path, [_item("c" * 32)])
    assert spool.restore_into_runner(_Runner()) == 1
