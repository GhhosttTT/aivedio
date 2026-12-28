param(
    [string]$PythonExe = "F:\study\localmodel\.venv\Scripts\python.exe",
    [string]$ComfyUIDir = "F:\study\aishortmovie\aivedio\ComfyUI",
    [int]$Port = 8188,
    [string]$HostAddress = "127.0.0.1",
    [int]$StartupTimeoutSeconds = 180,
    [ValidateSet("lowvram", "normalvram")]
    [string]$VramMode = "lowvram",
    [switch]$Foreground
)

$ErrorActionPreference = "Stop"

if (-not (Test-Path -LiteralPath $PythonExe)) {
    throw "Python runtime not found: $PythonExe"
}

if (-not (Test-Path -LiteralPath (Join-Path $ComfyUIDir "main.py"))) {
    throw "ComfyUI main.py not found under: $ComfyUIDir"
}

$logDir = Join-Path (Split-Path $ComfyUIDir -Parent) "storage\logs"
New-Item -ItemType Directory -Force -Path $logDir | Out-Null

$stdoutLog = Join-Path $logDir "comfyui.out.log"
$stderrLog = Join-Path $logDir "comfyui.err.log"

$alreadyOpen = Test-NetConnection $HostAddress -Port $Port -InformationLevel Quiet
if ($alreadyOpen) {
    Write-Host "ComfyUI is already running at http://${HostAddress}:${Port}"
    Write-Host "stdout: $stdoutLog"
    Write-Host "stderr: $stderrLog"
    exit 0
}

$argsList = @(
    "-X", "faulthandler", "-u",
    "main.py",
    "--listen", $HostAddress,
    "--port", "$Port",
    "--$VramMode",
    "--log-stdout"
)

# On small Windows hosts keep the allocator and offload path synchronous.
# Avoid retaining page-locked staging buffers across SDXL / Wan model swaps.
if ($VramMode -eq "lowvram") {
    $argsList += @(
        "--disable-async-offload", "--disable-pinned-memory",
        "--disable-cuda-malloc", "--reserve-vram", "1.5"
    )
}

if ($Foreground) {
    Push-Location $ComfyUIDir
    try {
        & $PythonExe @argsList
    }
    finally {
        Pop-Location
    }
    exit $LASTEXITCODE
}

$process = Start-Process `
    -FilePath $PythonExe `
    -WorkingDirectory $ComfyUIDir `
    -ArgumentList $argsList `
    -WindowStyle Hidden `
    -RedirectStandardOutput $stdoutLog `
    -RedirectStandardError $stderrLog `
    -PassThru

$isOpen = $false
$deadline = (Get-Date).AddSeconds($StartupTimeoutSeconds)
while (-not $isOpen -and (Get-Date) -lt $deadline) {
    if ($process.HasExited) {
        break
    }
    Start-Sleep -Seconds 2
    $isOpen = Test-NetConnection $HostAddress -Port $Port -InformationLevel Quiet
}

if (-not $isOpen) {
    Write-Host "ComfyUI did not become ready on ${HostAddress}:${Port}."
    if ($process.HasExited) {
        Write-Host "ComfyUI process exited with code $($process.ExitCode)."
    }
    Write-Host "stdout: $stdoutLog"
    Write-Host "stderr: $stderrLog"
    exit 1
}

Write-Host "ComfyUI is running at http://${HostAddress}:${Port}"
Write-Host "stdout: $stdoutLog"
Write-Host "stderr: $stderrLog"
