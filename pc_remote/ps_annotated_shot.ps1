$ErrorActionPreference='SilentlyContinue'
$SHOT = '__REMOTE_TEMP__\oc_shot.png'
$INFO = '__REMOTE_TEMP__\oc_win.txt'

if(Test-Path $SHOT){Remove-Item $SHOT -Force -ErrorAction SilentlyContinue}
if(Test-Path $INFO){Remove-Item $INFO -Force -ErrorAction SilentlyContinue}

# ---------- 1) 截圖（先做，確保一定有圖）----------
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
try{
  $sw=[System.Windows.Forms.Screen]::PrimaryScreen.Bounds
  $bmp=New-Object System.Drawing.Bitmap($sw.Width,$sw.Height)
  $g=[System.Drawing.Graphics]::FromImage($bmp)
  $g.CopyFromScreen(0,0,0,0,$bmp.Size)
  $g.Dispose()
  $bmp.Save($SHOT,[System.Drawing.Imaging.ImageFormat]::Png)
  $bmp.Dispose()
}catch{}

# ---------- 2) 列舉視窗 + UIA 抓瀏覽器網址 ----------
$out = New-Object System.Collections.ArrayList

# ★★★★★ 2026-12-17 修正：不要每次執行都叫 csc.exe 編譯 ★★★★★
#   原因：Add-Type 帶原始碼 → PowerShell 會啟動 csc.exe 編譯一份新的 DLL
#     → 每次都是「新產生的 .dll」→ Windows Defender 必須即時掃描
#     → MsMpEng 佔 CPU、風扇暴衝
#   修法：★ 編譯一次存成固定檔名的 DLL，之後只用 Add-Type -Path 載入 ★
#     → 載入既有 DLL 完全不會啟動 csc.exe → Defender 不動 → 風扇安靜
#   （檔名固定 → Defender 掃過一次就有快取）
$ocSrc = @'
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
$ocDll = Join-Path $env:TEMP 'oc_ocw.dll'
$ocOk = $false
if(Test-Path $ocDll){
  # 已有編譯好的 DLL → 直接載入（★ 不會啟動 csc.exe ★）
  try{ Add-Type -Path $ocDll -ErrorAction Stop; $ocOk = $true }catch{}
}
if(-not $ocOk){
  # 沒有 → 編譯一次並存檔（下次就會走上面那條路徑）
  try{
    Add-Type -TypeDefinition $ocSrc -OutputAssembly $ocDll -OutputType Library -ErrorAction Stop
    Add-Type -Path $ocDll -ErrorAction Stop
    $ocOk = $true
  }catch{
    # 編譯/存檔失敗（例：檔案被鎖）→ 退回記憶體編譯（功能不受影響，只是慢）
    try{ Add-Type -TypeDefinition $ocSrc -ErrorAction Stop; $ocOk = $true }catch{}
  }
}
if(-not $ocOk){ Write-Output 'ERR|AddType compile failed'; exit 1 }


Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName UIAutomationTypes

$map = @{}
Get-CimInstance Win32_Process | ForEach-Object { $map[[int]$_.ProcessId] = $_.Name }

# ---- 專門抓 Chrome / Edge 瀏覽器視窗的分頁與網址 ----
$browserLines = New-Object System.Collections.ArrayList
$root = [System.Windows.Automation.AutomationElement]::RootElement
foreach($cls in 'Chrome_WidgetWin_1','Chrome_WidgetWin_0'){
  try{
    $cc = New-Object System.Windows.Automation.PropertyCondition
    ([System.Windows.Automation.AutomationElement]::ClassNameProperty), $cls
    $wins = $root.FindAll([System.Windows.Automation.TreeScope]::Children, $cc)
    foreach($w in $wins){
      try{
        $pid2 = 0
        try{ $pid2 = $w.Current.ProcessId }catch{}
        $exe = $map[[int]$pid2]
        if($exe -notmatch 'chrome|msedge|chromium|brave'){ continue }
        $els = $w.FindAll([System.Windows.Automation.TreeScope]::Descendants, [System.Windows.Automation.Condition]::TrueCondition)
        $tabs = New-Object System.Collections.ArrayList
        $url = ''
        foreach($e in $els){
          try{
            $aid = $e.Current.AutomationId
            $c = $e.Current.ClassName
            $n = $e.Current.Name
            if($c -eq 'Tab' -and $n){ [void]$tabs.Add($n) }
            if($aid -eq 'addressEditBox'){
              $vp = $null
              try{ $vp = $e.GetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern) }catch{}
              if($vp -and $vp.Current.Value){ $url = $vp.Current.Value }
            }
          }catch{}
        }
        if($tabs.Count -gt 0 -or $url){
          $wn = ''
          try{ $wn = $w.Current.Name }catch{}
          [void]$browserLines.Add('B|' + $exe + '|' + $wn + '|' + ($tabs -join ' // ') + '|' + $url)
        }
      }catch{}
    }
  }catch{}
}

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
  $b = 0
  if($x.cls -like 'Chrome_WidgetWin*' -or $x.exe -match 'chrome|msedge|chromium|brave'){
    $b = 1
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
  # keep：真的值得標注的視窗（可見 + 有實際大小 + 非桌面/IME 覆蓋層）
  $keep = 0
  if($x.vis -and $x.w -ge 150 -and $x.hh -ge 100 -and $x.l -gt -1000 -and $x.tp -gt -1000){
    if($x.exe -notmatch '^(explorer|TextInputHost|SearchHost|ShellExperienceHost|StartMenuExperienceHost|dwm|SearchApp)\.exe$'){
      $keep = 1
    }
  }
  [void]$out.Add('W|' + $x.pid + '|' + $x.exe + '|' + $x.l + ',' + $x.tp + ',' + $x.w + 'x' + $x.hh + '|vis=' + $x.vis + '|ico=' + $x.ico + '|b=' + $b + '|k=' + $keep + '|' + $x.t + '|' + $tab + '|' + $url)
}

foreach($bl in $browserLines){
  [void]$out.Add($bl)
}

$txt = $out -join "`n"
[IO.File]::WriteAllText($INFO, [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($txt)))
