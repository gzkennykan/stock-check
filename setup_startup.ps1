# 开机自动启动 WinnerK 股票系统
# 在「启动」文件夹创建快捷方式，指向项目根目录的 launch.bat
#
# 编码要求：本文件必须保存为 UTF-8 with BOM + CRLF。
# Windows PowerShell 5.1 读取无 BOM 的 .ps1 时会按 ANSI(GBK) 解码，
# 中文会乱码，甚至报语法错误。

$ProjectDir = "D:\stock_system re"
$Target     = Join-Path $ProjectDir "launch.bat"
$LnkPath    = Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs\Startup\StockBacktest.lnk"

if (-not (Test-Path $Target)) {
    Write-Output "ERROR: 找不到目标脚本: $Target"
    exit 1
}

$WScriptShell = New-Object -ComObject WScript.Shell
$Shortcut = $WScriptShell.CreateShortcut($LnkPath)
$Shortcut.TargetPath = $Target
$Shortcut.WorkingDirectory = $ProjectDir
$Shortcut.WindowStyle = 7
$Shortcut.Description = "启动股票回测系统 Streamlit"
$Shortcut.Save()

Write-Output "快捷方式已创建: $LnkPath"
Write-Output "目标脚本      : $Target"
Write-Output "工作目录      : $ProjectDir"
