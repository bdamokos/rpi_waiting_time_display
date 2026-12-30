from PIL import Image, ImageDraw, ImageFont
import dotenv
import logging
from font_utils import get_font_paths
from display_adapter import return_display_lock
import log_config
import os
import requests
import json
import math
import time
import threading
import tempfile
import requests_cache
from collections import OrderedDict
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from threading import Event, Lock
from requests_cache import CachedSession
from backoff import ExponentialBackoff
logger = logging.getLogger(__name__)


DISPLAY_SCREEN_ROTATION = int(os.getenv('screen_rotation', 90))

flight_altitude_convert_feet = True if os.getenv('flight_altitude_convert_feet', 'false').lower() == 'true' else False
display_lock = return_display_lock()

# Read AeroAPI base URL from environment or use default FlightAware URL
AEROAPI_BASE_URL = os.getenv('AEROAPI_BASE_URL', 'https://aeroapi.flightaware.com/aeroapi')
# Ensure the base URL ends with /aeroapi
if not AEROAPI_BASE_URL.endswith('/aeroapi'):
    AEROAPI_BASE_URL = f"{AEROAPI_BASE_URL.rstrip('/')}/aeroapi"
# Ensure the base URL doesn't end with a slash to prevent double slashes in requests
AEROAPI_BASE_URL = AEROAPI_BASE_URL.rstrip('/')

ADSB_POINT_PATH = '/v2/point/{lat}/{lon}/{radius}'
# Entries are either a base URL serving the ADSBexchange-compatible
# /v2/point endpoint, or a full URL template with {lat}, {lon} and {radius}.
ADSB_API_BASE_URLS = tuple(
    url.strip().rstrip('/')
    for url in os.getenv(
        'ADSB_API_BASE_URLS',
        'https://api.adsb.lol,'
        'https://opendata.adsb.fi/api/v3/lat/{lat}/lon/{lon}/dist/{radius}',
    ).split(',')
    if url.strip()
)
ADSB_REQUEST_HEADERS = {
    'Accept': 'application/json',
    'User-Agent': 'rpi-waiting-time-display/1.0',
}
# Providers answering 429/403 are skipped for a while so we do not keep
# spending their rate limit (adsb.fi counts rejected requests too).
ADSB_RATE_LIMIT_COOLDOWN = 60
ADSB_FORBIDDEN_COOLDOWN = 900
_adsb_provider_cooldowns = {}


def _adsb_point_url(base_url, lat, lon, radius):
    template = base_url if '{lat}' in base_url else f"{base_url}{ADSB_POINT_PATH}"
    return template.format(lat=lat, lon=lon, radius=radius)


def _adsb_cache_bypass_pattern(base_url):
    if '{' in base_url:
        return base_url.split('{', 1)[0]
    return f'{base_url}/v2/point'


# Create a cached session specifically for flight requests
flight_session = CachedSession(
    'flight_cache',
    backend='memory',
    expire_after=3600,  # Cache expires after 1 hour
    urls_expire_after={
        **{_adsb_cache_bypass_pattern(url): 0 for url in ADSB_API_BASE_URLS},
        f'{AEROAPI_BASE_URL}/account/usage': 0,  # Do not cache usage endpoint check
    }
)

# Set urllib3 logging level to INFO to reduce debug noise
logging.getLogger('urllib3').setLevel(logging.INFO)
logging.getLogger('requests_cache').setLevel(logging.INFO)
logging.getLogger('requests_cache.patcher').setLevel(logging.INFO)

dotenv.load_dotenv(override=True)
lat = os.getenv('Coordinates_LAT')
lon = os.getenv('Coordinates_LNG')

MIN_FLIGHT_CHECK_INTERVAL = 1
DEFAULT_FLIGHT_CHECK_INTERVAL = 5
DEFAULT_FLIGHT_ACTIVE_CHECK_INTERVAL = 2


def parse_flight_interval_env(name, default, minimum=MIN_FLIGHT_CHECK_INTERVAL):
    """Parse a positive integer polling interval from an environment variable."""
    raw = os.getenv(name)
    if raw is None or not str(raw).strip():
        return max(minimum, int(default))
    try:
        return max(minimum, int(str(raw).strip()))
    except (TypeError, ValueError):
        logger.warning(
            "Invalid %s value %r, using default %s",
            name,
            raw,
            default,
        )
        return max(minimum, int(default))


radius = int(os.getenv('flight_max_radius', 3))
flight_check_interval = parse_flight_interval_env(
    'flight_check_interval', DEFAULT_FLIGHT_CHECK_INTERVAL
)
flight_active_check_interval = parse_flight_interval_env(
    'flight_active_check_interval', DEFAULT_FLIGHT_ACTIVE_CHECK_INTERVAL
)
ADSB_REQUEST_INTERVAL = parse_flight_interval_env('adsb_request_interval', 15)
aeroapi_enabled = os.getenv("aeroapi_enabled", "false").lower() == "true"
aeroapi_key = os.getenv("aeroapi_key")
aeroapi_enable_paid_usage = os.getenv("aeroapi_enable_paid_usage", "false").lower() == "true"
aeroapi_active_hours = os.getenv("aeroapi_active_hours", "0-24")
_metadata_cache_lock = Lock()


def _flight_metadata_cache_path(filename):
    return Path(os.getenv("flight_metadata_cache_dir", "cache")).expanduser() / filename


