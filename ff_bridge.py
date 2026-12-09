#!/usr/bin/env python3
"""FlashForge Creator 5 <-> Bambu Studio bridge.

Bambu Studio can send G-code to third-party printers through an OctoPrint
"print host". This tiny local server pretends to be OctoPrint, then forwards
each job to the Creator 5 over its LAN API (port 8898), so the normal
Print -> "Upload and Print" button in Bambu Studio prints on the FlashForge.

It also serves a Bambu-style device page (camera, job, temperatures, speed,
fans, light, material station) that Bambu Studio shows in its Device tab, a
"check the filaments" screen before each print, and a settings page.

Standard library only; runs on macOS's /usr/bin/python3 (3.9).
"""

import argparse
import base64
import html
import http.client
import io
import json
import os
import re
import secrets
import socket
import sys
import threading
import time
import uuid
import webbrowser
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_CONFIG = os.path.join(HERE, "config.json")
ACTIVE_STATES = ("printing", "paused", "pause", "pausing", "heating", "preheating", "resuming", "busy",
                 "calibrate_doing")
UI_DIR = os.path.join(HERE, "ui")
ASSET_DIR = os.path.join(HERE, "assets")
CONFIRM_MODES = ("always", "mismatch", "never")

# The only values the Creator 5 accepts for a material-station slot (msConfig_cmd).
MATERIALS = ["PLA", "PETG", "PLA-CF", "PETG-CF", "ABS", "ASA", "SILK", "PET-CF", "PAHT-CF", "S-PAHT",
             "S-Multi", "PA-CF", "HIPS", "PVA", "TPU-90A", "TPU-95A", "TPU-64D", "PC", "PA", "PC-ABS", "PPS-CF"]
PALETTE = [
    ("White", "#FFFFFF"), ("Yellow", "#FFF245"), ("Light green", "#DEF578"), ("Green", "#21CC3D"),
    ("Dark green", "#167A4B"), ("Teal", "#156682"), ("Cyan", "#24E4A0"), ("Light blue", "#7BD9F0"),
    ("Blue", "#4CAAF8"), ("Dark blue", "#2E54DD"), ("Purple", "#48358C"), ("Violet", "#A341F7"),
    ("Magenta", "#F435F6"), ("Pink", "#D5B4DE"), ("Coral", "#FA6173"), ("Red", "#F82D29"),
    ("Brown", "#805003"), ("Orange", "#F9903B"), ("Cream", "#FCEBD7"), ("Tan", "#D5C5A1"),
    ("Dark brown", "#B17C38"), ("Gray", "#8C8C89"), ("Light gray", "#BEBEBE"), ("Black", "#1B1B1B"),
]
MAX_UPLOAD = 512 * 1024 * 1024
SHARED_PRINTER_FILE = "printer.json"
SHARED_KEYS = ("printer_ip", "serial", "check_code", "printer_port", "leveling", "confirm", "open_confirm_window")
# Files that make up a setup package for another computer (see make_share_zip).
SHARE_FILES = ("ff_bridge.py", "make_presets.py", "install.sh", "install.ps1", "install.cmd", "README.md", "LICENSE")
SHARE_DIRS = ("ui", "assets", "presets")


class PrinterError(Exception):
    pass


# FlashForge printers answer an (empty) UDP packet on these ports with a
# 276-280 byte reply: the printer name at offset 0 and the serial number at 142.
DISCOVERY_PORTS = (48899, 19000)
_SERIAL_RE = re.compile(rb"[A-Z0-9]{8,32}")


def parse_discovery_reply(data):
    if len(data) < 160:
        return None
    name = data[:128].split(b"\0", 1)[0].decode("utf-8", "replace").strip()
    match = _SERIAL_RE.search(data, 142, 142 + 64) or _SERIAL_RE.search(data, 128)
    return {"name": name or "FlashForge printer", "serial": match.group().decode() if match else ""}


def discover_printers(timeout=2.5):
    """Find FlashForge printers on the local network (LAN-only mode must be on)."""
    found = {}
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.bind(("", 0))
        sock.settimeout(0.3)
        targets = ["255.255.255.255", "225.0.0.9"]
        try:  # the subnet broadcast address works on networks that drop 255.255.255.255
            probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            probe.connect(("192.0.2.1", 9))
            targets.append(probe.getsockname()[0].rsplit(".", 1)[0] + ".255")
            probe.close()
        except OSError:
            pass
        end = time.time() + timeout
        next_send = 0.0
        while time.time() < end:
            if time.time() >= next_send:
                for port in DISCOVERY_PORTS:
                    for dst in targets:
                        try:
                            sock.sendto(b"", (dst, port))
                        except OSError:
                            pass
                next_send = time.time() + 0.8
            try:
                data, addr = sock.recvfrom(2048)
            except socket.timeout:
                continue
            except OSError:
                break
            info = parse_discovery_reply(data)
            if info and addr[0] not in found:
                info["ip"] = addr[0]
                found[addr[0]] = info
    finally:
        sock.close()
    return sorted(found.values(), key=lambda p: p["ip"])


# --------------------------------------------------------------------------- #
# Config
# --------------------------------------------------------------------------- #

class Config:
    DEFAULTS = {
        "printer_ip": "",
        "serial": "",
        "check_code": "",
        "printer_port": 8898,
        "listen_port": 8180,
        "api_key": "",
        "leveling": True,
        # When to show the "check the filaments" screen: always / mismatch / never.
        "confirm": "always",
        # Pop that screen up in the web browser as soon as a job arrives.
        "open_confirm_window": True,
    }

    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()
        self.data = dict(self.DEFAULTS)
        if os.path.exists(path):
            with open(path, encoding="utf-8") as fh:
                self.data.update(json.load(fh))
        self._import_shared(os.path.join(os.path.dirname(os.path.abspath(path)), SHARED_PRINTER_FILE))
        if not self.data["api_key"]:
            self.data["api_key"] = secrets.token_hex(16)
            self.save()

    def _import_shared(self, shared):
        """A setup zip made on another computer carries the printer details in
        printer.json; move them into this computer's own config (with its own API key)."""
        if not os.path.exists(shared):
            return
        try:
            with open(shared, encoding="utf-8") as fh:
                data = json.load(fh)
            self.data.update({k: data[k] for k in SHARED_KEYS if k in data})
            self.save()
            os.remove(shared)
        except (OSError, ValueError):
            pass

    def __getitem__(self, key):
        with self.lock:
            return self.data[key]

    def update(self, **values):
        with self.lock:
            self.data.update(values)
        self.save()

    def save(self):
        with self.lock:
            blob = json.dumps(self.data, indent=2)
        tmp = self.path + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(blob)
        os.replace(tmp, self.path)


# --------------------------------------------------------------------------- #
# Creator 5 LAN client
# --------------------------------------------------------------------------- #

