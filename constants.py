"""Named constants for shared magic numbers throughout the codebase.

Centralizing raw literals here makes them discoverable, self-documenting,
and easier to change without hunting through every file.
"""

from __future__ import annotations

# ── NBC / Data freshness ─────────────────────────────────────────────

FINALIZE_MAX_SHORTFALL_SECS: int = 5
"""Maximum missing seconds that still lets a finished trailing quarter be
finalized as a measured total instead of being rejected as unknown.

The API tail is usually a few seconds short at the first fetch after a
quarter-hour boundary. A one-second shortfall was observed in the
2026-11-05 incident (899 samples of the 16:15 quarter); 61 s was observed
after a longer lag. At 5 s the tolerance accepts the near-full case and
rejects the genuinely short one. At 7 kW, 5 s is about 10 Wh against a
2625 Wh quarter."""

STALE_DATA_THRESHOLD_SECS: int = 80
"""Maximum age (in seconds) of a per-second data point before we consider
the NBC prediction stale and skip the load management cycle. Note: the
dashboard freshness strip uses its own mode-aware thresholds
(FRESHNESS_RELOAD/LIVE_*); this constant gates load-management actions."""

FRESHNESS_RELOAD_WARN_SECS: int = 300
"""Dashboard freshness strip, refresh-driven pages (load management
disabled): data at or past this age (5 min) is shown as ``aging`` (amber).
Without load management the Emporia data typically arrives 120-180 s late
and the page reloads on its own cadence, so normal operation stays green
through ~5 min (worst-case age right before a reload)."""

FRESHNESS_RELOAD_STALE_SECS: int = 420
"""Dashboard freshness strip, refresh-driven pages (load management
disabled): data at or past this age (7 min) is shown as ``stale`` (red)."""

FRESHNESS_LIVE_WARN_SECS: int = 180
"""Dashboard freshness strip, SSE-driven pages (load management enabled):
data at or past this age (3 min) is shown as ``aging`` (amber). The ~30 s
load-management cycle keeps lag around 45-120 s, so 3 min of no update
means several cycles were missed."""

FRESHNESS_LIVE_STALE_SECS: int = 300
"""Dashboard freshness strip, SSE-driven pages (load management enabled):
data at or past this age (5 min) is shown as ``stale`` (red) — updates
have clearly stopped."""

METRICS_UPDATE_FALLBACK_SECS: int = 120
"""Expected seconds until the next dashboard update when nothing else
defines a cadence: no load management (no cycle-driven fetch) and no
detected quantization window. Mirrors the 2-minute fallback reload timer
in ``static/app.js``."""

NOTIFICATION_PREDICTION_TTL_SECS: int = 300
"""Maximum age (seconds) of a cached prediction used in out-of-cycle alerts.

The background plug poller has no fresh prediction of its own, so it reuses
the latest adjusted prediction from a completed cycle. That value is valid
only while it is recent and inside the current quarter-hour; otherwise the
alert falls back to the target instead of repeating an old headline."""

DATA_STALE_ALERT_THRESHOLD_SECS: int = 300
"""Wall-clock age (seconds) of the most recent meter sample before the load
manager queues a meter-staleness Telegram alert. Covers the boot-empty case
too (age measured from manager start when no sample has ever been seen).
Throttled to one alert per QH (see ``LoadManager._check_stale_data_alert``).
Meter feed only — pipeline health has its own constant below."""

PIPELINE_STALL_ALERT_THRESHOLD_SECS: int = 300
"""Wall-clock age (seconds) of the most recent usable prediction before the
load manager queues a pipeline-stall Telegram alert. A usable prediction is
one the NBC fetch produced with at least ``MIN_SAMPLES_FOR_PREDICTION``
samples; it need not have reached a decision. Throttled to one alert per QH
(see ``LoadManager._check_pipeline_stall_alert``)."""

PRUNE_WINDOW_SECS: int = 3600
"""Samples older than this many seconds are pruned from EnergyCache."""

DEFAULT_CACHE_TTL_SECS: int = 30
"""One TTL for every EnergyCache reader (architecture-v2 C.2).

The app cache, ``NBCReader``'s default cache, and ``EnergyCache`` itself all
use this value, so a cache entry is never fresh to one consumer and stale to
another. A caller may still pass an explicit TTL for tests."""

# ── Load management defaults ─────────────────────────────────────────

