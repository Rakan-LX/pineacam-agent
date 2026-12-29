"""Offline replay for the board-generated L2 skill `door_weather_report`.

Zero credentials, zero network calls, zero hardware required.
Run from the repository root:
    python -B docs/demos/l2-door-weather/replay.py
"""

from datetime import datetime
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from zoneinfo import ZoneInfo

DEMO_DIR = Path(__file__).resolve().parent
REPO_ROOT = DEMO_DIR.parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core.loader import SkillRegistry
from core.scheduler import ActionResult, Scheduler
from core.storage import Store
from evolution.packages import check_package, read_package
from tools.city_forecast import unavailable
from tools.skill_site import SkillSite


def main():
    skill_dir = DEMO_DIR / "door_weather_report"
    bundle = read_package(skill_dir)
    profile = {
        "event_window": {"start": "00:00", "end": "23:59", "timezone": "Asia/Shanghai"},
        "public_city": {"name": "南京", "latitude": 32.06, "longitude": 118.80},
    }
    clock = datetime(2026, 12, 28, 23, 5, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp

    with TemporaryDirectory() as tmp:
        with Store(Path(tmp) / "replay.db", clock=clock) as store:
            scheduler = Scheduler(store, SkillRegistry(store))
            site = SkillSite(
                scheduler,
                profile,
                speak=lambda _req: ActionResult("completed", {"accepted": True}),
            )
            scope = frozenset({"contact_entry", "city_weather", "speak", "calculate"})
            used = check_package(bundle, site.catalog, scope)
            primary_label, primary_speech = site.verify(bundle["workflow"], used)

            print(f"[OK] Skill package verified: {bundle['name']} (level={bundle['level']})")
            print(f"[OK] Description: {bundle['description'].strip()}")
            print(f"[OK] Capabilities: {', '.join(sorted(used))}")
            print(f"[OK] Window: {bundle['workflow'].get('window')} | once_per_day={bundle['workflow'].get('once_per_day')}")
            print(f"[OK] Primary preview ({primary_label}): {primary_speech[0]}")

            scenarios = [
                ("有雨（默认样本）", None),
                ("阵雨降温", dict(ok=True, sky="阵雨", low=-3, high=10, rain=True, rain_time="19点左右")),
                ("晴天无雨", dict(ok=True, sky="晴", low=0, high=9, rain=False, rain_time=None)),
                ("天气不可用", unavailable()),
            ]
            print("\n--- Offline Scenario Replay ---")
            for title, sample in scenarios:
                label, speech = site.preview(bundle["workflow"], city_sample=sample)
                assert len(speech) == 1, f"expected 1 spoken line, got {speech}"
                print(f"  [{title}] ({label}) -> {speech[0]}")

    print("\nALL L2 OFFLINE REPLAY CHECKS PASSED.")


if __name__ == "__main__":
    main()
