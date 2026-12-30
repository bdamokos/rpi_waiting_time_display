#!/usr/bin/python
# -*- coding:utf-8 -*-
import sys
import os
from pathlib import Path
import logging
from display_adapter import display_full_refresh, initialize_display, display_cleanup
import time
from datetime import datetime, timedelta
from weather.display import WeatherService, draw_weather_display
from bus_service import BusService, update_display
import importlib
import log_config
import random
import traceback
from debug_server import start_debug_server
from wifi_manager import is_connected, no_wifi_loop, get_hostname
from display_adapter import return_display_lock
import threading
import math
import sqlite3
from contextlib import nullcontext
from functools import partial
from flights import (
    DEFAULT_FLIGHT_ACTIVE_CHECK_INTERVAL,
    DEFAULT_FLIGHT_CHECK_INTERVAL,
    MIN_FLIGHT_CHECK_INTERVAL,
    RecentFlightCache,
    check_flights,
    enhance_flight_data,
    gather_flights_within_radius,
    parse_flight_interval_env,
    update_display_with_flights,
    update_display_with_recent_flights,
)
from flight_statistics import (
    FlightStatisticsStore,
    update_display_with_flight_records,
    update_display_with_flight_statistics,
)
from threading import Lock, Event
from PIL import Image
from token_display import draw_month_usage, draw_usage_limits, draw_usage_reset
from ynab_budget import (
    YnabBudgetClient,
    configured_views as configured_ynab_views,
    view_at as ynab_view_at,
)
from ynab_display import draw_ynab_view
from token_usage import (
    TokenUsageClient,
    configured_schedule,
    configured_token_views,
    token_view_at,
)
from vacation_privacy import VacationPrivacyMode
from screen_arbiter import ScreenArbiter
from rss_plugin import RSSPlugin
from breaking_news_plugin import BreakingNewsPlugin
from calendar_plugin import CalendarPlugin
from ynab_plugin import YnabGlancePlugin
from home_assistant_plugin import HomeAssistantPlugin
from display_override_api import DisplayOverrideServer
from plugins import DisplayOverride, PluginContext, PluginRegistry

logger = logging.getLogger(__name__)
# Set logging level for PIL.PngImagePlugin and urllib3.connectionpool to warning
logging.getLogger('PIL.PngImagePlugin').setLevel(logging.WARNING)
logging.getLogger('urllib3.connectionpool').setLevel(logging.WARNING)

display_lock = return_display_lock()  # Global lock for display operations

DISPLAY_REFRESH_INTERVAL = int(os.getenv("refresh_interval", 90))
DISPLAY_REFRESH_MINIMAL_TIME = int(os.getenv("refresh_minimal_time", 30))
DISPLAY_REFRESH_FULL_INTERVAL = int(os.getenv("refresh_full_interval", 3600))
WEATHER_UPDATE_INTERVAL = int(os.getenv("refresh_weather_interval", 600))
BUS_DATA_MAX_AGE = max(90, DISPLAY_REFRESH_INTERVAL)  # Ensure bus data doesn't become stale before next refresh

weather_enabled = True if os.getenv("weather_enabled", "true").lower() == "true" else False
transit_enabled = True if os.getenv("transit_enabled", "true").lower() == "true" else False

HOTSPOT_ENABLED = os.getenv('hotspot_enabled', 'true').lower() == 'true'
hostname = get_hostname()
HOTSPOT_SSID = os.getenv('hotspot_ssid', f'PiHotspot-{hostname}')
HOTSPOT_PASSWORD = os.getenv('hotspot_password', 'YourPassword')

DISPLAY_SCREEN_ROTATION = int(os.getenv('screen_rotation', 90))

# Default coordinates (Brussels)
DEFAULT_LAT = 50.8503
DEFAULT_LNG = 4.3517

try:
    COORDINATES_LAT = float(os.getenv('Coordinates_LAT', DEFAULT_LAT))
    COORDINATES_LNG = float(os.getenv('Coordinates_LNG', DEFAULT_LNG))
except (ValueError, TypeError):
    logger.warning("Invalid or missing coordinates, using default coordinates (Brussels)")
    COORDINATES_LAT = DEFAULT_LAT
    COORDINATES_LNG = DEFAULT_LNG

flights_enabled = True if os.getenv('flights_enabled', 'false').lower() == 'true' else False
aeroapi_enabled = True if os.getenv('aeroapi_enabled', 'false').lower() == 'true' else False
flight_check_interval = parse_flight_interval_env(
    'flight_check_interval', DEFAULT_FLIGHT_CHECK_INTERVAL
)
flight_active_check_interval = parse_flight_interval_env(
    'flight_active_check_interval', DEFAULT_FLIGHT_ACTIVE_CHECK_INTERVAL
)
FLIGHT_MAX_RADIUS = int(os.getenv('flight_max_radius', 3))
flight_altitude_convert_feet = True if os.getenv('flight_altitude_convert_feet', 'false').lower() == 'true' else False

iss_enabled = True if os.getenv('iss_enabled', 'true').lower() == 'true' else False

if not weather_enabled:
    logger.warning("Weather is not enabled, weather data will not be displayed. Please set OPENWEATHER_API_KEY in .env to enable it.")

class WeatherManager:
    def __init__(self):
        self.weather_service = WeatherService() if weather_enabled else None
        # Initialize with a default WeatherData object
        from weather.models import WeatherData, CurrentWeather, WeatherCondition
        self.weather_data = WeatherData(
            current=CurrentWeather(
                temperature=0.0,
                feels_like=0.0,
                humidity=0,
                pressure=0.0,
                condition=WeatherCondition(
                    description="Unknown",
                    icon="unknown"
                )
            ),
            is_day=True,
            available=False,
        )
        self.last_update = None
        self._lock = threading.Lock()
        self._thread = None
        self._stop_event = threading.Event()
        logger.info("WeatherManager initialized")

    def start(self):
        if weather_enabled and self.weather_service:
            logger.info("Starting weather manager thread...")
            self._thread = threading.Thread(target=self._update_weather, daemon=True)
            self._thread.start()
            logger.info("Weather manager thread started")
            # Get initial weather data
            logger.info("Getting initial weather data...")
            self._update_weather_once()
        else:
            logger.info("Weather manager not started (weather disabled or service unavailable)")

    def _update_weather_once(self):
        """Get weather data once"""
        try:
            if self.weather_service:
                logger.debug("Fetching new weather data...")
                new_data = self.weather_service.get_weather_data()
                logger.debug(f"Received weather data: {new_data}")
                
                # Add detailed logging for sunshine hours
                if new_data and new_data.daily_forecast:
                    logger.info(f"Number of daily forecasts: {len(new_data.daily_forecast)}")
                    for i, forecast in enumerate(new_data.daily_forecast):
                        logger.info(f"Day {i} sunshine duration: {forecast.sunshine_duration}")
                else:
                    logger.warning("No daily forecast data available")
                
                with self._lock:
                    if new_data:  # Only update if we got valid data
                        self.weather_data = new_data
                        self.last_update = datetime.now()
                        logger.info(f"Weather data updated at {self.last_update.strftime('%H:%M:%S')}")
                        logger.debug(f"Current temperature: {new_data.current.temperature}°C")
                        # Log the state after update
                        if self.weather_data.daily_forecast:
                            logger.info(f"Stored sunshine duration: {self.weather_data.daily_forecast[0].sunshine_duration}")
                    else:
                        logger.warning("Received empty weather data")
        except Exception as e:
            logger.error(f"Error updating weather: {e}")
            logger.debug(traceback.format_exc())

    def _update_weather(self):
        """Weather update loop"""
        logger.info("Weather update loop started")
        while not self._stop_event.is_set():
            try:
                current_time = datetime.now()
                if not self.last_update:
                    logger.debug("No previous update, updating weather now")
                    self._update_weather_once()
                else:
                    time_since_update = (current_time - self.last_update).total_seconds()
                    logger.debug(f"Time since last weatherupdate: {time_since_update:.1f} seconds")
                    if time_since_update >= WEATHER_UPDATE_INTERVAL:
                        logger.debug("Update interval reached, updating weather")
                        self._update_weather_once()
                    else:
                        logger.debug(f"Next update in {WEATHER_UPDATE_INTERVAL - time_since_update:.1f} seconds")
            except Exception as e:
                logger.error(f"Error in weather update loop: {e}")
                logger.debug(traceback.format_exc())
            
            sleep_time = min(60, WEATHER_UPDATE_INTERVAL)
            logger.debug(f"Sleeping for {sleep_time} seconds")
            time.sleep(sleep_time)

    def get_weather(self):
        """Get current weather data"""
        if not weather_enabled:
            logger.debug("Weather is disabled, returning None")
            return None
        with self._lock:
            logger.debug(f"Returning weather data from {self.last_update.strftime('%H:%M:%S') if self.last_update else 'never'}")
            return self.weather_data

    def stop(self):
        if self._thread:
            logger.info("Stopping weather manager thread...")
            self._stop_event.set()
            try:
                self._thread.join(timeout=1.0)
                logger.info("Weather manager thread stopped")
            except TimeoutError:
                logger.warning("Weather thread did not stop cleanly")

    def get_weather_data(self):
        """Return the current weather data with thread safety"""
        with self._lock:
            return self.weather_data

