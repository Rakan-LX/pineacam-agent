"""Opt-in test of competition-model candidate generation on synthetic data."""

import argparse
import json
from pathlib import Path
import re
import sys
from tempfile import TemporaryDirectory
from threading import Lock
from time import monotonic

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.loader import SkillRegistry
from core.models import MAPClient, MAPError, _post
from core.permissions import OwnerBinding, OwnerMessage, Permissions
from core.storage import Store
from evolution.planner import Catalog, Tool
from evolution.publisher import Evolution
from evolution.validator import transform
from evolution.workflow import BackendUnavailable, EvolutionError, execute


_TASKS = {
    2: (
        "Create a level 2 workflow for explicit invocation. Input is an object with one integer "
        "field number. Call square with that number, then pass the returned integer to "
        "double and return its integer result. Assume both tool calls succeed. No state "
        "updates, event subscription or new code are needed."
    ),
    3: (
        "Create a level 3 skill for explicit invocation. Its input object has integers in a "
        "list named values and an integer named limit. The workflow passes that object "
        "unchanged to the new pure computation and returns the computation's bare integer. "
        "The computation counts elements strictly greater than limit. Count repeated elements "
        "separately. Empty lists are valid. No state or event subscription is needed."
    ),
}
_ERROR_KINDS = frozenset({
    "busy", "endpoint", "http_status", "key_format", "key_permissions", "key_required",
    "key_unavailable", "model_not_allowed", "rate_limited", "request_format",
    "request_too_large", "response_format", "timeout", "transport",
})
_MODEL_ID = re.compile(r"MiniCPM[A-Za-z0-9_.-]{1,48}\Z", re.IGNORECASE)


class _ProbeGateway:
    """Count entries to the gateway's own HTTPS transport, including failed attempts."""

    def __init__(self, key_file, model):
        self._gate = Lock()
        self.real_requests = 0
        self.repairs = 0
        self.errors = []
        self.responses = []
        self.http_status = None
        self._client = MAPClient(
            key_file=key_file, model=model, timeout=40.0, min_interval=0,
            transport=self._transport,
        )

    def _transport(self, url, *, headers, body, timeout):
        with self._gate:
            slot = self.real_requests
            self.real_requests += 1
            self.responses.append({"body_kind": "transport_incomplete"})
        status, response = _post(url, headers=headers, body=body, timeout=timeout)
        details = _response_details(status, response)
        with self._gate:
            self.responses[slot] = details
        return status, response

    def complete_json(self, system_prompt, data, *, model):
        if "correction" in data:
            self.repairs += 1
        try:
            response = self._client.complete_json(system_prompt, data, model=model)
        except MAPError as error:
            self.errors.append(_map_kind(error))
            if type(error.status) is int and 100 <= error.status <= 599:
                self.http_status = error.status
            raise
        self.errors.append(None)
        return response


def _response_details(status, raw):
    details = {"body_kind": "not_available"}
    if type(status) is int and 100 <= status <= 599:
        details["http_status"] = status
    if status != 200:
        return details
    if type(raw) is not bytes or len(raw) > 512 * 1024:
        details["body_kind"] = "oversize_or_non_bytes"
        return details
    try:
        body = json.loads(raw)
    except (UnicodeError, ValueError, RecursionError):
        details["body_kind"] = "non_json"
        return details
    if not isinstance(body, dict):
        details["body_kind"] = "non_object"
        return details

    details["body_kind"] = "json"
    choices = body.get("choices")
    if isinstance(choices, list):
        details["choice_count"] = min(len(choices), 1024)
        if choices and isinstance(choices[0], dict):
            choice = choices[0]
            finish = choice.get("finish_reason")
            finish_reasons = ("stop", "length", "content_filter", "tool_calls", "function_call", "error")
            details["finish_reason"] = (
                finish if finish in finish_reasons or finish is None else "other"
            )
            message = choice.get("message")
            if isinstance(message, dict):
                content = message.get("content")
                details["content_kind"] = (
                    "text" if isinstance(content, str) else "missing" if content is None else "other"
                )
                if isinstance(content, str):
                    details["content_chars"] = len(content)
                    details["has_markdown_fence"] = "```" in content
                    details["starts_like_json_object"] = content.lstrip().startswith("{")
                reasoning = [message.get(key) for key in ("reasoning", "reasoning_content")]
                details["has_reasoning"] = (
                    any(bool(value) for value in reasoning)
                    or isinstance(content, str) and content.lstrip().startswith("<think>")
                )
                details["has_tool_calls"] = bool(message.get("tool_calls"))

    usage = body.get("usage")
    if isinstance(usage, dict):
        allowed = ("prompt_tokens", "completion_tokens", "total_tokens", "reasoning_tokens")
        tokens = {key: usage[key] for key in allowed if _is_token_count(usage.get(key))}
        completion = usage.get("completion_tokens_details")
        if isinstance(completion, dict) and _is_token_count(completion.get("reasoning_tokens")):
            tokens["reasoning_tokens"] = completion["reasoning_tokens"]
        if tokens:
            details["usage"] = tokens
    return details


