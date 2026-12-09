# Installs the FlashForge Creator 5 bridge for Bambu Studio (Windows).
#   irm https://raw.githubusercontent.com/jhicken/flashforge-bambu-bridge/main/install.ps1 | iex
#   install.cmd                 install / update (safe to re-run)
#   install.cmd uninstall       remove the background task and the presets
param([string]$Action = "install")

function Install-FFBridge([string]$Action, [string]$Dir) {
    $ErrorActionPreference = "Stop"
    $Repo = if ($env:FF_BRIDGE_REPO) { $env:FF_BRIDGE_REPO } else { "jhicken/flashforge-bambu-bridge" }
    $TaskName = "FlashForge Creator 5 bridge"
    $Home5 = Join-Path $env:USERPROFILE "FlashForgeBridge"
    $ProgressPreference = "SilentlyContinue"

    # Run with "irm ... | iex": download the project first.
    if (-not $Dir -or -not (Test-Path (Join-Path $Dir "ff_bridge.py"))) {
        Write-Host "Downloading the FlashForge bridge ..."
        $tmp = Join-Path ([IO.Path]::GetTempPath()) ("ffbridge-" + [guid]::NewGuid())
        New-Item -ItemType Directory $tmp | Out-Null
        Invoke-WebRequest -UseBasicParsing "https://codeload.github.com/$Repo/zip/refs/heads/main" -OutFile "$tmp\src.zip"
        Expand-Archive "$tmp\src.zip" $tmp
        $Dir = (Get-ChildItem $tmp -Directory | Select-Object -First 1).FullName
    }

    # Run from %USERPROFILE%\FlashForgeBridge so cleaning up Downloads doesn't break printing.
    if ($Action -ne "uninstall" -and ((Resolve-Path $Dir).Path.TrimEnd('\') -ine $Home5)) {
        Write-Host "Copying the bridge to $Home5 ..."
        robocopy $Dir $Home5 /E /XF config.json config.json.tmp bridge.log /XD .git docs __pycache__ /NFL /NDL /NJH /NJS /NP | Out-Null
        if ($LASTEXITCODE -ge 8) { throw "Couldn't copy the files to $Home5" }
        Remove-Item -Force -ErrorAction SilentlyContinue (Join-Path $Dir "printer.json")
        if ($tmp) { Remove-Item -Recurse -Force -ErrorAction SilentlyContinue $tmp }
        $Dir = $Home5
    }

    # Python 3.8+ (python.org installer, "py" launcher, or winget).
    function Find-Python {
        $cands = @("py -3", "python", "python3") + @(Get-ChildItem "$env:LOCALAPPDATA\Programs\Python\Python3*\python.exe" -ErrorAction SilentlyContinue | ForEach-Object { $_.FullName })
        foreach ($cand in $cands) {
            $parts = @($cand -split " (?=-)")
            $extra = @($parts | Select-Object -Skip 1)
            try {
                $exe = & $parts[0] @extra -c "import sys; assert sys.version_info >= (3, 8); print(sys.executable)" 2>$null
                if ($LASTEXITCODE -eq 0 -and $exe) { return $exe.Trim() }
            } catch { }
        }
        return $null
    }
    $Py = Find-Python
    if (-not $Py -and (Get-Command winget -ErrorAction SilentlyContinue)) {
        $answer = Read-Host "Python 3 is needed. Install it now with winget? [Y/n]"
        if ($answer -notmatch '^[nN]') {
            winget install -e --id Python.Python.3.12 --scope user --accept-package-agreements --accept-source-agreements
            $Py = Find-Python
        }
    }
    if (-not $Py) {
        throw ("Python 3 is needed. Install it from https://www.python.org/downloads/ " +
               "(or run: winget install Python.Python.3.12), then run this again.")
    }
    $PyW = Join-Path (Split-Path $Py) "pythonw.exe"
    if (-not (Test-Path $PyW)) { $PyW = $Py }

    # Bambu Studio rewrites its preset files when it quits, so it must be closed.
    $studio = @(Get-Process -Name "bambu-studio", "BambuStudio" -ErrorAction SilentlyContinue)
    $reopen = $null
    if ($studio) {
        $answer = Read-Host "Bambu Studio is open. Quit it now so the printer can be added? [Y/n]"
        if ($answer -match '^[nN]') { throw "Quit Bambu Studio, then run this again." }
        $reopen = $studio[0].Path
        $studio | ForEach-Object { [void]$_.CloseMainWindow() }
        for ($i = 0; $i -lt 30 -and (Get-Process -Name "bambu-studio", "BambuStudio" -ErrorAction SilentlyContinue); $i++) { Start-Sleep 1 }
        if (Get-Process -Name "bambu-studio", "BambuStudio" -ErrorAction SilentlyContinue) {
            throw "Bambu Studio is still open (unsaved project?). Quit it, then run this again."
        }
    }

    if ($Action -eq "uninstall") {
        Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue
        & $Py (Join-Path $Dir "make_presets.py") --remove
        Write-Host "Removed the bridge task and the FlashForge Creator 5 presets."
        return
    }

    $Bridge = Join-Path $Dir "ff_bridge.py"
    $Log = Join-Path $Dir "bridge.log"

    # 1. Config + API key (created on first run; a setup zip brings printer.json along).
    $ApiKey = (& $Py $Bridge --print-api-key).Trim()
    $Port = (& $Py $Bridge --print-port).Trim()

    # 2. Bambu Studio presets.
    & $Py (Join-Path $Dir "make_presets.py") --auto --api-key $ApiKey --port $Port
    if ($LASTEXITCODE -ne 0) { throw "Couldn't write the Bambu Studio presets." }

    # 3. Background task: starts at sign-in, restarts if it stops, no console window.
    Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    $act = New-ScheduledTaskAction -Execute $PyW -Argument "`"$Bridge`" --log `"$Log`"" -WorkingDirectory $Dir
    $trigger = New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME"
    $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
        -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) `
        -MultipleInstances IgnoreNew
    Register-ScheduledTask -TaskName $TaskName -Action $act -Trigger $trigger -Settings $settings `
        -Description "Lets Bambu Studio print to the FlashForge Creator 5 (http://127.0.0.1:$Port/)" -Force | Out-Null
    Start-ScheduledTask -TaskName $TaskName

    for ($i = 0; $i -lt 15; $i++) {
        try {
            Invoke-WebRequest -UseBasicParsing -TimeoutSec 2 -Headers @{ "X-Api-Key" = $ApiKey } `
                "http://127.0.0.1:$Port/api/version" | Out-Null
        } catch { Start-Sleep -Seconds 1; continue }
        Write-Host "Bridge is running: http://127.0.0.1:$Port/" -ForegroundColor Green
        & $Py -c "import json,sys; c=json.load(open(sys.argv[1])); sys.exit(0 if c['printer_ip'] and c['serial'] and c['check_code'] else 1)" (Join-Path $Dir "config.json")
        if ($LASTEXITCODE -ne 0) {
            Write-Host ""
            Write-Host "Last step: type the printer's check code in the page that just opened"
            Write-Host "(printer screen: Settings > Network > LAN-only mode)."
            Start-Process "http://127.0.0.1:$Port/settings"
        }
        Write-Host ""
        Write-Host "Done! In Bambu Studio pick the printer `"FlashForge Creator 5`" (under User presets)." -ForegroundColor Green
        if ($reopen) { Start-Process $reopen }
        return
    }
    throw "The bridge didn't start; see $Log"
}

$scriptDir = if ($PSCommandPath) { Split-Path -Parent $PSCommandPath } else { $null }
try {
    Install-FFBridge $Action $scriptDir
} catch {
    Write-Host $_.Exception.Message -ForegroundColor Red
    if ($PSCommandPath) { exit 1 }
}
