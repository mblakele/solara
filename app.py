"""
Flask application providing energy usage metrics and TOU reporting.

Provides endpoints for real-time energy metrics and historical
Time-of-Use aggregation from Emporia VUE API. Includes load management
for solar self-consumption optimization.

The application is built by the :func:`create_app` factory. Importing
this module has no side effects beyond constructing the module-level
``app`` singleton: background threads (MQTT subscriber, load-management
loop) are only started by an explicit call to
:func:`start_background_services` (see wsgi.py and the ``__main__``
block), so tests and tooling can import the module safely.
"""

import argparse
import asyncio
import atexit
from collections import Counter, deque
from dataclasses import dataclass, field
import fcntl
import concurrent.futures
import hashlib

import logging
import logging.handlers

import os
import sys
import signal
import tempfile
import threading

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, get_args
from urllib.parse import urlparse

import pytz
import requests
from flask import (
    Flask,
    Response,
    abort,
    after_this_request,
    current_app,
    has_app_context,
    make_response,
    render_template,
    request,
)
from flask.typing import ResponseReturnValue

from chart import per_second_sparkline
from config import Config, _config, get_timezone
from clock import Clock, RealClock
from constants import (
    FRESHNESS_LIVE_STALE_SECS,
    FRESHNESS_LIVE_WARN_SECS,
    FRESHNESS_RELOAD_STALE_SECS,
    FRESHNESS_RELOAD_WARN_SECS,
    METRICS_UPDATE_FALLBACK_SECS,
    STALE_DATA_THRESHOLD_SECS,
)

from energy_cache import DaemonThreadPoolExecutor, EnergyCache
from energy_aggregator import EnergyDataAggregator
from quantization import usable_window
import logfmt
from metrics import (
    create_metrics,
    Metrics,
    TOUBudgetExceeded,
    TOUReporter,
    TOUResult,
    RetryableMetricsException,
)
from mockdata import MetricsMock
import mqtt_telemetry
from load_models import CycleResult, CycleStatus, FleetTelemetryProvisionConfig
from sse_event import SSEBroadcaster, event_stream
from util import CustomJSONProvider, is_debug, qh_starts_for_window

from tesla_oauth import bp


# The state object is the single home for process-wide runtime flags; one
# attribute per lifecycle signal keeps each one explicit (18/17).
# pylint: disable=too-many-instance-attributes
@dataclass
class _AppState:
    """Mutable runtime state shared across views and background threads.

    Holds the module-level singletons that used to be plain globals so
    that ``create_app()`` can construct the app without side effects and
    tests can reset state by assigning fields on the instance.
    """

    energy_cache: EnergyCache
    sse_broadcaster: SSEBroadcaster
    load_manager: Any = None
    load_manager_lock: threading.Lock = field(default_factory=threading.Lock)
    load_manager_init_failed: bool = False
    last_cycle_result: CycleResult | None = None
    recent_cycles: deque[dict[str, Any]] = field(
        default_factory=lambda: deque(maxlen=10)
    )
    telegram_sender: Any = None
    consecutive_error_count: int = 0
    last_error_type: str | None = None
    lm_thread_started: bool = False
    # Cache refresher (architecture-v2 F.1): warms the cache when load
    # management is disabled so requests never fetch.
    cache_refiller_started: bool = False
    # Init-retry state (plan 2.6): failures back off instead of latching.
    load_manager_init_attempts: int = 0
    load_manager_next_init_retry_at: datetime | None = None
    # Liveness/health signals (plan 1.5).
    lm_heartbeat_at: datetime | None = None
    mqtt_subscriber_started: bool = False
    background_services_started_at: datetime | None = None
    # Watchdog input (plan 2.7): last completed loop iteration.
    lm_last_cycle_finished_at: datetime | None = None
    # Observability counters (architecture-v2 G.2): every cycle status,
    # early-exit reason, and arbitration verdict is countable without
    # reading logs.
    cycle_status_counts: Counter[str] = field(default_factory=Counter)
    early_exit_counts: Counter[str] = field(default_factory=Counter)
    arbitration_counts: Counter[str] = field(default_factory=Counter)


# Application-level configuration injected into all consumers.
_config = Config()

# Shared runtime state (cache, broadcaster, load-manager singleton, ...).
_state = _AppState(
    energy_cache=EnergyCache(),
    sse_broadcaster=SSEBroadcaster(),
)

# Cooperative shutdown signal (single-interrupt exit): background loops wait
# on this event instead of a bare sleep so a stop request ends them
# immediately. See request_shutdown().
_stop_event = threading.Event()
# Guard so signal-hook installation happens once (see
# install_shutdown_signal_hooks()).
_shutdown_hooks_installed = False

# Cross-process single-controller lock (architecture-v2 Phase B0.1): held
# for the process lifetime while background services run, released on
# shutdown. A second live claimant for the same deployment defers startup.
_controller_lock_fd: int | None = None


def _request_state() -> _AppState:
    """Return the runtime state bound to the active app.

    ``create_app()`` binds either the process singleton or a per-app state
    to ``app.extensions["solara_state"]`` (architecture-v2 A.1). Request
    handlers read through this helper so an injected cache or broadcaster
    actually serves that app's requests. Calls outside an app context (the
    background loops and tests that drive helpers directly) get the process
    singleton.
    """
    if has_app_context():
        state = current_app.extensions.get("solara_state")
        if isinstance(state, _AppState):
            return state
    return _state


def _request_config() -> Config:
    """Return the config bound to the active app, or the process singleton."""
    if has_app_context():
        cfg = current_app.config.get("SOLARA_CONFIG")
        if isinstance(cfg, Config):
            return cfg
    return _config


def camelize(obj: object) -> object:
    """Convert snake_case keys to camelCase recursively."""
    if isinstance(obj, dict):
        new_dict = {}
        for k, v in obj.items():
            if isinstance(k, str) and "_" in k:
                parts = k.split("_")
                new_key = parts[0] + "".join(p.capitalize() for p in parts[1:])
            else:
                new_key = k
            new_dict[new_key] = camelize(v)
        return new_dict
    if isinstance(obj, list):
        return [camelize(i) for i in obj]
    return obj


def _trim_output_device(device: dict[str, Any]) -> dict[str, Any]:
    """Truncate per_second_data to 300 samples and move it to the end of the dict.

    Called on device dicts before they are sent to the template or JSON endpoint,
    ensuring the output is compact and debug-friendly.

    Args:
        device: A device dict from mock data or production.

    Returns:
        New dict with per_second_data truncated to last 300 and moved to end.
    """
    data = device.get("per_second_data", [])
    trimmed = list(data[-300:]) if len(data) > 300 else data
    # Build ordered dict with per_second_data last.
    ordered: dict[str, Any] = {}
    for k, v in device.items():
        if k == "per_second_data":
            continue
        ordered[k] = v
    ordered["per_second_data"] = trimmed
    return ordered


def _enrich_metrics_for_sse(metrics_data: dict[str, Any], now: datetime | None = None) -> dict[str, Any]:
    """Apply lag recalculation, sample merging, and output trimming.

    Mirrors the runtime adjustments originally inlined in index() so
    SSE clients see current lag and accumulated per-second samples.

    Args:
        metrics_data: The metrics dict from a fetch or cache. Device entries
            are shallow-copied before enrichment, so the caller's dict is
            never mutated (get_or_fetch may return the same dict stored as
            full_metrics_dict — mutating it would inflate cached lag).
        now: Current time for lag calculation. Defaults to datetime.now(timezone.utc).

    Returns:
        The enriched metrics dict: the same top-level object, with device
        entries replaced by enriched copies.
    """
    if metrics_data is None:
        metrics_data = {"devices": [], "api_response": {}, "instant": now}
    if now is None:
        now = datetime.now(timezone.utc)
    # Copy the top-level dict: the source may be the cached
    # full_metrics_dict by reference, and rebinding "devices" below must
    # not persist lag-bumped copies back into the cache — every render
    # would otherwise inflate lag further for all later readers.
    metrics_data = dict(metrics_data)
    # Shallow-copy device entries before mutating them: the source dict may
    # be the cached full_metrics_dict, and in-place lag updates there would
    # accumulate elapsed time on every enrich pass.
    metrics_data["devices"] = [dict(d) for d in metrics_data.get("devices", [])]
    fetched_at = metrics_data.get("_fetched_at")
    if fetched_at is not None:
        elapsed = (now - fetched_at).total_seconds()
        for d in metrics_data.get("devices", []):
            cached_lag = d.get("lag", timedelta(0))
            d["lag"] = timedelta(seconds=cached_lag.total_seconds() + elapsed)
    samples = _request_state().energy_cache.samples
    if samples:
        accumulated = list(samples)
        devices = metrics_data.get("devices", [])
        if len(devices) == 1:
            devices[0]["per_second_data"] = accumulated
    metrics_data["devices"] = [_trim_output_device(d) for d in metrics_data.get("devices", [])]
    return metrics_data


