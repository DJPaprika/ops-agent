# start_llm.ps1 —— 启动本地 llama-server（提供 OpenAI 兼容接口）
# 用法：powershell -ExecutionPolicy Bypass -File .\start_llm.ps1
# 可选参数：-ModelPath / -ServerExe / -Port / -Ngl / -CtxSize / -ExtraArgs / -Alias
# 亦可通过环境变量 MODEL_PATH / SERVER_BIN / OPS_AGENT_LLM_MODEL 覆盖
# -Alias 默认 Qwen3.5-9B（与 config.toml 默认模型名保持一致）
[CmdletBinding()]
param(
    [string]$ModelPath = $(if ($env:MODEL_PATH) { $env:MODEL_PATH } else { '.\models\Qwen3.5-9B-Q4_K_M.gguf' }),
    [string]$ServerExe = $(if ($env:SERVER_BIN) { $env:SERVER_BIN } else { 'llama-server.exe' }),
    [int]$Port = 8080,
    [int]$Ngl = 99,
    [int]$CtxSize = 16384,
    [string[]]$ExtraArgs = @(),
    # 模型别名：显式传 -Alias 优先，其次用环境变量 OPS_AGENT_LLM_MODEL，最后回退默认值
    [string]$Alias = $(if ($env:OPS_AGENT_LLM_MODEL) { $env:OPS_AGENT_LLM_MODEL } else { 'Qwen3.5-9B' })
)

$ErrorActionPreference = 'Stop'

function Stop-WithError {
    param([string]$Message)
    Write-Host "[错误] $Message" -ForegroundColor Red
    exit 1
}

if (-not (Test-Path -LiteralPath $ServerExe -PathType Leaf)) {
    $resolvedCmd = Get-Command -Name $ServerExe -ErrorAction SilentlyContinue
    if ($resolvedCmd -and $resolvedCmd.Source) {
        $ServerExe = $resolvedCmd.Source
    } else {
        Stop-WithError "未找到 llama-server.exe：$ServerExe`n请将其加入 PATH，或通过 -ServerExe / SERVER_BIN 指定实际路径。"
    }
}

if (-not (Test-Path -LiteralPath $ModelPath -PathType Leaf)) {
    Stop-WithError "未找到模型文件：$ModelPath`n请通过 -ModelPath / MODEL_PATH 指定实际路径。"
}

Write-Host "[信息] llama-server : $ServerExe"
Write-Host "[信息] 模型文件     : $ModelPath"
Write-Host "[信息] 监听地址     : http://127.0.0.1:$Port/v1"
Write-Host "[信息] 上下文长度   : $CtxSize，GPU 层数：$Ngl"
Write-Host "[信息] 模型别名     : $Alias"

$serverArgs = @(
    '--model', $ModelPath,
    '--host', '127.0.0.1',
    '--port', "$Port",
    '-ngl', "$Ngl",
    '--ctx-size', "$CtxSize",
    '--alias', $Alias,
    '--jinja'
) + $ExtraArgs

& $ServerExe @serverArgs
exit $LASTEXITCODE
