$ErrorActionPreference='SilentlyContinue'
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
public class TBC {
 [DllImport("user32.dll")] public static extern bool EnumWindows(EnumWindowsProc cb, IntPtr l);
 public delegate bool EnumWindowsProc(IntPtr h, IntPtr l);
 [DllImport("user32.dll")] public static extern int GetClassName(IntPtr h, StringBuilder s, int n);
 [DllImport("user32.dll")] public static extern bool IsWindowVisible(IntPtr h);
 [DllImport("user32.dll")] public static extern IntPtr GetForegroundWindow();
 [DllImport("user32.dll")] public static extern int GetWindowText(IntPtr h, StringBuilder s, int n);
 [DllImport("user32.dll")] public static extern IntPtr GetWindowThreadProcessId(IntPtr h, out uint pid);
}
'@
$ocDll = Join-Path $env:TEMP 'oc_tbc.dll'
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

# ★ 目標標題與比對模式都用 base64 傳進來 → 完全不用處理引號/編碼跳脫
$targetB64 = '__TITLE_B64__'
$mode = '__MODE__'
# ★ index：分頁在目標視窗內的序號（0 起算）。
#   -1 = 不使用 index，改用標題比對。
#   ★ 為什麼需要 index：標題可能被網站改寫（實測 YouTube 把「琅琊榜」改寫成「琉珀榜」），
#     也可能重複 → 用 index 才是真正「每個分頁各自獨立」的精準定位。
$index = __INDEX__

$target = ''
if($targetB64 -and $targetB64 -ne '__TITLE_B64__'){
  try { $target = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($targetB64)) } catch { $target = '' }
}

$map = @{}
Get-CimInstance Win32_Process | ForEach-Object { $map[[int]$_.ProcessId] = $_.Name }

$handles = New-Object System.Collections.ArrayList
$fg = [TBC]::GetForegroundWindow()
$cb = [TBC+EnumWindowsProc]{
param($h,$l)
  try{
    $pid2 = 0
    [void][TBC]::GetWindowThreadProcessId($h,[ref]$pid2)
    $exe = $map[[int]$pid2]
    if($exe -match 'chrome|msedge|chromium|brave'){
      $cn = New-Object System.Text.StringBuilder 256
      [void][TBC]::GetClassName($h,$cn,256)
      if($cn.ToString() -eq 'Chrome_WidgetWin_1'){
        $tb = New-Object System.Text.StringBuilder 512
        [void][TBC]::GetWindowText($h,$tb,512)
        $t = $tb.ToString()
        if($t){
          $vis = [TBC]::IsWindowVisible($h)
          $isFg = ($h -eq $fg)
          $focus = $false
          try{
            $el0 = [System.Windows.Automation.AutomationElement]::FromHandle($h)
            $focus = $el0.Current.HasKeyboardFocus
          }catch{}
          [void]$handles.Add(@{h=$h; pid=$pid2; exe=$exe; t=$t; vis=$vis; fg=$isFg; focus=$focus})
        }
      }
    }
  }catch{}
  return $true
}
[void][TBC]::EnumWindows($cb,[IntPtr]::Zero)

[void]$out.Add('CHROME_WINDOWS=' + $handles.Count)

# ★ 視窗選擇（必須跟 ps_tabs.ps1 / HA sensor 的順序一致，否則 index 會對錯分頁）★
#   HA 端 chrome_state() 的規則是：
#     鍵盤焦點（有鍵盤焦點的視窗）> 第一個可見視窗 > 第一個視窗
#   ★ 這裡不能用 GetForegroundWindow：
#     ps_tabs.ps1 裡的 $fg 從未賦值 → isFg 永遠 false →
#     HA 端不會用「前景視窗」來選，而是用鍵盤焦點。
#     這裡若多加一條 GetForegroundWindow 分支，兩邊會選出不同視窗 →
#     index 就會對到別的分頁。
$targetWin = $null
foreach($w in $handles){ if($w.focus){ $targetWin = $w; break } }
if(-not $targetWin){ foreach($w in $handles){ if($w.vis){ $targetWin = $w; break } } }
if(-not $targetWin -and $handles.Count -gt 0){ $targetWin = $handles[0] }

if(-not $targetWin){
  [void]$out.Add('RESULT=notfound')
  [void]$out.Add('ERROR|no chrome window')
  $txt = $out -join "`n"
  [IO.File]::WriteAllText('__REMOTE_TEMP__\oc_closetab.txt', [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($txt)))
  exit 0
}

