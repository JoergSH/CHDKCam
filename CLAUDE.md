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

## Offenes Problem: Aussetzer (Stand 13.12.2026)

Symptome:
1. Aufnahmen schlagen über Stunden fehl mit
   `ERROR: no matching devices found; ERROR: not connected` – chdkptp findet die Kamera nicht.
   Beispiel 09.12.: ab 12:25 bis zum manuellen Neustart des TERRA PAD um 20:24. Direkt nach dem
   Neustart klappt die erste Runde sofort (Kamera war an und in Ordnung).
   Im Kernel-Log (`journalctl -k`) gab es in diesem Zeitraum KEINE USB-Meldungen.
2. Am 13.12. abends zeigte die Weboberfläche zeitweise nichts (Galerie leer), danach ging es
   von selbst wieder – ohne Neustart.

Was feststeht:
- CHDKCam selbst hängt nicht: Timer und Webserver laufen weiter (journalctl zeigt jede Minute
  einen Lauf; Web-Log hat nur harmlose `ConnectionResetError` vom Browser).
- Galerie und Tagesliste lesen lokal UND aus dem Archiv auf der SD-Karte (`core.image_dirs`).
  Reagiert die Karte nicht, warten diese Abfragen.
- Kamera und Kartenleser hängen beide am USB des TERRA PAD.

Nächste Schritte (am besten, während der Fehler besteht, vor einem Neustart):
```
lsusb                                   # Kamera (Canon) und Kartenleser noch da?
~/chdkptp/chdkptp-run.sh -e"list"       # findet chdkptp die Kamera?
journalctl -k --since "-2h" --no-pager | tail -40
journalctl -u chdkcam-capture --since "-1h" --no-pager | grep -E "error|\"ok\""
time ls <Archiv-Ordner>/chdkcam         # wie schnell antwortet die SD-Karte?
journalctl --since "2026-12-09 12:18" --until "2026-12-09 12:27" --no-pager   # was passierte beim Ausfall?
```
- Kamera in `lsusb` vorhanden, chdkptp findet sie aber nicht → anderes Programm blockiert den
  Zugriff (z. B. gvfs/gphoto2-Monitor; der Installer maskiert ihn nur für den CHDKCam-User).
- Kamera fehlt auch in `lsusb` → USB-Problem am TERRA PAD (Port, Hub, Autosuspend).

Mögliche Verbesserungen, wenn die Ursache klar ist: USB-Reset statt Rechner-Neustart, Archivzugriff
in der Oberfläche mit Timeout, damit eine hängende SD-Karte die Galerie nicht blockiert.
