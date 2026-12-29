"""Site capabilities. Live data comes from approved handlers, previews never use them."""

from datetime import datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from core.scheduler import ActionResult
from core.windows import DailyWindow
from evolution.planner import Catalog, Tool
from evolution.workflow import execute, require
from tools.contact import ContactService
from tools.city_forecast import CityForecast, unavailable
from tools.intervals import SERIES_TOOL, handle_intervals
from tools.miot_device import MiotDeviceService, SimulatedMiotBackend


SPEAK = Tool("speak", "speak", "Request a local spoken sentence in Chinese.",
             {"args": {"text": "nonempty string up to 160 characters"}, "result": {"accepted": "boolean"}})
EVENT_LABELS = {"contact_entry_opened": "开门", "contact_entry_closed": "关门", "manual": "指令触发"}
PERMISSIONS = {"contact_entry": "入户门磁", "city_weather": "城市公开预报（Open-Meteo）",
               "miot_read": "白名单米家设备协议与状态", "miot_control": "白名单米家设备控制",
               "calculate": "数据统计", "speak": "设备语音（可能由云端合成）"}


def speech_text(payload):
    require(type(payload) is dict and set(payload) == {"text"}, "expected speak(text=...)")
    value = payload["text"]
    require(type(value) is str and value.strip() and len(value) <= 160 and value.isprintable(),
            "expected one short printable utterance")
    return value


class SkillSite:
    """The host supplies the optional public city and the permitted contact."""

    def __init__(self, scheduler, profile, speak, *, miot_backend=None):
        self.clock = scheduler.store.clock
        self.window = DailyWindow(**profile["event_window"])
        self.zone = ZoneInfo(self.window.timezone)
        self.contact = ContactService(scheduler, "entry", event_window=self.window)
        tools = [SPEAK, SERIES_TOOL]
        handlers = {"interval_stats": handle_intervals, "speak": speak}
        events = dict(self.contact.events)
        self.city = None
        if "public_city" in profile:
            self.city = CityForecast(profile["public_city"], self.clock, self.zone)
            tools.append(self.city.tool)
            handlers[self.city.tool.name] = self.city.handle
        self.miot = None
        if "miot_devices" in profile or profile.get("miot_discovery"):
            self.miot = MiotDeviceService(profile.get("miot_devices", []), backend=miot_backend)
            tools.extend(self.miot.tools)
            handlers.update(self.miot.handlers)
            events["manual"] = None
        self.catalog = Catalog(tools, events=events, handlers=handlers)

    def refresh_catalog(self):
        tools = [SPEAK, SERIES_TOOL]
        handlers = {"interval_stats": handle_intervals, "speak": self.catalog.handlers["speak"]}
        events = dict(self.contact.events)
        if self.city is not None:
            tools.append(self.city.tool)
            handlers[self.city.tool.name] = self.city.handle
        if self.miot is not None:
            tools.extend(self.miot.tools)
            handlers.update(self.miot.handlers)
            events["manual"] = None
        self.catalog = Catalog(tools, events=events, handlers=handlers)

    def context(self, when):
        now = datetime.fromtimestamp(when, self.zone)
        return {"now": now.isoformat()}

    def due(self, workflow, at):
        return self.window.deadline(at) is not None and (
            "window" not in workflow or DailyWindow(**workflow["window"]).deadline(at) is not None)

    def verify(self, workflow, capabilities):
        """Probe nullable and changing sensor data in isolation, without a live request."""
        primary = self.preview(workflow)
        if "city_weather" in capabilities:
            for row in (dict(ok=True, sky="阵雨", low=-3, high=10, rain=True, rain_time="19点左右"),
                        dict(ok=True, sky="晴", low=0, high=9, rain=False, rain_time=None),
                        unavailable()):
                _, speech = self.preview(workflow, city_sample=row)
                require(len(speech) <= 1, "combine the reminder into one speak call per event")
                require(row["ok"] or not any(ch.isdigit() for line in speech for ch in line),
                        '预报不可用时的台词包含数字。若只要求报时，请将 query 改成 ""，去掉预报条件，'
                        '只写一条 when 为 {} 的报时台词。若需要天气，查询失败时只提示暂时查不到。')
            require(len(primary[1]) <= 1, "use exclusive guards for at most one speak per event")
        return primary

    def preview(self, workflow, *, city_sample=None):
        """Replay one synthetic subscribed event through the real interpreter, without effects."""
        require(bool(workflow["events"]), "an event subscription is required")
        day = datetime.fromtimestamp(self.clock(), self.zone)
        begin = day.replace(hour=0, minute=0, second=0, microsecond=0)
        window = DailyWindow(**workflow["window"]) if "window" in workflow else self.window
        require(window.timezone == self.window.timezone, "use the host timezone")
        times = ((begin + timedelta(minutes=i)).timestamp() for i in range(1440))
        at = next((ts for ts in times if self.window.deadline(ts) and window.deadline(ts)), None)
        require(at is not None, "event window does not overlap the authorized contact window")
        event = workflow["events"][0]
        state = "open" if event == self.contact.opened else "closed"
        sample = dict(self.context(at), kind=event, event_id="preview", sensor="entry",
                      state=state, observed_at=at, valid_until=at + 1, reason=None)
        prompts = []

        def simulate(name, args, index):
            if name == "speak":
                prompts.append(speech_text(args))
                response = ActionResult("completed", {"accepted": True})
            elif name == "city_forecast" and self.city:
                require(args == {}, "city_forecast() takes no arguments")
                fixture = dict(ok=True, sky="多云", low=8, high=16, rain=True, rain_time="16点左右")
                response = ActionResult("completed", city_sample if city_sample is not None else fixture)
            elif name == "interval_stats":
                response = handle_intervals(SimpleNamespace(payload=args))
            else:
                raise ValueError("tool not in preview catalog")
            require(response.status == "completed", response.reason or "invalid tool call")
            return {"status": response.status, "value": response.value, "reason": response.reason}

        execute(workflow, sample, {}, simulate, None, timeout=3)
        label = datetime.fromtimestamp(at, self.zone).strftime("%H:%M") + " " + EVENT_LABELS[event]
        return label, prompts

    def preview_l3(self, bundle):
        """Replay L3 workflow test cases through a spec-enforcing simulator, without real hardware."""
        from evolution.validator import transform

        source = bundle["source"]
        workflow = bundle["workflow"]
        summary = []
        for case in bundle["tests"]:
            sim = SimulatedMiotBackend(self.miot.devices) if self.miot else None
            spoken = []

            def simulate(name, args, _index):
                if name == "speak":
                    spoken.append(speech_text(args))
                    return {"status": "completed", "value": {"accepted": True}, "reason": None}
                if self.miot and name in self.miot.handlers:
                    res = self.miot.simulate_call(sim, name, args)
                    return {"status": res.status, "value": res.value, "reason": res.reason}
                if name == "interval_stats":
                    res = handle_intervals(SimpleNamespace(payload=args))
                    return {"status": res.status, "value": res.value, "reason": res.reason}
                raise ValueError(f"tool {name} not available in L3 preview")

            outcome = execute(workflow, case["input"], case.get("state", {}), simulate,
                              lambda value: transform(source, value), timeout=4)
            cmd = case["input"].get("command", "") if isinstance(case["input"], dict) else ""
            summary.append({
                "command": cmd,
                "actions": sim.log if sim else [],
                "speech": spoken,
                "result": outcome["result"],
            })
        return summary
