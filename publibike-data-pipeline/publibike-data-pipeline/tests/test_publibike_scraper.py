"""
Offline tests for the PubliBike scraper.

A local HTTP server serves fixture files in GBFS 2.3 format, so the tests
run without network access or credentials:

    python -m unittest discover -s tests -v
"""
import argparse
import datetime as dt
import functools
import http.server
import json
import sqlite3
import sys
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "collectors" / "publibike"))
import publibike_scraper as ps  # noqa: E402


def write_fixtures(folder: Path, ts: int, shift: int = 0) -> None:
    def w(name, data):
        (folder / name).write_text(json.dumps(
            {"last_updated": ts, "ttl": 60, "version": "2.3", "data": data}))

    w("system_regions", {"regions": [
        {"region_id": "36", "name": "Zürich"},
        {"region_id": "41", "name": "Bern"},
        {"region_id": "17", "name": "X-Test - TEST"},
    ]})
    w("vehicle_types", {"vehicle_types": [
        {"vehicle_type_id": "ebike", "name": "E-bike", "form_factor": "bicycle",
         "propulsion_type": "electric", "max_range_meters": 85000.0},
        {"vehicle_type_id": "mbike", "name": "Mechanical bikes", "form_factor": "bicycle",
         "propulsion_type": "human"},
    ]})
    w("station_information", {"stations": [
        {"station_id": "1", "name": "HB Zürich" + (" Nord" if shift else ""), "lat": 47.378,
         "lon": 8.540, "region_id": 36, "capacity": 20, "is_virtual_station": True},
        {"station_id": "2", "name": "Bahnhof Bern", "lat": 46.948, "lon": 7.439,
         "region_id": 41, "capacity": 30, "is_virtual_station": True},
        {"station_id": "305", "name": "Station Test", "lat": 0, "lon": 0, "region_id": ""},
    ]})
    w("station_status", {"stations": [
        {"station_id": "1", "num_bikes_available": 3 + shift,
         "vehicle_types_available": [{"vehicle_type_id": "ebike", "count": 2 + shift},
                                     {"vehicle_type_id": "mbike", "count": 1}],
         "is_installed": True, "is_renting": True, "is_returning": True,
         "last_reported": ts * 1000},  # milliseconds on purpose
        {"station_id": "2", "num_bikes_available": 0,
         "vehicle_types_available": [{"vehicle_type_id": "ebike", "count": 0}],
         "is_installed": True, "is_renting": True, "is_returning": True, "last_reported": ts},
    ]})
    w("free_bike_status", {"bikes": [
        {"bike_id": "a", "station_id": "1", "vehicle_type_id": "ebike",
         "is_reserved": False, "is_disabled": False, "current_range_meters": 50000.0},
        {"bike_id": "b", "station_id": "1", "vehicle_type_id": "ebike",
         "is_reserved": False, "is_disabled": True, "current_range_meters": 30000.0},
        {"bike_id": "c", "station_id": "1", "vehicle_type_id": "mbike",
         "is_reserved": False, "is_disabled": False, "current_range_meters": 0.0},
        {"bike_id": "d", "lat": 47.37, "lon": 8.53, "vehicle_type_id": "escooter_free_floating",
         "is_reserved": True, "is_disabled": False, "current_range_meters": 60000.0},
    ]})


class _Handler(http.server.SimpleHTTPRequestHandler):
    def do_GET(self):
        if self.headers.get("Authorization") in (None, "bad@example.com"):
            self.send_error(403)
            return
        super().do_GET()

    def log_message(self, *args):
        pass


class ScraperTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.feed = tempfile.TemporaryDirectory()
        handler = functools.partial(_Handler, directory=cls.feed.name)
        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        ps.BASE_URL = f"http://127.0.0.1:{cls.server.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.feed.cleanup()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.feed_dir = Path(self.feed.name)
        self._real_datetime = ps.datetime

    def tearDown(self):
        ps.datetime = self._real_datetime
        self.tmp.cleanup()

    def args(self, **kw):
        base = dict(db=str(Path(self.tmp.name) / "pb.sqlite"), email="test@example.com",
                    interval=300, offset=0, meta_every=3600, no_vehicles=False,
                    save_raw=None, once=True, log_file=None)
        base.update(kw)
        return argparse.Namespace(**base)

    def db(self, path=None):
        return sqlite3.connect(path or str(Path(self.tmp.name) / "pb.sqlite"))

    # ------------------------------------------------------------------ #
    def test_snapshot_is_stored(self):
        write_fixtures(self.feed_dir, 1797318935)
        self.assertEqual(ps.run(self.args()), 0)
        c = self.db()
        self.assertEqual(c.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0], 1)
        self.assertEqual(c.execute("SELECT COUNT(*) FROM station_status").fetchone()[0], 2)
        # milliseconds are normalised to seconds
        self.assertEqual(c.execute(
            "SELECT last_reported FROM station_status WHERE station_id='1'").fetchone()[0],
            1797318935)

    def test_unchanged_feed_is_not_stored_twice(self):
        write_fixtures(self.feed_dir, 1797318935)
        ps.run(self.args())
        ps.run(self.args())
        self.assertEqual(self.db().execute("SELECT COUNT(*) FROM snapshots").fetchone()[0], 1)

    def test_vehicle_aggregates(self):
        write_fixtures(self.feed_dir, 1797318935)
        ps.run(self.args())
        row = self.db().execute(
            """SELECT n_available, n_listed, n_disabled, n_reserved, avg_range_m
               FROM station_vehicles WHERE station_id='1' AND vehicle_type_id='ebike'""").fetchone()
        self.assertEqual(row, (2, 2, 1, 0, 40000.0))
        ff = self.db().execute(
            "SELECT n_listed, n_reserved FROM station_vehicles WHERE station_id=?",
            (ps.FREE_FLOATING,)).fetchone()
        self.assertEqual(ff, (1, 1))

    def test_station_changes_are_logged(self):
        write_fixtures(self.feed_dir, 1797318935, shift=0)
        ps.run(self.args())
        write_fixtures(self.feed_dir, 1797319235, shift=1)
        ps.run(self.args(meta_every=0))
        c = self.db()
        self.assertEqual(c.execute("SELECT name FROM stations WHERE station_id='1'").fetchone()[0],
                         "HB Zürich Nord")
        self.assertEqual(c.execute("SELECT COUNT(*) FROM station_changes").fetchone()[0], 1)

    def test_view_hides_test_regions(self):
        write_fixtures(self.feed_dir, 1797318935)
        ps.run(self.args())
        regions = {r[0] for r in self.db().execute("SELECT DISTINCT region FROM v_station_status")}
        self.assertEqual(regions, {"Zürich", "Bern"})

    def test_monthly_database_files(self):
        class FakeDT(dt.datetime):
            fake = None

            @classmethod
            def now(cls, tz=None):
                return cls.fake

        ps.datetime = FakeDT
        pattern = str(Path(self.tmp.name) / "publibike_%Y-%m.sqlite")
        FakeDT.fake = dt.datetime(2026, 11, 30, 23, 58)
        write_fixtures(self.feed_dir, 1796000000)
        ps.run(self.args(db=pattern))
        FakeDT.fake = dt.datetime(2026, 12, 1, 0, 3)
        write_fixtures(self.feed_dir, 1796000300)
        ps.run(self.args(db=pattern))
        files = sorted(p.name for p in Path(self.tmp.name).glob("publibike_*.sqlite"))
        self.assertEqual(files, ["publibike_2026-11.sqlite", "publibike_2026-12.sqlite"])
        # each monthly file has its own master data
        for f in files:
            n = self.db(str(Path(self.tmp.name) / f)).execute(
                "SELECT COUNT(*) FROM stations").fetchone()[0]
            self.assertEqual(n, 3)

    def test_bad_credentials_exit_code_2(self):
        write_fixtures(self.feed_dir, 1797318935)
        self.assertEqual(ps.run(self.args(email="bad@example.com")), 2)


if __name__ == "__main__":
    unittest.main()
