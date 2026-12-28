param(
    [string]$PythonExe = "F:\study\localmodel\.venv\Scripts\python.exe",
    [string]$ModelPath = "F:\study\aishortmovie\aivedio\models\vlm\Qwen2.5-VL-3B-Instruct-Q4_K_M.gguf",
    [string]$ClipModelPath = "F:\study\aishortmovie\aivedio\models\vlm\mmproj-Qwen2.5-VL-3B-Instruct-Q8_0.gguf",
    [string]$ModelAlias = "local-vlm",
    [string]$HostAddress = "127.0.0.1",
    [int]$Port = 8080,
    [int]$ContextSize = 4096,
    [int]$GpuLayers = 20,
    [int]$StartupTimeoutSeconds = 120
)

$ErrorActionPreference = "Stop"

if (-not (Test-Path -LiteralPath $PythonExe)) {
    throw "Python runtime not found: $PythonExe"
}

if (-not (Test-Path -LiteralPath $ModelPath)) {
    throw "GGUF model not found: $ModelPath"
}
if (-not (Test-Path -LiteralPath $ClipModelPath)) {
    throw "Vision projection model not found: $ClipModelPath"
}

$ProjectRoot = Split-Path $PSScriptRoot -Parent
$logDir = Join-Path $ProjectRoot "storage\logs"
New-Item -ItemType Directory -Force -Path $logDir | Out-Null

$stdoutLog = Join-Path $logDir "llama_cpp_review.out.log"
$stderrLog = Join-Path $logDir "llama_cpp_review.err.log"

$alreadyOpen = Test-NetConnection $HostAddress -Port $Port -InformationLevel Quiet
if ($alreadyOpen) {
    Write-Host "llama.cpp review service is already running at http://${HostAddress}:${Port}/v1"
    Write-Host "stdout: $stdoutLog"
    Write-Host "stderr: $stderrLog"
    exit 0
}

$argsList = @(
    "-m", "llama_cpp.server",
    "--model", $ModelPath,
    "--clip_model_path", $ClipModelPath,
    "--model_alias", $ModelAlias,
    "--host", $HostAddress,
    "--port", "$Port",
    "--n_ctx", "$ContextSize",
    "--n_gpu_layers", "$GpuLayers",
    # Qwen2.5-VL must use its multimodal handler; chatml only validates text.
    "--chat_format", "qwen2.5-vl",
    "--verbose", "False"
)

$process = Start-Process `
    -FilePath $PythonExe `
    -WorkingDirectory $ProjectRoot `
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
    Write-Host "llama.cpp review service did not become ready on ${HostAddress}:${Port}."
    if ($process.HasExited) {
        Write-Host "llama.cpp process exited with code $($process.ExitCode)."
    }
    Write-Host "stdout: $stdoutLog"
    Write-Host "stderr: $stderrLog"
    exit 1
}

Write-Host "llama.cpp review service is running at http://${HostAddress}:${Port}/v1"
Write-Host "stdout: $stdoutLog"
Write-Host "stderr: $stderrLog"
