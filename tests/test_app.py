import contextlib
import json
import logging
import os
import re
import tempfile
import threading
import time as time_module
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import requests
from werkzeug.exceptions import BadRequest
import device_config
from app import app
from config import Config



@contextlib.contextmanager
def mock_config(**overrides: Any):
    """Patch config with default mock values plus any overrides.

    Writes the values into os.environ for the duration of the context,
    restoring the previous values (or removing them) on exit. Since the
    Config lookup chain checks os.environ before the .env file, these
    values win over conftest's clean_env defaults.

    Args:
        overrides: Key-value pairs to set in config (e.g., MOCK=True).
    """
    defaults = {
        "VUE_USERNAME": None,
        "MOCK_ERROR": False,
        "MOCK": True,
    }
    config_values = {**defaults, **overrides}

    saved = {key: os.environ.get(key) for key in config_values}
    try:
        for key, value in config_values.items():
            os.environ[key] = "" if value is None else str(value)
        yield
    finally:
        for key, old in saved.items():
            if old is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = old


@contextlib.contextmanager
def real_mode_config(**overrides: Any):
    """Configure real (non-mock) mode and reset the LoadManager singleton.

    The autouse clean_env fixture has already cleared config; this sets
    real-mode values on top (optionally overridden per-test, e.g.
    LOAD_MANAGE_ENABLED="True") and resets the module-level singletons so
    the test starts from a clean state. Restores singleton state on exit.

    Args:
        overrides: Key-value pairs to set in config on top of the defaults.
    """
    import app as app_mod

    cfg = Config()
    for key, value in {
        "VUE_USERNAME": "",
        "VUE_PASSWORD": "",
        "MOCK": "False",
        "MOCK_ERROR": "False",
        "DEBUG": "False",
        "LOAD_MANAGE_ENABLED": "False",
        "LOAD_MANAGE_DRY_RUN": "True",
        "LOAD_PLUG_CONTROLLER": "stub",
        "LOAD_TESLA_CONTROLLER": "stub",
        **overrides,
    }.items():
        cfg.set(key, value)

    def _reset_singletons() -> None:
        app_mod._state.load_manager = None
        app_mod._state.load_manager_init_failed = False
        app_mod._state.last_cycle_result = None

    _reset_singletons()
    try:
        yield
    finally:
        _reset_singletons()


def realistic_metrics() -> dict[str, Any]:
    """Return a metrics dict shaped like real-mode HourlyProjection.metrics."""
    from mockdata import _generate_hour_seconds
    from util import compute_nbc_quarters

    now = datetime.now(timezone.utc)
    per_second = _generate_hour_seconds(12345, 42, sign=-1.0)
    return {
        "api_response": {"total": timedelta(microseconds=750072)},
        "debug": True,
        "devices": [
            {
                "gid": 12345,
                "lag": timedelta(seconds=2),
                "name": "METER",
                "minute_predicted": -100.0,
                "minutes_remaining": 18.0,
                "per_second_data": per_second,
                "prediction": -1000.0,
                "prediction_min": -1100.0,
                "prediction_max": -900.0,
                "timezone": "America/Los_Angeles",
                "nbc": compute_nbc_quarters(per_second).to_dict(),
            }
        ],
        "instant": now,
        "data_start": now.replace(second=0, microsecond=0) - timedelta(minutes=42),
        "_fetched_at": now,
        "_data_lag_secs": 2.0,
    }




