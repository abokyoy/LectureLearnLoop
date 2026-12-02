# 快速打包 zip：.NET ZipFile（Compress-Archive 对 330MB 会超时，掉坑笔记口径）
# 用法：powershell -File p7_zip.ps1 [-Ver 0.2.10]；不传则从 desktop/package.json 读版本
param([string]$Ver = '')
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.IO.Compression.FileSystem
if (-not $Ver) { $Ver = (Get-Content 'E:\LLM\LectureLearnLoop\desktop\package.json' -Raw -Encoding UTF8 | ConvertFrom-Json).version }
$src = 'E:\LLM\LectureLearnLoop\dist\win-unpacked'
$dst = "E:\LLM\LectureLearnLoop\dist\LectureLearnLoop-client-v$Ver.zip"
if (Test-Path $dst) { Remove-Item $dst -Force }
[System.IO.Compression.ZipFile]::CreateFromDirectory($src, $dst, [System.IO.Compression.CompressionLevel]::Fastest, $false)
Write-Output ("ZIP: " + $dst)
Write-Output ("ZIP_SIZE_MB: " + [math]::Round((Get-Item $dst).Length / 1MB, 1))
