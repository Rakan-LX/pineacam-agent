"""Authorize and render the delivery task card through the paired Feishu chat."""

from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from hmac import compare_digest
from secrets import token_urlsafe
from threading import Event, RLock, Thread
import time

from core.loader import DELIVERY, SkillRegistry
from core.permissions import OwnerBinding, OwnerMessage, Permissions, Task
from core.storage import Store, timestamp
from skills.delivery.intent import IntentUnavailable, PICKUP_PREFIX, PickupGrant, interpret_owner_instruction


TASK_ID = "delivery"
ACTION_START = "delivery.start"
ACTION_STANDBY = "delivery.standby"
ACTION_STOP = "delivery.stop"
SCHEMA_VERSION = 1
CARD_TTL = 300
MESSAGE_TTL = 300
BEIJING = timezone(timedelta(hours=8))
_STARTING = "正在开启，等待接待就绪"
_STOPPING = "正在停止，等待设备释放"
_ON_DUTY = "值守中"
_STANDBY = "待机"
_UNVERIFIED = "值守状态未确认"
_DUTY_MEDIA_NOTICE = (
    "关闭网页仍继续值守。值守期间向 MiniCPM-o 5.5 发送现场声音和副路画面。"
    "开启视频回传时，回传对话前 5 秒至核实后 5 秒的片段，保留现场原声。"
)
_DUTY_NOTICE = "核实快递放好后自动结束，无需等人离开。" + _DUTY_MEDIA_NOTICE
_PICKUP_NOTICE = (
    "MiniCPM-o 5.5 全双工会话全程主导接待、核对条件、播报取件码与核实取走；"
    "核实取走后自动录完片尾、结束值守并推送视频。" + _DUTY_MEDIA_NOTICE
)
_PICKUP_UNAVAILABLE = "本次取件授权已结束。继续取件请重新发送任务。"
_INTENT_UNAVAILABLE = "快递任务理解暂不可用，请稍后重试。"
_INTENT_HELP = "请说明是收件还是上门取件。收件请提供放置地点。取件请描述现有包裹或位置，并提供手机号后四位及四位数字取件码。启停值守请使用任务卡片。"
_PUSH_RESULTS = {
    "sent": "视频已回传。",
    "failed": "视频回传失败。",
    "unknown": "视频是否送达尚未确认。",
    "cancelled": "视频回传已取消。",
    "not_sent": "未回传视频。",
}
_PUSH_PROGRESS = {
    "not_sent": "未发送", "buffering": "等待核实或补齐片尾", "preparing": "准备视频中", "sending": "发送中",
    "sent": "已回传", "failed": "回传失败", "unknown": "送达待确认", "cancelled": "已取消",
}
_PLACEMENT_PROGRESS = {
    "confirmed": "已核实包裹放好", "incomplete": "包裹未按要求放置", "unconfirmed": "未核实放置位置",
}
_DROPOFF_PROGRESS = {
    "at_target": "包裹位于指定位置，正在收尾", "elsewhere": "包裹放在其他位置",
    "moving": "包裹还在移动", "unclear": "尚未看清放置位置",
}
_PICKUP_PROGRESS = {
    "waiting": "取件值守中", "verified": "尾号已核验，取件接待中",
    "taken": "已核实指定包裹被取走",
    "unauthorized_take": "包裹已被取走，现场授权未完成", "unconfirmed": "未核实包裹是否被取走",
    "invalid": "本次取件授权失效",
}
_DUTY_ENDS = {
    "time_limit": "值守到期", "heartbeat_lost": "连接中断，值守已结束", "paused": "值守已暂停",
    "stopped": "值守已停止", "session_error": "接待会话异常", "stream_error": "画面采集异常",
    "session_ended": "接待会话已结束", "shutdown": "服务已停止", "rule_changed": "任务已变更",
}
_DUTY_REJECTIONS = frozenset({
    "请先开启相机预览。", "快递接待启动失败。", "无法启动快递接待。",
    "快递接待正在运行或释放。", "快递任务已过期或变更。",
    "正在处理上次接待视频，请稍候或停止接待。",
})


