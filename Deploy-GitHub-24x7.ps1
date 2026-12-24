$ErrorActionPreference = "Stop"
$proj = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $proj

Write-Host ""
Write-Host "=== Deploy 24/7 no GitHub Actions (Gratis, sem depender do PC) ===" -ForegroundColor Cyan

if (-not (Get-Command git -ErrorAction SilentlyContinue)) {
    throw "git nao encontrado no PATH."
}
if (-not (Get-Command gh -ErrorAction SilentlyContinue)) {
    throw "GitHub CLI (gh) nao encontrado no PATH."
}

# Confirma autenticacao no gh
gh auth status | Out-Host
if ($LASTEXITCODE -ne 0) {
    throw "Faca login no GitHub CLI antes com: gh auth login"
}

$repoName = Read-Host "Nome do repositorio privado no GitHub (Enter = hardware-radar)"
if (-not $repoName.Trim()) {
    $repoName = "hardware-radar"
}
$repoName = $repoName.Trim()

# Inicializa Git se necessario
if (-not (Test-Path ".git")) {
    git init -b main
}

# Configura identidade local do Git se nao existir (evita erro "Author identity unknown")
$prevPref = $ErrorActionPreference
$ErrorActionPreference = "Continue"
try {
    $gitName = (git config user.name 2>$null)
    $gitEmail = (git config user.email 2>$null)
    if (-not $gitName -or -not $gitEmail) {
        $ghLogin = (gh api user --jq ".login" 2>$null)
        if ($LASTEXITCODE -ne 0 -or -not $ghLogin) {
            $ghLogin = "hardware-radar-user"
        }
        $ghLogin = "$ghLogin".Trim()
        if (-not $gitName) {
            git config user.name $ghLogin
        }
        if (-not $gitEmail) {
            git config user.email "$ghLogin@users.noreply.github.com"
        }
        Write-Host "Identidade local do Git configurada como: $ghLogin" -ForegroundColor DarkGray
    }
} finally {
    $ErrorActionPreference = $prevPref
}

# Commit inicial dos arquivos (sem .env / .venv)
git add .
if ($LASTEXITCODE -ne 0) {
    throw "Falha ao executar git add."
}
$pending = git status --porcelain
if ($pending) {
    git commit -m "feat: radar automatico de hardware 24/7"
    if ($LASTEXITCODE -ne 0) {
        throw "Falha ao criar o commit inicial no Git."
    }
}

# Cria ou reutiliza repositorio privado (PowerShell 5.1 Safe: evita NativeCommandError sob Stop)
$existing = $null
$prevPref = $ErrorActionPreference
$ErrorActionPreference = "Continue"
try {
    $viewOut = gh repo view $repoName --json nameWithOwner --jq ".nameWithOwner" 2>$null
    if ($LASTEXITCODE -eq 0 -and $viewOut) {
        $existing = "$viewOut".Trim()
    }
} finally {
    $ErrorActionPreference = $prevPref
}

if (-not $existing) {
    Write-Host "Criando repositorio privado '$repoName'..." -ForegroundColor Yellow
    gh repo create $repoName --private --source . --remote origin --push
    if ($LASTEXITCODE -ne 0) {
        throw "Falha ao criar o repositorio privado '$repoName' no GitHub."
    }
} else {
    Write-Host "Usando repositorio existente: $existing" -ForegroundColor Green
    $hasOrigin = $null
    $prevPref = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        $originOut = git remote get-url origin 2>$null
        if ($LASTEXITCODE -eq 0 -and $originOut) {
            $hasOrigin = "$originOut".Trim()
        }
    } finally {
        $ErrorActionPreference = $prevPref
    }
    if (-not $hasOrigin) {
        git remote add origin "https://github.com/$existing.git"
        if ($LASTEXITCODE -ne 0) {
            throw "Falha ao configurar o remote origin."
        }
    }
    git push -u origin main
    if ($LASTEXITCODE -ne 0) {
        throw "Falha ao enviar o codigo para o GitHub (git push)."
    }
}

