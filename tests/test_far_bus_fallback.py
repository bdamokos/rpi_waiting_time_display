import threading
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import basic
from bus_service import (
    filter_valid_bus_data,
    has_nearby_bus_arrival,
    is_valid_bus_time,
    parse_bus_wait_minutes,
)
from config_manager import ConfigManager
from screen_arbiter import ScreenArbiter
from vacation_privacy import VacationPrivacyMode


def _bus(times, line="64"):
    return {"line": line, "times": list(times), "colors": [("black", 1.0)]}


def _make_manager(monkeypatch, bus_data, *, max_wait=60, weather_enabled=True, privacy=None):
    monkeypatch.setattr(basic, "transit_enabled", True)
    monkeypatch.setattr(basic, "weather_enabled", weather_enabled)
    shown = []

    def fake_transit(epd, weather, buses, error, stop, set_base_image=False):
        shown.append(("transit", set_base_image, buses))

    def fake_weather(epd, weather, set_base_image=False):
        shown.append(("weather", set_base_image))

    monkeypatch.setattr(basic, "update_display", fake_transit)
    monkeypatch.setattr(basic, "draw_weather_display", fake_weather)

    buses = basic.BusManager.__new__(basic.BusManager)
    buses._lock = threading.Lock()
    buses.bus_service = MagicMock()
    buses.bus_data = {"data": bus_data, "error_message": None, "stop_name": "Stop"}
    buses.last_update = datetime.now()

    manager = basic.DisplayManager.__new__(basic.DisplayManager)
    manager.epd = MagicMock()
    manager.screen_arbiter = ScreenArbiter()
    manager.bus_manager = buses
    manager.weather_manager = SimpleNamespace(get_weather_data=lambda: object())
    manager.display_schedule = SimpleNamespace(mode_at=lambda now: "auto")
    manager.display_interval = 90
    manager.prefetch_done = True
    manager.current_display_mode = None
    manager.current_token_view = None
    manager.current_ynab_view = None
    manager.in_weather_mode = False
    manager.update_count = 0
    manager.last_weather_data = None
    manager.last_weather_update = None
    manager.last_display_update = None
    manager._display_lock = threading.Lock()
    manager._prefetch_lock = threading.Lock()
    manager.max_bus_wait_minutes = max_wait
    if privacy is not None:
        manager.vacation_privacy = privacy
    manager.shown = shown
    return manager


@pytest.mark.parametrize(
    "token,expected",
    [
        ("5'", 5),
        ("5", 5),
        ("0'", 0),
        ("0", 0),
        ("↓↓", 0),
        ("⚡↓↓", 0),
        ("⚡5'", 5),
        ("⚡ 5'", 5),
        ("⚡0'", 0),
        ("🕒120'", 120),
        ("🕒120", 120),
        ("🕒 180'", 180),
        ("-2'", -2),
        ("15 min", 15),
        (12, 12),
    ],
)
def test_parse_bus_wait_minutes_valid_tokens(token, expected):
    assert is_valid_bus_time(token) is True
    assert parse_bus_wait_minutes(token) == expected


@pytest.mark.parametrize("token", [None, "", "   ", "--", " -- ", "⚡--", "🕒--", True])
def test_placeholder_bus_time_tokens_are_invalid(token):
    assert is_valid_bus_time(token) is False
    assert parse_bus_wait_minutes(token) is None


@pytest.mark.parametrize("token", ["Due", "soon", "06:15", "??"])
def test_unparseable_bus_time_tokens_are_never_treated_as_far_away(token):
    assert is_valid_bus_time(token) is True
    assert parse_bus_wait_minutes(token) is None
    assert has_nearby_bus_arrival([_bus([token])], max_wait_minutes=30) is True


def test_configured_max_bus_wait_minutes(monkeypatch):
    monkeypatch.delenv("max_bus_wait_minutes", raising=False)
    assert basic._configured_max_bus_wait_minutes() == 60

    monkeypatch.setenv("max_bus_wait_minutes", "")
    assert basic._configured_max_bus_wait_minutes() == 60

    monkeypatch.setenv("max_bus_wait_minutes", "45")
    assert basic._configured_max_bus_wait_minutes() == 45

    monkeypatch.setenv("max_bus_wait_minutes", "0")
    assert basic._configured_max_bus_wait_minutes() is None

    monkeypatch.setenv("max_bus_wait_minutes", "-15")
    assert basic._configured_max_bus_wait_minutes() is None

    monkeypatch.setenv("max_bus_wait_minutes", "not-a-number")
    assert basic._configured_max_bus_wait_minutes() == 60


def test_env_example_documents_max_bus_wait_minutes():
    env_example = (Path(__file__).resolve().parents[1] / ".env.example").read_text()
    parsed = ConfigManager._parse_env_example(ConfigManager.__new__(ConfigManager), env_example)

    assert parsed["max_bus_wait_minutes"]["value"] == "60"
    assert parsed["max_bus_wait_minutes"]["explanation"]


@pytest.mark.parametrize("update_path", ["force", "periodic"])
@pytest.mark.parametrize(
    "bus_data",
    [
        [_bus(["🕒120'", "🕒150'"])],
        [_bus(["180'"])],
        [_bus(["--", "🕒240'"])],
        [_bus(["🕒120'"], line="64"), _bus(["180'"], line="59")],
    ],
)
def test_far_scheduled_arrivals_switch_to_weather(monkeypatch, update_path, bus_data):
    manager = _make_manager(monkeypatch, bus_data, max_wait=60)

    if update_path == "force":
        assert manager._force_display_update()
    else:
        assert manager._run_periodic_display_update(datetime.now())

    assert manager.shown == [("weather", True)]
    assert manager.in_weather_mode is True
    assert manager.current_display_mode == "weather"


