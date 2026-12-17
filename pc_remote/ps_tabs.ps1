$ErrorActionPreference='SilentlyContinue'
$out = New-Object System.Collections.ArrayList

# ★★★★★ 2026-12-17 修正：不要每次執行都叫 csc.exe 編譯 ★★★★★
#   原因：Add-Type 帶原始碼 → PowerShell 會啟動 csc.exe 編譯一份新的 DLL
#     → 每次都是「新產生的 .dll」→ Windows Defender 必須即時掃描
#     → MsMpEng 佔 CPU、風扇暴衝（.79 上每 ~2 分鐘跑一次 → 風扇不時嗡嗡）
#   修法：★ 編譯一次存成固定檔名的 DLL，之後只用 Add-Type -Path 載入 ★
#     → 載入既有 DLL 完全不會啟動 csc.exe → Defender 不動 → 風扇安靜
#   （檔名固定 → Defender 掃過一次就有快取）
$tbSrc = @'
using System;
using System.Text;
using System.Runtime.InteropServices;
public class TB {
 [DllImport("user32.dll")] public static extern bool EnumWindows(EnumWindowsProc cb, IntPtr l);
 public delegate bool EnumWindowsProc(IntPtr h, IntPtr l);
 [DllImport("user32.dll")] public static extern int GetWindowText(IntPtr h, StringBuilder s, int n);
 [DllImport("user32.dll")] public static extern int GetClassName(IntPtr h, StringBuilder s, int n);
 [DllImport("user32.dll")] public static extern int GetWindowThreadProcessId(IntPtr h, out uint pid);
 [DllImport("user32.dll")] public static extern IntPtr GetForegroundWindow();
 [DllImport("user32.dll")] public static extern bool IsWindowVisible(IntPtr h);
}
'@
$tbDll = Join-Path $env:TEMP 'oc_tb.dll'
$tbOk = $false
if(Test-Path $tbDll){
  # 已有編譯好的 DLL → 直接載入（★ 不會啟動 csc.exe ★）
  try{ Add-Type -Path $tbDll -ErrorAction Stop; $tbOk = $true }catch{}
}
if(-not $tbOk){
  # 沒有 → 編譯一次並存檔（下次就會走上面那條路徑）
  try{
    Add-Type -TypeDefinition $tbSrc -OutputAssembly $tbDll -OutputType Library -ErrorAction Stop
    Add-Type -Path $tbDll -ErrorAction Stop
    $tbOk = $true
  }catch{
    # 編譯/存檔失敗（例：檔案被鎖）→ 退回記憶體編譯（功能不受影響，只是慢）
    try{ Add-Type -TypeDefinition $tbSrc -ErrorAction Stop; $tbOk = $true }catch{}
  }
}
if(-not $tbOk){ Write-Output 'ERR|TB compile failed'; exit 1 }

Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName UIAutomationTypes

$map = @{}
Get-CimInstance Win32_Process | ForEach-Object { $map[[int]$_.ProcessId] = $_.Name }

 # 前景視窗（使用者正在看的視窗）
# ★ 重要：執行這段腳本的就是一個 powershell.exe，如果它的視窗搄到前景，
#   foreground 會永遠顯示 powershell → 變成無用的假值。
#   GetForegroundWindow 在這種情況下拿到的是「我的主控台視窗」而不是使用者的視窗。
#   解法：用 EnumWindows 的 Z 順序（由上到下）找第一個
#   「可見 + 有標題 + 不是我自己 + 不是主控台」的視窗 → 那就是使用者在看的那個。
$self = $PID
$userFgExe = ''
$userFgTitle = ''
$userFgPid = ''
$cb2 = [TB+EnumWindowsProc]{
param($h, $l)
  try{
    if($userFgTitle -ne ''){ return $false }   # 找到第一個就停
    $pid2 = 0
    [void][TB]::GetWindowThreadProcessId($h, [ref]$pid2)
    if($pid2 -eq $self){ return $true }
    $exe = $map[[int]$pid2]
    if($exe -match 'powershell|cmd|conhost|wt|wezterm'){ return $true }
    $cn = New-Object System.Text.StringBuilder 256
    [void][TB]::GetClassName($h, $cn, 256)
    $cls = $cn.ToString()
    if($cls -match 'ConsoleWindowClass|CASCADIA'){ return $true }
    if(-not [TB]::IsWindowVisible($h)){ return $true }
    $tb = New-Object System.Text.StringBuilder 512
    [void][TB]::GetWindowText($h, $tb, 512)
    $t = $tb.ToString()
    if(-not $t){ return $true }
    $script:userFgExe = $exe
    $script:userFgTitle = $t
    $script:userFgPid = $pid2
    return $false
  }catch{ return $true }
}
[void][TB]::EnumWindows($cb2, [IntPtr]::Zero)
[void]$out.Add('USERFG|' + $userFgExe + '|' + $userFgTitle + '|' + $userFgPid)

