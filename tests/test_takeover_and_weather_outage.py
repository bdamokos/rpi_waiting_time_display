import threading
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import basic
import bus_service
import weather.display as weather_display
from display_adapter import MockDisplay
from screen_arbiter import ScreenArbiter
from weather.models import (
    CurrentWeather,
    DailyForecast,
    WeatherCondition,
    WeatherData,
)

BUS = [{"line": "56", "times": ["4'"], "colors": [("black", 1.0)]}]


@pytest.fixture(autouse=True)
def isolated_output(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)


@pytest.fixture
def manager(monkeypatch):
    monkeypatch.setattr(basic, "transit_enabled", True)
    monkeypatch.setattr(basic, "weather_enabled", True)
    shown = []
    monkeypatch.setattr(
        basic, "update_display", lambda *a, **k: shown.append("transit")
    )
    monkeypatch.setattr(
        basic, "draw_weather_display", lambda *a, **k: shown.append("weather")
    )
    buses = basic.BusManager.__new__(basic.BusManager)
    buses._lock = threading.Lock()
    buses.bus_service = MagicMock()
    buses.bus_service.get_waiting_times.return_value = (BUS, None, "Stop")
    buses.bus_data = {"data": BUS, "error_message": None, "stop_name": "Stop"}

    result = basic.DisplayManager.__new__(basic.DisplayManager)
    result.epd = MagicMock()
    result.screen_arbiter = ScreenArbiter()
    result.bus_manager = buses
    result.weather_manager = SimpleNamespace(get_weather_data=lambda: object())
    result.display_schedule = SimpleNamespace(mode_at=lambda now: "transit")
    result.display_interval = 30
    result.prefetch_done = True
    result.current_display_mode = None
    result.in_weather_mode = False
    result._display_lock = threading.Lock()
    result._prefetch_lock = threading.Lock()
    result.shown = shown
    return result


def test_buses_are_refreshed_when_a_long_takeover_ends(manager):
    manager.bus_manager.last_update = datetime.now() - timedelta(minutes=5)

    assert manager._force_display_update()

    assert manager.shown == ["transit"]
    assert manager.prefetch_done is False


def test_recent_buses_are_not_fetched_again(manager):
    manager.bus_manager.last_update = datetime.now() - timedelta(seconds=5)

    assert manager._force_display_update()

    assert manager.shown == ["transit"]
    manager.bus_manager.bus_service.get_waiting_times.assert_not_called()


def test_buses_are_not_fetched_while_another_screen_is_showing(manager):
    manager.bus_manager.last_update = datetime.now() - timedelta(minutes=5)
    manager.screen_arbiter.claim("other", 50, 60)

    assert not manager._force_display_update()

    manager.bus_manager.bus_service.get_waiting_times.assert_not_called()


@pytest.mark.parametrize("mode", ["weather", "ynab-always", "token-always"])
def test_other_scheduled_screens_do_not_wait_for_buses(manager, mode):
    manager.bus_manager.last_update = datetime.now() - timedelta(minutes=5)
    manager._scheduled_mode = lambda now: mode
    manager._draw_ynab = lambda now: True
    manager._draw_token_usage = lambda now, require_active: True

    assert manager._force_display_update()

    manager.bus_manager.bus_service.get_waiting_times.assert_not_called()


def test_weather_is_unavailable_before_the_first_fetch(monkeypatch):
    monkeypatch.setattr(basic, "WeatherService", MagicMock())

    assert not basic.WeatherManager().get_weather_data().available


@pytest.fixture
def failed_weather():
    service = weather_display.WeatherService.__new__(weather_display.WeatherService)
    service._backoff = MagicMock()
    service._backoff.should_retry.return_value = True
    service.provider = MagicMock()
    service.provider.get_weather.side_effect = RuntimeError("504")
    return service


@pytest.mark.parametrize("backing_off", [False, True])
def test_weather_outage_draws_a_screen_without_readings(
    failed_weather, backing_off, monkeypatch
):
    failed_weather._backoff.should_retry.return_value = not backing_off
    failed_weather._backoff.get_retry_time_str.return_value = "12:00:00"
    data = failed_weather.get_weather_data()
    drawn = []
    real_text = weather_display.ImageDraw.ImageDraw.text
    monkeypatch.setattr(
        weather_display.ImageDraw.ImageDraw,
        "text",
        lambda self, xy, text, *a, **k: drawn.append(text)
        or real_text(self, xy, text, *a, **k),
    )
    display = MockDisplay()
    display.displayPartial = MagicMock()

    weather_display.draw_weather_display(display, data)

    display.displayPartial.assert_called_once()
    assert "Weather unavailable" in drawn
    assert not any("0.0" in text for text in drawn)


def test_bus_screen_omits_placeholder_weather(failed_weather, monkeypatch):
    monkeypatch.setattr(bus_service, "weather_enabled", True)
    drawn = []
    real_text = bus_service.ImageDraw.ImageDraw.text
    monkeypatch.setattr(
        bus_service.ImageDraw.ImageDraw,
        "text",
        lambda self, xy, text, *a, **k: drawn.append(text)
        or real_text(self, xy, text, *a, **k),
    )
    display = MockDisplay()
    display.displayPartial = MagicMock()

    bus_service.update_display(
        display, failed_weather.get_weather_data(), BUS, None, "Stop"
    )

    display.displayPartial.assert_called_once()
    assert "0.0°" not in drawn


def test_missing_sun_times_do_not_stop_the_weather_screen(monkeypatch):
    # The real lookup downloads an ephemeris file.
    monkeypatch.setattr(
        weather_display, "get_moon_phase", lambda: {"emoji": "o", "name": "Full"}
    )
    condition = WeatherCondition(description="Cloudy", icon="cloud")
    data = WeatherData(
        current=CurrentWeather(
            temperature=4, feels_like=2, humidity=80, pressure=1010,
            condition=condition,
        ),
        daily_forecast=[
            DailyForecast(
                date=datetime.now(), min_temp=1, max_temp=5, condition=condition
            )
        ],
    )
    display = MockDisplay()
    display.displayPartial = MagicMock()

    weather_display.draw_weather_display(display, data)

    display.displayPartial.assert_called_once()
