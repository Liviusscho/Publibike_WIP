#!/usr/bin/env bash
# =============================================================================
#  pull-data.sh – auf deinem Mac ausfuehren: holt den neuesten Backup-Stand
#  aller Sammler in einen lokalen Ordner und entpackt die Datenbanken.
#
#     ./pull-data.sh livius@SERVER-IP            # -> ./daten/
#     ./pull-data.sh livius@SERVER-IP ~/Analyse  # anderer Zielordner
#
#  Braucht lokal: rsync und zstd  (brew install zstd)
# =============================================================================
set -euo pipefail
TARGET="${1:?Aufruf: ./pull-data.sh user@server-ip [zielordner]}"
DEST="${2:-./daten}"
mkdir -p "$DEST"

command -v zstd >/dev/null || { echo "Bitte zuerst installieren:  brew install zstd"; exit 1; }

echo "==> Lade Backups (archiviert + neuester Tagesstand) von $TARGET"
rsync -az "$TARGET:/srv/backups/archive/" "$DEST/.zst/"
rsync -az "$TARGET:/srv/backups/latest/"  "$DEST/.zst/"

echo "==> Entpacke"
find "$DEST/.zst" -name '*.zst' | while read -r f; do
  rel="${f#"$DEST/.zst/"}"; out="$DEST/${rel%.zst}"
  mkdir -p "$(dirname "$out")"
  if [[ ! -f "$out" || "$f" -nt "$out" ]]; then zstd -q -d -f "$f" -o "$out"; echo "   $rel"; fi
done
echo "Fertig: $DEST"
