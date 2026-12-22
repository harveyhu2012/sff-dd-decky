<#
  打包 SFF Deck Decky 插件为可安装 zip：<插件目录的上一层>\sff-dd-decky.zip

  前置要求：
    1) dist/index.js 已构建（pnpm run build）
    2) sff_dd/ 引擎就在本目录（2026-12-20 起随仓库分发；-EngineFrom 仅用于从归档仓库覆盖刷新）

  用法：
    powershell -ExecutionPolicy Bypass -File pack.ps1
    powershell -ExecutionPolicy Bypass -File pack.ps1 -EngineFrom d:\code\decksteamtools\sff-droiddeck

  校验策略：dist/index.js 必须存在；sff_dd 目录必须存在（缺引擎宁可中止，
  否则装到设备上"设置页会显示引擎缺失"，白跑一趟）。
#>
param(
    [string]$EngineFrom = '',
    [switch]$SkipKeyPoolRefresh
)
$ErrorActionPreference = 'Stop'

$src = $PSScriptRoot
if ([string]::IsNullOrEmpty($src)) { $src = 'd:\code\decksteamtools\sff-dd-decky' }
$parent = Split-Path -Parent $src

# SFF: buildid 每次打包都变（本地时间 + 短随机后缀），
# zip 文件名与前端版本标记都带它——装没装上新版一眼可辨。
$buildId = Get-Date -Format 'yyyyMMdd-HHmmss'
$rand = Get-Random -Maximum 9999
$buildId = "$buildId-$rand"
$out    = Join-Path $parent ("sff-dd-decky-" + $buildId + ".zip")

# SFF: 版本号自动递增（patch +1）——DroidDeck 的 Decky 插件列表读取
# package.json 的 version 作为显示版本；每次打包自动 +1，不再手动改。
$pkgPath = Join-Path $src 'package.json'
$pkgRaw = [System.IO.File]::ReadAllText($pkgPath)
$verMatch = [regex]::Match($pkgRaw, '"version"\s*:\s*"(\d+)\.(\d+)\.(\d+)"')
if (-not $verMatch.Success) {
    Write-Output 'ERROR: package.json 里找不到 x.y.z 形式的 version'
    exit 1
}
$oldVer = $verMatch.Value
$newVer = '{0}.{1}.{2}' -f $verMatch.Groups[1].Value, $verMatch.Groups[2].Value, ([int]$verMatch.Groups[3].Value + 1)
$pkgNew = $pkgRaw -replace '"version"\s*:\s*"\d+\.\d+\.\d+"', ('"version": "' + $newVer + '"')
[System.IO.File]::WriteAllText($pkgPath, $pkgNew, (New-Object System.Text.UTF8Encoding($false)))
Write-Output ("  版本号递增: {0} -> {1}" -f $oldVer, $newVer)

# ---------------------------------------------------------------
# 0) 刷新 key 池（depotkeys.db）—— 打包不再带旧 key
#    每天最多刷新一次（看 depotkeys.db 的修改日期；当天已刷新就跳过）。
#    下载 66 MB 耗时较长，失败不阻断打包，沿用现有 cache。
#    可用 -SkipKeyPoolRefresh 显式跳过。
#    注：用 cmd /c + 临时文件规避 PS5.1 把 native stderr 当错误终止
# ---------------------------------------------------------------
if (-not $SkipKeyPoolRefresh) {
    $keyDb = Join-Path $src 'sff_dd\cache\depotkeys.db'
    $needKeyRefresh = $true
    if (Test-Path -LiteralPath $keyDb) {
        $dbDate = (Get-Item -LiteralPath $keyDb).LastWriteTime.Date
        if ($dbDate -ge (Get-Date).Date) {
            $needKeyRefresh = $false
            Write-Output ("=== key 池今日已刷新（{0}），跳过下载 ===" -f $dbDate.ToString('yyyy-MM-dd'))
        }
    }
    if ($needKeyRefresh) {
        Write-Output '=== 刷新 key 池（depotkeys；每天最多一次）==='
        Push-Location $src
        cmd /c "python -m sff_dd.depotkeys download > keypool_out.txt 2>&1"
        $kpExit = $LASTEXITCODE
        $kpOut = ''
        if (Test-Path (Join-Path $src 'keypool_out.txt')) {
            $kpOut = Get-Content -LiteralPath (Join-Path $src 'keypool_out.txt') -Raw -Encoding UTF8
            Remove-Item -LiteralPath (Join-Path $src 'keypool_out.txt') -Force
        }
        Pop-Location
        $kpTail = (($kpOut -split "`r?`n") | Where-Object { $_.Trim() -ne '' } | Select-Object -Last 1)
        if ($kpExit -eq 0) {
            Write-Output ('  OK   ' + $kpTail)
        } else {
            Write-Output ('  WARN key 池刷新失败（沿用现有 depotkeys.db）：' + $kpTail)
        }
    }
}

