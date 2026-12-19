"""Regression tests for plug-state refresh at the fixed 30s plug-poll cadence.

The plug-poll vector refreshes plug state every 30s (bounded by a per-plug
``_plug_poll_interval_secs`` throttle, 30s), and the cadence is phase-aligned
to the 10s and 40s marks of each minute (devices tend to turn on shortly
after the :00 and :30 marks, i.e. within ~10s of a poll). A plug turned on
5-10s after a QH boundary is observed within ~10s even while load management
is idle, without hammering the vocolinc API.
"""

import asyncio

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

from clock import FakeClock
from load_controllers import PlugController
from load_manager import LoadManager, LoadManagerConfig
from load_models import CycleContext, DeviceState, PlugConfig
from telegram import TelegramSender
from tests.helpers import _make_metrics_with_wh


def _make_mgr(now: datetime) -> tuple[LoadManager, PlugController]:
    """Build a LoadManager with a counting stub plug controller."""
    plugs = {
        "heater": PlugConfig(
            name="heater", accessory_id="h1", power_watts=2000.0, priority=10,
        ),
        "lamp": PlugConfig(
            name="lamp", accessory_id="l1", power_watts=60.0, priority=5,
        ),
    }
    plug_ctrl = PlugController(plugs)
    original_get_state = plug_ctrl.get_state
    plug_ctrl.get_state = AsyncMock(side_effect=original_get_state)  # type: ignore[method-assign]
    mgr = LoadManager(LoadManagerConfig(
        metrics_fetch=lambda: _make_metrics_with_wh("main_panel", -2000.0),
        plug_ctrl=plug_ctrl,
        tesla_ctrl=None,
        target_wh=-500,
        nbc_device="main_panel",
        enabled=True,
        dry_run=True,
        config_interval_secs=30,
        plug_poll_interval_secs=30,
    ))
    mgr._clock = FakeClock(now)
    return mgr, plug_ctrl


def _get_state_calls(mgr: LoadManager) -> int:
    """Return how many times the plug controller was pulled."""
    return mgr.plug_ctrl.get_state.call_count  # type: ignore[attr-defined]


def _make_alert_mgr(now: datetime) -> tuple[LoadManager, PlugController]:
    """Build a non-dry-run manager whose poller can send Telegram alerts."""
    plugs = {
        "heater": PlugConfig(
            name="heater", accessory_id="h1", power_watts=2000.0, priority=10,
        ),
    }
    plug_ctrl = PlugController(plugs)
    original_get_state = plug_ctrl.get_state
    plug_ctrl.get_state = AsyncMock(side_effect=original_get_state)  # type: ignore[method-assign]
    sender = MagicMock(spec=TelegramSender)
    sender.is_configured = True
    mgr = LoadManager(LoadManagerConfig(
        metrics_fetch=lambda: _make_metrics_with_wh("main_panel", -2000.0),
        plug_ctrl=plug_ctrl,
        tesla_ctrl=None,
        target_wh=-500,
        nbc_device="main_panel",
        enabled=True,
        dry_run=False,
        config_interval_secs=30,
        plug_poll_interval_secs=30,
        telegram_sender=sender,
    ))
    mgr._clock = FakeClock(now)
    mgr._telegram_devices = {"heater": {"turn_on", "turn_off"}}
    return mgr, plug_ctrl


def test_refresh_plug_states_pulls_every_plug_on_first_call() -> None:
    """First refresh pulls every configured plug once."""
    now = datetime(2026, 9, 5, 15, 16, 3, tzinfo=timezone.utc)
    mgr, _ = _make_mgr(now)
    asyncio.run(mgr.refresh_plug_states())

    assert _get_state_calls(mgr) == 2


def test_refresh_plug_states_skips_within_throttle() -> None:
    """A second call inside the 30s throttle does not pull again."""
    now = datetime(2026, 9, 5, 15, 16, 3, tzinfo=timezone.utc)
    mgr, _ = _make_mgr(now)
    asyncio.run(mgr.refresh_plug_states())
    assert _get_state_calls(mgr) == 2

    later = now + timedelta(seconds=25)
    mgr._clock = FakeClock(later)
    asyncio.run(mgr.refresh_plug_states())

    assert _get_state_calls(mgr) == 2


