"""Opt-in board probe for one real MAP visual request with a synthetic JPEG."""

import argparse
from base64 import b64decode
import json
from pathlib import Path
import sys
from time import monotonic


# Drawn shapes depicting a bench and a box. The image contains no people or text.
JPEG_BASE64 = (
    "/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDAAsHCAoIBwsKCQoMDAsNEBsSEA8PECEYGRQbJyMpKScjJiUsMT81LC47"
    "LyUmNko3O0FDRkdGKjRNUkxEUj9FRkP/2wBDAQwMDBAOECASEiBDLSYtQ0NDQ0NDQ0NDQ0NDQ0NDQ0NDQ0NDQ0ND"
    "Q0NDQ0NDQ0NDQ0NDQ0NDQ0NDQ0NDQ0NDQ0P/wAARCABwAKADASIAAhEBAxEB/8QAGQABAQEBAQEAAAAAAAAAAAAA"
    "AAcFBgQD/8QAORAAAQMCAgcGAggHAAAAAAAAAAECBAMFERYSNVN0krLSBgcTITFRFEEVIlRVk5TR0zZFYYGCg8L/"
    "xAAYAQEBAQEBAAAAAAAAAAAAAAAAAwIBBP/EAB8RAQEBAAIDAQEBAQAAAAAAAAABAhESAxMxURQyIf/aAAwDAQAC"
    "EQMRAD8AqIAMOgAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAB85EmhFYj5F"
    "anSYq4I6o5Gpj7eZ9Dm+8DU1HeG8rjG9dc2tYz21I2Ppe3feET8dv6j6Xt33hE/Hb+pKweX+q/j1/wAs/VXo3GFX"
    "qJTozI9So70ayq1VX+yKekm/Y7+I4n+fI4pB6PF5LvPNefzeOePXEAAVSAAAAAGXfb/Fsfg/FU6z/G0tHw2ouGGG"
    "OOKp7mXn62bCZwN6jxd5v8u/2/8ABxJLW7LwtjEs5qh5+tmwmcDeoZ+tmwmcDeongM96168qHn62bCZwN6hn62bC"
    "ZwN6ieAd6evKh5+tmwmcDeoZ+tmwmcDeongHenryoefrZsJnA3qM3tB2ntl5hsj4TKOjUR+l4LXY4IqYYaae5xwO"
    "XV1OK7MTN5jT0rZ9qmflW/uDStn2qZ+Vb+4ZgJ+vP4r31+t+z3G2Wy5UpfizKvh4/U+Ha3HFFT10/wCp0mfrZsJn"
    "A3qJ4Deb0nET3nvedKHn62bCZwN6jo4khsuLRkU0cjKzGvajvVEVMfMjJXrFqO37tT5UK41b9R8mJmf8e0AFEwAA"
    "c92wsEq+fCfC1KLPB09LxHKmOOjhhgi+xx177MTLLFbIk1Y72OejESm5yriqKvzRPYqRy/ePqOhvLeVxPeZ9Uxq8"
    "yOLslor3qU6PGfSY9rFeq1FVEwRUT5IvubOQbnt4fG7pHdxryvuzuZpQzmcyxre7LxE8yDc9vD43dIyDc9vD43dJ"
    "Qwa6Rj2aTzINz28Pjd0jINz28Pjd0lDA6Q9mk8yDc9vD43dIyDc9vD43dJQwOkPZpPMg3Pbw+N3SMg3Pbw+N3SUM"
    "DpD2aTeX2JuMSLWkVK0RWUWOe5GvdiqImPl9UwYkd0uVRj01aj6z2sarvRFVcPMrN91HcN2qcqkusWvLfvNPmQxr"
    "MlVxq2Xlt5Bue3h8buk7u2x3RLdFj1Far6NFjHK30VURE8j0ApMyfEdauvoADTIAABy/ePqOhvLeVx1By/ePqOhv"
    "LeVxnXxrH+oxO7jXlfdnczShk87uNeV92dzNKGcx8d8n+gAG2AAAAAAAAHivuo7hu1TlUl1i15b95p8yFRvuo7hu"
    "1TlUl1i15b95p8yEt/Yt4/lV4AFUQAAAAAPBe7RQvUVseS+qxjXo9FpqiLiiKnzRfc94OfSXhjWTsxDssp0iNVkP"
    "e5isVKjmqmCqi/JE9jZAEnBbb9AAdAAAAAAAAHylx2y4taPUVyMrMcxyt9URUw8jBidibdElUZFOtLV9F7XtRz24"
    "KqLj5/VOjByyV2Wz4AA64AAD/9k="
)

