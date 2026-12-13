"""Indexes, the VACUUM at the start and the altitude lookup: what the database does on its own, and how often."""
import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from psa_car_controller.psacc.repository.db import CustomSqliteConnection, Database

GET_POSITIONS = "psa_car_controller.psacc.repository.db.utils.get_positions"


def new_conn(tmp) -> CustomSqliteConnection:
    conn = CustomSqliteConnection(os.path.join(tmp, "info.db"), detect_types=sqlite3.PARSE_DECLTYPES,
                                  check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def add_positions(conn, coordinates, altitude=None):
    date = datetime(2026, 1, 1, tzinfo=timezone.utc)
    for i, (latitude, longitude) in enumerate(coordinates):
        conn.execute("INSERT INTO position(Timestamp, VIN, latitude, longitude, mileage, level, altitude) "
                     "VALUES(?,?,?,?,?,?,?)", (date + timedelta(minutes=i), "VIN", latitude, longitude, i, 50, altitude))
    conn.commit()


def answer(locations, elevation=lambda latitude, longitude: 100):
    return [{"elevation": elevation(row[0], row[1]), "location": {"lat": row[0], "lng": row[1]}} for row in locations]


class DatabaseTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()  # pylint: disable=consider-using-with
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        self.conn = new_conn(self.tmp)
        self.addCleanup(self.conn.close_db)
        with patch(GET_POSITIONS, return_value=[]):
            Database.init_db(self.conn)
        self.addCleanup(setattr, Database, "altitude_retry_at", 0.0)
        self.addCleanup(setattr, Database, "altitude_pending", True)


class TestIndexes(DatabaseTest):
    def plan(self, sql, parameters):
        return " ".join(row["detail"] for row in self.conn.execute("EXPLAIN QUERY PLAN " + sql, parameters))

    def test_queries_by_vin_use_an_index(self):
        trips = self.plan("SELECT Timestamp, mileage FROM position WHERE VIN=? AND mileage IS NOT NULL "
                          "ORDER BY Timestamp", ("VIN",))
        self.assertIn("position_vin_timestamp", trips)
        self.assertNotIn("TEMP B-TREE", trips)  # ordered by the index, not sorted afterwards
        self.assertIn("battery_vin_start_at", self.plan("SELECT * FROM battery WHERE VIN=? ORDER BY start_at",
                                                        ("VIN",)))
        self.assertIn("battery_curve_vin_start_at",
                      self.plan("SELECT * FROM battery_curve WHERE VIN=? AND start_at=? ORDER BY date",
                                ("VIN", "2026")))

    def test_altitude_update_uses_the_partial_index(self):
        self.assertIn("position_without_altitude",
                      self.plan("UPDATE position SET altitude=? WHERE latitude=? and longitude=? AND altitude IS NULL",
                                (1, 2.0, 3.0)))

    def test_indexes_survive_the_battery_migration(self):
        # an old battery table without the CHECK: init_db renames it and copies the rows back
        self.conn.execute("DROP TABLE battery")
        self.conn.execute("CREATE TABLE battery (start_at DATETIME PRIMARY KEY, stop_at DATETIME, VIN TEXT, "
                          "start_level INTEGER, end_level INTEGER, co2 INTEGER, kw INTEGER)")
        self.conn.execute("CREATE INDEX battery_vin_start_at ON battery(VIN, start_at)")
        self.conn.commit()
        with patch.object(Database, "backup"), patch(GET_POSITIONS, return_value=[]):
            Database.init_db(self.conn)
        index = self.conn.execute("SELECT tbl_name FROM sqlite_master WHERE name='battery_vin_start_at'").fetchone()
        self.assertEqual("battery", index[0])


class TestVacuum(DatabaseTest):
    def statements_of_init(self):
        statements = []
        self.conn.set_trace_callback(statements.append)
        try:
            with patch(GET_POSITIONS, return_value=[]):
                Database.init_db(self.conn)
        finally:
            self.conn.set_trace_callback(None)
        return statements

    def test_not_at_each_start(self):
        self.assertNotIn("VACUUM;", self.statements_of_init())

    def test_when_much_is_free(self):
        add_positions(self.conn, [(float(i), float(i)) for i in range(3000)], altitude=1)
        self.conn.execute("DELETE FROM position")
        self.conn.commit()
        self.assertIn("VACUUM;", self.statements_of_init())
        self.assertLess(Database.free_ratio(self.conn), 0.2)


class TestAltitude(DatabaseTest):
    def altitudes(self):
        return [row[0] for row in self.conn.execute("SELECT altitude FROM position ORDER BY Timestamp")]

    def test_nothing_to_do_without_a_new_position(self):
        Database.altitude_pending = False
        add_positions(self.conn, [(1.0, 2.0)])
        with patch(GET_POSITIONS) as get_positions:
            Database.add_altitude_to_db(self.conn)
        get_positions.assert_not_called()

    def test_forced_at_the_start(self):
        Database.altitude_pending = False
        add_positions(self.conn, [(1.0, 2.0)])
        with patch(GET_POSITIONS, side_effect=answer):
            Database.add_altitude_to_db(self.conn, force=True)
        self.assertEqual([100], self.altitudes())

    def test_new_position_without_altitude_asks_for_it(self):
        Database.altitude_pending = False
        with patch("psa_car_controller.psacc.repository.db.Database.get_db", return_value=self.conn), \
                patch.object(self.conn, "close"):
            Database.record_position(None, "VIN", 10, 1.0, 2.0, None, datetime(2026, 1, 1), 50, None, False, 20)
        self.assertTrue(Database.altitude_pending)
        with patch(GET_POSITIONS, side_effect=answer):
            Database.add_altitude_to_db(self.conn)
        self.assertEqual([100], self.altitudes())
        self.assertFalse(Database.altitude_pending)

    def test_points_without_altitude_are_asked_once(self):
        # the API answers null on the sea: the loop asked for the same points again and again
        add_positions(self.conn, [(float(i), 0.0) for i in range(250)])
        with patch(GET_POSITIONS, side_effect=lambda rows: answer(rows, lambda latitude, _: None
                                                                  if latitude < 150 else 7)) as get_positions, \
                patch("psa_car_controller.psacc.repository.db.sleep"):
            Database.add_altitude_to_db(self.conn, force=True)
        self.assertEqual(3, get_positions.call_count)
        asked = [tuple(row) for call in get_positions.call_args_list for row in call.args[0]]
        self.assertEqual(250, len(set(asked)))
        self.assertEqual([None] * 150 + [7] * 100, self.altitudes())

    def test_waits_an_hour_after_a_failure(self):
        import requests  # pylint: disable=import-outside-toplevel
        add_positions(self.conn, [(1.0, 2.0)])
        with patch(GET_POSITIONS, side_effect=requests.ConnectionError):
            Database.add_altitude_to_db(self.conn, force=True)
        self.assertTrue(Database.altitude_pending)
        with patch(GET_POSITIONS) as get_positions:
            Database.add_altitude_to_db(self.conn)
        get_positions.assert_not_called()
        with patch("psa_car_controller.psacc.repository.db.monotonic", return_value=Database.altitude_retry_at + 1), \
                patch(GET_POSITIONS, side_effect=answer):
            Database.add_altitude_to_db(self.conn)
        self.assertEqual([100], self.altitudes())


if __name__ == '__main__':
    unittest.main()
