"""The schema validators read a pattern's "$" as JSON Schema does.

Python's ``$`` also matches before a final newline; each validator translates
the patterns (``end_anchored``) so that ``^...$`` matches the whole value only.
The copies of the translation (preflight and the platform tool are standard
library only and installed apart; the installer imports the platform tool's)
are kept equal here.
"""

from __future__ import annotations

import importlib
import json
import re
from pathlib import Path
from typing import Any

import pytest

from pinka_installer import answers
from pinka_lockcheck import checks as lockcheck
from pinka_platform import schema as platform_schema
from pinka_preflight import schema_check
from pinka_repo_checks import docs_lint

ROOT = Path(__file__).resolve().parents[3]
COPIES = {
    "preflight": schema_check.end_anchored,
    "platform": platform_schema.end_anchored,
    "lockcheck": lockcheck.end_anchored,
    "docs_lint": docs_lint.end_anchored,
}  # the installer's answers check uses the platform tool's (tested through its Validator)
# (pattern, value, whether it matches: a class as Python's re reads it, "$" as JSON
# Schema does; no schema uses an empty class "[]" or "[^]", where ECMA 262 differs)
CASES = [
    ("^[a-z]+$", "ab", True),
    ("^[a-z]+$", "ab\n", False),
    ("^[a-z][a-z0-9-]{0,39}[a-z0-9]$", "base\n", False),
    ("^/", "/a\n", True),  # anchored at the start only: a prefix
    ("^a$|^b$", "b\n", False),
    ("^[$]$", "$", True),  # "$" in a class is a character
    ("^[$]$", "$\n", False),
    ("^a\\$$", "a$", True),  # an escaped "$" is a character
    ("^a\\$$", "a$\n", False),
    ("^[]$]$", "]", True),  # "]" first in a class is a character
    ("^[^]$]$", "x", True),
    ("^[^]$]$", "x\n", False),
    ("^x\\\\$", "x\\", True),  # an escaped backslash, then the end
    ("^x\\\\$", "x\\\n", False),
]


def schema_patterns() -> set[str]:
    """Every pattern and patternProperties key of the repository's JSON Schemas."""
    found: set[str] = set()

    def walk(node: object) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if key == "pattern" and isinstance(value, str):
                    found.add(value)
                elif key == "patternProperties" and isinstance(value, dict):
                    found.update(value)
                walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    for path in ROOT.rglob("*.schema.json"):
        if not {".venv", "node_modules", "build", ".ansible-collections"} & set(path.parts):
            walk(json.loads(path.read_text(encoding="utf-8")))
    return found


@pytest.mark.parametrize("name", sorted(COPIES))
def test_every_copy_reads_dollar_at_the_end_of_the_value_only(name: str) -> None:
    translate = COPIES[name]
    for pattern, value, matches in CASES:
        assert bool(re.search(translate(pattern), value)) is matches, (pattern, value)


def test_the_copies_are_equal_on_every_schema_pattern() -> None:
    patterns = sorted(schema_patterns() | {p for p, _value, _m in CASES})
    assert len(patterns) > 50
    for pattern in patterns:
        translated = {name: copy(pattern) for name, copy in COPIES.items()}
        assert len(set(translated.values())) == 1, (pattern, translated)
        re.compile(translated["preflight"])


SCHEMA = {
    "type": "object",
    "properties": {"name": {"type": "string", "pattern": "^[a-z]+$"}},
    "patternProperties": {"^x-[a-z]+$": {"type": "string"}},
    "additionalProperties": False,
}


def test_preflight_s_validator() -> None:
    schema = {k: v for k, v in SCHEMA.items() if k != "patternProperties"}
    assert schema_check.validate({"name": "ab"}, schema) == []
    assert schema_check.validate({"name": "ab\n"}, schema) == ["$.name: does not match '^[a-z]+$'"]


def test_the_platform_tool_s_validator() -> None:
    schema = {k: v for k, v in SCHEMA.items() if k != "patternProperties"}
    assert list(platform_schema.errors({"name": "ab"}, schema)) == []
    assert [m for _p, m in platform_schema.errors({"name": "ab\n"}, schema)] == [
        "'ab\\n' does not match ^[a-z]+$"
    ]


