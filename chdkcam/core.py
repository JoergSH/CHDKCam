#!/usr/bin/env python3
"""CHDKCam - Zeitraffer mit einer Canon-Kamera unter CHDK (z. B. PowerShot SX20).

Steuert die Kamera ueber chdkptp: pro Aufnahme-Runde werden mehrere
"Positionen" (Zoom, Fokus, Belichtung) nacheinander angefahren und je ein
Bild direkt auf den Rechner uebertragen (remoteshoot, nichts auf der SD-Karte).

Aufruf:
  python3 core.py capture [--scheduled] [--pos ID]   Aufnahme-Runde
  python3 core.py camera                              Kamera-Status abfragen
  python3 core.py info                                Konfiguration/Pfade
Umgebung: CHDKCAM_DATA (Standard ~/chdkcam)
"""
import datetime
import fcntl
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time

DATA = os.path.expanduser(os.environ.get("CHDKCAM_DATA", "~/chdkcam"))
CFG_FILE = os.path.join(DATA, "config.json")
STATUS_FILE = os.path.join(DATA, "status.json")
ERR_LOG = os.path.join(DATA, "error.log")
CAP_LOG = os.path.join(DATA, "capture.log")
LOCK_FILE = os.path.join(DATA, ".camlock")
IMAGES = os.path.join(DATA, "images")
THUMBS = os.path.join(DATA, "thumbs")
LATEST = os.path.join(DATA, "latest")
VIDEOS = os.path.join(DATA, "videos")
PREVIEW = os.path.join(DATA, "preview")
PHOTOS = os.path.join(DATA, "photos")
PHOTO_THUMBS = os.path.join(PHOTOS, "thumbs")
THUMB_W = 480
ZOOM_MAX = 128          # SX20: 129 Stufen (0..128); wird beim Kamera-Check aktualisiert
FLASH_MODES = {"auto": 0, "on": 1, "off": 2}   # propcase FLASH_MODE
# propcase WB_MODE (an der SX20 ermittelt)
WB_MODES = {"auto": 0, "day": 1, "cloudy": 2, "tungsten": 3, "fluor": 4, "fluor_h": 5,
            "custom": 7}
# propcase RESOLUTION / QUALITY (an der SX20 ermittelt)
SIZES = {"L": 0, "M1": 1, "M2": 2, "M3": 3}          # 4000x3000, 3264x2448, 2592x1944, 1600x1200
QUALITIES = {"superfine": 0, "fine": 1, "normal": 2}
ID_RE = re.compile(r"^[a-z0-9_-]{1,24}$")

DEFAULT_CFG = {
    "title": "CHDKCam",    # Name in der Weboberflaeche / im Browser-Tab
    "interval_min": 10,
    "light_start": "04:00",  # ab wann fotografiert wird (HH:MM)
    "light_end": "24:00",    # bis wann fotografiert wird (24:00 = Mitternacht)
    "chdkptp": "~/chdkptp/chdkptp-run.sh",
    "settle_ms": 2500,     # Wartezeit nach dem Zoomen
    "shot_pause_ms": 4000,  # Pause nach dem Ausloesen (SX20 stuerzt sonst beim Zoomen ab)
    "after": "stay",       # stay | home (Zoom 0) | play (Objektiv einfahren)
    "retries": 1,
    "usb_reset_min": 10,   # fehlt die Kamera so lange am USB: USB-Controller zuruecksetzen (0 = aus)
    "day_video": True,     # Tagesvideos automatisch erstellen (wenn das Licht aus ist)
    "day_fps": 24,
    "day_fps_scale": True,  # FPS je Position ans Intervall anpassen (gleiche Videodauer pro Tag)
    "day_width": 1920,
    "overlay": True,       # Datum/Uhrzeit im Video einblenden
    "wb_presets": [],      # eigene Weissabgleiche: {id, name, wb (Kamera-Modus), gain [R,G,B]}
    "photo_profiles": [],  # gespeicherte Einstellungen fuer den Foto-Reiter: {id, name, zoom, focus_mm, ...}
    "archive": False,      # nach dem Tagesvideo Bilder (und Video) auf ein Archiv-Laufwerk sichern
    "archive_dir": "",     # z. B. /mnt/sdkarte
    "archive_delete": False,  # lokale Originale nach erfolgreicher Sicherung loeschen
    "positions": [
        {"id": "weit", "name": "Übersicht", "zoom": 0, "focus_mm": 0,
         "tv": "", "iso": 0, "flash": "camera", "wb": "camera", "enabled": True},
        {"id": "bluete", "name": "Blüte", "zoom": 60, "focus_mm": 0,
         "tv": "", "iso": 0, "flash": "camera", "wb": "camera", "enabled": True},
    ],
}


# ------------------------------------------------------------ Hilfsfunktionen
def ensure_dirs():
    for d in (DATA, IMAGES, THUMBS, LATEST, VIDEOS, PREVIEW, PHOTOS, PHOTO_THUMBS):
        os.makedirs(d, exist_ok=True)


def write_json_atomic(path, data):
    d = os.path.dirname(path)
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".tmp-")
    with os.fdopen(fd, "w") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    os.replace(tmp, path)


def read_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def log(path, msg):
    ensure_dirs()
    line = "%s %s\n" % (datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), msg)
    with open(path, "a") as f:
        f.write(line)
    # Log klein halten
    try:
        if os.path.getsize(path) > 512 * 1024:
            with open(path) as f:
                lines = f.readlines()[-2000:]
            with open(path, "w") as f:
                f.writelines(lines)
    except OSError:
        pass


def log_error(msg):
    log(ERR_LOG, msg)


# ------------------------------------------------------------ Konfiguration
def _clamp(v, lo, hi, typ=int, default=None):
    try:
        v = typ(v)
    except (TypeError, ValueError):
        return default if default is not None else lo
    return max(lo, min(hi, v))


TV_RE = re.compile(r"^(\d+(\.\d+)?|1/\d+(\.\d+)?)$")


def _gain(g):
    """Farbkorrektur-Faktoren [R, G, B]; 1.0 = keine Korrektur."""
    try:
        g = [round(max(0.5, min(2.0, float(v))), 3) for v in g][:3]
        if len(g) == 3:
            return g
    except (TypeError, ValueError):
        pass
    return [1.0, 1.0, 1.0]