# ---------------------------------------------------------------
# 1) 前置校验
# ---------------------------------------------------------------
Write-Output '=== 检查构建产物 ==='
$distIndex = Join-Path $src 'dist\index.js'
if (-not (Test-Path -LiteralPath $distIndex)) {
    Write-Output 'ERROR: 缺少 dist\index.js，请先运行 pnpm run build'
    exit 1
}
$distSize = (Get-Item -LiteralPath $distIndex).Length
Write-Output ("  OK   dist\index.js  {0:N0} 字节" -f $distSize)

# 引擎目录：2026-12-20 起 sff_dd/ 随本仓库分发（已从 sff-droiddeck 并入），
# 默认直接用本目录的引擎；只有显式 -EngineFrom 时才从外部归档仓库覆盖刷新。
$engineDst = Join-Path $src 'sff_dd'
$engineSrc = ''
$engineRefreshed = $false
if (-not [string]::IsNullOrEmpty($EngineFrom)) {
    $engineSrc = Join-Path $EngineFrom 'sff_dd'
    if (-not (Test-Path -LiteralPath $engineSrc)) {
        Write-Output ''
        Write-Output ("ERROR: 源引擎目录不存在 {0}" -f $engineSrc)
        Write-Output '请用 -EngineFrom 指定含 sff_dd 的项目路径后重试'
        exit 1
    }
    Write-Output ("  刷新引擎 {0} -> {1}" -f $engineSrc, $engineDst)
    if (Test-Path -LiteralPath $engineDst) {
        Remove-Item -LiteralPath $engineDst -Recurse -Force
    }
    Copy-Item -LiteralPath $engineSrc -Destination $engineDst -Recurse -Force
    $engineRefreshed = $true
}
if (-not (Test-Path -LiteralPath $engineDst)) {
    Write-Output ''
    Write-Output ("ERROR: 缺少引擎目录 {0}" -f $engineDst)
    Write-Output '本仓库应自带 sff_dd/；若缺失请 git checkout -- sff_dd，或用 -EngineFrom 指定'
    exit 1
}
if (-not $engineRefreshed) {
    Write-Output ("  使用本仓库内引擎 {0}" -f $engineDst)
} else {
    # 复制完整性校验：逐文件比对字节数（实机教训：Copy-Item 偶发产出 0 字节
    # 文件——zip 里的 library.py 曾是 0 字节，设备 import 后 sff_library=None）
    $bad = @()
    Get-ChildItem -LiteralPath $engineSrc -Filter '*.py' -Recurse -File | ForEach-Object {
        $rel = $_.FullName.Substring($engineSrc.Length + 1)
        $dstFile = Join-Path $engineDst $rel
        if (-not (Test-Path -LiteralPath $dstFile)) {
            $bad += "$rel (缺失)"
        } elseif ((Get-Item -LiteralPath $dstFile).Length -ne $_.Length) {
            $bad += "$rel (大小 $((Get-Item -LiteralPath $dstFile).Length) != $($_.Length))"
        }
    }
    if ($bad.Count -gt 0) {
        Write-Output 'ERROR: 引擎复制不完整：'
        $bad | ForEach-Object { Write-Output ("  " + $_) }
        exit 1
    }
    Write-Output '  OK   引擎复制完整性校验通过'
}
# 确认引擎的关键模块在（升级完整性哨兵）
if (-not (Test-Path -LiteralPath (Join-Path $engineDst 'register.py'))) {
    Write-Output 'ERROR: 引擎缺 register.py（升级完整性哨兵）'
    exit 1
}
$engineFiles = (Get-ChildItem -LiteralPath $engineDst -Filter '*.py' -File).Count
if ($engineFiles -lt 10) {
    Write-Output ("ERROR: 引擎目录不完整（只有 {0} 个 .py，应有 17 个左右）" -f $engineFiles)
    exit 1
}
Write-Output ("  OK   sff_dd 引擎   {0} 个 .py 文件" -f $engineFiles)

