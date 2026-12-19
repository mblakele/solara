"""
Utility functions and custom JSON provider for the application.
"""

from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime, time as TimeType, timedelta
from enum import Enum
import json
import math
import os
import tempfile
from pathlib import Path
from typing import Any

import isodate
from flask.json.provider import DefaultJSONProvider

from config import Config, _config

from constants import DEFAULT_PREDICTION_WINDOW_SECS, FINALIZE_MAX_SHORTFALL_SECS


class RetryableError(Exception):
    """Base class for transient, retryable API errors.

    Subclasses signal a known, temporary upstream condition (e.g. the
    Emporia VUE API returned no data for the hour).  Callers handle
    these by serving stale data and retrying on the next cycle, so they
    are logged as warnings rather than errors.
    """


def get_timezone(config: Config | None = None) -> str:
    """Return the configured timezone, evaluated lazily for testability.

    Args:
        config: Optional Config instance. Falls back to module-level
            singleton when None.
    """
    resolved = config if config is not None else _config
    return resolved.timezone


def is_debug(config: Config | None = None) -> bool:
    """Return whether debug mode is enabled, evaluated lazily for testability.

    Args:
        config: Optional Config instance. Falls back to module-level
            singleton when None.
    """
    resolved = config if config is not None else _config
    return resolved.debug


def is_debug_ui(config: Config | None = None) -> bool:
    """Return whether the dashboard debug sections render.

    Reads ``DEBUG_UI``, which falls back to ``DEBUG`` when unset.

    Args:
        config: Optional Config instance. Falls back to module-level
            singleton when None.
    """
    resolved = config if config is not None else _config
    return resolved.debug_ui


def custom_json_default(o: object) -> object:
    """Convert datetime, time and timedelta objects to ISO format strings."""
    if isinstance(o, datetime):
        return o.isoformat()
    if isinstance(o, TimeType):
        return o.isoformat()
    if isinstance(o, timedelta):
        return isodate.duration_isoformat(o)
    if hasattr(o, "__iter__"):
        try:
            return list(iter(o))  # type: ignore[arg-type]
        except TypeError:
            pass
    return o


class CustomJSONProvider(DefaultJSONProvider):
    """Custom JSON provider handling datetime and timedelta serialization."""

    def default(self, o: object) -> object:
        """Serialize datetime and timedelta objects to ISO format strings."""
        return custom_json_default(o)


QH_PERIOD_SECONDS = 900

QH_NAMES: list[str] = ["QH1", "QH2", "QH3", "QH4"]


def ceil_to_qh(dt: datetime) -> datetime:
    """Return dt advanced to the next quarter-hour boundary, or unchanged if already on one."""
    truncated = dt.replace(second=0, microsecond=0)
    remainder = truncated.minute % 15
    if remainder == 0 and dt == truncated:
        return truncated
    minutes_to_next = (15 - remainder) % 15 or 15
    return truncated + timedelta(minutes=minutes_to_next)

def floor_to_qh(dt: datetime) -> datetime:
    """Return dt truncated to the most recent quarter-hour boundary.

    Args:
        dt: datetime to truncate.

    Returns:
        A datetime on a quarter-hour boundary no later than ``dt``.
    """
    truncated = dt.replace(second=0, microsecond=0)
    return truncated - timedelta(minutes=truncated.minute % 15)

def qh_seconds_remaining(dt: datetime) -> int:
    """Calculate seconds remaining in the QH period,
    using input datetime.

    Args:
        dt: datetime representing current wall-clock time.

    Returns:
        Remaining seconds in QH period.
    """
    return QH_PERIOD_SECONDS - (dt.second + (dt.minute % 15) * 60)