def _read_flight_metadata_cache(filename):
    cache_path = _flight_metadata_cache_path(filename)
    # Older standalone installs stored metadata beside the application code.
    merged = {}
    for path in dict.fromkeys((Path(filename), cache_path)):
        try:
            with path.open("r", encoding="utf-8") as handle:
                cached = json.load(handle)
            if isinstance(cached, dict):
                merged.update(cached)
            else:
                logger.warning("Ignoring invalid flight metadata cache %s", path)
        except FileNotFoundError:
            continue
        except (OSError, ValueError) as exc:
            logger.warning("Could not read flight metadata cache %s: %s", path, exc)
    return merged


def _cache_flight_metadata(filename, code, metadata):
    path = _flight_metadata_cache_path(filename)
    temporary = None
    try:
        with _metadata_cache_lock:
            cached = _read_flight_metadata_cache(filename)
            cached[code] = metadata
            path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=path.parent,
                prefix=f".{path.name}.", suffix=".tmp", delete=False,
            ) as handle:
                temporary = Path(handle.name)
                json.dump(cached, handle)
            temporary.replace(path)
    except (OSError, ValueError, TypeError) as exc:
        # A missing writable volume must not discard otherwise valid API data.
        logger.warning("Could not persist flight metadata cache %s: %s", path, exc)
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError as exc:
                logger.warning("Could not remove temporary metadata cache: %s", exc)


class RecentFlightCache:
    """Bounded, thread-safe cache of the most recently observed flights."""

    def __init__(self, max_entries=4):
        self.max_entries = max(1, max_entries)
        self._entries = OrderedDict()
        self._lock = Lock()

    @staticmethod
    def _identity(flight):
        return next(
            (
                str(flight.get(field)).strip()
                for field in ("hex", "callsign", "flight_number", "registration")
                if flight.get(field) and str(flight.get(field)).strip()
            ),
            None,
        )

    def record(self, flight, observed_at=None):
        identity = self._identity(flight)
        if not identity:
            return False
        entry = dict(flight)
        entry["observed_at"] = observed_at or datetime.now()
        with self._lock:
            self._entries.pop(identity, None)
            self._entries[identity] = entry
            while len(self._entries) > self.max_entries:
                self._entries.popitem(last=False)
        return True

    def recent(self):
        with self._lock:
            return [dict(entry) for entry in reversed(self._entries.values())]


def update_display_with_recent_flights(epd, flights, set_base_image=False):
    """Render a compact newest-first flight history for the 2.13-inch display."""
    width = epd.height
    height = epd.width
    mode = "1" if epd.is_bw_display else "RGB"
    background = 1 if epd.is_bw_display else "white"
    image = Image.new(mode, (width, height), background)
    draw = ImageDraw.Draw(image)
    font_paths = get_font_paths()
    try:
        header_font = ImageFont.truetype(font_paths["dejavu_bold"], 14)
        primary_font = ImageFont.truetype(font_paths["dejavu_bold"], 12)
        detail_font = ImageFont.truetype(font_paths["dejavu"], 10)
    except (IOError, KeyError):
        header_font = primary_font = detail_font = ImageFont.load_default()

    draw.text((7, 4), "Recent flights", fill="black", font=header_font)
    draw.line([(7, 22), (width - 7, 22)], fill="black", width=1)
    for index, flight in enumerate(flights[:4]):
        top = 27 + index * 23
        identifier = next(
            (
                str(flight.get(field)).strip()
                for field in ("flight_number", "callsign", "registration")
                if flight.get(field) and str(flight.get(field)).strip()
            ),
            "",
        )
        observed_at = flight.get("observed_at")
        observed = (
            observed_at.strftime("%H:%M") if hasattr(observed_at, "strftime") else ""
        )
        draw.text((7, top), identifier[:15], fill="black", font=primary_font)
        if observed:
            observed_width = draw.textbbox((0, 0), observed, font=detail_font)[2]
            draw.text(
                (width - 7 - observed_width, top + 1),
                observed,
                fill="black",
                font=detail_font,
            )
        origin = str(flight.get("origin_code") or "").strip()
        destination = str(flight.get("destination_code") or "").strip()
        route = " → ".join(part for part in (origin, destination) if part)
        draw.text((7, top + 12), route[:25], fill="black", font=detail_font)

    image = image.rotate(DISPLAY_SCREEN_ROTATION, expand=True)
    with display_lock:
        buffer = epd.getbuffer(image)
        if hasattr(epd, "displayPartial"):
            if set_base_image:
                epd.init()
                epd.displayPartBaseImage(buffer)
            else:
                epd.displayPartial(buffer)
        else:
            epd.display(buffer)
    return True


def is_aeroapi_active():
    """Check if the current time is within the configured active hours for AeroAPI calls"""
    if not aeroapi_active_hours:
        return True
    
    import datetime
    current_hour = datetime.datetime.now().hour
    
    # Handle multiple time periods separated by commas
    time_periods = aeroapi_active_hours.split(',')
    
    for period in time_periods:
        period = period.strip()
        if '-' in period:
            start_hour, end_hour = map(int, period.split('-'))
            # Handle wrap-around (e.g., 22-6 means 10PM to 6AM)
            if start_hour <= end_hour:
                # Normal range (e.g., 8-18 means 8AM to 6PM inclusive)
                if start_hour <= current_hour <= end_hour:
                    return True
            else:
                # Wrap-around range (e.g., 22-6 means 10PM to 6AM inclusive)
                if current_hour >= start_hour or current_hour <= end_hour:
                    return True
        else:
            # Single hour
            if current_hour == int(period):
                return True
    
    return False


def _retry_after_seconds(response, default):
    try:
        return max(1, int(response.headers.get('Retry-After', default)))
    except (TypeError, ValueError):
        return default