@dataclass(frozen=True)
class _Details:
    progress: str
    model_and_audio: str
    video: str
    finishing: bool


@dataclass
class _Card:
    task: Task
    kind: str
    skill_version: str
    issued_at: float
    buttons: tuple[tuple[str, str], ...]
    nonce: str
    status: str
    message_id: str | None = None
    monitor: bool = False
    reusable: bool = False
    details: _Details | None = None

    def valid_at(self, now):
        # First-use invitations are short lived. After the paired owner has
        # operated the card, its controls follow this task's published expiry.
        return (self.issued_at <= now < self.task.expires_at
                and (self.reusable or now - self.issued_at < CARD_TTL))


@dataclass(frozen=True)
class _Published:
    task: Task
    kind: str
    grant: PickupGrant | None = None


@dataclass(frozen=True)
class _Pending:
    lease: _Card
    desired: bool
    started_at: float


@dataclass
class _Completion:
    run_id: str
    text: str
    started_at: float
    current: bool
    notified: bool = False


@dataclass(frozen=True)
class _Updater:
    publish: Callable[[str, dict], bool | None]
    notify: Callable[..., bool] | None
    interval: float
    timeout: float
    settle_delay: float
    monitor_interval: float


def _object(value):
    return value if isinstance(value, dict) else {}


def _label(labels, key):
    return labels.get(key) if isinstance(key, str) else None


def _positive(value):
    return type(value) is int and value > 0


def _duty_details(kind, data):
    state = data.get("state")
    if state not in ("idle", "running", "stopping"):
        return None
    running = state == "running"
    end = _label(_DUTY_ENDS, data.get("end"))
    if kind == "pickup":
        progress = _label(_PICKUP_PROGRESS, data.get("pickup_stage"))
    else:
        progress = _label(_PLACEMENT_PROGRESS, data.get("placement"))
        if running and progress is None:
            if data.get("departed") is True:
                progress = "访客已离场，尚未核实放好"
            else:
                progress = _label(_DROPOFF_PROGRESS, data.get("progress"))
    if end is not None:
        progress = end
    elif progress is None:
        if state == "stopping":
            progress = "正在结束接待"
        elif running:
            progress = "正在接待" if _positive(data.get("visits")) else "等待访客"
        else:
            progress = "等待开始"

    errors = _object(data.get("errors"))
    if running and data.get("model_connected") is True:
        model = "已连接"
    elif running and errors.get("model"):
        model = "连接异常"
    elif running:
        model = "连接中"
    else:
        model = "连接已结束" if data.get("model_ever_connected") is True else "未连接"
    microphone = "收音中" if running and data.get("microphone") is True else "未收音"
    playback = "已提交播报" if _positive(data.get("playback_frames")) else "尚未播报"
    if data.get("push_video") is True:
        video = _label(_PUSH_PROGRESS, data.get("push_status")) or "状态待确认"
    else:
        video = "未开启"
    finishing = state == "stopping" or (state == "idle" and (
        data.get("push_busy") is True or data.get("push_status") in ("buffering", "preparing", "sending")
    ))
    return _Details(progress, f"MiniCPM-o {model} · {microphone} · {playback}", video, finishing)


def _reply(*, card=None, text=None, code=None):
    result = {"schemaVersion": SCHEMA_VERSION}
    if card is not None:
        result["reply"] = {"card": card}
    elif text is not None:
        result["reply"] = {"text": text}
    if code is not None:
        result["code"] = code
    return result


def _ack(kind, message, card=None):
    ack = {"toast": {"type": kind, "content": message}}
    if card is not None:
        ack["card"] = card
    return {"schemaVersion": SCHEMA_VERSION, "ack": ack}


def _message_id(value):
    return isinstance(value, str) and value.startswith("om_") and len(value) > 3


def _button(action, title, lease):
    return {
        "tag": "button",
        "text": {"tag": "plain_text", "content": title},
        "type": "primary" if action == ACTION_START else "default",
        "behaviors": [{
            "type": "callback",
            "value": {
                "action": action,
                "nonce": lease.nonce,
                "taskVersion": lease.task.version,
                "skillVersion": lease.skill_version,
            },
        }],
    }


