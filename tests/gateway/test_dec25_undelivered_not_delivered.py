"""DEC25_UNDELIVERED_NOT_DELIVERED: «ответ есть» != «ответ дошёл».

Живой дефект 25.12 05:09/05:14: Telegram send timeout, лог писал
``final stream delivery not confirmed; sending first response before
continuing``, ответ уходил в пустоту, элемент оставался ``started`` навсегда,
а ход шёл дальше.  Теперь: одна повторная отправка, затем durable-обязательство
доставки, и результат помечается ``queued_first_undelivered`` — ни ``ack``,
ни ``mark_served`` по нему не срабатывают.
"""
import pytest

from gateway import queued_prompt_spool as spool


def _delivered():
    return {
        "completed": True,
        "failed": False,
        "partial": False,
        "interrupted": False,
        "final_response": "Готово: задача сдана.",
        "turn_exit_reason": "text_response(finish_reason=stop)",
    }


def _undelivered():
    res = _delivered()
    res["queued_first_undelivered"] = True
    return res


def test_undelivered_answer_is_not_a_success():
    assert spool.queued_turn_succeeded(_undelivered()) is False


def test_undelivered_answer_is_not_served():
    """Аномальный выход не должен закрыть недопоставленный ответ."""
    assert spool.queued_turn_served(_undelivered()) is False


def test_delivered_answer_still_succeeds():
    assert spool.queued_turn_succeeded(_delivered()) is True


def test_delivered_answer_still_served():
    assert spool.queued_turn_served(_delivered()) is True


def test_flag_is_optin_not_truthy_default():
    """Отсутствие флага не меняет поведение успешного хода."""
    res = _delivered()
    res.pop("queued_first_undelivered", None)
    assert spool.queued_turn_succeeded(res) is True


def test_not_a_dict_still_false():
    assert spool.queued_turn_succeeded("nope") is False
    assert spool.queued_turn_served(None) is False
