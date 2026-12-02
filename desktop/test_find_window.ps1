# 按窗口标题枚举取屏幕矩形（物理像素，与 Cursor.Position 同坐标系），供 pet_ui_fix_e2e 定位宠物窗
param([string]$Title = '陪学宠物')
$src = @'
using System;
using System.Text;
using System.Runtime.InteropServices;
public class WE {
  [DllImport("user32.dll")] public static extern bool EnumWindows(EnumProc cb, IntPtr l);
  public delegate bool EnumProc(IntPtr h, IntPtr l);
  [DllImport("user32.dll", CharSet = CharSet.Unicode)] public static extern int GetWindowText(IntPtr h, StringBuilder s, int n);
  [DllImport("user32.dll")] public static extern bool IsWindowVisible(IntPtr h);
  [DllImport("user32.dll")] public static extern bool GetWindowRect(IntPtr h, out RECT r);
  public struct RECT { public int Left; public int Top; public int Right; public int Bottom; }
}
'@
Add-Type -TypeDefinition $src
$found = ''
$cb = [WE+EnumProc] {
  param($h, $l)
  if ([WE]::IsWindowVisible($h)) {
    $sb = New-Object System.Text.StringBuilder 256
    [WE]::GetWindowText($h, $sb, 256) | Out-Null
    if ($sb.ToString() -eq $Title) {
      $r = New-Object WE+RECT
      [WE]::GetWindowRect($h, [ref]$r) | Out-Null
      $script:found = ($r.Left.ToString() + ',' + $r.Top.ToString() + ',' + $r.Right.ToString() + ',' + $r.Bottom.ToString())
      return $false
    }
  }
  return $true
}
[WE]::EnumWindows($cb, [IntPtr]::Zero) | Out-Null
Write-Output $found
