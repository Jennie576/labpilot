param([int]$Port = 8765, [int]$Workers = 3)
$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot
python -m labpilot --home .state serve --port $Port --workers $Workers
exit $LASTEXITCODE