[void]$out.Add('WIN_TITLE|' + $targetWin.t)

# ★ 先收集目標視窗的所有分頁（順序 = 分頁列舉順序 = HA sensor 裡 tabs 的順序）
$tabs = New-Object System.Collections.ArrayList
try{
  $el = [System.Windows.Automation.AutomationElement]::FromHandle($targetWin.h)
  $tabEls = $el.FindAll([System.Windows.Automation.TreeScope]::Descendants,
          (New-Object System.Windows.Automation.PropertyCondition(
            [System.Windows.Automation.AutomationElement]::ClassNameProperty,'Tab')))
  foreach($e in $tabEls){
    $name = ''
    try { $name = $e.Current.Name } catch { $name = '' }
    if(-not $name){ continue }
    $sel = $false
    try{
      $sp = $e.GetCurrentPattern([System.Windows.Automation.SelectionItemPattern]::Pattern)
      $sel = $sp.Current.IsSelected
    }catch{}
    [void]$tabs.Add(@{tab=$e; name=$name; sel=$sel})
  }
}catch{
  [void]$out.Add('ERR|' + $_.Exception.Message)
}

[void]$out.Add('TAB_COUNT=' + $tabs.Count)
$i = 0
foreach($t in $tabs){
  [void]$out.Add('TABIDX|' + $i + '|' + $t.sel + '|' + $t.name)
  $i++
}

# ★ 決定要關哪一個
$cands = New-Object System.Collections.ArrayList
if($index -ge 0){
  if($index -lt $tabs.Count){
    [void]$cands.Add(@{tab=$tabs[$index].tab; name=$tabs[$index].name; idx=$index})
  }
} elseif($target -ne ''){
  foreach($t in $tabs){
    $isMatch = $false
    if($mode -eq 'exact'){
      if($t.name -eq $target){ $isMatch = $true }
    } else {
      if($t.name -like ('*' + $target + '*')){ $isMatch = $true }
    }
    if($isMatch){ [void]$cands.Add(@{tab=$t.tab; name=$t.name; idx=-1}) }
  }
}

[void]$out.Add('MATCHES=' + $cands.Count)
foreach($c in $cands){ [void]$out.Add('MATCH|' + $c.name) }

if($cands.Count -eq 0){
  [void]$out.Add('RESULT=notfound')
} elseif($cands.Count -gt 1){
  # ★ 同名多個 → 不猜，全部列出來讓呼叫端決定（避免誤關）
  [void]$out.Add('RESULT=ambiguous')
} else {
  $c = $cands[0]
  $closed = $false
  $errMsg = ''
  try{
    # ★ 關閉鈕是 Tab 元素的子元素（ClassName = TabCloseButton，名稱「關閉」）
    #   用 InvokePattern 呼叫 → 不需要滑鼠、不會誤點、不需要視窗在前台。
    $btn = $null
    try{
      $btn = $c.tab.FindFirst([System.Windows.Automation.TreeScope]::Descendants,
            (New-Object System.Windows.Automation.PropertyCondition(
              [System.Windows.Automation.AutomationElement]::ClassNameProperty,'TabCloseButton')))
    }catch{}
    if(-not $btn){
      # ★ 備援：找名稱為「關閉 / Close」的按鈕
      $kids = $c.tab.FindAll([System.Windows.Automation.TreeScope]::Children,
              [System.Windows.Automation.Condition]::TrueCondition)
      foreach($k in $kids){
        if($k.Current.ControlType.ProgrammaticName -eq 'ControlType.Button'){
          $n = $k.Current.Name
          if($n -eq '關閉' -or $n -eq 'Close'){ $btn = $k; break }
        }
      }
    }
    if($btn){
      try{
        $ip = $btn.GetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern)
        $ip.Invoke()
        $closed = $true
      }catch{
        $errMsg = 'invoke failed: ' + $_.Exception.Message
      }
    } else {
      $errMsg = 'close button not found'
    }
  }catch{
    $errMsg = $_.Exception.Message
  }
  if($closed){
    [void]$out.Add('RESULT=closed')
    [void]$out.Add('CLOSED|' + $c.name)
    if($c.idx -ge 0){ [void]$out.Add('CLOSED_INDEX|' + $c.idx) }
  } else {
    [void]$out.Add('RESULT=error')
    [void]$out.Add('ERROR|' + $errMsg)
  }
}

$txt = $out -join "`n"
[IO.File]::WriteAllText('__REMOTE_TEMP__\oc_closetab.txt', [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($txt)))
