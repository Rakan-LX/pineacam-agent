"""Read declarative L2 packages as bounded data. Nothing here imports skill code."""

import json
import os
from pathlib import Path
import stat

from evolution.notation import translate
from evolution.workflow import MAX_JSON, encode, identifier, inspect_workflow, require, shape, text


def _unique(pairs):
    obj = dict(pairs)
    require(len(obj) == len(pairs), "duplicate workflow key")
    return obj


def _read(path, limit):
    info = path.lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_size <= limit, "invalid skill file")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        require(os.path.samestat(info, os.fstat(stream.fileno())), "skill file changed")
        content = stream.read(limit + 1)
    require(len(content) == info.st_size, "incomplete skill file")
    return content.decode("utf-8")


def read_package(directory):
    path = Path(directory).absolute()
    name = identifier(path.name)
    require(path.resolve() == path and path.is_dir() and not path.is_symlink(), "unsafe skill folder")
    require({p.name for p in path.iterdir()} == {"SKILL.md", "workflow.json"},
            "a skill must contain exactly SKILL.md and workflow.json")
    skill = _read(path / "SKILL.md", 12 * 1024)
    workflow = json.loads(_read(path / "workflow.json", MAX_JSON), object_pairs_hook=_unique)
    return {"level": 2, "name": name, "description": skill, "workflow": workflow}


def check_package(bundle, catalog, scope):
    shape(bundle, ("name", "level", "description", "workflow"))
    require(identifier(bundle["name"]) != "delivery" and bundle["level"] == 2,
            "only new declarative skills can be imported")
    text(bundle["description"], 4096, "skill document")
    encode(bundle)
    used = inspect_workflow(bundle["workflow"], catalog, 2)
    require(used <= scope, "skill exceeds owner scope")
    return used


def package_files(bundle):
    return {"SKILL.md": bundle["description"], "workflow.json": encode(bundle["workflow"])}


def unpack_draft(raw, destination):
    """Split a model's JSON envelope into two data files in an empty, private workspace."""
    require(type(raw) is str and len(raw.encode("utf-8")) <= MAX_JSON, "oversize model reply")
    obj = shape(json.loads(raw, object_pairs_hook=_unique), ("name", "skill", "workflow"))
    name = identifier(obj["name"])
    require(name != "delivery", "reserved factory skill")
    contents = text(obj["skill"], 4096, "skill document").encode("utf-8")
    require(type(obj["workflow"]) is dict, "expected workflow object")
    if "script" in obj["workflow"] or "calls" in obj["workflow"]:
        obj["workflow"] = translate(obj["workflow"])
    workflow = encode(obj["workflow"]).encode("utf-8")
    folder = Path(destination).resolve(strict=True) / name
    folder.mkdir(mode=0o700)
    with (folder / "SKILL.md").open("xb") as stream:
        stream.write(contents)
    with (folder / "workflow.json").open("xb") as stream:
        stream.write(workflow)
    return folder
