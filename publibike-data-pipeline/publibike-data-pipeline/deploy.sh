#!/usr/bin/env bash
# =============================================================================
#  deploy.sh – auf deinem Mac ausfuehren: kopiert das Kit auf den Server
#  und startet dort setup.sh. Auch fuer jedes spaetere Update verwenden.
#
#     ./deploy.sh root@SERVER-IP              # allererstes Mal (je nach Anbieter
#     ./deploy.sh ubuntu@SERVER-IP            #  root, ubuntu oder debian)
#     ./deploy.sh livius@SERVER-IP            # danach immer so
#
#  Optional die Mail gleich mitgeben:
#     SHAREDMOBILITY_EMAIL=du@mail.ch ./deploy.sh root@SERVER-IP
# =============================================================================
set -euo pipefail
TARGET="${1:?Aufruf: ./deploy.sh user@server-ip}"
KIT="$(cd "$(dirname "$0")" && pwd)"

echo "==> Kopiere Kit nach $TARGET:~/server-kit/"
rsync -az --delete --exclude '.DS_Store' --exclude '__pycache__' --exclude '*.sqlite*' \
      --exclude '.git/' --exclude '.github/' --exclude 'tests/' --exclude 'daten/' \
      "$KIT/" "$TARGET:~/server-kit/"

echo "==> Starte setup.sh auf dem Server"
ENVVARS=""
[[ -n "${SHAREDMOBILITY_EMAIL:-}" ]] && ENVVARS="SHAREDMOBILITY_EMAIL=$(printf %q "$SHAREDMOBILITY_EMAIL")"
# Als root direkt, sonst via sudo (frische Debian-Images haben teils kein sudo)
ssh -t "$TARGET" "if [ \$(id -u) -eq 0 ]; then env $ENVVARS bash ~/server-kit/setup.sh ${SETUP_ARGS:-}; else sudo $ENVVARS bash ~/server-kit/setup.sh ${SETUP_ARGS:-}; fi"
