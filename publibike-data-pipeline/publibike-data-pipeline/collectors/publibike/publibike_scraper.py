#!/usr/bin/env python3
"""
PubliBike Velospot Scraper
==========================

Sammelt alle 5 Minuten den Status aller PubliBike-Velospot-Stationen
(verfuegbare Velos/E-Bikes/E-Scooter/Cargo-Bikes je Station) und speichert
alles in einer SQLite-Datenbank.

Quelle
------
Offizieller GBFS-2.3-Feed "velospot" auf sharedmobility.ch (Bundesamt fuer
Energie BFE). Das ist seit dem Systemwechsel 2026 der Feed von
"PubliBike Velospot". Die alte API (api.publibike.ch/v1/public/...) liefert
seit der Abschaltung des alten Systems nur noch leere Listen.

    https://sharedmobility.ch/v2/gbfs/velospot/gbfs

Zugriff: Der Feed verlangt eine gueltige E-Mail-Adresse im
Authorization-Header (kein API-Key). Lizenz: Open Data, Quellenangabe
erforderlich ("Quelle: BFE, sharedmobility.ch").

Nur Python-Standardbibliothek, keine Installation noetig (Python >= 3.9).

Beispiele
---------
    # Dauerbetrieb, alle 5 Minuten (auf die Uhr ausgerichtet: :00, :05, :10 ...)
    export SHAREDMOBILITY_EMAIL="du@example.com"
    python3 publibike_scraper.py --db publibike.sqlite

    # Eine Datei pro Monat (empfohlen fuer Dauerbetrieb auf dem Server)
    python3 publibike_scraper.py --db "data/publibike_%Y-%m.sqlite"

    # Ein einzelner Durchlauf (fuer cron / launchd)
    python3 publibike_scraper.py --db publibike.sqlite --once

    # Zusaetzlich die Rohdaten (gzip-JSON) archivieren
    python3 publibike_scraper.py --db publibike.sqlite --save-raw raw/
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import logging
import os
import signal
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.request
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

BASE_URL = "https://sharedmobility.ch/v2/gbfs/velospot"
FREE_FLOATING = "_free_floating"  # Pseudo-Station fuer Fahrzeuge ohne station_id

log = logging.getLogger("publibike")

SCHEMA = """
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;

CREATE TABLE IF NOT EXISTS regions (
    region_id   TEXT PRIMARY KEY,
    name        TEXT,
    is_test     INTEGER,          -- 1 = interne Test-/Systemgruppe ("X-...")
    updated_at  INTEGER
);

CREATE TABLE IF NOT EXISTS vehicle_types (
    vehicle_type_id   TEXT PRIMARY KEY,
    name              TEXT,
    form_factor       TEXT,
    propulsion_type   TEXT,
    max_range_meters  REAL,
    updated_at        INTEGER
);

CREATE TABLE IF NOT EXISTS stations (
    station_id          TEXT PRIMARY KEY,
    name                TEXT,
    short_name          TEXT,
    lat                 REAL,
    lon                 REAL,
    address             TEXT,
    post_code           TEXT,
    region_id           TEXT,
    capacity            INTEGER,
    is_virtual_station  INTEGER,
    first_seen          INTEGER,
    last_seen           INTEGER,
    info_hash           TEXT
);

-- Aenderungen an Stammdaten (Name, Lage, Kapazitaet ...) mit Zeitstempel
CREATE TABLE IF NOT EXISTS station_changes (
    station_id  TEXT,
    changed_at  INTEGER,
    old_json    TEXT,
    new_json    TEXT
);

-- Ein Eintrag pro erfolgreichem Abruf
CREATE TABLE IF NOT EXISTS snapshots (
    snapshot_id         INTEGER PRIMARY KEY AUTOINCREMENT,
    fetched_at          INTEGER NOT NULL,   -- Unix-Sekunden, UTC
    feed_last_updated   INTEGER UNIQUE,     -- last_updated aus dem Feed
    n_stations          INTEGER,
    n_vehicles_listed   INTEGER,
    duration_ms         INTEGER
);

-- Status je Station und Snapshot
CREATE TABLE IF NOT EXISTS station_status (
    snapshot_id          INTEGER NOT NULL,
    station_id           TEXT NOT NULL,
    num_bikes_available  INTEGER,
    num_docks_available  INTEGER,
    is_installed         INTEGER,
    is_renting           INTEGER,
    is_returning         INTEGER,
    last_reported        INTEGER,
    PRIMARY KEY (snapshot_id, station_id)
) WITHOUT ROWID;

