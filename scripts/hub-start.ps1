$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

# Bot tokens: secrets\<agent>.dpapi -> DISCORD_<AGENT>_BOT_TOKEN unless already set (.env / environment).
$decrypted = @()
Get-ChildItem -Path (Join-Path $root 'secrets') -Filter '*.dpapi' -ErrorAction SilentlyContinue | ForEach-Object {
    $name = 'DISCORD_' + $_.BaseName.ToUpper().Replace('-', '_') + '_BOT_TOKEN'
    if (-not [Environment]::GetEnvironmentVariable($name)) {
        $secure = ConvertTo-SecureString -String (Get-Content -LiteralPath $_.FullName -Raw).Trim()
        $ptr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure)
        try { [Environment]::SetEnvironmentVariable($name, [Runtime.InteropServices.Marshal]::PtrToStringBSTR($ptr)) }
        finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($ptr) }
        $decrypted += $name
    }
}

# Formula renderer: this repo's copy once installed (npm install in tools\math-renderer), else cc-connect's.
if (-not $env:CC_MATH_SCRIPT) {
    $local = Join-Path $root 'tools\math-renderer'
    $legacy = 'D:\Documents\Codex\2026-10-14\ze\outputs\cc-connect\math-renderer'
    if (Test-Path (Join-Path $local 'node_modules\mathjax-full')) {
        $node = Get-Command node.exe -ErrorAction SilentlyContinue
        if (Test-Path (Join-Path $local 'node.exe')) { $env:CC_MATH_NODE = Join-Path $local 'node.exe' }
        elseif ($node) { $env:CC_MATH_NODE = $node.Source }
        $env:CC_MATH_SCRIPT = Join-Path $local 'render.cjs'
    } elseif (Test-Path (Join-Path $legacy 'render.cjs')) {
        $env:CC_MATH_NODE = Join-Path $legacy 'node.exe'
        $env:CC_MATH_SCRIPT = Join-Path $legacy 'render.cjs'
    }
}

# Run the venv's base interpreter directly with the venv's packages on the path.
# Codex fails with "access denied" (in-process app-server init) whenever the
# venv launcher (.venv\Scripts\python.exe) is an ancestor process; the base
# interpreter works. pyvenv.cfg "home" names that interpreter.
$venv = Join-Path $root '.venv'
$homeLine = Get-Content (Join-Path $venv 'pyvenv.cfg') | Where-Object { $_ -match '^\s*home\s*=' } | Select-Object -First 1
$python = Join-Path ($homeLine -replace '^\s*home\s*=\s*', '').Trim() 'python.exe'
if (-not (Test-Path $python)) { throw "Base interpreter not found: $python (rebuild .venv)" }
$env:PYTHONPATH = (Join-Path $root 'src') + ';' + (Join-Path $venv 'Lib\site-packages')
$env:PYTHONDONTWRITEBYTECODE = '1'
try {
    & $python -m companion.hub @args
} finally {
    foreach ($name in $decrypted) { [Environment]::SetEnvironmentVariable($name, $null) }
}