def resolve(c, p):
    """Eigenen Weissabgleich (wb = "p:<id>") in Kamera-Modus + Farbkorrektur aufloesen."""
    wb = p.get("wb") or ""
    if wb.startswith("p:"):
        pr = next((x for x in c.get("wb_presets", []) if x["id"] == wb[2:]), None)
        q = dict(p)
        if pr:
            q["wb"], q["gain"] = pr["wb"], pr["gain"]
        else:
            q["wb"] = "camera"
        return q
    return p


def has_gain(p):
    return any(abs(v - 1.0) > 0.004 for v in p.get("gain") or [1, 1, 1])


def gain_curves(gain, ref=None):
    """Farbkurven fuer ffmpeg: Mitten werden um den Faktor korrigiert, Weiss bleibt Weiss
    (sonst werden ausgebrannte Lampen/Reflexe gelb oder rosa).
    ref: gemessene Referenzfarbe (R,G,B) - dann wird genau diese Farbe neutral."""
    parts = []
    m = sum(ref) / 3.0 if ref else None
    for k, (ch, g) in enumerate(zip("rgb", gain)):
        if ref:
            x = min(max(ref[k] / 255.0, 0.05), 0.95)
            y = min(max(m / 255.0, 0.02), 0.98)
        else:
            x, y = 0.75, min(max(0.75 * g, 0.02), 0.97)
        pts = [(0.0, 0.0), (x / 2, y / 2), (x, y), (1.0, 1.0)]
        parts.append("%s='%s'" % (ch, " ".join("%.4f/%.4f" % pt for pt in pts)))
    return "curves=" + ":".join(parts)


def apply_gain(path, gain, ref=None):
    """Farbkorrektur direkt ins JPEG rechnen (hohe Qualitaet, Lichter bleiben neutral)."""
    tmp = path + ".cc.jpg"
    r = subprocess.run(["ffmpeg", "-nostdin", "-y", "-loglevel", "error", "-i", path, "-vf",
                        gain_curves(gain, ref), "-q:v", "2", tmp], capture_output=True, timeout=60)
    if r.returncode == 0 and os.path.isfile(tmp) and os.path.getsize(tmp) > 1000:
        os.replace(tmp, path)
        return True
    if os.path.exists(tmp):
        os.remove(tmp)
    log_error("Farbkorrektur fehlgeschlagen: %s" % r.stderr.decode(errors="replace")[-200:])
    return False


def validate_position(p, idx):
    pid = str(p.get("id") or "pos%d" % (idx + 1)).strip().lower()
    pid = re.sub(r"[^a-z0-9_-]", "_", pid)[:24] or "pos%d" % (idx + 1)
    fl = p.get("flash", "camera")
    if fl not in FLASH_MODES:
        fl = "camera"
    wb = p.get("wb", "camera")
    if wb not in WB_MODES and not (isinstance(wb, str) and re.match(r"^p:[a-z0-9_-]{1,24}$", wb)):
        wb = "camera"
    tv = str(p.get("tv") or "").strip()
    if tv and not TV_RE.match(tv):
        tv = ""
    return {
        "id": pid,
        "name": str(p.get("name") or pid)[:40],
        "zoom": _clamp(p.get("zoom", 0), 0, ZOOM_MAX),
        "focus_mm": _clamp(p.get("focus_mm", 0), 0, 100000),
        "tv": tv,
        "iso": _clamp(p.get("iso", 0), 0, 3200),
        "av": round(_clamp(p.get("av", 0) or 0, 0, 16, float), 1),
        "flash": fl,
        "wb": wb,
        "size": p.get("size") if p.get("size") in SIZES else "camera",
        "quality": p.get("quality") if p.get("quality") in QUALITIES else "camera",
        "dng": bool(p.get("dng", False)),
        "gain": _gain(p.get("gain")),
        "interval_min": _clamp(p.get("interval_min", 0), 0, 1440),
        "enabled": bool(p.get("enabled", True)),
    }


def validate_cfg(new):
    c = dict(DEFAULT_CFG)
    c["title"] = (str(new.get("title") or "").strip() or "CHDKCam")[:40]
    c["interval_min"] = _clamp(new.get("interval_min", c["interval_min"]), 1, 1440)
    c["light_start"] = fmt_hm(parse_hm(new.get("light_start", c["light_start"]), 240) % 1440)
    e = parse_hm(new.get("light_end", c["light_end"]), 1440)
    c["light_end"] = fmt_hm(1440 if e in (0, 1440) else e % 1440)
    c["chdkptp"] = str(new.get("chdkptp") or c["chdkptp"])
    c["settle_ms"] = _clamp(new.get("settle_ms", c["settle_ms"]), 0, 20000)
    c["shot_pause_ms"] = _clamp(new.get("shot_pause_ms", c["shot_pause_ms"]), 0, 30000)
    after = new.get("after", c["after"])
    c["after"] = after if after in ("stay", "home", "play") else "stay"
    c["retries"] = _clamp(new.get("retries", c["retries"]), 0, 3)
    c["usb_reset_min"] = _clamp(new.get("usb_reset_min", c["usb_reset_min"]), 0, 1440)
    pr = new.get("wb_presets", c["wb_presets"])
    out_pr, seen_pr = [], set()
    for k, x in enumerate(pr if isinstance(pr, list) else []):
        if not isinstance(x, dict):
            continue
        pid = re.sub(r"[^a-z0-9_-]", "", str(x.get("id") or "wb%d" % k).lower())[:24] or "wb%d" % k
        if pid in seen_pr:
            continue
        seen_pr.add(pid)
        out_pr.append({"id": pid, "name": str(x.get("name") or pid)[:30],
                       "wb": x.get("wb") if x.get("wb") in WB_MODES else "camera",
                       "gain": _gain(x.get("gain"))})
    c["wb_presets"] = out_pr[:20]
    pf = new.get("photo_profiles", c["photo_profiles"])
    out_pf, seen_pf = [], set()
    for k, x in enumerate(pf if isinstance(pf, list) else []):
        if not isinstance(x, dict):
            continue
        vp = validate_position(x, k)
        if vp["id"] in seen_pf:
            continue
        seen_pf.add(vp["id"])
        out_pf.append({key: vp[key] for key in ("id", "name", "zoom", "focus_mm", "tv", "iso",
                                                  "av", "flash", "wb", "dng")})
    c["photo_profiles"] = out_pf[:30]
    c["archive"] = bool(new.get("archive", c["archive"]))
    c["archive_dir"] = str(new.get("archive_dir", c["archive_dir"]) or "").strip()[:200]
    c["archive_delete"] = bool(new.get("archive_delete", c["archive_delete"]))
    c["overlay"] = bool(new.get("overlay", c["overlay"]))
    c["day_video"] = bool(new.get("day_video", c["day_video"]))
    c["day_fps"] = _clamp(new.get("day_fps", c["day_fps"]), 1, 60)
    c["day_fps_scale"] = bool(new.get("day_fps_scale", c["day_fps_scale"]))
    c["day_width"] = _clamp(new.get("day_width", c["day_width"]), 320, 4000)
    pos = new.get("positions", c["positions"])
    if not isinstance(pos, list):
        pos = c["positions"]
    out, seen = [], set()
    for i, p in enumerate(pos[:8]):
        if not isinstance(p, dict):
            continue
        vp = validate_position(p, i)
        while vp["id"] in seen:
            vp["id"] = (vp["id"] + "_")[:24]
        seen.add(vp["id"])
        out.append(vp)
    c["positions"] = out
    return c


