"""Continuous DriveNC collection (src/acquisition/collect_drivenc.py): files, gaps and uploads, without network."""
import csv
import json
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src" / "acquisition"))
import collect_drivenc as cd  # noqa: E402
import stream_drivenc_events as drivenc  # noqa: E402


def event(i, severity="Minor", updated=1):
    return {"ID": i, "EventType": "accidentsAndIncidents", "EventSubType": "Crash", "County": "Wake", "Severity": severity,
            "StartDate": int(datetime(2026, 12, 24, 15, tzinfo=timezone.utc).timestamp()), "LastUpdated": updated}


class CollectDriveNC(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.folder = Path(self.tmp.name) / "drivenc_events"
        self.answers, self.sent = [], []
        self.c = cd.Collector(self.fetch, {"wake": "37183"}, self.folder, lambda p: self.sent.append(p.name))

    def fetch(self):
        a = self.answers.pop(0)
        if isinstance(a, Exception):
            raise a
        return a

    def poll(self, answer, *when):
        self.answers = [answer]
        return self.c.poll(datetime(*when, tzinfo=timezone.utc))

    def lines(self, day):
        return [json.loads(x) for x in (self.folder / f"events_{day}.jsonl").read_text(encoding="utf-8").splitlines()]

    def test_only_new_and_changed_events_are_written(self):
        self.assertEqual(self.poll([event(1), event(2)], 2026, 12, 24, 15, 0), 2)
        self.assertEqual(self.poll([event(1, updated=2), event(2)], 2026, 12, 24, 15, 1), 0)
        self.assertEqual(self.poll([event(1, "Major"), event(2), event(3)], 2026, 12, 24, 15, 2), 2)
        self.assertEqual([r["ID"] for r in self.lines("20261224")], [1, 2, 1, 3])

    def test_a_new_day_starts_a_complete_file(self):
        self.poll([event(1)], 2026, 12, 24, 23, 59)
        self.assertEqual(self.poll([event(1)], 2026, 12, 25, 0, 0), 1)
        self.assertEqual(len(self.lines("20261225")), 1)

    def test_failed_poll_is_recorded_as_a_gap(self):
        self.poll([event(1)], 2026, 12, 24, 15, 0)
        self.assertEqual(self.poll(ConnectionError("down"), 2026, 12, 24, 15, 1), -1)
        self.assertEqual(self.poll({"error": "bad key"}, 2026, 12, 24, 15, 2), -1)
        self.assertEqual(self.poll([event(1)], 2026, 12, 24, 15, 3), 0)     # still known after the failures
        with open(self.folder / "polls_20261224.csv", encoding="utf-8") as f:
            self.assertEqual([r["status"] for r in csv.DictReader(f)], ["ok", "ConnectionError", "ValueError", "ok"])

    def test_upload_only_changed_files_and_retry(self):
        self.poll([event(1)], 2026, 12, 24, 15, 0)
        self.assertEqual(self.c.upload(), 2)
        self.assertEqual(self.c.upload(), 0)
        with patch.object(self.c, "upload_file", side_effect=OSError("bucket down")):
            self.poll([event(1), event(2)], 2026, 12, 25, 0, 0)
            self.assertEqual(self.c.upload(), 0)
        self.assertEqual(self.c.upload(), 2)
        self.assertEqual(self.sent[-2:], ["events_20261225.jsonl", "polls_20261225.csv"])

    def test_aggregate_reads_the_files_and_counts_each_accident_once(self):
        self.poll([event(1), event(2)], 2026, 12, 24, 15, 0)
        self.poll([event(1, "Major"), event(2)], 2026, 12, 24, 15, 1)
        self.poll([event(1, "Major")], 2026, 12, 25, 0, 0)
        root = Path(self.tmp.name)
        with patch.object(drivenc, "BRONZE", root), patch.object(drivenc, "SILVER", root), \
                patch.object(drivenc, "county_lookup", return_value={"wake": "37183"}):
            out = drivenc.aggregate_daily()
        with open(out, encoding="utf-8") as f:
            day = next(r for r in csv.DictReader(f) if r["date"] == "2026-12-24")
        self.assertEqual((day["accidents"], day["accidents_severe"]), ("2", "1"))


if __name__ == "__main__":
    unittest.main()
