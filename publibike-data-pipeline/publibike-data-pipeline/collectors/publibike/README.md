# PubliBike Velospot Scraper

Sammelt alle 5 Minuten den Status **aller PubliBike-Velospot-Stationen** in eine SQLite-Datenbank: verfügbare Velos je Station und Fahrzeugtyp (Velo, E-Bike, E-Scooter, Cargo), defekte und reservierte Fahrzeuge sowie die durchschnittliche Restreichweite der E-Fahrzeuge.

## Warum nicht die API aus dem Link?

`api.publibike.ch/v1/public/...` gehört zum alten PubliBike-System. Das wurde im Frühling 2026 durch «PubliBike Velospot» (neue App, neue Schlösser) ersetzt. Seither liefern alle alten Endpunkte nur noch leere Listen, auch der alte GBFS-Feed.

Die aktuellen Daten kommen über den **offiziellen GBFS-2.3-Feed `velospot` auf sharedmobility.ch** (Bundesamt für Energie):

```
https://sharedmobility.ch/v2/gbfs/velospot/gbfs
```

- **Zugang:** Der Feed braucht keinen API-Key, aber eine gültige E-Mail-Adresse im `Authorization`-Header.
- **Lizenz:** Open Data. Bei jeder Verwendung ist die Quelle anzugeben, z. B. «Quelle: BFE, sharedmobility.ch».
- **Abdeckung:** rund 35 Regionen, darunter Zürich, Bern, Basel, Lausanne, Fribourg, Biel und Tessin. Interne Testgruppen («X-…») werden mitgespeichert, aber in der Analyse-View ausgeblendet.

## Setup

Du brauchst nur Python 3.9 oder neuer. Es gibt keine Abhängigkeiten.

```bash
export SHAREDMOBILITY_EMAIL="deine@email.ch"
python3 publibike_scraper.py --db publibike.sqlite --log-file scraper.log
```

Das Skript läuft endlos und ruft immer 7 Sekunden nach jeder vollen 5-Minuten-Marke ab (:00, :05, :10 …). Stoppen kannst du es mit `Ctrl+C`; der laufende Abruf wird dabei sauber abgeschlossen.

| Option | Wirkung |
|---|---|
| `--db "data/publibike_%Y-%m.sqlite"` | eine Datei pro Monat (so läuft es auf dem Server) |
| `--interval 300` | Abrufintervall in Sekunden |
| `--no-vehicles` | `free_bike_status` weglassen (spart ca. 75 % Speicher, dafür fehlen Defekt- und Reichweitendaten) |
| `--save-raw raw/` | Rohdaten zusätzlich als gzip-JSON archivieren |
| `--meta-every 3600` | Stammdaten (Stationen, Regionen) jede Stunde auffrischen |
| `--once` | Nur ein Abruf, gedacht für cron/launchd |

### Dauerbetrieb auf dem Mac (launchd)

Der Mac muss dafür wach sein. Für lückenlose Zeitreihen ist ein Server, ein Raspberry Pi oder eine kleine Cloud-VM besser.

Lege `~/Library/LaunchAgents/ch.publibike.scraper.plist` an und passe die Pfade an:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>ch.publibike.scraper</string>
  <key>ProgramArguments</key><array>
    <string>/usr/bin/python3</string>
    <string>/Users/DEINNAME/publibike/publibike_scraper.py</string>
    <string>--db</string><string>/Users/DEINNAME/publibike/publibike.sqlite</string>
    <string>--log-file</string><string>/Users/DEINNAME/publibike/scraper.log</string>
  </array>
  <key>EnvironmentVariables</key><dict>
    <key>SHAREDMOBILITY_EMAIL</key><string>deine@email.ch</string>
  </dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
</dict></plist>
```

```bash
launchctl load ~/Library/LaunchAgents/ch.publibike.scraper.plist     # starten
launchctl unload ~/Library/LaunchAgents/ch.publibike.scraper.plist   # stoppen
```

### Alternative: cron (Linux-Server / Raspberry Pi)

```
*/5 * * * * SHAREDMOBILITY_EMAIL=deine@email.ch /usr/bin/python3 /pfad/publibike_scraper.py --once --db /pfad/publibike.sqlite --log-file /pfad/scraper.log
```

## Datenmodell

| Tabelle | Inhalt |
|---|---|
| `snapshots` | eine Zeile pro Abruf (Zeit UTC, `last_updated` des Feeds, Anzahl Stationen) |
| `station_status` | pro Snapshot × Station: verfügbare Fahrzeuge, renting/returning, `last_reported` |
| `station_vehicles` | pro Snapshot × Station × Fahrzeugtyp: verfügbar, gelistet, defekt, reserviert, Ø Reichweite in m. Free-floating E-Scooter stehen unter `station_id = '_free_floating'`. |
| `stations` | Stammdaten: Name, Koordinaten, Adresse, PLZ, Region, Kapazität |
| `station_changes` | Änderungen an Stammdaten mit Zeitstempel (vorher/nachher als JSON) |
| `regions`, `vehicle_types` | Lookup-Tabellen |
| **`v_station_status`** | View: Status + Stammdaten + Region, ohne Testgruppen. Der Einstiegspunkt für Analysen. |

Einzelne `bike_id`s werden bewusst nicht gespeichert. GBFS rotiert sie aus Datenschutzgründen, und für Analysen auf Stationsebene braucht es sie nicht.

Zwei Schutzmechanismen sind eingebaut: Hat sich der Feed seit dem letzten Abruf nicht verändert, wird kein doppelter Snapshot geschrieben. Netzwerkfehler werden dreimal mit Backoff wiederholt; danach läuft das Skript beim nächsten Intervall normal weiter.

## Speicherbedarf

Geschätzt mit ca. 1 600 Stationen und 288 Snapshots pro Tag:

- **Standard:** ca. 70 MB pro Tag, also rund 2 GB pro Monat
- **mit `--no-vehicles`:** ca. 17 MB pro Tag, also rund 0,5 GB pro Monat

## Auswertung mit pandas

```python
import sqlite3, pandas as pd

con = sqlite3.connect("publibike.sqlite")
df = pd.read_sql("""
    SELECT ts_utc, station_id, station_name, region, lat, lon,
           capacity, num_bikes_available
    FROM v_station_status
    WHERE region = 'Zürich'
""", con, parse_dates=["ts_utc"])
df["ts"] = df["ts_utc"].dt.tz_localize("UTC").dt.tz_convert("Europe/Zurich")

# Leerstand je Station: Anteil der Snapshots mit 0 verfügbaren Velos
empty_share = (df.assign(empty=df.num_bikes_available.eq(0))
                 .groupby(["station_id", "station_name"])["empty"].mean()
                 .sort_values(ascending=False))

# Typisches Tagesprofil im Netz (Summe verfügbarer Velos nach Uhrzeit)
profile = (df.groupby("ts")["num_bikes_available"].sum()
             .groupby(lambda t: t.strftime("%H:%M")).mean())
```

E-Bikes je Station im Zeitverlauf:

```sql
SELECT datetime(s.fetched_at,'unixepoch') AS ts_utc, v.station_id,
       v.n_available, v.n_disabled, v.avg_range_m
FROM station_vehicles v JOIN snapshots s USING(snapshot_id)
WHERE v.vehicle_type_id = 'ebike';
```