def load_cfg():
    return validate_cfg(read_json(CFG_FILE, DEFAULT_CFG))


def save_cfg(c):
    ensure_dirs()
    c = validate_cfg(c)
    write_json_atomic(CFG_FILE, c)
    return c


# ------------------------------------------------------------ Zeitplan
def parse_hm(v, default=0):
    """'HH:MM' oder Stunde (alte Konfiguration) -> Minuten des Tages."""
    if isinstance(v, (int, float)):
        return int(v) * 60
    m = re.match(r"^\s*(\d{1,2})(?::(\d{2}))?\s*$", str(v or ""))
    if not m:
        return default
    h, mi = int(m.group(1)), int(m.group(2) or 0)
    if h > 24 or mi > 59 or (h == 24 and mi):
        return default
    return h * 60 + mi


def fmt_hm(minutes):
    return "%02d:%02d" % divmod(int(minutes), 60)


def light_window(c):
    """(Start, Ende) in Minuten des Tages; Ende 1440 = Mitternacht."""
    return parse_hm(c["light_start"], 240), parse_hm(c["light_end"], 1440)


def light_on(c, now=None):
    now = now or datetime.datetime.now()
    s, e = light_window(c)
    t = now.hour * 60 + now.minute
    if s < e:
        return s <= t < e
    return t >= s or t < e      # ueber Mitternacht


def pos_interval(c, p):
    return p.get("interval_min") or c["interval_min"]


def pos_fps(c, p):
    """Bilder pro Sekunde fuers Tagesvideo dieser Position.
    day_fps gilt fuers Standard-Intervall; bei anderem Intervall wird umgerechnet,
    damit ein Tag bei jeder Position gleich lange laeuft (z. B. 24 fps bei 10 min -> 8 fps bei 30 min)."""
    fps = float(c["day_fps"])
    if c.get("day_fps_scale"):
        fps = fps * c["interval_min"] / pos_interval(c, p)
    return round(min(max(fps, 0.1), 240.0), 3)


def due_positions(c, now=None):
    """IDs der aktiven Positionen, die zu diesem Zeitpunkt dran sind (eigenes oder Standard-Intervall)."""
    now = now or datetime.datetime.now()
    if not light_on(c, now):
        return []
    minutes = (now.hour * 60 + now.minute - light_window(c)[0]) % 1440
    return [p["id"] for p in c["positions"]
            if p["enabled"] and minutes % pos_interval(c, p) == 0]


def due(c, now=None):
    return bool(due_positions(c, now))


