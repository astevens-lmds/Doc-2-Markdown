<#
.SYNOPSIS
    Check Windows 11 prerequisites for Doc-2-Markdown without downloading anything silently.
.DESCRIPTION
    Inspects Python 3.12 (64-bit), Microsoft Edge WebView2 Runtime, and Tesseract OCR.
    Never makes network requests automatically. When run interactively without -CheckOnly,
    offers to open the official Microsoft / UB-Mannheim / Python download pages only if
    the user explicitly types Y.
#>
[CmdletBinding()]
param(
    [switch]$CheckOnly,
    [switch]$Json
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$WebView2Guid = "{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"
$WebView2Url = "https://go.microsoft.com/fwlink/p/?LinkId=2124703"
$WebView2DocsUrl = "https://developer.microsoft.com/en-us/microsoft-edge/webview2/"
$TesseractUrl = "https://github.com/UB-Mannheim/tesseract/wiki"
$PythonUrl = "https://www.python.org/downloads/windows/"

function Get-WebView2Version {
    $keys = @(
        "HKLM:\SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\$WebView2Guid",
        "HKCU:\Software\Microsoft\EdgeUpdate\Clients\$WebView2Guid",
        "HKLM:\SOFTWARE\Microsoft\EdgeUpdate\Clients\$WebView2Guid"
    )
    foreach ($key in $keys) {
        try {
            if (Test-Path $key) {
                $pv = (Get-ItemProperty -Path $key -Name "pv" -ErrorAction Stop).pv
                if ($pv -and $pv.ToString().Trim() -and $pv.ToString().Trim() -ne "0.0.0.0") {
                    return $pv.ToString().Trim()
                }
            }
        } catch {
            continue
        }
    }
    return $null
}

function Get-TesseractPath {
    $cmd = Get-Command "tesseract.exe" -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    foreach ($candidate in @(
        (Join-Path $env:ProgramFiles "Tesseract-OCR\tesseract.exe"),
        (Join-Path $env:LOCALAPPDATA "Programs\Tesseract-OCR\tesseract.exe")
    )) {
        if ($candidate -and (Test-Path $candidate)) {
            return $candidate
        }
    }
    return $null
}

function Get-Python312Path {
    $pyLauncher = Get-Command "py.exe" -ErrorAction SilentlyContinue
    if ($pyLauncher) {
        try {
            $out = & $pyLauncher.Source -3.12 -c "import sys; print(sys.executable) if (sys.version_info[:2] == (3, 12) and sys.maxsize > 2**32) else sys.exit(1)" 2>$null
            if ($LASTEXITCODE -eq 0 -and $out) { return ($out | Select-Object -First 1).Trim() }
        } catch {}
    }
    foreach ($candidate in @(
        (Get-Command "python3.12.exe" -ErrorAction SilentlyContinue | ForEach-Object { $_.Source }),
        (Get-Command "python.exe" -ErrorAction SilentlyContinue | ForEach-Object { $_.Source }),
        (Join-Path $env:LOCALAPPDATA "Programs\Python\Python312\python.exe"),
        (Join-Path $env:ProgramFiles "Python312\python.exe")
    )) {
        if ($candidate -and (Test-Path $candidate)) {
            try {
                $out = & $candidate -c "import sys; print(sys.executable) if (sys.version_info[:2] == (3, 12) and sys.maxsize > 2**32) else sys.exit(1)" 2>$null
                if ($LASTEXITCODE -eq 0 -and $out) { return ($out | Select-Object -First 1).Trim() }
            } catch {}
        }
    }
    return $null
}

$osBuild = [Environment]::OSVersion.Version.Build
$pythonPath = Get-Python312Path
$wv2Version = Get-WebView2Version
$tessPath = Get-TesseractPath

$result = [ordered]@{
    windows_build         = $osBuild
    windows_11_or_newer   = ($osBuild -ge 22000)
    python_312_found      = [bool]$pythonPath
    python_312_path       = $pythonPath
    webview2_found        = [bool]$wv2Version
    webview2_version      = $wv2Version
    webview2_installer    = $WebView2Url
    webview2_info         = $WebView2DocsUrl
    tesseract_found       = [bool]$tessPath
    tesseract_path        = $tessPath
    tesseract_installer   = $TesseractUrl
}

if ($Json) {
    $result | ConvertTo-Json -Depth 4
    exit 0
}

Write-Host "Doc-2-Markdown Windows Prerequisite Check (local-only, no automatic downloads)"
Write-Host "----------------------------------------------------------------------------"
Write-Host ("Windows build:        {0} {1}" -f $osBuild, $(if ($osBuild -ge 22000) { "(Windows 11)" } else { "(note: target is Windows 11, build 22000+)" }))
Write-Host ("Python 3.12 (64-bit): {0}" -f $(if ($pythonPath) { "OK ($pythonPath)" } else { "NOT FOUND - required ($PythonUrl)" }))
Write-Host ("Edge WebView2:        {0}" -f $(if ($wv2Version) { "OK (v$wv2Version)" } else { "NOT FOUND - optional native window; falls back to default browser ($WebView2Url)" }))
Write-Host ("Tesseract OCR:        {0}" -f $(if ($tessPath) { "OK ($tessPath)" } else { "NOT FOUND - needed for local scanned-PDF OCR ($TesseractUrl)" }))
Write-Host ""

if (-not $CheckOnly) {
    if (-not $pythonPath) {
        $ans = Read-Host "Open official Python 3.12 (64-bit) download page in your browser? [y/N]"
        if ($ans -match "^[Yy]") { Start-Process $PythonUrl }
    }
    if (-not $wv2Version) {
        Write-Host "Microsoft Edge WebView2 Runtime displays Doc-2-Markdown in a native Windows window (127.0.0.1 only)."
        $ans = Read-Host "Open official Microsoft Edge WebView2 Runtime installer page? [y/N]"
        if ($ans -match "^[Yy]") { Start-Process $WebView2DocsUrl }
    }
    if (-not $tessPath) {
        Write-Host "UB-Mannheim Tesseract OCR runs 100% locally on scanned pages. Select English and Orientation (OSD) data."
        $ans = Read-Host "Open official UB-Mannheim Tesseract OCR installer page? [y/N]"
        if ($ans -match "^[Yy]") { Start-Process $TesseractUrl }
    }
}
exit 0
