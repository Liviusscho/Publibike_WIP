#!/usr/bin/env bash
# Startet den PubliBike-Scraper (eine SQLite-Datei pro Monat).
# Konfiguration: /etc/collectors/publibike.env
set -euo pipefail
cd "$(dirname "$0")"
if [[ -z "${SHAREDMOBILITY_EMAIL:-}" ]]; then
  echo "SHAREDMOBILITY_EMAIL fehlt in /etc/collectors/publibike.env" >&2
  exit 2
fi
# PUBLIBIKE_ARGS absichtlich ohne Anfuehrungszeichen (mehrere Optionen moeglich)
# shellcheck disable=SC2086
exec /usr/bin/python3 publibike_scraper.py --db "data/publibike_%Y-%m.sqlite" ${PUBLIBIKE_ARGS:-}
