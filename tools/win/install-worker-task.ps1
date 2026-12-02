<#
labmon：原生 Windows Worker（及 #402 出站 Agent）常驻计划任务安装脚本（#403）。
不依赖 WSL2；沿用 install-wu-task.ps1 风格，支持两种部署模式：

1. 个人机登录自启（默认，-Mode UserLogon，免管理员权限）：
     powershell -NoProfile -ExecutionPolicy Bypass -File tools\win\install-worker-task.ps1 -HostId win-pc
   当前用户登录 Windows 后自动在后台常驻运行，默认启用低优先级（BELOW_NORMAL_PRIORITY_CLASS）避免影响桌面交互。
   无桌面登录的固定 Windows 机可在 UserLogon 下加 -AtStartupS4U，以当前账号 AtStartup + S4U 开机常驻并复用当前账号 Python/CUDA 环境。

2. 实验室固定 Windows GPU 服务器开机自启（-Mode MachineBoot，需“以管理员身份运行”）：
     powershell -NoProfile -ExecutionPolicy Bypass -File tools\win\install-worker-task.ps1 -HostId lab-win-01 -Mode MachineBoot
   以 SYSTEM（或 -RunAsUser 指定服务账号）在开机时自动拉起；安装目录（缺省 C:\ProgramData\labmon\worker）仅允许
   SYSTEM 与 Administrators 修改、普通用户只读，拒绝目录或文件为符号链接/重解析点或被非管理员提前占位。

前向兼容 #402（出站 HTTPS Agent）：
  可传入 -AgentScript <labmon_agent.py 路径> -ServerUrl <看板 URL> -TokenFile <主机令牌文件路径> [-CaCert <CA 证书路径>] [-TlsServerName <证书 SAN 主机名或 IP>]；
  令牌一律经受保护文件传入，绝不把明文令牌写入计划任务命令行。

再次运行本脚本即幂等更新（覆盖包装脚本、重建计划任务）。
卸载请运行同目录下的 uninstall-worker-task.ps1。
#>
param(
  [Parameter(Mandatory = $true)]
  [string]$HostId,

  [ValidateSet('UserLogon', 'MachineBoot')]
  [string]$Mode = 'UserLogon',

  [string]$TaskName = '',
  [string]$PythonExe = '',
  [string]$DataRoot = '',
  [string]$WorkerHome = '',
  [string]$LocalDir = '',
  [string]$WorkerScript = '',
  [string]$WrapperDir = '',
  [string]$RunAsUser = 'SYSTEM',

  [bool]$Standalone = $true,
  [string]$Shared = '',
  [ValidateSet('', 'powershell', 'cmd')]
  [string]$WinShell = 'powershell',
  [double]$CpuQuota = 0,
  [switch]$AllowOutsideRoot,
  [switch]$AllowSharedGpu,
  [Nullable[bool]]$LowPriority = $null,

  # 前向兼容 #402 出站 HTTPS Agent 启动参数（令牌仅经文件读取，不入命令行）
  [string]$AgentScript = '',
  [string]$ServerUrl = '',
  [string]$TokenFile = '',
  [string]$CaCert = '',
  [string]$TlsServerName = '',
  [switch]$AtStartupS4U,
  [string[]]$ExtraArgs = @(),

  [switch]$NoStart
)

$ErrorActionPreference = 'Stop'

if ($HostId -notmatch '^[A-Za-z0-9_.-]{1,64}$') {
  throw "HostId 不合法：$HostId（仅允许字母、数字、_、.、-，长度 1-64）"
}
if ($TlsServerName) {
  if (($TlsServerName -match '[\r\n\s]') -or ($TlsServerName -notmatch '^[A-Za-z0-9._:\[\]-]{1,253}$')) {
    throw "TlsServerName 不合法：$TlsServerName（仅允许主机名或 IP 字符，禁止空白与换行）"
  }
}

if (-not $TaskName) {
  $TaskName = "labmon-worker-$HostId"
}

$isMachine = ($Mode -eq 'MachineBoot')
if ($null -eq $LowPriority) {
  # 个人机默认开启低优先级防桌面卡顿；固定服务器默认关闭以满速跑实验
  $useLowPriority = (-not $isMachine)
} else {
  $useLowPriority = [bool]$LowPriority
}