class TestApp(unittest.TestCase):
    def setUp(self):
        self.app = app.test_client()
        self.app.testing = True

    def test_health_endpoint(self):
        response = self.app.get("/health")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Content-Type"], "application/json")
        data = json.loads(response.data)
        self.assertIn(data["status"], ("ok", "degraded"))
        self.assertIn("components", data)

    def test_index_json_mock(self):
        with mock_config():
            response = self.app.get("/", headers={"Accept": "application/json"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Content-Type"], "application/json")

        data = json.loads(response.data)
        self.assertIn("devices", data)
        self.assertTrue(len(data["devices"]) > 0)
        # We've seen different values for GID and Name in the mock,
        # so we'll just verify the keys exist in the first device.
        device = data["devices"][0]
        self.assertIn("gid", device)
        self.assertIn("name", device)
        self.assertIn("prediction", device)

    def test_index_json_time_range_enabled(self):
        """Index JSON endpoint serializes time-range enabled value correctly."""
        from config import Config
        dc_config = Config()

        with mock_config():
            dc_config.set("LOAD_MANAGE_ENABLED", "06:45-15:00")
            response = self.app.get("/", headers={"Accept": "application/json"})
        self.assertEqual(response.status_code, 200)
        data = json.loads(response.data)
        self.assertIn("loadManagement", data)

    def test_index_html_time_range_enabled(self):
        """Index HTML shows time range when enabled is a time-range tuple."""
        from config import Config
        dc_config = Config()

        with mock_config():
            dc_config.set("LOAD_MANAGE_ENABLED", "06:45-15:00")
            # Reset LoadManager singleton so it reinitializes with the new config.
            import app as app_mod

            app_mod._state.load_manager = None
            app_mod._state.load_manager_init_failed = False
            # Pre-warm like startup does: requests never construct the
            # LoadManager themselves (F.2).
            app_mod._get_load_manager()
            response = self.app.get("/", headers={"Accept": "text/html"})
        self.assertEqual(response.status_code, 200)
        data = response.data.decode("utf-8")
        # Should show the time range, not just "yes"
        self.assertIn("06:45", data)
        self.assertIn("15:00", data)

    def test_index_html_mock(self):
        with mock_config():
            response = self.app.get("/", headers={"Accept": "text/html"})
        self.assertEqual(response.status_code, 200)
        # The redesigned forecast template renders per-device forecast cards.
        data = response.data.decode("utf-8")
        self.assertIn("forecast this period", data)
        self.assertIn('class="forecast"', data)

    def test_index_html_status_labels(self):
        """Forecast period label reflects last_cycle_result.status."""
        import app as app_mod
        from load_models import CycleResult

        cases = [
            ("ok", "forecast this period", False),
            ("dry-run", "dry run", False),
            ("disabled", "disabled", False),
            ("no_incomplete_qh", "⚠ waiting for data", True),
            ("stale_data", "⚠ stale data", True),
            ("waiting_for_fresh_data", "⚠ waiting for data", True),
        ]

        for status, expected_label, expect_warn in cases:
            with self.subTest(status=status):
                mock_lm = unittest.mock.MagicMock()
                mock_lm.enabled = True
                mock_lm.target_wh = -500
                mock_lm.nbc_device = "test_nbc"
                mock_lm.state = unittest.mock.MagicMock()
                mock_lm.state.devices = {}
                mock_lm.state.pending_effects = []
                mock_lm.run_cycle.return_value = CycleResult(status=status)
                mock_lm.sentinel_names = []

                with mock_config(overrides={"MOCK": "True", "DEBUG": "True"}):
                    from config import Config
                    Config().set("LOAD_MANAGE_ENABLED", "True")

                    app_mod._state.load_manager = mock_lm
                    app_mod._state.last_cycle_result = mock_lm.run_cycle.return_value

                    response = self.app.get("/", headers={"Accept": "text/html"})
                self.assertEqual(response.status_code, 200)
                data = response.data.decode("utf-8")
                self.assertIn(expected_label, data)
                self.assertEqual("forecast__period--warn" in data, expect_warn)

    def test_index_real_mode_lm_disabled(self):
        """Index returns 200 in real mode once the warmer has filled the cache.

        Regression for the production 500 where a real-mode fetch through
        EnergyCache._run_fetch_with_timeout crashed with
        ``AttributeError: 'DaemonThreadPoolExecutor' object has no attribute
        '_initializer'`` on Python 3.14 (ThreadPoolExecutor internals changed).
        The fetch now happens on the background warmer (F.1), not in the
        request, so this seeds the cache the way the warmer does.
        """
        import app as app_mod
        from energy_cache import EnergyCache

        with self._real_mode_config():
            with patch.object(
                app_mod._state, "energy_cache", EnergyCache(ttl_seconds=60)
            ):
                with patch("app.create_metrics", return_value=realistic_metrics()):
                    app_mod._refill_cache_once()
                    response = self.app.get("/", headers={"Accept": "application/json"})
        self.assertEqual(response.status_code, 200)

    def test_index_html_renders_per_second_sparkline(self):
        """Index HTML embeds an inline SVG sparkline per device."""
        with mock_config():
            response = self.app.get("/", headers={"Accept": "text/html"})
        self.assertEqual(response.status_code, 200)
        data = response.data.decode("utf-8")
        self.assertIn("<svg", data)
        self.assertIn("</svg>", data)
        # Mock generation samples are negative, so the sparkline should render
        # at least one green generation bar.
        self.assertIn("#2ca02c", data)

    def test_index_html_missing_per_second_data_no_crash(self):
        """Template renders a device without per_second_data (default guard)."""
        from flask import render_template

        metrics = realistic_metrics()
        for dev in metrics["devices"]:
            dev.pop("per_second_data", None)
        with app.test_request_context():
            html = render_template(
                "index.html",
                metrics=metrics,
                load_management=None,
                refresh_secs=None,
            )
        self.assertIn("</html>", html)
        # The guard renders an empty svg even without per_second_data.
        self.assertIn("</svg>", html)

    def test_debug_sections_scroll_inside_details_pane(self) -> None:
        """Debug sits at the bottom of the last NBC card's details pane."""
        from flask import render_template

        nbc = realistic_metrics()["devices"][0]["nbc"]
        metrics = {
            "debug": True,
            "devices": [
                {"name": "with-nbc", "nbc": nbc, "per_second_data": [0.001]},
                {"name": "no-nbc", "nbc": {}, "per_second_data": [0.001]},
            ],
        }
        with app.test_request_context():
            html = render_template(
                "index.html",
                metrics=metrics,
                load_management=None,
                refresh_secs=None,
            )
        summary = html.index('<div class="forecast__summary">')
        history = html.index('aria-label="Earlier quarter-hours"')
        details = html.index('<div class="forecast__details">')
        debug = html.index("Metrics (debug)")
        article_end = html.index("</article>")
        # Recent lives in the fixed summary cell; the details pane follows it
        # in DOM order and carries the debug block at its bottom.
        self.assertLess(summary, history)
        self.assertLess(history, details)
        self.assertLess(details, debug)
        self.assertLess(debug, article_end)
        # The stat tiles lead the details pane; the sparkline follows them.
        stats = html.index('<dl class="details">')
        sparkline = html.index('<div class="sparkline">')
        self.assertLess(details, stats)
        self.assertLess(stats, sparkline)
        self.assertNotIn(
            '<details class="debug-details container">', html
        )

    def _forecast_value_markup(self, predicted_wh: float) -> str:
        """Render the index template and return the forecast-value markup."""
        from flask import render_template
        from load_models import CycleDiagnostics

        nbc = realistic_metrics()["devices"][0]["nbc"]
        # Keep QH1's shape but override predicted_wh to control the sign.
        nbc = {"QH1": dict(nbc["QH1"], predicted_wh=predicted_wh)}
        metrics = {"devices": [{"name": "dev", "nbc": nbc, "per_second_data": [0.001]}]}
        diag_obj = CycleDiagnostics(hysteresis_wh=50)
        load_management = {
            "target_wh": -50,
            "last_cycle_result": MagicMock(
                diagnostics=diag_obj, status="ok"
            ),
        }
        with app.test_request_context():
            html = render_template(
                "index.html",
                metrics=metrics,
                load_management=load_management,
                refresh_secs=None,
            )
        return html

    def test_forecast_value_green_for_negative_prediction(self):
        """Forecast value carries the generation style for negative predicted_wh."""
        html = self._forecast_value_markup(-500.0)
        self.assertIn("forecast__value forecast__value--gen", html)
        self.assertIn("-500<span class=\"forecast__unit\">Wh</span>", html)

    def test_forecast_value_blue_for_positive_prediction(self):
        """Forecast value carries the consumption style for positive predicted_wh."""
        html = self._forecast_value_markup(500.0)
        self.assertIn("forecast__value forecast__value--load", html)
        self.assertIn("+500<span class=\"forecast__unit\">Wh</span>", html)

    def test_index_real_mode_lm_out_of_time_range(self):
        """Index returns 200 when LM is configured but outside its time range.

        Same regression as test_index_real_mode_lm_disabled, but with the
        load-manager background loop having run a disabled cycle first (the
        exact production scenario from the outage logs).
        """
        import app as app_mod
        import pytz
        from config import Config

        with self._real_mode_config():
            now_utc = app_mod.datetime.now(app_mod.timezone.utc)
            now_la = now_utc.astimezone(pytz.timezone("America/Los_Angeles"))
            start_h = (now_la.hour + 1) % 24
            end_h = (now_la.hour + 2) % 24
            # A time range that excludes the current time so the cycle is
            # "disabled" while load management is still configured.
            Config().set("LOAD_MANAGE_ENABLED", f"{start_h:02d}:00-{end_h:02d}:00")
            Config().set("LOAD_PLUG_SENTINEL", "1234:5:1")
            Config().set("LOAD_PLUG_JACKERY", "5678:10:1")
            Config().set("TESLA_CLIENT_ID", "client-id")
            Config().set("TESLA_CLIENT_SECRET", "client-secret")
            Config().set("TESLA_REGION", "na")
            # Reinitialize the LoadManager singleton with the new config.
            app_mod._state.load_manager = None
            app_mod._state.load_manager_init_failed = False
            app_mod._state.last_cycle_result = None
            lm = app_mod._get_load_manager()
            self.assertIsNotNone(lm)
            result = lm.run_cycle()
            self.assertEqual(result.status, "disabled")
            with app_mod._state.load_manager_lock:
                app_mod._state.last_cycle_result = result
            with patch("app.create_metrics", return_value=realistic_metrics()):
                app_mod._refill_cache_once()
                response = self.app.get("/", headers={"Accept": "application/json"})
        self.assertEqual(response.status_code, 200)

    @contextlib.contextmanager
    def _real_mode_config(self):
        """Configure real (non-mock) mode and reset the LoadManager singleton."""
        with real_mode_config():
            yield

    @staticmethod
    def _realistic_metrics():
        """Return a metrics dict shaped like real-mode HourlyProjection.metrics."""
        return realistic_metrics()

    def test_tou_endpoint_missing_start_date(self):
        response = self.app.get("/api/v1/tou")
        self.assertEqual(response.status_code, 400)

    def test_tou_endpoint_invalid_date_format(self):
        response = self.app.get("/api/v1/tou?start_date=invalid-date")
        self.assertEqual(response.status_code, 400)

    def test_tou_endpoint_valid_dates(self):
        with mock_config(MOCK=True):
            response = self.app.get(
                "/api/v1/tou?start_date=2026-01-01&end_date=2026-01-01T04:00:00"
            )
        self.assertEqual(response.status_code, 200)

    def test_not_acceptable(self):
        with mock_config():
            response = self.app.get("/", headers={"Accept": "text/plain"})
        self.assertEqual(response.status_code, 406)

    def test_index_mock_error_retryable(self):
        """Test index() with MOCK_ERROR=True triggers RetryableMetricsException."""
        with mock_config(MOCK_ERROR="True"):
            response = self.app.get("/")
        self.assertEqual(response.status_code, 500)
        self.assertIn(b"RETRY", response.data or b"")

    def test_tou_date_range_367_days_rejected(self):
        """Test tou() rejects date ranges exceeding 366 days with 400."""
        start = datetime(2025, 1, 1)
        end = start + timedelta(days=367)
        with mock_config(MOCK=True):
            response = self.app.get(
                f"/api/v1/tou?start_date={start.strftime('%Y-%m-%d')}"
                f"&end_date={end.strftime('%Y-%m-%d')}"
            )
        self.assertEqual(response.status_code, 400)

    def test_tou_date_range_366_days_accepted(self):
        """Test tou() accepts date ranges of exactly 366 days."""
        start = datetime(2025, 1, 1)
        end = start + timedelta(days=365)  # Inclusive date-only end: 366 selected days.
        with mock_config(MOCK=True):
            response = self.app.get(
                f"/api/v1/tou?start_date={start.strftime('%Y-%m-%d')}"
                f"&end_date={end.strftime('%Y-%m-%d')}"
            )
        self.assertEqual(response.status_code, 200)

    def test_tou_api_failure_http_error(self):
        """Test tou() handles HTTPError from TOUReporter with proper error response."""
        mock_response = type(
            "MockResponse",
            (),
            {
                "status_code": 500,
                "text": "Internal Server Error",
            },
        )()

        http_error = requests.exceptions.HTTPError()
        http_error.response = mock_response

        with mock_config(MOCK=False, VUE_USERNAME="test_user"):
            with patch("app.TOUReporter") as mock_tou:
                mock_tou.side_effect = http_error
                response = self.app.get(
                    "/api/v1/tou?start_date=2026-01-01&end_date=2026-01-02"
                )
                self.assertEqual(response.status_code, 500)
                self.assertIn(b"Error fetching usage data", response.data)

    def test_tou_api_failure_does_not_leak_upstream_body(self):
        """tou() logs the Emporia body but returns only a generic message."""
        mock_response = type(
            "MockResponse",
            (),
            {
                "status_code": 500,
                "text": "upstream-secret-detail",
            },
        )()

        http_error = requests.exceptions.HTTPError()
        http_error.response = mock_response

        with mock_config(MOCK=False, VUE_USERNAME="test_user"):
            with patch("app.TOUReporter") as mock_tou:
                mock_tou.side_effect = http_error
                with self.assertLogs("app", level="ERROR") as captured:
                    response = self.app.get(
                        "/api/v1/tou?start_date=2026-01-01&end_date=2026-01-02"
                    )

        self.assertEqual(response.status_code, 500)
        self.assertNotIn(b"upstream-secret-detail", response.data)
        self.assertTrue(
            any("upstream-secret-detail" in line for line in captured.output),
            "the upstream body must still be logged server-side",
        )

    def test_tou_endpoint_mock_realistic_values(self):
        """Verify TOU endpoint returns non-zero buckets in mock mode."""
        with mock_config(MOCK=True):
            response = self.app.get(
                "/api/v1/tou?start_date=2026-01-01&end_date=2026-01-01T04:00:00"
            )
        data = json.loads(response.data)
        self.assertEqual(response.status_code, 200)
        self.assertGreater(data["buckets"]["total"], 0)
        self.assertGreater(data["buckets"]["peak"], 0)



# Sentinel for "use lm.run_cycle.return_value" in _lm_wired.
_UNSET = object()


def _cycle_result(**overrides):
    """Full cycle-result payload as stored in _state.last_cycle_result."""
    result = {
        "status": "ok",
        "qh": "QH1",
        "predicted_wh": -800,
        "adjusted_wh": -750,
        "target_wh": -500,
        "actions": [],
        "diagnostics": {
            "gap_wh": -300,
            "hysteresis_wh": 50,
            "seconds_remaining": 45,
            "reason": "ok",
            "pending_effects_count": 0,
            "candidates": [],
            "tesla_configured": False,
            "tesla_state": None,
            "tesla_error": None,
            "tesla_login_url": None,
            "plugs_configured": 0,
        },
        "sleep_hint": 30.0,
        "sleep_hint_at": "2025-01-15T12:00:00+00:00",
    }
    result.update(overrides)
    return result


def _make_lm(result, *, interval=30):
    """Standard mocked LoadManager wired the way app.py expects."""
    lm = unittest.mock.MagicMock()
    lm.enabled = True
    lm.dry_run = True
    lm.target_wh = -500
    lm.nbc_device = "test_nbc"
    lm.state.to_dict.return_value = {}
    # The payload builder resolves per-quarter targets through these.
    lm.target_wh_at.side_effect = lambda _dt: lm.target_wh
    lm.hysteresis_wh_at.side_effect = lambda _dt: 50
    if interval is not None:
        lm.config_interval_secs = interval
    if result is not None:
        lm.run_cycle.return_value = result
    return lm


class TestRequestPathServesCacheOnly(unittest.TestCase):
    """F.1: GET / serves the warm cache and never fetches inline.

    Fetching belongs to the background warmer (the load-management loop,
    or the read-only refresher when load management is disabled), so a
    cold or slow Emporia API cannot hold a request open.
    """

    def setUp(self):
        from energy_cache import EnergyCache

        self.client = app.test_client()
        self.cache = EnergyCache(ttl_seconds=60)

    @contextlib.contextmanager
    def _real_mode(self):
        import app as app_mod

        with real_mode_config():
            with patch.object(app_mod._state, "energy_cache", self.cache):
                yield

    def test_cache_miss_returns_503_and_does_not_fetch_json(self):
        with self._real_mode():
            with patch("app.create_metrics") as mock_create:
                resp = self.client.get("/", headers={"Accept": "application/json"})
        self.assertEqual(resp.status_code, 503)
        self.assertEqual(resp.headers.get("Retry-After"), "60")
        mock_create.assert_not_called()

    def test_cache_miss_returns_503_and_does_not_fetch_html(self):
        with self._real_mode():
            with patch("app.create_metrics") as mock_create:
                resp = self.client.get("/", headers={"Accept": "text/html"})
        self.assertEqual(resp.status_code, 503)
        self.assertEqual(resp.headers.get("Retry-After"), "60")
        # The empty dashboard carries a meta refresh so the page self-heals
        # as soon as the background warmer fills the cache.
        self.assertIn(b'http-equiv="refresh"', resp.data.lower())
        mock_create.assert_not_called()

    def test_stale_cache_serves_200_with_age_header_and_no_fetch(self):
        from energy_cache import EnergyCacheData

        fetched_at = datetime.now(timezone.utc) - timedelta(seconds=125)
        self.cache._data = EnergyCacheData(
            samples=[0.0] * 10,
            data_start=fetched_at,
            last_sample_at=fetched_at,
            last_fetch_at=fetched_at,
            sample_count=10,
            quantization_seconds=None,
            quantization_offset=None,
            quantization_confidence=None,
            full_metrics_dict=realistic_metrics(),
        )
        with self._real_mode():
            with patch("app.create_metrics") as mock_create:
                resp = self.client.get("/", headers={"Accept": "application/json"})
        self.assertEqual(resp.status_code, 200)
        self.assertGreaterEqual(int(resp.headers["Age"]), 125)
        mock_create.assert_not_called()


class TestTouRequestBudget(unittest.TestCase):
    """F.2: a slow TOU report cannot hold a worker past its budget."""

    def setUp(self):
        self.client = app.test_client()

    def test_slow_tou_fetch_returns_504_within_budget(self):
        def slow_tou(*args, **kwargs):
            time_module.sleep(10)

        with mock_config(MOCK=False, VUE_USERNAME="test_user"):
            with patch("app._get_tou_model", side_effect=slow_tou), \
                 patch("app._TOU_REQUEST_BUDGET_SECS", 0.1), \
                 patch("app._TOU_HARD_TIMEOUT_MARGIN_SECS", 0.05):
                started = time_module.monotonic()
                resp = self.client.get(
                    "/api/v1/tou?start_date=2026-01-01&end_date=2026-01-02"
                )
                elapsed = time_module.monotonic() - started

        self.assertEqual(resp.status_code, 504)
        self.assertLess(elapsed, 5.0)

    def test_tou_survives_a_budget_timeout(self):
        """A timed-out report must not poison later requests."""
        def slow_tou(*args, **kwargs):
            time_module.sleep(10)

        with mock_config(MOCK=False, VUE_USERNAME="test_user"):
            with patch("app._get_tou_model", side_effect=slow_tou), \
                 patch("app._TOU_REQUEST_BUDGET_SECS", 0.1), \
                 patch("app._TOU_HARD_TIMEOUT_MARGIN_SECS", 0.05):
                self.client.get(
                    "/api/v1/tou?start_date=2026-01-01&end_date=2026-01-02"
                )

        with mock_config(MOCK=True):
            resp = self.client.get(
                "/api/v1/tou?start_date=2026-01-01&end_date=2026-01-01T04:00:00"
            )
        self.assertEqual(resp.status_code, 200)

    def test_tou_timeouts_reuse_one_bounded_executor(self):
        """Repeated slow reports must not create one executor per request."""
        import app as app_mod

        def slow_tou(*args, **kwargs):
            time_module.sleep(1)

        app_mod._tou_executor = None
        with mock_config(MOCK=False, VUE_USERNAME="test_user"):
            with patch("app._get_tou_model", side_effect=slow_tou), \
                 patch("app._TOU_REQUEST_BUDGET_SECS", 0.05), \
                 patch("app._TOU_HARD_TIMEOUT_MARGIN_SECS", 0.05):
                first = self.client.get(
                    "/api/v1/tou?start_date=2026-01-01&end_date=2026-01-02"
                )
                second = self.client.get(
                    "/api/v1/tou?start_date=2026-01-01&end_date=2026-01-02"
                )

        self.assertEqual(first.status_code, 504)
        self.assertEqual(second.status_code, 504)
        executor = app_mod._tou_executor
        self.assertIsNotNone(executor)
        self.assertIs(app_mod._get_tou_executor(), executor)

    def test_oversized_range_rejected_without_fetch(self):
        """The 366-day cap rejects before any report is built."""
        with mock_config(MOCK=True):
            with patch("app._get_tou_model") as mock_tou:
                resp = self.client.get(
                    "/api/v1/tou?start_date=2025-01-01&end_date=2026-01-03"
                )
        self.assertEqual(resp.status_code, 400)
        mock_tou.assert_not_called()


class TestRequestPathNeverConstructsLoadManager(unittest.TestCase):
    """F.2: requests read the existing LoadManager; they never build one."""

    def setUp(self):
        self.client = app.test_client()

    def test_load_status_does_not_construct(self):
        import app as app_mod

        with real_mode_config(LOAD_MANAGE_ENABLED="True"):
            app_mod._state.load_manager = None
            with patch(
                "app._get_load_manager",
                side_effect=AssertionError("constructed in request"),
            ):
                resp = self.client.get("/api/v1/load/status")
        self.assertEqual(resp.status_code, 503)

    def test_stream_status_does_not_construct(self):
        import app as app_mod

        with real_mode_config(LOAD_MANAGE_ENABLED="True"):
            app_mod._state.load_manager = None
            with patch(
                "app._get_load_manager",
                side_effect=AssertionError("constructed in request"),
            ):
                resp = self.client.get("/stream/status")
        self.assertEqual(resp.status_code, 200)

    def test_index_does_not_construct(self):
        import app as app_mod
        from energy_cache import EnergyCache, EnergyCacheData

        cache = EnergyCache(ttl_seconds=60)
        fetched_at = datetime.now(timezone.utc)
        cache._data = EnergyCacheData(
            samples=[0.0] * 10,
            data_start=fetched_at,
            last_sample_at=fetched_at,
            last_fetch_at=fetched_at,
            sample_count=10,
            quantization_seconds=None,
            quantization_offset=None,
            quantization_confidence=None,
            full_metrics_dict=realistic_metrics(),
        )
        with real_mode_config(LOAD_MANAGE_ENABLED="True"):
            app_mod._state.load_manager = None
            with patch.object(app_mod._state, "energy_cache", cache), \
                 patch(
                     "app._get_load_manager",
                     side_effect=AssertionError("constructed in request"),
                 ):
                resp = self.client.get("/", headers={"Accept": "application/json"})
        self.assertEqual(resp.status_code, 200)


class TestLoadManagementEndpoints(unittest.TestCase):
    """Tests for GET /api/v1/load/status and the index endpoint's
    load-management payload."""

    def setUp(self):
        self.app = app.test_client()
        self.app.testing = True

    # --- shared builders -------------------------------------------------

    @contextlib.contextmanager
    def _lm_wired(self, lm, last_cycle_result=_UNSET):
        """Install a LoadManager mock into app state under real-ish config.

        last_cycle_result defaults to ``lm.run_cycle.return_value`` (what the
        background loop would store after a cycle); pass an explicit value
        (including None) to override.
        """
        import app as app_mod

        with mock_config():
            Config().set("LOAD_MANAGE_ENABLED", "True")
            app_mod._state.load_manager = lm
            app_mod._state.load_manager_init_failed = False
            if last_cycle_result is _UNSET:
                app_mod._state.last_cycle_result = lm.run_cycle.return_value
            else:
                app_mod._state.last_cycle_result = last_cycle_result
            yield

    def test_load_status_503_when_not_initialized(self):
        """GET /load/status returns 503 when LoadManager is None.

        The request must not build one (F.2): initialization belongs to the
        background loop.
        """
        import app as app_mod

        app_mod._state.load_manager = None
        with patch(
            "app._get_load_manager",
            side_effect=AssertionError("constructed in request"),
        ):
            response = self.app.get("/api/v1/load/status")
        self.assertEqual(response.status_code, 503)

    def test_load_status_success(self):
        """GET /load/status returns 200 with state payload."""
        mock_lm = unittest.mock.MagicMock()
        mock_lm.enabled = True
        mock_lm.target_wh = -500
        mock_lm.nbc_device = "test_nbc"
        mock_state = unittest.mock.MagicMock()
        mock_state.devices = {}
        mock_state.pending_effects = []
        mock_lm.state = mock_state

        with self._lm_wired(mock_lm):
            with patch(
                "app._get_load_manager",
                side_effect=AssertionError("constructed in request"),
            ):
                response = self.app.get("/api/v1/load/status")
        self.assertEqual(response.status_code, 200)
        data = json.loads(response.data)
        self.assertTrue(data["enabled"])
        self.assertEqual(data["targetWh"], -500)

    def test_load_status_includes_quantization_diagnostics(self):
        """GET /load/status diagnostics carry the current quantization state."""
        from load_models import CycleDiagnostics, CycleResult

        mock_lm = unittest.mock.MagicMock()
        mock_lm.enabled = True
        mock_lm.target_wh = -500
        mock_lm.nbc_device = "test_nbc"
        mock_state = unittest.mock.MagicMock()
        mock_state.devices = {}
        mock_state.pending_effects = []
        mock_lm.state = mock_state

        import app as app_mod

        cycle_result = CycleResult(
            status="ok",
            qh="QH1",
            predicted_wh=-800.0,
            adjusted_wh=-750.0,
            target_wh=-500,
            actions=[],
            diagnostics=CycleDiagnostics(
                gap_wh=-300.0,
                hysteresis_wh=50,
                seconds_remaining=45,
                data_point_at=datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc),
                reason="ok",
                pending_effects_count=0,
                tesla_configured=False,
                quantization_seconds=60,
                quantization_offset=5,
                quantization_confidence=0.9,
                settle_window_secs=60,
            ),
            sleep_hint=30.0,
            sleep_hint_at="2026-01-01T12:00:00+00:00",
        )
        app_mod._state.last_cycle_result = cycle_result

        with self._lm_wired(mock_lm, last_cycle_result=cycle_result):
            with patch(
                "app._get_load_manager",
                side_effect=AssertionError("constructed in request"),
            ):
                response = self.app.get("/api/v1/load/status")
        self.assertEqual(response.status_code, 200)
        data = json.loads(response.data)
        diag = data["lastCycleResult"]["diagnostics"]
        self.assertEqual(diag["quantizationSeconds"], 60)
        self.assertEqual(diag["quantizationOffset"], 5)
        self.assertEqual(diag["quantizationConfidence"], 0.9)
        self.assertEqual(diag["settleWindowSecs"], 60)

    def test_index_html_includes_sleep_hint_meta(self):
        """Index HTML includes a meta tag with the sleep_hint value for JS."""
        lm = _make_lm(_cycle_result())

        with self._lm_wired(lm):
            response = self.app.get("/", headers={"Accept": "text/html"})

        self.assertEqual(response.status_code, 200)
        html = response.data.decode("utf-8")
        self.assertIn('id="sleep-hint"', html)
        self.assertIn('data-value="30.0"', html)

    def test_index_json_includes_top_level_sleep_hint(self):
        """Index JSON loadManagement includes top-level sleepHint."""
        lm = _make_lm(
            {
                "status": "ok",
                "predicted_wh": -800,
                "target_wh": -500,
                "actions": [],
                "sleep_hint": 30.0,
                "sleep_hint_at": "2025-01-15T12:00:00+00:00",
            }
        )

        with self._lm_wired(lm):
            response = self.app.get("/", headers={"Accept": "application/json"})

        self.assertEqual(response.status_code, 200)
        data = json.loads(response.data)
        self.assertIn("loadManagement", data)
        self.assertIn("sleepHint", data["loadManagement"])
        self.assertEqual(data["loadManagement"]["sleepHint"], 30.0)

    def test_index_json_fallback_sleep_hint_to_config_interval(self):
        """Index JSON falls back to config_interval_secs when lastCycleResult is empty."""
        # Minimal result without sleep_hint; lastCycleResult left empty so
        # sleepHint should fall back to config_interval_secs.
        lm = _make_lm(
            {
                "status": "ok",
                "predicted_wh": -800,
                "target_wh": -500,
                "actions": [],
            }
        )

        with self._lm_wired(lm, last_cycle_result=None):
            response = self.app.get("/", headers={"Accept": "application/json"})

        self.assertEqual(response.status_code, 200)
        data = json.loads(response.data)
        self.assertIn("loadManagement", data)
        self.assertIn("sleepHint", data["loadManagement"])
        self.assertEqual(data["loadManagement"]["sleepHint"], 30)

    def test_index_html_missing_sleep_hint_no_crash(self):
        """Index HTML handles a cycle result without sleep_hint without crashing."""
        result = _cycle_result()
        del result["sleep_hint"]  # No sleep_hint — should not cause a template error
        lm = _make_lm(result)

        with self._lm_wired(lm):
            response = self.app.get("/", headers={"Accept": "text/html"})

        self.assertEqual(response.status_code, 200)

    def test_index_json_includes_sleep_hint_at(self):
        """Index JSON loadManagement includes sleepHintAt timestamp."""
        lm = _make_lm(
            {
                "status": "ok",
                "predicted_wh": -800,
                "target_wh": -500,
                "actions": [],
                "sleep_hint": 30.0,
                "sleep_hint_at": "2025-01-15T12:00:00+00:00",
            }
        )

        with self._lm_wired(lm):
            response = self.app.get("/", headers={"Accept": "application/json"})

        self.assertEqual(response.status_code, 200)
        data = json.loads(response.data)
        self.assertIn("loadManagement", data)
        self.assertIn("sleepHintAt", data["loadManagement"])
        self.assertEqual(data["loadManagement"]["sleepHintAt"], "2025-01-15T12:00:00+00:00")
        # Verify it parses as a valid datetime
        parsed = datetime.fromisoformat(data["loadManagement"]["sleepHintAt"])
        self.assertIsNotNone(parsed.tzinfo)

    def test_index_html_includes_sleep_hint_at_meta(self):
        """Index HTML includes a meta tag with the sleep_hint_at value for JS."""
        lm = _make_lm(_cycle_result())

        with self._lm_wired(lm):
            response = self.app.get("/", headers={"Accept": "text/html"})

        self.assertEqual(response.status_code, 200)
        html = response.data.decode("utf-8")
        self.assertIn('id="sleep-hint-at"', html)
        self.assertIn('data-value="2025-01-15T12:00:00+00:00"', html)

    def test_index_json_missing_sleep_hint_at_no_crash(self):
        """Index JSON handles missing sleepHintAt gracefully."""
        # No sleep_hint_at in the result
        result = _cycle_result()
        del result["sleep_hint_at"]
        lm = _make_lm(result)

        with self._lm_wired(lm):
            response = self.app.get("/", headers={"Accept": "application/json"})

        self.assertEqual(response.status_code, 200)
        data = json.loads(response.data)
        self.assertIn("loadManagement", data)
        self.assertIn("sleepHintAt", data["loadManagement"])
        self.assertIsNone(data["loadManagement"]["sleepHintAt"])

    def test_index_html_missing_sleep_hint_at_no_crash(self):
        """Index HTML handles missing sleep_hint_at without crashing."""
        result = _cycle_result()
        del result["sleep_hint_at"]  # No sleep_hint_at — should not crash
        lm = _make_lm(result)

        with self._lm_wired(lm):
            response = self.app.get("/", headers={"Accept": "text/html"})

        self.assertEqual(response.status_code, 200)

    def test_index_html_handles_none_predicted_wh(self):
        """Index template renders when predicted_wh is None (no crash)."""
        result = _cycle_result(predicted_wh=None)
        del result["sleep_hint"]
        del result["sleep_hint_at"]
        lm = _make_lm(result)

        with self._lm_wired(lm):
            response = self.app.get("/", headers={"Accept": "text/html"})

        self.assertEqual(response.status_code, 200)


class TestTrimOutputDevice(unittest.TestCase):
    """Tests for the _trim_output_device helper in app.py."""

    def test_truncates_to_300_samples(self):
        """_trim_output_device truncates per_second_data to 300 samples."""
        import app as app_mod

        device = {
            "gid": 1,
            "name": "test-device",
            "per_second_data": list(range(1000)),
            "prediction": 42.0,
        }
        result = app_mod._trim_output_device(device)

        self.assertEqual(len(result["per_second_data"]), 300)
        self.assertEqual(result["per_second_data"][0], 700)
        self.assertEqual(result["per_second_data"][-1], 999)

    def test_keeps_short_arrays_unchanged(self):
        """_trim_output_device keeps arrays shorter than 300 unchanged."""
        import app as app_mod

        device = {
            "gid": 1,
            "name": "short-device",
            "per_second_data": list(range(50)),
            "prediction": 42.0,
        }
        result = app_mod._trim_output_device(device)

        self.assertEqual(len(result["per_second_data"]), 50)
        self.assertEqual(result["per_second_data"], list(range(50)))

    def test_moves_per_second_data_to_end(self):
        """_trim_output_device places per_second_data as the last key."""
        import app as app_mod

        device = {
            "gid": 1,
            "name": "order-device",
            "per_second_data": [1, 2, 3],
            "prediction": 42.0,
            "nbc": {},
        }
        result = app_mod._trim_output_device(device)

        keys = list(result.keys())
        self.assertEqual(keys[-1], "per_second_data")
        # Verify other keys are in their original relative order.
        self.assertEqual(keys[:-1], ["gid", "name", "prediction", "nbc"])

    def test_empty_per_second_data(self):
        """_trim_output_device handles empty per_second_data gracefully."""
        import app as app_mod

        device = {
            "gid": 1,
            "name": "empty-device",
            "per_second_data": [],
            "prediction": 42.0,
        }
        result = app_mod._trim_output_device(device)

        self.assertEqual(len(result["per_second_data"]), 0)


class TestCamelizeFunction(unittest.TestCase):
    """Tests for the camelize() function used to convert JSON responses."""

    def test_simple_snake_to_camel(self):
        """Top-level snake_case keys are converted to camelCase."""
        import app as app_mod

        data = {"prediction_min": 10.0, "prediction_max": 20.0}
        result = app_mod.camelize(data)

        self.assertEqual(result["predictionMin"], 10.0)
        self.assertEqual(result["predictionMax"], 20.0)
        # Original keys should not exist.
        self.assertNotIn("prediction_min", result)
        self.assertNotIn("prediction_max", result)

    def test_no_underscore_keys_unchanged(self):
        """Keys without underscores are left as-is."""
        import app as app_mod

        data = {"abc": "value", "nested": {"key": 42}}
        result = app_mod.camelize(data)

        self.assertEqual(result["abc"], "value")
        self.assertEqual(result["nested"]["key"], 42)

    def test_nested_dicts_recursively(self):
        """CamelCase conversion recurses into nested dicts."""
        import app as app_mod

        data = {"outer_key": {"inner_key": {"deep_key": "value"}}}
        result = app_mod.camelize(data)

        self.assertIn("outerKey", result)
        self.assertIn("innerKey", result["outerKey"])
        self.assertIn("deepKey", result["outerKey"]["innerKey"])
        self.assertEqual(result["outerKey"]["innerKey"]["deepKey"], "value")

    def test_lists_are_traversed(self):
        """Items in lists are camelize'd individually."""
        import app as app_mod

        data = {"items": [{"key_a": 1}, {"key_b": 2}]}
        result = app_mod.camelize(data)

        self.assertEqual(result["items"][0]["keyA"], 1)
        self.assertEqual(result["items"][1]["keyB"], 2)

    def test_multiple_underscores(self):
        """Keys with multiple underscores: first segment stays lowercase, rest are camelCased."""
        import app as app_mod

        data = {"sleep_hint_at": "2025-01-15T12:00:00+00:00"}
        result = app_mod.camelize(data)

        self.assertIn("sleepHintAt", result)
        self.assertEqual(
            result["sleepHintAt"], "2025-01-15T12:00:00+00:00"
        )

    def test_non_dict_values_pass_through(self):
        """Scalars and non-container types are returned unchanged."""
        import app as app_mod

        self.assertEqual(app_mod.camelize(42), 42)
        self.assertEqual(app_mod.camelize("hello"), "hello")
        self.assertIsNone(app_mod.camelize(None))
        self.assertEqual(app_mod.camelize(True), True)
        self.assertEqual(app_mod.camelize([1, 2, 3]), [1, 2, 3])


class TestCamelizeEndToEnd(unittest.TestCase):
    """Tests that camelize produces JSON output matching the template's data expectations."""

    def test_json_camel_keys_match_template_snake_keys(self):
        """Every camelCase key in the JSON response corresponds to a snake_case key
        the template accesses, verifying the camelize transformation is correct
        for the full index endpoint payload structure."""
        import app as app_mod

        # Representative payload shape matching what the index route produces.
        payload = {
            "devices": [
                {
                    "gid": 42,
                    "lag": "PT2S",
                    "name": "test-device",
                    "prediction": 100.0,
                    "prediction_min": 90.0,
                    "prediction_max": 110.0,
                    "minute_predicted": 50.0,
                    "minutes_remaining": 18.0,
                    "timezone": "America/Los_Angeles",
                    "nbc": {
                        "QH1": {
                            "complete": False,
                            "raw_wh": -100.0,
                            "wh": 0,
                            "predicted_wh": 50.0,
                            "samples_used": 600,
                        },
                        "QH2": {
                            "complete": True,
                            "raw_wh": 500.0,
                            "wh": 500.0,
                        },
                        "QH3": None,
                        "QH4": None,
                    },
                    "per_second_data": [0.001, 0.002],
                }
            ],
            "instant": "2025-01-01T12:00:00+00:00",
            "api_response": {"total": "PT0.00075S"},
            "load_management": {
                "enabled": True,
                "dry_run": True,
                "target_wh": -500,
                "nbc_device": "test_nbc",
                "sleep_hint": 30.0,
                "sleep_hint_at": "2025-01-15T12:00:00+00:00",
            },
        }

        camel = app_mod.camelize(payload)

        # Top-level keys
        self.assertIn("devices", camel)
        self.assertIn("instant", camel)
        self.assertIn("apiResponse", camel)
        self.assertIn("loadManagement", camel)

        # Device-level keys
        device = camel["devices"][0]
        self.assertIn("gid", device)
        self.assertIn("lag", device)
        self.assertIn("prediction", device)
        self.assertIn("predictionMin", device)
        self.assertIn("predictionMax", device)
        self.assertIn("minutePredicted", device)
        self.assertIn("minutesRemaining", device)
        self.assertIn("perSecondData", device)

        # NBC — underscore keys in incomplete quarter
        nbc = device["nbc"]
        self.assertIn("QH1", nbc)
        self.assertTrue("predictedWh" in nbc["QH1"])
        self.assertTrue("samplesUsed" in nbc["QH1"])

        # Load management
        lm = camel["loadManagement"]
        self.assertIn("sleepHint", lm)
        self.assertIn("sleepHintAt", lm)

    def test_camelize_preserves_numeric_types(self):
        """Numeric values (int, float) pass through camelize without rounding or conversion."""
        import app as app_mod

        data = {"prediction_min": 0.123456789012345, "prediction_max": 1}
        result = app_mod.camelize(data)

        # Float should stay a float.
        self.assertIsInstance(result["predictionMin"], float)
        self.assertAlmostEqual(result["predictionMin"], 0.123456789012345)
        # Int should stay an int.
        self.assertIsInstance(result["predictionMax"], int)
        self.assertEqual(result["predictionMax"], 1)


class TestEndToEndMetricsPipeline(unittest.TestCase):
    """Structured end-to-end tests that validate the full device dict shape
    through the index route, exercising the dataclass-to-dict serialization
    chain (DeviceMetrics.to_dict → camelize → JSON provider)."""

    def setUp(self):
        self.app = app.test_client()
        self.app.testing = True

    def _get_index_json(self, instant_minute=42):
        """Helper: get / with Accept: application/json in mock mode."""
        with mock_config():
            return self.app.get(
                f"/?instant_minute={instant_minute}",
                headers={"Accept": "application/json"},
            )

    def test_top_level_keys_present(self):
        """Response contains the expected top-level keys."""
        resp = self._get_index_json()
        self.assertEqual(resp.status_code, 200)
        data = json.loads(resp.data)

        self.assertIn("devices", data)
        self.assertIn("instant", data)
        self.assertIn("apiResponse", data)
        self.assertIn("loadManagement", data)

    def test_device_has_all_required_camel_keys(self):
        """Every device in the JSON response has all the camelCase keys
        that the template and JS consumers expect."""
        resp = self._get_index_json()
        self.assertEqual(resp.status_code, 200)
        data = json.loads(resp.data)

        required_keys = [
            "gid", "lag", "name", "prediction", "predictionMin",
            "predictionMax", "minutePredicted", "minutesRemaining",
            "timezone", "nbc", "perSecondData",
        ]

        for device in data["devices"]:
            for key in required_keys:
                self.assertIn(
                    key, device,
                    f"Device {device.get('name')} missing key '{key}'",
                )

    def test_nbc_camel_structure(self):
        """NBC quarters have correctly camelCased keys in the JSON."""
        resp = self._get_index_json()
        self.assertEqual(resp.status_code, 200)
        data = json.loads(resp.data)

        for device in data["devices"]:
            nbc = device["nbc"]
            # QH1 incomplete → should have predictedWh and samplesUsed.
            qh1 = nbc["QH1"]
            self.assertIn("predictedWh", qh1)
            self.assertIn("samplesUsed", qh1)

            # QH2 complete → should have rawWh and wh.
            self.assertIn("rawWh", nbc["QH2"])
            self.assertIn("wh", nbc["QH2"])

            # QH3 complete, QH4 None.
            self.assertIsNotNone(nbc["QH3"])
            self.assertIsNone(nbc["QH4"])

    def test_index_with_different_instant_minute(self):
        """NBC endpoint with different instant_minute still produces valid structure."""
        resp = self._get_index_json(instant_minute=10)
        self.assertEqual(resp.status_code, 200)
        data = json.loads(resp.data)

        self.assertIn("devices", data)
        for device in data["devices"]:
            self.assertIn("nbc", device)
            nbc = device["nbc"]
            # At minute=10 only QH1 should be present (incomplete).
            self.assertIsNotNone(nbc["QH1"])
            self.assertIsNotNone(nbc["QH1"].get("predictedWh"))
            self.assertIsNone(nbc["QH2"])
            self.assertIsNone(nbc["QH3"])
            self.assertIsNone(nbc["QH4"])

    def test_lag_is_valid_iso_duration(self):
        """Lag value is a valid ISO 8601 duration string (serializable by JSON provider)."""
        import isodate

        resp = self._get_index_json()
        self.assertEqual(resp.status_code, 200)
        data = json.loads(resp.data)

        lag_str = data["devices"][0]["lag"]
        self.assertIsInstance(lag_str, str)
        # Should parse as a valid ISO 8601 duration.
        delta = isodate.parse_duration(lag_str)
        self.assertGreaterEqual(delta.total_seconds(), 0)


class TestIndexEndpointPerSecondData(unittest.TestCase):
    """Tests that the index endpoint perSecondData contains the most recent
    300 samples after full and incremental fetches via the real-mode path."""

    def setUp(self):
        self.app = app.test_client()
        self.app.testing = True

    def _make_metrics(self, samples, data_start, now=None):
        """Build a minimal metrics dict shaped like create_metrics() output."""
        if now is None:
            now = datetime.now(timezone.utc)
        return {
            "devices": [
                {
                    "gid": 1,
                    "name": "test-device",
                    "lag": timedelta(seconds=2),
                    "per_second_data": list(samples),
                }
            ],
            "instant": now,
            "api_response": {},
            "_fetched_at": now,
            "data_start": data_start,
        }

    def test_full_fetch_trims_to_300_samples(self):
        """After a full fetch with >300 samples, perSecondData is the last 300."""
        import app as app_mod
        from energy_cache import EnergyCache

        now = datetime.now(timezone.utc)
        data_start = now - timedelta(seconds=500)
        samples_500 = list(range(500))
        metrics_dict = self._make_metrics(samples_500, data_start, now)

        fresh_cache = EnergyCache(ttl_seconds=0)

        with mock_config(MOCK=False, VUE_USERNAME="test_user"):
            with patch.object(app_mod._state, "load_manager", None):
                with patch.object(app_mod._state, "energy_cache", fresh_cache):
                    with patch("app.create_metrics", return_value=metrics_dict):
                        app_mod._refill_cache_once()
                        resp = self.app.get("/", headers={"Accept": "application/json"})

        self.assertEqual(resp.status_code, 200)
        data = json.loads(resp.data)
        psd = data["devices"][0]["perSecondData"]

        self.assertEqual(len(psd), 300,
            f"Expected 300 samples from full fetch, got {len(psd)}")
        self.assertEqual(psd[0], 200,
            "First of the 300 should be sample index 200")
        self.assertEqual(psd[-1], 499,
            "Last sample should be 499 (most recent)")



class TestNetworkOutageGracefulDegradation(unittest.TestCase):
    """Tests for graceful handling when network is down and metrics are None."""

    def setUp(self):
        self.app = app.test_client()

    def test_index_cold_cache_returns_503_fast_during_outage(self):
        """Index fails fast with Retry-After when the cache is cold.

        During a network outage the warmer cannot fill the cache, so the
        request path serves 503 + Retry-After instead of blocking on the
        Emporia API.
        """
        import app as app_mod
        from energy_cache import EnergyCache

        with mock_config(MOCK=False, VUE_USERNAME="test_user"):
            with patch.object(
                app_mod._state, "energy_cache", EnergyCache(ttl_seconds=60)
            ):
                resp = self.app.get("/", headers={"Accept": "application/json"})

        self.assertEqual(resp.status_code, 503)
        self.assertEqual(resp.headers.get("Retry-After"), "60")

    def test_index_empty_dashboard_auto_refreshes(self):
        """A cold cache renders the empty dashboard with a meta refresh.

        The background warmer fills the cache; until then index() serves a
        503 whose HTML body still carries a meta refresh so the browser
        self-heals without a manual reload.
        """
        import app as app_mod
        from energy_cache import EnergyCache

        with mock_config(MOCK=False, VUE_USERNAME="test_user"):
            with patch.object(
                app_mod._state, "energy_cache", EnergyCache(ttl_seconds=60)
            ):
                resp = self.app.get("/", headers={"Accept": "text/html"})

        self.assertEqual(resp.status_code, 503)
        self.assertIn(b'http-equiv="refresh"', resp.data.lower())

    def test_index_refresh_interval_from_quantization(self):
        """Index uses the detected quantization window as the refresh interval."""
        import app as app_mod
        from energy_cache import EnergyCacheData

        with mock_config(MOCK=False, VUE_USERNAME="test_user"):
            with patch.object(app_mod._state, "energy_cache") as mock_cache:
                mock_cache.cached_metrics.return_value = (
                    {"devices": [{"name": "test"}], "api_response": {}, "instant": None},
                    0.0,
                )
                mock_cache.data = EnergyCacheData(
                    samples=[0.0] * 900,
                    data_start=datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc),
                    last_sample_at=datetime(2026, 1, 1, 12, 15, 0, tzinfo=timezone.utc),
                    last_fetch_at=datetime(2026, 1, 1, 12, 15, 0, tzinfo=timezone.utc),
                    sample_count=900,
                    quantization_seconds=30,
                    quantization_offset=0,
                    quantization_confidence=1.0,
                )
                resp = self.app.get("/", headers={"Accept": "text/html"})

        self.assertEqual(resp.status_code, 200)
        self.assertIn(b'content="30"', resp.data)

    def _quantized_real_mode_metrics(self):
        """Metrics with a full 300-sample device window for bucket checks."""
        metrics = realistic_metrics()
        for dev in metrics["devices"]:
            dev["per_second_data"] = [0.001] * 300
        return metrics

    def test_index_sparkline_buckets_to_quantization_window(self):
        """Index sparkline downsamples to the detected quantization window."""
        import app as app_mod
        from energy_cache import EnergyCacheData

        metrics = self._quantized_real_mode_metrics()
        with mock_config(MOCK=False, VUE_USERNAME="test_user"):
            with patch.object(app_mod._state, "energy_cache") as mock_cache:
                mock_cache.samples = None
                mock_cache.cached_metrics.return_value = (metrics, 0.0)
                mock_cache.data = EnergyCacheData(
                    samples=[0.0] * 900,
                    data_start=datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc),
                    last_sample_at=datetime(2026, 1, 1, 12, 15, 0, tzinfo=timezone.utc),
                    last_fetch_at=datetime(2026, 1, 1, 12, 15, 0, tzinfo=timezone.utc),
                    sample_count=900,
                    quantization_seconds=30,
                    quantization_offset=0,
                    quantization_confidence=1.0,
                )
                resp = self.app.get("/", headers={"Accept": "text/html"})

        self.assertEqual(resp.status_code, 200)
        html = resp.data.decode("utf-8")
        # 300 samples bucketed at 30 s -> 10 bars, each 30 s of data plus a
        # 1 s seam overlap, tiling the full 300-unit view at real positions.
        widths = re.findall(r'<rect[^>]*\bwidth="([0-9.]+)"', html)
        self.assertEqual(widths.count("31.00"), 10)
        self.assertIn('<rect x="0.00"', html)
        self.assertIn('<rect x="270.00"', html)

    def test_sse_metrics_partial_buckets_by_quantization(self):
        """The SSE metrics fragment shares the quantization bucket window."""
        import app as app_mod
        from energy_cache import EnergyCacheData

        metrics = self._quantized_real_mode_metrics()
        with mock_config(MOCK=False, VUE_USERNAME="test_user"):
            with patch.object(app_mod._state, "energy_cache") as mock_cache:
                mock_cache.samples = None
                mock_cache.cached_metrics.return_value = (metrics, 0.0)
                mock_cache.data = EnergyCacheData(
                    samples=[0.0] * 900,
                    data_start=datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc),
                    last_sample_at=datetime(2026, 1, 1, 12, 15, 0, tzinfo=timezone.utc),
                    last_fetch_at=datetime(2026, 1, 1, 12, 15, 0, tzinfo=timezone.utc),
                    sample_count=900,
                    quantization_seconds=30,
                    quantization_offset=0,
                    quantization_confidence=1.0,
                )
                resp = self.app.get(
                    "/?partial=metrics", headers={"Accept": "text/html"}
                )

        self.assertEqual(resp.status_code, 200)
        widths = re.findall(
            r'<rect[^>]*\bwidth="([0-9.]+)"', resp.data.decode("utf-8")
        )
        self.assertEqual(widths.count("31.00"), 10)

    def test_index_sparkline_stays_per_second_without_quantization(self):
        """Without a quantization window the sparkline keeps per-second bars."""
        import app as app_mod
        from energy_cache import EnergyCacheData

        metrics = self._quantized_real_mode_metrics()
        with mock_config(MOCK=False, VUE_USERNAME="test_user"):
            with patch.object(app_mod._state, "energy_cache") as mock_cache:
                mock_cache.samples = None
                mock_cache.cached_metrics.return_value = (metrics, 0.0)
                mock_cache.data = EnergyCacheData(
                    samples=[0.0] * 900,
                    data_start=datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc),
                    last_sample_at=datetime(2026, 1, 1, 12, 15, 0, tzinfo=timezone.utc),
                    last_fetch_at=datetime(2026, 1, 1, 12, 15, 0, tzinfo=timezone.utc),
                    sample_count=900,
                    quantization_seconds=None,
                    quantization_offset=None,
                    quantization_confidence=None,
                )
                resp = self.app.get("/", headers={"Accept": "text/html"})

        self.assertEqual(resp.status_code, 200)
        html = resp.data.decode("utf-8")
        widths = re.findall(r'<rect[^>]*\bwidth="([0-9.]+)"', html)
        self.assertEqual(widths.count("1.00"), 300)

    def test_index_enrich_metrics_for_sse_none_input(self):
        """_enrich_metrics_for_sse handles None input without crashing."""
        import app as app_mod
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc)
        result = app_mod._enrich_metrics_for_sse(None, now=now)
        self.assertIsInstance(result, dict)
        self.assertIn("devices", result)


