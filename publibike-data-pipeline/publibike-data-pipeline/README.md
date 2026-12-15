# PubliBike Data Pipeline

An automated pipeline that archives real-time availability at every PubliBike Velospot station in Switzerland every five minutes. A Python scraper on a hardened Oracle Cloud server stores the open GBFS feed in SQLite. The archive supports analysis of urban mobility patterns, footfall proxies, weather effects and the impact of offline marketing.

---

## Why this exists

The public PubliBike API (`api.publibike.ch/v1/public/...`) went quiet after PubliBike moved to its new "Velospot" platform in spring 2026: every endpoint now returns empty lists. The live data still exists, but only in the official **GBFS 2.3 feed `velospot`** published by the Swiss Federal Office of Energy on [sharedmobility.ch](https://sharedmobility.ch).

That feed shows only the current state. This project turns it into a **continuous historical time series**, which is the part nobody else keeps.

## Features

- **Complete coverage:** every station in every region (Zürich, Bern, Basel, Lausanne and others) every 5 minutes, aligned to the clock.
- **Per vehicle type:** bike, e-bike, e-scooter and cargo bike, including disabled and reserved vehicles and the mean remaining e-range.
- **Change history:** changes to station master data are logged with timestamps.
- **No duplicate snapshots** when the feed has not changed, and **retries with backoff** on network errors.
- **Privacy by design:** individual vehicle IDs are not stored; GBFS rotates them anyway.
- **Zero dependencies:** the scraper uses only the Python standard library.
- **Server kit included:** a one-command deployment hardens a fresh Ubuntu VM and installs everything:
  - SSH keys only, fail2ban, automatic security updates
  - each collector as a sandboxed `systemd` service
  - nightly SQLite backups with an optional encrypted off-site copy via rclone
  - a status command
- **Extensible:** a template for adding more collectors (e.g. Bluesky, X).

## Architecture

```
            sharedmobility.ch (GBFS 2.3, feed "velospot")
                              │  every 5 min
                              ▼
┌──────────────────────── Cloud VM (Ubuntu 24.04) ────────────────────────┐
│  collector@publibike.service ──► /srv/collectors/publibike/data/        │
│      publibike_scraper.py           publibike_2026-12.sqlite  (1/month) │
│  collector@<other>.service   ──► /srv/collectors/<other>/data/          │
│                                                                         │
│  collectors-backup.timer (03:15) ──► /srv/backups ──► rclone (optional) │
└─────────────────────────────────────────────────────────────────────────┘
                              │  ./pull-data.sh
                              ▼
                    local analysis (pandas, SQL)
```

## Quick start

### Run locally (no server needed)
```bash
export SHAREDMOBILITY_EMAIL="you@example.com"   # the feed requires a valid e-mail as Authorization
python3 collectors/publibike/publibike_scraper.py --db "data/publibike_%Y-%m.sqlite"
```

### Deploy to a server
```bash
git clone https://github.com/<you>/publibike-data-pipeline.git
cd publibike-data-pipeline
chmod +x *.sh
SHAREDMOBILITY_EMAIL="you@example.com" ./deploy.sh ubuntu@<server-ip>
```
Then check everything with `ssh <user>@<server-ip> collectors-status`.

The step-by-step guide in German covers choosing a provider, Oracle Cloud specifics, backups and troubleshooting: [`docs/setup-guide-de.md`](docs/setup-guide-de.md).

## Data model

| Table / view | Content |
|---|---|
| `snapshots` | one row per fetch (UTC timestamp, feed `last_updated`, station count) |
| `station_status` | per snapshot × station: vehicles available, renting/returning flags |
| `station_vehicles` | per snapshot × station × vehicle type: available, listed, disabled, reserved, mean range |
| `stations` | master data: name, coordinates, address, postcode, region, capacity |
| `station_changes` | timestamped before/after log of master-data changes |
| `regions`, `vehicle_types` | lookup tables |
| **`v_station_status`** | analysis view: status + master data + region, excluding internal test groups |

```python
import glob, sqlite3, pandas as pd

df = pd.concat(
    pd.read_sql("SELECT * FROM v_station_status WHERE region = 'Zürich'", sqlite3.connect(f))
    for f in sorted(glob.glob("daten/publibike/publibike_*.sqlite"))
)
```

**Storage** (approx. 1,600 stations, 288 snapshots per day):
- full data: ~70 MB per day
- `--no-vehicles`: ~17 MB per day

## Analytical caveats

- **Net flows only:** station-level net changes are observed, not individual trips (origin and destination).
- **Rebalancing:** operator trucks show up as demand spikes and must be filtered out.
- **Selection bias:** the data reflects PubliBike users only.

## Tests

```bash
python -m unittest discover -s tests -v
```
The tests run fully offline against a local fake GBFS server. CI also runs `shellcheck` on all scripts.

## Repository layout

```
collectors/publibike/   scraper, start script, config template
collectors/_vorlage/    template for new collectors
bin/                    collectors-status, collectors-backup
systemd/                service and timer units
setup.sh                server provisioning (idempotent)
deploy.sh, pull-data.sh run on your laptop
tests/                  offline unit tests
docs/                   detailed setup guide (German)
```

## Data source & license

- **Data:** Swiss Federal Office of Energy (SFOE/BFE), [sharedmobility.ch](https://sharedmobility.ch), feed `velospot`. Open use, including commercial use, **with attribution required**. Please credit "Source: SFOE, sharedmobility.ch" in any publication.
- **Code:** MIT, see [LICENSE](LICENSE).