# 定位 Python 解释器
if (-not $PythonExe) {
  $cmdPy = Get-Command python.exe -ErrorAction SilentlyContinue
  if (-not $cmdPy) { $cmdPy = Get-Command python -ErrorAction SilentlyContinue }
  if ($cmdPy) {
    $PythonExe = $cmdPy.Source
  } else {
    throw '未在 PATH 中找到 python.exe，请通过 -PythonExe 指定 Python 3.8+ 解释器路径'
  }
}
if (-not (Test-Path -LiteralPath $PythonExe -PathType Leaf)) {
  throw "指定的 Python 解释器不存在：$PythonExe"
}
# 原生 Windows 常驻计划任务优先使用同目录 pythonw.exe 避免控制台窗口闪现；不存在时优雅回退 python.exe（#480）
# 切换必须在 MachineBoot 路径链重解析点与 ACL 白名单校验之前完成，确保实际执行的解释器经过同等校验。
if (([IO.Path]::GetFileName($PythonExe)) -ieq 'python.exe') {
  $pywCand = Join-Path (Split-Path -Parent $PythonExe) 'pythonw.exe'
  if (Test-Path -LiteralPath $pywCand -PathType Leaf) {
    $PythonExe = $pywCand
  }
}
$usePythonw = (([IO.Path]::GetFileName($PythonExe)) -ieq 'pythonw.exe')

# 解析默认路径
if ($isMachine) {
  $id = [Security.Principal.WindowsIdentity]::GetCurrent()
  if (-not (New-Object Security.Principal.WindowsPrincipal $id).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw 'MachineBoot 模式要用“以管理员身份运行”的 PowerShell 跑'
  }
  if (-not $DataRoot) { $DataRoot = 'C:\ProgramData\labmon\work' }
  if (-not $WrapperDir) { $WrapperDir = 'C:\ProgramData\labmon\worker' }
  # MachineBoot 模式下将实际执行的代码目录（WorkerHome）默认与工作区分离并纳入 SYSTEM/Administrators ACL 保护
  if (-not $WorkerHome) { $WorkerHome = 'C:\ProgramData\labmon\runtime' }
} else {
  $baseLocal = Join-Path $env:LOCALAPPDATA 'labmon'
  if (-not $DataRoot) { $DataRoot = Join-Path $baseLocal 'work' }
  if (-not $WrapperDir) { $WrapperDir = Join-Path $baseLocal 'service' }
  if (-not $WorkerHome) { $WorkerHome = Join-Path $DataRoot 'labmon' }
}

if (-not $LocalDir) { $LocalDir = Join-Path $DataRoot '.tmp' }
if (-not $WorkerScript) { $WorkerScript = Join-Path $WorkerHome 'labmon_worker.py' }

$useAgent = [bool]($AgentScript -or $ServerUrl)
if ($useAgent) {
  if (-not $AgentScript) { $AgentScript = Join-Path $WorkerHome 'labmon_agent.py' }
  if (-not $TokenFile) { throw '启用 Agent 模式（-AgentScript / -ServerUrl）时必须通过 -TokenFile 指定主机令牌文件路径（禁止明文传参）' }
}

