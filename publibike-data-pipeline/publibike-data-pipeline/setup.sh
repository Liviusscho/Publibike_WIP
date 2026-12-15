#!/usr/bin/env bash
# =============================================================================
#  setup.sh – richtet eine frische Ubuntu-24.04- / Debian-12-VM als
#  Datensammel-Server ein. Kann gefahrlos mehrfach ausgefuehrt werden;
#  bei Updates (neuer Scraper-Code) einfach erneut starten.
#
#  Aufruf (auf dem Server, im entpackten Kit-Ordner):
#     sudo bash setup.sh                      # Admin-User "livius"
#     sudo bash setup.sh --user anna          # anderer Admin-User
#     sudo SHAREDMOBILITY_EMAIL=du@mail.ch bash setup.sh   # Mail gleich setzen
#
#  Was passiert:
#    1. System-Updates, Grundpakete, Zeitzone Europe/Zurich, Swap
#    2. Admin-User mit deinem SSH-Key, Root-Login und Passwort-Login aus
#    3. Firewall (nur SSH offen), fail2ban, automatische Sicherheitsupdates
#    4. System-User "collector", Ordner /srv/collectors/<name>/data
#    5. Sammler aus ./collectors/ installieren und als systemd-Dienst starten
#    6. Naechtliches Backup (03:15) + Befehl "collectors-status"
# =============================================================================
set -euo pipefail

ADMIN_USER="livius"
while [[ $# -gt 0 ]]; do
  case "$1" in
    --user) ADMIN_USER="$2"; shift 2 ;;
    -h|--help) sed -n '2,22p' "$0"; exit 0 ;;
    *) echo "Unbekannte Option: $1"; exit 1 ;;
  esac
done

KIT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
COLLECTORS_ROOT="/srv/collectors"
BACKUP_ROOT="/srv/backups"
ENV_DIR="/etc/collectors"
SVC_USER="collector"

[[ $EUID -eq 0 ]] || { echo "Bitte mit sudo bzw. als root ausfuehren."; exit 1; }
. /etc/os-release
case "${ID:-}" in ubuntu|debian) ;; *) echo "Getestet fuer Ubuntu/Debian, gefunden: ${ID:-?}"; exit 1 ;; esac

step() { printf '\n\033[1;34m==> %s\033[0m\n' "$*"; }
warn() { printf '\033[1;33m!!  %s\033[0m\n' "$*"; }
ok()   { printf '\033[1;32m✓   %s\033[0m\n' "$*"; }

# -----------------------------------------------------------------------------
step "1/6 System aktualisieren und Pakete installieren"
export DEBIAN_FRONTEND=noninteractive
# Oracle Cloud erkennen: dort darf ufw NICHT benutzt werden (Instanz bootet sonst
# evtl. nicht mehr); die Host-Firewall ist dort per iptables vorkonfiguriert.
IS_OCI=0
if grep -qi 'OracleCloud' /sys/class/dmi/id/chassis_asset_tag 2>/dev/null \
   || curl -sf -m 2 -H 'Authorization: Bearer Oracle' http://169.254.169.254/opc/v2/instance/ >/dev/null 2>&1; then
  IS_OCI=1
fi
FW_PKG="ufw"; (( IS_OCI )) && FW_PKG=""

apt-get update -y
apt-get -y -o Dpkg::Options::=--force-confold upgrade
# shellcheck disable=SC2086  # FW_PKG darf leer sein
apt-get install -y --no-install-recommends \
  python3 python3-venv python3-pip sqlite3 git rsync rclone zstd jq curl \
  ca-certificates fail2ban unattended-upgrades htop tmux sudo $FW_PKG
timedatectl set-timezone Europe/Zurich 2>/dev/null || ln -sf /usr/share/zoneinfo/Europe/Zurich /etc/localtime

if ! swapon --show | grep -q .; then
  mem_mb=$(awk '/MemTotal/ {print int($2/1024)}' /proc/meminfo)
  if (( mem_mb <= 8192 )); then
    fallocate -l 2G /swapfile && chmod 600 /swapfile && mkswap /swapfile >/dev/null && swapon /swapfile
    grep -q '^/swapfile' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
    ok "2 GB Swap angelegt"
  fi
fi

# -----------------------------------------------------------------------------
step "2/6 Admin-User '$ADMIN_USER' und SSH absichern"
if ! id "$ADMIN_USER" &>/dev/null; then
  adduser --disabled-password --gecos "" "$ADMIN_USER" >/dev/null
  ok "User $ADMIN_USER angelegt"