@pytest.mark.parametrize(
    ("validator", "name"),
    [
        (lockcheck.Validator, "lockcheck"),
        (docs_lint.Validator, "docs_lint"),
        (answers.Validator, "installer"),
    ],
)
def test_the_jsonschema_validators(validator: type, name: str) -> None:
    def messages(doc: object) -> list[str]:
        return sorted(e.message for e in validator(SCHEMA).iter_errors(doc))

    assert messages({"name": "ab", "x-y": "z"}) == []
    assert messages({"name": "ab\n"}) == ["'ab\\n' does not match '^[a-z]+$'"]
    # A key with a final newline matches no patternProperties key: an extra property.
    assert messages({"x-y\n": "z"}) == ["'x-y\\n' does not match any of the regexes: '^x-[a-z]+$'"]
    # Nor does its subschema apply to it: only the extra property is reported.
    assert messages({"x-y\n": 5}) == ["'x-y\\n' does not match any of the regexes: '^x-[a-z]+$'"]
    plain = {k: v for k, v in SCHEMA.items() if k != "patternProperties"}
    extra = [e.message for e in validator(plain).iter_errors({"x": 1, "y": 2})]
    assert extra == ["Additional properties are not allowed ('x', 'y' were unexpected)"]


def test_lockcheck_s_schema_findings(tmp_path: Path) -> None:
    schema = tmp_path / "schema.json"
    schema.write_text(json.dumps(SCHEMA), encoding="utf-8")
    assert lockcheck.schema_findings({"name": "ab"}, schema) == []
    assert [f.message for f in lockcheck.schema_findings({"name": "ab\n"}, schema)] == [
        "'ab\\n' does not match '^[a-z]+$'"
    ]


def test_the_installer_s_answers_check() -> None:
    data = answers.Answers().to_dict()
    data["images"]["build"] = ["base\n"]
    problems = answers.schema_problems(data)
    assert any("'base\\n' does not match" in p for p in problems), problems


def test_the_docs_lint_checks_front_matter_with_its_validator() -> None:
    schema = docs_lint.load_schema()
    good = {"date": "2026-11-11", "rc": "rc1", "by": "researcher1"}
    for date, refused in (("2026-11-11", False), ("2026-11-11\n", True)):
        issues: list[docs_lint.Issue] = []
        front = {"title": "x", "last_verified": {**good, "date": date}}
        page = docs_lint.Page(Path("docs/x.md"), front, 0, [])
        docs_lint.validate_front_matter(page, schema, issues)
        found = [
            i.message for i in issues if i.code == "FM003" and "last_verified/date" in i.message
        ]
        assert bool(found) is refused, (date, [i.message for i in issues])


def test_no_schema_combines_pattern_properties_with_unevaluated_properties() -> None:
    # The validators read "$" as JSON Schema does in pattern, patternProperties and
    # additionalProperties; jsonschema's unevaluatedProperties matches patternProperties
    # keys with re.search itself, so a schema combining the two would disagree there.
    def walk(node: object, where: str) -> list[str]:
        found: list[str] = []
        if isinstance(node, dict):
            if "patternProperties" in node and "unevaluatedProperties" in node:
                found.append(where)
            for key, value in node.items():
                found += walk(value, f"{where}/{key}")
        elif isinstance(node, list):
            for i, item in enumerate(node):
                found += walk(item, f"{where}/{i}")
        return found

    combined = []
    for path in ROOT.rglob("*.schema.json"):
        if not {".venv", "node_modules", "build", ".ansible-collections"} & set(path.parts):
            combined += walk(json.loads(path.read_text(encoding="utf-8")), str(path))
    assert combined == []


def _sre_parser() -> tuple[Any, Any]:
    """The standard library's own regex parser and its constants (re._parser)."""
    return importlib.import_module("re._constants"), importlib.import_module("re._parser")