def _metrics_freshness_payload(
    metrics_data: dict[str, Any],
    load_management: dict,
    refresh_secs: int | None,
    now: datetime | None = None,
) -> dict[str, Any] | None:
    """Compute the data-freshness strip payload for the dashboard.

    Unobtrusive single-line status: how old the per-second data is (the
    worst device lag) and when to expect the next update. The values are
    rendered into the ``_metrics.html`` fragment and ticked client-side by
    ``static/app.js``. The ``live`` flag doubles as the client's signal for
    whether SSE is a continuous driver (load management enabled: keep the
    page live) or a one-shot snapshot (load management disabled: keep the
    server auto-refresh / JS reload timer alive).

    Args:
        metrics_data: Metrics dict enriched by ``_enrich_metrics_for_sse``
            (device ``lag`` values are timedeltas).
        load_management: Load-management payload dict (empty when disabled).
        refresh_secs: Server auto-refresh interval in seconds, or None.
        now: Render-time clock (defaults to datetime.now(timezone.utc)).

    Returns:
        Dict with ``age_secs``, ``status``, ``next_update_secs``,
        ``lag_at`` (epoch ms), ``live`` and the mode-aware
        ``warn_secs``/``stale_secs`` thresholds; None when there are no
        devices (nothing meaningful to report).
    """
    if now is None:
        now = datetime.now(timezone.utc)

    lag_secs: list[float] = []
    for device in metrics_data.get("devices", []):
        lag = device.get("lag")
        if lag is not None:
            lag_secs.append(lag.total_seconds())
    if not lag_secs:
        return None

    age_secs = max(lag_secs)
    # Thresholds are mode-aware: refresh-driven pages (no load management)
    # see data arrive 120-180 s late, while SSE-driven pages (load
    # management) keep lag around 45-120 s on a ~30 s cycle. The client
    # ticks with the same warn/stale values via data-warn/data-stale.
    live = bool(load_management)
    warn_secs = FRESHNESS_LIVE_WARN_SECS if live else FRESHNESS_RELOAD_WARN_SECS
    stale_secs = FRESHNESS_LIVE_STALE_SECS if live else FRESHNESS_RELOAD_STALE_SECS
    if age_secs >= stale_secs:
        status = "stale"
    elif age_secs >= warn_secs:
        status = "aging"
    else:
        status = "fresh"

    next_update_secs: int | None = None
    if load_management:
        sleep_hint = load_management.get("sleep_hint")
        if sleep_hint is not None:
            next_update_secs = max(1, int(round(float(sleep_hint))))
    if next_update_secs is None and refresh_secs is not None and refresh_secs > 0:
        next_update_secs = int(refresh_secs)
    if next_update_secs is None:
        next_update_secs = METRICS_UPDATE_FALLBACK_SECS

    return {
        "age_secs": int(round(age_secs)),
        "status": status,
        "next_update_secs": next_update_secs,
        "lag_at": int(now.timestamp() * 1000),
        "live": live,
        "warn_secs": warn_secs,
        "stale_secs": stale_secs,
    }


# The template_folder and static_folder default to 'templates' and 'static'
# relative to the application path. Using the default root structure.


def _setup_file_logging(config: Config) -> logging.Handler | None:
    """Create a RotatingFileHandler if LOG_FILE is configured.

    Returns the handler so callers can attach it to additional loggers
    (e.g. gunicorn.error), or None if file logging is disabled.
    """
    log_file = config.log_file
    if not log_file:
        return None
    handler = logging.handlers.RotatingFileHandler(
        log_file,
        maxBytes=config.log_max_bytes,
        backupCount=config.log_backup_count,
    )
    json_mode = str(config.get("LOG_FORMAT", "text")).lower() == "json"
    handler.setFormatter(logfmt.create_formatter(
        json_mode,
        fmt="[%(asctime)s] [%(process)d] [%(levelname)s] %(name)s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S %z",
    ))
    return handler


# squelch internal log messages
for noisy in (
        "asyncio", "boto3", "botocore", "gunicorn.access",
        "urllib3", "requests"):
    logging.getLogger(noisy).setLevel(logging.WARNING)


def astimezone_filter(dt: datetime, tz_str: str) -> datetime:
    """Convert datetime to specified timezone for Jinja2 template filter."""
    tz = pytz.timezone(tz_str)
    return dt.astimezone(tz)


def parse_date_to_utc(date_str: str) -> datetime:
    """Parse date string and convert to UTC timezone.

    Raises:
        ValueError: If the string is malformed, or names a local time that
            is ambiguous (DST fall-back overlap) or nonexistent (DST
            spring-forward gap) in the configured timezone. Failing
            explicitly beats silently picking the wrong UTC instant.
    """
    tz = pytz.timezone(get_timezone())
    if "T" in date_str:
        dt = datetime.fromisoformat(date_str)
    else:
        dt = datetime.strptime(date_str, "%Y-%m-%d")
    if dt.tzinfo is None:
        try:
            # is_dst=None makes ambiguous/nonexistent local times raise
            # instead of silently resolving to an arbitrary offset.
            dt = tz.localize(dt, is_dst=None)
        except pytz.exceptions.InvalidTimeError as exc:
            raise ValueError(
                f"Ambiguous or nonexistent local time: {date_str!r}"
            ) from exc

    return dt.astimezone(pytz.utc)


def _get_model(
    logger: logging.Logger,
    instant: datetime,
    is_mock_error: bool = False,
    force_mock: bool = False,
    instant_minute: int | None = None,
):
    """Select and return the appropriate data model (mock or real).

    Raises RetryableMetricsException when is_mock_error is True.
    Returns MetricsMock in mock mode, Metrics otherwise.

    Args:
        logger: Logger instance.
        instant: Current datetime for the Metrics model.
        is_mock_error: If True, raise RetryableMetricsException.
        force_mock: If True, use MetricsMock even if real credentials exist.
        instant_minute: For testing — sets the minute component of MetricsMock's
            simulated "now" time (0-59). Only used in mock mode.
    """
    if is_mock_error:
        raise RetryableMetricsException("mock")
    cfg = _request_config()
    is_mock = cfg.is_mock_mode or force_mock
    if is_mock:
        if instant_minute is not None:
            return MetricsMock(instant_minute=instant_minute)
        return MetricsMock()
    return Metrics(instant, logger, config=cfg)


def _get_tou_model(
    start_date: datetime,
    end_date: datetime,
    force_mock: bool = False,
    budget_secs: float | None = None,
    config: Config | None = None,
) -> TOUResult:
    """Return TOU buckets and NBC total based on configuration.

    Raises requests.exceptions.HTTPError or IOError from TOUReporter, and
    TOUBudgetExceeded when *budget_secs* elapses between chunks.
    Returns a TOUResult with buckets (TOU totals), nbc (total Wh
    across all 15-minute periods), and periods (per-15-minute details).
    In mock mode, returns realistic non-zero values.

    Args:
        start_date: Range start (UTC).
        end_date: Exclusive range end (UTC).
        force_mock: Use mock data even when credentials are configured.
        budget_secs: Wall-clock budget checked between 15-minute chunks.
        config: Config to read; defaults to the process singleton. The
            request path passes its per-app config because this helper runs
            in a worker thread with no Flask app context.
    """
    cfg = config if config is not None else _config
    is_mock = cfg.is_mock_mode or force_mock
    if is_mock:
        mock = MetricsMock()
        periods = _mock_tou_periods(start_date, end_date)
        return TOUResult(
            buckets=mock.tou_result, nbc=mock.nbc_result, periods=tuple(periods)
        )
    model = TOUReporter(
        start_date,
        end_date,
        logger,
        config=cfg,
        budget_secs=budget_secs,
    )
    assert model.tou_result is not None
    assert model.nbc_result is not None
    return TOUResult(
        buckets=model.tou_result,
        nbc=model.nbc_result,
        periods=tuple(getattr(model, "periods", [])),
    )


# Request budget for a synchronous TOU report (architecture-v2 F.2). The
# 366-day cap bounds the chunk count; this bounds the wall clock so a slow
# API cannot reach the gunicorn timeout. Chunk-level checks stop the work
# cooperatively; the outer wait covers one stalled HTTP call.
_TOU_REQUEST_BUDGET_SECS = 45.0
_TOU_HARD_TIMEOUT_MARGIN_SECS = 2.0
# A running pyemvue call cannot be interrupted. One shared pool caps how
# many such calls can exist at once; a per-request pool leaked one blocked
# thread per timeout (review finding F.2).
_TOU_EXECUTOR_MAX_WORKERS = 4
_tou_executor: DaemonThreadPoolExecutor | None = None
_tou_executor_lock = threading.Lock()


def _get_tou_executor() -> DaemonThreadPoolExecutor:
    """Return the shared, bounded executor for TOU report calls."""
    global _tou_executor  # pylint: disable=global-statement
    with _tou_executor_lock:
        if _tou_executor is None:
            _tou_executor = DaemonThreadPoolExecutor(
                max_workers=_TOU_EXECUTOR_MAX_WORKERS
            )
        return _tou_executor


def _run_tou_with_budget(start_date: datetime, end_date: datetime) -> TOUResult:
    """Run a TOU report with a hard wall-clock bound.

    Args:
        start_date: Range start (UTC).
        end_date: Exclusive range end (UTC).

    Returns:
        The aggregated TOU result.

    Raises:
        TOUBudgetExceeded: The report did not finish inside the budget.
    """
    budget_secs = _TOU_REQUEST_BUDGET_SECS
    cfg = _request_config()
    future = _get_tou_executor().submit(
        _get_tou_model, start_date, end_date, False, budget_secs, cfg
    )
    try:
        return future.result(
            timeout=budget_secs + _TOU_HARD_TIMEOUT_MARGIN_SECS
        )
    except concurrent.futures.TimeoutError as exc:
        future.cancel()
        raise TOUBudgetExceeded(
            "TOU report exceeded its request time budget"
        ) from exc



def _mock_tou_periods(
    start_date: datetime, end_date: datetime
) -> list[dict[str, Any]]:
    """Build deterministic per-15-minute mock periods for a date range.

    Args:
        start_date: Range start (UTC).
        end_date: Range end (UTC).

    Returns:
        List of period dicts with timestamp, wh, and bucket keys,
        one per 15-minute step.
    """
    periods: list[dict[str, Any]] = []
    current = start_date
    idx = 0
    while current < end_date:
        bucket = EnergyDataAggregator.classify_timestamp(current)
        base = {"peak": 220.0, "part_peak": 150.0, "off_peak": 80.0}[bucket]
        wh = base + float(idx % 4) * 5.0
        periods.append({"timestamp": current, "wh": wh, "bucket": bucket})
        current += timedelta(minutes=15)
        idx += 1
    return periods


