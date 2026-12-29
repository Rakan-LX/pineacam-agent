"""The LCD displays one public instruction. Device state stays platform-owned."""

from dataclasses import dataclass
import math
import time
import unicodedata


TITLE_LIMIT = 10
DETAIL_LIMIT = 18

# The agent only needs these two fields. The active session, allowed output,
# visibility and deadline come from the host, never from a model's arguments.
DISPLAY_SCHEMA = {
    "type": "object",
    "properties": {
        "title": {"type": "string", "minLength": 1, "maxLength": TITLE_LIMIT},
        "detail": {"type": "string", "maxLength": DETAIL_LIMIT},
    },
    "required": ["title"],
    "additionalProperties": False,
}


@dataclass(frozen=True, slots=True)
class ScreenMessage:
    title: str
    detail: str = ""

    def __post_init__(self):
        for value, limit in ((self.title, TITLE_LIMIT), (self.detail, DETAIL_LIMIT)):
            if (type(value) is not str or len(value) > limit or value.strip() != value
                    or any(unicodedata.category(ch)[0] == "C" or ch in "\u2028\u2029" for ch in value)):
                raise ValueError("expected one short line of plain text")
        if not self.title:
            raise ValueError("missing display title")

    @classmethod
    def parse(cls, request):
        if type(request) is not dict or not {"title"} <= request.keys() <= {"title", "detail"}:
            raise ValueError("expected title and optional detail only")
        return cls(request["title"], request.get("detail", ""))


@dataclass(frozen=True, slots=True)
class PublicHint:
    """One host-approved, short-lived line pair for the current foreground session."""

    message: ScreenMessage
    session: object
    until: float

    @classmethod
    def authorize(cls, request, *, session, allowed, until, now=None):
        """The host supplies approved public text, never the model or the visitor."""
        now = time.monotonic() if now is None else now
        message = ScreenMessage.parse(request)
        if (session is None or message not in allowed or type(until) not in (float, int)
                or not math.isfinite(until) or not now < until):
            raise ValueError("no current public display grant")
        return cls(message, session, until)

    def current(self, foreground, now):
        return self.message if self.session is foreground and now < self.until else None


# System cues describe actual media availability, not business decisions.
STANDBY = ScreenMessage("您好，欢迎来访", "麦克风亮起后，请直接说话")
CONNECTING = ScreenMessage("正在连接", "请稍候")
LISTENING = ScreenMessage("我在听，请讲")
THINKING = ScreenMessage("请稍候", "正在确认")
SPEAKING = ScreenMessage("请听我说")
DONE = ScreenMessage("已确认，谢谢", "本次接待已结束")
UNAVAILABLE = ScreenMessage("接待暂不可用", "正在尝试重新连接")
STOPPING = ScreenMessage("正在结束接待", "谢谢来访")
CUES = {
    "standby": STANDBY, "connecting": CONNECTING, "listening": LISTENING,
    "thinking": THINKING, "speaking": SPEAKING, "done": DONE,
}
