"""
Vorlage fuer einen neuen Sammler (z. B. Bluesky oder X).

Konventionen, damit alles mit dem Server-Setup zusammenspielt:
  * Daten nur nach ./data/ schreiben (einziger beschreibbarer Ort des Dienstes)
  * SQLite-Dateien (*.sqlite) werden automatisch gesichert; gerne eine pro Monat
  * Tabelle "snapshots" mit Spalte fetched_at (Unix-Sekunden) -> collectors-status
    zeigt dann an, wie alt der letzte Abruf ist
  * Secrets (Tokens, Passwoerter) nur ueber /etc/collectors/<name>.env,
    hier via os.environ lesen – nie in den Code schreiben
  * Fehlende Konfiguration: mit Exit-Code 2 beenden (dann kein Neustart-Loop)
  * Logging auf stdout -> landet in journalctl -u collector@<name>
"""
import logging
import os
import signal
import sqlite3
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                    stream=sys.stdout)
log = logging.getLogger("collector")

TOKEN = os.environ.get("API_TOKEN")  # in /etc/collectors/<name>.env setzen
INTERVAL = int(os.environ.get("INTERVAL_SECONDS", "300"))

stop = threading.Event()
signal.signal(signal.SIGTERM, lambda *_: stop.set())
signal.signal(signal.SIGINT, lambda *_: stop.set())


def open_db() -> sqlite3.Connection:
    path = Path(datetime.now().strftime("data/daten_%Y-%m.sqlite"))
    path.parent.mkdir(exist_ok=True)
    conn = sqlite3.connect(path)
    conn.executescript("""
        PRAGMA journal_mode = WAL;
        CREATE TABLE IF NOT EXISTS snapshots (
            snapshot_id INTEGER PRIMARY KEY AUTOINCREMENT,
            fetched_at  INTEGER NOT NULL,
            n_items     INTEGER
        );
        -- TODO: eigene Tabellen
    """)
    return conn


def collect_once(conn: sqlite3.Connection) -> None:
    items: list = []  # TODO: Daten abrufen
    conn.execute("INSERT INTO snapshots(fetched_at, n_items) VALUES (?, ?)",
                 (int(time.time()), len(items)))
    conn.commit()
    log.info("%d Eintraege gespeichert", len(items))


def main() -> int:
    if not TOKEN:
        log.error("API_TOKEN fehlt in /etc/collectors/<name>.env")
        return 2
    while not stop.is_set():
        conn = None
        try:
            conn = open_db()
            collect_once(conn)
        except Exception as e:  # noqa: BLE001
            log.exception("Abruf fehlgeschlagen: %s", e)
        finally:
            if conn is not None:
                conn.close()
        stop.wait(INTERVAL)
    return 0


if __name__ == "__main__":
    sys.exit(main())