def _parse_details_param(value: str | None) -> bool | None:
    """Parse the details query param to an explicit bool or None (auto).

    Args:
        value: Raw query string value, or None when absent.

    Returns:
        True/False for recognized truthy/falsy values, None when absent
        (or unrecognized) so the caller falls back to the date-range default.
    """
    if value is None:
        return None
    normalized = value.strip().lower()
    if normalized in ("true", "1", "on", "yes"):
        return True
    if normalized in ("false", "0", "off", "no"):
        return False
    return None


def _is_single_day(start_date: datetime, end_date: datetime) -> bool:
    """Check whether a UTC range falls on one local calendar day.

    Args:
        start_date: Range start (UTC).
        end_date: Range end (UTC).

    Returns:
        True when both instants share the same device-timezone date.
    """
    tz = pytz.timezone(get_timezone())
    return start_date.astimezone(tz).date() == end_date.astimezone(tz).date()


def _local_date_str(value: datetime) -> str:
    """Format a datetime as a YYYY-MM-DD date in the device timezone."""
    tz = pytz.timezone(get_timezone())
    return value.astimezone(tz).strftime("%Y-%m-%d")


def _validate_dates(
    start_date_str: str | None,
    end_date_str: str | None,
    clock: Clock | None = None,
):
    """Parse and validate date parameters.

    Returns (start_date, end_date) as UTC datetimes or aborts with 400.
    Defaults end_date to the injected clock's current time when not
    provided (RealClock in production — always a correctly localized,
    timezone-aware instant; FakeClock in tests).

    A date-only ``end_date`` is inclusive: the local calendar day named
    by ``end_date_str`` is included, so ``2026-09-16`` alone fetches one
    full day. Explicit ``T`` timestamps keep their exact meaning.
    The fetch boundary (exclusive end, midnight after the end day) stays
    internal; the UI keeps echoing ``end_date_str`` verbatim.

    Args:
        start_date_str: Start date string, or None to abort with 400.
        end_date_str: End date string; defaults to now via *clock*.
        clock: Time source for the default end date. Defaults to RealClock.
    """
    if not start_date_str:
        return abort(400, "start_date is required")

    try:
        start_date = parse_date_to_utc(start_date_str)
    except (ValueError, TypeError):
        return abort(400, "Invalid start_date format")

    if end_date_str:
        try:
            if "T" not in end_date_str:
                # Advance the calendar date before localizing so DST days
                # span 23/25 hours rather than an unconditional 24 hours.
                next_day = datetime.strptime(end_date_str, "%Y-%m-%d") + timedelta(days=1)
                end_date = parse_date_to_utc(next_day.strftime("%Y-%m-%d"))
            else:
                end_date = parse_date_to_utc(end_date_str)
        except (ValueError, TypeError, OverflowError):
            return abort(400, "Invalid end_date format")
    else:
        end_date = (clock or RealClock()).now()

    date_diff = end_date - start_date
    if date_diff.days > 366:
        return abort(400, "Date range must be <= 366 days")

    return start_date, end_date


def _json_response(payload: Any) -> Response:
    """Create a JSON response with proper content type header."""
    resp = Response(current_app.json.dumps(payload))
    resp.headers["Content-Type"] = "application/json"
    return resp


def error_retryable(e: RetryableMetricsException) -> Response:
    """Handle retryable metrics exceptions with 5 second refresh."""
    resp = make_response(render_template("error_retryable.html", exception=e), 500)
    resp.headers["Refresh"] = "5"
    return resp


def _attach_cache_age(age_secs: int) -> None:
    """Attach an ``Age`` header to the response for a stale-cache serve.

    Args:
        age_secs: Whole seconds since the cached snapshot was fetched.
    """
    @after_this_request
    def _add_age_header(response: Response) -> Response:
        response.headers["Age"] = str(age_secs)
        return response


def _cache_cold_response(retry_secs: int) -> Response:
    """Return a fast 503 while the cache is still cold.

    Request handlers never fetch (architecture-v2 F.1): the background
    warmer owns the Emporia call that fills the cache. ``Retry-After``
    tells clients when to try again; HTML clients also get the empty
    dashboard with a short meta refresh so the page self-heals.

    Args:
        retry_secs: Hint for the ``Retry-After`` header.

    Returns:
        A 503 response with ``Retry-After`` set.
    """
    logger.warning("index: cache cold; serving 503 (retry in %ds)", retry_secs)
    if request.args.get("partial") is not None:
        resp = make_response("", 503)
    elif request.accept_mimetypes.accept_html:
        resp = make_response(
            render_template(
                "index.html",
                metrics={"devices": [], "api_response": {}, "instant": None},
                load_management={},
                refresh_secs=min(retry_secs, 5),
                freshness=None,
                quantization_seconds=None,
            ),
            503,
        )
    elif request.accept_mimetypes.accept_json:
        resp = _json_response(
            {"error": "cache warming", "retryAfterSecs": retry_secs}
        )
        resp.status_code = 503
    else:
        abort(406)
    resp.headers["Retry-After"] = str(retry_secs)
    return resp


def index() -> ResponseReturnValue:
    """Main index endpoint serving HTML or JSON based on Accept header.

    In mock mode, falls back to MetricsMock for deterministic test data.
    """
    logger.debug("index")
    cfg = _request_config()
    state = _request_state()
    is_mock_error = cfg.is_mock_error

    if is_mock_error:
        raise RetryableMetricsException("mock error")

    # Determine whether to use mock or real data
    is_mock = cfg.is_mock_mode

    now = datetime.now(timezone.utc)

    if is_mock:
        # Mock mode: use MetricsMock for deterministic test data
        instant_minute_str = request.args.get("instant_minute")
        instant_minute: int | None = None
        if instant_minute_str is not None:
            try:
                instant_minute = int(instant_minute_str)
            except (ValueError, TypeError):
                instant_minute = None
        model = _get_model(logger, now, is_mock_error, instant_minute=instant_minute)
        metrics_data = model.metrics
    else:
        # Real mode: serve the warm cache only. Fetching belongs to the
        # background warmer (the load-management loop, or the read-only
        # refresher when load management is disabled), so a cold or slow
        # Emporia API can never hold a request open (architecture-v2 F.1).
        cache = state.energy_cache
        metrics_data, cache_age_secs = cache.cached_metrics(now)
        if metrics_data is None:
            return _cache_cold_response(max(1, int(cache.ttl_seconds)))
        if cache_age_secs is not None and not cache.is_valid(now):
            _attach_cache_age(int(cache_age_secs))

    # Enrich metrics for output: recalculate lag, merge samples, trim output.
    metrics_data = _enrich_metrics_for_sse(metrics_data, now=now)

    # Gather load management state for display
    load_management = _build_load_management_payload()

    # Live-update fragments: the SSE client fetches these to swap sections
    # in place. Kept as plain HTML fragments so rendering stays in Jinja.
    partial = request.args.get("partial")

    # Refresh cadence for the page: the detected quantization window (when
    # present) drives both the server-side meta refresh and the freshness
    # strip's "next update" expectation. The same window is passed to the
    # templates so the sparkline downsamples to the quantized sample size
    # (wide bars instead of a sub-pixel per-second grating). Only HTML
    # rendering (full page or fragments) consumes it, so JSON clients skip
    # the cache read entirely.
    if partial is not None or request.accept_mimetypes.accept_html:
        refresh_secs: int | None = None
        quantization_seconds: int | None = None
        cache_data = state.energy_cache.data
        if cache_data is not None:
            quantization_seconds = usable_window(
                cache_data.quantization_seconds,
                cache_data.quantization_confidence,
            )
            refresh_secs = quantization_seconds
        if not metrics_data.get("devices"):
            # First-boot API outage: the 500 retry page is dead for
            # real-data paths (RetryableMetricsException is downgraded to a
            # warning + stale-cache serve in _run_fetch_with_timeout), so an
            # empty dashboard renders with a 200. Auto-refresh it so it
            # self-heals when data arrives — no manual reload needed.
            refresh_secs = 5
        freshness = _metrics_freshness_payload(
            metrics_data, load_management, refresh_secs, now=now
        )
    else:
        refresh_secs = None
        quantization_seconds = None
        freshness = None

    if partial is not None:
        if not request.accept_mimetypes.accept_html:
            abort(406)
        if partial == "metrics":
            return render_template(
                "_metrics.html",
                metrics=metrics_data,
                load_management=load_management,
                freshness=freshness,
                quantization_seconds=quantization_seconds,
            )
        if partial == "load":
            if not load_management or not metrics_data.get("debug"):
                # The legacy Load Management section only renders when debug
                # mode is enabled; otherwise the client simply clears (or
                # leaves absent) the section.
                return ""
            return render_template(
                "_load_management.html",
                load_management=load_management,
            )
        abort(400)

    # check for default html first, to handle missing Accept header.
    if request.accept_mimetypes.accept_html:
        if not metrics_data.get("devices"):
            logger.warning(
                "index: serving empty dashboard (no devices); auto-refreshing in %ds",
                refresh_secs,
            )
        return render_template(
            "index.html",
            metrics=metrics_data,
            load_management=load_management,
            refresh_secs=refresh_secs,
            freshness=freshness,
            quantization_seconds=quantization_seconds,
        )

    if request.accept_mimetypes.accept_json:
        payload: dict = camelize(metrics_data)  # type: ignore[assignment]
        payload["loadManagement"] = camelize(load_management)
        return _json_response(payload)

    return abort(406)


# Health-check tuning (plan 1.5): gates are deliberately conservative to
# avoid restart storms during boot or when load management is disabled.
_HEALTH_BOOT_GRACE_SECS = 300.0
_HEALTH_MQTT_DARK_SECS = 600.0
_HEALTH_MQTT_DISCONNECT_STALE_SECS = 60.0
_HEALTH_ERROR_THRESHOLD = 3
_HEALTH_LM_MIN_STALE_SECS = 120.0