def _is_token_count(value):
    return type(value) is int and 0 <= value <= 10_000_000

def _map_kind(error):
    return error.kind if error.kind in _ERROR_KINDS else "gateway_error"


def _catalog(level):
    if level == 3:
        return Catalog()
    return Catalog([
        Tool("square", "calculate", "Square an integer.", {
            "args": {"number": "integer"}, "result": "integer",
        }),
        Tool("double", "calculate", "Double an integer.", {
            "args": {"number": "integer"}, "result": "integer",
        }),
    ])


def _check_l2(workflow):
    for number in (-11, 0, 17):
        expected_calls = [
            ("square", {"number": number}, number * number),
            ("double", {"number": number * number}, 2 * number * number),
        ]
        calls = iter(expected_calls)

        def checker(name, args, _index):
            expected = next(calls, None)
            if expected is None or (name, args) != expected[:2]:
                raise EvolutionError("independent tool call mismatch")
            return {"status": "completed", "value": expected[2], "reason": None}

        output = execute(workflow, {"number": number}, {}, checker, None)
        if next(calls, None) is not None or not _matches(output, 2 * number * number):
            return False
    return True


def _check_l3(bundle):
    source = bundle["source"]
    cases = (
        {"values": [3, 3, 4, -5, 9, 4, 0], "limit": 3},
        {"values": [], "limit": -1},
        {"values": [-12, 0, -2, -6, -7, -6], "limit": -6},
        {"values": [-1, 0, 1, 2, 3], "limit": 4},
    )

    def check_source(data):
        return transform(source, data)

    for data in cases:
        expected = sum(item > data["limit"] for item in data["values"])
        result = check_source(data)
        if type(result) is not int or result != expected:
            return False
        output = execute(bundle["workflow"], data, {}, None, check_source)
        if not _matches(output, expected):
            return False
    return True


def _matches(output, expected):
    return type(output["result"]) is int and output["result"] == expected and output["state"] == {}


_CANDIDATE_FIELDS = ("name", "level", "description", "workflow", "tests")
_COMPUTATION_FIELDS = ("gap", "source", "transform_tests")
_WORKFLOW_FIELDS = ("events", "steps", "result")
_VALIDATION_REASONS = {
    "model must return one object": "candidate_envelope_type",
    "expected level 2 or 3": "candidate_level_type_or_value",
    "invalid skill description": "candidate_description_type_or_size",
    "expected a lowercase capability or field identifier": "candidate_identifier",
    "L3 requires a gap, source, and transform tests": "l3_fields_missing",
    "L2 cannot include new code": "l2_unexpected_code",
    "invalid gap reason": "l3_gap_reason_type_or_size",
    "invalid transform source": "l3_source_type_or_size",
    "the requested computation is already registered; reuse it": "l3_gap_already_registered",
    "workflow requests capabilities outside owner scope": "workflow_scope",
    "transform is required only for L3": "workflow_transform_level",
    "unknown workflow step": "workflow_step_operator",
    "unknown expression operator": "workflow_expression_operator",
    "unknown tool": "workflow_unknown_tool",
    "unknown event subscription": "workflow_unknown_event",
    "reference is missing": "workflow_missing_reference",
    "invalid number of tests": "candidate_test_count",
    "test input event is not subscribed": "candidate_test_event",
    "invalid tool fixtures": "candidate_fixture_shape",
    "invalid event subscriptions": "workflow_events_type_or_size",
    "invalid workflow steps": "workflow_steps_type_or_size",
    "pure computation backend unavailable": "sandbox_unavailable",
    "expected fields name, level, description, workflow, tests": "candidate_envelope_shape",
    "expected fields events, steps, result": "workflow_shape",
    "expected fields capability, reason": "l3_gap_shape",
    "expected fields input, expected": "candidate_test_shape",
    "expected fields name, args, reply": "candidate_fixture_shape",
    "expected fields status, value, reason": "candidate_fixture_reply_shape",
}


def _validation_reason(error):
    if not isinstance(error, str):
        return "candidate_validation"
    if error in _VALIDATION_REASONS:
        return _VALIDATION_REASONS[error]
    if error.startswith(("workflow test", "transform test", "unexpected tool call", "unused tool")):
        return "candidate_tests_failed"
    if error.startswith("pure computation validate failed:"):
        return "sandbox_source_rejected"
    if error.startswith("pure computation run failed:"):
        return "sandbox_execution_rejected"
    if error.startswith("expected fields "):
        return "workflow_step_shape"
    return "candidate_validation"