def test_refresh_plug_states_pulls_after_throttle() -> None:
    """A second call past the 30s throttle pulls again."""
    now = datetime(2026, 9, 5, 15, 16, 3, tzinfo=timezone.utc)
    mgr, _ = _make_mgr(now)
    asyncio.run(mgr.refresh_plug_states())
    assert _get_state_calls(mgr) == 2

    later = now + timedelta(seconds=30)
    mgr._clock = FakeClock(later)
    asyncio.run(mgr.refresh_plug_states())

    assert _get_state_calls(mgr) == 4


def test_refresh_plug_states_no_plugs_returns_empty() -> None:
    """A LoadManager with no plugs does not touch the plug API."""
    plug_ctrl = PlugController({})
    original = plug_ctrl.get_state
    plug_ctrl.get_state = AsyncMock(side_effect=original)  # type: ignore[method-assign]
    mgr = LoadManager(LoadManagerConfig(
        metrics_fetch=lambda: _make_metrics_with_wh("main_panel", -2000.0),
        plug_ctrl=plug_ctrl,
        tesla_ctrl=None,
        target_wh=-500,
        nbc_device="main_panel",
        enabled=True,
        dry_run=True,
        config_interval_secs=30,
        plug_poll_interval_secs=30,
    ))
    mgr._clock = FakeClock(datetime(2026, 9, 5, 15, 16, 3, tzinfo=timezone.utc))

    result = asyncio.run(mgr.refresh_plug_states())

    assert result == []
    assert mgr.plug_ctrl.get_state.call_count == 0  # type: ignore[attr-defined]


def test_next_poll_time_aligns_to_10s_and_40s_marks() -> None:
    """The poll cadence lands on the 10s and 40s marks of each minute."""
    mgr = LoadManager(LoadManagerConfig(
        metrics_fetch=lambda: _make_metrics_with_wh("main_panel", -2000.0),
        plug_ctrl=PlugController({}),
        tesla_ctrl=None,
        target_wh=-500,
        nbc_device="main_panel",
        enabled=True,
        dry_run=True,
        config_interval_secs=30,
        plug_poll_interval_secs=30,
    ))

    now = datetime(2026, 9, 5, 15, 16, 0, tzinfo=timezone.utc)  # :16:00.000
    assert mgr._next_poll_time(now) == datetime(2026, 9, 5, 15, 16, 10, tzinfo=timezone.utc)

    now = datetime(2026, 9, 5, 15, 16, 5, tzinfo=timezone.utc)  # :16:05.000
    assert mgr._next_poll_time(now) == datetime(2026, 9, 5, 15, 16, 10, tzinfo=timezone.utc)

    now = datetime(2026, 9, 5, 15, 16, 10, tzinfo=timezone.utc)  # :16:10.000
    assert mgr._next_poll_time(now) == datetime(2026, 9, 5, 15, 16, 40, tzinfo=timezone.utc)

    now = datetime(2026, 9, 5, 15, 16, 35, tzinfo=timezone.utc)  # :16:35.000
    assert mgr._next_poll_time(now) == datetime(2026, 9, 5, 15, 16, 40, tzinfo=timezone.utc)

    now = datetime(2026, 9, 5, 15, 16, 45, tzinfo=timezone.utc)  # :16:45.000
    assert mgr._next_poll_time(now) == datetime(2026, 9, 5, 15, 17, 10, tzinfo=timezone.utc)


def test_poll_pass_alerts_on_external_flip() -> None:
    """A poll-detected external flip queues and sends a Telegram alert.

    The poller runs outside the load-management cycle, so it must not
    discard the synthetic external effects it reconciles. Without this,
    the next cycle sees desired == actual and no alert is ever queued.
    """
    now = datetime(2026, 9, 5, 19, 0, 10, tzinfo=timezone.utc)
    mgr, plug_ctrl = _make_alert_mgr(now)
    plug_ctrl._state["heater"] = True  # type: ignore[attr-defined]
    mgr.state.devices["heater"] = DeviceState(
        name="heater", desired_state=False, actual_state=False, last_toggle=None,
    )

    mgr._poll_plug_states_once()

    sender = mgr.telegram_sender
    assert sender is not None
    assert sender.send_notification_sync.call_count == 1  # type: ignore[attr-defined]
    event = sender.send_notification_sync.call_args.args[0]  # type: ignore[attr-defined]
    assert "🟢 heater" in event.format_message()


