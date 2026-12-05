"""Contract tests for the pyemvue surface Solara depends on.

The rest of the suite mocks ``vue`` with ``MagicMock``, so it cannot see
pyemvue API drift. These tests import the real package and pin exactly
what ``vue_session.py``, ``hourly_fetch.py``, and ``tou_reporter.py``
use:

- the enum values passed as ``scale=`` / ``unit=`` kwargs
- ``login()`` keyword arguments (token login plus password fallback)
- ``get_chart_usage()`` signature, request URL, and return tuple
- ``get_devices()`` JSON parsing: ``channels`` stays a list of
  ``VueDeviceChannel`` and ``connected`` comes from ``deviceConnected``

Plus the dependency cap: ``pyproject.toml`` must keep pyemvue below
0.19. The 0.19 release adds a second Cognito token refresh inside
``login()`` (a V1 bearer session) that ``vue_init`` does not fully
guard, and its migration guide's dict-shaped usage structures apply
only to ``get_device_list_usage``, which Solara never calls. Upgrades
must be deliberate: lift the cap, re-run these tests, then unlock.
"""

from __future__ import annotations

import datetime
import inspect
import json
import tomllib
from importlib.metadata import version as dist_version
from pathlib import Path
from typing import Optional
from unittest.mock import MagicMock

import pytest
from pyemvue import PyEmVue
from pyemvue.device import VueDevice, VueDeviceChannel
from pyemvue.enums import Scale, Unit

_PYPROJECT = Path(__file__).resolve().parent.parent / "pyproject.toml"


def _pyemvue_requirement() -> str:
    """Return the single pyemvue entry from ``[project].dependencies``."""
    data = tomllib.loads(_PYPROJECT.read_text(encoding="utf-8"))
    deps = [
        dep.strip()
        for dep in data["project"]["dependencies"]
        if dep.strip().startswith("pyemvue")
    ]
    assert len(deps) == 1, f"expected exactly one pyemvue requirement, got {deps}"
    return deps[0]


def _version_tuple(text: str) -> tuple[int, ...]:
    """Parse a dotted version into comparable ints, skipping non-numeric tags."""
    return tuple(int(part) for part in text.split(".") if part.isdigit())


def _bound_after(req: str, op: str) -> Optional[tuple[int, ...]]:
    """Return the version bound for ``op`` (``>=`` or ``<``) in *req*."""
    marker = f"{op}"
    idx = req.find(marker)
    if idx < 0:
        return None
    bound = req[idx + len(marker) :].split(",")[0].strip()
    return _version_tuple(bound)


class TestDependencyCap:
    """The pyemvue version constraint in pyproject.toml."""

    def test_pyproject_caps_pyemvue_below_0_19(self) -> None:
        """0.19 must not enter silently; upgrades need a deliberate unlock."""
        req = _pyemvue_requirement()
        assert "<0.19" in req, (
            f"pyemvue requirement {req!r} lacks an upper bound; a future "
            "`uv lock --upgrade` would silently pull in 0.19"
        )

    def test_installed_pyemvue_satisfies_declared_constraint(self) -> None:
        """The installed distribution must sit inside the declared window."""
        installed = dist_version("pyemvue")
        req = _pyemvue_requirement()
        lower = _bound_after(req, ">=")
        upper = _bound_after(req, "<")
        installed_tuple = _version_tuple(installed)
        if lower is not None:
            assert installed_tuple >= lower, f"{installed} < {req!r} lower bound"
        if upper is not None:
            assert installed_tuple < upper, f"{installed} >= {req!r} upper bound"


class TestEnumSurface:
    """Enum values the API calls pass through verbatim."""

    @pytest.mark.parametrize(
        ("member", "expected"),
        [
            (Scale.SECOND, "1S"),
            (Scale.MINUTES_15, "15MIN"),
            (Unit.KWH, "KilowattHours"),
        ],
    )
    def test_api_enum_values(self, member: object, expected: str) -> None:
        """hourly_fetch and tou_reporter pass these exact strings."""
        assert member.value == expected

    def test_unit_watts_stays_removed(self) -> None:
        """The KWH-only stance: Unit.WATTS must not reappear."""
        assert not hasattr(Unit, "WATTS")