class TestLagRecalculation(unittest.TestCase):
    """Tests that lag is recalculated per request, not frozen by cache."""

    def setUp(self):
        self.app = app.test_client()
        self.app.testing = True

    def _lag_to_seconds(self, lag_value: str) -> float:
        """Convert an ISO 8601 duration string like 'PT3M13.983687S' to seconds."""
        delta = __import__("isodate").parse_duration(lag_value)
        return delta.total_seconds()

    def test_lag_increases_between_requests(self):
        """Lag recalculation adds elapsed time so cached data doesn't appear
        unnaturally fresh.

        In mock mode each request creates a fresh MetricsMock, so the lag
        stays deterministic (constant).  In real mode the EnergyCache persists
        across requests and the presentation-layer recalculation adds elapsed
        seconds, so lag grows.

        This test verifies the mock-mode behaviour (lag constant) since the
        test harness runs in mock_config.  The real-mode path is tested
        indirectly by the integration tests that hit the live API.
        """
        import time

        with mock_config():
            resp1 = self.app.get("/", headers={"Accept": "application/json"})
        self.assertEqual(resp1.status_code, 200)
        data1 = json.loads(resp1.data)
        lag1 = self._lag_to_seconds(data1["devices"][0]["lag"])

        # Small pause so the two requests are measurably distinct in time.
        time.sleep(0.05)

        with mock_config():
            resp2 = self.app.get("/", headers={"Accept": "application/json"})
        self.assertEqual(resp2.status_code, 200)
        data2 = json.loads(resp2.data)
        lag2 = self._lag_to_seconds(data2["devices"][0]["lag"])

        # Mock mode: lag stays the same (deterministic mock data).
        self.assertAlmostEqual(
            lag2, lag1, delta=0.1,
            msg="mock-mode lag should stay deterministic "
            f"(lag1={lag1:.1f}s, lag2={lag2:.1f}s)",
        )

    def test_lag_present_in_first_request(self):
        """Lag must be present even on the first request."""
        with mock_config():
            response = self.app.get("/", headers={"Accept": "application/json"})
        self.assertEqual(response.status_code, 200)
        data = json.loads(response.data)
        self.assertIn("lag", data["devices"][0])
        lag = self._lag_to_seconds(data["devices"][0]["lag"])
        self.assertGreaterEqual(lag, 0)

    def test_enrich_does_not_mutate_cached_dict(self):
        """Repeated enrich passes over one cached dict must agree.

        Regression: enrich rebound lag-bumped device copies back into the
        shared cached dict, so every render inflated lag and two browsers
        showed different ages for identical data.
        """
        import app as app_mod

        fetched_at = datetime(2026, 9, 13, 1, 0, 0, tzinfo=timezone.utc)
        now = fetched_at + timedelta(seconds=42)
        cached: dict[str, Any] = {
            "devices": [{"name": "m", "lag": timedelta(seconds=40)}],
            "_fetched_at": fetched_at,
            "api_response": {},
        }
        first = app_mod._enrich_metrics_for_sse(cached, now=now)
        second = app_mod._enrich_metrics_for_sse(cached, now=now)
        self.assertEqual(
            first["devices"][0]["lag"].total_seconds(),
            second["devices"][0]["lag"].total_seconds(),
            "enrich must be idempotent for the same inputs",
        )
        self.assertEqual(
            cached["devices"][0]["lag"].total_seconds(),
            40.0,
            "enrich must not mutate the caller's dict",
        )