@pytest.mark.parametrize("update_path", ["force", "periodic"])
@pytest.mark.parametrize(
    "bus_data",
    [
        [_bus(["5'"])],
        [_bus(["⚡5'"])],
        [_bus(["60'"])],
        [_bus(["↓↓"])],
        [_bus(["⚡↓↓"])],
        [_bus(["0'"])],
        [_bus(["Due"])],
        [_bus(["10'", "🕒180'"])],
        [_bus(["--", "12'"])],
        [_bus(["🕒180'"], line="64"), _bus(["15'"], line="59")],
    ],
)
def test_nearby_mixed_and_imminent_arrivals_stay_in_transit(
    monkeypatch, update_path, bus_data
):
    manager = _make_manager(monkeypatch, bus_data, max_wait=60)

    if update_path == "force":
        assert manager._force_display_update()
    else:
        assert manager._run_periodic_display_update(datetime.now())

    assert len(manager.shown) == 1
    assert manager.shown[0][0] == "transit"
    assert manager.in_weather_mode is False
    assert manager.current_display_mode == "transit"


@pytest.mark.parametrize("update_path", ["force", "periodic"])
def test_placeholder_only_arrivals_fall_back_to_weather(monkeypatch, update_path):
    manager = _make_manager(monkeypatch, [_bus(["--", ""])], max_wait=60)

    if update_path == "force":
        assert manager._force_display_update()
    else:
        assert manager._run_periodic_display_update(datetime.now())

    assert manager.shown == [("weather", True)]
    assert manager.in_weather_mode is True
    assert manager.current_display_mode == "weather"


def test_periodic_updates_switch_to_weather_at_night_and_back_in_morning(monkeypatch):
    manager = _make_manager(monkeypatch, [_bus(["8'"])], max_wait=60)

    assert manager._run_periodic_display_update(datetime.now())
    assert manager.shown[-1][0] == "transit"
    assert manager.current_display_mode == "transit"

    manager.bus_manager.bus_data["data"] = [_bus(["🕒240'"])]
    assert manager._run_periodic_display_update(datetime.now())
    assert manager.shown[-1] == ("weather", True)
    assert manager.in_weather_mode is True

    assert manager._run_periodic_display_update(datetime.now())
    assert manager.shown[-1] == ("weather", False)

    manager.bus_manager.bus_data["data"] = [_bus(["45'"])]
    assert manager._run_periodic_display_update(datetime.now())
    assert manager.shown[-1][0] == "transit"
    assert manager.shown[-1][1] is True
    assert manager.in_weather_mode is False


def test_disabling_threshold_keeps_far_arrivals_in_transit(monkeypatch):
    manager = _make_manager(monkeypatch, [_bus(["🕒240'"])], max_wait=None)

    assert manager._force_display_update()
    assert manager.shown[0][0] == "transit"


def test_far_arrivals_stay_in_transit_when_weather_fallback_unavailable(monkeypatch):
    manager = _make_manager(
        monkeypatch, [_bus(["🕒240'"])], max_wait=60, weather_enabled=False
    )

    assert manager._force_display_update()
    assert manager.shown[0][0] == "transit"


def test_far_arrivals_respect_vacation_privacy_blocking_weather(monkeypatch):
    privacy = VacationPrivacyMode(
        enabled=True,
        sensitive_displays=("weather",),
        timezone="UTC",
        fallback_mode="transit",
    )
    manager = _make_manager(
        monkeypatch, [_bus(["🕒240'"])], max_wait=60, privacy=privacy
    )

    assert manager._force_display_update()
    assert manager.shown[0][0] == "transit"
    assert manager.current_display_mode == "transit"


def test_manual_transit_override_still_renders_far_arrivals_but_rejects_placeholders(
    monkeypatch,
):
    manager = _make_manager(monkeypatch, [_bus(["🕒240'"])], max_wait=60)
    assert manager.screen_arbiter.claim(manager.OVERRIDE_SCREEN_OWNER, 30, 300)

    rendered = manager._render_base_override(
        "transit", manager.OVERRIDE_SCREEN_OWNER, lambda: True
    )
    assert rendered is True
    assert manager.shown[0][0] == "transit"

    manager.bus_manager.bus_data["data"] = [_bus(["--"])]
    assert filter_valid_bus_data(manager.bus_manager.bus_data["data"]) == []
    rendered_placeholder = manager._render_base_override(
        "transit", manager.OVERRIDE_SCREEN_OWNER, lambda: True
    )
    assert rendered_placeholder is False


def test_periodic_update_keeps_message_only_end_of_service_lines(monkeypatch):
    ended_line = {
        "line": "64",
        "times": [""],
        "messages": ["End of service"],
        "colors": [("black", 1.0)],
    }
    manager = _make_manager(
        monkeypatch, [ended_line], max_wait=60, weather_enabled=False
    )

    assert manager._run_periodic_display_update(datetime.now())
    assert manager.shown[-1][0] == "transit"
    assert manager.shown[-1][2] == [ended_line]


def test_mixed_running_and_end_of_service_lines_both_remain_visible(monkeypatch):
    running_line = _bus(["5'"], line="59")
    ended_line = {
        "line": "64",
        "times": [""],
        "messages": ["End of service"],
        "colors": [("black", 1.0)],
    }
    manager = _make_manager(
        monkeypatch, [running_line, ended_line], max_wait=60, weather_enabled=True
    )

    assert manager._run_periodic_display_update(datetime.now())
    assert manager.shown[-1][0] == "transit"
    assert manager.shown[-1][2] == [running_line, ended_line]
