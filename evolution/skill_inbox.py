"""Owner DM interface to the declarative Skill publisher and its live subscriptions."""

from dataclasses import asdict, replace
from datetime import datetime
import json
from pathlib import Path
from queue import Empty, Queue
import re
from tempfile import TemporaryDirectory
from threading import Thread
from time import monotonic

from core.loader import SkillRegistry
from core.permissions import OwnerMessage, Permissions
from core.scheduler import Scheduler
from core.windows import DailyWindow
from evolution.packages import check_package, read_package, unpack_draft
from evolution.publisher import Evolution
from evolution.runtime import WorkflowRuntime
from evolution.author_skills import Development, compose, compose_l3
from evolution.validator import validate as validate_l3
from evolution.workflow import EvolutionError, MAX_JSON, require
from native.busy import DeviceBusy
from tools.miot_device import make_independent_check
from tools.skill_author import AuthorFailure, MODEL, WORKER_TIMEOUT
from tools.skill_site import EVENT_LABELS, PERMISSIONS, SkillSite


_NAME = r"[a-z][a-z0-9_]{0,47}"
_VERSION = r"[1-9][0-9]*"
_EDIT = re.compile(r"(?:继续)?修改[ \t　]*([1-9][0-9]{0,18})[\s，,:：]+(.+)", re.S)
_SUPPLEMENT = re.compile(r"补充[\s，,:：]+(.+)", re.S)
_HELP = ("告诉我什么时候要做什么，我会先把方案发给你看。\n"
         "发「修改 编号 新要求」可以接着改，也可以发「上线 编号」或「删除 编号」。首次上线还要单独启用。\n"
         "发「技能状态」查看进度和编号。要修改已上线的技能，发「更新 技能名 新要求」。")
_NO_DRAFT = "没有匹配的待审批修改。请发「技能状态」查看最新编号。如果已经过期，请重新发送需求。"
_PROGRESS = "正在生成技能。稍后发「技能状态」看进度，不用重复发送需求。"
_REPEATED_LOOKUP = "这项查阅已经完成，结果见 inventory 或 development。请根据已有结果选择不同的开发动作。"
_HEARTBEAT = 15
_STREAM_WAIT = 10 * (WORKER_TIMEOUT + 15) + 10
_ERRORS = {
    "timeout": "MiniCPM 生成超时",
    "network": "模型连接中断",
    "rate_limit": "模型服务当前限流",
    "credentials": "模型授权暂不可用",
    "profile": "板端生成配置不可用",
    "invalid_response": "这次没能生成可用的技能",
    "model_exit": "模型进程提前退出",
    "worker": "板端生成进程异常退出",
    "busy": "设备正忙，请先退出值守和预览",
    "interrupted": "上次生成因服务重启而中断",
}


def _retry_hint(reason):
    return _ERRORS[reason] + "。未发布或启用任何新版本。原需求已保留，可发「重试生成」。"


def _label(release):
    return f"{release.name}@{release.version}"


def _when(window):
    zone = "北京时间" if window.timezone == "Asia/Shanghai" else window.timezone
    next_day = "次日 " if window.end < window.start else ""
    return f"{zone} {window.start} 至 {next_day}{window.end}"


def _capabilities(caps):
    return "、".join(label for name, label in PERMISSIONS.items() if name in caps) or "无"


def _purpose(release):
    # Older SKILL.md files often start with code or a heading. Never paste the document into chat.
    first = release.bundle["description"].strip().partition("\n")[0].strip()
    match = re.fullmatch(r"用途[：:]\s*([\u4e00-\u9fff，。！？、；]{2,50})", first)
    return match[1] if match else ""


def _quote(text):
    # Never place a model-generated message on a command line of its own.
    return " ".join(text.split())[:400].replace("<", "〈").replace(">", "〉").replace("`", "·")


