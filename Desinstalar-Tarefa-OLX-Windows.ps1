$ErrorActionPreference = "Stop"
$taskName = "HardwareRadar-OLX-Garantia"

$existing = Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
if ($existing) {
    Unregister-ScheduledTask -TaskName $taskName -Confirm:$false
    Write-Host "Tarefa '$taskName' removida com sucesso!" -ForegroundColor Green
} else {
    Write-Host "Tarefa '$taskName' nao estava instalada." -ForegroundColor Yellow
}
