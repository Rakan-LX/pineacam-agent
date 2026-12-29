"""Compare one synthesized synthetic utterance with one MAP transcription."""

import argparse
import json
from pathlib import Path
import sys
from time import monotonic
import unicodedata


PHRASE = "蓝色方块旁边有五颗星星。"
ERROR_KINDS = {
    "asr_handshake", "asr_incomplete", "asr_protocol", "asr_rejected", "audio_format",
    "busy", "cancelled", "empty_audio", "endpoint", "key_format", "key_permissions",
    "key_required", "key_unavailable", "reference_mismatch", "reference_unavailable",
    "speech_transport", "timeout", "tts_http", "tts_incomplete", "tts_protocol",
    "tts_rejected", "tts_text", "wav_format",
}


def normalize(text):
    return "".join(
        character
        for character in unicodedata.normalize("NFKC", text)
        if not character.isspace() and not unicodedata.category(character).startswith("P")
    )


def pcm16k(audio):
    from native.audio import FRAME_BYTES, pcm

    return b"".join(
        pcm.speech_copy(audio[start:start + FRAME_BYTES].ljust(FRAME_BYTES, b"\0"))
        for start in range(0, len(audio), FRAME_BYTES)
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live-map", action="store_true", help="allow one synthesis and one transcription")
    parser.add_argument("--key-file", type=Path, required=True)
    parser.add_argument("--reference", type=Path)
    parser.add_argument("--busy-path", type=Path)
    args = parser.parse_args(argv)
    if not args.live_map:
        parser.error("the probe requires --live-map")

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from core.models import MAPError
    from native.busy import BUSY_PATH
    from tools.speech import SpeechClient

    started = monotonic()
    phase = "setup"
    error_kind = None
    matches = False
    try:
        speech = SpeechClient(
            args.key_file, reference_path=args.reference, busy_path=args.busy_path or BUSY_PATH
        )
        phase = "synthesis"
        rate, pcm = speech.synthesize(PHRASE)
        if rate != 48_000 or not pcm:
            raise MAPError("wav_format")
        phase = "resample"
        speech_input = pcm16k(pcm)
        phase = "transcription"
        text = speech.transcribe(speech_input)
        matches = normalize(text) == normalize(PHRASE)
        phase = "complete"
    except MAPError as error:
        error_kind = error.kind if error.kind in ERROR_KINDS else "gateway_error"
    except Exception:
        error_kind = "unexpected_error"
    print(json.dumps({
        "matches": matches,
        "phase": phase,
        "error_kind": error_kind,
        "elapsed_ms": round((monotonic() - started) * 1000),
    }))
    return int(not matches)


if __name__ == "__main__":
    raise SystemExit(main())
