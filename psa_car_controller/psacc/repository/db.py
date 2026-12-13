import logging
import sqlite3
from datetime import UTC, datetime
from itertools import islice
from threading import Lock, RLock
from time import monotonic, sleep

from typing import Callable, List
import requests

from geojson import Feature, Point, FeatureCollection
from geojson import dumps as geo_dumps

from psa_car_controller.common import utils
from psa_car_controller.psacc.model.battery_curve import BatteryCurveDto
from psa_car_controller.psacc.model.battery_soh import BatterySoh
from psa_car_controller.psacc.model.charge import Charge
from psa_car_controller.psacc.utils.utils import get_temp

logger = logging.getLogger(__name__)

NEW_BATTERY_COLUMNS = [["price", "INTEGER"], ["charging_mode", "TEXT"], ["mileage", "REAL"]]
NEW_POSITION_COLUMNS = [["level_fuel", "INTEGER"], ["altitude", "INTEGER"]]
NEW_BATTERY_CURVE_COLUMNS = [["rate", "INTEGER"], ["autonomy", "INTEGER"]]
WAL_SIZE_LIMIT_IN_BYTES = 8 * 1024 * 1024
ALTITUDE_RETRY_DELAY_IN_S = 3600
# VACUUM at the start only when this part of the file is free pages: it rewrites the whole file
VACUUM_FREE_RATIO = 0.2


def convert_sql_res(rows):
    return list(map(dict, rows))


DATE_FORMAT = "%Y-%m-%d %H:%M:%S+00:00"


def dict_key_to_lower_case(**kwargs) -> dict:
    return dict((k.lower(), v) for k, v in kwargs.items())