fi
usermod -aG sudo "$ADMIN_USER"
# Logs (journalctl) ohne sudo lesen duerfen
for g in adm systemd-journal; do getent group "$g" >/dev/null && usermod -aG "$g" "$ADMIN_USER"; done
echo "$ADMIN_USER ALL=(ALL) NOPASSWD:ALL" > "/etc/sudoers.d/90-$ADMIN_USER"
chmod 440 "/etc/sudoers.d/90-$ADMIN_USER"

# SSH-Keys vom aufrufenden User bzw. root uebernehmen
ADMIN_HOME=$(getent passwd "$ADMIN_USER" | cut -d: -f6)
install -d -m 700 -o "$ADMIN_USER" -g "$ADMIN_USER" "$ADMIN_HOME/.ssh"
AK="$ADMIN_HOME/.ssh/authorized_keys"
touch "$AK"
for src in "/root/.ssh/authorized_keys" ${SUDO_USER:+"$(getent passwd "$SUDO_USER" | cut -d: -f6)/.ssh/authorized_keys"}; do
  [[ -f "$src" && "$src" != "$AK" ]] && cat "$src" >> "$AK"
done
# Doppelte Zeilen und root-Einschraenkungen (no-port-forwarding,...command="...") entfernen
sed -i -E 's/^.*(ssh-(ed25519|rsa)|ecdsa-sha2-nistp[0-9]+|sk-ssh-ed25519@openssh.com) /\1 /' "$AK"
sort -u "$AK" -o "$AK"
chown "$ADMIN_USER:$ADMIN_USER" "$AK"; chmod 600 "$AK"

if grep -qE '^(ssh-|ecdsa-|sk-)' "$AK"; then
  # 00- damit es vor 50-cloud-init.conf greift (bei sshd gewinnt der erste Wert)
  cat > /etc/ssh/sshd_config.d/00-collectors-hardening.conf <<'EOF'
PermitRootLogin no
PasswordAuthentication no
KbdInteractiveAuthentication no
PubkeyAuthentication yes
X11Forwarding no
EOF
  if ! grep -qE '^\s*Include\s+/etc/ssh/sshd_config.d/' /etc/ssh/sshd_config; then
    warn "sshd_config bindet sshd_config.d nicht ein – Haertung wirkt evtl. nicht."
  fi
  mkdir -p /run/sshd
  if sshd -t; then
    systemctl reload ssh 2>/dev/null || systemctl restart ssh 2>/dev/null \
      || systemctl reload sshd 2>/dev/null || warn "sshd konnte nicht neu geladen werden – wirkt nach Neustart"
    ok "SSH: nur noch Key-Login als $ADMIN_USER, Root-Login aus"
  else
    rm -f /etc/ssh/sshd_config.d/00-collectors-hardening.conf
    warn "sshd-Konfiguration ungueltig – Haertung zurueckgenommen, bitte melden"
  fi
else
  warn "Kein SSH-Key gefunden – Passwort-Login bleibt AN. Key in $AK eintragen und setup.sh erneut starten."
fi

# -----------------------------------------------------------------------------
step "3/6 Firewall, fail2ban, automatische Sicherheitsupdates"
if (( IS_OCI )); then
  ok "Oracle Cloud erkannt: ufw bleibt aus (Oracle-Vorgabe). Es gilt die vorinstallierte"
  ok "iptables-Firewall (nur SSH offen) plus die Security List im Oracle-Portal."
else
  ufw default deny incoming >/dev/null
  ufw default allow outgoing >/dev/null
  ufw allow OpenSSH >/dev/null
  ufw --force enable >/dev/null
fi
systemctl enable --now fail2ban >/dev/null 2>&1
cat > /etc/apt/apt.conf.d/20auto-upgrades <<'EOF'
APT::Periodic::Update-Package-Lists "1";
APT::Periodic::Unattended-Upgrade "1";
APT::Periodic::AutocleanInterval "7";
EOF
ok "fail2ban laeuft, Sicherheitsupdates taeglich"

# -----------------------------------------------------------------------------
step "4/6 System-User '$SVC_USER' und Ordnerstruktur"
if ! id "$SVC_USER" &>/dev/null; then
  useradd --system --home-dir "$COLLECTORS_ROOT" --shell /usr/sbin/nologin "$SVC_USER"
