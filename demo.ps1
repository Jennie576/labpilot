$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot
python -m labpilot --home .state demo
exit $LASTEXITCODE
