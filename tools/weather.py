"""Hourly forecasts for an explicitly scoped location and local date."""

from datetime import UTC, date, datetime, time, timedelta
import http.client
import json
import math
import urllib.error
import urllib.parse
import urllib.request
from time import time as unix_time
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from core.scheduler import ActionResult
from evolution.planner import Tool


_ENDPOINT = "https://api.open-meteo.com/v1/forecast"
_HOUR = 3600
_MAX_BYTES = 128 * 1024
_FIELDS = {
    "temperature_2m": ("temperature_c", "°C", None, None),
    "precipitation": ("precipitation_mm", "mm", 0, None),
    "precipitation_probability": ("precipitation_probability_percent", "%", 0, 100),
    "rain": ("rain_mm", "mm", 0, None),
    "showers": ("showers_mm", "mm", 0, None),
    "weather_code": ("weather_code", "wmo code", 0, 99),
}

WEATHER_TOOL = Tool(
    "weather_forecast",
    "weather",
    "Query hourly public forecasts for explicit coordinates, local date and timezone.",
    {
        "args": {
            "latitude": "WGS84 number from -90 to 90",
            "longitude": "WGS84 number from -180 to 180",
            "date": "local date in YYYY-MM-DD",
            "timezone": "IANA zone name",
            "region": "optional location label",
        },
        "result": {
            "status": "ok, unavailable or invalid",
            "reason": "null or a stable failure code",
            "source": "provider and endpoint",
            "simulated": "true for injected provider responses",
            "published_at": "null when the provider does not report publication time",
            "fetched_at": "UTC ISO timestamp for retrieval",
            "valid_until": "UTC ISO timestamp for local freshness expiry",
            "coverage": "start_at and end_at of the requested local day",
            "hourly": (
                "chronological forecast intervals with start_at, end_at, temperature_c, "
                "rain_mm (rain), showers_mm (showers), precipitation_mm (total precipitation "
                "including snow), precipitation_probability_percent and weather_code. "
                "A null numeric field means missing data, not zero. Accumulations and "
                "precipitation probability apply to the preceding hour ending at end_at."
            ),
        },
    },
)


class _RejectRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        return None


def _fetch(url, timeout):
    opener = urllib.request.build_opener(_RejectRedirect())
    request = urllib.request.Request(url, headers={"Accept": "application/json"})
    with opener.open(request, timeout=timeout) as response:
        body = response.read(_MAX_BYTES + 1)
    if len(body) > _MAX_BYTES:
        raise ValueError("weather response too large")
    return json.loads(body)


def _number(value, minimum=None, maximum=None):
    return (
        type(value) in (int, float)
        and (minimum is None or value >= minimum)
        and (maximum is None or value <= maximum)
        and (type(value) is int or math.isfinite(value))
        and (type(value) is float or value.bit_length() <= 53)
    )


def _query_input(payload):
    required = {"latitude", "longitude", "date", "timezone"}
    if type(payload) is not dict or not required <= payload.keys() <= required | {"region"}:
        raise ValueError("expected latitude, longitude, date and timezone")
    latitude = payload["latitude"]
    longitude = payload["longitude"]
    region = payload.get("region")
    if not _number(latitude, -90, 90) or not _number(longitude, -180, 180):
        raise ValueError("invalid location")
    if "region" in payload and (type(region) is not str or not 0 < len(region) <= 120 or not region.strip()):
        raise ValueError("invalid region label")
    date_text, timezone = payload["date"], payload["timezone"]
    if type(date_text) is not str or len(date_text) != 10:
        raise ValueError("invalid date")
    day = date.fromisoformat(date_text)
    if date_text != day.isoformat():
        raise ValueError("invalid date")
    if type(timezone) is not str or not 0 < len(timezone) <= 120:
        raise ValueError("invalid timezone")
    return latitude, longitude, region, day, ZoneInfo(timezone)


def _iso(epoch, zone=UTC):
    return datetime.fromtimestamp(epoch, zone).isoformat()


def _hour_param(epoch):
    return datetime.fromtimestamp(epoch, UTC).strftime("%Y-%m-%dT%H:%M")


