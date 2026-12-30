from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
from unittest.mock import MagicMock, Mock

import pytest

import basic
from config_manager import ConfigManager
from display_adapter import MockDisplay
import flights
from flights import (
    RecentFlightCache,
    gather_flights_within_radius,
    get_adsb_request_interval,
    parse_flight_interval_env,
)
from screen_arbiter import ScreenArbiter


ROOT = Path(__file__).resolve().parents[1]


def _make_flight_manager(
    *,
    epd=None,
    flight_check_interval=10,
    flight_active_check_interval=2,
    min_refresh_interval=30,
    flight_mode_cooldown=30,
):
    manager = basic.DisplayManager.__new__(basic.DisplayManager)
    manager.epd = epd if epd is not None else MockDisplay()
    manager.flight_check_interval = flight_check_interval
    manager.flight_active_check_interval = flight_active_check_interval
    manager.min_refresh_interval = min_refresh_interval
    manager.flight_mode_duration = 30
    manager.flight_mode_cooldown = flight_mode_cooldown
    manager.flight_screen_priority = 50
    manager.in_flight_mode = False
    manager.flight_mode_start = None
    manager.last_flight_mode_end = None
    manager.last_flight_update = None
    manager.last_display_update = None
    manager.current_display_mode = None
    manager._active_flights_present = False
    manager._flight_lock = threading.Lock()
    manager._display_lock = threading.Lock()
    manager.screen_arbiter = ScreenArbiter()
    manager.recent_flights = RecentFlightCache()
    manager.flight_statistics = None
    manager.flight_getter = None
    return manager


def test_get_adsb_request_interval_switches_between_idle_and_active_with_1s_floor(
    monkeypatch,
):
    monkeypatch.setattr(flights, "ADSB_REQUEST_INTERVAL", 15)
    monkeypatch.setattr(flights, "flight_active_check_interval", 2)

    assert get_adsb_request_interval(5) == 15
    assert get_adsb_request_interval(5, active=False) == 15
    assert get_adsb_request_interval(5, active=True) == 2
    assert get_adsb_request_interval(5, active=True, active_check_interval=3) == 3
    assert get_adsb_request_interval(5, active=True, active_check_interval=0) == 1
    assert get_adsb_request_interval(5, active=True, active_check_interval=-4) == 1


def test_parse_flight_interval_env_clamps_and_handles_invalid_values(monkeypatch):
    monkeypatch.delenv("flight_active_check_interval", raising=False)
    assert parse_flight_interval_env("flight_active_check_interval", 2) == 2

    monkeypatch.setenv("flight_active_check_interval", "0")
    assert parse_flight_interval_env("flight_active_check_interval", 2) == 1

    monkeypatch.setenv("flight_active_check_interval", "-7")
    assert parse_flight_interval_env("flight_active_check_interval", 2) == 1

    monkeypatch.setenv("flight_active_check_interval", "not-a-number")
    assert parse_flight_interval_env("flight_active_check_interval", 2) == 2

    monkeypatch.setenv("flight_active_check_interval", "4")
    assert parse_flight_interval_env("flight_active_check_interval", 2) == 4