def test_poll_pass_uses_latest_cycle_prediction() -> None:
    """An out-of-cycle alert uses the latest computed prediction, not a stale one.

    The poller runs between load-management cycles. Its headline must track
    the most recent cycle's adjusted prediction even when that cycle exited
    early (for example sentinel_on), rather than reusing an old value.
    """
    now = datetime(2026, 9, 5, 19, 0, 10, tzinfo=timezone.utc)
    mgr, plug_ctrl = _make_alert_mgr(now)
    mgr._last_adjusted_wh = -5.7  # stale headline from an earlier cycle
    data_point = now - timedelta(seconds=10)
    ctx = CycleContext(now=now)
    ctx.data_point_at = data_point
    ctx.now_postfetch = now
    ctx.predicted_wh = 1757.8
    ctx.seconds_remaining = 814
    mgr._stage_compute_gap(ctx)

    plug_ctrl._state["heater"] = True  # type: ignore[attr-defined]
    mgr.state.devices["heater"] = DeviceState(
        name="heater", desired_state=False, actual_state=False, last_toggle=None,
    )
    mgr._poll_plug_states_once()

    sender = mgr.telegram_sender
    assert sender is not None
    event = sender.send_notification_sync.call_args.args[0]  # type: ignore[attr-defined]
    assert "1758-Wh" in event.format_message()
    assert "-5-Wh" not in event.format_message()


def test_poll_pass_discards_previous_qh_prediction() -> None:
    """An out-of-cycle alert must not reuse a prediction from an earlier QH."""
    now = datetime(2026, 9, 5, 19, 0, 10, tzinfo=timezone.utc)
    mgr, plug_ctrl = _make_alert_mgr(now)
    earlier = datetime(2026, 9, 5, 18, 50, 10, tzinfo=timezone.utc)
    mgr._clock = FakeClock(earlier)
    ctx = CycleContext(now=earlier)
    ctx.data_point_at = earlier - timedelta(seconds=10)
    ctx.now_postfetch = earlier
    ctx.predicted_wh = -5.7
    ctx.seconds_remaining = 400
    mgr._stage_compute_gap(ctx)

    mgr._clock = FakeClock(now)
    plug_ctrl._state["heater"] = True  # type: ignore[attr-defined]
    mgr.state.devices["heater"] = DeviceState(
        name="heater", desired_state=False, actual_state=False, last_toggle=None,
    )
    mgr._poll_plug_states_once()

    sender = mgr.telegram_sender
    assert sender is not None
    event = sender.send_notification_sync.call_args.args[0]  # type: ignore[attr-defined]
    message = event.format_message()
    assert "-5-Wh" not in message
    assert "-500-Wh" in message


def test_poll_pass_discards_aged_same_qh_prediction() -> None:
    """An old cached prediction within the same QH must not be reused."""
    now = datetime(2026, 9, 5, 19, 0, 10, tzinfo=timezone.utc)
    mgr, plug_ctrl = _make_alert_mgr(now)
    ctx = CycleContext(now=now)
    ctx.data_point_at = now - timedelta(seconds=10)
    ctx.now_postfetch = now
    ctx.predicted_wh = 1757.8
    ctx.seconds_remaining = 814
    mgr._stage_compute_gap(ctx)

    later = now + timedelta(minutes=6)
    mgr._clock = FakeClock(later)
    plug_ctrl._state["heater"] = True  # type: ignore[attr-defined]
    mgr.state.devices["heater"] = DeviceState(
        name="heater", desired_state=False, actual_state=False, last_toggle=None,
    )
    mgr._poll_plug_states_once()

    sender = mgr.telegram_sender
    assert sender is not None
    event = sender.send_notification_sync.call_args.args[0]  # type: ignore[attr-defined]
    message = event.format_message()
    assert "1757-Wh" not in message
    assert "-500-Wh" in message


def test_poll_pass_does_not_alert_without_external_flip() -> None:
    """A steady-state poll pass sends nothing."""
    now = datetime(2026, 9, 5, 19, 0, 10, tzinfo=timezone.utc)
    mgr, plug_ctrl = _make_alert_mgr(now)
    mgr.state.devices["heater"] = DeviceState(
        name="heater", desired_state=False, actual_state=False, last_toggle=None,
    )

    mgr._poll_plug_states_once()

    sender = mgr.telegram_sender
    assert sender is not None
    assert sender.send_notification_sync.call_count == 0  # type: ignore[attr-defined]

