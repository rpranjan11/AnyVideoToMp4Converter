"""Flag shell constructs that break on macOS's bash 3.2.

macOS ships bash 3.2.57 (2007) as /bin/bash, and in a UTF-8 locale it folds the
bytes of a following multi-byte character into a variable name: `"$name…"` is
read as the variable `name…`, which is unset and therefore fatal under `set -u`.
The build script died on its first command in CI because of exactly this.

Braces make the boundary explicit — `${name}…` — in every locale and bash
version, so this check fails on any unbraced expansion placed directly before a
non-ASCII character.

Implemented in Python rather than grep on purpose: BSD grep (macOS, and the
GitHub runners) does not interpret `\\x` escapes in bracket expressions, so the
obvious `[^\\x00-\\x7F]` pattern silently matches almost every line there while
working fine under GNU grep. The check must behave identically everywhere.

    python tools/check_shell_portability.py build_app.sh [more.sh ...]
"""
from __future__ import annotations

import re
import sys

# $VAR (unbraced) immediately followed by a non-ASCII character
UNBRACED_BEFORE_MULTIBYTE = re.compile(r"\$[A-Za-z_][A-Za-z0-9_]*[^\x00-\x7F]")


def check_text(text: str) -> list[tuple[int, str]]:
    """Return (line number, line) for each offending line."""
    problems = []
    for lineno, line in enumerate(text.splitlines(), 1):
        if line.lstrip().startswith("#"):
            continue                       # comments are never expanded
        if UNBRACED_BEFORE_MULTIBYTE.search(line):
            problems.append((lineno, line.strip()))
    return problems


def main(paths: list[str]) -> int:
    failed = False
    for path in paths:
        try:
            with open(path, "r", encoding="utf-8") as f:
                text = f.read()
        except OSError as e:
            print(f"cannot read {path}: {e}", file=sys.stderr)
            return 2
        for lineno, line in check_text(text):
            failed = True
            # GitHub Actions renders this as an inline annotation
            print(f"::error file={path},line={lineno}::unbraced expansion before a "
                  f"multi-byte character — use ${{VAR}}: {line}")
        if not failed:
            print(f"{path}: no unbraced expansions before multi-byte characters")
    return 1 if failed else 0


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(2)
    sys.exit(main(sys.argv[1:]))
