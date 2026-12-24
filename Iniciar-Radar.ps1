$ErrorActionPreference = "Stop"
$proj = Split-Path -Parent $MyInvocation.MyCommand.Path
$envFile = Join-Path $proj ".env"
$venvPy = Join-Path $proj ".venv\Scripts\python.exe"

if (-not (Test-Path $envFile)) {
    Write-Host ""
    Write-Host "=== Configuracao inicial do Radar de Hardware ===" -ForegroundColor Cyan
    Write-Host "1) GEMINI_API_KEY: pegue gratis em https://aistudio.google.com/apikey"
    Write-Host "2) TELEGRAM_BOT_TOKEN: abra @BotFather no Telegram -> /newbot -> copie o token"
    Write-Host "3) TELEGRAM_CHAT_ID: pode deixar em branco agora e mandar /start pro bot que ele te mostra!"
    Write-Host ""

    $secGemini = Read-Host "Cole sua GEMINI_API_KEY" -AsSecureString
    $geminiKey = [System.Net.NetworkCredential]::new('', $secGemini).Password.Trim()

    $secTg = Read-Host "Cole seu TELEGRAM_BOT_TOKEN" -AsSecureString
    $tgToken = [System.Net.NetworkCredential]::new('', $secTg).Password.Trim()

    $tgChat = (Read-Host "TELEGRAM_CHAT_ID (opcional, aperte Enter para descobrir via /start)").Trim()

    if (-not $geminiKey -or -not $tgToken) {
        Write-Host "GEMINI_API_KEY e TELEGRAM_BOT_TOKEN sao obrigatorios." -ForegroundColor Red
        exit 1
    }

    $content = @(
        "GEMINI_API_KEY=$geminiKey"
        "TELEGRAM_BOT_TOKEN=$tgToken"
        "TELEGRAM_CHAT_ID=$tgChat"
        "POLL_INTERVAL_SECONDS=180"
    ) -join "`r`n"

    [System.IO.File]::WriteAllText($envFile, $content + "`r`n", (New-Object System.Text.UTF8Encoding($false)))
    Write-Host "Arquivo .env salvo localmente com sucesso!" -ForegroundColor Green
    Write-Host ""
}

Set-Location $proj
Write-Host "[Radar de Hardware] Iniciando... (Ctrl+C para encerrar)" -ForegroundColor Green
& $venvPy -m radar.main
