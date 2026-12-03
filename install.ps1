#Requires -Version 5.1
[Console]::OutputEncoding = [Text.Encoding]::UTF8
$ErrorActionPreference = 'Continue'

$RepoDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$SkillName = "jianying-auto"
$VenvDir = Join-Path $RepoDir ".venv"
$VenvPy = Join-Path $VenvDir "Scripts\python.exe"

Write-Host "==> [1/4] Setting up Python virtual environment (.venv)..."
$uvCmd = Get-Command uv -ErrorAction SilentlyContinue
if ($uvCmd) {
    if (-not (Test-Path $VenvPy)) {
        & uv venv --python 3.12 $VenvDir
    }
    & uv pip install --python $VenvPy "git+https://github.com/GuanYixuan/pyJianYingDraft.git" uiautomation
} else {
    $pyCmd = Get-Command python -ErrorAction SilentlyContinue
    if (-not $pyCmd) { $pyCmd = Get-Command py -ErrorAction SilentlyContinue }
    if (-not $pyCmd) {
        Write-Error "Python 3.10+ not found in PATH. Install Python 3.12 first."
        exit 1
    }
    if (-not (Test-Path $VenvPy)) {
        & $pyCmd.Source -m venv $VenvDir
    }
    & $VenvPy -m pip install "git+https://github.com/GuanYixuan/pyJianYingDraft.git" uiautomation
}
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

Write-Host "==> [2/4] Checking ffmpeg & cua-driver..."
$ff = Get-Command ffmpeg -ErrorAction SilentlyContinue
if ($ff) { Write-Host "  ffmpeg: $($ff.Source)" } else { Write-Host "  WARN: ffmpeg not found (install via: winget install Gyan.FFmpeg)" }
$cua = Get-Command cua-driver -ErrorAction SilentlyContinue
if ($cua) { Write-Host "  cua-driver: $($cua.Source)" } else { Write-Host "  WARN: cua-driver not found (install via: irm https://cua.ai/driver/install.ps1 | iex)" }

Write-Host "==> [3/4] Running environment verification..."
& $VenvPy (Join-Path $RepoDir "scripts\check_env.py")

Write-Host "==> [4/4] Linking Agent Skill to detected AI clients..."
$SkillTargets = @(
    (Join-Path $env:USERPROFILE ".gemini\config\skills"),
    (Join-Path $env:USERPROFILE ".gemini\antigravity-cli\skills"),
    (Join-Path $env:USERPROFILE ".claude\skills"),
    (Join-Path $env:USERPROFILE ".codex\skills")
)
foreach ($root in $SkillTargets) {
    if (Test-Path $root) {
        $dst = Join-Path $root $SkillName
        if (Test-Path $dst) { Remove-Item $dst -Recurse -Force }
        try {
            New-Item -ItemType Junction -Path $dst -Target $RepoDir -ErrorAction Stop | Out-Null
            Write-Host "  Junction -> $dst"
        } catch {
            Copy-Item -Path $RepoDir -Destination $dst -Recurse -Force
            Write-Host "  Copied   -> $dst"
        }
    }
}

Write-Host "Done."
