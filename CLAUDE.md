# CHDKCam – Hinweise für Claude Code

Zeitraffer-App für eine Canon PowerShot SX20 IS mit CHDK, gesteuert über `chdkptp` unter Linux,
mit Weboberfläche. Einsatz: Zeitraffer im Growzelt (Übersicht + Zoom auf eine Blüte).
Kommunikation mit Jörg auf Deutsch.

## Repo und Deployment

- GitHub: https://github.com/JoergSH/CHDKCam (früher `chdkcam`, leitet weiter), Branch `main`.
- Installation/Update auf dem Zielrechner (holt `main` von GitHub, behält Einstellungen und Daten):
  ```
  curl -fsSL https://raw.githubusercontent.com/JoergSH/chdkcam/main/install.sh | bash
  ```
  Programm nach `/opt/chdkcam`, Daten in `~/chdkcam`, Port 8081, Umgebung in `/etc/default/chdkcam`.
  chdkptp liegt unter `~/chdkptp/chdkptp-run.sh` (wird nur gebaut, wenn es fehlt).
- Ablauf bei Änderungen: lokal ändern und testen → committen → pushen → Installer auf dem
  Zielrechner laufen lassen → im Browser Strg+F5.
- Commit-Nachrichten auf Deutsch, ohne Umlaute im Betreff (bisheriger Stil).

## Zielrechner: TERRA PAD

- Hostname `joerg-TERRA-PAD-1062`, IP 192.168.1.111, User `joerg`, Linux Mint 22.3.
- Hängt am Growzelt, wird per Touch bedient (Eingaben in der Oberfläche knapp halten).
- Kamera per USB, dazu ein USB-Kartenleser mit 200-GB-SD-Karte als Archiv (Pfad steht in den
  Einstellungen unter „Archiv-Ordner“, z. B. `/mnt/sdkarte`, per fstab eingehängt).
- Die Kamera läuft über DC IN (ca. 7,7 V, im Log als `U=…mV`), nicht über Akkus.
- Jede Nacht um 02:30 startet der TERRA PAD neu. Das kommt NICHT von CHDKCam; Quelle unbekannt
  (cron / systemd-Timer / unattended-upgrades prüfen, falls relevant).

## Aufbau

| Datei | Inhalt |
|---|---|
| `chdkcam/core.py` | Konfiguration (`DEFAULT_CFG`, `validate_cfg`), Zeitplan, Kamerasteuerung (`shoot_positions`, `capture`, `photo`, `liveview`), Archiv, Farbkorrektur |
| `chdkcam/server.py` | Weboberfläche/API (`ThreadingHTTPServer`), Videojobs |
| `chdkcam/render.py` | Videos mit ffmpeg (`collect`, `render`, Datum/Uhrzeit-Einblendung als SRT) |
| `chdkcam/daily.py` | Tagesvideos je Position, läuft stündlich, rendert nur bei Licht aus, danach Archivierung |
| `chdkcam/static/index.html` | komplette Oberfläche (HTML + JS in einer Datei) |
| `systemd/` | `chdkcam-web.service`, `chdkcam-capture.timer` (jede Minute, prüft Zeitplan), `chdkcam-daily.timer` |
| `tools/` | chdkptp bauen, CHDK-Lua-Bibliothek hochladen |

Daten in `~/chdkcam`: `config.json`, `status.json`, `capture.log`, `error.log`, `.camlock`
(Kamera-Sperre, damit nur ein Prozess die Kamera anspricht), `images/<pos>/<JJJJ-MM-TT>/`,
`thumbs/`, `videos/`, `photos/`.

## SX20-Besonderheiten

- Firmware 1.02D, CHDK per Autoboot von 4-GB-SD-Karte (FAT16, Schreibschutz LOCK).
- Nach dem Auslösen Pause vor dem nächsten Zoom, sonst stürzt die Kamera ab
  (`shot_pause_ms`, Standard 4000).
- Zoom 0–128 (0 = Weitwinkel). Blende ca. f/2,8–8 (Tele ab ca. f/5,7), Belichtung 15 s–1/3200,
  ISO 80–1600. Die Oberfläche bietet diese Werte als Auswahl an (`TV_LIST`, `ISO_LIST`, `AV_LIST`
  in `index.html`); alte freie Werte bleiben als „eigener Wert“ erhalten.
- Kamera-Menü: „Autom. Abschaltung“ ist aus.

## Letzte Änderungen (Dez. 2026)

- Tagesvideos: FPS je Position ans Intervall angepasst (`pos_fps` in core.py, Option
  `day_fps_scale`). Dateien bleiben bei `day_fps`, Bilder werden länger gezeigt (`out_fps` in
  `render.render`), damit Zusammenfügen weiter geht.
- Foto-Reiter: Profile speichern/laden/löschen (`photo_profiles` in der Konfiguration),
  Blende einstellbar, Belichtung/ISO/Blende als Auswahlfelder (auch bei den Positionen).

## Aussetzer: GELÖST (Kabel, 13.–15.12.2026)