def _missing_fields(response, reason):
    if not isinstance(response, dict):
        return []
    if reason == "candidate_envelope_shape":
        fields = _CANDIDATE_FIELDS
    elif reason == "l3_fields_missing":
        fields = _COMPUTATION_FIELDS
    elif reason == "workflow_shape" and isinstance(response.get("workflow"), dict):
        fields = _WORKFLOW_FIELDS
        response = response["workflow"]
    else:
        return []
    return [field for field in fields if field not in response]

def _check_candidate(candidate, level, gateway, report):
    attempt_reasons = []
    validation_details = []
    for index, attempt in enumerate(candidate.evidence):
        checked = attempt.get("checked")
        if isinstance(checked, dict):
            report["candidate_workflow_tests"] = checked.get("workflow", 0)
            report["candidate_transform_tests"] = checked.get("transform", 0)
        if "error" in attempt:
            gateway_error = gateway.errors[index] if index < len(gateway.errors) else None
            response = attempt.get("response")
            blocked = isinstance(response, dict) and set(response) == {"blocked"}
            reason = gateway_error or (
                "model_blocked" if blocked else _validation_reason(attempt["error"])
            )
            attempt_reasons.append(reason)
            missing = _missing_fields(response, reason)
            if missing:
                validation_details.append({"attempt": index + 1, "missing_fields": missing})
    report["attempt_reasons"] = attempt_reasons
    report["validation_details"] = validation_details
    if candidate.status != "validated":
        report["reason"] = attempt_reasons[-1] if attempt_reasons else "candidate_not_generated"
        return
    report["candidate_validated"] = True
    if candidate.level != level:
        report["reason"] = "wrong_candidate_level"
        return
    workflow = candidate.bundle["workflow"]
    if workflow["events"]:
        report["reason"] = "unexpected_event_subscription"
        return
    try:
        passed = _check_l2(workflow) if level == 2 else _check_l3(candidate.bundle)
    except BackendUnavailable:
        report["reason"] = "sandbox_unavailable"
        return
    except EvolutionError:
        report["reason"] = "independent_replay_rejected"
        return
    report["independent_validation"] = passed
    report["reason"] = None if passed else "independent_result_mismatch"


def probe(level, key_file, model, *, gateway_factory=_ProbeGateway):
    started = monotonic()
    report = {
        "mode": f"l{level}", "model": model, "candidate_validated": False,
        "candidate_workflow_tests": 0, "candidate_transform_tests": 0,
        "independent_validation": False, "real_requests": 0, "repair_attempts": 0,
        "attempt_reasons": [], "validation_details": [], "reason": None, "http_status": None,
        "response_metadata": [],
    }
    gateway = None
    try:
        with TemporaryDirectory(prefix="pineacam-evolution-probe-") as location:
            workspace = Path(location)
            with Store(workspace / "probe.sqlite") as store:
                binding = OwnerBinding("probe-owner", "probe-private")
                permissions = Permissions(store, binding)
                catalog = _catalog(level)
                gateway = gateway_factory(key_file, model)
                evolution = Evolution(
                    store, permissions, catalog, gateway, model=model,
                    runtime_root=workspace / "runtime", quarantine_root=workspace / "quarantine",
                )
                message = OwnerMessage(
                    "synthetic-probe", binding.sender_id, binding.chat_id, "p2p", _TASKS[level],
                )
                candidate = evolution.generate(message, capabilities=catalog.capabilities)
                _check_candidate(candidate, level, gateway, report)
                registered = {skill.name for skill in SkillRegistry(store).active()}
                if registered != {"delivery"} or any(evolution.runtime_root.iterdir()):
                    report["reason"] = "unexpected_release"
    except MAPError as error:
        report["reason"] = _map_kind(error)
    except Exception:
        # Candidate responses and local configuration can appear in exception details.
        report["reason"] = "unexpected_probe_error"
    if gateway is not None:
        report["real_requests"] = gateway.real_requests
        report["repair_attempts"] = gateway.repairs
        report["http_status"] = gateway.http_status
        report["response_metadata"] = list(getattr(gateway, "responses", ()))
    report["elapsed_ms"] = round((monotonic() - started) * 1000)
    report["passed"] = (
        report["candidate_validated"] and report["independent_validation"]
        and report["reason"] is None and 1 <= report["real_requests"] <= 2
    )
    if not report["passed"] and report["reason"] is None:
        report["reason"] = "request_count_mismatch"
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live-map", action="store_true", help="allow real MAP requests")
    parser.add_argument("--mode", choices=("l2", "l3"), required=True)
    parser.add_argument("--model", required=True, help="authorized competition MiniCPM model")
    parser.add_argument("--key-file", required=True, type=Path, help="restricted MAP key file")
    args = parser.parse_args(argv)
    if not args.live_map:
        parser.error("live requests require --live-map")
    if not _MODEL_ID.fullmatch(args.model):
        parser.error("model must be a competition MiniCPM identifier")
    report = probe(int(args.mode[1]), args.key_file, args.model)
    print(json.dumps(report, sort_keys=True))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
