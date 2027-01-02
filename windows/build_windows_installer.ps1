<#
.SYNOPSIS
    Build the unsigned per-user Windows 11 installer (Inno Setup 6) from an explicit allowlist.
.DESCRIPTION
    Stages only allowlisted runtime files (never .env, config.json, logs, jobs, tests,
    caches, or converted documents) into a clean temporary directory and compiles
    windows/Doc-2-Markdown.iss with ISCC.exe.
#>
[CmdletBinding()]
param(
    [string]$OutputDir = "",
    [switch]$StageOnly,
    [string]$StageOutputDir = ""
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$RepoRoot = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
if (-not $OutputDir) {
    $OutputDir = Join-Path $RepoRoot "dist"
} else {
    $OutputDir = [System.IO.Path]::GetFullPath($OutputDir)
}

$InitFile = Join-Path $RepoRoot "src\doc2md\__init__.py"
$InitContent = Get-Content -Path $InitFile -Raw -Encoding UTF8
if ($InitContent -match '__version__\s*=\s*"([^"]+)"') {
    $Version = $Matches[1]
} else {
    throw "Could not determine __version__ from $InitFile"
}

# Explicit allowlist of runtime files — matches build_mac_installer.sh's strict policy.
$StaticFiles = @(
    "Doc2MD.cmd",
    "start_windows.ps1",
    "app.py",
    "pdf_to_markdown.py",
    "rag_module.py",
    "batch_convert.py",
    "requirements.txt",
    "pyproject.toml",
    "README.md",
    "LICENSE",
    "CHANGELOG.md",
    "windows\check_prereqs.ps1",
    "frontend\index.html",
    "frontend\app.js",
    "frontend\index.css",
    "frontend\favicon.svg"
)

function Assert-NotReparsePoint {
    param([string]$Path)
    $item = Get-Item -LiteralPath $Path -Force
    if (($item.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0) {
        throw "Refusing reparse point/symlink in build allowlist: $Path"
    }
}

$SrcPkgDir = Join-Path $RepoRoot "src\doc2md"
if (-not (Test-Path $SrcPkgDir -PathType Container)) {
    throw "Missing package directory: $SrcPkgDir"
}
Assert-NotReparsePoint (Join-Path $RepoRoot "src")
Assert-NotReparsePoint $SrcPkgDir

$PackageFiles = Get-ChildItem -Path $SrcPkgDir -Filter "*.py" -Recurse -File |
    Where-Object { $_.FullName -notmatch '[\\/]__pycache__[\\/]' } |
    Sort-Object FullName

$AllFiles = [System.Collections.Generic.List[string]]::new()
foreach ($rel in $StaticFiles) {
    $full = Join-Path $RepoRoot $rel
    if (-not (Test-Path $full -PathType Leaf)) {
        throw "Missing required runtime file: $rel"
    }
    Assert-NotReparsePoint $full
    $AllFiles.Add($rel)
}
foreach ($py in $PackageFiles) {
    Assert-NotReparsePoint $py.FullName
    $rel = $py.FullName.Substring($RepoRoot.Length).TrimStart("\", "/")
    $AllFiles.Add($rel)
}

if ($StageOnly) {
    if (-not $StageOutputDir) {
        throw "-StageOnly requires -StageOutputDir"
    }
    $StageDir = $StageOutputDir
    if (Test-Path $StageDir) {
        Remove-Item -Path $StageDir -Recurse -Force
    }
    New-Item -ItemType Directory -Path $StageDir -Force | Out-Null
} else {
    $StageDir = Join-Path ([System.IO.Path]::GetTempPath()) ("doc2md-win-stage-" + [Guid]::NewGuid().ToString("N"))
    New-Item -ItemType Directory -Path $StageDir -Force | Out-Null
}

try {
    foreach ($rel in $AllFiles) {
        $src = Join-Path $RepoRoot $rel
        $dst = Join-Path $StageDir $rel
        $dstParent = Split-Path -Parent $dst
        if (-not (Test-Path $dstParent)) {
            New-Item -ItemType Directory -Path $dstParent -Force | Out-Null
        }
        Copy-Item -LiteralPath $src -Destination $dst -Force
    }

    # Marker read by start_windows.ps1 so installed copies keep .venv-3.12 inside {app}
    # (removed cleanly on uninstall without touching %LOCALAPPDATA%\Doc-2-Markdown).
    Set-Content -Path (Join-Path $StageDir ".doc2md-installed") -Value "version=$Version" -Encoding ASCII

    # Defense-in-depth audit of staged tree: reject secrets, logs, converted outputs, or caches.
    $StagedFiles = Get-ChildItem -Path $StageDir -Recurse -File
    foreach ($f in $StagedFiles) {
        $rel = $f.FullName.Substring($StageDir.Length).TrimStart("\", "/")
        if ($rel -match '(^|[\\/])(\.env|config\.json|usage\.json|custom_prompts\.json|__pycache__|tests|jobs|logs|docling-slots|page-slots)($|[\\/])' -or
            $rel -match '\.(pdf|docx|msg|eml|epub|mobi|log|pyc|pyo|sqlite|db)$') {
            throw "Unexpected file in installer stage: $rel"
        }
    }

    Write-Host "Staged $($StagedFiles.Count) runtime files for Doc-2-Markdown $Version."
    if ($StageOnly) {
        exit 0
    }

    function Find-Iscc {
        $cmd = Get-Command "ISCC.exe" -ErrorAction SilentlyContinue
        if ($cmd) { return $cmd.Source }
        foreach ($candidate in @(
            "${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe",
            "$env:ProgramFiles\Inno Setup 6\ISCC.exe",
            "$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe"
        )) {
            if ($candidate -and (Test-Path $candidate)) {
                return $candidate
            }
        }
        return $null
    }

    $Iscc = Find-Iscc
    if (-not $Iscc) {
        throw "Inno Setup 6 (ISCC.exe) not found. Install Inno Setup 6 or add ISCC.exe to PATH."
    }

    New-Item -ItemType Directory -Path $OutputDir -Force | Out-Null
    $IssPath = Join-Path $RepoRoot "windows\Doc-2-Markdown.iss"

    Write-Host "Compiling unsigned Windows installer with $Iscc ..."
    & $Iscc "/DMyAppVersion=$Version" "/DMyStageDir=$StageDir" "/DMyOutputDir=$OutputDir" $IssPath
    if ($LASTEXITCODE -ne 0) {
        throw "ISCC.exe failed with exit code $LASTEXITCODE"
    }

    $InstallerExe = Join-Path $OutputDir "Doc-2-Markdown-$Version-win64-setup.exe"
    if (-not (Test-Path $InstallerExe)) {
        throw "Expected installer not found at $InstallerExe"
    }

    $Hash = (Get-FileHash -Path $InstallerExe -Algorithm SHA256).Hash.ToLowerInvariant()
    $ShaFile = "$InstallerExe.sha256"
    Set-Content -Path $ShaFile -Value "$Hash  $(Split-Path -Leaf $InstallerExe)" -Encoding ASCII
    Write-Host "Built installer: $InstallerExe"
    Write-Host "SHA-256: $Hash"
} finally {
    if (-not $StageOnly -and (Test-Path $StageDir)) {
        Remove-Item -Path $StageDir -Recurse -Force -ErrorAction SilentlyContinue
    }
}
