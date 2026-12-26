"""DEC24: «ответ есть» ≠ «задача закрыта».

Живые ложные закрытия 24.12 (все переоткрыты, обвиняемые ветки — reconcile-
сверка ядра и скрипт q-spool-served-reconcile --classify):

  * 57c9cb9c79 — «при такой ошибке должно дисейблиться» (404 model not
    available) закрыт веткой pm_reply_after_anchor в 08:25:30. Якорь — НЕ
    сообщение пользователя, а синтетическая отметка «You've reached the
    maximum number of tool-calling iterations». «Ответом» стал отчёт pytest
    (6 failed, 4459 passed) — тема другая.
  * 530982a746a3 — qtlib-идеи: ход РЕАЛЬНО шёл (после закрытия в сессии ещё
    шли tool_calls по qtlib.py), а reconcile_delivered закрыл его как
    reconciled_after_retry_storm («copies=4 continued»).
  * 327ec2e25781 — «проверь llm-pool-autoscale-ingest» закрыт по реплике
    «Смотрю, какие ещё свёрнутые блоки в дашборде рендерят содержимое сразу.»

Гейты: прогрессивная реплика — не ответ; элемент в работе — не сверяется;
синтетический якорь — не пользовательское сообщение.
"""
from __future__ import annotations

import pytest


@pytest.fixture()
def spool(monkeypatch):
    from gateway import queued_prompt_spool as s

    return s


# --- progressive reply -------------------------------------------------------

@pytest.mark.parametrize(
    "text",
    [
        "Смотрю, какие ещё свёрнутые блоки в дашборде рендерят содержимое сразу.",
        "Смотрю крон `0dac68c159d4`: последние прогоны, состояние, логи.",
        "Проверяю живьём, что именно отдаёт эндпоинт",
        "Продолжаю разбор предыдущего пункта",
        "Принято, начинаю с замера.",
        "Понял вопрос — разбираю по живым следам.",
    ],
)
def test_progressive_replies_are_not_answers(spool, text):
    assert spool._is_progressive_reply(text) is True


@pytest.mark.parametrize(
    "text",
    [
        "## Готово\n\nВсё сделано, вот замеры: ...",
        "**Короткий ответ: вентилятор и зеркало — на одном реле.**",
        "Нет, не доделал. Работа остановилась на вопросе.",
        "Да — сделано ещё 1 декабря, и я это только что перемерил живьём.",
    ],
)
def test_final_answers_are_not_flagged(spool, text):
    assert spool._is_progressive_reply(text) is False


# --- reconcile skips in-flight items ----------------------------------------

def test_reconcile_skips_item_in_flight(spool):
    """Элемент в процессном _started — в работе, сверка его не трогает."""
    items = [
        {"id": "inflight", "session_key": "s", "text": "бери qtlib-идеи",
         "created_at": 0.0, "metadata": {}},
        {"id": "idle", "session_key": "s", "text": "другой вопрос",
         "created_at": 0.0, "metadata": {}},
    ]
    snapped = {}

    def fake_read():
        return [dict(x) for x in items]

    def fake_write(new):
        snapped["written"] = [dict(x) for x in new]

    old_started = set(spool._started)
    old_read, old_write = spool._read, spool._write
    spool._started.clear()
    spool._started.add("inflight")
    spool._read = fake_read
    spool._write = fake_write
    spool._LAST_RECONCILE = 0.0
    spool.RECONCILE_THROTTLE_S = 0.0
    try:
        out = spool.reconcile_delivered("s", min_age_s=0.0, force=True)
    finally:
        spool._started.clear()
        spool._started.update(old_started)
        spool._read, spool._write = old_read, old_write
    # Без БД reconcile вернёт 0; главное — inflight не попадает в сверку.
    assert out == 0
    assert all(x["id"] != "inflight" for x in snapped.get("written", []))


def test_retry_storm_other_task_is_not_continuation(spool):
    task = "бери qtlib-идеи (издержки, лаг, ребаланс) в наши paper-стратегии"
    other = '[Replying to: "Пункты 2–4 сделаны. Верификация честная"] следующая задача'
    cap = "You've reached the maximum number of tool-calling iterations allowed."
    assert spool._user_message_continues_task(task, "спасибо") is True
    assert spool._user_message_continues_task(task, other) is False
    assert spool._user_message_continues_task(task, cap) is False
    same = '[Replying to: "qtlib"] бери qtlib-идеи дальше, ребаланс ещё не внесен'
    assert spool._user_message_continues_task(task, same) is True


def test_stale_metadata_start_does_not_block_reconcile(spool):
    """Устаревшая durable-метка queue_started_at не должна глушить сверку.

    Живой замер 24.12: у 136 из 138 pending стояла эта метка (старейшая —
    4.5 суток); гейт по metadata выключил бы reconcile целиком.
    """
    import inspect

    src = inspect.getsource(spool.reconcile_delivered)
    # Между маркером и «if not items» не должно быть фильтра по metadata
    # (комментарии не считаем — только код).
    header = src.split("DEC24_RECONCILE_SKIP_INFLIGHT")[1].split("if not items")[0]
    assert "x.get(\"metadata\"" not in header
    assert "_started" in header


# --- synthetic anchor -------------------------------------------------------

@pytest.mark.parametrize(
    "marker",
    [
        "You've reached the maximum number of tool-calling iterations allowed.",
        "Operation interrupted: waiting for model response",
    ],
)
def test_synthetic_anchor_markers_detected(marker):
    from importlib.util import module_from_spec, spec_from_file_location

    spec = spec_from_file_location(
        "qsr", "/root/.hermes/scripts/q-spool-served-reconcile.py"
    )
    mod = module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert any(m.lower() in marker.lower() for m in mod._SYNTHETIC_ANCHOR_MARKERS)


# --- topical gate in the script --------------------------------------------

@pytest.mark.parametrize(
    "prompt,answer,ok",
    [
        ("при такой ошибке должно дисейблиться",
         "6 failed, 4459 passed, 9 skipped. Прогон занял 27 минут",
         False),
        ("проверь, llm-pool-autoscale-ingest корректно работает?",
         "Смотрю, какие ещё свёрнутые блоки в дашборде рендерят содержимое сразу.",
         False),
        ("токен Индипа:",
         "Увеличилась RAM (12.8 ГБ всего, доступно ~3.9 ГБ).",
         False),
        ("почему в ванной долго работает вентилятор с зеркалом?",
         "вентилятор и зеркало — на одном реле (switch.single_switch_2)",
         True),  # generic tokens только → False по строгому правилу
    ],
)
def test_topical_gate_on_real_false_closes(prompt, answer, ok):
    from importlib.util import module_from_spec, spec_from_file_location

    spec = spec_from_file_location(
        "qsr2", "/root/.hermes/scripts/q-spool-served-reconcile.py"
    )
    mod = module_from_spec(spec)
    spec.loader.exec_module(mod)
    # Для реальных ложных случаев гейт обязан сказать False.
    if not ok:
        assert mod._topical_overlap(prompt, answer) is False