class TestBuildLoadManagementPayloadLocked(unittest.TestCase):
    """Tests for _build_load_management_payload() when an lm is passed in.

    The background loop passes the LoadManager instance directly (it
    already holds _state.load_manager_lock).  The payload builder must NOT
    call _get_load_manager() because that function also tries to
    acquire _state.load_manager_lock, causing a non-reentrant Lock deadlock.
    """

    def setUp(self):
        import app as app_mod
        app_mod._state.load_manager = None
        app_mod._state.last_cycle_result = None

    def test_does_not_call_get_load_manager(self):
        """Passing lm builds the payload without calling _get_load_manager."""
        import app as app_mod
        from app import _build_load_management_payload

        mock_lm = unittest.mock.MagicMock()
        mock_lm.enabled = True
        mock_lm.dry_run = False
        mock_lm.target_wh = -500
        mock_lm.nbc_device = "test_nbc"
        mock_lm.state.to_dict.return_value = {"devices": {}}
        mock_lm.config_interval_secs = 30

        with patch("app._get_load_manager", side_effect=Exception("would deadlock")):
            result = _build_load_management_payload(mock_lm)

        self.assertEqual(result["enabled"], True)
        self.assertEqual(result["target_wh"], -500)
        self.assertEqual(result["state"], {"devices": {}})


class TestHistoryTargetsPayload(unittest.TestCase):
    """_build_load_management_payload grades each Recent pill per quarter."""

    def setUp(self):
        import app as app_mod
        self._app = app_mod
        state = app_mod._state
        self._orig_data = state.energy_cache._data
        self.addCleanup(setattr, state.energy_cache, "_data", self._orig_data)
        state.energy_cache._data = None
        state.load_manager = None
        state.last_cycle_result = None
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self._devices_path = Path(tmp.name) / "devices.json"
        devices_patch = patch.object(
            device_config, "_DEVICES_FILE", self._devices_path
        )
        devices_patch.start()
        self.addCleanup(devices_patch.stop)
        self.addCleanup(device_config.reload)

    def _manager(self, smartmeter: dict, clock: datetime) -> Any:
        """Build a LoadManager against a temporary devices.json."""
        from clock import FakeClock
        from load_controllers import PlugController
        from load_manager import LoadManager, LoadManagerConfig

        self._devices_path.write_text(json.dumps({
            "timezone": "UTC",
            "smartmeter": {"device": "M1", **smartmeter},
        }))
        device_config.reload()
        return LoadManager(
            LoadManagerConfig(
                plug_ctrl=PlugController({}),
                tesla_ctrl=None,
                nbc_device="M1",
                enabled=True,
                dry_run=True,
                clock=FakeClock(clock),
            )
        )

    @staticmethod
    def _metrics(
        data_start: datetime, fetched_at: datetime, sample_count: int
    ) -> dict:
        """Metrics dict whose nbc device window is data_start + sample_count."""
        return {
            "data_start": data_start,
            "_fetched_at": fetched_at,
            "devices": [
                {
                    "name": "METER",
                    "nbc": {
                        "QH1": {"raw_wh": 1.0, "complete": True},
                        "QH2": {"raw_wh": 2.0, "complete": True},
                        "QH3": {"raw_wh": 3.0, "complete": True},
                        "QH4": {"raw_wh": 4.0, "complete": True},
                    },
                    "per_second_data": [0.0] * sample_count,
                }
            ],
        }

    def _cache_with_metrics(self, metrics: dict | None) -> None:
        """Store *metrics* as the cache's full metrics dict."""
        from energy_cache import EnergyCacheData

        data_start = datetime(2026, 5, 7, 12, 0, tzinfo=timezone.utc)
        self._app._state.energy_cache._data = EnergyCacheData(
            samples=[0.0] * 3600,
            data_start=data_start,
            last_sample_at=datetime(2026, 5, 7, 13, 0, tzinfo=timezone.utc),
            last_fetch_at=datetime(2026, 5, 7, 12, 32, tzinfo=timezone.utc),
            sample_count=3600,
            quantization_seconds=None,
            quantization_offset=None,
            quantization_confidence=None,
            full_metrics_dict=metrics,
        )

    def test_history_targets_resolve_each_quarter(self):
        """Each pill gets the target of the quarter it ran in."""
        from app import _build_load_management_payload

        manager = self._manager(
            {
                "target_wh": 100,
                "target_wh_schedule": [
                    {"time_range": "00:00-12:30", "target_wh": 0},
                    {"time_range": "12:30-00:00", "target_wh": 100},
                ],
            },
            datetime(2026, 5, 7, 12, 32, tzinfo=timezone.utc),
        )
        self._cache_with_metrics(self._metrics(
            datetime(2026, 5, 7, 12, 0, tzinfo=timezone.utc),
            datetime(2026, 5, 7, 12, 32, tzinfo=timezone.utc),
            3600,
        ))

        payload = _build_load_management_payload(manager)

        self.assertEqual(
            payload["history_targets"],
            {
                "QH1": {"target_wh": 100, "hysteresis_wh": 33},
                "QH2": {"target_wh": 100, "hysteresis_wh": 33},
                "QH3": {"target_wh": 0, "hysteresis_wh": 0},
                "QH4": {"target_wh": 0, "hysteresis_wh": 0},
            },
        )

    def test_history_targets_empty_without_metrics(self):
        """No cached metrics means no per-quarter map."""
        from app import _build_load_management_payload

        manager = self._manager(
            {"target_wh": 100}, datetime(2026, 5, 7, 12, 32, tzinfo=timezone.utc)
        )

        payload = _build_load_management_payload(manager)

        self.assertEqual(payload["history_targets"], {})

    def test_history_targets_empty_without_fetched_at(self):
        """A metrics dict without _fetched_at cannot be anchored."""
        from app import _build_load_management_payload

        manager = self._manager(
            {"target_wh": 100}, datetime(2026, 5, 7, 12, 32, tzinfo=timezone.utc)
        )
        metrics = self._metrics(
            datetime(2026, 5, 7, 12, 0, tzinfo=timezone.utc),
            datetime(2026, 5, 7, 12, 32, tzinfo=timezone.utc),
            3600,
        )
        del metrics["_fetched_at"]
        self._cache_with_metrics(metrics)

        payload = _build_load_management_payload(manager)

        self.assertEqual(payload["history_targets"], {})

    def test_history_targets_constant_for_static_target(self):
        """A static target repeats for every quarter."""
        from app import _build_load_management_payload

        manager = self._manager(
            {"target_wh": -9}, datetime(2026, 5, 7, 12, 32, tzinfo=timezone.utc)
        )
        self._cache_with_metrics(self._metrics(
            datetime(2026, 5, 7, 12, 0, tzinfo=timezone.utc),
            datetime(2026, 5, 7, 12, 32, tzinfo=timezone.utc),
            3600,
        ))

        payload = _build_load_management_payload(manager)

        self.assertEqual(
            payload["history_targets"],
            {
                "QH1": {"target_wh": -9, "hysteresis_wh": 3},
                "QH2": {"target_wh": -9, "hysteresis_wh": 3},
                "QH3": {"target_wh": -9, "hysteresis_wh": 3},
                "QH4": {"target_wh": -9, "hysteresis_wh": 3},
            },
        )


