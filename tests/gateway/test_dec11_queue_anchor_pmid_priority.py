"""DEC11: anchor элемента очереди берётся от ЕГО сообщения, а не от сессии.

Регресс (dec11 00:32): два сообщения пришли почти одновременно; ответ на
первое ушёл цитатой под соседнюю задачу. Причина — `enqueue()` при отсутствии
`queue_reply_anchor` брал anchor из `source["message_id"]`, а это
session-level delivery state: к моменту записи оно уже могло указывать на
более новое входящее. `platform_message_id` — id именно этого события, он и
должен побеждать.
"""

import json

import gateway.queued_prompt_spool as spool


def _isolate(tmp_path, items=None):
    p = tmp_path / "queued_prompts.json"
    p.write_text(json.dumps(items or []), encoding="utf-8")
    spool._path = lambda: p
    spool._started.clear()
    return p


def _source(message_id):
    return {
        "platform": "telegram",
        "chat_id": "210540672",
        "chat_type": "dm",
        "user_id": "1",
        "thread_id": None,
        "message_id": message_id,
    }


def test_enqueue_anchor_prefers_platform_message_id(tmp_path):
    p = _isolate(tmp_path)
    spool.enqueue(
        session_key="agent:main:telegram:dm:210540672",
        text="task",
        source=_source("200391"),
        metadata={},
        platform_message_id="200374",
    )
    items = json.loads(p.read_text(encoding="utf-8"))
    assert items[0]["metadata"]["queue_reply_anchor"] == "200374"


def test_enqueue_anchor_falls_back_to_source_message_id(tmp_path):
    p = _isolate(tmp_path)
    spool.enqueue(
        session_key="agent:main:telegram:dm:210540672",
        text="task",
        source=_source("200391"),
        metadata={},
    )
    items = json.loads(p.read_text(encoding="utf-8"))
    assert items[0]["metadata"]["queue_reply_anchor"] == "200391"


def test_enqueue_does_not_overwrite_explicit_anchor(tmp_path):
    p = _isolate(tmp_path)
    spool.enqueue(
        session_key="agent:main:telegram:dm:210540672",
        text="task",
        source=_source("200391"),
        metadata={"queue_reply_anchor": "200300"},
        platform_message_id="200374",
    )
    items = json.loads(p.read_text(encoding="utf-8"))
    assert items[0]["metadata"]["queue_reply_anchor"] == "200300"


def test_backfill_prefers_item_platform_message_id(tmp_path):
    p = _isolate(
        tmp_path,
        [
            {
                "id": "legacy1",
                "session_key": "agent:main:telegram:dm:210540672",
                "text": "task",
                "source": _source("200391"),
                "metadata": {},
                "created_at": 0,
                "platform_message_id": "200374",
            }
        ],
    )
    assert spool.backfill_reply_anchors() == 1
    items = json.loads(p.read_text(encoding="utf-8"))
    assert items[0]["metadata"]["queue_reply_anchor"] == "200374"
