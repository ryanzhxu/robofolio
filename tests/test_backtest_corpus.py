"""The backtest must name the corpus vintage it measured against.

There is now more than one vintage, and they disagree: adjusted prices
are retroactively restated on every dividend, so the same symbol on the
same date differs between copies. Measured 2026-12-04 -- KMI's close for
2026-07-13 reads 32.2400 in the v1 corpus and 31.6604 on a fresh fetch,
a 1.80% gap.

So a result that does not record which corpus produced it is not
reproducible, and the hardcoded path that used to be here made every
result unattributable by construction.

Only the corpus wiring is tested. The strategy arithmetic is exercised
by running the thing against real data, not by unit tests over a
research script.
"""

import importlib.util
import os
import unittest
from pathlib import Path
from unittest import mock

MODULE = Path("research/backtest.py")


def load(environment: dict) -> object:
    """Import backtest.py fresh under `environment`.

    Imported by path and re-executed per test because `CORPUS` is
    resolved at import time -- which is the behaviour under test.
    """
    with mock.patch.dict(os.environ, environment, clear=False):
        spec = importlib.util.spec_from_file_location("_bt_under_test", MODULE)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module


class TestCorpusSelection(unittest.TestCase):
    def test_the_default_is_the_v1_corpus_path(self):
        # Unchanged default, so an existing invocation measures the same
        # data it did before this became configurable.
        environment = {k: v for k, v in os.environ.items() if k != "ROBOFOLIO_CORPUS_DIR"}
        with mock.patch.dict(os.environ, environment, clear=True):
            spec = importlib.util.spec_from_file_location("_bt_default", MODULE)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            self.assertEqual(
                module.CORPUS,
                Path.home() / "Developer" / "finance-monorepo" / "backtesting"
                / "cache" / "free_price",
            )

    def test_the_corpus_dir_can_be_overridden(self):
        module = load({"ROBOFOLIO_CORPUS_DIR": "/tmp/some-other-vintage"})
        self.assertEqual(module.CORPUS, Path("/tmp/some-other-vintage"))

    def test_it_honours_the_same_variable_the_contract_test_does(self):
        # Two conventions for "where is the corpus" would be worse than
        # one hardcoded path, because they can disagree silently.
        contract = Path("contract/test_bars_contract.py").read_text()
        self.assertIn("ROBOFOLIO_CORPUS_DIR", contract)
        self.assertIn("ROBOFOLIO_CORPUS_DIR", MODULE.read_text())

    def test_the_corpus_path_is_printed_with_every_run(self):
        # The whole point: a result in a terminal scrollback has to say
        # which vintage produced it, or it cannot be reproduced later.
        source = MODULE.read_text()
        self.assertIn('print(f"  corpus {CORPUS}")', source)
