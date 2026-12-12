$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot
python -m PyInstaller --clean --noconfirm --log-level WARN --name 'A1打印贡献中心' --windowed --onedir --add-data 'a1risk/web:a1risk/web' --collect-all av --hidden-import PIL.Image --hidden-import PIL.JpegImagePlugin --hidden-import win32timezone --distpath dist desktop_entry.py
if ($LASTEXITCODE -ne 0) {throw '客户端构建失败'}
Copy-Item -LiteralPath 'LICENSE' -Destination 'dist\A1打印贡献中心\LICENSE.txt'
$readme = Get-Content -Raw -Encoding utf8 -LiteralPath 'README.md'
$guide = (($readme -split '## 贡献一条真实打印记录')[1] -split '需要使用源码时')[0].Trim()
Set-Content -LiteralPath 'dist\A1打印贡献中心\使用说明.txt' -Encoding utf8 -Value $guide
Compress-Archive -LiteralPath 'dist\A1打印贡献中心' -DestinationPath 'dist\A1打印贡献中心_Windows_x64.zip' -Force
Get-FileHash -LiteralPath 'dist\A1打印贡献中心_Windows_x64.zip'
