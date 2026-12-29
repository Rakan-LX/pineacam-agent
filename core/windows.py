"""Daily local time limits for event sources and authorized workflows."""

from dataclasses import dataclass
from datetime import datetime, timedelta
import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


@dataclass(frozen=True, slots=True)
class DailyWindow:
    start: str
    end: str
    timezone: str

    def __post_init__(self):
        if self.start == self.end or any(
            type(t) is not str or not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", t)
            for t in (self.start, self.end)
        ):
            raise ValueError("expected distinct HH:MM boundaries")
        if type(self.timezone) is not str or not 0 < len(self.timezone) <= 120:
            raise ValueError("expected an IANA timezone")
        try:
            ZoneInfo(self.timezone)
        except ZoneInfoNotFoundError:
            raise ValueError("unknown timezone") from None

    def deadline(self, at):
        """Return the exclusive closing instant, or None outside the interval."""
        local = datetime.fromtimestamp(at, ZoneInfo(self.timezone))
        hm = local.strftime("%H:%M")
        if self.start < self.end:
            if not self.start <= hm < self.end:
                return None
        elif self.end <= hm < self.start:
            return None
        elif hm >= self.start:
            local += timedelta(days=1)
        hour, minute = map(int, self.end.split(":"))
        return local.replace(hour=hour, minute=minute, second=0, microsecond=0).timestamp()