class TestLoginSurface:
    """vue_init's token login first, password fallback second."""

    @pytest.mark.parametrize(
        "kwarg",
        [
            "username",
            "password",
            "id_token",
            "access_token",
            "refresh_token",
            "token_storage_file",
        ],
    )
    def test_login_accepts_solara_kwargs(self, kwarg: str) -> None:
        """Every keyword vue_session.py passes must exist on login()."""
        assert kwarg in inspect.signature(PyEmVue.login).parameters


def _legacy_device_json() -> dict:
    """One ZIG001 monitor in the shape the customers/devices endpoint returns."""
    return {
        "deviceGid": 123456,
        "manufacturerDeviceId": "ZIG001-abc",
        "model": "ZIG001",
        "firmware": "1.2.3",
        "deviceConnected": {"connected": True},
        "channels": [
            {
                "deviceGid": 123456,
                "channelNum": "1,2,3",
                "name": "Home",
                "channelMultiplier": 1.0,
                "channelTypeGid": 1,
            }
        ],
    }


class TestDeviceParsing:
    """get_devices() JSON parsing behind vue_session.get_device_info."""

    def test_channels_stay_a_list(self) -> None:
        """The filter and iteration in get_device_info need a list of channels."""
        dev = VueDevice().from_json_dictionary(_legacy_device_json())
        assert dev.device_gid == 123456
        assert dev.model == "ZIG001"
        assert dev.connected is True
        assert isinstance(dev.channels, list)
        assert len(dev.channels) == 1
        chan = dev.channels[0]
        assert isinstance(chan, VueDeviceChannel)
        assert chan.channel_num == "1,2,3"
        assert chan.name == "Home"
        assert chan.device_gid == 123456


def _stubbed_vue(payload: dict) -> PyEmVue:
    """A PyEmVue whose auth records requests and returns *payload*."""
    vue = PyEmVue()
    vue.auth = MagicMock()
    vue.auth.request.return_value.json.return_value = payload
    vue.auth.request.return_value.text = json.dumps(payload)
    return vue


class TestChartUsage:
    """The get_chart_usage call hourly_fetch and tou_reporter make."""

    def test_signature_keeps_positional_channel_and_kwargs(self) -> None:
        """Both call sites pass channel positionally, scale/unit by keyword."""
        params = inspect.signature(PyEmVue.get_chart_usage).parameters
        assert list(params)[:2] == ["self", "channel"]
        for kwarg in ("start", "end", "scale", "unit"):
            assert kwarg in params

    @pytest.mark.parametrize("scale", [Scale.SECOND, Scale.MINUTES_15])
    def test_request_url_and_return_tuple(self, scale: Scale) -> None:
        """SECOND feeds EnergyCache; MINUTES_15 feeds TOU reports."""
        payload = {
            "firstUsageInstant": "2026-12-04T12:00:00Z",
            "usageList": [0.001, 0.002, None],
        }
        vue = _stubbed_vue(payload)
        chan = VueDevice().from_json_dictionary(_legacy_device_json()).channels[0]
        start = datetime.datetime(2026, 12, 4, 12, 0, tzinfo=datetime.timezone.utc)
        end = start + datetime.timedelta(hours=1)

        usage, usage_start = vue.get_chart_usage(
            chan, start, end, scale=scale.value, unit=Unit.KWH.value
        )

        assert usage == payload["usageList"]
        assert usage_start is not None
        assert usage_start.tzinfo is not None

        method, url = vue.auth.request.call_args[0]
        assert method == "get"
        assert "apiMethod=getChartUsage" in url
        assert "deviceGid=123456" in url
        assert "channel=1,2,3" in url
        assert f"scale={scale.value}" in url
        assert f"energyUnit={Unit.KWH.value}" in url
