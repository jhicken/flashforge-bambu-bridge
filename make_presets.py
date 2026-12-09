#!/usr/bin/env python3
"""Build Bambu Studio user presets for a FlashForge Creator 5.

Bambu Studio has no FlashForge profiles, so this starts from a Klipper/CoreXY
profile Bambu Studio already ships (Voron), which guarantees every key and enum
value is valid for Bambu Studio, and layers FlashForge's own Creator 5 tuning
from Flash Studio on top. The printer is set up to send jobs to the local
bridge (ff_bridge.py) through Bambu Studio's built-in OctoPrint support.

Building needs both apps' profile folders. Each build also saves a copy in
presets/, which is used on computers that don't have Flash Studio installed.

Usage: make_presets.py [OUTPUT_DIR | --auto] [--api-key KEY] [--port 8180]
       make_presets.py --print-dir      show Bambu Studio's user preset folder
       make_presets.py --remove         delete the Creator 5 presets (--auto folder)
"""
import argparse
import glob
import json
import os
import shutil
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
BS_PROFILES = "/Applications/BambuStudio.app/Contents/Resources/profiles"
FF_PROFILES = "/Applications/Flash Studio.app/Contents/Resources/profiles"
SNAPSHOT_DIR = os.path.join(HERE, "presets")

PRINTER_NAME = "FlashForge Creator 5"
ASSET_DIR = os.path.join(HERE, "assets")
# Per-computer values, filled in at install time (the snapshot keeps them blank).
LOCAL_KEYS = ("print_host", "print_host_webui", "printhost_apikey", "bed_custom_model", "bed_custom_texture")
# Flash Studio's Creator 5 artwork: 3D build plate, plate texture, product photo.
FF_ASSETS = {
    "bed_model.stl": "Flashforge/flashforge_c5_buildplate_model.stl",
    "bed_texture.png": "Flashforge/flashforge_c5_buildplate_texture.png",
    "printer.png": "Flashforge/Flashforge Creator 5_cover.png",
}
PRESET_VERSION = "2.0.0.0"
NOZZLE_MM = 0.4

# Keys that describe a preset's identity, multi-extruder layout or vendor
# features; never copied from the FlashForge profiles.
SKIP_KEYS = {
    "name", "inherits", "from", "setting_id", "instantiation", "type", "version",
    "filament_id", "base_id", "is_custom_defined", "compatible_printers",
    "compatible_printers_condition", "compatible_prints",
    "compatible_prints_condition", "printer_settings_id", "print_settings_id",
    "filament_settings_id", "default_print_profile", "default_filament_profile",
    "printer_model", "printer_variant", "printer_technology", "description",
    "extruder_variant_list", "printer_extruder_id", "printer_extruder_variant",
    "default_nozzle_volume_type", "extruder_type", "master_extruder_id",
    "physical_extruder_map", "nozzle_volume", "nozzle_flush_dataset",
    "extruder_printable_area", "extruder_printable_height", "extruder_offset",
    "extruder_colour", "print_extruder_id", "print_extruder_variant",
    "filament_extruder_variant", "filament_self_index", "host_type",
    "print_host", "print_host_webui", "printhost_apikey", "bbl_use_printhost",
    "printer_agent", "upward_compatible_machine", "bed_custom_model",
    "bed_custom_texture", "default_bed_type", "support_multi_bed_types",
    "wipe_tower_type", "head_wrap_detect_zone", "wrapping_exclude_area",
    "wrapping_detection_gcode", "time_lapse_gcode", "change_filament_gcode",
    "enable_prime_tower", "filament_vendor", "filament_start_gcode",
    "filament_end_gcode", "enable_power_loss_recovery", "scan_first_layer",
}

# Tool changer: each filament is its own tool head, so a colour change is just
# "heat the next head, switch to it, wait for temperature". No purge needed.
CHANGE_FILAMENT_GCODE = (
    "M104 S[new_filament_temp] T[next_extruder]\n"
    "T[next_extruder]\n"
    "M109 S[new_filament_temp] T[next_extruder]\n"
)

