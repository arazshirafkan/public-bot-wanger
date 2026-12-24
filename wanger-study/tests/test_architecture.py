"""The bot stands alone, and core/ can be lifted out: it imports nothing of the bot (ADR-S01)."""

from __future__ import annotations

import ast
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src" / "wanger_study"


def imports(path: Path) -> set[str]:
    found: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text("utf-8"))):
        if isinstance(node, ast.Import):
            found |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, f"{path}: use absolute imports"
            found.add(node.module or "")
    return found


def test_core_imports_only_core() -> None:
    files = list((SRC / "core").rglob("*.py"))
    assert files
    for path in files:
        own = {m for m in imports(path) if m.startswith("wanger")}
        assert all(m.startswith("wanger_study.core") for m in own), (path, own)


def test_domain_does_not_know_the_database_or_telegram() -> None:
    for path in (SRC / "domain").glob("*.py"):
        for module in imports(path):
            assert not module.startswith(
                ("wanger_study.db", "wanger_study.services", "sqlalchemy", "httpx")
            ), (path, module)


def test_no_other_bot_is_imported() -> None:
    for path in SRC.rglob("*.py"):
        for module in imports(path):
            assert not module.startswith("wanger_") or module.split(".")[0] == "wanger_study"