def fetch_adsb_point(lat, lon, radius):
    """Fetch nearby aircraft from the first healthy compatible ADS-B API."""
    now = time.time()
    for base_url in ADSB_API_BASE_URLS:
        if _adsb_provider_cooldowns.get(base_url, 0) > now:
            logger.debug("Skipping ADS-B provider %s during cooldown", base_url)
            continue
        try:
            response = flight_session.get(
                _adsb_point_url(base_url, lat, lon, radius),
                headers=ADSB_REQUEST_HEADERS,
                timeout=10,
            )
            if response.status_code != 200:
                logger.warning(
                    "ADS-B provider %s returned HTTP %s",
                    base_url,
                    response.status_code,
                )
                if response.status_code == 429:
                    _adsb_provider_cooldowns[base_url] = now + _retry_after_seconds(
                        response, ADSB_RATE_LIMIT_COOLDOWN
                    )
                elif response.status_code == 403:
                    _adsb_provider_cooldowns[base_url] = now + ADSB_FORBIDDEN_COOLDOWN
                continue
            payload = response.json()
            if not isinstance(payload, dict) or not isinstance(payload.get('ac'), list):
                logger.warning("ADS-B provider %s returned an invalid payload", base_url)
                continue
            return payload
        except Exception as exc:
            logger.warning("ADS-B provider %s failed: %s", base_url, exc)
    return None


def get_adsb_request_interval(
    display_check_interval,
    active=False,
    active_check_interval=None,
):
    """Return the external ADS-B request interval in seconds.

    When idle, keep external position requests at least as slow as
    ADSB_REQUEST_INTERVAL. When flights are nearby or flight mode is active,
    allow faster polling down to the 1 request/second API limit.
    """
    if active:
        target = (
            flight_active_check_interval
            if active_check_interval is None
            else active_check_interval
        )
        return max(MIN_FLIGHT_CHECK_INTERVAL, target)
    return max(
        MIN_FLIGHT_CHECK_INTERVAL,
        display_check_interval,
        ADSB_REQUEST_INTERVAL,
    )


def _has_airborne_flights(flights):
    return any(flight.get('altitude') != "ground" for flight in flights)


@lru_cache(maxsize=1024)
def haversine(lat1, lon1, lat2, lon2):
    R = 6371000
    lat1 = float(lat1)
    lon1 = float(lon1)
    lat2 = float(lat2)
    lon2 = float(lon2)
    dLat = math.radians(lat2 - lat1)
    dLon = math.radians(lon2 - lon1)
    a = math.sin(dLat / 2) * math.sin(dLat / 2) + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(dLon / 2) * math.sin(dLon / 2)
    c = 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))
    return R * c / 1000

