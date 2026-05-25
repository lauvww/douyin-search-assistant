$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

$projectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location -LiteralPath $projectRoot

$envDir = ".venv"
$outputDirName = "Videos"
$logDirName = "logs"
$artifactDirName = "artifacts"
$profileDirName = ".edge_profile_auto"
$envFile = Join-Path $projectRoot ".env"
if (Test-Path -LiteralPath $envFile) {
    foreach ($line in Get-Content -LiteralPath $envFile -Encoding utf8) {
        if ($line -match '^\s*#' -or $line -notmatch '=') {
            continue
        }
        $parts = $line -split '=', 2
        $key = $parts[0].Trim().ToUpperInvariant()
        $value = $parts[1].Trim().Trim('"').Trim("'")
        if ($key -eq "DOUYIN_ENV_DIR") {
            $envDir = $value
        }
        elseif ($key -eq "DOUYIN_OUTPUT_DIR") {
            $outputDirName = $value
        }
        elseif ($key -eq "DOUYIN_DEBUG_LOG_DIR") {
            $logDirName = $value
        }
        elseif ($key -eq "DOUYIN_ARTIFACT_DIR") {
            $artifactDirName = $value
        }
        elseif ($key -eq "DOUYIN_EDGE_PROFILE_DIR") {
            $profileDirName = $value
        }
    }
}

$projectPython = Join-Path $projectRoot (Join-Path $envDir "Scripts\python.exe")
if (-not (Test-Path -LiteralPath $projectPython)) {
    throw "Project Python not found: $projectPython`nPlease run the environment installer first."
}

Write-Host "Checking PyInstaller..."
& $projectPython -c "import importlib.util, sys; sys.exit(0 if importlib.util.find_spec('PyInstaller') else 1)"
if ($LASTEXITCODE -ne 0) {
    Write-Host "PyInstaller is missing. Installing..."
    & $projectPython -m pip install pyinstaller
    if ($LASTEXITCODE -ne 0) {
        throw "PyInstaller installation failed. Please check network or pip configuration."
    }
}

$buildDir = Join-Path $projectRoot "build"
$distRoot = Join-Path $projectRoot "dist"
$distDir = Join-Path $distRoot "douyin_search_assistant"
$distExe = Join-Path $distRoot "douyin_search_assistant.exe"

Write-Host "Cleaning previous build output..."
if (Test-Path -LiteralPath $buildDir) {
    Remove-Item -LiteralPath $buildDir -Recurse -Force
}
if (Test-Path -LiteralPath $distDir) {
    Remove-Item -LiteralPath $distDir -Recurse -Force
}
if (Test-Path -LiteralPath $distExe) {
    Remove-Item -LiteralPath $distExe -Force
}

$specPath = Join-Path $projectRoot "douyin_search_assistant.spec"
Write-Host "Running PyInstaller one-file build..."
& $projectPython -m PyInstaller --noconfirm $specPath
if ($LASTEXITCODE -ne 0) {
    throw "Build failed. Please check the error output above."
}

Write-Host ""
Write-Host "Build completed."
Write-Host "Entry file: $distExe"
Write-Host ""
Write-Host "Deliver dist\douyin_search_assistant.exe to Windows users."
Write-Host "On first launch, it prefers D:\抖音视频下载助手. If D: is unavailable, the user can choose another install/save location."
Write-Host "The desktop shortcut points to the installed copy."


