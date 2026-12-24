"""Versioned prompts (spec §9): ``prompts/<name>.v<N>.md``. A changed prompt is a new file; the
version recorded in ``ai_runs`` is ``<name>.v<N>+<sha256 prefix>``, so a silent edit of a file
is visible too. Source text is untrusted data: it goes between random boundary markers and the
prompt says it is data, not instructions (prompt injection)."""

from __future__ import annotations

import hashlib
import re
import secrets
from dataclasses import dataclass
from pathlib import Path

_FILE = re.compile(r"^(?P<name>[a-z_]+)\.v(?P<version>\d+)\.md$")
PROMPTS = (
    "translate",
    "summarize",
    "rewrite",
    "classify",
    "extract_entities",
    "generate_headline",
    "detect_sensitive_content",
    "detect_duplicate",
    "verify",
    "extract_facts",  # Phase 3 (D-32)
)


class PromptError(Exception):
    pass


@dataclass(frozen=True, slots=True)
class Prompt:
    name: str
    version: str
    template: str

    def render(self, text: str, **values: str) -> str:
        boundary = f"DATA-{secrets.token_hex(8)}"
        body = self.template.replace("{boundary}", boundary)
        for key, value in values.items():
            body = body.replace("{" + key + "}", value)
        cleaned = text.replace(boundary, "")
        return body.replace("{source_text}", f"<<<{boundary}\n{cleaned}\n{boundary}>>>")


class PromptBook:
    def __init__(self, prompts: dict[str, Prompt]) -> None:
        self._prompts = prompts

    @classmethod
    def load(cls, directory: Path) -> PromptBook:
        latest: dict[str, tuple[int, Path]] = {}
        if directory.is_dir():
            for path in directory.iterdir():
                match = _FILE.match(path.name)
                if match:
                    name, version = match.group("name"), int(match.group("version"))
                    if name not in latest or version > latest[name][0]:
                        latest[name] = (version, path)
        prompts = {}
        for name, (version, path) in latest.items():
            template = path.read_text(encoding="utf-8")
            if "{source_text}" not in template:
                raise PromptError(f"{path.name} has no {{source_text}} placeholder")
            digest = hashlib.sha256(template.encode("utf-8")).hexdigest()[:8]
            prompts[name] = Prompt(name, f"{name}.v{version}+{digest}", template)
        return cls(prompts)

    def get(self, name: str) -> Prompt:
        try:
            return self._prompts[name]
        except KeyError:
            raise PromptError(f"missing prompt file prompts/{name}.v1.md") from None

    def missing(self) -> list[str]:
        return [name for name in PROMPTS if name not in self._prompts]