fi
usermod -aG "$SVC_USER" "$ADMIN_USER"   # Admin darf die Daten lesen
install -d -m 750 -o "$SVC_USER" -g "$SVC_USER" "$COLLECTORS_ROOT"
install -d -m 750 -o "$SVC_USER" -g "$SVC_USER" "$BACKUP_ROOT"
install -d -m 750 -o root -g "$SVC_USER" "$ENV_DIR"
ok "$COLLECTORS_ROOT, $BACKUP_ROOT, $ENV_DIR"

# -----------------------------------------------------------------------------
step "5/6 Sammler installieren"
install -m 644 "$KIT_DIR/systemd/collector@.service" /etc/systemd/system/collector@.service
systemctl daemon-reload

shopt -s nullglob
for src in "$KIT_DIR"/collectors/*/; do
  name=$(basename "$src")
  [[ "$name" == _* ]] && continue            # _vorlage etc. ueberspringen
  dest="$COLLECTORS_ROOT/$name"
  install -d -m 750 -o "$SVC_USER" -g "$SVC_USER" "$dest" "$dest/data"
  rsync -a --delete --exclude 'data/' --exclude 'env.example' \
        --exclude '.venv/' --exclude '__pycache__/' "$src" "$dest/"
  chmod 755 "$dest/run.sh" 2>/dev/null || true

  # Python-Abhaengigkeiten (falls requirements.txt vorhanden) in eigene venv
  if [[ -f "$dest/requirements.txt" ]]; then
    [[ -d "$dest/.venv" ]] || python3 -m venv "$dest/.venv"
    "$dest/.venv/bin/pip" install -q --upgrade pip
    "$dest/.venv/bin/pip" install -q -r "$dest/requirements.txt"
  fi
  chown -R "$SVC_USER:$SVC_USER" "$dest"

  # Konfigurationsdatei (Secrets) nur anlegen, nie ueberschreiben
  envf="$ENV_DIR/$name.env"
  if [[ ! -f "$envf" ]]; then
    if [[ -f "$src/env.example" ]]; then cp "$src/env.example" "$envf"; else : > "$envf"; fi
  fi
  # Werte, die beim Aufruf als Umgebungsvariable mitgegeben wurden, eintragen
  if [[ -f "$src/REQUIRED" ]]; then
    while read -r var; do
      [[ -z "$var" || "$var" == \#* ]] && continue
      if [[ -n "${!var:-}" ]]; then
        if grep -q "^$var=" "$envf"; then sed -i "s|^$var=.*|$var=${!var}|" "$envf"
        else echo "$var=${!var}" >> "$envf"; fi
      fi
    done < "$src/REQUIRED"
  fi
  chown root:"$SVC_USER" "$envf"; chmod 640 "$envf"

  # Pflichtwerte pruefen -> Dienst starten oder Hinweis ausgeben
  missing=()
  if [[ -f "$src/REQUIRED" ]]; then
    while read -r var; do
      [[ -z "$var" || "$var" == \#* ]] && continue
      grep -qE "^$var=.+" "$envf" || missing+=("$var")
    done < "$src/REQUIRED"
  fi
  if (( ${#missing[@]} == 0 )); then
    systemctl enable collector@"$name" >/dev/null 2>&1
    systemctl restart collector@"$name"
    ok "collector@$name laeuft"
  else
    warn "collector@$name NICHT gestartet – fehlt in $envf: ${missing[*]}"
    warn "   -> sudo nano $envf   und danach   sudo systemctl enable --now collector@$name"
  fi
done

# -----------------------------------------------------------------------------
step "6/6 Backups und Hilfsbefehle"
install -m 755 "$KIT_DIR/bin/collectors-backup" /usr/local/bin/collectors-backup
install -m 755 "$KIT_DIR/bin/collectors-status" /usr/local/bin/collectors-status
install -m 644 "$KIT_DIR/systemd/collectors-backup.service" /etc/systemd/system/
install -m 644 "$KIT_DIR/systemd/collectors-backup.timer"   /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now collectors-backup.timer >/dev/null 2>&1
ok "Backup taeglich 03:15 nach $BACKUP_ROOT (offsite, sobald rclone-Remote 'offsite' existiert)"

printf '\n\033[1;32mFertig.\033[0m  Ueberblick jederzeit mit:  collectors-status\n'
printf 'Logs live:   journalctl -u collector@publibike -f\n'
if [[ "${SUDO_USER:-root}" != "$ADMIN_USER" ]]; then
  printf '\nWICHTIG: Teste in einem NEUEN Terminal  ssh %s@<server-ip>  bevor du dieses schliesst.\n' "$ADMIN_USER"
fi
