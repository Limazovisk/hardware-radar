$ErrorActionPreference = "Stop"
$proj = Split-Path -Parent $MyInvocation.MyCommand.Path
$envFile = Join-Path $proj ".env"
$venvPy = Join-Path $proj ".venv\Scripts\python.exe"

if (-not (Test-Path $envFile)) {
    Write-Host ""
    Write-Host "=== Configuracao inicial do Monitor Local OLX (Garantia) ===" -ForegroundColor Cyan
    Write-Host "Este modo roda SOMENTE a OLX Brasil (com Garantia) no seu PC (~40 MB RAM, 0% GPU)."
    Write-Host "Nao conflita com o GitHub Actions (que continua cuidando 24/7 da KaBuM + 10 canais)."
    Write-Host ""

    $secGemini = Read-Host "Cole sua GEMINI_API_KEY" -AsSecureString
    $geminiKey = [System.Net.NetworkCredential]::new('', $secGemini).Password.Trim()

    $secTg = Read-Host "Cole seu TELEGRAM_BOT_TOKEN" -AsSecureString
    $tgToken = [System.Net.NetworkCredential]::new('', $secTg).Password.Trim()

    $tgChat = (Read-Host "Cole seu TELEGRAM_CHAT_ID (ex: 8619087712)").Trim()

    if (-not $geminiKey -or -not $tgToken -or -not $tgChat) {
        Write-Host "Os 3 valores sao obrigatorios." -ForegroundColor Red
        exit 1
    }

    $content = @(
        "GEMINI_API_KEY=$geminiKey"
        "TELEGRAM_BOT_TOKEN=$tgToken"
        "TELEGRAM_CHAT_ID=$tgChat"
        "OLX_POLL_INTERVAL_SECONDS=600"
    ) -join "`r`n"

    [System.IO.File]::WriteAllText($envFile, $content + "`r`n", (New-Object System.Text.UTF8Encoding($false)))
    $geminiKey = $null
    $tgToken = $null
    Write-Host "Arquivo .env salvo localmente com sucesso!" -ForegroundColor Green
    Write-Host ""
}

Set-Location $proj
Write-Host "[Radar OLX Local] Monitorando OLX Brasil (Garantia) a cada 10 min... (Ctrl+C para encerrar)" -ForegroundColor Green
& $venvPy -u -m radar.main --only-olx
