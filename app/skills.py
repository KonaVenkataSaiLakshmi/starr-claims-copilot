"""Skill registry for the officer assistant.

A skill is one small function that answers one kind of question about a claim (or about the queue) FROM DATA ALREADY IN
THE SYSTEM. Adding a capability = dropping a file into `skills/` (or setting SKILLS_DIR); nothing else changes:

    from app.skills import skill, SkillResult

    @skill("my_skill", "one line shown in 'what can you do'", [r"\\bregex\\b"], scope="claim")
    def my_skill(sc):
        r = sc.report(sc.claim_id)              # loads that ONE claim's evidence pack, lazily
        return SkillResult("answer text built from r", sources=[{"type": "page", "claim": sc.claim_id, "page": 1}])

Rules a skill must follow (the assistant relies on them to stay safe and cheap):
  * read only through `sc` (report / row / live): that records exactly what was retrieved, and every claim a skill
    touches is written to the audit log with the officer's name;
  * state only values found in that data; never compute money (call the rules engine through the report instead);
  * return sources for every number so the UI can link them.
"""
from __future__ import annotations

import importlib.util
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

log = logging.getLogger("starr.skills")


@dataclass
class SkillResult:
    answer: str
    sources: list[dict] = field(default_factory=list)
    followups: list[str] = field(default_factory=list)
    data: dict | None = None                                  # optional structured payload for richer UI cards


@dataclass
class Skill:
    name: str
    description: str
    patterns: list[re.Pattern]
    scope: str                                                # "claim" needs a focused claim; "global" does not
    handler: Callable
    priority: int = 50                                        # lower runs first


REGISTRY: dict[str, Skill] = {}


def skill(name: str, description: str, patterns: list[str], scope: str = "claim", priority: int = 50):
    def deco(fn):
        REGISTRY[name] = Skill(name, description, [re.compile(p, re.I) for p in patterns], scope, fn, priority)
        return fn
    return deco


def choose(text: str) -> Skill | None:
    for s in sorted(REGISTRY.values(), key=lambda s: s.priority):
        if any(p.search(text) for p in s.patterns):
            return s
    return None


def load_dir(path: Path | str | None) -> list[str]:
    """Import every *.py in a directory (operator-supplied, trusted code: it runs with the app's privileges)."""
    loaded: list[str] = []
    p = Path(path) if path else None
    if not p or not p.is_dir():
        return loaded
    for f in sorted(p.glob("*.py")):
        if f.name.startswith("_"):
            continue
        try:
            spec = importlib.util.spec_from_file_location(f"starr_skill_{f.stem}", f)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            loaded.append(f.stem)
        except Exception:
            log.exception("skill file %s failed to load; skipped", f)
    return loaded
