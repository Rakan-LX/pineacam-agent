"""Opt-in, one-request weather probe for the Royal Observatory in Greenwich."""

from datetime import UTC, datetime, time, timedelta
import json
from pathlib import Path
import sys
from time import monotonic


_FIELDS = (
    "temperature_c",
    "precipitation_mm",
    "precipitation_probability_percent",
    "rain_mm",
    "showers_mm",
    "weather_code",
)
_FAILURES = {
    "date_out_of_range",
    "forecast_expired",
    "invalid_location_date_or_timezone",
    "invalid_provider_response",
    "local_date_has_no_time",
    "network_error",
    "provider_unavailable",
    "timeout",
}


def _timestamp(value):
    stamp = datetime.fromisoformat(value)
    if stamp.utcoffset() != timedelta(0):
        raise ValueError("expected UTC timestamp")
    return stamp


def _summarize(result, day, now):
    if result["status"] != "ok":
        reason = result["reason"]
        return {
            "status": "unavailable",
            "reason": reason if isinstance(reason, str) and reason in _FAILURES else "unexpected_status",
        }

    start = datetime.combine(day, time.min, UTC)
    end = start + timedelta(days=1)
    rows = result["hourly"]
    coverage = result["coverage"]
    hour = timedelta(hours=1)
    coverage_ok = (
        len(rows) == 24
        and _timestamp(coverage["start_at"]) == start
        and _timestamp(coverage["end_at"]) == end
        and all(
            _timestamp(row["start_at"]) == start + index * hour
            and _timestamp(row["end_at"]) == start + (index + 1) * hour
            for index, row in enumerate(rows)
        )
    )
    counts = {field: sum(type(row[field]) in (int, float) for row in rows) for field in _FIELDS}
    fetched = _timestamp(result["fetched_at"])
    valid_until = _timestamp(result["valid_until"])
    fresh = (
        fetched <= now < valid_until
        and valid_until == min(fetched + timedelta(minutes=30), end)
    )
    source_ok = result["source"] == {
        "provider": "Open-Meteo",
        "url": "https://api.open-meteo.com/v1/forecast",
    }
    publication_reported = result["published_at"] is not None
    verified = (
        coverage_ok
        and all(counts.values())
        and fresh
        and source_ok
        and not publication_reported
        and result["simulated"] is False
        and result["date"] == day.isoformat()
        and result["timezone"] == "UTC"
        and result["reason"] is None
    )
    return {
        "status": "ok" if verified else "verification_failed",
        "hour_count": len(rows),
        "hourly_field_counts": counts,
        "coverage_ok": coverage_ok,
        "fresh": fresh,
        "source_ok": source_ok,
        "publication_reported": publication_reported,
        "fetched_age_seconds": round((now - fetched).total_seconds(), 3),
        "valid_for_seconds": round((valid_until - now).total_seconds(), 3),
    }


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv != ["--live-weather"]:
        print("Usage: python3 -I -B tests/probe_weather.py --live-weather", file=sys.stderr)
        return 2

    started = monotonic()
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        from tools.weather import WeatherService

        day = datetime.now(UTC).date()
        service = WeatherService(timeout=10.0)
        result = service.query({
            "latitude": 51.4779,
            "longitude": -0.0015,
            "date": day.isoformat(),
            "timezone": "UTC",
        })
        summary = _summarize(result, day, datetime.now(UTC))
    except Exception:
        summary = {"status": "error", "reason": "probe_error"}
    summary["elapsed_ms"] = round((monotonic() - started) * 1000)
    print(json.dumps(summary, sort_keys=True))
    return 0 if summary["status"] == "ok" else 1


if __name__ == "__main__":
    sys.exit(main())