# ---------------------------------------------------------------
# 2) 暂存并压缩
# ---------------------------------------------------------------
$stage = Join-Path $env:TEMP ('sff-dd-stage-' + [guid]::NewGuid().ToString('N'))
$dst   = Join-Path $stage 'sff-dd-decky'
New-Item -ItemType Directory -Path $dst -Force | Out-Null

$items = @('dist', 'sff_dd', 'main.py', 'job_manager.py', 'manifest_tools.py',
           'plugin.json', 'package.json', 'LICENSE', 'README.md',
           'third_party')
foreach ($n in $items) {
    $p = Join-Path $src $n
    if (Test-Path -LiteralPath $p) {
        Copy-Item -LiteralPath $p -Destination $dst -Recurse -Force
    }
}

# 引擎瘦身：fallback JSON（66 MB）是 depotkeys.db 的冗余源，不随插件分发；
# depotkeys.db（40 MB）是解密 chunk 必需的 key 池，必须保留。
# __pycache__ 纯垃圾。
$stagedEngine = Join-Path $dst 'sff_dd'
$json = Join-Path $stagedEngine 'cache\fallback_depotkeys.json'
if (Test-Path -LiteralPath $json) { Remove-Item -LiteralPath $json -Force }
$pycache = Join-Path $stagedEngine '__pycache__'
if (Test-Path -LiteralPath $pycache) { Remove-Item -LiteralPath $pycache -Recurse -Force }
$db = Join-Path $stagedEngine 'cache\depotkeys.db'
if (-not (Test-Path -LiteralPath $db)) {
    Write-Output 'ERROR: 引擎缺 cache\depotkeys.db（key 池）。没有它无法解密 chunk。'
    Write-Output '  请先生成 key 池：python -m sff_dd.depotkeys（在 sff-dd-decky 目录）'
    exit 1
}
Write-Output '  OK   key 池 depotkeys.db 已包含，冗余 JSON 已排除'

# 把 buildId 写进前端源码再重新构建，保证「zip 文件名 == 页面显示的 build」
$idxSrc = Join-Path $src 'src\index.tsx'
$idxRaw = Get-Content -LiteralPath $idxSrc -Raw -Encoding UTF8
$idxNew = $idxRaw -replace 'const BUILD_ID = "[^"]*"', ('const BUILD_ID = "' + $buildId + '"')
if ($idxNew -eq $idxRaw) {
    Write-Output 'ERROR: 未能替换 index.tsx 里的 BUILD_ID 常量（模式不匹配）'
    exit 1
}
# 前端版本号也一起替换（侧栏显示 vX.Y.Z）
$idxVer = $idxNew -replace 'const VERSION = "[^"]*"', ('const VERSION = "' + $newVer + '"')
if ($idxVer -eq $idxNew) {
    Write-Output 'ERROR: 未能替换 index.tsx 里的 VERSION 常量（模式不匹配）'
    exit 1
}
$idxNew = $idxVer
Set-Content -LiteralPath $idxSrc -Value $idxNew -Encoding UTF8 -NoNewline
Push-Location $src
# rollup 会把进度写到 stderr，PS5.1 视非空 stderr 为 NativeCommandError——
# 全部重定向到临时文件，只看退出码
cmd /c "pnpm run build > build_out.txt 2>&1"
$buildExit = $LASTEXITCODE
Pop-Location
if (Test-Path (Join-Path $src 'build_out.txt')) {
    Remove-Item (Join-Path $src 'build_out.txt') -Force
}
if ($buildExit -ne 0 -or -not (Test-Path (Join-Path $src 'dist\index.js'))) {
    Write-Output 'ERROR: 打包脚本内重新构建失败'
    exit 1
}
Copy-Item -LiteralPath (Join-Path $src 'dist\index.js') -Destination (Join-Path $dst 'dist\index.js') -Force
Write-Output ("  OK   前端 build 标记 = " + $buildId)

