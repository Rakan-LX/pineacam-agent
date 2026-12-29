"""Transport-level checks for text candidate replies and existing vision decisions."""

import json
import unittest

from core.models import MAPClient, MAPDecision, MAPError, MAP_URL, VISION_MODEL


_TEXT_MODELS = ("MiniCPM5-15B-A2.5B", "MiniCPM5-2B")
_ANSWER = '{"name":"synthetic_shape"}'
_PRIVATE = "RAW_MODEL_REASONING"


def _response(content, *, finish_reason="stop", **message_fields):
    return {"choices": [{
        "finish_reason": finish_reason,
        "message": {"role": "assistant", "content": content, **message_fields},
    }]}


class _Exchange:
    def __init__(self, response):
        self.requests = []
        self.response = response

    def __call__(self, url, *, headers, body, timeout):
        self.requests.append((url, headers, json.loads(body), timeout))
        return 200, json.dumps(self.response).encode("utf-8")


class CompetitionResponseAcceptanceTest(unittest.TestCase):
    def test_designated_models_request_compact_json_without_thinking(self):
        content = f"<think>{_PRIVATE}</think>\n```json\n{_ANSWER}\n```"
        for model in _TEXT_MODELS:
            with self.subTest(model=model):
                exchange = _Exchange(_response(content))
                gateway = MAPClient(model=model, transport=exchange)
                result = gateway.complete_json("system protocol", {"owner_task": "synthetic"})
                self.assertEqual(result, {"name": "synthetic_shape"})
                self.assertEqual(len(exchange.requests), 1)
                url, _, request, _ = exchange.requests[0]
                self.assertEqual(url, MAP_URL)
                self.assertEqual(request, {
                    "model": model,
                    "messages": [
                        {"role": "system", "content": "system protocol"},
                        {"role": "user", "content": '{"owner_task":"synthetic"}'},
                    ],
                    "stream": False,
                    "temperature": 0,
                    "max_tokens": 4096,
                    "chat_template_kwargs": {"enable_thinking": False},
                })

    def test_competition_model_rejects_ambiguous_or_incomplete_answers(self):
        cases = (
            ("truncated", _response(_ANSWER, finish_reason="length"), "token_limit"),
            ("no-finish", _response(_ANSWER, finish_reason=None), "unfinished_response"),
            ("tool-call", _response(_ANSWER, tool_calls=[{"name": _PRIVATE}]), "response_message"),
            ("open-think", _response(f"<think>{_PRIVATE}\n{_ANSWER}"), "thinking_wrapper"),
            ("nested-think", _response(f"<think><think>{_PRIVATE}</think>{_ANSWER}"), "thinking_wrapper"),
            ("closing-only", _response(f"{_PRIVATE}</think>{_ANSWER}"), "answer_json"),
            ("multiple-objects", _response(f"{_ANSWER}\n{_ANSWER}"), "answer_json"),
            ("trailing-data", _response(f"{_ANSWER}\n{_PRIVATE}"), "answer_json"),
            ("duplicate-key", _response('{"a":1,"a":2}'), "answer_json"),
            ("non-finite-value", _response('{"a":1e999}'), "answer_json"),
            ("array", _response("[1,2,3]"), "answer_json"),
        )
        for label, response, detail in cases:
            with self.subTest(label=label):
                exchange = _Exchange(response)
                gateway = MAPClient(model=_TEXT_MODELS[0], transport=exchange)
                with self.assertRaises(MAPError) as caught:
                    gateway.complete_json("system protocol", {"owner_task": "synthetic"})
                self.assertEqual((caught.exception.kind, caught.exception.detail), ("response_format", detail))
                self.assertNotIn(_PRIVATE, str(caught.exception))

    def test_existing_vision_request_keeps_token_budget_and_attachment(self):
        exchange = _Exchange(_response('{"presence":"present"}'))
        gateway = MAPClient(model=VISION_MODEL, transport=exchange)
        decide = MAPDecision(gateway, resolve_frame=lambda *_: b"\xff\xd8tile\xff\xd9")
        result = decide({
            "system_prompt": "visual protocol",
            "task": {"permissions": ["observe"]},
            "frames": {"current": "synthetic-frame"},
        })
        self.assertEqual(result, {"presence": "present"})
        _, _, request, _ = exchange.requests[0]
        self.assertEqual(request["model"], VISION_MODEL)
        self.assertEqual(request["max_tokens"], 1024)
        self.assertNotIn("chat_template_kwargs", request)
        parts = request["messages"][1]["content"]
        self.assertEqual(parts[2]["type"], "image_url")
        self.assertTrue(parts[2]["image_url"]["url"].startswith("data:image/jpeg;base64,"))
        self.assertEqual(json.loads(parts[1]["text"]), {"frame_roles": {"current": "synthetic-frame"}})


if __name__ == "__main__":
    unittest.main()
