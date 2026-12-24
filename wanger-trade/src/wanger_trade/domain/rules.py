"""Editorial rules as data (``config/rules.yaml``) with an exact meaning. Pure; never ``eval``.

Grammar (case-insensitive keywords)::

    expr   := term ("or" term)*
    term   := factor ("and" factor)*
    factor := "not" factor | "(" expr ")" | cmp
    cmp    := FIELD OP VALUE
    OP     := == | != | < | <= | > | >= | in | not in
    VALUE  := number | true | false | null | 'text' | "text" | bare_word | [v, v, …]

A missing field is null (every comparison but ``!=`` and ``not in`` is false). ``assets`` is a
list: ``assets == BTC`` and ``assets in [BTC, ETH]`` mean "one of them is".

Actions (``then``): ``human_review: true`` (the owner's card), ``priority: critical | high |
normal | low`` (queue order), ``breaking: true | false`` (its time and the hourly cap still
count). A rule makes the bot stricter or reorders it. No rule can publish what a safety check
sends to a human: that is decided first.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

FIELDS = frozenset(
    {
        "event_type",
        "market",
        "assets",
        "source",
        "source_type",
        "language",
        "confidence",
        "importance",
        "independent_sources",
        "official",
        "official_confirmation",
        "story_role",
    }
)
ACTIONS = frozenset({"human_review", "priority", "breaking"})
PRIORITIES = {"critical": 500, "high": 150, "normal": 0, "low": -200}

_TOKEN = re.compile(
    r"""\s*(?:
        (?P<num>-?\d+(?:\.\d+)?)
      | (?P<str>'[^']*'|"[^"]*")
      | (?P<op>==|!=|<=|>=|<|>|\(|\)|\[|\]|,)
      | (?P<word>[A-Za-z_][A-Za-z0-9_.\-]*)
    )""",
    re.VERBOSE,
)


class RuleError(ValueError):
    pass


def tokenize(text: str) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    pos = 0
    text = text.strip()
    while pos < len(text):
        m = _TOKEN.match(text, pos)
        if m is None or m.end() == pos:
            raise RuleError(f"cannot read {text[pos : pos + 20]!r}")
        kind = m.lastgroup or ""
        out.append((kind, m.group(kind)))
        pos = m.end()
        while pos < len(text) and text[pos].isspace():
            pos += 1
    return out


# AST: ("or", [..]) | ("and", [..]) | ("not", node) | ("cmp", field, op, value)
Node = tuple[Any, ...]


class _Parser:
    def __init__(self, tokens: list[tuple[str, str]]) -> None:
        self.t = tokens
        self.i = 0

    def peek(self) -> tuple[str, str] | None:
        return self.t[self.i] if self.i < len(self.t) else None

    def word(self, value: str) -> bool:
        tok = self.peek()
        if tok is not None and tok[0] == "word" and tok[1].lower() == value:
            self.i += 1
            return True
        return False

    def op(self, value: str) -> bool:
        tok = self.peek()
        if tok is not None and tok[0] == "op" and tok[1] == value:
            self.i += 1
            return True
        return False

    def expr(self) -> Node:
        parts = [self.term()]
        while self.word("or"):
            parts.append(self.term())
        return parts[0] if len(parts) == 1 else ("or", parts)

    def term(self) -> Node:
        parts = [self.factor()]
        while self.word("and"):
            parts.append(self.factor())
        return parts[0] if len(parts) == 1 else ("and", parts)

    def factor(self) -> Node:
        if self.word("not"):
            return ("not", self.factor())
        if self.op("("):
            node = self.expr()
            if not self.op(")"):
                raise RuleError("missing )")
            return node
        return self.cmp()

    def cmp(self) -> Node:
        tok = self.peek()
        if tok is None or tok[0] != "word":
            raise RuleError("a field name was expected")
        name = tok[1].lower()
        if name not in FIELDS:
            raise RuleError(f"unknown field {tok[1]!r}")
        self.i += 1
        if self.word("in"):
            op = "in"
        elif self.word("not"):
            if not self.word("in"):
                raise RuleError("'not' must be followed by 'in' here")
            op = "not in"
        else:
            t = self.peek()
            if t is None or t[0] != "op" or t[1] not in ("==", "!=", "<", "<=", ">", ">="):
                raise RuleError(f"an operator was expected after {name}")
            self.i += 1
            op = t[1]
        value = self.value(list_ok=op in ("in", "not in"))
        return ("cmp", name, op, value)

    def value(self, list_ok: bool = False) -> Any:
        if list_ok and self.op("["):
            items = []
            while not self.op("]"):
                items.append(self.value())
                self.op(",")
                if self.peek() is None:
                    raise RuleError("missing ]")
            return items
        tok = self.peek()
        if tok is None:
            raise RuleError("a value was expected")
        self.i += 1
        kind, text = tok
        if kind == "num":
            return float(text) if "." in text else int(text)
        if kind == "str":
            return text[1:-1]
        if kind == "word":
            low = text.lower()
            return {"true": True, "false": False, "null": None, "none": None}.get(low, text)
        raise RuleError(f"unexpected {text!r}")


def parse(text: str) -> Node:
    parser = _Parser(tokenize(text))
    node = parser.expr()
    if parser.peek() is not None:
        raise RuleError(f"unexpected {parser.peek()[1]!r}")  # type: ignore[index]
    return node


def _compare(left: Any, op: str, right: Any) -> bool:
    if isinstance(left, (list, tuple)):  # a list field: one member is enough
        if op in ("!=", "not in"):
            return all(_compare(item, op, right) for item in left)
        return any(_compare(item, op, right) for item in left)
    if op == "in":
        return left in right
    if op == "not in":
        return left not in right
    if op == "==":
        return bool(left == right)
    if op == "!=":
        return bool(left != right)
    if left is None or right is None:
        return False
    try:
        if op == "<":
            return bool(left < right)
        if op == "<=":
            return bool(left <= right)
        if op == ">":
            return bool(left > right)
        return bool(left >= right)
    except TypeError:
        return False


def evaluate(node: Node, facts: Mapping[str, Any]) -> bool:
    kind = node[0]
    if kind == "or":
        return any(evaluate(n, facts) for n in node[1])
    if kind == "and":
        return all(evaluate(n, facts) for n in node[1])
    if kind == "not":
        return not evaluate(node[1], facts)
    _, name, op, value = node
    return _compare(facts.get(name), op, value)


@dataclass(frozen=True, slots=True)
class Rule:
    name: str
    when: str
    then: Mapping[str, Any]
    node: Node


def compile_rule(name: str, when: str, then: Mapping[str, Any]) -> Rule:
    unknown = set(then) - ACTIONS
    if unknown:
        raise RuleError(f"rule {name!r}: unknown action(s) {sorted(unknown)}")
    if "priority" in then and then["priority"] not in PRIORITIES:
        raise RuleError(f"rule {name!r}: priority must be one of {sorted(PRIORITIES)}")
    for key in ("human_review", "breaking"):
        if key in then and not isinstance(then[key], bool):
            raise RuleError(f"rule {name!r}: {key} must be true or false")
    if not then:
        raise RuleError(f"rule {name!r}: no action")
    try:
        node = parse(when)
    except RuleError as exc:
        raise RuleError(f"rule {name!r}: {exc}") from exc
    return Rule(name, when, dict(then), node)


def literals(node: Node, field_name: str) -> list[Any]:
    """Every value a rule compares this field with (to find a misspelled one in the config)."""
    if node[0] in ("or", "and"):
        return [v for child in node[1] for v in literals(child, field_name)]
    if node[0] == "not":
        return literals(node[1], field_name)
    _, name, _, value = node
    if name != field_name:
        return []
    return value if isinstance(value, list) else [value]


@dataclass(slots=True)
class Outcome:
    """What the matching rules decided (later rules win for the same action)."""

    matched: list[str] = field(default_factory=list)
    human_review: str | None = None  # the name of the rule that wants it
    priority: int = 0
    breaking: bool | None = None


def apply(rules: Sequence[Rule], facts: Mapping[str, Any]) -> Outcome:
    out = Outcome()
    for rule in rules:
        if not evaluate(rule.node, facts):
            continue
        out.matched.append(rule.name)
        if rule.then.get("human_review"):
            out.human_review = out.human_review or rule.name
        if "priority" in rule.then:
            out.priority = PRIORITIES[rule.then["priority"]]
        if "breaking" in rule.then:
            out.breaking = bool(rule.then["breaking"])
    return out
