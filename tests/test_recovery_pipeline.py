import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import recovery_pipeline as p

CUTOFF = datetime.fromisoformat("2026-12-13T08:00:00+00:00")
HEADER = b"Div,Date,Time,HomeTeam,AwayTeam,FTHG,FTAG\n"
HISTORY = HEADER + b"E0,06/12/26,16:30,A,B,2,1\nE0,05/12/26,15:00,C,D,0,0\nE0,05/12/26,17:30,B,A,1,1\nE0,07/12/26,19:00,D,C,1,1\nE0,13/12/26,20:00,A,D,3,3\n"
FIXTURES = HEADER + b"E0,13/12/26,14:00,A,C,,\nE0,12/12/26,14:00,A,D,,\nE1,13/12/26,14:00,X,Y,,\n"

class TestRecovery(unittest.TestCase):
    def test_utc_and_dst(self):
        self.assertEqual(p.uk_time("15/08/26", "15:00").hour, 14)
        self.assertEqual(p.uk_time("13/12/2026", "15:00").hour, 15)
        with self.assertRaises(ValueError):
            p.uk_time("25/10/26", "01:30")

    def test_cutoff_and_fixture_filters(self):
        matches = p.parse_results(HISTORY, CUTOFF, 2026)
        self.assertEqual(len(matches), 4)
        fixtures, missing, count = p.parse_fixtures(FIXTURES, CUTOFF, 2026, 3, set())
        self.assertEqual([r[1:] for r in fixtures], [("A", "C")])
        self.assertEqual([r[1:] for r in missing], [("A", "D")])
        self.assertEqual(count, 2)

    def test_conflicting_fixture_and_schema_fail(self):
        with self.assertRaises(ValueError):
            p.parse_fixtures(FIXTURES + b"E0,13/12/26,15:00,A,C,,\n", CUTOFF, 2026, 3, set())
        with self.assertRaises(ValueError):
            p.parse_results(b"<html>404</html>", CUTOFF, 2026)

    def test_incomplete_scores_fail(self):
        with self.assertRaises(ValueError):
            p.parse_results(HEADER + b"E0,06/12/26,15:00,A,B,2,\n", CUTOFF, 2026)

    def test_readback_and_failed_input_cannot_touch_operation(self):
        cwd = Path.cwd()
        with tempfile.TemporaryDirectory() as path:
            try:
                os.chdir(path)
                Path("data").mkdir()
                operational = Path("data/predictions.db")
                operational.write_bytes(b"must not touch")
                with patch.object(p, "fetch", side_effect=OSError("test 404")):
                    with self.assertRaises(OSError):
                        p.publish(CUTOFF, 3, require_fixtures=True)
                self.assertFalse(p.OUTPUT.exists())
                with patch.object(p, "fetch", side_effect=[(HISTORY, "results"), (FIXTURES, "fixtures")]):
                    self.assertEqual(p.publish(CUTOFF, 3, require_fixtures=True)["sqlite_rows"], 1)
                with closing(sqlite3.connect(p.OUTPUT / "predictions.sqlite")) as conn:
                    self.assertEqual(conn.execute("SELECT home_team, away_team FROM candidate_predictions").fetchone(), ("A", "C"))
                self.assertEqual(operational.read_bytes(), b"must not touch")
            finally:
                os.chdir(cwd)

if __name__ == "__main__":
    unittest.main()
