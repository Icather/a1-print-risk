$ErrorActionPreference = 'Stop'
Push-Location -LiteralPath $PSScriptRoot
try {
    $env:PYTHONIOENCODING = 'utf-8'
    python build_portable.py
    if ($LASTEXITCODE -ne 0) { throw 'Portable build failed' }
} finally {
    Pop-Location
}