# ------------------------------------------------------------ Sperre
class CamLock:
    """Verhindert, dass zwei Prozesse gleichzeitig mit der Kamera sprechen."""

    def __init__(self, timeout=120):
        self.timeout = timeout
        self.f = None

    def __enter__(self):
        ensure_dirs()
        self.f = open(LOCK_FILE, "w")
        end = time.time() + self.timeout
        while True:
            try:
                fcntl.flock(self.f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return self
            except BlockingIOError:
                if time.time() > end:
                    self.f.close()
                    raise TimeoutError("Kamera ist belegt")
                time.sleep(0.5)

    def __exit__(self, *a):
        try:
            fcntl.flock(self.f, fcntl.LOCK_UN)
        finally:
            self.f.close()


# ------------------------------------------------------------ chdkptp
def chdkptp_cmd(c):
    return os.path.expanduser(c["chdkptp"])


def run_chdkptp(c, cmds, timeout=180):
    """Fuehrt eine Folge von chdkptp-Befehlen in einer Verbindung aus."""
    args = [chdkptp_cmd(c), "-c"]
    for cmd in cmds:
        args.append("-e" + cmd)
    try:
        p = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError:
        raise RuntimeError("chdkptp nicht gefunden: %s" % args[0])
    except subprocess.TimeoutExpired:
        raise RuntimeError("chdkptp Zeitueberschreitung")
    out = (p.stdout or "") + (p.stderr or "")
    return out


ENSURE_REC = ("luar if not get_mode() then switch_mode_usb(1) "
              "local i=0 while not get_mode() and i<60 do sleep(100) i=i+1 end "
              "sleep(1000) end return get_mode()")


def _returns(out):
    """Liest 'N:return:WERT'-Zeilen aus der chdkptp-Ausgabe."""
    vals = []
    for line in out.splitlines():
        m = re.match(r"^\d+:return:(.*)$", line.strip())
        if m:
            vals.append(m.group(1).strip("'\""))
    return vals


def _errors(out):
    return [l.strip() for l in out.splitlines()
            if l.strip().startswith("ERROR") and "already in rec" not in l]


def rs_args(p):
    a = ""
    if p.get("focus_mm"):
        # ohne -sdmode ignoriert die SX20 im P-Modus den Wert und nutzt den Autofokus
        a += " -sd=%dmm -sdmode=MF" % p["focus_mm"]
    if p.get("tv"):
        a += " -tv=%s" % p["tv"]
    if p.get("iso"):
        a += " -svm=%d" % p["iso"]
    if p.get("av"):
        a += " -av=%g" % p["av"]
    if p.get("dng"):
        a += " -jpg -dng"
    return a


CANON_VID = "04a9"
NO_USB = ("Kamera nicht am USB (Kamera aus/abgestuerzt, oder Kabel/USB-Hub weg; "
          "lsusb zeigt keine Canon)")


def camera_on_usb():
    """True, wenn eine Canon-Kamera am USB angemeldet ist; None, wenn nicht pruefbar."""
    base = "/sys/bus/usb/devices"
    try:
        names = os.listdir(base)
    except OSError:
        return None
    for n in names:
        try:
            with open(os.path.join(base, n, "idVendor")) as f:
                if f.read().strip() == CANON_VID:
                    return True
        except OSError:
            pass
    return False


USB_RESET = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tools", "usb-reset.sh")


def usb_recover(c, usb_missing):
    """Merkt sich, seit wann die Kamera am USB fehlt. Fehlt sie usb_reset_min Minuten, wird
    einmal der USB-Controller zurueckgesetzt (tools/usb-reset.sh per sudo, Regel legt der
    Installer an). Bringt das nichts (z. B. Kamera aus), erst wieder, wenn sie da war.
    Gibt True zurueck, wenn die Kamera nach dem Reset wieder am USB ist."""
    st = read_json(STATUS_FILE, {})
    if not usb_missing:
        if "usb_missing_since" in st or "usb_reset_done" in st:
            st.pop("usb_missing_since", None)
            st.pop("usb_reset_done", None)
            write_json_atomic(STATUS_FILE, st)
        return False
    now = time.time()
    if "usb_missing_since" not in st:
        st["usb_missing_since"] = now
        write_json_atomic(STATUS_FILE, st)
    mins = c.get("usb_reset_min", 0)
    if not mins or st.get("usb_reset_done") or now - st["usb_missing_since"] < mins * 60:
        return False
    st["usb_reset_done"] = now
    write_json_atomic(STATUS_FILE, st)
    try:
        p = subprocess.run(["sudo", "-n", USB_RESET], capture_output=True, text=True, timeout=60)
        msg = ((p.stdout or "") + (p.stderr or "")).strip()
        ok = p.returncode == 0
    except (OSError, subprocess.TimeoutExpired) as e:
        ok, msg = False, str(e)
    if not ok:
        log_error("USB-Reset fehlgeschlagen: %s" % (msg or "?"))
        return False
    for _ in range(30):
        time.sleep(1)
        if camera_on_usb():
            time.sleep(3)           # Kamera kurz zur Ruhe kommen lassen
            log(CAP_LOG, "USB-Reset: Kamera wieder da")
            return True
    log_error("USB-Reset ausgefuehrt, Kamera bleibt weg (aus/abgestuerzt? Strom aus/an noetig)")
    return False


def camera_status(c=None):
    c = c or load_cfg()
    if camera_on_usb() is False:
        return {"connected": False, "error": NO_USB}
    with CamLock(timeout=60):
        out = run_chdkptp(c, [
            "luar return get_mode(), get_zoom(), get_zoom_steps(), get_vbatt(), "
            "get_buildinfo().build_number, get_buildinfo().platform"], timeout=40)
    vals = _returns(out)
    if len(vals) < 6:
        errs = _errors(out)
        return {"connected": False, "error": errs[0] if errs else out.strip()[-300:]}
    return {"connected": True, "rec": vals[0] == "true", "zoom": int(vals[1]),
            "zoom_steps": int(vals[2]), "vbatt_mv": int(vals[3]),
            "chdk": vals[4], "platform": vals[5]}


def _find_shot(base):
    """remoteshoot haengt manchmal eine Endung an, manchmal nicht."""
    for cand in (base, base + ".jpg", base + ".JPG"):
        if os.path.isfile(cand) and os.path.getsize(cand) > 1000:
            return cand
    return None


def make_thumb(src, dst, width=THUMB_W):
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", src,
                    "-vf", "scale=%d:-2" % width, "-q:v", "5", dst],
                   capture_output=True, timeout=60)
    return os.path.isfile(dst)


def _set_latest(pid, path):
    tmp = os.path.join(LATEST, ".%s.tmp" % pid)
    shutil.copyfile(path, tmp)
    os.replace(tmp, os.path.join(LATEST, pid + ".jpg"))


TV_STEPS = [15, 13, 10, 8, 6, 5, 4, 3.2, 2.5, 2, 1.6, 1.3, 1, 0.8, 0.6, 0.5, 0.4, 0.3,
            1/4, 1/5, 1/6, 1/8, 1/10, 1/13, 1/15, 1/20, 1/25, 1/30, 1/40, 1/50, 1/60, 1/80,
            1/100, 1/125, 1/160, 1/200, 1/250, 1/320, 1/400, 1/500, 1/640, 1/800, 1/1000,
            1/1250, 1/1600, 1/2000, 1/2500, 1/3200]
ISO_STEPS = [80, 100, 125, 160, 200, 250, 320, 400, 500, 640, 800, 1000, 1250, 1600]


def _nearest_log(v, steps):
    import math
    return min(steps, key=lambda s: abs(math.log(s) - math.log(v)))