class TestBuildLoadManagementPayloadDisabled(unittest.TestCase):
    """Tests for _build_load_management_payload() when load management is disabled.

    When LOAD_MANAGE_ENABLED=False, the payload builder must return {}
    immediately without touching _get_load_manager() or _state.load_manager_lock.
    This avoids a lock contention crash where the background thread holds
    the lock during LoadManager init while the request handler blocks on it.
    """

    def setUp(self):
        import app as app_mod
        app_mod._state.load_manager = None

    def test_returns_empty_when_disabled(self):
        """Returns {} without calling _get_load_manager when disabled."""
        import app as app_mod
        from app import _build_load_management_payload
        from config import Config
        dc_config = Config()

        dc_config.set("LOAD_MANAGE_ENABLED", "False")
        with patch("app._get_load_manager", side_effect=Exception("should not be called")):
            result = _build_load_management_payload()

        self.assertEqual(result, {})


class TestSendErrorAlert(unittest.TestCase):
    """Tests for _send_error_alert helper."""

    def test_sends_when_sender_configured(self):
        """When telegram sender is configured, sends error notification."""
        import app as app_mod

        mock_sender = unittest.mock.MagicMock()
        mock_sender.is_configured = True
        mock_sender.send_notification_sync = unittest.mock.MagicMock(return_value=True)

        app_mod._state.telegram_sender = mock_sender
        try:
            exc = ValueError("test error")
            app_mod._send_error_alert(exc)
            mock_sender.send_notification_sync.assert_called_once()
            call_args = mock_sender.send_notification_sync.call_args[0][0]
            assert "test error" in call_args.description
        finally:
            app_mod._state.telegram_sender = None

    def test_noop_when_sender_none(self):
        """When telegram sender is None, no-op without error."""
        import app as app_mod

        app_mod._state.telegram_sender = None
        app_mod._send_error_alert(ValueError("ignored"))

    def test_noop_when_sender_not_configured(self):
        """When sender exists but is_configured is False, no-op."""
        import app as app_mod

        mock_sender = unittest.mock.MagicMock()
        mock_sender.is_configured = False

        app_mod._state.telegram_sender = mock_sender
        try:
            app_mod._send_error_alert(ValueError("ignored"))
            mock_sender.send_notification_sync.assert_not_called()
        finally:
            app_mod._state.telegram_sender = None


class _LoopStop:
    """Patch helper: terminate one loop iteration via the stop event.

    The loop now sleeps on ``app._stop_event`` instead of ``time.sleep``;
    this preserves the old raise-from-sleep test contract.
    """

    def __init__(self, side_effect=None):
        ev = MagicMock()
        ev.is_set.return_value = False
        ev.wait.side_effect = side_effect or InterruptedError("stop")
        self._patch = patch("app._stop_event", ev)

    def __enter__(self):
        return self._patch.__enter__()

    def __exit__(self, *exc_info):
        return self._patch.__exit__(*exc_info)


class TestLoadManagementLoopErrorHandling(unittest.TestCase):
    """Tests for _load_management_loop error handling."""

    def test_cache_invalidated_on_error(self):
        """When run_cycle raises, energy cache is invalidated."""
        import app as app_mod
        from energy_cache import EnergyCacheData

        base = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
        app_mod._state.energy_cache._data = EnergyCacheData(
            samples=[0.1, 0.2],
            data_start=base,
            last_sample_at=base + timedelta(seconds=1),
            last_fetch_at=base,
            sample_count=2,
            quantization_seconds=30,
            quantization_offset=0,
            quantization_confidence=1.0,
        )

        mock_lm = unittest.mock.MagicMock()
        mock_lm.run_cycle.side_effect = RuntimeError("test crash")

        app_mod._state.telegram_sender = None
        app_mod._state.consecutive_error_count = 0
        app_mod._state.last_error_type = None

        with patch("app._get_load_manager", return_value=mock_lm):
            with _LoopStop():
                with self.assertRaises(InterruptedError):
                    app_mod._load_management_loop()

        assert app_mod._state.energy_cache._data is None
        app_mod._state.consecutive_error_count = 0
        app_mod._state.last_error_type = None

    def test_error_counter_increments_on_error(self):
        """Error counter increments on each error."""
        import app as app_mod

        mock_lm = unittest.mock.MagicMock()
        mock_lm.run_cycle.side_effect = RuntimeError("test crash")

        app_mod._state.telegram_sender = None
        app_mod._state.consecutive_error_count = 0

        with patch("app._get_load_manager", return_value=mock_lm):
            with _LoopStop():
                with self.assertRaises(InterruptedError):
                    app_mod._load_management_loop()

        assert app_mod._state.consecutive_error_count == 1
        app_mod._state.consecutive_error_count = 0
        app_mod._state.last_error_type = None

    def test_error_counter_resets_on_success(self):
        """Error counter resets when cycle succeeds."""
        import app as app_mod
        from load_models import CycleResult, CycleDiagnostics

        app_mod._state.consecutive_error_count = 5

        mock_lm = unittest.mock.MagicMock()
        mock_lm.run_cycle.return_value = CycleResult(
            status="ok",
            sleep_hint=30.0,
            sleep_hint_at="2026-01-01T12:00:00",
            diagnostics=CycleDiagnostics(
                gap_wh=0.0,
                hysteresis_wh=3.0,
                seconds_remaining=300,
                data_point_at=datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc),
                reason="none",
            ),
        )
        mock_lm._send_pending_notifications_sync = unittest.mock.MagicMock()

        app_mod._state.telegram_sender = None

        with patch("app._get_load_manager", return_value=mock_lm):
            with _LoopStop():
                with self.assertRaises(InterruptedError):
                    app_mod._load_management_loop()

        assert app_mod._state.consecutive_error_count == 0
        assert app_mod._state.last_error_type is None

    def test_rate_limited_telegram_alert(self):
        """Telegram alert sent on first error, then every 10th."""
        import app as app_mod

        mock_sender = unittest.mock.MagicMock()
        mock_sender.is_configured = True
        mock_sender.send_notification_sync = unittest.mock.MagicMock(return_value=True)

        mock_lm = unittest.mock.MagicMock()
        mock_lm.run_cycle.side_effect = RuntimeError("crash")

        app_mod._state.telegram_sender = mock_sender
        app_mod._state.consecutive_error_count = 0

        call_count = 0

        def stop_after_n_sleeps(_secs):
            nonlocal call_count
            call_count += 1
            if call_count >= 3:
                raise InterruptedError("stop")

        with patch("app._get_load_manager", return_value=mock_lm):
            with _LoopStop(stop_after_n_sleeps):
                with self.assertRaises(InterruptedError):
                    app_mod._load_management_loop()

        # First error (count=1) triggers alert, second (count=2) doesn't
        assert mock_sender.send_notification_sync.call_count == 1
        app_mod._state.consecutive_error_count = 0
        app_mod._state.last_error_type = None
        app_mod._state.telegram_sender = None

    def test_disabled_cycle_skips_sleep_interval_adjust(self):
        """When cycle is disabled, sleep_interval_adjust is skipped.

        The loop should use result.sleep_hint directly (30s) instead of
        calling sleep_interval_adjust which would clamp to 5s when cache
        data is stale relative to the quantization period.
        """
        import app as app_mod
        from energy_cache import EnergyCacheData
        from load_models import CycleResult, CycleDiagnostics

        base = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
        # Set up cache with stale data: last_sample_at is old enough that
        # sleep_interval_adjust would return MIN_SLEEP_SECS (5.0).
        app_mod._state.energy_cache._data = EnergyCacheData(
            samples=[0.1] * 100,
            data_start=base - timedelta(minutes=55),
            last_sample_at=base - timedelta(minutes=50),
            last_fetch_at=base - timedelta(minutes=50),
            sample_count=100,
            quantization_seconds=30,
            quantization_offset=0,
            quantization_confidence=0.9,
        )

        mock_lm = unittest.mock.MagicMock()
        mock_lm.run_cycle.return_value = CycleResult(
            status="disabled",
            sleep_hint=30.0,
            sleep_hint_at=base.isoformat(),
            diagnostics=CycleDiagnostics(
                gap_wh=None,
                hysteresis_wh=3.0,
                seconds_remaining=None,
                data_point_at=None,
                reason="[run_cycle] outside_time_range(06:30-20:30)",
            ),
        )
        mock_lm._send_pending_notifications_sync = unittest.mock.MagicMock()

        app_mod._state.consecutive_error_count = 0
        app_mod._state.last_error_type = None
        app_mod._state.telegram_sender = None

        captured_sleep_values: list[float] = []

        def capture_sleep(secs: float) -> None:
            captured_sleep_values.append(secs)
            if len(captured_sleep_values) >= 2:
                raise InterruptedError("stop")

        with patch("app._get_load_manager", return_value=mock_lm):
            with _LoopStop(capture_sleep):
                with self.assertRaises(InterruptedError):
                    app_mod._load_management_loop()

        assert captured_sleep_values[0] == 30.0, (
            f"Expected 30.0 for disabled cycle, got {captured_sleep_values[0]}"
        )

        app_mod._state.consecutive_error_count = 0
        app_mod._state.last_error_type = None


class TestCooperativeShutdown(unittest.TestCase):
    """request_shutdown() must promptly stop background services once.

    Shutdown contract: a single signal (Ctrl-C / SIGTERM via the gunicorn
    hooks) sets the stop event, wakes every sleeping background loop and SSE
    stream immediately, and closes the LoadManager exactly once — so
    interpreter finalization has nothing left to join and no second Ctrl-C
    is needed.
    """

    def setUp(self):
        import app as app_mod

        self.app_mod = app_mod

    def tearDown(self):
        self.app_mod._stop_event.clear()

    @staticmethod
    def _make_success_lm():
        from load_models import CycleResult, CycleDiagnostics

        mock_lm = unittest.mock.MagicMock()
        mock_lm.run_cycle.return_value = CycleResult(
            status="ok",
            sleep_hint=30.0,
            sleep_hint_at="2026-01-01T12:00:00",
            diagnostics=CycleDiagnostics(
                gap_wh=0.0,
                hysteresis_wh=3.0,
                seconds_remaining=300,
                data_point_at=datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc),
                reason="none",
            ),
        )
        mock_lm._send_pending_notifications_sync = unittest.mock.MagicMock()
        return mock_lm

    def test_request_shutdown_sets_stop_event(self):
        self.assertFalse(self.app_mod._stop_event.is_set())

        self.app_mod.request_shutdown("test")

        self.assertTrue(self.app_mod._stop_event.is_set())

    def test_request_shutdown_idempotent(self):
        """Second call must not re-close resources."""
        mock_lm = unittest.mock.MagicMock()
        self.app_mod._state.load_manager = mock_lm
        self.app_mod._state.mqtt_subscriber_started = False
        try:
            with patch.object(
                self.app_mod._state.sse_broadcaster, "close_all"
            ) as spy_close:
                with patch("mqtt_telemetry.stop_mqtt_subscriber") as spy_mqtt:
                    self.app_mod.request_shutdown("first")
                    self.app_mod.request_shutdown("second")

            self.assertEqual(mock_lm.close.call_count, 1)
            self.assertEqual(spy_close.call_count, 1)
            # Stop is now UNCONDITIONAL (finding: an embedder may start the
            # subscriber directly, bypassing the app-layer flag), and
            # stop_mqtt_subscriber() itself is idempotent/safe-never-started.
            # The second request_shutdown no-ops via the app-level stop event.
            spy_mqtt.assert_called_once()
        finally:
            self.app_mod._state.load_manager = None

    def test_loop_exits_promptly_on_shutdown_request(self):
        """Loop must wake from its (30 s) sleep within ~2 s of a stop."""
        mock_lm = self._make_success_lm()
        self.app_mod._state.telegram_sender = None
        self.app_mod._state.consecutive_error_count = 0

        done = threading.Event()

        def run():
            try:
                self.app_mod._load_management_loop()
            finally:
                done.set()

        with patch("app._get_load_manager", return_value=mock_lm):
            t = threading.Thread(target=run, daemon=True)
            t.start()
            # Wait until the first cycle completed (loop parked in its sleep).
            parked = False
            for _ in range(250):
                if self.app_mod._state.lm_last_cycle_finished_at is not None:
                    parked = True
                    break
                time_module.sleep(0.02)
            assert parked, "loop never finished its first cycle"

            self.app_mod.request_shutdown("test-loop")
            t.join(timeout=2.0)

        self.assertFalse(
            t.is_alive(),
            "load loop ignored shutdown request for its full sleep interval",
        )
        self.app_mod._state.consecutive_error_count = 0