PROCESSES = [
    # (Bambu Studio name, Bambu Studio base, FlashForge source)
    ("0.20mm Standard @" + PRINTER_NAME, "0.20mm Standard @Voron", "0.20mm Standard @FF C5"),
    ("0.12mm Fine @" + PRINTER_NAME, "0.12mm Fine @Voron", "0.12mm Standard @FF C5"),
    ("0.24mm Draft @" + PRINTER_NAME, "0.24mm Draft @Voron", "0.24mm Standard @FF C5"),
]

FILAMENTS = [
    ("Generic PLA @" + PRINTER_NAME, "Generic PLA @Voron", "Generic PLA @FF C5"),
    ("Generic PLA Silk @" + PRINTER_NAME, "Generic PLA @Voron", "Generic PLA Silk @FF C5"),
    ("Generic PETG @" + PRINTER_NAME, "Generic PETG @Voron", "Generic PETG @FF C5"),
    ("Generic TPU @" + PRINTER_NAME, "Generic TPU @Voron", "Generic TPU-95A @FF C5"),
    ("Generic ABS @" + PRINTER_NAME, "Generic ABS @Voron", "Generic ABS @FF C5"),
]

IDENTITY_KEYS = ("inherits", "setting_id", "base_id", "description", "type")


def build_index(root):
    """Map (kind, name) -> [(vendor, path), ...] for every profile under root."""
    index = {}
    for path in sorted(glob.glob(os.path.join(root, "**", "*.json"), recursive=True)):
        parts = os.path.relpath(path, root).split(os.sep)
        kind = next((p for p in parts[1:-1] if p in ("machine", "process", "filament")), None)
        if not kind:
            continue
        try:
            with open(path, encoding="utf-8") as fh:
                name = json.load(fh).get("name")
        except (OSError, ValueError):
            continue
        if name:
            index.setdefault((kind, name), []).append((parts[0], path))
    return index


def flatten(index, kind, name, vendor=None, depth=0):
    """Resolve an inherits chain. Base names such as "fdm_filament_common" exist
    in many vendors with different values, so a parent is looked up in the
    child's own vendor first, then the shared filament library."""
    if depth > 20:
        raise RuntimeError("inherits loop at " + name)
    candidates = index.get((kind, name))
    if not candidates:
        raise KeyError("%s preset not found: %s" % (kind, name))
    order = [vendor, "OrcaFilamentLibrary"]
    candidates = sorted(candidates, key=lambda c: order.index(c[0]) if c[0] in order else len(order))
    vendor, path = candidates[0]
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    parent = data.get("inherits")
    merged = flatten(index, kind, parent, vendor, depth + 1) if parent else {}
    merged.update(data)
    return merged


def fit(base_value, ff_value):
    """Reshape a FlashForge value to the shape Bambu Studio's base uses."""
    if isinstance(base_value, list):
        if not isinstance(ff_value, list):
            return [str(ff_value)] * max(1, len(base_value))
        if not ff_value:
            return None
        if len(ff_value) == len(base_value):
            return ff_value
        if len(base_value) == 1:
            return [ff_value[0]]
        if len(ff_value) == 1:
            return ff_value * len(base_value)
        return None
    if isinstance(ff_value, list):
        return ff_value[0] if ff_value else None
    return ff_value


def overlay(base, ff, skip=()):
    out = dict(base)
    for key, value in ff.items():
        if key in SKIP_KEYS or key in skip or key not in base:
            continue
        fitted = fit(base[key], value)
        if isinstance(fitted, str) and fitted.endswith("%") and not str(base[key]).endswith("%"):
            # Orca allows "110%" widths; Bambu Studio wants millimetres.
            if not key.endswith("line_width"):
                continue
            fitted = "%.2f" % (float(fitted[:-1]) * NOZZLE_MM / 100.0)
        if fitted is not None:
            out[key] = fitted
    return out


def finish(preset, name, kind):
    for key in IDENTITY_KEYS:
        preset.pop(key, None)
    preset.update({
        "name": name,
        "from": "User",
        "inherits": "",
        "is_custom_defined": "1",
        "instantiation": "true",
        "version": PRESET_VERSION,
        "type": kind,
    })
    return dict(sorted(preset.items()))


