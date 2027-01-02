<#
.SYNOPSIS
    Doc-2-Markdown Windows 11 launcher.
.DESCRIPTION
    Creates an isolated Python 3.12 virtual environment on first run and starts
    ``doc2md app`` bound strictly to 127.0.0.1.

    IMPORTANT: Never pre-creates %LOCALAPPDATA%\Doc-2-Markdown or any of its
    subfolders. doc2md creates its own private data directories with owner-only
    NTFS ACLs on first write and refuses pre-created folders.
#>

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

# Parse arguments manually without [CmdletBinding()] so both PowerShell-style
# (-NoOpen, -Browser, -SetupModels, -Port 5055) and CLI-style (--no-open,
# --browser, --port 5055) flags work identically in Windows PowerShell 5.1 and pwsh 7.
$SetupModels = $false
$NoOpen = $false
$AppArgs = [System.Collections.Generic.List[string]]::new()
for ($i = 0; $i -lt $args.Count; $i++) {
    $tok = [string]$args[$i]
    switch -Regex ($tok) {
        '^(?i:-SetupModels|--setup-models)$' { $SetupModels = $true; break }
        '^(?i:-NoOpen|--no-open)$'           { $NoOpen = $true; break }
        '^(?i:-Browser|--browser)$'          { $AppArgs.Add("--browser"); break }
        '^(?i:-Port|--port)$'                { $AppArgs.Add("--port"); break }
        default                              { $AppArgs.Add($tok); break }
    }
}

# Local-only: disable telemetry and remote model lookups before any Python import.
# Never set DOC2MD_ALLOW_CLOUD here.
$env:ORT_DISABLE_TELEMETRY = "1"
$env:HF_HUB_OFFLINE = "1"
$env:HF_HUB_DISABLE_TELEMETRY = "1"
$env:HF_HUB_DISABLE_UPDATE_CHECK = "1"
$env:TRANSFORMERS_OFFLINE = "1"
$env:DO_NOT_TRACK = "1"
$env:OTEL_SDK_DISABLED = "true"
$env:PYTHONUTF8 = "1"

$BundleDir = Split-Path -Parent $MyInvocation.MyCommand.Path

# Add common UB-Mannheim Tesseract install locations for this process if not already on PATH.
foreach ($tessDir in @(
    (Join-Path $env:ProgramFiles "Tesseract-OCR"),
    (Join-Path $env:LOCALAPPDATA "Programs\Tesseract-OCR")
)) {
    if ($tessDir -and (Test-Path (Join-Path $tessDir "tesseract.exe"))) {
        if (-not (($env:PATH -split ";") -contains $tessDir)) {
            $env:PATH = "$tessDir;$env:PATH"
        }
    }
}

function Test-Python312X64 {
    param([string]$ExePath, [string[]]$PrefixArgs = @())
    try {
        $probe = & $ExePath @PrefixArgs -c "import sys; print(sys.executable) if (sys.version_info[:2] == (3, 12) and sys.maxsize > 2**32) else sys.exit(1)" 2>$null
        if ($LASTEXITCODE -eq 0 -and $probe) {
            return ($probe | Select-Object -First 1).Trim()
        }
    } catch {
        return $null
    }
    return $null
}

function Find-Python312 {
    $pyLauncher = Get-Command "py.exe" -ErrorAction SilentlyContinue
    if ($pyLauncher) {
        $found = Test-Python312X64 -ExePath $pyLauncher.Source -PrefixArgs @("-3.12")
        if ($found) { return $found }
    }
    foreach ($cmdName in @("python3.12.exe", "python.exe")) {
        $cmd = Get-Command $cmdName -ErrorAction SilentlyContinue
        if ($cmd) {
            $found = Test-Python312X64 -ExePath $cmd.Source
            if ($found) { return $found }
        }
    }
    $candidates = @(
        (Join-Path $env:LOCALAPPDATA "Programs\Python\Python312\python.exe"),
        (Join-Path $env:ProgramFiles "Python312\python.exe")
    )
    foreach ($candidate in $candidates) {
        if ($candidate -and (Test-Path $candidate)) {
            $found = Test-Python312X64 -ExePath $candidate
            if ($found) { return $found }
        }
    }
    return $null
}

$SystemPython = Find-Python312
if (-not $SystemPython) {
    [Console]::Error.WriteLine("Doc-2-Markdown requires 64-bit Python 3.12.")
    [Console]::Error.WriteLine("Install Python 3.12 (64-bit) from https://www.python.org/downloads/windows/ and try again.")
    exit 1
}

# Keep the virtual environment outside %LOCALAPPDATA%\Doc-2-Markdown so we never
# pre-create doc2md's private ACL-protected data directory.
$PrivateDataDir = [System.IO.Path]::GetFullPath((Join-Path $env:LOCALAPPDATA "Doc-2-Markdown"))
if ($env:DOC2MD_VENV_DIR -and $env:DOC2MD_VENV_DIR.Trim()) {
    $VenvDir = [System.IO.Path]::GetFullPath($env:DOC2MD_VENV_DIR.Trim())
} elseif (Test-Path (Join-Path $BundleDir ".doc2md-installed")) {
    # Installed per-user copy under %LOCALAPPDATA%\Programs\Doc-2-Markdown:
    # keeping the venv inside the install folder lets the uninstaller remove it cleanly
    # while leaving %LOCALAPPDATA%\Doc-2-Markdown (user data) untouched.
    $VenvDir = [System.IO.Path]::GetFullPath((Join-Path $BundleDir ".venv-3.12"))
} else {
    $VenvDir = [System.IO.Path]::GetFullPath((Join-Path $env:LOCALAPPDATA "Doc-2-Markdown-Runtime\.venv-3.12"))
}