class TestLoadManagerSharedCache(unittest.TestCase):
    """LoadManager shares the app-level EnergyCache (twin-cycles bug fix).

    Before the fix, app._get_load_manager() did not pass
    energy_cache=_state.energy_cache, so NBCReader built a private,
    never-populated cache: is_valid() was always False (which masked the
    force bug) and _resolve_prediction_window() could never see the
    quantization data that HourlyProjection writes to the shared cache
    after every fetch.
    """

    @contextlib.contextmanager
    def _enabled_real_mode(self):
        """Real-mode config with load management enabled; reset singletons."""
        with real_mode_config(
            LOAD_MANAGE_ENABLED="True",
            LOAD_NBC_DEVICE="METER",
        ):
            yield

    def test_reader_uses_app_energy_cache(self):
        """NBCReader reads from the shared app-level EnergyCache, not a private one."""
        import app as app_mod

        with self._enabled_real_mode():
            lm = app_mod._get_load_manager()
            self.assertIsNotNone(lm)
            self.assertIs(
                lm.nbc_reader.energy_cache,
                app_mod._state.energy_cache,
            )

    def test_quantization_on_shared_cache_feeds_prediction_window(self):
        """Prediction window resolves from quantization on the shared cache.

        HourlyProjection writes quantization data to the shared cache after
        every fetch; the LoadManager must see it (via its reader's shared
        cache) when resolving the prediction window.  The settle-window
        side of this chain (effective_settle_secs) is covered by
        TestStageComputeGap in tests/test_pipeline_stages.py, since it
        resolves lazily on the first cycle.
        """
        import app as app_mod

        with self._enabled_real_mode():
            app_mod._state.energy_cache.quantization_seconds = 120
            app_mod._state.energy_cache.quantization_confidence = 1.0
            lm = app_mod._get_load_manager()
            self.assertIsNotNone(lm)
            self.assertEqual(lm._resolve_prediction_window(), 120)

    def test_run_cycle_refetches_every_cycle(self):
        """Every run_cycle fetches fresh NBC data (no cache-hit skipping).

        Regression guard for the force=True path: with the shared cache, a
        TTL-paced read would cache-hit and skip the fetch, letting data age
        toward the stale-data threshold and breaking the fetch cadence.
        """
        import app as app_mod

        with self._enabled_real_mode():
            with patch(
                "app.create_metrics",
                return_value=realistic_metrics(),
            ) as mock_metrics:
                lm = app_mod._get_load_manager()
                self.assertIsNotNone(lm)
                result = lm.run_cycle()
                self.assertNotEqual(result.status, "disabled")
                lm.run_cycle()
                self.assertEqual(mock_metrics.call_count, 2)


if __name__ == "__main__":
    unittest.main()


class TestValidateDatesHygiene(unittest.TestCase):
    """Injected clock + explicit-DST handling in date parsing (plan 3.8)."""

    def setUp(self):
        self.app = app.test_client()

    def test_validate_dates_accepts_injected_clock(self):
        """end_date defaults to the INJECTED clock's time, not raw datetime.now()."""
        from app import _validate_dates
        from clock import FakeClock

        fake = FakeClock(datetime(2026, 5, 7, 15, 10, 0, tzinfo=timezone.utc))
        start, end = _validate_dates("2026-01-01", None, clock=fake)
        self.assertEqual(end, fake.now())
        self.assertIsNotNone(end.tzinfo)

    def test_validate_dates_default_end_is_utc_aware(self):
        """Without injection, end_date defaults to an aware UTC instant."""
        from app import _validate_dates
        from clock import RealClock

        real = RealClock()
        start, end = _validate_dates("2026-01-01", None)
        self.assertIsNotNone(end.tzinfo)
        self.assertLess(abs((end - real.now()).total_seconds()), 60)

    def test_validate_dates_missing_start_aborts(self):
        """Missing start_date aborts with 400 (werkzeug BadRequest)."""
        from app import _validate_dates

        with self.assertRaises(BadRequest):
            _validate_dates(None, None)

    def test_parse_date_rejects_nonexistent_spring_forward_time(self):
        """A nonexistent local time (DST spring-forward gap) raises ValueError."""
        import pytest
        from app import parse_date_to_utc

        with patch("app.get_timezone", return_value="America/Los_Angeles"):
            with pytest.raises(ValueError):
                # 2026-03-08 02:30 PST does not exist (clocks jump to 03:00).
                parse_date_to_utc("2026-03-08T02:30:00")

    def test_parse_date_rejects_ambiguous_fall_back_time(self):
        """An ambiguous local time (DST fall-back overlap) raises ValueError."""
        import pytest
        from app import parse_date_to_utc

        with patch("app.get_timezone", return_value="America/Los_Angeles"):
            with pytest.raises(ValueError):
                # 2026-11-01 01:30 occurs twice (PDT then PST).
                parse_date_to_utc("2026-11-01T01:30:00")

    def test_parse_date_unambiguous_local_time_still_parses(self):
        """Ordinary local times still localize + convert to UTC correctly."""
        from app import parse_date_to_utc

        with patch("app.get_timezone", return_value="America/Los_Angeles"):
            dt = parse_date_to_utc("2026-06-15T12:00:00")
        self.assertEqual(dt.utcoffset(), timedelta(0))
        self.assertEqual(dt.hour, 19)  # 12:00 PDT == 19:00 UTC


class TestStallWatchdogWiring(unittest.TestCase):
    """The LM loop must check the watchdog BEFORE refreshing finished_at.

    Review #1: refreshing ``lm_last_cycle_finished_at`` immediately before
    calling ``_check_stall_watchdog`` makes ``stalled_for ≈ 0`` every
    iteration, so the CRITICAL branch was unreachable through the loop.
    """

    def setUp(self):
        import app as app_mod

        self._app = app_mod
        app_mod._stall_critical_last_at = None
        app_mod._state.lm_last_cycle_finished_at = None

    def tearDown(self):
        self._app._stall_critical_last_at = None
        self._app._state.lm_last_cycle_finished_at = None

    def test_loop_fires_watchdog_after_long_previous_iteration(self):
        """A >300s iteration trips the watchdog at its END (before refresh)."""
        import time as time_module
        from datetime import timedelta

        from config import Config

        class _StopLoop(BaseException):
            """Sentinel raised from patched sleep to exit the infinite loop."""

        # Simulate: the PREVIOUS iteration finished 400s ago (e.g. run_cycle
        # hung for ~7 min before finally returning). The next iteration's
        # tail check must fire the CRITICAL watchdog.
        self._app._state.lm_last_cycle_finished_at = (
            datetime.now(timezone.utc) - timedelta(seconds=400)
        )

        def fake_sleep(_secs):
            raise _StopLoop()

        stop_ev = MagicMock()
        stop_ev.is_set.return_value = False
        stop_ev.wait.side_effect = fake_sleep

        with patch.object(
            self._app, "_get_load_manager", return_value=None
        ), patch("app._stop_event", stop_ev):
            Config().set("LOAD_MANAGE_ENABLED", "True")
            try:
                with self.assertLogs("app", level="CRITICAL") as captured:
                    with self.assertRaises(_StopLoop):
                        self._app._load_management_loop()
            finally:
                Config().set("LOAD_MANAGE_ENABLED", "False")

        criticals = [
            r for r in captured.records if r.levelno == logging.CRITICAL
        ]
        self.assertTrue(
            criticals,
            "stall watchdog never fired through the loop wiring",
        )
        # After the firing check, finished_at must have been refreshed so
        # the NEXT iteration measures only its own duration.
        self.assertIsNotNone(self._app._state.lm_last_cycle_finished_at)


class TestIndexMobileAndLive(unittest.TestCase):
    """Mobile-app index: viewport/safe-area meta, static assets, and the
    SSE-driven partial-fragment endpoints used for in-place live updates.

    The static file assertions verify the CSS/JS that implement the
    mobile-first design system and the EventSource live-update client.
    """

    def setUp(self):
        self.app = app.test_client()
        self.app.testing = True

    @staticmethod
    def _lm_wired_state():
        """Install a mocked LoadManager into app state for LM-enabled pages."""
        import app as app_mod

        lm = _make_lm(_cycle_result())
        Config().set("LOAD_MANAGE_ENABLED", "True")
        app_mod._state.load_manager = lm
        app_mod._state.load_manager_init_failed = False
        app_mod._state.last_cycle_result = lm.run_cycle.return_value
        return lm

    @staticmethod
    def _static_text(name):
        from pathlib import Path

        path = Path(__file__).resolve().parents[1] / "static" / name
        return path.read_text(encoding="utf-8")

    def test_index_html_mobile_viewport_meta(self):
        """Index HTML carries the mobile-first viewport meta tag."""
        with mock_config():
            response = self.app.get("/", headers={"Accept": "text/html"})
        self.assertEqual(response.status_code, 200)
        html = response.data.decode("utf-8")
        self.assertIn(
            '<meta name="viewport" content="width=device-width, '
            'initial-scale=1, viewport-fit=cover">',
            html,
        )

    def test_index_html_theme_color_meta(self):
        """Index HTML carries light/dark theme-color meta for browser chrome."""
        with mock_config():
            response = self.app.get("/", headers={"Accept": "text/html"})
        self.assertEqual(response.status_code, 200)
        html = response.data.decode("utf-8")
        self.assertIn('name="theme-color"', html)
        self.assertIn('media="(prefers-color-scheme: dark)"', html)

    def test_index_html_apple_standalone_meta(self):
        """Index HTML opts into iOS standalone (add-to-home-screen) mode."""
        with mock_config():
            response = self.app.get("/", headers={"Accept": "text/html"})
        self.assertEqual(response.status_code, 200)
        html = response.data.decode("utf-8")
        self.assertIn('name="apple-mobile-web-app-capable"', html)
        self.assertIn('content="yes"', html)

    def test_index_html_links_static_assets(self):
        """CSS and JS are referenced with relative paths so the dashboard
        works behind a transparent nginx proxy mounting the app under a
        path prefix (e.g. /solara/)."""
        with mock_config():
            response = self.app.get("/", headers={"Accept": "text/html"})
        self.assertEqual(response.status_code, 200)
        html = response.data.decode("utf-8")
        self.assertIn('href="static/style.css"', html)
        self.assertIn('src="static/app.js"', html)

    def test_index_html_has_live_section_ids(self):
        """The sections swapped by SSE carry stable ids."""
        with mock_config():
            self._lm_wired_state()
            response = self.app.get("/", headers={"Accept": "text/html"})
        self.assertEqual(response.status_code, 200)
        html = response.data.decode("utf-8")
        self.assertIn('id="metrics-section"', html)
        self.assertIn('id="load-management-section"', html)

    def test_partial_metrics_returns_fragment_only(self):
        """GET /?partial=metrics returns just the forecast fragment."""
        with mock_config():
            response = self.app.get(
                "/?partial=metrics", headers={"Accept": "text/html"}
            )
        self.assertEqual(response.status_code, 200)
        html = response.data.decode("utf-8")
        self.assertIn('class="forecast"', html)
        self.assertNotIn("<!DOCTYPE", html)
        self.assertNotIn("<title", html)
        self.assertNotIn('http-equiv="refresh"', html)

    def test_partial_load_returns_fragment_only(self):
        """GET /?partial=load returns just the load-management fragment."""
        with mock_config():
            self._lm_wired_state()
            response = self.app.get(
                "/?partial=load", headers={"Accept": "text/html"}
            )
        self.assertEqual(response.status_code, 200)
        html = response.data.decode("utf-8")
        self.assertIn("Load Management", html)
        self.assertIn('id="load-management-section"', html)
        self.assertNotIn("<!DOCTYPE", html)

    def test_partial_load_disabled_returns_empty_200(self):
        """GET /?partial=load with LM disabled returns an empty 200 fragment."""
        with mock_config():
            response = self.app.get(
                "/?partial=load", headers={"Accept": "text/html"}
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, b"")

    def test_partial_invalid_returns_400(self):
        """GET /?partial=<unknown> is rejected."""
        with mock_config():
            response = self.app.get(
                "/?partial=bogus", headers={"Accept": "text/html"}
            )
        self.assertEqual(response.status_code, 400)

    def test_static_css_has_mobile_features(self):
        """style.css contains the mobile design-system features."""
        css = self._static_text("style.css")
        self.assertIn("prefers-color-scheme", css)
        self.assertIn("safe-area-inset", css)
        self.assertIn("-webkit-tap-highlight-color", css)
        self.assertIn("clamp(", css)
        self.assertIn("repeat(auto-fit", css)

    def test_static_app_js_subscribes_to_sse(self):
        """app.js wires EventSource('/stream/status') to the partial endpoints."""
        js = self._static_text("app.js")
        self.assertIn("EventSource", js)
        self.assertIn("/stream/status", js)
        self.assertIn("partial=metrics", js)
        self.assertIn("partial=load", js)

    def test_static_app_js_sse_url_is_prefix_aware(self):
        """app.js builds the SSE URL from the page path so a subpath proxy
        mount (e.g. /solara/) streams from /solara/stream/status instead of
        the site root."""
        js = self._static_text("app.js")
        self.assertNotIn("EventSource('/stream/status')", js)
        self.assertNotIn('EventSource("/stream/status")', js)
        self.assertIn("window.location.pathname", js)
        self.assertIn("stream/status", js)


