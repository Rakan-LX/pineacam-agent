
"""L1 delivery reception. The platform owns input, storage and action execution."""

from copy import deepcopy
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

Model = Callable[[dict[str, Any]], dict[str, Any]]
VERSION = "1"
ACTION_PERMISSIONS = {
    "observe": "observe",
    "speak": "speak",
    "listen": "listen",
    "mark_media": "record",
    "submit_summary": "notify",
}
PRESENCE = {"present", "departed", "uncertain"}
RESULTS = {"succeeded", "failed", "unknown"}
LOCATION_LABELS = {
    "confirmed": "已确认按要求放置",
    "incomplete": "未按要求完成放置",
    "unconfirmed": "放置位置无法确认",
}
FRAMES = {"baseline": None, "previous": None, "current": None}


def _instant(value: str) -> datetime:
    result = datetime.fromisoformat(value)
    if result.utcoffset() is None:
        raise ValueError("task and event timestamps must include a timezone")
    return result


def _text(value: Any, limit: int) -> str:
    if isinstance(value, str):
        return value.strip()[:limit]
    return ""


def _refs(value: Any) -> list[str]:
    if isinstance(value, list):
        return list(dict.fromkeys(item for item in value if isinstance(item, str) and item))
    return []


def _new_session() -> dict[str, Any]:
    return {
        "presence": "uncertain",
        "seen_present": False,
        "last_observation_at": None,
        "frames": FRAMES.copy(),
        "observation_event_id": None,
        "departure_event_id": None,
        "observations": [],
        "actions": {},
        "action_order": [],
        "media_refs": [],
        "summary": None,
        "closed": False,
    }


