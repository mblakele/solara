# 🛠️ AI Agent Guidelines for Solara Codebase

This file is the rulebook for AI coding agents in the `solara` repository. It
holds binding rules only. Reference material lives in `docs/`.

Write all responses in Simplified Technical English (ASD-STE100 style).

Invoke tools with structured function-calling JSON, not inline XML or Markdown.

On an edit mismatch, copy the closest lines from the error verbatim.

## Workflow

1. Write a failing test that reproduces the bug or defines the new behavior.
2. Run it and show the failure trace. Do not touch production code before this.
3. Write only enough code to make the test pass.
4. Run the full gate. Refactor while it stays green.

A plan, design, or specification is not a test. It never exempts you from
step 1.

**Layout exemption.** Presentation-only changes (templates, `static/style.css`)
may skip Red-Green; run the full gate. All other changes need a failing test.

Do not ask whether a bug pre-dates your change. Do not dig through git. Fix it.

## Stop and ask

Stop and ask the user when:

- Requirements are ambiguous, and the reading changes more than one file.
- The change is destructive: file deletion, schema migration, bulk data edit.
- Two consecutive attempts did not fix a failing test.
- A dependency must be added or upgraded.
- The change touches authentication or secret handling.
- You cannot write a failing test that reproduces the bug.
- A permission error blocks you. Never work around it.

## Analyzing a log in `bugs/`

When asked to investigate target Wh error in a `.log` file under `bugs/` or `corpus/`,
start with `uv run python tools/forecast_log_scoring.py <file>.log`.
Lead with its raw output, and explain it from the `nbc_set` lines.
Do not replace the tool output with hand-computed anchors, errors, or actual Wh.
Detail: `docs/MEASUREMENTS.md`.

## Planning

Planning is read-only. Write the plan to `.opencode/plans/`. Do not write
elsewhere or run anything that mutates the repository.

Split a plan into subtasks of 32k-48k tokens; split any subtask over 3 files or ~200 lines.

Treat a plan file in a plans directory as possible active work unless told otherwise.

## Commands

Run these after every code change, in this order. Stop at the first failure.

```bash
uv run pylint *.py tools/*.py      # style and bug checks
uv run mypy                        # type correctness
uv run pytest                      # full suite, no coverage
uv run pytest --cov=.              # opt-in coverage check
```

Single test: `uv run pytest tests/test_app.py::test_name`. Dev and production-like
run commands: `docs/architecture.md` (Entry Points). The dev server reads
credentials from `.env`.

## Code style

- Match surrounding style: 4 spaces, no tabs, 100-char lines; imports in groups,
  one per line (stdlib/third-party/local); `snake_case` / `PascalCase` / `UPPER_CASE`.
- Type hints on every argument, return, and attribute (`from __future__ import
  annotations`, built-in generics). Google docstrings on modules, classes, and
  public functions.
- Pylint clean; justify suppressions. Catch specific exceptions only. Use `with`
  for files and resources.
- Wrap Emporia API calls. Handle `RequestException`, `Timeout`, and `APIError`.
- On auth failure (HTTP 401/403), log and raise. Do not retry silently.
- Emporia tokens expire. Refresh them before you retry a failed request.
- No hardcoded secrets. Read them through `config.Config`. Validate all user
  input before use.
- Use timezone-aware datetimes only. Never compare naive and aware values. Keep
  storage in UTC and convert with `pytz` for display.
- Respect a `Retry-After` header from the Emporia API.

## Testing notes

- Use `FakeClock`. Never patch `datetime.now`.
- Use `pytest.mark.parametrize` for edge cases. Use `tmp_path` for files.
- Never depend on `bugs/` or `corpus/`. Inline log data as a checked-in fixture;
  `skipif`-guard real-log checks. Detail: `docs/TESTING.md`.
- Patch each term of a timeout sum in a timeout test. Keep the test timeout
  short. Run `--durations` before you add a real sleep.
- Drive behavior tests with synthetic log text.
- Guard tests against the local `.env` and `devices.json`. Read config lazily
  and set values with `monkeypatch.setenv`.
- Never add a production branch only to satisfy a test.
- Updating stale test data is allowed. Changing production logic to fit a test
  is not.

## Project overview

