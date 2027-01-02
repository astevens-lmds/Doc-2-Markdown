<#
.SYNOPSIS
    End-to-end smoke test for the unsigned per-user Windows installer.
.DESCRIPTION
    Verifies on Windows:
    1. Silent per-user install succeeds without admin rights.
    2. Start-menu shortcut and app files are installed, while %LOCALAPPDATA%\Doc-2-Markdown
       is NOT pre-created by the installer.
    3. Installed app starts via start_windows.ps1, binds strictly to 127.0.0.1,
       creates %LOCALAPPDATA%\Doc-2-Markdown itself with owner-only ACLs,
       reports show_in_explorer=true, and converts a synthetic PDF via the local API.
    4. Silent uninstaller removes the installed app, venv, and shortcuts while leaving
       %LOCALAPPDATA%\Doc-2-Markdown and user exports completely intact.
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$InstallerPath,
    [int]$Port = 5055
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

if (-not (Test-Path $InstallerPath -PathType Leaf)) {
    throw "Installer not found: $InstallerPath"
}

$InstallDir = Join-Path $env:LOCALAPPDATA "Programs\Doc-2-Markdown"
$PrivateDataDir = Join-Path $env:LOCALAPPDATA "Doc-2-Markdown"
$StartMenuDir = Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs\Doc-2-Markdown"
$WorkDir = Join-Path ([System.IO.Path]::GetTempPath()) ("doc2md-smoke-" + [Guid]::NewGuid().ToString("N"))
$ExportDir = Join-Path $WorkDir "user-exports"
$ExportSentinel = Join-Path $ExportDir "keep-after-uninstall.md"
$ServerProc = $null

# Ensure a clean starting point on the runner so we truly prove the installer does not pre-create data dir.
if (Test-Path $PrivateDataDir) {
    throw "Pre-existing private data dir found at $PrivateDataDir before installer smoke test."
}
if (Test-Path $InstallDir) {
    throw "Pre-existing install dir found at $InstallDir before installer smoke test."
}

New-Item -ItemType Directory -Path $ExportDir -Force | Out-Null
Set-Content -Path $ExportSentinel -Value "# Synthetic user export (must survive uninstall)" -Encoding UTF8

