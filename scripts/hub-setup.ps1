# Store a Discord bot token for one hub agent, encrypted with Windows DPAPI (current user only).
#   .\scripts\hub-setup.ps1 -Agent codex
#   .\scripts\hub-setup.ps1 -Agent codex -ImportFrom 'D:\Documents\Codex\2026-10-14\ze\outputs\cc-connect\token.dpapi'
# The start script decrypts secrets\<agent>.dpapi into DISCORD_<AGENT>_BOT_TOKEN.
param(
    [Parameter(Mandatory = $true)][ValidatePattern('^[a-z][a-z0-9_-]{0,31}$')][string]$Agent,
    [string]$ImportFrom
)
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$secrets = Join-Path $root 'secrets'
New-Item -ItemType Directory -Force -Path $secrets | Out-Null
$target = Join-Path $secrets "$Agent.dpapi"
if ($ImportFrom) {
    $encrypted = (Get-Content -LiteralPath $ImportFrom -Raw).Trim()
    $null = ConvertTo-SecureString -String $encrypted   # fails unless it is this user's DPAPI blob
    Set-Content -LiteralPath $target -Value $encrypted -Encoding ASCII
} else {
    $secret = Read-Host "Discord Bot Token for $Agent (hidden)" -AsSecureString
    if ($secret.Length -eq 0) { throw 'Token cannot be empty' }
    $secret | ConvertFrom-SecureString | Set-Content -LiteralPath $target -Encoding ASCII
}
Write-Host "Saved $target. Run start_hub.bat to connect."