class SkillInbox:
    """One paired, serial command stream. The event loop uses the same Store."""

    def __init__(self, store, binding, directory, profile, *, author, speak, reply_wait=45,
                 miot_backend=None, independent_check=None, voice_hub=None):
        self.store = store
        self.permissions = Permissions(store, binding)
        self.scheduler = Scheduler(store, SkillRegistry(store))
        self.directory = Path(directory)
        self.voice_hub = voice_hub
        merged_profile = dict(profile)
        saved_devices = self.directory / "miot_devices.json"
        if saved_devices.is_file():
            existing = list(merged_profile.get("miot_devices", []))
            seen = {d["alias"] for d in existing if isinstance(d, dict) and "alias" in d}
            for item in json.loads(saved_devices.read_text(encoding="utf-8")):
                if isinstance(item, dict) and item.get("alias") not in seen:
                    existing.append(item)
                    seen.add(item["alias"])
            merged_profile["miot_devices"] = existing
        self.site = SkillSite(self.scheduler, merged_profile, speak, miot_backend=miot_backend)
        self.author = author
        self.reply_wait = reply_wait
        self.writer = None
        check = independent_check
        if check is None and self.site.miot is not None:
            check = make_independent_check(self.site.miot)
        self.engine = Evolution(store, self.permissions, self.site.catalog, None, model=MODEL,
                                runtime_root=self.directory / "skills",
                                quarantine_root=self.directory / "candidates",
                                independent_check=check)
        self.runtime = WorkflowRuntime(self.engine, self.scheduler, timeout=55)
        self.sensor_status = "未监听"
        self.last_event = None
        with store.transaction() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS agent_receipts(
                message_id TEXT PRIMARY KEY, received REAL NOT NULL, reply TEXT)""")
            db.execute("""CREATE TABLE IF NOT EXISTS agent_progress(
                message_id TEXT, capability TEXT, detail TEXT,
                PRIMARY KEY(message_id, capability))""")
            db.execute("""CREATE TABLE IF NOT EXISTS agent_drafts(
                message_id TEXT, attempt INTEGER, raw TEXT, diagnostic TEXT, candidate_id TEXT,
                PRIMARY KEY(message_id, attempt))""")
            db.execute("""CREATE TABLE IF NOT EXISTS development_jobs(
                number INTEGER PRIMARY KEY AUTOINCREMENT, message_id TEXT UNIQUE NOT NULL,
                checkpoint TEXT, resumes INTEGER NOT NULL DEFAULT 0)""")
            db.execute("""CREATE TABLE IF NOT EXISTS miot_device_offers(
                number INTEGER PRIMARY KEY AUTOINCREMENT, token TEXT NOT NULL,
                label TEXT NOT NULL, model TEXT NOT NULL, category TEXT NOT NULL,
                online INTEGER NOT NULL, owner_text TEXT NOT NULL, expires REAL NOT NULL)""")
            resume = None
            db.execute("""CREATE TABLE IF NOT EXISTS agent_generation(
                slot INTEGER PRIMARY KEY CHECK(slot=1), message_id TEXT NOT NULL,
                owner_text TEXT, started REAL NOT NULL, status TEXT NOT NULL)""")
            old = db.execute("SELECT message_id,owner_text FROM agent_generation WHERE status='running'").fetchone()
            if old:
                claimed = db.execute("SELECT 1 FROM owner_events WHERE message_id=?", (old[0],)).fetchone()
                if claimed:
                    db.execute("UPDATE agent_generation SET status='done',owner_text=NULL")
                else:
                    db.execute("UPDATE agent_generation SET status='interrupted'")
                    db.execute("UPDATE agent_receipts SET reply=? WHERE message_id=?",
                               (_retry_hint("interrupted"), old[0]))
                    if old[1] and db.execute("""UPDATE development_jobs SET resumes=resumes+1
                            WHERE message_id=? AND resumes<2""", (old[0],)).rowcount:
                        resume = OwnerMessage(old[0], binding.sender_id, binding.chat_id, "p2p", old[1])
        if resume:
            # Only restart the authenticated author request. Never dispatch a command.
            self._start_generation(resume, None, recovering=True)

    def handle(self, message, *, progress=None):
        if not self.permissions.accepts(message):
            raise PermissionError("unpaired request")
        with self.store.transaction() as db:
            saved = db.execute("SELECT reply FROM agent_receipts WHERE message_id=?",
                               (message.message_id,)).fetchone()
            if saved:
                return saved[0] or "已收到该消息，请发「技能状态」核对结果。"
            db.execute("INSERT INTO agent_receipts VALUES (?, ?, NULL)",
                       (message.message_id, self.store.clock()))
        try:
            reply = self._dispatch(message, progress)
        except DeviceBusy:
            reply = "设备正忙，请先结束值守、退出预览，再重新发送需求。"
        except PermissionError:
            reply = "本次授权不足或已变化。当前版本不变。若更新要增加权限，请先停用旧任务后再核准。"
        except EvolutionError as error:
            if "busy" in str(error) or "in-flight" in str(error):
                reply = "技能正在处理事件。请等本次事件结束后，重新发送同一条审批或回滚指令。"
            else:
                reply = "版本、权限或校验条件已改变，未执行。请发「技能状态」查看当前版本。"
        except Exception as error:
            print("agent request failed", type(error).__name__, flush=True)
            reply = "处理未完成，请发「技能状态」核对当前版本，必要时重新发需求。"
        with self.store.transaction() as db:
            # A writer finishing just after the chat wait expires wins over the progress reply.
            db.execute("UPDATE agent_receipts SET reply=? WHERE message_id=? AND reply IS NULL",
                       (reply, message.message_id))
        return reply

    def _latest_generation(self):
        with self.store.transaction() as db:
            return db.execute("""SELECT g.*,r.reply FROM agent_generation g
                                 JOIN agent_receipts r USING(message_id) WHERE slot=1""").fetchone()

    def _start_generation(self, message, progress, *, recovering=False):
        if self.writer is not None and self.writer.is_alive():
            return "已有一条需求正在生成，本条未加入队列。请先发「技能状态」。"
        text = message.text.strip()
        supplement = _SUPPLEMENT.fullmatch(text)
        retry = None
        if recovering:
            pass
        elif supplement:
            job = self._latest_generation()
            if not job or job["status"] != "response" or not job["owner_text"]:
                return "有草稿时，请发「修改 编号 新要求」。如果是新需求，直接告诉我就可以。"
            message = replace(message, text=job["owner_text"] + "\n补充要求：" + supplement[1].strip())
        elif text == "重试生成":
            job = self._latest_generation()
            if not job or job["status"] not in _ERRORS or not job["owner_text"]:
                return "没有需要重试的生成请求。请发「技能状态」查看待确认的修改。"
            # The new private message authorizes another generation, never another command.
            message = replace(message, text=job["owner_text"])
            retry = job["message_id"]
        if len(message.text) > 2000:
            return "请把单条技能需求缩短到 2000 字以内。"
        pending_drafts = self.pending()
        for pending in pending_drafts:
            if pending.owner_text.strip() == message.text.strip():
                return self._summary(pending)
        parent = None
        edit = _EDIT.fullmatch(message.text.strip())
        if edit and edit[2].strip() not in ("你的新要求", "这里写你的新要求"):
            number = int(edit[1])
            parent = next((item for item in pending_drafts if self.engine.choice_number(item) == number), None)
            if parent is None:
                return _NO_DRAFT
        elif message.text.strip().startswith(("修改", "继续修改")):
            return "请发「修改 编号 你的新要求」。不记得编号时，发「技能状态」查看。"
        with self.store.transaction() as db:
            if retry:
                db.execute("UPDATE development_jobs SET message_id=?,resumes=0 WHERE message_id=?",
                           (message.message_id, retry))
                db.execute("UPDATE agent_progress SET message_id=? WHERE message_id=?",
                           (message.message_id, retry))
            db.execute("INSERT OR IGNORE INTO development_jobs(message_id) VALUES (?)", (message.message_id,))
            if recovering:
                db.execute("UPDATE agent_receipts SET reply=NULL WHERE message_id=?", (message.message_id,))
            db.execute("INSERT OR REPLACE INTO agent_generation VALUES (1,?,?,?,'running')",
                       (message.message_id, message.text, self.store.clock()))
        events = Queue(maxsize=40)
        started = monotonic()
        self.writer = Thread(target=self._generate, args=(message, events, parent), name="skill-author", daemon=True)
        self.writer.start()
        if recovering:
            return _PROGRESS
        if progress is None:
            self.writer.join(self.reply_wait)
        else:
            # Only this thread owns the socket. A lost viewer must not cancel a draft.
            until = started + _STREAM_WAIT
            heartbeat = "preparing"
            while (remaining := until - monotonic()) > 0:
                try:
                    stage = events.get(timeout=min(remaining, _HEARTBEAT))
                except Empty:
                    stage = heartbeat
                if stage is None:
                    self.writer.join()
                    break
                heartbeat = "waiting" if stage in ("generating", "revising") else stage
                try:
                    if progress(stage, int(monotonic() - started)) is False:
                        break
                except OSError:
                    break
        job = self._latest_generation()
        return job["reply"] or _PROGRESS

    def _generate(self, message, events, parent):
        try:
            self._finish_generation(message, events.put, parent)
        finally:
            events.put(None)

    def _finish_generation(self, message, report, parent):
        status = "done"
        try:
            reply = self._propose(message, parent=parent, report=report)
        except (DeviceBusy, AuthorFailure) as error:
            status = "busy" if isinstance(error, DeviceBusy) else error.reason
            reply = _retry_hint(status)
        except Exception as error:
            print("skill generation failed", type(error).__name__, flush=True)
            status, reply = "worker", _retry_hint("worker")
        if status in _ERRORS:
            self._record_progress(message.message_id, "技能开发", "⚠️ " + _ERRORS[status])
            if status == "invalid_response":
                self._record_progress(message.message_id, "模型回复格式", "⚠️ 未通过检查")
        with self.store.transaction() as db:
            claimed = db.execute("SELECT 1 FROM owner_events WHERE message_id=?",
                                 (message.message_id,)).fetchone()
            if claimed:
                # A staged package is available through the authoritative candidate list.
                status = "done"
            elif status == "done" and parent is None:
                status = "response"
                reply += "\n要接着说，请发「补充」加上你的要求。"
            keep_request = status in _ERRORS or status == "response"
            if status not in _ERRORS:
                db.execute("UPDATE development_jobs SET checkpoint=NULL WHERE message_id=?", (message.message_id,))
            db.execute("UPDATE agent_generation SET status=?,owner_text=? WHERE message_id=?",
                       (status, message.text if keep_request else None, message.message_id))
            db.execute("UPDATE agent_receipts SET reply=? WHERE message_id=?",
                       (reply, message.message_id))
        print("skill generation result", status, flush=True)

    def installed(self):
        with self.store.transaction() as db:
            names = [r[0] for r in db.execute(
                "SELECT name FROM skills WHERE name != 'delivery' ORDER BY name")]
        return [self.engine.load(name) for name in names]

    def pending(self):
        with self.store.transaction() as db:
            _, baseline = self.engine._inventory(db)
            ids = [r[0] for r in db.execute(
                """SELECT id FROM evolution_candidates WHERE status IN ('validated','approved')
                   AND expires>? AND baseline=? ORDER BY created DESC""", (self.store.clock(), baseline))]
        return [self.engine.get(key) for key in ids]

    def _record_progress(self, mid, capability, detail):
        with self.store.transaction() as db:
            db.execute("INSERT OR REPLACE INTO agent_progress VALUES (?,?,?)",
                       (mid, capability, detail))

    def _progress_table(self, number=None):
        with self.store.transaction() as db:
            job = db.execute("""SELECT number,message_id FROM development_jobs
                    WHERE ? IS NULL OR number=? ORDER BY number DESC LIMIT 1""", (number, number)).fetchone()
            if not job:
                return "没有找到开发任务。"
            number, mid = job
            rows = db.execute("SELECT capability,detail FROM agent_progress WHERE message_id=? ORDER BY rowid",
                              (mid,)).fetchall()
        if not rows:
            return "暂时没有可汇报的开发进度。"
        return "\n".join([f"开发任务 {number}", "| 能力 | 当前状态 |", "| --- | --- |",
                          *(f"| {key} | {status} |" for key, status in rows)])

    def _dispatch(self, message, progress):
        text = message.text.strip()
        query = re.fullmatch(r"(?:开发)?进度(?:\s*([1-9][0-9]{0,17}))?", text)
        if query:
            return self._progress_table(query[1])
        if text in ("技能状态", "技能列表", "待审批"):
            return self.status()
        if text in ("帮助", "技能帮助"):
            return _HELP
        if text in ("结束语音对话", "停止语音对话", "关闭语音对话"):
            return self.voice_hub.stop() if self.voice_hub is not None else "当前未启用语音对话中枢。"
        voice_start = re.fullmatch(r"(?:开启|开始|启动)语音对话(?:\s*([1-5])分钟)?", text)
        if voice_start:
            if self.voice_hub is None:
                return "当前未启用语音对话中枢。"
            minutes = int(voice_start[1]) if voice_start[1] else 5
            return self.voice_hub.start(self, duration=minutes * 60)
        if text.startswith(("批准", "放弃", "上线", "删除")):
            return self._decision(message)
        auth_dev = re.fullmatch(r"授权设备[ \t　]*([1-9][0-9]{0,9})", text)
        if auth_dev:
            return self._authorize_device(message, int(auth_dev[1]), progress)
        match = re.fullmatch(fr"启用 ({_NAME})@({_VERSION}) ([1-9][0-9]{{0,3}})天", text)
        if match:
            name, version, days = match.groups()
            release = self.engine.load(name)
            if release.version != version:
                return "版本已变，请先查看「技能状态」。"
            expires = self.store.clock() + int(days) * 86400
            previous = self.runtime.current_session(name)
            task = self.permissions.authorize(message, name, skill=name,
                                              capabilities=release.capabilities, expires_at=expires)
            if not task:
                raise PermissionError
            if previous:
                self.scheduler.close_session(previous.session_id)
            self.runtime.follow(name)
            return self._state(release)
        match = re.fullmatch(fr"执行 ({_NAME})\s+(.+)", text)
        if match:
            name, cmd = match.groups()
            cmd = cmd.strip()
            release = self.engine.load(name)
            session = self.runtime.current_session(name)
            if not session:
                return f"{name} 当前未启用。请先发送：\n启用 {_label(release)} 7天"
            payload = {"kind": "manual", "command": cmd, **self.site.context(self.store.clock())}
            outcome = self.runtime.run(session.session_id, message.message_id, payload)
            if outcome.get("status") != "completed":
                err = outcome.get("reason") or outcome.get("status") or "not_completed"
                return f"执行失败（{_label(release)}）：{_quote(str(err))}"
            result = outcome.get("result")
            if isinstance(result, dict) and result.get("ok") is False:
                exec_status = result.get("execution_status")
                hint = result.get("speech") or result.get("error") or "不支持该指令。"
                if exec_status == "UNKNOWN":
                    detail = f"（{_quote(str(result['error']))}）" if result.get("error") else ""
                    return f"状态未确认（{_label(release)}）：{_quote(str(hint))}{detail}"
                if exec_status == "FAILED" or result.get("error"):
                    detail = f"（{_quote(str(result['error']))}）" if result.get("error") else ""
                    return f"执行失败（{_label(release)}）：{_quote(str(hint))}{detail}"
                return f"未执行动作（{_label(release)}）：{_quote(str(hint))}"
            speech = result.get("speech") if isinstance(result, dict) and result.get("speech") else None
            exec_status = result.get("execution_status") if isinstance(result, dict) else None
            self.last_event = f"{self._date(self.store.clock())} {name} · {cmd}"
            if exec_status == "CONFIRMED":
                status_tag = "（状态已确认）"
            elif exec_status == "ACCEPTED":
                status_tag = "（设备已受理）"
            else:
                status_tag = ""
            return f"已执行 {_label(release)}「{_quote(cmd)}」{status_tag}。" + (f"\n{_quote(str(speech))}" if speech else "")
        match = re.fullmatch(fr"(停用|回滚|回放) ({_NAME})", text)
        if match:
            verb, name = match.groups()
            active = self.engine.load(name)
            if verb == "回放":
                return self._preview(active)
            if verb == "回滚":
                prior = self.engine.rollback(message, name)
                return f"已恢复到 {_label(prior)}。\n{self._state(prior)}" if prior else f"{name} 首版已撤下。"
            session = self.runtime.current_session(name)
            if not self.permissions.revoke(message, name):
                return f"{name} 当前未启用。"
            if session:
                self.scheduler.close_session(session.session_id)
            return f"{name} 已停用，保留已发布版本。"
        if re.match(r"^(?:启用|停用|回滚|回放|执行)(?:\s|$)", text):
            return "指令不完整，未操作。请发「技能状态」复制当前版本对应的指令。"
        return self._start_generation(message, progress)

    def _date(self, at):
        return datetime.fromtimestamp(at, self.site.zone).strftime("%Y-%m-%d %H:%M")

    def _deadline(self, at):
        local = datetime.fromtimestamp(at, self.site.zone)
        today = datetime.fromtimestamp(self.store.clock(), self.site.zone).date()
        return local.strftime("今天 %H:%M" if local.date() == today else "%m 月 %d 日 %H:%M")

    def _schedule(self, release):
        flow = release.bundle["workflow"]
        if flow["events"] == ["manual"] or not flow["events"]:
            return f"按主人指令触发，启用后可发「执行 {release.name} <指令>」。"
        window = DailyWindow(**flow["window"]) if "window" in flow else self.site.window
        events = "或".join(EVENT_LABELS[event] for event in flow["events"])
        first = "第一次" if flow.get("once_per_day") else ""
        line = f"每天{_when(window)}，{first}{events}时运行。"
        if window != self.site.window:
            line += f"门磁只在{_when(self.site.window)}可用，两个时段重合时才会运行。"
        return line

    def _state(self, release):
        purpose = _purpose(release)
        lines = [purpose] if purpose else []
        lines.append(self._schedule(release))
        if "city_weather" in release.capabilities:
            lines.append(f"运行时查询{self.site.city.city}的公开天气预报。")
        if self.runtime.current_session(release.name):
            task = self.permissions.get(release.name)
            if task:
                lines.insert(0, f"已启用第 {release.version} 版，生效至 {self._date(task.expires_at)}。")
                lines.append(f"要停止运行，请发\n停用 {release.name}")
                return "\n".join(lines)
        lines.insert(0, f"第 {release.version} 版已上线，尚未启用。")
        lines.append(f"要开始运行，请单独发送下面一行。天数可以改。\n启用 {_label(release)} 7天")
        return "\n".join(lines)

    def status(self):
        lines = []
        if self.last_event:
            lines.append(f"上次运行 {self.last_event}")
        job = self._latest_generation()
        if job and job["status"] == "running":
            elapsed = max(0, int(self.store.clock() - job["started"]))
            lines.append(f"已用 {elapsed} 秒。{_PROGRESS}")
        elif job and job["status"] != "done" and job["reply"]:
            lines.append(job["reply"])
        pending = self.pending()
        for candidate in pending[:4]:
            lines += [self._summary(candidate)]
        if len(pending) > 4:
            lines.append(f"还有 {len(pending) - 4} 份修改，处理后再发「技能状态」查看。")
        installed = self.installed()
        if installed:
            lines.append(f"入户门状态 · {self.sensor_status}")
        for release in installed[:12]:
            lines.append(f"{_label(release)}\n{self._state(release)}\n"
                         f"看一次模拟结果，发「回放 {release.name}」。\n"
                         f"恢复上一版或撤下首版，发「回滚 {release.name}」。")
        if not lines:
            lines.append("目前没有已上线或待审批的技能。直接告诉我，什么时候需要我做什么。")
        if not pending and not installed:
            lines.append(f"入户门的门磁每天{_when(self.site.window)}可用。")
        return "\n\n".join(lines)

    def _preview(self, release):
        if release.bundle.get("level") == 3:
            cases = self.site.preview_l3(release.bundle)
            rows = []
            for item in cases[:6]:
                acts = ", ".join(
                    f"{a['op']}({a['device']}, siid={a['siid']}, "
                    + (f"piid={a['piid']}={a['value']})" if a['op'] == 'set_prop'
                       else f"aiid={a.get('aiid')})")
                    for a in item["actions"]
                ) or "不执行硬件动作"
                said = f" / 语音「{_quote(item['speech'][0])}」" if item["speech"] else ""
                rows.append(f"• 指令「{_quote(str(item['command']))}」→ {acts}{said}")
            return "L3 沙箱模拟验证通过（零真机动作、零发声）：\n" + "\n".join(rows)
        event, prompts = self.site.preview(release.bundle["workflow"])
        weather = "，使用模拟天气" if "city_weather" in release.capabilities else ""
        if not prompts:
            return f"模拟 {event}{weather}。这次没有需要播报的内容。"
        speech = "\n".join(f"「{_quote(sentence)}」" for sentence in prompts)
        return f"模拟 {event}{weather}，设备没有出声。\n{speech}"

    def _summary(self, candidate):
        prior = next((s for s in candidate.inventory["skills"] if s["name"] == candidate.name), None)
        purpose = _purpose(candidate)
        tag = "（L3 自主编程）" if candidate.level == 3 else ""
        title = (purpose.rstrip("。") if purpose else "新技能") + tag
        if prior:
            title = f"{purpose.rstrip('。') or '修改'}{tag}（第 {candidate.version} 版）"
        lines = [f"{title} · 待审批"]
        if candidate.level == 3 and candidate.bundle.get("gap"):
            gap = candidate.bundle["gap"]
            lines.append(f"新增能力：{gap['capability']}（{_quote(gap['reason'])}）")
        lines.append(self._schedule(candidate))
        lines.append("\n" + self._preview(candidate))
        if candidate.level == 3 and candidate.bundle.get("source"):
            code = candidate.bundle["source"].strip().replace("```", "'''")[:1800]
            lines.append("\n模型自主编写的受限代码（transform.py）：\n```python\n" + code + "\n```")
        if "city_weather" in candidate.capabilities:
            _, dry = self.site.preview(candidate.bundle["workflow"], city_sample=dict(
                ok=True, sky="晴", low=0, high=9, rain=False, rain_time=None))
            lines.append("无雨示例　" + (" ".join(_quote(x) for x in dry) or "保持安静"))
        lines.append("\n会用到" + _capabilities(candidate.capabilities) + "。")
        if "city_weather" in candidate.capabilities:
            lines.append(f"启用后查询{self.site.city.city}公开预报。")
        lines.append("不能录像或发飞书消息。")
        if prior:
            added = candidate.capabilities - set(prior["capabilities"])
            lines.append(f"\n上线会替换第 {prior['version']} 版。删除只撤销这次修改。")
            if added:
                lines.append(f"新增权限为{_capabilities(added)}。若原版已启用，请先发「停用 {candidate.name}」。")
            else:
                lines.append("如果原版已启用，新版会接着运行。")
        else:
            lines.append("\n首次上线后需要单独启用。")
        number = self.engine.choice_number(candidate, issue=True)
        lines.append(f"请在{self._deadline(candidate.expires_at)} 前选一条回复。\n"
                     f"上线 {number}\n"
                     f"修改 {number} 你的新要求\n"
                     f"删除 {number}")
        return "\n".join(lines)

    def _authorize_device(self, message, number, progress):
        if self.site.miot is None:
            return "当前站点未开启米家设备发现。"
        with self.store.transaction() as db:
            offer = db.execute(
                "SELECT * FROM miot_device_offers WHERE number=? AND expires>?",
                (number, self.store.clock()),
            ).fetchone()
        if not offer:
            return "未找到该待授权设备编号，或已过期。请重新发送你的接入需求。"
        base = re.sub(r"[^a-z0-9_]", "_", offer["category"].lower()).strip("_") or "device"
        if not base[0].isalpha():
            base = "d_" + base
        alias = base if base not in self.site.miot.devices else f"{base}_{number}"
        clean = self.site.miot.authorize_device(offer["token"], alias)
        self.site.refresh_catalog()
        self.engine.catalog = self.site.catalog
        saved = self.directory / "miot_devices.json"
        saved.write_text(json.dumps(list(self.site.miot.devices.values()), ensure_ascii=False), encoding="utf-8")
        with self.store.transaction() as db:
            db.execute("DELETE FROM miot_device_offers")
        resumed = replace(message, text=offer["owner_text"])
        reply = self._start_generation(resumed, progress)
        return f"已授权接入设备「{clean['label']}」（别名 {clean['alias']}），已拉取真实 MIoT-Spec 并继续开发。\n\n{reply}"

    def _decision(self, message):
        for candidate in self.pending():
            decision = self.engine.decision(candidate, message)
            if decision == "删除":
                self.engine.reject(message, candidate.candidate_id)
                return "已删除这次修改。已上线的技能不受影响。"
            if decision != "上线":
                continue
            if candidate.level == 3:
                self.site.preview_l3(candidate.bundle)
            else:
                self.site.verify(candidate.bundle["workflow"], candidate.capabilities)
            if candidate.status == "validated":
                self.engine.approve(message, candidate.candidate_id)
            release = self.engine.publish(candidate.candidate_id)
            return f"发布成功。\n{self._state(release)}"
        return _NO_DRAFT

    def _propose(self, message, *, parent=None, report=lambda stage: None):
        installed = self.installed()
        match = re.fullmatch(fr"更新 ({_NAME})\s+(.+)", message.text.strip(), re.S)
        selected = parent or next((s for s in installed if match and s.name == match[1]), None)
        if match and not selected:
            return "找不到对应的已发布技能，请先发「技能状态」。"
        packet = {
            "owner_task": message.text,
            "inventory": self.site.catalog.inventory(),
            "authorized_event_window": asdict(self.site.window),
            "installed": [{"name": s.name, "version": s.version, "level": s.bundle.get("level", 2),
                           "provides": s.bundle.get("gap", {}).get("capability"),
                           "description": s.bundle["description"][:500]} for s in installed[:16]],
            "input_contract": {"kind": "subscribed event ID", "event_id": "platform key",
                               "state": "open or closed", "observed_at": "Unix seconds",
                               "now": "current ISO timestamp with timezone offset, for ranges from now",
                               },
        }
        if self.site.miot is not None:
            packet["miot_devices"] = [
                {"alias": alias, "label": info["label"], "category": info["category"]}
                for alias, info in self.site.miot.devices.items()
            ]
            if hasattr(self.site.miot.backend, "search_devices"):
                packet["miot_discovery"] = True
        if selected:
            packet["update_name"] = selected.name
            packet["current"] = selected.bundle
        event, spoken = None, None
        if parent:
            last_edit = _EDIT.fullmatch(parent.owner_text.strip())
            packet["previous_request"] = last_edit[2] if last_edit else parent.owner_text
            packet["owner_task"] = _EDIT.fullmatch(message.text.strip())[2].strip()
            if parent.level == 3:
                packet["previous_preview"] = {"level": 3, "cases": self.site.preview_l3(parent.bundle)}
            else:
                event, spoken = self.site.preview(parent.bundle["workflow"])
                packet["previous_preview"] = {"event": event, "speech": spoken}
        def try_draft(draft):
            with TemporaryDirectory(dir=self.directory) as folder:
                path = unpack_draft(json.dumps(draft, ensure_ascii=False), folder)
                bundle = read_package(path)
                used = check_package(bundle, self.site.catalog, self.site.catalog.capabilities)
                return self.site.verify(bundle["workflow"], used)

        def try_l3(bundle):
            with self.store.transaction() as db:
                inventory, _ = self.engine._inventory(db)
            validate_l3(bundle, self.site.catalog, self.site.catalog.capabilities, inventory["skills"])
            return self.site.preview_l3(bundle)

        dev = Development(self.site, try_draft, preview_l3=try_l3)
        def update(label, status):
            self._record_progress(message.message_id, label, status)

        update("技能开发", "⏳ 正在准备")
        actions = {"discover_capabilities": "能力查询", "find_examples": "开发范例",
                   "design_tests": "验收用例", "compose_workflow": "草稿静音回放",
                   "diagnose_and_fix": "修复诊断", "search_miot_devices": "查找米家设备",
                   "inspect_device_spec": "设备协议查询",
                   "compose_l3_skill": "L3代码编写与沙箱验证", "reuse_skill": "复用已有技能"}
        failures = 0
        with self.store.transaction() as db:
            saved = db.execute("SELECT checkpoint FROM development_jobs WHERE message_id=?",
                               (message.message_id,)).fetchone()[0]
            _, baseline = self.engine._inventory(db)
        start = 1
        if saved:
            state = json.loads(saved)
            if state["baseline"] != baseline or state["window"] != packet["authorized_event_window"]:
                update("技能开发", "⚠️ 可用能力或授权已变化")
                return "现场能力或授权已变化，已暂停。请重新确认需求。"
            start, failures = state["turn"], state["failures"]
            dev.rules, dev.history = state["rules"], state["history"]
            dev.last_error = state["last_error"]
            packet.update(state["context"])
        for attempt in range(start, 11):
            state = dict(turn=attempt, failures=failures, rules=dev.rules, history=dev.history,
                         baseline=baseline, window=packet["authorized_event_window"], last_error=dev.last_error,
                         context={k: packet[k] for k in ("development","draft_previewed","correction") if k in packet})
            with self.store.transaction() as db:
                db.execute("UPDATE development_jobs SET checkpoint=? WHERE message_id=?",
                           (json.dumps(state, ensure_ascii=False), message.message_id))
            update("技能开发", f"⏳ 第 {attempt} 轮，正在准备修改" if failures else f"⏳ 第 {attempt} 轮")
            packet["turn"] = attempt
            packet["acceptance"] = dev.rules
            report("revising" if failures else "generating")
            try:
                decision = {k:v for k,v in packet.items() if k != "draft_previewed"}
                if dev.history:
                    decision["development"] = dev.evidence()
                if "draft_previewed" in packet:
                    decision["ready"] = "已试播成功，可用 submit 提交本次回放的原稿。检查台词后再决定。"
                    decision["preview"] = packet["draft_previewed"]["workflow"]
                raw = self.author(decision)
            except AuthorFailure as error:
                if error.reason != "invalid_response" or failures >= 2 or attempt == 10:
                    raise
                failures += 1
                dev.last_error = {"error": "上轮返回格式无效。只返回一个合法 JSON 对象，使用英文双引号，不要附加解释。"}
                packet["correction"] = dev.last_error
                update("模型回复格式", "⚠️ 正在重新生成")
                continue
            if dev.last_error and "上轮返回格式" in dev.last_error["error"]:
                update("模型回复格式", "✅ 已重新生成")
                dev.last_error = None
            report("checking")
            require(isinstance(raw, str) and 0 < len(raw.encode()) <= MAX_JSON, "invalid reply")
            raw = raw.strip()
            fenced = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", raw, re.S)
            candidate, diagnostic, reply = None, None, None
            try:
                source = fenced[1] if fenced else raw
                obj = json.loads(source)
                if isinstance(obj, dict) and obj.get("action") == "ask_owner":
                    require(set(obj) == {"action", "args"} and isinstance(obj["args"], dict)
                            and set(obj["args"]) == {"question"}, "expected ask_owner with a question")
                    obj = {"reply": obj["args"]["question"]}
                if isinstance(obj, dict) and "action" in obj and "args" in obj:
                    require(not ({"workflow", "reply", "skill", "commands"} & obj.keys()),
                            "每次只返回一个开发动作")
                    # Extra descriptive metadata cannot change the requested arguments.
                    obj = {"action": obj["action"], "args": obj["args"]}
                if obj == {"action": "submit", "args": {}}:
                    require("draft_previewed" in packet and not packet.get("correction"),
                            "preview a valid draft or provide a complete candidate")
                    obj = packet["draft_previewed"]
                    source = json.dumps(obj, ensure_ascii=False)
                if isinstance(obj, dict) and obj.keys() == {"action", "args"}:
                    if obj["action"] == "search_miot_devices":
                        require(self.site.miot is not None, "当前站点未开启米家设备发现")
                        require(type(obj["args"]) is dict and type(obj["args"].get("keyword")) is str,
                                "search_miot_devices requires args.keyword")
                        found = self.site.miot.search_devices(obj["args"]["keyword"])
                        report("search_miot_devices")
                        if not found:
                            update("查找米家设备", "⚠️ 未找到匹配的非安防设备")
                            dev.history.append({"action": "search_miot_devices", "args": obj["args"],
                                                "result": {"devices": []}})
                            packet["development"] = dev.history[-10:]
                            continue
                        lines = ["找到以下非安防米家设备（已自动屏蔽门锁与安防设备）："]
                        expires = self.store.clock() + 900
                        with self.store.transaction() as db:
                            db.execute("DELETE FROM miot_device_offers WHERE expires<=?", (self.store.clock(),))
                            for item in found[:5]:
                                num = db.execute(
                                    "INSERT INTO miot_device_offers(token,label,model,category,online,owner_text,expires) VALUES (?,?,?,?,?,?,?)",
                                    (item["token"], item["label"], item["model"], item["category"],
                                     1 if item.get("online") else 0, message.text, expires),
                                ).lastrowid
                                state_str = "在线" if item.get("online") else "离线"
                                lines.append(f"{num}. {item['label']}（{item['model']}，{state_str}）")
                        lines.append("\n如同意授权松果 CAM 接入并读取该设备协议，请单独回复对应编号，例如：\n授权设备 " + str(num))
                        update("查找米家设备", f"✅ 找到 {len(found)} 台待授权设备")
                        update("技能开发", "⏳ 等待主人授权设备")
                        return "\n".join(lines)
                    if obj["action"] == "reuse_skill":
                        require(type(obj["args"]) is dict and type(obj["args"].get("name")) is str,
                                "reuse_skill requires args.name")
                        target = next((s for s in installed if s.name == obj["args"]["name"]), None)
                        require(target is not None, "unknown installed skill for reuse")
                        update("复用已有技能", f"✅ 已复用 {_label(target)}")
                        update("技能开发", "✅ 复用已有技能，无需重写代码")
                        report("reuse_skill")
                        return (f"已检索到已批准的技能 {_label(target)}，直接复用，无需重新开发。\n"
                                f"{self._state(target)}")
                    submit_on_pass = False
                    if obj["action"] == "compose_workflow":
                        packet.pop("draft_previewed", None)
                        require(type(obj["args"]) is dict, "expected compose arguments")
                        submit_on_pass = obj["args"].pop("submit_on_pass", False)
                        require(type(submit_on_pass) is bool, "submit_on_pass must be a boolean")
                        obj["args"] = {"draft": compose(obj["args"], self.site)}
                    elif obj["action"] == "compose_l3_skill":
                        packet.pop("draft_previewed", None)
                        require(type(obj["args"]) is dict, "expected compose_l3_skill arguments")
                        submit_on_pass = obj["args"].pop("submit_on_pass", False)
                        require(type(submit_on_pass) is bool, "submit_on_pass must be a boolean")
                        obj["args"] = {"bundle": compose_l3(obj["args"], self.site)}
                    args = obj["args"]
                    if obj["action"] in ("discover_capabilities", "find_examples", "inspect_device_spec"):
                        require(not any(item.get("args") == args and item["action"] == obj["action"]
                                        for item in dev.history), _REPEATED_LOOKUP)
                    result = dev.call(obj["action"], args)
                    update(actions[obj["action"]], "⚠️ 缺少所需能力" if result == {"available": False}
                           else "✅ 已完成")
                    row = {"action": obj["action"], "result": result}
                    if obj["action"] in ("discover_capabilities", "find_examples", "inspect_device_spec"):
                        row["args"] = args
                    dev.history.append(row)
                    report(obj["action"])
                    packet["development"] = dev.history[-10:]
                    if obj["action"] == "compose_workflow":
                        packet["draft_previewed"] = obj["args"]["draft"]
                        packet.pop("correction", None)
                        dev.last_error = None
                    elif obj["action"] == "compose_l3_skill":
                        packet["draft_previewed"] = obj["args"]["bundle"]
                        packet.pop("correction", None)
                        dev.last_error = None
                    if not submit_on_pass:
                        continue
                    # Same checks as a separate submit. This can only create a pending draft.
                    obj = packet["draft_previewed"]
                    source = json.dumps(obj, ensure_ascii=False)
                if isinstance(obj, dict) and obj.keys() == {"reply"} and isinstance(obj["reply"], str):
                    question = obj["reply"].strip()
                    require(question and not re.match(r"^(?:我(?:将|先|会|正在)|正在|稍等|请稍等)", question),
                            "计划说明不能交付。请直接选择一个开发动作。")
                    require(not any(key in question for key in self.site.catalog.events),
                            "inventory 中的门磁事件已接入，直接用事件键静音组装即可。")
                    reply = "这次还没生成新方案。\n" + _quote(obj["reply"])
                elif isinstance(obj, dict) and obj.get("level") == 3:
                    require(not selected or obj.get("name") == selected.name, "keep update_name")
                    scope = self.site.catalog.capabilities
                    self.site.preview_l3(obj)
                    report("staging")
                    candidate = self.engine.stage_l3(message, obj, capabilities=scope, replaces=parent)
                else:
                    with TemporaryDirectory(dir=self.directory) as folder:
                        path = unpack_draft(source, folder)
                        bundle = read_package(path)
                        require(not selected or bundle["name"] == selected.name, "keep update_name")
                        scope = self.site.catalog.capabilities
                        used = check_package(bundle, self.site.catalog, scope)
                        if "city_weather" in used:
                            update("真实天气数据", "⏳ 已选择城市预报，待联网验证")
                        if "contact_entry" in used:
                            update("判断本人出门还是有人进门", "⚠️ 只能判断门磁开合")
                        preview = dev.check(self.site.verify(bundle["workflow"], used))
                        if parent and not failures and spoken and preview == (event, spoken):
                            raise EvolutionError(
                                "The preview still says exactly the same words. Check owner_task. "
                                "If new spoken details were requested, fix the speak call using actual "
                                "result fields and :time for timestamps. If this example should stay "
                                "unchanged, return the complete correct skill again."
                            )
                        report("staging")
                        candidate = self.engine.stage_skill(message, path, capabilities=scope, replaces=parent)
            except (ValueError, TypeError, KeyError, SyntaxError, RecursionError) as error:
                diagnostic = str(error)[:240] if isinstance(error, EvolutionError) else type(error).__name__
            with self.store.transaction() as db:
                db.execute("INSERT OR REPLACE INTO agent_drafts VALUES (?,?,?,?,?)",
                           (message.message_id, attempt, raw, diagnostic,
                            candidate.candidate_id if candidate else None))
            if reply:
                update("技能开发", "⚠️ 等待补充信息")
                if parent:
                    reply += f"\n要接着改，请发「修改 {self.engine.choice_number(parent)} 你的新要求」。"
                return reply
            if candidate:
                if candidate.status == "stale":
                    return "原草稿已失效，这次修改没有生效。请发「技能状态」查看最新结果。"
                if candidate.status != "validated":
                    return "这次没能保存新方案。已保留原版本。"
                update("技能开发", "✅ 草稿已生成")
                if "city_weather" in candidate.capabilities:
                    update("静音测试", "✅ 4 种示例已运行，待现场验证")
                elif candidate.level == 3:
                    update("L3 沙箱测试", f"✅ {len(candidate.bundle['transform_tests'])} 组自测通过，待审批与现场验证")
                else:
                    update("静音测试", "✅ 单场景通过，待现场验证")
                return self._summary(candidate)
            # The original draft is already stored for inspection. Quoting invalid
            # JSON here made small models repeat the exact rejected action.
            packet["correction"] = {"error": diagnostic}
            dev.last_error = {"error": diagnostic}
            failures += 1
            update("技能开发", "⚠️ 检查未通过")
            if failures >= 3:
                break
        update("技能开发", "⚠️ 已暂停，未生成新版本")
        if parent:
            return f"这次没改成功。请发「修改 {self.engine.choice_number(parent)} 你的新要求」接着改原草稿。"
        return "这次没能生成可用的技能。请再说一下，什么时候需要我做什么。"