# LoadManager init-retry tuning (plan 2.6).
_LM_INIT_RETRY_BASE_SECS = 30.0
_LM_INIT_RETRY_MAX_SECS = 600.0


def _lm_init_backoff_secs(attempts: int) -> float:
    """Exponential backoff for LoadManager init retries, capped.

    Args:
        attempts: 1-based count of failed init attempts.

    Returns:
        Seconds to wait before the next attempt.
    """
    return min(
        _LM_INIT_RETRY_BASE_SECS * (2 ** max(0, attempts - 1)),
        _LM_INIT_RETRY_MAX_SECS,
    )


def _compute_loop_sleep(result: Any, interval_secs: float) -> float:
    """Compute the LM loop's sleep duration defensively.

    A negative sleep hint or an exception from
    ``EnergyCache.sleep_interval_adjust`` must never kill the background
    thread (R10): clamp to >= 0 and fall back to the configured interval.

    Args:
        result: The cycle result (or None) from ``run_cycle``.
        interval_secs: Configured polling interval fallback.

    Returns:
        Non-negative seconds to sleep.
    """
    try:
        if result is not None and result.status == "disabled":
            raw = float(interval_secs)
        else:
            raw = _state.energy_cache.sleep_interval_adjust(
                interval_secs,
                datetime.now(pytz.timezone(_config.timezone)),
            )
    except Exception:  # pylint: disable=broad-exception-caught
        logger.warning(
            "sleep_interval_adjust failed; using configured interval",
            exc_info=True,
        )
        raw = float(interval_secs)
    return max(0.0, raw)


_stall_critical_last_at: datetime | None = None


def _check_stall_watchdog(now: datetime) -> None:
    """CRITICAL-log when enabled load management stops completing cycles.

    Rate-limited to one entry per hour so a prolonged stall stays visible
    without flooding logs.

    Called by ``_load_management_loop`` at the END of each iteration,
    BEFORE refreshing ``lm_last_cycle_finished_at`` — so it measures the
    duration of the iteration that just finished. Residual limitation: a
    thread that hangs mid-cycle never reaches this check at all; that
    case is covered by the /health heartbeat staleness instead.
    """
    global _stall_critical_last_at
    if _config.load_manage_enabled is False:
        return
    finished_at = _state.lm_last_cycle_finished_at
    if finished_at is None:
        return
    threshold = max(
        300.0, 10.0 * float(_config.load_manage_interval_secs)
    )
    stalled_for = (now - finished_at).total_seconds()
    if stalled_for <= threshold:
        return
    if (
        _stall_critical_last_at is not None
        and (now - _stall_critical_last_at).total_seconds() < 3600
    ):
        return
    _stall_critical_last_at = now
    logger.critical(
        "Load management stalled: no completed cycle for %.0fs "
        "(threshold %.0fs)",
        stalled_for,
        threshold,
    )


def _build_health_payload(now: datetime) -> dict[str, Any]:
    """Compute component health for the /health endpoint.

    Args:
        now: Current time (injected so tests can pin it).

    Returns:
        Dict with overall ``status`` ("ok" or "degraded") plus a
        ``components`` map: load_manager_thread, energy_cache,
        mqtt_telemetry, errors.
    """
    # Too many locals (23/21): one local per health signal keeps each
    # component's inputs explicit and independently testable.
    # pylint: disable=too-many-locals

    def _iso(value: datetime | None) -> str | None:
        return value.isoformat() if value is not None else None

    cfg = _request_config()
    state = _request_state()

    # ── Load-management thread liveness ──────────────────────────────
    lm_enabled = cfg.load_manage_enabled is not False
    heartbeat = state.lm_heartbeat_at
    lm_state = "disabled"
    lm_age: float | None = None
    if lm_enabled:
        if heartbeat is None:
            lm_state = "never_run"
        else:
            lm_age = (now - heartbeat).total_seconds()
            stale_bound = max(
                _HEALTH_LM_MIN_STALE_SECS,
                3.0 * float(cfg.load_manage_interval_secs),
            )
            lm_state = "alive" if lm_age <= stale_bound else "stale"

    # ── Emporia sample-cache freshness ────────────────────────────────
    cache_data = state.energy_cache.data
    cache_state = "empty"
    cache_age: float | None = None
    if (
        cache_data is not None
        and cache_data.samples
        and cache_data.data_start is not None
    ):
        # Per the contiguity axiom sample i occurs at data_start + i·s, so
        # the newest of N samples sits at data_start + (N-1)·s. Prefer the
        # maintained last_sample_at; the arithmetic is only a fallback.
        newest_sample = cache_data.last_sample_at or (
            cache_data.data_start
            + timedelta(seconds=len(cache_data.samples) - 1)
        )
        cache_age = (now - newest_sample).total_seconds()
        cache_state = (
            "fresh"
            if cache_age <= 2 * STALE_DATA_THRESHOLD_SECS
            else "stale"
        )
    started_at = state.background_services_started_at
    booted_long_ago = (
        started_at is not None
        and (now - started_at).total_seconds() > _HEALTH_BOOT_GRACE_SECS
    )
    cache_gated = lm_enabled and (
        cache_state == "stale"
        or (cache_state == "empty" and booted_long_ago)
    )

    # ── MQTT telemetry feed ───────────────────────────────────────────
    freshness = mqtt_telemetry.get_field_freshness()
    mqtt_last_age = (
        (now - max(freshness.values())).total_seconds()
        if freshness
        else None
    )
    mqtt_connected: bool | None = None
    if not state.mqtt_subscriber_started:
        mqtt_state = "not_started"
        mqtt_gated = False
    else:
        mqtt_connected = mqtt_telemetry.is_connected()
        if mqtt_last_age is None:
            mqtt_state = "waiting"
            mqtt_gated = booted_long_ago
        elif mqtt_last_age > _HEALTH_MQTT_DARK_SECS:
            # Most severe: no usable data for >10 min, whatever the cause.
            mqtt_state = "dark"
            mqtt_gated = True
        elif (
            not mqtt_connected
            and mqtt_last_age > _HEALTH_MQTT_DISCONNECT_STALE_SECS
        ):
            # Feed went dark recently enough that old cached messages
            # still look "fresh" — connection state closes that gap.
            mqtt_state = "disconnected"
            mqtt_gated = True
        else:
            mqtt_state = "receiving"
            mqtt_gated = False

    # ── Sustained cycle errors ────────────────────────────────────────
    errors_gated = (
        state.consecutive_error_count >= _HEALTH_ERROR_THRESHOLD
    )

    degraded = (
        lm_state == "stale" or cache_gated or mqtt_gated or errors_gated
    )
    return {
        "status": "degraded" if degraded else "ok",
        "components": {
            "load_manager_thread": {
                "state": lm_state,
                "last_heartbeat_at": _iso(heartbeat),
                "age_secs": lm_age,
            },
            "energy_cache": {
                "state": cache_state,
                "age_secs": cache_age,
            },
            "mqtt_telemetry": {
                "state": mqtt_state,
                "connected": mqtt_connected,
                "has_telemetry": bool(freshness),
                "last_update_age_secs": mqtt_last_age,
            },
            "errors": {
                "consecutive_error_count": state.consecutive_error_count,
                "last_error_type": state.last_error_type,
            },
        },
    }


def _record_cycle_metrics(result: CycleResult, lm: Any | None = None) -> None:
    """Count one cycle outcome for the metrics endpoint (G.2).

    Args:
        result: The cycle result returned by ``LoadManager.run_cycle()``.
        lm: The load manager that produced the result, or None.
    """
    machine = getattr(lm, "tesla_arbitration", None)
    verdict = getattr(machine, "state", None)
    # Serialize with the endpoint's snapshot read: a new status or reason
    # key can resize the Counter while a request copies it.
    with _state.load_manager_lock:
        _state.cycle_status_counts[result.status] += 1
        if (
            result.status not in ("ok", "dry-run")
            and result.diagnostics is not None
        ):
            reason = result.diagnostics.reason or "unknown"
            _state.early_exit_counts[f"{result.status}:{reason}"] += 1
        if verdict is not None:
            _state.arbitration_counts[
                str(getattr(verdict, "value", verdict))
            ] += 1


def metrics_endpoint() -> Response:
    """Return process counters as JSON for debugging without logs.

    Every ``CycleStatus`` is present even at zero, so a missing status is
    distinguishable from a status that never fired.
    """
    state = _request_state()
    with state.load_manager_lock:
        lm = state.load_manager
        cycle_status_counts = dict(state.cycle_status_counts)
        early_exit_counts = dict(state.early_exit_counts)
        arbitration_counts = dict(state.arbitration_counts)
    drift_escalations = getattr(lm, "drift_escalation_count", 0)
    cycles = {status: cycle_status_counts.get(status, 0)
              for status in get_args(CycleStatus)}
    payload = {
        "cycles": cycles,
        "earlyExits": early_exit_counts,
        "arbitration": arbitration_counts,
        "driftEscalations": drift_escalations,
        "sseEvictions": state.sse_broadcaster.eviction_count,
        "fetchTimeouts": state.energy_cache.fetch_timeout_count,
    }
    return _json_response(payload)


def health() -> Response:
    """Component health endpoint (always HTTP 200).

    Deploy tooling inspects the JSON ``status``/``components`` fields
    rather than the HTTP code, so a degraded instance can be observed
    and alerted on, not just blindly restarted.
    """
    payload = _build_health_payload(datetime.now(timezone.utc))
    return _json_response(camelize(payload))