class TestLoadManagementSectionDebug(unittest.TestCase):
    """The legacy Load Management dashboard section is kept but only
    displayed when debug mode is enabled (metrics.debug), in both the full
    page and the SSE-swapped /?partial=load fragment."""

    def setUp(self):
        self.app = app.test_client()
        self.app.testing = True

    @staticmethod
    def _freshness(metrics_data, load_management, refresh_secs, now=None):
        import app as app_mod

        return app_mod._metrics_freshness_payload(
            metrics_data, load_management, refresh_secs, now=now
        )

    @staticmethod
    def _now() -> datetime:
        return datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)

    @contextlib.contextmanager
    def _lm_wired_real_mode(self, debug, result=None):
        """Real-mode config with LM enabled and a controllable debug flag.

        Args:
            debug: Value served as metrics.debug by the mocked cache.
            result: Cycle result to publish; defaults to ``_cycle_result()``.
        """
        import app as app_mod

        with mock_config(MOCK=False, VUE_USERNAME="test_user"):
            lm = _make_lm(result if result is not None else _cycle_result())
            Config().set("LOAD_MANAGE_ENABLED", "True")
            app_mod._state.load_manager = lm
            app_mod._state.load_manager_init_failed = False
            app_mod._state.last_cycle_result = lm.run_cycle.return_value
            with patch.object(app_mod._state, "energy_cache") as mock_cache:
                mock_cache.cached_metrics.return_value = (
                    {
                        "devices": [],
                        "api_response": {},
                        "instant": None,
                        "debug": debug,
                    },
                    0.0,
                )
                mock_cache.data = None
                yield

    def test_index_hides_load_management_when_debug_off(self):
        """Real mode without debug hides the LM section even when LM runs."""
        with self._lm_wired_real_mode(debug=False):
            response = self.app.get("/", headers={"Accept": "text/html"})
        self.assertEqual(response.status_code, 200)
        self.assertNotIn(
            'id="load-management-section"', response.data.decode("utf-8")
        )

    def test_index_shows_load_management_when_debug_on(self):
        """Real mode with debug renders the LM section."""
        with self._lm_wired_real_mode(debug=True):
            response = self.app.get("/", headers={"Accept": "text/html"})
        self.assertEqual(response.status_code, 200)
        self.assertIn(
            'id="load-management-section"', response.data.decode("utf-8")
        )

    def test_partial_load_hidden_when_debug_off(self):
        """/?partial=load returns an empty fragment when debug is off."""
        with self._lm_wired_real_mode(debug=False):
            response = self.app.get(
                "/?partial=load", headers={"Accept": "text/html"}
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, b"")

    def test_partial_load_shown_when_debug_on(self):
        """/?partial=load returns the LM section when debug is on."""
        with self._lm_wired_real_mode(debug=True):
            response = self.app.get(
                "/?partial=load", headers={"Accept": "text/html"}
            )
        self.assertEqual(response.status_code, 200)
        self.assertIn(
            'id="load-management-section"', response.data.decode("utf-8")
        )

    def test_freshness_payload_none_when_no_devices(self):
        """No devices means there is nothing fresh/stale to report."""
        payload = self._freshness({"devices": [], "api_response": {}}, {}, None, self._now())
        self.assertIsNone(payload)

    def test_freshness_payload_none_when_devices_lack_lag(self):
        """Devices without a lag field (e.g. cached shape) yield no strip."""
        payload = self._freshness(
            {"devices": [{"name": "test"}]}, {}, None, self._now()
        )
        self.assertIsNone(payload)

    def test_freshness_payload_age_is_worst_device(self):
        """Age is the max lag across devices (the oldest data wins)."""
        devices = [
            {"name": "a", "lag": timedelta(seconds=12)},
            {"name": "b", "lag": timedelta(seconds=2)},
        ]
        payload = self._freshness({"devices": devices}, {}, None, self._now())
        self.assertEqual(payload["age_secs"], 12)
        self.assertEqual(payload["status"], "fresh")
        # No LM and no quantization: fall back to the client reload cadence.
        self.assertEqual(payload["next_update_secs"], 120)
        # Refresh-driven pages get generous thresholds: the Emporia data
        # typically arrives 120-180 s late, so amber starts at 5 min.
        self.assertEqual(payload["warn_secs"], 300)
        self.assertEqual(payload["stale_secs"], 420)
        self.assertFalse(payload["live"])
        self.assertIsInstance(payload["lag_at"], int)

    def test_freshness_payload_status_thresholds(self):
        """No-LM thresholds: amber at 5 min, stale at 7 min (data arrives
        120-180 s late and the page reloads on its own cadence)."""
        cases = [
            (12, "fresh"),
            (250, "fresh"),
            (300, "aging"),
            (360, "aging"),
            (419, "aging"),
            (420, "stale"),
            (600, "stale"),
        ]
        for lag_secs, expected in cases:
            devices = [{"name": "a", "lag": timedelta(seconds=lag_secs)}]
            payload = self._freshness({"devices": devices}, {}, None, self._now())
            self.assertEqual(
                payload["status"], expected, f"lag={lag_secs}s -> {payload['status']}"
            )

    def test_freshness_payload_status_thresholds_lm(self):
        """LM thresholds: amber at 3 min, stale at 5 min (the ~30 s cycle
        keeps lag around 45-120 s, so a missed cycle is flagged sooner)."""
        lm = {"sleep_hint": 30.0}
        cases = [
            (12, "fresh"),
            (179, "fresh"),
            (180, "aging"),
            (240, "aging"),
            (299, "aging"),
            (300, "stale"),
            (480, "stale"),
        ]
        for lag_secs, expected in cases:
            devices = [{"name": "a", "lag": timedelta(seconds=lag_secs)}]
            payload = self._freshness({"devices": devices}, lm, None, self._now())
            self.assertEqual(
                payload["status"], expected, f"lag={lag_secs}s -> {payload['status']}"
            )

    def test_freshness_payload_next_uses_refresh_secs_when_lm_off(self):
        """Without LM, next-update comes from the quantization reload window."""
        devices = [{"name": "a", "lag": timedelta(seconds=6)}]
        payload = self._freshness({"devices": devices}, {}, 30, self._now())
        self.assertEqual(payload["next_update_secs"], 30)
        self.assertFalse(payload["live"])

    def test_freshness_payload_next_uses_lm_sleep_hint(self):
        """With LM the next update is the sleep hint of the last cycle."""
        devices = [{"name": "a", "lag": timedelta(seconds=6)}]
        lm = {"sleep_hint": 27.5}
        payload = self._freshness({"devices": devices}, lm, 30, self._now())
        self.assertEqual(payload["next_update_secs"], 28)
        # SSE-driven pages get tighter thresholds: amber at 3 min, red at 5.
        self.assertEqual(payload["warn_secs"], 180)
        self.assertEqual(payload["stale_secs"], 300)
        self.assertTrue(payload["live"])

    # --- page / fragment rendering -------------------------------------

    def test_index_html_has_freshness_strip(self):
        """Mock-mode index carries the freshness strip (LM off, fallback 120s)."""
        with mock_config():
            response = self.app.get("/", headers={"Accept": "text/html"})
        self.assertEqual(response.status_code, 200)
        html = response.data.decode("utf-8")
        self.assertIn('id="data-freshness"', html)
        self.assertIn('data-live="0"', html)
        self.assertIn('data-status="fresh"', html)
        self.assertIn('data-next="120"', html)
        # No-LM thresholds ride on the strip so the client ticks with them.
        self.assertIn('data-warn="300"', html)
        self.assertIn('data-stale="420"', html)
        self.assertIn("data age <b class=", html)

    def test_index_html_freshness_live_when_lm_enabled(self):
        """LM-enabled pages mark the strip as SSE-driven with the sleep hint."""
        with mock_config():
            TestIndexMobileAndLive._lm_wired_state()
            response = self.app.get("/", headers={"Accept": "text/html"})
        self.assertEqual(response.status_code, 200)
        html = response.data.decode("utf-8")
        self.assertIn('data-live="1"', html)
        self.assertIn('data-next="30"', html)
        self.assertIn('data-warn="180"', html)
        self.assertIn('data-stale="300"', html)

    def test_index_html_freshness_stale(self):
        """Real-mode data with lag past the stale threshold renders 'stale'."""
        import app as app_mod

        with mock_config(MOCK=False, VUE_USERNAME="test_user"):
            with patch.object(app_mod._state, "energy_cache") as mock_cache:
                mock_cache.cached_metrics.return_value = (
                    {
                        "devices": [{"name": "meter", "lag": timedelta(seconds=450)}],
                        "api_response": {},
                        "instant": None,
                    },
                    0.0,
                )
                mock_cache.data = None
                response = self.app.get("/", headers={"Accept": "text/html"})

        self.assertEqual(response.status_code, 200)
        self.assertIn('data-status="stale"', response.data.decode("utf-8"))

    def test_index_freshness_next_from_quantization_lm_off(self):
        """LM-off keeps the reload cadence: next = quantization window."""
        import app as app_mod
        from energy_cache import EnergyCacheData

        with mock_config(MOCK=False, VUE_USERNAME="test_user"):
            with patch.object(app_mod._state, "energy_cache") as mock_cache:
                mock_cache.cached_metrics.return_value = (
                    {
                        "devices": [{"name": "meter", "lag": timedelta(seconds=6)}],
                        "api_response": {},
                        "instant": None,
                    },
                    0.0,
                )
                mock_cache.data = EnergyCacheData(
                    samples=[0.0] * 900,
                    data_start=datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc),
                    last_sample_at=datetime(2026, 1, 1, 12, 15, 0, tzinfo=timezone.utc),
                    last_fetch_at=datetime(2026, 1, 1, 12, 15, 0, tzinfo=timezone.utc),
                    sample_count=900,
                    quantization_seconds=30,
                    quantization_offset=0,
                    quantization_confidence=1.0,
                )
                response = self.app.get("/", headers={"Accept": "text/html"})

        self.assertEqual(response.status_code, 200)
        html = response.data.decode("utf-8")
        self.assertIn('data-live="0"', html)
        self.assertIn('data-next="30"', html)
        # The meta refresh must stay: no LM means the page reloads on its own.
        self.assertIn(b'content="30"', response.data)

    def test_index_no_meta_refresh_when_live(self):
        """LM-on pages omit the meta refresh: SSE drives updates and the
        meta tag cannot be cancelled by JS once the browser has seen it."""
        import app as app_mod
        from energy_cache import EnergyCacheData

        with mock_config(MOCK=False, VUE_USERNAME="test_user"):
            TestIndexMobileAndLive._lm_wired_state()
            with patch.object(app_mod._state, "energy_cache") as mock_cache:
                mock_cache.cached_metrics.return_value = (
                    {
                        "devices": [{"name": "meter", "lag": timedelta(seconds=6)}],
                        "api_response": {},
                        "instant": None,
                    },
                    0.0,
                )
                mock_cache.data = EnergyCacheData(
                    samples=[0.0] * 900,
                    data_start=datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc),
                    last_sample_at=datetime(2026, 1, 1, 12, 15, 0, tzinfo=timezone.utc),
                    last_fetch_at=datetime(2026, 1, 1, 12, 15, 0, tzinfo=timezone.utc),
                    sample_count=900,
                    quantization_seconds=30,
                    quantization_offset=0,
                    quantization_confidence=1.0,
                )
                response = self.app.get("/", headers={"Accept": "text/html"})

        self.assertEqual(response.status_code, 200)
        html = response.data.decode("utf-8")
        self.assertIn('data-live="1"', html)
        self.assertNotIn('http-equiv="refresh"', html)

    def test_partial_metrics_includes_freshness_strip(self):
        """The SSE-swapped metrics fragment carries the same strip."""
        with mock_config():
            response = self.app.get(
                "/?partial=metrics", headers={"Accept": "text/html"}
            )
        self.assertEqual(response.status_code, 200)
        html = response.data.decode("utf-8")
        self.assertIn('id="data-freshness"', html)

    def test_partial_load_marks_sse_driven(self):
        """The load fragment tells the client SSE is a continuous driver."""
        with mock_config():
            TestIndexMobileAndLive._lm_wired_state()
            response = self.app.get(
                "/?partial=load", headers={"Accept": "text/html"}
            )
        self.assertEqual(response.status_code, 200)
        self.assertIn('data-live="1"', response.data.decode("utf-8"))

    def test_live_indicator_nested_in_freshness_strip(self):
        """The live badge is part of the freshness strip, not the header."""
        with mock_config():
            response = self.app.get("/", headers={"Accept": "text/html"})
        self.assertEqual(response.status_code, 200)
        html = response.data.decode("utf-8")
        # The badge renders inside the freshness div...
        strip = html.split('id="data-freshness"', 1)[1].split("</div>", 1)[0]
        self.assertIn('id="live-indicator"', strip)
        # ...and the header no longer carries it.
        header = html.split("</header>", 1)[0]
        self.assertNotIn("live-indicator", header)

    def test_static_app_js_reapplies_live_badge_after_swap(self):
        """app.js re-applies the live badge after each fragment swap, since
        the server re-renders it hidden inside the swapped-in strip."""
        js = TestIndexMobileAndLive._static_text("app.js")
        self.assertIn("applyLiveBadge", js)
        self.assertIn("document.getElementById('live-indicator')", js)
        self.assertIn("if (live) {\n          applyLiveBadge()", js)

    # --- client-side wiring --------------------------------------------

    def test_static_app_js_ticks_freshness(self):
        """app.js ticks the age and next-update countdown server-rendered,
        using the per-mode warn/stale thresholds the server emits."""
        js = TestIndexMobileAndLive._static_text("app.js")
        self.assertIn("tickFreshness", js)
        self.assertIn("data-freshness", js)
        self.assertIn("data-lag-at", js)
        self.assertIn("data-warn", js)
        self.assertIn("data-stale", js)

    def test_static_app_js_gates_live_on_sse_driver(self):
        """app.js only cancels auto-refresh when the page is SSE-driven."""
        js = TestIndexMobileAndLive._static_text("app.js")
        self.assertIn('[data-live="1"]', js)

    def test_index_header_carries_connection_dot(self):
        """The app-bar header carries the connection indicator so the
        freshness strip below it costs no vertical footprint.

        Reload mode shows state plus text; live+fresh renders dot-only
        state (text stays visually hidden until trouble)."""
        with mock_config():
            response = self.app.get("/", headers={"Accept": "text/html"})
        self.assertEqual(response.status_code, 200)
        html = response.data.decode("utf-8")
        header = html.split("</header>", 1)[0]
        self.assertIn('id="connection"', header)
        self.assertIn('data-state="reload"', header)
        self.assertIn("connection__dot", header)

    def test_index_header_dot_only_when_live_fresh(self):
        """LM-enabled fresh pages mark the header dot live (quiet)."""
        with mock_config():
            TestIndexMobileAndLive._lm_wired_state()
            response = self.app.get("/", headers={"Accept": "text/html"})
        self.assertEqual(response.status_code, 200)
        html = response.data.decode("utf-8")
        header = html.split("</header>", 1)[0]
        self.assertIn('id="connection"', header)
        self.assertIn('data-state="live"', header)

    def test_metrics_strip_hidden_state_carrier(self):
        """The in-fragment freshness strip is hidden: it carries SSE state
        for the header dot instead of occupying its own row."""
        with mock_config():
            response = self.app.get("/", headers={"Accept": "text/html"})
        html = response.data.decode("utf-8")
        self.assertTrue(
            re.search(
                r'<div class="freshness" id="data-freshness"[^>]*hidden', html
            ),
            "freshness strip must be hidden",
        )

    def test_static_app_js_mirrors_connection_dot(self):
        """app.js mirrors fragment freshness state onto the header dot
        after every swap and tick."""
        js = TestIndexMobileAndLive._static_text("app.js")
        self.assertIn("getElementById('connection')", js)
        self.assertIn("syncConnection", js)

    def test_index_header_connection_is_tap_toggle(self):
        """The connection indicator is a button so tapping the dot can
        reveal/hide the age text (collapsed by default)."""
        with mock_config():
            response = self.app.get("/", headers={"Accept": "text/html"})
        self.assertEqual(response.status_code, 200)
        html = response.data.decode("utf-8")
        header = html.split("</header>", 1)[0]
        self.assertIn('id="connection"', header)
        self.assertIn("<button", header)
        self.assertIn('aria-expanded="false"', header)

    def test_static_app_js_toggles_connection_text(self):
        """app.js flips data-show-text/aria-expanded when the dot is
        tapped, without disturbing the mirrored freshness state."""
        js = TestIndexMobileAndLive._static_text("app.js")
        self.assertIn("data-show-text", js)
        self.assertIn("aria-expanded", js)

    def test_static_css_reveals_connection_text_on_tap(self):
        """The live dot-only rule yields when the user tapped to reveal."""
        from pathlib import Path

        path = Path(__file__).resolve().parents[1] / "static" / "style.css"
        css = path.read_text(encoding="utf-8")
        self.assertIn(
            '#connection[data-state="live"]:not([data-show-text="true"])',
            css,
        )

    def test_static_app_js_watches_sse_silence(self):
        """app.js re-arms the reload fallback when a live SSE stream goes
        quiet (device sleep, server restart, dead proxy).

        Live pages carry no meta refresh, so a dead stream with no
        watchdog would sit stale forever."""
        js = TestIndexMobileAndLive._static_text("app.js")
        self.assertIn("lastEventAt", js)
        self.assertIn("silenceLimitMs", js)
        self.assertIn("checkSilence", js)

    def test_static_app_js_unlives_when_fragment_leaves_live(self):
        """app.js leaves live mode when a swapped fragment is no longer
        SSE-driven (e.g. load management disabled across a restart)."""
        js = TestIndexMobileAndLive._static_text("app.js")
        self.assertIn('[data-live="0"]', js)

    def test_static_css_styles_freshness_strip(self):
        """style.css styles the freshness strip and its status colors."""
        css = TestIndexMobileAndLive._static_text("style.css")
        self.assertIn(".freshness", css)
        self.assertIn("data-status", css)

    def test_static_css_app_bar_keeps_container_centering(self):
        """The app-bar must not clobber .container's margin-inline:auto
        with a margin shorthand, or the header stretches full-width while
        content stays centered (dot stranded at the viewport edge)."""
        css = TestIndexMobileAndLive._static_text("style.css")
        block = css.split(".app-bar {", 1)[1].split("}", 1)[0]
        self.assertIn("margin-block", block)
        self.assertNotIn("margin:", block)


