"""
Load management for solar self-consumption optimization.

LoadManager orchestrator, config loading functions, time-range parsing,
and TeslaAuthError exception.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, time, timezone
import itertools
import logging
import math
import sys
import threading
import time as _time_mod
import uuid

# Third-party imports.
from typing import Any, Callable, Literal, TypeVar

import pytz

# First-party local imports — LoadManagerConfig references their types, so they must
# appear before the dataclass definition below.
import device_config

from clock import Clock, RealClock
from config import Config, ConfigWatcher, _config, check_restart_required
from constants import (
    DATA_STALE_ALERT_THRESHOLD_SECS,
    DEFAULT_PREDICTION_WINDOW_SECS,
    DEFAULT_SLEEP_HINT_SECS,
    MIN_SAMPLES_FOR_PREDICTION,
    NOTIFICATION_PREDICTION_TTL_SECS,
    PIPELINE_STALL_ALERT_THRESHOLD_SECS,
    STALE_DATA_THRESHOLD_SECS,
    TESLA_AT_HOME_TTL_SECS,
)

from config_loader import (
    _parse_load_manage_enabled,
)

from config_loader import (
    load_plugs_from_file,
    load_tesla_config,
    load_tesla_settings,
    load_vocolinc_credentials,
    load_vocolinc_plugs_from_file,
)

from util import atomic_write_text, floor_to_qh, RetryableError

from load_controllers import (
    CompositePlugController,
    PlugController,
    RealPlugController,
    RealTeslaController,
    TeslaController,
    VocolincPlugController,
    load_tesla_tokens,
)
from mqtt_telemetry import (
    _compute_at_home_from_location,
    get_field_update_at,
    get_telemetry_snapshot,
    has_telemetry,
    tesla_state_from_snapshot,
)


from load_models import (
    AbstractPlugController,
    AbstractTeslaController,
    AsyncPhaseResult,
    CandidateDetail,
    CycleContext,
    CycleDiagnostics,
    CycleResult,
    CycleStatus,
    DeviceState,
    FleetTelemetryProvisionConfig,
    PendingEffect,
    PlugConfig,
    TeslaAuthError,
    TeslaState,
    _tesla_state_to_dict,
    parse_charge_amps,
    telemetry_indicates_charging,
)

from load_nbc import (
    NBCPeriod,
    NBCReader,
    StateTracker,
    GapMinder,
    DecideContext,
    make_plug_effect,
)
from quantization import usable_window

from energy_cache import EnergyCache

from gap_trend import GapTrendTracker

from tesla_arbitration import RestArbitrationMachine

from metrics import DriftAlert, drain_drift_alerts
from notifier import Notifier

from telegram import (
    NotificationEvent,
    TelegramSender,
    action_device_and_type,
)

# Epoch used to compute wall-clock poll grid times (UTC).
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


# Parameter object: fields deliberately mirror the config sources.
# pylint: disable=too-many-instance-attributes
@dataclass(frozen=True)
class LoadManagerConfig:
    """Configuration for LoadManager initialization.

    Groups related parameters to reduce __init__ argument count from 10+
    down to a single config object. All fields have sensible defaults so
    production code can pass an empty LoadManagerConfig() and rely on env
    vars / devices.json for the rest.

    Attributes:
        config: Optional injected ``Config`` instance. When provided, used
            for all env-var lookups instead of the module-level ``_config``
            singleton. Tests should create ``Config(overrides={...})`` and
            pass it here — no patching needed.
        metrics_fetch: Callable that returns fresh metrics data, or None to load from env.
        energy_cache: Shared EnergyCache for per-second samples; creates default if None.
        plug_ctrl: Plug controller instance; auto-detected from env when None.
        tesla_ctrl: Tesla controller instance; loaded from config when None.
        engine: GapMinder instance; created with defaults if None.
        target_wh: Target Wh per QH (defaults to the resolved smartmeter
            target in devices.json). Injecting this disables the schedule.
        target_wh_band: Optional inclusive acceptable Wh band. Injecting
            this disables the schedule.
        nbc_device: Device name for NBC readings (defaults to smartmeter.device in devices.json).
        enabled: Whether load management is active. Accepts True/False, or a time range tuple.
            Defaults to LOAD_MANAGE_ENABLED env var parsed via _parse_load_manage_enabled.
        dry_run: If True, log actions without executing them (defaults to LOAD_MANAGE_DRY_RUN).
        lumpy_first: If True, turn_off decides lumpy loads first on the residual
            (defaults to LOAD_MANAGE_LUMPY_FIRST, off). Tests may pass an engine instead.
        ramp_aware: If True, enable the ramp-aware Tesla stop hastener that stops
            one cycle early on a rising deficit (defaults to LOAD_MANAGER_RAMP_AWARE,
            off). Tests may pass an engine instead.
        defer_lookahead_quanta: Quantisation windows the Tesla stop's safe defer
            window must still clear before a defer is taken (defaults to
            LOAD_MANAGER_DEFER_LOOKAHEAD_QUANTA, shipped 1 — the deadline must
            clear the next observation window). ``0`` restores the static rule.
            Tests may pass an engine instead.
        config_interval_secs: Target interval between cycles in seconds (default 30).
    """

    config: Any | None = None  # Config | None — forward ref, resolved at runtime
    metrics_fetch: Callable[[], dict[str, Any] | None] | None = None
    energy_cache: EnergyCache | None = None
    plug_ctrl: AbstractPlugController | None = None
    tesla_ctrl: AbstractTeslaController | None = None
    engine: GapMinder | None = None
    target_wh: int | None = None
    target_wh_band: tuple[int, int] | None = None
    nbc_device: str | None = None
    enabled: bool | tuple[Any, Any] | None = None  # type: ignore[type-arg]
    dry_run: bool | None = None
    lumpy_first: bool | None = None
    ramp_aware: bool | None = None
    defer_lookahead_quanta: int | None = None
    config_interval_secs: int = 30
    plug_poll_interval_secs: int = 30
    telegram_sender: TelegramSender | None = None
    clock: Any | None = None  # clock.Clock | None — forward ref, resolved at runtime


logger = logging.getLogger(__name__)



_no_telemetry_warn_cycle: int = 0
_NO_TELEMETRY_WARN_INTERVAL = 10

# === Cycle correlation (plan 1.3) ===
# Boot-scoped id prefix + per-process monotonic counter, e.g. "c17-a3f9".
# Scope decision (a): ids tag the LM layer only — pipeline stages, NBC
# reader, actions, and serialized payloads. EnergyCache/fetch-layer logs
# stay untagged; get_or_fetch() is cycle-agnostic by design.
_BOOT_ID = uuid.uuid4().hex[:4]
_cycle_counter = itertools.count(1)


def _next_cycle_id() -> str:
    """Return the next cycle correlation id (e.g. ``c17-a3f9``)."""
    return f"c{next(_cycle_counter)}-{_BOOT_ID}"


_T = TypeVar("_T")


def _not_charging_state(*, at_home: bool) -> TeslaState:
    """Build the idle/disconnected Tesla state (vehicle is NOT charging).

    Central helper used by :meth:`LoadManager._fetch_tesla_state_async` when live
    telemetry reports no parseable charging state (no ``DetailedChargeState`` and
    no positive ``ChargeAmps``). The vehicle is not drawing current, so the
    ``current_amps`` / ``plugged_in`` fields are fixed at 0 / False regardless of
    ``at_home`` (which depends on the vehicle's location).

    Args:
        at_home: Whether the vehicle is at the configured home location.

    Returns:
        A ``TeslaState`` representing an idle / disconnected vehicle.
    """
    return TeslaState(
        is_charging=False,
        current_amps=0,
        plugged_in=False,
        at_home=at_home,
    )


def _sleep_hint_at_iso(ctx: CycleContext) -> str:
    """Default wake timestamp for an exit that does not supply one.

    Args:
        ctx: Current pipeline context.

    Returns:
        ISO-8601 ``now_postfetch`` when the fetch ran, else ``now``.
    """
    base = ctx.now_postfetch if ctx.now_postfetch is not None else ctx.now
    return base.isoformat()


def _write_fleet_telemetry_dotfile(dotfile_path: Any) -> None:
    """Record fleet-telemetry provisioning time atomically.

    Args:
        dotfile_path: Destination path (e.g. mqtt_telemetry's
            ``_FLEET_TELEMETRY_DOTFILE``).
    """
    atomic_write_text(
        dotfile_path, datetime.now(tz=timezone.utc).isoformat() + "\n"
    )


# === LoadManager Orchestrator ===


class LoadManager:
    # Too many instance attributes (24/17): LoadManager is the orchestrator
    # that wires together the cache, NBC reader, state tracker, controllers,
    # GapMinder, Telegram sender and runtime bookkeeping — the collaborators
    # are inherent to its role, not a sign of hidden cohesion.
    # pylint: disable=too-many-instance-attributes
    """Top-level orchestrator that runs the load management loop.

    Wires together NBCReader+Cache, StateTracker, controllers, and GapMinder
    to execute one load management cycle per call. Thread-safe via internal lock.

    Accepts a single LoadManagerConfig object; all settings are resolved
    from it (env vars / devices.json when fields are left as None).

    Usage::

        mgr = LoadManager(LoadManagerConfig(dry_run=True))

    """

    def __init__(self, config: LoadManagerConfig | None = None) -> None:
        # pylint: disable=too-many-locals
        """Initialize LoadManager with dependency injection.

        Accepts a single `LoadManagerConfig` object containing all settings.
        Passing None uses all defaults (env vars / devices.json).

        Usage::

            mgr = LoadManager(LoadManagerConfig(dry_run=True))

        Args:
            config: Optional LoadManagerConfig dataclass containing all settings.
                When None, defaults are resolved from env vars / devices.json.
        """

        # ── Resolve settings from the LoadManagerConfig object.
        cfg = config if config is not None else LoadManagerConfig()
        metrics_fetch = cfg.metrics_fetch
        energy_cache = cfg.energy_cache
        plug_ctrl = cfg.plug_ctrl
        tesla_ctrl = cfg.tesla_ctrl
        engine = cfg.engine
        target_wh = cfg.target_wh
        nbc_device = cfg.nbc_device
        enabled = cfg.enabled
        dry_run = cfg.dry_run
        interval_secs = cfg.config_interval_secs
        telegram_sender = cfg.telegram_sender
        clock = cfg.clock
        config_obj = cfg.config

        self._cfg = config_obj if config_obj is not None else _config
        self._clock: Clock = clock if clock is not None else RealClock()

        self._lock = threading.Lock()
        self._config_watcher = ConfigWatcher()
        self.plug_ctrl: AbstractPlugController
        self.tesla_ctrl: AbstractTeslaController | None
        self.plugs: dict[str, PlugConfig]

        target_wh_band = cfg.target_wh_band
        self._target_override: int | None = None
        if target_wh is not None:
            self._target_static = True
        elif target_wh_band is not None:
            self._target_static = True
            low, high = target_wh_band
            target_wh = int(round((low + high) / 2))
        else:
            self._target_static = False
            override = self._cfg.load_target_wh_override
            if override is not None:
                self._target_override = override
                logger.warning(
                    "LOAD_TARGET_WH=%s overrides devices.json target_wh, "
                    "target_wh_range, and target_wh_schedule",
                    override,
                )
                target_wh = override
                target_wh_band = None
            else:
                setting = device_config.get_target_wh_setting(
                    self._clock.now()
                )
                target_wh = setting.target_wh
                target_wh_band = setting.band
        assert target_wh is not None
        self.target_wh = target_wh
        self.target_wh_band = target_wh_band

        if nbc_device is None:
            nbc_device = device_config.get_smartmeter_device()
        self.nbc_device = nbc_device

        if enabled is None:
            enabled = self._resolve_enabled(self._cfg)
        self._enabled_static = cfg.enabled is not None
        self.enabled: bool | tuple[time, time] = enabled
        logger.info("LoadManager %s", self.enabled)

        self._dry_run_static = cfg.dry_run is not None
        if dry_run is None:
            dry_run = self._cfg.dry_run
        self.dry_run = dry_run

        self.telegram_sender = telegram_sender  # type: ignore[assignment]
        if self.telegram_sender is not None:
            try:
                chat_id = self.telegram_sender.config.chat_id
            except AttributeError:
                chat_id = "<mock>"
            logger.info("Telegram sender configured for chat %s", chat_id)
        else:
            logger.info("Telegram sender not configured — notifications disabled")

        self.config_interval_secs = interval_secs  # type: ignore[assignment]

        hysteresis_wh = self._band_hysteresis(target_wh, target_wh_band)
        self.tesla_config = load_tesla_config(config=self._cfg)
        tesla_config = self.tesla_config
        # Device-level settings apply even when REST credentials are absent
        # (telemetry-only operation), so read them independently.
        self.tesla_settings = load_tesla_settings()
        lumpy_first = cfg.lumpy_first
        if lumpy_first is None:
            lumpy_first = self._cfg.lumpy_first
        self.lumpy_first = lumpy_first

        ramp_aware = cfg.ramp_aware
        if ramp_aware is None:
            ramp_aware = self._cfg.ramp_aware
        self.ramp_aware = ramp_aware

        defer_lookahead_quanta = cfg.defer_lookahead_quanta
        if defer_lookahead_quanta is None:
            defer_lookahead_quanta = self._cfg.defer_lookahead_quanta
        self.defer_lookahead_quanta = defer_lookahead_quanta
        if engine is not None:
            self.engine = engine
        else:
            self.engine = GapMinder(
                hysteresis_wh=hysteresis_wh,
                charge_amps_min=self.tesla_settings.charge_amps_min,
                charge_amps_max=self.tesla_settings.charge_amps_max,
                lumpy_first=lumpy_first,
                ramp_aware=ramp_aware,
                defer_lookahead_quanta=defer_lookahead_quanta,
                tesla_priority=self.tesla_settings.priority,
            )
        self.state = StateTracker(
            prediction_window_seconds=self._resolve_prediction_window(),
        )
        # Ramp awareness: EWMA slope of the adjusted gap across cycles,
        # fed in _stage_compute_gap and exposed in diagnostics. The last
        # trusted rate (or None) is kept for early-exit result payloads.
        self.gap_trend = GapTrendTracker()
        self._last_gap_trend_wh_per_s: float | None = None
        # Most recent adjusted prediction from a completed cycle (compute-gap
        # or corrected async phase). Out-of-cycle alerts (plug-poll external
        # flips) reuse it as the message headline.
        self._last_adjusted_wh: float | None = None
        self._last_adjusted_wh_at: datetime | None = None
        # Tracks the last known at_home value from Location telemetry snapshots.
        # Preserved for a bounded TTL when Location is absent so the
        # requires_home_check gate in GapMinder doesn't block Tesla decisions
        # on a brief telemetry gap, but expires if location stops arriving.
        self._last_tesla_at_home: bool | None = None
        self._last_tesla_at_home_at: datetime | None = self._clock.now()
        # Last successful plug-controller poll (any path). Gates the
        # pre-gate dashboard poll so 5s waiting cycles do not hit the
        # plug API every cycle; the Stage 5 decision sync is ungated.
        self._last_plug_sync_at: datetime | None = None
        # Per-plug throttle for metrics-refresh probing: re-pull a plug at
        # most once per _plug_poll_interval_secs so the vocolinc shadow API
        # stays bounded on the fixed plug-poll cadence while still catching
        # a plug turned on shortly after a QH boundary.
        self._plug_last_pulled_at: dict[str, datetime] = {}
        # Fixed-cadence plug-state poller: a daemon thread that refreshes
        # plug states on the 10s/40s grid regardless of load-management
        # state, so a turn-on 5-10s after a QH boundary is observed within
        # ~10s. Started after LoadManager init via start_background_services().
        self._plug_poll_stop: threading.Event = threading.Event()
        self._plug_poll_thread: threading.Thread | None = None
        self._plug_poll_interval_secs = cfg.plug_poll_interval_secs
        # REST arbitration verdict for ambiguous telemetry (positive but
        # uncorroborated ChargeAmps, no active command). The machine holds
        # the verdict and the poll clock, and owns every transition.
        self.tesla_arbitration = RestArbitrationMachine()
        # Observability (architecture-v2 G.2): drift escalations drained
        # by this manager, exposed via GET /api/v1/metrics.
        self.drift_escalation_count = 0
        # Anti-spam dedup: tracks the last auth error text sent to Telegram so we
        # only send one alert per unique error message (not one per 30 s cycle).
        self._last_auth_error_msg: str | None = None
        # Set to True when a Tesla command fails with VehicleOffline this cycle.
        # Used to select a shorter sleep hint so the next cycle retries quickly.
        self._vehicle_offline_this_cycle: bool = False
        # Data-health alerting (bugs/2026-09-16-metrics.VueAuthenticationError):
        # per-QH throttles for fatal-fetch, stale-meter and pipeline-stall
        # Telegram alerts (pipeline split: bugs/2026-10-13-stale-data-369s).
        # _boot_at anchors the empty-cache age when no data point exists yet.
        self._boot_at: datetime = self._clock.now()
        self._last_fetch_fatal_alert_qh: datetime | None = None
        self._last_stale_alert_qh: datetime | None = None
        self._last_pipeline_alert_qh: datetime | None = None
        # Wall-clock time of the most recent usable prediction (a fetch that
        # passed MIN_SAMPLES_FOR_PREDICTION). The pipeline-stall alert measures
        # this, not the last decision: a cycle can forecast and still stop at
        # pending effects (the 2026-11-10 20:30:37 page).
        self._last_usable_prediction_at: datetime | None = None
        # Out-of-range ON alerts: per-device QH throttle so a forgotten
        # manual ON pages once per quarter-hour, not every 30 s cycle.
        self._last_out_of_range_alert_qh: dict[str, datetime] = {}

        logger.debug("LoadManager %s", plug_ctrl)
        if plug_ctrl is not None:
            self.plug_ctrl = plug_ctrl
        else:
            plugs_from_file = load_plugs_from_file()
            vocolinc_plugs = load_vocolinc_plugs_from_file()
            has_homekit_plugs = bool(plugs_from_file)
            has_vocolinc_plugs = bool(vocolinc_plugs)

            # Auto-detect: if both types exist, use composite controller
            if has_homekit_plugs and has_vocolinc_plugs:
                controller_type = self._cfg.load_plug_controller
                hk_ctrl = (
                    RealPlugController(plugs_from_file)
                    if controller_type == "real"
                    else PlugController(plugs_from_file)
                )
                vc_creds = load_vocolinc_credentials(config=self._cfg)
                vc_ctrl = VocolincPlugController(
                    vocolinc_plugs,
                    username=vc_creds[0] if vc_creds else None,
                    password=vc_creds[1] if vc_creds else None,
                    config=self._cfg,
                )
                self.plug_ctrl = CompositePlugController(hk_ctrl, vc_ctrl)
            elif has_vocolinc_plugs:
                vc_creds = load_vocolinc_credentials(config=self._cfg)
                self.plug_ctrl = VocolincPlugController(
                    vocolinc_plugs,
                    username=vc_creds[0] if vc_creds else None,
                    password=vc_creds[1] if vc_creds else None,
                    config=self._cfg,
                )
            else:
                controller_type = self._cfg.load_plug_controller
                if controller_type == "real":
                    self.plug_ctrl = RealPlugController(plugs_from_file)
                else:
                    self.plug_ctrl = PlugController(plugs_from_file)

        self.plugs = self.plug_ctrl.plugs  # type: ignore[attr-defined]

        # Collect sentinel plug names for fast lookup during cycles.
        self.sentinel_names: frozenset[str] = frozenset(
            name for name, plug in self.plugs.items() if plug.sentinel
        )

        # Load telegram config: auth error alerts default to enabled.
        # alert_on_auth_error controls whether auth errors trigger a notification.
        self._telegram_alert_on_auth_error: bool = True

        # Load the telegram.devices whitelist for notification gating.
        # Dict maps device name (lowercased) → set of allowed action types.
        # None means no whitelist configured: notifications are BLOCKED
        # (fail-closed), not ungated — matches validate_telegram_devices().
        tg_config = device_config.get_telegram_config()
        if tg_config:
            self._telegram_alert_on_auth_error = tg_config.get("alert_on_auth_error", True)
            devices = tg_config.get("devices")
            if devices:
                self._telegram_devices: dict[str, set[str]] | None = {
                    name.lower(): set(actions) for name, actions in devices.items()
                }
            else:
                self._telegram_devices = {}
        else:
            self._telegram_devices = None

        # Deferred Telegram notification policy and queue (D.2). Sends
        # happen synchronously after run_cycle() releases the lock.
        self.notifier = Notifier(self)

        if tesla_ctrl is not None:
            self.tesla_ctrl = tesla_ctrl
        elif tesla_config is not None:
            controller_type = self._cfg.load_tesla_controller
            if controller_type == "real":
                self.tesla_ctrl = RealTeslaController(tesla_config, config=self._cfg)
            else:
                self.tesla_ctrl = TeslaController(tesla_config)
        else:
            self.tesla_ctrl = None

        self.nbc_reader = NBCReader(
            energy_cache=energy_cache,
            metrics_fetch=metrics_fetch,
        )

    @staticmethod
    def _resolve_enabled(cfg: Config | None = None) -> bool | tuple[time, time]:
        """Resolve LOAD_MANAGE_ENABLED from config.

        Reads the raw env var value and parses it using
        _parse_load_manage_enabled. On parse error, logs the issue
        and returns False (disabled).

        Args:
            cfg: Optional Config instance. Falls back to module-level
                ``_config`` singleton when None (backward compatible).

        Returns:
            Parsed enabled value: True, False, or a time range tuple.
        """
        resolved = cfg if cfg is not None else _config
        raw_value = resolved.load_manage_enabled  # type: ignore[assignment]
        try:
            return _parse_load_manage_enabled(raw_value)
        except ValueError as e:
            logger.error("%s. Disabling load management.", e)
            return False

    def _resolve_prediction_window(self) -> int:
        """Return the prediction window in seconds, derived from EnergyCache quantization.

        When the energy cache has quantization data with confidence at or
        above ``QUANTIZATION_CONFIDENCE_THRESHOLD`` and a period at or
        above ``MIN_QUANTIZATION_WINDOW_SECS``, returns
        ``quantization_seconds``.  Shorter periods are almost always
        detection artifacts (e.g. the flat-data N=2 case), so they fall
        back to ``DEFAULT_PREDICTION_WINDOW_SECS`` (the classic
        pre-quantization prediction window).

        Safe to call before ``nbc_reader`` is initialized (returns default), and
        when ``nbc_reader`` is replaced with a mock that doesn't expose
        ``energy_cache``.

        Returns:
            Prediction window in seconds.
        """
        nbc = getattr(self, 'nbc_reader', None)
        if nbc is None:
            return DEFAULT_PREDICTION_WINDOW_SECS
        ec = getattr(nbc, 'energy_cache', None)
        if ec is not None:
            window = usable_window(ec.quantization_seconds, ec.quantization_confidence)
            if window is not None:
                return window
        return DEFAULT_PREDICTION_WINDOW_SECS

    def _quantization_diagnostics(self) -> dict[str, Any]:
        """Snapshot of the current quantization state for cycle diagnostics.

        Reads the detected quantization from the shared EnergyCache
        (refreshed on every fetch) and the derived settle window from the
        StateTracker, so every CycleDiagnostics construction site can fold
        the same snapshot into the cycle result.  This exposes how the
        meter's reporting behavior shapes the prediction window in the
        DEBUG cycle-result log and the JSON/SSE payloads.

        Returns:
            Dict with ``quantization_seconds``, ``quantization_offset``,
            ``quantization_confidence`` and ``settle_window_secs`` keys;
            values are None when unavailable (the settle window always has
            the committed default).
        """
        nbc = getattr(self, 'nbc_reader', None)
        ec = getattr(nbc, 'energy_cache', None)
        if ec is not None:
            quantization_seconds = ec.quantization_seconds
            quantization_offset = ec.quantization_offset
            quantization_confidence = ec.quantization_confidence
        else:
            quantization_seconds = None
            quantization_offset = None
            quantization_confidence = None
        return {
            "quantization_seconds": quantization_seconds,
            "quantization_offset": quantization_offset,
            "quantization_confidence": quantization_confidence,
            "settle_window_secs": self.state.effective_settle_secs,
        }

    def _gap_trend_diagnostics(self) -> dict[str, Any]:
        """Most recent gap-trend rate for cycle diagnostics.

        Returns:
            Dict with ``gap_trend_wh_per_s`` (None when no sustained
            trend is confirmed). Early-exit paths report the last
            compute_gap value.
        """
        return {
            "gap_trend_wh_per_s": self._last_gap_trend_wh_per_s,
        }

    def is_enabled_at(self, now: datetime) -> bool:
        """Check if load management is enabled at the given moment.

        Evaluates the enabled setting against the current time in the device
        timezone. If enabled is True, always returns True. If False, always
        returns False. If a time range tuple, checks whether now falls within
        [start, end) — inclusive start, exclusive end.

        Args:
            now: The current moment (timezone-aware or naive).

        Returns:
            True if load management should be active at this time.
        """
        if isinstance(self.enabled, bool):
            return self.enabled

        start_time, end_time = self.enabled
        current_time = self._local_time(now).time()
        return start_time <= current_time < end_time

    def _stage_enabled_check(
        self, ctx: CycleContext
    ) -> CycleResult | None:
        """Stage 1: Check if load management is enabled at ctx.now.

        Returns None to continue, or CycleResult(status='disabled') if
        load management is inactive or outside the configured time window.
        """
        if self.is_enabled_at(ctx.now):
            return None
        return self._early_exit(
            ctx,
            "disabled",
            self._disabled_reason("run_cycle"),
            self.config_interval_secs,
        )

    def _stage_nbc_fetch(
        self, ctx: CycleContext
    ) -> CycleResult | None:
        """Stage 2: Fetch NBC data for the current quarter-hour.

        Calls get_current_qh on the NBC reader. Always fetches fresh data
        (force=True) regardless of ctx.force: the reader shares the
        app-level EnergyCache whose TTL outlives the 30 s cycle, so a
        TTL-paced read would cache-hit and skip the fetch, letting data
        age toward the stale-data threshold. If the fetch returns None
        (no incomplete quarter-hour), returns CycleResult(status='no_incomplete_qh').
        If samples_used < MIN_SAMPLES_FOR_PREDICTION, returns early with a short
        sleep hint instead of acting on unreliable data.  Otherwise populates
        ctx.qh_name, ctx.predicted_wh, ctx.seconds_remaining, ctx.data_point_at,
        and ctx.now_postfetch, records ``_last_usable_prediction_at``, then
        returns None.
        """
        fetch_start = _time_mod.perf_counter()
        qh_result = self.nbc_reader.get_current_qh(force=True, now=ctx.now)
        if qh_result is None:
            return self._early_exit(
                ctx, "no_incomplete_qh", "no_incomplete_qh",
                DEFAULT_SLEEP_HINT_SECS,
            )
        if (qh_result.samples_used is not None
                and qh_result.samples_used < MIN_SAMPLES_FOR_PREDICTION):
            return self._early_exit(
                ctx, "no_incomplete_qh", "insufficient_samples",
                DEFAULT_SLEEP_HINT_SECS,
            )
        ctx.qh_name = qh_result.qh_name
        ctx.predicted_wh = qh_result.predicted_wh
        ctx.banked_wh = qh_result.raw_wh
        ctx.seconds_remaining = qh_result.seconds_remaining
        ctx.data_point_at = qh_result.data_point_at
        fetch_end = _time_mod.perf_counter()
        ctx.now_postfetch = ctx.now + timedelta(seconds=fetch_end - fetch_start)
        self._last_usable_prediction_at = ctx.now_postfetch
        return None

    @staticmethod
    def _band_hysteresis(
        target_wh: int, band: tuple[int, int] | None
    ) -> int:
        """Return the effective deadband width for *target_wh* and *band*."""
        if band is None:
            return int(abs(target_wh) / 3)
        low, high = band
        return max(target_wh - low, high - target_wh)

    def _refresh_target(self, now: datetime) -> None:
        """Re-resolve the target and band from env and devices.json for *now*.

        Runs every cycle. The ``LOAD_TARGET_WH`` override and the smartmeter
        schedule can both change while the process runs. An injected target
        (``LoadManagerConfig.target_wh`` / ``target_wh_band``) is fixed for
        the manager's lifetime.
        """
        if self._target_static:
            return
        override = self._cfg.load_target_wh_override
        if override is not None:
            if override == self._target_override and self.target_wh_band is None:
                return
            logger.warning(
                "LOAD_TARGET_WH=%s overrides devices.json target_wh, "
                "target_wh_range, and target_wh_schedule",
                override,
            )
            self._target_override = override
            self.target_wh = override
            self.target_wh_band = None
            self.engine.HYSTERESIS_WH = self._band_hysteresis(override, None)
            return
        if self._target_override is not None:
            logger.info(
                "LOAD_TARGET_WH unset — returning to devices.json target",
            )
            self._target_override = None
        setting = device_config.get_target_wh_setting(now)
        band = setting.band
        if setting.target_wh == self.target_wh and band == self.target_wh_band:
            return
        logger.info(
            "target_wh updated target=%s band=%s -> target=%s band=%s",
            self.target_wh, self.target_wh_band,
            setting.target_wh, band,
            extra={
                "event": "target_wh_updated",
                "target_wh": setting.target_wh,
                "band": list(band) if band else None,
            },
        )
        self.target_wh = setting.target_wh
        self.target_wh_band = band
        self.engine.HYSTERESIS_WH = self._band_hysteresis(
            setting.target_wh, band
        )

    def target_wh_at(self, dt: datetime) -> int:
        """Return the target Wh in effect at wall-clock *dt*.

        A target that is fixed for the manager lifetime (an injected target
        or a ``LOAD_TARGET_WH`` override) returns the current value for every
        *dt*. Otherwise the devices.json schedule resolves at *dt*.

        Args:
            dt: Wall-clock time to resolve the target for.

        Returns:
            The aim point in Wh.
        """
        if self._target_static or self._target_override is not None:
            return self.target_wh
        return device_config.get_target_wh_setting(dt).target_wh

    def hysteresis_wh_at(self, dt: datetime) -> int:
        """Return the deadband width in effect at wall-clock *dt*.

        Uses the same fixed-target rule as ``target_wh_at``. With a band the
        width is the farthest distance from the aim to a band edge; without
        one it is ``int(abs(target_wh) / 3)``.

        Args:
            dt: Wall-clock time to resolve the deadband for.

        Returns:
            The deadband width in Wh.
        """
        if self._target_static or self._target_override is not None:
            return self.engine.HYSTERESIS_WH
        setting = device_config.get_target_wh_setting(dt)
        return self._band_hysteresis(setting.target_wh, setting.band)

    def _inside_target_band(self, value: float) -> bool:
        """Return True when *value* needs no action.

        A configured band is absolute and inclusive. Without one, the scalar
        hysteresis width around ``target_wh`` applies.
        """
        if self.target_wh_band is not None:
            low, high = self.target_wh_band
            return low <= value <= high
        return abs(self.target_wh - value) <= self.engine.HYSTERESIS_WH

    def _stage_compute_gap(self, ctx: CycleContext) -> None:
        """Stage 4: Accept fresh data and compute the Wh gap.

        Prunes old effects, records the data point timestamp, computes
        adjusted_wh (prediction adjusted by still-pending effects), and
        gap_wh (target - adjusted). Mutates ctx in place. Always returns
        None (continue pipeline).
        """
        self._refresh_target(ctx.now)
        # Resolve the prediction/settle window now that this cycle's fetch
        # has populated the shared energy cache with quantization data
        # (first resolution wins for the session).
        self.state.apply_prediction_window(self._resolve_prediction_window())
        data_point_at = ctx.data_point_at
        now_postfetch = ctx.now_postfetch
        predicted_wh = ctx.predicted_wh
        seconds_remaining = ctx.seconds_remaining
        assert data_point_at is not None
        assert now_postfetch is not None
        assert predicted_wh is not None
        assert seconds_remaining is not None

        self.state.prune_old_effects(data_point_at, now=now_postfetch)
        self.state.last_data_point_at = data_point_at
        adjusted_wh = self.state.estimated_current_wh(predicted_wh, seconds_remaining)
        gap_wh = self.target_wh - adjusted_wh
        ctx.adjusted_wh = adjusted_wh
        ctx.gap_wh = gap_wh
        self._last_adjusted_wh = adjusted_wh
        self._last_adjusted_wh_at = now_postfetch
        # Feed the trend tracker on the pending-effect-corrected gap so the
        # slope never chases our own actions. Keyed on data_point_at: stale
        # or repeated fetches are ignored inside the tracker, which also
        # resets itself on quarter-hour rollover and over-long data gaps.
        noise_floor = (
            self.engine.HYSTERESIS_WH / seconds_remaining
            if seconds_remaining > 0
            else 0.0
        )
        rate, trusted = self.gap_trend.update(
            data_point_at, gap_wh, noise_floor=noise_floor,
        )
        ctx.gap_trend_wh_per_s = rate if trusted else None
        self._last_gap_trend_wh_per_s = ctx.gap_trend_wh_per_s

    def _stage_commit(self, ctx: CycleContext) -> CycleResult | None:
        """Stage 6: Sentinel check, commit effects, Tesla tracking, hysteresis.

        Returns a CycleResult for early-exit conditions (sentinel, hysteresis)
        or None to continue to _stage_build_result.
        """
        if ctx.sentinel_on:
            return self._early_exit(
                ctx,
                "disabled",
                "sentinel_on",
                self.config_interval_secs,
                qh=ctx.qh_name,
                predicted_wh=ctx.predicted_wh,
                adjusted_wh=ctx.adjusted_wh,
                target_wh=self.target_wh,
                seconds_remaining=ctx.seconds_remaining,
                data_point_at=ctx.data_point_at,
                pending_effects_count=0,
                tesla_state=ctx.tesla_state,
                tesla_fetched=True,
                sentinel_names=list(self.sentinel_names),
                sentinel_on=True,
            )

        # Commit succeeded effects to state
        now_postfetch = ctx.now_postfetch
        assert now_postfetch is not None
        for effect in ctx.succeeded_effects:
            if effect.device_name == "tesla" and effect.action == "set_amps":
                prev_amps = self.state.last_commanded_amps
                if (
                    prev_amps is None
                    and ctx.tesla_state is not None
                    and ctx.tesla_state.current_amps is not None
                ):
                    # Expired/orphaned command (bugs/2026-10-08-tesla-chargeamps.log
                    # c38): the tracker correctly holds None while the car is
                    # actually at N A. Classify direction from live amps so a
                    # 7->5 cut is a decrease (suppress turn_on), not an
                    # increase.
                    prev_amps = ctx.tesla_state.current_amps
                new_amps = effect.target_amps
                self.state.record_tesla_amp_command(new_amps)
                if new_amps is not None and (
                    prev_amps is None or new_amps > prev_amps
                ):
                    effect.direction = "increase"
                    effect.qh_name = ctx.qh_name
                    logger.debug(
                        "Tesla amp increase recorded: %s → %d A "
                        "(settle window starts)",
                        prev_amps,
                        new_amps,
                    )
                elif (
                    new_amps is not None
                    and prev_amps is not None
                    and new_amps < prev_amps
                ):
                    effect.direction = "decrease"
                    effect.qh_name = ctx.qh_name
                    logger.debug(
                        "Tesla amp decrease recorded: %s → %d A "
                        "(post-decrease settle window starts)",
                        prev_amps,
                        new_amps,
                    )
            elif effect.device_name == "tesla" and effect.action in ("turn_off", "turn_on"):
                self.state.record_tesla_amp_command(None)
                self.state.clear_tesla_settle_effects()
                # Our command invalidates any confirmed-charging arbitration
                # verdict — without this the sustained verdict could
                # re-trigger a trim and restart the car we just stopped.
                self.tesla_arbitration.note_commanded_change(
                    now=now_postfetch,
                )
            self.state.add_effect(effect)

        # Sync Tesla entry in devices from live vehicle state.
        # When configured but unavailable (offline / no telemetry yet), keep
        # a grey off entry so the dashboard still lists Tesla.
        self.state.sync_tesla_device_state(ctx.tesla_state)
        if (
            ctx.tesla_state is None
            and self.tesla_ctrl is not None
            and "tesla" not in self.state.devices
        ):
            self.state.set_device_state(
                "tesla",
                DeviceState(
                    name="tesla",
                    actual_state=False,
                    current_amps=None,
                    desired_state=False,
                ),
            )

        # Hysteresis check: configured band, else scalar width.
        gap_wh = ctx.gap_wh
        assert gap_wh is not None
        if self.target_wh_band is not None:
            adjusted_wh = ctx.adjusted_wh
            assert adjusted_wh is not None
            inside_band = self._inside_target_band(adjusted_wh)
        else:
            inside_band = abs(gap_wh) <= self.engine.HYSTERESIS_WH
        if inside_band:
            return self._early_exit(
                ctx,
                "dry-run" if self.dry_run else "ok",
                "hysteresis",
                self.config_interval_secs,
                qh=ctx.qh_name,
                predicted_wh=ctx.predicted_wh,
                adjusted_wh=ctx.adjusted_wh,
                target_wh=self.target_wh,
                gap_wh=gap_wh,
                seconds_remaining=ctx.seconds_remaining,
                data_point_at=ctx.data_point_at,
                pending_effects_count=len(self.state.pending_effects),
                tesla_state=ctx.tesla_state,
                tesla_fetched=True,
                tesla_error=ctx.tesla_error,
                tesla_login_url=ctx.tesla_login_url,
                sentinel_names=list(self.sentinel_names),
                sentinel_on=self.is_sentinel_on(),
            )

        return None

    def _stage_build_result(self, ctx: CycleContext) -> CycleResult:
        """Stage 7 (final): Build candidate details and construct the result.

        Calls _build_candidate_details and _determine_no_action_reason,
        then constructs and returns the final CycleResult. Always returns
        a CycleResult (never None).
        """
        gap_wh = ctx.gap_wh
        seconds_remaining = ctx.seconds_remaining
        assert gap_wh is not None
        assert seconds_remaining is not None

        tesla_configured = self.tesla_ctrl is not None
        active_telemetry = (
            get_telemetry_snapshot() if has_telemetry() else None
        )
        candidate_details = self._build_candidate_details(
            ctx.now, seconds_remaining, ctx.tesla_state,
            ctx.tesla_error, tesla_configured,
        )
        reason = self._determine_no_action_reason(
            ctx.actions,
            gap_wh,
            ctx.now,
            seconds_remaining,
            ctx.tesla_state,
            tesla_configured,
            ctx.tesla_error,
        )
        return CycleResult(
            status="dry-run" if self.dry_run else "ok",
            qh=ctx.qh_name,
            predicted_wh=ctx.predicted_wh,
            adjusted_wh=ctx.adjusted_wh,
            target_wh=self.target_wh,
            actions=ctx.actions,
            diagnostics=CycleDiagnostics(
                gap_wh=gap_wh,
                hysteresis_wh=self.engine.HYSTERESIS_WH,
                target_wh_low=(
                    self.target_wh_band[0] if self.target_wh_band else None
                ),
                target_wh_high=(
                    self.target_wh_band[1] if self.target_wh_band else None
                ),
                seconds_remaining=seconds_remaining,
                data_point_at=ctx.data_point_at,
                reason=reason,
                pending_effects_count=len(self.state.pending_effects),
                candidates=candidate_details,
                tesla_configured=tesla_configured,
                tesla_state=_tesla_state_to_dict(ctx.tesla_state),
                tesla_state_missing_reason=self._tesla_state_missing_reason(
                    ctx.tesla_state, fetched=True
                ),
                tesla_error=ctx.tesla_error,
                tesla_login_url=ctx.tesla_login_url,
                plugs_configured=list(self.plugs.keys()),
                sentinel_names=list(self.sentinel_names),
                sentinel_on=self.is_sentinel_on(),
                telemetry_registered=has_telemetry(),
                active_tesla_telemetry=active_telemetry,
                tesla_command_offline=self._vehicle_offline_this_cycle,
                **self._quantization_diagnostics(),
                **self._gap_trend_diagnostics(),
            ),
            sleep_hint=(
                DEFAULT_SLEEP_HINT_SECS
                if self._vehicle_offline_this_cycle
                else self.config_interval_secs
            ),
            sleep_hint_at=(
                ctx.now_postfetch.isoformat()
                if ctx.now_postfetch else ""
            ),
        )

    def _stage_async_phase(self, ctx: CycleContext) -> None:
        """Stage 5: Run the async portion of the cycle.

        Resets the Tesla controller session, then runs _cycle_async_phase
        via asyncio.run(). Applies the AsyncPhaseResult fields onto ctx,
        overwriting ctx.gap_wh and ctx.adjusted_wh with corrected values
        from the async phase. Always returns None.
        """
        gap_wh = ctx.gap_wh
        adjusted_wh = ctx.adjusted_wh
        now_postfetch = ctx.now_postfetch
        seconds_remaining = ctx.seconds_remaining
        data_point_at = ctx.data_point_at
        assert gap_wh is not None
        assert adjusted_wh is not None
        assert now_postfetch is not None
        assert seconds_remaining is not None

        if self.tesla_ctrl is not None:
            self.tesla_ctrl.reset_session()

        if self.telegram_sender is not None:
            self.telegram_sender.reset_session()
        pre_synced = (
            list(ctx.plug_pre_sync_external)
            if ctx.plug_pre_sync_done
            else None
        )
        res = asyncio.run(
            self._cycle_async_phase(
                gap_wh, adjusted_wh, now_postfetch, seconds_remaining,
                self.dry_run, data_point_at=data_point_at,
                pre_synced_external=pre_synced,
                banked_wh=ctx.banked_wh,
            )
        )
        ctx.tesla_state = res.tesla_state
        ctx.tesla_error = res.tesla_error
        ctx.tesla_login_url = res.tesla_login_url
        ctx.succeeded_effects = res.succeeded_effects
        ctx.actions = res.actions
        ctx.gap_wh = res.gap_wh
        ctx.adjusted_wh = res.adjusted_wh
        ctx.sentinel_on = res.sentinel_on

    def _remember_tesla_at_home(
        self, at_home: bool, now: datetime,
    ) -> bool:
        """Store a location-resolved at_home value with its observation time."""
        self._last_tesla_at_home = at_home
        self._last_tesla_at_home_at = now
        return at_home

    def _cached_tesla_at_home(self, now: datetime) -> bool | None:
        """Return the cached at_home value when it is still within its TTL."""
        if self._last_tesla_at_home is None:
            return None
        observed_at = self._last_tesla_at_home_at
        if observed_at is None:
            return self._last_tesla_at_home
        age = (now - observed_at).total_seconds()
        if age > TESLA_AT_HOME_TTL_SECS:
            logger.debug(
                "Tesla at_home cache expired: age=%.0fs ttl=%ds",
                age, TESLA_AT_HOME_TTL_SECS,
            )
            return None
        return self._last_tesla_at_home

    def _refresh_tesla_display_from_telemetry(self) -> None:
        """Sync the dashboard Tesla entry from live telemetry only.

        Only the commit stage syncs the ``devices["tesla"]`` entry (via
        ``sync_tesla_device_state``), so cycles that early-exit at pending
        check leave a stale entry behind — e.g. a first-cycle REST
        ``charging 5A`` that later telemetry contradicts
        (bugs/2026-09-09-tesla-ghost.log showed a stuck ``tesla (5)``).
        Refresh the display entry from the telemetry snapshot so the
        dashboard tracks live state even when no decision is made.

        Telemetry-only: never touches REST or the network. Uncorroborated
        amps (no charging state) display as idle via the same ghost-guard
        rule as the async phase, except when the amps echo an active
        command (see _commanded_charge_echo). The display path reports the
        same arbitration events as the async phase, so zero or absent amps
        and corroborated idle clear the verdict here too. When ``at_home``
        is unseeded and ``Location`` is absent, the display is left alone
        for the async phase REST fallback to resolve.
        """
        if self.tesla_ctrl is None or not has_telemetry():
            return
        now = self._clock.now()
        snapshot = get_telemetry_snapshot()
        state = tesla_state_from_snapshot(snapshot)
        if state is not None:
            if not state.is_charging:
                self.tesla_arbitration.note_corroborated_idle(now=now)
            if "Location" in snapshot:
                self._remember_tesla_at_home(state.at_home, now)
            else:
                cached_at_home = self._cached_tesla_at_home(now)
                if cached_at_home is None:
                    return
                if not state.at_home:
                    state = TeslaState(
                        is_charging=state.is_charging,
                        current_amps=state.current_amps,
                        plugged_in=state.plugged_in,
                        at_home=cached_at_home,
                    )
            self.state.sync_tesla_device_state(state)
            return
        echo = self._commanded_charge_echo(snapshot, now=now)
        if echo is not None:
            self.state.sync_tesla_device_state(echo)
            return
        reported = parse_charge_amps(snapshot.get("ChargeAmps"))
        self.tesla_arbitration.observe_amps(reported, now=now)
        if reported is not None and reported > 0:
            sustained = self._arbitration_sustain(snapshot, reported, now)
            if sustained is not None:
                self.state.sync_tesla_device_state(sustained)
                return
        if "Location" in snapshot:
            at_home = self._remember_tesla_at_home(
                _compute_at_home_from_location(snapshot), now,
            )
        else:
            cached_at_home = self._cached_tesla_at_home(now)
            if cached_at_home is not None:
                at_home = cached_at_home
            elif self._last_tesla_at_home is not None:
                # Expired cache: show the conservative value, not the old one.
                self.state.sync_tesla_device_state(
                    _not_charging_state(at_home=False)
                )
                return
            else:
                return
        self.state.sync_tesla_device_state(_not_charging_state(at_home=at_home))

    def _sync_plugs_for_dashboard(self, ctx: CycleContext) -> None:
        """Poll plug controllers so early exits still show fresh state.

        The async phase reuses this poll instead of re-polling (see
        ``plug_pre_sync_done`` on CycleContext), so each cycle issues
        one controller round-trip per plug. This refresh reuses the
        full ``_sync_plug_states`` reconcile (desired/actual update,
        synthetic pending effects for NBC math, runtime books).
        External flips observed here are alerted immediately with the
        raw prediction since an early exit has no corrected gap yet;
        the async phase must not re-queue them.

        TTL gate: waiting cycles run every 5s for fresh metrics
        (``EnergyCache.sleep_interval_adjust``), so polling the plug
        controllers every cycle would storm the plug API. The
        pre-gate poll therefore runs at most once per
        ``config_interval_secs``; inside that window it is skipped
        and ``plug_pre_sync_done`` stays False. That is safe because
        ``_stage_async_phase`` then passes ``pre_synced_external=None``
        and Stage 5 re-syncs via ``_async_sync_and_check_sentinel``
        before any decision, so decision cycles always see fresh
        plug state. Staleness is bounded by the TTL (default 30s).

        Args:
            ctx: Current pipeline context (provides predicted_wh and
                timestamps for the alert fallback; carries the
                pre-sync result to Stage 5).
        """
        now_ref = ctx.now_postfetch if ctx.now_postfetch is not None else ctx.now
        if self._last_plug_sync_at is not None:
            elapsed = (now_ref - self._last_plug_sync_at).total_seconds()
            if elapsed < float(self.config_interval_secs):
                logger.debug(
                    "Skipping pre-gate plug sync: last sync %.1fs ago "
                    "(TTL %.1fs)",
                    elapsed,
                    float(self.config_interval_secs),
                )
                return
        try:
            external = asyncio.run(self._sync_plug_states())
        except Exception:  # pylint: disable=broad-exception-caught
            logger.warning("Pre-gate plug sync failed", exc_info=True)
            return
        ctx.plug_pre_sync_done = True
        ctx.plug_pre_sync_external = list(external)
        if not external:
            return
        predicted_wh = ctx.predicted_wh
        if predicted_wh is None:
            predicted_wh = float(self.target_wh)
        now = ctx.now_postfetch if ctx.now_postfetch is not None else ctx.now
        self._queue_surplus_notification(
            actions=external,
            predicted_wh=predicted_wh,
            target_wh=self.target_wh,
            dry_run=self.dry_run,
            now=now,
        )

    def _commanded_charge_echo(
        self, snapshot: dict[str, Any], now: datetime | None = None,
    ) -> TeslaState | None:
        """Confirm charging from live amps echoing our active command.

        Some fleet-telemetry feeds only ever deliver ``ChargeAmps`` — no
        ``DetailedChargeState``/``ChargeState`` corroboration can arrive
        (bugs/2026-09-11-tesla-ghost-c.log: every snapshot is
        ``['ChargeAmps']``). Positive amps alone can't distinguish the
        idle pilot ghost from real draw, but amps reported while we hold
        an active, unconfirmed command are the car answering us — trust
        them at face value, including mid-ramp values below the commanded
        level (the settle math credits just the unconfirmed portion).

        Requires ``last_commanded_amps is not None``: retained/stale amps
        after a reboot meet a fresh ``None`` command and stay rejected,
        as do never-commanded ghost amps. Any positive report counts —
        exact equality with the command is not required.

        Args:
            snapshot: Telemetry snapshot dict.
            now: Current wall-clock time for the at_home TTL check. Falls
                back to the injected clock when None.

        Returns:
            Charging ``TeslaState`` at the reported amps (``at_home``
            preserved), or ``None`` when there is no active command, no
            positive amps, or ``at_home`` can be neither read nor
            preserved.
        """
        if self.state.last_commanded_amps is None:
            return None
        reported = parse_charge_amps(snapshot.get("ChargeAmps"))
        if reported is None or reported <= 0:
            return None
        effective_now = now if now is not None else self._clock.now()
        if "Location" in snapshot:
            at_home = self._remember_tesla_at_home(
                _compute_at_home_from_location(snapshot), effective_now,
            )
        else:
            cached_at_home = self._cached_tesla_at_home(effective_now)
            if cached_at_home is None:
                return None
            at_home = cached_at_home
        return TeslaState(
            is_charging=True,
            current_amps=reported,
            plugged_in=True,
            at_home=at_home,
        )

    def _arbitration_sustain(
        self, snapshot: dict[str, Any], reported_amps: int, now: datetime,
    ) -> TeslaState | None:
        """Report charging from a fresh REST arbitration verdict.

        Read-only: the machine owns the verdict and every transition. The
        caller must pass positive ``reported_amps``; ``observe_amps()`` owns
        the zero-amps clear.

        Args:
            snapshot: Telemetry snapshot dict.
            reported_amps: Parsed positive ChargeAmps value.
            now: Current time for the cooldown check.

        Returns:
            Charging ``TeslaState`` at ``reported_amps``, or ``None``
            when no fresh confirmed verdict exists.
        """
        if not self.tesla_arbitration.sustains(now):
            return None
        if "Location" in snapshot:
            at_home = self._remember_tesla_at_home(
                _compute_at_home_from_location(snapshot), now,
            )
        else:
            cached_at_home = self._cached_tesla_at_home(now)
            if cached_at_home is None:
                return None
            at_home = cached_at_home
        return TeslaState(
            is_charging=True,
            current_amps=reported_amps,
            plugged_in=True,
            at_home=at_home,
        )

    async def _arbitrate_tesla_state_from_rest(
        self, snapshot: dict[str, Any], now: datetime | None = None,
    ) -> TeslaState | None:
        """Resolve ambiguous telemetry with an authoritative REST poll.

        Positive but uncorroborated ChargeAmps with no active command is
        ambiguous: idle pilot ghost vs. a real externally-started session
        (load manager never starts charging itself, so every session
        begins this way). Only a REST ``charge_state`` read — whose
        ``charging_state`` enum is authoritative — can tell them apart.
        Each poll can wake a sleeping car and costs quota, so polls are
        spaced at least ``TESLA_ARBITRATION_COOLDOWN_SECS`` apart; between
        polls the last confirmed answer is sustained (see
        :meth:`_arbitration_sustain`). A negative answer is also latched
        for the cooldown so ghost periods don't poll-storm. The verdict and
        poll clock live in :class:`RestArbitrationMachine`.

        Skipped entirely outside the configured tesla.time_range window:
        the state would be discarded by eligibility filtering anyway, so
        no quota is spent.

        Args:
            snapshot: Telemetry snapshot dict.
            now: Current wall-clock time for the time-range check and
                cooldown math. Falls back to the injected clock when None.

        Returns:
            ``TeslaState`` when arbitration confirms charging (fresh poll
            or sustained verdict), else ``None`` (idle ghost-guard applies).
        """
        effective_now = now if now is not None else self._clock.now()
        if not self._is_tesla_in_range(effective_now):
            return None
        reported = parse_charge_amps(snapshot.get("ChargeAmps"))
        self.tesla_arbitration.observe_amps(reported, now=effective_now)
        if reported is None or reported <= 0:
            return None
        if not isinstance(self.tesla_ctrl, RealTeslaController):
            return None
        sustained = self._arbitration_sustain(
            snapshot, reported, effective_now,
        )
        if sustained is not None:
            return sustained
        if not self.tesla_arbitration.needs_poll(effective_now):
            return None
        logger.debug(
            "tesla REST arbitration: polling charge_state for "
            "uncorroborated amps=%d",
            reported,
        )
        rest_state = await self.tesla_ctrl._init_from_rest(snapshot=None)  # noqa: SLF001
        if rest_state is not None and rest_state.is_charging:
            self.tesla_arbitration.record_answer(
                effective_now, charging=True,
            )
            self._remember_tesla_at_home(rest_state.at_home, effective_now)
            return rest_state
        if rest_state is not None:
            # Definitive idle answer: latch the cooldown so ghost periods
            # don't poll-storm.
            self.tesla_arbitration.record_answer(
                effective_now, charging=False,
            )
            return None
        # Transport failure (408 offline, timeouts — bugs/2026-10-08-tesla-ghost.log
        # c95): not an answer. Leave the timestamp and verdict untouched so the
        # next cycle retries instead of serving a latched idle for 5 minutes
        # while the car is actually charging.
        self.tesla_arbitration.record_transport_failure()
        return None

    def _stage_pending_check(
        self, ctx: CycleContext
    ) -> CycleResult | None:
        """Stage 3: Check whether NBC data is stale or pending effects
        are not yet reflected in the prediction.

        Refreshes the dashboard Tesla entry from live telemetry and the
        plug entries from their controllers first so early exits don't
        leave a stale display behind (bugs/2026-10-03-plug-status-delay.log
        showed sentinel + water heater stuck ON for ~4 min while
        external_tesla_charge gates blocked the only plug poll), then
        runs the gates. When force=True, bypasses all checks and returns
        None immediately. Otherwise returns a CycleResult for early-exit
        conditions or None to continue the pipeline.
        """
        self._refresh_tesla_display_from_telemetry()
        self._sync_plugs_for_dashboard(ctx)
        if ctx.force:
            return None

        now_postfetch = ctx.now_postfetch
        data_point_at = ctx.data_point_at
        seconds_remaining = ctx.seconds_remaining
        assert now_postfetch is not None  # guaranteed by Stage 2

        tesla_configured = self.tesla_ctrl is not None

        if data_point_at is None:
            # No incomplete QH — no candidates to report.
            return self._early_exit(
                ctx, "no_incomplete_qh", "no_incomplete_qh",
                DEFAULT_SLEEP_HINT_SECS,
            )

        # Stale-data gate: data_point_age > STALE_DATA_THRESHOLD_SECS (accounting for Emporia lag).
        data_lag = self.nbc_reader.get_data_lag_secs()
        if now_postfetch - data_point_at > timedelta(seconds=STALE_DATA_THRESHOLD_SECS):
            pruned = self.state.prune_old_effects(data_point_at, now_postfetch)
            if pruned > 0:
                logger.debug("Pruned %d old pending effects (stale check)", pruned)
            pending_count = self.state.pending_since_count(data_point_at)
            candidate_details = self._build_candidate_details(
                now_postfetch, seconds_remaining or 0, None, None, tesla_configured
            )
            logger.warning(
                "cycle_stale_data data_lag=%ds pending_effects=%d data_point_at=%s",
                data_lag, pending_count, data_point_at.isoformat(),
                extra={"event": "cycle_stale_data", "data_lag_secs": data_lag,
                       "pending_effects_count": pending_count, "reason": "stale_data",
                       "data_point_at": data_point_at.isoformat()},
            )
            return self._early_exit(
                ctx,
                "stale_data",
                "stale_data",
                DEFAULT_SLEEP_HINT_SECS,
                seconds_remaining=seconds_remaining,
                data_point_at=data_point_at,
                pending_effects_count=pending_count,
                candidates=candidate_details,
            )

        # QH boundary check: data_point_at must fall within current quarter-hour.
        current_qh_start, _ = NBCPeriod.current_qh_window(now_postfetch)
        if data_point_at < current_qh_start:
            pruned = self.state.prune_old_effects(data_point_at, now_postfetch)
            if pruned > 0:
                logger.debug("Pruned %d old pending effects (previous QH)", pruned)
            candidate_details = self._build_candidate_details(
                now_postfetch, seconds_remaining or 0, None, None, tesla_configured
            )
            logger.warning(
                "cycle_previous_qh data_point_at=%s pending_effects=%d",
                data_point_at.isoformat(), len(self.state.pending_effects),
                extra={"event": "cycle_previous_qh", "data_point_at": data_point_at.isoformat(),
                       "pending_effects_count": len(self.state.pending_effects)},
            )
            return self._early_exit(
                ctx,
                "stale_data",
                "previous_qh",
                DEFAULT_SLEEP_HINT_SECS,
                seconds_remaining=seconds_remaining,
                data_point_at=data_point_at,
                pending_effects_count=len(self.state.pending_effects),
                candidates=candidate_details,
            )

        # ── Tesla charge-state divergence check ────────────────────────────
        # When the Tesla is drawing significant amps and we didn't command it,
        # the charging may have started externally after the last NBC data
        # point.  In that case the prediction doesn't include this load, so
        # wait for fresh data before making any decisions. ChargeAmps alone
        # is not enough: it is the pilot setting and holds its last value
        # when idle (bugs/2026-09-09-tesla-ghost.log) — require a
        # corroborating charging state (DetailedChargeState or ChargeState).
        if tesla_configured:
            charge_last_update = get_field_update_at("ChargeAmps")
            if charge_last_update is not None and charge_last_update > data_point_at:
                snapshot = get_telemetry_snapshot()
                charge_amps = parse_charge_amps(snapshot.get("ChargeAmps"))
                if (
                    charge_amps is not None
                    and charge_amps > 0
                    and telemetry_indicates_charging(snapshot)
                    and self.state.last_commanded_amps is None
                ):
                    candidate_details = self._build_candidate_details(
                        now_postfetch, seconds_remaining or 0, None, None,
                        tesla_configured,
                    )
                    logger.warning(
                        "cycle_tesla_external_charge charge_amps=%s "
                        "charge_seen_at=%s data_point_at=%s",
                        charge_amps, charge_last_update.isoformat(),
                        data_point_at.isoformat(),
                        extra={"event": "cycle_tesla_external_charge",
                               "charge_amps": charge_amps,
                               "charge_seen_at": charge_last_update.isoformat(),
                               "data_point_at": data_point_at.isoformat()},
                    )
                    wait_hint, wait_hint_at = self._waiting_sleep_hint(
                        seconds_remaining, now_postfetch
                    )
                    return self._early_exit(
                        ctx,
                        "waiting_for_fresh_data",
                        "external_tesla_charge",
                        wait_hint,
                        seconds_remaining=seconds_remaining,
                        data_point_at=data_point_at,
                        pending_effects_count=len(self.state.pending_effects),
                        candidates=candidate_details,
                        sleep_hint_at=wait_hint_at,
                    )

        if self.state.has_pending_effect_since(data_point_at):
            self.state.prune_old_effects(data_point_at, now_postfetch)
            pending_count = len(self.state.pending_effects)
            candidate_details = self._build_candidate_details(
                now_postfetch, seconds_remaining or 0, None, None, tesla_configured
            )
            logger.info(
                "cycle_waiting_for_fresh_data pending_effects=%d seconds_remaining=%s",
                pending_count, seconds_remaining,
                extra={"event": "cycle_waiting_for_fresh_data",
                       "pending_effects_count": pending_count,
                       "seconds_remaining": seconds_remaining},
            )
            wait_hint, wait_hint_at = self._waiting_sleep_hint(
                seconds_remaining, now_postfetch
            )
            return self._early_exit(
                ctx,
                "waiting_for_fresh_data",
                "waiting_for_fresh_data",
                wait_hint,
                seconds_remaining=seconds_remaining,
                data_point_at=data_point_at,
                pending_effects_count=pending_count,
                candidates=candidate_details,
                sleep_hint_at=wait_hint_at,
            )

        return None

    def _disabled_reason(self, source: str) -> str:
        """Return a human-readable reason string for disabled status.

        Returns:
            "disabled" when enabled is False, or
            "outside_time_range(HH:MM-HH:MM)" when outside the configured window.
        """
        if isinstance(self.enabled, tuple):
            start_str = self.enabled[0].strftime("%H:%M")
            end_str = self.enabled[1].strftime("%H:%M")
            return f"[{source}] outside_time_range({start_str}-{end_str})"
        return "disabled"

    def _local_time(self, now: datetime) -> datetime:
        """Convert a timestamp to device-local wall time.

        Naive inputs are interpreted as device-local wall time; aware
        inputs are converted. Single home for the timezone resolution
        shared by is_enabled_at() and _is_device_in_time_range().

        Args:
            now: The moment to convert.

        Returns:
            The same moment in the device timezone.
        """
        tz_name = device_config.get_timezone()
        try:
            local_tz = pytz.timezone(tz_name)
        except pytz.exceptions.UnknownTimeZoneError:
            local_tz = pytz.timezone("America/Los_Angeles")
        if now.tzinfo is None:
            return local_tz.localize(now)
        return now.astimezone(local_tz)

    def _eligible_plugs(
        self, now: datetime
    ) -> tuple[dict[str, PlugConfig], list[str]]:
        """Split plugs into engine-eligible and out-of-range names.

        Sentinels never participate in decisions; per-device time ranges
        filter the rest. Single home for the eligibility filter.

        Args:
            now: Current datetime.

        Returns:
            Tuple of (eligible plugs by name, out-of-range plug names).
        """
        eligible: dict[str, PlugConfig] = {}
        outside_range: list[str] = []
        for name, plug in self.plugs.items():
            if name in self.sentinel_names:
                continue  # sentinels never participate in decisions
            if self._is_device_in_time_range(now, plug.time_range):
                eligible[name] = plug
            else:
                outside_range.append(name)
        return eligible, outside_range

    def is_sentinel_on(self) -> bool:
        """Return True when any sentinel device is currently on.

        Single home for the sentinel check shared by the async phase,
        the commit stage, and the result builder.
        """
        return any(
            self.state.devices.get(name, DeviceState(name=name)).actual_state
            is True
            for name in self.sentinel_names
        )

    def _is_tesla_in_range(self, now: datetime) -> bool:
        """Check if Tesla is within its configured time range, if any.

        Args:
            now: Current datetime.

        Returns:
            True when no Tesla config/time range exists or now is inside it.
        """
        # Prefer the REST config when present (it carries the same JSON
        # settings); fall back to the device settings so telemetry-only
        # deployments still honor devices.json.
        time_range = (
            self.tesla_config.time_range
            if self.tesla_config is not None
            else self.tesla_settings.time_range
        )
        return self._is_device_in_time_range(now, time_range)

    def _tesla_state_missing_reason(
        self, tesla_state: TeslaState | None, *, fetched: bool
    ) -> str | None:
        """Explain a missing Tesla state, or return None when none is missing.

        ``tesla_state=None`` alone cannot be read as "not charging": a cycle
        that exits before the Tesla async phase never queried the car, while
        a full cycle that ran the phase and still has no state found it
        configured but unavailable (offline / no telemetry yet — the path
        that deliberately keeps a grey off dashboard entry). Recording which
        one happened keeps that meaning in the log instead of leaving it to
        be inferred from the cycle status.

        Args:
            tesla_state: Tesla state the cycle has, or None.
            fetched: Whether the Tesla async phase ran this cycle.

        Returns:
            "not_reached" before the phase, "unavailable" when it ran and
            produced no state, or None when a state is present or Tesla is
            not configured.
        """
        if self.tesla_ctrl is None or tesla_state is not None:
            return None
        return "unavailable" if fetched else "not_reached"

    def _early_exit(
        self,
        ctx: CycleContext,
        status: CycleStatus,
        reason: str,
        sleep_hint: float,
        *,
        qh: str | None = None,
        predicted_wh: float | None = None,
        adjusted_wh: float | None = None,
        target_wh: int | None = None,
        gap_wh: float | None = None,
        seconds_remaining: int | None = None,
        data_point_at: datetime | None = None,
        pending_effects_count: int | None = None,
        candidates: list[CandidateDetail] | None = None,
        tesla_state: TeslaState | None = None,
        tesla_fetched: bool = False,
        tesla_error: str | None = None,
        tesla_login_url: str | None = None,
        sentinel_names: list[str] | None = None,
        sentinel_on: bool = False,
        sleep_hint_at: str | None = None,
    ) -> CycleResult:
        """Build an early-exit CycleResult with shared diagnostics defaults.

        Fills hysteresis, target default, plug list, Tesla-configured flag,
        and quantization diagnostics identically for every pipeline
        short-circuit so stages only pass what differs.

        Args:
            ctx: Current pipeline context (provides the sleep_hint_at
                default: now_postfetch when set, else now).
            status: Cycle status for the result.
            reason: Human-readable short-circuit reason.
            sleep_hint: Seconds to wait before the next cycle.
            qh: Current quarter-hour identifier, if known.
            predicted_wh: Raw NBC prediction, if known.
            adjusted_wh: Pending-effect-adjusted prediction, if known.
            target_wh: Target Wh threshold, if known.
            gap_wh: Predicted surplus/deficit, if known.
            seconds_remaining: Seconds left in the current QH, if known.
            data_point_at: Most recent NBC data point, if known.
            pending_effects_count: Pending effects at exit time, if known.
            candidates: Candidate device details, if computed.
            tesla_state: Tesla state snapshot, if available.
            tesla_fetched: Whether the Tesla async phase already ran, so a
                missing state means "unavailable" ("not_reached" otherwise).
            tesla_error: Tesla error message, if any.
            tesla_login_url: Tesla OAuth URL, if re-auth is needed.
            sentinel_names: Sentinel plug names, if relevant.
            sentinel_on: True when a sentinel device is on.
            sleep_hint_at: ISO-8601 wake timestamp; defaults from ctx.

        Returns:
            CycleResult with diagnostics attached.
        """
        if sleep_hint_at is None:
            sleep_hint_at = _sleep_hint_at_iso(ctx)
        return CycleResult(
            status=status,
            qh=qh,
            predicted_wh=predicted_wh,
            adjusted_wh=adjusted_wh,
            target_wh=target_wh,
            actions=[],
            diagnostics=CycleDiagnostics(
                gap_wh=gap_wh,
                hysteresis_wh=self.engine.HYSTERESIS_WH,
                target_wh_low=(
                    self.target_wh_band[0] if self.target_wh_band else None
                ),
                target_wh_high=(
                    self.target_wh_band[1] if self.target_wh_band else None
                ),
                seconds_remaining=seconds_remaining,
                data_point_at=data_point_at,
                reason=reason,
                pending_effects_count=pending_effects_count,
                tesla_configured=self.tesla_ctrl is not None,
                tesla_state=_tesla_state_to_dict(tesla_state),
                tesla_state_missing_reason=self._tesla_state_missing_reason(
                    tesla_state, fetched=tesla_fetched
                ),
                tesla_error=tesla_error,
                tesla_login_url=tesla_login_url,
                plugs_configured=list(self.plugs.keys()),
                candidates=candidates,
                sentinel_names=sentinel_names,
                sentinel_on=sentinel_on,
                **self._quantization_diagnostics(),
                **self._gap_trend_diagnostics(),
            ),
            sleep_hint=sleep_hint,
            sleep_hint_at=sleep_hint_at,
            candidates=candidates,
        )

    def _waiting_sleep_hint(
        self, seconds_remaining: int | None, now: datetime
    ) -> tuple[float, str]:
        """Short sleep hint capped at the prediction window, with wake time.

        Used by waiting_for_fresh_data exits so the next cycle re-checks
        promptly instead of sleeping a full interval.

        Args:
            seconds_remaining: Seconds left in the current QH, if known.
            now: Base time for the wake timestamp.

        Returns:
            Tuple of (sleep_hint_secs, sleep_hint_at_iso).
        """
        hint = min(seconds_remaining or 0, self._resolve_prediction_window())
        return hint, (now + timedelta(seconds=hint)).isoformat()

    def _is_device_in_time_range(
        self, now: datetime, time_range: tuple[time, time] | None
    ) -> bool:
        """Check if the current time is within a configured time range.

        Args:
            now: current datetime.
            time_range: (start, end) tuple from config, or None (always in range).

        Returns:
            True if the device has no time restriction or current time falls
            within [start, end). False if outside the configured window.
        """
        if time_range is None:
            return True
        start_time, end_time = time_range
        current_time = self._local_time(now).time()

        in_range = start_time <= current_time < end_time
        return in_range

    def _build_candidate_details(
        self,
        now: datetime,
        seconds_remaining: int,
        tesla_state: TeslaState | None,
        _tesla_error: str | None,
        tesla_configured: bool,
    ) -> list[CandidateDetail]:
        """Build per-device diagnostics for visibility into decisions.

        Args:
            now: current datetime.
            seconds_remaining: Seconds left in current quarter-hour.
            tesla_state: Tesla state if available.
            _tesla_error: Error message if Tesla state fetch failed (reserved).
            tesla_configured: Whether a Tesla controller is configured.

        Returns:
            List of CandidateDetail objects for all plugs and optionally Tesla.
        """
        candidate_details: list[CandidateDetail] = []
        for name, plug in self.plugs.items():
            dev_state = self.state.devices.get(name)
            # For diagnostics, show whether the device can toggle in the
            # relevant direction: turn-off debounce for devices currently on,
            # turn-on debounce for devices currently off or unknown.
            currently_on = dev_state is not None and dev_state.desired_state is True
            can_toggle = self.state.can_toggle(name, now, turning_on=not currently_on)
            power = plug.power_watts if plug.power_watts is not None else 0.0
            capacity_wh = StateTracker.watts_to_wh(power, seconds_remaining)

            fields: dict[str, Any] = {
                "device_type": "plug",
                "name": name,
                "power_watts": plug.power_watts,
                "capacity_wh": round(capacity_wh, 1),
                "can_toggle": can_toggle,
            }
            if not self._is_device_in_time_range(now, plug.time_range):
                if getattr(plug, "shed_outside_range", False):
                    fields["reason"] = "outside_time_range_shed_only"
                else:
                    fields["reason"] = "outside_time_range"
            if dev_state:
                fields["desired_state"] = dev_state.desired_state
                fields["actual_state"] = dev_state.actual_state
            candidate_details.append(CandidateDetail(**fields))  # type: ignore[arg-type]

        # Add Tesla to candidate details when configured
        if tesla_configured:
            tesla_fields: dict[str, Any] = {
                "device_type": "tesla",
                "name": "tesla",
                "power_watts": None,
                "capacity_wh": 0.0,
                "can_toggle": False,
            }
            if tesla_state is not None:
                tesla_fields["state_available"] = True
                tesla_fields["is_charging"] = tesla_state.is_charging
                tesla_fields["current_amps"] = tesla_state.current_amps
                tesla_fields["plugged_in"] = tesla_state.plugged_in
                tesla_fields["at_home"] = tesla_state.at_home
            if not self._is_tesla_in_range(now):
                tesla_fields["reason"] = "outside_time_range"
            candidate_details.append(CandidateDetail(**tesla_fields))  # type: ignore[arg-type]

        return candidate_details

    def _determine_no_action_reason(
        self,
        results: list[PendingEffect],
        gap_wh: float,
        now: datetime,
        seconds_remaining: int,
        tesla_state: TeslaState | None,
        tesla_configured: bool,
        tesla_error: str | None,
    ) -> str:
        """Determine specific reason when no actions were taken.

        Args:
            results: List of executed action PendingEffect objects.
            gap_wh: The Wh gap (positive = surplus, negative = deficit).
            now: current datetime.
            seconds_remaining: seconds remaining in NBC period.
            tesla_state: Tesla state if available.
            tesla_configured: Whether a Tesla controller is configured.
            tesla_error: Error message if Tesla state fetch failed.

        Returns:
            Reason string explaining why no actions were taken.
        """
        if results:
            return "ok"

        gap_positive = gap_wh > 0
        has_eligible = False
        has_too_large = False

        for name, plug in self.plugs.items():
            if name in self.sentinel_names:
                continue  # sentinels never participate in decisions
            if not self.state.can_toggle(name, now):
                continue
            if not self._is_device_in_time_range(now, plug.time_range):
                # Shed-enabled plugs count as eligible on deficit (they can
                # still be turned off outside their window), never on surplus.
                if not (
                    not gap_positive
                    and getattr(plug, "shed_outside_range", False)
                ):
                    continue
            dev_state = self.state.devices.get(name)
            # All plugs are eligible: turn-on when off/unknown, turn-off when on
            if gap_positive:
                eligible = dev_state is None or dev_state.desired_state is False
            else:
                eligible = dev_state is not None and dev_state.desired_state is True

            if eligible:
                has_eligible = True
                power = plug.power_watts if plug.power_watts is not None else 0.0
                capacity_wh = StateTracker.watts_to_wh(
                    power, seconds_remaining
                )
                abs_gap = abs(gap_wh)
                if capacity_wh > abs_gap:
                    has_too_large = True

        # Check Tesla eligibility for turn-off scenarios
        if not gap_positive and tesla_state is not None:
            if self._is_tesla_in_range(now) and tesla_state.is_charging:
                has_eligible = True

        if not has_eligible:
            if tesla_configured and tesla_error is not None:
                return "no_eligible_tesla_unavailable"
            return "no_eligible"
        if has_too_large:
            return "loads_too_large"
        return "no_candidates"

    @staticmethod
    def _seconds_remaining(cycle_result: CycleResult) -> float:
        """Extract seconds_remaining from a CycleResult diagnostics.

        Args:
            cycle_result: The CycleResult from run_cycle().

        Returns:
            The seconds remaining in the current quarter-hour.
        """
        diagnostics = cycle_result.diagnostics
        if diagnostics is not None:
            return float(diagnostics.seconds_remaining or 0)
        return 0.0

    async def _fetch_tesla_state_async(
        self, now: datetime | None = None,
    ) -> tuple[TeslaState | None, str | None, str | None]:
        """Fetch Tesla charging state from MQTT telemetry, with REST fallback.

        Tries MQTT telemetry first. If telemetry is not yet available, delegates
        to the controller's ``init_tesla_state(timeout=0)`` which skips the
        telemetry wait (the fast path already checked) and jumps directly to
        the REST API fallback.
        The result is cached on the controller so subsequent calls are fast.

        Outside the configured tesla.time_range window the REST fallback
        and REST arbitration are skipped (telemetry is free MQTT and is
        still used): the state would be discarded by eligibility filtering
        anyway, so no vehicle-API quota is spent.

        Args:
            now: Current wall-clock time for the time-range check. Falls
                back to the injected clock when None.

        Returns:
            Tuple of (tesla_state, tesla_error, tesla_login_url).
        """
        if self.tesla_ctrl is None:
            return None, None, None

        effective_now = now if now is not None else self._clock.now()
        tesla_in_range = self._is_tesla_in_range(effective_now)

        # Fast path: use live telemetry state whenever available.
        telemetry_state: TeslaState | None = None
        telemetry_snapshot: dict[str, Any] | None = None
        if has_telemetry():
            telemetry_snapshot = get_telemetry_snapshot()
            telemetry_state = tesla_state_from_snapshot(telemetry_snapshot)
            if telemetry_state is not None:
                if not telemetry_state.is_charging:
                    # Corroborated idle (e.g. DetailedChargeState Complete
                    # while the pilot lingers): authoritative, so drop any
                    # stale arbitration verdict.
                    self.tesla_arbitration.note_corroborated_idle(
                        now=effective_now,
                    )
                # Track at_home from Location snapshots; preserve the last
                # known at_home for a bounded TTL when Location is absent so
                # the requires_home_check gate doesn't block Tesla decisions
                # on a brief telemetry gap, but does not trust it forever.
                if "Location" in telemetry_snapshot:
                    self._remember_tesla_at_home(
                        telemetry_state.at_home, effective_now,
                    )
                    return telemetry_state, None, None
                cached_at_home = self._cached_tesla_at_home(effective_now)
                if cached_at_home is not None:
                    if not telemetry_state.at_home:
                        telemetry_state = TeslaState(
                            is_charging=telemetry_state.is_charging,
                            current_amps=telemetry_state.current_amps,
                            plugged_in=telemetry_state.plugged_in,
                            at_home=cached_at_home,
                        )
                    return telemetry_state, None, None
                # _last_tesla_at_home is None (never seeded) and Location is
                # absent — fall through to REST fallback to seed it.
                # This handles the bootstrapping race where ChargeAmps arrives
                # (15s interval) before Location (120s interval) so the
                # telemetry fast path would otherwise return at_home=False
                # without ever reaching the REST fallback below.
                # Outside the tesla time range there is no REST seeding —
                # return the telemetry state as-is (eligibility drops it).
                if not tesla_in_range:
                    return telemetry_state, None, None
            else:
                # Live telemetry is present but reports no corroborated
                # charging state. Before declaring idle, check the command
                # echo: positive amps under an active command are the car
                # answering us (bugs/2026-09-11-tesla-ghost-c.log).
                echo = self._commanded_charge_echo(
                    telemetry_snapshot, now=effective_now,
                )
                if echo is not None:
                    return echo, None, None
                # No echo: arbitrate positive amps via REST (an external
                # session we never commanded looks exactly like the pilot
                # ghost on this feed). Skipped outside the tesla time
                # range — _arbitrate_* also guards, this avoids the call.
                arbitrated = await self._arbitrate_tesla_state_from_rest(
                    telemetry_snapshot, now=effective_now
                )
                if arbitrated is not None:
                    return arbitrated, None, None
                # No echo: no DetailedChargeState AND no positive ChargeAmps
                # (or uncommanded ghost amps), so the vehicle is NOT charging
                # / is disconnected. Do NOT fall all the way through to the
                # controller's cached `_init_state` as authoritative — it may
                # hold a ghost "charging @ N A" from an earlier session
                # (bugs/2026-08-31-ghost-tesla-amps.log).
                # Represent reality as idle/disconnected, preserving at_home
                # only while the cached location value is within its TTL.
                if "Location" in telemetry_snapshot:
                    at_home = self._remember_tesla_at_home(
                        _compute_at_home_from_location(telemetry_snapshot),
                        effective_now,
                    )
                    return _not_charging_state(at_home=at_home), None, None
                cached_at_home = self._cached_tesla_at_home(effective_now)
                if cached_at_home is not None:
                    return _not_charging_state(
                        at_home=cached_at_home,
                    ), None, None
                if self._last_tesla_at_home is not None:
                    # The cached location expired. Report the vehicle idle
                    # and not at home; an idle car needs no REST seeding.
                    return _not_charging_state(at_home=False), None, None
                # Location and at_home are unseeded — fall through to the REST
                # fallback below to seed _last_tesla_at_home. The REST merge
                # (below) folds ``rest_state.at_home`` into the not-charging
                # telemetry state, discarding the placeholder at_home=False.
                # Outside the tesla time range there is no REST seeding.
                telemetry_state = _not_charging_state(at_home=False)
                if not tesla_in_range:
                    return telemetry_state, None, None

        # REST fallback to seed _last_tesla_at_home and/or obtain location.
        # Skipped outside the tesla time range: the state would be
        # discarded by eligibility filtering, so no quota is spent.
        if not tesla_in_range:
            return telemetry_state, None, None
        if not isinstance(self.tesla_ctrl, RealTeslaController):
            return telemetry_state, None, None

        try:
            rest_state = await self.tesla_ctrl.init_tesla_state(timeout=0)
        except BaseException as exc:  # pylint: disable=broad-exception-caught
            # TeslaFleetError (incl. VehicleOffline) inherits from BaseException
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                raise
            logger.warning(
                "_fetch_tesla_state_async: init_tesla_state failed: %s", exc,
            )
            error = str(exc)
            login_url = self.tesla_ctrl.get_login_url()
            # Return telemetry state if available, not None.
            return telemetry_state, error, login_url

        # Seed _last_tesla_at_home from the controller's REST init state so
        # that when telemetry later arrives without Location, the preservation
        # logic can keep at_home=True rather than flipping to False.
        if rest_state is not None:
            self._remember_tesla_at_home(
                rest_state.at_home, effective_now,
            )
            # Merge REST at_home into telemetry state — telemetry has fresher
            # ChargeAmps from MQTT, REST has accurate location data.
            if telemetry_state is not None and "Location" not in (
                telemetry_snapshot or {}
            ):
                return TeslaState(
                    is_charging=telemetry_state.is_charging,
                    current_amps=telemetry_state.current_amps,
                    plugged_in=telemetry_state.plugged_in,
                    at_home=rest_state.at_home,
                ), None, None
            # Reached only when there is no telemetry to contradict it (e.g.
            # has_telemetry() is False) or Location is present — NOT from the
            # not-charging else branch above (there telemetry_state is not None
            # and Location is absent, so the merge just above always runs and
            # the charging "ghost" is never returned).
            return rest_state, None, None

        # REST failed — fall back to telemetry state if available.
        if telemetry_state is not None:
            return telemetry_state, None, None
        return None, None, None

    async def _sync_plug_states(self) -> list[PendingEffect]:
        """Query actual plug states from controllers and reconcile with tracking.

        Detects external changes (e.g., user manually toggling a plug) by comparing
        the controller's reported state against our internal desired_state. When they
        diverge, updates both actual_state and desired_state to match reality so the
        GapMinder makes decisions based on current conditions. Daily ON-time books
        move via note_desired_transition, exactly as for managed decisions.

        A mismatch is credited to our own command only while that command's
        observation window is open (``_command_may_be_in_flight``). Once the
        window expires, an unchanged reading is reality: the manager adopts
        it instead of holding a belief the plug contradicts forever.

        Every plug is queried on each call. The fixed plug poller
        (``refresh_plug_states``) carries the per-plug throttle; this
        cycle-path sync is ungated so a decision always sees fresh state.

        Returns:
            Synthetic PendingEffects for reconciled external flips (empty
            when nothing diverged). The async phase queues Telegram alerts
            for these, reusing the whitelist and runtime rendering of
            decided actions.
        """
        external: list[PendingEffect] = []
        for name in self.plugs:
            actual = await self._pull_plug_state(name)
            if actual is None:
                continue
            external.extend(self._reconcile_plug_state(name, actual))
        self._last_plug_sync_at = self._clock.now()
        return external

    async def _pull_plug_state(self, name: str) -> bool | None:
        """Query one plug's reported state.

        Returns:
            True if on, False if off. None on error.
        """
        try:
            return await self.plug_ctrl.get_state(name)
        except Exception as e:
            logger.warning("Failed to sync state for plug %s: %s", name, e)
            return None

    def _reconcile_plug_state(
        self, name: str, actual: bool
    ) -> list[PendingEffect]:
        """Reconcile a controller observation into the state tracker.

        Creates the device on first sight with ``desired_state=None`` so a
        first observation is never treated as an external flip. A mismatch
        is delegated to ``_record_external_effect`` when the desired state
        does not match the reported state.

        Returns:
            Synthetic PendingEffects for reconciled external flips (empty
            when nothing diverged).
        """
        external: list[PendingEffect] = []
        dev_state = self.state.devices.get(name)
        if dev_state is None:
            # First time seeing this plug's state
            self.state.record_observation(name, actual)
            self.state.note_desired_transition(
                name, actual, self._clock.now()
            )
        else:
            prev_actual = dev_state.actual_state
            self.state.record_observation(name, actual)
            if prev_actual == actual and self._command_may_be_in_flight(
                dev_state
            ):
                # No change in reported state while our own command may
                # still be landing — keep desired so the dashboard holds
                # pending instead of flapping to off/on.
                return external
            # Reconcile: if external actor changed the state, match it
            if dev_state.desired_state != actual:
                logger.info(
                    "Reconciling %s: desired=%s but actual=%s "
                    "(external change)",
                    name,
                    dev_state.desired_state,
                    actual,
                )
                prev_desired = dev_state.desired_state
                self.state.note_desired_transition(
                    name, actual, self._clock.now()
                )
                effect = self._record_external_effect(
                    name, actual, prev_desired, prev_actual
                )
                if effect is not None:
                    external.append(effect)
        return external

    async def refresh_plug_states(self) -> list[PendingEffect]:
        """Refresh plug states at the fixed 30s plug-poll cadence.

        Runs the full plug-state reconcile on an async background thread,
        re-pulling each plug at most once per ``_plug_poll_interval_secs``
        so the vocolinc shadow API stays bounded while still catching a
        plug turned on shortly after a QH boundary. This is the single
        vector that keeps plug state fresh even when load management is
        idle or between load cycles.

        Returns:
            Synthetic PendingEffects for reconciled external flips.
        """
        if not self.plugs:
            return []
        now = self._clock.now()
        external: list[PendingEffect] = []
        for name in self.plugs:
            # Per-plug throttle: skip pulls within the last
            # _plug_poll_interval_secs.
            last_pulled = self._plug_last_pulled_at.get(name)
            if last_pulled is not None:
                elapsed = (now - last_pulled).total_seconds()
                if elapsed < float(self._plug_poll_interval_secs):
                    continue
            actual = await self._pull_plug_state(name)
            if actual is None:
                continue
            external.extend(self._reconcile_plug_state(name, actual))
            self._plug_last_pulled_at[name] = now
        self._last_plug_sync_at = self._clock.now()
        return external

    def _plug_poll_loop(self) -> None:
        """Poll plug states on a fixed 30s cadence (10s and 40s marks).

        Refreshes plug state independently of load-management cycles so a
        plug turned on shortly after a QH boundary is observed within
        ~10s. Polls tend to align with the 10s and 40s marks of each
        minute, which is when devices tend to turn on. Runs while
        ``self._plug_poll_stop`` is false.
        """
        while not self._plug_poll_stop.is_set():
            self._wait_for_next_poll()
            if self._plug_poll_stop.is_set():
                break
            try:
                self._poll_plug_states_once()
            except Exception:  # noqa: BLE001
                logger.warning("Plug-state poll pass failed", exc_info=True)

    def _poll_plug_states_once(self) -> None:
        """Run one poll pass and alert any external flips it reconciles.

        The poller runs outside the load-management cycle. It must queue
        and send the synthetic external effects itself, because it closes
        the desired/actual mismatch: the next cycle then sees
        ``desired == actual`` and would queue nothing.
        """
        external = asyncio.run(self.refresh_plug_states())
        if not external:
            return
        self._queue_surplus_notification(
            actions=external,
            predicted_wh=self._notification_predicted_wh(),
            target_wh=self.target_wh,
            dry_run=self.dry_run,
            now=self._clock.now(),
        )
        self._send_pending_notifications_sync()

    def _wait_for_next_poll(self) -> float:
        """Wait until the next phase-aligned poll time, in seconds."""
        now = self._clock.now()
        next_poll = self._next_poll_time(now)
        wait = (next_poll - now).total_seconds()
        if wait > 0:
            self._plug_poll_stop.wait(wait)
        return wait

    def _next_poll_time(self, now: datetime) -> datetime:
        """Return the next poll time on a 30s grid, phase-aligned to the
        10s and 40s marks of each minute.

        Devices tend to turn on shortly after the :00 and :30 marks, so
        this grid (10s, 40s marks of each minute) keeps poll latency low
        for that case while bounding the cadence to 30s.

        Returns:
            A UTC datetime at or after *now*.
        """
        seconds = int((now - _EPOCH).total_seconds())
        grid = 10 + ((seconds - 10) // 30) * 30
        if grid <= seconds:
            grid += 30
        return _EPOCH + timedelta(seconds=grid)

    def _start_plug_polling(self) -> None:
        if self._plug_poll_thread is not None and self._plug_poll_thread.is_alive():
            return
        self._plug_poll_stop.clear()
        self._plug_poll_thread = threading.Thread(
            target=self._plug_poll_loop,
            name="plug-state-poll",
            daemon=True,
        )
        self._plug_poll_thread.start()
        logger.info(
            "Plug-state poller started (interval=%.1fs)",
            self._plug_poll_interval_secs,
        )

    def _stop_plug_polling(self) -> None:
        self._plug_poll_stop.set()
        if self._plug_poll_thread is not None:
            try:
                self._plug_poll_thread.join(timeout=5.0)
            except Exception:
                pass
            self._plug_poll_thread = None

    def _command_may_be_in_flight(self, dev_state: DeviceState) -> bool:
        """Return True while an issued plug command may still be landing.

        A desired/actual mismatch is credited to our own command for exactly
        one observation window. The window is the same quantization-derived
        settle window the pending-effect store uses, so it scales with the
        meter's reporting cadence. It expires the belief, not only the
        effect, so a command the plug never reported cannot hold
        desired_state indefinitely.

        Args:
            dev_state: Tracked state for the plug.

        Returns:
            True when the last command is inside one observation window.
        """
        if dev_state.last_toggle is None:
            return False
        window = self.state.effective_settle_secs
        elapsed = (self._clock.now() - dev_state.last_toggle).total_seconds()
        return elapsed < window

    def _record_external_effect(
        self,
        name: str,
        actual: bool,
        prev_desired: bool | None,
        prev_actual: bool | None,
    ) -> PendingEffect | None:
        """Record a pending effect for an externally flipped plug.

        Mirrors a load-manager decision so NBC math (estimated_current_wh)
        and the can_toggle debounce account for the change before the next
        decision. The returned effect lets the caller raise a Telegram
        alert for the flip. Skipped on first observation (previous actual
        unknown), when the previous desired state is unknown, the plug's
        rated power is unknown, or dry-run mode is active.

        Args:
            name: Plug configuration name.
            actual: Reconciled actual state (True = on).
            prev_desired: Desired state before reconciliation.
            prev_actual: Actual state before this sync (None on first sight).

        Returns:
            The recorded PendingEffect, or None when skipped.
        """
        if prev_actual is None or prev_desired is None or self.dry_run:
            return None
        plug = self.plugs.get(name)
        power = plug.power_watts if plug is not None else None
        if power is None:
            return None
        now = self._clock.now()
        action: Literal["turn_on", "turn_off"] = "turn_on" if actual else "turn_off"
        effect = make_plug_effect(name, action, power, now, now)
        self.state.add_effect(effect)
        self.state.record_toggle(name, now)
        return effect

    def _runtime_for_actions(
        self,
        actions: list[PendingEffect],
        now: datetime,
    ) -> dict[str, float] | None:
        """Build the per-device today-runtime map for turn_off plug actions.

        Reads the inclusive total (closed sessions plus the open one) from
        the state tracker at queue/send time — by then the decide step has
        already credited the session being closed. Tesla and non-turn_off
        actions are excluded. Returns None when no action qualifies so the
        event renders the legacy lines.

        Args:
            actions: Decided actions for this cycle.
            now: Current wall-clock time for the runtime read.

        Returns:
            Device-name → ON-time-seconds map, or None when empty.
        """
        runtime: dict[str, float] = {}
        for action in actions:
            device, action_type = action_device_and_type(action)
            if action_type == "turn_off" and device.lower() != "tesla":
                runtime[device] = self.state.runtime_today_for(device, now)
        return runtime or None

    def _queue_surplus_notification(
        self,
        actions: list[PendingEffect],
        predicted_wh: float,
        target_wh: float,
        dry_run: bool,
        now: datetime | None = None,
    ) -> None:
        """Delegate the surplus notification policy to the Notifier."""
        if now is None:
            now = self._clock.now()
        runtime = self._runtime_for_actions(actions, now) if actions else None
        self.notifier.surplus(
            actions,
            predicted_wh,
            target_wh,
            dry_run,
            now,
            runtime_today_secs=runtime,
        )

    def _notification_predicted_wh(self) -> float:
        """Return the predicted Wh headline for out-of-cycle alerts.

        The plug poller has no fresh gap of its own. It reuses the most
        recent cycle prediction only while that value is inside the current
        quarter-hour and no older than ``NOTIFICATION_PREDICTION_TTL_SECS``.
        Otherwise it falls back to the target instead of repeating a stale
        headline.
        """
        now = self._clock.now()
        if (
            self._last_adjusted_wh is not None
            and self._last_adjusted_wh_at is not None
            and floor_to_qh(self._last_adjusted_wh_at) == floor_to_qh(now)
            and (now - self._last_adjusted_wh_at).total_seconds()
            <= NOTIFICATION_PREDICTION_TTL_SECS
        ):
            return self._last_adjusted_wh
        return float(self.target_wh)

    def _queue_auth_error_notification(
        self,
        error_msg: str,
        login_url: str | None = None,
    ) -> None:
        """Delegate the auth-error notification policy to the Notifier."""
        self.notifier.auth_error(error_msg, login_url, self._clock.now())

    def _queue_drift_error_notification(self, alert: DriftAlert) -> None:
        """Delegate the drift notification policy to the Notifier."""
        self.notifier.drift(alert, self._clock.now())

    def _drain_drift_alerts(self) -> None:
        """Escalate persistent Emporia drift to ERROR + one-time Telegram alert.

        Called by ``run_cycle()`` right after the NBC fetch stage.  Drains
        any drift alerts queued by the fetch path, logs them at ERROR level,
        and queues a Telegram notification per alert (delivered after the
        cycle lock is released).
        """
        for alert in drain_drift_alerts():
            self.drift_escalation_count += 1
            logger.error(
                "Persistent Emporia VUE drift: channel %s QH starting %s "
                "rejected %d consecutive fetches (API data_start %s); head "
                "of window appears permanently missing",
                alert.channel_num,
                alert.chart_start,
                alert.count,
                alert.data_start,
            )
            self._queue_drift_error_notification(alert)

    @staticmethod
    def _is_fatal_fetch_error(err: BaseException | None) -> bool:
        """Return True when a fetch failure warrants an immediate alert.

        Fatal means non-transient: auth/config errors such as
        ``metrics.VueAuthenticationError``. Transient conditions —
        ``RetryableError`` (e.g. ``RetryableMetricsException``), timeouts,
        connection errors, OS errors, and ``requests`` network failures —
        are excluded here; if they persist they surface via the
        300 s stale-data alert instead of paging on every blip.

        Args:
            err: The stored fetch exception, or None.

        Returns:
            True for fatal (alertable) errors, False otherwise.
        """
        if err is None:
            return False
        if isinstance(err, RetryableError):
            return False
        if isinstance(err, (TimeoutError, ConnectionError, OSError)):
            return False
        try:
            import requests as _requests

            if isinstance(err, _requests.RequestException):
                return False
        except ImportError:
            pass
        return True

    def _queue_fetch_fatal_notification(self, error_msg: str) -> None:
        """Delegate the fatal-fetch notification policy to the Notifier."""
        self.notifier.fetch_fatal(error_msg, self._clock.now())

    def _queue_stale_data_notification(self, message: str) -> None:
        """Delegate the stale-data notification policy to the Notifier."""
        self.notifier.stale_data(message, self._clock.now())

    def _queue_out_of_range_notification(
        self, device_name: str, time_range: tuple[time, time], now: datetime,
    ) -> None:
        """Delegate the out-of-range notification policy to the Notifier."""
        self.notifier.out_of_range(device_name, time_range, now)

    def _check_out_of_range_alert(self, now: datetime) -> None:
        """Alert for managed plugs left ON outside their time range.

        Throttled to one alert per device per quarter-hour so a forgotten
        heater pages promptly without spamming every 30 s cycle.

        Args:
            now: Current wall-clock time for range checks and throttling.
        """
        qh = floor_to_qh(now)
        for name, plug in self.plugs.items():
            if name in self.sentinel_names:
                continue
            if plug.time_range is None:
                continue
            if self._is_device_in_time_range(now, plug.time_range):
                continue
            dev_state = self.state.devices.get(name)
            if dev_state is None:
                continue
            if dev_state.desired_state is not True and dev_state.actual_state is not True:
                continue
            if self._last_out_of_range_alert_qh.get(name) == qh:
                continue
            self._last_out_of_range_alert_qh[name] = qh
            self._queue_out_of_range_notification(name, plug.time_range, now)

    def _check_fetch_fatal_alert(
        self, err: BaseException | None, now: datetime,
    ) -> None:
        """Alert on a fatal fetch error, at most once per QH.

        Args:
            err: The stored fetch exception (or None).
            now: Current wall-clock time for the QH throttle key.
        """
        if not self._is_fatal_fetch_error(err):
            return
        qh = floor_to_qh(now)
        if self._last_fetch_fatal_alert_qh == qh:
            return
        self._last_fetch_fatal_alert_qh = qh
        assert err is not None
        self._queue_fetch_fatal_notification(f"{type(err).__name__}: {err}")

    def _check_stale_data_alert(
        self,
        data_point_at: datetime | None,
        now: datetime,
        reason: str,
    ) -> None:
        """Alert when meter-data age exceeds the threshold, at most once per QH.

        Age is wall-clock ``now - data_point_at`` measured from the
        EnergyCache's most recent meter sample (``last_sample_at``); when
        no sample has ever been fetched (boot-empty cache) age is measured
        from manager start instead. This is strictly about the meter feed —
        pipeline stalls with a fresh meter page via
        :meth:`_check_pipeline_stall_alert` instead.

        Args:
            data_point_at: Most recent meter sample, or None when empty.
            now: Current wall-clock time for age math and the QH key.
            reason: Short tag included in the alert text (e.g.
                ``stale_data`` or ``no_data``).
        """
        if data_point_at is not None:
            age_secs = (now - data_point_at).total_seconds()
        else:
            age_secs = (now - self._boot_at).total_seconds()
        if age_secs <= DATA_STALE_ALERT_THRESHOLD_SECS:
            return
        qh = floor_to_qh(now)
        if self._last_stale_alert_qh == qh:
            return
        self._last_stale_alert_qh = qh
        if data_point_at is None:
            message = (
                f"Solara data unavailable: no Emporia data for "
                f"{age_secs:.0f}s (reason={reason})"
            )
        else:
            message = (
                f"Solara data stale: last meter data {age_secs:.0f}s old "
                f"(reason={reason})"
            )
        self._queue_stale_data_notification(message)

    def _queue_pipeline_notification(self, message: str) -> None:
        """Delegate the pipeline-stall notification policy to the Notifier."""
        self.notifier.pipeline_stall(message, self._clock.now())

    def _check_pipeline_stall_alert(
        self,
        prediction_at: datetime | None,
        meter_age_secs: float | None,
        now: datetime,
        reason: str,
    ) -> None:
        """Alert when no usable prediction exists, at most once per QH.

        Fires only when the meter feed itself is fresh (the caller gates
        on meter age): the Emporia data is arriving but the pipeline has
        produced no new prediction — e.g. QH-boundary
        ``insufficient_samples`` or a long fetch outage. A prediction
        blocked downstream by pending effects is not a pipeline stall
        and does not page; only forecast production does. The message
        reports both ages so the page cannot be read as meter staleness.

        Args:
            prediction_at: Time the most recent usable prediction was
                produced, or None when none has been produced yet (then
                the meter alert owns the page, not this one).
            meter_age_secs: Age of the most recent meter sample, or None
                when unknown.
            now: Current wall-clock time for age math and the QH key.
            reason: Short tag for the stage-2 exit that starved this
                cycle (e.g. ``insufficient_samples``).
        """
        if prediction_at is None:
            return
        pipe_age_secs = (now - prediction_at).total_seconds()
        if pipe_age_secs <= PIPELINE_STALL_ALERT_THRESHOLD_SECS:
            return
        qh = floor_to_qh(now)
        if self._last_pipeline_alert_qh == qh:
            return
        self._last_pipeline_alert_qh = qh
        meter_txt = (
            f"{meter_age_secs:.0f}s old" if meter_age_secs is not None
            else "unknown age"
        )
        message = (
            f"Solara prediction stalled: last usable prediction "
            f"{pipe_age_secs:.0f}s old (meter data {meter_txt}, "
            f"reason={reason})"
        )
        self._queue_pipeline_notification(message)

    def _check_data_health_alerts(
        self, ctx: CycleContext, pipeline_reason: str = "unknown"
    ) -> None:
        """Run data-health alert checks for the current cycle.

        Called by ``run_cycle()`` right after the NBC fetch stage (on both
        the success and early-exit paths) so a swallowed fetch exception
        still pages. Meter health is measured from the shared
        EnergyCache's most recent sample (``last_sample_at``, falling back
        to ``last_fetch_at``), never from the pipeline's last acted-on
        point: a fresh fetch with ``insufficient_samples`` at a QH
        boundary must not page as stale data
        (bugs/2026-10-13-stale-data-369s-alert.log). A pipeline that
        produces no usable prediction with a fresh meter pages separately
        via :meth:`_check_pipeline_stall_alert` so the two failure modes
        stay distinguishable; a stale meter suppresses the pipeline page
        to avoid a double alert for one outage.

        Args:
            ctx: Current pipeline context.
            pipeline_reason: Stage-2 exit reason for the pipeline page
                (default ``unknown`` for direct calls). Unused when stage
                2 succeeded: the prediction age is then ~0 and no page
                fires.
        """
        ec = getattr(self.nbc_reader, "energy_cache", None)
        err = getattr(ec, "last_fetch_error", None) if ec is not None else None
        self._check_fetch_fatal_alert(err, ctx.now)
        now_ref = ctx.now_postfetch if ctx.now_postfetch is not None else ctx.now
        meter_point = None
        if ec is not None:
            meter_point = ec.last_sample_at
            if meter_point is None:
                meter_point = ec.last_fetch_at
        if meter_point is not None:
            self._check_stale_data_alert(meter_point, now_ref, "stale_data")
            meter_age_secs: float | None = (
                now_ref - meter_point
            ).total_seconds()
        else:
            self._check_stale_data_alert(None, now_ref, "no_data")
            meter_age_secs = None
        if ctx.data_point_at is None:
            pipe_point = self._last_usable_prediction_at
            if (
                pipe_point is not None
                and meter_age_secs is not None
                and meter_age_secs <= DATA_STALE_ALERT_THRESHOLD_SECS
            ):
                self._check_pipeline_stall_alert(
                    pipe_point, meter_age_secs, now_ref, pipeline_reason
                )

    @property
    def _pending_notifications(self) -> list[NotificationEvent]:
        """Pending notification queue, owned by the Notifier (D.2)."""
        return self.notifier.events

    @_pending_notifications.setter
    def _pending_notifications(self, events: list[NotificationEvent]) -> None:
        self.notifier.replace(events)

    def _send_pending_notifications_sync(self) -> None:
        """Flush all queued Telegram notifications synchronously.

        Must be called after run_cycle() returns, outside the lock.
        Drains the Notifier queue and sends each event via the
        synchronous send path (requests-based), so transient network
        errors with retry/backoff do not block the load management cycle.
        """
        events = self.notifier.drain()
        if not events:
            return
        if self.telegram_sender is None:
            return

        for event in events:
            try:
                self.telegram_sender.send_notification_sync(event)
            except Exception:  # pylint: disable=broad-exception-caught
                logger.warning(
                    "Failed to send deferred Telegram notification: event_type=%s",
                    event.event_type,
                )

    async def _async_sync_and_check_sentinel(
        self,
    ) -> tuple[AsyncPhaseResult | None, list[PendingEffect]]:
        """Sync plug states and short-circuit when a sentinel is on.

        Returns:
            Tuple of (early result to return immediately, or None to
            continue; synthetic effects for external flips found during
            the sync, for Telegram alerting by the caller).
        """
        # Sync actual plug states before making decisions so the engine sees
        # external changes (user toggles, other automations, etc.)
        external = await self._sync_plug_states()
        # Placed after _sync_plug_states so device state is populated.
        if not self.is_sentinel_on():
            return None, external
        logger.info(
            "[_cycle_async_phase] sentinel device is on, disabling load management"
        )
        return AsyncPhaseResult(sentinel_on=True), external

    def _record_tesla_auth_error(
        self, tesla_error: str | None, tesla_login_url: str | None
    ) -> None:
        """Alert on Tesla auth errors (dedup by message text to avoid spam)."""
        if tesla_error is not None and tesla_error != self._last_auth_error_msg:
            self._last_auth_error_msg = tesla_error
            self._queue_auth_error_notification(tesla_error, tesla_login_url)
        elif tesla_error is None:
            self._last_auth_error_msg = None  # reset dedup on success

    def _correct_gap_with_inflight(
        self,
        adjusted_wh: float,
        tesla_state: TeslaState | None,
        seconds_remaining: int,
        now: datetime,
        data_point_at: datetime | None,
    ) -> tuple[float, float]:
        """Fold live Tesla in-flight Wh into the gap.

        Tesla set_amps effects are excluded from estimated_current_wh() so
        this live recalculation prevents the adjustment from drifting as
        seconds_remaining shrinks.

        Args:
            adjusted_wh: Pending-effect-adjusted prediction.
            tesla_state: Current Tesla state, or None.
            seconds_remaining: Seconds left in the current quarter-hour.
            now: Current wall-clock time.
            data_point_at: Current NBC data-point-at timestamp.

        Returns:
            Tuple of (corrected_adjusted_wh, corrected_gap_wh).
        """
        tesla_reported = tesla_state.current_amps if tesla_state is not None else None
        inflight_wh = self.state.tesla_inflight_wh(
            tesla_reported, seconds_remaining, now=now, data_point_at=data_point_at,
        )
        corrected_adjusted_wh = adjusted_wh + inflight_wh
        corrected_gap_wh = self.target_wh - corrected_adjusted_wh
        logger.info(
            "tesla_inflight_correction tesla_reported=%s inflight_wh=%.1f "
            "corrected_gap=%.1f corrected_adjusted=%.1f",
            tesla_reported, inflight_wh, corrected_gap_wh, corrected_adjusted_wh,
            extra={"event": "tesla_inflight_correction", "reported_amps": tesla_reported,
                   "inflight_wh": inflight_wh, "corrected_gap_wh": corrected_gap_wh,
                   "corrected_adjusted_wh": corrected_adjusted_wh,
                   "last_commanded_amps": self.state.last_commanded_amps},
        )
        return corrected_adjusted_wh, corrected_gap_wh

    def _eligible_for_decision(
        self, now: datetime, tesla_state: TeslaState | None,
        gap_wh: float | None = None,
    ) -> tuple[dict[str, PlugConfig], TeslaState | None]:
        """Filter engine candidates by time range.

        Plugs with ``shed_outside_range`` rejoin the eligible set on
        deficit (negative gap): they can be turned off outside their
        window but never turned on there.

        Args:
            now: Current wall-clock time.
            tesla_state: Current Tesla state, or None.
            gap_wh: Corrected gap (target - adjusted); when negative,
                shed-enabled out-of-range plugs are included.

        Returns:
            Tuple of (eligible plugs by name, eligible Tesla state or None).
        """
        # Filter plugs by per-device time range: only eligible plugs reach the engine.
        eligible_plugs, outside_range = self._eligible_plugs(now)
        if gap_wh is not None and gap_wh < 0:
            for name in outside_range:
                plug = self.plugs.get(name)
                if plug is not None and getattr(plug, "shed_outside_range", False):
                    eligible_plugs[name] = plug
            outside_range = [
                n for n in outside_range
                if not getattr(self.plugs[n], "shed_outside_range", False)
            ]
        # Log which devices were filtered out by time range (once per cycle).
        if outside_range:
            logger.debug("Outside time range: %s", ", ".join(outside_range))
        # Tesla is only a candidate if within its time range.
        eligible_tesla: TeslaState | None = tesla_state
        if tesla_state is not None and not self._is_tesla_in_range(now):
            eligible_tesla = None
        return eligible_plugs, eligible_tesla

    @staticmethod
    def _effective_seconds_remaining(
        seconds_remaining: int, elapsed_secs: float
    ) -> int:
        """Shrink the fetch-start remainder by measured execution lag.

        The NBC fetch reports wall-clock seconds left at fetch start, but
        the decision runs after the fetch plus plug/Tesla sync round-trips,
        during which the enabled loads keep burning at full rate
        (bugs/2026-10-14-water-heater-overshoot.log c658: 835 s booked vs
        ~831 s realizable, ~5.7 Wh overbooked). Ceil rounds the lag up so
        savings are never booked for time already spent.

        Args:
            seconds_remaining: Fetch-start seconds left in the quarter-hour.
            elapsed_secs: Seconds between post-fetch and decision time.

        Returns:
            Remaining seconds at decision time, floored at zero.
        """
        if elapsed_secs <= 0:
            return seconds_remaining
        return max(0, seconds_remaining - math.ceil(elapsed_secs))

    def _decide_actions(
        self,
        eligible_plugs: dict[str, PlugConfig],
        eligible_tesla: TeslaState | None,
        corrected_adjusted_wh: float,
        now: datetime,
        seconds_remaining: int,
        dry_run: bool,
        data_point_at: datetime | None,
        *,
        banked_wh: float | None = None,
    ) -> list[PendingEffect]:
        """Run GapMinder.decide() with the eligible candidates.

        Args:
            eligible_plugs: Time-range-filtered plugs by name.
            eligible_tesla: Time-range-filtered Tesla state, or None.
            corrected_adjusted_wh: Prediction after in-flight correction.
            now: Current wall-clock time.
            seconds_remaining: Seconds left in the current quarter-hour.
            dry_run: When True, decide without mutating device state.
            data_point_at: Current NBC data-point-at timestamp.
            banked_wh: Already-accumulated quarter energy (``qh1.raw_wh``),
                or None when unknown. Feeds the banked-cover override.

        Returns:
            List of decided PendingEffect actions.
        """
        decide_ctx = DecideContext(
            now=now,
            seconds_remaining=seconds_remaining,
            state=self.state,
            plugs=eligible_plugs,
            tesla=eligible_tesla,
            dry_run=dry_run,
            data_point_at=data_point_at,
            requires_home_check=(
                self.tesla_config is not None
                and self.tesla_config.home_lat is not None
                and self.tesla_config.home_lon is not None
            ),
            gap_trend_wh_per_s=self._last_gap_trend_wh_per_s,
            cycle_secs=self.config_interval_secs,
            banked_wh=banked_wh,
            observability_secs=self.state.effective_settle_secs,
        )
        actions = self.engine.decide(
            ctx=decide_ctx,
            predicted_wh=corrected_adjusted_wh,
            target_wh=self.target_wh,
            target_wh_band=self.target_wh_band,
        )
        return actions

    async def _run_actions(
        self, actions: list[PendingEffect], dry_run: bool
    ) -> tuple[list[PendingEffect], list[PendingEffect]]:
        """Execute decided actions (or log them in dry-run mode).

        Args:
            actions: Decided actions to run.
            dry_run: When True, log without executing.

        Returns:
            Tuple of (succeeded_effects, all decided results).
        """
        succeeded_effects: list[PendingEffect] = []
        results: list[PendingEffect] = []
        for action in actions:
            if dry_run:
                logger.info(
                    "[DRY-RUN] Would execute: %s on %s",
                    action.action,
                    action.device_name,
                )
                results.append(action)
            else:
                success = await self._execute_action(action)
                if success:
                    succeeded_effects.append(action)
                    results.append(action)
        return succeeded_effects, results

    async def _cycle_async_phase(
        self,
        gap_wh: float,
        adjusted_wh: float,
        now: datetime,
        seconds_remaining: int,
        dry_run: bool,
        data_point_at: datetime | None = None,
        *,
        pre_synced_external: list[PendingEffect] | None = None,
        banked_wh: float | None = None,
    ) -> AsyncPhaseResult:
        """Run the async portion of a cycle in a single event loop.

        Syncs plug states from controllers, fetches Tesla state, calls decide()
        with that state, then executes all resulting actions. Consolidating into
        one coroutine means one event loop per cycle instead of one per action.

        When ``pre_synced_external`` is not None the pre-gate dashboard poll
        already reconciled plug state (and queued its alerts), so the body
        reuses that state instead of re-polling controllers.

        Tesla amp-change effects have no power_watts so they're excluded from
        estimated_current_wh(). After fetching the vehicle state we recompute
        the in-flight contribution via tesla_inflight_wh() and fold it into
        corrected_adjusted_wh before calling decide(), so the gap never
        drifts as seconds_remaining shrinks.

        Returns:
            AsyncPhaseResult with Tesla state, decided/executed actions, the
            corrected gap values, and the sentinel flag (True when a sentinel
            device was detected on during sync, allowing the caller to
            disable the cycle).
        """
        try:
            return await self._cycle_async_phase_body(
                gap_wh, adjusted_wh, now, seconds_remaining,
                dry_run, data_point_at=data_point_at,
                pre_synced_external=pre_synced_external,
                banked_wh=banked_wh,
            )
        finally:
            await self._cleanup_sessions()

    async def _cycle_async_phase_body(
        self,
        _gap_wh: float,
        adjusted_wh: float,
        now: datetime,
        seconds_remaining: int,
        dry_run: bool,
        data_point_at: datetime | None = None,
        *,
        pre_synced_external: list[PendingEffect] | None = None,
        banked_wh: float | None = None,
    ) -> AsyncPhaseResult:
        """Body of _cycle_async_phase, extracted for try/finally cleanup."""
        self._vehicle_offline_this_cycle = False
        if pre_synced_external is not None:
            # Pre-gate poll already reconciled state and queued its alerts;
            # reuse it without re-polling controllers or double-queuing.
            if self.is_sentinel_on():
                return AsyncPhaseResult(sentinel_on=True)
            external_actions: list[PendingEffect] = []
        else:
            early, external_actions = await self._async_sync_and_check_sentinel()
            if early is not None:
                # The sentinel gate disables load management for this cycle,
                # but it must not swallow the alert for a plug flipped in the
                # same sync. No corrected gap exists yet, so use the raw
                # prediction as the headline.
                if external_actions:
                    self._queue_surplus_notification(
                        actions=external_actions,
                        predicted_wh=adjusted_wh,
                        target_wh=self.target_wh,
                        dry_run=dry_run,
                        now=now,
                    )
                return early
        tesla_state, tesla_error, tesla_login_url = (
            await self._fetch_tesla_state_async(now=now)
        )
        self._record_tesla_auth_error(tesla_error, tesla_login_url)
        # Execution-lag correction (bugs/2026-10-14-water-heater-overshoot.log
        # c658): the fetch-start remainder overbooks savings for the fetch +
        # sync time already spent. Shrink it to decision time; the in-flight
        # correction, decide, and actuation below share the same horizon.
        # ``now`` itself is left alone: it stamps effects and gates
        # time-range/debounce checks, whose contract is post-fetch time.
        seconds_remaining = self._effective_seconds_remaining(
            seconds_remaining, (self._clock.now() - now).total_seconds()
        )
        corrected_adjusted_wh, corrected_gap_wh = self._correct_gap_with_inflight(
            adjusted_wh, tesla_state, seconds_remaining, now, data_point_at
        )
        # Alert externally flipped plugs exactly like decided actions:
        # the sync already closed their runtime sessions, so turn_off
        # lines carry today's ON-time. Whitelist and dry-run guards apply.
        if external_actions:
            self._queue_surplus_notification(
                actions=external_actions,
                predicted_wh=corrected_adjusted_wh,
                target_wh=self.target_wh,
                dry_run=dry_run,
                now=now,
            )
        # Out-of-range ON alert: states are fresh from the sync above, so
        # a forgotten manual ON pages even when the gap needs no action.
        self._check_out_of_range_alert(now)
        # Hysteresis guard uses corrected gap so in-flight Tesla draw is counted.
        if abs(corrected_gap_wh) <= self.engine.HYSTERESIS_WH:
            self._last_adjusted_wh = corrected_adjusted_wh
            self._last_adjusted_wh_at = now
            return AsyncPhaseResult(
                tesla_state=tesla_state,
                tesla_error=tesla_error,
                tesla_login_url=tesla_login_url,
                gap_wh=corrected_gap_wh,
                adjusted_wh=corrected_adjusted_wh,
            )
        eligible_plugs, eligible_tesla = self._eligible_for_decision(
            now, tesla_state, gap_wh=corrected_gap_wh
        )
        actions = self._decide_actions(
            eligible_plugs, eligible_tesla, corrected_adjusted_wh,
            now, seconds_remaining, dry_run, data_point_at,
            banked_wh=banked_wh,
        )
        succeeded_effects, results = await self._run_actions(actions, dry_run)

        # Queue Telegram notification for successful plug actions.
        # The actual send happens synchronously after run_cycle() releases the lock,
        # so transient network errors (with retry/backoff) do not block the cycle.
        logger.info(
            "Telegram notification: actions=%d dry_run=%s sender=%s",
            len(results), dry_run, self.telegram_sender is not None,
        )
        self._queue_surplus_notification(
            actions=results,
            predicted_wh=corrected_adjusted_wh,
            target_wh=self.target_wh,
            dry_run=dry_run,
            now=now,
        )

        # Proactive token refresh: keeps the refresh token alive during idle
        # periods when no Tesla API calls are made.
        if self.tesla_ctrl is not None and hasattr(self.tesla_ctrl, "maybe_refresh_token"):
            await self.tesla_ctrl.maybe_refresh_token()

        self._last_adjusted_wh = corrected_adjusted_wh
        self._last_adjusted_wh_at = now
        return AsyncPhaseResult(
            tesla_state=tesla_state,
            tesla_error=tesla_error,
            tesla_login_url=tesla_login_url,
            succeeded_effects=succeeded_effects,
            actions=results,
            gap_wh=corrected_gap_wh,
            adjusted_wh=corrected_adjusted_wh,
        )

    async def _cleanup_sessions(self) -> None:
        """Close aiohttp sessions held by controllers.

        Must be called while the event loop is still alive (inside asyncio.run)
        so that session.close() can be awaited.  Discards the session reference
        afterward so reset_session() is a no-op on the next cycle.
        """
        if self.tesla_ctrl is not None:
            try:
                await self.tesla_ctrl.close()
            except Exception:  # pylint: disable=broad-exception-caught
                logger.debug(
                    "Failed to close Tesla controller during session cleanup",
                    exc_info=True,
                )
        if self.telegram_sender is not None:
            client = getattr(self.telegram_sender, "_telegram_client", None)
            if client is not None:
                session = getattr(client, "_session", None)
                if session is not None:
                    try:
                        await session.close()
                    except Exception:  # pylint: disable=broad-exception-caught
                        logger.debug(
                            "Failed to close Telegram session during cleanup",
                            exc_info=True,
                        )
                    client._session = None

    @staticmethod
    def _plug_states_from_candidates(
        candidate_details: list[CandidateDetail],
    ) -> dict[str, Any]:
        """Extract a compact per-plug state summary for log messages.

        Args:
            candidate_details: Output of _build_candidate_details.

        Returns:
            Dict keyed by plug name with desired/actual/can_toggle fields,
            excluding the tesla entry.
        """
        return {
            c.name: {
                "desired": c.desired_state,
                "actual": c.actual_state,
                "can_toggle": c.can_toggle,
            }
            for c in candidate_details
            if c.name != "tesla"
        }

    def reload_config(self) -> list[str]:
        """Hot-reload settings from devices.json.

        Must be called under self._lock (from run_cycle).
        Returns list of human-readable change descriptions.
        """
        device_config.reload()
        changes: list[str] = []

        if self._target_static or self._target_override is not None:
            new_target = self.target_wh
            new_band = self.target_wh_band
        else:
            now = self._clock.now()
            new_target = device_config.get_target_wh(now=now)
            new_band = device_config.get_target_wh_band(now=now)
        if new_target != self.target_wh:
            changes.append(f"target_wh: {self.target_wh} -> {new_target}")
            self.target_wh = new_target
        if new_band != self.target_wh_band:
            changes.append(
                f"target_wh_band: {self.target_wh_band} -> {new_band}"
            )
            self.target_wh_band = new_band
            self.engine.HYSTERESIS_WH = self._band_hysteresis(
                new_target, new_band
            )

        new_nbc = device_config.get_smartmeter_device()
        if new_nbc != self.nbc_device:
            changes.append(f"nbc_device: {self.nbc_device} -> {new_nbc}")
            self.nbc_device = new_nbc

        new_homekit = load_plugs_from_file()
        new_vocolinc = load_vocolinc_plugs_from_file()
        new_all: dict[str, Any] = {**new_homekit, **new_vocolinc}
        if set(new_all.keys()) != set(self.plugs.keys()) or any(
            new_all[k] != v for k, v in self.plugs.items() if k in new_all
        ):
            changes.append(f"plugs updated: {sorted(new_all.keys())}")
            self.plugs = new_all
            self.plug_ctrl.plugs = new_all  # type: ignore[attr-defined]
            self.sentinel_names = frozenset(
                name for name, plug in new_all.items() if plug.sentinel
            )

        new_tesla = load_tesla_config(config=self._cfg)
        if new_tesla != self.tesla_config:
            changes.append("tesla_config updated")
            self.tesla_config = new_tesla
            if new_tesla:
                self.engine = GapMinder(
                    hysteresis_wh=self.engine.HYSTERESIS_WH,
                    charge_amps_min=new_tesla.charge_amps_min,
                    charge_amps_max=new_tesla.charge_amps_max,
                    lumpy_first=getattr(
                        self.engine, "lumpy_first", self.lumpy_first
                    ),
                    ramp_aware=getattr(
                        self.engine, "ramp_aware", self.ramp_aware
                    ),
                )

        tg_config = device_config.get_telegram_config()
        new_devices = None
        new_alert_on_auth = True
        if tg_config:
            new_alert_on_auth = tg_config.get("alert_on_auth_error", True)
            devices = tg_config.get("devices")
            if devices:
                new_devices = {
                    name.lower(): set(actions)
                    for name, actions in devices.items()
                }
        if new_devices != self._telegram_devices:
            changes.append("telegram devices whitelist updated")
            self._telegram_devices = new_devices
        if new_alert_on_auth != self._telegram_alert_on_auth_error:
            self._telegram_alert_on_auth_error = new_alert_on_auth

        return changes

    def _check_config_changes(self) -> None:
        """Check .env and devices.json for changes; reload and log results.

        Called at the top of run_cycle() under self._lock. Live env knobs are
        re-resolved even when no file mtime moved, because ``os.environ`` can
        change without a file edit (tests, process managers).
        """
        config_changes = self._config_watcher.check()
        if config_changes.devices_changed:
            reload_changes = self.reload_config()
            if reload_changes:
                logger.info(
                    "config_reloaded devices.json changes=%s",
                    reload_changes,
                    extra={"event": "config_reloaded", "changes": reload_changes},
                )
        if config_changes.env_changed:
            restart_required = check_restart_required(config_changes.env_changed)
            if restart_required:
                logger.warning(
                    "config_env_changed requires_restart=%s changed_keys=%s",
                    restart_required, config_changes.env_changed,
                )
            else:
                logger.info(
                    "config_reloaded .env changed_keys=%s",
                    config_changes.env_changed,
                )
        self._refresh_live_env_settings()

    def _refresh_live_env_settings(self) -> None:
        """Re-resolve env settings that are live between cycles (G.1).

        ``LOAD_MANAGE_ENABLED``, ``LOAD_MANAGE_DRY_RUN``, and
        ``LOAD_TARGET_WH`` take effect on the next cycle. Values injected
        through ``LoadManagerConfig`` stay fixed for the manager's lifetime;
        :meth:`_refresh_target` owns the target override because decisions
        read it per cycle.
        """
        if not self._enabled_static:
            enabled = self._resolve_enabled(self._cfg)
            if enabled != self.enabled:
                logger.info(
                    "LOAD_MANAGE_ENABLED changed: %s -> %s",
                    self.enabled, enabled,
                )
                self.enabled = enabled
        if not self._dry_run_static:
            dry_run = self._cfg.dry_run
            if dry_run != self.dry_run:
                logger.warning(
                    "LOAD_MANAGE_DRY_RUN changed: %s -> %s",
                    self.dry_run, dry_run,
                )
                self.dry_run = dry_run

    def _timed(
        self, ctx: CycleContext, stage: str, fn: Callable[..., _T],
        *args: Any, **kwargs: Any,
    ) -> _T:
        """Run a pipeline stage and record its wall-clock duration.

        Args:
            ctx: Current pipeline context (receives the timing).
            stage: Stage name for ctx.timings.
            fn: Stage callable to invoke.
            *args: Positional args for fn.
            **kwargs: Keyword args for fn.

        Returns:
            Whatever fn returns.
        """
        start = _time_mod.perf_counter()
        try:
            return fn(*args, **kwargs)
        finally:
            ctx.timings[stage] = _time_mod.perf_counter() - start

    def run_cycle(self, force: bool = False) -> CycleResult:
        """Execute one load management cycle. Returns a CycleResult.

        Thread-safe: acquires lock for entire cycle to prevent race conditions
        with concurrent endpoint calls.

        The cycle runs as a seven-stage pipeline:
            0. Config check — detect .env / devices.json changes.
            1. Enabled check — bail early if disabled or outside time window.
            2. NBC fetch — obtain the current quarter-hour prediction.
            3. Pending-state check — skip if data is stale or pending effects
               are not yet reflected in the NBC data.
            4. Compute gap — prune old effects, compute adjusted Wh and gap.
            5. Async phase (single event loop) — fetch Tesla state, call
               decide(), execute all actions.
            6. Commit effects — sentinel check, persist succeeded effects,
               track Tesla amp state, hysteresis early exit.
            7. Build result — candidate details, no-action reason, final
               CycleResult.

        Args:
            force: If True, bypass stale-data check (debug only).

        Returns:
            CycleResult with status, diagnostics, and sleep_hint.
        """
        with self._lock:
            self._check_config_changes()

            ctx = CycleContext(
                now=self._clock.now(), force=force, cycle_id=_next_cycle_id()
            )

            def _finalize(res: CycleResult) -> CycleResult:
                """Attach the correlation id and stage timings to a result."""
                return replace(
                    res, cycle_id=ctx.cycle_id, timings=dict(ctx.timings)
                )

            # DEBUG: fires every ~30 s even when a cycle_early_exit /
            # cycle_complete event immediately follows; the boundary events
            # carry the signal, so the start marker stays at DEBUG.
            logger.debug("cycle_start id=%s force=%s",
                         ctx.cycle_id, force,
                         extra={"event": "cycle_start", "force": force,
                                "cycle_id": ctx.cycle_id})

            logger.debug("cycle_stage=enabled_check force=%s", force)
            if (result := self._timed(
                ctx, "enabled_check", self._stage_enabled_check, ctx
            )):
                logger.info("cycle_early_exit stage=enabled_check status=%s reason=%s",
                            result.status, result.diagnostics.reason if result.diagnostics else "none",
                            extra={"event": "cycle_early_exit", "stage": "enabled_check",
                                   "status": result.status,
                                   "reason": result.diagnostics.reason if result.diagnostics else "none",
                                   "cycle_id": ctx.cycle_id})
                return _finalize(result)

            logger.debug("cycle_stage=nbc_fetch")
            stage2_result = self._timed(
                ctx, "nbc_fetch", self._stage_nbc_fetch, ctx
            )
            # Escalate any persistent Emporia drift detected during the fetch
            # to ERROR + one-time Telegram alert, on both the success and
            # early-exit paths. Data-health alerts (fatal fetch errors,
            # 300 s meter staleness, pipeline stall) run on the same paths so
            # a swallowed fetch exception still pages (bugs/2026-09-16).
            self._drain_drift_alerts()
            stage2_reason = (
                stage2_result.diagnostics.reason
                if stage2_result is not None
                and stage2_result.diagnostics is not None
                else "ok"
            )
            self._check_data_health_alerts(ctx, pipeline_reason=stage2_reason)
            if stage2_result:
                logger.info("cycle_early_exit stage=nbc_fetch status=%s reason=%s",
                            stage2_result.status, stage2_result.diagnostics.reason if stage2_result.diagnostics else "none",
                            extra={"event": "cycle_early_exit", "stage": "nbc_fetch",
                                   "status": stage2_result.status,
                                   "reason": stage2_result.diagnostics.reason if stage2_result.diagnostics else "none",
                                   "cycle_id": ctx.cycle_id})
                return _finalize(stage2_result)

            logger.debug("cycle_stage=pending_check")
            if (result := self._timed(
                ctx, "pending_check", self._stage_pending_check, ctx
            )):
                logger.info("cycle_early_exit stage=pending_check status=%s reason=%s",
                            result.status, result.diagnostics.reason if result.diagnostics else "none",
                            extra={"event": "cycle_early_exit", "stage": "pending_check",
                                   "status": result.status,
                                   "reason": result.diagnostics.reason if result.diagnostics else "none",
                                   "cycle_id": ctx.cycle_id})
                return _finalize(result)

            logger.debug("cycle_stage=compute_gap predicted=%.1f",
                         ctx.predicted_wh)
            self._timed(ctx, "compute_gap", self._stage_compute_gap, ctx)

            logger.debug("cycle_stage=async_phase")
            self._timed(ctx, "async_phase", self._stage_async_phase, ctx)

            logger.debug("cycle_stage=commit sentinel=%s effects=%d",
                         ctx.sentinel_on, len(ctx.succeeded_effects))
            if (result := self._timed(ctx, "commit", self._stage_commit, ctx)):
                logger.info("cycle_early_exit stage=commit status=%s reason=%s",
                            result.status, result.diagnostics.reason if result.diagnostics else "none",
                            extra={"event": "cycle_early_exit", "stage": "commit",
                                   "status": result.status,
                                   "reason": result.diagnostics.reason if result.diagnostics else "none",
                                   "cycle_id": ctx.cycle_id})
                return _finalize(result)

            logger.debug("cycle_stage=build_result")
            result = self._timed(
                ctx, "build_result", self._stage_build_result, ctx
            )
            reason = result.diagnostics.reason if result.diagnostics else "none"
            logger.info("cycle_complete id=%s status=%s reason=%s actions=%d sleep_hint=%.1f timings=%s",
                        ctx.cycle_id, result.status, reason, len(result.actions), result.sleep_hint, ctx.timings,
                        extra={"event": "cycle_complete", "cycle_id": ctx.cycle_id,
                               "status": result.status,
                               "reason": reason, "actions_count": len(result.actions),
                               "sleep_hint": result.sleep_hint, "timings": ctx.timings,
                               "gap_wh": ctx.gap_wh, "adjusted_wh": ctx.adjusted_wh,
                               "predicted_wh": ctx.predicted_wh, "qh_name": ctx.qh_name})
            return _finalize(result)

    async def _execute_action(self, action: PendingEffect) -> bool:
        """Execute a single pending action against the appropriate controller.

        Args:
            action: The action to execute.

        Returns:
            True on success, False on failure.
        """
        try:
            if action.device_name == "tesla":
                return await self._execute_tesla_action(action)
            return await self._execute_plug_action(action)
        except Exception as e:
            logger.error(
                "Failed to execute action %s: %s", action, e, exc_info=True
            )
            return False

    async def _execute_plug_action(self, action: PendingEffect) -> bool:
        """Execute a plug on/off action."""
        if action.action == "turn_on":
            return await self.plug_ctrl.set_state(action.device_name, True)
        if action.action == "turn_off":
            return await self.plug_ctrl.set_state(action.device_name, False)
        logger.warning("Unknown plug action: %s", action.action)
        return False

    def _mark_vehicle_offline(self) -> None:
        """Flag the cycle when the last Tesla command hit VehicleOffline."""
        if (
            self.tesla_ctrl is not None
            and self.tesla_ctrl._last_command_vehicle_offline
        ):
            self._vehicle_offline_this_cycle = True

    def _handle_tesla_auth_error(self, error: TeslaAuthError) -> None:
        """Queue a Telegram auth-error notification for a Tesla failure.

        Args:
            error: The auth error raised by the controller.
        """
        assert self.tesla_ctrl is not None
        self._queue_auth_error_notification(
            str(error), self.tesla_ctrl.get_login_url()
        )

    async def _execute_tesla_action(self, action: PendingEffect) -> bool:
        """Execute a Tesla charging action.

        ``turn_on`` is disabled — the load manager must not start charging.
        The car must be started manually or via a separate automation.
        This is a no-op that logs a warning and returns False.

        ``turn_off`` maps to ``stop_charging`` and ``set_amps`` maps to
        ``set_charge_amps`` (or ``stop_charging`` when amps < 5).

        Returns:
            True on success, False on failure or when the action is suppressed.
        """
        assert self.tesla_config is not None
        assert self.tesla_ctrl is not None

        # turn_on is disabled: the load manager must not start charging.
        if action.action == "turn_on":
            logger.warning(
                "Tesla turn_on is disabled: the load manager must not start "
                "charging. Please start the car manually or via separate automation.",
                extra={"event": "tesla_turn_on_disabled"},
            )
            return False

        if action.action == "turn_off":
            return await self._execute_tesla_stop()
        if action.action == "set_amps":
            # Below the configured minimum charge rate the vehicle cannot
            # reduce further — stop charging instead. Use the configured
            # minimum, not the constant, so the execution floor and the
            # decision floor cannot disagree.
            if (
                action.target_amps is None
                or action.target_amps < self.tesla_config.charge_amps_min
            ):
                return await self._execute_tesla_stop()
            clamped_amps = min(action.target_amps, self.tesla_config.charge_amps_max)
            clamped_amps = min(clamped_amps, GapMinder.HARD_MAX_AMPS)
            try:
                result = await self.tesla_ctrl.set_charge_amps(clamped_amps)
                self._mark_vehicle_offline()
                return result
            except TeslaAuthError as e:
                self._handle_tesla_auth_error(e)
                return False
            except Exception as e:
                logger.error(
                    "Failed to set Tesla charge amps: %s", e, exc_info=True
                )
                return False
        logger.warning("Unknown Tesla action: %s", action.action)
        return False

    async def _execute_tesla_stop(self) -> bool:
        """Stop Tesla charging via the controller.

        Shared by the ``turn_off`` path and the ``set_amps``-below-minimum
        path of ``_execute_tesla_action`` so both entry points handle the
        VehicleOffline flag, auth errors, and generic failures identically.

        Returns:
            True on success, False on failure.
        """
        assert self.tesla_ctrl is not None
        try:
            result = await self.tesla_ctrl.stop_charging()
            self._mark_vehicle_offline()
            return result
        except TeslaAuthError as e:
            self._handle_tesla_auth_error(e)
            return False
        except Exception as e:
            logger.error(
                "Failed to stop Tesla charging: %s", e, exc_info=True
            )
            return False

    def close(self) -> None:
        """Close the LoadManager and release resources.

        Calls close on the Tesla controller to clean up any open aiohttp
        sessions. Also closes the TelegramSender if one is configured.
        Safe to call multiple times.
        """
        if self.tesla_ctrl is not None:
            try:
                asyncio.run(self.tesla_ctrl.close())
            except Exception as e:
                logger.warning("Failed to close Tesla controller: %s", e)

        if self.telegram_sender is not None:
            try:
                asyncio.run(self.telegram_sender.close())
            except Exception as e:
                logger.warning("Failed to close TelegramSender: %s", e)

    def provision_fleet_telemetry(
        self, config: FleetTelemetryProvisionConfig
    ) -> bool:
        """Provision the fleet-telemetry server via the Tesla Fleet API.

        Calls ``fleet_telemetry_config_create`` on the API and logs the result.

        Args:
            config: Provisioning parameters (hostname, CA cert, intervals).

        Returns:
            True on success, False on failure.
        """
        from load_controllers import fleet_telemetry_config_create  # avoid circular

        if self.tesla_ctrl is None:
            logger.error("provision_fleet_telemetry: No Tesla controller configured.")
            return False
        if not isinstance(self.tesla_ctrl, RealTeslaController):
            logger.error("provision_fleet_telemetry: Stub controller — cannot provision.")
            return False

        # Validate that a vehicle-command proxy URL is configured for this run.
        proxy_url = config.vehicle_command_proxy_url
        if not proxy_url:
            logger.error(
                "provision_fleet_telemetry: --tesla-vehicle-command-proxy is "
                "required. Pass the vehicle-command proxy URL (e.g., "
                "https://localhost:4444)."
            )
            print(
                "ERROR: --tesla-vehicle-command-proxy is required.  "
                "Pass the vehicle-command proxy URL (e.g., "
                "https://localhost:4444).",
                file=sys.stderr,
            )
            return False

        # Pre-flight: verify Tesla OAuth tokens exist before attempting API calls.
        # This gives a clear, actionable message instead of a cryptic "Refresh token
        # is missing" from deep inside the API client.
        tokens = load_tesla_tokens()
        if tokens is None:
            logger.error(
                "provision_fleet_telemetry: No Tesla OAuth tokens found. "
                "Run 'python app.py --tesla-auth-cli' on a machine with a "
                "browser: it prints a Tesla login URL, then asks you to paste "
                "the authorization code. Copy the resulting "
                ".tesla-tokens.json to this machine."
            )
            return False

        try:
            # Configure the proxy for this provisioning run only. This must
            # happen before fleet_telemetry_config_create() calls _ensure_api(),
            # which creates and caches the aiohttp session and API client.
            self.tesla_ctrl.configure_vehicle_command_proxy(
                config.vehicle_command_proxy_url,
                config.vehicle_command_proxy_ca_file,
            )
            asyncio.run(fleet_telemetry_config_create(self.tesla_ctrl, config))
            logger.info("provision_fleet_telemetry: Provisioning succeeded.")
            from mqtt_telemetry import _FLEET_TELEMETRY_DOTFILE
            _write_fleet_telemetry_dotfile(_FLEET_TELEMETRY_DOTFILE)
            logger.info(
                "provision_fleet_telemetry: wrote dotfile %s",
                _FLEET_TELEMETRY_DOTFILE,
            )
            return True
        except Exception as e:
            if isinstance(e, (KeyboardInterrupt, SystemExit)):
                raise
            logger.error("provision_fleet_telemetry: Provisioning failed: %s", e)
            return False


def provision_fleet_telemetry(config: FleetTelemetryProvisionConfig) -> bool:
    """CLI entrypoint for provisioning the fleet-telemetry server.

    Constructs a minimal LoadManager from env vars and calls
    ``provision_fleet_telemetry(config)``.

    Args:
        config: Provisioning parameters.

    Returns:
        True on success, False on failure.
    """
    try:
        lm = LoadManager()
        return lm.provision_fleet_telemetry(config)
    except Exception as e:
        logger.error("provision_fleet_telemetry CLI failed: %s", e)
        return False