try {
    Write-Host "0a. Verifying installer refuses /DIR= targeting, inside, or containing $PrivateDataDir ..."
    foreach ($forbidden in @(
        $PrivateDataDir,
        (Join-Path $PrivateDataDir "nested"),
        $env:LOCALAPPDATA
    )) {
        $badProc = Start-Process -FilePath $InstallerPath `
            -ArgumentList "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/DIR=`"$forbidden`"" `
            -Wait -PassThru
        if ($badProc.ExitCode -eq 0) {
            throw "Installer accepted forbidden /DIR=$forbidden (expected non-zero exit code)!"
        }
        if (Test-Path $PrivateDataDir) {
            throw "Forbidden /DIR=$forbidden created $PrivateDataDir!"
        }
    }
    Write-Host "   Confirmed: all forbidden /DIR= paths were refused without creating $PrivateDataDir."

    Write-Host "0b. Verifying non-default /DIR= install and uninstall preserves sibling user files..."
    $CustomDir = Join-Path $WorkDir "custom-install"
    $SiblingUserFile = Join-Path $CustomDir "existing-user-export.md"
    $SiblingContent = "# Pre-existing user export in custom install folder"
    New-Item -ItemType Directory -Path $CustomDir -Force | Out-Null
    Set-Content -Path $SiblingUserFile -Value $SiblingContent -Encoding UTF8

    $customInstall = Start-Process -FilePath $InstallerPath `
        -ArgumentList "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/DIR=`"$CustomDir`"" `
        -Wait -PassThru
    if ($customInstall.ExitCode -ne 0) {
        throw "Custom /DIR= install failed with code $($customInstall.ExitCode)"
    }
    if (-not (Test-Path (Join-Path $CustomDir "Doc2MD.cmd") -PathType Leaf)) {
        throw "Expected Doc2MD.cmd in custom install dir $CustomDir"
    }
    # Simulate launcher-created .venv-3.12 to ensure uninstall cleans it while keeping sibling files.
    New-Item -ItemType Directory -Path (Join-Path $CustomDir ".venv-3.12") -Force | Out-Null
    Set-Content -Path (Join-Path $CustomDir ".venv-3.12\marker.txt") -Value "venv" -Encoding ASCII

    $customUninst = Start-Process -FilePath (Join-Path $CustomDir "unins000.exe") `
        -ArgumentList "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART" `
        -Wait -PassThru
    if ($customUninst.ExitCode -ne 0) {
        throw "Custom /DIR= uninstaller failed with code $($customUninst.ExitCode)"
    }
    $customCleanDeadline = (Get-Date).AddSeconds(30)
    while ((Get-Date) -lt $customCleanDeadline -and (
        (Test-Path (Join-Path $CustomDir "Doc2MD.cmd")) -or
        (Test-Path (Join-Path $CustomDir ".venv-3.12"))
    )) {
        Start-Sleep -Milliseconds 500
    }
    foreach ($removed in @("Doc2MD.cmd", "app.py", "start_windows.ps1", ".venv-3.12")) {
        if (Test-Path (Join-Path $CustomDir $removed)) {
            throw "Custom /DIR= uninstall left behind $removed in $CustomDir"
        }
    }
    if (-not (Test-Path $SiblingUserFile -PathType Leaf)) {
        throw "BLOCKING BUG: Custom /DIR= uninstaller deleted sibling user file $SiblingUserFile!"
    }
    if ((Get-Content -Path $SiblingUserFile -Raw).Trim() -ne $SiblingContent) {
        throw "Sibling user file content was altered during uninstall!"
    }
    if (Test-Path $PrivateDataDir) {
        throw "Custom /DIR= install created $PrivateDataDir!"
    }
    Write-Host "   Confirmed: custom /DIR= uninstall removed app & venv while preserving sibling user file."

    Write-Host "1. Installing silently at default path (per-user, no admin)..."
    $installProc = Start-Process -FilePath $InstallerPath `
        -ArgumentList "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART" `
        -Wait -PassThru
    if ($installProc.ExitCode -ne 0) {
        throw "Installer exited with code $($installProc.ExitCode)"
    }

    Write-Host "2. Verifying installed files, Start-menu shortcut, and absence of pre-created private data dir..."
    foreach ($rel in @("Doc2MD.cmd", "start_windows.ps1", "app.py", "frontend\index.html", ".doc2md-installed", "unins000.exe")) {
        $p = Join-Path $InstallDir $rel
        if (-not (Test-Path $p -PathType Leaf)) {
            throw "Expected installed file missing: $p"
        }
    }
    $shortcut = Join-Path $StartMenuDir "Doc-2-Markdown.lnk"
    if (-not (Test-Path $shortcut -PathType Leaf)) {
        throw "Expected Start-menu shortcut missing: $shortcut"
    }
    if (Test-Path $PrivateDataDir) {
        throw "BINDING CONSTRAINT VIOLATION: Installer pre-created $PrivateDataDir!"
    }
    Write-Host "   Confirmed: $PrivateDataDir was NOT pre-created by the installer."

    Write-Host "3. Starting installed app on 127.0.0.1:$Port ..."
    $stdoutLog = Join-Path $WorkDir "launcher.stdout.log"
    $stderrLog = Join-Path $WorkDir "launcher.stderr.log"
    $startScript = Join-Path $InstallDir "start_windows.ps1"
    $ServerProc = Start-Process -FilePath "powershell.exe" `
        -ArgumentList "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", "`"$startScript`"", "-NoOpen", "--port", "$Port" `
        -WorkingDirectory $InstallDir `
        -RedirectStandardOutput $stdoutLog `
        -RedirectStandardError $stderrLog `
        -PassThru

    $BaseUrl = "http://127.0.0.1:$Port"
    $Deadline = (Get-Date).AddSeconds(360)
    $Ready = $false
    while ((Get-Date) -lt $Deadline) {
        if ($ServerProc.HasExited) {
            $outText = if (Test-Path $stdoutLog) { Get-Content $stdoutLog -Raw } else { "" }
            $errText = if (Test-Path $stderrLog) { Get-Content $stderrLog -Raw } else { "" }
            throw "Installed app exited early (code $($ServerProc.ExitCode)).`nSTDOUT:`n$outText`nSTDERR:`n$errText"
        }
        try {
            $resp = Invoke-RestMethod -Uri "$BaseUrl/api/status" -TimeoutSec 2 -NoProxy
            if ($resp.status -eq "online") {
                $Ready = $true
                break
            }
        } catch {
            Start-Sleep -Seconds 1
        }
    }
    if (-not $Ready) {
        $errText = if (Test-Path $stderrLog) { Get-Content $stderrLog -Raw } else { "" }
        throw "Timed out waiting for installed app at $BaseUrl/api/status.`nSTDERR:`n$errText"
    }
    Write-Host "   Server is online at $BaseUrl."

    Write-Host "4. Verifying loopback-only bind, owner-only ACL on private data dir, and synthetic PDF conversion..."
    $listeners = @(Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction Stop)
    if ($listeners.Count -eq 0) {
        throw "No listening socket found on port $Port"
    }
    foreach ($l in $listeners) {
        if ($l.LocalAddress -ne "127.0.0.1") {
            throw "Server bound to non-loopback address: $($l.LocalAddress)"
        }
    }

    if (-not (Test-Path $PrivateDataDir -PathType Container)) {
        throw "Expected doc2md to create $PrivateDataDir on startup."
    }
    $acl = Get-Acl -Path $PrivateDataDir
    $aces = @($acl.Access)
    if (-not $acl.AreAccessRulesProtected -or $aces.Count -ne 1) {
        throw "Expected owner-only protected ACL on $PrivateDataDir (protected=$($acl.AreAccessRulesProtected), aces=$($aces.Count))."
    }
    $currentSid = [System.Security.Principal.WindowsIdentity]::GetCurrent().User
    $aceSid = $aces[0].IdentityReference.Translate([System.Security.Principal.SecurityIdentifier])
    if ($aceSid -ne $currentSid -or
        $aces[0].AccessControlType -ne [System.Security.AccessControl.AccessControlType]::Allow -or
        (($aces[0].FileSystemRights -band [System.Security.AccessControl.FileSystemRights]::FullControl) -ne [System.Security.AccessControl.FileSystemRights]::FullControl)) {
        throw "Expected single FullControl Allow ACE for current user SID ($currentSid); got sid=$aceSid rights=$($aces[0].FileSystemRights) type=$($aces[0].AccessControlType)."
    }
    Write-Host "   Confirmed: $PrivateDataDir created by doc2md with protected owner-only ACL for current user ($currentSid)."

    $VenvPython = Join-Path $InstallDir ".venv-3.12\Scripts\python.exe"
    if (-not (Test-Path $VenvPython -PathType Leaf)) {
        throw "Expected isolated venv inside install dir at $VenvPython"
    }

    $SmokePy = Join-Path $WorkDir "smoke_convert.py"
    @"
import json, re, time, urllib.request, urllib.error, uuid
from pathlib import Path
from doc2md.lab import synthetic

base = "http://127.0.0.1:$Port"
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

with opener.open(base + "/api/status", timeout=10) as r:
    status = json.loads(r.read().decode("utf-8"))
assert status["status"] == "online", status
assert status["features"]["show_in_explorer"] is True, status["features"]

with opener.open(base + "/", timeout=10) as r:
    html = r.read().decode("utf-8")
m = re.search(r'<meta\s+name="session-token"\s+content="([^"]+)"', html)
assert m, "Session token not found in index HTML"
token = m.group(1)

pdf_path = synthetic.build(synthetic.BY_NAME["text_pdf"], Path(r"$WorkDir") / "input")
pdf_bytes = pdf_path.read_bytes()

boundary = "----Doc2MdSmoke" + uuid.uuid4().hex
body = (
    f"--{boundary}\r\n"
    f'Content-Disposition: form-data; name="file"; filename="record.pdf"\r\n'
    f"Content-Type: application/pdf\r\n\r\n"
).encode("utf-8") + pdf_bytes + f"\r\n--{boundary}--\r\n".encode("utf-8")

req = urllib.request.Request(
    base + "/api/convert",
    data=body,
    method="POST",
    headers={
        "Content-Type": f"multipart/form-data; boundary={boundary}",
        "X-Session-Token": token,
    },
)
with opener.open(req, timeout=30) as r:
    submitted = json.loads(r.read().decode("utf-8"))
job_id = submitted["job_id"]

deadline = time.monotonic() + 120
state = None
while time.monotonic() < deadline:
    req = urllib.request.Request(base + f"/api/convert/status/{job_id}", headers={"X-Session-Token": token})
    with opener.open(req, timeout=10) as r:
        state = json.loads(r.read().decode("utf-8"))
    if state["status"] in ("done", "partial", "error", "cancelled"):
        break
    time.sleep(0.5)
assert state and state["status"] == "done", f"Unexpected job state: {state}"

req = urllib.request.Request(base + f"/api/download?job_id={job_id}", headers={"X-Session-Token": token})
with opener.open(req, timeout=15) as r:
    md = r.read().decode("utf-8")
assert "Synthetic Medical Record" in md and "Jane Placeholder" in md, f"Unexpected markdown output: {md[:300]}"

# Verify /api/reveal refuses an unallowed path with 403
req = urllib.request.Request(
    base + "/api/reveal",
    data=json.dumps({"path": str(pdf_path)}).encode("utf-8"),
    method="POST",
    headers={"Content-Type": "application/json", "X-Session-Token": token},
)
try:
    opener.open(req, timeout=10)
    raise AssertionError("Expected 403 for unallowed /api/reveal path")
except urllib.error.HTTPError as exc:
    assert exc.code == 403, exc.code

print("SMOKE_CONVERT_OK", job_id)
"@ | Set-Content -Path $SmokePy -Encoding UTF8

    & $VenvPython $SmokePy
    if ($LASTEXITCODE -ne 0) {
        throw "Synthetic PDF conversion smoke test failed (exit $LASTEXITCODE)."
    }

    Write-Host "5. Stopping installed app..."
    & taskkill /PID $ServerProc.Id /T /F | Out-Null
    $ServerProc = $null
    Start-Sleep -Seconds 2

    Write-Host "6. Running silent uninstaller..."
    $Uninstaller = Join-Path $InstallDir "unins000.exe"
    $uninstProc = Start-Process -FilePath $Uninstaller `
        -ArgumentList "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART" `
        -Wait -PassThru
    if ($uninstProc.ExitCode -ne 0) {
        throw "Uninstaller exited with code $($uninstProc.ExitCode)"
    }

    # Inno Setup spawns a tiny temporary copy to delete unins000.exe and {app} after exit.
    $cleanDeadline = (Get-Date).AddSeconds(30)
    while ((Get-Date) -lt $cleanDeadline -and (Test-Path $InstallDir)) {
        Start-Sleep -Milliseconds 500
    }

    if (Test-Path $InstallDir) {
        throw "Install directory still exists after uninstall: $InstallDir"
    }
    if (Test-Path $StartMenuDir) {
        throw "Start-menu folder still exists after uninstall: $StartMenuDir"
    }
    if (-not (Test-Path $PrivateDataDir -PathType Container)) {
        throw "Uninstaller deleted private user data directory: $PrivateDataDir"
    }
    if (-not (Test-Path (Join-Path $PrivateDataDir "logs\events.log") -PathType Leaf)) {
        throw "Uninstaller deleted private data contents (logs\events.log missing under $PrivateDataDir)"
    }
    if (-not (Test-Path $ExportSentinel -PathType Leaf)) {
        throw "Uninstaller deleted user export file: $ExportSentinel"
    }
    Write-Host "   Confirmed: app and shortcuts removed; user data and exports preserved."
    Write-Host "Windows installer smoke test PASSED."
} finally {
    if ($ServerProc -and -not $ServerProc.HasExited) {
        & taskkill /PID $ServerProc.Id /T /F 2>$null | Out-Null
    }
    if (Test-Path $WorkDir) {
        Remove-Item -Path $WorkDir -Recurse -Force -ErrorAction SilentlyContinue
    }
}