def gather_flights_within_radius(
    lat,
    lon,
    radius=radius*2,
    distance_threshold=radius,
    flight_check_interval=flight_check_interval,
    aeroapi_enabled=False,
    active_check_interval=None,
    is_polling_active=None,
    is_cooldown_active=None,
    start_thread=True,
):
    """Gather flights within radius and return a function to get flights within threshold"""
    monitored_flights = []
    lock = Lock()
    stop_event = Event()  # Create stop_event here
    # Initialize backoff with 1 minute initial and 1 hour max
    _backoff = ExponentialBackoff(initial_backoff=60, max_backoff=3600)
    idle_check_interval = max(MIN_FLIGHT_CHECK_INTERVAL, int(flight_check_interval))
    resolved_active_interval = max(
        MIN_FLIGHT_CHECK_INTERVAL,
        flight_active_check_interval
        if active_check_interval is None
        else int(active_check_interval),
    )
    last_check_time = None
    logger.debug(f"Monitoring flights within {radius}km of {lat}, {lon}, with threshold {distance_threshold} km")

    def has_nearby_flights():
        with lock:
            return _has_airborne_flights(monitored_flights)

    def should_poll_actively():
        if callable(is_cooldown_active) and is_cooldown_active():
            return False
        if has_nearby_flights():
            return True
        if callable(is_polling_active) and is_polling_active():
            return True
        return False

    def current_request_interval():
        return get_adsb_request_interval(
            idle_check_interval,
            active=should_poll_actively(),
            active_check_interval=resolved_active_interval,
        )

    def poll_once(current_time=None):
        nonlocal last_check_time
        current_time = time.time() if current_time is None else current_time
        request_interval = current_request_interval()

        # Ensure minimum interval between checks
        if last_check_time is not None and (current_time - last_check_time) < request_interval:
            return False

        # Check if we should retry based on backoff
        if not _backoff.should_retry():
            logger.warning(f"Skipping flight data request, backing off until {_backoff.get_retry_time_str()}")
            return False

        try:
            data = fetch_adsb_point(lat, lon, radius)
            if data is not None:
                logger.debug(f"Found {len(data['ac']) if data and 'ac' in data else 0} flights.")

                with lock:
                    # Clear old flights that haven't been updated recently
                    # Aircraft without a current position cannot be ranked by distance
                    positioned = [
                        flight for flight in data.get('ac', [])
                        if flight.get('hex') and flight.get('lat') is not None and flight.get('lon') is not None
                    ]
                    current_hex_ids = {flight['hex'] for flight in positioned}
                    monitored_flights[:] = [f for f in monitored_flights if f['hex'] in current_hex_ids]

                    # Update or add new flights
                    for flight in positioned:
                        hex_id = flight.get('hex')
                        current_distance = haversine(lat, lon, flight.get('lat'), flight.get('lon'))

                        # Update existing flight or add new one
                        existing_flight = next((f for f in monitored_flights if f['hex'] == hex_id), None)
                        if existing_flight:
                            existing_flight['last_distance'] = current_distance
                            existing_flight['lat'] = flight.get('lat', existing_flight.get('lat', ''))
                            existing_flight['lon'] = flight.get('lon', existing_flight.get('lon', ''))
                            if 'alt_baro' in flight:
                                existing_flight['altitude'] = flight.get('alt_baro', '')
                            if 'gs' in flight:
                                existing_flight['ground_speed'] = flight.get('gs')
                            if 'true_heading' in flight:
                                existing_flight['heading'] = flight.get('true_heading', '')
                            if flight.get('flight') and flight.get('flight', '').strip():
                                existing_flight['callsign'] = flight.get('flight', '').strip()
                            existing_flight['last_update'] = current_time
                        else:
                            monitored_flights.append({
                                'hex': hex_id,
                                'last_distance': current_distance,
                                'callsign': flight.get('flight', '').strip(),
                                'lat': flight.get('lat', ''),
                                'lon': flight.get('lon', ''),
                                'registration': flight.get('r', ''),
                                'description': flight.get('desc', ''),
                                'operator': flight.get('ownOp', ''),
                                'aircraft_type': flight.get('t', ''),
                                'aircraft_year': flight.get('year'),
                                'ground_speed': flight.get('gs'),
                                'squawk': flight.get('squawk', ''),
                                'emergency': flight.get('emergency', ''),
                                'altitude': flight.get('alt_baro', ''),
                                'heading': flight.get('true_heading', ''),
                                'last_update': current_time
                            })
                _backoff.update_backoff_state(True)
            else:
                _backoff.update_backoff_state(False)
                logger.error("All configured ADS-B providers failed")

            last_check_time = current_time
            return True

        except Exception as e:
            _backoff.update_backoff_state(False)
            logger.error(f"Error gathering flight data: {e}")
            last_check_time = current_time
            return False

    def gather_data():
        while not stop_event.is_set():
            current_time = time.time()

            # Check if we should retry based on backoff
            if not _backoff.should_retry():
                logger.warning(f"Skipping flight data request, backing off until {_backoff.get_retry_time_str()}")
                stop_event.wait(5)  # Short sleep when backing off
                continue

            request_interval = current_request_interval()
            # Ensure minimum interval between checks
            if last_check_time is not None and (current_time - last_check_time) < request_interval:
                remaining = request_interval - (current_time - last_check_time)
                stop_event.wait(min(1, remaining))  # Short sleep to prevent CPU spinning
                continue

            poll_once(current_time)

            # Recompute interval after updating monitored_flights so newly
            # detected or departed flights take effect immediately.
            next_interval = current_request_interval()
            time_to_sleep = max(0, next_interval - (time.time() - current_time))
            if time_to_sleep > 0:
                stop_event.wait(time_to_sleep)

    def get_flights_within_distance():
        with lock:
            flights_in_range = sorted(
                (dict(f) for f in monitored_flights if f['last_distance'] <= distance_threshold),
                key=lambda x: x['last_distance'],
            )
            if flights_in_range:
                closest_flight = flights_in_range[0]
                logger.debug(f"Closest flight: {closest_flight.get('callsign', 'Unknown')} at {closest_flight['last_distance']:.1f}km")
            return flights_in_range

    get_flights_within_distance.has_nearby_flights = has_nearby_flights
    get_flights_within_distance.get_request_interval = current_request_interval
    get_flights_within_distance.poll_once = poll_once
    get_flights_within_distance.stop = stop_event.set

    if start_thread:
        # Start the data gathering thread
        gather_thread = threading.Thread(target=gather_data, daemon=True)
        gather_thread.start()

    # Return the getter function
    return get_flights_within_distance

def enhance_flight_data(flight_data):
    '''Enhance flight data with additional information from AeroAPI'''
    logger.debug(f"Enhancing flight data for {flight_data['callsign']}")
    if not flight_data.get('callsign'):
        logger.error(f"No callsign found for {flight_data}")
        return flight_data
    flight_data_enhanced = aeroapi_get_flight(flight_data['callsign'].strip())
    if not flight_data_enhanced:
        logger.error(f"No flight data found for {flight_data['callsign']}")
        return flight_data
    # Add null check for closest_flight_data
    elif flight_data_enhanced:
        # Update operator if not already set
        
        operator_iata = flight_data_enhanced.get('operator_iata', '')
        if operator_iata:
            operator_name = aeroapi_get_operator(operator_iata.strip())
            if operator_name:
                flight_data_enhanced['operator_name'] = operator_name
                logger.debug(f"Operator name set for {flight_data['callsign']}: {operator_name}")

        # Get aircraft type description - add null check
        if flight_data_enhanced.get("aircraft_type"):
            logger.debug(f"Aircraft type set for {flight_data['callsign']}: {flight_data_enhanced['aircraft_type']}")
            manufacturer, type = aeroapi_get_plane_type(flight_data_enhanced["aircraft_type"])
            flight_data_enhanced["manufacturer"] = manufacturer 
            flight_data_enhanced["type"] = type
        if not flight_data_enhanced.get("aircraft_type") and flight_data_enhanced.get("description"):
            flight_data_enhanced["type"] = flight_data_enhanced.get("description")
        elif flight_data_enhanced.get("description"):
                parts = flight_data_enhanced["description"].split(" ", 1)
                if len(parts) == 2:
                    flight_data_enhanced["manufacturer"] = parts[0]
                    flight_data_enhanced["type"] = parts[1]
                else:
                    flight_data_enhanced["type"] = flight_data_enhanced["description"]
        
        # Construct flight number - add null checks
        if flight_data_enhanced.get("operator_iata") and flight_data_enhanced.get("flight_number"):
            flight_data_enhanced["flight_number"] = format_flight_number(
                flight_data_enhanced["operator_iata"],
                flight_data_enhanced["flight_number"]
            )
            logger.debug(f"Flight number set for {flight_data['callsign']}: {flight_data_enhanced['flight_number']}")
        # Update closest flight with new data
        flight_data.update(flight_data_enhanced)

        return flight_data