-- Fahrzeuge je Station, Typ und Snapshot (Long-Format)
--   n_available : Zaehlung aus station_status (vehicle_types_available)
--   n_listed    : Fahrzeuge in free_bike_status an dieser Station
--   n_disabled / n_reserved / avg_range_m : aus free_bike_status
CREATE TABLE IF NOT EXISTS station_vehicles (
    snapshot_id      INTEGER NOT NULL,
    station_id       TEXT NOT NULL,
    vehicle_type_id  TEXT NOT NULL,
    n_available      INTEGER,
    n_listed         INTEGER,
    n_disabled       INTEGER,
    n_reserved       INTEGER,
    avg_range_m      REAL,
    PRIMARY KEY (snapshot_id, station_id, vehicle_type_id)
) WITHOUT ROWID;

CREATE INDEX IF NOT EXISTS idx_status_station   ON station_status(station_id, snapshot_id);
CREATE INDEX IF NOT EXISTS idx_vehicles_station ON station_vehicles(station_id, snapshot_id);
CREATE INDEX IF NOT EXISTS idx_snapshots_time   ON snapshots(fetched_at);

-- Bequeme Analyse-Sicht: Status + Stammdaten + Region, ohne Testgruppen
CREATE VIEW IF NOT EXISTS v_station_status AS
SELECT
    datetime(s.fetched_at, 'unixepoch')  AS ts_utc,
    s.fetched_at,
    ss.station_id,
    st.name                AS station_name,
    r.name                 AS region,
    st.lat, st.lon,
    st.capacity,
    st.is_virtual_station,
    ss.num_bikes_available,
    ss.num_docks_available,
    ss.is_installed, ss.is_renting, ss.is_returning,
    ss.last_reported