# MachineBoot 模式下严格校验并加固包装脚本目录与实际执行代码目录链（与 install-wu-task.ps1 同口径，防普通用户替换 .py 提权到 SYSTEM）
$reparse = [IO.FileAttributes]::ReparsePoint
if ($isMachine) {
  $trusted = @('S-1-5-18', 'S-1-5-32-544')                 # SYSTEM、Administrators（SID 与界面语言无关）
  $owners = $trusted + $id.User.Value
  $admins = New-Object Security.Principal.SecurityIdentifier('S-1-5-32-544')
  $svcSid = $null
  if ($RunAsUser -and ($RunAsUser -ine 'SYSTEM') -and ($RunAsUser -ine 'NT AUTHORITY\SYSTEM')) {
    try {
      $candSid = (New-Object Security.Principal.NTAccount($RunAsUser)).Translate([Security.Principal.SecurityIdentifier])
      if ($trusted -notcontains $candSid.Value) { $svcSid = $candSid }
    } catch {
      throw "无法解析 -RunAsUser 账号 '$RunAsUser' 的 SID：$($_.Exception.Message)"
    }
  }
  function OwnerOf($p) { (Get-Acl -LiteralPath $p).GetOwner([Security.Principal.SecurityIdentifier]).Value }

  function Assert-NoReparseChain([string]$targetPath) {
    $full = [IO.Path]::GetFullPath($targetPath)
    $root = [IO.Path]::GetPathRoot($full)
    $cur = $full
    while ($cur -and ($cur -ne $root)) {
      if (Test-Path -LiteralPath $cur) {
        $item = Get-Item -LiteralPath $cur -Force
        if ($item.Attributes -band $reparse) {
          throw "路径链包含符号链接或重解析点（拒绝以 SYSTEM/高权限运行）：$cur"
        }
      }
      $next = Split-Path -Parent $cur
      if (-not $next -or $next -eq $cur) { break }
      $cur = $next
    }
  }

  function Protect-TrustedDir([string]$dir, [bool]$allowSubdirs, [bool]$usersRead, [string[]]$skipSubdirs = @(), [Security.Principal.SecurityIdentifier]$extraReadSid = $null) {
    Assert-NoReparseChain $dir
    $fix = "先看清里面是什么、删掉 $dir，再跑本脚本"
    $parentDir = Split-Path -Parent $dir
    if ($parentDir -and -not (Test-Path -LiteralPath $parentDir)) {
      New-Item -ItemType Directory -Path $parentDir | Out-Null
    }
    if (Test-Path -LiteralPath $dir) {
      $it = Get-Item -LiteralPath $dir -Force
      if (-not $it.PSIsContainer -or ($it.Attributes -band $reparse)) { throw "$dir 不是普通目录（是文件或链接）：$fix" }
      $own = OwnerOf $dir
      if ($owners -notcontains $own) { throw "$dir 已存在，所有者是 $own（不是 SYSTEM 或管理员）：$fix" }
    } else {
      New-Item -ItemType Directory -Path $dir | Out-Null
    }

    $acl = New-Object Security.AccessControl.DirectorySecurity
    $acl.SetOwner($admins)
    $acl.SetAccessRuleProtection($true, $false)
    $inh = [Security.AccessControl.InheritanceFlags]'ContainerInherit, ObjectInherit'
    $none = [Security.AccessControl.PropagationFlags]::None
    foreach ($who in $trusted) {
      $sid = New-Object Security.Principal.SecurityIdentifier($who)
      $acl.AddAccessRule((New-Object Security.AccessControl.FileSystemAccessRule($sid, 'FullControl', $inh, $none, 'Allow')))
    }
    if ($usersRead) {
      $users = New-Object Security.Principal.SecurityIdentifier('S-1-5-32-545')
      $acl.AddAccessRule((New-Object Security.AccessControl.FileSystemAccessRule($users, 'ReadAndExecute', $inh, $none, 'Allow')))
    }
    if ($null -ne $extraReadSid) {
      $acl.AddAccessRule((New-Object Security.AccessControl.FileSystemAccessRule($extraReadSid, 'ReadAndExecute', $inh, $none, 'Allow')))
    }
    Set-Acl -LiteralPath $dir -AclObject $acl
    if ((OwnerOf $dir) -ne $admins.Value) { throw "没能把 $dir 的所有者改成 Administrators：$fix" }

    $items = [System.Collections.Generic.List[object]]::new()
    if ($allowSubdirs) {
      foreach ($top in @(Get-ChildItem -LiteralPath $dir -Force)) {
        if ($top.PSIsContainer -and ($skipSubdirs -contains $top.Name)) { continue }
        $items.Add($top)
        if ($top.PSIsContainer -and -not ($top.Attributes -band $reparse)) {
          foreach ($sub in @(Get-ChildItem -LiteralPath $top.FullName -Force -Recurse)) {
            $items.Add($sub)
          }
        }
      }
    } else {
      foreach ($top in @(Get-ChildItem -LiteralPath $dir -Force)) { $items.Add($top) }
    }
    $bad = @($items | Where-Object {
      (((-not $allowSubdirs) -and $_.PSIsContainer) -or ($_.Attributes -band $reparse) -or ($owners -notcontains (OwnerOf $_.FullName))) })
    if ($bad.Count) {
      throw "$dir 里有不认的东西（未授权子目录、链接或不是 SYSTEM / 管理员的文件）：$(($bad | ForEach-Object FullName) -join '、')；$fix"
    }
    foreach ($f in $items) {
      & icacls.exe $f.FullName /reset /Q | Out-Null
      if ($LASTEXITCODE) { throw "没能重置 $($f.FullName) 的权限（icacls 退出码 $LASTEXITCODE）：$fix" }
      if (@((Get-Acl -LiteralPath $f.FullName).Access | Where-Object { -not $_.IsInherited }).Count) { throw "$($f.FullName) 还带着自己的权限：$fix" }
    }
  }

  function Grant-ServiceStateDir([string]$dir, [Security.Principal.SecurityIdentifier]$accountSid) {
    Assert-NoReparseChain $dir
    if (-not (Test-Path -LiteralPath $dir)) {
      New-Item -ItemType Directory -Path $dir -Force | Out-Null
    }
    $it = Get-Item -LiteralPath $dir -Force
    if (-not $it.PSIsContainer -or ($it.Attributes -band $reparse)) {
      throw "状态目录不受信任（非普通目录或含链接）：$dir"
    }
    $acl = Get-Acl -LiteralPath $dir
    $inh = [Security.AccessControl.InheritanceFlags]'ContainerInherit, ObjectInherit'
    $none = [Security.AccessControl.PropagationFlags]::None
    $acl.SetAccessRuleProtection($true, $false)
    foreach ($who in $trusted) {
      $sid = New-Object Security.Principal.SecurityIdentifier($who)
      $acl.AddAccessRule((New-Object Security.AccessControl.FileSystemAccessRule($sid, 'FullControl', $inh, $none, 'Allow')))
    }
    $acl.AddAccessRule((New-Object Security.AccessControl.FileSystemAccessRule($accountSid, 'Modify', $inh, $none, 'Allow')))
    Set-Acl -LiteralPath $dir -AclObject $acl
  }

  # 1. 加固包装脚本目录（仅允许 SYSTEM/Administrators 写、禁止子目录）
  Protect-TrustedDir $WrapperDir $false $true

  # 2. 加固实际执行的代码目录（WorkerHome、WorkerScript 与 AgentScript 所在目录及同级 worker/ 模块，防止普通用户替换 .py 提权）
  # 若使用非管理员服务账号（-RunAsUser），WorkerHome 根目录及 .py 代码仍保持只读，仅对其运行状态子目录（hosts/disk/slots）授予写权限
  $stateSubdirs = @('hosts', 'disk', 'slots')
  $workerHomeFull = [IO.Path]::GetFullPath($WorkerHome)
  $codeDirs = [System.Collections.Generic.List[string]]::new()
  foreach ($cand in @($WorkerHome, (Split-Path -Parent $WorkerScript), $(if ($useAgent) { Split-Path -Parent $AgentScript }))) {
    if ($cand) {
      $norm = [IO.Path]::GetFullPath($cand)
      if (-not $codeDirs.Contains($norm)) { $codeDirs.Add($norm) }
    }
  }
  foreach ($cd in $codeDirs) {
    $skip = if (($null -ne $svcSid) -and ($cd -ieq $workerHomeFull)) { $stateSubdirs } else { @() }
    Protect-TrustedDir $cd $true $true $skip
  }
  if ($null -ne $svcSid) {
    foreach ($sub in $stateSubdirs) {
      Grant-ServiceStateDir (Join-Path $WorkerHome $sub) $svcSid
    }
    Grant-ServiceStateDir $DataRoot $svcSid
    Grant-ServiceStateDir $LocalDir $svcSid
  }
  foreach ($entryFile in @($WorkerScript, $(if ($useAgent) { $AgentScript }))) {
    if ($entryFile -and (Test-Path -LiteralPath $entryFile)) {
      Assert-NoReparseChain $entryFile
      $ef = Get-Item -LiteralPath $entryFile -Force
      if ($ef.PSIsContainer -or ($ef.Attributes -band $reparse) -or ($owners -notcontains (OwnerOf $ef.FullName))) {
        throw "入口脚本不受信任（非普通文件、含链接或非 SYSTEM/管理员所有）：$entryFile"
      }
    }
  }
  # 3. 校验 Python 解释器与令牌文件路径链（白名单核验所有者与所有写权限主体，防止任意具体普通用户/自定义组替换解释器提权）
  Assert-NoReparseChain $PythonExe
  $trustedInstallerSid = 'S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464'
  $trustedPyOwnerSids = @('S-1-5-18', 'S-1-5-32-544', $trustedInstallerSid)
  $trustedPyWriteSids = $trustedPyOwnerSids + @('S-1-3-0')   # CREATOR OWNER 仅继承占位，实际所有者已由 $trustedPyOwnerSids 约束
  # 仅包含写入/删除/改权/取得所有权等危险位（绝不并入含读取/执行位的 Modify/FullControl，免误伤 Program Files 的 Users:ReadAndExecute）
  $writeMask = [Security.AccessControl.FileSystemRights]::Write `
    -bor [Security.AccessControl.FileSystemRights]::Delete `
    -bor [Security.AccessControl.FileSystemRights]::DeleteSubdirectoriesAndFiles `
    -bor [Security.AccessControl.FileSystemRights]::ChangePermissions `
    -bor [Security.AccessControl.FileSystemRights]::TakeOwnership
  $pyChain = [System.Collections.Generic.List[string]]::new()
  $pyCur = [IO.Path]::GetFullPath($PythonExe)
  $pyRoot = [IO.Path]::GetPathRoot($pyCur)
  while ($pyCur -and ($pyCur -ine $pyRoot)) {
    $pyChain.Add($pyCur)
    $pyNext = Split-Path -Parent $pyCur
    if (-not $pyNext -or ($pyNext -ieq $pyCur)) { break }
    $pyCur = $pyNext
  }
  foreach ($pyTarget in $pyChain) {
    if ($pyTarget -and (Test-Path -LiteralPath $pyTarget)) {
      $pyOwner = OwnerOf $pyTarget
      if ($trustedPyOwnerSids -notcontains $pyOwner) {
        throw "MachineBoot 拒绝使用非系统/管理员所有的 Python 路径：$pyTarget（所有者 $pyOwner；请安装到 Program Files 或管理员专属目录）"
      }
      $pyAcl = Get-Acl -LiteralPath $pyTarget
      foreach ($rule in $pyAcl.Access) {
        if ($rule.AccessControlType -ne [Security.AccessControl.AccessControlType]::Allow) { continue }
        if (($rule.PropagationFlags -band [Security.AccessControl.PropagationFlags]::InheritOnly) -ne 0) { continue }
        if (($rule.FileSystemRights -band $writeMask) -eq 0) { continue }
        $ruleSid = $null
        try { $ruleSid = $rule.IdentityReference.Translate([Security.Principal.SecurityIdentifier]).Value } catch { $ruleSid = $null }
        if (-not $ruleSid -or ($trustedPyWriteSids -notcontains $ruleSid)) {
          throw "MachineBoot 拒绝使用存在非可信主体写权限的 Python 路径：$pyTarget（主体 $($rule.IdentityReference)；请安装到 Program Files 或管理员专属目录）"
        }
      }
    }
  }
  if ($useAgent -and $TokenFile) {
    Assert-NoReparseChain $TokenFile
    $tokenFull = [IO.Path]::GetFullPath($TokenFile)
    $tokenDir = Split-Path -Parent $tokenFull
    $protectedDirs = @([IO.Path]::GetFullPath($WrapperDir)) + @($codeDirs)
    if ($tokenDir -and ($protectedDirs -notcontains $tokenDir)) {
      Protect-TrustedDir $tokenDir $false $false @() $svcSid
    }
    if (Test-Path -LiteralPath $tokenFull) {
      $tf = Get-Item -LiteralPath $tokenFull -Force
      if ($tf.PSIsContainer -or ($tf.Attributes -band $reparse) -or ($owners -notcontains (OwnerOf $tf.FullName))) {
        throw "令牌文件不受信任（非普通文件、含链接或非 SYSTEM/管理员所有）：$TokenFile"
      }
      $tfAcl = New-Object Security.AccessControl.FileSecurity
      $tfAcl.SetOwner($admins)
      $tfAcl.SetAccessRuleProtection($true, $false)
      foreach ($who in $trusted) {
        $sid = New-Object Security.Principal.SecurityIdentifier($who)
        $tfAcl.AddAccessRule((New-Object Security.AccessControl.FileSystemAccessRule($sid, 'FullControl', 'Allow')))
      }
      if ($null -ne $svcSid) {
        $tfAcl.AddAccessRule((New-Object Security.AccessControl.FileSystemAccessRule($svcSid, 'Read', 'Allow')))
      }
      Set-Acl -LiteralPath $tokenFull -AclObject $tfAcl
    }
  }
} else {
  if (-not (Test-Path -LiteralPath $WrapperDir)) {
    New-Item -ItemType Directory -Path $WrapperDir -Force | Out-Null
  }
}

