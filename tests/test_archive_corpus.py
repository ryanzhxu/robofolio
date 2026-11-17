"""The corpus archiver, focused on the snapshot's identity.

The archive is named after the as-of date of the prices inside it, so
that date IS the snapshot's identity -- two snapshots with the same name
are claimed to be the same data. Getting it wrong mislabels an artifact
that cannot be regenerated, which is the one thing this tool exists to
prevent.
"""

import importlib.util
import tempfile
import unittest
from pathlib import Path

_spec = importlib.util.spec_from_file_location(
    "archive_corpus", Path(__file__).resolve().parent.parent / "tools" / "archive_corpus.py"
)
archive_corpus = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(archive_corpus)

HEADER = "date,open,high,low,close,volume\n"


class TestCorpusAsOf(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())

    def write(self, symbol, *dates):
        rows = "".join(f"{d},1,1,1,1,1\n" for d in dates)
        (self.dir / f"{symbol}.csv").write_text(HEADER + rows)

    def test_the_latest_date_across_all_files_wins(self):
        self.write("AAA", "2026-07-01", "2026-07-10")
        self.write("ZZZ", "2026-07-01", "2026-07-13")
        self.assertEqual(archive_corpus.corpus_as_of(self.dir), "2026-07-13")

    def test_it_does_not_stop_at_the_alphabetical_prefix(self):
        # The real defect this replaced: sampling the first 400 files
        # alphabetically returned 2026-07-10 for a corpus whose true
        # latest date was 2026-07-13, because the A-names ended earlier.
        for i in range(50):
            self.write(f"A{i:03}", "2026-07-10")
        self.write("ZZZ", "2026-07-13")
        self.assertEqual(archive_corpus.corpus_as_of(self.dir), "2026-07-13")

    def test_a_header_only_file_contributes_no_date(self):
        (self.dir / "EMPTY.csv").write_text(HEADER)
        self.write("AAA", "2026-07-10")
        self.assertEqual(archive_corpus.corpus_as_of(self.dir), "2026-07-10")

    def test_an_empty_corpus_falls_back_to_today_rather_than_blank(self):
        # A blank name would produce "corpus-.tar.gz" and silently
        # collide with every other empty run.
        out = archive_corpus.corpus_as_of(self.dir)
        self.assertTrue(out[:4].isdigit(), out)

    def test_an_unreadable_file_is_skipped_not_fatal(self):
        (self.dir / "BAD.csv").write_bytes(b"\xff\xfe not csv at all")
        self.write("AAA", "2026-07-10")
        self.assertEqual(archive_corpus.corpus_as_of(self.dir), "2026-07-10")


class TestLastDate(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())

    def test_the_final_row_is_read_from_the_tail(self):
        path = self.dir / "A.csv"
        path.write_text(HEADER + "".join(f"2026-07-{d:02},1,1,1,1,1\n" for d in range(1, 14)))
        self.assertEqual(archive_corpus.last_date(path), "2026-07-13")

    def test_a_file_longer_than_the_tail_window_still_works(self):
        # The seek reads a fixed window from the end; a large file must
        # not confuse it.
        path = self.dir / "BIG.csv"
        rows = "".join(f"2020-01-01,{i},1,1,1,1\n" for i in range(5000))
        path.write_text(HEADER + rows + "2026-07-13,1,1,1,1,1\n")
        self.assertEqual(archive_corpus.last_date(path), "2026-07-13")

    def test_a_missing_file_is_empty_not_an_exception(self):
        self.assertEqual(archive_corpus.last_date(self.dir / "NOPE.csv"), "")


class TestArchiveAndVerify(unittest.TestCase):
    def setUp(self):
        self.corpus = Path(tempfile.mkdtemp())
        (self.corpus / "free_price").mkdir()
        (self.corpus / "free_price" / "AAA.csv").write_text(HEADER + "2026-07-13,1,1,1,1,1\n")
        self.out = Path(tempfile.mkdtemp())

    def test_the_archive_is_named_for_the_as_of_date(self):
        path = archive_corpus.build_archive(
            self.corpus, ("free_price",), self.out, "2026-07-13"
        )
        self.assertEqual(path.name, "corpus-2026-07-13.tar.gz")

    def test_verify_counts_the_files_actually_in_the_archive(self):
        # A truncated tarball still has a valid header, so the member
        # count is read back out rather than assumed.
        path = archive_corpus.build_archive(
            self.corpus, ("free_price",), self.out, "2026-07-13"
        )
        self.assertEqual(archive_corpus.verify(path), 1)

    def test_a_missing_subdirectory_is_skipped_not_fatal(self):
        path = archive_corpus.build_archive(
            self.corpus, ("free_price", "sec_edgar"), self.out, "2026-07-13"
        )
        self.assertEqual(archive_corpus.verify(path), 1)


if __name__ == "__main__":
    unittest.main()