def test_gather_flights_switches_to_active_interval_for_nearby_flights_and_returns_to_idle(
    monkeypatch,
):
    monkeypatch.setattr(flights, "ADSB_REQUEST_INTERVAL", 15)
    # 50.8903, 4.3517 is ~4.45 km north of 50.8503, 4.3517 (just outside 3 km, inside 6 km).
    # 50.8603, 4.3517 is ~1.11 km north of 50.8503, 4.3517 (inside 3 km).
    payloads = iter(
        [
            {"ac": []},
            {
                "ac": [
                    {
                        "hex": "abc123",
                        "flight": "BEL123 ",
                        "lat": 50.8903,
                        "lon": 4.3517,
                        "alt_baro": 4500,
                    }
                ]
            },
            {
                "ac": [
                    {
                        "hex": "abc123",
                        "flight": "BEL123 ",
                        "lat": 50.8603,
                        "lon": 4.3517,
                        "alt_baro": 3200,
                    }
                ]
            },
            {"ac": []},
        ]
    )
    fetch_calls = []

    def fake_fetch(lat, lon, radius):
        fetch_calls.append((lat, lon, radius))
        return next(payloads)

    monkeypatch.setattr(flights, "fetch_adsb_point", fake_fetch)
    cooldown = [False]

    getter = gather_flights_within_radius(
        50.8503,
        4.3517,
        radius=6,
        distance_threshold=3,
        flight_check_interval=5,
        active_check_interval=2,
        is_cooldown_active=lambda: cooldown[0],
        start_thread=False,
    )

    assert getter.get_request_interval() == 15
    assert getter.poll_once(100.0) is True
    assert len(fetch_calls) == 1
    assert getter.has_nearby_flights() is False
    assert getter.get_request_interval() == 15

    # Still idle: must not poll again after only 5 seconds.
    assert getter.poll_once(105.0) is False
    assert len(fetch_calls) == 1

    # After idle interval (15s), aircraft appears just outside the 3 km threshold.
    assert getter.poll_once(115.0) is True
    assert len(fetch_calls) == 2
    assert getter.has_nearby_flights() is True
    assert getter() == []
    assert getter.get_request_interval() == 2

    # Active polling respects the 2s interval (too early at +1s, allowed at +2s).
    assert getter.poll_once(116.0) is False
    assert getter.poll_once(117.0) is True
    assert len(fetch_calls) == 3
    in_range = getter()
    assert len(in_range) == 1
    assert in_range[0]["callsign"] == "BEL123"
    assert in_range[0]["altitude"] == 3200

    # Entering cooldown immediately returns ADS-B polling to idle even while flight is present.
    cooldown[0] = True
    assert getter.get_request_interval() == 15
    assert getter.poll_once(119.0) is False
    assert len(fetch_calls) == 3

    # Leaving cooldown resumes active polling; when aircraft leaves, polling returns to idle.
    cooldown[0] = False
    assert getter.get_request_interval() == 2
    assert getter.poll_once(119.0) is True
    assert len(fetch_calls) == 4
    assert getter.has_nearby_flights() is False
    assert getter.get_request_interval() == 15
    assert getter.poll_once(121.0) is False


def test_gather_flights_clamps_active_interval_to_1s_and_ignores_ground_aircraft(
    monkeypatch,
):
    monkeypatch.setattr(flights, "ADSB_REQUEST_INTERVAL", 15)
    payloads = iter(
        [
            {
                "ac": [
                    {
                        "hex": "gnd1",
                        "flight": "GND1",
                        "lat": 50.8603,
                        "lon": 4.3517,
                        "alt_baro": "ground",
                    }
                ]
            },
            {
                "ac": [
                    {
                        "hex": "air1",
                        "flight": "AIR1",
                        "lat": 50.8603,
                        "lon": 4.3517,
                        "alt_baro": 2500,
                    }
                ]
            },
            {"ac": []},
        ]
    )
    fetch_calls = []
    monkeypatch.setattr(
        flights,
        "fetch_adsb_point",
        lambda lat, lon, radius: fetch_calls.append(1) or next(payloads),
    )

    getter = gather_flights_within_radius(
        50.8503,
        4.3517,
        radius=6,
        distance_threshold=3,
        flight_check_interval=5,
        active_check_interval=0,
        start_thread=False,
    )

    assert getter.poll_once(100.0) is True
    assert getter.has_nearby_flights() is False
    assert getter.get_request_interval() == 15

    assert getter.poll_once(115.0) is True
    assert getter.has_nearby_flights() is True
    assert getter.get_request_interval() == 1
    assert getter.poll_once(115.5) is False
    assert getter.poll_once(116.0) is True
    assert len(fetch_calls) == 3