class SerializedCursor(sqlite3.Cursor):
    """Runs a statement and fetches its rows in one go, under the lock of the connection. sqlite3 reuses a prepared
    statement for the same SQL, so two threads running the same query at the same time get
    "InterfaceError: bad parameter or other API misuse", even with sqlite in serialized mode."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._rows = iter(())

    def execute(self, sql, parameters=()):  # pylint: disable=arguments-differ
        with self.connection.statement_lock:
            super().execute(sql, parameters)
            self._rows = iter(super().fetchall())
        return self

    def __iter__(self):
        return self

    def __next__(self):
        return next(self._rows)

    def fetchone(self):
        return next(self._rows, None)

    def fetchall(self):
        return list(self._rows)

    def fetchmany(self, size=None):
        return list(islice(self._rows, self.arraysize if size is None else size))


class CustomSqliteConnection(sqlite3.Connection):

    def __init__(self, *args, **kwargs):  # real signature unknown
        super().__init__(*args, **kwargs)
        self.callbacks = set()
        self.statement_lock = RLock()
        # The threads share this connection and so its transaction: hold this from the first write until the commit.
        # Keep it short, no network inside, and call close() outside of it: the callbacks of close() take their time.
        self.write_lock = RLock()
        self.execute("PRAGMA journal_mode=WAL;")
        self.execute(f"PRAGMA journal_size_limit={WAL_SIZE_LIMIT_IN_BYTES};")
        self.change_since_last_close = 0

    def cursor(self, factory=SerializedCursor):  # pylint: disable=useless-parent-delegation
        return super().cursor(factory)

    def execute(self, sql, parameters=()):  # pylint: disable=arguments-differ
        return self.cursor().execute(sql, parameters)

    def commit(self):
        with self.statement_lock:
            super().commit()

    def rollback(self):
        with self.statement_lock:
            super().rollback()

    def execute_callbacks(self):
        logger.debug("Executing callbacks")
        # a copy: get_db in another thread renews the callbacks while these run
        for callback in list(self.callbacks):
            callback()
        logger.debug("End executing callbacks")

    # we don't close the connection because it's shared between thread
    def close(self):
        if self.total_changes != self.change_since_last_close:
            self.execute_callbacks()
            self.change_since_last_close = self.total_changes
        # the rollback would take back what another thread is writing right now; it cleans up after itself
        if self.write_lock.acquire(blocking=False):  # pylint: disable=consider-using-with
            try:
                self.rollback()
                self.execute("PRAGMA optimize;")
                self.commit()
            finally:
                self.write_lock.release()

    def close_db(self):
        super().close()


class Database:
    callback_fct: Callable[[], None] = lambda: None
    DEFAULT_DB_FILE = 'info.db'
    __conn = None
    __thread_lock = Lock()
    __altitude_lock = Lock()
    # a position without altitude was recorded, or the start has to look for some
    altitude_pending = True
    altitude_retry_at = 0.0

    @staticmethod
    def convert_datetime_from_string(string):
        return datetime.fromisoformat(string)

    @staticmethod
    def convert_datetime_from_bytes(bytes_string):
        return Database.convert_datetime_from_string(bytes_string.decode("utf-8"))

    @staticmethod
    def convert_datetime_to_string(date: datetime):
        return date.replace(tzinfo=UTC).isoformat(timespec='seconds', sep=" ")

    @staticmethod
    def set_db_callback(callbackfct):
        with Database.__thread_lock:
            if Database.__conn:
                Database.__conn.callbacks.clear()
                Database.__conn.callbacks.add(callbackfct)
            Database.callback_fct = callbackfct

    @staticmethod
    def backup(conn):
        filename = f"info_backup_{datetime.now()}.db".replace(":", "_")
        back_conn = sqlite3.connect(filename)
        conn.backup(back_conn)
        back_conn.close()

    @staticmethod
    def init_db(conn):
        new_db = True
        try:
            conn.execute("""CREATE TABLE position (Timestamp DATETIME PRIMARY KEY,
                                                                 VIN TEXT, longitude REAL,
                                                                 latitude REAL,
                                                                 mileage REAL,
                                                                 level INTEGER,
                                                                 level_fuel INTEGER,
                                                                 moving BOOLEAN,
                                                                 temperature INTEGER,
                                                                 altitude INTEGER);""")
        except sqlite3.OperationalError:
            new_db = False
            logger.debug("Database already exist")
        make_backup = False
        if not new_db and Database.battery_check_constraint_missing(conn):
            Database.backup(conn)
            conn.execute("ALTER TABLE battery RENAME TO battery_old;")
        if not new_db and Database.battery_soh_unique_level(conn):
            Database.backup(conn)
            conn.execute("ALTER TABLE battery_soh RENAME TO battery_soh_old;")
        conn.execute("CREATE TABLE IF NOT EXISTS battery (start_at DATETIME PRIMARY KEY,stop_at DATETIME,VIN TEXT, "
                     "start_level INTEGER, end_level INTEGER, co2 INTEGER, kw INTEGER, "
                     "CHECK(stop_at IS NULL OR stop_at > start_at));")
        conn.execute("""CREATE TABLE IF NOT EXISTS battery_curve (start_at DATETIME, VIN TEXT, date DATETIME,
                        level INTEGER, UNIQUE(start_at, VIN, level));""")
        conn.execute("""CREATE TABLE IF NOT EXISTS
                        battery_soh(date DATETIME, VIN TEXT, level FLOAT, UNIQUE(VIN, date));""")
        table_to_update = [["position", NEW_POSITION_COLUMNS],
                           ["battery", NEW_BATTERY_COLUMNS],
                           ["battery_curve", NEW_BATTERY_CURVE_COLUMNS]]
        for table, columns in table_to_update:
            for column, column_type in columns:
                try:
                    conn.execute(f"ALTER TABLE {table} ADD {column} {column_type};")
                    make_backup = True
                except sqlite3.OperationalError:
                    pass
        migrated = Database.finish_battery_check_constraint_migration(conn)
        migrated = Database.finish_battery_soh_migration(conn) or migrated
        Database.create_indexes(conn)
        conn.commit()
        if not new_db and make_backup:
            Database.backup(conn)
        conn.execute("DROP TRIGGER IF EXISTS update_trigger")
        Database.clean_battery(conn)
        Database.add_altitude_to_db(conn, force=True)
        conn.commit()
        if migrated or make_backup or Database.free_ratio(conn) > VACUUM_FREE_RATIO:
            conn.execute("VACUUM;")
            conn.commit()
        sqlite3.register_converter("DATETIME", Database.convert_datetime_from_bytes)
        sqlite3.register_adapter(datetime, Database.convert_datetime_to_string)
        Database.db_initialized = True

    @staticmethod
    def create_indexes(conn):
        """Every query filters by VIN; position only had its Timestamp, battery its start_at as key. After the
        migrations: an index of a renamed table keeps its name until the table is dropped."""
        conn.execute("CREATE INDEX IF NOT EXISTS position_vin_timestamp ON position(VIN, Timestamp);")
        conn.execute("CREATE INDEX IF NOT EXISTS battery_vin_start_at ON battery(VIN, start_at);")
        conn.execute("CREATE INDEX IF NOT EXISTS battery_curve_vin_start_at ON battery_curve(VIN, start_at, date);")
        # the positions add_altitude_to_db looks for, and updates by their coordinates
        conn.execute("CREATE INDEX IF NOT EXISTS position_without_altitude ON position(latitude, longitude) "
                     "WHERE altitude IS NULL;")

    @staticmethod
    def free_ratio(conn) -> float:
        pages = conn.execute("PRAGMA page_count;").fetchone()[0]
        return conn.execute("PRAGMA freelist_count;").fetchone()[0] / pages if pages else 0.0

    @staticmethod
    def check_db_access() -> bool:
        try:
            Database.get_db()
            return True
        except sqlite3.OperationalError as e:
            logger.fatal("Can't access to db file check permission", exc_info=e)
        return False

    @staticmethod
    def get_db(db_file=None, force_new_conn=False) -> CustomSqliteConnection:
        if sqlite3.threadsafety != 3:
            raise RuntimeError(
                "SQLite is not in serialized mode (sqlite3.threadsafety != 3). "
                "Please upgrade python to python3.11 or ensure sqlite3 is compiled with threading support."
            )
        with Database.__thread_lock:
            if not Database.__conn or force_new_conn:
                if db_file is None:
                    db_file = Database.DEFAULT_DB_FILE
                conn = CustomSqliteConnection(db_file, detect_types=sqlite3.PARSE_DECLTYPES | sqlite3.PARSE_COLNAMES,
                                              check_same_thread=False)
                conn.row_factory = sqlite3.Row
                Database.init_db(conn)
                Database.__conn = conn
                logger.info("database initialized !")
        Database.set_db_callback(Database.callback_fct)
        return Database.__conn

    @staticmethod
    def close_db():
        if Database.__conn:
            Database.__conn.close_db()
            Database.__conn = None

    @staticmethod
    def battery_check_constraint_missing(conn):
        # SQLite cannot ALTER TABLE to add a CHECK constraint. When an existing
        # database predates the stop_at > start_at constraint, the table is renamed
        # so that init_db recreates it with the constraint, then valid rows are
        # copied back by finish_battery_check_constraint_migration.
        sql = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='battery'").fetchone()
        if sql is None or "stop_at > start_at" in sql["sql"]:
            return False
        logger.info("Migrating battery table to add CHECK(stop_at > start_at) constraint")
        return True

    @staticmethod
    def finish_battery_check_constraint_migration(conn):
        # Copy valid rows from the pre-migration battery_old into the freshly
        # created battery table, then drop the old one.
        if conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='battery_old'").fetchone() is None:
            return False
        # by name: the new table can have more columns than the old one
        old_columns = {row["name"] for row in conn.execute("PRAGMA table_info(battery_old)")}
        columns = ",".join(row["name"] for row in conn.execute("PRAGMA table_info(battery)")
                           if row["name"] in old_columns)
        conn.execute(f"INSERT INTO battery({columns}) SELECT {columns} FROM battery_old "
                     "WHERE stop_at IS NULL OR stop_at > start_at;")
        dropped = conn.execute("SELECT COUNT(*) FROM battery_old").fetchone()[0] - \
            conn.execute("SELECT COUNT(*) FROM battery").fetchone()[0]
        if dropped:
            logger.warning("Dropped %s battery row(s) with stop_at <= start_at", dropped)
        conn.execute("DROP TABLE battery_old;")
        return True

    @staticmethod
    def battery_soh_unique_level(conn):
        # battery_soh used to be UNIQUE(VIN, level): a SOH value could only be stored once per car, so when the
        # SOH went back to a value already seen (e.g. 91 -> 100 -> 91) the new record was rejected and the last
        # SOH stayed wrong. The table is renamed so that init_db recreates it, then rows are copied back by
        # finish_battery_soh_migration.
        sql = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='battery_soh'").fetchone()
        if sql is None or "UNIQUE(VIN,level)" not in "".join(sql["sql"].split()):
            return False
        logger.info("Migrating battery_soh table to allow recording a SOH value again")
        return True

    @staticmethod
    def finish_battery_soh_migration(conn):
        old = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='battery_soh_old'").fetchone()
        if old is None:
            return False
        conn.execute("INSERT OR IGNORE INTO battery_soh SELECT date, VIN, level FROM battery_soh_old;")
        conn.execute("DROP TABLE battery_soh_old;")
        return True

    @staticmethod
    def clean_battery(conn):
        # delete charging longer than 17h
        # conn.execute("DElETE FROM battery WHERE JULIANDAY(stop_at)-JULIANDAY(start_at)>0.7;")
        # delete charging not finished longer than 17h
        # conn.execute("DELETE from battery where stop_at is NULL and JULIANDAY()-JULIANDAY(start_at)>0.7;")
        # delete little charge
        conn.execute("DELETE FROM battery WHERE start_level >= end_level-1;")

    @staticmethod
    def clean_position(conn):
        res = conn.execute(
            "SELECT Timestamp,mileage,level from position ORDER BY Timestamp DESC LIMIT 3;").fetchall()
        # Clean DB
        if len(res) == 3 and res[0]["mileage"] == res[1]["mileage"] == res[2]["mileage"] and \
                res[0]["level"] == res[1]["level"] == res[2]["level"]:
            logger.debug("Delete duplicate line")
            with conn.write_lock:
                conn.execute("DELETE FROM position where Timestamp=?;", (res[1]["Timestamp"],))
                conn.commit()

    @staticmethod
    def get_last_temp(vin):
        conn = Database.get_db()
        res = conn.execute("SELECT temperature FROM position WHERE VIN=? ORDER BY Timestamp DESC limit 1",
                           (vin,)).fetchone()
        if res is None:
            return None
        return res[0]

    @staticmethod
    def set_chargings_price(conn, charge: Charge):
        with conn.write_lock:
            update = conn.execute("UPDATE battery SET price=? WHERE start_at=? AND VIN=?",
                                  (charge.price, charge.start_at, charge.vin)).rowcount
            conn.commit()
        if update == 0:
            logger.error("Can't find line to update in the database")
        return update

    @staticmethod
    def get_battery_curve(conn, start_at, stop_at, vin):
        battery_curves = []
        res = conn.execute("""SELECT date, level, rate, autonomy
                                                FROM battery_curve
                                                WHERE start_at=? and date<=? and date>=? and VIN=?
                                                ORDER BY date asc;""",
                           (start_at, stop_at, start_at, vin)).fetchall()
        for row in res:
            battery_curves.append(BatteryCurveDto(**dict_key_to_lower_case(**row)))
        return battery_curves

    @staticmethod
    def get_last_battery_curves(vin, count) -> List[List[BatteryCurveDto]]:
        """The battery curves of the last count charges of the car, the one going on included, oldest point first."""
        conn = Database.get_db()
        res = conn.execute("""SELECT start_at, date, level, rate, autonomy FROM battery_curve
                              WHERE VIN=? AND start_at IN
                                  (SELECT start_at FROM battery WHERE VIN=? ORDER BY start_at DESC LIMIT ?)
                              ORDER BY start_at, date;""", (vin, vin, count)).fetchall()
        curves = {}
        for row in res:
            row = dict_key_to_lower_case(**row)
            curves.setdefault(row.pop("start_at"), []).append(BatteryCurveDto(**row))
        return list(curves.values())

    @staticmethod
    def add_altitude_to_db(conn, force=False):
        """Fetches the altitude of the positions without one. Does nothing until record_position wrote one without
        altitude, or for an hour after the API failed, unless forced: update_trips calls it on every new position."""
        with Database.__altitude_lock:
            if not force and (not Database.altitude_pending or monotonic() < Database.altitude_retry_at):
                return
            Database.altitude_pending = False
        max_pos_by_req = 100
        nb_null = conn.execute("SELECT COUNT(1) FROM position WHERE altitude IS NULL "
                               "and longitude IS NOT NULL AND latitude IS NOT NULL;").fetchone()[0]
        if nb_null > max_pos_by_req:
            logger.warning("There is %s to fetch from API, it can take some time", nb_null)
        # in order, each point once: one the API has no altitude for (null, the sea) stays without one, and asking
        # for the first ones again would never end
        last = (-1000.0, -1000.0)
        try:
            while True:
                res = conn.execute("SELECT DISTINCT latitude,longitude FROM position WHERE altitude IS NULL "
                                   "and longitude IS NOT NULL AND latitude IS NOT NULL "
                                   "AND (latitude, longitude) > (?, ?) ORDER BY latitude, longitude LIMIT ?;",
                                   (*last, max_pos_by_req)).fetchall()
                nb_res = len(res)
                if nb_res == 0:
                    break
                logger.debug("add altitude for %s positions point", nb_null)
                nb_null -= nb_res
                last = (res[-1][0], res[-1][1])
                data = utils.get_positions(res)
                with conn.write_lock:
                    for line in data:
                        if line.get("elevation") is None:
                            continue
                        conn.execute("UPDATE position SET altitude=? WHERE latitude=? and longitude=? "
                                     "AND altitude IS NULL",
                                     (line["elevation"], line["location"]["lat"], line["location"]["lng"]))
                    conn.commit()
                if nb_res == max_pos_by_req:
                    sleep(1)  # API is limited to 1 call by sec
        except (ValueError, KeyError, TypeError, requests.exceptions.RequestException):
            logger.error("Can't get altitude from API")
            with Database.__altitude_lock:
                Database.altitude_pending = True
                Database.altitude_retry_at = monotonic() + ALTITUDE_RETRY_DELAY_IN_S

    @staticmethod
    def get_recorded_position():
        conn = Database.get_db()
        res = conn.execute('SELECT * FROM position ORDER BY Timestamp')
        features_list = []
        for row in res:
            if row["longitude"] is None or row["latitude"] is None:
                continue
            feature = Feature(geometry=Point((row["longitude"], row["latitude"])),
                              properties={"vin": row["vin"], "date": row["Timestamp"].strftime("%x %X"),
                                          "mileage": row["mileage"],
                                          "level": row["level"], "level_fuel": row["level_fuel"]})
            features_list.append(feature)
        feature_collection = FeatureCollection(features_list)
        return geo_dumps(feature_collection, sort_keys=True)

    # pylint: disable=too-many-arguments,too-many-positional-arguments
    @staticmethod
    def record_position(weather_api, vin, mileage, latitude, longitude, altitude, date, level, level_fuel,
                        moving, temp):
        if mileage == 0:  # fix a bug of the api
            logger.error("The api return a wrong mileage for %s : %f", vin, mileage)
        else:
            try:
                conn = Database.get_db()
                if conn.execute("SELECT Timestamp from position where Timestamp=?", (date,)).fetchone() is None:
                    if temp is None:
                        temp = get_temp(latitude, longitude, weather_api)
                    if level_fuel and level_fuel == 0:  # fix fuel level not provided when car is off
                        try:
                            level_fuel = conn.execute(
                                "SELECT level_fuel FROM position WHERE level_fuel>0 AND VIN=? ORDER BY Timestamp DESC "
                                "LIMIT 1",
                                (vin,)).fetchone()[0]
                            logger.info("level_fuel fixed with last real value %f for %s", level_fuel, vin)
                        except TypeError:
                            level_fuel = None
                            logger.info("level_fuel unfixed for %s", vin)

                    with conn.write_lock:
                        conn.execute(
                            "INSERT INTO position(Timestamp,VIN,longitude,latitude,altitude,mileage,level,level_fuel,"
                            "moving,temperature) VALUES(?,?,?,?,?,?,?,?,?,?)",
                            (date,
                             vin,
                             longitude,
                             latitude,
                             altitude,
                             mileage,
                             level,
                             level_fuel,
                             moving,
                             temp))

                        conn.commit()
                    if altitude is None and latitude is not None and longitude is not None:
                        Database.altitude_pending = True
                    logger.info("new position recorded for %s", vin)
                    Database.clean_position(conn)
                    return True
                logger.debug("position already saved")
            finally:
                conn.close()
        return False

    @staticmethod
    def record_battery_soh(vin: str, date: datetime, level: float):
        # only changes are recorded, but a value already seen can be recorded again (e.g. 91 -> 100 -> 91)
        if Database.get_last_soh_by_vin(vin) == level:
            raise sqlite3.IntegrityError("SOH already recorded")
        conn = Database.get_db()
        with conn.write_lock:
            conn.execute("INSERT INTO battery_soh(date, VIN, level) VALUES(?,?,?)", (date, vin, level))
            conn.commit()
        conn.close()

    @staticmethod
    def get_soh_by_vin(vin) -> BatterySoh:
        conn = Database.get_db()
        res = conn.execute("SELECT date, level FROM battery_soh WHERE  VIN=? ORDER BY date", (vin,)).fetchall()
        dates = []
        levels = []
        for row in res:
            dates.append(row[0])
            levels.append(row[1])
        return BatterySoh(vin, dates, levels)

    @staticmethod
    def get_last_soh_by_vin(vin) -> float:
        conn = Database.get_db()
        res = conn.execute("SELECT level FROM battery_soh WHERE  VIN=? ORDER BY date DESC LIMIT 1", (vin,)).fetchall()
        if res:
            return res[0][0]
        return None

    @staticmethod
    def get_last_charge(vin) -> Charge:
        conn = Database.get_db()
        res = conn.execute("SELECT * FROM battery WHERE VIN=? ORDER BY start_at DESC limit 1", (vin,)).fetchone()
        if res:
            return Charge(**dict_key_to_lower_case(**res))
        return None

    @staticmethod
    def get_charge(vin, start_at) -> Charge:
        conn = Database.get_db()
        res = conn.execute("SELECT * FROM battery WHERE VIN=? AND START_AT=? ORDER BY start_at DESC limit 1",
                           (vin, start_at,)).fetchone()
        if res:
            return Charge(**dict_key_to_lower_case(**res))
        return None

    @staticmethod
    def delete_charge(conn, charge: Charge):
        with conn.write_lock:
            conn.execute("DELETE FROM battery WHERE start_at=? AND VIN=?", (charge.start_at, charge.vin))
            conn.commit()

    @staticmethod
    def get_all_charge_without_price(conn) -> List[Charge]:
        # Chargings that did not end yet can't have a price
        res = conn.execute("SELECT * FROM battery WHERE price IS NULL AND stop_at IS NOT NULL").fetchall()
        charges = []
        for row in res:
            charges.append(Charge(**dict_key_to_lower_case(**row)))
        return charges

    @staticmethod
    def get_all_charge() -> List[Charge]:
        conn = Database.get_db()
        res = conn.execute("select * from battery ORDER BY start_at").fetchall()
        return res

    @staticmethod
    def update_charge(charge: Charge):
        # we don't need to update mileage, since it should be inserted at beginning of charge,
        # maybe in future this will be supported
        try:
            conn = Database.get_db()
            with conn.write_lock:
                res = conn.execute(
                    "UPDATE battery set stop_at=?, end_level=?, co2=?, kw=?, price=? WHERE start_at=? and VIN=?",
                    (charge.stop_at, charge.end_level, charge.co2, charge.kw, charge.price, charge.start_at,
                     charge.vin)).rowcount
                if res == 0:
                    logger.error("Can't find battery row to update")
                conn.commit()
        except sqlite3.IntegrityError:
            logger.warning("Ignore charge with invalid date: start_at=%s stop_at=%s vin=%s",
                           charge.start_at, charge.stop_at, charge.vin)
        finally:
            conn.close()