def format_flight_number(operator_iata, flight_number):
    if operator_iata and flight_number:
        return f"{operator_iata}{flight_number}"
    return None

# Create a global backoff instance for AeroAPI
_aeroapi_backoff = ExponentialBackoff(initial_backoff=30, max_backoff=3600)  # 30s to 1 hour

def _aeroapi_get_data(endpoint, url_params=None, call_params=None):
    """Internal function to make AeroAPI requests with backoff handling"""
    if not _aeroapi_backoff.should_retry():
        logger.warning(f"Skipping AeroAPI request, backing off until {_aeroapi_backoff.get_retry_time_str()}")
        return None

    try:
        api_base_url = AEROAPI_BASE_URL
        headers = {
            "x-apikey": aeroapi_key,
            "Content-Type": "application/json"
        }
        
        # Build the URL properly
        request_url = f"{api_base_url}/{endpoint}"
        if url_params:
            request_url += f"/{url_params}"
        if call_params:
            # Ensure we're using ? for query parameters, not / for path parameters
            request_url += f"?{call_params}"
        
        logger.debug(f"Making AeroAPI request to: {request_url}")
        response = flight_session.get(request_url, headers=headers, timeout=10)
        
        # Log response details
        logger.debug(f"AeroAPI response status: {response.status_code}")
        if response.status_code != 200:
            logger.warning(f"AeroAPI error response: {response.text}")
        
        if response.status_code == 200:
            _aeroapi_backoff.update_backoff_state(True)
            return response.json()
        else:
            _aeroapi_backoff.update_backoff_state(False)
            logger.error(f"AeroAPI request failed with status {response.status_code}")
            return None

    except Exception as e:
        _aeroapi_backoff.update_backoff_state(False)
        logger.error(f"Error in AeroAPI request: {str(e)}", exc_info=True)
        return None

def aeroapi_get_data(endpoint, url_params=None, call_params=None):
    if not aeroapi_enabled:
        logger.info("AeroAPI is not enabled, please set aeroapi_enabled to true in the .env file")
        return None

    if not aeroapi_key and aeroapi_enabled:
        logger.error("AeroAPI key not found, please set the key in the .env file")
        return None
    
    # Always allow account endpoint for usage checking
    if endpoint == "account":
        #logger.debug("Checking AeroAPI usage")
        return _aeroapi_get_data(endpoint, url_params, call_params)
    
    # Check if we're in active hours before making API calls
    if not is_aeroapi_active():
        logger.debug("AeroAPI calls are disabled outside of active hours")
        return None
    
    if aeroapi_get_usage():
        logger.debug(f"Getting data from AeroAPI endpoint: {endpoint}")
        return _aeroapi_get_data(endpoint, url_params, call_params)
    return None

aeroapi_usage_data = []

def aeroapi_get_usage():
    global aeroapi_usage_data  # Ensure we are using the global variable
    current_time = time.time()
    last_real_data_time = None
    last_real_data_index = -1
    first_day_of_month = time.strftime("%Y-%m-01", time.gmtime())

    # Find the last recorded real usage data point
    for index, entry in enumerate(reversed(aeroapi_usage_data)):
        if entry[2] == "real":
            last_real_data_time = entry[0]
            last_real_data_index = len(aeroapi_usage_data) - 1 - index
            break

    # Check if we need to fetch fresh usage data
    if last_real_data_time is None or (current_time - last_real_data_time >= 3600):
        usage_data = aeroapi_get_data("account", "usage", f"start={first_day_of_month}")
        if usage_data is not None:
            total_cost = usage_data.get("total_cost", 0)
            # Remove old data before the last real usage data
            if last_real_data_index != -1:
                aeroapi_usage_data = aeroapi_usage_data[last_real_data_index + 1:]
            aeroapi_usage_data.append((current_time, total_cost, "real"))
        else:
            return False

    if aeroapi_usage_data and current_time - aeroapi_usage_data[-1][0] < 3600:
        # Calculate the interpolated cost based on the number of API calls made since the last real data point
        num_api_calls = len(aeroapi_usage_data) - last_real_data_index - 1
        interpolated_cost = aeroapi_usage_data[last_real_data_index][1] + (num_api_calls * 0.01)
        aeroapi_usage_data.append((current_time, interpolated_cost, "interpolated"))
        logger.debug(f"Using interpolated usage cost: {interpolated_cost}")
        if interpolated_cost >= 4.0 and not aeroapi_enable_paid_usage:
            logger.warning(f"Interpolated cost reached 4.0 USD: {interpolated_cost}, blocking further API calls due to uncertainty in cost calculation and to avoid potential charges.")
            return False
        return True

    total_cost = aeroapi_usage_data[-1][1]
    if not aeroapi_enable_paid_usage and total_cost > 4.8:
        logger.warning(f"Total cost exceeds 4.8 USD: {total_cost}, the free quota is 5 USD. Under current settings, further API calls are blocked.")
        return False
    elif aeroapi_enable_paid_usage and total_cost > 4.8:
        logger.warning(f"Total cost exceeds 4.8 USD: {total_cost}, the free quota is 5 USD. Under current settings, further API calls are allowed.")
        logger.info(f"Total cost: {total_cost}")
        return True
    elif total_cost <= 4.8:
        logger.debug(f"AeroAPI total cost: {total_cost}, within free quota.")
        return True
    return False

