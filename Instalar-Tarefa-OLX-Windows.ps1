$ErrorActionPreference = "Stop"
$proj = Split-Path -Parent $MyInvocation.MyCommand.Path
$envFile = Join-Path $proj ".env"
$pythonw = Join-Path $proj ".venv\Scripts\pythonw.exe"
$logFile = Join-Path $proj "state\olx_local.log"
$taskName = "HardwareRadar-OLX-Garantia"

if (-not (Test-Path $pythonw)) {
    throw "Ambiente virtual nao encontrado em: $pythonw"
}

if (-not (Test-Path $envFile)) {
    Write-Host ""
    Write-Host "=== Configuracao inicial da Tarefa Silenciosa OLX (Garantia) ===" -ForegroundColor Cyan
    Write-Host "Roda invisivel por ~8-15s a cada 5 min via pythonw.exe (0 MB RAM parado, 0% GPU)."
    Write-Host "Nao conflita com o GitHub Actions (que cuida 24/7 da KaBuM + 10 canais)."
    Write-Host ""

    $secGemini = Read-Host "Cole sua GEMINI_API_KEY" -AsSecureString
    $geminiKey = [System.Net.NetworkCredential]::new('', $secGemini).Password.Trim()

    $secTg = Read-Host "Cole seu TELEGRAM_BOT_TOKEN" -AsSecureString
    $tgToken = [System.Net.NetworkCredential]::new('', $secTg).Password.Trim()

    $tgChat = (Read-Host "TELEGRAM_CHAT_ID (numero do seu chat no Telegram)").Trim()

    if (-not $geminiKey -or -not $tgToken -or -not $tgChat) {
        throw "GEMINI_API_KEY, TELEGRAM_BOT_TOKEN e TELEGRAM_CHAT_ID sao obrigatorios."
    }

    $content = @(
        "GEMINI_API_KEY=$geminiKey"
        "TELEGRAM_BOT_TOKEN=$tgToken"
        "TELEGRAM_CHAT_ID=$tgChat"
        "OLX_POLL_INTERVAL_SECONDS=300"
    ) -join "`r`n"

    [System.IO.File]::WriteAllText($envFile, $content + "`r`n", (New-Object System.Text.UTF8Encoding($false)))
    $geminiKey = $null
    $tgToken = $null
    Write-Host "Arquivo .env salvo localmente com sucesso!" -ForegroundColor Green
    Write-Host ""
}

$repoSlug = ""
try {
    $remoteUrl = (& git -C $proj remote get-url origin 2>$null)
    if ($LASTEXITCODE -eq 0 -and $remoteUrl) {
        $remoteUrl = "$remoteUrl".Trim()
        if ($remoteUrl -match 'github\.com[:/]([^/]+/[^/]+?)(?:\.git)?$') {
            $repoSlug = $Matches[1]
        }
    }
} catch {
    $repoSlug = ""
}

$taskArg = "-m radar.main --only-olx --once"
if ($repoSlug) {
    $taskArg = "-m radar.main --only-olx --once --trigger-cloud-repo $repoSlug"
}

$action = New-ScheduledTaskAction `
    -Execute $pythonw `
    -Argument $taskArg `
    -WorkingDirectory $proj

$triggerRepeat = New-ScheduledTaskTrigger `
    -Once `
    -At (Get-Date).AddMinutes(1) `
    -RepetitionInterval (New-TimeSpan -Minutes 5) `
    -RepetitionDuration (New-TimeSpan -Days 3650)

$triggerLogon = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME

$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 4)

Register-ScheduledTask `
    -TaskName $taskName `
    -Action $action `
    -Trigger @($triggerRepeat, $triggerLogon) `
    -Settings $settings `
    -Description "Monitora OLX Brasil com Garantia e aciona o workflow da nuvem (KaBuM + canais) a cada 5 min, de forma invisivel." `
    -Force | Out-Null

Write-Host "Tarefa agendada '$taskName' instalada com sucesso!" -ForegroundColor Green
if ($repoSlug) {
    Write-Host "Gatilho silencioso da nuvem ativado para: $repoSlug" -ForegroundColor Cyan
}
Write-Host "Disparando um teste silencioso agora e aguardando 15 segundos..." -ForegroundColor Cyan

Start-ScheduledTask -TaskName $taskName
Start-Sleep -Seconds 15

if (Test-Path $logFile) {
    Write-Host ""
    Write-Host "=== Ultimas linhas de state\olx_local.log ===" -ForegroundColor Yellow
    Get-Content $logFile -Tail 25
} else {
    Write-Host "Log ainda nao criado — aguarde mais alguns segundos e confira: $logFile" -ForegroundColor DarkYellow
}

Write-Host ""
Write-Host "Pronto! Com o PC ligado, OLX e nuvem (KaBuM + 10 canais) rodam a cada 5 min sem janela visivel." -ForegroundColor Green
Write-Host "Com o PC desligado, o agendamento nativo do GitHub Actions continua como backup." -ForegroundColor DarkGray
Write-Host "Para remover depois: powershell -ExecutionPolicy Bypass -File `"$proj\Desinstalar-Tarefa-OLX-Windows.ps1`"" -ForegroundColor DarkGray
