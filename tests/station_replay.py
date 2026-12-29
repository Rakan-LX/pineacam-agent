"""Offline exercise using synthetic RGB/PCM and a local fake owner."""

from pathlib import Path
from struct import pack
from threading import Event
import math
import time

from core.loader import DELIVERY
from core.outbox import SendResult
from core.permissions import OwnerBinding, OwnerMessage
from core.station import Station
from core.storage import Store


def _rgb(visitor, parcel):
    colors = {False: bytes((22, 22, 22)), True: bytes((220, 48, 28))}
    table = bytes((24, 184, 80)) if parcel else colors[False]
    row = colors[visitor] * 160 + table * 160
    return row * 240


class _Speech:
    def __init__(self, microphone, speaker):
        self.microphone = microphone
        self.speaker = speaker
        self.played = 0
        self.heard = 0
        self.listening = Event()

    def speak(self, text, *, stop):
        played = self.speaker.play(48_000, bytes(5760), stop=stop)
        self.played += int(played)
        return played

    def listen(self, *, stop):
        deadline = time.monotonic() + 3
        with self.microphone.subscribe() as input_stream:
            self.listening.set()
            try:
                while not stop.is_set() and time.monotonic() < deadline:
                    frame = input_stream.take(.05)
                    if frame and any(frame.pcm):
                        replies = ("您好，我来送快递。", "请确认一下，这里是指定的桌面吗？")
                        self.heard += 1
                        return replies[min(self.heard - 1, 1)]
            finally:
                self.listening.clear()
        return ""


def simulate(path, *, ffmpeg="ffmpeg", media_root=None):
    """Push real media through the bounded capture, recorder and outbox adapters."""
    from PIL import Image
    import av  # Validate the optional encode dependency before creating state.
    from io import BytesIO

    del av
    if path.exists():
        raise ValueError("the synthetic scenario requires a new state file")
    path.parent.mkdir(parents=True, exist_ok=True)
    media_root = media_root or path.with_suffix(".media")
    if media_root.exists() or media_root.is_symlink():
        raise ValueError("the synthetic scenario requires a new media directory")
    binding = OwnerBinding("synthetic-owner", "synthetic-private-chat")
    deliveries = []

    def speech_factory(microphone, speaker):
        nonlocal voice
        voice = _Speech(microphone, speaker)
        return voice

    def sender_factory(gate, resolve):
        def sender(delivery):
            if not gate.can_send(delivery):
                return SendResult("failed")
            refs = delivery.payload.get("media_refs", [])
            assets = [resolve(delivery, ref) for ref in refs]
            if not assets or any(asset is None or not asset.cover.is_file() for asset in assets):
                return SendResult("failed", {"reason": "synthetic_attachment_missing"})
            if any(asset.path.read_bytes()[4:8] != b"ftyp" for asset in assets):
                return SendResult("failed", {"reason": "synthetic_attachment_not_mp4"})
            deliveries.append((delivery, assets))
            return SendResult("sent", {"mode": "synthetic"})
        return sender

    def decide(request):
        frame_ref = request["frames"]["current"]
        jpeg = station.resolve_frame(request, "current", frame_ref)
        if jpeg is None:
            return {"presence": "uncertain"}
        with Image.open(BytesIO(jpeg)) as image:
            red, _, _ = image.getpixel((80, 120))
            _, green, _ = image.getpixel((240, 120))
        if request["session_id"] is None:
            return {"presence": "present" if red > 120 else "uncertain"}
        if red < 100 and request["memory"]["seen_present"]:
            evidence = [frame_ref, request["frames"]["baseline"]]
            return {
                "presence": "departed", "summary": "合成画面显示指定桌面有包裹。",
                "verification": {
                    "status": "confirmed", "position": "at_target", "target_visible": True,
                    "item_visible": green > 120, "item_matches_task": True,
                    "evidence_refs": evidence, "reason": "前后图像显示指定位置新增合成包裹。",
                },
            }
        actions = request["memory"]["actions"]
        heard = sum(bool(obs["speech"]) for obs in request["memory"]["observations"])
        said = sum(action["kind"] == "speak" for action in actions)
        if said <= heard:
            replies = ("您好，请问您有什么事？", "请放在门口的桌子上。", "对，就是这里。谢谢。")
            action = {"kind": "speak", "payload": {"text": replies[min(heard, 2)]}}
        elif heard < 2 and not any(
            action["kind"] == "speak" and action["status"] == "requested" for action in actions
        ):
            action = {"kind": "listen"}
        else:
            return {"presence": "present"}
        return {"presence": "present", "actions": [action]}

    voice = None
    with Store(path) as store:
        with Station(
            store, binding, decide=decide, speech_factory=speech_factory, media_root=media_root,
            sender_factory=sender_factory, sample_interval=.20, ffmpeg=ffmpeg,
        ) as station:
            station.authorize(
                OwnerMessage("synthetic-task", binding.sender_id, binding.chat_id, "p2p",
                             "今天请让快递放在门口的桌子上，放好后把视频发给我。"),
                "synthetic-delivery", capabilities=DELIVERY.capabilities, expires_at=store.clock() + 300,
            )
            scenes = {_scene: _rgb(*_scene) for _scene in ((False, False), (True, False), (False, True))}
            block = pack("<1920i", *(int(500_000_000 * math.sin(i * math.tau / 48))
                                      for i in range(960) for _ in range(2)))
            silence = bytes(len(block))
            origin = time.monotonic()
            for tick in range(1400):
                at = origin + tick * .02
                remaining = at - time.monotonic()
                if remaining > 0:
                    time.sleep(remaining)
                arrived = tick >= 515
                departed = voice.played >= 3 and voice.heard >= 2
                if tick % 3 == 0:
                    station.camera.publish(scenes[(arrived and not departed, departed)], at=at)
                station.microphone.publish(block if voice.listening.is_set() else silence, at=at)
                if deliveries:
                    break
            if len(deliveries) != 1 or voice.played < 3 or voice.heard != 2:
                raise RuntimeError(f"synthetic visit did not complete: {station.status()}")
            delivery, assets = deliveries[0]
            station.pause()
            return {
                "mode": "synthetic", "spoken_turns": voice.played, "visitor_turns": voice.heard,
                "outbox_messages": len(deliveries), "result": delivery.payload["status"],
                "clips": [str(asset.path) for asset in assets],
                "worker_errors": station.status()["worker_errors"],
            }