def aeroapi_get_flight(callsign):
        flight_data = aeroapi_get_data("flights", callsign, "max_pages=1")
        if not flight_data or 'flights' not in flight_data or not flight_data['flights']:
            logger.error(f"No flight data found for {callsign}")
            return None
        if flight_data and 'flights' in flight_data and flight_data['flights']:
            first_flight = flight_data['flights'][0]
            origin = first_flight.get('origin', {}) or {}
            destination = first_flight.get('destination', {}) or {}

            origin_code = origin.get('code_iata', '')
            origin_name = origin.get('name', '')
            origin_city = origin.get('city', '')
            
            destination_code = destination.get('code_iata', '')
            destination_name = destination.get('name', '')
            destination_city = destination.get('city', '')

            type = first_flight.get('type', '')
            
            result = {
                "origin_code": origin_code,
                "origin_name": origin_name,
                "origin_city": origin_city,
                "destination_code": destination_code,
                "destination_name": destination_name,
                "destination_city": destination_city,
                "type": type
            }
            # Add all fields from first_flight to result
            for key, value in first_flight.items():
                if key not in result:  
                    result[key] = value

            return result
        return None
        
def aeroapi_get_operator(operator_code_iata):
    logger.debug(f"Getting operator data for {operator_code_iata}")
    
    # Check if operators.json exists and read its content
    cached_operators = _read_flight_metadata_cache('operators.json')

    # Check if the operator is already cached
    if operator_code_iata in cached_operators:
        logger.debug(f"Using cached operator data for {operator_code_iata}")
        cached_data = cached_operators[operator_code_iata]
        # Handle both old string format and new dict format
        if isinstance(cached_data, dict):
            operator_name = cached_data.get('name', '')
            operator_shortname = cached_data.get('shortname', '')
            if len(operator_name) > 15 and operator_shortname:
                return operator_shortname
            return operator_name
        else:
            # Old format - just return the string
            return cached_data

    # Not cached, make API call
    operator_data = aeroapi_get_data("operators", operator_code_iata)
    if operator_data:
        operator_code = operator_data.get('iata', '')
        operator_name = operator_data.get('name', '')
        operator_shortname = operator_data.get('shortname', '')

        operator_info = {
            "icao": operator_data.get('icao', None),
            "iata": operator_data.get('iata', None),
            "callsign": operator_data.get('callsign', None),
            "name": operator_data.get('name', ''),
            "country": operator_data.get('country', None),
            "location": operator_data.get('location', None),
            "phone": operator_data.get('phone', None),
            "shortname": operator_data.get('shortname', None),
            "url": operator_data.get('url', None),
            "wiki_url": operator_data.get('wiki_url', None),
            "alternatives": []
        }
        
        # Cache the new operator data
        _cache_flight_metadata('operators.json', operator_code_iata, operator_info)
        logger.debug(f"Operator name set for {operator_code_iata}: {operator_name}")
        if len(operator_name) > 15 and operator_shortname:
            return operator_shortname
        return operator_name
    return None


def aeroapi_get_plane_type(aircraft_type):
        if not aircraft_type:
            return None, None

        # Check if types.json exists and read its content
        cached_types = _read_flight_metadata_cache('types.json')

        # Check if the type is already cached
        if aircraft_type in cached_types:
            type_info = cached_types[aircraft_type]
            return type_info['manufacturer'], type_info['type']

        # Get new data from API
        type_data = aeroapi_get_data("aircraft/types", aircraft_type)
        if type_data:
            type_info = {
                "manufacturer": type_data.get('manufacturer', ''),
                "type": type_data.get('type', ''),
                "description": type_data.get('description', ''),
                "engine_count": type_data.get('engine_count', None),
                "engine_type": type_data.get('engine_type', None)
            }
            
            # Cache the new type data
            _cache_flight_metadata('types.json', aircraft_type, type_info)

            return type_info['manufacturer'], type_info['type']
        
        return None, None
    

if __name__ == "__main__":
    print("Starting flight monitoring")
    get_flights = gather_flights_within_radius(lat, lon, radius=100, distance_threshold=10)
    time.sleep(5)  # Add a short delay to allow data gathering
    seen_flights = []
    try:
        while True:
            flights = get_flights()
            if flights:
                for flight in flights:
                    existing_flight = next((f for f in seen_flights if f['hex'] == flight['hex']), None)
                    if not existing_flight:
                        aeroapi_result = aeroapi_get_flight(flight['callsign'].strip())
                        if not flight['operator'] and aeroapi_result:
                            operator_iata = aeroapi_result.get('operator_iata', '')
                            if operator_iata:
                                operator_name = aeroapi_get_operator(operator_iata.strip())
                                if operator_name:
                                    flight['operator'] = operator_name
                        if aeroapi_result:
                            flight.update(aeroapi_result)
                        print(f"Flight: {flight['callsign']} ({flight['hex']}) is {flight['last_distance']:.1f}km away. "
                              f"Origin: {flight.get('origin_name', '')} ({flight.get('origin_code', '')}), "
                              f"{flight.get('origin_city', '')}. "
                              f"Destination: {flight.get('destination_name', '')} ({flight.get('destination_code', '')}), "
                              f"{flight.get('destination_city', '')}. "
                              f"Type: {flight.get('type', '')}. "
                              f"Operator: {flight['operator']}. "
                              f"Description: {flight['description']}. ")
                        seen_flights.append(flight)
                    else:
                        previous_distance = existing_flight['last_distance']
                        current_distance = flight['last_distance']
                        if current_distance < previous_distance:
                            print(f"Flight {flight['callsign']} is getting closer: now at {current_distance:.1f} km.")
                        elif current_distance > previous_distance:
                            print(f"Flight {flight['callsign']} is getting farther away: now at {current_distance:.1f} km.")
                        else:
                            print(f"Flight {flight['callsign']} remains at the same distance: {current_distance:.1f} km.")
                        existing_flight.update(flight)
            time.sleep(10)
    except KeyboardInterrupt:
        print("Stopping flight monitoring")


