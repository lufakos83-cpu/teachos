# Ενημέρωση του TeachOS μετά από αποσυμπίεση νέας έκδοσης.
# Χρήση (από τον φάκελο C:\agent\teachos):
#   powershell -ExecutionPolicy Bypass -File scripts\update.ps1

$ErrorActionPreference = "Stop"
$root = Split-Path $PSScriptRoot -Parent
Set-Location $root

Write-Host "1/5 Σταματάω το TeachOS..."
Stop-ScheduledTask -TaskName TeachOS -ErrorAction SilentlyContinue
$venv = Join-Path $root ".venv"
Get-Process | Where-Object {
    $_.Path -and $_.Path.StartsWith($venv, [System.StringComparison]::OrdinalIgnoreCase)
} | Stop-Process -Force
Start-Sleep -Seconds 2

Write-Host "2/5 Ενημερώνω τις βιβλιοθήκες..."
uv sync
if ($LASTEXITCODE -ne 0) { throw "Το uv sync απέτυχε. Δεν άλλαξε τίποτα στη βάση." }

Write-Host "3/5 Ενημερώνω τη βάση (με backup πριν)..."
uv run teachos migrate
if ($LASTEXITCODE -ne 0) { throw "Το migrate απέτυχε. Η βάση έμεινε όπως ήταν." }

Write-Host "4/5 Έλεγχος..."
uv run teachos doctor

Write-Host "5/5 Ξεκινάω το TeachOS..."
Start-ScheduledTask -TaskName TeachOS
Write-Host ""
Write-Host "Έτοιμο. Άνοιξε http://localhost:8000"
