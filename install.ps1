# labmon 命令行一键安装脚本（Windows PowerShell）
# 复用仓库唯一的 dist.bootstrap_install（dist.wheel + dist.install_wheel + dist.upsert_client_toml），兼容 PowerShell 5.1 与 7+。
# 用法：
#   & ([scriptblock]::Create((irm https://raw.githubusercontent.com/SmallSpider0/labmon-open/main/install.ps1).TrimStart([char]0xFEFF))) -Url <看板地址> [-CaFile <路径>] [-PublicUrl <地址>] [-Repo <git地址>]
#   本地下载后运行：
#   powershell -ExecutionPolicy Bypass -File .\install.ps1 -Url <看板地址> [-CaFile <路径>] [-PublicUrl <地址>] [-Repo <git地址>]
[CmdletBinding()]
param(
    [string]$Url = "",
    [string]$CaFile = "",
    [string]$PublicUrl = "",
    [string]$Repo = "https://github.com/SmallSpider0/labmon-open.git",
    [string]$Python = ""
)

$ErrorActionPreference = "Stop"

function Find-Python311 {
    $candidates = @()
    if ($Python) { $candidates += ,@($Python) }
    $candidates += ,@("py", "-3")
    $candidates += ,@("py", "-3.14")
    $candidates += ,@("py", "-3.13")
    $candidates += ,@("py", "-3.12")
    $candidates += ,@("py", "-3.11")
    $candidates += ,@("python")
    $candidates += ,@("python3")

    foreach ($cand in $candidates) {
        $exe = $cand[0]
        $prefix = @()
        if ($cand.Count -gt 1) { $prefix = $cand[1..($cand.Count - 1)] }
        if (-not (Get-Command $exe -ErrorAction SilentlyContinue)) { continue }
        try {
            & $exe @prefix -c "import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)" 2>$null
            if ($LASTEXITCODE -eq 0) {
                return ,$cand
            }
        } catch {
            continue
        }
    }
    return $null
}

$PyCmd = Find-Python311
if (-not $PyCmd) {
    throw "[labmon] 需要 Python 3.11 或更新版本。请安装 Python 3.11+ 或通过 -Python 指定路径后重试。"
}
$PyExe = $PyCmd[0]
$PyArgs = @()
if ($PyCmd.Count -gt 1) { $PyArgs = $PyCmd[1..($PyCmd.Count - 1)] }

if (-not (Get-Command git -ErrorAction SilentlyContinue)) {
    throw "[labmon] 未检测到 git。请先安装 Git for Windows 后重试。"
}

$TmpDir = Join-Path ([System.IO.Path]::GetTempPath()) ("labmon-install-" + [System.Guid]::NewGuid().ToString("N"))
New-Item -ItemType Directory -Force -Path $TmpDir | Out-Null
$SrcDir = Join-Path $TmpDir "repo"
$ArgsJson = Join-Path $TmpDir "args.json"
$FixedOut = Join-Path $TmpDir "fixed_bin"

try {
    Write-Host "[labmon] 拉取仓库（${Repo}）..."
    & git clone --depth 1 --branch main $Repo $SrcDir
    if ($LASTEXITCODE -ne 0) { throw "[labmon] git clone 失败" }
    $Commit = (& git -C $SrcDir rev-parse HEAD).Trim()
    if ($LASTEXITCODE -ne 0 -or -not $Commit) { throw "[labmon] 无法读取提交号" }

    Write-Host "[labmon] 通过 dist.bootstrap_install 安装到独立虚拟环境（提交 $($Commit.Substring(0, 7))）..."
    # 在 Push-Location 切换目录前，先基于用户当前目录把相对 -CaFile 解析为绝对路径
    $ResolvedCa = $CaFile
    if ($ResolvedCa) {
        if ($ResolvedCa.StartsWith("~")) {
            $ResolvedCa = Join-Path $env:USERPROFILE $ResolvedCa.Substring(1).TrimStart("\", "/")
        }
        $ResolvedCa = [System.IO.Path]::GetFullPath($ResolvedCa)
    }
    # 通过 JSON 文件传参，避免 PowerShell 5.1 丢弃空字符串参数或转义引号问题
    $Payload = @{
        commit     = $Commit
        url        = $Url
        public_url = $PublicUrl
        ca_file    = $ResolvedCa
        fixed_out  = $FixedOut
        source     = "install.ps1"
    } | ConvertTo-Json -Compress
    [System.IO.File]::WriteAllText($ArgsJson, $Payload, [System.Text.UTF8Encoding]::new($false))

    Push-Location $SrcDir
    try {
        & $PyExe @PyArgs -m labmon.dist --bootstrap-json $ArgsJson
        if ($LASTEXITCODE -ne 0) { throw "[labmon] 安装或写入配置失败" }
    } finally {
        Pop-Location
    }

    $FixedCmd = (Get-Content -Raw -Encoding UTF8 $FixedOut).Trim()
    if (-not $FixedCmd) { throw "[labmon] 安装异常：未写入入口路径" }

    $BinDir = Split-Path -Parent $FixedCmd
    $UserPath = [Environment]::GetEnvironmentVariable("Path", "User")
    $PathEntries = @()
    if ($UserPath) {
        $PathEntries = $UserPath.Split(";") | Where-Object { $_ -and $_.Trim() -ne "" }
    }
    $NormTarget = $BinDir.TrimEnd("\").ToLowerInvariant()
    $HasPath = $false
    foreach ($p in $PathEntries) {
        if ($p.Trim().TrimEnd("\").ToLowerInvariant() -eq $NormTarget) {
            $HasPath = $true
            break
        }
    }
    if (-not $HasPath) {
        $NewUserPath = if ($UserPath) { "$BinDir;$UserPath" } else { $BinDir }
        [Environment]::SetEnvironmentVariable("Path", $NewUserPath, "User")
        Write-Host "[labmon] 已将 $BinDir 加入用户 PATH（新开终端生效）。"
    }
    if (($env:Path -split ";") -notcontains $BinDir) {
        $env:Path = "$BinDir;$env:Path"
    }

    & $FixedCmd skill sync
    & $FixedCmd --version

    Write-Host "[labmon] 如后续新装 AI 客户端（Claude Code / Codex / Gemini / Cursor），运行 labmon skill sync 即可同步 skill。"
    Write-Host "[labmon] 安装完成。下一步请在终端手动运行：labmon login"
} finally {
    Remove-Item -Recurse -Force -LiteralPath $TmpDir -ErrorAction SilentlyContinue
}