def exif_exposure(path):
    """Liest Belichtungszeit (s) und ISO aus dem EXIF einer JPEG-Datei (ohne Zusatzpakete)."""
    import struct
    try:
        with open(path, "rb") as f:
            data = f.read(256 * 1024)
    except OSError:
        return {}
    i = data.find(b"Exif\x00\x00")
    if i < 0:
        return {}
    t = data[i + 6:]
    end = "<" if t[:2] == b"II" else ">"

    def u16(o):
        return struct.unpack(end + "H", t[o:o + 2])[0]

    def u32(o):
        return struct.unpack(end + "I", t[o:o + 4])[0]

    def entries(off):
        out = {}
        try:
            n = u16(off)
            for k in range(n):
                e = off + 2 + 12 * k
                out[u16(e)] = (u16(e + 2), u32(e + 4), e + 8)
        except struct.error:
            pass
        return out

    res = {}
    try:
        ifd0 = entries(u32(4))
        if 0x8769 not in ifd0:
            return {}
        ex = entries(ifd0[0x8769][2] and u32(ifd0[0x8769][2]))
        if 0x829A in ex:                      # ExposureTime (RATIONAL, bei manchen DOUBLE)
            typ, _, vo = ex[0x829A]
            o = u32(vo)
            if typ == 12:
                res["tv_s"] = struct.unpack(end + "d", t[o:o + 8])[0]
            else:
                num, den = u32(o), u32(o + 4)
                if den:
                    res["tv_s"] = num / den
        if 0x8827 in ex:                      # ISO, SHORT
            res["iso"] = u16(ex[0x8827][2])
    except struct.error:
        pass
    return res


def fmt_tv(tv):
    tv = _nearest_log(tv, TV_STEPS)
    return ("1/%d" % round(1 / tv)) if tv < 0.3 else ("%g" % tv)


def shot_info(out):
    """Fokus (mm), den die Kamera bei der letzten Aufnahme je Position genommen hat."""
    info = {}
    for v in _returns(out):
        if v.startswith("SHOT:"):
            try:
                _, pid, focus = v.split(":")
                info[pid] = {"focus_mm": int(focus)}
            except ValueError:
                pass
    return info


def shoot_positions(c, positions, dest_fn, timeout=None):
    """Faehrt die Positionen an und loest jeweils aus.
    dest_fn(p) liefert den Zielpfad ohne Endung. Gibt {id: pfad|None} und Ausgabe zurueck."""
    cmds = [ENSURE_REC]
    targets = {}
    settle = c["settle_ms"]
    for p in positions:
        base = dest_fn(p)
        os.makedirs(os.path.dirname(base), exist_ok=True)
        targets[p["id"]] = base
        cmds.append("luar set_zoom(%d) sleep(%d) return get_zoom()" % (p["zoom"], settle))
        props = []
        if p.get("flash") in FLASH_MODES:
            props.append("set_prop(pc.FLASH_MODE,%d)" % FLASH_MODES[p["flash"]])
        if p.get("wb") in WB_MODES:
            props.append("set_prop(pc.WB_MODE,%d)" % WB_MODES[p["wb"]])
        if p.get("size") in SIZES:
            props.append("set_prop(pc.RESOLUTION,%d)" % SIZES[p["size"]])
        if p.get("quality") in QUALITIES:
            props.append("set_prop(pc.QUALITY,%d)" % QUALITIES[p["quality"]])
        if props:
            cmds.append("luar local pc=require'propcase' %s sleep(500) return 1" % " ".join(props))
        cmds.append("rs %s -nosubst%s" % (base, rs_args(p)))
        # was hat die Kamera tatsaechlich genommen? (Fokus/Belichtung der letzten Aufnahme)
        cmds.append("luar return 'SHOT:%s:'..get_focus()" % p["id"])
        if c["shot_pause_ms"]:
            cmds.append("luar sleep(%d) return 1" % c["shot_pause_ms"])
    if c["after"] == "home":
        cmds.append("luar set_zoom(0) sleep(1500) return get_zoom()")
    elif c["after"] == "play":
        cmds.append("play")
    cmds.append("luar return get_vbatt()")
    out = run_chdkptp(c, cmds, timeout=timeout or 60 + 40 * len(positions))
    res = {pid: _find_shot(base) for pid, base in targets.items()}
    return res, out


def capture(c=None, only=None, lock_timeout=120, ids=None):
    """Eine Aufnahme-Runde. Gibt Ergebnis-Dict zurueck.
    only: genau diese Position (auch wenn inaktiv); ids: Liste aktiver Positionen."""
    c = c or load_cfg()
    ensure_dirs()
    positions = [resolve(c, p) for p in c["positions"] if p["enabled"]]
    if ids is not None:
        positions = [p for p in positions if p["id"] in ids]
    if only:
        positions = [resolve(c, p) for p in c["positions"] if p["id"] == only]
    if not positions:
        return {"ok": False, "error": "keine Position aktiv"}
    now = datetime.datetime.now()
    day = now.strftime("%Y-%m-%d")
    stamp = now.strftime("%Y%m%d_%H%M%S")

    def dest(p):
        return os.path.join(IMAGES, p["id"], day, stamp)

    result = {"time": now.isoformat(timespec="seconds"), "shots": {}, "ok": False}
    todo = positions
    out = ""
    usb_missing = camera_on_usb() is False
    if usb_recover(c, usb_missing):
        usb_missing = False
    with CamLock(timeout=lock_timeout):
        for attempt in range(0 if usb_missing else c["retries"] + 1):
            res, out = shoot_positions(c, todo, dest)
            for p in todo:
                path = res.get(p["id"])
                if path:
                    final = os.path.join(IMAGES, p["id"], day, stamp + ".jpg")
                    if path != final:
                        os.replace(path, final)
                    if has_gain(p):
                        apply_gain(final, p["gain"])
                    result["shots"][p["id"]] = final
            todo = [p for p in todo if p["id"] not in result["shots"]]
            if not todo:
                break
            time.sleep(5)
    vals = _returns(out)
    if vals:
        try:
            result["vbatt_mv"] = int(vals[-1])
        except ValueError:
            pass
    for pid, path in result["shots"].items():
        make_thumb(path, os.path.join(THUMBS, pid, day, stamp + ".jpg"))
        _set_latest(pid, path)
    result["missing"] = [p["id"] for p in todo]
    result["ok"] = not todo
    if todo:
        errs = _errors(out)
        result["error"] = NO_USB if usb_missing else ("; ".join(errs[:3]) or "kein Bild erhalten")
        log_error("Aufnahme fehlgeschlagen (%s): %s" % (",".join(result["missing"]),
                                                       result["error"]))
    log(CAP_LOG, "Runde %s: %d/%d Bilder%s" % (
        stamp, len(result["shots"]), len(positions),
        (" U=%dmV" % result["vbatt_mv"]) if "vbatt_mv" in result else ""))
    st = read_json(STATUS_FILE, {})
    st["last"] = result
    if result["ok"]:
        st["last_ok"] = result["time"]
    write_json_atomic(STATUS_FILE, st)
    return result


