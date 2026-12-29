"""Inspect the skill layout in a cold factory checkout."""

from pathlib import Path
import unittest


class FactoryLayoutTest(unittest.TestCase):
    def test_only_delivery_is_installed_in_the_factory_tree(self):
        skills = Path(__file__).resolve().parents[1] / "skills"
        skill_dirs = {
            entry.name
            for entry in skills.iterdir()
            if entry.is_dir() and entry.name != "__pycache__"
        }
        self.assertEqual(skill_dirs, {"delivery"})
        manifests = {
            manifest.relative_to(skills).as_posix()
            for manifest in skills.rglob("SKILL.md")
        }
        self.assertEqual(manifests, {"delivery/SKILL.md"})


if __name__ == "__main__":
    unittest.main()
