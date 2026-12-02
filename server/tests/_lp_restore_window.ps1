# 恢复 Electron 主窗口（最小化/遮挡会导致 CDP 截图停帧），验证 IsIconic 状态
Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
public class Win32Shot {
    [DllImport("user32.dll")] public static extern bool IsIconic(IntPtr h);
    [DllImport("user32.dll")] public static extern bool ShowWindow(IntPtr h, int c);
    [DllImport("user32.dll")] public static extern bool SetForegroundWindow(IntPtr h);
    [DllImport("user32.dll")] public static extern bool MoveWindow(IntPtr h, int x, int y, int w, int ht, bool repaint);
}
'@
$p = Get-Process | Where-Object { $_.ProcessName -eq 'electron' -and $_.MainWindowHandle -ne 0 } | Select-Object -First 1
if (-not $p) { Write-Output 'NO_ELECTRON_WINDOW'; exit 1 }
$h = $p.MainWindowHandle
Write-Output ("pid=" + $p.Id + " iconic_before=" + [Win32Shot]::IsIconic($h))
[Win32Shot]::ShowWindow($h, 9) | Out-Null   # SW_RESTORE
[Win32Shot]::MoveWindow($h, 60, 40, 1936, 1216, $true) | Out-Null  # 恢复到大视口，保证截图布局正常
[Win32Shot]::SetForegroundWindow($h) | Out-Null
Start-Sleep -Seconds 1
Write-Output ("iconic_after=" + [Win32Shot]::IsIconic($h))
