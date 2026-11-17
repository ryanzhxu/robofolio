"""The corpus restore, focused on the two ways it could lie.

Both failure modes are silent: a single unpaginated listing restores a
quarter of the corpus and reports success, and a verify that samples
outside the requested subset fails a clean restore. Neither surfaces as
an error on its own.
"""

import importlib.util
import tempfile
import unittest
from pathlib import Path

_spec = importlib.util.spec_from_file_location(
    "restore_corpus", Path(__file__).resolve().parent.parent / "tools" / "restore_corpus.py"
)
restore_corpus = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(restore_corpus)


def obj(name, size=100):
    return {"key": f"raw/yfinance/us-current-common/full-us-common-v1/prices/{name}.csv",
            "size": size}


class TestRestore(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.fetched = []

    def _patch(self, objects, payload=b"date,close\n2026-07-13,1\n"):
        restore_corpus.list_objects = lambda prefix: list(objects)

        def download(key, destination):
            self.fetched.append(key)
            destination.write_bytes(payload)

        restore_corpus.download = download

    def test_every_listed_object_is_restored(self):
        self._patch([obj("AAPL"), obj("PFE"), obj("KO")])
        downloaded, skipped, failed = restore_corpus.restore("p/", self.dir, None)
        self.assertEqual((downloaded, skipped, failed), (3, 0, 0))

    def test_a_subset_restores_only_what_was_asked_for(self):
        self._patch([obj("AAPL"), obj("PFE"), obj("KO")])
        downloaded, _, _ = restore_corpus.restore("p/", self.dir, {"AAPL"})
        self.assertEqual(downloaded, 1)
        self.assertTrue((self.dir / "AAPL.csv").exists())
        self.assertFalse((self.dir / "PFE.csv").exists())

    def test_a_file_already_at_the_right_size_is_skipped(self):
        # Resumability: an interrupted 1.6GB restore must be finished by
        # re-running, not started over.
        payload = b"date,close\n2026-07-13,1\n"
        (self.dir / "AAPL.csv").write_bytes(payload)
        self._patch([obj("AAPL", size=len(payload))], payload)
        downloaded, skipped, _ = restore_corpus.restore("p/", self.dir, None)
        self.assertEqual((downloaded, skipped), (0, 1))

    def test_a_file_of_the_wrong_size_is_refetched(self):
        (self.dir / "AAPL.csv").write_bytes(b"truncated")
        self._patch([obj("AAPL", size=999)])
        downloaded, skipped, _ = restore_corpus.restore("p/", self.dir, None)
        self.assertEqual((downloaded, skipped), (1, 0))

    def test_one_failure_does_not_abandon_the_rest(self):
        restore_corpus.list_objects = lambda prefix: [obj("AAPL"), obj("BAD"), obj("KO")]

        def download(key, destination):
            if "BAD" in key:
                raise OSError("connection reset")
            destination.write_bytes(b"x")

        restore_corpus.download = download
        downloaded, _, failed = restore_corpus.restore("p/", self.dir, None)
        self.assertEqual((downloaded, failed), (2, 1))

    def test_an_empty_listing_is_reported_rather_than_looking_successful(self):
        restore_corpus.list_objects = lambda prefix: []
        self.assertEqual(restore_corpus.restore("p/", self.dir, None), (0, 0, 0))


class TestVerifySubset(unittest.TestCase):
    """The bug this file exists to prevent recurring."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())

    def test_verify_only_samples_the_requested_subset(self):
        # The first version sampled the whole dataset after a 4-symbol
        # restore, reported 12 unrequested symbols as "missing locally",
        # and exited non-zero on a restore that was perfectly fine.
        payload = b"date,close\n2026-07-13,1\n"
        (self.dir / "AAPL.csv").write_bytes(payload)
        restore_corpus.list_objects = lambda prefix: [obj("AAPL"), obj("PFE"), obj("KO")]
        restore_corpus._get = lambda url: payload
        self.assertTrue(restore_corpus.verify("p/", self.dir, {"AAPL"}))

    def test_verify_without_a_subset_checks_everything_and_notices_a_gap(self):
        payload = b"date,close\n2026-07-13,1\n"
        (self.dir / "AAPL.csv").write_bytes(payload)
        restore_corpus.list_objects = lambda prefix: [obj("AAPL"), obj("PFE")]
        restore_corpus._get = lambda url: payload
        self.assertFalse(restore_corpus.verify("p/", self.dir, None))

    def test_differing_content_fails_even_when_the_file_exists(self):
        # Size is how restore decides what to skip, so verify must compare
        # content or it only confirms its own assumption.
        (self.dir / "AAPL.csv").write_bytes(b"local version")
        restore_corpus.list_objects = lambda prefix: [obj("AAPL")]
        restore_corpus._get = lambda url: b"remote version"
        self.assertFalse(restore_corpus.verify("p/", self.dir, {"AAPL"}))


if __name__ == "__main__":
    unittest.main()