Kurzfassung: Ursache war die USB-3.0-Verlängerung zur Kamera (seit 03.12.). Am 13.12. 21:40
umgebaut: Hub sitzt jetzt oben auf dem Zelt, mit erprobtem Kabel zum PAD, Kamera direkt am Hub,
nur noch ein Hub. Ergebnis bis 15.12.: 0 Hub-Abstürze, 0 Kamera-Abbrüche, 0 von 420 Runden ohne
Bild. Der automatische USB-Reset bleibt als Absicherung aktiv. Aktueller Aufbau:
```
1-2  GenesysLogic USB2.1 Hub: 1-2.1 ESP32-S3 Master · 1-2.2 RP2040 Multimodul ·
     1-2.3 Kartenleser · 1-2.4 Canon SX20
```
Bei neuen Aussetzern zuerst `journalctl -k` am PAD ansehen (siehe Befehle unten).

Verlauf der Fehlersuche:

Diagnose per SSH (`ssh joerg@192.168.1.111` geht ohne Passwort, `sudo` braucht eins):

Damaliger USB-Aufbau (bis 13.12., alles an EINEM Port, usb1-port2):
```
1-2    GenesysLogic USB2.1 Hub (05e3:0610)
 ├ 1-2.1  ESP32-S3 Master (Espressif USB-JTAG), Logger :8091
 ├ 1-2.2  zweiter Genesys-Hub (05e3:0604) → 1-2.2.1 RP2040 Multimodul, Logger :8090
 ├ 1-2.3  Kartenleser (05e3:0747) → /mnt/sdkarte (exfat, x-systemd.automount, device-timeout=10)
 └ 1-2.4  Canon SX20 (04a9:31e4)
```
Zwei Fehlerbilder, beide elektrisch (Störungen im Zelt), nicht CHDKCam:
1. **Ganzer Hub fällt weg**: 13.12. 20:18:36 `usb usb1-port2: disabled by hub (EMI?)`, danach
   `device descriptor read/64, error -71` / `unable to enumerate` alle 5 min – der Hub meldet sich
   nicht mehr an. Kamera UND Kartenleser fehlen in `lsusb`. 40 s vorher meldete der Multimodul-
   Logger schon „keine Daten seit 10 s“. Schon 10:41–11:25 Störungen am inneren Hub 1-2.2.
2. **Nur die Kamera fällt weg**: 12.12. 11:47:34 `usb 1-2.4: USB disconnect` ohne Wiederanmeldung,
   gleichzeitig RS485 „Fan Timeout“ und ESP-NOW-Node offline → Störung im Zelt, Kamera aus/abgestürzt.
   Ebenso 13.12.: Kamera nach dem Neustart 02:30 gar nicht am Bus, erst 10:38 wieder.

Folge für die Oberfläche: fehlt der Kartenleser, wartet jeder Zugriff auf `/mnt/sdkarte/...` 10 s
(Automount). `/api/status` brauchte so 20 s → Galerie leer. Behoben (siehe unten).

Software-Änderungen dazu:
- `core.archive_status` prüft das Archiv im Hintergrund-Thread, wartet höchstens `ARCHIVE_WAIT`
  (2 s, im Tageslauf 30 s) und merkt sich das Ergebnis `ARCHIVE_TTL` (30 s).
- `core.camera_on_usb()` schaut in `/sys/bus/usb/devices` nach einer Canon (04a9). Fehlt sie,
  kein chdkptp-Aufruf und keine Wiederholung, Fehlermeldung `NO_USB` statt „no matching devices“.

**Auslöser: USB-Kabel am 03.12. getauscht** (Jörg bestätigt). Kernel-Log je Tag:
20.11.–02.12. Haupt-Hub 2× abgestürzt, Kamera 2× weg, CHDKCam 0 Fehlrunden;
03.12.–13.12. Hub 8×, Kamera 30×, täglich Fehlrunden. Die EMI-Meldungen am RP2040-Hub gab es
vorher genauso → Störquelle unverändert, das neue Kabel macht Kamera/Hub empfindlich
(07.12. meldete sich die Kamera nur noch als full-speed). Abhilfe: altes bzw. kurzes,
geschirmtes Kabel mit Ferrit. Danach mit derselben Zählung prüfen
(`journalctl -k -b <n> | grep -c "usb1-port2: disabled by hub"` bzw. `"1-2.4: USB disconnect"`).

Folgerungen:
- USB-Reset getestet 13.12. 21:24: `xhci_hcd` unbind/bind holt den toten Hub samt Kamera und
  Kartenleser zurück, erste Aufnahme danach sofort OK. Jetzt automatisch: `core.usb_recover`
  ruft nach `usb_reset_min` Minuten (Standard 10, 0 = aus, Einstellungen) ohne Canon am USB
  `sudo -n /opt/chdkcam/tools/usb-reset.sh` auf. Pro Ausfall nur einmal (`usb_reset_done` in
  status.json, wird gelöscht, sobald die Kamera wieder da ist). Die sudo-Regel
  `/etc/sudoers.d/chdkcam` legt der Installer an. Der Reset trennt kurz auch die Logger-Ports.
- Abgestürzte Kamera lässt sich per USB nicht zurückholen → nur Strom aus/an (z. B. schaltbare
  Steckdose am Kamera-Netzteil).