# 准备基础工作目录（不覆盖已有用户数据）
foreach ($d in @($DataRoot, $WorkerHome, $LocalDir)) {
  if (-not (Test-Path -LiteralPath $d)) {
    New-Item -ItemType Directory -Path $d -Force | Out-Null
  }
}

function PsQuote([string]$s) {
  return "'" + $s.Replace("'", "''") + "'"
}

# 生成受控启动包装脚本：前台运行 worker/agent，便于任务计划程序精确监控存活与自动重启
$wrapperPath = Join-Path $WrapperDir ("run-worker-$HostId.ps1")
$envLines = @(
  '$ErrorActionPreference = ''Stop''',
  ('$env:LABMON_HOME = ' + (PsQuote $WorkerHome)),
  ('$env:LABMON_DATA_ROOT = ' + (PsQuote $DataRoot)),
  ('$env:LABMON_LOCAL = ' + (PsQuote $LocalDir)),
  '$env:LABMON_NO_KA = ''1''',
  '$env:PYTHONUNBUFFERED = ''1'''
)
if ($Standalone) { $envLines += '$env:LABMON_STANDALONE = ''1''' }
if ($WinShell) { $envLines += ('$env:LABMON_WIN_SHELL = ' + (PsQuote $WinShell)) }
if ($CpuQuota -gt 0) { $envLines += ('$env:LABMON_CPU_QUOTA = ' + (PsQuote ([string]$CpuQuota))) }
if ($AllowOutsideRoot) { $envLines += '$env:LABMON_ALLOW_OUTSIDE_ROOT = ''1''' }
if ($AllowSharedGpu) { $envLines += '$env:LABMON_ALLOW_SHARED_GPU = ''1''' }
if ($useLowPriority) { $envLines += '$env:LABMON_LOW_PRIORITY = ''1''' }