def update_display_with_flights(epd, flights, set_base_image=False):
    """Update the display with flight information."""
    # Create a new image with mode 'RGB'
    width = epd.height  # Account for rotation
    height = epd.width
    if epd.is_bw_display:
        Himage = Image.new('1', (width, height), 1)  # 1 is white in 1-bit mode
    else:
        Himage = Image.new('RGB', (width, height), 'white')
    draw = ImageDraw.Draw(Himage)

    # Get font paths based on the operating system
    font_paths = get_font_paths()
    # Try to load fonts
    try:
        font_tiny = ImageFont.truetype(font_paths['dejavu'], 10)
        font_small = ImageFont.truetype(font_paths['dejavu'], 12)
        font_medium = ImageFont.truetype(font_paths['dejavu_bold'], 15)
        font_large = ImageFont.truetype(font_paths['dejavu_bold'], 24)
        font_xl = ImageFont.truetype(font_paths['dejavu_bold'], 36)
        emoji_font = ImageFont.truetype(font_paths['emoji'], 16)
        emoji_font_large = ImageFont.truetype(font_paths['emoji'], 20)
        logger.debug(f"Loaded fonts successfully from paths: {font_paths}")
    except IOError as e:
        logger.error(f"Failed to load fonts: {str(e)}")
        font_tiny = font_small = font_medium = font_large = font_xl = emoji_font = emoji_font_large = ImageFont.load_default()

    MARGIN = 8  # Slightly smaller margin
    flight_details = flights[0]

    # Top section: Flight number and operator
    if not flight_details:
        logger.error(f"Flight details not found: {flight_details}")
        return
    operator = flight_details.get('operator_name', '')
    flight_number = flight_details.get('flight_number', '')
    flight_number_font_size = font_small if aeroapi_enabled else font_medium
    if not flight_number:
        flight_number = flight_details.get('registration', '')

    # Draw operator name
    if operator:
        operator_name = operator.get('name', '') if isinstance(operator, dict) else operator
        # Trim operator name if it's too long
        operator_font_size = font_small
        if len(operator_name) > 15:
            operator_font_size = font_tiny
            operator_name = operator_name[:18] + "..."
        draw.text((MARGIN, MARGIN), operator_name, fill='black', font=operator_font_size)
    else:
        callsign = flight_details.get('callsign', " ")
        operator_font_size = font_medium
        draw.text((MARGIN, MARGIN), callsign, fill='black', font=operator_font_size)
    # Draw flight number with plane emoji
    # Split emoji and text to use different fonts
    draw.text((width - 85 - MARGIN, MARGIN), "✈️", fill='black', font=emoji_font)
    draw.text((width - 60 - MARGIN, MARGIN), flight_number, fill='black', font=flight_number_font_size)

    # Draw horizontal line under header
    if aeroapi_enabled and (flight_details.get('origin_code', '') or flight_details.get('destination_code', '')):
        draw.line([(MARGIN, 22), (width - MARGIN, 22)], fill='black', width=1)

    # Main section: Origin -> Distance -> Destination
    y_pos = 16  # Moved up even further
    distance_font_size = font_small if (aeroapi_enabled and (flight_details.get('origin_code', '') or flight_details.get('destination_code', ''))) else font_medium
    # Draw distance at the top
    distance = f"{flight_details['last_distance']:.1f} km"
    distance_bbox = draw.textbbox((0, 0), distance, font=distance_font_size)
    distance_width = distance_bbox[2] - distance_bbox[0]
    distance_x = (width - distance_width) // 2
    if aeroapi_enabled and (flight_details.get('origin_code', '') or flight_details.get('destination_code', '')):
        draw.text((distance_x, MARGIN), distance, fill='black', font=distance_font_size)
    else:
        draw.text((distance_x, height//2 - distance_font_size.size//2-5), distance, fill='black', font=distance_font_size)

    # Origin and Destination (moved up)
    y_pos = y_pos + 10  # Reduced spacing further

    # Origin
    origin_code = flight_details.get('origin_code', '')
    draw.text((MARGIN, y_pos), origin_code, fill='black', font=font_xl)
    # Draw origin city name below the code, but closer
    draw.text((MARGIN, y_pos + font_xl.size+3 ), flight_details.get('origin_city', ''), fill='black', font=font_tiny)

    # Draw arrow
    if flight_details.get('origin_code', '') or flight_details.get('destination_code', ''):
        arrow = "→"
        arrow_bbox = draw.textbbox((0, 0), arrow, font=font_large)
        arrow_width = arrow_bbox[2] - arrow_bbox[0]
        arrow_x = (width - arrow_width) // 2
        draw.text((arrow_x, y_pos + 8), arrow, fill='black', font=font_large)

    # Destination
    dest_code = flight_details.get('destination_code', '')
    dest_city = flight_details.get('destination_city', '')
    dest_bbox = draw.textbbox((0, 0), dest_code, font=font_xl)
    dest_width = dest_bbox[2] - dest_bbox[0]
    dest_x = width - dest_width - MARGIN

    # Draw destination code
    draw.text((dest_x, y_pos), dest_code, fill='black', font=font_xl)
    # Draw destination city name below the code, but closer
    dest_city_bbox = draw.textbbox((0, 0), dest_city, font=font_tiny)
    dest_city_width = dest_city_bbox[2] - dest_bbox[0]
    dest_city_x = width - dest_city_width - MARGIN
    draw.text((dest_city_x, y_pos + font_xl.size+3), dest_city, fill='black', font=font_tiny)

    # Bottom section: Aircraft details
    bottom_y = height - 25  # Moved up slightly

    # Draw horizontal line above bottom section
    draw.line([(MARGIN, bottom_y - 15), (width - MARGIN, bottom_y - 15)], fill='black', width=1)

    # Aircraft type with emoji
    if flight_details.get('type', ''):
        type_length = len(flight_details.get('manufacturer', '')) + len(flight_details.get('type', '')) + 1
    else:
        type_length = len(flight_details.get('description', ''))
    if flight_details.get('type', ''):
        type_text = f"{flight_details.get('manufacturer', '')} {flight_details.get('type', '')}"
    else:
        type_text = f"{flight_details.get('description', '')}"

    if type_length > 15:
        type_text = type_text[:15] + "..."
    draw.text((MARGIN, bottom_y - 3), "🛩️", fill='black', font=emoji_font)
    draw.text((MARGIN + 20, bottom_y - 3), type_text, fill='black', font=font_small)

    # Altitude with emoji
    if flight_details.get('altitude') == "ground":
        draw.text((width - 50 - MARGIN, bottom_y - 3), "On the ground", fill='black', font=font_small)
    else:
        if not flight_altitude_convert_feet:
            alt_text = f"{flight_details.get('altitude', '')} ft"
        else:
            altitude_in_meters = float(flight_details.get('altitude', '')) * 0.3048
            alt_text = f"{altitude_in_meters:.0f} m"
        draw.text((width - 85 - MARGIN, bottom_y - 3), "⛰️", fill='black', font=emoji_font)
        draw.text((width - 60 - MARGIN, bottom_y - 3), alt_text, fill='black', font=font_small)

    # Rotate image for display
    Himage = Himage.rotate(DISPLAY_SCREEN_ROTATION, expand=True)

    # Display the image
    with display_lock:
        buffer = epd.getbuffer(Himage)
        if hasattr(epd, 'displayPartial'):
            if set_base_image:
                logger.debug("Setting base image for flight display mode")
                epd.init()
                epd.displayPartBaseImage(buffer)
            else:
                logger.debug("Using partial display update for flight info")
                epd.displayPartial(buffer)
        else:
            logger.debug("Using full display update for flight info")
            epd.display(buffer)


def check_flights(
    epd,
    get_flights,
    flight_check_interval=flight_check_interval,
    active_check_interval=None,
):
    """Check for flights within the set radius and update the display if any are found."""
    refresh_minimal_time = int(os.getenv('refresh_minimal_time', '30'))
    idle_interval = max(MIN_FLIGHT_CHECK_INTERVAL, int(flight_check_interval))
    active_interval = max(
        MIN_FLIGHT_CHECK_INTERVAL,
        flight_active_check_interval
        if active_check_interval is None
        else int(active_check_interval),
    )
    # Use active interval when partial updates are supported, otherwise use minimal refresh time
    display_refresh_interval = active_interval if hasattr(epd, 'displayPartial') else refresh_minimal_time
    last_display_update = 0
    current_flight_data = None

    while True:
        try:
            current_time = time.time()
            flights_within_3km = get_flights()
            active_flight_found = False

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

                # Enhance the flight data with additional details
                if closest_flight:
                    active_flight_found = True
                    logger.debug(f"Closest flight: {closest_flight}")
                    enhanced_flight = enhance_flight_data(closest_flight)
                    logger.debug(f"Enhanced flight: {enhanced_flight}")

                    # Check if we should update the display
                    should_update = False
                    if current_flight_data is None:
                        should_update = True
                        # First display, set base image if partial updates supported
                        if hasattr(epd, 'displayPartial'):
                            update_display_with_flights(epd, [enhanced_flight], set_base_image=True)
                        else:
                            update_display_with_flights(epd, [enhanced_flight])
                    elif (current_time - last_display_update) >= display_refresh_interval:
                        should_update = True
                        update_display_with_flights(epd, [enhanced_flight])

                    if should_update:
                        current_flight_data = enhanced_flight
                        last_display_update = current_time
            else:
                # No flights detected
                if current_flight_data is not None:  # We were tracking a flight
                    if (current_time - last_display_update) >= refresh_minimal_time:
                        logger.info("No flights detected and minimal refresh time passed, exiting flight mode")
                        current_flight_data = None
                        if hasattr(epd, 'exit_flight_mode'):
                            epd.exit_flight_mode()
                        last_display_update = current_time

            has_nearby = getattr(get_flights, "has_nearby_flights", None)
            is_active = active_flight_found or (callable(has_nearby) and has_nearby())
            sleep_time = active_interval if is_active else idle_interval
            time.sleep(sleep_time)

        except Exception as e:
            logger.error(f"Error in flight check loop: {e}", exc_info=True)
            # Sleep on error to prevent rapid error loops
            time.sleep(idle_interval)