class DeliveryCards:
    """Store the task in a dedicated database and keep card leases in memory."""

    def __init__(self, binding: OwnerBinding, app_id: str, host_token: str, *, duty, store_path,
                 clock=time.time, intent_model=None):
        if not isinstance(app_id, str) or not app_id.startswith("cli_") or len(app_id) < 5:
            raise ValueError("one Feishu app ID is required")
        if not isinstance(host_token, str) or not host_token.isascii() or not host_token.strip():
            raise ValueError("one local BotMux Bearer token is required")
        self._app_id = app_id
        self._authorization = f"Bearer {host_token}".encode("ascii")
        self._lock = RLock()
        self._clock = clock
        self._card = None
        self._closed = False
        self._intent_model = intent_model
        self._interpreting = set()
        self._message_order = self._last_message_order = 0
        self._operation = None
        self._pending = self._updater = self._watcher = None
        self._completion = None
        self._publishing = None
        self._watch_wakeup = Event()
        self.duty = duty
        self.store = Store(store_path, clock=clock)
        try:
            self.permissions = Permissions(self.store, binding)
            self._registry = SkillRegistry(self.store)
            revision, self._last_message_time = self._restore(app_id)
            # Keep the latest task even after its deadline so observers can
            # distinguish expiration from a bot still waiting for its first task.
            task = self.permissions.get(TASK_ID, version=revision) if revision else None
            self._published = None if task is None else _Published(
                task, "pickup" if task.text.startswith(PICKUP_PREFIX) else "dropoff",
            )
        except BaseException:
            self.store.close()
            raise

    def _restore(self, app_id):
        with self.store.transaction() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS delivery_card_app (
                singleton INTEGER PRIMARY KEY CHECK (singleton = 1), app_id TEXT NOT NULL
            )""")
            db.execute("INSERT OR IGNORE INTO delivery_card_app VALUES (1, ?)", (app_id,))
            if db.execute("SELECT app_id FROM delivery_card_app").fetchone()["app_id"] != app_id:
                raise ValueError("Feishu app differs from the saved delivery pairing")
            prior = db.execute(
                """SELECT t.version, t.revoked, e.received_at FROM tasks t
                   JOIN task_revisions r USING (task_id, version)
                   JOIN owner_events e USING (message_id) WHERE t.task_id = ?""",
                (TASK_ID,),
            ).fetchone()
        if prior is None or prior["revoked"]:
            return None, None
        # On restart use the saved acceptance time as a conservative bound.
        # In memory we can use the verified source creation time directly.
        return prior["version"], prior["received_at"]

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def close(self):
        with self._lock:
            if not self._closed:
                self._closed = True
                self._revoke_pickup()
                self._card = None
                self._pending = None
                self._watch_wakeup.set()
                self.store.close()

    def _revoke_pickup(self):
        published = self._published
        if published is not None and published.grant is not None:
            published.grant.revoke()

    def set_card_updater(self, update, *, notify=None, interval=0.5, timeout=45.0,
                         settle_delay=3.0, monitor_interval=3.0):
        """Register bounded background sinks for card patches and completion notices.

        Give the host's original callback ACK time to reach Feishu before
        sending updates. Once duty is confirmed, check for release at the
        steady-state interval. The notice sink rechecks the supplied authorize
        callback before sending and deduplicates by reception run ID.
        """
        if (
            not callable(update) or (notify is not None and not callable(notify))
            or not 0 < interval <= timeout <= 300
            or not 0 <= settle_delay <= timeout or not 0 < monitor_interval <= CARD_TTL
        ):
            raise ValueError("invalid background card update configuration")
        with self._lock:
            if self._closed:
                raise RuntimeError("delivery cards are closed")
            self._updater = _Updater(update, notify, interval, timeout, settle_delay, monitor_interval)
            self._start_watcher()

    def _start_watcher(self):
        self._watch_wakeup.set()
        lease = self._card
        if (
            lease is not None and lease.message_id is not None
            and self._updater is not None and self._watcher is None
            and (self._pending is not None or lease.monitor or self._updater.notify is not None)
        ):
            watcher = Thread(target=self._watch_duty, name="delivery-card-readback", daemon=True)
            try:
                watcher.start()
            except RuntimeError:
                return
            self._watcher = watcher

    def _lease_current(self, lease):
        if self._closed or self._card is not lease:
            return False
        if not lease.issued_at <= self._clock() < lease.task.expires_at:
            self._revoke_pickup()
            return False
        skill = self._registry.get(DELIVERY.name)
        return self.permissions.get(TASK_ID) == lease.task and skill is not None and skill.version == lease.skill_version

    def _watch_duty(self):
        retry_lease = retry_patch = None
        while True:
            with self._lock:
                lease, pending, updater = self._card, self._pending, self._updater
                if (
                    lease is None or lease.message_id is None or updater is None
                    or (pending is None and not lease.monitor and updater.notify is None)
                    or not self._lease_current(lease)
                ):
                    self._watcher = None
                    return
                if retry_lease is not lease:
                    retry_lease = retry_patch = None
                interval = (
                    updater.interval if pending is not None else max(updater.monitor_interval, updater.settle_delay)
                )
                self._watch_wakeup.clear()
            if self._watch_wakeup.wait(interval):
                continue
            with self._lock:
                if pending is not self._pending or updater is not self._updater or not self._lease_current(lease):
                    continue
                if pending is not None and time.monotonic() - pending.started_at < updater.settle_delay:
                    continue
            observed = self._read_duty(lease.task)
            outcome = self._read_completion(lease) if updater.notify is not None or lease.kind == "pickup" else None
            details = (
                self._read_details(lease.task, lease.kind)
                if pending is None or observed is pending.desired or (outcome is not None and outcome.current) else None
            )
            with self._lock:
                if pending is not self._pending or updater is not self._updater or not self._lease_current(lease):
                    continue
                if outcome is not None and (self._completion is None or self._completion.run_id != outcome.run_id):
                    self._completion = outcome
                finished = (
                    outcome if observed is False and outcome is not None and outcome.current
                    and (pending is None or pending.desired) else None
                )
                if lease.kind == "pickup" and (
                    finished is not None or (pending is None and lease.monitor and observed is False)
                    or (pending is not None and time.monotonic() - pending.started_at >= updater.timeout
                        and observed is not pending.desired)
                ):
                    self._revoke_pickup()
                pickup_startable = lease.kind != "pickup" or self.pickup_grant(lease.task.version) is not None
                replacement = self._readback_card(lease, pending, observed, finished, updater, pickup_startable)
                if details is not None and (pending is None or replacement is not None):
                    candidate = replacement or lease
                    if details != candidate.details:
                        replacement = replace(candidate, details=details)
                if replacement is not None:
                    if (retry_lease is lease and retry_patch is not None
                            and replace(retry_patch, nonce=replacement.nonce) == replacement):
                        replacement = retry_patch
                    retry_lease, retry_patch = lease, replacement
                    self._publishing = lease
                completion = self._completion
            if replacement is not None:
                self._publish_readback(updater, lease, replacement)
            if completion is not None and updater.notify is not None:
                self._notify_completion(updater, lease, completion)

    @staticmethod
    def _readback_card(lease, pending, observed, completion, updater, pickup_startable):
        if completion is not None:
            status = completion.text
        elif pending is not None:
            if observed is pending.desired:
                status = _ON_DUTY if observed else _STANDBY
            elif time.monotonic() - pending.started_at < updater.timeout:
                return None
            else:
                status = _UNVERIFIED
        elif observed is False and lease.monitor:
            status = _STANDBY
        elif observed is True and lease.status != _ON_DUTY:
            status = _ON_DUTY
        else:
            return None
        if status == _UNVERIFIED:
            return replace(lease, status=status, monitor=True)
        active = status == _ON_DUTY
        buttons = ((ACTION_STOP, "停止值守"),) if active else ((ACTION_START, "再次开始值守"),)
        if not active and not pickup_startable:
            buttons = ()
            status = f"{status}\n{_PICKUP_UNAVAILABLE}"
        if pending is None and status == lease.status:
            return None
        return replace(
            lease, status=status, buttons=buttons, monitor=active, reusable=True,
            nonce=lease.nonce if buttons == lease.buttons else token_urlsafe(16),
        )

    def _publish_readback(self, updater, lease, replacement):
        # Leave the previously delivered buttons usable until the patch succeeds.
        try:
            delivered = updater.publish(lease.message_id, self._render_card(replacement)) is not False
        except Exception:
            delivered = False
        with self._lock:
            if delivered and self._lease_current(lease):
                self._card, self._pending = replacement, None
            self._publishing = None

    def _read_completion(self, lease):
        read = getattr(self.duty, "read_outcome", None)
        if not callable(read):
            return None
        try:
            outcome = _object(read(lease.task))
        except (OSError, RuntimeError):
            return None
        run_id = outcome.get("run_id")
        push = outcome.get("push_status")
        if (
            not isinstance(run_id, str) or not 0 < len(run_id) <= 128
            or not isinstance(push, str) or push not in _PUSH_RESULTS
        ):
            return None
        result = outcome.get("end"), outcome.get("placement")
        if lease.kind == "pickup" and result == ("completed", "taken"):
            detail = "已核实快递被取走。"
        elif lease.kind == "pickup" and result == ("pickup_alert", "unauthorized_take"):
            detail = "检测到包裹被取走，现场未通过手机尾号核验或未完成取件授权。"
        elif lease.kind == "pickup" and result == ("pickup_alert", "pickup_unconfirmed"):
            detail = "观察到取件动作，未能核实包裹是否已被取走。"
        elif lease.kind == "pickup" and result[0] == "pickup_invalid":
            detail = (
                "取件问句未能播出。继续取件请重新发送任务。"
                if outcome.get("pickup_prompt_failed") is True
                else "本次取件授权已结束，未观察到包裹被取走。继续取件请重新发送任务。"
            )
        elif lease.kind == "dropoff" and result == ("completed", "confirmed"):
            detail = "快递已核实放在指定位置。"
        else:
            return None
        return _Completion(
            run_id, f"值守结束\n{detail}\n{_PUSH_RESULTS[push]}",
            time.monotonic(), outcome.get("current", True) is True,
        )

    def _notify_completion(self, updater, lease, completion):
        def authorize():
            with self._lock:
                card = self._card
                return (
                    card is not None and card.message_id == lease.message_id
                    and card.task == lease.task and self._lease_current(card)
                    and self._updater is updater and self._completion is completion
                    and not completion.notified and time.monotonic() - completion.started_at < updater.timeout
                )

        if not authorize():
            return
        try:
            delivered = updater.notify(lease.message_id, completion.run_id, completion.text, authorize=authorize)
        except Exception:
            return
        if delivered is True:
            completion.notified = True

    def snapshot(self):
        """Read the cached task without a lock or calls to the duty controller."""
        published = self._published
        task = published.task if published is not None else None
        if self._closed:
            status = "unavailable"
        elif task is None:
            status = "waiting"
        elif self._clock() >= task.expires_at:
            if published.grant is not None:
                published.grant.revoke()
            status = "expired"
        elif published.kind == "pickup" and published.grant is None:
            status = "pickup_unavailable"
        else:
            status = "ready"
        return {
            "rule": task.text if status == "ready" else None,
            "expires_at": task.expires_at if status == "ready" else None,
            "kind": published.kind if published is not None else None,
            "revision": task.version if task is not None else 0,
            "status": status, "command": None, "command_id": 0, "command_at": None,
        }

    def pickup_grant(self, revision):
        """Return the in-memory authorization for this exact published revision."""
        published = self._published
        if (
            not self._closed and published is not None and type(revision) is int
            and published.task.version == revision and published.grant is not None and published.grant.available
        ):
            return published.grant
        return None

    def paired_owner(self, revision):
        current = self.snapshot()
        if type(revision) is int and current["status"] == "ready" and revision == current["revision"]:
            return self.permissions.binding, self._app_id
        return None

    def submit_message(self, event, *, trusted: bool):
        """Take a message from the verified ordinary-message adapter.

        ts is the trusted message creation time in Unix seconds. The caller
        explicitly attests to the origin outside the event payload.
        """
        event = _object(event)
        if (
            trusted is not True
            or event.get("larkAppId") != self._app_id
            or event.get("senderType") != "user"
            or event.get("msgType") != "text"
            or not _message_id(event.get("messageId"))
        ):
            return _reply()
        message = OwnerMessage(
            event["messageId"], event.get("senderOpenId"), event.get("chatId"),
            event.get("chatType"), event.get("content"),
        )
        if not self.permissions.accepts(message):
            return _reply()
        try:
            created = timestamp(event.get("ts"))
        except ValueError:
            return _reply()
        with self._lock:
            now = self._clock()
            if not self._fresh_message(now, created) or message.message_id in self._interpreting:
                return _reply()
            if len(self._interpreting) >= 2 or self._operation is not None:
                return _reply(text=_INTENT_UNAVAILABLE, code="unavailable")
            skill = self._registry.get(DELIVERY.name)
            if skill is None:
                return _reply(text=_INTENT_UNAVAILABLE, code="unavailable")
            with self.store.transaction() as database:
                if database.execute(
                    "SELECT 1 FROM owner_events WHERE message_id = ?", (message.message_id,),
                ).fetchone() is not None:
                    return _reply()
            self._interpreting.add(message.message_id)
            self._message_order += 1
            order = self._message_order

        local_day = datetime.fromtimestamp(created, BEIJING).replace(hour=0, minute=0, second=0, microsecond=0)
        expires_at = (local_day + timedelta(days=1)).timestamp()
        try:
            try:
                intent = interpret_owner_instruction(
                    message.text, self._intent_model, expires_at=expires_at, clock=self._clock,
                )
            except IntentUnavailable:
                return _reply(text=_INTENT_UNAVAILABLE, code="unavailable")
            if intent.kind not in ("dropoff", "pickup"):
                return _reply(text=_INTENT_HELP)
            with self._lock:
                now = self._clock()
                if (
                    not self._fresh_message(now, created) or expires_at <= now
                    or (created == self._last_message_time and order < self._last_message_order)
                ):
                    return _reply()
                if self._operation is not None or self._registry.get(DELIVERY.name) != skill:
                    return _reply(text=_INTENT_UNAVAILABLE, code="unavailable")
                task = self.permissions.authorize(
                    replace(message, text=intent.rule), TASK_ID, skill=skill.name,
                    capabilities=skill.capabilities, expires_at=expires_at,
                )
                if task is None:
                    return _reply()
                self._revoke_pickup()
                self._last_message_time = created
                self._last_message_order = order
                self._published = published = _Published(task, intent.kind, intent.grant)
                self._pending = self._card = self._completion = None
                self._watch_wakeup.set()
            active = self._read_duty(task)
            details = self._read_details(task, published.kind)
            with self._lock:
                if self._closed or self._published is not published or self._clock() >= expires_at:
                    return _reply()
                return _reply(card=self._issue_card(
                    task, published.kind, skill.version, active, self._clock(), details=details,
                ))
        finally:
            with self._lock:
                self._interpreting.discard(message.message_id)

    def _fresh_message(self, now, created):
        return (
            not self._closed and 0 <= now - created < MESSAGE_TTL
            and (self._last_message_time is None or created >= self._last_message_time)
            and datetime.fromtimestamp(now, BEIJING).date() == datetime.fromtimestamp(created, BEIJING).date()
        )

    def bind_card(self, message_id, *, nonce):
        """Bind the installed lease to the message ID from Feishu's send receipt."""
        with self._lock:
            if (
                self._closed or self._card is None or self._card.message_id is not None
                or nonce != self._card.nonce
                or not _message_id(message_id)
            ):
                return False
            self._card.message_id = message_id
            self._start_watcher()
            return True

    def handle_card(self, event, *, authorization: str):
        """Accept the authenticated Botmux card-action envelope."""
        if (
            not isinstance(authorization, str)
            or not authorization.isascii()
            or not compare_digest(authorization.encode("ascii"), self._authorization)
        ):
            return _ack("error", "无法验证卡片回调。")
        event = _object(event)
        binding = self.permissions.binding
        context = _object(event.get("context"))
        operator = _object(event.get("operator"))
        privileges = _object(event.get("privileges"))
        if (
            type(event.get("schemaVersion")) is not int
            or event["schemaVersion"] != SCHEMA_VERSION
            or event.get("larkAppId") != self._app_id
            or operator.get("open_id") != binding.sender_id
            or context.get("open_chat_id") != binding.chat_id
            or privileges.get("canOperate") is not True
            or privileges.get("canTalk") is not True
        ):
            return _ack("error", "仅配对主人可在原私聊操作。")
        value = _object(_object(event.get("action")).get("value"))
        action = value.get("action")
        with self._lock:
            if self._closed:
                return _ack("error", "快递任务服务暂不可用。")
            lease = self._card
            now = self._clock()
            task = self.permissions.get(TASK_ID)
            skill = self._registry.get(DELIVERY.name)
            if (
                lease is None or task is None or skill is None
                or lease.message_id is None
                or context.get("open_message_id") != lease.message_id
                or not lease.valid_at(now)
                or task.version != lease.task.version
                or skill.version != lease.skill_version
                or type(value.get("taskVersion")) is not int
                or value["taskVersion"] != task.version
                or value.get("skillVersion") != skill.version
                or value.get("nonce") != lease.nonce
                or action != event.get("actionName")
                or action not in (name for name, _ in lease.buttons)
            ):
                return _ack("warning", "卡片已过期、已操作或已被替换。")
            if self._publishing is lease:
                return _ack("info", "卡片状态正在更新，请稍后再试。")
            if lease.kind == "pickup" and action == ACTION_START and self.pickup_grant(task.version) is None:
                self._revoke_pickup()
                return _ack("warning", _PICKUP_UNAVAILABLE, self._issue_card(
                    task, lease.kind, skill.version, False, now, message_id=lease.message_id,
                ))
            # Consume all buttons on this card before attempting the operation.
            self._card = None
            previous = self._pending
            self._operation = operation = object()
            if lease.kind == "pickup" and action == ACTION_STOP and self._published.grant is not None:
                self._published.grant.revoke()
        desired = action == ACTION_START
        failure = None
        try:
            try:
                outcome = self.duty.set_state(task, desired) if action != ACTION_STANDBY else None
                pending = type(outcome) is str and outcome == ("starting" if desired else "stopping")
                verified = outcome if pending else self._read_duty(task)
            except Exception as error:
                pending = False
                message = str(error)
                known = isinstance(error, RuntimeError) and message in _DUTY_REJECTIONS
                failure = message if known else "未能确认已切换到所选状态。"
                verified = self._read_duty(task) if known else None
            details = self._read_details(task, lease.kind)
            with self._lock:
                if self._closed or self.permissions.get(TASK_ID) != task or self._registry.get(DELIVERY.name) != skill:
                    return _ack("warning", "任务或发布版本已变更。")
                if lease.kind == "pickup" and (action == ACTION_STOP or (
                    action == ACTION_START and not pending and (failure is not None or verified is not True)
                )):
                    self._revoke_pickup()
                if failure is not None and verified is None and previous is not None and previous.lease is lease:
                    # A rejected reversal does not cancel the original accepted device request.
                    transition = "starting" if previous.desired else "stopping"
                    card = self._issue_card(task, lease.kind, skill.version, transition, now,
                                            message_id=lease.message_id, details=details)
                    self._pending = _Pending(self._card, previous.desired, previous.started_at)
                    self._start_watcher()
                    return _ack("error", failure, card)
                card = self._issue_card(task, lease.kind, skill.version, verified, now,
                                        message_id=lease.message_id, prompt=False, details=details)
                if pending:
                    self._pending = _Pending(self._card, desired, time.monotonic())
                    self._start_watcher()
                    return _ack("info", _STARTING if desired else _STOPPING, card)
                if failure is not None or verified is not desired:
                    return _ack("error", failure or "未能确认已切换到所选状态。", card)
                if action == ACTION_STOP and self._updater is not None:
                    # Confirm even synchronous stops after BotMux has acknowledged the click.
                    self._pending = _Pending(self._card, False, time.monotonic())
                    self._start_watcher()
                message = "值守中。" if verified else "已待机，任务已保留。"
                if lease.kind == "pickup" and action == ACTION_STOP:
                    message = _PICKUP_UNAVAILABLE
                return _ack("success", message, card)
        finally:
            with self._lock:
                if self._operation is operation:
                    self._operation = None

    def _read_duty(self, task):
        try:
            observed = self.duty.read_state(task)
        except Exception:
            return None
        return observed if type(observed) is bool else None

    def _read_details(self, task, kind):
        read = getattr(self.duty, "read_details", None)
        if not callable(read):
            return None
        try:
            return _duty_details(kind, _object(read(task)))
        except Exception:
            return None

    def _issue_card(self, task, kind, skill_version, active, now, *, message_id=None, prompt=True, details=None):
        status, buttons = {
            True: (_ON_DUTY, ((ACTION_STOP, "停止值守"),)),
            False: (_STANDBY, ((ACTION_START, "再次开始值守"),)),
            None: (_UNVERIFIED, ((ACTION_STOP, "停止值守"),)),
            "starting": (_STARTING, ((ACTION_STOP, "停止值守"),)),
            "stopping": (_STOPPING, ((ACTION_START, "再次开始值守"),)),
        }[active]
        if active is False and prompt:
            status += "。是否开始值守？"
            buttons = ((ACTION_START, "是，开始值守"), (ACTION_STANDBY, "否，保持待机"))
        if kind == "pickup" and active is not True and self.pickup_grant(task.version) is None:
            status = f"{status}\n{_PICKUP_UNAVAILABLE}"
            buttons = tuple(button for button in buttons if button[0] == ACTION_STOP)
        self._pending = None
        self._card = lease = _Card(
            task, kind, skill_version, now, buttons, token_urlsafe(16), status, message_id, active is True,
            reusable=message_id is not None, details=details,
        )
        self._start_watcher()
        return self._render_card(lease)

    @staticmethod
    def _render_card(lease):
        task = lease.task
        expiry = datetime.fromtimestamp(task.expires_at, BEIJING).strftime("%m-%d %H:%M")
        details = lease.details
        status = "正在收尾" if lease.status == _ON_DUTY and details is not None and details.finishing else lease.status
        elements = [
            {"tag": "div", "text": {"tag": "plain_text", "content": f"任务内容\n{task.text}"}},
            {"tag": "div", "text": {
                "tag": "plain_text",
                "content": f"任务状态 · 已保存（第 {task.version} 版）\n{status}\n有效至北京时间 {expiry}",
            }},
        ]
        if details is not None:
            if lease.status.startswith("值守结束\n"):
                summary = details.model_and_audio
            else:
                summary = f"接待进度 · {details.progress}\n{details.model_and_audio}\n飞书回传 · {details.video}"
            elements.append({"tag": "div", "text": {"tag": "plain_text", "content": summary}})
        if not lease.reusable:
            notice = _PICKUP_NOTICE if lease.kind == "pickup" else _DUTY_NOTICE
            elements.append({"tag": "div", "text": {"tag": "plain_text", "content": notice}})
        elements.extend(_button(action, title, lease) for action, title in lease.buttons)
        return {
            "schema": "2.0",
            "config": {"update_multi": True},
            "header": {"title": {"tag": "plain_text", "content": "上门取件任务" if lease.kind == "pickup" else "快递接待任务"}},
            "body": {"elements": elements},
        }
