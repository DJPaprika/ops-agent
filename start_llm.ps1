# start_llm.ps1 —— 启动本地 llama-server（提供 OpenAI 兼容接口）
# 用法：powershell -ExecutionPolicy Bypass -File .\start_llm.ps1
# 可选参数：-ModelPath / -ServerExe / -Port / -Ngl / -CtxSize / -ExtraArgs
[CmdletBinding()]
param(
    [string]$ModelPath = 'D:\workspace\tools\llm\models\Qwen3.5-9B-Q4_K_M.gguf',
    [string]$ServerExe = 'D:\toolchains\llama.cpp\llama-server.exe',
    [int]$Port = 8080,
    [int]$Ngl = 99,
    [int]$CtxSize = 16384,
    [string[]]$ExtraArgs = @()
)

$ErrorActionPreference = 'Stop'

function Stop-WithError {
    param([string]$Message)
    Write-Host "[错误] $Message" -ForegroundColor Red
    exit 1
}

if (-not (Test-Path -LiteralPath $ServerExe -PathType Leaf)) {
    Stop-WithError "未找到 llama-server.exe：$ServerExe`n请用 -ServerExe 指定实际路径。"
}

if (-not (Test-Path -LiteralPath $ModelPath -PathType Leaf)) {
    Stop-WithError "未找到模型文件：$ModelPath`n请用 -ModelPath 指定实际路径。"
}

Write-Host "[信息] llama-server : $ServerExe"
Write-Host "[信息] 模型文件     : $ModelPath"
Write-Host "[信息] 监听地址     : http://127.0.0.1:$Port/v1"
Write-Host "[信息] 上下文长度   : $CtxSize，GPU 层数：$Ngl"

$serverArgs = @(
    '--model', $ModelPath,
    '--host', '127.0.0.1',
    '--port', "$Port",
    '-ngl', "$Ngl",
    '--ctx-size', "$CtxSize",
    '--jinja'
) + $ExtraArgs

& $ServerExe @serverArgs
exit $LASTEXITCODE