def example(pattern: str) -> str:
    """A shortest value that Python's ``re`` matches with the whole pattern.

    Built from the parsed pattern (``re._parser``, the standard library's own
    parser): a literal is itself, a class its first member, a repeat its
    minimum (at least one when the minimum is zero, so a value is not empty
    by luck), a branch its first alternative, a group its content; anchors
    write nothing.
    """
    c, _parser = _sre_parser()

    def first_of(items: list[tuple[Any, Any]]) -> str:
        negate = items and items[0][0] is c.NEGATE
        if negate:
            refused = {chr(v) for op, v in items[1:] if op is c.LITERAL}
            return next(ch for ch in "xa0_" if ch not in refused)
        op, value = items[0]
        if op is c.LITERAL:
            return chr(value)
        if op is c.RANGE:
            return chr(value[0])
        if op is c.CATEGORY:
            return {"CATEGORY_DIGIT": "0", "CATEGORY_SPACE": " "}.get(str(value), "a")
        raise AssertionError((pattern, op))

    def build(parsed: Any) -> str:
        out = []
        for op, value in parsed:
            if op is c.LITERAL:
                out.append(chr(value))
            elif op is c.NOT_LITERAL:
                out.append("x" if chr(value) != "x" else "a")
            elif op is c.ANY:
                out.append("a")
            elif op is c.IN:
                out.append(first_of(value))
            elif op in (c.MAX_REPEAT, c.MIN_REPEAT):
                low, _high, item = value
                out.append(build(item) * max(low, 1))
            elif op is c.SUBPATTERN:
                out.append(build(value[-1]))
            elif op is c.BRANCH:
                out.append(build(value[1][0]))
            elif op is c.CATEGORY:
                out.append(first_of([(op, value)]))
            elif op in (c.AT, c.ASSERT, c.ASSERT_NOT):
                continue  # writes nothing (the value is checked against the pattern)
            else:
                raise AssertionError((pattern, op))
        return "".join(out)

    return build(_parser.parse(pattern))


def end_anchored_patterns() -> list[str]:
    """The schema patterns that end the value in every alternative (``...$``)."""
    c, _parser = _sre_parser()

    def ends(parsed: Any) -> bool:
        items = list(parsed)
        if not items:
            return False
        op, value = items[-1]
        if op is c.AT:
            return value is c.AT_END
        if op is c.BRANCH:
            return all(ends(alternative) for alternative in value[1])
        if op is c.SUBPATTERN:
            return ends(value[-1])
        return False

    return sorted(p for p in schema_patterns() if ends(_parser.parse(p)))


def test_every_schema_pattern_is_end_anchored_or_a_known_prefix() -> None:
    # A pattern that does not end the value on purpose (a prefix rule) is
    # named here; a new one shows up and is decided on.
    prefixes = sorted(schema_patterns() - set(end_anchored_patterns()))
    assert prefixes == sorted(PREFIX_PATTERNS)


# Patterns that check how a value begins, not the whole value: an absolute
# path, a URL's scheme, a model entry still to verify. Where such a
# value reaches a rendered file, the control-character check refuses a final
# newline (or any other control character) in it.
PREFIX_PATTERNS = {"^/", "^https://", "^TODO\\(verify\\)"}


@pytest.mark.parametrize("pattern", end_anchored_patterns())
def test_every_validator_refuses_a_final_newline_on_every_anchored_pattern(pattern: str) -> None:
    value = example(pattern)
    assert re.fullmatch(pattern.removeprefix("^").removesuffix("$"), value) or re.search(
        pattern, value
    ), (pattern, value)
    # preflight's and the platform tool's validators implement only the
    # keywords their schemas use (no patternProperties).
    for good, bad in ((value, value + "\n"),):
        string = {"type": "string", "pattern": pattern}
        keyed = {
            "type": "object",
            "patternProperties": {pattern: {"type": "string"}},
            "additionalProperties": False,
        }
        assert schema_check.validate(good, string) == []
        assert schema_check.validate(bad, string) != []
        assert list(platform_schema.errors(good, string)) == []
        assert list(platform_schema.errors(bad, string)) != []
        for validator in (lockcheck.Validator, docs_lint.Validator, answers.Validator):
            assert list(validator(string).iter_errors(good)) == [], validator
            assert list(validator(string).iter_errors(bad)) != [], validator
            assert list(validator(keyed).iter_errors({good: "x"})) == [], validator
            assert list(validator(keyed).iter_errors({bad: "x"})) != [], validator