def preview(p, c=None):
    """Probebild einer (evtl. ungespeicherten) Position - landet nicht in der Zeitreihe."""
    c = c or load_cfg()
    ensure_dirs()
    p = validate_position(p, 0)
    p = resolve(c, p)
    base = os.path.join(PREVIEW, "preview")
    for f in os.listdir(PREVIEW):
        try:
            os.remove(os.path.join(PREVIEW, f))
        except OSError:
            pass
    with CamLock(timeout=60):
        res, out = shoot_positions(dict(c, after="stay"), [p], lambda _p: base)
    path = res.get(p["id"])
    if not path:
        errs = _errors(out)
        raise RuntimeError("; ".join(errs[:3]) or "kein Bild erhalten")
    final = os.path.join(PREVIEW, "preview.jpg")
    if path != final:
        os.replace(path, final)
    info = shot_info(out).get(p["id"], {})
    ex = exif_exposure(final)          # Belichtung steht zuverlaessig nur im EXIF
    if ex.get("tv_s"):
        info["tv"] = fmt_tv(ex["tv_s"])
    if ex.get("iso"):
        info["iso"] = _nearest_log(ex["iso"], ISO_STEPS)
    if has_gain(p):
        apply_gain(final, p["gain"])
        info["gain"] = p["gain"]
    make_thumb(final, os.path.join(PREVIEW, "preview_small.jpg"), width=1280)
    return final, info


WB_LABELS = {"auto": "automatisch", "day": "Tageslicht", "cloudy": "bewoelkt",
             "tungsten": "Kunstlicht", "fluor": "Leuchtstoff", "fluor_h": "Leuchtstoff H",
             "custom": "manuell (gemessen)"}


def region_pixels(path, rect, max_side=80):
    """Pixel (R,G,B) eines Bildausschnitts; rect = (x, y, w, h) relativ 0..1."""
    x, y, w, h = [max(0.0, min(1.0, float(v))) for v in rect]
    w, h = max(w, 0.005), max(h, 0.005)
    vf = ("crop=iw*%f:ih*%f:iw*%f:ih*%f,scale='min(iw,%d)':'min(ih,%d)':flags=area"
          % (w, h, x, y, max_side, max_side))
    r = subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-i", path, "-vf", vf,
                        "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
                       capture_output=True, timeout=30)
    d = r.stdout
    if len(d) < 3:
        raise RuntimeError("Farbmessung fehlgeschlagen")
    return [(d[i], d[i + 1], d[i + 2]) for i in range(0, len(d) - 2, 3)]