$handles = New-Object System.Collections.ArrayList
$cb = [TB+EnumWindowsProc]{
param($h, $l)
  try{
    $pid2 = 0
    [void][TB]::GetWindowThreadProcessId($h, [ref]$pid2)
    $exe = $map[[int]$pid2]
    if($exe -match 'chrome|msedge|chromium|brave'){
      $cn = New-Object System.Text.StringBuilder 256
      [void][TB]::GetClassName($h, $cn, 256)
      if($cn.ToString() -eq 'Chrome_WidgetWin_1'){
        $tb = New-Object System.Text.StringBuilder 512
        [void][TB]::GetWindowText($h, $tb, 512)
        $t = $tb.ToString()
        if(-not $t){ return $true }   # 跳過無標題的隱藏小視窗
        $vis = [TB]::IsWindowVisible($h)
        $isFg = ($h -eq $fg)
        [void]$handles.Add(@{h=$h; pid=$pid2; exe=$exe; t=$t; vis=$vis; fg=$isFg})
      }
    }
  }catch{}
  return $true
}
[void][TB]::EnumWindows($cb, [IntPtr]::Zero)

# ★★ 視窗標題 → 分頁標題的後備 ★★
#   視窗標題格式：「<分頁標題> - Google Chrome」
#   全螢幕時 Chrome 把分頁列整個隱藏 → UIA 抓不到 Tab 元素
#   → 這時用視窗標題去掉瀏覽器後綴，當作「目前分頁標題」。
function Get-CleanTitle([string]$t) {
  if(-not $t){ return '' }
  $suffixes = @(' - Google Chrome',' - Microsoft Edge',' - Chromium',' - Brave',' - Opera',' - Vivaldi')
  foreach($s in $suffixes){
    if($t.EndsWith($s)){ return $t.Substring(0, $t.Length - $s.Length) }
  }
  return $t
}

foreach($w in $handles){
  [void]$out.Add('WIN|' + $w.pid + '|' + $w.exe + '|' + $w.t + '|' + $w.vis + '|' + $w.fg)
  $tabFound = $false
  try{
    $el = [System.Windows.Automation.AutomationElement]::FromHandle($w.h)
    $els = $el.FindAll([System.Windows.Automation.TreeScope]::Descendants, [System.Windows.Automation.Condition]::TrueCondition)

    # ★ 鍵盤焦點 = 使用者真正在看的視窗（比 GetForegroundWindow 可靠：
    #   排程工作產生的主控台會搶走前景焦點，但不會搶走 Chrome 的鍵盤焦點）
    try{
      if($el.Current.HasKeyboardFocus){
        [void]$out.Add('FOCUS|' + $w.pid)
      }
    }catch{}

    # 分頁（ClassName 精確等於 'Tab'）+ 是否選取
    foreach($e in $els){
      try{
        if($e.Current.ClassName -eq 'Tab'){
          $tabFound = $true
          $sel = $false
          try{
            $sp = $e.GetCurrentPattern([System.Windows.Automation.SelectionItemPattern]::Pattern)
            $sel = $sp.Current.IsSelected
          }catch{}
          [void]$out.Add('TAB|' + $sel + '|' + $e.Current.Name)
        }
      }catch{}
    }

    # 網址列：★ ClassName 是 OmniboxViewViews、ControlType 是 Edit，
    # AutomationId 會變（view_1012），不能用 addressEditBox 篩。
    foreach($e in $els){
      try{
        $c = $e.Current.ClassName
        $t = $e.Current.ControlType.ProgrammaticName
        if($c -notmatch 'Omnibox' -and $t -ne 'ControlType.Edit'){ continue }
        $vp = $null
        try{ $vp = $e.GetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern) }catch{}
        if(-not $vp){ continue }
        $val = ''
        try{ $val = $vp.Current.Value }catch{}
        if($val){ [void]$out.Add('OMNI|' + $val) }
      }catch{}
    }
  }catch{
    [void]$out.Add('ERR|' + $_.Exception.Message)
  }
  # ★ 後備：抓不到任何分頁 → 用視窗標題合成目前分頁 ★
  #   為什麼需要（實測 2026-12-16，.79）：
  #     Chrome 處於「全螢幕」時，Chrome 把分頁列隱藏 → UIA 樹裡沒有 Tab 元素
  #     （.79 只枚舉到 82 個元素、0 個 Tab；.238 一般視窗是 1125 個元素、5 個 Tab）
  #     → 分頁清單會是空的 → HA 的 sensor 全部顯示「無」。
  #   ★ 網址仍由 OMNI（網址欄）與 History 補上。
  if(-not $tabFound){
    $clean = Get-CleanTitle $w.t
    if($clean){
      [void]$out.Add('TAB|True|' + $clean)
    }
  }
}

$txt = $out -join "`n"
[IO.File]::WriteAllText('__REMOTE_TEMP__\oc_tabs.txt', [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($txt)))