# Coleta segredos com entrada oculta (nunca grava no Git)
Write-Host ""
Write-Host "Agora vamos cadastrar os 3 GitHub Secrets com seguranca:" -ForegroundColor Cyan
Write-Host "1) GEMINI_API_KEY (https://aistudio.google.com/apikey)"
Write-Host "2) TELEGRAM_BOT_TOKEN (token do @BotFather)"
Write-Host "3) TELEGRAM_CHAT_ID (detectado AUTOMATICAMENTE — basta mandar /start pro seu bot!)"
Write-Host ""

$secGemini = Read-Host "Cole sua GEMINI_API_KEY" -AsSecureString
$geminiKey = [System.Net.NetworkCredential]::new('', $secGemini).Password.Trim()

$secTg = Read-Host "Cole seu TELEGRAM_BOT_TOKEN" -AsSecureString
$tgToken = [System.Net.NetworkCredential]::new('', $secTg).Password.Trim()

if (-not $geminiKey -or -not $tgToken) {
    throw "GEMINI_API_KEY e TELEGRAM_BOT_TOKEN sao obrigatorios."
}

$tgChat = (Read-Host "TELEGRAM_CHAT_ID (aperte Enter para detectar automaticamente)").Trim()

if (-not $tgChat) {
    Write-Host ""
    Write-Host "Buscando seu Chat ID automaticamente via API do Telegram..." -ForegroundColor Yellow
    $updatesUrl = "https://api.telegram.org/bot$tgToken/getUpdates"
    $prompted = $false
    $deadline = (Get-Date).AddSeconds(120)

    while (-not $tgChat -and (Get-Date) -lt $deadline) {
        try {
            $resp = Invoke-RestMethod -Uri $updatesUrl -TimeoutSec 10
            if ($resp.ok -and $resp.result) {
                $withMsg = @($resp.result | Where-Object { $_.message -and $_.message.chat -and $_.message.chat.id })
                if ($withMsg.Count -gt 0) {
                    $lastChat = $withMsg[-1].message.chat
                    $tgChat = "$($lastChat.id)"
                    $displayName = if ($lastChat.username) { "@$($lastChat.username)" } elseif ($lastChat.first_name) { "$($lastChat.first_name)" } else { "usuario" }
                    Write-Host "Chat ID detectado automaticamente: $tgChat ($displayName)" -ForegroundColor Green
                    break
                }
            }
        } catch {
            Write-Host "Aviso ao consultar Telegram: $($_.Exception.Message)" -ForegroundColor DarkYellow
        }

        if (-not $prompted) {
            Write-Host "Abra o Telegram, entre no seu bot (@OfertasAnti_bot) e mande /start ou 'oi' agora... Aguardando sua mensagem (ate 2 minutos)..." -ForegroundColor Yellow
            $prompted = $true
        }
        Start-Sleep -Seconds 2
    }

    if (-not $tgChat) {
        throw "Tempo esgotado (2 minutos) sem detectar mensagem no bot. Confira se o TELEGRAM_BOT_TOKEN esta correto, mande /start para o @OfertasAnti_bot no Telegram e execute o script novamente."
    }
}

$geminiKey | gh secret set GEMINI_API_KEY
if ($LASTEXITCODE -ne 0) { throw "Falha ao salvar o secret GEMINI_API_KEY." }
$tgToken   | gh secret set TELEGRAM_BOT_TOKEN
if ($LASTEXITCODE -ne 0) { throw "Falha ao salvar o secret TELEGRAM_BOT_TOKEN." }
$tgChat    | gh secret set TELEGRAM_CHAT_ID
if ($LASTEXITCODE -ne 0) { throw "Falha ao salvar o secret TELEGRAM_CHAT_ID." }
$geminiKey = $null
$tgToken   = $null

Write-Host ""
Write-Host "Secrets salvos com sucesso! Disparando a primeira execucao na nuvem..." -ForegroundColor Green
gh workflow run hardware-radar.yml
if ($LASTEXITCODE -ne 0) { throw "Falha ao disparar o workflow hardware-radar.yml." }
Write-Host ""
Write-Host "Pronto! Seu Radar de Hardware agora roda 24/7 no GitHub Actions a cada 15 min." -ForegroundColor Green
Write-Host "Para acompanhar os logs: gh run list --workflow=hardware-radar.yml" -ForegroundColor DarkGray