DEFAULT_TARGET_WH: int = -50
"""Default target Wh per quarter-hour when no value is configured."""

HYSTERESIS_PROPORTION: float = 1.0 / 3.0
"""Hysteresis Wh is abs(target_wh) * this proportion."""

DEFAULT_HYSTERESIS_WH: int = 20
"""Fallback hysteresis (Wh) when GapMinder gets no explicit value.

Residential scale: blocks sub-20 Wh noise without swallowing the
hundred-Wh gap errors real plug/Tesla decisions work with. Production
still passes int(abs(target_wh) / 3) explicitly; this only covers
direct GapMinder() construction (mostly tests)."""

MIN_SECONDS_TO_ACT: int = 21
"""Minimum seconds remaining in a quarter-hour before the GapMinder will
allow turn-on or Tesla amp changes.  Prevents actions too close to the
QH boundary where the device would run into the next quarter-hour."""

# ── Sleep / cycle timing ─────────────────────────────────────────────

SLEEP_PROPORTION: float = 0.0833
"""Proportion of config interval used for adaptive sleep
(time_to_close / seconds_remaining)."""

DEFAULT_SLEEP_HINT_SECS: float = 5.0
"""Default sleep hint returned for early-exit statuses
(e.g., stale_data, no_incomplete_qh)."""

MIN_SLEEP_SECS: float = 5.0
"""Minimum sleep duration used by EnergyCache.sleep_interval_adjust."""

# ── Quantization ────────────────────────────────────────────────────

QUANTIZATION_CONFIDENCE_THRESHOLD: float = 0.55
"""Minimum window-purity confidence to accept a detected quantization
period for prediction-window selection and sleep alignment."""

DEFAULT_PREDICTION_WINDOW_SECS: int = 30
"""Fallback prediction window in seconds when no quantization data is
available (previously hardcoded as 60)."""

MIN_QUANTIZATION_WINDOW_SECS: int = 15
"""Minimum detected quantization period (seconds) accepted for the
prediction/settle window mapping.

Shorter detections are almost always artifacts — e.g. the flat-data
case where ``detect_quantization`` reports N=2 with confidence 1.0 for
an all-identical array — so they fall back to
``DEFAULT_PREDICTION_WINDOW_SECS`` instead of collapsing the settle
window to a nonsense value.
"""

SETTLE_WINDOW_DEADBAND_SECS: int = 5
"""Minimal |candidate - committed| difference (seconds) for a candidate
settle window to be considered a real change.

Detector jitter typically reports the true period ±1 s (e.g. 29/30/31
around 30 s); values inside this dead-band are treated as noise and
never seed a change candidate.  Used by
``StateTracker.apply_prediction_window``."""

MIN_SAMPLES_FOR_PREDICTION: int = 5
"""Minimum per-second samples in the current QH required to produce a
reliable NBC prediction.  Below this threshold the pipeline returns
``no_incomplete_qh`` with a short sleep hint instead of acting on a
wildly extrapolated single-sample prediction."""

# ── Gap trend (ramp-aware Tesla stop) ────────────────────────────────

GAP_TREND_WINDOW: int = 3
"""Number of recent (data_point_at, gap) samples retained for slope
estimation.  Three samples yield two consecutive slopes, the minimum
needed to confirm a sustained ramp before acting on it."""

GAP_TREND_EWMA_ALPHA: float = 0.3
"""Weight of the most recent slope in the exponentially weighted moving
average over the window.  Dampens single-cycle spikes while tracking
sustained ramps such as sunset."""

GAP_TREND_MIN_SLOPES: int = 2
"""Slopes required before a gap trend is trusted. A single slope (two
samples) is never enough — clouds and meter jitter flip the sign within
one cycle. Zero slopes are neutral and neither confirm nor break."""

GAP_TREND_MAX_SPAN_SECS: int = 120
"""Largest ``data_point_at`` delta the gap tracker will slope across.

Real production deltas are 30-60 s, because half the cycles exit early on
``waiting_for_fresh_data``. A longer delta means the feed stalled, and a
slope drawn across it would mix regimes (a long stall, or a window spanning
a quarter-hour boundary) rather than measure a ramp, so the tracker clears
history instead of trusting it. Not tied to ``TeslaDecider.MAX_DEFER_SECS``
(one whole window since 2026-10-20): a useful slope is bounded by the feed's
own cadence, not by the stop decision's horizon."""