def tou() -> ResponseReturnValue:
    """Time-of-Use API endpoint for energy consumption data."""
    logger.debug("tou")

    start_date_str = request.args.get("start_date")
    end_date_str = request.args.get("end_date")
    details_str = request.args.get("details")
    wants_html = request.accept_mimetypes.accept_html

    if not start_date_str and wants_html:
        # HTML report defaults to the current local date from midnight:
        # an empty picker load shows today's data without a 400.
        # JSON clients keep the strict 400 below.
        tz = pytz.timezone(get_timezone())
        start_date_str = datetime.now(tz).strftime("%Y-%m-%d")

    result = _validate_dates(start_date_str, end_date_str)
    if isinstance(result, Response):
        return result

    start_date, end_date = result

    try:
        tou_data = _run_tou_with_budget(start_date, end_date)
    except TOUBudgetExceeded:
        logger.warning(
            "TOU report exceeded its %.1fs budget; returning 504",
            _TOU_REQUEST_BUDGET_SECS,
        )
        return abort(
            504,
            "TOU report exceeded its time budget; narrow the date range",
        )
    except (requests.exceptions.HTTPError, IOError) as e:
        error_msg = str(e)
        if isinstance(e, requests.exceptions.HTTPError) and e.response is not None:
            try:
                error_msg = f"{error_msg}: {e.response.text}"
            except (requests.exceptions.RequestException, AttributeError):
                pass
        logger.error("TOU error: %s", error_msg)
        return abort(500, "Error fetching usage data")

    buckets = tou_data.buckets
    nbc = tou_data.nbc

    # Keep the selected end day separate from its exclusive fetch boundary.
    display_end = (
        end_date - timedelta(microseconds=1)
        if end_date_str and "T" not in end_date_str else end_date
    )
    # Details default: on for single local days, off for multi-day ranges.
    # An explicit ?details=true/false/1/0/on/off always wins.
    show_details = _parse_details_param(details_str)
    if show_details is None:
        show_details = _is_single_day(start_date, display_end)
    periods = list(tou_data.periods) if show_details else []

    if wants_html:
        return render_template(
            "tou.html",
            start_date=start_date_str,
            end_date=end_date_str or "",
            start_picker=_local_date_str(start_date),
            end_picker=_local_date_str(display_end),
            buckets=buckets,
            nbc=nbc,
            periods=periods,
            show_details=show_details,
            timezone=get_timezone(),
        )

    payload: dict[str, Any] = {
        "start_date": start_date_str,
        "end_date": end_date_str,
        "buckets": buckets.to_dict(),
        "nbc": nbc,
    }
    if show_details:
        payload["periods"] = periods
    return _json_response(payload)


# === Load Management State ===


def _cycle_result_to_dict(result: CycleResult | dict | None) -> dict:
    """Convert a CycleResult to a plain dict for JSON serialization.

    Accepts both CycleResult objects (calling .to_dict()) and plain dicts
    (returned directly) for compatibility with existing tests.

    Args:
        result: The CycleResult or dict to convert.

    Returns:
        A plain dict representation suitable for JSON serialization
        and template rendering.
    """
    if result is None:
        return {}
    if isinstance(result, dict):
        return result
    return result.to_dict()


def sort_devices_for_display(
    devices: dict[str, Any],
    plugs: dict[str, Any] | None = None,
    sentinel_names: set[str] | frozenset[str] | list[str] | None = None,
) -> dict[str, Any]:
    """Order device states for the dashboard Devices grid.

    Sentinel plugs first, then regular plugs in priority order (higher
    number first, matching the turn-on decision order). Ties break by
    name (case-insensitive), then hardware id (``accessory_id``, which
    holds the vocolinc ``device_name``), then raw name so the order
    is total. Anything else (vehicles such as tesla) sorts last.

    Args:
        devices: Device-name → state dicts in tracker insertion order.
        plugs: Plug-name → config (must expose ``priority`` and
            ``accessory_id``); entries absent here sort with the
            trailing group.
        sentinel_names: Names treated as sentinels (first group).

    Returns:
        New dict with the same entries in display order.
    """
    sentinels = set(sentinel_names or [])
    if not isinstance(plugs, dict):
        plugs = {}

    def sort_key(name: str) -> tuple[int, int, str, str, str]:
        if name in sentinels:
            group = 0
        elif name in plugs:
            group = 1
        else:
            group = 2
        plug = plugs.get(name)
        priority = getattr(plug, "priority", 0)
        try:
            priority_num = int(priority)
        except (TypeError, ValueError):
            priority_num = 0
        device_id = str(getattr(plug, "accessory_id", "") or "")
        return (group, -priority_num, name.lower(), device_id, name)

    return dict(sorted(devices.items(), key=lambda item: sort_key(item[0])))


def _history_targets(
    lm: Any, metrics_dict: dict[str, Any] | None
) -> dict[str, dict[str, int]]:
    """Per-quarter target envelope for the index page's Recent pills.

    The Recent pills show QH2-QH4 of the NBC window. Each pill must be
    graded against the target that was in effect during its own quarter, so
    the map resolves at each slot's wall-clock start instead of the current
    time.

    Args:
        lm: LoadManager instance that owns target resolution.
        metrics_dict: Full metrics dict from ``EnergyCache.full_metrics_dict``.
            Its top-level ``data_start`` and ``_fetched_at`` and the nbc
            device's ``per_second_data`` describe the window behind the nbc
            set.

    Returns:
        Dict of QH name to ``{"target_wh": ..., "hysteresis_wh": ...}``.
        Empty when the window cannot be identified.
    """
    if not metrics_dict:
        return {}
    data_start = metrics_dict.get("data_start")
    fetched_at = metrics_dict.get("_fetched_at")
    nbc_device = next(
        (d for d in (metrics_dict.get("devices") or []) if d.get("nbc")),
        None,
    )
    if data_start is None or fetched_at is None or nbc_device is None:
        return {}
    sample_count = len(nbc_device.get("per_second_data") or [])
    if sample_count <= 0:
        return {}
    starts = qh_starts_for_window(data_start, sample_count, fetched_at)
    history: dict[str, dict[str, int]] = {}
    for qh_key, quarter in (nbc_device.get("nbc") or {}).items():
        start = starts.get(qh_key)
        if quarter is None or start is None:
            continue
        history[qh_key] = {
            "target_wh": lm.target_wh_at(start),
            "hysteresis_wh": lm.hysteresis_wh_at(start),
        }
    return history


def _build_load_management_payload(lm: Any = None) -> dict:
    """Build a load management state payload for the index endpoint.

    Args:
        lm: Optional LoadManager instance.  When provided, the caller
            already holds ``_state.load_manager_lock`` (e.g. the background
            loop) and the payload is built from this instance without
            re-acquiring the lock or calling ``_get_load_manager()``.
            When omitted, the load manager is resolved under the lock;
            an empty dict is returned if load management is disabled or
            the manager is unavailable.

    Returns:
        Dict with enabled flag, device states, pending effects, and the
        last cycle result; an empty dict when unavailable.
    """
    if lm is None:
        cfg = _request_config()
        state = _request_state()
        if cfg.load_manage_enabled is False:
            return {}
        # Read-only: requests must never construct a LoadManager
        # (architecture-v2 F.2); the background loop owns initialization.
        with state.load_manager_lock:
            lm = state.load_manager
        if lm is None:
            return {}
        with state.load_manager_lock:
            last_result = _cycle_result_to_dict(state.last_cycle_result) if state.last_cycle_result else {}
    else:
        state = _request_state()
        last_result = _cycle_result_to_dict(state.last_cycle_result) if state.last_cycle_result else {}

    sentinel_names = sorted(getattr(lm, "sentinel_names", frozenset()))
    state_dict = lm.state.to_dict()
    # Predictable Devices-grid order: sentinels, plugs by priority, vehicles.
    devices = state_dict.get("devices")
    if isinstance(devices, dict):
        state_dict["devices"] = sort_devices_for_display(
            devices,
            getattr(lm, "plugs", None),
            sentinel_names,
        )
    # Sentinels are special: never surface pending effects for them, even
    # if one somehow exists in the tracker.
    if sentinel_names:
        sentinels = set(sentinel_names)
        state_dict["pending_effects"] = [
            eff
            for eff in state_dict.get("pending_effects", [])
            if eff.get("device_name") not in sentinels
        ]

    payload: dict = {
        "enabled": lm.enabled,
        "dry_run": lm.dry_run,
        "target_wh": lm.target_wh,
        "history_targets": _history_targets(
            lm, state.energy_cache.full_metrics_dict
        ),
        "nbc_device": lm.nbc_device,
        "state": state_dict,
        "sentinel_names": sentinel_names,
        "last_cycle_result": last_result,
        "sleep_hint": last_result.get("sleep_hint", lm.config_interval_secs),
        "sleep_hint_at": last_result.get("sleep_hint_at"),
    }

    return payload


def _get_load_manager():
    """Get or create the singleton LoadManager instance.

    Initialization failures are not permanent (plan 2.6): the next call
    after the backoff window elapses retries construction, so a transient
    bad devices.json heals without a process restart.
    """
    with _state.load_manager_lock:
        if _state.load_manager is None:
            now_ = datetime.now(timezone.utc)
            if _state.load_manager_init_failed:
                next_at = _state.load_manager_next_init_retry_at
                if next_at is not None and now_ < next_at:
                    return None
            try:
                from load_manager import LoadManager, LoadManagerConfig

                def metrics_fetch():
                    now = datetime.now(timezone.utc)
                    return _state.energy_cache.get_or_fetch(
                        lambda: create_metrics(_state.energy_cache, datetime.now(pytz.timezone(_config.timezone)), logger),
                        now,
                        force=True
                    )[0]

                # Wire up Telegram notifications if configured (env vars or
                # devices.json telegram section).
                from telegram import TelegramSender

                telegram_sender = TelegramSender.from_config()
                if telegram_sender is not None:
                    logger.info(
                        "Telegram notifications enabled for chat %s",
                        telegram_sender.config.chat_id,
                    )
                else:
                    logger.info("Telegram notifications disabled (no config)")

                _state.telegram_sender = telegram_sender

                _state.load_manager = LoadManager(
                    LoadManagerConfig(
                        config=_config,
                        metrics_fetch=metrics_fetch,
                        config_interval_secs=_config.load_manage_interval_secs,
                        plug_poll_interval_secs=_config.plug_poll_interval_secs,
                        telegram_sender=telegram_sender,
                        energy_cache=_state.energy_cache,
                    ),
                )
                _state.load_manager._start_plug_polling()
                logger.info("LoadManager initialized")
                _state.load_manager_init_failed = False
                _state.load_manager_init_attempts = 0
                _state.load_manager_next_init_retry_at = None

            except Exception as e:
                _state.load_manager_init_attempts += 1
                delay = _lm_init_backoff_secs(
                    _state.load_manager_init_attempts
                )
                _state.load_manager_next_init_retry_at = now_ + timedelta(
                    seconds=delay
                )
                _state.load_manager_init_failed = True
                logger.warning(
                    "Failed to initialize LoadManager "
                    "(attempt %d, retry in %.0fs): %s",
                    _state.load_manager_init_attempts,
                    delay,
                    e,
                    exc_info=True,
                )
        return _state.load_manager