$argTokens = @()
if ($useAgent) {
  $argTokens += (PsQuote $AgentScript)
  $argTokens += "'--host'"
  $argTokens += (PsQuote $HostId)
  if ($ServerUrl) {
    $argTokens += "'--server'"
    $argTokens += (PsQuote $ServerUrl)
  }
  $argTokens += "'--token-file'"
  $argTokens += (PsQuote $TokenFile)
  if ($CaCert) {
    $argTokens += "'--ca'"
    $argTokens += (PsQuote $CaCert)
  }
  if ($TlsServerName) {
    $argTokens += "'--tls-server-name'"
    $argTokens += (PsQuote $TlsServerName)
  }
} else {
  $argTokens += (PsQuote $WorkerScript)
  $argTokens += "'run'"
  $argTokens += "'--host'"
  $argTokens += (PsQuote $HostId)
  $argTokens += "'--replace'"
  if ($Standalone) { $argTokens += "'--standalone'" }
  if ($Shared -and -not $Standalone) {
    $argTokens += "'--shared'"
    $argTokens += (PsQuote $Shared)
  }
}
foreach ($ea in $ExtraArgs) {
  if ($null -ne $ea -and $ea -ne '') {
    $argTokens += (PsQuote $ea)
  }
}

if ($usePythonw) {
  # PowerShell 直接 & pythonw.exe（GUI 子系统）会立刻异步返回，导致计划任务误判退出并循环重启；
  # 改用 .NET ProcessStartInfo（UseShellExecute=$false + Win32 参数转义）严格阻塞等待退出并透传退出码（#480）。
  $execBlock = @'
function Quote-WinArg([string]$a) {
  if ($null -eq $a -or $a.Length -eq 0) { return '""' }
  if ($a -notmatch '[\s"]') { return $a }
  $s = [regex]::Replace($a, '(\\*)"', '$1$1\"')
  $s = [regex]::Replace($s, '(\\+)$', '$1$1')
  return '"' + $s + '"'
}
$psi = New-Object System.Diagnostics.ProcessStartInfo
$psi.FileName = $py
$psi.Arguments = (($argsList | ForEach-Object { Quote-WinArg $_ }) -join ' ')
$psi.UseShellExecute = $false
$psi.CreateNoWindow = $true
$proc = [System.Diagnostics.Process]::Start($psi)
$proc.WaitForExit()
exit $proc.ExitCode
'@
} else {
  $execBlock = @'
& $py @argsList
exit $LASTEXITCODE
'@
}
$execBlock = $execBlock -replace "`r?`n", "`r`n"