class Creator5:
    def __init__(self, cfg):
        self.cfg = cfg

    @property
    def configured(self):
        return bool(self.cfg["printer_ip"] and self.cfg["serial"] and self.cfg["check_code"])

    def _conn(self, timeout):
        if not self.cfg["printer_ip"]:
            raise PrinterError("The printer's IP address isn't set yet. Open the bridge settings page.")
        return http.client.HTTPConnection(self.cfg["printer_ip"], int(self.cfg["printer_port"]), timeout=timeout)

    def _send(self, method_path, headers, body, timeout):
        conn = self._conn(timeout)
        try:
            conn.putrequest("POST", method_path, skip_accept_encoding=True)
            for key, value in headers:
                conn.putheader(key, value)
            conn.putheader("Content-Length", str(len(body)))
            conn.endheaders(body)
            raw = conn.getresponse().read()
        except (socket.timeout, TimeoutError):
            raise PrinterError("The printer didn't answer in time. Is it turned on?")
        except OSError:
            raise PrinterError("Can't reach the printer at %s. Is it turned on and on the same Wi-Fi?"
                               % self.cfg["printer_ip"])
        finally:
            conn.close()
        try:
            return json.loads(raw.decode("utf-8", "replace"))
        except ValueError:
            raise PrinterError("The printer sent back something unexpected.")

    def post(self, path, extra=None, timeout=10):
        body = {"serialNumber": self.cfg["serial"], "checkCode": self.cfg["check_code"]}
        body.update(extra or {})
        return self._send(path, [("Content-Type", "application/json"), ("Accept", "application/json")],
                          json.dumps(body).encode("utf-8"), timeout)

    @staticmethod
    def ok(reply, what):
        if not isinstance(reply, dict):
            raise PrinterError("%s: unexpected reply" % what)
        if reply.get("code") not in (0, None):
            message = str(reply.get("message") or "failed")
            if "sn is different" in message.lower() or "check" in message.lower():
                message = "The printer rejected the serial number / check code. Re-check them in the bridge settings."
            raise PrinterError(message)
        return reply

    def detail(self, timeout=6):
        data = self.ok(self.post("/detail", timeout=timeout), "status")
        detail = data.get("detail") or data.get("data") or {}
        if isinstance(detail, dict) and isinstance(detail.get("detail"), dict):
            detail = detail["detail"]
        return detail if isinstance(detail, dict) else {}

    def control(self, cmd, args=None):
        return self.ok(self.post("/control", {"payload": {"cmd": cmd, "args": args or {}}}), cmd)

    def verified(self, cmd, args, check, what, timeout=6.0):
        """Send a /control command and wait until /detail shows it took effect.

        The Creator 5 acknowledges unknown or ignored commands with "success",
        so the reply alone proves nothing."""
        self.control(cmd, args)
        deadline = time.time() + timeout
        while True:
            time.sleep(0.6)
            detail = self.detail(timeout=4)
            if check(detail):
                return detail
            if time.time() > deadline:
                raise PrinterError("The printer didn't accept the %s change." % what)

    def printer_ctl(self, **values):
        # Every field we don't want to change must be -200, never 0.
        args = {"zAxisCompensation": -200, "speed": -200, "chamberFan": -200, "coolingFan": -200}
        args.update(values)
        return args

    def temps(self, platform=-200, nozzles=None):
        return {"platform": platform, "chamber": -200, "nozzles": list(nozzles or [-200] * 4)}

    def get_binary(self, path, max_bytes=3 * 1024 * 1024, port=None, timeout=6):
        conn = http.client.HTTPConnection(self.cfg["printer_ip"], port or int(self.cfg["printer_port"]),
                                          timeout=timeout)
        try:
            conn.request("GET", path)
            resp = conn.getresponse()
            data = resp.read(max_bytes + 1)
            if resp.status != 200 or len(data) > max_bytes:
                raise PrinterError("image unavailable")
        except OSError:
            raise PrinterError("image unavailable")
        finally:
            conn.close()
        return data

    def clear_platform(self):
        return self.control("stateCtrl_cmd", {"action": "setClearPlatform"})

    def job(self, action):
        return self.control("jobCtl_cmd", {"action": action})

    def _upload_once(self, filename, blob, leveling):
        boundary = "----ffbridge" + uuid.uuid4().hex
        body = (
            ("--%s\r\nContent-Disposition: form-data; name=\"gcodeFile\"; filename=\"%s\"\r\n"
             "Content-Type: application/octet-stream\r\n\r\n" % (boundary, filename)).encode("utf-8")
            + blob + ("\r\n--%s--\r\n" % boundary).encode("utf-8")
        )
        # Header names must keep this exact casing, hence http.client, not urllib.
        headers = [
            ("serialNumber", self.cfg["serial"]),
            ("checkCode", self.cfg["check_code"]),
            ("fileSize", str(len(blob))),
            ("printNow", "false"),
            ("levelingBeforePrint", "true" if leveling else "false"),
            ("flowCalibration", "false"),
            ("timeLapseVideo", "false"),
            ("Content-Type", "multipart/form-data; boundary=" + boundary),
            ("Accept", "application/json"),
        ]
        return self._send("/uploadGcode", headers, body, timeout=600)

    def upload(self, filename, blob, leveling):
        reply = self._upload_once(filename, blob, leveling)
        if isinstance(reply, dict) and reply.get("code") not in (0, None) \
                and "busy" in str(reply.get("message") or "").lower():
            # A finished job leaves the "remove the print" dialog up; clear it.
            self.clear_platform()
            time.sleep(2.0)
            reply = self._upload_once(filename, blob, leveling)
        return self.ok(reply, "upload")

    def start_print(self, filename, mappings, leveling):
        return self.ok(self.post("/printGcode", {
            "fileName": filename,
            "levelingBeforePrint": leveling,
            "flowCalibration": False,
            "timeLapseVideo": False,
            "materialMappings": mappings,
        }, timeout=30), "start print")


# --------------------------------------------------------------------------- #
# G-code helpers
# --------------------------------------------------------------------------- #

def unwrap_gcode(blob):
    """Bambu Studio may hand over a .gcode.3mf (zip); the printer wants plain G-code."""
    if not blob.startswith(b"PK"):
        return blob
    with zipfile.ZipFile(io.BytesIO(blob)) as zf:
        names = sorted(n for n in zf.namelist() if n.lower().endswith(".gcode"))
        if not names:
            raise PrinterError("That file doesn't contain any G-code. Slice it first.")
        return zf.read(names[0])


def safe_filename(name):
    base = os.path.basename(name or "print")
    for suffix in (".gcode.3mf", ".3mf", ".gcode", ".gco", ".g"):
        if base.lower().endswith(suffix):
            base = base[: -len(suffix)]
            break
    base = re.sub(r"[^A-Za-z0-9._-]+", "_", base).strip("._") or "print"
    return base[:60] + ".gcode"


def gcode_tools(blob):
    """Tools used, plus per-filament colour/type from Bambu Studio's config block."""
    text = blob.decode("latin-1")
    tools = sorted({int(t) for t in re.findall(r"^T(\d+)\s*(?:;.*)?$", text, re.M)}) or [0]

    def setting(key):
        match = re.search(r"^; %s = (.*)$" % re.escape(key), text, re.M)
        return [v.strip() for v in match.group(1).split(";")] if match else []

    return tools, setting("filament_colour"), setting("filament_type")


def image_type(data):
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8"):
        return "image/jpeg"
    raise PrinterError("not an image")


def _number_list(text, key):
    match = re.search(r"^; %s\s*[=:]\s*(.*)$" % re.escape(key), text, re.M)
    if not match:
        return []
    out = []
    for part in re.split(r"[,;]", match.group(1)):
        try:
            out.append(float(part))
        except ValueError:
            pass
    return out


def _duration(text):
    """Bambu: '; model printing time: 1h 2m 3s; total estimated time: ...'; Prusa-style fallback."""
    match = (re.search(r"total estimated time:\s*([\dhdms ]+)", text)
             or re.search(r"^; estimated printing time \(normal mode\) = ([\dhdms ]+)", text, re.M)
             or re.search(r"model printing time:\s*([\dhdms ]+)", text))
    if not match:
        return None
    units = {"d": 86400, "h": 3600, "m": 60, "s": 1}
    return sum(int(n) * units[u] for n, u in re.findall(r"(\d+)\s*([dhms])", match.group(1))) or None


