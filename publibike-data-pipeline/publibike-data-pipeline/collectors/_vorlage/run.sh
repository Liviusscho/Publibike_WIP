#!/usr/bin/env bash
# Vorlage: Ordner kopieren (z. B. nach collectors/bluesky), anpassen, setup.sh erneut starten.
set -euo pipefail
cd "$(dirname "$0")"
# Die venv legt setup.sh automatisch an, wenn requirements.txt existiert.
exec .venv/bin/python collector.py