$wrapperBody = @"
# 自动生成：labmon 原生 Windows 常驻守护包装脚本（主机：$HostId，模式：$Mode，#403）
$($envLines -join "`r`n")
`$py = $(PsQuote $PythonExe)
`$argsList = @(
  $($argTokens -join ",`r`n  ")
)
$execBlock
"@

Set-Content -LiteralPath $wrapperPath -Value $wrapperBody -Encoding UTF8

# 注册计划任务：ExecutionTimeLimit=0 禁止 72 小时自动强杀；异常退出每分钟重试最多 999 次；笔记本电池不断电
$action = New-ScheduledTaskAction -Execute 'powershell.exe' `
  -Argument "-NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$wrapperPath`"" `
  -WorkingDirectory $DataRoot

if ($isMachine) {
  $trigger = New-ScheduledTaskTrigger -AtStartup
  if ($RunAsUser -eq 'SYSTEM') {
    $principal = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest
  } else {
    $principal = New-ScheduledTaskPrincipal -UserId $RunAsUser -LogonType S4U -RunLevel Highest
  }
} else {
  $curUser = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
  if ($AtStartupS4U) {
    $trigger = New-ScheduledTaskTrigger -AtStartup
    $principal = New-ScheduledTaskPrincipal -UserId $curUser -LogonType S4U -RunLevel Highest
  } else {
    $trigger = New-ScheduledTaskTrigger -AtLogOn -User $curUser
    $principal = New-ScheduledTaskPrincipal -UserId $curUser -LogonType Interactive -RunLevel Limited
  }
}

$settings = New-ScheduledTaskSettingsSet `
  -StartWhenAvailable `
  -AllowStartIfOnBatteries `
  -DontStopIfGoingOnBatteries `
  -MultipleInstances IgnoreNew `
  -ExecutionTimeLimit ([TimeSpan]::Zero) `
  -RestartCount 999 `
  -RestartInterval (New-TimeSpan -Minutes 1)

$desc = "labmon 原生 Windows 常驻守护（主机 $HostId，模式 $Mode，#403）"
Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Principal $principal -Settings $settings -Description $desc -Force | Out-Null

if (-not $NoStart) {
  Start-ScheduledTask -TaskName $TaskName
}

Write-Host "已装：计划任务 $TaskName（模式 $Mode，包装脚本 $wrapperPath，工作目录 $DataRoot，低优先级 $useLowPriority）。"
if (-not $useAgent -and -not (Test-Path -LiteralPath $WorkerScript)) {
  Write-Warning "尚未检测到 $WorkerScript：请先将 labmon_worker.py 与 worker/ 目录部署到 $WorkerHome 后再确认运行状态。"
}