def write(out_dir, kind, preset):
    folder = os.path.join(out_dir, kind)
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, preset["name"] + ".json")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(dict(sorted(preset.items())), fh, indent=4)
        fh.write("\n")
    print("wrote", path)


def bambu_config_dir():
    if sys.platform == "darwin":
        return os.path.expanduser("~/Library/Application Support/BambuStudio")
    if os.name == "nt":
        return os.path.join(os.environ.get("APPDATA", os.path.expanduser("~\\AppData\\Roaming")), "BambuStudio")
    return os.path.join(os.environ.get("XDG_CONFIG_HOME", os.path.expanduser("~/.config")), "BambuStudio")


def bambu_user_dir():
    """Bambu Studio keeps user presets in user/<account id>, or user/default when
    nobody is signed in; BambuStudio.conf says which one is in use."""
    base = bambu_config_dir()
    folder = "default"
    try:
        with open(os.path.join(base, "BambuStudio.conf"), encoding="utf-8") as fh:
            folder = json.load(fh).get("app", {}).get("preset_folder") or "default"
    except (OSError, ValueError, AttributeError):
        pass
    return os.path.join(base, "user", folder)


def select_printer():
    """Make the Creator 5 the printer Bambu Studio opens with (only used on first install)."""
    path = os.path.join(bambu_config_dir(), "BambuStudio.conf")
    try:
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
        conf = json.loads(text)
    except (OSError, ValueError):
        return  # never opened yet, or a format we don't understand: leave it alone
    presets = conf.setdefault("presets", {})
    # Keep the number of filaments (Bambu Studio stores per-filament lists next to it).
    count = len(presets.get("filaments") or []) or 1
    presets.update({
        "machine": PRINTER_NAME,
        "process": "0.20mm Standard @" + PRINTER_NAME,
        "filaments": ["Generic PLA @" + PRINTER_NAME] * count,
    })
    tmp = path + ".ffbridge.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(conf, fh, indent=4)
        fh.write("\n")
    os.replace(tmp, path)
    print("Selected", PRINTER_NAME, "in Bambu Studio")


def remove(out_dir):
    for kind in ("machine", "process", "filament"):
        for path in glob.glob(os.path.join(out_dir, kind, "*" + PRINTER_NAME + "*")):
            if path.endswith((".json", ".info")):
                os.remove(path)
                print("removed", path)


def copy_assets():
    """Copy the Creator 5 artwork next to the bridge (Bambu Studio needs absolute paths)."""
    os.makedirs(ASSET_DIR, exist_ok=True)
    found = {}
    for name, src in FF_ASSETS.items():
        src = os.path.join(FF_PROFILES, src)
        dst = os.path.join(ASSET_DIR, name)
        if os.path.exists(src):
            shutil.copyfile(src, dst)
        if os.path.exists(dst):
            found[name] = dst
    return found


