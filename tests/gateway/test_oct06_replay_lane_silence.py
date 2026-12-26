"""oct06: the REPLAY lane (startup-restore / queued-retry) must suppress
replayed autonomous sentinels too — the main path and the streaming seam.

Follow-up to the sep28 union (queued branch). The replay events dispatch via
adapter.handle_message → _handle_message_with_agent, i.e. the MAIN path,
which consulted only the strict predicate, and the stream consumer (948/3154)
was strict-only as well. The patch unions the autonomous matcher in, gated on
the replay flags / lane flag so interactive prose stays loud and a failed
turn stays audible.

Markers:
  - HANDOFF_PATCH_OCT06_REPLAY_LANE_SILENCE_GUARD   (run.py, main path + cfg)
  - HANDOFF_PATCH_OCT06_STREAM_AUTONOMOUS_SILENCE   (stream_consumer.py)
  - HANDOFF_PATCH_OCT06_REPLAY_LANE_FLAG            (session.py)
"""

import dataclasses
import pathlib

import pytest

from gateway.response_filters import (
    is_autonomous_silence_response,
    is_intentional_silence_agent_result,
)

ROOT = pathlib.Path(__file__).resolve().parents[2]
RUN_PY = ROOT / "gateway" / "run.py"
SC_PY = ROOT / "gateway" / "stream_consumer.py"
SESS_PY = ROOT / "gateway" / "session.py"


def replay_guard(response, *, replay, result=None):
    """Mirror of the main-path predicate in ``gateway/run.py`` (oct06 patch)."""
    result = {"failed": False} if result is None else result
    return is_intentional_silence_agent_result(result, response) or (
        replay
        and not result.get("failed")
        and is_autonomous_silence_response(response)
    )


CRON_SHAPES = [
    "[SILENT] no changes",
    "Snapshot is clean\n[SILENT]",
    "[SILENT]",
    "[\u9759\u9ed8]",
]

REAL_CONTENT = [
    "Snapshot is clean",
    "I considered staying [SILENT] but here is the summary",
    "",
    "   ",
]


# --- main-path union, gated on the replay flags ---------------------------


@pytest.mark.parametrize("payload", CRON_SHAPES)
def test_cron_shapes_suppressed_on_replay_lane(payload):
    assert replay_guard(payload, replay=True) is True


@pytest.mark.parametrize("payload", ["[SILENT] no changes", "Snapshot is clean\n[SILENT]"])
def test_replay_union_closes_the_strict_gap(payload):
    assert is_intentional_silence_agent_result({"failed": False}, payload) is False
    assert is_autonomous_silence_response(payload) is True


@pytest.mark.parametrize("payload", ["[SILENT] no changes", "Snapshot is clean\n[SILENT]"])
def test_interactive_lane_stays_loud(payload):
    """Strict-gap shapes WITHOUT the replay flag must NOT be silenced.

    (A bare exact ``[SILENT]`` IS caught by the strict predicate on the
    interactive lane too — that suppression is by design, so only the
    gap shapes belong here.)
    """
    assert replay_guard(payload, replay=False) is False


@pytest.mark.parametrize("payload", REAL_CONTENT)
def test_real_content_still_delivered(payload):
    assert replay_guard(payload, replay=True) is False


def test_failed_replay_turn_is_never_silenced():
    assert replay_guard("[SILENT] no changes", replay=True, result={"failed": True}) is False


# --- stream consumer: union gated on cfg.autonomous_lane ------------------


def _consumer_predicate(cfg_autonomous_lane, accumulated):
    """Mirror of the stream_consumer.py seam predicate (oct06 patch)."""
    return bool(
        is_intentional_silence_response_strict(accumulated)
        or (
            cfg_autonomous_lane
            and is_autonomous_silence_response(accumulated)
        )
    )


def is_intentional_silence_response_strict(text):
    from gateway.response_filters import is_intentional_silence_response

    return is_intentional_silence_response(text)


@pytest.mark.parametrize("payload", CRON_SHAPES)
def test_stream_union_suppresses_cron_shapes_when_lane_flag_set(payload):
    assert _consumer_predicate(True, payload) is True


@pytest.mark.parametrize("payload", ["[SILENT] no changes", "Snapshot is clean\n[SILENT]"])
def test_stream_union_keeps_interactive_streams_loud(payload):
    assert _consumer_predicate(False, payload) is False


# --- wiring / lane-flag threading ------------------------------------------


def test_session_source_lane_flag_survives_replace():
    from gateway.session import Platform, SessionSource

    src = SessionSource(platform=Platform.TELEGRAM, chat_id="42")
    assert src.autonomous_replay_lane is False
    src.autonomous_replay_lane = True
    copied = dataclasses.replace(src)
    assert copied.autonomous_replay_lane is True
    assert "autonomous_replay_lane" not in src.to_dict()


def test_stream_consumer_config_carries_lane_flag():
    from gateway.stream_consumer import StreamConsumerConfig

    cfg = StreamConsumerConfig(autonomous_lane=True)
    assert cfg.autonomous_lane is True
    assert StreamConsumerConfig().autonomous_lane is False


def test_main_path_in_run_py_is_wired_to_the_replay_union():
    src = RUN_PY.read_text(encoding="utf-8")
    marker = "HANDOFF_PATCH_OCT06_REPLAY_LANE_SILENCE_GUARD"
    assert marker in src, "replay-lane guard marker missing from run.py"
    branch = src.split(marker, 1)[1][:2000]
    assert 'getattr(event, "_hermes_startup_restore_replay"' in branch
    assert 'getattr(event, "_hermes_queued_retry_replay"' in branch
    assert "is_autonomous_silence_response(" in branch
    assert 'agent_result.get("failed")' in branch
    # The config threading sits in the SECOND marker block (_build_stream_-
    # consumer_config), not within the first marker's window.
    assert src.count(marker) == 2
    cfg_branch = src.split(marker, 2)[2][:2000]
    assert "autonomous_lane=bool(getattr(source" in cfg_branch


def test_stream_consumer_is_wired_to_the_union():
    src = SC_PY.read_text(encoding="utf-8")
    assert "HANDOFF_PATCH_OCT06_STREAM_AUTONOMOUS_SILENCE" in src
    # One real GatewayStreamConsumer.run seam.  A count of two indicates the
    # historic malformed merge that duplicated the entire class body.
    assert src.count("self.cfg.autonomous_lane") == 1
    assert src.count("async def run(self)") == 1
    assert "autonomous_lane: bool = False" in src
    assert "is_autonomous_silence_response as _is_autonomous_silence_response" in src


def test_session_source_declares_the_lane_flag():
    src = SESS_PY.read_text(encoding="utf-8")
    assert "HANDOFF_PATCH_OCT06_REPLAY_LANE_FLAG" in src
    assert "autonomous_replay_lane: bool = field(default=False, repr=False, compare=False)" in src