def trailing_chunk_start(data_start: datetime, sample_count: int) -> datetime:
    """Return the wall-clock start of the trailing quarter-hour chunk.

    The trailing chunk is the last partial quarter when *sample_count* is not
    a multiple of ``QH_PERIOD_SECONDS``. When it is a multiple, the returned
    time is the start of the next, not-yet-fetched chunk.

    Args:
        data_start: Wall-clock start of the first sample.
        sample_count: Number of contiguous one-second samples.

    Returns:
        Wall-clock start of the trailing chunk.
    """
    return data_start + timedelta(
        seconds=(sample_count // QH_PERIOD_SECONDS) * QH_PERIOD_SECONDS
    )


class TrailingChunkKind(Enum):
    """Whether the trailing quarter-hour chunk is live or already finished.

    Attributes:
        CURRENT: The trailing chunk's wall window has not ended.
        FINISHED_NEAR_FULL: The window ended with at most
            ``FINALIZE_MAX_SHORTFALL_SECS`` missing samples, so its measured
            sum can stand as the quarter's final total.
        FINISHED_SHORT: The window ended with too many missing samples (or
            none at all), so the quarter's total is unknown.
    """

    CURRENT = "current"
    FINISHED_NEAR_FULL = "finished_near_full"
    FINISHED_SHORT = "finished_short"


@dataclass(frozen=True)
class TrailingChunkInfo:
    """Classification of the trailing quarter-hour chunk.

    Attributes:
        start: Wall-clock start of the trailing chunk.
        sample_count: Number of samples in the trailing chunk (0 when the
            whole trailing window is missing).
        shortfall_secs: Missing seconds in the trailing chunk (0 for a
            current window).
        kind: The classification.
    """

    start: datetime
    sample_count: int
    shortfall_secs: int
    kind: TrailingChunkKind


def classify_trailing_chunk(
    data_start: datetime,
    sample_count: int,
    now: datetime,
    max_shortfall_secs: int = FINALIZE_MAX_SHORTFALL_SECS,
) -> TrailingChunkInfo:
    """Classify the trailing quarter-hour chunk of a fetched window.

    The trailing chunk is the last partial quarter when *sample_count* is
    not a multiple of ``QH_PERIOD_SECONDS``. When it is a multiple, the
    trailing chunk is the next, not-yet-fetched window and therefore counts
    as entirely missing.

    A chunk whose wall window has not ended is ``CURRENT``. Once the window
    has ended, a shortfall within *max_shortfall_secs* is
    ``FINISHED_NEAR_FULL`` (the measured sum can be finalized); anything
    larger, including a whole missing window, is ``FINISHED_SHORT``.

    Args:
        data_start: Wall-clock start of the first sample.
        sample_count: Number of contiguous one-second samples.
        now: Wall-clock time to compare against.
        max_shortfall_secs: Largest missing-seconds count still accepted as
            near full.

    Returns:
        A ``TrailingChunkInfo`` describing the trailing chunk.
    """
    chunk_start = trailing_chunk_start(data_start, sample_count)
    window_ended = floor_to_qh(now) >= chunk_start + timedelta(
        seconds=QH_PERIOD_SECONDS
    )
    trailing_count = sample_count % QH_PERIOD_SECONDS

    if not window_ended:
        return TrailingChunkInfo(
            start=chunk_start,
            sample_count=trailing_count,
            shortfall_secs=0,
            kind=TrailingChunkKind.CURRENT,
        )

    if trailing_count == 0:
        return TrailingChunkInfo(
            start=chunk_start,
            sample_count=0,
            shortfall_secs=QH_PERIOD_SECONDS,
            kind=TrailingChunkKind.FINISHED_SHORT,
        )

    shortfall = QH_PERIOD_SECONDS - trailing_count
    kind = (
        TrailingChunkKind.FINISHED_NEAR_FULL
        if shortfall <= max_shortfall_secs
        else TrailingChunkKind.FINISHED_SHORT
    )
    return TrailingChunkInfo(
        start=chunk_start,
        sample_count=trailing_count,
        shortfall_secs=shortfall,
        kind=kind,
    )


def is_stale_trailing_qh(
    data_start: datetime, sample_count: int, now: datetime
) -> bool:
    """Return whether the trailing QH chunk's wall window has already ended.

    This is the one stale-slice predicate shared by the display path
    (``PredictionMixin._compute_nbc``) and the cache path
    (``EnergyCache.get_current_qh``). A trailing partial slice whose window
    ended before *now* belongs to a finished quarter, so applying the current
    wall-clock remainder to it would credit future energy to a window that is
    already over.

    A count that is a multiple of ``QH_PERIOD_SECONDS`` makes the trailing
    chunk the next, unfetched window. A complete-but-old data set then also
    reports stale, which is what the cache path needs before it can serve a
    fallback quarter.

    Args:
        data_start: Wall-clock start of the first sample.
        sample_count: Number of contiguous one-second samples.
        now: Wall-clock time to compare against.

    Returns:
        ``True`` when the trailing chunk has ended at or before *now*.
    """
    return (
        classify_trailing_chunk(data_start, sample_count, now).kind
        is not TrailingChunkKind.CURRENT
    )


def qh_starts_for_window(
    data_start: datetime,
    sample_count: int,
    now: datetime,
    max_shortfall_secs: int = FINALIZE_MAX_SHORTFALL_SECS,
) -> dict[str, datetime]:
    """Return the wall-clock start of each QH slot for a fetch window.

    The slot set and the starts follow ``compute_nbc_quarters`` and
    ``PredictionMixin._compute_nbc``. While the trailing chunk is current the
    most recent slot is QH1. A near-full finished chunk becomes QH2. A short
    finished chunk leaves QH2 empty and starts the fallback at QH3.

    Slots older than the most recent one step back in ``QH_PERIOD_SECONDS``
    increments. The map therefore also names slots that
    ``inject_completed_qh`` fills from ``CompletedNBCPeriod`` records, which
    carry no per-second data of their own. Callers intersect the map with the
    quarters that are actually present.

    Args:
        data_start: Wall-clock start of the first sample in the window.
        sample_count: Number of contiguous one-second samples in the window.
        now: Wall-clock time the window was classified with. Use the fetch
            instant, not the render time.
        max_shortfall_secs: Largest missing-seconds count still accepted as
            near full. Passed through to ``classify_trailing_chunk``.

    Returns:
        Dict of QH name to the wall-clock start of that quarter, from the
        most recent slot back to QH4. Empty when the window holds no quarter.
    """
    if sample_count <= 0:
        return {}
    chunk_start = trailing_chunk_start(data_start, sample_count)
    info = classify_trailing_chunk(
        data_start, sample_count, now, max_shortfall_secs=max_shortfall_secs
    )
    if info.kind is TrailingChunkKind.CURRENT:
        latest_index = 0
        latest_start = chunk_start
        if sample_count % QH_PERIOD_SECONDS == 0:
            # The window ends on a boundary, so the last complete quarter is
            # the most recent slot.
            latest_start -= timedelta(seconds=QH_PERIOD_SECONDS)
    elif info.kind is TrailingChunkKind.FINISHED_NEAR_FULL:
        latest_index = 1
        latest_start = chunk_start
    else:
        if sample_count - info.sample_count <= 0:
            # The dropped chunk is the whole window: no complete quarter
            # precedes it, so the nbc set is empty.
            return {}
        latest_index = 2
        latest_start = chunk_start - timedelta(seconds=QH_PERIOD_SECONDS)
    return {
        name: latest_start
        - timedelta(seconds=QH_PERIOD_SECONDS * (index - latest_index))
        for index, name in enumerate(QH_NAMES)
        if index >= latest_index
    }


@dataclass(frozen=True)
class NBCQuarter:
    """NBC (Non-Bypassable Charge) metrics for a single 15-minute quarter-hour.

    For complete quarters, ``prediction_w``, ``predicted_wh``,
    ``remaining_seconds``, and ``samples_used`` are all ``None``.

    Attributes:
        complete: Whether all 900 per-second samples are present.
        raw_wh: Sum of per-second kWh values converted to watt-hours.
        wh: ``raw_wh`` clamped to zero (negative values become 0).
        prediction_w: Estimated accumulation rate in watt-hours per SECOND
            (Wh/s) for incomplete quarters — ``1000 * kWh_window / window_secs``.
            Multiply by seconds to get Wh (e.g. ``predicted_wh`` does exactly
            that); it is NOT watts despite the historical ``_w`` suffix.
        predicted_wh: Extrapolated watt-hours for incomplete quarters.
        remaining_seconds: Seconds from the sample tail to the end of the
            quarter for incomplete quarters. For a finished-but-short window
            this is the number of missing seconds, which bounds its forecast.
        samples_used: Number of per-second samples used for incomplete quarters.
    """

    complete: bool
    raw_wh: float
    wh: float
    prediction_values: int | None = None
    prediction_w: float | None = None
    predicted_wh: float | None = None
    remaining_seconds: int | None = None
    samples_used: int | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize to JSON-compatible dict with the same shape as the original."""
        return {
            "complete": self.complete,
            "raw_wh": self.raw_wh,
            "wh": self.wh,
            "prediction_values": self.prediction_values,
            "prediction_w": self.prediction_w,
            "predicted_wh": self.predicted_wh,
            "remaining_seconds": self.remaining_seconds,
            "samples_used": self.samples_used,
        }


@dataclass(frozen=True)
class NBCQuarterSet:
    """All four quarter-hour NBC results for the current hour.

    Attributes:
        qh1: Most recent quarter-hour (incomplete if data is still arriving).
        qh2: Second most recent quarter-hour. Complete when 900 samples
            arrived; when a finished trailing window is short, it carries the
            partial forecast for that quarter (display-only).
        qh3: Third most recent quarter-hour (always complete).
        qh4: Fourth most recent quarter-hour (always complete).
        inject_before: When set, ``inject_completed_qh`` ignores completed
            periods that start at or after this time. The fetched window
            already represents every quarter from its first sample, so a
            finalized trailing quarter must not be injected again from the
            cache after compaction.
        backfill_from: First QH slot that ``inject_completed_qh`` may fill.
            ``"QH2"`` is the historical default. ``"QH3"`` leaves a short,
            unknown QH2 empty.
    """

    qh1: NBCQuarter | None
    qh2: NBCQuarter | None
    qh3: NBCQuarter | None
    qh4: NBCQuarter | None
    inject_before: datetime | None = None
    backfill_from: str = "QH2"

    def to_dict(self) -> dict[str, Any]:
        """Serialize to ``{"QH1": ..., "QH2": ..., "QH3": ..., "QH4": ...}``.

        Returns:
            Dict with quarter names as keys and ``None`` for absent quarters.
        """
        return {
            "QH1": self.qh1.to_dict() if self.qh1 else None,
            "QH2": self.qh2.to_dict() if self.qh2 else None,
            "QH3": self.qh3.to_dict() if self.qh3 else None,
            "QH4": self.qh4.to_dict() if self.qh4 else None,
        }


@dataclass(frozen=True)
class CompletedNBCPeriod:
    """Immutable record of a completed 15-minute QH period.

    Stores the start timestamp and raw Wh sum.  Used by EnergyCache
    compaction to preserve completed QH data after per-second samples
    are purged.

    Attributes:
        start: QH boundary (start of the 15-min window).
        raw_wh: Sum of per-second kWh * 1000.
    """

    start: datetime
    raw_wh: float


def compute_nbc_quarter(
    values: list[float],
    prediction_window_seconds: int | None = None,
    seconds_remaining_override: int | None = None,
) -> NBCQuarter | None:
    """Compute NBC metrics for a single quarter-hour period from per-second kWh data.

    Only QH1 can ever be incomplete (0–899 samples). QH2, QH3, QH4 always
    receive exactly 900 samples and are always complete.

    Args:
        values: Up to 900 per-second kWh values for a single QH period.
        prediction_window_seconds: Number of trailing seconds to use for
            rate extrapolation when the quarter is incomplete. Defaults to
            ``DEFAULT_PREDICTION_WINDOW_SECS`` when ``None``. Caps at
            ``len(values)``. A value of 0 also falls back to the default.
        seconds_remaining_override: Seconds from the sample tail to the end
            of the quarter, when known. When provided (and the quarter is
            incomplete), it replaces the sample-count-derived remainder so
            prediction and decision math share one time base (plan 3.3).
            For a finished-but-short window this is the missing seconds.
            Clamped to >= 0; ignored for complete quarters.
    """
    if values is None:
        return None

    values_len = len(values)
    if values_len < 1:
        return None

    assert values_len <= QH_PERIOD_SECONDS, (
        f"QH slice has {values_len} values, expected <= {QH_PERIOD_SECONDS}"
    )

    is_complete = values_len == QH_PERIOD_SECONDS
    raw_wh = 1000 * sum(values)
    wh = max(0, raw_wh)

    if not is_complete:
        window = min(prediction_window_seconds or DEFAULT_PREDICTION_WINDOW_SECS, values_len)
        prediction_values = values[-window:]
        prediction_values_len = len(prediction_values)
        prediction_w = 1000 * sum(prediction_values) / prediction_values_len
        if seconds_remaining_override is not None:
            remaining_seconds = max(0, int(seconds_remaining_override))
        else:
            remaining_seconds = QH_PERIOD_SECONDS - values_len
        return NBCQuarter(
            complete=False,
            raw_wh=raw_wh,
            wh=wh,
            prediction_values=prediction_values_len,
            prediction_w=prediction_w,
            predicted_wh=raw_wh + remaining_seconds * prediction_w,
            remaining_seconds=remaining_seconds,
            samples_used=values_len,
        )

    return NBCQuarter(complete=True, raw_wh=raw_wh, wh=wh)


def compute_nbc_quarters(
    values: list[float],
    prediction_window_seconds: int | None = None,
    seconds_remaining_override: int | None = None,
) -> NBCQuarterSet:
    """Compute NBC metrics for each quarter-hour from per-second kWh data.

    PG&E bills Non-Bypassable Charges based on net consumption over each
    15-minute interval. For complete quarters, sums all per-second kWh values
    and converts to Wh (clamped at zero). For incomplete quarters, computes a
    rate from the trailing samples within the current quarter (never crossing
    the quarter boundary) and extrapolates.

    Only QH1 can be incomplete — QH2, QH3, QH4 always receive exactly 900
    samples and are always complete.

    Args:
        values: Per-second kWh values for up to 3600 seconds, aligned to QH boundary.
        prediction_window_seconds: Number of trailing seconds to use for
            rate extrapolation of the incomplete quarter. Passed through to
            ``compute_nbc_quarter``. Defaults to 60 when ``None``.
        seconds_remaining_override: Wall-clock remainder applied to QH1 only
            (see ``compute_nbc_quarter``).

    Returns:
        An ``NBCQuarterSet`` with keys QH1-QH4, each containing NBC metrics or
        ``None`` if the quarter has not yet started.
    """
    values_len = len(values)
    assert values_len <= 3600, (
        f"total values {values_len} exceeds 3600 (one hour of per-second data)"
    )

    incomplete_len = values_len % QH_PERIOD_SECONDS

    # By definition, incomplete data is always in the most recent QH period.
    if incomplete_len > 0:
        qh1 = compute_nbc_quarter(
            values[-incomplete_len:],
            prediction_window_seconds=prediction_window_seconds,
            seconds_remaining_override=seconds_remaining_override,
        )
        names_remaining = QH_NAMES[1:]
    else:
        qh1 = None
        names_remaining = QH_NAMES

    remaining_len = values_len - incomplete_len
    values_remaining = values[:remaining_len]
    quarters: list[NBCQuarter | None] = []
    if incomplete_len > 0:
        quarters.append(qh1)
    for _qh_name in names_remaining:
        values_qh = values_remaining[-QH_PERIOD_SECONDS:]
        values_remaining = values_remaining[:-QH_PERIOD_SECONDS]
        quarters.append(compute_nbc_quarter(values_qh))

    # Pad with None if fewer than 4 quarters processed.
    while len(quarters) < 4:
        quarters.append(None)

    return NBCQuarterSet(qh1=quarters[0], qh2=quarters[1], qh3=quarters[2], qh4=quarters[3])


def _completed_quarter(period: CompletedNBCPeriod) -> NBCQuarter:
    """Build a complete NBCQuarter from a completed period.

    Args:
        period: The completed period to convert.

    Returns:
        A complete NBCQuarter carrying the period's raw Wh.

    Note:
        ``raw_wh`` is the value reported to the UI and /api/v1/tou; it is
        preserved unmodified (it may be negative, e.g. net export).  ``wh``
        is clamped at zero purely as a display fallback for templates that
        render a non-negative bar.
    """
    return NBCQuarter(
        complete=True,
        raw_wh=period.raw_wh,
        wh=max(0.0, period.raw_wh),
    )


def complete_quarter(values: list[float]) -> NBCQuarter:
    """Build a complete, measured quarter from whatever samples arrived.

    This is the finalize primitive for a finished quarter that is at most
    ``FINALIZE_MAX_SHORTFALL_SECS`` short. "Complete" here means "measured
    total, do not extrapolate", not "exactly 900 samples": the API tail can
    be a few seconds short at the boundary and the measured sum is still the
    quarter's best known total.

    Args:
        values: Per-second kWh values that arrived for the quarter.

    Returns:
        An ``NBCQuarter`` with the measured raw Wh and a zero-clamped
        display value.
    """
    raw_wh = 1000 * sum(values)
    return NBCQuarter(complete=True, raw_wh=raw_wh, wh=max(0.0, raw_wh))


def inject_completed_qh(
    nbc: NBCQuarterSet,
    completed_periods: list[CompletedNBCPeriod],
) -> NBCQuarterSet:
    """Fill QH2-QH4 from completed periods into NBCQuarterSet.

    QH1 is preserved as-is (computed from per-second data).
    QH2-QH4 are reconstructed from CompletedNBCPeriod raw_wh values.

    Slots are filled most-recent-first **without a contiguity check**: if a
    QH is genuinely missing (e.g. a fetch outage), the periods shift up a
    slot and an older period's Wh is displayed under a newer window's
    label.  This is display-only and transient (the template labels rows by
    slot name QH1-QH4), so it self-corrects once fresh data arrives.

    Two assembly hints narrow that behaviour. ``nbc.inject_before`` filters
    out periods the fetched window already represents (a finalized trailing
    quarter must not appear twice after compaction). ``nbc.backfill_from``
    selects the first slot injection may fill, so a short finished quarter
    can leave QH2 empty and start the fallback at QH3.

    Args:
        nbc: The NBC quarter set (QH1 may be present, QH2-QH4 may be None).
        completed_periods: Completed QH periods sorted by start time.

    Returns:
        New NBCQuarterSet with QH2-QH4 filled from completed periods and the
        assembly hints copied through.
    """
    # Stack of completed periods with the most recent on top; each vacant
    # QH slot pops the next most recent period.
    stack = sorted(
        (
            period
            for period in completed_periods
            if nbc.inject_before is None or period.start < nbc.inject_before
        ),
        key=lambda period: period.start,
    )

    slots: dict[str, NBCQuarter | None] = {
        "QH1": nbc.qh1,
        "QH2": nbc.qh2,
        "QH3": nbc.qh3,
        "QH4": nbc.qh4,
    }

    start_index = (
        QH_NAMES.index(nbc.backfill_from)
        if nbc.backfill_from in QH_NAMES
        else 1
    )
    # QH1 is never reconstructed from completed periods.
    for qh_name in QH_NAMES[max(1, start_index):]:
        if slots[qh_name] is None and stack:
            slots[qh_name] = _completed_quarter(stack.pop())

    return NBCQuarterSet(
        qh1=slots["QH1"],
        qh2=slots["QH2"],
        qh3=slots["QH3"],
        qh4=slots["QH4"],
        inject_before=nbc.inject_before,
        backfill_from=nbc.backfill_from,
    )


def _clock_boundary_windows(now: datetime) -> list[tuple[datetime, datetime]]:
    """Return the 4 most recent 15-minute windows ending at or before ``now``.

    For example, if now is 2026-01-01 12:20:34, returns::

        [(12:15, 12:30), (12:00, 12:15), (11:45, 12:00), (11:30, 11:45)]

    Each window is a ``(start, end)`` tuple where start is inclusive and
    end is exclusive.

    Args:
        now: Current datetime (any timezone).

    Returns:
        List of 4 ``(start, end)`` tuples, most recent first.
    """
    windows: list[tuple[datetime, datetime]] = []
    # Find the start of the current 15-minute window.
    current_window_start = now.replace(
        minute=(now.minute // 15) * 15, second=0, microsecond=0
    )
    for i in range(4):
        window_start = current_window_start - timedelta(minutes=15 * i)
        window_end = window_start + timedelta(minutes=15)
        windows.append((window_start, window_end))

    return windows


def _haversine_distance(
    lat1: float, lon1: float, lat2: float, lon2: float
) -> float:
    """Calculate the great-circle distance between two GPS points.

    Args:
        lat1: Latitude of point 1 in degrees.
        lon1: Longitude of point 1 in degrees.
        lat2: Latitude of point 2 in degrees.
        lon2: Longitude of point 2 in degrees.

    Returns:
        Distance in meters.
    """
    earth_radius_m = 6_371_000  # Earth radius in meters
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    delta_phi = math.radians(lat2 - lat1)
    delta_lambda = math.radians(lon2 - lon1)

    a = (
        math.sin(delta_phi / 2) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(delta_lambda / 2) ** 2
    )
    c = 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))
    return earth_radius_m * c


def _fsync_directory(dir_path: Path) -> None:
    """Flush *dir_path*'s directory entry to stable storage.

    Required after ``os.replace`` for true durability: until the parent
    directory is fsynced, a crash or power loss can lose the rename itself,
    reverting the file to its previous contents even though the new data
    reached the disk.

    Args:
        dir_path: Directory whose entry should be flushed.
    """
    # O_DIRECTORY (absent on some platforms) fails fast if the path is not
    # a directory; O_RDONLY is the only access mode valid for directories.
    dir_fd = os.open(dir_path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def _atomic_write(dest: Path, write_body) -> None:
    """Write via temp-file + fsync + os.replace so readers never see partials.

    A crash mid-write leaves the previous destination file intact; the
    temp file is removed on any failure. mkstemp creates the temp file
    with owner-only permissions (0600), which is preserved through
    os.replace — appropriate for credential files. The parent directory
    is fsynced after the replace so the rename itself survives a crash
    (see :func:`_fsync_directory`).
    """
    fd, tmp_name = tempfile.mkstemp(
        dir=str(dest.parent), prefix=dest.name + ".", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            write_body(fh)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, str(dest))
        _fsync_directory(dest.parent)
    except BaseException:
        with suppress(OSError):
            os.unlink(tmp_name)
        raise


def atomic_write_text(path: Path | str, text: str) -> None:
    """Atomically replace *path* with *text*.

    Args:
        path: Destination file path.
        text: Full contents to write.
    """
    _atomic_write(Path(path), lambda fh: fh.write(text))


def atomic_write_json(path: Path | str, data: Any) -> None:
    """Atomically replace *path* with the JSON serialization of *data*.

    Used for credential/pairing files (.tesla-tokens.json,
    .homekit-pairings.json): concurrent writers converge to one valid
    file and a crash mid-write never corrupts existing secrets.

    Args:
        path: Destination file path.
        data: JSON-serializable payload.
    """
    _atomic_write(Path(path), lambda fh: json.dump(data, fh))
