"""A public city forecast. Only the host config supplies the city centre."""
from datetime import datetime, timedelta
from http.client import HTTPException
from urllib.parse import urlencode

from core.scheduler import ActionResult
from evolution.planner import Tool
from evolution.workflow import require
from tools.weather import _fetch, _ENDPOINT, _number


_SKY = {
    0: "晴", 1: "晴间多云", 2: "多云", 3: "阴", 45: "雾", 48: "雾凇",
    51: "毛毛雨", 53: "毛毛雨", 55: "毛毛雨", 56: "冻毛毛雨", 57: "冻毛毛雨",
    61: "小雨", 63: "中雨", 65: "大雨", 66: "冻雨", 67: "冻雨",
    71: "小雪", 73: "中雪", 75: "大雪", 77: "雪粒", 80: "阵雨", 81: "阵雨",
    82: "强阵雨", 85: "阵雪", 86: "强阵雪", 95: "雷暴", 96: "雷暴伴冰雹", 99: "雷暴伴冰雹",
}


def unavailable():
    return dict(ok=False, sky=None, low=None, high=None, rain=None, rain_time=None)


def summarize(data, now):
    """Open-Meteo hourly accumulations cover the *preceding* hour."""
    day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    daily, hourly = data["daily"], data["hourly"]
    units = data["daily_units"]
    if (data["utc_offset_seconds"] != int(now.utcoffset().total_seconds())
            or daily["time"][0] != day.date().isoformat()
            or units["temperature_2m_min"] != "°C" or units["temperature_2m_max"] != "°C"
            or units["weather_code"] != "wmo code"
            or any(data["hourly_units"][field] != "mm" for field in ("rain", "showers"))):
        return unavailable()
    low, high = daily["temperature_2m_min"][0], daily["temperature_2m_max"][0]
    code = daily["weather_code"][0]
    if (not _number(low, -100, 70) or not _number(high, low, 70)
            or type(code) is not int or code not in _SKY):
        return unavailable()
    first = None
    for index in range(now.hour + 1, 25):
        end = day + timedelta(hours=index)
        if hourly["time"][index] != end.strftime("%Y-%m-%dT%H:%M"):
            return unavailable()
        rain = [hourly[k][index] for k in ("rain", "showers")]
        if not all(_number(value, 0) for value in rain):
            return unavailable()
        if first is None and any(rain):
            hour = index - 1
            first = "这一小时内" if hour == now.hour else f"{hour}点左右"
    return dict(ok=True, sky=_SKY[code], low=round(low), high=round(high),
                rain=first is not None, rain_time=first)


class CityForecast:
    def __init__(self, config, clock, zone):
        self.city = config["name"]
        self.clock, self.zone = clock, zone
        require(zone.key == "Asia/Shanghai" and _number(config["latitude"], -90, 90)
                and _number(config["longitude"], -180, 180), "invalid city profile")
        self.url = _ENDPOINT + "?" + urlencode(dict(
            latitude=config["latitude"], longitude=config["longitude"], timezone=zone.key,
            forecast_days=2, hourly="rain,showers", daily="weather_code,temperature_2m_min,temperature_2m_max"))
        self.tool = Tool("city_forecast", "city_weather",
                         f"{self.city}今日真实预报（Open-Meteo）。按降雨情况播报时，switch 选择 rain。",
                         {"args": {}, "result": {"ok": "boolean，是否查询成功",
                          "sky": "天气概况", "low": "最低温度，摄氏度", "high": "最高温度，摄氏度",
                          "rain": "boolean，今天接下来有雨为 true，无雨为 false，查询失败为 null",
                          "rain_time": "预计开始降雨的时间，已含点左右等单位，只有 rain 为 true 时可用"}})

    def read(self):
        try:
            data = _fetch(self.url, 6)
            return summarize(data, datetime.fromtimestamp(self.clock(), self.zone))
        except (OSError, ValueError, HTTPException, KeyError, IndexError, TypeError, OverflowError):
            return unavailable()

    def handle(self, request):
        if request.payload != {}:
            return ActionResult("failed", reason="unexpected_city_args")
        return ActionResult("completed", self.read())
