"""Refuse a control character in any value the play gets, before anything is rendered.

The first task of every play that renders files runs this check on the
controller: it walks every variable of the host as Ansible holds it before
templating (host_vars, group_vars, the vault, bootstrap's extra variables),
leaving out only Ansible's own variables (facts, magic and connection
variables), and refuses every string, keys included, that holds a C0 or C1
control character or DEL. A variable added later is covered without anyone
remembering to. A value that must carry such characters is named in
``EXEMPT`` with its reason and its own check. Problems name the path and the
character's code point, never the value (it can be a secret).

Each variable is checked as Ansible renders it: its templates rendered
(lookups, filters, facts and other variables included), the vault decrypted,
nested values too, so what a role would write is what is checked; a raw byte
0x80-0x9F of a file that is not UTF-8 counts as the C1 character it is
written as. A variable that cannot be rendered when the play starts (it
reads a value a later task sets, or its template fails) cannot be checked
and is refused. ``template_problems`` checks what a template writes itself
(its literal text and string literals, as Ansible's lexer reads them; the
whitespace between delimiters is syntax): the repository's own data files,
whose templates read the play's later facts, are checked so by a test.

With ``name`` and ``value``, it checks that value instead, under that name:
a file a role reads (``models.lock.yml``) or the lines of a researcher's key
file, whose newlines separate its keys (the key file's own check).

The walk is the one of ``preflight/pinka_preflight/controlchars.py`` and
``tools/platform/pinka_platform/controlchars.py``; a test holds the three to the
same behaviour.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Iterator, Mapping
from typing import Any

import jinja2
import jinja2.lexer
from ansible.parsing.vault import EncryptedString
from ansible.plugins.action import ActionBase

CONTROL = re.compile("[\x00-\x1f\x7f-\x9f]")

# Paths (``variable/key/...``) whose values may carry control characters,
# each with its reason and the check that takes this one's place. None today:
# no value the play renders needs a newline (the SSH public keys come from
# files named by keys_file, not from a variable).
EXEMPT: tuple[str, ...] = ()

# Ansible's own variables, not values the play is given: every name that
# starts with ansible_ (facts, connection and play variables) and these
# magic variables (ansible.vars.manager and the inventory's host variables;
# a test compares them with what ansible-core sets; the executor adds _task,
# the running task).
ANSIBLE_OWN = frozenset(
    {
        "_task",
        "environment",
        "group_names",
        "groups",
        "hostvars",
        "inventory_dir",
        "inventory_file",
        "inventory_hostname",
        "inventory_hostname_short",
        "omit",
        "play_hosts",
        "playbook_dir",
        "role_name",
        "role_names",
        "role_path",
        "role_uuid",
        "vars",
    }
)


TEMPLATE = re.compile(r"\{\{|\{%|\{#")


class _Lexer(jinja2.lexer.Lexer):
    """Jinja's lexer as Ansible runs it on a variable's template.

    Ansible keeps a backslash in a string literal inside ``{{ }}`` as written
    (its AnsibleLexer doubles it before Jinja decodes escapes), and decodes
    escapes in one inside ``{% %}``.
    """

    def tokeniter(self, *args: Any, **kwargs: Any) -> Iterator[tuple[int, str, str]]:  # noqa: ANN401 - Jinja's own signature
        in_variable = False
        for lineno, kind, raw in super().tokeniter(*args, **kwargs):
            if kind == jinja2.lexer.TOKEN_VARIABLE_BEGIN:
                in_variable = True
            elif kind == jinja2.lexer.TOKEN_VARIABLE_END:
                in_variable = False
            elif in_variable and kind == jinja2.lexer.TOKEN_STRING:
                raw = raw.replace("\\", "\\\\")  # noqa: PLW2901 - as Ansible does
            yield lineno, kind, raw


class _Environment(jinja2.Environment):
    @property
    def lexer(self) -> _Lexer:
        return _Lexer(self)


# As Ansible templates a variable: a block tag's newline is trimmed (Ansible's
# trim_blocks); a trailing newline is kept (Ansible puts it back).
_JINJA = _Environment(autoescape=False, trim_blocks=True, keep_trailing_newline=True)
_WRITTEN = frozenset({"data", "string"})


def written(text: str) -> str | None:
    """What a template writes itself: its literal text and string literals.

    Args:
        text: A variable's string as Ansible holds it before templating.

    Returns:
        Its literal text and its string literals (escapes decoded), joined;
        None when ``text`` is no template or does not parse (then it is
        checked as it stands).
    """
    if not TEMPLATE.search(text):
        return None
    try:
        _JINJA.parse(text)
        tokens = list(_JINJA.lexer.tokenize(text))
    except jinja2.TemplateSyntaxError:
        return None
    return "".join(str(token.value) for token in tokens if token.type in _WRITTEN)


def template_problems(variables: Mapping[str, Any], exempt: Collection[str] = ()) -> list[str]:
    """``problems`` of the given variables, each template checked by what it writes.

    Args:
        variables: What ``given`` returns.
        exempt: Paths whose values are not checked here.

    Returns:
        One ``path: ...`` per string that holds a control character; for a
        template, the position is the one in what it writes.
    """
    templates: set[str] = set()
    found = problems(_writes(variables, "", templates), exempt=exempt)
    marked = []
    for line in found:
        path = line.split(": holds a control character", 1)[0]
        marked.append(
            re.sub(r" at [0-9]+\)$", " in its template's text or string literals)", line)
            if path in templates
            else line
        )
    return marked


def _writes(value: Any, where: str, templates: set[str]) -> Any:  # noqa: ANN401 - any variable's value
    if isinstance(value, Mapping):
        return {
            key: _writes(item, f"{where}/{key}" if where else str(key), templates)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [
            _writes(item, f"{where}/{index}" if where else str(index), templates)
            for index, item in enumerate(value)
        ]
    if isinstance(value, str):
        text = written(value)
        if text is not None:
            templates.add(where or "(top)")
            return text
    return value


def given(task_vars: Mapping[str, Any]) -> dict[str, Any]:
    """The variables the play is given: all but Ansible's own.

    Args:
        task_vars: The host's variables as the action gets them.

    Returns:
        Name to value, inline vault values decrypted.
    """
    return {
        str(name): _plain(value)
        for name, value in task_vars.items()
        if not str(name).startswith("ansible_") and str(name) not in ANSIBLE_OWN
    }


# Ansible reads a file that is not UTF-8 with surrogateescape: a raw byte
# 0x80-0x9F becomes U+DC80-U+DC9F and is written back as that byte, a C1
# control character. The check reads each such surrogate as the C1 character
# it stands for.
_C1_BYTES = {0xDC00 + byte: byte for byte in range(0x80, 0xA0)}


def as_written(text: str) -> str:
    """A string as its bytes would be written: surrogate-escaped C1 bytes as C1.

    Args:
        text: A string Ansible holds.

    Returns:
        The string, each U+DC80-U+DC9F replaced by U+0080-U+009F.
    """
    return text.translate(_C1_BYTES)


def _plain(value: Any) -> Any:  # noqa: ANN401 - any variable's value
    if isinstance(value, EncryptedString):
        return as_written(str(value))
    if isinstance(value, Mapping):
        return {_plain(key): _plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    if isinstance(value, str):
        return as_written(value)
    return value


def problems(value: Any, where: str = "", exempt: Collection[str] = ()) -> list[str]:  # noqa: ANN401 - any loaded value
    """Every string in a value (keys included) that holds a control character.

    Args:
        value: A loaded structure (mappings, lists, strings, scalars).
        where: The path of ``value`` itself ("" at the top).
        exempt: Paths whose values are not checked here (each has its own check).

    Returns:
        One ``path: ...`` per string that holds one, in the structure's order.
    """
    found: list[str] = []
    _walk(value, where, frozenset(exempt), found)
    return found


def _walk(value: Any, where: str, exempt: frozenset[str], found: list[str]) -> None:  # noqa: ANN401 - any loaded value
    if where in exempt:
        return
    if isinstance(value, Mapping):
        for key, item in value.items():
            text = str(key)
            path = f"{where}/{text}" if where else text
            bad = CONTROL.search(text)
            if bad:
                shown = f"{where}/" if where else ""
                found.append(
                    f"{shown}(a key): holds a control character "
                    f"(U+{ord(bad.group()):04X} at {bad.start()})"
                )
                continue
            _walk(item, path, exempt, found)
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            _walk(item, f"{where}/{index}" if where else str(index), exempt, found)
    elif isinstance(value, str):
        bad = CONTROL.search(value)
        if bad:
            found.append(
                f"{where or '(top)'}: holds a control character "
                f"(U+{ord(bad.group()):04X} at {bad.start()})"
            )


def rendered(value: Any) -> Any:  # noqa: ANN401 - any rendered value
    """A rendered value as plain data: every nested value rendered.

    Ansible renders containers lazily; walking them here renders each
    element. Bytes are read as UTF-8 (undecodable bytes kept as surrogates),
    any other scalar but None, booleans and numbers as its text; a raw C1
    byte (a surrogate) as the C1 character it is written as (``as_written``).

    Args:
        value: What Ansible's templar returned.

    Returns:
        Mappings, lists, strings and scalars.
    """
    if isinstance(value, Mapping):
        return {rendered(key): rendered(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [rendered(item) for item in value]
    if isinstance(value, (bytes, bytearray)):
        return as_written(bytes(value).decode("utf-8", "surrogateescape"))
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return as_written(str(value))


class ActionModule(ActionBase):  # type: ignore[misc] # ansible ships no type hints
    """Fail the play when a given value holds a control character."""

    TRANSFERS_FILES = False
    _requires_connection = False

    def _rendered(self, task_vars: Mapping[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
        """The given variables rendered, and those that cannot be rendered yet.

        Args:
            task_vars: The host's variables.

        Returns:
            Name to rendered value; name to the value as given (not rendered).
        """
        done: dict[str, Any] = {}
        pending: dict[str, Any] = {}
        for name, value in given(task_vars).items():
            shown = as_written(name)  # a name, too, as its bytes are written
            try:
                done[shown] = rendered(self._templar.template(task_vars[name]))
            except Exception:  # any template error: it cannot be checked now
                pending[shown] = value
        return done, pending

    def run(
        self, tmp: str | None = None, task_vars: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Check every given variable.

        Args:
            tmp: Unused (Ansible's interface).
            task_vars: The host's variables.

        Returns:
            Ansible's result: failed with every problem, or the count checked.
        """
        result: dict[str, Any] = dict(super().run(tmp, task_vars))
        args = self._task.args
        if "value" in args:
            name = str(args.get("name") or "value")
            found = problems(_plain(args["value"]), name)
            checked = name
        else:
            variables, pending = self._rendered(task_vars or {})
            found = problems(variables, exempt=EXEMPT)
            found += template_problems(pending, exempt=EXEMPT)
            # What cannot be rendered now cannot be checked: refused (none of
            # the repository's own variables is such; a value the play sets
            # later is no input).
            found += [
                f"{name}: cannot be rendered when the play starts (it reads a value set "
                "later or fails), so it cannot be checked"
                for name in sorted(pending)
                if name not in EXEMPT
            ]
            checked = f"{len(variables) + len(pending)} variables"
        result["changed"] = False
        if found:
            result["failed"] = True
            result["problems"] = found
            result["msg"] = (
                "values the play would render hold control characters (C0, C1 or DEL), "
                "refused before anything changes: " + "; ".join(found)
            )
        else:
            result["msg"] = f"{checked}: no control character"
        return result