def gcode_thumbnail(text):
    """Largest PNG thumbnail embedded by the slicer (it shows the plate in project colours)."""
    best, best_area = None, 0
    for match in re.finditer(r"^; thumbnail(?:_PNG)? begin (\d+)x(\d+) \d+\s*$(.*?)^; thumbnail(?:_PNG)? end",
                             text, re.M | re.S):
        area = int(match.group(1)) * int(match.group(2))
        if area <= best_area:
            continue
        data = "".join(line.lstrip("; ").strip() for line in match.group(3).splitlines())
        try:
            png = base64.b64decode(data)
        except ValueError:
            continue
        if png.startswith(b"\x89PNG"):
            best, best_area = png, area
    return best


def gcode_info(blob):
    tools, colours, types = gcode_tools(blob)
    head = blob[:4 * 1024 * 1024].decode("latin-1")
    tail = blob[-2 * 1024 * 1024:].decode("latin-1")
    grams = _number_list(tail, "filament used [g]") or _number_list(head, "filament used [g]")
    filaments = []
    for tool in tools:
        filaments.append({
            "tool": tool,
            "colour": norm_colour(colours[tool] if tool < len(colours) else ""),
            "type": (types[tool] if tool < len(types) else "") or "PLA",
            "grams": round(grams[tool], 1) if tool < len(grams) else None,
        })
    return {
        "filaments": filaments,
        "seconds": _duration(head) or _duration(tail),
        "thumbnail": gcode_thumbnail(head),
    }


_MOVE_RE = re.compile(r"([XYZEIJ])(-?\d*\.?\d+)")
_TOOL_LINE_RE = re.compile(r"T(\d+)\b")


