# TeachOS: εγκατάσταση στα Windows 11.
# Εκτέλεση από τον φάκελο του project, σε PowerShell:
#   powershell -ExecutionPolicy Bypass -File scripts\install.ps1
# Το βήμα του firewall χρειάζεται PowerShell "Ως διαχειριστής".

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
Set-Location $Root
$Port = if ($env:TEACHOS_PORT) { $env:TEACHOS_PORT } else { "8000" }

function Ensure-Tool($cmd, $wingetId) {
    if (-not (Get-Command $cmd -ErrorAction SilentlyContinue)) {
        Write-Host "Εγκατάσταση $wingetId ..."
        winget install --id $wingetId -e --accept-source-agreements --accept-package-agreements
        $env:Path = [Environment]::GetEnvironmentVariable("Path", "Machine") + ";" +
                    [Environment]::GetEnvironmentVariable("Path", "User")
    } else {
        Write-Host "OK: $cmd"
    }
}

Ensure-Tool "git" "Git.Git"
Ensure-Tool "uv" "astral-sh.uv"

Write-Host "`nΕγκατάσταση εξαρτήσεων (uv sync) ..."
uv sync --no-dev

Write-Host "`nΑρχική ρύθμιση βάσης και λογαριασμού ..."
uv run teachos init

$isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()
           ).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if ($isAdmin) {
    if (-not (Get-NetFirewallRule -DisplayName "TeachOS" -ErrorAction SilentlyContinue)) {
        New-NetFirewallRule -DisplayName "TeachOS" -Direction Inbound -Protocol TCP `
            -LocalPort $Port -Action Allow -Profile Private | Out-Null
        Write-Host "Firewall: επιτρέπεται η θύρα $Port μόνο σε ιδιωτικό δίκτυο."
    }
} else {
    Write-Warning "Χωρίς δικαιώματα διαχειριστή: παραλείπεται ο κανόνας firewall. Το κινητό δεν θα συνδέεται μέχρι να τρέξεις ξανά το script ως διαχειριστής."
}

& "$PSScriptRoot\register_task.ps1"

Write-Host "`nΈλεγχος εγκατάστασης ..."
uv run teachos doctor
Write-Host "`nΆνοιξε http://localhost:$Port στον browser."
