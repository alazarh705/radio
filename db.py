"""SQLite schema and queries for the radio ad monitoring tool.

Single SQLite database (no MySQL/Postgres). All public methods are guarded by a
re-entrant lock so the background monitor threads and the Streamlit UI thread
can share one connection safely (WAL mode).
"""

import os
import sqlite3
import threading
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

ADDIS = ZoneInfo("Africa/Addis_Ababa")


def now_utc_iso():
    return datetime.now(timezone.utc).isoformat()


def utc_to_local(utc_iso):
    """Convert an ISO-8601 UTC string to Ethiopia (Africa/Addis_Ababa, UTC+3)."""
    dt = datetime.fromisoformat(utc_iso)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(ADDIS)


class Database:
    _lock = threading.RLock()

    def __init__(self, db_path="radio_monitor.db"):
        self.db_path = db_path
        self.conn = sqlite3_connect(db_path)
        self.conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self):
        with self._lock:
            c = self.conn.cursor()
            c.executescript(
                """
                CREATE TABLE IF NOT EXISTS ads (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    duration_seconds REAL NOT NULL,
                    hash_count INTEGER NOT NULL,
                    source_file TEXT,
                    fingerprint_file TEXT,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS ad_hashes (
                    hash_value INTEGER NOT NULL,
                    ad_id INTEGER NOT NULL,
                    offset_frames INTEGER NOT NULL,
                    PRIMARY KEY (hash_value, ad_id, offset_frames)
                );
                CREATE INDEX IF NOT EXISTS idx_ad_hashes_hash ON ad_hashes(hash_value);
                CREATE INDEX IF NOT EXISTS idx_ad_hashes_ad ON ad_hashes(ad_id);

                CREATE TABLE IF NOT EXISTS stations (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL UNIQUE,
                    stream_url TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS detections (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    station_id INTEGER NOT NULL,
                    ad_id INTEGER NOT NULL,
                    detected_at_utc TEXT NOT NULL,
                    detected_at_local TEXT,
                    confidence REAL NOT NULL,
                    matched_hash_count INTEGER NOT NULL,
                    clip_path TEXT,
                    start_offset_seconds REAL,
                    FOREIGN KEY (station_id) REFERENCES stations(id),
                    FOREIGN KEY (ad_id) REFERENCES ads(id)
                );
                CREATE INDEX IF NOT EXISTS idx_detections_station ON detections(station_id);
                CREATE INDEX IF NOT EXISTS idx_detections_ad ON detections(ad_id);
                CREATE INDEX IF NOT EXISTS idx_detections_time ON detections(detected_at_utc);

                CREATE TABLE IF NOT EXISTS stream_gaps (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    station_id INTEGER NOT NULL,
                    gap_start_utc TEXT NOT NULL,
                    gap_end_utc TEXT,
                    duration_seconds REAL,
                    reason TEXT,
                    FOREIGN KEY (station_id) REFERENCES stations(id)
                );
                CREATE INDEX IF NOT EXISTS idx_stream_gaps_station ON stream_gaps(station_id);

                CREATE TABLE IF NOT EXISTS monitor_status (
                    station_id INTEGER PRIMARY KEY,
                    running INTEGER NOT NULL DEFAULT 0,
                    connected INTEGER NOT NULL DEFAULT 0,
                    seconds_processed REAL NOT NULL DEFAULT 0,
                    last_check_utc TEXT,
                    updated_at TEXT NOT NULL,
                    FOREIGN KEY (station_id) REFERENCES stations(id)
                );
                """
            )
            self.conn.commit()

    # ------------------------------------------------------------------ ads
    def add_ad(self, name, duration_seconds, hash_count, source_file=None,
               fingerprint_file=None):
        with self._lock:
            cur = self.conn.execute(
                "INSERT INTO ads (name, duration_seconds, hash_count, source_file, "
                "fingerprint_file, created_at) VALUES (?,?,?,?,?,?)",
                (name, float(duration_seconds), int(hash_count), source_file,
                 fingerprint_file, now_utc_iso()),
            )
            self.conn.commit()
            return cur.lastrowid

    def add_ad_hashes(self, ad_id, hashes):
        """hashes: iterable of (hash_int, offset_frame)."""
        rows = [(int(h), int(ad_id), int(o)) for h, o in hashes]
        with self._lock:
            self.conn.executemany(
                "INSERT OR IGNORE INTO ad_hashes (hash_value, ad_id, offset_frames) "
                "VALUES (?,?,?)",
                rows,
            )
            self.conn.commit()

    def get_ads(self):
        with self._lock:
            return self.conn.execute(
                "SELECT * FROM ads ORDER BY id DESC"
            ).fetchall()

    def get_ad(self, ad_id):
        with self._lock:
            return self.conn.execute(
                "SELECT * FROM ads WHERE id=?", (ad_id,)
            ).fetchone()

    def get_all_hashes(self):
        """hash_value -> list of (ad_id, offset_frames)."""
        with self._lock:
            rows = self.conn.execute(
                "SELECT hash_value, ad_id, offset_frames FROM ad_hashes"
            ).fetchall()
        m = {}
        for r in rows:
            m.setdefault(int(r["hash_value"]), []).append(
                (int(r["ad_id"]), int(r["offset_frames"]))
            )
        return m

    def delete_ad(self, ad_id):
        with self._lock:
            self.conn.execute("DELETE FROM ad_hashes WHERE ad_id=?", (ad_id,))
            self.conn.execute("DELETE FROM detections WHERE ad_id=?", (ad_id,))
            self.conn.execute("DELETE FROM ads WHERE id=?", (ad_id,))
            self.conn.commit()

    # ------------------------------------------------------------- stations
    def add_station(self, name, stream_url):
        with self._lock:
            cur = self.conn.execute(
                "INSERT INTO stations (name, stream_url, created_at) VALUES (?,?,?)",
                (name, stream_url, now_utc_iso()),
            )
            self.conn.commit()
            return cur.lastrowid

    def get_stations(self):
        with self._lock:
            return self.conn.execute(
                "SELECT * FROM stations ORDER BY name"
            ).fetchall()

    def get_station(self, station_id):
        with self._lock:
            return self.conn.execute(
                "SELECT * FROM stations WHERE id=?", (station_id,)
            ).fetchone()

    def delete_station(self, station_id):
        with self._lock:
            self.conn.execute("DELETE FROM detections WHERE station_id=?", (station_id,))
            self.conn.execute("DELETE FROM stream_gaps WHERE station_id=?", (station_id,))
            self.conn.execute("DELETE FROM monitor_status WHERE station_id=?", (station_id,))
            self.conn.execute("DELETE FROM stations WHERE id=?", (station_id,))
            self.conn.commit()

    # ---------------------------------------------------------- detections
    def add_detection(self, station_id, ad_id, detected_at_utc, confidence,
                      matched_hash_count, clip_path=None,
                      start_offset_seconds=None):
        local = utc_to_local(detected_at_utc)
        with self._lock:
            cur = self.conn.execute(
                "INSERT INTO detections (station_id, ad_id, detected_at_utc, "
                "detected_at_local, confidence, matched_hash_count, clip_path, "
                "start_offset_seconds) VALUES (?,?,?,?,?,?,?,?)",
                (station_id, ad_id, detected_at_utc, local.isoformat(),
                 float(confidence), int(matched_hash_count), clip_path,
                 start_offset_seconds),
            )
            self.conn.commit()
            return cur.lastrowid

    def get_detection(self, det_id):
        with self._lock:
            return self.conn.execute(
                "SELECT * FROM detections WHERE id=?", (det_id,)
            ).fetchone()

    def get_detections(self, station_id=None, ad_id=None, date_from=None,
                       date_to=None, limit=500):
        query = (
            "SELECT d.*, s.name AS station_name, a.name AS ad_name "
            "FROM detections d "
            "JOIN stations s ON s.id=d.station_id "
            "JOIN ads a ON a.id=d.ad_id WHERE 1=1"
        )
        params = []
        if station_id is not None:
            query += " AND d.station_id=?"
            params.append(station_id)
        if ad_id is not None:
            query += " AND d.ad_id=?"
            params.append(ad_id)
        if date_from:
            query += " AND date(d.detected_at_utc) >= date(?)"
            params.append(date_from)
        if date_to:
            query += " AND date(d.detected_at_utc) <= date(?)"
            params.append(date_to)
        query += " ORDER BY d.detected_at_utc DESC LIMIT ?"
        params.append(limit)
        with self._lock:
            return self.conn.execute(query, params).fetchall()

    def find_recent_detection(self, station_id, ad_id, within_seconds):
        """Most recent detection for (station, ad) within the last N seconds."""
        since = datetime.now(timezone.utc).timestamp() - float(within_seconds)
        since_iso = datetime.fromtimestamp(since, tz=timezone.utc).isoformat()
        with self._lock:
            return self.conn.execute(
                "SELECT * FROM detections WHERE station_id=? AND ad_id=? "
                "AND detected_at_utc >= ? ORDER BY detected_at_utc DESC LIMIT 1",
                (station_id, ad_id, since_iso),
            ).fetchone()

    def merge_detection(self, det_id, confidence, matched_hash_count,
                        detected_at_utc=None):
        """Keep the best score and (optionally) the earliest start time."""
        with self._lock:
            if detected_at_utc is not None:
                local = utc_to_local(detected_at_utc)
                self.conn.execute(
                    "UPDATE detections SET confidence=MAX(confidence,?), "
                    "matched_hash_count=MAX(matched_hash_count,?), "
                    "detected_at_utc=?, detected_at_local=? WHERE id=?",
                    (float(confidence), int(matched_hash_count), detected_at_utc,
                     local.isoformat(), det_id),
                )
            else:
                self.conn.execute(
                    "UPDATE detections SET confidence=MAX(confidence,?), "
                    "matched_hash_count=MAX(matched_hash_count,?) WHERE id=?",
                    (float(confidence), int(matched_hash_count), det_id),
                )
            self.conn.commit()

    # ---------------------------------------------------------- stream gaps
    def add_stream_gap(self, station_id, gap_start_utc, gap_end_utc,
                       duration_seconds, reason):
        with self._lock:
            self.conn.execute(
                "INSERT INTO stream_gaps (station_id, gap_start_utc, gap_end_utc, "
                "duration_seconds, reason) VALUES (?,?,?,?,?)",
                (station_id, gap_start_utc, gap_end_utc,
                 float(duration_seconds), reason),
            )
            self.conn.commit()

    def get_stream_gaps(self, station_id=None, limit=200):
        query = (
            "SELECT g.*, s.name AS station_name FROM stream_gaps g "
            "JOIN stations s ON s.id=g.station_id WHERE 1=1"
        )
        params = []
        if station_id is not None:
            query += " AND g.station_id=?"
            params.append(station_id)
        query += " ORDER BY g.gap_start_utc DESC LIMIT ?"
        params.append(limit)
        with self._lock:
            return self.conn.execute(query, params).fetchall()

    # ------------------------------------------------------- monitor status
    def set_status(self, station_id, running, connected, seconds_processed,
                   last_check_utc):
        with self._lock:
            self.conn.execute(
                "INSERT INTO monitor_status (station_id, running, connected, "
                "seconds_processed, last_check_utc, updated_at) "
                "VALUES (?,?,?,?,?,?) "
                "ON CONFLICT(station_id) DO UPDATE SET running=excluded.running, "
                "connected=excluded.connected, "
                "seconds_processed=excluded.seconds_processed, "
                "last_check_utc=excluded.last_check_utc, "
                "updated_at=excluded.updated_at",
                (station_id, int(running), int(connected),
                 float(seconds_processed), last_check_utc, now_utc_iso()),
            )
            self.conn.commit()

    def get_status(self, station_id):
        with self._lock:
            return self.conn.execute(
                "SELECT * FROM monitor_status WHERE station_id=?", (station_id,)
            ).fetchone()

    def clear_status(self, station_id):
        with self._lock:
            self.conn.execute(
                "DELETE FROM monitor_status WHERE station_id=?", (station_id,)
            )
            self.conn.commit()

    def close(self):
        with self._lock:
            self.conn.close()


def sqlite3_connect(db_path):
    os.makedirs(os.path.dirname(os.path.abspath(db_path)) or ".", exist_ok=True)
    conn = sqlite3.connect(db_path, check_same_thread=False)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn
