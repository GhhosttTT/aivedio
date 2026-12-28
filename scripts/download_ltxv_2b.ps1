$ErrorActionPreference = 'Stop'

$root = Split-Path -Parent $PSScriptRoot
$checkpointDir = Join-Path $root 'ComfyUI\models\checkpoints'
$textEncoderDir = Join-Path $root 'ComfyUI\models\text_encoders'
New-Item -ItemType Directory -Force -Path $checkpointDir, $textEncoderDir | Out-Null

function Download-Model([string]$url, [string]$target, [string]$sha256) {
    if (Test-Path $target) {
        Write-Host "Exists: $target"
    } else {
        Write-Host "Downloading: $target"
        & curl.exe -L --fail --retry 5 --retry-delay 5 -C - -o $target $url
        if ($LASTEXITCODE -ne 0) { throw "Download failed: $url" }
    }
    $actual = (Get-FileHash -Algorithm SHA256 -LiteralPath $target).Hash.ToLowerInvariant()
    if ($sha256 -and $actual -ne $sha256.ToLowerInvariant()) {
        throw "SHA256 mismatch: $target`nExpected: $sha256`nActual: $actual"
    }
    Write-Host "SHA256 OK: $target"
}

# Official Lightricks 2B distilled checkpoint. Keep LOCAL_VIDEO_MODEL=auto
# until the installed workflow passes a real single-shot acceptance test.
Download-Model `
    'https://huggingface.co/Lightricks/LTX-Video/resolve/main/ltxv-2b-0.9.8-distilled.safetensors' `
    (Join-Path $checkpointDir 'ltxv-2b-0.9.8-distilled.safetensors') `
    '76aa8c4786af752fa6f951947129d5290c3c6c0b2fadcadea6b5e114ae2cad8f'

# T5 XXL FP8 encoder used by the official ComfyUI LTXV 2B workflow.
Download-Model `
    'https://huggingface.co/comfyanonymous/flux_text_encoders/resolve/main/t5xxl_fp8_e4m3fn_scaled.safetensors' `
    (Join-Path $textEncoderDir 't5xxl_fp8_e4m3fn_scaled.safetensors') `
    ''

Write-Host "LTXV 2B files are ready. Restart ComfyUI, run preflight-video-workflow, then set LOCAL_VIDEO_MODEL=ltx for a single-shot acceptance test."