def gcode_preview(blob, max_cells=70000):
    """Turn the extrusion moves into coarse voxels tagged with the tool head that
    prints them, so the Send-print window can show which head prints which part.

    Returns {"v": voxel size mm, "size": [nx, ny, nz], "cells": [x, y, z, flags, ...]}
    where flags = tool | 16 when the voxel's top is visible. None if nothing extrudes."""
    import math
    v = 1.0
    cells = {}
    x = y = z = 0.0
    last_e = 0.0
    e_relative = False
    absolute = True
    tool = 0
    band, band_z = None, None   # only one layer per voxel height is sampled
    # Skip the start G-code's purge line: draw only from the first layer marker
    # (Bambu Studio "; CHANGE_LAYER", Orca/Prusa ";LAYER_CHANGE") onwards.
    started = not re.search(rb"CHANGE_LAYER|LAYER_CHANGE", blob)

    def add(px, py, pz):
        cells[(int(px // v), int(py // v), int(pz // v))] = tool

    for raw in blob.decode("latin-1").splitlines():
        if not raw:
            continue
        head = raw[0]
        if head == ";":
            if not started and ("CHANGE_LAYER" in raw or "LAYER_CHANGE" in raw):
                started = True
            continue
        if head == "T":
            m = _TOOL_LINE_RE.match(raw)
            if m:
                tool = int(m.group(1))
            continue
        if head == "M":
            if raw.startswith("M83"):
                e_relative = True
            elif raw.startswith("M82"):
                e_relative = False
            continue
        if head != "G":
            continue
        code = raw.split(";", 1)[0]
        if code.startswith("G90"):
            absolute = True
            continue
        if code.startswith("G91"):
            absolute = False
            continue
        if code.startswith("G92"):
            for k, val in _MOVE_RE.findall(code):
                if k == "E":
                    last_e = float(val)
            continue
        if not code.startswith(("G0 ", "G1 ", "G2 ", "G3 ")):
            continue
        nx, ny, nz, ne, ci, cj = x, y, z, None, 0.0, 0.0
        for k, val in _MOVE_RE.findall(code[3:]):
            f = float(val)
            if k == "X":
                nx = f if absolute else x + f
            elif k == "Y":
                ny = f if absolute else y + f
            elif k == "Z":
                nz = f if absolute else z + f
            elif k == "E":
                ne = f
            elif k == "I":
                ci = f
            elif k == "J":
                cj = f
        if nz != z and int(nz // v) != band:
            band, band_z = int(nz // v), nz
        extruding = False
        if ne is not None:
            de = ne if e_relative else ne - last_e
            if not e_relative:
                last_e = ne
            extruding = de > 0
        if extruding and started and nz == band_z and (nx != x or ny != y):
            if code[1] in "23" and (ci or cj):
                cx, cy = x + ci, y + cj
                r = math.hypot(ci, cj)
                a0 = math.atan2(y - cy, x - cx)
                a1 = math.atan2(ny - cy, nx - cx)
                sweep = a1 - a0
                if code[1] == "2" and sweep >= 0:
                    sweep -= 2 * math.pi
                elif code[1] == "3" and sweep <= 0:
                    sweep += 2 * math.pi
                steps = int(abs(sweep) * r / (v * 0.7)) + 1
                for i in range(1, steps + 1):
                    a = a0 + sweep * i / steps
                    add(cx + r * math.cos(a), cy + r * math.sin(a), nz)
            else:
                steps = int(math.hypot(nx - x, ny - y) / (v * 0.7)) + 1
                for i in range(1, steps + 1):
                    t = i / steps
                    add(x + (nx - x) * t, y + (ny - y) * t, nz)
            if len(cells) > 500000:
                v *= 2
                cells = {(a // 2, b // 2, c // 2): t for (a, b, c), t in cells.items()}
                band = None
        x, y, z = nx, ny, nz
    if not cells:
        return None
    while True:
        visible = []
        for (a, b, c), t in cells.items():
            top = (a, b, c + 1) not in cells
            if top or (a, b, c - 1) not in cells or (a + 1, b, c) not in cells or \
                    (a - 1, b, c) not in cells or (a, b + 1, c) not in cells or (a, b - 1, c) not in cells:
                visible.append((a, b, c, t | (16 if top else 0)))
        if len(visible) <= max_cells:
            break
        v *= 2
        cells = {(a // 2, b // 2, c // 2): t for (a, b, c), t in cells.items()}
    mins = [min(cell[i] for cell in visible) for i in range(3)]
    maxs = [max(cell[i] for cell in visible) for i in range(3)]
    flat = []
    for a, b, c, f in visible:
        flat += (a - mins[0], b - mins[1], c - mins[2], f)
    return {"v": v, "size": [maxs[i] - mins[i] + 1 for i in range(3)], "cells": flat}


TOOL_RE = re.compile(rb"^(T|M10[49]\b[^\n;]*?\bT)(\d+)", re.M)


def remap_tools(blob, mapping):
    """Point each tool change at a different tool head (slot N feeds head N).

    The Creator 5 ignores materialMappings for plain G-code, so picking a
    different slot means rewriting T<n> and the T parameter of M104/M109."""
    if all(int(k) == v for k, v in mapping.items()):
        return blob

    def swap(match):
        tool = int(match.group(2))
        return match.group(1) + str(mapping.get(tool, tool)).encode()

    return TOOL_RE.sub(swap, blob)


def colour_distance(a, b):
    a, b = norm_colour(a), norm_colour(b)
    ra, ga, ba = (int(a[i:i + 2], 16) for i in (1, 3, 5))
    rb, gb, bb = (int(b[i:i + 2], 16) for i in (1, 3, 5))
    rmean = (ra + rb) / 2
    # "Redmean" approximation of perceived colour difference (0 .. ~765).
    return (((512 + rmean) * (ra - rb) ** 2) / 256 + 4 * (ga - gb) ** 2
            + ((767 - rmean) * (ba - bb) ** 2) / 256) ** 0.5


def same_material(a, b):
    a, b = (a or "").upper(), (b or "").upper()
    if not a or not b:
        return True
    return a == b or a.split("-")[0] == b.split("-")[0] or ("SILK" in (a + b) and "PLA" in (a + b))


def auto_map(filaments, detail):
    """Pick a slot for each filament like Bambu's AMS mapping: closest colour, same material."""
    slots = slot_infos(detail)
    loaded = {sid: s for sid, s in slots.items() if s.get("hasFilament") is not False and 1 <= sid <= 4}
    mapping, quality = {}, {}
    for fil in filaments:
        own = fil["tool"] + 1
        if not loaded:
            mapping[fil["tool"]], quality[fil["tool"]] = own, "unknown"
            continue
        def score(sid):
            s = loaded[sid]
            penalty = 0 if same_material(fil["type"], s.get("materialName")) else 400
            return colour_distance(fil["colour"], s.get("materialColor")) + penalty - (5 if sid == own else 0)
        best = min(loaded, key=score)
        mapping[fil["tool"]] = best
        s = loaded[best]
        good = (colour_distance(fil["colour"], s.get("materialColor")) < 90
                and same_material(fil["type"], s.get("materialName")))
        quality[fil["tool"]] = "match" if good else "different"
    return mapping, quality


def norm_colour(value):
    value = (value or "").strip()
    if re.fullmatch(r"#?[0-9A-Fa-f]{6}([0-9A-Fa-f]{2})?", value):
        return "#" + value.lstrip("#")[:6].upper()
    return "#FFFFFF"


def slot_infos(detail):
    station = detail.get("matlStationInfo") or {}
    return {int(s.get("slotId") or 0): s for s in (station.get("slotInfos") or []) if isinstance(s, dict)}


def build_mappings(blob, detail, tools_colours_types=None):
    """Bambu Studio filament N -> Creator 5 tool head N -> material-station slot N."""
    slots = slot_infos(detail)
    mappings = []
    tools, colours, types = tools_colours_types or gcode_tools(blob)
    for tool_id in tools:
        if tool_id > 3:
            raise PrinterError("This project uses filament %d, but the Creator 5 only has 4 tool heads. "
                               "In Bambu Studio, change those parts to filament 1-4." % (tool_id + 1))
        colour = norm_colour(colours[tool_id] if tool_id < len(colours) else "")
        slot_id = tool_id + 1
        mappings.append({
            "toolId": tool_id,
            "slotId": slot_id,
            "materialName": (types[tool_id] if tool_id < len(types) else "") or "PLA",
            "toolMaterialColor": colour,
            "slotMaterialColor": norm_colour((slots.get(slot_id) or {}).get("materialColor") or colour),
        })
    return mappings


def check_slots_loaded(mappings, detail):
    slots = slot_infos(detail)
    empty = [m["slotId"] for m in mappings
             if m["slotId"] in slots and slots[m["slotId"]].get("hasFilament") is False]
    if empty:
        raise PrinterError("Slot %s on the printer is empty. Load filament there and press Print again."
                           % ", ".join(str(s) for s in empty))


# --------------------------------------------------------------------------- #
# Multipart parsing (Bambu Studio's OctoPrint upload)
# --------------------------------------------------------------------------- #

def parse_multipart(body, content_type):
    match = re.search(r'boundary="?([^";]+)"?', content_type or "")
    if not match:
        raise ValueError("missing multipart boundary")
    delim = b"--" + match.group(1).encode("latin-1")
    fields, files = {}, {}
    for chunk in body.split(delim)[1:]:
        if chunk.startswith(b"--"):
            break
        head, _, content = chunk.partition(b"\r\n\r\n")
        if content.endswith(b"\r\n"):
            content = content[:-2]
        head = head.decode("utf-8", "replace")
        name = re.search(r'name="([^"]*)"', head)
        if not name:
            continue
        fname = re.search(r'filename="([^"]*)"', head)
        if fname:
            files[name.group(1)] = (fname.group(1), content)
        else:
            fields[name.group(1)] = content.decode("utf-8", "replace")
    return fields, files


# --------------------------------------------------------------------------- #
# HTTP server
# --------------------------------------------------------------------------- #

STATUS_WORDS = {
    "ready": ("😊", "Ready to print!"),
    "idle": ("😊", "Ready to print!"),
    "printing": ("🖨️", "Printing…"),
    "heating": ("🔥", "Warming up…"),
    "preheating": ("🔥", "Warming up…"),
    "calibrate_doing": ("📏", "Levelling the bed…"),
    "paused": ("⏸️", "Paused"),
    "pause": ("⏸️", "Paused"),
    "pausing": ("⏸️", "Pausing…"),
    "resuming": ("▶️", "Resuming…"),
    "completed": ("🎉", "All done! Take your print off the plate."),
    "finished": ("🎉", "All done! Take your print off the plate."),
    "cancel": ("🛑", "Print cancelled"),
    "error": ("⚠️", "The printer needs a grown-up."),
}
IDLE_STATES = ("ready", "idle")


def _num(value, default=None):
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


class PendingJob:
    def __init__(self, name, blob, info, mapping, quality):
        self.id = uuid.uuid4().hex[:12]
        self.name = name
        self.blob = blob
        self.info = info
        self.mapping = mapping
        self.quality = quality
        self.created = time.time()
        self.preview = None
        self.preview_done = False
        threading.Thread(target=self._make_preview, name="preview", daemon=True).start()

    def _make_preview(self):
        try:
            self.preview = gcode_preview(self.blob)
        except Exception as exc:  # a preview must never break printing
            sys.stderr.write("preview failed: %r\n" % exc)
        self.preview_done = True

    def public(self):
        return {
            "id": self.id,
            "name": self.name,
            "seconds": self.info.get("seconds"),
            "has_thumb": bool(self.info.get("thumbnail")),
            "filaments": [dict(f, slot=self.mapping.get(f["tool"]), quality=self.quality.get(f["tool"]))
                          for f in self.info["filaments"]],
        }


class Bridge:
    def __init__(self, cfg):
        self.cfg = cfg
        self.printer = Creator5(cfg)
        self.job_lock = threading.Lock()
        self.control_lock = threading.Lock()
        self.last_event = ""
        self.pending = None
        self.started = {}      # printer file name -> filaments used (for the "now printing" card)
        self.thumb_cache = (None, None, 0.0)
        self._detail = (None, 0.0)
        self._last_discovery = 0.0
        if not (cfg["printer_ip"] and cfg["serial"]):
            threading.Thread(target=self.autofill, daemon=True).start()

    def autofill(self):
        """First start: if exactly one printer is on the network, fill in its IP and serial."""
        printers = discover_printers()
        if len(printers) == 1 and not (self.cfg["printer_ip"] and self.cfg["serial"]):
            self.cfg.update(printer_ip=printers[0]["ip"], serial=printers[0]["serial"])
            sys.stderr.write("Found %s at %s\n" % (printers[0]["name"], printers[0]["ip"]))

    def follow_ip_change(self):
        """The router may give the printer a new IP; look for the same serial number."""
        if not self.cfg["serial"] or time.time() - self._last_discovery < 60:
            return False
        self._last_discovery = time.time()
        for found in discover_printers(timeout=2):
            if found["serial"] == self.cfg["serial"] and found["ip"] != self.cfg["printer_ip"]:
                sys.stderr.write("Printer moved to %s\n" % found["ip"])
                self.cfg.update(printer_ip=found["ip"])
                return True
        return False

    # -- printer state ---------------------------------------------------------

    def detail(self, max_age=1.0):
        cached, when = self._detail
        if cached is not None and time.time() - when < max_age:
            return cached
        try:
            detail = self.printer.detail(timeout=4)
        except PrinterError:
            if not self.follow_ip_change():
                raise
            detail = self.printer.detail(timeout=4)
        self._detail = (detail, time.time())
        return detail

    def status(self):
        out = {"configured": self.printer.configured, "online": False, "event": self.last_event,
               "pending": self.pending.public() if self.pending else None,
               "leveling": bool(self.cfg["leveling"]), "confirm": self.cfg["confirm"]}
        if not out["configured"]:
            out.update(emoji="🔧", message="Set up the printer on the settings page.")
            return out
        try:
            d = self.detail()
        except PrinterError as exc:
            out.update(emoji="😴", message="Printer is off or not reachable.", error=str(exc))
            return out
        state = str(d.get("status") or "unknown").lower()
        emoji, words = STATUS_WORDS.get(state, ("🤖", state.replace("_", " ").capitalize()))
        chamber = _num(d.get("chamberTemp"))
        station = d.get("matlStationInfo") or {}
        out.update(
            online=True, state=state, emoji=emoji, message=words,
            active=state in ACTIVE_STATES, idle=state in IDLE_STATES,
            name=d.get("name") or "Creator 5", model=d.get("model") or "Creator 5",
            firmware=d.get("firmwareVersion"), ip=d.get("ipAddr") or self.cfg["printer_ip"],
            bed=_num(d.get("platTemp")), bed_target=_num(d.get("platTargetTemp")),
            nozzles=d.get("nozzleTemps") or [], nozzle_targets=d.get("nozzleTargetTemps") or [],
            chamber=chamber if chamber is not None and chamber > -50 else None,
            speed=d.get("printSpeedAdjust"), cooling_fan=d.get("coolingFanSpeed"),
            chamber_fan=d.get("chamberFanSpeed"), light=d.get("lightStatus") == "open",
            zoffset=_num(d.get("zAxisCompensation"), 0.0), door=d.get("doorStatus"),
            error_code=d.get("errorCode") or "", camera=bool(d.get("camera")),
            active_slot=station.get("currentSlot") or 0, loading_slot=station.get("currentLoadSlot") or 0,
            disk_gb=_num(d.get("remainingDiskSpace")),
        )
        if state in ACTIVE_STATES or state in ("completed", "finished", "cancel"):
            progress = _num(d.get("printProgress"), 0.0)
            progress = progress * 100 if progress <= 1 else progress
            name = d.get("printFileName") or ""
            out.update(progress=round(max(0, min(progress, 100)), 1), file=name,
                       layer=d.get("printLayer"), layers=d.get("targetPrintLayer"),
                       remaining=d.get("estimatedTime"), elapsed=d.get("printDuration"),
                       job_filaments=self.started.get(name))
        out["slots"] = [{"slot": sid, "colour": norm_colour(s.get("materialColor")),
                         "material": s.get("materialName") or "", "loaded": s.get("hasFilament") is not False}
                        for sid, s in sorted(slot_infos(d).items())]
        return out

    def current_thumbnail(self):
        detail = self.detail(max_age=3)
        name = detail.get("printFileName") or ""
        cached_name, data, when = self.thumb_cache
        if data and cached_name == name and time.time() - when < 30:
            return data
        data = self.printer.get_binary("/getThum")
        self.thumb_cache = (name, data, time.time())
        return data

    # -- controls ----------------------------------------------------------------

    def control(self, name, args):
        if not self.printer.configured:
            raise PrinterError("The bridge isn't set up yet.")
        handler = getattr(self, "_ctl_" + name.replace("-", "_"), None)
        if handler is None:
            raise KeyError(name)
        with self.control_lock:
            result = handler(args or {})
            self._detail = (None, 0.0)
            return result or "Done"

    def _state(self):
        return str(self.detail(max_age=0).get("status") or "").lower()

    def _ctl_pause(self, _):
        self.printer.verified("jobCtl_cmd", {"jobID": "", "action": "pause"},
                              lambda d: str(d.get("status")).lower() in ("pause", "paused", "pausing"), "pause", 20)
        return "Paused"

    def _ctl_resume(self, _):
        self.printer.verified("jobCtl_cmd", {"jobID": "", "action": "continue"},
                              lambda d: str(d.get("status")).lower() not in ("pause", "paused"), "resume", 20)
        return "Resumed"

    def _ctl_cancel(self, _):
        self.printer.job("cancel")
        return "Stopping the print"

    def _ctl_clear(self, _):
        self.printer.clear_platform()
        return "Plate marked as clear"

    def _ctl_light(self, args):
        on = bool(args.get("on"))
        self.printer.verified("lightControl_cmd", {"status": "open" if on else "close"},
                              lambda d: (d.get("lightStatus") == "open") == on, "light")
        return "Light on" if on else "Light off"

    def _ctl_speed(self, args):
        percent = int(args.get("percent", 100))
        if not 50 <= percent <= 150:
            raise PrinterError("Speed must be between 50% and 150%.")
        if self._state() not in ACTIVE_STATES:
            raise PrinterError("Speed can only be changed while printing.")
        self.printer.verified("printerCtl_cmd", self.printer.printer_ctl(speed=percent),
                              lambda d: int(_num(d.get("printSpeedAdjust"), -1)) == percent, "speed")
        return "Speed %d%%" % percent

    def _ctl_fan(self, args):
        fan = args.get("fan")
        key = {"cooling": ("coolingFan", "coolingFanSpeed"), "chamber": ("chamberFan", "chamberFanSpeed")}.get(fan)
        if not key:
            raise PrinterError("Unknown fan.")
        percent = max(0, min(100, int(args.get("percent", 0))))
        before = _num(self.detail(max_age=0).get(key[1]))
        self.printer.control("printerCtl_cmd", self.printer.printer_ctl(**{key[0]: round(percent * 2.55)}))
        time.sleep(1.2)
        after = _num(self.detail(max_age=0).get(key[1]))
        label = "Part fan" if fan == "cooling" else "Chamber fan"
        if after is not None and after == before and abs(after - percent) > 2:
            return "%s set to %d%% (the printer may override it during the print)" % (label, percent)
        return "%s %d%%" % (label, percent)

    def _ctl_temp(self, args):
        target = args.get("target")
        value = int(round(_num(args.get("value"), -1)))
        if target == "bed":
            if not 0 <= value <= 110:
                raise PrinterError("Bed temperature must be 0-110 °C.")
            self.printer.verified("temperatureCtl_cmd", self.printer.temps(platform=value if value else -100),
                                  lambda d: int(_num(d.get("platTargetTemp"), -1)) == value, "bed temperature")
            return "Bed off" if not value else "Bed → %d °C" % value
        if target == "nozzle":
            index = int(args.get("index", -1))
            if not 0 <= index <= 3:
                raise PrinterError("Unknown nozzle.")
            if not 0 <= value <= 300:
                raise PrinterError("Nozzle temperature must be 0-300 °C.")
            nozzles = [-200] * 4
            nozzles[index] = value if value else -100

            def ok(d):
                targets = d.get("nozzleTargetTemps") or []
                return index < len(targets) and int(_num(targets[index], -1)) == value
            self.printer.verified("temperatureCtl_cmd", self.printer.temps(nozzles=nozzles), ok, "nozzle temperature")
            return ("Nozzle %d off" % (index + 1)) if not value else "Nozzle %d → %d °C" % (index + 1, value)
        raise PrinterError("Unknown heater.")

    def _ctl_zoffset(self, args):
        value = round(_num(args.get("value"), 0.0), 3)
        if not -1.0 <= value <= 1.0:
            raise PrinterError("Z offset must be between -1 and +1 mm.")
        self.printer.verified("printerCtl_cmd",
                              self.printer.printer_ctl(zAxisCompensation=value if value else -100),
                              lambda d: abs(_num(d.get("zAxisCompensation"), 99) - value) < 0.006, "Z offset")
        return "Z offset %+.2f mm" % value

    def _ctl_slot(self, args):
        slot = int(args.get("slot", 0))
        material = str(args.get("material") or "")
        colour = norm_colour(args.get("colour"))
        if not 1 <= slot <= 4:
            raise PrinterError("Unknown slot.")
        if material not in MATERIALS:
            raise PrinterError("Pick a material from the list.")
        if colour not in [hexval for _, hexval in PALETTE]:
            raise PrinterError("Pick one of the printer's colours.")
        if self._state() not in IDLE_STATES:
            raise PrinterError("Slots can only be edited while the printer is idle.")

        def ok(d):
            s = slot_infos(d).get(slot) or {}
            return s.get("materialName") == material and norm_colour(s.get("materialColor")) == colour
        self.printer.verified("msConfig_cmd", {"slot": slot, "mt": material, "rgb": colour}, ok, "slot")
        return "Slot %d set to %s" % (slot, material)

    def _ctl_leveling(self, args):
        self.cfg.update(leveling=bool(args.get("on")))
        return "Auto-level before printing: %s" % ("on" if args.get("on") else "off")

    # -- print jobs --------------------------------------------------------------

    def _check_ready(self):
        if not self.printer.configured:
            raise PrinterError("The bridge isn't set up yet. Open http://127.0.0.1:%d/settings and enter "
                               "the printer's IP, serial number and check code." % self.cfg["listen_port"])

    def submit(self, filename, blob, start):
        self._check_ready()
        blob = unwrap_gcode(blob)
        if not blob.strip():
            raise PrinterError("The sliced file was empty. Slice the plate again.")
        name = safe_filename(filename)
        if not start:
            return self._upload_only(name, blob)
        info = gcode_info(blob)
        for fil in info["filaments"]:
            if fil["tool"] > 3:
                raise PrinterError("This project uses filament %d, but the Creator 5 only has 4 tool heads. "
                                   "In Bambu Studio, change those parts to filament 1-4." % (fil["tool"] + 1))
        detail = self.detail(max_age=0)
        mapping, quality = auto_map(info["filaments"], detail)
        mode = self.cfg["confirm"] if self.cfg["confirm"] in CONFIRM_MODES else "always"
        perfect = all(q == "match" for q in quality.values())
        if mode == "always" or (mode == "mismatch" and not perfect):
            self.pending = PendingJob(name, blob, info, mapping, quality)
            self.last_event = "%s is waiting: check the filaments and press Print." % name
            if self.cfg["open_confirm_window"]:
                self._open_confirm_window()
            return name
        self._print(name, blob, info, mapping, bool(self.cfg["leveling"]))
        return name

    def _open_confirm_window(self):
        try:
            webbrowser.open("http://127.0.0.1:%d/?confirm=1" % self.cfg["listen_port"])
        except Exception:  # noqa: BLE001 - a missing browser must never break a print
            pass

    def _upload_only(self, name, blob):
        if not self.job_lock.acquire(blocking=False):
            raise PrinterError("Another print is being sent right now. Try again in a moment.")
        try:
            self.printer.upload(name, blob, bool(self.cfg["leveling"]))
            self.last_event = "Sent %s to the printer (not started)." % name
            return name
        finally:
            self.job_lock.release()

    def _print(self, name, blob, info, mapping, leveling):
        """Upload with each filament moved to its chosen slot, then start."""
        if not self.job_lock.acquire(blocking=False):
            raise PrinterError("Another print is being sent right now. Try again in a moment.")
        try:
            detail = self.detail(max_age=0)
            state = str(detail.get("status") or "").lower()
            if state in ACTIVE_STATES:
                raise PrinterError("The printer is busy printing right now. Wait for it to finish, then press Print again.")
            tool_map = {tool: slot - 1 for tool, slot in mapping.items()}
            blob = remap_tools(blob, tool_map)
            slots = slot_infos(detail)
            used = sorted(set(tool_map.values()))
            tools_colours_types = (
                used,
                [norm_colour((slots.get(t + 1) or {}).get("materialColor")) for t in range(4)],
                [(slots.get(t + 1) or {}).get("materialName") or "PLA" for t in range(4)],
            )
            mappings = build_mappings(blob, detail, tools_colours_types)
            check_slots_loaded(mappings, detail)
            self.printer.upload(name, blob, leveling)
            self.printer.start_print(name, mappings, leveling)
            self.started[name] = [dict(f, slot=mapping[f["tool"]]) for f in info["filaments"]]
            self.last_event = "Started %s at %s." % (name, time.strftime("%H:%M"))
            self._detail = (None, 0.0)
        finally:
            self.job_lock.release()

    def start_pending(self, job_id, mapping, leveling):
        job = self.pending
        if not job or job.id != job_id:
            raise PrinterError("That print isn't waiting any more. Send it again from Bambu Studio.")
        clean = {}
        for fil in job.info["filaments"]:
            slot = int(mapping.get(str(fil["tool"]), job.mapping.get(fil["tool"])))
            if not 1 <= slot <= 4:
                raise PrinterError("Pick a slot for every filament.")
            clean[fil["tool"]] = slot
        self._print(job.name, job.blob, job.info, clean, bool(leveling))
        if self.pending is job:
            self.pending = None
        return "Printing %s!" % job.name

    def discard_pending(self, job_id):
        if self.pending and self.pending.id == job_id:
            self.pending = None
            self.last_event = "Print cancelled before it started."
        return "Cancelled"


class CameraHub:
    """One shared connection to the printer's MJPEG camera.

    The printer's camera server copes badly with several viewers, and embedded
    web views (like Bambu Studio's Device tab) don't reliably render an endless
    MJPEG <img>. So the bridge reads the stream once, keeps the latest JPEG, and
    the page fetches single frames. The upstream connection closes again when
    nobody has asked for a frame for a while."""

    IDLE_STOP = 15

    def __init__(self, bridge):
        self.bridge = bridge
        self.cond = threading.Condition()
        self.frame = None
        self.seq = 0
        self.frame_time = 0.0
        self.last_request = 0.0
        self.running = False
        self.error = ""

    def _ensure_running(self):
        with self.cond:
            self.last_request = time.time()
            if self.running:
                return
            self.running = True
        threading.Thread(target=self._run, name="camera", daemon=True).start()

    def wait_frame(self, after, timeout=6.0):
        """Return (seq, jpeg) newer than `after`, or None if nothing arrives in time."""
        self._ensure_running()
        deadline = time.time() + timeout
        with self.cond:
            while not (self.frame and self.seq > after and time.time() - self.frame_time < 10):
                left = deadline - time.time()
                if left <= 0:
                    return None
                self.cond.wait(left)
                self.last_request = time.time()
            return self.seq, self.frame

    def _source(self):
        cfg = self.bridge.cfg
        port, target = 8080, "/?action=stream"
        url = urlparse(self.bridge.detail(max_age=30).get("cameraStreamUrl") or "")
        # Only ever connect to the printer itself, whatever the printer reports.
        if url.hostname == cfg["printer_ip"] and url.port:
            port, target = url.port, (url.path or "/") + ("?" + url.query if url.query else "")
        return cfg["printer_ip"], port, target

    def _idle(self):
        with self.cond:
            if time.time() - self.last_request > self.IDLE_STOP:
                self.running = False
                return True
        return False

    def _run(self):
        while not self._idle():
            conn = None
            try:
                if not self.bridge.printer.configured:
                    raise PrinterError("The bridge isn't set up yet.")
                host, port, target = self._source()
                conn = http.client.HTTPConnection(host, port, timeout=8)
                conn.request("GET", target)
                resp = conn.getresponse()
                if resp.status != 200:
                    raise PrinterError("Camera answered %d" % resp.status)
                self._read_frames(resp)
                self.error = "Camera stream ended"
            except (OSError, PrinterError, http.client.HTTPException) as exc:
                self.error = str(exc) or exc.__class__.__name__
            finally:
                if conn:
                    conn.close()
            for _ in range(4):
                if self._idle():
                    return
                time.sleep(0.5)

    def _read_frames(self, resp):
        buf = b""
        while not self._idle():
            chunk = resp.read1(65536)
            if not chunk:
                return
            buf += chunk
            while True:
                start = buf.find(b"\xff\xd8")
                if start < 0:
                    buf = buf[-1:]
                    break
                end = buf.find(b"\xff\xd9", start + 2)
                if end < 0:
                    buf = buf[start:]
                    if len(buf) > 8 * 1024 * 1024:
                        buf = b""
                    break
                jpeg, buf = buf[start:end + 2], buf[end + 2:]
                with self.cond:
                    self.frame, self.seq, self.frame_time = jpeg, self.seq + 1, time.time()
                    self.error = ""
                    self.cond.notify_all()


def make_handler(bridge):
    cfg = bridge.cfg
    camera = CameraHub(bridge)
    camera_streams = threading.BoundedSemaphore(4)

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "FlashForgeBridge/1.0"

        def log_message(self, fmt, *args):
            sys.stderr.write("%s %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), fmt % args))

        # -- helpers -------------------------------------------------------- #

        def _send(self, status, body, ctype="text/plain; charset=utf-8", extra=None):
            if isinstance(body, str):
                body = body.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Frame-Options", "SAMEORIGIN")
            for key, value in (extra or {}).items():
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(body)

        def _json(self, status, payload):
            self._send(status, json.dumps(payload), "application/json")

        def _redirect(self, where):
            self._send(303, "", extra={"Location": where})

        def _host_ok(self):
            # Blocks DNS-rebinding: only answer to our own loopback names.
            host = (self.headers.get("Host") or "").lower()
            port = cfg["listen_port"]
            return host in ("127.0.0.1:%d" % port, "localhost:%d" % port, "[::1]:%d" % port)

        def _same_origin(self):
            # Blocks cross-site form posts to the settings/actions.
            origin = self.headers.get("Origin") or self.headers.get("Referer") or ""
            if not origin or origin == "null":
                return False
            netloc = urlparse(origin).netloc.lower()
            return netloc == (self.headers.get("Host") or "").lower()

        def _api_key_ok(self):
            key = cfg["api_key"]
            given = self.headers.get("X-Api-Key") or ""
            return not key or secrets.compare_digest(given, key)

        def _body(self):
            length = int(self.headers.get("Content-Length") or 0)
            if length > MAX_UPLOAD:
                raise ValueError("file too large")
            return self.rfile.read(length) if length else b""

        # -- routes --------------------------------------------------------- #

        def do_GET(self):
            if not self._host_ok():
                return self._send(403, "Forbidden")
            path = urlparse(self.path).path
            if path in ("/api/version", "/api/server"):
                if not self._api_key_ok():
                    return self._send(403, "Wrong API key. Re-run install.sh to refresh the Bambu Studio printer profile.")
                return self._json(200, {"api": "0.1", "server": "1.9.0", "version": "1.9.0",
                                        "text": "OctoPrint 1.9.0 (FlashForge Creator 5 bridge)"})
            if path == "/status.json":
                return self._json(200, bridge.status())
            if path == "/meta.json":
                return self._json(200, {"materials": MATERIALS, "palette": PALETTE})
            if path == "/settings":
                return self._send(200, settings_page(cfg, parse_qs(urlparse(self.path).query)),
                                  "text/html; charset=utf-8")
            if path == "/settings/key":
                return self._send(200, cfg["api_key"])
            if path == "/discover":
                return self._json(200, {"printers": discover_printers()})
            if path == "/share.zip":
                blob = make_share_zip(cfg)
                self.send_response(200)
                self.send_header("Content-Type", "application/zip")
                self.send_header("Content-Disposition", 'attachment; filename="FlashForgeBridge-setup.zip"')
                self.send_header("Content-Length", str(len(blob)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(blob)
                return
            if path in ("/", "/index.html"):
                return self._file(os.path.join(UI_DIR, "device.html"), "text/html; charset=utf-8")
            if path == "/assets/printer.png":
                return self._file(os.path.join(ASSET_DIR, "printer.png"), "image/png", cache=True)
            if path == "/thumb/current":
                try:
                    data = bridge.current_thumbnail()
                except PrinterError:
                    return self._send(404, "No thumbnail")
                return self._send(200, data, image_type(data))
            if path == "/job/preview":
                job = bridge.pending
                wanted = (parse_qs(urlparse(self.path).query).get("id") or [""])[0]
                if not job or job.id != wanted:
                    return self._json(404, {"error": "No such job"})
                if not job.preview_done:
                    return self._json(202, {"ready": False})
                return self._json(200, job.preview or {"none": True})
            if path == "/thumb/pending":
                job = bridge.pending
                if not job or not job.info.get("thumbnail"):
                    return self._send(404, "No thumbnail")
                return self._send(200, job.info["thumbnail"], "image/png")
            if path == "/camera/frame":
                return self._camera_frame()
            if path == "/camera":
                return self._camera()
            return self._send(404, "Not found")

        def _file(self, path, ctype, cache=False):
            try:
                with open(path, "rb") as fh:
                    data = fh.read()
            except OSError:
                return self._send(404, "Not found")
            extra = {"Cache-Control": "max-age=86400"} if cache else None
            return self._send(200, data, ctype, extra)

        def _camera_frame(self):
            if not bridge.printer.configured:
                return self._send(404, "No camera")
            query = parse_qs(urlparse(self.path).query)
            try:
                after = int((query.get("after") or ["0"])[0])
            except ValueError:
                after = 0
            got = camera.wait_frame(after)
            if not got:
                return self._send(503, camera.error or "Camera is starting")
            seq, jpeg = got
            return self._send(200, jpeg, "image/jpeg", {"X-Frame-Seq": str(seq)})

        def _camera(self):
            """MJPEG stream built from the shared camera reader (for other apps / full screen)."""
            self.close_connection = True
            if not bridge.printer.configured:
                return self._send(404, "No camera")
            if not camera_streams.acquire(blocking=False):
                return self._send(503, "Too many camera viewers")
            try:
                got = camera.wait_frame(0)
                if not got:
                    return self._send(503, camera.error or "Camera unavailable")
                self.send_response(200)
                self.send_header("Content-Type", "multipart/x-mixed-replace;boundary=frame")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Connection", "close")
                self.end_headers()
                while got:
                    seq, jpeg = got
                    self.wfile.write(b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: %d\r\n\r\n"
                                     % len(jpeg) + jpeg + b"\r\n")
                    got = camera.wait_frame(seq, timeout=10)
            except OSError:
                pass
            finally:
                camera_streams.release()

        def do_POST(self):
            if not self._host_ok():
                return self._send(403, "Forbidden")
            path = urlparse(self.path).path
            try:
                body = self._body()
            except ValueError:
                return self._send(413, "That file is too big.")
            if path == "/api/files/local":
                return self._upload(body)
            if not self._same_origin():
                return self._send(403, "Forbidden")
            if path == "/settings":
                return self._save_settings(body)
            if path.startswith("/action/"):
                return self._action(path.rsplit("/", 1)[-1], body)
            if path in ("/job/start", "/job/discard"):
                return self._job(path.rsplit("/", 1)[-1], body)
            return self._send(404, "Not found")

        def _upload(self, body):
            if not self._api_key_ok():
                return self._send(403, "Wrong API key. Re-run install.sh to refresh the Bambu Studio printer profile.")
            try:
                fields, files = parse_multipart(body, self.headers.get("Content-Type"))
            except ValueError:
                return self._send(400, "Bad upload.")
            if "file" not in files:
                return self._send(400, "No file was sent.")
            filename, blob = files["file"]
            start = fields.get("print", "false").lower() == "true"
            try:
                name = bridge.submit(filename, blob, start)
            except PrinterError as exc:
                bridge.last_event = str(exc)
                return self._send(409, str(exc))
            except Exception as exc:  # noqa: BLE001
                bridge.last_event = "Unexpected error: %s" % exc
                return self._send(500, "Something went wrong sending the print: %s" % exc)
            return self._json(201, {"done": True, "files": {"local": {
                "name": name, "origin": "local",
                "refs": {"resource": "http://127.0.0.1:%d/api/files/local/%s" % (cfg["listen_port"], name)}}}})

        def _save_settings(self, body):
            form = {k: v[0] for k, v in parse_qs(body.decode("utf-8", "replace")).items()}
            values = {
                "printer_ip": form.get("printer_ip", "").strip(),
                "serial": form.get("serial", "").strip(),
                "leveling": form.get("leveling") == "on",
                "confirm": form.get("confirm") if form.get("confirm") in CONFIRM_MODES else "always",
                "open_confirm_window": form.get("open_confirm_window") == "on",
            }
            if form.get("check_code", "").strip():
                values["check_code"] = form["check_code"].strip()
            cfg.update(**values)
            try:
                bridge.printer.detail(timeout=5)
                return self._redirect("/settings?ok=1")
            except PrinterError as exc:
                return self._redirect("/settings?err=" + re.sub(r"[^\w .,'/:-]", "", str(exc))[:200])

        @staticmethod
        def _args(body):
            try:
                args = json.loads(body.decode("utf-8")) if body else {}
            except ValueError:
                args = {}
            return args if isinstance(args, dict) else {}

        def _action(self, name, body):
            try:
                message = bridge.control(name, self._args(body))
            except KeyError:
                return self._send(404, "Not found")
            except (PrinterError, ValueError, TypeError) as exc:
                return self._json(200, {"ok": False, "error": str(exc)})
            return self._json(200, {"ok": True, "message": message})

        def _job(self, name, body):
            args = self._args(body)
            try:
                if name == "start":
                    mapping = args.get("mapping") if isinstance(args.get("mapping"), dict) else {}
                    message = bridge.start_pending(str(args.get("id")), mapping, args.get("leveling", cfg["leveling"]))
                else:
                    message = bridge.discard_pending(str(args.get("id")))
            except (PrinterError, ValueError, TypeError) as exc:
                bridge.last_event = str(exc)
                return self._json(200, {"ok": False, "error": str(exc)})
            return self._json(200, {"ok": True, "message": message})

    return Handler


def make_share_zip(cfg):
    """Everything another computer needs, plus this printer's connection details.
    The receiving bridge makes its own API key on first start."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        def add(rel):
            info = zipfile.ZipInfo.from_file(os.path.join(HERE, rel), "FlashForgeBridge/" + rel.replace(os.sep, "/"))
            info.compress_type = zipfile.ZIP_DEFLATED
            if rel.endswith((".sh", ".py")):
                info.external_attr = 0o100755 << 16
            with open(os.path.join(HERE, rel), "rb") as fh:
                zf.writestr(info, fh.read())
        for rel in SHARE_FILES:
            if os.path.isfile(os.path.join(HERE, rel)):
                add(rel)
        for top in SHARE_DIRS:
            for root, _dirs, files in os.walk(os.path.join(HERE, top)):
                for name in sorted(files):
                    if not name.startswith("."):
                        add(os.path.relpath(os.path.join(root, name), HERE))
        shared = {k: cfg[k] for k in SHARED_KEYS}
        zf.writestr("FlashForgeBridge/" + SHARED_PRINTER_FILE, json.dumps(shared, indent=2))
    return buf.getvalue()


def settings_page(cfg, query):
    e = lambda v: html.escape(str(v), quote=True)  # noqa: E731
    note = ""
    if "ok" in query:
        note = '<div class="note ok">✅ Saved — the printer answered!</div>'
    elif "err" in query:
        note = '<div class="note err">⚠️ Saved, but the printer didn\'t answer: %s</div>' % e(query["err"][0])
    key = cfg["api_key"]
    values = {
        "note": note,
        "ip": e(cfg["printer_ip"]),
        "serial": e(cfg["serial"]),
        "code_hint": "(saved — leave blank to keep it)" if cfg["check_code"] else "",
        "code_placeholder": "••••••••" if cfg["check_code"] else "From the printer's network screen",
        "leveling": "checked" if cfg["leveling"] else "",
        "open_window": "checked" if cfg["open_confirm_window"] else "",
        "c_always": "checked" if cfg["confirm"] not in ("mismatch", "never") else "",
        "c_mismatch": "checked" if cfg["confirm"] == "mismatch" else "",
        "c_never": "checked" if cfg["confirm"] == "never" else "",
        "port": e(cfg["listen_port"]),
        "api_key_masked": e(key[:4] + "•" * 12 + key[-4:]),
    }
    with open(os.path.join(UI_DIR, "settings.html"), encoding="utf-8") as fh:
        page = fh.read()
    return re.sub(r"\{\{(\w+)\}\}", lambda m: values.get(m.group(1), ""), page)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default=DEFAULT_CONFIG)
    parser.add_argument("--print-api-key", action="store_true", help="print the API key and exit")
    parser.add_argument("--print-port", action="store_true", help="print the listening port and exit")
    parser.add_argument("--share-zip", metavar="FILE", help="write a setup zip for another computer and exit")
    parser.add_argument("--log", metavar="FILE", help="append log output to FILE")
    args = parser.parse_args()
    if args.log or sys.stderr is None:  # pythonw.exe on Windows has no console
        log = open(args.log or os.path.join(HERE, "bridge.log"), "a", encoding="utf-8", buffering=1)
        sys.stdout = sys.stderr = log
    cfg = Config(args.config)
    if args.print_api_key:
        print(cfg["api_key"])
        return
    if args.print_port:
        print(cfg["listen_port"])
        return
    if args.share_zip:
        with open(args.share_zip, "wb") as fh:
            fh.write(make_share_zip(cfg))
        os.chmod(args.share_zip, 0o600)
        print("wrote", args.share_zip)
        return
    server = ThreadingHTTPServer(("127.0.0.1", int(cfg["listen_port"])), make_handler(Bridge(cfg)))
    server.daemon_threads = True
    sys.stderr.write("FlashForge bridge listening on http://127.0.0.1:%d/\n" % cfg["listen_port"])
    server.serve_forever()


if __name__ == "__main__":
    main()
