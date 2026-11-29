"""Control characters in values that reach rendered files: one rule for every value.

Every string of a structure (mapping keys included) is refused when it holds
a C0 control character (U+0000-U+001F), DEL (U+007F) or a C1 control
character (U+0080-U+009F), whatever field it belongs to, so a field added
later is covered without anyone remembering to. A field that must carry such
characters is named in ``exempt`` with its own check. A problem names the
path and the character's code point, never the value (it can be a secret).

The installer uses this copy (it imports the platform tool, as for the
schema patterns); the same function lives in
``preflight/pinka_preflight/controlchars.py`` (standard library only,
installed apart) and ``ansible/action_plugins/pinka_input_check.py``; a test
holds the three to the same behaviour.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Mapping
from typing import Any

CONTROL = re.compile("[\x00-\x1f\x7f-\x9f]")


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
