# Datensammel-Server – Setup-Anleitung

Mit diesem Kit wird aus einer frischen Cloud-VM ein abgesicherter Server, auf dem mehrere Datensammler rund um die Uhr laufen. Den Anfang macht PubliBike; X und Bluesky kommen später nach dem gleichen Muster dazu.

```
publibike-data-pipeline/
├── deploy.sh            ← auf dem Mac: Kit hochladen + Setup starten (auch für Updates)
├── pull-data.sh         ← auf dem Mac: Daten vom Server holen
├── setup.sh             ← läuft auf dem Server (macht deploy.sh für dich)
├── collectors/
│   ├── publibike/       ← PubliBike-Scraper (läuft sofort)
│   └── _vorlage/        ← Vorlage für Bluesky, X usw.
├── bin/                 ← collectors-status, collectors-backup
└── systemd/             ← Dienst-Definitionen
```

---

## 1. Server wählen

Meine Empfehlung ist **Infomaniak VPS Lite**: Hosting in der Schweiz, guter Preis.

Bei X- und Bluesky-Daten zu Wahlen geht es um politische Ansichten. Diese gelten nach Schweizer Datenschutzgesetz als besonders schützenswert. Ein Server in der Schweiz und verschlüsselte Backups (Abschnitt 5) sind deshalb die saubere Wahl, auch mit Blick auf Ethikkommission und Datenmanagementplan.

| Variante | Für | Preis |
|---|---|---|
| VPS Lite **4 vCPU / 4 GB / 80 GB** | PubliBike + Bluesky/X über APIs | CHF 9.– pro Monat (Jahresabo) |
| VPS Lite **4 vCPU / 8 GB / 160 GB** | wenn der Feed-Audit mit Headless-Browsern läuft (mehrere Testkonten gleichzeitig) | CHF 18.– pro Monat (Jahresabo) |

Wenn du unsicher bist, nimm die 8-GB-Variante. Bei VPS Lite lassen sich die Ressourcen nur erhöhen, nicht verkleinern.

Gut zu wissen:
- **VPS Lite hat keine Snapshots und keine Verfügbarkeitsgarantie.** Deshalb gibt es im Kit eigene tägliche Backups. Für die Offsite-Kopie siehe Abschnitt 5.
- **Speicherbedarf:** PubliBike braucht ca. 2 GB pro Monat. Mit `--no-vehicles` sind es ca. 0,5 GB.
- **Andere Anbieter** gehen auch, solange sie Ubuntu 24.04 oder Debian 12 anbieten. Die günstigen Hetzner-Tarife sind zurzeit allerdings nicht bestellbar.

---

## 2. Einmalig einrichten (ca. 15 Minuten)

### a) SSH-Key auf dem Mac
```bash
ls ~/.ssh/id_ed25519.pub || ssh-keygen -t ed25519 -C "livius@mac"
pbcopy < ~/.ssh/id_ed25519.pub        # Public Key liegt jetzt in der Zwischenablage
```

### b) VM bestellen
1. **Betriebssystem:** Ubuntu 24.04 LTS (alternativ Debian 12).
2. **SSH-Key:** den kopierten Public Key hinterlegen.
3. **Firewall im Kundenpanel:** Port 22 (SSH) eingehend erlauben. Weitere Ports braucht es nicht.
4. **Notieren:** die **IP-Adresse** und den **Standard-User** (je nach Anbieter `root`, `ubuntu` oder `debian`).

### c) Kit hochladen und einrichten
Im Terminal, im Ordner des Repositorys:
```bash
chmod +x *.sh
SHAREDMOBILITY_EMAIL="deine@email.ch" ./deploy.sh ubuntu@DEINE-IP
```
Statt `ubuntu` gibst du den Standard-User aus Schritt b) an. `setup.sh` erledigt dann alles Weitere:
- **System:** Updates, Zeitzone Zürich, Swap
- **Zugang:** User `livius` mit deinem Key; Root- und Passwort-Login werden abgeschaltet
- **Schutz:** Firewall, fail2ban gegen Login-Versuche, automatische Sicherheitsupdates
- **Sammler:** PubliBike wird als Dienst gestartet und startet nach einem Absturz oder Neustart selbst wieder
- **Backups:** täglich um 03:15

### d) Prüfen
Wichtig: Öffne dafür ein **neues** Terminal-Fenster und lass das alte offen, bis der Login klappt.
```bash
ssh livius@DEINE-IP
collectors-status
```
Nach spätestens 5 Minuten sollte dort «letzter Snapshot vor 0–5 Min.» stehen.

### e) Bequemer: Kurzname
In `~/.ssh/config` auf dem Mac eintragen:
```
Host datenserver
    HostName DEINE-IP
    User livius
```
Danach reicht überall `datenserver`, z. B. `ssh datenserver` oder `./deploy.sh datenserver`.

---

## 3. Alltag

