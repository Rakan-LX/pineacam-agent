"""One isolated opening with an afternoon shower forecast. Only the supplied Skill decides what to say."""

from datetime import datetime
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

from core.loader import SkillRegistry
from core.permissions import OwnerBinding, OwnerMessage, Permissions
from core.scheduler import Scheduler
from core.storage import Store
from evolution.planner import Catalog, Tool
from evolution.publisher import Evolution
from evolution.runtime import WorkflowRuntime
from tools.contact import ContactService
from tools.intervals import SERIES_TOOL, handle_intervals
from tools.weather import WEATHER_TOOL, WeatherService, _FIELDS


MORNING = datetime.fromisoformat("2027-01-05T09:45:00+08:00")


def forecast(_url, _timeout, *, day=MORNING):
    start = int(day.replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
    hourly = {name: [0.0] * 25 for name in _FIELDS}
    hourly["time"] = list(range(start, start + 25 * 3600, 3600))
    hourly["rain"][17] = hourly["precipitation"][17] = 0.6  # 16:00–17:00
    return {"hourly": hourly, "utc_offset_seconds": 0,
            "hourly_units": {name: spec[1] for name, spec in _FIELDS.items()}}


def prepare(path, root, store, *, day, expires_at, event_window=None):
    """One temporary test identity and one Skill. No production registration."""
    prompts = []

    def message(token, body):
        return OwnerMessage(token, "demo", "local", "p2p", body)

    def speak(request):
        prompts.append(request.payload["text"])
        return {"accepted": True}

    permissions = Permissions(store, OwnerBinding("demo", "local"))
    scheduler = Scheduler(store, SkillRegistry(store))
    sensor = ContactService(scheduler, "entry", event_window=event_window)
    weather = WeatherService(fetch=lambda url, timeout: forecast(url, timeout, day=day),
                             clock=store.clock)
    voice = Tool("speak", "speak", "Local speech preview", {"args": {"text": "string"}})
    catalog = Catalog([WEATHER_TOOL, SERIES_TOOL, voice], events=sensor.events,
                      handlers={"weather_forecast": weather.handle, "interval_stats": handle_intervals,
                                "speak": speak})
    engine = Evolution(store, permissions, catalog, None, model="external-demo",
                       runtime_root=root / "active", quarantine_root=root / "staging")
    runtime = WorkflowRuntime(engine, scheduler)
    draft = engine.stage_skill(message("1", "仅本次演示"), path, capabilities=catalog.capabilities)
    engine.approve(message("2", draft.approval_text), draft.candidate_id)
    release = engine.publish(draft.candidate_id)
    permissions.authorize(message("3", "演示"), "demo", skill=release.name,
                          capabilities=release.capabilities, expires_at=expires_at)
    runtime.follow("demo")
    return sensor, runtime, prompts


def dispatch(runtime, prompts, now):
    location = {"latitude": 39.90, "longitude": 116.39, "timezone": "Asia/Shanghai",
                "date": now.date().isoformat()}
    result = runtime.dispatch_next("demo", context={"now": now.isoformat(), "location": location})
    if result["status"] != "completed" or len(prompts) != 1:
        raise RuntimeError("the Skill did not produce exactly one reminder")
    return prompts[0]


def demo(path, root, store):
    sensor, runtime, prompts = prepare(path, root, store, day=MORNING, expires_at=store.clock() + 60)
    print("09:45  ·  入口门磁打开（模拟）")
    sensor.observe("closed", observed_at=store.clock() - 1, snapshot=True)
    sensor.observe("open", observed_at=store.clock())
    print("16:00  ·  预报有雨（模拟）")
    text = dispatch(runtime, prompts, MORNING)
    print("松果 CAM  ·  " + text)
    return text


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("python -B -m tests.demo_skill <skill-directory>")
    with TemporaryDirectory() as folder, Store(":memory:", clock=MORNING.timestamp) as store:
        demo(Path(sys.argv[1]).resolve(), Path(folder).resolve(), store)
