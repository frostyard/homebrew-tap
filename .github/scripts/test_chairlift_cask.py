"""Guard the ChairLift desktop Exec rewrite without requiring Homebrew or Ruby."""

import re
import unittest
from pathlib import Path

CASK = Path(__file__).resolve().parents[2] / "Casks/chairlift.rb"
PREFIX = "/home/linuxbrew/.linuxbrew"

# Reduced to the group headers and Exec lines from v0.22.0 and v0.23.0.
ENTRY = "[Desktop Entry]\nExec={wrapper}\n"
ACTIONS = (
    "\n[Desktop Action check-for-updates]\nExec={wrapper} --check-updates\n"
    "\n[Desktop Action features]\nExec={wrapper} --features\n"
)
OTHER_COMMAND = "\n[Desktop Action other]\nExec=chairlift-wrapper-other --flag\n"


class ChairliftCaskTests(unittest.TestCase):
    def test_desktop_exec_rewrite_preserves_arguments(self):
        rewrite = re.search(
            r'^\s*inreplace "data/org\.frostyard\.ChairLift\.desktop",\s*'
            r'/([^/\n]+)/,\s*"([^"\n]+)"$',
            CASK.read_text(encoding="utf-8"),
            re.MULTILINE,
        )
        self.assertIsNotNone(rewrite, "missing desktop inreplace rule")
        pattern, replacement = rewrite.groups()
        replacement = replacement.replace("{{HOMEBREW_PREFIX}}", PREFIX)

        cases = (
            ("v0.22.0", ENTRY),
            ("v0.23.0", ENTRY + ACTIONS),
            ("similarly named command", ENTRY + OTHER_COMMAND),
        )
        for name, entry in cases:
            with self.subTest(name=name):
                # Ruby's ^ and $ are line anchors; Python needs MULTILINE.
                actual = re.sub(
                    pattern, lambda _: replacement,
                    entry.format(wrapper="chairlift-wrapper"), flags=re.MULTILINE,
                )
                expected = entry.format(wrapper=f"{PREFIX}/bin/chairlift-wrapper")
                self.assertEqual(actual, expected)
