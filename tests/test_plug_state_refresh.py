"""Regression tests for plug-state refresh at the fixed ~5s plug-poll cadence.

The plug-poll vector refreshes plug state every ~5s (bounded by a per-plug
``_plug_poll_interval_secs`` throttle, 5s), so a plug turned on 5-10s after a
QH boundary is observed within ~5s even while load management is idle.
"""

import asyncio

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

from clock import FakeClock
from load_controllers import PlugController
from load_manager import LoadManager, LoadManagerConfig
from load_models import CycleContext, PlugConfig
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
        plug_poll_interval_secs=5,
    ))
    mgr._clock = FakeClock(now)
    return mgr, plug_ctrl


def _get_state_calls(mgr: LoadManager) -> int:
    """Return how many times the plug controller was pulled."""
    return mgr.plug_ctrl.get_state.call_count  # type: ignore[attr-defined]


def test_refresh_plug_states_pulls_every_plug_on_first_call() -> None:
    """First refresh pulls every configured plug once."""
    now = datetime(2026, 9, 5, 15, 16, 3, tzinfo=timezone.utc)
    mgr, _ = _make_mgr(now)
    asyncio.run(mgr.refresh_plug_states())

    assert _get_state_calls(mgr) == 2


def test_refresh_plug_states_skips_within_throttle() -> None:
    """A second call a few seconds later (inside 5s throttle) does not pull again."""
    now = datetime(2026, 9, 5, 15, 16, 3, tzinfo=timezone.utc)
    mgr, _ = _make_mgr(now)
    asyncio.run(mgr.refresh_plug_states())
    assert _get_state_calls(mgr) == 2

    later = now + timedelta(seconds=2)
    mgr._clock = FakeClock(later)
    asyncio.run(mgr.refresh_plug_states())

    assert _get_state_calls(mgr) == 2


def test_refresh_plug_states_pulls_after_throttle() -> None:
    """A second call seconds later (past the 5s throttle) pulls again."""
    now = datetime(2026, 9, 5, 15, 16, 3, tzinfo=timezone.utc)
    mgr, _ = _make_mgr(now)
    asyncio.run(mgr.refresh_plug_states())
    assert _get_state_calls(mgr) == 2

    later = now + timedelta(seconds=5)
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
        plug_poll_interval_secs=5,
    ))
    mgr._clock = FakeClock(datetime(2026, 9, 5, 15, 16, 3, tzinfo=timezone.utc))

    result = asyncio.run(mgr.refresh_plug_states())

    assert result == []
    assert mgr.plug_ctrl.get_state.call_count == 0  # type: ignore[attr-defined]