def test_display_manager_switches_polling_interval_for_active_flights_departure_and_cooldown(
    monkeypatch,
):
    monkeypatch.setattr(basic, "enhance_flight_data", lambda flight: dict(flight))
    rendered = []
    monkeypatch.setattr(
        basic,
        "update_display_with_flights",
        lambda epd, flights_list: rendered.append(flights_list[0]["last_distance"]),
    )

    manager = _make_flight_manager(
        flight_check_interval=10,
        flight_active_check_interval=2,
    )
    nearby = [False]
    current_flights = [[]]

    def getter():
        return list(current_flights[0])

    getter.has_nearby_flights = lambda: nearby[0]
    manager.flight_getter = getter

    t0 = datetime(2026, 12, 30, 10, 0, 0)
    # Idle with no flights
    assert manager._check_flights_once(t0) == 10
    assert rendered == []

    # Flight detected just outside radius: switches to active interval even before entering 3 km.
    nearby[0] = True
    assert manager._get_flight_check_interval(t0 + timedelta(seconds=1)) == 2
    assert manager._check_flights_once(t0 + timedelta(seconds=2)) == 2
    assert rendered == []

    # Flight enters radius: enters flight mode, renders, and stays at active 2s interval.
    current_flights[0] = [
        {"hex": "a1", "callsign": "BEL1", "altitude": 3000, "last_distance": 2.4}
    ]
    assert manager._check_flights_once(t0 + timedelta(seconds=4)) == 2
    assert manager.in_flight_mode is True
    assert rendered == [2.4]

    # Partial-refresh display updates again on the next active 2s tick with fresh data.
    current_flights[0] = [
        {"hex": "a1", "callsign": "BEL1", "altitude": 2800, "last_distance": 1.8}
    ]
    assert manager._check_flights_once(t0 + timedelta(seconds=6)) == 2
    assert rendered == [2.4, 1.8]

    # Flight leaves radius and outer search zone: returns immediately to idle 10s interval.
    current_flights[0] = []
    nearby[0] = False
    assert manager._check_flights_once(t0 + timedelta(seconds=8)) == 10
    assert manager._get_flight_check_interval(t0 + timedelta(seconds=8)) == 10

    # Flight returns, then cooldown starts: polling drops back to idle and skips getter.
    current_flights[0] = [
        {"hex": "a2", "callsign": "BEL2", "altitude": 3500, "last_distance": 1.5}
    ]
    nearby[0] = True
    assert manager._check_flights_once(t0 + timedelta(seconds=18)) == 2
    assert rendered == [2.4, 1.8, 1.5]

    manager.in_flight_mode = False
    manager.last_flight_mode_end = t0 + timedelta(seconds=20)
    manager._active_flights_present = False
    assert manager._is_in_flight_cooldown(t0 + timedelta(seconds=21)) is True
    assert manager._get_flight_check_interval(t0 + timedelta(seconds=21)) == 10

    getter_calls_during_cooldown = []
    manager.flight_getter = lambda: getter_calls_during_cooldown.append(1) or current_flights[0]
    cooldown_sleep = manager._check_flights_once(t0 + timedelta(seconds=21))
    assert cooldown_sleep == 29
    assert getter_calls_during_cooldown == []


def test_non_partial_display_throttles_in_flight_redraws_to_min_refresh_interval(
    monkeypatch,
):
    class FullRefreshOnlyDisplay:
        height = 250
        width = 122
        is_bw_display = False

    monkeypatch.setattr(basic, "enhance_flight_data", lambda flight: dict(flight))
    rendered = []
    monkeypatch.setattr(
        basic,
        "update_display_with_flights",
        lambda epd, flights_list: rendered.append(flights_list[0]["last_distance"]),
    )

    manager = _make_flight_manager(
        epd=FullRefreshOnlyDisplay(),
        flight_check_interval=10,
        flight_active_check_interval=2,
        min_refresh_interval=30,
    )
    current_flights = [
        {"hex": "a1", "callsign": "BEL1", "altitude": 3000, "last_distance": 2.1}
    ]
    manager.flight_getter = lambda: list(current_flights)

    t0 = datetime(2026, 12, 30, 10, 0, 0)
    # Initial entry draws immediately.
    assert manager._check_flights_once(t0) == 2
    assert rendered == [2.1]

    # Active poll 2s later still runs, but skips redraw on non-partial display.
    current_flights[0] = {
        "hex": "a1",
        "callsign": "BEL1",
        "altitude": 2900,
        "last_distance": 1.6,
    }
    assert manager._check_flights_once(t0 + timedelta(seconds=2)) == 2
    assert rendered == [2.1]

    # Once min_refresh_interval has passed, redraws again.
    current_flights[0] = {
        "hex": "a1",
        "callsign": "BEL1",
        "altitude": 2700,
        "last_distance": 1.1,
    }
    assert manager._check_flights_once(t0 + timedelta(seconds=30)) == 2
    assert rendered == [2.1, 1.1]


def test_initialize_flight_monitoring_passes_active_interval_and_cooldown_callback(
    monkeypatch,
):
    captured = {}

    def fake_gather(*args, **kwargs):
        captured["args"] = args
        captured["kwargs"] = kwargs
        return lambda: []

    class DummyThread:
        def __init__(self, target, name, daemon):
            self.started = False

        def start(self):
            self.started = True

    monkeypatch.setattr(basic, "gather_flights_within_radius", fake_gather)
    monkeypatch.setattr(basic.threading, "Thread", DummyThread)

    manager = _make_flight_manager(
        flight_check_interval=12,
        flight_active_check_interval=3,
    )
    manager.coordinates_lat = 50.85
    manager.coordinates_lng = 4.35
    manager.initialize_flight_monitoring()

    assert captured["kwargs"]["flight_check_interval"] == 12
    assert captured["kwargs"]["active_check_interval"] == 3
    assert captured["kwargs"]["is_cooldown_active"] == manager._is_in_flight_cooldown