class DeliverySkill:
    """Apply one serialized platform event to one task's durable JSON state."""

    def __init__(self, decide: Model):
        self.decide = decide
        self.system_prompt = Path(__file__).with_name("prompts.md").read_text(encoding="utf-8-sig")

    def step(
        self,
        task: dict[str, Any],
        state: dict[str, Any] | None,
        event: dict[str, Any],
    ) -> dict[str, Any]:
        """Return replacement state and action requests, without performing the actions."""
        task_id = task["task_id"]
        revision = task["revision"]
        event_id = event["event_id"]
        if not isinstance(task_id, str) or not task_id or not isinstance(event_id, str) or not event_id:
            raise ValueError("task_id and event_id must be nonempty strings")
        if type(revision) is not int or revision < 1:
            raise ValueError("revision must be a positive integer")
        if not isinstance(task["original_text"], str) or not task["original_text"].strip():
            raise ValueError("original_text is required")
        at = _instant(event["at"])
        expires_at = _instant(task["expires_at"])
        starts_at = _instant(task["starts_at"]) if task.get("starts_at") else None
        if starts_at is not None and starts_at >= expires_at:
            raise ValueError("starts_at must precede expires_at")
        if not isinstance(task["permissions"], list) or any(
            not isinstance(permission, str) for permission in task["permissions"]
        ):
            raise ValueError("permissions must be a list of strings")
        permissions = set(task["permissions"])
        state = deepcopy(state) if state is not None else {
            "schema": 1,
            "task_id": task_id,
            "task_revisions": [],
            "processed_events": [],
            "sessions": {},
            "monitor": _new_session(),
            "model_error": None,
        }
        output = {"state": state, "actions": []}
        if state["task_id"] != task_id or state["schema"] != 1:
            raise ValueError("state belongs to a different task or schema")
        history = state["task_revisions"]
        if history and history[0]["original_text"] != task["original_text"]:
            raise ValueError("original_text cannot change across revisions")
        if history and history[-1]["revision"] > revision:
            return output
        if not history or history[-1]["revision"] < revision:
            history.append(deepcopy(task))
            for tracked in [state["monitor"], *state["sessions"].values()]:
                for entry in tracked["actions"].values():
                    if entry["status"] == "requested":
                        entry["status"] = "superseded"
        else:
            for field in ("revision_text", "instructions"):
                if history[-1].get(field) != task.get(field):
                    raise ValueError("changed owner instructions require a new revision")
        if event_id in state["processed_events"]:
            return output

        kind = event["kind"]
        if kind not in {"observation", "action_result"}:
            raise ValueError("unsupported event kind")
        state["processed_events"].append(event_id)
        state["processed_events"] = state["processed_events"][-256:]
        active = at < expires_at and (starts_at is None or at >= starts_at)
        if kind == "observation" and (not active or "observe" not in permissions):
            return output
        session_id = event.get("session_id")
        if session_id is not None and (not isinstance(session_id, str) or not session_id):
            raise ValueError("session_id must be a nonempty string")
        session = state["monitor"]
        if session_id is not None:
            session = state["sessions"].setdefault(session_id, _new_session())
        if kind == "action_result":
            action_id = event.get("action_id")
            if not isinstance(action_id, str):
                return output
            if session_id is None:
                for candidate_id, candidate in state["sessions"].items():
                    if action_id in candidate["actions"]:
                        session_id, session = candidate_id, candidate
                        break
            entry = self._accept_result(session, event, permissions)
            if entry is None or entry["revision"] != revision:
                return output
        if not active or "observe" not in permissions or session["closed"]:
            return output
        if kind == "observation":
            last_at = session["last_observation_at"]
            if last_at is not None and at < _instant(last_at):
                return output
            session["last_observation_at"] = event["at"]
            self._observe(session, event, permissions)
        request = {
            "system_prompt": self.system_prompt,
            "task": deepcopy(task),
            "task_revisions": deepcopy(history),
            "session_id": session_id,
            "event": self._model_event(event, permissions),
            "frames": session["frames"].copy(),
            "memory": self._memory(session, permissions),
        }
        try:
            decision = self.decide(request)
            if (
                not isinstance(decision, dict)
                or not isinstance(decision.get("presence"), str)
                or decision["presence"] not in PRESENCE
            ):
                raise ValueError("model returned an invalid decision")
        except Exception as error:
            state["model_error"] = {"event_id": event_id, "type": type(error).__name__}
            return output
        state["model_error"] = None

        if kind == "observation":
            observation = session["observations"][-1]
            description = _text(decision.get("observation"), 2000)
            if description:
                observation["model_observation"] = description
            if session["observation_event_id"] == event_id:
                if decision["presence"] == "present":
                    session["presence"] = "present"
                    session["seen_present"] = True
                    session["departure_event_id"] = None
                elif decision["presence"] == "departed" and session["seen_present"]:
                    session["presence"] = "departed"
                    session["departure_event_id"] = event_id
                elif decision["presence"] == "uncertain":
                    session["presence"] = "uncertain"
        self._request_actions(output["actions"], task, event, session_id, session, permissions, decision)
        self._finish(output["actions"], task, event, session_id, session, permissions, decision)
        return output

    @staticmethod
    def _observe(session: dict, event: dict, permissions: set[str]) -> None:
        frames = session["frames"]
        current = event.get("frame_ref")
        if isinstance(current, str) and current:
            previous = event.get("previous_frame_ref")
            baseline = event.get("baseline_ref")
            if isinstance(baseline, str) and baseline:
                frames["baseline"] = baseline
            if isinstance(previous, str) and previous:
                frames["previous"] = previous
            elif frames["current"] != current:
                frames["previous"] = frames["current"]
            if frames["current"] != current:
                session["observation_event_id"] = event["event_id"]
            frames["current"] = current
        speech = _text(event.get("speech"), 4000) if "listen" in permissions else ""
        session["observations"].append({
            "event_id": event["event_id"],
            "at": event["at"],
            "frame_ref": current if isinstance(current, str) and current else None,
            "speech": speech,
            "observation": deepcopy(event.get("observation")),
        })
        observations = session["observations"]
        if len(observations) > 40:
            earlier_utterances = [item for item in observations[:-40] if item["speech"]]
            session["observations"] = earlier_utterances[-20:] + observations[-40:]
        if "record" in permissions:
            session["media_refs"] = _refs(session["media_refs"] + _refs(event.get("media_refs")))

    @staticmethod
    def _accept_result(session: dict, event: dict, permissions: set[str]) -> dict | None:
        action_id = event.get("action_id")
        if not isinstance(action_id, str):
            return None
        entry = session["actions"].get(action_id)
        status = event.get("status")
        if entry is None or not isinstance(status, str) or status not in RESULTS:
            return None
        if entry["status"] not in {"requested", "unknown", "superseded"} or entry["status"] == status:
            return None
        entry["status"] = status
        entry["result_at"] = event["at"]
        entry["detail"] = _text(event.get("detail"), 1500)
        if status == "succeeded" and entry["kind"] == "mark_media" and "record" in permissions:
            session["media_refs"] = _refs(session["media_refs"] + _refs(event.get("media_refs")))
        return entry

    @staticmethod
    def _model_event(event: dict, permissions: set[str]) -> dict:
        data = deepcopy(event)
        if "listen" not in permissions:
            data.pop("speech", None)
        if "record" not in permissions:
            data.pop("media_refs", None)
        return data

    @staticmethod
    def _memory(session: dict, permissions: set[str]) -> dict:
        observations = deepcopy(session["observations"])
        if "listen" not in permissions:
            for observation in observations:
                observation["speech"] = ""
        entries = session["actions"]
        ordered_entries = [entries[key] for key in session["action_order"]]
        actions = [
            {
                "action_id": action["action_id"],
                "kind": action["kind"],
                "revision": action["revision"],
                "status": action["status"],
                "requested_text": action["payload"].get("text") if action["kind"] == "speak" else None,
                "detail": action.get("detail"),
            }
            for action in ordered_entries
        ]
        return {
            "presence": session["presence"],
            "seen_present": session["seen_present"],
            "observations": observations,
            "actions": actions,
            "media_refs": session["media_refs"].copy() if "record" in permissions else [],
            "latest_frame_event_id": session["observation_event_id"],
            "departure_event_id": session["departure_event_id"],
        }

    @staticmethod
    def _emit(
        queue: list[dict],
        task: dict,
        session: dict,
        session_id: str | None,
        kind: str,
        action_id: str,
        payload: dict,
    ) -> None:
        request = {
            "action_id": action_id,
            "kind": kind,
            "task_id": task["task_id"],
            "revision": task["revision"],
            "session_id": session_id,
            "payload": payload,
        }
        entries = session["actions"]
        order = session["action_order"]
        entries[action_id] = {**deepcopy(request), "status": "requested"}
        order.append(action_id)
        if len(order) > 40:
            older = order[:-40]
            spoken = [key for key in older if entries[key]["kind"] == "speak"]
            keep = set(spoken[-20:])
            for key in older:
                if entries[key]["status"] == "requested" or entries[key]["kind"] == "submit_summary":
                    keep.add(key)
                if key not in keep:
                    del entries[key]
            session["action_order"] = [key for key in older if key in keep] + order[-40:]
        queue.append(request)

    def _request_actions(
        self,
        queue: list[dict],
        task: dict,
        event: dict,
        session_id: str | None,
        session: dict,
        permissions: set[str],
        decision: dict,
    ) -> None:
        proposals = decision.get("actions", [])
        if not isinstance(proposals, list):
            return
        issued = set()
        for proposal in proposals:
            if not isinstance(proposal, dict):
                continue
            kind = proposal.get("kind")
            if not isinstance(kind, str) or kind == "submit_summary" or kind in issued:
                continue
            if ACTION_PERMISSIONS.get(kind) not in permissions:
                continue
            if kind != "observe" and session_id is None:
                continue
            if kind in {"speak", "listen"} and (
                decision["presence"] == "departed" or session["presence"] == "departed"
            ):
                continue
            if any(entry["kind"] == kind and entry["status"] == "requested"
                   for entry in session["actions"].values()):
                continue
            proposed_payload = proposal.get("payload", {})
            if not isinstance(proposed_payload, dict) or not proposed_payload.keys() <= {"text", "reason"}:
                continue
            payload = {}
            if kind == "speak":
                payload["text"] = _text(proposed_payload.get("text"), 500)
                if not payload["text"]:
                    continue
            reason = _text(proposed_payload.get("reason"), 500)
            if reason:
                payload["reason"] = reason
            action_id = f"delivery:{task['task_id']}:{event['event_id']}:{kind}"
            self._emit(queue, task, session, session_id, kind, action_id, payload)
            issued.add(kind)

    def _finish(
        self,
        queue: list[dict],
        task: dict,
        event: dict,
        session_id: str | None,
        session: dict,
        permissions: set[str],
        decision: dict,
    ) -> None:
        if (
            session_id is None
            or session["presence"] != "departed"
            or session["departure_event_id"] != session["observation_event_id"]
            or decision["presence"] == "present"
        ):
            return
        summary = _text(decision.get("summary"), 1500)
        if not summary:
            return
        if "record" in permissions and any(
            entry["kind"] == "mark_media" and entry["status"] == "requested"
            for entry in session["actions"].values()
        ):
            return

        verification = decision.get("verification")
        verification = verification if isinstance(verification, dict) else {}
        status = verification.get("status")
        reason = _text(verification.get("reason"), 500)
        frames = session["frames"]
        allowed = set(frames.values()) - {None}
        evidence = [ref for ref in _refs(verification.get("evidence_refs")) if ref in allowed]
        current_evidence = frames["current"] in evidence
        comparison = any(ref != frames["current"] for ref in evidence)
        position = verification.get("position")
        target_visible = verification.get("target_visible") is True
        item_visible = verification.get("item_visible") is True
        item_matches = verification.get("item_matches_task") is True
        grounded = current_evidence and target_visible and item_matches and bool(reason)
        confirmed = grounded and item_visible and position == "at_target" and comparison
        incomplete = grounded and (
            (item_visible and position == "elsewhere")
            or (not item_visible and position == "not_left" and comparison)
        )
        if (status, confirmed, incomplete) not in (
            ("confirmed", True, False),
            ("incomplete", False, True),
        ):
            status = "unconfirmed"
            reason = "现有离场证据不足以核实物品是否按主人要求放置。"
            summary = reason
        payload = {
            "text": f"{LOCATION_LABELS[status]}。{summary}",
            "status": status,
            "reason": reason,
            "evidence_refs": evidence,
            "media_refs": session["media_refs"].copy() if "record" in permissions else [],
        }
        session["summary"] = {**deepcopy(payload), "at": event["at"], "revision": task["revision"]}
        session["closed"] = True
        if "notify" in permissions:
            action_id = f"delivery:{task['task_id']}:{session_id}:summary"
            self._emit(queue, task, session, session_id, "submit_summary", action_id, payload)