PRESENCE = ("present", "departed", "uncertain")
MAP_ERROR_KINDS = {
    "busy", "endpoint", "http_status", "key_format", "key_permissions", "key_required",
    "key_unavailable", "model_not_allowed", "rate_limited", "request_format",
    "request_too_large", "response_format", "timeout", "transport",
}
GATE_REASONS = ("departure_without_presence", "current_frame_unavailable")
FRAME_REF = "synthetic-board-probe:scene"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live-map", action="store_true", help="make one real MAP request")
    parser.add_argument("--key-file", required=True, type=Path, help="restricted MAP key file")
    args = parser.parse_args(argv)
    if not args.live_map:
        parser.error("the live request requires --live-map")

    repo_path = str(Path(__file__).resolve().parents[1])
    if repo_path not in sys.path:
        sys.path.insert(0, repo_path)
    from core.models import MAPClient, MAPDecision, MAPError, VISION_MODEL

    jpeg = b64decode(JPEG_BASE64)

    def resolve_frame(_request, role, ref):
        return jpeg if (role, ref) == ("current", FRAME_REF) else None

    started = monotonic()
    presence = None
    error_kind = None
    diagnostics = {}
    try:
        client = MAPClient(key_file=args.key_file, model=VISION_MODEL, timeout=30.0)
        decide = MAPDecision(client, resolve_frame=resolve_frame, diagnostics=diagnostics.update)
        decision = decide({
            "system_prompt": (
                "查看附带的合成画面是否清楚显示有人在场。只返回 JSON 对象，"
                "presence 的值须为 present、departed 或 uncertain 之一。"
                "只有确知上一次在场且本次离开才使用 departed。"
            ),
            "task": {
                "original_text": "观察合成场景中是否有人在场。",
                "permissions": ["observe"],
            },
            "task_revisions": [],
            "session_id": "synthetic-board-probe",
            "event": {"event_id": "synthetic-board-probe:event", "kind": "observation"},
            "frames": {"baseline": None, "previous": None, "current": FRAME_REF},
            "memory": {},
        })
        candidate = decision.get("presence")
        if isinstance(candidate, str) and candidate in PRESENCE:
            presence = candidate
        status = "ok" if presence else "invalid_presence"
    except MAPError as error:
        status = "request_failed"
        error_kind = error.kind if error.kind in MAP_ERROR_KINDS else "gateway_error"
    except Exception:
        status = "request_failed"
        error_kind = "unexpected_error"

    raw = diagnostics.get("raw_presence")
    raw_presence = raw if raw in PRESENCE else None
    reason = diagnostics.get("reason")
    print(json.dumps({
        "status": status,
        "raw_presence": raw_presence,
        "model_scene_consistent": raw_presence == "uncertain" if raw_presence else None,
        "presence": presence,
        "gate_reason": reason if reason in GATE_REASONS else None,
        "scene_consistent": presence == "uncertain" if presence else None,
        "error_kind": error_kind,
        "model": VISION_MODEL,
        "elapsed_ms": round((monotonic() - started) * 1000),
    }))
    return 0 if status == "ok" and raw_presence == presence == "uncertain" else 1


if __name__ == "__main__":
    sys.exit(main())
