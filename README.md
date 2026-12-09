<div align="center">

# 🖨️ FlashForge Creator 5 × Bambu Studio

**Click a model on MakerWorld → it opens in Bambu Studio → press Print → it prints on your FlashForge Creator 5.**

Bambu Studio feels native with this printer: its own printer preset, a Bambu-style Device tab with a live camera, and a "which head prints which colour" check before every print. Simple enough for kids.

[![License: AGPL v3](https://img.shields.io/badge/License-AGPL_v3-blue.svg)](LICENSE)
![macOS](https://img.shields.io/badge/macOS-supported-success)
![Windows](https://img.shields.io/badge/Windows-supported-success)
![Python](https://img.shields.io/badge/python-3.8%2B%2C_stdlib_only-informational)

<img src="docs/images/device-light.png" alt="Bambu-style Device page with live camera, temperatures, controls and material station" width="900">

</div>

## ✨ What you get

- **A "FlashForge Creator 5" printer in Bambu Studio.** Machine, process and filament presets, the real build plate in the 3D view, and **Print → Upload and Print**.
- **A Bambu-style Device tab.**
  - Live camera, progress, pause/stop, speed modes, fans, light and Z offset.
  - Nozzle, bed and chamber temperatures.
  - The 4-slot material station, with material and colour editing.
- **The "Send print job" check.** Before printing, see each colour → print head, with a 3D preview coloured by head. Kids press Print, or a grown-up approves first.
- **Two-minute setup.** One command installs everything. The bridge **finds the printer on your network**, so you only type its check code.
- **Nothing in the cloud.** Everything runs on your computer and talks to the printer over your home network.

<table>
<tr>
<td width="55%"><img src="docs/images/send-dialog.png" alt="Send print job dialog with a 3D preview coloured by print head"></td>
<td><img src="docs/images/device-dark.png" alt="Device page in dark mode"></td>
</tr>
<tr>
<td align="center"><sub>Send print job: pick a head for each colour; the 3D view updates</sub></td>
<td align="center"><sub>Dark mode follows your system</sub></td>
</tr>
</table>

## 🚀 Setup (one time, about 2 minutes)

**You need:** a Creator 5 on the same network as the computer, and [Bambu Studio](https://bambulab.com/download/studio) installed and opened at least once.

**1. On the printer:** go to **Settings → Network** and turn on **LAN-only mode**. Leave that screen open; it shows the **check code**.

**2. On the computer:** paste one line.

| | |
|---|---|
| **Mac** (Terminal) | `curl -fsSL https://raw.githubusercontent.com/jhicken/flashforge-bambu-bridge/main/install.sh \| bash` |
| **Windows** (PowerShell) | `irm https://raw.githubusercontent.com/jhicken/flashforge-bambu-bridge/main/install.ps1 \| iex` |

The installer:

- adds the printer to Bambu Studio and selects it;
- starts the bridge, which then starts automatically every time you log in;
- offers to quit Bambu Studio if it's open, and installs Python on Windows if it's missing (via winget).

**3. In the page that opens:** the printer is found automatically. Type the check code and press **Save & test connection**.

<p align="center"><img src="docs/images/setup-find.png" alt="Settings page: Find my printer filled in the IP and serial; type the check code" width="560"></p>

That's it. Open Bambu Studio, and **FlashForge Creator 5** is already selected.

> [!TIP]
> Re-run the same line any time to update. Your settings are kept.
> To remove everything, run `~/FlashForgeBridge/install.sh uninstall` (Mac) or `%USERPROFILE%\FlashForgeBridge\install.cmd uninstall` (Windows).

## 🧒 Printing from MakerWorld

1. On [MakerWorld](https://makerworld.com), click **Open in Bambu Studio**.
2. Make sure the printer at the top left is **FlashForge Creator 5**. If Bambu Studio asks about the project's presets, keep the printer's presets.
3. Click **Slice plate → Print → Upload and Print**.
4. The **Send print job** check appears. Each colour shows which head will print it, and the bridge picks the best match from the loaded spools. Press **▶ Print**.
5. Watch it in Bambu Studio's **Device** tab. When it's done, take the print off.

## 🎨 Multi-colour: which head prints which part

On the Creator 5, **filament 1–4 in Bambu Studio = print head 1–4** (head N uses material-station slot N). Choosing a part's head therefore works like choosing its filament on a Bambu printer with an AMS:

- **Per part:** in **Prepare**, right-click a part → **Change filament** → 1–4 (or select it and press 1–4).
- **Painting:** use **Color painting** with filaments 1–4, as with any multi-colour model.
- **At print time:** in the Send print job check, tap another head to move a whole colour, for example when red is loaded in head 3. The bridge rewrites the tool changes in the G-code.

Models with more than 4 colours must be reduced to 4 first: right-click the parts and change their filament.

<details>
<summary><b>When does the check appear?</b></summary>

Choose in **Settings → Check filaments before printing**:

- **Every time** (default, best for kids): a grown-up taps Print.
- **Only when colours don't match:** starts right away if every colour is already loaded.
- **Never:** always starts right away, using the closest loaded colours.

</details>

## 🔧 How it works

```mermaid
flowchart LR
    MW["🌐 MakerWorld"] -- "Open in Bambu Studio" --> BS["🧩 Bambu Studio<br/>FlashForge Creator 5 preset"]
    BS -- "Upload and Print<br/>(OctoPrint API)" --> BR["🔌 ff_bridge.py<br/>127.0.0.1:8180"]
    BS -. "Device tab (web page)" .-> BR
    BR -- "LAN API :8898<br/>upload · print · control" --> P["🖨️ Creator 5"]
    P -- "camera :8080" --> BR
```

Bambu Studio can send G-code to third-party printers that run OctoPrint, so the bridge pretends to be OctoPrint:

1. **Presets** (`make_presets.py`): a Bambu Studio user printer, plus process and filament presets. They're built from FlashForge's own Creator 5 profiles on top of a Bambu Studio base, and a snapshot is kept in [`presets/`](presets). The printer's "print host" points at the bridge, and its web page is the Device tab.
2. **Bridge** (`ff_bridge.py`): a single Python file using only the standard library.
   - Accepts the upload from Bambu Studio and reads the colours, print time and thumbnail from the G-code.
   - Shows the Send print job check, rewrites the `T0`–`T3` tool changes if you moved a colour to another head, then uploads the file to the printer and starts it through the printer's LAN API.
   - Serves the Device and Settings pages and relays the camera.
   - Finds the printer with the same UDP broadcast FlashForge's own apps use, and follows it if the router gives it a new IP.
3. **Installers** (`install.sh`, `install.ps1`): copy everything to `~/FlashForgeBridge`, write the presets into Bambu Studio's user folder, and register a login service (launchd on Mac, Task Scheduler on Windows).

**Security:**

- The bridge only listens on `127.0.0.1`, so other devices can't use it.
- Bambu Studio authenticates with a per-computer API key.
- The web pages reject cross-site requests.
- The printer's check code stays in `config.json` (mode 600) and is never committed.

## 💻 More computers

Every computer that prints runs its own bridge, and the printer happily accepts several. Install with the same one-liner and use **Find my printer**. Or, on a computer that's already set up, open **Settings → Use on another computer → Setup package with this printer**. It's a zip that includes the printer details, so nothing needs typing. It contains the check code, so keep it on your home network.

## ⚠️ What can't be made native

Some Bambu Studio features only exist for Bambu Lab's own printers. They need Bambu's private protocol, which the Creator 5 doesn't speak:

- the nozzle/AMS sidebar panel and **Sync with printer**;
- the plate-type picker. It doesn't matter here: FlashForge presets use the same PEI temperatures for every plate.
- Bambu's own Device page. Its Device tab shows this bridge's page instead.

The Creator 5 firmware also ignores these network commands, so they appear greyed out (use the touchscreen): **jog/home, bed up/down, load/unload filament and skip object**.

## 🩺 Troubleshooting

| Problem | Fix |
|---|---|
| **Find my printer** finds nothing | Is **LAN-only mode** on, and is the computer on the same network (not a guest Wi-Fi)? You can also type the IP and serial from the printer's network screen. |
| "Rejected the serial number / check code" | Re-type the check code from the printer's network screen. |
| Printer missing in Bambu Studio | Quit Bambu Studio and re-run the installer. Presets go into the Bambu account that was signed in last, so sign in to the account the kids use first. |
| "Wrong API key" when printing | Re-run the installer (it refreshes the preset). |
| Camera says "Connecting…" | The first frame can take ~5 s while the printer's camera wakes up. Check that the camera is enabled on the printer. |
| Anything else | Logs: `~/Library/Logs/flashforge-bridge.log` (Mac) or `%USERPROFILE%\FlashForgeBridge\bridge.log` (Windows). The bridge page is at <http://127.0.0.1:8180/>. |

## 🙏 Credits & license

- Printer, process and filament settings and the build-plate model and texture come from FlashForge's [Orca-Flashforge](https://github.com/FlashForge/Orca-Flashforge) and from [Bambu Studio](https://github.com/bambulab/BambuStudio), both AGPL-3.0. This project is licensed under the [GNU AGPL-3.0](LICENSE) too.
- LAN API details were learned from the FlashForge community, including [FlashForge-RemoteControl](https://github.com/bradselph/FlashForge-RemoteControl).

Not affiliated with FlashForge or Bambu Lab. "FlashForge", "Creator 5", "Bambu Studio" and "MakerWorld" are trademarks of their owners.