Solara predicts hourly energy use/generation for a solar home, serves a Flask
dashboard, and controls plugs/Tesla to absorb excess solar. Local secret files
(`.env`, `devices.json`, `.vue-keys.json`) are never committed. Detail:
`docs/architecture.md`, `docs/LOADMANAGER.md`.

## Invariants

These are design decisions. Do not change them without the owner's approval.

- **Contiguity axiom.** Samples are contiguous at 1 s from `data_start`; the API
  returns complete windows. Do not add a count-vs-span, interior-gap, or
  null-bucket check without revisiting the axiom.
- **Turn-off is unguarded.** `_decide_turn_off` has no minimum-time floor or
  overshoot cap; do not add either. No hedged margin ships (`docs/MEASUREMENTS.md`).
- **Defer deadline sizing.** `defer_lookahead_quanta` counts windows, not seconds.
  Size new rules from `DecideContext.observability_secs`, not a literal 30 s.
- **Churn EWMA is removed.** Do not reintroduce it.

## Maintenance

When you add, delete, or rename a file, update the module map below in the
same change. `tests/test_agents_md.py` fails when the map drifts, when this
file passes 250 lines, or when a line passes 100 characters.

Put new reference text in `docs/`, not here: `architecture.md`, `AUTH.md`,
`LOADMANAGER.md`, `MEASUREMENTS.md`, `TESTING.md`, `SSE_STREAMING.md`.

## Module map

Flat layout: all source files live at the project root. One line per file.

```text
app.py                 # Flask factory, routes, background services, shutdown
gunicorn.conf.py       # Gunicorn hooks and arbiter watchdog timeout
wsgi.py                # Gunicorn entry point
chart.py               # Server-side SVG sparkline
clock.py               # Clock protocol and FakeClock
config.py              # Deferred config lookup, Tesla/plug/vocolinc config
config_loader.py       # Config loading helpers
conftest.py            # Pytest fixtures and configuration
constants.py           # Named constants: thresholds, Tesla limits, defaults
device_config.py       # devices.json loader, typed accessors, integrity checks
energy_aggregator.py   # TOU aggregation
energy_cache.py        # Per-second sample store, compaction, replace-not-merge
gap_trend.py           # Adjusted-gap slope tracker for the ramp-aware stop
hourly_fetch.py        # Hourly fetch/predict, drift alerts, create_metrics
load_controllers.py    # Plug/Tesla/Vocolinc controllers and factories
load_manager.py        # Cycle pipeline stages, controllers, Telegram, alerts
load_models.py         # Cycle and telemetry dataclasses, parsing helpers
load_nbc.py            # Cycle engine: GapMinder, TeslaDecider, effect stores
logfmt.py              # Structured log formatting: logfmt or JSON lines
metrics.py             # Re-export shim over the metrics split modules
mockdata.py            # Test data generation
mqtt_telemetry.py      # Tesla MQTT parsing and subscriber lifecycle
notifier.py            # Telegram notification policy and deferred queue
oidc_auth.py           # OIDC signin/signout routes, read/write gate, /api/me
prediction.py          # Device prediction dataclasses, quantization window
quantization.py        # N-second constant-window detection
settle_window.py       # Adaptive prediction/settle window state machine
sse_event.py           # SSE broadcaster and event stream
telegram.py            # TelegramSender, NotificationEvent
telegram_client.py     # Async Telegram Bot API client
tou_reporter.py        # TOU report aggregation and request budget
tesla_arbitration.py   # REST arbitration verdict state machine and cooldown
tesla_oauth.py         # Tesla OAuth blueprint and token flow
util.py                # Timezone, JSON, and quarter-hour helpers
vocolinc.py            # VOCOlinc cloud API client
vue_session.py         # VUE auth/session base, clock, metrics exceptions
static/                # Design-system CSS and the SSE dashboard client
templates/             # Jinja2 pages and SSE-swappable fragments
tests/                 # Pytest suite; what each file pins: docs/TESTING.md
tools/                 # Offline analysis only; never imported by production
tools/divergence_audit.py            # Status-quo vs residual shed-watts audit, car priority
tools/estimator_replay.py            # Closed-loop estimator and policy replay
tools/forecast_log_scoring.py        # Score forecast anchors against actuals
tools/settle_window_counterfactual.py  # Price adaptive vs pinned settle window
```
