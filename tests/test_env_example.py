"""Tests that `deploy/env.arm.example` and `runner/config.py` stay in sync.

The per-arm environment file is where an operator will copy a variable
name from onto a box. A misspelled or renamed name there is invisible at
the shell level -- `load_config` just falls back to its default, and the
arm trades with the wrong allocation or, worse, the wrong
`ROBOFOLIO_DB_PATH`, with nothing in the log to say so. This is the one
check that actually catches that: every `ROBOFOLIO_*` name set in the
example must be one `load_config` reads.
"""

import inspect
import re
import unittest
from pathlib import Path

from runner.config import load_config

ENV_ARM_EXAMPLE = Path(__file__).resolve().parent.parent / "deploy" / "env.arm.example"

VAR_RE = re.compile(r"ROBOFOLIO_[A-Z0-9_]+")


def example_variables() -> set[str]:
    """Names assigned (not merely mentioned in a comment) in the example."""
    names = set()
    for line in ENV_ARM_EXAMPLE.read_text().splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        name = stripped.split("=", 1)[0]
        if VAR_RE.fullmatch(name):
            names.add(name)
    return names


def config_variables() -> set[str]:
    """Every `ROBOFOLIO_*` name `load_config` actually reads from `env`."""
    return set(VAR_RE.findall(inspect.getsource(load_config)))


class TestEnvArmExample(unittest.TestCase):
    def test_the_example_is_not_vacuous(self):
        # Guards the regex itself: if it matched nothing, the real test
        # below would pass for the wrong reason.
        self.assertTrue(example_variables())

    def test_every_example_variable_is_read_by_load_config(self):
        unread = example_variables() - config_variables()
        self.assertEqual(
            unread,
            set(),
            f"deploy/env.arm.example sets {unread}, which load_config never "
            "reads -- an operator copying this onto a box would silently "
            "fall back to a default instead",
        )
