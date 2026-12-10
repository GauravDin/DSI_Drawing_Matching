param(
    [ValidateRange(1, 65535)]
    [int]$Port = 8760
)

$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot
$python = if (Test-Path -LiteralPath '.venv/Scripts/python.exe') {
    '.venv/Scripts/python.exe'
} else {
    'python'
}
if (-not (Test-Path -LiteralPath 'dist/index.html')) {
    & npm.cmd ci
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    & npm.cmd run build
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
}
& $python run_recipe.py --port $Port
exit $LASTEXITCODE
