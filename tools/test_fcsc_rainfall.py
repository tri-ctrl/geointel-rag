"""GEO-002 checks use the original PDF only. Never download during tests."""

import csv
import json
import shutil
import tempfile
import unittest
from pathlib import Path

import pymupdf

from tools import fcsc_rainfall as fcsc


class RainfallTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.review = json.loads((fcsc.DATA / fcsc.REVIEW).read_text())
        cls.pdf = fcsc.DATA / "raw" / (cls.review["source_sha256"] + ".pdf")
        if not cls.pdf.is_file():
            raise unittest.SkipTest("Registered FCSC original unavailable")
        with pymupdf.open(cls.pdf) as doc:
            cls.words = doc[cls.review["page"] - 1].get_text("words")

    def setUp(self):
        self.data = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.data / "reviews").mkdir()
        (self.data / "raw").mkdir()
        for name in ("sources.json", fcsc.REVIEW):
            shutil.copyfile(fcsc.DATA / name, self.data / name)
        self.local = self.data / "raw" / self.pdf.name

    def copy_original(self):
        shutil.copyfile(self.pdf, self.local)
        self.local.chmod(0o444)

    def test_real_report_round_trip_and_provenance(self):
        self.copy_original()
        dest = fcsc.run(self.data)
        info = json.loads((dest / "manifest.json").read_text())
        self.assertEqual(info["review"], self.review)
        self.assertEqual(info["page_url"], self.review["source_url"] + "#page=34")
        self.assertIsNone(info["source"]["crs"])
        for filename, n, columns, key in (
            ("annual-stations.csv", 8, "station_columns", "stations_sha256"),
            ("monthly-means.csv", 12, "month_columns", "months_sha256"),
        ):
            path = dest / filename
            self.assertEqual(
                fcsc.digest(path.read_bytes()), info["files"][filename]["sha256"]
            )
            with path.open(newline="") as f:
                table = list(csv.DictReader(f))
            self.assertEqual(len(table), n)
            fcsc.reconcile(
                [[row[c] for c in self.review[columns]] for row in table],
                self.review[key],
            )
            for i, row in enumerate(table, 1):
                self.assertEqual(row["pdf_page"], "34")
                self.assertEqual(row["sha256"], self.review["source_sha256"])
                self.assertEqual(row["source_url"], self.review["source_url"])
                self.assertEqual(row["publisher"], info["source"]["publisher"])
                self.assertEqual(row["period"], "2024" if n == 8 else f"2024-{i:02d}")
        before = {f: f.stat().st_mtime_ns for f in [self.local, *dest.iterdir()]}
        self.assertEqual(fcsc.run(self.data), dest)
        self.assertEqual(fcsc.run(self.data, check=True), dest)
        self.assertEqual(before, {f: f.stat().st_mtime_ns for f in before})

    def test_columns_are_independent_of_text_stream_order(self):
        stations, monthly = fcsc.extract(self.words[::-1])
        fcsc.reconcile(stations, self.review["stations_sha256"])
        fcsc.reconcile(monthly, self.review["months_sha256"])

    def test_missing_month_and_duplicate_number_are_rejected(self):
        with self.assertRaises(fcsc.InsufficientData):
            fcsc.extract([w for w in self.words if w[4] != "April"])
        number = fcsc.section_rows(self.words, 365, 385)[0]
        with self.assertRaises(fcsc.InsufficientData):
            fcsc.extract([*self.words, number])

    def test_reordered_rows_fail_visual_review(self):
        stations, months = fcsc.extract(self.words)
        for rows, key in ((stations, "stations_sha256"), (months, "months_sha256")):
            with self.assertRaises(fcsc.InsufficientData):
                fcsc.reconcile(rows[::-1], self.review[key])

    def test_missing_original_and_check_only_never_publish(self):
        with self.assertRaises(fcsc.InsufficientData):
            fcsc.run(self.data)
        self.copy_original()
        with self.assertRaises(fcsc.InsufficientData):
            fcsc.run(self.data, check=True)
        self.assertFalse((self.data / "derived").exists())

    def test_changed_original_and_writable_source_are_rejected(self):
        shutil.copyfile(self.pdf, self.local)
        with self.assertRaises(fcsc.InsufficientData):
            fcsc.run(self.data)
        with self.local.open("r+b") as f:
            f.write(b"\x00")
        self.local.chmod(0o444)
        with self.assertRaisesRegex(fcsc.InsufficientData, "SHA-256"):
            fcsc.run(self.data)
        self.assertFalse((self.data / "derived").exists())

    def test_review_mismatch_blocks_both_outputs(self):
        self.copy_original()
        review = dict(self.review, months_sha256=self.review["stations_sha256"])
        (self.data / fcsc.REVIEW).write_text(json.dumps(review))
        with self.assertRaisesRegex(fcsc.InsufficientData, "transcription"):
            fcsc.run(self.data)
        self.assertFalse((self.data / "derived").exists())

    def test_output_corruption_is_never_overwritten(self):
        self.copy_original()
        dest = fcsc.run(self.data)
        csv_path = dest / "annual-stations.csv"
        csv_path.write_bytes(b"")
        for check in (True, False):
            with self.assertRaises(fcsc.InsufficientData):
                fcsc.run(self.data, check=check)
        self.assertEqual(csv_path.read_bytes(), b"")

    def test_non_government_download_rejected_before_network(self):
        with self.assertRaises(fcsc.InsufficientData):
            fcsc.download({"url": "https://example.invalid/"}, self.local)
        self.assertFalse(self.local.exists())