FROM station_status ss
JOIN snapshots s       ON s.snapshot_id = ss.snapshot_id
LEFT JOIN stations st  ON st.station_id = ss.station_id
LEFT JOIN regions r    ON r.region_id   = st.region_id
WHERE COALESCE(r.is_test, 0) = 0;
"""


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #
class AuthError(RuntimeError):
    pass


def fetch_json(feed: str, email: str, timeout: int = 30, retries: int = 3) -> dict:
    """Laedt einen GBFS-Teilfeed, mit Retries und exponentiellem Backoff."""
    url = f"{BASE_URL}/{feed}"
    headers = {
        "Authorization": email,
        "Accept": "application/json",
        "Accept-Encoding": "gzip",
        "User-Agent": f"publibike-scraper/1.0 (research; {email})",
    }
    last_err: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = resp.read()
                if resp.headers.get("Content-Encoding") == "gzip":
                    body = gzip.decompress(body)
            return json.loads(body)
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                raise AuthError(
                    f"{feed}: HTTP {e.code} – ist eine gueltige E-Mail als "
                    "Authorization gesetzt (--email / SHAREDMOBILITY_EMAIL)?"
                ) from e
            last_err = e
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError) as e:
            last_err = e
        wait = 5 * 2 ** (attempt - 1)  # 5 s, 10 s, 20 s
        log.warning("%s: Versuch %d/%d fehlgeschlagen (%s) – neuer Versuch in %d s",
                    feed, attempt, retries, last_err, wait)
        if attempt < retries:
            time.sleep(wait)
    raise RuntimeError(f"{feed}: alle {retries} Versuche fehlgeschlagen: {last_err}")


# --------------------------------------------------------------------------- #
# Hilfsfunktionen
# --------------------------------------------------------------------------- #
def to_unix_s(v) -> int | None:
    """GBFS-Zeitstempel normalisieren (manche Feeds liefern Millisekunden)."""
    if v is None:
        return None
    try:
        v = int(float(v))
    except (TypeError, ValueError):
        return None
    return v // 1000 if v > 10**11 else v


def b(v) -> int | None:
    return None if v is None else int(bool(v))


def save_raw(raw_dir: Path | None, feed: str, payload: dict, ts: int) -> None:
    if raw_dir is None:
        return
    dt = datetime.fromtimestamp(ts, tz=timezone.utc)
    folder = raw_dir / dt.strftime("%Y-%m-%d")
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{feed}_{dt.strftime('%H%M%S')}Z.json.gz"
    with gzip.open(path, "wt", encoding="utf-8") as f:
        json.dump(payload, f, separators=(",", ":"))


# --------------------------------------------------------------------------- #
# Stammdaten (Regionen, Fahrzeugtypen, Stationen)
# --------------------------------------------------------------------------- #
def refresh_metadata(conn: sqlite3.Connection, email: str) -> None:
    now = int(time.time())

    regions = fetch_json("system_regions", email).get("data", {}).get("regions", [])
    conn.executemany(
        """INSERT INTO regions(region_id, name, is_test, updated_at) VALUES (?,?,?,?)
           ON CONFLICT(region_id) DO UPDATE SET
             name=excluded.name, is_test=excluded.is_test, updated_at=excluded.updated_at""",
        [(str(r.get("region_id")), r.get("name"),
          int(str(r.get("name", "")).startswith("X-")), now) for r in regions],
    )

    vtypes = fetch_json("vehicle_types", email).get("data", {}).get("vehicle_types", [])
    conn.executemany(
        """INSERT INTO vehicle_types VALUES (?,?,?,?,?,?)
           ON CONFLICT(vehicle_type_id) DO UPDATE SET
             name=excluded.name, form_factor=excluded.form_factor,
             propulsion_type=excluded.propulsion_type,
             max_range_meters=excluded.max_range_meters, updated_at=excluded.updated_at""",
        [(v.get("vehicle_type_id"), v.get("name"), v.get("form_factor"),
          v.get("propulsion_type"), v.get("max_range_meters"), now) for v in vtypes],
    )

    stations = fetch_json("station_information", email).get("data", {}).get("stations", [])
    existing = {sid: h for sid, h in conn.execute("SELECT station_id, info_hash FROM stations")}
    n_new = n_changed = 0
    for s in stations:
        sid = str(s.get("station_id"))
        rec = {
            "name": s.get("name"),
            "short_name": s.get("short_name"),
            "lat": s.get("lat"),
            "lon": s.get("lon"),
            "address": s.get("address"),
            "post_code": s.get("post_code"),
            "region_id": None if s.get("region_id") in (None, "") else str(s.get("region_id")),
            "capacity": s.get("capacity"),
            "is_virtual_station": b(s.get("is_virtual_station")),
        }
        h = hashlib.sha1(json.dumps(rec, sort_keys=True).encode()).hexdigest()
        if sid not in existing:
            n_new += 1
            conn.execute(
                """INSERT INTO stations VALUES
                   (:sid,:name,:short_name,:lat,:lon,:address,:post_code,:region_id,
                    :capacity,:is_virtual_station,:now,:now,:h)""",
                {**rec, "sid": sid, "now": now, "h": h},
            )
        else:
            if existing[sid] != h:
                n_changed += 1
                old = conn.execute(
                    """SELECT name, short_name, lat, lon, address, post_code, region_id,
                              capacity, is_virtual_station FROM stations WHERE station_id=?""",
                    (sid,),
                ).fetchone()
                old_rec = dict(zip(rec.keys(), old))
                conn.execute("INSERT INTO station_changes VALUES (?,?,?,?)",
                             (sid, now, json.dumps(old_rec), json.dumps(rec)))
            conn.execute(
                """UPDATE stations SET name=:name, short_name=:short_name, lat=:lat, lon=:lon,
                     address=:address, post_code=:post_code, region_id=:region_id,
                     capacity=:capacity, is_virtual_station=:is_virtual_station,
                     last_seen=:now, info_hash=:h WHERE station_id=:sid""",
                {**rec, "sid": sid, "now": now, "h": h},
            )
    conn.commit()
    log.info("Stammdaten: %d Regionen, %d Fahrzeugtypen, %d Stationen (%d neu, %d geaendert)",
             len(regions), len(vtypes), len(stations), n_new, n_changed)


# --------------------------------------------------------------------------- #
# Snapshot
# --------------------------------------------------------------------------- #
def collect_snapshot(conn: sqlite3.Connection, email: str, with_vehicles: bool = True,
                     raw_dir: Path | None = None) -> int | None:
    t0 = time.time()
    fetched_at = int(t0)

    status = fetch_json("station_status", email)
    feed_ts = to_unix_s(status.get("last_updated"))
    stations = status.get("data", {}).get("stations", [])

    if not stations:
        log.warning("station_status enthaelt 0 Stationen – Snapshot uebersprungen")
        return None

    if feed_ts is not None and conn.execute(
            "SELECT 1 FROM snapshots WHERE feed_last_updated=?", (feed_ts,)).fetchone():
        log.info("Feed unveraendert seit letztem Abruf (last_updated=%s) – uebersprungen", feed_ts)
        return None

    bikes: list[dict] = []
    if with_vehicles:
        fbs = fetch_json("free_bike_status", email)
        bikes = fbs.get("data", {}).get("bikes", [])

    save_raw(raw_dir, "station_status", status, fetched_at)
    if with_vehicles:
        save_raw(raw_dir, "free_bike_status", fbs, fetched_at)

    # Fahrzeug-Aggregate je (Station, Typ) aus free_bike_status.
    # Einzelne bike_ids werden bewusst NICHT gespeichert (GBFS rotiert sie
    # aus Datenschutzgruenden; fuer Stationsanalysen braucht es sie nicht).
    agg: dict[tuple[str, str], dict] = defaultdict(
        lambda: {"n": 0, "dis": 0, "res": 0, "rsum": 0.0, "rn": 0})
    for bk in bikes:
        sid = str(bk.get("station_id") or FREE_FLOATING)
        vt = str(bk.get("vehicle_type_id") or "unknown")
        a = agg[(sid, vt)]
        a["n"] += 1
        a["dis"] += int(bool(bk.get("is_disabled")))
        a["res"] += int(bool(bk.get("is_reserved")))
        rng = bk.get("current_range_meters")
        if rng is not None and rng > 0:
            a["rsum"] += float(rng)
            a["rn"] += 1

    cur = conn.execute(
        """INSERT INTO snapshots(fetched_at, feed_last_updated, n_stations, n_vehicles_listed)
           VALUES (?,?,?,?)""",
        (fetched_at, feed_ts, len(stations), len(bikes) if with_vehicles else None),
    )
    snap_id = cur.lastrowid

    status_rows = []
    veh_rows: dict[tuple[str, str], list] = {}
    for s in stations:
        sid = str(s.get("station_id"))
        status_rows.append((
            snap_id, sid,
            s.get("num_bikes_available"),
            s.get("num_docks_available"),
            b(s.get("is_installed")), b(s.get("is_renting")), b(s.get("is_returning")),
            to_unix_s(s.get("last_reported")),
        ))
        for vt in s.get("vehicle_types_available") or []:
            key = (sid, str(vt.get("vehicle_type_id")))
            veh_rows[key] = [snap_id, key[0], key[1], vt.get("count"), None, None, None, None]

    for (sid, vt), a in agg.items():
        row = veh_rows.setdefault((sid, vt), [snap_id, sid, vt, None, None, None, None, None])
        row[4] = a["n"]
        row[5] = a["dis"]
        row[6] = a["res"]
        row[7] = round(a["rsum"] / a["rn"], 1) if a["rn"] else None

    # Zeilen ohne jede Information weglassen (Typ an Station nicht vorhanden)
    veh_list = [r for r in veh_rows.values() if (r[3] or 0) > 0 or (r[4] or 0) > 0]

    conn.executemany("INSERT INTO station_status VALUES (?,?,?,?,?,?,?,?)", status_rows)
    conn.executemany("INSERT INTO station_vehicles VALUES (?,?,?,?,?,?,?,?)", veh_list)
    duration_ms = int((time.time() - t0) * 1000)
    conn.execute("UPDATE snapshots SET duration_ms=? WHERE snapshot_id=?", (duration_ms, snap_id))
    conn.commit()

    n_avail = sum((r[2] or 0) for r in status_rows)
    log.info("Snapshot #%d: %d Stationen, %d Fahrzeuge verfuegbar, %d gelistet (%d ms)",
             snap_id, len(status_rows), n_avail, len(bikes), duration_ms)
    return snap_id


# --------------------------------------------------------------------------- #
# Hauptprogramm
# --------------------------------------------------------------------------- #
def open_db(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA)
    return conn


def run(args: argparse.Namespace) -> int:
    raw_dir = Path(args.save_raw) if args.save_raw else None
    stop = threading.Event()
    conn: sqlite3.Connection | None = None
    db_path: Path | None = None

    def _stop(signum, _frame):
        log.info("Signal %s empfangen – beende nach laufendem Abruf", signum)
        stop.set()

    signal.signal(signal.SIGINT, _stop)
    signal.signal(signal.SIGTERM, _stop)

    last_meta = 0.0
    fails = 0
    while not stop.is_set():
        try:
            # --db darf strftime-Platzhalter enthalten (z. B. publibike_%Y-%m.sqlite):
            # dann wird zum Monatswechsel automatisch eine neue Datei begonnen.
            path = Path(datetime.now().strftime(args.db))
            if path != db_path:
                if conn is not None:
                    conn.close()
                path.parent.mkdir(parents=True, exist_ok=True)
                conn = open_db(path)
                db_path = path
                last_meta = 0.0  # neue Datei -> Stammdaten sofort laden
                log.info("Datenbank: %s", path)

            meta_due = time.time() - last_meta >= args.meta_every
            if args.once:
                # Stammdaten nur auffrischen, wenn aelter als --meta-every
                row = conn.execute("SELECT MAX(last_seen) FROM stations").fetchone()
                meta_due = row[0] is None or time.time() - row[0] >= args.meta_every
            if meta_due:
                refresh_metadata(conn, args.email)
                last_meta = time.time()
            collect_snapshot(conn, args.email, with_vehicles=not args.no_vehicles,
                             raw_dir=raw_dir)
            fails = 0
        except AuthError as e:
            log.error("%s", e)
            return 2
        except Exception as e:  # noqa: BLE001 – Dauerbetrieb soll weiterlaufen
            fails += 1
            log.error("Abruf fehlgeschlagen (%d in Folge): %s", fails, e)
            if args.once:
                return 1

        if args.once:
            break

        # Auf das naechste Intervall der Uhr warten (z. B. :00, :05, :10 ... + Offset)
        now = time.time()
        nxt = (now // args.interval + 1) * args.interval + args.offset
        stop.wait(max(0.0, nxt - now))

    if conn is not None:
        conn.close()
    return 0


def main() -> int:
    p = argparse.ArgumentParser(description="PubliBike Velospot Scraper (GBFS via sharedmobility.ch)")
    p.add_argument("--db", default="publibike.sqlite",
                   help="Pfad zur SQLite-Datenbank; strftime-Platzhalter erlaubt, "
                        "z. B. data/publibike_%%Y-%%m.sqlite fuer eine Datei pro Monat")
    p.add_argument("--email", default=os.environ.get("SHAREDMOBILITY_EMAIL"),
                   help="E-Mail fuer den Authorization-Header (oder env SHAREDMOBILITY_EMAIL)")
    p.add_argument("--interval", type=int, default=300, help="Intervall in Sekunden (Default 300)")
    p.add_argument("--offset", type=int, default=7,
                   help="Sekunden nach der vollen 5-Minuten-Marke abrufen (Default 7)")
    p.add_argument("--meta-every", type=int, default=3600,
                   help="Stammdaten alle N Sekunden auffrischen (Default 3600)")
    p.add_argument("--no-vehicles", action="store_true",
                   help="free_bike_status nicht abrufen (spart ~1.8 MB pro Abruf)")
    p.add_argument("--save-raw", metavar="DIR", help="Rohdaten zusaetzlich als gzip-JSON ablegen")
    p.add_argument("--once", action="store_true", help="Nur ein Abruf (fuer cron/launchd)")
    p.add_argument("--log-file", help="Zusaetzlich in diese Datei loggen")
    args = p.parse_args()

    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stdout)]
    if args.log_file:
        handlers.append(logging.FileHandler(args.log_file, encoding="utf-8"))
    logging.basicConfig(level=logging.INFO, handlers=handlers,
                        format="%(asctime)s %(levelname)s %(message)s")

    if not args.email or "@" not in args.email:
        p.error("Bitte eine E-Mail-Adresse angeben: --email du@example.com "
                "oder export SHAREDMOBILITY_EMAIL=du@example.com")
    if args.interval < 60:
        p.error("Intervall unter 60 s ist nicht sinnvoll (Feed-TTL = 60 s)")

    return run(args)


if __name__ == "__main__":
    sys.exit(main())