def _send_error_alert(exc: Exception) -> None:
    """Send a telegram error alert for background loop errors.

    Args:
        exc: The exception that triggered the alert.
    """
    from telegram import build_error_notification

    if _state.telegram_sender is None or not _state.telegram_sender.is_configured:
        return
    event = build_error_notification(f"{type(exc).__name__}: {exc}")
    try:
        _state.telegram_sender.send_notification_sync(event)
    except Exception:  # pylint: disable=broad-exception-caught
        logger.warning("Failed to send error alert", exc_info=True)


def _load_management_loop() -> None:
    """Background thread that runs load management cycle with adaptive sleep."""
    interval_secs_config = _config.load_manage_interval_secs
    logger.info(
        "Load management background loop started: dry-run=%s, mock=%s, interval=%d",
        _config.dry_run, _config.is_mock_mode, interval_secs_config
    )
    while not _stop_event.is_set():
        _state.lm_heartbeat_at = datetime.now(timezone.utc)
        result = None
        try:
            lm = _get_load_manager()
            if lm is not None:
                result = lm.run_cycle()
                _record_cycle_metrics(result, lm)
                lm._send_pending_notifications_sync()  # flush Telegram sends outside lock
                with _state.load_manager_lock:
                    _state.last_cycle_result = result
                    _state.recent_cycles.append({
                        "cycle_id": result.cycle_id,
                        "status": result.status,
                        "reason": result.diagnostics.reason if result.diagnostics else None,
                        "actions_count": len(result.actions),
                        "sleep_hint": result.sleep_hint,
                        "gap_wh": result.gap_wh,
                        "timestamp": datetime.now(timezone.utc).isoformat(),
                    })
                    lm_payload = _build_load_management_payload(lm)
                logger.debug("Load management cycle result: %s", result)
                if (
                    result.status == "no_incomplete_qh"
                    and _state.energy_cache.data is None
                ):
                    logger.warning(
                        "Load management: no data available (possible network issue)"
                    )
                _state.sse_broadcaster.publish("load_cycle", camelize(lm_payload))
                full_metrics_dict = _state.energy_cache.full_metrics_dict
                if full_metrics_dict is not None:
                    _state.sse_broadcaster.publish(
                        "metrics_update",
                        camelize(_enrich_metrics_for_sse(dict(full_metrics_dict))),
                    )
            interval_secs = interval_secs_config
        except RetryableMetricsException as e:
            interval_secs = interval_secs_config
            logger.warning("Load management cycle retryable: %s", e)
        except Exception as e:
            interval_secs = interval_secs_config
            _state.consecutive_error_count += 1
            _state.last_error_type = type(e).__name__
            logger.error(
                "Error in load management loop: %s", e, exc_info=True
            )
            _state.energy_cache.invalidate()
            if _state.consecutive_error_count == 1 or _state.consecutive_error_count % 10 == 0:
                _send_error_alert(e)
        else:
            if result is not None:
                interval_secs = result.sleep_hint
            _state.consecutive_error_count = 0
            _state.last_error_type = None

        # Check BEFORE refreshing: the watchdog must measure how long the
        # iteration that just completed took. Refreshing first (the original
        # ordering) made stalled_for ≈ 0 every cycle and the CRITICAL branch
        # unreachable — see review finding #1.
        now = datetime.now(timezone.utc)
        _check_stall_watchdog(now)
        _state.lm_last_cycle_finished_at = now
        interval_secs_adjusted = _compute_loop_sleep(result, interval_secs)
        logger.debug("Load management sleeping %.1f", interval_secs_adjusted)
        # Event-based sleep: request_shutdown() ends the wait (and this
        # loop) immediately instead of after the full interval.
        if _stop_event.wait(interval_secs_adjusted):
            break

def load_status() -> Response:
    """Read-only endpoint returning current load management state.

    Returns StateTracker state, last cycle result timestamp, enabled/disabled flag,
    and cache status.
    """
    state = _request_state()
    with state.load_manager_lock:
        lm = state.load_manager
        last_result = (
            _cycle_result_to_dict(state.last_cycle_result)
            if state.last_cycle_result
            else {}
        )
    if lm is None:
        return abort(503, "LoadManager not initialized")

    cache_data = state.energy_cache.data
    if cache_data is not None:
        cache_payload = {
            "data_start": (
                cache_data.data_start.isoformat()
                if cache_data.data_start
                else None
            ),
            "last_fetch_at": (
                cache_data.last_fetch_at.isoformat()
                if cache_data.last_fetch_at
                else None
            ),
            "sample_count": cache_data.sample_count,
        }
    else:
        cache_payload = None

    mqtt_updates = mqtt_telemetry.get_field_freshness()
    last_update_at = max(mqtt_updates.values()) if mqtt_updates else None
    mqtt_age = (
        (datetime.now(timezone.utc) - last_update_at).total_seconds()
        if last_update_at is not None
        else None
    )

    payload = {
        "enabled": lm.enabled,
        "target_wh": lm.target_wh,
        "nbc_device": lm.nbc_device,
        "devices": {},
        "pending_effects": [],
        "last_cycle_result": last_result,
        "recent_cycles": list(state.recent_cycles),
        "consecutive_error_count": state.consecutive_error_count,
        "last_error_type": state.last_error_type,
        "sse_subscriber_count": state.sse_broadcaster.subscriber_count(),
        "cache": cache_payload,
        "mqtt": {
            "has_telemetry": mqtt_telemetry.has_telemetry(),
            "connected": mqtt_telemetry.is_connected(),
            "last_update_age_secs": mqtt_age,
        },
    }

    devices = lm.state.snapshot_devices()
    effects = lm.state.snapshot_effects()
    for name, device_state in devices.items():
        payload["devices"][name] = {
            "desired_state": device_state.desired_state,
            "actual_state": device_state.actual_state,
            "current_amps": device_state.current_amps,
            "last_toggle": (
                device_state.last_toggle.isoformat()
                if device_state.last_toggle
                else None
            ),
            "state": lm.state.plug_state_for(
                device_state, effects
            ).value,
        }

    for effect in effects:
        payload["pending_effects"].append(
            {
                "device_name": effect.device_name,
                "action": effect.action,
                "timestamp": effect.timestamp.isoformat(),
            }
        )
    return _json_response(camelize(payload))


def stream_status():
    """SSE endpoint streaming load management state and metrics updates.

    On connect, emits an initial_load_state event with the current load
    management payload, and an initial_metrics event (if cached metrics
    are available). Then subscribes to the SSE broadcaster for ongoing
    load_cycle and metrics_update events as they occur.
    """
    initial: list[tuple[str, object]] = [
        ("initial_load_state", camelize(_build_load_management_payload())),
    ]
    state = _request_state()
    full_metrics_dict = state.energy_cache.full_metrics_dict
    if full_metrics_dict is not None:
        initial.append(
            ("initial_metrics", camelize(_enrich_metrics_for_sse(dict(full_metrics_dict))))
        )
    return Response(
        event_stream(state.sse_broadcaster, initial_events=initial, dumper=current_app.json.dumps),
        mimetype="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        }
    )


def _start_mqtt_subscriber() -> None:
    """Start the MQTT subscriber thread for Tesla fleet-telemetry events.

    Idempotent (mirrors the load-manager thread guard): repeated calls are
    no-ops. The underlying :func:`mqtt_telemetry.start_mqtt_subscriber`
    self-guards too, so embedders calling it directly are equally safe.
    """
    if _state.mqtt_subscriber_started:
        return
    from mqtt_telemetry import start_mqtt_subscriber as _start
    _start(_config)
    _state.mqtt_subscriber_started = True
    logger.info("MQTT subscriber started")


def _start_load_manager_thread():
    """Start the load management background thread (called once per process)."""
    if _state.lm_thread_started:
        return
    _state.lm_thread_started = True
    lm_thread = threading.Thread(target=_load_management_loop, daemon=True)
    lm_thread.start()


# Cache refresher cadence floor (architecture-v2 F.1). The effective
# cadence is half the cache TTL so a snapshot is refreshed before it is
# served stale for long; the floor keeps a tiny TTL from busy-looping.
_CACHE_REFILL_MIN_INTERVAL_SECS = 5.0


def _refill_cache_once() -> None:
    """Fetch fresh metrics into the shared cache once (background warmer).

    Runs inside the cache-refiller thread, on the metrics-refresh cadence
    (half the cache TTL, floored at 5s). After the metrics fetch, refreshes
    plug states so the two probes share a single vector and plug state stays
    fresh between load-management cycles.
    """
    now = datetime.now(timezone.utc)
    _state.energy_cache.get_or_fetch(
        lambda: create_metrics(
            _state.energy_cache,
            datetime.now(pytz.timezone(_config.timezone)),
            logger,
        ),
        now,
    )
    _lm = _state.load_manager
    if _lm is not None:
        asyncio.run(_lm.refresh_plug_states())   # NEW: async metrics-refresh plug vector


def _cache_refiller_interval_secs() -> float:
    """Return the refresher cadence: half the cache TTL, floored.

    Returns:
        Seconds to wait between refresher passes.
    """
    return max(
        _CACHE_REFILL_MIN_INTERVAL_SECS,
        float(_state.energy_cache.ttl_seconds) / 2.0,
    )


def _cache_refiller_loop() -> None:
    """Keep the shared cache warm while load management is disabled.

    With load management off there is no cycle to fetch data, so this
    read-only loop owns refreshing the cache. Request handlers never fetch
    (architecture-v2 F.1): they serve what this loop stores.
    """
    logger.info("Cache refresher loop started (load management disabled)")
    while not _stop_event.is_set():
        try:
            _refill_cache_once()
        except Exception:  # pylint: disable=broad-exception-caught
            # The loop must survive any single failed pass; the cache logs
            # the underlying error and the next pass retries.
            logger.exception("Cache refresher pass failed")
        if _stop_event.wait(_cache_refiller_interval_secs()):
            break


def _start_cache_refiller() -> None:
    """Start the cache refresher thread (called once per process)."""
    if _state.cache_refiller_started:
        return
    _state.cache_refiller_started = True
    threading.Thread(target=_cache_refiller_loop, daemon=True).start()


def _shutdown_load_manager():
    """Clean up LoadManager resources on process exit.

    Nulls the manager before closing so re-entrant calls (atexit after
    request_shutdown) are natural no-ops.
    """
    with _state.load_manager_lock:
        lm = _state.load_manager
        if lm is not None:
            _state.load_manager = None
            try:
                lm.close()
                logger.info("LoadManager shut down cleanly")
            except Exception as e:
                logger.warning("Error during LoadManager shutdown: %s", e)


def request_shutdown(reason: str) -> None:
    """Request cooperative shutdown of background services.

    Idempotent and safe to call from signal handlers, gunicorn worker hooks,
    and atexit: sets the stop event every background loop waits on, ends all
    SSE streams so no worker-pool thread blocks interpreter finalization,
    stops the MQTT subscriber, and closes the LoadManager exactly once.

    Args:
        reason: Short tag identifying the shutdown trigger (for logs).
    """
    if _stop_event.is_set():
        return
    logger.info("Shutdown requested (%s)", reason)
    _stop_event.set()
    _state.sse_broadcaster.close_all()
    from mqtt_telemetry import stop_mqtt_subscriber  # avoid import cycle

    # Unconditional: stop_mqtt_subscriber() is idempotent and safe even
    # when the app-layer flag was never set (an embedder may have started
    # the subscriber directly, bypassing start_background_services()).
    stop_mqtt_subscriber()
    # Stop the fixed-cadence plug-state poller before closing the
    # LoadManager, so the last poll cycle completes cleanly.
    if _state.load_manager is not None:
        _state.load_manager._stop_plug_polling()
    _shutdown_load_manager()
    _release_controller_slot()


def install_shutdown_signal_hooks() -> None:
    """Chain cooperative-shutdown handlers over installed signal handlers.

    For each of SIGINT/SIGQUIT/SIGTERM whose current disposition is a
    callable handler (gunicorn's, Python's default, ...), installs a
    wrapper that calls :func:`request_shutdown` first and then delegates,
    preserving the host's own shutdown semantics (graceful SIGTERM vs fast
    SIGINT). Non-callable dispositions (SIG_DFL/SIG_IGN) are left untouched.
    Idempotent; must be called from the main thread.

    Called by the gunicorn ``post_worker_init`` hook (after the worker's own
    ``init_signals()``) and by the ``python app.py`` entry point.
    """
    global _shutdown_hooks_installed
    if _shutdown_hooks_installed:
        return

    def _make_handler(sig_name: str, previous: Any) -> Any:
        def _handler(signum: int, frame: Any) -> None:
            request_shutdown(f"signal:{sig_name}")
            if callable(previous):
                previous(signum, frame)

        return _handler

    for sig in (signal.SIGINT, signal.SIGQUIT, signal.SIGTERM):
        previous = signal.getsignal(sig)
        if not callable(previous):
            continue
        signal.signal(sig, _make_handler(signal.Signals(sig).name, previous))
    _shutdown_hooks_installed = True


def _controller_lock_path() -> str:
    """Return the cross-process lock file path for controller claims.

    The default is scoped to this deployment directory, so two Solara
    checkouts on one host do not fight over a single host-wide lock. Set
    ``SOLARA_CONTROLLER_LOCK`` to share a different path across replicas.
    """
    override = os.environ.get("SOLARA_CONTROLLER_LOCK")
    if override:
        return override
    deployment = os.path.dirname(os.path.abspath(__file__))
    digest = hashlib.sha1(deployment.encode("utf-8")).hexdigest()[:12]
    return os.path.join(
        tempfile.gettempdir(), f"solara-controller-{digest}.lock"
    )


def _claim_controller_slot() -> bool:
    """Acquire the single-controller lock for this process.

    Returns:
        True when this process may run the load manager and MQTT subscriber;
        False when another live controller already holds the slot.
    """
    global _controller_lock_fd  # pylint: disable=global-statement
    if _controller_lock_fd is not None:
        # A repeat start in the same process is idempotent, not a rival
        # claimant.
        return True
    path = _controller_lock_path()
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return False
    _controller_lock_fd = fd
    return True


def _release_controller_slot() -> None:
    """Release the controller lock acquired by :func:`_claim_controller_slot`."""
    global _controller_lock_fd  # pylint: disable=global-statement
    if _controller_lock_fd is not None:
        os.close(_controller_lock_fd)
        _controller_lock_fd = None


def start_background_services() -> None:
    """Start MQTT subscriber and load-management background threads.

    Intentionally NOT called at import time: importing the module must be
    side-effect free so tests and tooling can import it safely. The gunicorn
    entry point (wsgi.py) and the ``__main__`` block call this explicitly
    after the app is constructed.

    Single-controller guard (architecture-v2 Phase B0.1): the first claimant
    acquires the cross-process controller lock and starts background
    services; a second claimant defers (logs CRITICAL, serves reads and the
    SSE bootstrap only). The lock is held for the process lifetime and
    released on shutdown.
    """
    if not _claim_controller_slot():
        logger.critical(
            "Another Solara controller already holds the controller slot; "
            "skipping background service start (single-controller guard)."
        )
        return
    if _config.load_tesla_controller == "real":
        _start_mqtt_subscriber()
    if _config.load_manage_enabled is not False:
        _start_load_manager_thread()
    else:
        _start_cache_refiller()
    _state.background_services_started_at = datetime.now(timezone.utc)


_STATUS_LABELS = {
    "ok": "forecast this period",
    "dry-run": "dry run",
    "disabled": "disabled",
    "no_incomplete_qh": "⚠ waiting for data",
    "stale_data": "⚠ stale data",
    "waiting_for_fresh_data": "⚠ waiting for data",
}


def _status_label(status: str) -> str:
    """Return the forecast-period label for a cycle status.

    Args:
        status: CycleStatus string from the last CycleResult.

    Returns:
        Human-readable label for the forecast__period span.
    """
    return _STATUS_LABELS.get(status, "forecast this period")


def _status_is_warn(status: str) -> bool:
    """Return whether a cycle status carries an abnormal label.

    Abnormal statuses (waiting for data, stale data) are marked by
    the "⚠ " prefix on their label; this keeps that marking the
    single source of truth instead of string-matching in templates.

    Args:
        status: CycleStatus string from the last CycleResult.

    Returns:
        True when the status's label is abnormal (warn-styled).
    """
    return _STATUS_LABELS.get(status, "").startswith("⚠")


def _fmt_wh(value: float | None) -> str:
    """Format a watt-hour value for display.

    ``"%+.0f" % -0.1367`` renders ``-0``, which reads as a real negative
    value. Values smaller than half a Wh are display noise, so they render
    as ``0``.

    Args:
        value: Watt-hours to format, or ``None``.

    Returns:
        A signed integer string, ``0`` for tiny magnitudes, or ``—`` when
        the value is unknown.
    """
    if value is None:
        return "—"
    if abs(value) < 0.5:
        return "0"
    return f"{value:+.0f}"