DEFER_LOOKAHEAD_QUANTA_DEFAULT: int = 1
"""Observation windows the Tesla stop's safe defer deadline must clear.

Shipped 2026-10-19. A defer is only real if the next observation can still
arrive before the deadline; with this at 1 a defer is refused whenever the
deadline sits inside the next window, so the stop is taken now instead
(``bugs/2026-10-18-tesla-stop-overshoot.log``: deferred at R=89 s against a
72 s deadline, next decision at R=60 s, quarter finished +10.81 Wh over
target). Counted in windows, never seconds: the window is
``DecideContext.observability_secs`` (the resolved prediction/settle
window), so a deployment whose meter quantises differently sizes the rule
correctly. ``0`` restores the pre-2026-10-19 static rule.

Corpus snapshot (``uv run python tools/estimator_replay.py corpus/*.log``):
car-active mean |miss| 17.99 -> 17.91, 3 quarters better / 4 worse, plug-only
bit-identical. A wash, shipped for the soundness property documented in
``docs/LOADMANAGER.md``, not for the mean.
"""

# ── Fetch drift observability ────────────────────────────────────────

DRIFT_REJECTION_ALERT_AFTER: int = 5
"""Number of consecutive drift rejections for the same QH before the
fetch path logs an error that the window head appears permanently
missing and queues a one-time Telegram alert (see ``_drift_rejections``
and ``_drift_alerts`` in metrics.py)."""

# ── Tesla charging / telemetry ───────────────────────────────────────

TESLA_HARD_MAX_AMPS: int = 48
"""Hard absolute ceiling on commanded charge amps regardless of config
(safety cap — never exceed this value)."""

TESLA_CHARGE_AMPS_MIN_DEFAULT: int = 5
"""Default minimum charge amps before the load manager stops charging
instead of reducing further."""

TESLA_CHARGE_AMPS_MAX_DEFAULT: int = 48
"""Default maximum charge amps to command."""

TESLA_NOMINAL_VOLTAGE: int = 240
"""Nominal mains voltage (V) used for watts/amps conversions."""

TESLA_ZERO_AMPS_CLEAR_SAMPLES: int = 2
"""Consecutive reported_amps==0 telemetry samples required to confirm the
car actually stopped drawing power before clearing ``last_commanded_amps``.

A single 0 A frame can be a stale or in-transit sample during ramp-up;
clearing on it drops the in-flight delta and overstates surplus."""

TESLA_TOKEN_REFRESH_INTERVAL_SECS: int = 7 * 3600
"""Proactive Tesla token-refresh window in seconds.

Deliberately shorter than the 8-hour access-token lifetime so the
refresh always happens before the access token expires server-side."""

TESLA_ARBITRATION_COOLDOWN_SECS: int = 300
"""Minimum seconds between REST arbitration polls for ambiguous telemetry.

When MQTT reports positive but uncorroborated ChargeAmps with no active
command (bugs/2026-09-11-tesla-ghost-c.log), only a REST ``charge_state``
read can tell the idle pilot ghost from a real external session. Each
poll can wake an otherwise-sleeping car and costs API quota, so polls
are spaced at least this far apart; between polls the last confirmed
answer is sustained while amps stay positive, and amps dropping to zero
clears it immediately. Five minutes bounds detection delay for a newly
started external session against poll cost during long ghost periods."""

TESLA_AT_HOME_TTL_SECS: int = 300
"""Maximum age (seconds) of a cached at_home value.

Location telemetry publishes on a slower interval (default 120 s) than
charge state (15 s), so a missing Location snapshot must not flip at_home
to False for a single cycle. This TTL is long enough to bridge several
location intervals and short enough that a car which leaves home with a
lost or silent location feed stops being treated as at home."""

TESLA_HOME_RADIUS_M_DEFAULT: float = 500.0
"""Default radius in metres around home used for at-home detection."""

LUMPY_PLUG_MIN_WATTS: float = 1000.0
"""Minimum rating for lumpy-first candidacy in turn_off decisions.

Below this a plug is always a fine-tuning knob budgeted on the residual;
at or above it (the 4857 W water heater in practice) the load can dominate
the trailing NBC rate, so the residual policy may decide it first. Sized
by the divergence audit (``tools/divergence_audit.py``): an order of
magnitude above the fine-tuning scale (hysteresis 3 Wh, gaps of tens of
Wh), which is what makes the quantum lumpy."""
