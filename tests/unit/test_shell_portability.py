"""The bash 3.2 guard must behave identically everywhere it runs.

Regression cover for the CI failure where build_app.sh aborted with
"name: unbound variable": macOS bash 3.2 folds a following multi-byte character
into the variable name unless the expansion is braced.
"""
import os
import subprocess
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from tools.check_shell_portability import check_text  # noqa: E402

REPO = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
CHECKER = os.path.join(REPO, "tools", "check_shell_portability.py")
BUILD_SH = os.path.join(REPO, "build_app.sh")


class TestDetection:
    def test_flags_the_exact_bug_that_broke_ci(self):
        bad = 'echo "⬇️  Downloading $name…"'
        assert check_text(bad) == [(1, bad)]

    def test_braced_form_is_accepted(self):
        assert check_text('echo "⬇️  Downloading ${name}…"') == []

    @pytest.mark.parametrize("line", [
        'echo "$name — dash"',            # space delimits the expansion
        'echo "plain $name here"',
        'rm -f "dist/$PROJECT_NAME.dmg"',  # ASCII after the expansion
        'echo "🚀 Building $A v$B (x)"',   # multi-byte, but not after a var
        'cp "$ICON" "$STAGE/.VolumeIcon.icns"',
    ])
    def test_safe_lines_are_not_flagged(self, line):
        assert check_text(line) == []

    def test_comments_are_ignored(self):
        assert check_text('    # explains why "$name…" is wrong') == []

    def test_reports_line_numbers(self):
        text = "ok line\n" * 4 + 'echo "$v…"\n'
        assert check_text(text) == [(5, 'echo "$v…"')]

    def test_multiple_offenders_all_reported(self):
        text = 'echo "$a…"\nfine\necho "$b→"\n'
        assert [n for n, _ in check_text(text)] == [1, 3]


class TestAgainstTheRealScript:
    def test_build_script_is_clean(self):
        with open(BUILD_SH, encoding="utf-8") as f:
            problems = check_text(f.read())
        assert problems == [], f"build_app.sh has unbraced expansions: {problems}"

    def test_cli_passes_on_the_build_script(self):
        r = subprocess.run([sys.executable, CHECKER, BUILD_SH],
                           capture_output=True, text=True, timeout=60)
        assert r.returncode == 0, r.stdout + r.stderr

    def test_cli_fails_on_a_reintroduced_bug(self, tmp_path):
        p = tmp_path / "regress.sh"
        p.write_text('#!/bin/bash\nset -u\nname=x\necho "Downloading $name…"\n',
                     encoding="utf-8")
        r = subprocess.run([sys.executable, CHECKER, str(p)],
                           capture_output=True, text=True, timeout=60)
        assert r.returncode == 1
        assert "::error" in r.stdout
        assert "line=4" in r.stdout


class TestRealBashBehaviour:
    """Prove the underlying hazard is real, using the same bash the release uses."""

    @pytest.mark.skipif(not os.path.exists("/bin/bash"), reason="macOS bash only")
    def test_unbraced_form_breaks_bash_32_in_utf8(self):
        version = subprocess.run(["/bin/bash", "--version"], capture_output=True,
                                 text=True, errors="replace").stdout
        if "version 3.2" not in version:
            pytest.skip("/bin/bash is not the affected 3.2 series")
        env = dict(os.environ, LANG="en_US.UTF-8", LC_ALL="en_US.UTF-8")
        # bash reports the mangled name as raw bytes, which are not valid UTF-8
        r = subprocess.run(["/bin/bash", "-c", 'set -u; n=x; echo "$n…"'],
                           capture_output=True, text=True, errors="replace",
                           env=env, timeout=60)
        assert r.returncode != 0
        assert "unbound variable" in r.stderr

    @pytest.mark.skipif(not os.path.exists("/bin/bash"), reason="macOS bash only")
    def test_braced_form_works_in_both_locales(self):
        for loc in ("en_US.UTF-8", "C"):
            env = dict(os.environ, LANG=loc, LC_ALL=loc)
            r = subprocess.run(["/bin/bash", "-c", 'set -u; n=x; echo "${n}…"'],
                               capture_output=True, text=True, errors="replace",
                               env=env, timeout=60)
            assert r.returncode == 0, f"{loc}: {r.stderr}"
            assert r.stdout.strip().startswith("x")