@pytest.mark.parametrize(
    "env_overrides,expected",
    [
        ({}, [5, 5, 2, 2]),
        ({"flight_check_interval": "0", "flight_active_check_interval": "-3"}, [1, 1, 1, 1]),
        (
            {"flight_check_interval": "12", "flight_active_check_interval": "3"},
            [12, 12, 3, 3],
        ),
        (
            {"flight_check_interval": "bad", "flight_active_check_interval": "oops"},
            [5, 5, 2, 2],
        ),
    ],
)
def test_display_manager_reconciles_flight_interval_defaults_and_clamping(
    tmp_path, env_overrides, expected
):
    environment = dict(os.environ)
    environment.pop("flight_check_interval", None)
    environment.pop("flight_active_check_interval", None)
    environment.update(
        {
            "PYTHONPATH": str(ROOT),
            "PYTHONDONTWRITEBYTECODE": "1",
            "display_file_logging": "false",
            "weather_enabled": "false",
            "transit_enabled": "false",
            "flights_enabled": "false",
            "iss_enabled": "false",
            "aeroapi_enabled": "false",
            "ynab_enabled": "false",
            "calendar_enabled": "false",
            "rss_watch_enabled": "false",
            "breaking_news_enabled": "false",
            "home_assistant_enabled": "false",
            "token_usage_enabled": "false",
            "display_override_enabled": "false",
            "flight_statistics_db": str(tmp_path / "statistics.sqlite3"),
            **env_overrides,
        }
    )
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import json, basic; "
            "from display_adapter import MockDisplay; "
            "manager = basic.DisplayManager(MockDisplay()); "
            "print(json.dumps(["
            "basic.flight_check_interval, "
            "manager.flight_check_interval, "
            "basic.flight_active_check_interval, "
            "manager.flight_active_check_interval"
            "])); "
            "manager.cleanup()",
        ],
        cwd=tmp_path,
        env=environment,
        text=True,
        capture_output=True,
        timeout=20,
    )

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == expected


def test_config_manager_reads_flight_active_check_interval_from_env_example(
    tmp_path, monkeypatch
):
    display_dir = tmp_path / "display_programme"
    display_dir.mkdir(parents=True)
    (display_dir / ".env.example").write_text(
        (ROOT / ".env.example").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    (display_dir / ".env").write_text(
        "flight_check_interval=10\nflight_active_check_interval=1\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(Path, "home", lambda: tmp_path)

    manager = ConfigManager()
    _, variables = manager.read_config("display_env", verbose=True)

    assert variables["flight_active_check_interval"]["value"] == "1"
    assert variables["flight_active_check_interval"]["example"] == "2"
    assert "minimum 1" in variables["flight_active_check_interval"]["explanation"]


def test_active_ticks_enrich_same_flight_once_while_updating_telemetry(monkeypatch):
    enrich_calls = []

    def fake_enhance(flight):
        enrich_calls.append(flight["callsign"].strip())
        updated = dict(flight)
        updated["origin"] = {"code_iata": "BRU"}
        updated["destination"] = {"code_iata": "FCO"}
        updated["operator_name"] = "Brussels Airlines"
        return updated

    monkeypatch.setattr(basic, "enhance_flight_data", fake_enhance)
    rendered = []
    monkeypatch.setattr(
        basic,
        "update_display_with_flights",
        lambda epd, flights_list: rendered.append(dict(flights_list[0])),
    )

    manager = _make_flight_manager(
        flight_check_interval=10,
        flight_active_check_interval=2,
    )
    current_flights = [
        {"hex": "a1", "callsign": "BEL1", "altitude": 3000, "last_distance": 2.4}
    ]
    manager.flight_getter = lambda: [dict(f) for f in current_flights]

    t0 = datetime(2026, 12, 30, 10, 0, 0)
    assert manager._check_flights_once(t0) == 2

    # Second tick 2s later updates telemetry without re-calling enhance_flight_data.
    current_flights[0] = {
        "hex": "a1",
        "callsign": "BEL1",
        "altitude": 2500,
        "last_distance": 1.6,
    }
    assert manager._check_flights_once(t0 + timedelta(seconds=2)) == 2
    assert enrich_calls == ["BEL1"]
    assert len(rendered) == 2
    assert rendered[1]["altitude"] == 2500
    assert rendered[1]["last_distance"] == 1.6
    assert rendered[1]["origin"] == {"code_iata": "BRU"}
    assert rendered[1]["destination"] == {"code_iata": "FCO"}

    # After encounter TTL expires, the flight is enriched fresh again.
    assert manager._check_flights_once(t0 + timedelta(seconds=605)) == 2
    assert enrich_calls == ["BEL1", "BEL1"]