class BusManager:
    def __init__(self):
        self.bus_service = BusService() if transit_enabled else None
        self.bus_data = {
            'data': [],
            'error_message': None if transit_enabled else "Transit display is disabled",
            'stop_name': None
        }
        self.last_update = None  # Track when we last fetched data
        self._lock = threading.Lock()
        logger.info("BusManager initialized" + (" (disabled)" if not transit_enabled else ""))

    def fetch_data(self):
        """Fetch new bus data on demand"""
        if not transit_enabled:
            return
        try:
            logger.debug("Fetching new bus data...")
            data, error_message, stop_name = self.bus_service.get_waiting_times()
            
            with self._lock:
                self.bus_data = {
                    'data': data,
                    'error_message': error_message,
                    'stop_name': stop_name
                }
                self.last_update = datetime.now()
                logger.info(f"Bus data updated at {self.last_update.strftime('%H:%M:%S')}")
                if data:
                    logger.debug(f"Received {len(data)} bus entries")
                if error_message:
                    logger.warning(f"Bus error message: {error_message}")
        except Exception as e:
            logger.error(f"Error updating bus data: {e}")
            logger.debug(traceback.format_exc())

    def is_older_than(self, max_age_seconds):
        """Whether the last fetch is missing or at least this many seconds old"""
        with self._lock:
            return (
                self.last_update is None
                or (datetime.now() - self.last_update).total_seconds()
                >= max_age_seconds
            )

    def get_bus_data(self):
        """Get current bus data"""  
        with self._lock:
            current_time = datetime.now()
            if self.last_update is None:
                logger.warning("No bus data has been received yet")
                return [], "Waiting for initial bus data...", None
        
            time_since_update = (current_time - self.last_update).total_seconds()
            if time_since_update > BUS_DATA_MAX_AGE:
                logger.warning(f"Bus data is stale (last update: {time_since_update:.0f} seconds ago)")
                return [], f"Data stale ({time_since_update:.0f}s old)", self.bus_data['stop_name']
            
            logger.debug(f"Returning bus data from {self.last_update.strftime('%H:%M:%S')} (age: {time_since_update:.1f}s)")
            return (
                self.bus_data['data'],
                self.bus_data['error_message'],
                self.bus_data['stop_name']
            )

    def get_valid_bus_data(self):
        """Get current bus data if it's valid"""
        data, error_message, stop_name = self.get_bus_data()
        if error_message:
            return None
        return data

    def get_stop_name(self):
        """Get the current stop name"""
        with self._lock:
            return self.bus_data.get('stop_name')