def _parse_hours(response, start, end, zone):
    if type(response) is not dict or response.get("error") is True:
        raise ValueError("invalid weather response")
    if type(response.get("utc_offset_seconds")) is not int or response["utc_offset_seconds"] != 0:
        raise ValueError("weather response is not in UTC")
    hourly, units = response["hourly"], response["hourly_units"]
    times = hourly["time"]
    if type(times) is not list or not 1 <= len(times) <= 30:
        raise ValueError("invalid forecast time axis")
    for source, (_, unit, _, _) in _FIELDS.items():
        values = hourly[source]
        if units.get(source) != unit or type(values) is not list or len(values) != len(times):
            raise ValueError("invalid forecast series")

    first = math.floor(start / _HOUR) * _HOUR + _HOUR
    last = math.ceil(end / _HOUR) * _HOUR
    expected = list(range(first, last + 1, _HOUR))
    if any(type(t) is not int for t in times):
        raise ValueError("invalid forecast timestamp")
    selected = [(i, t) for i, t in enumerate(times) if first <= t <= last]
    if [t for _, t in selected] != expected:
        raise ValueError("incomplete forecast coverage")
    rows = []
    for index, epoch in selected:
        row = {"start_at": _iso(epoch - _HOUR, zone), "end_at": _iso(epoch, zone)}
        for source, (output, _, low, high) in _FIELDS.items():
            value = hourly[source][index]
            if value is not None and not _number(value, low, high):
                raise ValueError("invalid forecast value")
            row[output] = value
        rows.append(row)
    if not any(any(row[field[0]] is not None for field in _FIELDS.values()) for row in rows):
        raise ValueError("missing forecast values")
    return rows


class WeatherService:
    def __init__(self, *, fetch=None, clock=unix_time, timeout=5.0, ttl=1800):
        if not _number(timeout, 0.1, 30) or not _number(ttl, 1, 86400):
            raise ValueError("invalid weather timeout or freshness limit")
        if not callable(clock) or (fetch is not None and not callable(fetch)):
            raise TypeError("weather clock and fetch must be callable")
        self.fetch = _fetch if fetch is None else fetch
        self.simulated = fetch is not None
        self.clock = clock
        self.timeout = timeout
        self.ttl = ttl

    def query(self, payload):
        """Return JSON data, explicitly labeling injected transport as simulated."""
        result = {
            "status": "invalid",
            "reason": "invalid_location_date_or_timezone",
            "source": {"provider": "Open-Meteo", "url": _ENDPOINT},
            "simulated": self.simulated,
            "published_at": None,
            "fetched_at": None,
            "valid_until": None,
            "location": None,
            "date": None,
            "timezone": None,
            "coverage": None,
            "hourly": [],
        }
        try:
            latitude, longitude, region, day, zone = _query_input(payload)
            now = self.clock()
            days_ahead = (day - datetime.fromtimestamp(now, zone).date()).days
            if not 0 <= days_ahead < 7:
                return dict(result, reason="date_out_of_range")
            start = datetime.combine(day, time.min, zone).timestamp()
            end = datetime.combine(day + timedelta(days=1), time.min, zone).timestamp()
            if start >= end:
                return dict(result, reason="local_date_has_no_time")
        except (ValueError, ZoneInfoNotFoundError, OverflowError):
            return result

        result.update({
            "status": "unavailable",
            "location": {"latitude": latitude, "longitude": longitude, "region": region},
            "date": day.isoformat(),
            "timezone": zone.key,
            "coverage": {"start_at": _iso(start, zone), "end_at": _iso(end, zone)},
        })
        params = urllib.parse.urlencode({
            "latitude": latitude,
            "longitude": longitude,
            "timezone": "GMT",
            "timeformat": "unixtime",
            "hourly": ",".join(_FIELDS),
            "start_hour": _hour_param(math.floor(start / _HOUR) * _HOUR),
            "end_hour": _hour_param(math.ceil(end / _HOUR) * _HOUR),
        })
        try:
            response = self.fetch(f"{_ENDPOINT}?{params}", self.timeout)
        except urllib.error.HTTPError as error:
            error.close()
            return dict(result, reason="provider_unavailable")
        except TimeoutError:
            return dict(result, reason="timeout")
        except urllib.error.URLError as error:
            reason = "timeout" if isinstance(error.reason, TimeoutError) else "network_error"
            return dict(result, reason=reason)
        except (OSError, http.client.HTTPException):
            return dict(result, reason="network_error")
        except (ValueError, RecursionError):
            return dict(result, reason="invalid_provider_response")

        fetched = self.clock()
        result["fetched_at"] = _iso(fetched)
        if fetched >= end:
            return dict(result, reason="forecast_expired")
        try:
            hourly = _parse_hours(response, start, end, zone)
        except (AttributeError, KeyError, TypeError, ValueError):
            return dict(result, reason="invalid_provider_response")
        return dict(
            result, status="ok", reason=None, hourly=hourly,
            valid_until=_iso(min(end, fetched + self.ttl)),
        )

    def handle(self, request):
        """Catalog adapter. The platform action gate owns authorization."""
        return ActionResult("completed", self.query(request.payload))