if (Test-Path -LiteralPath $out) { Remove-Item -LiteralPath $out -Force }
# 2026-12-22 实机教训：PS5.1 的 Compress-Archive 有两个坑——(1) 条目名用 '\' 作
# 路径分隔符；(2) 会写目录条目（且也是 '\' 结尾）。DroidDeck 的插件安装器用 Java
# ZipInputStream，isDirectory() 只认 '/' 结尾：反斜杠目录条目会被当成普通文件
# 创建，后续文件条目 mkdirs() 失败 → 装插件报「无法创建插件文件夹」。
# 改为 .NET ZipArchive 逐文件写条目：entry 名统一用 '/'，且不写任何目录条目。
Add-Type -AssemblyName System.IO.Compression
Add-Type -AssemblyName System.IO.Compression.FileSystem
$zipStream = [System.IO.File]::Open($out, [System.IO.FileMode]::Create, [System.IO.FileAccess]::Write)
$archive = New-Object System.IO.Compression.ZipArchive($zipStream, [System.IO.Compression.ZipArchiveMode]::Create, $true)
$entryCount = 0
try {
    $baseLen = $dst.Length + 1
    Get-ChildItem -LiteralPath $dst -Recurse -File | ForEach-Object {
        # zip 必须带顶层 sff-dd-decky/ 前缀（DroidDeck 安装器要求 staging 顶层只有一个文件夹）
        $rel = 'sff-dd-decky/' + $_.FullName.Substring($baseLen).Replace('\', '/')
        [System.IO.Compression.ZipFileExtensions]::CreateEntryFromFile(
            $archive, $_.FullName, $rel, [System.IO.Compression.CompressionLevel]::Optimal) | Out-Null
        $entryCount++
    }
} finally {
    $archive.Dispose()
    $zipStream.Dispose()
}
Write-Output ("  OK   zip 条目 {0} 个（entry 名统一用 / 分隔符，无目录条目）" -f $entryCount)
Remove-Item -LiteralPath $stage -Recurse -Force

# ---------------------------------------------------------------
# 3) 回验
# ---------------------------------------------------------------
$zip = Get-Item -LiteralPath $out
if ($zip.Length -lt 10KB) {
    Write-Output 'ERROR: zip 体积异常（小于 10KB），可能压缩失败'
    exit 1
}

# zip 结构自检（防回归）：
#   - 不允许反斜杠条目（DroidDeck/Gradle 之外的解压器也会踩坑）
#   - 不写目录条目（DroidDeck 解压器不认反斜杠目录条目）
#   - 顶层必须只有一个 sff-dd-decky/ 文件夹
#   - 必须有 plugin.json 与 dist/index.js
$badNames = @()
$dirEntries = 0
$topDirs = @{}
$hasManifest = $false
$hasDist = $false
$zipRead = [System.IO.Compression.ZipFile]::OpenRead($out)
try {
    foreach ($e in $zipRead.Entries) {
        $n = $e.FullName
        if ($n.Contains('\')) { $badNames += $n }
        if ($n.EndsWith('/')) { $dirEntries++ }
        $idx = $n.IndexOf('/')
        if ($idx -le 0) { $topDirs['(bad)'] = $true } else { $topDirs[$n.Substring(0, $idx)] = $true }
        if ($n -eq 'sff-dd-decky/plugin.json') { $hasManifest = $true }
        if ($n -eq 'sff-dd-decky/dist/index.js') { $hasDist = $true }
    }
} finally {
    $zipRead.Dispose()
}
if ($badNames.Count -gt 0) {
    Write-Output ('ERROR: zip 内仍有反斜杠条目（前 3 条）：' + (($badNames | Select-Object -First 3) -join ', '))
    exit 1
}
if ($dirEntries -gt 0) {
    Write-Output ("ERROR: zip 内仍有 {0} 个目录条目（应只写文件条目）" -f $dirEntries)
    exit 1
}
if ($topDirs.Keys.Count -ne 1 -or -not $topDirs.ContainsKey('sff-dd-decky')) {
    Write-Output ('ERROR: zip 顶层目录异常：' + (($topDirs.Keys) -join ', '))
    exit 1
}
if (-not $hasManifest -or -not $hasDist) {
    Write-Output 'ERROR: zip 缺 sff-dd-decky/plugin.json 或 sff-dd-decky/dist/index.js'
    exit 1
}
Write-Output ("  OK   zip 结构自检通过：{0} 个条目 / 顶层单目录 sff-dd-decky / 无反斜杠 / 无目录条目" -f $entryCount)
Write-Output ''
Write-Output ('打包完成: ' + $out)
Write-Output ("  大小 {0:N0} 字节" -f $zip.Length)
Write-Output ''
Write-Output '装机验证：DroidDeck -> More -> Decky -> 插件 -> 从 ZIP 安装'
Write-Output '装后先看「设置」页：引擎/Steam/SLS 三行应全为绿色标签。'