class DisplayManager:
    FLIGHT_SCREEN_OWNER = "flight"
    ISS_SCREEN_OWNER = "iss"
    OVERRIDE_SCREEN_OWNER = "api-override"
    OVERRIDE_MODULE_ALIASES = {
        "bus": "transit",
        "calendar": "calendar",
        "codex": "token",
        "flight-records": "flight_records",
        "flight-stats": "flight_stats_week",
        "flight_stats": "flight_stats_week",
        "flight_records": "flight_records",
        "flight_stats_day": "flight_stats_day",
        "flight_stats_month": "flight_stats_month",
        "flight_stats_week": "flight_stats_week",
        "flights": "flights",
        "iss": "iss",
        "token": "token",
        "transit": "transit",
        "weather": "weather",
    }

    def __init__(self, epd):
        self.epd = epd
        self.update_count = 0
        self.last_weather_data = None
        self.last_weather_update = datetime.now()
        self.last_display_update = datetime.now()
        self.last_flight_update = datetime.now()
        self.in_weather_mode = False
        self.weather_manager = WeatherManager()
        self.bus_manager = BusManager()
        self.prefetch_done = False  # Flag to track if we've prefetched for the next update
        if transit_enabled and self.bus_manager and self.bus_manager.bus_service:
            self.bus_manager.bus_service.set_epd(epd)  # Set the EPD object for the bus service
        self._display_lock = threading.Lock()
        self._prefetch_lock = threading.Lock()  # Add lock for prefetch operations
        self._check_data_thread = None
        self._flight_thread = None
        self._stop_event = threading.Event()
        self.min_refresh_interval = int(os.getenv("refresh_minimal_time", 30))
        self.flight_check_interval = parse_flight_interval_env(
            "flight_check_interval", flight_check_interval
        )
        self.flight_active_check_interval = parse_flight_interval_env(
            "flight_active_check_interval", flight_active_check_interval
        )
        self.flights_enabled = os.getenv("flights_enabled", "false").lower() == "true"
        # Default to Brussels coordinates if not set
        self.coordinates_lat = COORDINATES_LAT
        self.coordinates_lng = COORDINATES_LNG
        self.flight_getter = None
        self.recent_flights = RecentFlightCache(max_entries=4)
        try:
            self.flight_statistics = FlightStatisticsStore(
                os.getenv("flight_statistics_db", "cache/flight_statistics.sqlite3"),
                retention_days=int(os.getenv("flight_statistics_retention_days", "400")),
                encounter_gap_minutes=int(
                    os.getenv("flight_statistics_encounter_gap_minutes", "30")
                ),
                update_interval_seconds=int(
                    os.getenv("flight_statistics_update_seconds", "120")
                ),
            )
        except (OSError, sqlite3.Error, ValueError) as exc:
            logger.warning("Flight statistics are unavailable: %s", exc)
            self.flight_statistics = None
        self.in_flight_mode = False
        self.flight_mode_start = None
        self.flight_mode_duration = 30  # Duration in seconds for flight mode
        self.flight_mode_cooldown = 30  # Cooldown period before showing flights again
        self.last_flight_mode_end = None
        self.flight_monitoring_paused = False
        self._active_flights_present = False
        self._flight_enrichment_cache = {}
        self._flight_enrichment_ttl = 600
        self._flight_lock = threading.Lock()
        self.iss_enabled = os.getenv("iss_enabled", "true").lower() == "true"
        self.iss_priority = os.getenv("iss_priority", "false").lower() == "true"
        self.iss_tracker = None
        self._iss_thread = None
        self.in_iss_mode = False
        self.iss_mode_start_time = None
        self.iss_mode_max_seconds = int(os.getenv("iss_mode_max_seconds", "3600"))
        self.flight_screen_priority = int(os.getenv("screen_priority_flight", "50"))
        default_iss_priority = "60" if self.iss_priority else "40"
        self.iss_screen_priority = int(
            os.getenv("screen_priority_iss", default_iss_priority)
        )
        self.vacation_privacy = VacationPrivacyMode.from_env()
        self.screen_arbiter = ScreenArbiter(blocked=self.vacation_privacy.blocks)
        self.override_priority = int(os.getenv("display_override_priority", "30"))
        self.override_duration_seconds = max(
            1, int(os.getenv("display_override_duration_seconds", "300"))
        )
        self._override_module = None
        self._override_generation = 0
        self._override_lock = threading.RLock()
        self._override_render_lock = threading.Lock()
        self._last_screen_owner = None
        self.prefetch_offset = 10  # seconds before display update to fetch new data
        self.display_interval = DISPLAY_REFRESH_INTERVAL
        self.next_update_time = None
        self.next_prefetch_time = None
        self.token_usage_client = TokenUsageClient()
        self.ynab_client = YnabBudgetClient()
        self.display_schedule = configured_schedule()
        self.token_views = configured_token_views()
        self.ynab_views = configured_ynab_views()
        self.current_display_mode = None
        self.current_token_view = None
        self.current_ynab_view = None
        plugin_context = PluginContext(
            epd,
            self.screen_arbiter,
            self._display_lock,
            self._plugin_rendered,
        )
        self.calendar_plugin = CalendarPlugin(
            plugin_context,
            base_mode_at=self.display_schedule.mode_at,
        )
        self.ynab_glance_plugin = YnabGlancePlugin(
            epd,
            self.screen_arbiter,
            self._display_lock,
            client=self.ynab_client,
            views=self.ynab_views,
            on_render=self._plugin_rendered,
            on_release=self._ynab_glance_released,
            is_current=lambda: self.current_display_mode == YnabGlancePlugin.OWNER,
            base_mode_at=self.display_schedule.mode_at,
        )
        self.rss_plugin = RSSPlugin(plugin_context)
        self.breaking_news_plugin = BreakingNewsPlugin(plugin_context)
        self.home_assistant_plugin = HomeAssistantPlugin.from_env(plugin_context)
        self.plugin_registry = PluginRegistry(
            [plugin for plugin in [
                self.calendar_plugin,
                self.rss_plugin,
                self.breaking_news_plugin,
                self.ynab_glance_plugin,
                self.home_assistant_plugin,
            ] if plugin is not None]
        )
        self._configure_display_overrides()
        self.override_server = DisplayOverrideServer(
            self.request_display_override,
            self.clear_display_override,
            self.display_override_status,
        )
        logger.info(f"DisplayManager initialized with min refresh interval: {self.min_refresh_interval}s")
        logger.info(f"DisplayManager initialized with coordinates: {self.coordinates_lat}, {self.coordinates_lng}")
        logger.info(f"DisplayManager initialized with flight mode duration: {self.flight_mode_duration}s")
        logger.info(
            "Screen priorities initialized: flight=%s, iss=%s",
            self.flight_screen_priority,
            self.iss_screen_priority,
        )
        if self.token_usage_client.enabled:
            logger.info("Token usage display enabled with views: %s", ", ".join(self.token_views))
        if self.ynab_client.enabled:
            logger.info("YNAB display enabled with views: %s", ", ".join(self.ynab_views))

    def _calendar_rendered(self, owner):
        self._plugin_rendered(owner)

    def _plugin_rendered(self, owner):
        self.current_display_mode = owner
        self.current_token_view = None
        self.current_ynab_view = None
        self.in_weather_mode = False
        self.last_display_update = datetime.now()

    def _ynab_glance_released(self):
        if self.screen_arbiter.can_render():
            self._last_screen_owner = None
            self._force_display_update()

    def _vacation_privacy(self):
        return getattr(self, "vacation_privacy", VacationPrivacyMode())

    def _scheduled_mode(self, current_time):
        scheduled_mode = self.display_schedule.mode_at(current_time)
        privacy = self._vacation_privacy()
        if privacy.blocks(scheduled_mode):
            return privacy.safe_fallback()
        if scheduled_mode in {"ynab", "ynab-always"}:
            if not self.ynab_client.enabled:
                return self._privacy_safe_mode(self._ynab_fallback_mode())
            result = (
                scheduled_mode
                if self.ynab_client.get_snapshot()
                else self._ynab_fallback_mode()
            )
            return self._privacy_safe_mode(result)
        if scheduled_mode not in {"token", "token-always"}:
            return scheduled_mode
        if not self.token_usage_client.enabled:
            return self._privacy_safe_mode(self._token_fallback_mode())
        snapshot = self.token_usage_client.get_snapshot()
        if snapshot and not snapshot.stale and (
            scheduled_mode == "token-always"
            or snapshot.active
            or getattr(snapshot, "reset_notice", None)
        ):
            return scheduled_mode
        return self._privacy_safe_mode(self._token_fallback_mode())

    def _privacy_safe_mode(self, mode):
        privacy = self._vacation_privacy()
        return privacy.safe_fallback() if privacy.blocks(mode) else mode

    def _enforce_vacation_privacy(self):
        privacy = self._vacation_privacy()
        if not privacy.is_active():
            return False
        override_blocked = False
        with self._override_lock:
            if self._override_module and privacy.blocks(self._override_module):
                self._override_generation += 1
                self._override_module = None
                override_blocked = self.screen_arbiter.release(
                    self.OVERRIDE_SCREEN_OWNER
                )
        # active_owner() also prunes plugin claims that became sensitive when
        # a blackout date started.
        self.screen_arbiter.active_owner()
        current_blocked = privacy.blocks(self.current_display_mode or "")
        if override_blocked or current_blocked:
            self._last_screen_owner = None
            return True
        return False

    @staticmethod
    def _is_token_mode(mode):
        return mode in {"token", "token-always"}

    @staticmethod
    def _is_ynab_mode(mode):
        return mode in {"ynab", "ynab-always"}

    @staticmethod
    def _token_fallback_mode():
        mode = os.getenv("token_usage_fallback_mode", "transit").strip().lower()
        return mode if mode in {"auto", "transit", "weather"} else "transit"

    @staticmethod
    def _ynab_fallback_mode():
        mode = os.getenv("ynab_fallback_mode", "transit").strip().lower()
        return mode if mode in {"auto", "transit", "weather"} else "transit"

    def _draw_token_usage(self, current_time, require_active=True):
        snapshot = self.token_usage_client.get_snapshot()
        reset_notice = getattr(snapshot, "reset_notice", None) if snapshot else None
        if not snapshot or snapshot.stale or (
            require_active and not snapshot.active and not reset_notice
        ):
            return False
        view = "reset" if reset_notice else token_view_at(current_time, self.token_views)
        set_base_image = self.current_display_mode != "token" or self.current_token_view != view
        if view == "reset":
            draw_usage_reset(self.epd, snapshot, set_base_image=set_base_image)
        elif view == "month":
            draw_month_usage(self.epd, snapshot, set_base_image=set_base_image)
        else:
            draw_usage_limits(self.epd, snapshot, set_base_image=set_base_image)
        self.current_display_mode = "token"
        self.current_token_view = view
        self.current_ynab_view = None
        self.in_weather_mode = False
        return True

    def _draw_ynab(self, current_time):
        snapshot = self.ynab_client.get_snapshot()
        if not snapshot:
            return False
        view = ynab_view_at(current_time, self.ynab_views)
        set_base_image = (
            self.current_display_mode != "ynab" or self.current_ynab_view != view
        )
        draw_ynab_view(
            self.epd,
            snapshot,
            view,
            now=current_time,
            set_base_image=set_base_image,
        )
        self.current_display_mode = "ynab"
        self.current_ynab_view = view
        self.current_token_view = None
        self.in_weather_mode = False
        return True

    def _configure_display_overrides(self):
        overrides = [
            DisplayOverride(
                "transit", partial(self._render_base_override, "transit"), aliases=("bus",)
            ),
            DisplayOverride("weather", partial(self._render_base_override, "weather")),
            DisplayOverride(
                "token", partial(self._render_base_override, "token"), aliases=("codex",)
            ),
            DisplayOverride("flights", partial(self._render_base_override, "flights")),
            DisplayOverride(
                "flight_stats_week",
                partial(self._render_base_override, "flight_stats_week"),
                aliases=("flight_stats", "flight-stats"),
            ),
            DisplayOverride(
                "flight_stats_day",
                partial(self._render_base_override, "flight_stats_day"),
            ),
            DisplayOverride(
                "flight_stats_month",
                partial(self._render_base_override, "flight_stats_month"),
            ),
            DisplayOverride(
                "flight_records",
                partial(self._render_base_override, "flight_records"),
                aliases=("flight-records",),
            ),
            DisplayOverride("iss", partial(self._render_base_override, "iss")),
            *self.plugin_registry.display_overrides,
        ]
        aliases = {}
        handlers = {}
        for override in overrides:
            if override.module in handlers:
                raise ValueError(f"duplicate display override module: {override.module}")
            handlers[override.module] = override.render
            for name in override.accepted_names:
                if name in aliases:
                    raise ValueError(f"duplicate display override name: {name}")
                aliases[name] = override.module
        if any(
            aliases.get(name) != module
            for name, module in self.OVERRIDE_MODULE_ALIASES.items()
        ):
            raise ValueError("declarative display overrides changed the public module API")
        self._display_override_aliases = aliases
        self._display_override_handlers = handlers

    def _override_aliases(self):
        return getattr(self, "_display_override_aliases", self.OVERRIDE_MODULE_ALIASES)

    def _display_lock_context(self):
        display_lock = getattr(self, "_display_lock", None)
        return display_lock if display_lock is not None else nullcontext()

    def request_display_override(self, module):
        requested = module.strip().lower()
        aliases = self._override_aliases()
        normalized = aliases.get(requested)
        if not normalized:
            return {
                "accepted": False,
                "error": "unknown module",
                "modules": sorted(aliases),
            }
        if self._vacation_privacy().blocks(normalized):
            return {
                "accepted": False,
                "error": "module hidden by vacation privacy mode",
                "module": normalized,
            }
        with self._override_lock:
            self._override_generation += 1
            generation = self._override_generation
            self._override_module = normalized
            selected = self.screen_arbiter.claim(
                self.OVERRIDE_SCREEN_OWNER,
                self.override_priority,
                self.override_duration_seconds,
            )
        rendered = (
            self._render_display_override(normalized, generation)
            if selected
            else False
        )
        if selected and not rendered:
            released = self._release_failed_override(generation)
            if released:
                self._force_display_update()
        elif selected and rendered:
            with self._override_lock:
                if (
                    generation == self._override_generation
                    and self.screen_arbiter.active_owner()
                    == self.OVERRIDE_SCREEN_OWNER
                ):
                    self._last_screen_owner = self.OVERRIDE_SCREEN_OWNER
        return {
            "accepted": True,
            "module": normalized,
            "duration_seconds": self.override_duration_seconds,
            "rendered": rendered,
            "active_owner": self.screen_arbiter.active_owner(),
        }

    def _release_failed_override(self, generation=None):
        """Drop an active override that could not render its requested view."""

        with self._override_lock:
            if generation is not None and generation != self._override_generation:
                return False
            if self.screen_arbiter.active_owner() != self.OVERRIDE_SCREEN_OWNER:
                return False
            self._override_module = None
            return self.screen_arbiter.release(self.OVERRIDE_SCREEN_OWNER)

    def clear_display_override(self):
        with self._override_lock:
            self._override_generation += 1
            self._override_module = None
            was_active = self.screen_arbiter.release(self.OVERRIDE_SCREEN_OWNER)
        # Wait for any renderer that passed its final generation check before
        # returning, so a cleared override cannot draw after this response.
        with self._display_lock_context():
            pass
        if was_active:
            self._force_display_update()
        return {"cleared": True, "active_owner": self.screen_arbiter.active_owner()}

    def display_override_status(self):
        claim = self.screen_arbiter.claim_for(self.OVERRIDE_SCREEN_OWNER)
        with self._override_lock:
            module = self._override_module if claim else None
        return {
            "module": module,
            "active_owner": self.screen_arbiter.active_owner(),
            "duration_seconds": self.override_duration_seconds,
            "modules": sorted(set(self._override_aliases().values())),
            "vacation_privacy_active": self._vacation_privacy().is_active(),
        }

    def _render_display_override(self, module=None, generation=None):
        with self._override_lock:
            if module is None:
                module = self._override_module
            if generation is None:
                generation = self._override_generation
        with self._override_render_lock:
            with self._override_lock:
                if (
                    generation != self._override_generation
                    or module != self._override_module
                ):
                    return False
        return self._render_display_override_locked(module, generation)

    def _override_is_current(self, module, generation):
        with self._override_lock:
            return (
                generation == self._override_generation
                and module == self._override_module
            )

    def _render_display_override_locked(self, module, generation):
        if (
            not module
            or self._vacation_privacy().blocks(module)
            or not self.screen_arbiter.can_render(self.OVERRIDE_SCREEN_OWNER)
        ):
            return False
        handlers = getattr(self, "_display_override_handlers", None)
        if handlers is None:
            if module == "calendar":
                handler = self.calendar_plugin.render_forced_agenda
            else:
                handler = partial(self._render_base_override, module)
        else:
            handler = handlers.get(module)
        if handler is None:
            return False
        return handler(
            self.OVERRIDE_SCREEN_OWNER,
            partial(self._override_is_current, module, generation),
        )

    def _render_base_override(self, module, owner, is_current):
        with self._display_lock:
            if not is_current() or not self.screen_arbiter.can_render(owner):
                return False
            now = datetime.now()
            if module == "token":
                rendered = self._draw_token_usage(now, require_active=False)
            elif module == "flights":
                recent_flights = self.recent_flights.recent()
                rendered = bool(recent_flights)
                if rendered:
                    update_display_with_recent_flights(
                        self.epd, recent_flights, set_base_image=True
                    )
                    self.current_display_mode = "flights"
                    self.current_token_view = None
                    self.in_weather_mode = False
            elif module.startswith("flight_stats_"):
                period = module.removeprefix("flight_stats_")
                rendered = self.flight_statistics is not None
                if rendered:
                    update_display_with_flight_statistics(
                        self.epd,
                        self.flight_statistics.summary(period, now=now),
                        set_base_image=True,
                    )
                    self.current_display_mode = module
                    self.current_token_view = None
                    self.in_weather_mode = False
            elif module == "flight_records":
                rendered = self.flight_statistics is not None
                if rendered:
                    update_display_with_flight_records(
                        self.epd,
                        self.flight_statistics.records(now=now),
                        set_base_image=True,
                    )
                    self.current_display_mode = module
                    self.current_token_view = None
                    self.in_weather_mode = False
            elif module == "iss":
                from iss import display_next_iss_pass

                next_pass = (
                    self.iss_tracker.next_known_pass(now.timestamp())
                    if self.iss_tracker
                    else None
                )
                display_next_iss_pass(self.epd, next_pass, now=now.astimezone())
                rendered = True
                self.current_display_mode = "iss-prediction"
                self.current_token_view = None
                self.in_weather_mode = False
            elif module == "weather":
                weather_data = self.weather_manager.get_weather_data()
                rendered = bool(weather_enabled and weather_data)
                if rendered:
                    draw_weather_display(self.epd, weather_data, set_base_image=True)
                    self.current_display_mode = "weather"
                    self.current_token_view = None
                    self.in_weather_mode = True
            else:
                bus_data, error_message, stop_name = self.bus_manager.get_bus_data()
                weather_data = self.weather_manager.get_weather_data() if weather_enabled else None
                valid_bus_data = [
                    bus for bus in bus_data
                    if any(value and value != "--" for value in bus["times"])
                ]
                rendered = bool(valid_bus_data and not error_message)
                if rendered:
                    update_display(
                        self.epd,
                        weather_data,
                        valid_bus_data,
                        error_message,
                        stop_name,
                        set_base_image=True,
                    )
                    self.current_display_mode = "transit"
                    self.current_token_view = None
                    self.in_weather_mode = False
            if rendered:
                self.last_display_update = now
            return rendered
        
    def start(self):
        logger.info("Starting display manager components...")
        scheduled_mode = self._scheduled_mode(datetime.now())
        # Token views do not depend on weather. Warm it in the background so a
        # slow provider cannot delay the first scheduled token render.
        if self._is_token_mode(scheduled_mode):
            threading.Thread(
                target=self.weather_manager.start,
                name="WeatherManagerStarter",
                daemon=True,
            ).start()
        else:
            self.weather_manager.start()
        
        # Initialize flight monitoring if enabled
        if self.flights_enabled:
            self.initialize_flight_monitoring()
            logger.info("Flight monitoring initialized")
        
        # Initialize ISS tracking if enabled
        self.initialize_iss_tracking()

        # Plugins fetch and render independently of the base transit, weather,
        # token, and YNAB schedules.
        self.plugin_registry.start_all()
        self.override_server.start()
        
        # Token views do not depend on transit either. The normal update loop
        # will prefetch it when a transit or automatic window becomes active.
        if not self._is_token_mode(scheduled_mode):
            self.bus_manager.fetch_data()
            time.sleep(2)
        
        # Force first display update
        self._force_display_update()
        
        # Start the update checker thread
        self._check_data_thread = threading.Thread(target=self._check_display_updates, daemon=True)
        self._check_data_thread.start()
        logger.info("Display manager started - all components running")

    def initialize_flight_monitoring(self):
        """Initialize flight monitoring with cooldown control"""
        search_radius = FLIGHT_MAX_RADIUS * 2
        self.flight_getter = gather_flights_within_radius(
            self.coordinates_lat,
            self.coordinates_lng,
            search_radius,
            FLIGHT_MAX_RADIUS,
            flight_check_interval=self.flight_check_interval,
            aeroapi_enabled=aeroapi_enabled,
            active_check_interval=self.flight_active_check_interval,
            is_cooldown_active=self._is_in_flight_cooldown,
        )
        self._flight_thread = threading.Thread(
            target=self._check_flights,
            name="FlightTracker",
            daemon=True
        )
        self._flight_thread.start()

    def initialize_iss_tracking(self):
        if not self.iss_enabled:
            return
            
        try:
            from iss import ISSTracker
            self.iss_tracker = ISSTracker()
            self._iss_thread = threading.Thread(
                target=self._run_iss_tracker,
                name="ISS_Tracker",
                daemon=True
            )
            self._iss_thread.start()
            logger.info("ISS tracking initialized")
        except Exception as e:
            logger.error(f"Failed to initialize ISS tracking: {e}")
            self.iss_enabled = False

    def _run_iss_tracker(self):
        """Run ISS tracker with display mode management"""
        def on_pass_start():
            self.in_iss_mode = True
            self.iss_mode_start_time = datetime.now()
            self.screen_arbiter.claim(
                self.ISS_SCREEN_OWNER,
                self.iss_screen_priority,
                self.iss_mode_max_seconds,
            )
            
        def on_pass_end():
            self.in_iss_mode = False
            self.iss_mode_start_time = None
            self.screen_arbiter.release(self.ISS_SCREEN_OWNER)

        def display_position(position):
            if not self.screen_arbiter.can_render(self.ISS_SCREEN_OWNER):
                return False
            from iss import display_iss_info

            with self._display_lock:
                if not self.screen_arbiter.can_render(self.ISS_SCREEN_OWNER):
                    return False
                display_iss_info(self.epd, position)
                self.last_display_update = datetime.now()
                self.current_display_mode = self.ISS_SCREEN_OWNER
            return True

        try:
            self.iss_tracker.run(
                self.epd,
                on_pass_start,
                on_pass_end,
                display_callback=display_position,
            )
        except Exception as e:
            logger.error(f"Error in ISS tracker: {e}")
            self.in_iss_mode = False
            self.iss_mode_start_time = None
            self.screen_arbiter.release(self.ISS_SCREEN_OWNER)

    def _can_enter_flight_mode(self, current_time):
        """Check if we can enter flight mode based on cooldown"""
        with self._flight_lock:
            if self.last_flight_mode_end is None:
                return True
            cooldown_passed = (current_time - self.last_flight_mode_end).total_seconds() >= self.flight_mode_cooldown
            logger.debug(f"Time since last flight mode: {(current_time - self.last_flight_mode_end).total_seconds():.1f}s, cooldown: {self.flight_mode_cooldown}s")
            return cooldown_passed

    def _is_in_flight_cooldown(self, current_time=None):
        """Return True while flight mode is in its post-display cooldown."""
        return not self._can_enter_flight_mode(current_time or datetime.now())

    def _is_flight_polling_active(self, current_time=None):
        """Return True when nearby or active flights warrant faster polling."""
        current_time = current_time or datetime.now()
        if not self._can_enter_flight_mode(current_time):
            return False
        has_nearby = getattr(self.flight_getter, "has_nearby_flights", None)
        if callable(has_nearby) and has_nearby():
            return True
        with self._flight_lock:
            return bool(getattr(self, "_active_flights_present", False))

    def _get_flight_check_interval(self, current_time=None):
        """Return the active or idle flight check interval (minimum 1s)."""
        idle_interval = max(
            MIN_FLIGHT_CHECK_INTERVAL, int(self.flight_check_interval)
        )
        if self._is_flight_polling_active(current_time):
            active_interval = max(
                MIN_FLIGHT_CHECK_INTERVAL,
                int(
                    getattr(
                        self,
                        "flight_active_check_interval",
                        DEFAULT_FLIGHT_ACTIVE_CHECK_INTERVAL,
                    )
                ),
            )
            return active_interval
        return idle_interval

    def _record_flight_observation(self, flight, observed_at):
        """Update flight histories without allowing statistics to block live views."""
        self.recent_flights.record(flight, observed_at=observed_at)
        if self.flight_statistics is not None:
            try:
                self.flight_statistics.record(flight, observed_at=observed_at)
            except Exception as exc:
                logger.warning("Could not record flight statistics: %s", exc)

    def _enhance_flight_for_encounter(self, flight, current_time):
        """Enrich a flight once per encounter so faster polling does not re-hit AeroAPI."""
        hex_code = str(flight.get("hex") or "").strip().lower()
        callsign = str(flight.get("callsign") or "").strip().upper()
        if not hex_code and not callsign:
            return enhance_flight_data(dict(flight))

        key = (hex_code, callsign)
        cache = getattr(self, "_flight_enrichment_cache", None)
        if cache is None:
            cache = {}
            self._flight_enrichment_cache = cache
        ttl = getattr(self, "_flight_enrichment_ttl", 600)

        expired = [
            k
            for k, (cached_at, _) in cache.items()
            if (current_time - cached_at).total_seconds() >= ttl
        ]
        for k in expired:
            cache.pop(k, None)

        cached = cache.get(key)
        if cached is not None:
            merged = dict(flight)
            merged.update(cached[1])
            return merged

        original = dict(flight)
        enhanced = enhance_flight_data(dict(flight))
        enrichment = {
            k: v
            for k, v in enhanced.items()
            if k not in original or original[k] != v
        }
        cache[key] = (current_time, enrichment)
        return enhanced

    def _check_flights_once(self, current_time=None):
        """Run one flight check iteration and return the next sleep interval."""
        current_time = current_time or datetime.now()

        # First, check if we're in cooldown
        if not self._can_enter_flight_mode(current_time):
            with self._flight_lock:
                self._active_flights_present = False
                remaining_cooldown = (
                    self.flight_mode_cooldown
                    - (current_time - self.last_flight_mode_end).total_seconds()
                    if self.last_flight_mode_end is not None
                    else 0
                )
            logger.debug("In flight cooldown period, skipping flight processing entirely")
            return max(
                MIN_FLIGHT_CHECK_INTERVAL,
                min(
                    DISPLAY_REFRESH_MINIMAL_TIME,
                    math.ceil(max(0, remaining_cooldown)),
                ),
            )

        check_interval = self._get_flight_check_interval(current_time)
        elapsed = (
            (current_time - self.last_flight_update).total_seconds()
            if self.last_flight_update is not None
            else check_interval
        )

        # Only check flights if enough time has passed since last check
        if elapsed >= check_interval:
            if self.flight_getter:
                flights_within_3km = self.flight_getter()
                closest_flight = None
                if flights_within_3km:
                    logger.info(f"Flights within the set radius: {len(flights_within_3km)}")

                    closest_flight = flights_within_3km[0]
                    # If the closest flight is on the ground, don't show it and get the next one
                    if closest_flight.get('altitude') == "ground":
                        logger.debug("Closest flight is on the ground. Looking for next airborne flight.")
                        found_airborne = False
                        for flight in flights_within_3km[1:]:
                            if flight.get('altitude') != "ground":
                                closest_flight = flight
                                found_airborne = True
                                break
                        if not found_airborne:
                            logger.debug("No airborne flights found in the list.")
                            closest_flight = None

                with self._flight_lock:
                    self._active_flights_present = closest_flight is not None

                # Enhance the flight data with additional details
                if closest_flight:
                    logger.debug(f"Closest flight: {closest_flight}")
                    enhanced_flight = self._enhance_flight_for_encounter(
                        closest_flight, current_time
                    )
                    logger.debug(f"Enhanced flight: {enhanced_flight}")
                    self._record_flight_observation(
                        enhanced_flight, current_time
                    )

                    with self._display_lock:
                        with self._flight_lock:
                            entering_flight_mode = not self.in_flight_mode
                            in_cooldown = (
                                self.last_flight_mode_end is not None
                                and (
                                    current_time - self.last_flight_mode_end
                                ).total_seconds()
                                < self.flight_mode_cooldown
                            )
                            if entering_flight_mode and in_cooldown:
                                self._active_flights_present = False
                                logger.debug(
                                    "Flight mode cooldown started before render; skipping re-entry"
                                )
                            else:
                                if entering_flight_mode:
                                    logger.debug("Entering flight mode")
                                    self.in_flight_mode = True
                                    self.flight_mode_start = current_time
                                    self.screen_arbiter.claim(
                                        self.FLIGHT_SCREEN_OWNER,
                                        self.flight_screen_priority,
                                        self.flight_mode_duration,
                                    )
                                    logger.debug(f"Flight mode start time: {self.flight_mode_start}")
                                else:
                                    logger.debug("Updating flight display while in flight mode")
                                if self.screen_arbiter.can_render(
                                    self.FLIGHT_SCREEN_OWNER
                                ):
                                    supports_partial = hasattr(self.epd, "displayPartial")
                                    display_elapsed = (
                                        (current_time - self.last_display_update).total_seconds()
                                        if self.last_display_update is not None
                                        else self.min_refresh_interval
                                    )
                                    if (
                                        entering_flight_mode
                                        or supports_partial
                                        or display_elapsed >= self.min_refresh_interval
                                    ):
                                        update_display_with_flights(
                                            self.epd, [enhanced_flight]
                                        )
                                        self.current_display_mode = (
                                            self.FLIGHT_SCREEN_OWNER
                                        )
                                        self.last_display_update = current_time
                else:
                    logger.debug("No flights found within the radius")
                self.last_flight_update = current_time
            return self._get_flight_check_interval(current_time)

        return max(
            MIN_FLIGHT_CHECK_INTERVAL,
            min(check_interval, math.ceil(check_interval - elapsed)),
        )

    def _check_flights(self):
        """Monitor flights and display when relevant"""
        while not self._stop_event.is_set():
            try:
                sleep_interval = self._check_flights_once()
                self._stop_event.wait(sleep_interval)

            except Exception as e:
                logger.error(f"Error in flight check loop: {e}")
                logger.debug(traceback.format_exc())
                self._stop_event.wait(self._get_flight_check_interval())

    def _refresh_transit_after_takeover(self):
        """Fetch bus data that aged while another screen owned the display"""
        if not transit_enabled:
            return
        mode = self._scheduled_mode(datetime.now())
        if (
            mode is None
            or mode == "weather"
            or self._is_token_mode(mode)
            or self._is_ynab_mode(mode)
        ):
            # These screens must not wait for a slow transit service
            return
        with self._prefetch_lock:
            # The flag may still be set from a cycle that never got to render
            self.prefetch_done = False
            if self.bus_manager.is_older_than(self.display_interval):
                self.bus_manager.fetch_data()

    def _force_display_update(self):
        """Force an immediate display update"""
        logger.info("Forcing initial display update...")
        try:
            if not self.screen_arbiter.can_render():
                logger.debug(
                    "Base display update deferred while %s owns the screen",
                    self.screen_arbiter.active_owner(),
                )
                return False
            # Network access must stay outside the display lock
            self._refresh_transit_after_takeover()
            with self._display_lock:
                if not self.screen_arbiter.can_render():
                    return False
                current_time = datetime.now()
                scheduled_mode = self._scheduled_mode(current_time)
                if self._is_ynab_mode(scheduled_mode) and self._draw_ynab(
                    current_time
                ):
                    self.last_display_update = current_time
                    return True
                if self._is_ynab_mode(scheduled_mode):
                    scheduled_mode = self._privacy_safe_mode(
                        self._ynab_fallback_mode()
                    )
                if self._is_token_mode(scheduled_mode) and self._draw_token_usage(
                    current_time, require_active=scheduled_mode == "token"
                ):
                    self.last_display_update = current_time
                    return True
                if self._is_token_mode(scheduled_mode):
                    scheduled_mode = self._privacy_safe_mode(
                        self._token_fallback_mode()
                    )
                if scheduled_mode is None:
                    logger.info(
                        "Vacation privacy retained the last frame because no safe "
                        "built-in fallback is available"
                    )
                    return False
                bus_data, error_message, stop_name = self.bus_manager.get_bus_data()
                weather_data = self.weather_manager.get_weather_data() if weather_enabled else None
                privacy = self._vacation_privacy()
                
                valid_bus_data = [
                    bus for bus in bus_data 
                    if any(time and time != "--" and time != "" for time in bus["times"])
                ]
                
                # Check if we have any bus data at all
                if (
                    scheduled_mode == "weather"
                    and weather_enabled
                    and weather_data
                    and not privacy.blocks("weather")
                ):
                    logger.info("Initial display: scheduled weather mode")
                    draw_weather_display(
                        self.epd,
                        weather_data,
                        set_base_image=self.current_display_mode != "weather",
                    )
                    self.in_weather_mode = True
                    self.current_display_mode = "weather"
                elif (
                    not bus_data
                    and not error_message
                    and weather_enabled
                    and weather_data
                    and not privacy.blocks("weather")
                ):
                    logger.info("Initial display: no bus data available, showing weather data")
                    if not self.in_weather_mode:
                        # We're switching to weather mode, set base image for partial updates
                        self.in_weather_mode = True
                        draw_weather_display(self.epd, weather_data, set_base_image=True)
                        self.current_display_mode = "weather"
                    else:
                        draw_weather_display(self.epd, weather_data)
                elif (
                    valid_bus_data
                    and not error_message
                    and not privacy.blocks("transit")
                ):
                    logger.info(f"Initial display: showing bus data ({len(valid_bus_data)} entries)")
                    if self.in_weather_mode:
                        # We're switching from weather mode, set base image for partial updates
                        self.in_weather_mode = False
                        update_display(self.epd, weather_data, valid_bus_data, error_message, stop_name, set_base_image=True)
                        self.current_display_mode = "transit"
                    else:
                        update_display(self.epd, weather_data, valid_bus_data, error_message, stop_name)
                        self.current_display_mode = "transit"
                elif (
                    weather_enabled
                    and weather_data
                    and not privacy.blocks("weather")
                ):
                    logger.info("Initial display: showing weather data")
                    if not self.in_weather_mode:
                        # We're switching to weather mode, set base image for partial updates
                        self.in_weather_mode = True
                        draw_weather_display(self.epd, weather_data, set_base_image=True)
                        self.current_display_mode = "weather"
                    else:
                        draw_weather_display(self.epd, weather_data)
                        self.current_display_mode = "weather"
                else:
                    logger.warning("No valid data for initial display")
                
                self.last_display_update = datetime.now()
                return True
        except Exception as e:
            logger.error(f"Error in initial display update: {e}")
            logger.debug(traceback.format_exc())
            return False

    def _can_update_display(self, current_time):
        """Check if enough time has passed since last display update"""
        time_since_last_update = (current_time - self.last_display_update).total_seconds()
        return time_since_last_update >= self.min_refresh_interval

    def _schedule_next_update(self):
        """Schedule the next update and prefetch times"""
        current_time = datetime.now()
        self.next_update_time = current_time + timedelta(seconds=self.display_interval)
        if transit_enabled:
            self.next_prefetch_time = self.next_update_time - timedelta(seconds=self.prefetch_offset)
            logger.debug(f"Next prefetch scheduled for {self.next_prefetch_time.strftime('%H:%M:%S')}")
        logger.debug(f"Next update scheduled for {self.next_update_time.strftime('%H:%M:%S')}")

    def _check_display_updates(self):
        """Continuously check for updates and switch modes as needed"""
        self._schedule_next_update()  # Initial schedule
        last_flight_log = 0  # Add this back

        while not self._stop_event.is_set():
            try:
                current_time = datetime.now()

                if self.in_iss_mode and self.iss_mode_start_time:
                    time_in_iss_mode = (
                        current_time - self.iss_mode_start_time
                    ).total_seconds()
                    if time_in_iss_mode >= self.iss_mode_max_seconds:
                        logger.warning(
                            "ISS mode watchdog triggered after %.1fs (max %ss)",
                            time_in_iss_mode,
                            self.iss_mode_max_seconds,
                        )
                        self.in_iss_mode = False
                        self.iss_mode_start_time = None
                        self.screen_arbiter.release(self.ISS_SCREEN_OWNER)

                # Handle flight mode checks
                with self._flight_lock:
                    if self.in_flight_mode:
                        time_in_flight_mode = (current_time - self.flight_mode_start).total_seconds()
                        if time_in_flight_mode - last_flight_log >= 5:
                            logger.debug(f"Time in flight mode: {time_in_flight_mode:.1f}s of {self.flight_mode_duration}s")
                            last_flight_log = time_in_flight_mode
                        if time_in_flight_mode >= self.flight_mode_duration:
                            logger.info(f"Exiting flight mode after {time_in_flight_mode:.1f} seconds")
                            self.in_flight_mode = False
                            self.last_flight_mode_end = current_time
                            self.flight_mode_start = None
                            self._active_flights_present = False
                            last_flight_log = 0
                            self.screen_arbiter.release(self.FLIGHT_SCREEN_OWNER)
                            logger.info(f"Starting flight cooldown period of {self.flight_mode_cooldown} seconds")

                if self._enforce_vacation_privacy():
                    self._force_display_update()
                    self._schedule_next_update()

                active_owner = self.screen_arbiter.active_owner()
                if (
                    active_owner == self.OVERRIDE_SCREEN_OWNER
                    and self._last_screen_owner != self.OVERRIDE_SCREEN_OWNER
                ):
                    with self._override_lock:
                        override_module = self._override_module
                        override_generation = self._override_generation
                    if not self._render_display_override(
                        override_module, override_generation
                    ):
                        self._release_failed_override(override_generation)
                        active_owner = self.screen_arbiter.active_owner()
                if self._last_screen_owner and active_owner is None:
                    self._force_display_update()
                    self._schedule_next_update()
                self._last_screen_owner = active_owner

                # Check if it's time to prefetch data
                if (
                    transit_enabled
                    and not self._is_token_mode(self._scheduled_mode(current_time))
                    and current_time >= self.next_prefetch_time
                ):
                    with self._prefetch_lock:
                        if not self.prefetch_done:  # Check flag under lock
                            logger.debug("Prefetching bus data...")
                            try:
                                self.bus_manager.fetch_data()
                                self.prefetch_done = True
                                logger.debug("Prefetch completed successfully")
                            except Exception as e:
                                logger.error(f"Prefetch failed: {e}")
                                # Don't set prefetch_done to False here - we'll try again next cycle
                                # We want to avoid infinite retry loops within the same cycle

                # Check if it's time to update display
                if (
                    current_time >= self.next_update_time
                    and self.screen_arbiter.can_render()
                ):
                    logger.debug("Updating display...")
                    weather_data = self.weather_manager.get_weather_data() if weather_enabled else None
                    valid_bus_data = self.bus_manager.get_valid_bus_data() if transit_enabled else None
                    error_message = None
                    stop_name = self.bus_manager.get_stop_name() if transit_enabled else None

                    with self._display_lock:
                        if not self.screen_arbiter.can_render():
                            with self._prefetch_lock:
                                self.prefetch_done = False
                            continue
                        scheduled_mode = self._scheduled_mode(current_time)
                        if self._is_ynab_mode(scheduled_mode):
                            if self._draw_ynab(current_time):
                                self.last_display_update = datetime.now()
                                logger.info("YNAB display updated successfully")
                                scheduled_mode = "rendered"
                            else:
                                scheduled_mode = self._privacy_safe_mode(
                                    self._ynab_fallback_mode()
                                )
                        if self._is_token_mode(scheduled_mode):
                            if self._draw_token_usage(
                                current_time,
                                require_active=scheduled_mode == "token",
                            ):
                                self.last_display_update = datetime.now()
                                logger.info("Token usage display updated successfully")
                                scheduled_mode = "rendered"
                            else:
                                scheduled_mode = self._privacy_safe_mode(
                                    self._token_fallback_mode()
                                )
                        privacy = self._vacation_privacy()
                        # Check if we have any bus data at all
                        if scheduled_mode == "rendered":
                            pass
                        elif (
                            scheduled_mode == "weather"
                            and weather_enabled
                            and weather_data
                            and not privacy.blocks("weather")
                        ):
                            logger.info("Updating scheduled weather display...")
                            draw_weather_display(
                                self.epd,
                                weather_data,
                                set_base_image=self.current_display_mode != "weather",
                            )
                            self.in_weather_mode = True
                            self.current_display_mode = "weather"
                            self.last_weather_data = weather_data
                            self.last_weather_update = current_time
                            self.last_display_update = datetime.now()
                        elif (
                            not valid_bus_data
                            and not error_message
                            and weather_enabled
                            and weather_data
                            and not privacy.blocks("weather")
                        ):
                            logger.info("No bus data available, switching to weather mode...")
                            if not self.in_weather_mode:
                                # We're switching to weather mode, set base image for partial updates
                                self.in_weather_mode = True
                                draw_weather_display(self.epd, weather_data, set_base_image=True)
                                self.current_display_mode = "weather"
                            else:
                                draw_weather_display(self.epd, weather_data)
                            self.last_weather_data = weather_data
                            self.last_weather_update = current_time
                            self.last_display_update = datetime.now()
                            logger.info("Weather display updated successfully")
                        elif (
                            valid_bus_data
                            and not error_message
                            and not privacy.blocks("transit")
                        ):
                            logger.info("Updating bus display...")
                            # Pass the full weather data object to update_display
                            if self.in_weather_mode:
                                # We're switching from weather mode, set base image for partial updates
                                self.in_weather_mode = False
                                update_display(self.epd, weather_data, valid_bus_data, error_message, stop_name, set_base_image=True)
                                self.current_display_mode = "transit"
                            else:
                                update_display(
                                    self.epd,
                                    weather_data,
                                    valid_bus_data,
                                    error_message,
                                    stop_name,
                                    set_base_image=self.current_display_mode != "transit",
                                )
                                self.current_display_mode = "transit"
                            self.last_display_update = datetime.now()
                            self.update_count += 1
                            logger.info("Bus display updated successfully")
                        elif (
                            weather_enabled
                            and weather_data
                            and not privacy.blocks("weather")
                        ):
                            logger.info("Updating weather display...")
                            if not self.in_weather_mode:
                                # We're switching to weather mode, set base image for partial updates
                                self.in_weather_mode = True
                                draw_weather_display(self.epd, weather_data, set_base_image=True)
                                self.current_display_mode = "weather"
                            else:
                                draw_weather_display(self.epd, weather_data)
                            self.last_weather_data = weather_data
                            self.last_weather_update = current_time
                            self.last_display_update = datetime.now()
                            logger.info("Weather display updated successfully")

                    # Schedule next update cycle
                    self._schedule_next_update()
                    # Reset prefetch flag for next cycle after display update is complete
                    with self._prefetch_lock:
                        self.prefetch_done = False
                        logger.debug("Reset prefetch flag for next cycle")

            except Exception as e:
                logger.error(f"Error in display update checker: {e}")
                logger.debug(traceback.format_exc())

            # Sleep for a short time to prevent CPU spinning
            time.sleep(1)

    def needs_full_refresh(self):
        return self.update_count >= (DISPLAY_REFRESH_FULL_INTERVAL // DISPLAY_REFRESH_INTERVAL)
        
    def perform_full_refresh(self):
        if self.needs_full_refresh():
            logger.info("Performing hourly full refresh...")
            display_full_refresh(self.epd)
            self.update_count = 0
            # Reinitialize partial mode if supported
            if hasattr(self.epd, 'displayPartial'):
                logger.info("Reinitializing partial mode after full refresh")
                self.epd.init()
                if hasattr(self.epd, 'displayPartBaseImage'):
                    logger.debug("Setting base image for partial updates")
                    # Create a blank base image
                    if self.epd.is_bw_display:
                        base_image = Image.new('1', (self.epd.height, self.epd.width), 1)
                    else:
                        base_image = Image.new('RGB', (self.epd.height, self.epd.width), 'white')
                    base_image = base_image.rotate(DISPLAY_SCREEN_ROTATION, expand=True)
                    self.epd.displayPartBaseImage(self.epd.getbuffer(base_image))

    def get_next_update_message(self, wait_time):
        if self.in_weather_mode:
            return f"weather update in {wait_time} seconds"
        updates_until_refresh = (DISPLAY_REFRESH_FULL_INTERVAL // DISPLAY_REFRESH_INTERVAL) - self.update_count - 1
        return f"public transport update in {wait_time} seconds ({updates_until_refresh} until full refresh)"

    def cleanup(self):
        logger.info("Starting display manager cleanup...")
        self._stop_event.set()
        if self.flight_getter and callable(getattr(self.flight_getter, "stop", None)):
            self.flight_getter.stop()
        
        if self.iss_tracker:
            self.iss_tracker.stop()

        self.override_server.stop()
        self.plugin_registry.stop_all()
            
        for thread in [self._check_data_thread, self._flight_thread, self._iss_thread]:
            if thread:
                try:
                    thread.join(timeout=1.0)
                    logger.info(f"{thread.name} stopped")
                except TimeoutError:
                    logger.warning(f"{thread.name} did not stop cleanly")
        
        self.weather_manager.stop()
        logger.info("Display manager cleanup completed")

    def exit_flight_mode(self):
        """Handle exiting flight mode and trigger a display update."""
        logger.info("Exiting flight mode")
        with self._flight_lock:
            self.in_flight_mode = False
            self.flight_mode_start = None
            self.last_flight_mode_end = datetime.now()
            self._active_flights_present = False
        self.screen_arbiter.release(self.FLIGHT_SCREEN_OWNER)

def main():
    epd = None
    display_manager = None
    try:
        logger.info("E-ink Display Starting")
        start_debug_server()
        epd = initialize_display()
        
        if not is_connected():
            no_wifi_loop(epd)
            
        display_manager = DisplayManager(epd)
        display_manager.start()
        
        # Main loop just keeps the program running and handles interrupts
        while True:
            time.sleep(1)
                
    except KeyboardInterrupt:
        logger.info("Ctrl+C pressed - Cleaning up...")
    except Exception as e:
        logger.error(f"Main error: {str(e)}\n{traceback.format_exc()}")
    finally:
        logger.info("Cleaning up...")
        if display_manager:
            display_manager.cleanup()
        if epd is not None:
            try:
                display_cleanup(epd)
            except Exception as e:
                logger.error(f"Error during cleanup: {str(e)}\n{traceback.format_exc()}")
        sys.exit(0)

if __name__ == "__main__":
    main()
