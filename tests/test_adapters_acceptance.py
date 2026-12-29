"""Offline contract checks for the MAP gateway and Feishu boundary."""

import base64
from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import runpy
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from core.loader import SkillRegistry
from core.models import MAPClient, MAPDecision, MAPError, VISION_MODEL
from core.outbox import Outbox, SendResult
from core.permissions import OwnerBinding, OwnerMessage, Permissions
from core.scheduler import ActionRequest, Scheduler
from core.storage import Store
from tools.feishu import FeishuIngress, FeishuSender, MediaAttachment


REPO = Path(__file__).resolve().parents[1]
OWNER = OwnerBinding("ou_synthetic_owner", "oc_synthetic_private_chat")
SYNTHETIC_SECRET = "fixture-secret-should-not-escape"
AVAILABLE = "fixture:authorized-frame"
MISSING = "fixture:denied-frame"


def jpeg_fixture():
    probe = runpy.run_path(str(REPO / "tests/probe_model.py"))
    return base64.b64decode(probe["JPEG_BASE64"])


def map_response(content):
    return json.dumps({"choices": [{"message": {"content": content}}]}).encode()


class MAPAcceptanceTest(unittest.TestCase):
    def test_visual_request_includes_authorized_jpeg_and_clears_missing_references(self):
        requests = []
        looked_up = []
        jpeg = jpeg_fixture()

        def transport(url, *, headers, body, timeout):
            requests.append((url, headers, json.loads(body), timeout))
            return 200, map_response('{"presence":"present"}')

        def resolve_frame(request, role, ref):
            looked_up.append((request["session_id"], role, ref))
            return jpeg if ref == AVAILABLE else None

        client = MAPClient(transport=transport, min_interval=0, timeout=3.0)
        decide = MAPDecision(client, resolve_frame=resolve_frame)
        decision = decide({
            "system_prompt": "请根据实际帧观察。",
            "task": {"original_text": "合成观察任务", "permissions": ["observe"]},
            "task_revisions": [],
            "session_id": "synthetic-session",
            "event": {"kind": "observation", "frame_ref": AVAILABLE, "previous_frame_ref": MISSING},
            "frames": {"baseline": AVAILABLE, "previous": MISSING, "current": AVAILABLE},
            "memory": {"observations": [{"frame_ref": MISSING}]},
        })
        self.assertEqual(decision["presence"], "present")
        self.assertEqual(len(requests), 1)
        url, headers, body, timeout = requests[0]
        self.assertNotIn("Authorization", headers)
        self.assertEqual(url, "https://api.modelbest.cn/v1/chat/completions")
        self.assertEqual(timeout, 3.0)
        self.assertEqual(body["model"], VISION_MODEL)
        system, user = body["messages"]
        self.assertEqual(system, {"role": "system", "content": "请根据实际帧观察。"})
        self.assertEqual(user["role"], "user")
        parts = user["content"]
        images = [part["image_url"]["url"] for part in parts if part["type"] == "image_url"]
        self.assertEqual(images, ["data:image/jpeg;base64," + base64.b64encode(jpeg).decode("ascii")])
        visual_context = json.dumps(parts, ensure_ascii=False)
        self.assertIn(AVAILABLE, visual_context)
        self.assertIn("baseline", visual_context)
        self.assertIn("current", visual_context)
        self.assertNotIn(MISSING, visual_context)
        self.assertTrue(all(session == "synthetic-session" for session, _, _ in looked_up))
        self.assertIn(("synthetic-session", "previous", MISSING), looked_up)

    def test_repeated_handle_cannot_bypass_role_specific_frame_authorization(self):
        messages = []
        jpeg = jpeg_fixture()

        def transport(url, *, headers, body, timeout):
            messages.extend(json.loads(body)["messages"])
            return 200, map_response('{"presence":"uncertain"}')

        def resolve_frame(_request, role, _ref):
            return jpeg if role == "baseline" else None

        client = MAPClient(transport=transport, min_interval=0)
        MAPDecision(client, resolve_frame=resolve_frame)({
            "system_prompt": "观察授权画面。",
            "task": {"original_text": "合成观察任务", "permissions": ["observe"]},
            "event": {"kind": "observation", "frame_ref": AVAILABLE, "baseline_ref": AVAILABLE},
            "frames": {"baseline": AVAILABLE, "current": AVAILABLE},
        })
        parts = messages[1]["content"]
        data = json.loads(parts[0]["text"])
        labels = json.loads(parts[1]["text"])["frame_roles"]
        self.assertEqual(labels, {"baseline": AVAILABLE})
        self.assertIsNone(data["frames"]["current"])
        self.assertIn("current", data["unavailable_frame_roles"])
        self.assertNotIn("frame_ref", data["event"])

    def test_map_failure_and_malformed_response_expose_only_sanitized_error(self):
        failures = (
            TimeoutError(SYNTHETIC_SECRET),
            (401, SYNTHETIC_SECRET.encode()),
            (200, map_response(SYNTHETIC_SECRET)),
        )
        for failure in failures:
            with self.subTest(failure_type=type(failure).__name__):
                calls = []

                def transport(url, *, headers, body, timeout):
                    calls.append(url)
                    if isinstance(failure, Exception):
                        raise failure
                    return failure

                client = MAPClient(transport=transport, min_interval=0)
                with self.assertRaises(MAPError) as raised:
                    client.complete_json("system", {})
                self.assertEqual(len(calls), 1)
                self.assertTrue(raised.exception.kind)
                self.assertNotIn(SYNTHETIC_SECRET, str(raised.exception))
                self.assertNotIn(SYNTHETIC_SECRET, repr(raised.exception))
                self.assertIsNone(raised.exception.__cause__)
                self.assertTrue(
                    raised.exception.__context__ is None or raised.exception.__suppress_context__
                )

    def test_model_outside_allowlist_never_reaches_transport(self):
        urls = []

        def transport(url, **_kwargs):
            urls.append(url)
            return 200, map_response('{"presence":"uncertain"}')

        client = MAPClient(transport=transport, min_interval=0)
        with self.assertRaises((MAPError, ValueError)):
            client.complete_json("system", {}, model="unapproved-model")
        self.assertEqual(urls, [])

    def test_model_departure_requires_trusted_presence_history_and_current_frame(self):
        for memory, allow_frame, expected_presence, expected_reason in (
            ({}, True, "uncertain", "departure_without_presence"),
            ({"presence": "present", "seen_present": True}, False, "uncertain", "current_frame_unavailable"),
            ({"presence": "present", "seen_present": True}, True, "departed", None),
        ):
            with self.subTest(memory=memory, allow_frame=allow_frame):
                diagnostics = {}
                jpeg = jpeg_fixture()

                def transport(url, *, headers, body, timeout):
                    return 200, map_response(json.dumps({
                        "presence": "departed", "summary": "合成摘要", "verification": {"status": "confirmed"},
                    }))

                def resolve_frame(_request, _role, _ref):
                    return jpeg if allow_frame else None

                client = MAPClient(transport=transport, min_interval=0)
                decide = MAPDecision(client, resolve_frame=resolve_frame, diagnostics=diagnostics.update)
                result = decide({
                    "system_prompt": "根据画面判断。",
                    "task": {"permissions": ["observe"]},
                    "event": {"kind": "observation", "speech": "我刚才在场，这话可以作为历史。"},
                    "frames": {"current": AVAILABLE},
                    "memory": memory,
                })
                self.assertEqual(result["presence"], expected_presence)
                self.assertEqual(diagnostics["raw_presence"], "departed")
                self.assertEqual(diagnostics["presence"], expected_presence)
                self.assertEqual(diagnostics["reason"], expected_reason)
                self.assertEqual("verification" in result, expected_presence == "departed")
                self.assertEqual("summary" in result, expected_presence == "departed")

    def test_board_probe_requires_explicit_opt_in(self):
        result = subprocess.run(
            [sys.executable, "-B", str(REPO / "tests/probe_model.py"), "--key-file", "fixture.key"],
            cwd=REPO,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("--live-map", result.stderr)
        self.assertEqual(result.stdout, "")


    def test_board_probe_redacts_response_and_separates_valid_presence_from_scene_consistency(self):
        for candidate, protected, outcome, exit_code in (
            ("uncertain", "uncertain", "ok", 0),
            ("present", "present", "ok", 1),
            ("departed", "uncertain", "ok", 1),
            (SYNTHETIC_SECRET, None, "invalid_presence", 1),
        ):
            with self.subTest(outcome=outcome, exit_code=exit_code):
                requests = []

                def transport(url, *, headers, body, timeout):
                    requests.append(json.loads(body))
                    return 200, map_response(json.dumps({"presence": candidate, "detail": SYNTHETIC_SECRET}))

                def client(*, key_file, model, timeout):
                    return MAPClient(model=model, timeout=timeout, min_interval=0, transport=transport)

                probe = runpy.run_path(str(REPO / "tests/probe_model.py"))
                with patch("core.models.MAPClient", client), redirect_stdout(StringIO()) as stdout:
                    result = probe["main"](["--live-map", "--key-file", "fixture.key"])
                self.assertEqual(result, exit_code)
                self.assertEqual(len(requests), 1)
                self.assertTrue(any(
                    part["type"] == "image_url" for part in requests[0]["messages"][1]["content"]
                ))
                report = json.loads(stdout.getvalue())
                self.assertEqual(report["status"], outcome)
                self.assertEqual(report["model"], VISION_MODEL)
                self.assertGreaterEqual(report["elapsed_ms"], 0)
                self.assertEqual(report["raw_presence"], candidate if outcome == "ok" else None)
                self.assertEqual(report["model_scene_consistent"], candidate == "uncertain" if outcome == "ok" else None)
                self.assertEqual(report["presence"], protected)
                self.assertEqual(report["scene_consistent"], protected == "uncertain" if protected else None)
                self.assertEqual(report["gate_reason"], "departure_without_presence" if candidate == "departed" else None)
                self.assertNotIn(SYNTHETIC_SECRET, stdout.getvalue())


class FeishuAcceptanceTest(unittest.TestCase):
    def setUp(self):
        self.workspace = Path(self.enterContext(TemporaryDirectory()))
        self.now = 1_800_000_000
        self.store = self.enterContext(Store(self.workspace / "feishu.sqlite", clock=lambda: self.now))
        self.permissions = Permissions(self.store, OWNER)
        self.outbox = Outbox(self.store)
        self.scheduler = Scheduler(self.store, SkillRegistry(self.store))
        self.permissions.authorize(
            OwnerMessage("owner-msg", OWNER.sender_id, OWNER.chat_id, "p2p", "离场后给主人汇报"),
            "synthetic-task",
            capabilities=["observe", "notify", "record"],
            expires_at=self.now + 300,
        )
        self.session = self.scheduler.open_session("synthetic-task")
        self.calls = []
        self.responses = []
        self.queries = []
        self.on_cli = None

    def run_cli(self, argv, *, cwd, timeout):
        self.calls.append(tuple(argv))
        if self.on_cli:
            self.on_cli(argv)
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        returncode, data, stderr = response
        stdout = data if isinstance(data, str) else json.dumps(data)
        return subprocess.CompletedProcess(argv, returncode, stdout, stderr)

    def success(self, **data):
        self.responses.append((0, {"ok": True, "data": data}, ""))

    def queue(self, action_id, **payload):
        message = {"text": "合成摘要", **payload}
        return self.outbox.enqueue(ActionRequest(
            self.session.session_id,
            self.session.task_version,
            self.session.skill_version,
            action_id,
            "notify",
            self.now + 120,
            message,
        ))

    def attachment(self, delivery, ref):
        self.queries.append((delivery.action_id, ref))
        if ref == "authorized-video":
            video = self.workspace / "sample.mp4"
            cover = self.workspace / "cover.jpg"
            video.write_bytes(b"\x00\x00\x00\x18ftypmp42")
            cover.write_bytes(jpeg_fixture())
            return MediaAttachment(video, "video", cover)
        if ref == "authorized-image":
            photo = self.workspace / "sample.jpg"
            photo.write_bytes(jpeg_fixture())
            return MediaAttachment(photo, "image")
        return None

    def sender(self, *, enabled=True):
        return FeishuSender(
            self.outbox,
            OWNER,
            enabled=enabled,
            runner=self.run_cli,
            resolve_media=self.attachment,
            cli=self.workspace / "fake-lark-cli",
            profile_home=self.workspace,
        )

    def test_ingress_uses_authenticated_private_owner_envelope_and_preserves_original(self):
        original = " 今天收到后先核对，发给主人。 "
        valid = {
            "message_id": "om_fixture-message",
            "sender_id": OWNER.sender_id,
            "chat_id": OWNER.chat_id,
            "chat_type": "p2p",
            "sender_type": "user",
            "message_type": "text",
            "content": original,
            "create_time": str(self.now * 1000),
        }
        normalized = None

        def authenticate(_raw):
            return normalized

        ingress = FeishuIngress(OWNER, authenticate=authenticate, clock=lambda: self.now)
        self.assertIsNone(ingress.receive(valid))
        for patch in (
            {"chat_type": "group"},
            {"sender_id": "synthetic-visitor"},
            {"chat_id": "synthetic-other-chat"},
            {"sender_type": "app"},
            {"message_type": "image"},
            {"create_time": str((self.now - 86400) * 1000)},
        ):
            with self.subTest(patch=patch):
                normalized = {**valid, **patch}
                self.assertIsNone(ingress.receive({"untrusted": True}))
        normalized = valid
        message = ingress.receive({"untrusted": True})
        self.assertIsInstance(message, OwnerMessage)
        self.assertEqual(message.text, original)
        self.assertEqual(message.message_id, "om_fixture-message")
        self.assertIsNone(ingress.receive({"untrusted": True}))

    def test_cli_pins_owner_and_sends_only_resolved_video_and_cover(self):
        request = self.queue("video", media_refs=["authorized-video"])
        self.success(file_key="file_fixture")
        self.success(image_key="img_fixture")
        self.success(message_id="om_text_fixture")
        self.success(message_id="om_media_fixture")
        outcome, = self.outbox.drain(self.sender())
        self.assertEqual(outcome.status, "sent")
        self.assertEqual(self.queries, [(request.action_id, "authorized-video")])
        self.assertEqual(len(self.calls), 4)
        commands = [argv[1:4] for argv in self.calls[:2]]
        self.assertCountEqual(commands, [("im", "files", "create"), ("im", "images", "create")])
        for send in self.calls[2:]:
            self.assertEqual(send[1:3], ("im", "+messages-send"))
            self.assertEqual(send[send.index("--user-id") + 1], OWNER.sender_id)
            self.assertEqual(send[send.index("--as") + 1], "bot")
            self.assertIn("--idempotency-key", send)
        self.assertIn("--content", self.calls[2])
        arguments = " ".join(self.calls[3])
        self.assertIn("file_fixture", arguments)
        self.assertIn("img_fixture", arguments)
        self.assertNotIn("authorized-video", arguments)
        self.assertEqual(self.outbox.drain(self.sender()), [])

    def test_disabled_unresolved_and_quiet_senders_never_call_cli(self):
        self.queue("disabled")
        self.outbox.drain(self.sender(enabled=False))
        self.queue("unresolved", media_refs=["outside-authorized-scope"])
        self.outbox.drain(self.sender())
        self.assertEqual(self.calls, [])

        self.outbox.add_quiet_window(self.now, self.now + 10)
        held = self.queue("quiet", media_refs=["authorized-image"])
        self.assertEqual(held.status, "held")
        self.assertEqual(self.outbox.drain(self.sender()), [])
        self.now += 11
        self.assertEqual(self.outbox.drain(self.sender()), [])
        self.assertEqual(self.calls, [])
        self.assertNotIn(("quiet", "authorized-image"), self.queries)

    def test_quiet_window_entered_after_upload_blocks_message_and_background_retry(self):
        self.queue("crosses-quiet", media_refs=["authorized-image"])
        self.outbox.add_quiet_window(self.now + 1, self.now + 5)
        self.success(image_key="img_fixture")
        self.on_cli = lambda _argv: setattr(self, "now", self.now + 2)
        outcome, = self.outbox.drain(self.sender())
        self.assertEqual(outcome.status, "held")
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0][1:4], ("im", "images", "create"))
        self.now += 10
        self.assertEqual(self.outbox.drain(self.sender()), [])
        self.assertEqual(len(self.calls), 1)

    def test_partial_send_reconciles_without_repeating_confirmed_text(self):
        item = self.queue("partial", media_refs=["authorized-image"])
        self.success(image_key="img_fixture")
        self.success(message_id="om_text_fixture")
        self.responses.append(subprocess.TimeoutExpired(["fake-lark-cli"], 3))
        pending, = self.outbox.drain(self.sender())
        self.assertEqual(pending.status, "unknown")
        self.assertEqual(len(self.calls), 3)
        self.assertEqual(self.outbox.drain(self.sender()), [])
        self.assertEqual(pending.receipt["parts"][0]["message_id"], "om_text_fixture")

        # Independently established that the attempted image message was not sent.
        self.outbox.reconcile(
            item.session_id,
            item.action_id,
            SendResult("retry", receipt={"parts": pending.receipt["parts"]}, retry_at=self.now),
        )
        self.success(image_key="img_reuploaded_fixture")
        self.success(message_id="om_image_fixture")
        final, = self.outbox.drain(self.sender())
        self.assertEqual(final.status, "sent")
        self.assertEqual(len(self.calls), 5)
        first_image, retried_image = self.calls[2], self.calls[4]
        first_key = first_image[first_image.index("--idempotency-key") + 1]
        self.assertEqual(retried_image[retried_image.index("--idempotency-key") + 1], first_key)
        self.assertEqual(sum("--content" in call for call in self.calls), 1)
        self.assertEqual([part["message_id"] for part in final.receipt["parts"]], [
            "om_text_fixture",
            "om_image_fixture",
        ])

    def test_cli_permanent_rejection_and_uncertain_send_are_distinct_and_redacted(self):
        cases = (
            (
                "rejected",
                (1, {"ok": False, "error": {"code": 403, "message": SYNTHETIC_SECRET}}, SYNTHETIC_SECRET),
                "failed",
            ),
            ("malformed", (1, SYNTHETIC_SECRET, SYNTHETIC_SECRET), "unknown"),
            ("timeout", subprocess.TimeoutExpired([SYNTHETIC_SECRET], 3, stderr=SYNTHETIC_SECRET), "unknown"),
        )
        for action_id, response, status in cases:
            with self.subTest(action_id=action_id):
                self.queue(action_id)
                self.responses.append(response)
                outcome, = self.outbox.drain(self.sender())
                self.assertEqual(outcome.status, status)
                self.assertNotIn(SYNTHETIC_SECRET, repr(outcome))
                self.assertEqual(self.outbox.drain(self.sender()), [])
        self.assertEqual(len(self.calls), len(cases))


if __name__ == "__main__":
    unittest.main()