$ProtectedDirs = [System.Collections.Generic.List[string]]::new()
$ProtectedDirs.Add($PrivateDataDir)
if ($env:DOC2MD_DATA_DIR -and $env:DOC2MD_DATA_DIR.Trim()) {
    $ProtectedDirs.Add([System.IO.Path]::GetFullPath($env:DOC2MD_DATA_DIR.Trim()))
}
foreach ($protected in $ProtectedDirs) {
    $protectedPrefix = $protected.TrimEnd("\") + "\"
    if ($VenvDir.Equals($protected, [System.StringComparison]::OrdinalIgnoreCase) -or
        $VenvDir.StartsWith($protectedPrefix, [System.StringComparison]::OrdinalIgnoreCase)) {
        [Console]::Error.WriteLine("Refusing to place virtual environment inside doc2md's private data folder ($protected).")
        exit 1
    }
}

$VenvPython = Join-Path $VenvDir "Scripts\python.exe"
if (-not (Test-Path $VenvPython)) {
    Write-Host "Creating isolated Python 3.12 environment (one-time setup)..."
    $venvParent = Split-Path -Parent $VenvDir
    if ($venvParent -and -not (Test-Path $venvParent)) {
        New-Item -ItemType Directory -Path $venvParent -Force | Out-Null
    }
    & $SystemPython -m venv $VenvDir
    if ($LASTEXITCODE -ne 0) {
        [Console]::Error.WriteLine("Failed to create Python 3.12 virtual environment.")
        exit $LASTEXITCODE
    }
}

function Get-ManifestHash {
    $sha = [System.Security.Cryptography.SHA256]::Create()
    try {
        $parts = @()
        foreach ($rel in @("pyproject.toml", "src\doc2md\__init__.py", "requirements.txt")) {
            $full = Join-Path $BundleDir $rel
            if (Test-Path $full) {
                $fileBytes = [System.IO.File]::ReadAllBytes($full)
                $fileHash = ([BitConverter]::ToString($sha.ComputeHash($fileBytes))).Replace("-", "").ToLowerInvariant()
                $parts += $fileHash
            }
        }
        $joined = ($parts -join "`n")
        $bytes = [System.Text.Encoding]::UTF8.GetBytes($joined)
        return ([BitConverter]::ToString($sha.ComputeHash($bytes))).Replace("-", "").ToLowerInvariant()
    } finally {
        $sha.Dispose()
    }
}

$StampPath = Join-Path $VenvDir "installed-app.sha256"
$ExpectedHash = Get-ManifestHash
$InstalledHash = if (Test-Path $StampPath) { (Get-Content -Path $StampPath -Raw).Trim() } else { "" }

$NeedsInstall = $InstalledHash -ne $ExpectedHash
if (-not $NeedsInstall) {
    & $VenvPython -c "import doc2md, flask" 2>$null
    if ($LASTEXITCODE -ne 0) {
        $NeedsInstall = $true
    }
}

if ($NeedsInstall) {
    Write-Host "Installing Doc-2-Markdown local dependencies into the isolated environment..."
    $pyproject = Join-Path $BundleDir "pyproject.toml"
    if (Test-Path $pyproject) {
        & $VenvPython -m pip install --disable-pip-version-check --no-input "${BundleDir}[app]"
    } else {
        & $VenvPython -m pip install --disable-pip-version-check --no-input -r (Join-Path $BundleDir "requirements.txt") "pywebview>=5.0"
    }
    if ($LASTEXITCODE -ne 0) {
        [Console]::Error.WriteLine("Failed to install Doc-2-Markdown dependencies.")
        exit $LASTEXITCODE
    }
    Set-Content -Path $StampPath -Value $ExpectedHash -Encoding ASCII -NoNewline
}

# Tell doc2md where app.py and frontend/ live. Do not override DOC2MD_DATA_DIR
# unless the caller set it; on Windows doc2md uses %LOCALAPPDATA%\Doc-2-Markdown
# and creates it itself with owner-only ACLs.
$env:DOC2MD_APP_DIR = $BundleDir
$SrcDir = Join-Path $BundleDir "src"
if (Test-Path $SrcDir) {
    $env:PYTHONPATH = if ($env:PYTHONPATH) { "$SrcDir;$env:PYTHONPATH" } else { $SrcDir }
}

Set-Location $BundleDir

if ($SetupModels) {
    Write-Host "Downloading checksum-verified Docling OCR and table models (~384 MB, public weights only)..."
    & $VenvPython -m doc2md models download
    exit $LASTEXITCODE
}

$LaunchArgs = [System.Collections.Generic.List[string]]::new()
$LaunchArgs.Add("-m")
$LaunchArgs.Add("doc2md")
$LaunchArgs.Add("app")
$hasPortArg = $false
foreach ($arg in $AppArgs) {
    if ($arg -eq "--port" -or $arg -like "--port=*") {
        $hasPortArg = $true
        break
    }
}
if (-not $hasPortArg -and $env:DOC2MD_PORT -and $env:DOC2MD_PORT.Trim()) {
    $LaunchArgs.Add("--port")
    $LaunchArgs.Add($env:DOC2MD_PORT.Trim())
}
if ($NoOpen) {
    $LaunchArgs.Add("--no-open")
}
foreach ($arg in $AppArgs) {
    $LaunchArgs.Add($arg)
}

Write-Host "Starting Doc-2-Markdown (local only - 127.0.0.1)..."
& $VenvPython @LaunchArgs
exit $LASTEXITCODE