def generate(skip=()):
    """Build the presets from the two apps' profiles: [(kind, preset), ...]."""
    bs = build_index(BS_PROFILES)
    ff = build_index(FF_PROFILES)
    out = []
    machine = overlay(flatten(bs, "machine", "Voron 2.4 250 0.4 nozzle"),
                      flatten(ff, "machine", "Flashforge Creator 5 0.4 nozzle"), skip)
    machine.update({
        "printer_settings_id": PRINTER_NAME,
        "printer_model": "",
        "printer_variant": "0.4",
        "printer_technology": "FFF",
        "nozzle_diameter": ["0.4"],
        "gcode_flavor": "klipper",
        "change_filament_gcode": CHANGE_FILAMENT_GCODE,
        "host_type": "octoprint",
        "printhost_authorization_type": "key",
        "default_print_profile": PROCESSES[0][0],
        "default_filament_profile": [FILAMENTS[0][0]],
        "printer_notes": "Creator 5 tool changer: filament 1-4 = tool head / slot 1-4.",
        "thumbnail_size": ["140x110"],
        "bed_temperature_formula": "by_highest_temp",
    })
    out.append(("machine", finish(machine, PRINTER_NAME, "machine")))

    for name, base_name, ff_name in PROCESSES:
        proc = overlay(flatten(bs, "process", base_name), flatten(ff, "process", ff_name), skip)
        proc.update({
            "print_settings_id": name,
            "compatible_printers": [PRINTER_NAME],
            "compatible_printers_condition": "",
            # Separate tool heads: no purge tower needed between colours.
            "enable_prime_tower": "0",
        })
        out.append(("process", finish(proc, name, "process")))

    for name, base_name, ff_name in FILAMENTS:
        ff_fil = flatten(ff, "filament", ff_name)
        fil = overlay(flatten(bs, "filament", base_name), ff_fil, skip)
        # The Creator 5 has one PEI plate, but Bambu Studio hides the plate
        # picker for non-Bambu printers and keeps whatever plate type a
        # MakerWorld project used. Give every plate type the PEI temperatures.
        for key in list(fil):
            if key.endswith("_plate_temp"):
                fil[key] = list(ff_fil["hot_plate_temp"])
            elif key.endswith("_plate_temp_initial_layer"):
                fil[key] = list(ff_fil["hot_plate_temp_initial_layer"])
        fil.update({
            "filament_settings_id": [name],
            "compatible_printers": [PRINTER_NAME],
            "compatible_printers_condition": "",
            "compatible_prints": [],
            "compatible_prints_condition": "",
        })
        out.append(("filament", finish(fil, name, "filament")))
    return out


def save_snapshot(presets):
    for kind, preset in presets:
        snap = dict(preset)
        for key in LOCAL_KEYS:
            snap.pop(key, None)
        write(SNAPSHOT_DIR, kind, snap)


def load_snapshot():
    presets = []
    for kind in ("machine", "process", "filament"):
        for path in sorted(glob.glob(os.path.join(SNAPSHOT_DIR, kind, "*.json"))):
            with open(path, encoding="utf-8") as fh:
                presets.append((kind, json.load(fh)))
    return presets


def build(out_dir, api_key, port, skip=()):
    if os.path.isdir(BS_PROFILES) and os.path.isdir(FF_PROFILES):
        presets = generate(skip)
        save_snapshot(presets)
    elif os.path.isdir(os.path.join(SNAPSHOT_DIR, "machine")):
        print("Using the saved presets in", SNAPSHOT_DIR)
        presets = load_snapshot()
    else:
        sys.exit("Can't build the presets: Flash Studio isn't installed and %s is missing." % SNAPSHOT_DIR)
    assets = copy_assets()
    host = "http://127.0.0.1:%d" % port
    for kind, preset in presets:
        preset = dict(preset)
        if kind == "machine":
            preset.update({
                "print_host": host,
                "print_host_webui": host + "/",
                "printhost_apikey": api_key,
                # Show the real Creator 5 build plate in the 3D view.
                "bed_custom_model": assets.get("bed_model.stl", ""),
                "bed_custom_texture": assets.get("bed_texture.png", ""),
            })
        write(out_dir, kind, preset)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("out_dir", nargs="?")
    ap.add_argument("--auto", action="store_true", help="install into Bambu Studio's user preset folder")
    ap.add_argument("--print-dir", action="store_true")
    ap.add_argument("--remove", action="store_true")
    ap.add_argument("--api-key", default="change-me")
    ap.add_argument("--port", type=int, default=8180)
    args = ap.parse_args()
    target = args.out_dir or (bambu_user_dir() if (args.auto or args.print_dir or args.remove) else None)
    if not target:
        ap.error("give OUTPUT_DIR or --auto")
    if args.print_dir:
        print(target)
    elif args.remove:
        remove(target)
    else:
        first_install = not os.path.exists(os.path.join(target, "machine", PRINTER_NAME + ".json"))
        os.makedirs(target, exist_ok=True)
        build(target, args.api_key, args.port)
        if args.auto and first_install:
            select_printer()
