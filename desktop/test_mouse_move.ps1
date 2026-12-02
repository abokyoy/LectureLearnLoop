# 真实光标移动/读取（SetCursorPos + mouse_event 补发 WM_MOUSEMOVE；Cursor.Position 只移光标
# 不发鼠标消息，窗口收不到 WM_MOUSEMOVE 就没有 hover——T10 曾因此假失败），供 pet_ui_fix_e2e 用
param([int]$X = -1, [int]$Y = -1, [switch]$Get)
$src = @'
using System;
using System.Runtime.InteropServices;
public class MM {
  [DllImport("user32.dll")] public static extern bool SetCursorPos(int X, int Y);
  [DllImport("user32.dll")] public static extern bool GetCursorPos(out POINT p);
  [DllImport("user32.dll")] public static extern void mouse_event(uint f, int dx, int dy, uint d, IntPtr e);
  public struct POINT { public int X; public int Y; }
}
'@
Add-Type -TypeDefinition $src
if ($Get) {
  $p = New-Object MM+POINT
  [MM]::GetCursorPos([ref]$p) | Out-Null
  Write-Output ($p.X.ToString() + ',' + $p.Y.ToString())
} elseif ($X -ge 0 -and $Y -ge 0) {
  [MM]::SetCursorPos($X, $Y) | Out-Null
  # 等主进程命中轮询（100ms）切到可收事件态，再补发移动消息触发 hover；否则消息在忽略态被穿透
  Start-Sleep -Milliseconds 250
  [MM]::mouse_event(0x0001, 0, 0, 0, [IntPtr]::Zero)  # MOUSEEVENTF_MOVE 0,0：补发移动消息触发 hover
  Write-Output 'moved'
}