| Was | Befehl |
|---|---|
| Überblick (Dienste, Datenalter, Speicher, Backups) | `ssh datenserver collectors-status` |
| Logs live ansehen | `ssh datenserver journalctl -u collector@publibike -f` |
| Sammler neu starten | `ssh datenserver sudo systemctl restart collector@publibike` |
| Code-Update ausrollen | Datei im Kit ändern, dann `./deploy.sh datenserver` |
| Backup sofort | `ssh datenserver sudo collectors-backup` |
| **Daten auf den Mac holen** | `./pull-data.sh datenserver` legt alle Datenbanken in `./daten/` ab |

`pull-data.sh` braucht lokal einmalig `brew install zstd`.

**Dateien:** PubliBike schreibt **eine Datei pro Monat** (`publibike_2026-12.sqlite` …). So bleiben die Dateien handlich, und abgeschlossene Monate werden nur einmal gesichert. Für eine Analyse über mehrere Monate:
```python
import glob, sqlite3, pandas as pd
df = pd.concat(pd.read_sql("SELECT * FROM v_station_status", sqlite3.connect(f))
               for f in sorted(glob.glob("daten/publibike/publibike_*.sqlite")))
```

---

## 4. So ist der Server aufgebaut

```
/srv/collectors/<name>/        Code des Sammlers
/srv/collectors/<name>/data/   seine Daten (nur hier darf er schreiben)
/etc/collectors/<name>.env     Konfiguration und Secrets (nur root/collector lesbar)
/srv/backups/daily/<datum>/    tägliche Kopien der aktiven Dateien (7 Tage)
/srv/backups/archive/          abgeschlossene Dateien, einmalig gesichert
```

Jeder Sammler läuft als eigener Dienst `collector@<name>` unter einem eingeschränkten System-User. Ein Fehler in einem Sammler kann deshalb weder andere Sammler noch das System beschädigen.

---

## 5. Offsite-Backup (empfohlen)

Die lokalen Backups schützen vor Bedienfehlern und beschädigten Dateien, aber nicht vor dem Verlust der ganzen VM. Für eine Kopie ausserhalb des Servers richtest du einmalig ein **verschlüsseltes** rclone-Ziel namens `offsite` ein. Das Backup-Skript nutzt es dann automatisch.

Geeignet sind z. B. Infomaniak **Swiss Backup** (S3) oder **kDrive** (WebDAV), beide in der Schweiz.

```bash
ssh datenserver
sudo rclone config
#  1) Remote "offsite-raw" anlegen   (Typ s3 für Swiss Backup bzw. webdav für kDrive)
#  2) Remote "offsite" anlegen       (Typ crypt, remote = offsite-raw:collectors)
#     -> Passwort vergeben und zusätzlich im Passwortmanager ablegen!
sudo collectors-backup            # testen
```

Gespiegelt werden das Archiv (abgeschlossene Monate) und der jeweils neueste Tagesstand.

---

## 6. Bluesky, X & Co. hinzufügen

1. **Ordner anlegen:** `collectors/_vorlage` kopieren, z. B. nach `collectors/bluesky`.
2. **Code schreiben:** in `collector.py`. Die Vorlage gibt Struktur, Logging und sauberes Beenden schon vor.
3. **Pakete:** in `requirements.txt` eintragen. `setup.sh` baut daraus automatisch eine eigene venv.
4. **Pflichtfelder:** in `REQUIRED` die Pflicht-Variablen auflisten, in `env.example` die Vorlage dafür.
5. **Ausrollen:** `./deploy.sh datenserver`
6. **Secrets eintragen:** `ssh datenserver sudo nano /etc/collectors/bluesky.env`, dann `sudo systemctl enable --now collector@bluesky`.

Tokens und Passwörter gehören **nur** in die `.env`-Datei auf dem Server, nie in den Code und nie in Git.

Zu den beiden Plattformen:
- **Bluesky:** Die öffentlichen Daten sind über das AT Protocol frei zugänglich, etwa über einen dauerhaften Stream oder periodische Abfragen. Beides passt zu diesem Dienst-Modell.
- **X:** Prüfe vor dem Bauen die aktuellen Zugangsbedingungen, also API-Tarife und Nutzungsbedingungen.

---

## 7. Wenn etwas nicht läuft

| Symptom | Ursache / Lösung |
|---|---|
| `collectors-status` zeigt «ACHTUNG, länger als 15 Min. kein Snapshot» | Logs ansehen: `journalctl -u collector@publibike -n 50` |
| Dienst steht auf `failed`, Log sagt «fehlt in …env» | Pflichtwert fehlt: `sudo nano /etc/collectors/publibike.env`, dann `sudo systemctl restart collector@publibike` |
| `ssh livius@IP` wird abgelehnt | Im alten Terminal (noch eingeloggt) prüfen: `cat /home/livius/.ssh/authorized_keys`. Notfalls über die Web-Konsole des Anbieters einloggen. |
| Disk voll | `collectors-status` zeigt den Verbrauch je Sammler. Bei PubliBike hilft `PUBLIBIKE_ARGS=--no-vehicles`, sonst die Disk im Kundenpanel vergrössern. |