def region_rgb(path, rect, valid_only=False):
    """Mittlere Farbe eines Ausschnitts. valid_only: ueberbelichtete/zu dunkle Pixel weglassen;
    gibt dann None zurueck, wenn zu wenige brauchbare Pixel uebrig bleiben."""
    px = region_pixels(path, rect)
    if valid_only:
        good = [p for p in px if max(p) < 248 and min(p) > 30]
        if len(good) < max(4, len(px) // 10):
            return None
        # nur die hellsten brauchbaren Pixel: die weisse/graue Flaeche, nicht der Hintergrund
        good.sort(key=sum, reverse=True)
        px = good[:max(4, len(good) * 2 // 5)]
    n = float(len(px))
    return [int(round(sum(p[k] for p in px) / n)) for k in range(3)]


def wb_score(rgb):
    """Abweichung von neutral in Prozent (0 = perfekt grau/weiss)."""
    r, g, b = [max(v, 1) for v in rgb]
    m = (r + g + b) / 3.0
    return round(100 * max(abs(r - m), abs(g - m), abs(b - m)) / m, 1)


def wb_test(p, rect, modes=None, c=None):
    """Nimmt je Weissabgleich-Modus ein kleines Probebild auf und misst den neutralen Bereich."""
    c = c or load_cfg()
    ensure_dirs()
    base = validate_position(p, 0)
    base["gain"] = [1.0, 1.0, 1.0]          # Test zeigt die reinen Kamera-Modi
    modes = [m for m in (modes or WB_MODES) if m in WB_MODES]
    tests = []
    for m in modes:
        t = dict(base, id="wb_" + m, wb=m, size="M3", quality="normal", dng=False)
        tests.append(t)
    with CamLock(timeout=60):
        res, out = shoot_positions(dict(c, after="stay"), tests,
                                   lambda t: os.path.join(PREVIEW, t["id"]),
                                   timeout=60 + 25 * len(tests))
    results = []
    for t in tests:
        path = res.get(t["id"])
        if not path:
            continue
        final = os.path.join(PREVIEW, t["id"] + ".jpg")
        if path != final:
            os.replace(path, final)
        rgb = region_rgb(final, rect)
        results.append({"wb": t["wb"], "label": WB_LABELS[t["wb"]], "rgb": rgb,
                        "score": wb_score(rgb), "url": "/preview/%s.jpg" % t["id"],
                        "clipped": max(rgb) >= 250})
    if not results:
        errs = _errors(out)
        raise RuntimeError("; ".join(errs[:3]) or "keine Testbilder erhalten")
    results.sort(key=lambda r: r["score"])
    return results


def recolor(pid, day_from, day_to, rect, backup=False, on_progress=None, c=None):
    """Gespeicherte Bilder nachtraeglich farbneutral machen: In jedem Bild wird die
    Referenzflaeche (z. B. weisse Stange) gemessen und das Bild so korrigiert, dass sie grau wird.
    Bilder, deren Referenz verdeckt/ueberbelichtet aussieht, werden uebersprungen."""
    import render
    c = c or load_cfg()
    files = render.collect(image_dirs(c), pid, day_from, day_to)
    stats = {"total": len(files), "fixed": 0, "ok": 0, "skipped": 0}
    for k, f in enumerate(files):
        if on_progress:
            on_progress(k, len(files), stats)
        try:
            rgb = region_rgb(f, rect, valid_only=True)
        except Exception:  # noqa: BLE001
            rgb = None
        if rgb is None:
            stats["skipped"] += 1              # Stelle ueberbelichtet oder zu dunkel
            continue
        if wb_score(rgb) <= 1.5:
            stats["ok"] += 1
            continue
        m = sum(rgb) / 3.0
        gain = [m / max(v, 1) for v in rgb]
        if max(abs(g - 1) for g in gain) > 0.3:
            stats["skipped"] += 1              # Referenz vermutlich verdeckt (Blatt davor)
            continue
        if backup:
            bdir = os.path.join(DATA, "originals", pid, os.path.basename(os.path.dirname(f)))
            os.makedirs(bdir, exist_ok=True)
            b = os.path.join(bdir, os.path.basename(f))
            if not os.path.exists(b):
                shutil.copyfile(f, b)
        if apply_gain(f, gain, ref=rgb):
            stats["fixed"] += 1
            day = os.path.basename(os.path.dirname(f))
            make_thumb(f, os.path.join(THUMBS, pid, day, os.path.basename(f)))
        else:
            stats["skipped"] += 1
    if on_progress:
        on_progress(len(files), len(files), stats)
    log(CAP_LOG, "Farbkorrektur %s %s..%s: %d korrigiert, %d schon neutral, %d uebersprungen" % (
        pid, day_from or "-", day_to or "-", stats["fixed"], stats["ok"], stats["skipped"]))
    return stats


def photo(p, c=None):
    """Einzelfoto mit den uebergebenen Einstellungen, gespeichert unter photos/ (optional + DNG)."""
    c = c or load_cfg()
    ensure_dirs()
    p = validate_position(dict(p, id="foto"), 0)
    p = resolve(c, p)
    stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    base = os.path.join(PHOTOS, stamp)
    with CamLock(timeout=60):
        res, out = shoot_positions(dict(c, after="stay"), [p], lambda _p: base,
                                   timeout=180 if p["dng"] else None)
    path = res.get("foto")
    if not path:
        errs = _errors(out)
        raise RuntimeError("; ".join(errs[:3]) or "kein Bild erhalten")
    final = base + ".jpg"
    if path != final:
        os.replace(path, final)
    make_thumb(final, os.path.join(PHOTO_THUMBS, stamp + ".jpg"))
    info = shot_info(out).get("foto", {})
    ex = exif_exposure(final)
    if ex.get("tv_s"):
        info["tv"] = fmt_tv(ex["tv_s"])
    if ex.get("iso"):
        info["iso"] = _nearest_log(ex["iso"], ISO_STEPS)
    return {"name": stamp, "dng": os.path.isfile(base + ".dng"), "info": info}


def list_photos():
    out = []
    if not os.path.isdir(PHOTOS):
        return out
    for f in sorted(os.listdir(PHOTOS), reverse=True):
        m = re.match(r"^(\d{8}_\d{6})\.jpg$", f)
        if not m:
            continue
        n = m.group(1)
        jpg = os.path.join(PHOTOS, f)
        dng = os.path.join(PHOTOS, n + ".dng")
        out.append({"name": n, "jpg_mb": round(os.path.getsize(jpg) / 1e6, 1),
                    "dng_mb": round(os.path.getsize(dng) / 1e6, 1) if os.path.isfile(dng) else 0})
    return out


def delete_photo(name):
    if not re.match(r"^\d{8}_\d{6}$", name or ""):
        return
    for f in (os.path.join(PHOTOS, name + ".jpg"), os.path.join(PHOTOS, name + ".dng"),
              os.path.join(PHOTO_THUMBS, name + ".jpg")):
        try:
            os.remove(f)
        except OSError:
            pass


def liveview(zoom=None, c=None):
    """Schnelles Sucherbild (niedrige Aufloesung) ohne Ausloesen."""
    c = c or load_cfg()
    ensure_dirs()
    ppm = os.path.join(PREVIEW, "live.ppm")
    jpg = os.path.join(PREVIEW, "live.jpg")
    cmds = [ENSURE_REC]
    if zoom is not None:
        cmds.append("luar set_zoom(%d) sleep(%d) return get_zoom()"
                    % (_clamp(zoom, 0, ZOOM_MAX), c["settle_ms"]))
    cmds.append("lvdumpimg -count=1 -quiet -nosubst -vp=%s" % ppm)
    with CamLock(timeout=60):
        out = run_chdkptp(c, cmds, timeout=60)
    if not os.path.isfile(ppm):
        errs = _errors(out)
        raise RuntimeError("; ".join(errs[:3]) or "kein Sucherbild")
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", ppm, "-q:v", "3", jpg],
                   capture_output=True, timeout=30)
    os.remove(ppm)
    return jpg


# ------------------------------------------------------------ Archiv
ARCHIVE_WAIT = 2.0    # so lange wartet eine Abfrage hoechstens auf das Archiv-Laufwerk (s)
ARCHIVE_TTL = 30      # Ergebnis der Pruefung so lange merken (s)
_arch = {"dir": None, "t": 0.0, "res": None, "thread": None, "started": 0.0}
_arch_lock = threading.Lock()


def _archive_check(d):
    """Prueft das Archiv-Laufwerk. Kann lange haengen (fehlender Kartenleser:
    das Automount wartet auf das Geraet), deshalb nur im Hintergrund-Thread aufrufen."""
    try:
        os.listdir(d)                       # haengt die Karte ggf. erst ein
        if not os.access(d, os.W_OK):
            return {"ok": False, "msg": "keine Schreibrechte"}
        du = shutil.disk_usage(d)
        return {"ok": True, "msg": "bereit", "free_gb": round(du.free / 1e9, 1),
                "total_gb": round(du.total / 1e9, 1)}
    except FileNotFoundError:
        return {"ok": False, "msg": "Ordner nicht vorhanden (Karte nicht eingehaengt?)"}
    except OSError as e:
        return {"ok": False, "msg": "Karte nicht erreichbar (%s)" % (e.strerror or e)}


def _archive_run(d):
    res = _archive_check(d)
    with _arch_lock:
        _arch.update(dir=d, t=time.time(), res=res)


def archive_status(c=None):
    """Zustand des Archivs, ohne die Oberflaeche zu blockieren: die Pruefung laeuft in einem
    Thread und wird hoechstens ARCHIVE_WAIT s abgewartet; das Ergebnis gilt ARCHIVE_TTL s."""
    c = c or load_cfg()
    d = os.path.expanduser(c.get("archive_dir") or "")
    if not d:
        return {"ok": False, "msg": "kein Ordner eingestellt"}
    now = time.time()
    with _arch_lock:
        if _arch["dir"] == d and _arch["res"] and now - _arch["t"] < ARCHIVE_TTL:
            return _arch["res"]
        th = _arch["thread"]
        if not (th and th.is_alive()):
            th = threading.Thread(target=_archive_run, args=(d,), daemon=True)
            _arch.update(thread=th, started=now)
            th.start()
        started = _arch["started"]
    th.join(max(0.0, started + ARCHIVE_WAIT - now))
    with _arch_lock:
        if not th.is_alive() and _arch["dir"] == d and _arch["res"]:
            return _arch["res"]
    return {"ok": False, "msg": "Karte antwortet nicht (Kartenleser weg oder haengt?)"}


def archive_root(c=None):
    """Zielordner im Archiv-Laufwerk, oder None wenn nicht aktiv/erreichbar."""
    c = c or load_cfg()
    if not c.get("archive_dir") or not archive_status(c)["ok"]:
        return None
    return os.path.join(os.path.expanduser(c["archive_dir"]), "chdkcam")


def image_dirs(c=None):
    """Alle Orte mit Bildern: lokal, dazu das Archiv (falls erreichbar)."""
    dirs = [IMAGES]
    a = archive_root(c)
    if a and os.path.isdir(os.path.join(a, "images")):
        dirs.append(os.path.join(a, "images"))
    return dirs


def find_image(pid, day, name, c=None):
    for base in image_dirs(c):
        p = os.path.join(base, pid, day, name)
        if os.path.isfile(p):
            return p
    return None


def archive_day(pid, day, video=None, c=None):
    """Kopiert die Bilder eines Tages (und optional das Tagesvideo) ins Archiv.
    Loescht die lokalen Originale danach, wenn eingestellt. Gibt Anzahl kopierter Bilder zurueck."""
    c = c or load_cfg()
    root = archive_root(c)
    if not root:
        raise RuntimeError("Archiv nicht erreichbar: %s" % archive_status(c)["msg"])
    src = os.path.join(IMAGES, pid, day)
    if not os.path.isdir(src):
        return 0
    dst = os.path.join(root, "images", pid, day)
    os.makedirs(dst, exist_ok=True)
    files = sorted(f for f in os.listdir(src) if f.endswith((".jpg", ".dng")))
    need = sum(os.path.getsize(os.path.join(src, f)) for f in files)
    if shutil.disk_usage(root).free < need + 200e6:
        raise RuntimeError("Archiv voll")
    for f in files:
        s_, d_ = os.path.join(src, f), os.path.join(dst, f)
        if os.path.isfile(d_) and os.path.getsize(d_) == os.path.getsize(s_):
            continue
        tmp = d_ + ".part"
        shutil.copyfile(s_, tmp)
        if os.path.getsize(tmp) != os.path.getsize(s_):
            raise RuntimeError("Kopierfehler bei %s" % f)
        os.replace(tmp, d_)
    if video and os.path.isfile(video):
        vdst = os.path.join(root, "videos")
        os.makedirs(vdst, exist_ok=True)
        if not os.path.isfile(os.path.join(vdst, os.path.basename(video))):
            shutil.copyfile(video, os.path.join(vdst, os.path.basename(video)))
    if c.get("archive_delete"):
        for f in files:
            if os.path.getsize(os.path.join(dst, f)) == os.path.getsize(os.path.join(src, f)):
                os.remove(os.path.join(src, f))
        try:
            os.rmdir(src)
        except OSError:
            pass
    return len(files)


# ------------------------------------------------------------ Aufraeumen
def delete_image(pid, day, name, c=None):
    """Ein Bild (lokal und im Archiv) samt Miniatur loeschen."""
    n = 0
    for base in image_dirs(c):
        f = os.path.join(base, pid, day, name)
        if os.path.isfile(f):
            os.remove(f)
            n += 1
        dng = f[:-4] + ".dng"
        if os.path.isfile(dng):
            os.remove(dng)
    t = os.path.join(THUMBS, pid, day, name)
    if os.path.isfile(t):
        os.remove(t)
    return n


def clear_logs():
    for f in (ERR_LOG, CAP_LOG):
        try:
            os.remove(f)
        except OSError:
            pass


def clear_images():
    """Loescht alle Bilder, Miniaturen und Vorschauen (Videos und Einstellungen bleiben)."""
    with CamLock(timeout=120):
        for d in (IMAGES, THUMBS, LATEST, PREVIEW):
            shutil.rmtree(d, ignore_errors=True)
        ensure_dirs()
        st = read_json(STATUS_FILE, {})
        st.pop("last", None)
        st.pop("last_ok", None)
        write_json_atomic(STATUS_FILE, st)


# ------------------------------------------------------------ Kommandozeile
def main(argv):
    if len(argv) < 2 or argv[1] not in ("capture", "camera", "info"):
        print(__doc__)
        return 2
    ensure_dirs()
    if not os.path.isfile(CFG_FILE):
        save_cfg(DEFAULT_CFG)
    c = load_cfg()
    cmd = argv[1]
    if cmd == "info":
        print(json.dumps({"data": DATA, "config": c}, indent=2, ensure_ascii=False))
        return 0
    if cmd == "camera":
        print(json.dumps(camera_status(c), indent=2))
        return 0
    only = None
    if "--pos" in argv:
        only = argv[argv.index("--pos") + 1]
    ids = None
    if "--scheduled" in argv:
        ids = due_positions(c)
        if not ids:
            return 0
    try:
        r = capture(c, only=only, ids=ids)
    except Exception as e:  # noqa: BLE001
        log_error("Aufnahme: %s" % e)
        print("Fehler:", e)
        return 1
    print(json.dumps(r, indent=2))
    return 0 if r.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
