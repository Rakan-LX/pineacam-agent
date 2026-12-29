"""The boot registry and loader for trusted factory code."""

from dataclasses import dataclass
import json

from core.storage import json_value


@dataclass(frozen=True, slots=True)
class Skill:
    name: str
    version: str
    capabilities: frozenset[str]


DELIVERY = Skill(
    "delivery", "1", frozenset({"observe", "listen", "speak", "record", "notify"})
)


def seed_factory(db):
    db.execute(
        "INSERT OR IGNORE INTO skills VALUES (?, ?, ?)",
        (DELIVERY.name, DELIVERY.version, json_value(sorted(DELIVERY.capabilities))),
    )


class SkillRegistry:
    def __init__(self, store):
        self.store = store
        with store.transaction() as db:
            seed_factory(db)

    def active(self):
        with self.store.transaction() as db:
            rows = db.execute("SELECT * FROM skills ORDER BY name").fetchall()
        return tuple(
            Skill(row["name"], row["version"], frozenset(json.loads(row["capabilities"])))
            for row in rows
        )

    def get(self, name):
        return next((skill for skill in self.active() if skill.name == name), None)

    def load(self, name, factory, **kwargs):
        skill = self.get(name)
        if skill is None:
            raise KeyError(name)
        return factory(**kwargs)