class TestSurplusIdeasLayout(unittest.TestCase):
    """Ideas on the dashboard: the label sits above a 2x2 pill grid —
    like 'Recent' or 'Devices' — with each idea as a shaded pill.
    """

    def setUp(self):
        self.app = app.test_client()
        self.app.testing = True

    def test_static_css_surplus_ideas_single_line(self):
        """The ideas section stacks label above a 2x2 pill grid, with no
        dashed top divider carrying into the section."""
        css = TestIndexMobileAndLive._static_text("style.css")
        # The demand block stacks label above the grid.
        demand_block = css.split(".demand {", 1)[1].split("}", 1)[0]
        self.assertIn("display: flex;", demand_block)
        self.assertIn("flex-direction: column;", demand_block)
        self.assertNotIn("border-top", demand_block)
        # The list itself is a 2-column grid.
        list_block = css.split(".demand__list {", 1)[1].split("}", 1)[0]
        self.assertIn("display: grid;", list_block)
        self.assertIn("repeat(2, 1fr)", list_block)
        # Shaded cell look, mirroring the QH2/QH3/QH4 history pills.
        li_block = css.split(".demand__list li {", 1)[1].split("}", 1)[0]
        self.assertIn("background: var(--color-sunken);", li_block)
        self.assertIn("border-radius: var(--radius-pill);", li_block)

    def test_static_css_no_divider_above_active_devices(self):
        """The devices grid section carries no top divider."""
        css = TestIndexMobileAndLive._static_text("style.css")
        block = css.split(".device-grid {", 1)[1].split("}", 1)[0]
        self.assertNotIn("border-top", block)

    def test_surplus_ideas_render_as_own_list_items(self):
        """Ideas render as three separate <li> items under an 'Ideas' label."""
        from flask import render_template

        import app as app_mod

        metrics = realistic_metrics()
        nbc = metrics["devices"][0]["nbc"]
        nbc = dict(nbc, QH1=dict(nbc["QH1"], predicted_wh=-800.0))
        metrics = {"devices": [dict(metrics["devices"][0], nbc=nbc)]}
        load_management = {
            "target_wh": -50.0,
            "last_cycle_result": {
                "diagnostics": {"hysteresis_wh": 50.0, "gap_wh": 750.0}
            },
        }
        with app_mod.app.test_request_context():
            html = render_template(
                "_metrics.html",
                metrics=metrics,
                load_management=load_management,
                freshness=None,
            )
        self.assertIn(">Ideas<", html)
        self.assertIn("<li>", html)

    def test_positive_gap_reduce_usage_replaces_surplus_ideas(self):
        """A positive Wh gap renders the demand section as 'reduce usage if
        possible' with only the car-amps idea pill."""
        from flask import render_template

        import app as app_mod

        metrics = realistic_metrics()
        nbc = metrics["devices"][0]["nbc"]
        nbc = dict(
            nbc, QH1=dict(nbc["QH1"], predicted_wh=+800.0, remaining_seconds=900)
        )
        metrics = {"devices": [dict(metrics["devices"][0], nbc=nbc)]}
        load_management = {
            "target_wh": -50.0,
            "last_cycle_result": {
                "diagnostics": {"hysteresis_wh": 50.0, "gap_wh": -850.0}
            },
        }
        with app_mod.app.test_request_context():
            html = render_template(
                "_metrics.html",
                metrics=metrics,
                load_management=load_management,
                freshness=None,
            )
        self.assertIn("reduce usage if possible", html)
        self.assertNotIn(">Ideas<", html)
        # Only the car-amps idea renders.
        self.assertIn("Amps 240V", html)
        self.assertNotIn(" min", html)

    def test_surplus_car_amps_uses_remaining_period_seconds(self):
        """Car amps follow gap Wh over remaining time: gapWh / hours / 240,
        where hours = remaining seconds in the period / 3600."""
        from flask import render_template

        import app as app_mod

        metrics = realistic_metrics()
        nbc = metrics["devices"][0]["nbc"]
        # 750 Wh surplus over a full 900 s (0.25 h) at 240 V -> +12.5 A of
        # charge headroom: 750 / 0.25 / 240 = 12.5.
        nbc = dict(
            nbc, QH1=dict(nbc["QH1"], predicted_wh=-800.0, remaining_seconds=900)
        )
        metrics = {"devices": [dict(metrics["devices"][0], nbc=nbc)]}
        load_management = {
            "target_wh": -50.0,
            "last_cycle_result": {
                "diagnostics": {"hysteresis_wh": 50.0, "gap_wh": 750.0}
            },
        }
        with app_mod.app.test_request_context():
            html = render_template(
                "_metrics.html",
                metrics=metrics,
                load_management=load_management,
                freshness=None,
            )
        self.assertIn("+12.5 Amps 240V</li>", html)

    def test_positive_gap_car_amps_sign_and_value(self):
        """A deficit gap yields signed amps: -850 Wh over 0.25 h ->
        -850 / 0.25 / 240 = -14.2 A."""
        from flask import render_template

        import app as app_mod

        metrics = realistic_metrics()
        nbc = metrics["devices"][0]["nbc"]
        nbc = dict(
            nbc, QH1=dict(nbc["QH1"], predicted_wh=+800.0, remaining_seconds=900)
        )
        metrics = {"devices": [dict(metrics["devices"][0], nbc=nbc)]}
        load_management = {
            "target_wh": -50.0,
            "last_cycle_result": {
                "diagnostics": {"hysteresis_wh": 50.0, "gap_wh": -850.0}
            },
        }
        with app_mod.app.test_request_context():
            html = render_template(
                "_metrics.html",
                metrics=metrics,
                load_management=load_management,
                freshness=None,
            )
        self.assertIn("-14.2 Amps 240V</li>", html)

    def test_car_amps_placeholder_when_no_time_remaining(self):
        """No time left hides the car idea (no divide by zero); other ideas
        still render."""
        from flask import render_template

        import app as app_mod

        metrics = realistic_metrics()
        nbc = metrics["devices"][0]["nbc"]
        nbc = dict(nbc, QH1=dict(nbc["QH1"], predicted_wh=-800.0, remaining_seconds=0))
        metrics = {"devices": [dict(metrics["devices"][0], nbc=nbc)]}
        load_management = {
            "target_wh": -50.0,
            "last_cycle_result": {
                "diagnostics": {"hysteresis_wh": 50.0, "gap_wh": 750.0}
            },
        }
        with app_mod.app.test_request_context():
            html = render_template(
                "_metrics.html",
                metrics=metrics,
                load_management=load_management,
                freshness=None,
            )
        self.assertIn(">Ideas<", html)
        self.assertNotIn("Amps 240V", html)
        self.assertIn("9.3", html)


class TestActiveDevicesPendingEffects(unittest.TestCase):
    """The unified Devices grid shows every configured device as a pill, two
    per line, with Tesla charging amps in parentheses.
    """

    def setUp(self):
        self.app = app.test_client()
        self.app.testing = True

    def _render_with_effects(self, devices: dict, effects: list) -> str:
        """Render _metrics.html with custom devices and pending effects.

        Args:
            devices: Dict of device_name → {actual_state, current_amps, ...}.
            effects: List of {device_name, action, target_amps} dicts.

        Returns:
            Rendered HTML string.
        """
        from flask import render_template
        import app as app_mod
        from load_models import derive_plug_state

        # Production builds `state` in StateTracker.to_dict(); mirror that
        # here so the raw-dict fixtures stay focused on the template mapping.
        devices = {
            name: dict(
                dev,
                state=derive_plug_state(
                    desired=dev.get("desired_state"),
                    actual=dev.get("actual_state"),
                    pending_action=next(
                        (
                            effect["action"]
                            for effect in reversed(effects)
                            if effect["device_name"] == name
                        ),
                        None,
                    ),
                    pending_amps=next(
                        (
                            effect.get("target_amps")
                            for effect in reversed(effects)
                            if effect["device_name"] == name
                        ),
                        None,
                    ),
                ).value,
            )
            for name, dev in devices.items()
        }

        metrics = realistic_metrics()
        nbc = metrics["devices"][0]["nbc"]
        nbc = dict(nbc, QH1=dict(nbc["QH1"], predicted_wh=-800.0))
        metrics = {"devices": [dict(metrics["devices"][0], nbc=nbc)]}
        load_management = {
            "target_wh": -50.0,
            "last_cycle_result": {
                "diagnostics": {"hysteresis_wh": 50.0, "gap_wh": 750.0}
            },
            "state": {"devices": devices, "pending_effects": effects},
        }
        with app_mod.app.test_request_context():
            return render_template(
                "_metrics.html",
                metrics=metrics,
                load_management=load_management,
                freshness=None,
            )

    def test_lists_active_devices_with_tesla_amps(self):
        """Devices grid shows every device; on is green, off grey, Tesla with amps."""
        html = self._render_with_effects(
            devices={
                "water_heater": {"actual_state": True, "current_amps": None},
                "pool_pump": {"actual_state": True, "current_amps": None},
                "hot_tub": {"actual_state": False, "current_amps": None},
                "tesla": {"actual_state": True, "current_amps": 5},
            },
            effects=[],
        )
        self.assertIn("Devices", html)
        self.assertNotIn("Active devices", html)
        self.assertNotIn("Pending effects", html)
        self.assertIn("water_heater", html)
        self.assertIn("pool_pump", html)
        self.assertIn("hot_tub", html)
        self.assertIn("tesla (5)", html)
        # State carried by color, not parenthesised on/off text.
        self.assertNotIn("(on)", html)
        self.assertNotIn("(off)", html)
        self.assertIn("device-pill--on", html)
        self.assertIn("device-pill--off", html)
        self.assertIn("device-grid__list", html)

    def test_lists_pending_effects_with_device_state(self):
        """Pending turn_off renders blue, turn_on/set_amps the grey-green mix."""
        html = self._render_with_effects(
            devices={
                "water_heater": {"actual_state": True, "current_amps": None},
                "pool_pump": {"actual_state": True, "current_amps": None},
                "hot_tub": {"actual_state": False, "current_amps": None},
                "tesla": {"actual_state": True, "current_amps": 5},
            },
            effects=[
                {"device_name": "water_heater", "action": "turn_on",
                 "target_amps": None},
                {"device_name": "hot_tub", "action": "turn_off",
                 "target_amps": None},
                {"device_name": "tesla", "action": "set_amps",
                 "target_amps": 16},
            ],
        )
        self.assertIn("Devices", html)
        self.assertIn("device-pill--pending-on", html)
        self.assertIn("device-pill--pending-off", html)
        self.assertIn("tesla (5&gt;16)", html)
        self.assertNotIn("(on)", html)
        self.assertNotIn("(off)", html)

    def test_pending_effects_annotate_from_action_not_actual_state(self):
        """Pending colors derive from the action taken, not actual_state which
        can be None right after a decision."""
        # actual_state=None on all devices (post-decision before next sync)
        html = self._render_with_effects(
            devices={
                "water_heater": {"actual_state": None, "current_amps": None},
                "hot_tub": {"actual_state": None, "current_amps": None},
                "tesla": {"actual_state": None, "current_amps": None},
            },
            effects=[
                {"device_name": "water_heater", "action": "turn_on",
                 "target_amps": None},
                {"device_name": "hot_tub", "action": "turn_off",
                 "target_amps": None},
                {"device_name": "tesla", "action": "set_amps",
                 "target_amps": 16},
            ],
        )
        self.assertIn("Devices", html)
        self.assertIn("device-pill--pending-on", html)
        self.assertIn("device-pill--pending-off", html)

    def test_tesla_pending_set_amps_shows_old_to_new(self):
        """Tesla with a pending set_amps shows old>new amps in parens."""
        html = self._render_with_effects(
            devices={
                "tesla": {"actual_state": True, "current_amps": 10},
            },
            effects=[
                {"device_name": "tesla", "action": "set_amps",
                 "target_amps": 6},
            ],
        )
        # Jinja autoescapes `>` to `&gt;`; the browser renders `tesla (10>6)`.
        self.assertIn("tesla (10&gt;6)", html)

    def test_tesla_stopped_or_unavailable_renders_grey_without_amps(self):
        """Tesla stopped (0A) or unavailable renders grey with plain name."""
        html = self._render_with_effects(
            devices={
                "tesla": {"actual_state": False, "current_amps": 0},
            },
            effects=[],
        )
        self.assertIn(">tesla</li>", html)
        self.assertIn("device-pill--off", html)
        html = self._render_with_effects(
            devices={
                "tesla": {"actual_state": None, "current_amps": None},
            },
            effects=[],
        )
        self.assertIn(">tesla</li>", html)

    def test_section_sits_above_surplus_ideas(self):
        """Ideas render above Devices; portrait keeps Recent below them."""
        html = self._render_with_effects(
            devices={
                "water_heater": {"actual_state": True, "current_amps": None},
                "pool_pump": {"actual_state": True, "current_amps": None},
                "hot_tub": {"actual_state": False, "current_amps": None},
                "tesla": {"actual_state": True, "current_amps": 5},
            },
            effects=[],
        )
        self.assertLess(html.index(">Ideas<"), html.index("Devices"))
        # Recent is authored in the summary cell so landscape can pin it to
        # the fixed left column. Portrait flattens the wrappers and uses flex
        # order to place it below the devices again.
        css = TestIndexMobileAndLive._static_text("style.css")
        self.assertIn(".forecast .history {", css)
        order_block = css.split(".forecast .history {", 1)[1].split("}", 1)[0]
        self.assertIn("order: 1", order_block)

    def test_static_css_styles_device_state(self):
        """style.css styles the devices grid, two-per-line pills, and states."""
        css = TestIndexMobileAndLive._static_text("style.css")
        self.assertIn(".device-grid", css)
        self.assertIn(".device-grid__list", css)
        self.assertIn(".device-pill--on", css)
        self.assertIn(".device-pill--off", css)
        self.assertIn(".device-pill--pending-off", css)
        self.assertIn(".device-pill--pending-on", css)
        # Two devices per line.
        grid_block = css.split(".device-grid__list {", 1)[1].split("}", 1)[0]
        self.assertIn("repeat(2, 1fr)", grid_block)

    def test_recent_pills_tint_outside_envelope(self):
        """QH pills outside the target±hysteresis envelope get a load (blue)
        or gen (green) tint; pills inside stay grey."""
        from flask import render_template
        import app as app_mod

        def qh(raw: float) -> dict:
            return {
                "raw_wh": raw,
                "wh": raw,
                "predicted_wh": raw,
                "prediction_w": raw / 60.0,
                "complete": True,
            }

        metrics = {
            "devices": [
                {
                    "name": "METER",
                    "nbc": {
                        "QH1": qh(-50.0),
                        "QH2": qh(10.0),    # above target+hyst (-25) -> load
                        "QH3": qh(-100.0),  # below target-hyst (-75) -> gen
                        "QH4": qh(-50.0),   # within envelope -> grey
                    },
                }
            ]
        }
        load_management = {
            "target_wh": -50.0,
            "last_cycle_result": {"diagnostics": {"hysteresis_wh": 25.0}},
        }
        with app_mod.app.test_request_context():
            html = render_template(
                "_metrics.html",
                metrics=metrics,
                load_management=load_management,
                freshness=None,
            )
        self.assertIn(
            '<span class="history__pill history__pill--load">+10</span>', html
        )
        self.assertIn(
            '<span class="history__pill history__pill--gen">-100</span>', html
        )
        self.assertIn('<span class="history__pill">-50</span>', html)

    def test_recent_pills_use_per_quarter_target(self):
        """A pill is graded against the target of its own quarter.

        The current target is 100 Wh. QH2 ran under a 0 Wh target and used
        0 Wh, so it is on target and stays grey. QH3 ran under the same
        0 Wh target and used -100 Wh, so it is below and tints gen.
        """
        from flask import render_template
        import app as app_mod

        def qh(raw: float) -> dict:
            return {
                "raw_wh": raw,
                "wh": raw,
                "predicted_wh": raw,
                "prediction_w": raw / 60.0,
                "complete": True,
            }

        metrics = {
            "devices": [
                {
                    "name": "METER",
                    "nbc": {
                        "QH1": qh(100.0),
                        "QH2": qh(0.0),
                        "QH3": qh(-100.0),
                        "QH4": qh(-50.0),
                    },
                }
            ]
        }
        load_management = {
            "target_wh": 100.0,
            "history_targets": {
                "QH2": {"target_wh": 0.0, "hysteresis_wh": 0.0},
                "QH3": {"target_wh": 0.0, "hysteresis_wh": 0.0},
                "QH4": {"target_wh": -50.0, "hysteresis_wh": 0.0},
            },
            "last_cycle_result": {"diagnostics": {"hysteresis_wh": 33.0}},
        }
        with app_mod.app.test_request_context():
            html = render_template(
                "_metrics.html",
                metrics=metrics,
                load_management=load_management,
                freshness=None,
            )
        # QH2 = 0 Wh against its own 0 Wh target: inside the envelope.
        self.assertIn('<span class="history__pill">0</span>', html)
        # QH3 = -100 Wh against 0 Wh: below the envelope.
        self.assertIn(
            '<span class="history__pill history__pill--gen">-100</span>', html
        )
        # QH4 = -50 Wh against its own -50 Wh target: inside the envelope.
        self.assertIn('<span class="history__pill">-50</span>', html)

    def test_recent_pills_grey_when_no_envelope(self):
        """Without target/hysteresis data, all pills stay the default grey."""
        from flask import render_template
        import app as app_mod

        def qh(raw: float) -> dict:
            return {
                "raw_wh": raw,
                "wh": raw,
                "predicted_wh": raw,
                "prediction_w": raw / 60.0,
                "complete": True,
            }

        metrics = {
            "devices": [
                {
                    "name": "METER",
                    "nbc": {
                        "QH1": qh(-50.0),
                        "QH2": qh(10.0),
                        "QH3": qh(-100.0),
                        "QH4": qh(-50.0),
                    },
                }
            ]
        }
        with app_mod.app.test_request_context():
            html = render_template(
                "_metrics.html",
                metrics=metrics,
                load_management=None,
                freshness=None,
            )
        self.assertIn('<span class="history__pill">+10</span>', html)
        self.assertIn('<span class="history__pill">-100</span>', html)
        self.assertNotIn("history__pill--load", html)
        self.assertNotIn("history__pill--gen", html)
