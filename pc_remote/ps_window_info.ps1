$ErrorActionPreference='SilentlyContinue'
$out = New-Object System.Collections.ArrayList

Add-Type @'
using System;
using System.Text;
using System.Runtime.InteropServices;
public class OCW {
 [DllImport("user32.dll")] public static extern bool EnumWindows(EnumWindowsProc cb, IntPtr l);
 public delegate bool EnumWindowsProc(IntPtr h, IntPtr l);
 [DllImport("user32.dll")] public static extern int GetWindowText(IntPtr h, StringBuilder s, int n);
 [DllImport("user32.dll")] public static extern int GetClassName(IntPtr h, StringBuilder s, int n);
 [DllImport("user32.dll")] public static extern int GetWindowThreadProcessId(IntPtr h, out uint pid);
 [DllImport("user32.dll")] public static extern bool GetWindowRect(IntPtr h, out RECT r);
 [DllImport("user32.dll")] public static extern bool IsWindowVisible(IntPtr h);
 [DllImport("user32.dll")] public static extern bool IsIconic(IntPtr h);
 public struct RECT { public int Left, Top, Right, Bottom; }
}
'@

Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName UIAutomationTypes

$map = @{}
Get-CimInstance Win32_Process | ForEach-Object { $map[[int]$_.ProcessId] = $_.Name }

$list = New-Object System.Collections.ArrayList
$cb = [OCW+EnumWindowsProc]{
param($h, $l)
  try{
    $pid2 = 0
    [void][OCW]::GetWindowThreadProcessId($h, [ref]$pid2)
    $cn = New-Object System.Text.StringBuilder 256
    [void][OCW]::GetClassName($h, $cn, 256)
    $cls = $cn.ToString()
    $tb = New-Object System.Text.StringBuilder 512
    [void][OCW]::GetWindowText($h, $tb, 512)
    $t = $tb.ToString()
    if(-not $t){ return $true }
    $r = New-Object OCW+RECT
    [void][OCW]::GetWindowRect($h, [ref]$r)
    $exe = $map[[int]$pid2]
    if(-not $exe){ $exe = '?' }
    [void]$list.Add(@{
      h = $h; pid = $pid2; exe = $exe; cls = $cls; t = $t
      l = $r.Left; tp = $r.Top
      w = ($r.Right - $r.Left); hh = ($r.Bottom - $r.Top)
      vis = [OCW]::IsWindowVisible($h); ico = [OCW]::IsIconic($h)
    })
  }catch{}
  return $true
}
[void][OCW]::EnumWindows($cb, [IntPtr]::Zero)

foreach($x in $list){
  $url = ''
  $tab = ''
  $isBrowser = $false
  if($x.cls -like 'Chrome_WidgetWin*' -or $x.exe -match 'chrome|msedge|chromium|brave'){
    $isBrowser = $true
    try{
      $el = [System.Windows.Automation.AutomationElement]::FromHandle($x.h)
      $els = $el.FindAll([System.Windows.Automation.TreeScope]::Descendants, [System.Windows.Automation.Condition]::TrueCondition)
      foreach($e in $els){
        try{
          $aid = $e.Current.AutomationId
          $c = $e.Current.ClassName
          $n = $e.Current.Name
          if($aid -eq 'addressEditBox'){
            $vp = $null
            try{ $vp = $e.GetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern) }catch{}
            if($vp -and $vp.Current.Value){ $url = $vp.Current.Value }
          }
          if($c -eq 'Tab' -and -not $tab){
            $s = $null
            try{ $s = $e.GetCurrentPattern([System.Windows.Automation.SelectionItemPattern]::Pattern) }catch{}
            if($s -and $s.Current.IsSelected){ $tab = $n }
          }
        }catch{}
      }
    }catch{}
  }
  [void]$out.Add('W|' + $x.pid + '|' + $x.exe + '|' + $x.cls + '|' + $x.l + ',' + $x.tp + ',' + $x.w + 'x' + $x.hh + '|vis=' + $x.vis + '|ico=' + $x.ico + '|b=' + $isBrowser + '|' + $x.t + '|' + $tab + '|' + $url)
}

$txt = $out -join "`n"
[IO.File]::WriteAllText('__REMOTE_TEMP__\oc_winfo.txt', [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($txt)))