def create_app(
    config: Config | None = None,
    energy_cache: EnergyCache | None = None,
    broadcaster: SSEBroadcaster | None = None,
    load_manager_factory: Callable[[], Any] | None = None,
) -> Flask:
    """Create and configure the Flask application.

    Builds the app, registers routes, attaches the config singleton to
    ``app.config["SOLARA_CONFIG"]``, and wires the JSON provider, error
    handler, and Jinja filter. Does NOT start background threads — call
    :func:`start_background_services` explicitly (see wsgi.py and the
    ``__main__`` block).

    Args:
        config: Injected :class:`Config` instance; defaults to the module
            singleton ``_config`` when omitted.
        energy_cache: Injected :class:`EnergyCache`; defaults to the module
            singleton when omitted.
        broadcaster: Injected :class:`SSEBroadcaster`; defaults to the module
            singleton when omitted.
        load_manager_factory: Injected factory returning the load-manager
            instance; defaults to the module singleton lifecycle when omitted.

    Returns:
        A configured Flask application instance. Injected runtime state is
        bound per app via ``app.extensions["solara_state"]``, and every
        request handler reads it through ``_request_state()`` /
        ``_request_config()``.

    Note:
        The default call ``create_app()`` binds the module-level singletons
        (``_config`` and ``_state``), preserving the pre-DI behaviour. Pass
        *energy_cache*, *broadcaster*, or *load_manager_factory* to get a
        per-app state; injecting *config* alone keeps the shared runtime
        state but changes the config every view sees.

    """
    cfg = config if config is not None else _config
    state_injected = (
        energy_cache is not None
        or broadcaster is not None
        or load_manager_factory is not None
    )
    if state_injected:
        state = _AppState(
            energy_cache=(
                energy_cache if energy_cache is not None else _state.energy_cache
            ),
            sse_broadcaster=(
                broadcaster if broadcaster is not None else _state.sse_broadcaster
            ),
            load_manager=(
                load_manager_factory() if load_manager_factory is not None else None
            ),
        )
    else:
        state = _state
    application = Flask(__name__)
    application.logger.handlers.clear()
    application.logger.propagate = True
    application.config["SOLARA_CONFIG"] = cfg
    application.extensions["solara_state"] = state
    # Register Tesla OAuth routes.
    application.register_blueprint(bp)
    # OIDC signin routes, the read/write gate, and session cookie config.
    from oidc_auth import register_oidc

    register_oidc(application)
    # Behind an HTTPS reverse proxy, the proxy headers carry the scheme.
    hops = cfg.proxy_trusted_hops
    if hops > 0 and not cfg.oidc_issuer:
        raise RuntimeError(
            "PROXY_TRUSTED_HOPS must be 0 when OIDC_ISSUER is unset; "
            "trusting X-Forwarded-* would let a remote client spoof the "
            "loopback anonymous read exception"
        )
    if hops > 0:
        application.logger.warning(
            "PROXY_TRUSTED_HOPS=%d: trusting the last %d X-Forwarded-For/"
            "Proto/Host/Prefix hop(s); the reverse proxy must overwrite or "
            "append these headers",
            hops,
            hops,
        )
        from werkzeug.middleware.proxy_fix import ProxyFix

        application.wsgi_app = ProxyFix(  # type: ignore[assignment]
            application.wsgi_app,
            x_for=hops,
            x_proto=hops,
            x_host=hops,
            x_prefix=hops,
        )
    application.jinja_env.filters["astimezonestr"] = astimezone_filter
    application.jinja_env.filters["per_second_sparkline"] = per_second_sparkline
    application.jinja_env.globals["_status_label"] = _status_label
    application.jinja_env.globals["_status_is_warn"] = _status_is_warn
    application.jinja_env.globals["_fmt_wh"] = _fmt_wh
    application.json = CustomJSONProvider(application)
    application.register_error_handler(RetryableMetricsException, error_retryable)
    application.add_url_rule("/", "index", index)
    application.add_url_rule("/health", "health", health)
    application.add_url_rule("/api/v1/tou", "tou", tou)
    application.add_url_rule("/api/v1/load/status", "load_status", load_status)
    application.add_url_rule("/api/v1/metrics", "metrics_endpoint", metrics_endpoint)
    application.add_url_rule("/stream/status", "stream_status", stream_status)
    return application


app = create_app()


logger = app.logger


def _route_root_logging_through_gunicorn() -> None:
    """Route root logging through gunicorn's handlers when available.

    Under gunicorn, the ``gunicorn.error`` logger carries the server's
    configured handlers; reusing them keeps app logs interleaved with
    request logs in the same output stream.  When gunicorn's logger has
    no handlers (tests, scripts, any other embedding of this module),
    this is a no-op so pre-existing logging configuration is preserved
    instead of being silently wiped.
    """
    gunicorn_logger = logging.getLogger("gunicorn.error")
    if not gunicorn_logger.handlers:
        return
    root_logger = logging.getLogger()
    root_logger.handlers = gunicorn_logger.handlers
    root_logger.setLevel(logging.DEBUG if is_debug() else logging.INFO)


def _parse_provision_args(
    argv: list[str], cfg: Config | None = None
) -> FleetTelemetryProvisionConfig:
    """Parse arguments for ``--provision-fleet-telemetry``.

    Args:
        argv: Command-line arguments after the
            ``--provision-fleet-telemetry`` flag.
        cfg: Config accessor for telemetry intervals. Defaults to the
            module-level config.

    Returns:
        A populated provisioning config.

    Raises:
        SystemExit: On invalid arguments, a missing CA file, or a bad proxy
            URL. ``argparse`` exits with status 2.
    """
    resolved = cfg if cfg is not None else _config
    parser = argparse.ArgumentParser(
        prog="app.py --provision-fleet-telemetry",
        description="Provision the Tesla fleet-telemetry server.",
    )
    parser.add_argument(
        "server_hostname", help="Public telemetry server hostname."
    )
    parser.add_argument(
        "ca_file_path", type=Path, help="Telemetry CA certificate file."
    )
    parser.add_argument(
        "server_port",
        type=int,
        nargs="?",
        default=4443,
        help="Telemetry server port (default: 4443).",
    )
    parser.add_argument(
        "--tesla-vehicle-command-proxy",
        dest="vehicle_command_proxy_url",
        required=True,
        help="Vehicle-command proxy URL (required).",
    )
    parser.add_argument(
        "--tesla-vehicle-command-proxy-ca",
        dest="vehicle_command_proxy_ca_file",
        type=Path,
        default=None,
        help="CA certificate for a private-CA vehicle-command proxy.",
    )
    args = parser.parse_args(argv)

    if not args.ca_file_path.exists():
        parser.error(f"CA file not found: {args.ca_file_path}")
    proxy_ca = args.vehicle_command_proxy_ca_file
    if proxy_ca is not None and not proxy_ca.exists():
        parser.error(f"Proxy CA file not found: {proxy_ca}")

    proxy_parts = urlparse(args.vehicle_command_proxy_url)
    if proxy_parts.scheme not in {"http", "https"} or not proxy_parts.netloc:
        parser.error(
            "--tesla-vehicle-command-proxy must be an http:// or https:// URL"
        )

    return FleetTelemetryProvisionConfig(
        server_hostname=args.server_hostname,
        ca_file_path=args.ca_file_path,
        server_port=args.server_port,
        detailedchargestate_interval_sec=(
            resolved.tesla_telemetry_detailedchargestate_interval
        ),
        vehicle_command_proxy_url=args.vehicle_command_proxy_url,
        vehicle_command_proxy_ca_file=proxy_ca,
    )


def _print_tesla_auth_url(
    cfg: Config | None = None, token_path: Path | str | None = None
) -> None:
    """Generate and print a one-time Tesla OAuth initiate URL.

    Args:
        cfg: Optional Config instance. Falls back to the module singleton.
        token_path: Optional token file path override, mainly for tests.
    """
    from tesla_oauth import generate_tesla_auth_token

    resolved = cfg if cfg is not None else _config
    if token_path is None:
        token, expires = generate_tesla_auth_token()
    else:
        token, expires = generate_tesla_auth_token(path=Path(token_path))

    expires_at = datetime.fromtimestamp(expires, tz=timezone.utc).isoformat()
    url = (
        f"{resolved.public_url.rstrip('/')}"
        f"/api/v1/tesla/auth/initiate?token={token}"
    )
    print(f"One-time Tesla auth token (valid until {expires_at}):")
    print(token)
    print(f"Open this URL in your browser:\n{url}")
    if not resolved.tesla_owner_emails:
        print(
            "Warning: TESLA_OWNER_EMAILS is empty. Authentication will be "
            "rejected."
        )


if __name__ != "__main__":
    _route_root_logging_through_gunicorn()
    file_handler = _setup_file_logging(_config)
    if file_handler:
        logging.getLogger().addHandler(file_handler)
        logging.getLogger("gunicorn.error").addHandler(file_handler)
else:
    handler = logging.StreamHandler()
    json_mode = str(_config.get("LOG_FORMAT", "text")).lower() == "json"
    if json_mode:
        handler.setFormatter(logfmt.create_formatter(True))
    else:
        handler.setFormatter(logfmt.StructuredFormatter(
            "[%(asctime)s] [%(process)d] [%(levelname)s] %(name)s %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S %z",
        ))
    logging.basicConfig(handlers=[handler],
                        level=logging.DEBUG if is_debug() else logging.INFO)
    file_handler = _setup_file_logging(_config)
    if file_handler:
        logging.getLogger().addHandler(file_handler)


atexit.register(_shutdown_load_manager)


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--pair-plug":
        if len(sys.argv) < 5:
            print(
                "Usage: uv run python app.py --pair-plug <name> <address> <pin>"
            )
            sys.exit(1)

        from load_controllers import pair_homekit_accessory

        plug_name = sys.argv[2]
        address = sys.argv[3]
        pin = sys.argv[4]

        print(f"Pairing HomeKit accessory '{plug_name}' at {address}...")
        success = pair_homekit_accessory(address, pin)
        if success:
            print("Pairing successful.")
            sys.exit(0)
        else:
            print("Pairing failed. Check logs for detail.")
            sys.exit(1)

    elif len(sys.argv) > 1 and sys.argv[1] == "--tesla-auth-cli":
        from load_controllers import tesla_auth_cli

        success = asyncio.run(tesla_auth_cli())
        if success:
            print("Tesla authentication successful.")
            sys.exit(0)
        else:
            print("Tesla authentication failed. Check logs for detail.")
            sys.exit(1)

    elif len(sys.argv) > 1 and sys.argv[1] == "--tesla-auth-url":
        _print_tesla_auth_url()
        sys.exit(0)

    elif len(sys.argv) > 1 and sys.argv[1] == "--provision-fleet-telemetry":
        from load_manager import provision_fleet_telemetry

        cfg = _parse_provision_args(sys.argv[2:], _config)
        print(
            f"Provisioning fleet-telemetry for hostname={cfg.server_hostname} …"
        )
        success = provision_fleet_telemetry(cfg)
        if success:
            print("Fleet telemetry provisioning succeeded.")
            sys.exit(0)
        else:
            print("Fleet telemetry provisioning failed. Check logs for detail.")
            sys.exit(1)

    start_background_services()
    install_shutdown_signal_hooks()
    app.run(host="0.0.0.0", port=8000)
