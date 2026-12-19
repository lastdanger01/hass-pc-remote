#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
pc-remote — 遠端控制 Windows PC，Windows 端零殘留。

原理
----
Windows 的 GUI 程式必須在「使用者登入的工作階段」(console session 1) 執行才看得到。
而任何從網路/服務端進去的指令都落在 session 0。

解法：用「一次呼叫、零檔案」的排程工作技巧 ——
  1. 在 session 0 用 Register-ScheduledTask 建立一個 LogonType=Interactive 的排程工作
  2. Start-ScheduledTask → 排程帶著互動 token → 程式跑在 session 1，畫面出現
  3. 立刻 Unregister-ScheduledTask → Windows 上不留任何檔案或排程

全部用 PowerShell inline 指令完成，不上傳任何 .ps1/.bat。
唯一在 Windows 留下的是「當下正在執行的排程工作」，呼叫結束即刪除。

用法
----
  curl http://127.0.0.1:8900/open?prog=calc
  curl http://127.0.0.1:8900/close?prog=CalculatorApp.exe
  curl http://127.0.0.1:8900/run?cmd=whoami        # 跑指令（session 0，回讀輸出）
  curl http://127.0.0.1:8900/status

安全性
------
- 只綁 127.0.0.1，HA 要用要走 SSH tunnel；或改成綁 0.0.0.0 + Token。
  （用 environment 變數 PC_REMOTE_TOKEN 可啟用 token 驗證。）
"""

import base64
import hashlib
import http.server
import json
import os
import re
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
import uuid

# ★ 學業提醒（study guard）的分類模組
#   ★ 放在同目錄 → python 會自動把腳本所在目錄放進 sys.path → 直接 import。
try:
    from study_guard import (  # noqa: E402
        STATUS_NON_STUDY,
        STATUS_STUDY,
        STATUS_UNKNOWN,
        StudyGuardState,
        classify,
    )
except ImportError:  # pragma: no cover
    STATUS_STUDY = "study"
    STATUS_NON_STUDY = "non_study"
    STATUS_UNKNOWN = "unknown"

    def classify(title="", url="", extra_study="", extra_non_study=""):
        """分類模組不可用時一律回 unknown（不做任何動作）。"""
        return STATUS_UNKNOWN, ""

    class StudyGuardState:  # type: ignore[no-redef]
        """分類模組不可用時的退化實作（不提醒）。"""

        def __init__(self, path):
            self.path = path

        def should_warn(self, signature, cooldown_seconds, now=None):
            return False

        def mark_warned(self, signature, now=None):
            return None

        @property
        def last_warn_ts(self):
            return 0.0

        @property
        def last_signature(self):
            return ""

WIN_IP = os.environ.get("PC_TARGET_IP", "")
WIN_USER = os.environ.get("PC_USER", "")
WIN_PASS = os.environ.get("PC_PASS", "")
WIN_SESSION_USER = os.environ.get("PC_SESSION_USER", "") or WIN_USER
TOKEN = os.environ.get("PC_REMOTE_TOKEN", "")

# ★ 遠端通道（transport）★
#
# 兩種目標機的環境不同，通道也必須不同：
#   smb（預設，.79）：有本機管理權 → smbclient(C$) + impacket atexec 都通。
#   ssh（.238）：SMB 可登入但沒有管理 share（C$／ADMIN$ 皆 NT_STATUS_ACCESS_DENIED），
#                atexec/wmiexec 全部回 DCE RPC 0x721（端點不可用）。
#                但 OpenSSH 可用 → 改走 ssh + scp。
# 兩條通道的對外 API 完全相同，所以同一支程式可以管多台電腦。
TRANSPORT = os.environ.get("PC_TRANSPORT", "smb").lower()   # smb | ssh
SSHPASS = os.environ.get("PC_SSHPASS", "/usr/bin/sshpass")
# 遠端暫存目錄（session 1 的輸出檔都放這裡）
REMOTE_TEMP = os.environ.get("PC_REMOTE_TEMP", "") or (
    rf"C:\Users\{WIN_SESSION_USER}\AppData\Local\Temp" if WIN_SESSION_USER else "")
# 遠端 Chrome 使用者資料目錄
CHROME_UD_ENV = os.environ.get(
    "PC_CHROME_UD", f"Users/{WIN_SESSION_USER}/AppData/Local/Google/Chrome/User Data")

PY = os.environ.get("PC_PYTHON", sys.executable)
# ★ atexec 的位置要可攜：
#   .70 上原本是 /home/linuxbrew/.linuxbrew/bin/atexec.py
#   搬到 .42 的 add-on 容器後 → /usr/local/bin/atexec.py
#   → 用環境變數覆寫，不要寫死。
ATEXEC = os.environ.get("PC_ATEXEC", "/usr/local/bin/atexec.py")

# ★★★★★ 每個 daemon 實例用「獨立的本機暫存目錄」★★★★★
#   為什麼：
#     同一個 add-on 容器裡會同時跑兩個 daemon（pc1 → 8900 / pc2 → 8901）。
#     兩者若共用 /tmp/oc_state.txt、/tmp/oc_remote_write.txt 這類固定檔名
#     → 彼此覆蓋 → 狀態、暫停旗標、音量會「串台」。
#     ★ 實測症狀（2026-12-16）：
#       .79 的 /audio/status 回報 .238 正在播的曲目長度（220 秒），
#       暫停旗標寫不進遠端（另一個 daemon 正在改同一個本機暫存檔），
#       音量調整會互相蓋掉。
#     → 用 port 當實例識別碼，每個 daemon 有自己的目錄。
PC_PORT = os.environ.get("PC_REMOTE_PORT", "8900")
TMP_DIR = os.path.join(tempfile.gettempdir(), "oc_%s" % PC_PORT)
try:
    os.makedirs(TMP_DIR, exist_ok=True)
except OSError:  # noqa: BLE001
    TMP_DIR = tempfile.gettempdir()


def _tmp(name):
    """回傳「這個 daemon 實例專屬」的本機暫存檔路徑。"""
    return os.path.join(TMP_DIR, name)


def _scp_path(remote_path):
    """把 Windows 路徑轉成 scp 用的形式。

    為什麼需要：scp/sftp 走的是 POSIX 風格的路徑 → 反斜線會被當成跳脫字元，
    "C:\\Users\\x\\f.txt" 會變成 "C:Usersxf.txt" → 下載回來是空/不存在。
    必須轉成 "C:/Users/x/f.txt"。
    """
    return remote_path.replace("\\", "/")


def _ssh_args():
    """組出 ssh / scp 的引數前綴（含密碼處理）。"""
    base = ["-o", "StrictHostKeyChecking=no",
            "-o", "ConnectTimeout=15",
            "-o", "UserKnownHostsFile=/dev/null",
            "-o", "LogLevel=ERROR"]
    return base


def ssh_run(command, timeout=120):
    """走 SSH 在遠端執行指令並回傳 stdout。

    用 -EncodedCommand 送出 PowerShell（UTF-16LE base64）：
    這樣內層的引號、$、反引號都不會被 shell 拆掉。
    """
    if command.startswith("__PS__"):
        script = command[len("__PS__"):]
        enc = base64.b64encode(script.encode("utf-16-le")).decode()
        cmd = (f"powershell -NoProfile -EncodedCommand {enc}")
    else:
        cmd = command
    try:
        p = subprocess.run(
            ["sshpass", "-p", WIN_PASS, "ssh"] + _ssh_args()
            + [f"{WIN_USER}@{WIN_IP}", cmd],
            capture_output=True, timeout=timeout,
        )
        out = p.stdout.decode("utf-8", errors="replace") if p.stdout else ""
        err = p.stderr.decode("utf-8", errors="replace") if p.stderr else ""
        return out + ("\n" + err if err.strip() else "")
    except subprocess.TimeoutExpired:
        return "TIMEOUT"
    except Exception as e:  # noqa: BLE001
        return f"ERROR: {e}"


def ssh_put(local_path, remote_path, timeout=120):
    """用 scp 上傳檔案到遠端。"""
    try:
        p = subprocess.run(
            ["sshpass", "-p", WIN_PASS, "scp"] + _ssh_args()
            + [local_path,
               f"{WIN_USER}@{WIN_IP}:{_scp_path(remote_path)}"],
            capture_output=True, timeout=timeout,
        )
        return (p.stdout or b"").decode("utf-8", "replace") + \
               (p.stderr or b"").decode("utf-8", "replace")
    except subprocess.TimeoutExpired:
        return "TIMEOUT"
    except Exception as e:  # noqa: BLE001
        return f"ERROR: {e}"


def ssh_get(remote_path, local_path, timeout=180):
    """用 scp 下載遠端檔案。回傳是否成功。"""
    if os.path.exists(local_path):
        os.unlink(local_path)
    try:
        subprocess.run(
            ["sshpass", "-p", WIN_PASS, "scp"] + _ssh_args()
            + [f"{WIN_USER}@{WIN_IP}:{_scp_path(remote_path)}", local_path],
            capture_output=True, timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return False
    except Exception as e:  # noqa: BLE001
        sys.stderr.write("[pc-remote] ssh get failed: %s\n" % e)
        return False
    return os.path.exists(local_path) and os.path.getsize(local_path) > 0


def ssh_get_b64(remote_path):
    """讀回遠端「以 base64 文字寫出」的檔案，轉成 str。

    遠端 PowerShell 寫的是 base64 文字；走 SSH 取原始 bytes 再解 base64，
    避免 shell/編碼把內容弄壞。
    """
    tmp = _tmp("oc_ssh_b64.bin")
    if not ssh_get(remote_path, tmp):
        return None
    try:
        with open(tmp, "rb") as fh:
            raw = fh.read()
    except OSError:
        return None
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass
    try:
        return base64.b64decode(raw.strip()).decode("utf-8", "replace")
    except Exception:  # noqa: BLE001
        return None


def ssh_del(remote_path):
    """刪掉遠端檔案。

    ★ 為什麼不用 cmd.exe /c del：
      ssh_run 把整個指令當成一個 argv 元素送過去，
      遠端 cmd.exe 會把內層的引號再拆一次 → 路徑帶空格時就刪不掉。
      改用 PowerShell 的 Remove-Item（走 __PS__ → -EncodedCommand）。
    """
    ps = f"Remove-Item -LiteralPath '{remote_path}' -Force -ErrorAction SilentlyContinue"
    return ssh_run("__PS__" + ps)


def atexec(command, timeout=90):
    """在遠端 Windows 執行指令並回傳輸出。"""
    if TRANSPORT == "ssh":
        return ssh_run(command, timeout=timeout).strip()
    try:
        p = subprocess.run(
            # ★ 用 python 執行 atexec，不靠 shebang：
            #   shebang 路徑在不同環境不同（homebrew / alpine）→ 直接呼叫 python 最穩。
            [PY, ATEXEC, "-codec", "big5", f"{WIN_USER}:{WIN_PASS}@{WIN_IP}", command],
            capture_output=True, timeout=timeout,
        )
        # impacket 已用 -codec 內部解碼，stdout 已是 UTF-8 bytes；
        # 本機 locale 是 ASCII，text=True 會在 decode 時爆 UnicodeDecodeError → 必須手動解。
        out = p.stdout.decode("utf-8", errors="replace") if p.stdout else ""
        err = p.stderr.decode("utf-8", errors="replace") if p.stderr else ""
        noise = ("Impacket", "Creating task", "Running task", "Deleting task",
                 "Attempting to read", "Windows >= Vista", "Decoding error",
                 "map the result", "and then execute")
        lines = [l for l in (out + "\n" + err).splitlines()
                 if l.strip() and not any(n in l for n in noise)]
        return "\n".join(lines).strip()
    except subprocess.TimeoutExpired:
        return "TIMEOUT"
    except Exception as e:  # noqa: BLE001
        return f"ERROR: {e}"


# ★ cmd.exe 的命令列長度上限 = 8191 字元
_CMD_LINE_LIMIT = 8191
# ★ 留一點餘裕給 atexec 組出來的 "cmd.exe /C <cmd> > %windir%\Temp\<f> 2>&1"
_CMD_LINE_SAFE = 7600


def _ps_compressed_bootstrap(ps):
    r"""把長 PowerShell 腳本 gzip+base64 壓縮後，附一段極短的 bootstrap 解壓執行。

    ★★ 為什麼需要（實測 .79，2026-12-17）：
      impacket atexec 實際執行的是
        cmd.exe /C <command> > %windir%\Temp\<file> 2>&1
      而 cmd.exe 的命令列上限是 8191 字元 → 指令被「靜靜地」截斷 →
      排程任務沒有產生輸出檔 → 之後讀 ADMIN$\Temp\<file> 時
      impacket 丟出 STATUS_OBJECT_NAME_NOT_FOUND（0xc0000034）。
      症狀超級具迷惑性：同一支腳本「讀」正常、「寫」失敗，
      因為讀的那份剛好沒超過上限。
      （實測：SYSTEM_VOL 設定 8234 字元失敗 / 讀取 6898 字元成功）

    ★ 解法：gzip 後再 base64，長度通常掉到 1/3 左右 → 一定在門檻內。
      bootstrap 本身很短（只有解壓 + &([scriptblock]::Create(...))），
      輸出、錯誤、退出碼語意跟原腳本完全一致。
    """
    import gzip as _gzip
    import io as _io
    buf = _io.BytesIO()
    with _gzip.GzipFile(fileobj=buf, mode="wb", compresslevel=9, mtime=0) as g:
        g.write(ps.encode("utf-8"))
    b64 = base64.b64encode(buf.getvalue()).decode()
    boot = (
        "$b=[Convert]::FromBase64String('" + b64 + "');"
        "$ms=[System.IO.MemoryStream]::new($b);"
        "$gz=[System.IO.Compression.GZipStream]::new($ms,"
        "[System.IO.Compression.CompressionMode]::Decompress);"
        "$sr=[System.IO.StreamReader]::new($gz,[System.Text.Encoding]::UTF8);"
        "$s=$sr.ReadToEnd();$sr.Close();"
        "& ([scriptblock]::Create($s))"
    )
    return boot


def run_ps(ps, timeout=90):
    """執行一段 PowerShell 並回傳輸出（session 0）。

    ★ 統一用 -EncodedCommand（UTF-16LE base64）：
      - base64 只含 A-Za-z0-9+/= → 經過 cmd.exe / ssh 都完全不會被拆引號
      - 內層的單引號/雙引號/$/反引號/重導向都不需要跳脫
      ★ 舊版 smb 通道用 -Command "{...}" → 引號被 cmd.exe 拆掉 →
        症狀是「指令靜靜地沒做事」（stop flag 寫不出來就是這樣來的）。

    ★ 長度超過 cmd.exe 上限時自動改走 gzip 壓縮路徑（見 _ps_compressed_bootstrap）。
    """
    enc = base64.b64encode(ps.encode("utf-16-le")).decode()
    cmd = ("powershell -NoProfile -WindowStyle Hidden "
           f"-EncodedCommand {enc}")
    if len(cmd) > _CMD_LINE_SAFE:
        boot = _ps_compressed_bootstrap(ps)
        enc2 = base64.b64encode(boot.encode("utf-16-le")).decode()
        cmd = ("powershell -NoProfile -WindowStyle Hidden "
               f"-EncodedCommand {enc2}")
    if TRANSPORT == "ssh":
        return ssh_run(cmd, timeout=timeout).strip()
    return atexec(cmd, timeout=timeout)


def ps_quote(s):
    """把字串安全地塞進 PowerShell 單引號字串（'' 為跳脫）。"""
    return "'" + s.replace("'", "''") + "'"


# ★★★★★ session 1 的主控台閃現修正 ★★★★★
# 症狀：使用者桌面上每隔 ~30 秒閃出一次藍色「Windows PowerShell」視窗，
#       打字打到一半會被打斷（焦點被搶走）。
#
# 真因（實測 .79，2026-12-17）：
#   HA 每 30 秒輪詢一次 /chrome/state → daemon 在 session 1 用排程工作
#   啟動 powershell.exe → Windows 先配一個 conhost（主控台宿主）→
#   視窗已經被建立並顯示 → 之後才套 -WindowStyle Hidden 把它藏起來。
#   → 那「已經顯示過的瞬間」就是看到的藍色閃現。
#   證據（session 1 忙碌輪詢抓到的現場）：
#     t=8.946  CLS=ConsoleWindowClass PROC=powershell PID=8468 sess=1
#   間隔 ~34 秒 = HA 的 SCAN_INTERVAL(30s) + 快取失效 → 完全吻合。
#
# 解法：不要讓排程工作直接啟動 powershell.exe，改用 wscript.exe。
#   wscript.exe 是 GUI 子系統程式 → 本身不會配置主控台 → 沒有視窗可閃。
#   它再用 WScript.Shell.Run(..., 0, False) 啟動 powershell，
#   0 = SW_HIDE（隱藏啟動）、False = 不等待 → 從頭到尾沒有可見視窗。
#
# A/B 實測（.79，同一台機器同一段時間內）：
#   A wscript.exe 啟動器 → t=14.918 無任何 ConsoleWindowClass 紀錄 ✅
#   B 直接 powershell   → t=48.889 ConsoleWindowClass PID=22108 ❌
#   （另外 t=82.958 又抓到一次，也是 B 的時段）
#
# ★ 只改「啟動器」，不改腳本內容與執行語意：
#   - 腳本仍然跑在 session 1（/IT 不變）→ 桌面與音訊裝置照常可用
#   - 仍然 -WindowStyle Hidden（雙保險）
#   - 仍然用 -File <固定檔名>（Defender 快取不受影響）
# ★ 開關：PC_NO_CONSOLE_FLASH=0 可關閉（回到舊行為，方便二分比對）。
_NO_CONSOLE_FLASH = os.environ.get(
    "PC_NO_CONSOLE_FLASH", "1").strip().lower() not in ("0", "false", "no", "off")

# ★ wscript.exe 的絕對路徑：
#   schtasks 的 /TR 動作是在「排程工作服務」底下解析的，
#   它的 PATH 不一定包含 System32 → 用相對的 "wscript.exe" 會
#   「找不到指定的檔案」→ 遠端根本沒跑 → read failed。
#   （實測 .79：直接 Start-Process wscript.exe 正常，
#     但 schtasks /TR 用相對路徑 → 工作跑不起來）
_WSCRIPT_PATH = r"C:\Windows\System32\wscript.exe"

# VBS 啟動器內容（固定字串 → 內容雜湊固定 → Defender 只掃一次）
_VBS_LAUNCHER_BODY = (
    'Dim sh, cmd\r\n'
    'Set sh = CreateObject("WScript.Shell")\r\n'
    'cmd = "powershell.exe -NoProfile -WindowStyle Hidden '
    '-ExecutionPolicy Bypass -File ""{ps1}"""\r\n'
    'sh.Run cmd, 0, False\r\n'
)


# ★ 已上傳的啟動器檔案內容雜湊（避免重複覆寫觸發 Defender 重掃）
_LAUNCHER_UPLOADED = {}


def _write_launcher(path, body):
    """寫啟動器檔案；內容沒變就不重傳（Defender 關鍵）。

    ★ 為什麼要這個：
      覆寫遠端 .v1s → Defender 視為新寫入 → 每次都重掃 → 風扇狂轉。
      內容固定 → 只傳一次 → 之後 Defender 直接用快取。
    """
    h = hashlib.sha256(body.encode("utf-8")).hexdigest()
    if _LAUNCHER_UPLOADED.get(path) == h:
        return
    write_remote_text(path, body)
    _LAUNCHER_UPLOADED[path] = h


def _win_path(p):
    """把路徑正規化為 Windows 的反斜線形式。

    ★ 為什麼需要：
      REMOTE_TEMP 是 Windows 路徑，但 os.path.join 在 Linux 上用「/」拼接 →
      會產生 C:\\Users\\x\\AppData\\Local\\Temp/oc_tabs.ps1 这种混合斜線。
      PowerShell 的 -File 能接受混合斜線，
      但 VBS 裡的 WScript.Shell.Run 啟動器對路徑比較挑，
      實測混合斜線會讓啟動器找不到腳本 → 「read failed」。
      → 一律正規化成全反斜線（與 A/B 實測通過的形式一致）。
    """
    return p.replace("/", "\\")


def _session1_launcher(remote_ps):
    """回傳 (schtasks 的 /TR 值, 需要一併上傳的檔案清單)。

    ★ remote_ps 是遠端 .ps1 的完整路徑（Windows 反斜線形式）。
    ★ 回傳的 /TR 會被 schtasks 存進工作定義，長度限制 262 字元 → 路徑不能太長。
    """
    if not _NO_CONSOLE_FLASH:
        return '"powershell.exe -NoProfile -WindowStyle Hidden ' \
               '-ExecutionPolicy Bypass -File %s"' % _win_path(remote_ps), []
    remote_ps = _win_path(remote_ps)
    vbs_path = remote_ps.replace(".ps1", "_launch.vbs")
    body = _VBS_LAUNCHER_BODY.format(ps1=remote_ps)
    return '"%s //B //Nologo %s"' % (_WSCRIPT_PATH, vbs_path), [(vbs_path, body)]


def _session1_launcher_enc(enc):
    """run_in_session1 的啟動器（-EncodedCommand 版本）。

    與 _session1_launcher 相同思路，只是啟動的是 -EncodedCommand。
    ★ VBS 檔放在固定名稱 → 內容固定 → Defender 只掃一次。
    """
    if not _NO_CONSOLE_FLASH:
        return None, []
    vbs_path = _win_path(os.path.join(REMOTE_TEMP, "oc_enc_launch.vbs"))
    body = (
        'Dim sh, cmd\r\n'
        'Set sh = CreateObject("WScript.Shell")\r\n'
        'cmd = "powershell.exe -NoProfile -WindowStyle Hidden '
        '-ExecutionPolicy Bypass -EncodedCommand ' + enc + '"\r\n'
        'sh.Run cmd, 0, False\r\n'
    )
    return '"%s //B //Nologo %s"' % (_WSCRIPT_PATH, vbs_path), [(vbs_path, body)]


def is_safe_target(prog):
    """只允許合理的執行檔名稱/路徑，避免把任意字串塞進排程工作。"""
    if not prog or len(prog) > 260:
        return False
    allowed = set("abcdefghijklmnopqrstuvwxyz"
                  "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
                  "0123456789._-\\ :")
    return all(c in allowed for c in prog) and prog.count("\\") <= 6


def open_gui(prog, args=""):
    """在 session 1 開啟 GUI 程式；零檔案殘留。

    prog  可以是:
      - 純檔名 (e.g. calc.exe)      -> $env:SystemRoot\\System32\\<prog>
      - 完整路徑 (e.g. C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe)
    args  額外引數（可空）
    """
    task = "OpenClawTmp"
    if "\\" in prog:
        exe = prog
    else:
        # 自行展開 System32 路徑：New-ScheduledTaskAction -Execute '...'
        # 的參數是單引號字串，PowerShell 不會展開 $env:SystemRoot，
        # 會把 "$env:SystemRoot\System32\calc.exe" 當成字面值存進排程工作。
        system_root = os.environ.get("SYSTEMROOT", r"C:\Windows")
        exe = system_root + "\\System32\\" + prog
    # PowerShell 內用單引號字串，避免路徑中的空格與引號破壞指令
    arg_clause = ""
    if args:
        arg_clause = " -Argument " + ps_quote(args)
    # 注意：$ErrorActionPreference 必須帶 $，否則 PowerShell 會把它當成指令名而報錯。
    # 輸出用 sentinel 前綴，避免被 PowerShell 的錯誤訊息污染解析。
    ps = (
        f"$ErrorActionPreference='SilentlyContinue';"
        f"try{{Unregister-ScheduledTask -TaskName {task} -Confirm:$false -ErrorAction SilentlyContinue}}catch{{}};"
        f"try{{"
        f"$a=New-ScheduledTaskAction -Execute {ps_quote(exe)}{arg_clause};"
        f"$t=New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(5);"
        f"$p=New-ScheduledTaskPrincipal -UserId {WIN_SESSION_USER} "
        f"-LogonType Interactive -RunLevel Highest;"
        f"Register-ScheduledTask -TaskName {task} -Action $a -Trigger $t -Principal $p -Force -ErrorAction Stop|Out-Null;"
        f"Start-ScheduledTask -TaskName {task} -ErrorAction Stop;"
        f"Start-Sleep -Seconds 3;"
        f"Write-Output ('OC_LAST=' + (Get-ScheduledTaskInfo -TaskName {task}).LastTaskResult);"
        f"}}catch{{Write-Output ('OC_ERR=' + $_.Exception.Message)}}finally{{"
        f"schtasks.exe /Delete /TN {task} /F | Out-Null;"
        f"}}"
    )
    return run_ps(ps)


def parse_result(raw):
    """從 atexec 輸出裡抓 OC_LAST / OC_ERR sentinel。"""
    last, err = None, None
    for line in (raw or "").splitlines():
        if line.startswith("OC_LAST="):
            last = line.split("=", 1)[1].strip()
        elif line.startswith("OC_ERR="):
            err = line.split("=", 1)[1].strip()
    return last, err


def close_gui(prog):
    """關掉指定行程（預設 CalculatorApp.exe）。"""
    return atexec(f'cmd.exe /c taskkill /f /im {prog}')


# ★ Chrome 執行檔路徑（開新分頁用）★
CHROME_EXE = os.environ.get(
    "PC_CHROME_EXE",
    r"C:\Program Files\Google\Chrome\Application\chrome.exe")


def build_search_url(query, engine="google"):
    """把搜尋字詞組成搜尋結果網址。

    ★ 為什麼要支援多個引擎：
      使用者要看琅琊榜 → 在 YouTube 搜尋比在 Google 搜尋有用得多。
      實測 YouTube 搜尋會把「琅琊榜」自動改寫成「琉珀榜」（另一齣劇），
      那是 YouTube 自己的搜尋糾錯，不是本程式造成的。
    """
    q = (query or "").strip()
    if not q:
        return ""
    enc = urllib.parse.quote(q)
    engine = (engine or "google").strip().lower()
    if engine == "youtube":
        return "https://www.youtube.com/results?search_query=" + enc
    if engine == "bing":
        return "https://www.bing.com/search?q=" + enc
    if engine == "duckduckgo":
        return "https://duckduckgo.com/?q=" + enc
    if engine == "tw":
        return "https://www.google.com.tw/search?q=" + enc
    return "https://www.google.com/search?q=" + enc


def is_safe_url(url):
    """只允許 http/https 網址（避免把任意字串當網址執行）。"""
    if not url or len(url) > 2000:
        return False
    try:
        p = urllib.parse.urlparse(url)
    except ValueError:
        return False
    return p.scheme in ("http", "https") and bool(p.netloc)


def open_chrome_tab(url):
    """在遠端 Chrome 開一個新分頁（既有分頁不動）。

    ★ 做法：直接跑 chrome.exe <url>。
      Chrome 收到 URL 參數時，若該網址已開過 → 會切換到既有分頁；
      否則開新分頁（在目前視窗）。
    ★ 不用 UI Automation 點「新分頁」按鈕 → 不會搶焦點、不干扰使用者。

    回傳 (ok, message, info)。
    """
    if not is_safe_url(url):
        return False, "unsafe url", {}
    r = open_gui(CHROME_EXE, args=url)
    last, err = parse_result(r)
    if last == "0":
        return True, "opened: %s" % url, {"last": last}
    if err:
        return False, "open failed: %s" % err, {"last": last}
    return False, "open failed: %s" % (r or ""), {"last": last}


# ---------------------------------------------------------------------------
#  在 session 1 執行 PowerShell（UIA / 截圖需要看到使用者桌面）
# ---------------------------------------------------------------------------

SESSION1_OUT = os.path.join(REMOTE_TEMP, "oc_out.txt")
SESSION1_TABS = os.path.join(REMOTE_TEMP, "oc_tabs.txt")
SESSION1_CLOSE_TAB = os.path.join(REMOTE_TEMP, "oc_closetab.txt")
SESSION1_SHOT = os.path.join(REMOTE_TEMP, "oc_shot.png")
SESSION1_LOG = os.path.join(REMOTE_TEMP, "oc_win.txt")

_HERE = os.path.dirname(os.path.abspath(__file__))
PS_ANNOTATED_SHOT = os.path.join(_HERE, "ps_annotated_shot.ps1")
PS_TABS = os.path.join(_HERE, "ps_tabs.ps1")
PS_CLOSE_TAB = os.path.join(_HERE, "ps_close_tab.ps1")


def load_ps(path):
    """讀 .ps1 並把暫存路徑佔位符換成目標機的 REMOTE_TEMP。

    ★ 為什麼要換：
      .ps1 裡的輸出路徑原本寫死成某個登入使用者的路徑，
      但每台目標機的登入使用者不同 → 檔案會寫到不存在的目錄，
      呼叫端永遠等不到檔案（症狀是「排程任務回 0 但沒有輸出」）。
      與其改 .ps1 檔，不如在載入時依目標機的使用者替換掉。
    """
    with open(path, encoding="utf-8") as fh:
        txt = fh.read()
    return txt.replace("__REMOTE_TEMP__", REMOTE_TEMP)
# 截圖開關：檔案存在 → 截圖端點改回靜態佔位圖，完全不碰遠端 Windows
# ★ 截圖開關檔必須 per-instance ★
# 兩台電腦各跑一個 pc-remote 實例時，如果共用同一個開關檔，
# 關掉 A 的截圖會連 B 的截圖也關掉（而且 systemd 服務用同一個程式檔，
# 只有環境變數不同 → 開關檔必須跟著環境變數走）。
SCREENSHOT_OFF_FILE = os.environ.get(
    "PC_SCREENSHOT_OFF_FILE", os.path.join(_HERE, "pc_screenshot_off"))

# ★ 遠端操作一定要序列化 ★
#
# 服務是 ThreadingMixIn（多執行緒），但遠端這邊所有操作共用：
#   - 同一個排程工作名 OpenClawTmp
#   - 同一個遠端暫存檔 oc_run.ps1 / oc_shot.png / oc_win.txt
# 兩個請求同時進來會互相踩：
#   A 把 oc_run.ps1 刪了 → B 的排程工作找不到腳本 → B 沒有輸出檔
#   A 的 oc_shot.png 被 B 刪掉 → A 取不到圖
# 症狀是隨機的 500 "fetch failed" / "NT_STATUS_OBJECT_NAME_NOT_FOUND"，
# 單獨測永遠正常，非常難查。
#
# 解法：全域鎖把「遠端執行 + 取回檔案」整段序列化。
# 每次呼叫的耗時約 4 秒，序列化的代價可接受（HA 相機本來就是單一使用者）。
_REMOTE_LOCK = threading.Lock()


def run_in_session1(ps_script, wait=10, wait_for_file=None):
    """在 console session 1 執行一段 PowerShell（-EncodedCommand，避免所有引號地雷）。

    輸出不從 stdout 拿（排程工作的 stdout 不會回到呼叫端），
    而是由腳本自行寫檔，再由呼叫端讀回。

    wait_for_file: 給定遠端檔案路徑時，改成「輪詢檔案出現」而不是固定
    Start-Sleep。HA 的 generic camera 只有 10 秒抓圖逾時
    （GET_IMAGE_TIMEOUT = 10），固定 sleep 10s 會直接超時。
    """
    task = "OpenClawTmp"
    # -EncodedCommand 要 UTF-16LE base64；如此一來腳本內可以自由使用
    # 雙引號、$、反引號，完全不用跟 cmd/PowerShell 的引號規則打架。
    enc = base64.b64encode(ps_script.encode("utf-16-le")).decode()
    if wait_for_file:
        # session 0 這邊輪詢檔案是否出現（500ms 一次），一出現就往下走
        poll = (
            f"$i=0; while($i -lt {int(wait * 2)}) {{"
            f"if(Test-Path {ps_quote(wait_for_file)}){{break}};"
            f"Start-Sleep -Milliseconds 500; $i++ }};"
        )
    else:
        poll = f"Start-Sleep -Seconds {wait};"
    # ★★ 用 schtasks.exe 取代 Register-ScheduledTask（省 ~9 秒，見 _schtasks_create）
    arg2 = ("-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass "
            f"-EncodedCommand {enc}")
    # ★ 主控台閃現修正：改用 wscript.exe 啟動（GUI 子系統 → 不建主控台）
    tr_value, extra_files = _session1_launcher_enc(enc)
    for path, body in extra_files:
        _write_launcher(path, body)
    ps = (
        f"$ErrorActionPreference='SilentlyContinue';"
        f"schtasks.exe /Delete /TN {task} /F | Out-Null;"
        f"try{{"
        f"{_schtasks_create(task, arg2, tr_value=tr_value)}"
        f"schtasks.exe /Run /TN {task} | Out-Null;"
        f"{poll}"
        f"Write-Output ('OC_LAST=' + (Get-ScheduledTaskInfo -TaskName {task}).LastTaskResult);"
        f"}}catch{{Write-Output ('OC_ERR=' + $_.Exception.Message)}}finally{{"
        f"schtasks.exe /Delete /TN {task} /F | Out-Null;"
        f"}}"
    )
    return run_ps(ps)


def _schtasks_create(task, arg, user=None, tr_value=None):
    """產生 schtasks.exe 建立指令（取代慢吞吞的 Register-ScheduledTask）。

    ★★ 為什麼改用 schtasks.exe（實測 .79，2026-12-15）：
      Register-ScheduledTask 走 WMI → 建立+啟動整段要 12.6 秒。
      schtasks.exe 直接呼叫 Task Scheduler COM → 整段只要 3.56 秒
      （建立 76ms + 啟動 105ms + 目標檔案出現 324ms）。
      → 每次遠端操作省下約 9 秒。這是「按了沒反應」的頭號元兇。

      ★ 參數意義：
        /SC ONCE /ST <hh:mm>  只觸發一次的時間型觸發（我們立刻手動 /Run）
        /RU <user> /IT       以該使用者身分、在其互動式 session 執行
                             （★ /IT 是重點：沒有它就不會在 console session 1，
                               拿不到桌面與音訊裝置）
        /RL HIGHEST          以最高權限執行
        /F                   覆寫已存在的同名工作
    """
    user = user or WIN_SESSION_USER
    # ★ /TR 的值必須整包用引號包起來，否則 cmd.exe 會把參數拆開
    #   → 會出現「錯誤: 系統找不到指定的檔案。」（找不到 powershell.exe）
    # ★ tr_value：呼叫端已決定啟動器（wscript.exe 或 powershell.exe）時直接傳入。
    tr = tr_value or ('"powershell.exe %s"' % arg)
    # ★★ /ST 的時間值必須在同一次呼叫裡算出來並帶進去：
    #   原本這裡只算出 $st 變數卻沒放進回傳字串 → 遠端收到空的 /ST
    #   → schtasks 建立失敗 → 排程工作從來沒跑 → 讀不到檔案 → "read failed"
    #   （踩過了，別改回去）
    #   用 +5 分鐘而不是 +1 分鐘：跨整點時 /ST 必須仍在未來。
    st = "(Get-Date).AddMinutes(5).ToString('HH:mm')"
    # ★★★ 一定要帶 /SD 遠期日期（2026-12-17 實測 .79 的真兇）★★★
    #   沒有 /SD 時，`schtasks /Create /SC ONCE /ST <現在+5分>`
    #   會把那個時間當成「真的會到點觸發」→ 5 分鐘後排程工作自己再跑一次。
    #   實測（.79 播放時）：
    #     18:04:57 建立 OpenClawPlay_844599c51166（trigger=18:09:00）
    #     18:09:09 它自己觸發 → 又起一個 powershell 播放器行程
    #              → 又多一個 conhost.exe → session 1 前景被搶、桌面閃爍
    #   keep_running=True 的播放器特別慘：任務不會被清掉 → 每次播放都留一個
    #   「5 分鐘後會自己再跳一次」的定時炸彈 → 音訊重疊播放 + 週期性搶焦點。
    #   → 用 /SD 2099/01/01 讓觸發點遠到不可能到達；
    #     我們永遠靠 `schtasks /Run` 手動觸發 → 行為完全不變，
    #     實測過 OCTestNoAuto：建立成功、手動 /Run 照跑（FIRED 有輸出）、
    #     但不會自己觸發。
    #   ★ 格式必須是 yyyy/mm/dd（schtasks 的 locale 格式）。
    return (
        f"$st={st};"
        # ★★★ 一定要帶 /RP <密碼>（2026-12-16 實測）★★★
        #   不帶密碼時 schtasks 建立出來的是 LogonType=Interactive 的任務，
        #   這種任務沒有憑證可用 → /Run 會回「成功」但工作從來不執行
        #   → LastTaskResult=267011 (0x41303 = 尚未執行) → 播放器秒退、沒聲音。
        #   帶上 /RP → LogonType=InteractiveOrPassword → 真的會跑。
        #   A/B 實測（.238）：
        #     /IT 不帶 /RP → LastTaskResult=267011、marker 不存在
        #     /IT 帶  /RP → LastTaskResult=0、marker 存在 ✅
        #   ★ 密碼用 WIN_PASS（遠端帳號的密碼），不是本機的。
        f"schtasks.exe /Create /TN {task} /TR {tr} /SC ONCE /SD 2099/01/01 /ST $st "
        f"/RU {user} /RP {ps_quote(WIN_PASS)} /RL HIGHEST /IT /F | Out-Null;"
    )


def run_in_session1_file(ps_script, wait=10, wait_for_file=None,
                         name_prefix="oc_run_", uniq=None,
                         keep_running=False, task_prefix="OpenClawTmp_",
                         stable_name=None):
    """在 console session 1 執行一段長 PowerShell，腳本改用檔案傳遞。

    為什麼不用 -EncodedCommand：
    Windows 命令列長度上限 8191 字元。-EncodedCommand 會把整段腳本
    base64（UTF-16LE）膨脹約 2.67 倍，長腳本一不小心就爆掉
    （指令被截斷 → PowerShell 解析階段就死 → 連 PNG 都沒產生，
    錯誤訊息還不會回來，非常難查）。

    解法：先用 smbclient 把 .ps1 傳到遠端暫存目錄，
    排程工作的引數只剩短短一段 -File 路徑，命令列永遠不會超限。
    呼叫結束後刪掉遠端 .ps1，保持零殘留。

    檔名與排程工作名都帶唯一 token：即使將來沒有全域鎖，
    兩個併發呼叫也不會互相覆蓋。
    """
    # ★ stable_name：重用同一個遠端檔名與排程工作名。
    #   為什麼要重用（實測 .79 風扇狂轉的真因）：
    #     Windows Defender 會對「新出現的檔案」做即時掃描。
    #     每次呼叫都產生新的 oc_run_<uuid>.ps1 → Defender 每次都要重掃 →
    #     MsMpEng 冲到 37% → 風扇狂轉。
    #     實測（.79）：閒置時 MsMpEng 2.1% 單核，
    #     密集觸發 3 次掃描 → 8.7% 單核（4 倍）。
    #   → 固定檔名 → Defender 掃過一次就快取 → 負載大降。
    #   （同一時間只會有一個呼叫：呼叫端有 _REMOTE_LOCK）
    if stable_name:
        uniq = "stable"
        task = task_prefix + stable_name
        remote_ps = os.path.join(REMOTE_TEMP, "%s.ps1" % stable_name)
        local_ps = _tmp("%s.ps1" % stable_name)
    else:
        uniq = uniq or uuid.uuid4().hex[:12]
        task = task_prefix + uniq
        remote_ps = os.path.join(REMOTE_TEMP, "%s%s.ps1" % (name_prefix, uniq))
        local_ps = _tmp("%s%s.ps1" % (name_prefix, uniq))
    # utf-8-sig：Windows PowerShell 5.1 沒有 BOM 會把 .ps1 當 ANSI 解讀
    with open(local_ps, "w", encoding="utf-8-sig") as fh:
        fh.write(ps_script)
    # ★★ 內容沒變就不要重傳（Defender 的關鍵）
    #   實測 .79：即使檔名固定，每次覆寫遠端 .ps1 仍會觸發 Defender 寫入掃描
    #   → MsMpEng 密集觸發時仍衝到 8.7% 單核。
    #   → 腳本內容是固定的（PS_TABS 不變）→ 用 hash 快取，
    #     內容相同就完全跳過上傳 → Defender 完全不會被喚醒。
    content_hash = hashlib.sha256(ps_script.encode("utf-8")).hexdigest()
    if stable_name and _STABLE_UPLOADED.get(stable_name) == content_hash:
        # 已上傳過且內容相同 → 跳過上傳，直接跑
        pass
    else:
      _upload_local(local_ps, remote_ps)
      if stable_name:
          _STABLE_UPLOADED[stable_name] = content_hash
    return _run_scheduled(ps_script, remote_ps, task, wait, wait_for_file,
                          keep_running=keep_running, stable_name=stable_name)


def _upload_local(local_ps, remote_ps):
    """把本機腳本傳到遠端暫存目錄。"""
    # 上傳（檔名必須跟排程工作的 -File 路徑一致，否則腳本找不到 → OC_LAST=4294770688）
    if TRANSPORT == "ssh":
        # ssh 通道沒有管理 share → 用 scp 傳到使用者的 home 底下的完整路徑
        upout = ssh_put(local_ps, remote_ps.replace("\\", "/"), timeout=90)
        if "ERROR" in (upout or "") or "Permission denied" in (upout or ""):
            return "OC_ERR=upload failed: " + (upout or "").strip()
    else:
        remote_rel = remote_ps.replace("\\", "/")[2:]   # 去掉 C: 前綴
        up = subprocess.run(
            ["smbclient", f"//{WIN_IP}/C$", "-U", f"{WIN_USER}%{WIN_PASS}",
             "-c", f'put "{local_ps}" "{remote_rel}"'],
            capture_output=True, timeout=60)
        upout = (up.stdout or b"").decode("utf-8", "replace")
        if "NT_STATUS" in upout or "Error" in upout:
            return "OC_ERR=upload failed: " + upout.strip()
    return None


def write_remote_text(remote_path, text):
    """把文字寫到遠端檔案（smb 通道走 smbclient put，ssh 通道走 scp）。

    ★★ 為什麼不用 atexec + Set-Content（實測 .79，2026-12-15）：
      atexec 的地板成本約 3.55 秒（建立 service -> 執行 -> 收輸出 -> 關閉）。
      但實測「寫兩個小檔」要 5.57 秒 -> 多出來的 2 秒是
      Set-Content 寫進使用者 Temp 目錄觸發 Windows Defender 即時掃描造成的。
      ★ smbclient put 走同一個管理 share（C$），不會觸發 Defender -> 只要 0.05 秒。

    ★ 這個差異直接決定「停止」按鈕的體感：
      audio_stop 裡寫 stop flag 是第一個動作，慢 2 秒使用者就在等。
    """
    local = _tmp("oc_remote_write.txt")
    try:
        with open(local, "w", encoding="ascii", errors="replace") as fh:
            fh.write(text)
        if TRANSPORT == "ssh":
            out = ssh_put(local, remote_path.replace(chr(92), "/"), timeout=90)
            if "ERROR" in (out or "") or "Permission denied" in (out or ""):
                return False
            return True
        rp = remote_path.replace(chr(92), "/")
        if len(rp) > 1 and rp[1] == ":":
            rp = rp[2:]
        rp = rp.lstrip("/")
        up = subprocess.run(
            ["smbclient", f"//{WIN_IP}/C$", "-U", f"{WIN_USER}%{WIN_PASS}",
             "-c", f'put "{local}" "{rp}"'],
            capture_output=True, timeout=60)
        upout = (up.stdout or b"").decode("utf-8", "replace")
        if "NT_STATUS" in upout or "Error" in upout:
            return False
        return True
    except OSError:
        return False
    finally:
        try:
            os.unlink(local)
        except OSError:
            pass


def _run_scheduled(ps_script, remote_ps, task, wait, wait_for_file,
                   keep_running=False, stable_name=None):
    """在 session 1 用排程工作執行遠端腳本。"""
    if wait_for_file:
        # ★ poll 間隔 500ms → 100ms：
        #   檔案通常在 300ms 內就出現（實測），
        #   500ms 的間隔會平均多等 ~250ms。
        poll = (
            f"$i=0; while($i -lt {int(wait * 20)}) {{"
            f"if(Test-Path {ps_quote(wait_for_file)}){{break}};"
            f"Start-Sleep -Milliseconds 100; $i++ }};"
        )
    else:
        poll = f"Start-Sleep -Seconds {wait};"
    arg = ("-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass "
           f"-File {remote_ps}")
    # ★★ 主控台閃現修正（2026-12-17）：
    #   排程工作不直接啟動 powershell.exe，改由 wscript.exe（GUI 子系統）啟動
    #   → 從頭到尾不會建立可見主控台 → 使用者桌面不再每 30 秒閃一次藍窗。
    #   詳細原因與 A/B 實測見 _session1_launcher 的說明。
    tr_value, extra_files = _session1_launcher(remote_ps)
    for path, body in extra_files:
        _write_launcher(path, body)
    # ★ keep_running=True（音訊播放器用）：
    #   不要在 finally 裡 Unregister-ScheduledTask ——
    #   取消註冊一個「正在執行」的排程工作會直接殺掉它 → 播放器秒退 → 沒聲音。
    #   也不要刪掉遠端 .ps1（腳本還在跑，刪了雖然不影響但會留殘檔）。
    #   → 播放結束後由 audio_stop / _remote_kill_playback 收尾。
    # ★ stable_name 時不刪遠端 .ps1：
    #   刪掉 → 每次都要重新建立 → Defender 每次都當新檔掃 → 風扇狂轉。
    #   保留 → Defender 掃過一次就有快取 → 負載大降。
    #   （這是 .70 端唯一會長期留在遠端的檔案，且內容固定不變。）
    keep_ps = keep_running or bool(stable_name)
    # ★ 清理也用 schtasks.exe /Delete：
    #   Unregister-ScheduledTask 走 WMI，實測比 schtasks /Delete 慢一個數量級。
    #   → 每趟遠端操作能再省 0.5–1 秒。
    cleanup = ("" if keep_ps else
               f"schtasks.exe /Delete /TN {task} /F | Out-Null;"
               f"try{{Remove-Item -LiteralPath \"{remote_ps}\" "
               f"-Force -ErrorAction SilentlyContinue}}catch{{}}")
    if stable_name:
        # 排程工作仍要刪（它本身不佔 CPU），只是不刪 .ps1
        cleanup = f"schtasks.exe /Delete /TN {task} /F | Out-Null;"
    # ★ 啟動器 .vbs 也要一起清（否則每次非 stable 呼叫都留下一個孤兒檔）：
    #   stable_name 的啟動器要保留（Defender 快取）→ 不刪。
    if extra_files and not stable_name and not keep_running:
        for path, _body in extra_files:
            cleanup += (f"try{{Remove-Item -LiteralPath "
                        f"\"{path}\" -Force -ErrorAction SilentlyContinue}}catch{{}}")
        _LAUNCHER_UPLOADED.pop(path, None)
    # ★★ 用 schtasks.exe 取代 Register-ScheduledTask（省 ~9 秒，見 _schtasks_create）
    ps = (
        f"$ErrorActionPreference='SilentlyContinue';"
        f"schtasks.exe /Delete /TN {task} /F | Out-Null;"
        f"try{{"
        f"{_schtasks_create(task, arg, tr_value=tr_value)}"
        f"schtasks.exe /Run /TN {task} | Out-Null;"
        f"{poll}"
        f"Write-Output ('OC_LAST=' + (Get-ScheduledTaskInfo -TaskName {task}).LastTaskResult);"
        f"}}catch{{Write-Output ('OC_ERR=' + $_.Exception.Message)}}finally{{"
        f"{cleanup}"
        f"}}"
    )
    return run_ps(ps)


def read_remote_b64(path):
    """讀遠端檔案（內容為 base64 文字）並解碼成 str。"""
    if TRANSPORT == "ssh":
        return ssh_get_b64(path)
    raw = atexec(f'cmd.exe /c type "{path}"')
    if not raw or raw.startswith("ERROR") or raw == "TIMEOUT":
        return None
    try:
        return base64.b64decode(raw.strip()).decode("utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        return None


def del_remote(path):
    """刪掉遠端檔案。

    ★ 為什麼不用 cmd.exe /c del：
      1) ssh 通道：ssh_run 把整個指令當成一個 argv 元素送過去，
         遠端 cmd.exe 會把內層的引號再拆一次 → 路徑帶空格時就刪不掉。
      2) smb 通道：atexec 走 cmd.exe，'>' / '"' 同樣會被吃掉
         → 實測刪不掉的檔案會留在遠端。
      ★ 同一個坑讓 stop flag 刪不掉 → 播放器一開場就看到 flag → 立刻結束
        → 表現成「按了沒聲音、行程秒退」。
      → 統一用 run_ps（-EncodedCommand，base64 不含引號）跑 Remove-Item。
    """
    if TRANSPORT == "ssh":
        return ssh_del(path)
    # ★★ smb 通道改用 smbclient del（2026-12-15）：
    #   原本走 run_ps → 又是一趟 atexec RPC → 固定 +3.55 秒。
    #   audio_stop 裡的 del_remote(sf) 就是這樣白白多花 3.5 秒。
    #   smbclient 本身就能刪檔（同一個管理 share）→ 只要 0.05 秒。
    #   ★ 註：檔案正在被播放程式讀取時，smb del 仍能成功
    #     （Windows 允許刪除已開啟但可共享讀取的文件）。
    rp = path.replace(chr(92), "/")
    if len(rp) > 1 and rp[1] == ":":
        rp = rp[2:]
    rp = rp.lstrip("/")
    try:
        subprocess.run(
            ["smbclient", f"//{WIN_IP}/C$", "-U", f"{WIN_USER}%{WIN_PASS}",
             "-c", f'del "{rp}"'],
            capture_output=True, timeout=60)
        return True
    except (subprocess.SubprocessError, OSError):
        # smb 失敗 → 退回原本的 PowerShell 路徑（保證功能正確）
        return run_ps(
            f"Remove-Item -LiteralPath \"{path}\" -Force "
            f"-ErrorAction SilentlyContinue")


def fetch_remote_file(remote_path, local_path, delete_after=False):
    """抓遠端二進位檔（截圖用；base64 走 stdout 會太大）。

    注意：smbclient 的 -m 是 client max protocol，不是 timeout；
    給非法的數值會被忽略並印 WARNING，所以不要加 -m。
    路徑必須相對 C$ 根目錄（去掉磁碟機代號與開頭反斜線）。

    delete_after=True 時順便刪掉遠端檔。
    刪除走 smbclient 而非 atexec：atexec 每次約 3.8 秒，
    而 HA 的 generic camera 抓圖逾時只有 10 秒，浪費不起。
    """
    if TRANSPORT == "ssh":
        ok = ssh_get(remote_path, local_path)
        if ok and delete_after:
            ssh_del(remote_path)
        return ok
    rp = remote_path.replace("\\", "/")
    if len(rp) > 1 and rp[1] == ":":      # C:/Users/... -> Users/...
        rp = rp[2:]
    rp = rp.lstrip("/")
    local_dir = os.path.dirname(local_path)
    if local_dir and not os.path.isdir(local_dir):
        os.makedirs(local_dir, exist_ok=True)
    script = f'get "{rp}" "{local_path}"'
    if delete_after:
        script += f'; del "{rp}"'
    cmd = ["smbclient", f"//{WIN_IP}/C$", "-U", f"{WIN_USER}%{WIN_PASS}",
           "-c", script]
    p = subprocess.run(cmd, capture_output=True, timeout=120)
    out = (p.stdout or b"").decode("utf-8", errors="replace")
    if "NT_STATUS" in out or "Error" in out:
        sys.stderr.write("[pc-remote] smb get failed: " + out.strip() + "\n")
    return os.path.exists(local_path) and os.path.getsize(local_path) > 0


def write_session1_file(ps_body_writer, wait=12, wait_for_file=None,
                        stable_name=None):
    """在 session 1 跑一段 PS（由呼叫端給出寫檔邏輯），回傳結果字串。

    ★ stable_name：重用同一個遠端 .ps1 檔名。
      為什麼要重用（實測 .79 風扇狂轉的真因）：
      Windows Defender 對「新出現的檔案」做即時掃描 →
      每次呼叫都產生新檔 → Defender 每次重掃 → MsMpEng 衝到 37% → 風扇狂轉。
      固定檔名 → 掃過一次就有快取。
    """
    ps_script = (
        "$ErrorActionPreference='SilentlyContinue';"
        "Add-Type -AssemblyName UIAutomationClient;"
        "Add-Type -AssemblyName UIAutomationTypes;"
        + ps_body_writer
    )
    r = run_in_session1_file(ps_script, wait=wait, wait_for_file=wait_for_file,
                             stable_name=stable_name)
    last, err = parse_result(r)
    if err:
        return None, err
    return last, None


def screenshot_enabled():
    """截圖是否啟用。

    使用者要求「不要一直截圖」時，在這裡關掉：
    開關檔案存在 → 截圖端點回傳一張靜態佔位圖，完全不碰遠端 Windows。

    為什麼在 .70 端關而不是去 HA 停掉 polling：
    - HA 的 generic camera 每 10 秒輪詢一次，改 HA 設定要動 .storage / 重啟 HA
      （而 HA token 目前也失效），代價大且有風險。
    - .70 端改一下就好，不碰 HA、不重啟任何服務、不影響使用者的環境。
    - 佔位圖讓 HA 的卡片不會變成紅色錯誤，仍是正常圖片。

    開關檔案：tools/pc_screenshot_off
    """
    return not os.path.exists(SCREENSHOT_OFF_FILE)


def _placeholder_png_fallback(width: int = 960, height: int = 540,
                              rgb: tuple = (58, 62, 70)):
    """不靠 PIL 產生一張佔位 PNG（純 zlib + struct），並畫出簡單的方塊圖案。

    ★ 為什麼需要 fallback：
      add-on 的 base image（alpine3.21 + python）不一定有 PIL。
      沒有 PIL 時若直接回 503 → HA 的 generic camera 抓不到圖
      → 儀表板卡片變成整張黑畫面。
      ★ 這裡用「中灰底 + 淺色方格」而不是純黑：
      使用者一眼就能看出「這是佔位圖，不是真的黑畫面」。

    ★ 顏色刻意不用 (0,0,0)：純黑跟「截圖失敗」長得一模一樣，會誤導。
    """
    import struct
    import zlib

    # 中灰底 + 四個淺色方塊（做出「畫面被遮住」的視覺提示）
    bg = bytes(rgb)
    block = bytes((150, 152, 158))
    raw = bytearray()
    for y in range(height):
        row = bytearray(b"\x00")
        for x in range(width):
            in_block = (120 < x < 360 or 600 < x < 840) and (240 < y < 300)
            row += block if in_block else bg
        raw += row

    def chunk(tag: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + tag + data
                + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", ihdr)
            + chunk(b"IDAT", zlib.compress(bytes(raw), 6))
            + chunk(b"IEND", b""))


# ★ 容器裡可用的中文字型（有的話就能畫中文，沒有就畫英文）
_CJK_FONT_CANDIDATES = (
    # ★ Alpine 的 font-wqy-zenhei 實際路徑是 /usr/share/fonts/wqy-zenhei/（沒有 truetype 層）
    "/usr/share/fonts/wqy-zenhei/wqy-zenhei.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc",
)


def _placeholder_png():
    """產生一張「截圖已停用」的佔位圖（PNG bytes）。

    ★ 三層保險，確保回的一定是合法 PNG（不會變黑畫面）：
      1. PIL + 中文字型 → 畫中文說明
      2. PIL + 內建點陣字型 → 畫英文說明（容器常見情況）
      3. 純 python（無 PIL）→ 中灰底 + 方塊圖案
    """
    path = _tmp("pc_shot_placeholder.png")
    if not os.path.exists(path):
        try:
            from PIL import Image, ImageDraw, ImageFont
            im = Image.new("RGB", (1920, 1080), (28, 30, 34))
            dr = ImageDraw.Draw(im)

            drawn = False
            fp = next((p for p in _CJK_FONT_CANDIDATES
                        if os.path.exists(p)), None)
            if fp:
                try:
                    big = ImageFont.truetype(fp, 56)
                    small = ImageFont.truetype(fp, 32)
                    dr.text((760, 480), "Windows 桌面截圖已關閉",
                            fill=(198, 200, 205), font=big)
                    dr.text((700, 570), "（pc-remote 截圖開關：off）",
                            fill=(140, 142, 148), font=small)
                    drawn = True
                except Exception:  # noqa: BLE001
                    drawn = False

            if not drawn:
                # 沒有中文字型（或載入失敗）→ 用英文，內建點陣字型也能畫
                try:
                    big = ImageFont.load_default(size=56)
                    small = ImageFont.load_default(size=30)
                except TypeError:
                    big = small = ImageFont.load_default()
                dr.text((640, 490), "Windows screenshot is OFF",
                        fill=(198, 200, 205), font=big)
                dr.text((760, 570), "pc-remote screenshot switch: off",
                        fill=(140, 142, 148), font=small)

            im.save(path)
        except Exception:  # noqa: BLE001
            # 沒有 PIL → 純 python 產生佔位圖
            try:
                with open(path, "wb") as fh:
                    fh.write(_placeholder_png_fallback())
            except OSError:
                return None
    if not os.path.exists(path):
        return None
    with open(path, "rb") as fh:
        return fh.read()
def chrome_screenshot():
    """在 session 1 擷取桌面畫面，回傳本地檔案路徑。

    為什麼一定要 session 1：session 0 沒有顯示裝置，
    CopyFromScreen 會得到全黑畫面。

    為什麼要 poll 而不是固定 sleep：HA 的 generic camera 抓圖逾時只有
    10 秒（GET_IMAGE_TIMEOUT = 10，寫死在 HA 原始碼裡，無法從 YAML 改）。
    固定 Start-Sleep 10 會剛好超時 → 必須「檔案一出現就回」。

    為什麼不在呼叫端先刪舊檔：atexec 每次約 3.8 秒，刪舊檔+刪新檔
    會多花 7.6 秒，總時間爆掉 10 秒上限。
    改成：舊檔由 session 1 的 PowerShell 腳本自己先刪，
    遠端檔取回後用 smbclient 順便刪（0.05 秒）。

    ★ 為什麼需要 TTL 快取（重要）：
    HA 的 generic camera 在儀表板 picture-entity 卡片開著時，
    會以 frame_interval = 1/framerate = 0.5 秒的間隔向 camera_proxy 要圖
    → 每次都會打到这里 → 沒有快取的話就是「每 0.5 秒跑一次 3.6 秒的遠端截圖」，
    遠端 Windows 會被排程工作洗版。
    快取讓 TTL 內的重複請求直接回同一張圖，遠端執行頻率降到約每 TTL 一次。
    """
    if not screenshot_enabled():
        return None, "screenshot disabled"

    # TTL 快取：直接回上一張圖
    now = time.time()
    cached = _SHOT_CACHE.get("path")
    if (cached and os.path.exists(cached)
            and now - _SHOT_CACHE["ts"] < SHOT_TTL):
        return cached, None

    body = (
        # 先刪掉舊檔，否則 poll 會誤判成「已完成」而拿到舊畫面
        "if(Test-Path '" + SESSION1_SHOT + "'){Remove-Item '" + SESSION1_SHOT
        + "' -Force -ErrorAction SilentlyContinue};"
        "Add-Type -AssemblyName System.Windows.Forms;"
        "Add-Type -AssemblyName System.Drawing;"
        "$b=New-Object System.Drawing.Bitmap("
        "[System.Windows.Forms.Screen]::PrimaryScreen.Bounds.Width,"
        "[System.Windows.Forms.Screen]::PrimaryScreen.Bounds.Height);"
        "$g=[System.Drawing.Graphics]::FromImage($b);"
        "$g.CopyFromScreen(0,0,0,0,$b.Size);"
        "$b.Save('" + SESSION1_SHOT + "',[System.Drawing.Imaging.ImageFormat]::Png);"
        "$g.Dispose(); $b.Dispose();"
    )
    with _REMOTE_LOCK:
        last, err = write_session1_file(body, wait=12, wait_for_file=SESSION1_SHOT)
        if err:
            return None, err
        local = os.path.join("/tmp", "pc_shot.png")
        if os.path.exists(local):
            os.unlink(local)
        ok = fetch_remote_file(SESSION1_SHOT, local, delete_after=True)
        if not ok:
            return None, "fetch failed"
    _SHOT_CACHE["ts"] = time.time()
    _SHOT_CACHE["path"] = local
    return local, None


def _smb_get(remote_rel, local_path, timeout=180):
    """用 smbclient 取遠端檔案（相對於 C$ 根）。回傳是否成功。

    ssh 通道沒有 C$ 管理 share → 改走「遠端先複製到 temp，再 scp 下載」。
    """
    if TRANSPORT == "ssh":
        # 遠端先複製（Chrome 正在寫入時直接抓會拿到部分寫入的檔）
        tmp_remote = f"{REMOTE_TEMP}\\oc_get_{os.getpid()}_{uuid.uuid4().hex[:8]}.bin"
        # ssh 通道沒有 C$ 管理 share → 路徑要用完整 C:\ 開頭
        src = remote_rel if remote_rel.startswith("C:") else f"C:\\{remote_rel}"
        ps = (f"Copy-Item -LiteralPath '{src}' "
              f"-Destination '{tmp_remote}' -Force -ErrorAction Stop; "
              f"Write-Output 'OC_OK'")
        r = ssh_run("__PS__" + ps, timeout=timeout)
        if "OC_OK" not in (r or ""):
            return False
        ok = ssh_get(tmp_remote, local_path, timeout=timeout)
        ssh_del(tmp_remote)
        return ok
    if os.path.exists(local_path):
        os.unlink(local_path)
    cmd = ["smbclient", f"//{WIN_IP}/C$", "-U", f"{WIN_USER}%{WIN_PASS}",
           "-c", f'get "{remote_rel}" "{local_path}"']
    try:
        p = subprocess.run(cmd, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return False
    out = (p.stdout or b"").decode("utf-8", "replace")
    if "NT_STATUS" in out:
        sys.stderr.write("[pc-remote] smb get failed: " + out.strip()[:200] + "\n")
    return os.path.exists(local_path) and os.path.getsize(local_path) > 0


CHROME_UD = CHROME_UD_ENV
_HIST_CACHE = {"ts": 0.0, "data": None}
_HIST_TITLE_CACHE = {"ts": 0.0, "titles": {}}

# ★ 分頁結果快取（TTL 秒）★
#
# 每次讀分頁都要在 Windows 跑一次排程工作（~4 秒）。
# HA 的 sensor 每 30 秒輪詢一次，會讓使用者桌面上不斷閃出（隱藏的）主控台。
# 加 TTL 快取：HA 輪詢期間的重複查詢直接回舊資料，
# 遠端實際執行頻率降到約每 TTL 一次。
# ★★★ TTL 一定要 > HA 的輪詢間隔（SCAN_INTERVAL = 30 秒）★★★
#
# ★★ 實測 .79 風扇狂轉的真正主因（2026-12-15）：
#   TTL=25 秒 < 輪詢 30 秒 → 每次輪詢都 miss 快取 → 每次都在遠端
#   真的執行排程工作 → 重寫 oc_tabs.txt → Defender 寫入掃描 →
#   MsMpEng 持續 7~8% 單核。
#   → TTL 拉到 90 秒（輪詢間隔的 3 倍）→ 三次輪詢只跑一次遠端。
# ★ TTL 從 90 秒降到 20 秒（2026-12-15）：
#   原本 90 秒 + HA 輪詢 30 秒 → 最壞情況要等 120 秒才看到新分頁，
#   使用者抱怨「Chrome 內容不及時」。
#   降到 20 秒後，最壞 50 秒。
#   ★ 為什麼不能再更低：
#     每次刷新都要在遠端 Windows session 1 跑一次 PowerShell UIA 掃描
#     （實測約 12–14 秒，且會在桌面彈出隱藏視窗）→ 太頻繁會吵。
# ★★★ TTL 必須 >= HA 的輪詢間隔（coordinator 的 SCAN_INTERVAL = 30 秒）★★★
#   否則快取永遠失效：每次 HA 輪詢都 cache miss → 每次都真的跑一次
#   session 1 的 UIA 分頁讀取器 → 每次都要 Add-Type 重新編譯 C#（csc.exe）
#   → Defender 反覆掃描 → ★ 風扇不時嗡嗡作響 ★
#   實測（.79, 2026-12-17 19:25）：oc_tabs_stable.ps1 每 ~34~37 秒啟動一次，
#   單次 0.47 CPU 秒 + 觸發一次 csc.exe 編譯。
#   設成 120 → 4 次輪詢才真的掃 1 次 → 遠端負載降到 1/4。
#   ★ 「重新整理 Chrome 狀態」按鈕走 force=1 → 會穿透快取立刻重掃，不受影響。
CHROME_TABS_TTL = float(os.environ.get("PC_CHROME_TABS_TTL", "120"))
_CHROME_TABS_CACHE = {"ts": 0.0, "data": None}

# ★ stable_name → 已上傳腳本的內容 hash（內容沒變就不重傳，
#   避免喚醒 Windows Defender 的即時掃描 → 風扇狂轉）
_STABLE_UPLOADED = {}

# ★ 截圖 TTL 快取（秒）★
#
# 儀表板 picture-entity 卡片開著時，HA 會以 frame_interval = 1/framerate
# （預設 0.5 秒）的間隔向 camera_proxy 要圖。
# 沒有快取的話，每次都會真的跑一次 3.6 秒的遠端截圖 → 遠端被洗版。
# 快取讓 TTL 內回同一張圖，遠端執行頻率降到約每 TTL 一次。
SHOT_TTL = float(os.environ.get("PC_SHOT_TTL", "3"))
_SHOT_CACHE = {"ts": 0.0, "path": None}


def chrome_recent_history(limit=5):
    """回傳 Chrome 最近瀏覽的 (時間字串, 標題, 網址) 清單。

    為什麼需要這個：
    Chrome 視窗不存在（已關閉）、或在最小化 / 其他虛擬桌面時，
    UI Automation 完全取不到分頁與網址（ELCOUNT=0）。
    但 History DB 裡的 last_visit_time 仍記錄著「最近在看什麼」——
    這就是之前能讀出「《琅琊榜》第40集」的那筆。

    走 History 而不是 session 檔：History 是 SQLite，能直接查，
    session 檔是 SNSS 二進位，解析成本高且格式會變。

    快取 60 秒，避免每次請求都拉 14MB 的 DB。
    """
    import sqlite3
    import datetime
    import shutil

    now = time.time()
    if _HIST_CACHE["data"] is not None and now - _HIST_CACHE["ts"] < 60:
        return _HIST_CACHE["data"]
    # 1) 找目前使用的 profile
    profile = "Default"
    ls_local = _tmp("oc_local_state.json")
    if _smb_get(f"{CHROME_UD}/Local State", ls_local, timeout=60):
        try:
            with open(ls_local, encoding="utf-8") as fh:
                st = json.load(fh)
            profile = st.get("profile", {}).get("last_used") or "Default"
        except Exception:  # noqa: BLE001
            pass
        finally:
            if os.path.exists(ls_local):
                os.unlink(ls_local)

    # 2) 抓 History DB
    db_local = _tmp("oc_chrome_history.db")
    if not _smb_get(f"{CHROME_UD}/{profile}/History", db_local, timeout=180):
        _HIST_CACHE["ts"] = now
        _HIST_CACHE["data"] = []
        return []

    out = []
    try:
        work = _tmp("oc_chrome_history_copy.db")
        shutil.copy(db_local, work)
        con = sqlite3.connect(work)
        base = datetime.datetime(1601, 1, 1)
        rows = con.execute(
            "SELECT url, title, last_visit_time FROM urls "
            "WHERE last_visit_time > 0 ORDER BY last_visit_time DESC LIMIT ?",
            (limit,)).fetchall()
        for url, title, ts in rows:
            try:
                dt = base + datetime.timedelta(microseconds=ts)
                tstr = dt.strftime("%m-%d %H:%M")
            except Exception:  # noqa: BLE001
                tstr = ""
            out.append((tstr, (title or url), url))
        con.close()
        try:
            os.unlink(work)
        except OSError:
            pass
    except Exception as e:  # noqa: BLE001
        sys.stderr.write("[pc-remote] history parse failed: %s\n" % e)
        out = []
    finally:
        try:
            os.unlink(db_local)
        except OSError:
            pass

    _HIST_CACHE["ts"] = now
    _HIST_CACHE["data"] = out
    return out


def draw_panel(png_path, title, lines, font, small):
    """在圖片左下角畫一個黑色面板（黃框黃字）。"""
    from PIL import Image, ImageDraw

    if not lines:
        return png_path
    im = Image.open(png_path).convert("RGB")
    dr = ImageDraw.Draw(im)
    body = "\n".join(lines)
    try:
        bb = dr.multiline_textbbox((0, 0), body, font=small, spacing=3)
    except Exception:  # noqa: BLE001
        bb = (0, 0, 400, 40)
    tb = dr.textbbox((0, 0), title, font=font)
    pw = max(bb[2] - bb[0], tb[2] - tb[0]) + 20
    ph = (bb[3] - bb[1]) + (tb[3] - tb[1]) + 30
    px = 10
    py = im.height - ph - 10
    dr.rectangle([px, py, px + pw, py + ph], fill=(0, 0, 0),
                 outline=(255, 235, 0), width=2)
    dr.text((px + 10, py + 6), title, fill=(255, 235, 0), font=font)
    dr.multiline_text((px + 10, py + 6 + (tb[3] - tb[1]) + 8), body,
                      fill=(255, 235, 0), font=small, spacing=3)
    im.save(png_path)
    return png_path


def history_urls_by_title(limit=400):
    """回傳 {分頁標題: 網址} 對照表（來自 Chrome History DB）。

    為什麼需要：UI Automation 的 omni bar 只顯示「目前分頁」的網址，
    其他分頁只拿得到標題。要補齊每個分頁的網址，只能靠 History DB。

    標題可能重複（兩個分頁同名），所以保留「最近訪問」的那筆。
    """
    import sqlite3
    import datetime
    import shutil

    now = time.time()
    if _HIST_TITLE_CACHE["titles"] and now - _HIST_TITLE_CACHE["ts"] < 60:
        return _HIST_TITLE_CACHE["titles"]

    ls_local = _tmp("oc_local_state.json")
    profile = "Default"
    if _smb_get(f"{CHROME_UD}/Local State", ls_local, timeout=60):
        try:
            with open(ls_local, encoding="utf-8") as fh:
                st = json.load(fh)
            profile = st.get("profile", {}).get("last_used") or "Default"
        except Exception:  # noqa: BLE001
            pass
        finally:
            if os.path.exists(ls_local):
                os.unlink(ls_local)

    db_local = _tmp("oc_chrome_history_map.db")
    mapping = {}
    host_map = {}
    if _smb_get(f"{CHROME_UD}/{profile}/History", db_local, timeout=180):
        work = _tmp("oc_chrome_history_map_copy.db")
        try:
            shutil.copy(db_local, work)
            con = sqlite3.connect(work)
            rows = con.execute(
                "SELECT url, title, last_visit_time FROM urls "
                "WHERE title IS NOT NULL AND title != '' "
                "ORDER BY last_visit_time DESC LIMIT ?", (limit,)).fetchall()
            for url, title, _ts in rows:
                key = title.strip()
                if key and key not in mapping:
                    mapping[key] = url
            # 後備對照表：{hostname: url}
            # 有些頁面載入失敗（標題變成「xxx - 網路錯誤」），
            # History 裡那一筆的 title 是 NULL → 標題比對一定失敗。
            # 這時改用網域名稱比對分頁標題開頭的主機名。
            hrows = con.execute(
                "SELECT url, title FROM urls WHERE url LIKE 'http%' "
                "ORDER BY last_visit_time DESC LIMIT ?", (limit * 4,)).fetchall()
            for url, title in hrows:
                host = _url_host(url)
                if host and host not in host_map:
                    host_map[host] = url
            con.close()
        except Exception as e:  # noqa: BLE001
            sys.stderr.write("[pc-remote] history map failed: %s\n" % e)
        finally:
            for p2 in (work, db_local):
                try:
                    os.unlink(p2)
                except OSError:
                    pass

    _HIST_TITLE_CACHE["ts"] = now
    _HIST_TITLE_CACHE["titles"] = mapping
    _HIST_TITLE_CACHE["hosts"] = host_map
    return mapping


def _url_host(url):
    """取出網址的主機名稱（去掉 www.）。"""
    try:
        rest = url.split("://", 1)[-1]
        host = rest.split("/", 1)[0].split("?", 1)[0].split(":", 1)[0]
        return host[4:] if host.startswith("www.") else host
    except Exception:  # noqa: BLE001
        return ""


def _host_match_url(title, host_map):
    """分頁標題開頭是主機名時，用主機名比對 History。

    範例：標題「clock.ruentex.com.tw - 網路錯誤」
          → 主機名 clock.ruentex.com.tw
    """
    if not title:
        return ""
    first = title.split(" ", 1)[0].strip().lower()
    if first in host_map:
        return host_map[first]
    for host, url in host_map.items():
        if first and host.lower().startswith(first) and len(first) >= 8:
            return url
    return ""


def chrome_screenshot_annotated():
    """在 session 1 擷取桌面 + 抓 Chrome 視窗資訊，在 .70 端用 PIL 標注。

    為什麼不在 Windows 端畫：
    - 遠端 PowerShell 的 System.Drawing 繪圖（TextRenderer/MeasureText）行為
      不穩，出錯時整段腳本中止 → 圖都存不下來。
    - .70 端有 Noto Sans CJK 字型，中文標注可靠。

    流程（只有 1 次 session 1 執行，符合 HA 10 秒預算）：
      1) session 1：CopyFromScreen 存 PNG + 把 UIA 資訊寫成 base64 文字檔
      2) smbclient 一次抓回兩個檔（get; get; del）
      3) .70 用 PIL 畫紅框 + 黃字標注
    """
    body = load_ps(PS_ANNOTATED_SHOT)
    with _REMOTE_LOCK:
        last, err = write_session1_file(body, wait=16, wait_for_file=SESSION1_SHOT)
        if err:
            return None, err
        local = os.path.join("/tmp", "pc_shot_annotated.png")
        if os.path.exists(local):
            os.unlink(local)
        ok = fetch_remote_file(SESSION1_SHOT, local, delete_after=True)
        if not ok:
            return None, "fetch failed"
        # 抓視窗資訊並在 .70 端標注
        info = fetch_remote_text(SESSION1_LOG)
    try:
        annotate_png(local, info)
    except Exception as e:  # noqa: BLE001
        sys.stderr.write("[pc-remote] annotate failed: %s\n" % e)
    if info:
        sys.stderr.write("[pc-remote] win info: " + info[:600] + "\n")

    # 補上「最近在看什麼」（Chrome 視窗不可見/不存在時的主要線索）
    try:
        hist = chrome_recent_history(limit=5)
    except Exception as e:  # noqa: BLE001
        sys.stderr.write("[pc-remote] history failed: %s\n" % e)
        hist = []
    if hist:
        from PIL import ImageFont
        fp = ("/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc"
              if os.path.exists("/usr/share/fonts/opentype/noto/"
                                "NotoSansCJK-Bold.ttc") else None)
        try:
            fnt = ImageFont.truetype(fp, 20) if fp else ImageFont.load_default()
            sml = ImageFont.truetype(fp, 15) if fp else ImageFont.load_default()
        except Exception:  # noqa: BLE001
            fnt = ImageFont.load_default()
            sml = fnt
        lines = []
        for tstr, title, url in hist:
            lines.append(f"{tstr}  {title[:70]}")
        draw_panel(local, "Chrome 最近瀏覽", lines, fnt, sml)
    return local, None


def fetch_remote_text(remote_path):
    """用 smbclient 抓遠端文字檔（base64 內容）。"""
    if TRANSPORT == "ssh":
        return ssh_get_b64(remote_path)
    rp = remote_path.replace("\\", "/")
    if len(rp) > 1 and rp[1] == ":":
        rp = rp[2:]
    rp = rp.lstrip("/")
    local = _tmp("oc_remote_b64.txt")
    if os.path.exists(local):
        os.unlink(local)
    cmd = ["smbclient", f"//{WIN_IP}/C$", "-U", f"{WIN_USER}%{WIN_PASS}",
           "-c", f'get "{rp}" "{local}"; del "{rp}"']
    subprocess.run(cmd, capture_output=True, timeout=60)
    if not os.path.exists(local):
        return None
    with open(local, "rb") as fh:
        raw = fh.read()
    try:
        return base64.b64decode(raw.strip()).decode("utf-8", "replace")
    except Exception:  # noqa: BLE001
        return None


def annotate_png(png_path, info_text):
    """在 .70 端用 PIL 畫紅框 + 黃字標注畫面上的視窗。

    資料格式（由 ps_annotated_shot.ps1 產生）：
    W|pid|exe|L,T,WxH|vis=0/1|ico=0/1|b=0/1|視窗標題|分頁標題|網址
    """
    from PIL import Image, ImageDraw, ImageFont

    items = []
    browsers = []
    for line in (info_text or "").splitlines():
        if line.startswith("B|"):
            # B|exe|視窗名|分頁(以 // 分隔)|網址
            p2 = line.split("|", 4)
            if len(p2) < 5:
                continue
            tabs = [t for t in p2[3].split(" // ") if t]
            browsers.append({"exe": p2[1], "win": p2[2],
                             "tabs": tabs, "url": p2[4]})
            continue
        if not line.startswith("W|"):
            continue
        parts = line.split("|", 10)
        if len(parts) < 11:
            continue
        try:
            l, t, wh = parts[3].split(",")
            w, h = wh.split("x")
            box = (int(l), int(t), int(w), int(h))
        except ValueError:
            continue
        visible = parts[4].endswith("True") or parts[4] == "vis=1"
        iconic = parts[5].endswith("True") or parts[5] == "ico=1"
        browser = parts[6] == "b=1"
        keep = parts[7] == "k=1"
        title, tab, url = parts[8], parts[9], parts[10]
        items.append({"box": box, "title": title, "tab": tab,
                      "url": url, "visible": visible, "iconic": iconic,
                      "browser": browser, "exe": parts[2], "keep": keep})
    if not items and not browsers:
        return png_path

    im = Image.open(png_path).convert("RGB")
    dr = ImageDraw.Draw(im)
    font_path = ("/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc"
                 if os.path.exists("/usr/share/fonts/opentype/noto/"
                                   "NotoSansCJK-Bold.ttc") else None)
    try:
        font = ImageFont.truetype(font_path, 20) if font_path else ImageFont.load_default()
        small = ImageFont.truetype(font_path, 16) if font_path else ImageFont.load_default()
    except Exception:  # noqa: BLE001
        font = ImageFont.load_default()
        small = font

    for it in items:
        x, y, w, h = it["box"]
        # 只標「真的值得標注」的視窗：可見、有實際大小、非桌面/IME 覆蓋層
        if not it.get("keep"):
            continue
        color = (255, 0, 0) if it["browser"] else (0, 160, 255)
        dr.rectangle([x, y, x + w, y + h], outline=color, width=3)
        label = it["tab"] or it["title"]
        if it["url"]:
            label += "  |  " + it["url"]
        if not label:
            continue
        try:
            bbox = dr.textbbox((0, 0), label, font=font)
        except Exception:  # noqa: BLE001
            bbox = (0, 0, 300, 20)
        tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
        ty = y - th - 8
        if ty < 0:
            ty = y + 6
        dr.rectangle([x, ty, x + tw + 12, ty + th + 10], fill=(0, 0, 0))
        dr.text((x + 6, ty + 3), label, fill=(255, 235, 0), font=font)

    # 底部面板：瀏覽器視窗的分頁標題與網址
    browser_lines = []
    for br in browsers:
        s = br["win"] or br["exe"]
        if br["tabs"]:
            s += "\n    " + "\n    ".join(br["tabs"])
        if br["url"]:
            s += "\n    " + br["url"]
        browser_lines.append(s)
    if not browser_lines:
        for it in items:
            if it["browser"] and (it["url"] or it["tab"]):
                s = it["tab"] or it["title"]
                if it["url"]:
                    s += "\n    " + it["url"]
                browser_lines.append(s)
    if browser_lines:
        panel = "\n".join(browser_lines)
        try:
            bbox = dr.multiline_textbbox((0, 0), panel, font=small, spacing=4)
        except Exception:  # noqa: BLE001
            bbox = (0, 0, 400, 40)
        pw = bbox[2] - bbox[0] + 20
        ph = bbox[3] - bbox[1] + 16
        px = im.width - pw - 10
        py = im.height - ph - 10
        if px < 0:
            px = 10
        dr.rectangle([px, py, px + pw, py + ph], fill=(0, 0, 0),
                     outline=(255, 235, 0), width=2)
        dr.multiline_text((px + 10, py + 8), panel, fill=(255, 235, 0),
                          font=small, spacing=4)

    im.save(png_path)
    return png_path


def close_chrome_tab(title, mode="contains", index=None):
    """關閉 Chrome 某個分頁（只關那一個，其他分頁不動）。

    ★ 兩種定位方式（擇一）：
      1. index=<int>：分頁在目標視窗內的序號（0 起算）→ 精準、不受標題影響。
      2. title="..."：標題比對（contains / exact）。

    ★ 為什麼需要 index（通用分頁開關的關鍵）：
      使用者要「每個分頁各自有獨立開關」→ 必須能在有重複標題時
      精準指定其中一個。實測 YouTube 還會把標題改寫
      （搜尋「琅琊榜」→ 分頁標題變成「琉珀榜」，另一齣劇），
      純靠標題比對會找不到或找錯。
      index 的順序與 ps_tabs.ps1 / HA sensor 的 tabs 順序一致。

    ★ 做法：UI Automation 找到 Tab 元素 → 呼叫它的「關閉」按鈕
      （ClassName = TabCloseButton）→ InvokePattern.Invoke()。
      ★ 為什麼不用滑鼠中鍵點擊：
        中鍵會送出實際滑鼠事件 → 會搶焦點、可能誤點到別的程式、
        而且會改變使用者正在看的分頁。InvokePattern 是程式化呼叫，乾淨安全。
      ★ 為什麼不送 Ctrl+W：
        Ctrl+W 是送給「前景視窗」→ 得先把目標分頁切到前景 →
        會干擾使用者操作，而且 Ctrl+W 關的是前景分頁不是指定分頁。

    ★ 安全性：同名分頁有多個時 → 回 ambiguous 並列出全部，不猜、不誤關。
      → 呼叫端可以再指定更精確的標題。

    回傳 (ok, message, info)。
    """
    import base64
    title = (title or "").strip()
    if index is not None and index < 0:
        index = None
    if index is None and not title:
        return False, "empty title", {}
    if mode not in ("contains", "exact"):
        mode = "contains"
    ps_script = load_ps(PS_CLOSE_TAB)
    # ★ 標題走 base64 傳遞 → 不用處理引號、換行、編碼跳脫
    b64 = base64.b64encode(title.encode("utf-8")).decode()
    ps_script = ps_script.replace("__TITLE_B64__", b64).replace("__MODE__", mode)
    ps_script = ps_script.replace("__INDEX__", str(index if index is not None else -1))
    with _REMOTE_LOCK:
        last, err = write_session1_file(
            ps_script, wait=20, wait_for_file=SESSION1_CLOSE_TAB,
            stable_name="oc_closetab_stable")
        if err:
            return False, "exec failed: %s" % err, {"last": last}
        data = fetch_remote_text(SESSION1_CLOSE_TAB)
        del_remote(SESSION1_CLOSE_TAB)
    if not data:
        return False, "read failed", {"last": last}
    lines = [l for l in data.splitlines() if l.strip()]
    result = "unknown"
    closed_name = ""
    matches = []
    err_msg = ""
    closed_index = None
    tab_list = []
    for l in lines:
        if l.startswith("RESULT="):
            result = l.split("=", 1)[1].strip()
        elif l.startswith("CLOSED|"):
            closed_name = l.split("|", 1)[1].strip()
        elif l.startswith("CLOSED_INDEX|"):
            try:
                closed_index = int(l.split("|", 1)[1].strip())
            except ValueError:
                closed_index = None
        elif l.startswith("MATCH|"):
            matches.append(l.split("|", 1)[1].strip())
        elif l.startswith("TABIDX|"):
            # TABIDX|<idx>|<selected>|<title>
            p = l.split("|", 3)
            tab_list.append({"index": p[1] if len(p) > 1 else "",
                             "selected": (p[2].lower() == "true") if len(p) > 2 else False,
                             "title": p[3] if len(p) > 3 else ""})
        elif l.startswith("ERROR|"):
            err_msg = l.split("|", 1)[1].strip()
    # ★ 分頁清單快取要失效（分頁數變了）
    _CHROME_TABS_CACHE["ts"] = 0.0
    _CHROME_TABS_CACHE["data"] = None
    info = {"matches": matches, "result": result, "tabs": tab_list}
    if closed_index is not None:
        info["closed_index"] = closed_index
    if result == "closed":
        return True, "closed: %s" % closed_name, info
    if result == "notfound":
        if index is not None:
            return False, "tab index not found: %s" % index, info
        return False, "tab not found: %s" % title, info
    if result == "ambiguous":
        return False, ("ambiguous: %d tabs match %r" % (len(matches), title)), info
    return False, err_msg or "close failed", info


def chrome_tabs(force=False):
    """用 UI Automation 讀出 Chrome/Edge 視窗的分頁標題與網址。

    ★ 網址欄的正確取法（踩過坑）：
    - `AutomationId == 'addressEditBox'` 是舊版做法，現在的 Chrome 取不到。
    - 實際元素是 `ClassName = 'OmniboxViewViews'`、`ControlType = 'Edit'`，
      `AutomationId` 會變（實測 `view_1012`），所以不能靠 AutomationId 篩。
    - 值要用 `ValuePattern.Current.Value` 取。
    - omni bar 只顯示「目前分頁」的網址；其他分頁的網址要靠 History 配對。

    ★ 為什麼有 TTL 快取：
    每次讀分頁都要在 Windows 跑一次排程工作（約 4 秒）。
    HA 的 sensor 會定時輪詢 → 使用者桌面上不斷閃出隱藏主控台。
    快取讓重複查詢直接回舊資料，遠端執行頻率降到約每 TTL 一次。
    force=True 用於使用者手動查（/chrome/tabs），要最新資料。
    """
    now = time.time()
    if (not force and _CHROME_TABS_CACHE["data"]
            and now - _CHROME_TABS_CACHE["ts"] < CHROME_TABS_TTL):
        cached = dict(_CHROME_TABS_CACHE["data"])
        cached["cached"] = True
        return cached

    ps_script = load_ps(PS_TABS)
    with _REMOTE_LOCK:
        last, err = write_session1_file(
            ps_script, wait=18, wait_for_file=SESSION1_TABS,
            stable_name="oc_tabs_stable")
        if err:
            return {"error": err}
        # 用 smbclient 讀（0.05 秒），不用 atexec（3.7 秒）
        data = fetch_remote_text(SESSION1_TABS)
        # 讀完就刪（ssh 通道的 fetch_remote_text 不會順便刪 → 會留殘留）
        del_remote(SESSION1_TABS)
    if data is None:
        return {"error": "read failed", "last": last}

    wins = []
    cur = None
    fg = {}
    userfg = {}
    focus_pid = ""
    for line in data.splitlines():
        if not line.strip():
            continue
        parts = line.split("|", 3)
        if parts[0] == "FG":
            # FG|<exe>|<title>|<pid>
            fg = {"exe": parts[1] if len(parts) > 1 else "",
                  "title": parts[2] if len(parts) > 2 else "",
                  "pid": parts[3] if len(parts) > 3 else ""}
            continue
        if parts[0] == "USERFG":
            # USERFG|<exe>|<title>|<pid>  ← Z 順序第一個可見非主控台視窗
            userfg = {"exe": parts[1] if len(parts) > 1 else "",
                      "title": parts[2] if len(parts) > 2 else "",
                      "pid": parts[3] if len(parts) > 3 else ""}
            if userfg["title"]:
                fg = userfg
            continue
        if parts[0] == "FOCUS":
            # FOCUS|<pid>  ← 有鍵盤焦點的視窗（使用者真正在看的）
            focus_pid = parts[1] if len(parts) > 1 else ""
            continue
        if parts[0] == "WIN":
            # WIN|<pid>|<exe>|<title>|<visible>|<foreground>
            head = parts[3] if len(parts) > 3 else ""
            extra = head.split("|")
            cur = {"pid": parts[1], "exe": parts[2], "title": extra[0] if extra else "",
                   "visible": (extra[1].lower() == "true") if len(extra) > 1 else True,
                   "foreground": (extra[2].lower() == "true") if len(extra) > 2 else False,
                   "tabs": [], "current_url": ""}
            wins.append(cur)
        elif parts[0] == "TAB" and cur is not None:
            sel = parts[1] == "True"
            cur["tabs"].append({"title": parts[2] if len(parts) > 2 else "",
                                "selected": sel})
        elif parts[0] == "OMNI" and cur is not None:
            cur["current_url"] = parts[1] if len(parts) > 1 else ""

    # 用 History 補上每個分頁的網址（omni bar 只給目前分頁）
    urls = history_urls_by_title()
    hosts = _HIST_TITLE_CACHE.get("hosts") or {}
    for w in wins:
        cur_url = w.get("current_url", "")
        for t in w["tabs"]:
            t["url"] = urls.get(t["title"], "")
            if not t["url"]:
                t["url"] = _prefix_match_url(t["title"], urls)
            if not t["url"]:
                t["url"] = _host_match_url(t["title"], hosts)
            # 目前分頁的即時網址最準（omni bar 直接顯示），
            # History 可能還沒有這一筆（新開的分頁）。
            if t["selected"] and cur_url:
                t["url"] = cur_url
    # 有鍵盤焦點的 Chrome 視窗 = 使用者真正在看的
    for w in wins:
        if focus_pid and w.get("pid") == focus_pid:
            w["foreground"] = True
    result = {"windows": wins, "foreground": fg, "focus_pid": focus_pid, "raw": data}
    _CHROME_TABS_CACHE["ts"] = now
    _CHROME_TABS_CACHE["data"] = result
    return result


def chrome_state(force=False):
    """回傳「螢幕上 Chrome 的目前內容」的精簡摘要。

    HA 的 binary_sensor 靠這個端點更新；每分鐘輪詢一次即可。
    回傳格式（給 HA 當 attributes 用）：
      {
        "foreground_app": "chrome.exe",
        "foreground_title": "main — OpenClaw - Google Chrome",
        "chrome_open": true,
        "tab_count": 8,
        "current_tab_title": "...",
        "current_tab_url": "...",
        "tabs": [{"title":..., "url":..., "selected":bool}, ...],
        "screenshot_enabled": false
      }
    """
    data = chrome_tabs(force=force)
    if data.get("error"):
        return {"error": data["error"], "chrome_open": False, "tabs": [],
                "screenshot_enabled": screenshot_enabled()}
    wins = data.get("windows") or []
    fg = data.get("foreground") or {}
    # 前景的 Chrome 視窗優先，否則用可見的第一個
    target = None
    for w in wins:
        if w.get("foreground"):
            target = w
            break
    if target is None:
        for w in wins:
            if w.get("visible"):
                target = w
                break
    if target is None and wins:
        target = wins[0]

    tabs = []
    current = {}
    if target:
        for t in target.get("tabs") or []:
            item = {"title": t.get("title", ""), "url": t.get("url", ""),
                    "selected": bool(t.get("selected"))}
            tabs.append(item)
            if item["selected"]:
                current = item
    fg_exe = (fg.get("exe") or "").lower()
    return {
        "foreground_app": fg.get("exe", ""),
        "foreground_title": fg.get("title", ""),
        "chrome_foreground": "chrome" in fg_exe or "msedge" in fg_exe,
        "chrome_open": bool(wins),
        "window_title": (target or {}).get("title", ""),
        "tab_count": len(tabs),
        "current_tab_title": current.get("title", ""),
        "current_tab_url": current.get("url", ""),
        "tabs": tabs,
        "screenshot_enabled": screenshot_enabled(),
    }


def set_screenshot_enabled(enabled):
    """開關截圖（供 HA 的 switch/button 控制）。

    回傳 (ok, message)。
    開啟 → 刪掉開關檔；關閉 → 建立開關檔。
    """
    try:
        if enabled:
            if os.path.exists(SCREENSHOT_OFF_FILE):
                os.unlink(SCREENSHOT_OFF_FILE)
            return True, "screenshot enabled"
        if not os.path.exists(SCREENSHOT_OFF_FILE):
            with open(SCREENSHOT_OFF_FILE, "w") as fh:
                fh.write("")
        return True, "screenshot disabled"
    except OSError as e:
        return False, "failed: %s" % e


# ============================================================
# ★ 音訊播放（Windows 當喇叭用）
# ============================================================
#
# 為什麼自己寫而不呼叫現成播放器（.79 / .238 實測）：
#   - WMP COM（WMPlayer.OCX）：.79 上不存在 → COM 路徑不可用
#   - ffmpeg / ffplay / mpv：兩台都沒有
#   - VLC：.79 有、.238 沒有 → 不能當唯一路徑
#   → WPF MediaPlayer 是兩台都內建、唯一可行的統一方案
#
# ★ 三個關鍵限制（實測踩過，別改）：
#   1. 必須在 console session 1 跑
#      atexec 走 session 0（SYSTEM）→ 沒有音訊裝置、沒有桌面 session。
#      必須用排程工作（LogonType Interactive）跑在使用者 session。
#   2. MediaOpened / MediaFailed 事件在排程工作裡不會觸發
#      → 判斷成功要看 Position 是否前進 + HasAudio 是否 True，
#        等事件會誤判成失敗。
#   3. WAV 不行、MP3 可以
#      WAV(PCM) → HasAudio=False、Position 不動；
#      同一支 MediaPlayer 播 MP3 → HasAudio=True、Position 前進。
#      → 只支援有壓縮音軌的格式（mp3/m4a/aac/wma）。

PLAY_PS = r"""
$ErrorActionPreference = 'SilentlyContinue'
$out = @()
# ★★ 音檔是「.42 端先抓下來、推到遠端」的，不是遠端自己去抓 ★★
#   原因（實測 2026-12-16，.238）：
#     HA 的 /media/local/xxx?authSig=... 簽章會綁住「簽章當下的客戶端 IP」
#     → .42 抓得到（200），但遠端 Windows（.238）拿同一個 URL → 401。
#     實測四種組合：
#       authSig + percent-encoded  → 401
#       authSig + 中文未編碼        → 401
#       Bearer token + percent-enc → 200（10001153 bytes）
#       Bearer token + 中文未編碼   → 404
#     → 不把 HA token 丟進 Windows（安全考量），改由 .42 端代理下載。
$mediafile = '__MEDIAFILE__'
$mediauri = 'file:///' + ($mediafile -replace '\\','/')
$stopfile = '__STOPFILE__'
$volfile = '__VOLFILE__'
# ★ 初始音量：__VOLUME__ 為空 → 沿用音量檔（= 使用者的音量拉桿值）
#   為什麼：廣播 / 播音樂不應該把使用者的拉桿音量覆蓋掉。
$volume = 0.35
if ('__VOLUME__' -ne '') {
  try { $volume = [double]'__VOLUME__' } catch { $volume = 0.35 }
} elseif (Test-Path $volfile) {
  try { $v0 = [double](Get-Content -LiteralPath $volfile -Raw -ErrorAction SilentlyContinue); if ($v0 -ge 0) { $volume = $v0 } } catch {}
}

try {
  Add-Type -AssemblyName PresentationCore
  # ★ 先清掉可能殘留的 stop flag
  #   舊版 del_remote 用 cmd.exe /c del → 刪不掉 → 上一首的 flag 留在那裡
  #   → 這次的播放器一開場就看到 flag → 立刻結束 → 表现为「沒聲音、行程秒退」。
  try { Remove-Item -LiteralPath $stopfile -Force -ErrorAction SilentlyContinue } catch {}
  $mp = New-Object System.Windows.Media.MediaPlayer
  $mp.Volume = [double]$volume
  $mp.Open([Uri]$mediauri)
  Start-Sleep -Milliseconds 700
  $out += ('OPEN HasAudio=' + $mp.HasAudio + ' Dur=' + $mp.NaturalDuration)
  # ★ 知道總長度 → 短音檔（TTS）可以用更短的取樣間隔
  $durSec = 0
  try {
    if ($mp.NaturalDuration -and $mp.NaturalDuration.HasTimeSpan) {
      $durSec = $mp.NaturalDuration.TimeSpan.TotalSeconds
    }
  } catch {}
  if ($mp.HasAudio) {
    $mp.Play()
    # ★★ 等待「真的開始播」★★
    #   實測（.238, 2026-12-16）：MediaPlayer 的 Position 在 Play() 之後
    #   有一小段「啟動延遲」（約 0.5~1 秒）→ 立刻取樣會拿到 Pos=0
    #   → 被誤判成「沒前進 = 播放失敗」。
    #   → 改成「等到 Position > 0 為止（最多 2 秒）」，再取樣比對。
    $warm = 0
    while ($warm -lt 20) {
      Start-Sleep -Milliseconds 100
      $warm++
      try { if ($mp.Position.TotalSeconds -gt 0) { break } } catch { break }
    }
    $step = 700
    if ($durSec -gt 0 -and $durSec -lt 5) { $step = 400 }
    Start-Sleep -Milliseconds $step
    $p1 = $mp.Position
    Start-Sleep -Milliseconds $step
    $p2 = $mp.Position
    $adv = ($p2 -gt $p1)
    # ★ 短音檔：播完時 position 會停在結尾不動 → 以「已完成」視為成功
    #   （TTS 廣播只有 1~3 秒 → 用 2 秒的取樣間隔會誤判成失敗）
    if ((-not $adv) -and $durSec -gt 0 -and $p2.TotalSeconds -ge ($durSec - 0.4)) {
      $adv = $true
      $out += 'COMPLETED'
    }
    # ★ 再保險：已經有時間在走（Position > 0）就算有進展
    #   （避免「播完 → Position 停在結尾」跟「沒播」混淆）
    if ((-not $adv) -and $durSec -gt 0 -and $p2.TotalSeconds -gt 0) {
      $adv = $true
      $out += 'COMPLETED'
    }
    $out += ('PLAY Pos1=' + $p1 + ' Pos2=' + $p2 + ' ADVANCED=' + $adv)
  }
  # ★ 報告先寫，再保持存活
  #   MediaPlayer 是 .NET 物件，PowerShell 行程結束就被回收 → 聲音會停。
  #   所以寫完報告後要卡住，等 stop flag 出現才結束。
  $txt = $out -join "`n"
  [System.IO.File]::WriteAllText('__OUTFILE__',
    [Convert]::ToBase64String([System.Text.Encoding]::UTF8.GetBytes($txt)))
  $i = 0
  $lastvol = [double]$volume
  $isPaused = $false
  # ★ 狀態檔：讓 .42 端不用跑 session-0 WMI 枚舉就知道「還在不在播」。
  #   ★ 為什麼需要這個：
  #     舊做法 = .42 端用 atexec 在 session 0 跑 Get-CimInstance 數行程。
  #     問題：(1) atexec 每次約 3.5 秒 → /audio/status 很慢；
  #            (2) session 0 看不到 session 1 的完整 CommandLine → 常常數到 0
  #                → 明明還在播卻回 playing:false（HA 的卡片就顯示停止）。
  #     解法 = 播放器自己每 500ms 寫一次狀態檔（位置 + 剩餘秒數），
  #             .42 端直接讀檔 → 快且準。
  $statefile = '__STATEFILE__'
  $pausefile = '__PAUSEFILE__'
  try { Set-Content -LiteralPath $statefile -Value ('PLAYING 0 ' + $durSec) -Encoding ascii -ErrorAction SilentlyContinue } catch {}
  # ★ 暫停旗標：HA 端「暫停」按鈕寫這個檔，播放器看到就暫停、消失就繼續
  try { Remove-Item -LiteralPath $pausefile -Force -ErrorAction SilentlyContinue } catch {}
  while ($i -lt 3600) {
    if (Test-Path $stopfile) {
      try { Set-Content -LiteralPath $statefile -Value 'STOPPED stopflag' -Encoding ascii -ErrorAction SilentlyContinue } catch {}
      break
    }
    # ★ 播完自動結束
    #   否則 TTS / 短音檔播完後，播放器會一直等 stop flag →
    #   行程留在遠端佔著 CPU（風扇狂轉的來源之一）。
    try {
      if ($mp.NaturalDuration -and $mp.NaturalDuration.HasTimeSpan -and $mp.Position.TotalSeconds -gt 0) {
        $rem = $mp.NaturalDuration.TimeSpan.TotalSeconds - $mp.Position.TotalSeconds
        try { Set-Content -LiteralPath $statefile -Value ('PLAYING ' + $mp.Position.TotalSeconds + ' ' + $rem) -Encoding ascii -ErrorAction SilentlyContinue } catch {}
        if ($rem -le 0.5) {
          $out += ('ENDED');
          try { Set-Content -LiteralPath $statefile -Value ('ENDED ' + $mp.Position.TotalSeconds) -Encoding ascii -ErrorAction SilentlyContinue } catch {}
          break
        }
      }
    } catch {}
    # ★ 音量即時調整：讀音量檔 → 套用（不用重播）
    try {
      if (Test-Path $volfile) {
        $v = [double](Get-Content -LiteralPath $volfile -Raw -ErrorAction SilentlyContinue)
        if ($v -ne $lastvol) { $mp.Volume = $v; $lastvol = $v }
      }
    } catch {}
    # ★★ 暫停／繼續：讀暫停旗標 ★★
    #   旗標存在 → 暫停；旗標被刪 → 繼續。
    #   ★ 用 MediaPlayer.Pause()/Play()，不要用 Stop()（Stop 會丟掉播放位置）。
    try {
      $wantPause = Test-Path $pausefile
      if ($wantPause -and (-not $isPaused)) {
        $mp.Pause(); $isPaused = $true
      } elseif ((-not $wantPause) -and $isPaused) {
        $mp.Play(); $isPaused = $false
      }
    } catch {}
    # ★ 暫停時也要更新狀態檔（否則 HA 端看到 position 一直前進）
    if ($isPaused) {
      try {
        $rem2 = 0
        if ($mp.NaturalDuration -and $mp.NaturalDuration.HasTimeSpan) {
          $rem2 = $mp.NaturalDuration.TimeSpan.TotalSeconds - $mp.Position.TotalSeconds
        }
        Set-Content -LiteralPath $statefile -Value ('PAUSED ' + $mp.Position.TotalSeconds + ' ' + $rem2) -Encoding ascii -ErrorAction SilentlyContinue
      } catch {}
    }
    Start-Sleep -Milliseconds 500
    $i++
  }
  try { $mp.Stop(); $mp.Close() } catch {}
  # 删掉 stop flag（自己清的 → 零残留）
  try { Remove-Item -LiteralPath $stopfile -Force -ErrorAction SilentlyContinue } catch {}
  # 删掉暫停旗標（避免下次播放一開頭就是暫停狀態）
  try { Remove-Item -LiteralPath $pausefile -Force -ErrorAction SilentlyContinue } catch {}
  # ★ 删掉自己的 .ps1（keep_running=True 時 .70 端不會幫忙删）
  try { Remove-Item -LiteralPath '__SELFPATH__' -Force -ErrorAction SilentlyContinue } catch {}
  # ★ 删掉推下來的音檔（遠端不該留音檔）
  try { Remove-Item -LiteralPath $mediafile -Force -ErrorAction SilentlyContinue } catch {}
  # ★ 狀態檔留著（保留 ENDED / STOPPED 的最終狀態）
  #   .42 端要靠它判斷「播完了」；刪掉 → 端點分不出「沒在播」和「剛播完」。
  #   下次播放時播放器會覆寫 → 不會殘留舊狀態。
} catch {
  $txt = 'FAIL ' + $_.Exception.Message
  [System.IO.File]::WriteAllText('__OUTFILE__',
    [Convert]::ToBase64String([System.Text.Encoding]::UTF8.GetBytes($txt)))
  try { Set-Content -LiteralPath '__STATEFILE__' -Value ('FAIL ' + $_.Exception.Message) -Encoding ascii -ErrorAction SilentlyContinue } catch {}
}
"""

# ★ 唯一的 stop flag 路徑（固定名稱，不用每次 uuid）★
# ★ 為什麼要固定名稱：
#   - 每次播放都用不同 flag → .70 重啟後就不知道要停哪一個
#   - 固定名稱 → 任何時候都能停掉「當下的那一首」
STOP_FLAG_NAME = "oc_stop.flag"
STOP_FLAG = os.path.join(REMOTE_TEMP, STOP_FLAG_NAME)
# ★ 播放器狀態檔：播放器自己每 500ms 寫一次（PLAYING <pos> <remain> / ENDED / STOPPED / FAIL）
#   ★ 為什麼不用「.42 端跑 WMI 數行程」判斷有沒有在播：
#     atexec 在 session 0 枚舉 session 1 的 CommandLine 常常數到 0
#     → 明明還在播卻回 playing:false（HA 卡片顯示停止）。
#     狀態檔由播放器本人寫 → 一定準，而且讀檔比 atexec 快很多。
# ★ 名字刻意不叫 "oc_play_state.txt"：
#   _remote_cleanup_play_scripts() 會刪掉 'oc_play_*' glob 命中的檔案，
#   狀態檔若落在那個 glob 內 → 停止時被一起刪掉 → /audio/status 讀不到。
STATE_FILE_NAME = "oc_player_state.txt"
STATE_FILE = os.path.join(REMOTE_TEMP, STATE_FILE_NAME)
# ★ 音量檔：播放中的播放器每 500ms 讀一次 → 可即時調音量不必重播
VOL_FILE = os.path.join(REMOTE_TEMP, "oc_volume.txt")
# ★ 暫停旗標檔：HA 端「暫停」按鈕建立它 → 播放器暫停；刪掉它 → 繼續播放。
#   ★ 為什麼用檔案而不是行程訊號：
#     遠端播放器在 console session 1、呼叫端在 .42 → 沒有共用的 IPC 管道；
#     檔案是唯一跨主機、又不用常駐常駐腳本的做法（和音量檔、stop flag 同一套模式）。
#   ★ 播放器結束時會自己刪掉 → 不會讓下次播放一開頭就停在暫停。
PAUSE_FLAG_NAME = "oc_pause.flag"
PAUSE_FLAG = os.path.join(REMOTE_TEMP, PAUSE_FLAG_NAME)

# ★ 遠端播放程序追蹤：目前播放中的遠端 .ps1 路徑 ★
_AUDIO_STATE = {"stopfile": None, "psfile": None, "title": None, "volume": 0.35}


def _remote_write_volume(volume):
    """把音量寫到遠端音量檔（播放中的播放器會即時套用）。"""
    vol = max(0.0, min(1.0, float(volume)))
    try:
        # ★ 改走 write_remote_text（smbclient put，0.05 秒）：
        #   原本走 run_ps → 一趟 atexec → 5.6 秒（實測）。
        #   音量拉桿每拖動一次就呼叫一次 → 5.6 秒的延遲非常明顯。
        if not write_remote_text(VOL_FILE, str(vol)):
            raise OSError("write_remote_text failed")
    except Exception as e:  # noqa: BLE001
        sys.stderr.write("[pc-remote] write volume failed: %s\n" % e)
        return False
    return True


def audio_set_volume(volume):
    """調整遠端音量（即時，不必重播）。"""
    vol = max(0.0, min(1.0, float(volume)))
    ok = _remote_write_volume(vol)
    _AUDIO_STATE["volume"] = vol
    return ok, ("volume=%.2f" % vol)


# ★ Windows 系統輸出音量（音訊端點層 / CoreAudio）
# ★ 為什麼需要：
#   MediaPlayer.Volume 是「應用程式音量」（第二層），
#   真正決定喇叭響度的是「音訊端點的系統主音量」（第一層）。
#   → 拉桿調到 100% 但系統音量很低時，使用者聽起來「沒有比較大聲」。
#   → 提供這個端點，讓使用者可以把遠端 Windows 的系統音量一次拉高。
#
# ★★★★★ 2026-12-17：waveOut 路徑是「假成功」，已改用 CoreAudio ★★★★★
#   舊實作用 waveOutSetVolume（winmm.dll）：
#     waveOutOpen  rc=0
#     waveOutSetVolume rc=0   ← 回報成功
#     → 但端點主音量「完全沒變」（26% → 26%）
#   實測 A/B（.79，同一秒內）：
#     waveOutSetVolume(100)          → 端點主音量 26% → 26%  ❌ 空操作
#     CoreAudio SetMasterVolumeLevelScalar(100) → 26% → 100%  ✅
#   為什麼 waveOut 不行：
#     waveOutSetVolume 作用在「波動輸出裝置（wave device）」層，
#     而 Windows 10+ 的實際輸出音量是由「音訊端點（IAudioEndpointVolume）」控制。
#     waveOut 對預設渲染端點的回寫會被端點層覆蓋 → 看似 rc=0，實際沒效果。
#   → 所以這裡改用 CoreAudio IAudioEndpointVolume.SetMasterVolumeLevelScalar，
#     並且「設定後立刻回讀」確認真的寫入（rc=0 不代表成功）。
#
# ★ COM vtable 槽位必須照「介面宣告順序」排（槽號 = 第 N 個方法，3 起算）：
#   IAudioEndpointVolume 的順序是
#     3 RegisterControlChangeNotify   4 UnregisterControlChangeNotify
#     5 GetChannelCount               6 SetMasterVolumeLevel
#     7 SetMasterVolumeLevelScalar    8 GetMasterVolumeLevel
#     9 GetMasterVolumeLevelScalar   10 SetChannelVolumeLevel
#    11 SetChannelVolumeLevelScalar 12 GetChannelVolumeLevel
#    13 GetChannelVolumeLevelScalar 14 SetMute
#    15 GetMute                     16 GetVolumeRange
#   （先前把 GetMute 誤放在 slot 9 → 實際打到 GetMasterVolumeLevelScalar → ArgumentException）
SYSTEM_VOL_PS = r"""
$ErrorActionPreference = 'SilentlyContinue'
Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;

[Guid("5CDF2C82-841E-4546-9722-0CF74078229A")]
[InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
interface OCAudioEndpointVolume {
  int RegisterControlChangeNotify(IntPtr p);
  int UnregisterControlChangeNotify(IntPtr p);
  int GetChannelCount(out uint count);
  int SetMasterVolumeLevel(float level, ref Guid ctx);
  int SetMasterVolumeLevelScalar(float level, ref Guid ctx);
  int GetMasterVolumeLevel(out float level);
  int GetMasterVolumeLevelScalar(out float level);
  int SetChannelVolumeLevel(uint ch, float level, ref Guid ctx);
  int SetChannelVolumeLevelScalar(uint ch, float level, ref Guid ctx);
  int GetChannelVolumeLevel(uint ch, out float level);
  int GetChannelVolumeLevelScalar(uint ch, out float level);
  int SetMute([MarshalAs(UnmanagedType.Bool)] bool mute, ref Guid ctx);
  int GetMute([MarshalAs(UnmanagedType.Bool)] out bool mute);
  int GetVolumeRange(out uint min, out uint max, out float inc);
}
[Guid("D666063F-1587-4E43-81F1-B948E807363F")]
[InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
interface OCMMDevice {
  int Activate(ref Guid id, int ctx, IntPtr p, [MarshalAs(UnmanagedType.IUnknown)] out object o);
  int OpenPropertyStore(int st, IntPtr p, out IntPtr v);
  int GetId(IntPtr id);
  int GetState(out int st);
}
[Guid("A95664D2-9614-4F35-A746-DE8DB63617E6")]
[InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
interface OCMMDeviceEnumerator {
  int EnumAudioEndpoints(int flow, int state, ref Guid iid, out IntPtr coll);
  int GetDefaultAudioEndpoint(int flow, int role, out OCMMDevice dev);
  int GetDevice(IntPtr id, out OCMMDevice dev);
}
[Guid("BCDE0395-E52F-467C-8E3D-C4579291692E")]
[ComImport, ClassInterface(ClassInterfaceType.None)]
class OCMMDeviceEnumeratorComObject { }

public class OCSysVol {
  static OCAudioEndpointVolume Vol(int flow) {
    try {
      var e = (OCMMDeviceEnumerator)(new OCMMDeviceEnumeratorComObject());
      OCMMDevice d = null;
      e.GetDefaultAudioEndpoint(flow, 1, out d);
      if (d == null) e.GetDefaultAudioEndpoint(flow, 0, out d);
      if (d == null) return null;
      Guid gi = typeof(OCAudioEndpointVolume).GUID;
      object o = null;
      if (d.Activate(ref gi, 23, IntPtr.Zero, out o) != 0) return null;
      return (OCAudioEndpointVolume)o;
    } catch { return null; }
  }
  // 回讀端點主音量（%）；失敗回 -1
  public static float Read(int flow) {
    try {
      var v = Vol(flow);
      if (v == null) return -1f;
      float lvl; v.GetMasterVolumeLevelScalar(out lvl);
      return lvl * 100f;
    } catch { return -1f; }
  }
  // 設定端點主音量（%）；回傳 HRESULT
  public static int Set(int flow, float pct) {
    try {
      var v = Vol(flow);
      if (v == null) return -1;
      Guid ctx = Guid.Empty;
      return v.SetMasterVolumeLevelScalar(pct / 100f, ref ctx);
    } catch { return -2; }
  }
}
'@
$rc = [OCSysVol]::Set(0, __PCT__)
Start-Sleep -Milliseconds 400
$read = [OCSysVol]::Read(0)
Write-Output ("SYSVOL|rc=" + $rc + "|read=" + $read)
"""

# ★ 只讀取端點主音量（不寫入）★
SYSTEM_VOL_GET_PS = r"""
$ErrorActionPreference = 'SilentlyContinue'
Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;

[Guid("5CDF2C82-841E-4546-9722-0CF74078229A")]
[InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
interface OCAudioEndpointVolume {
  int RegisterControlChangeNotify(IntPtr p);
  int UnregisterControlChangeNotify(IntPtr p);
  int GetChannelCount(out uint count);
  int SetMasterVolumeLevel(float level, ref Guid ctx);
  int SetMasterVolumeLevelScalar(float level, ref Guid ctx);
  int GetMasterVolumeLevel(out float level);
  int GetMasterVolumeLevelScalar(out float level);
  int SetChannelVolumeLevel(uint ch, float level, ref Guid ctx);
  int SetChannelVolumeLevelScalar(uint ch, float level, ref Guid ctx);
  int GetChannelVolumeLevel(uint ch, out float level);
  int GetChannelVolumeLevelScalar(uint ch, out float level);
  int SetMute([MarshalAs(UnmanagedType.Bool)] bool mute, ref Guid ctx);
  int GetMute([MarshalAs(UnmanagedType.Bool)] out bool mute);
  int GetVolumeRange(out uint min, out uint max, out float inc);
}
[Guid("D666063F-1587-4E43-81F1-B948E807363F")]
[InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
interface OCMMDevice {
  int Activate(ref Guid id, int ctx, IntPtr p, [MarshalAs(UnmanagedType.IUnknown)] out object o);
  int OpenPropertyStore(int st, IntPtr p, out IntPtr v);
  int GetId(IntPtr id);
  int GetState(out int st);
}
[Guid("A95664D2-9614-4F35-A746-DE8DB63617E6")]
[InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
interface OCMMDeviceEnumerator {
  int EnumAudioEndpoints(int flow, int state, ref Guid iid, out IntPtr coll);
  int GetDefaultAudioEndpoint(int flow, int role, out OCMMDevice dev);
  int GetDevice(IntPtr id, out OCMMDevice dev);
}
[Guid("BCDE0395-E52F-467C-8E3D-C4579291692E")]
[ComImport, ClassInterface(ClassInterfaceType.None)]
class OCMMDeviceEnumeratorComObject { }

public class OCSysVolGet {
  public static float Read(int flow) {
    try {
      var e = (OCMMDeviceEnumerator)(new OCMMDeviceEnumeratorComObject());
      OCMMDevice d = null;
      e.GetDefaultAudioEndpoint(flow, 1, out d);
      if (d == null) e.GetDefaultAudioEndpoint(flow, 0, out d);
      if (d == null) return -1f;
      Guid gi = typeof(OCAudioEndpointVolume).GUID;
      object o = null;
      if (d.Activate(ref gi, 23, IntPtr.Zero, out o) != 0) return -1f;
      var v = (OCAudioEndpointVolume)o;
      float lvl; v.GetMasterVolumeLevelScalar(out lvl);
      return lvl * 100f;
    } catch { return -1f; }
  }
}
'@
$read = [OCSysVolGet]::Read(0)
Write-Output ("SYSVOLGET|read=" + $read)
"""


def _parse_sysvol(out):
    """從 PowerShell 輸出解析 SYSVOL|rc=<n>|read=<pct>。

    ★ 回傳 (rc, read_pct)；解析不到回 (None, None)。
    """
    import re as _re
    m = _re.search(r"SYSVOL\|rc=(-?\d+)\|read=(-?[\d.]+)",
                   out or "")
    if not m:
        return None, None
    try:
        return int(m.group(1)), float(m.group(2))
    except ValueError:
        return None, None


def audio_get_system_volume():
    """讀遠端 Windows 的「音訊端點主音量」（0..100）。回傳 (ok, pct_or_message)。"""
    try:
        if TRANSPORT == "ssh":
            out = ssh_run("__PS__" + SYSTEM_VOL_GET_PS, timeout=90)
        else:
            out = run_ps(SYSTEM_VOL_GET_PS, timeout=90)
    except Exception as e:  # noqa: BLE001
        return False, str(e)
    import re as _re
    m = _re.search(r"SYSVOLGET\|read=(-?[\d.]+)", out or "")
    if not m:
        return False, (out or "").strip()[:120] or "unknown"
    try:
        pct = float(m.group(1))
    except ValueError:
        return False, "bad pct"
    if pct < 0:
        return False, "no endpoint"
    return True, pct


def audio_set_system_volume(pct):
    """設定遠端 Windows 的「音訊端點主音量」（0..100）。

    ★ MediaPlayer.Volume（應用音量）與這個（系統主音量）是相乘的：
      實際響度 ≈ 應用音量 × 系統音量
    → 拉桿只管前者；後者太低時就會「100% 也沒比較大聲」。

    ★ 一定要「寫入後回讀」確認：
      waveOut 路徑就是因為只看 rc=0 而誤報成功（實際沒變）。
      現在以回讀值為準：回讀與目標差 >2% → 視為失敗。

    回傳 (ok, message)。
    """
    try:
        pct = int(max(0, min(100, round(float(pct)))))
    except (TypeError, ValueError):
        return False, "bad pct"
    ps = SYSTEM_VOL_PS.replace("__PCT__", str(pct))
    try:
        if TRANSPORT == "ssh":
            out = ssh_run("__PS__" + ps, timeout=90)
        else:
            out = run_ps(ps, timeout=90)
    except Exception as e:  # noqa: BLE001
        return False, str(e)
    rc, read_pct = _parse_sysvol(out)
    if rc is None:
        return False, (out or "").strip()[:160] or "unknown"
    if rc != 0:
        return False, "SetMasterVolumeLevelScalar rc=%d" % rc
    if read_pct is None or read_pct < 0:
        return False, "readback failed"
    if abs(read_pct - pct) > 2:
        # ★ 寫入沒有生效 → 不要報成功
        return False, ("set %d%% but readback=%.0f%%" % (pct, read_pct))
    return True, "system_volume=%.0f%%" % read_pct


def _remote_audio_reset(stop_path=None, volume=None):
    """★ 一次遠端呼叫就完成「停止舊播放 + 清理殘留 + 設定音量」★

    ★★ 為什麼要合併成一次（實測延遲的主因）：
      原本 audio_stop 會做三趟獨立的遠端呼叫：
        1. _remote_write_stop_flag      → 5.54s
        2. _remote_kill_playback        → 3.55s
        3. _remote_cleanup_play_scripts → 3.51s
      每一趟都是一次 impacket atexec RPC（建立遠端工作 → 執行 → 收結果），
      固定成本就是 ~3.5 秒。
      三趟串起來 = 12.6 秒，再加 sleep(1.5) → audio_stop 實測 19.55 秒。
      ★ 而 audio_play 每次都會先呼叫 audio_stop → 「按了沒反應」的元兇。

      合併成一趟 → 只付一次 ~3.5 秒的 RPC 成本 → 延遲砍掉約 3 倍。
      遠端 PowerShell 是一串用 ; 串起來的陳述句，順序執行，
      語意跟原本三趟完全一樣。

    ★ 音量也一起寫：
      原本 _remote_write_volume 又是一趟 atexec（+3.5s）。
      現在跟 stop flag 同一趟送出 → 播放前不用再等。

    回傳 (ok, message)
    """
    sf = stop_path or _AUDIO_STATE.get("stopfile") or STOP_FLAG
    # ── 步驟 0：用 smb 寫 stop flag 與狀態檔 ──
    # ★ 為什麼這兩行不放在後面的 PowerShell 裡：
    #   atexec + Set-Content 寫進遠端 Temp 目錄 → 觸發 Defender 即時掃描
    #   → 實測多花 2 秒（5.57s vs 3.55s）。
    #   改用 smbclient put（0.05 秒）→ 直接省下 2 秒。
    #   ★ 這是「停止」按鈕的第一個動作，也是使用者的第一個等待點。
    write_remote_text(sf, "stop")
    write_remote_text(STATE_FILE, "STOPPED stopflag")

    # ── 組出 PowerShell（剩下的遠端動作）──
    parts = []
    # 2) 殺掉所有播放器行程
    parts.append(
        "Get-CimInstance Win32_Process -Filter \"Name='powershell.exe'\" | "
        "Where-Object { $_.ProcessId -ne $PID -and "
        "$_.CommandLine -match 'oc_play_[0-9a-f]+\\.ps1' } | "
        "ForEach-Object { Stop-Process -Id $_.ProcessId -Force "
        "-ErrorAction SilentlyContinue; Write-Output ('KIL ' + $_.ProcessId) };")
    # 3) 清掉殘留腳本與排程工作
    parts.append(
        f"Get-ChildItem -LiteralPath '{REMOTE_TEMP}' -Filter 'oc_play_*' "
        "-ErrorAction SilentlyContinue | "
        "ForEach-Object { Remove-Item -LiteralPath $_.FullName -Force "
        "-ErrorAction SilentlyContinue };")
    parts.append(
        "Get-ScheduledTask -TaskName 'OpenClawPlay_*' "
        "-ErrorAction SilentlyContinue | "
        "ForEach-Object { Unregister-ScheduledTask -TaskName $_.TaskName "
        "-Confirm:$false -ErrorAction SilentlyContinue };")
    # 4) 音量（同趟送出，省一趟 RPC）
    if volume is not None:
        try:
            vol = max(0.0, min(1.0, float(volume)))
        except (TypeError, ValueError):
            vol = None
        if vol is not None:
            parts.append(
                f"Set-Content -LiteralPath '{VOL_FILE}' -Value '{vol}' -Encoding ascii;")

    ps = "".join(parts)
    try:
        if TRANSPORT == "ssh":
            out = ssh_run("__PS__" + ps, timeout=90)
        else:
            # ★ run_ps 用 -EncodedCommand（base64）→ 引號 / $ / 重導向都不會被拆
            out = atexec(
                "powershell -NoProfile -WindowStyle Hidden -EncodedCommand "
                + base64.b64encode(ps.encode("utf-16-le")).decode(), timeout=90)
    except Exception as e:  # noqa: BLE001
        sys.stderr.write("[pc-remote] audio reset failed: %s\n" % e)
        return False, str(e)
    killed = len([l for l in (out or "").splitlines() if l.startswith("KIL ")])
    _AUDIO_STATE["stopfile"] = None
    _AUDIO_STATE["psfile"] = None
    _AUDIO_STATE["title"] = None
    if volume is not None:
        try:
            _AUDIO_STATE["volume"] = max(0.0, min(1.0, float(volume)))
        except (TypeError, ValueError):
            pass
    return True, ("stopped (killed=%d)" % killed)


def _remote_write_stop_flag(path):
    """在遠端寫 stop flag。

    ★ 為什麼不能用 cmd.exe /c echo stop > file：
      實測 .79 → cmd.exe 的 > 重導向經 atexec 的 argv 處理後引號被吃掉
      → 檔案根本沒產生（NT_STATUS_NO_SUCH_FILE）
      → 播放器永遠等不到 stop → 每次播放都留下永久行程 → 疊播 + 風扇狂轉。
      → 改用 PowerShell Set-Content -LiteralPath（實測成功）。

    ★ 註：這條路徑只留給「只想寫 flag、不想順便清理」的情況。
      播放流程已改用 _remote_audio_reset（一趟完成全部，延遲低很多）。
    """
    # ★ 同時把狀態檔標成 STOPPED：
    #   播放器被 Stop-Process 強制殺掉時來不及寫狀態 → 會留 'PLAYING' 假狀態。
    if TRANSPORT == "ssh":
        ssh_run("__PS__" + (
            f"Set-Content -LiteralPath '{path}' -Value 'stop' -Encoding ascii;"
            f"Set-Content -LiteralPath '{STATE_FILE}' -Value 'STOPPED stopflag' -Encoding ascii"))
    else:
        # ★ 不用 ps_quote（'' 跳脫）→ 直接用雙引號包 -LiteralPath
        run_ps(f"Set-Content -LiteralPath \"{path}\" -Value 'stop' -Encoding ascii;"
               f"Set-Content -LiteralPath \"{STATE_FILE}\" -Value 'STOPPED stopflag' -Encoding ascii")


def _remote_kill_playback():
    """把所有還活著的 oc_play_*.ps1 播放器行程殺掉。

    ★ 這是最後一道防線：
      即使 stop flag 沒送到（寫入失敗、網路中斷），
      也不能留下一個永久的 MediaPlayer 行程佔著 CPU。
    """
    killed = 0
    try:
        if TRANSPORT == "ssh":
            out = ssh_run("__PS__" + (
                "Get-CimInstance Win32_Process -Filter \"Name='powershell.exe'\" | "
                "Where-Object { $_.ProcessId -ne $PID -and "
                "$_.CommandLine -match 'oc_play_[0-9a-f]+\\.ps1' } | "
                "ForEach-Object { Stop-Process -Id $_.ProcessId -Force "
                "-ErrorAction SilentlyContinue; Write-Output ('KIL ' + $_.ProcessId) }"))
        else:
            out = run_ps(
                "Get-CimInstance Win32_Process -Filter \"Name='powershell.exe'\" | "
                "Where-Object { $_.ProcessId -ne $PID -and "
                "$_.CommandLine -match 'oc_play_[0-9a-f]+\\.ps1' } | "
                "ForEach-Object { Stop-Process -Id $_.ProcessId -Force "
                "-ErrorAction SilentlyContinue; Write-Output ('KIL ' + $_.ProcessId) }")
        killed = len([l for l in (out or "").splitlines() if l.startswith("KIL ")])
    except Exception as e:  # noqa: BLE001
        sys.stderr.write("[pc-remote] kill playback failed: %s\n" % e)
    return killed


def _remote_cleanup_play_scripts():
    """清掉遠端殘留的 oc_play_*.ps1 / oc_play_*.txt 與 OpenClawPlay_* 排程任務。

    ★ 為什麼需要：
      播放器正常結束會自己刪 .ps1（__SELFPATH__），
      但被 Stop-Process 強制殺掉時來不及刪 → 每次停止都留一個 .ps1。

    ★★ 排程任務也要清（2026-12-15 實測 .79 風扇狂轉）：
      播放器用 keep_running=True → 排程工作結束後不 Unregister
      → 每次播放留一個 OpenClawPlay_* 任務 → 實測累積 11 個
      → 這些任務檔在 Windows Defender 的掃描範圍內
      → MsMpEng 持續佔 CPU → 風扇一直轉。
      ★ 只在「停止」時清（此時本來就要殺掉播放器，不會誤殺正在播的）。
    """
    try:
        # ★ 狀態檔不要在這裡刪：
        #   audio_stop 已經把狀態寫成 STOPPED（用來對外回報「已停止」），
        #   這裡再刪掉 → /audio/status 讀不到 → 分不出「沒在播」和「剛停止」。
        #   下次播放時播放器會覆寫 → 不會殘留舊狀態。
        cleanup_ps = (
            "Get-ChildItem -LiteralPath '" + REMOTE_TEMP + "' "
            "-Filter 'oc_play_*' -ErrorAction SilentlyContinue | "
            "ForEach-Object { Remove-Item -LiteralPath $_.FullName -Force "
            "-ErrorAction SilentlyContinue };"
            "Get-ScheduledTask -TaskName 'OpenClawPlay_*' "
            "-ErrorAction SilentlyContinue | "
            "ForEach-Object { Unregister-ScheduledTask -TaskName $_.TaskName "
            "-Confirm:$false -ErrorAction SilentlyContinue }")
        if TRANSPORT == "ssh":
            ssh_run("__PS__" + cleanup_ps)
        else:
            run_ps(cleanup_ps)
    except Exception as e:  # noqa: BLE001
        sys.stderr.write("[pc-remote] cleanup play scripts failed: %s\n" % e)


def _remote_file_size(remote_path):
    """取遠端檔案大小（bytes）。不存在回傳 None。

    ★ smb 通道走 `smbclient ls` → 只要 ~0.05 秒（atexec 要 3.5 秒，
      而 atexec 每次都會喚醒 Defender → 風扇）。
    ★ ssh 通道走 -EncodedCommand 的 Get-Item。
    """
    rp = remote_path.replace(chr(92), "/")
    if len(rp) > 1 and rp[1] == ":":
        rp = rp[2:]
    rp = rp.lstrip("/")
    if TRANSPORT == "ssh":
        ps = ("$f=Get-Item -LiteralPath '%s' -ErrorAction SilentlyContinue; "
              "if($f){ Write-Output ('SIZE=' + $f.Length) }" % remote_path)
        out = ssh_run("__PS__" + ps)
        for line in (out or "").splitlines():
            if line.startswith("SIZE="):
                try:
                    return int(line[5:].strip())
                except ValueError:
                    return None
        return None
    try:
        p = subprocess.run(
            ["smbclient", f"//{WIN_IP}/C$", "-U", f"{WIN_USER}%{WIN_PASS}",
             "-c", f'ls "{rp}"'],
            capture_output=True, timeout=60)
        out = (p.stdout or b"").decode("utf-8", errors="replace")
    except (subprocess.SubprocessError, OSError):
        return None
    # smbclient ls 輸出：  <size>  <date>  <name>
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 3 and parts[0].isdigit():
            if parts[-1].lower() == rp.split("/")[-1].lower():
                return int(parts[0])
    return None


def _fetch_media_to_remote(url, uniq):
    """把音檔抓下來、推到遠端 Windows。回傳遠端路徑或 None。

    ★★ 為什麼要這樣做（實測 2026-12-16，.238）★★
      HA 的 /media/local/xxx?authSig=xxx 簽章會綁住「簽章當下的客戶端 IP」
      → .42 抓得到（HTTP 200），但遠端 Windows（.238）拿同一個 URL → 401。
      實測四種組合（遠端 Windows 端）：
        authSig + percent-encoded URL → 401
        authSig + 中文未編碼 URL      → 401
        Bearer token + percent-enc   → 200（10,001,153 bytes）
        Bearer token + 中文未編碼     → 404
      ★ 不把 HA token 丟進 Windows（安全考量）→ 改由 .42 端代理下載。
      → 遠端播放器改播「本機檔案」，完全不需要它連 HA。

    ★ 檔名用 ASCII（.mp3）→ 避開 Big5 編碼與 scp 路徑的問題。
    """
    # 1) 抓下來
    # ★★★ 檔名用「URL 的 hash」而不是隨機 uniq（2026-12-17 修正）★★★
    #   原因：每次播放都用隨機名 → 遠端每次都多一個「全新檔案」
    #   → Windows Defender 必須把這個 12MB mp3 從頭掃一次
    #   → ★ 風扇暴衝、Defender 佔 CPU（實測 .79 19:46 廣播測試時飆到最高）
    #   改成「同一個 URL → 同一個遠端檔名」→
    #     Defender 掃過一次就有快取 → 第二次播同一首不再重掃。
    #   ★ uniq 仍保留（給播放器腳本本身用），但音檔檔名改用 hash。
    media_key = hashlib.sha256(url.encode("utf-8")).hexdigest()[:16]
    remote_media = os.path.join(REMOTE_TEMP, "oc_media_%s.mp3" % media_key)
    local_media = _tmp("oc_media_%s.mp3" % media_key)
    headers = {}
    # ★★★ 先問遠端「已經有了嗎」→ 有就直接重用，★ 完全不下載、不上傳 ★★★
    #   這是省掉 Defender 重掃 12MB 的關鍵：
    #   HA 的 TTS media-source 帶 cache=true → 同一段話永遠是同一個 URL
    #   → 同一個 hash → 遠端同一個檔 → 第二次之後 0 下載、0 新檔、Defender 不動。
    try:
        _sz = _remote_file_size(remote_media)
        if _sz and _sz > 100_000:
            sys.stderr.write(
                "[pc-remote] 音檔已在遠端（重用 %s bytes，Defender 不需重掃）\n" % _sz)
            return remote_media
    except Exception:  # noqa: BLE001
        pass
    # ★★ 一定要把 URL 重新 percent-encode ★★
    #   原因（實測 2026-12-16）：HA 端把整個音檔 URL 當成 query 參數傳給
    #   /audio/play?url=...，而 urllib.parse.parse_qs 會把 %E8%8E%AB 解回
    #   中文字元 → url 裡出現非 ASCII → urllib.request 組 request line 時
    #   用 ASCII 編碼 → UnicodeEncodeError：
    #     "'ascii' codec can't encode characters in position 17-22"
    #   → 抓音檔直接失敗 → 播放器 HasAudio=False → 沒聲音、沒進度條。
    #   → 重新 quote（保留 %XX 不二次編碼）。
    url = urllib.parse.quote(url, safe=":/?&=%+@#$-_.!~*'(),")
    try:
        # ★ 不要在這裡 import urllib.request：
        #   那會讓 urllib 變成「區域變數」→ 上面那行 urllib.parse.quote
        #   會爆 UnboundLocalError:
        #     "cannot access local variable 'urllib' where it is not associated with a value"
        #   → 抓音檔直接失敗 → 500 → 沒聲音、沒進度條。
        #   → urllib.request 已在模組層級 import。
        req = urllib.request.Request(url, headers=headers)
        with _ha_urlopen(req, timeout=90) as resp:
            data = resp.read()
        if not data:
            return None
        with open(local_media, "wb") as fh:
            fh.write(data)
    except Exception as e:  # noqa: BLE001
        sys.stderr.write("[pc-remote] 抓音檔失敗: %s\n" % e)
        try:
            os.unlink(local_media)
        except OSError:
            pass
        return None
    # 2) 推到遠端（用 hash 檔名 → 同一首歌共用同一個檔 → Defender 有快取 → 不重掃）
    try:
        if TRANSPORT == "ssh":
            up = ssh_put(local_media, remote_media.replace("\\", "/"), timeout=180)
            if "ERROR" in (up or "") or "Permission denied" in (up or ""):
                return None
        else:
            remote_rel = remote_media.replace("\\", "/")[2:]
            up = subprocess.run(
                ["smbclient", f"//{WIN_IP}/C$", "-U", f"{WIN_USER}%{WIN_PASS}",
                 "-c", f'put "{local_media}" "{remote_rel}"'],
                capture_output=True, timeout=180)
            upout = (up.stdout or b"").decode("utf-8", "replace")
            if "NT_STATUS" in upout or "Error" in upout:
                sys.stderr.write("[pc-remote] 推音檔失敗: %s\n" % upout.strip())
                return None
    finally:
        try:
            os.unlink(local_media)
        except OSError:
            pass
    return remote_media


def audio_play(url, volume=None, wait=25, title=None):
    """在遠端 Windows 播放 HTTP 音檔。

    回傳 (ok, message, info)。
    volume: 0.0 = 無聲（測試用），1.0 = 最大；None = 沿用遠端音量檔
            （= 使用者的音量拉桿值，不覆寫）。

    ★ 重要：播放前一定會先停掉上一首。
      舊版每次播放都開一個新的永久行程 → 按幾次就同時播幾首。
      現在改成單一播放器：新的播放會先殺掉舊的。
    """
    if not url.lower().startswith(("http://", "https://")):
        return False, "url must be http(s)", {}
    # ★★ 先停掉上一首（避免疊播）+ 寫音量 → 合併成「一趟」遠端呼叫 ★★
    #   原本是 audio_stop(3 趟 atexec ≈ 12.6s + sleep 1.5s) 再加
    #   _remote_write_volume(1 趟 ≈ 3.5s) → 播放前光「準備」就要 17 秒。
    #   → 合併成 _remote_audio_reset 一趟 ≈ 3.5s。
    # ★ volume=None → 不寫遠端音量檔 → 播放器沿用使用者的拉桿音量。
    #   （音量拉桿寫的是同一個檔案；若廣播把它覆寫成固定值，
    #     使用者的拉桿就「對廣播不見效」—— 這正是回報的現象。）
    _remote_audio_reset(volume=volume)
    uniq = uuid.uuid4().hex[:12]
    outfile = os.path.join(REMOTE_TEMP, "oc_play_%s.txt" % uniq)
    local_out = _tmp("oc_play_%s.ps1" % uniq)
    remote_ps = os.path.join(REMOTE_TEMP, "oc_play_%s.ps1" % uniq)
    # ★★ 先抓音檔推到遠端（遠端自己抓 HA 會 401，見 _fetch_media_to_remote）★★
    remote_media = _fetch_media_to_remote(url, uniq)
    if not remote_media:
        return False, "無法取得音檔（抓取或推送失敗）", {}
    ps = (PLAY_PS.replace("__MEDIAFILE__", remote_media.replace("'", "''"))
          .replace("__VOLUME__", "" if volume is None else str(float(volume)))
          .replace("__STOPFILE__", STOP_FLAG)
          .replace("__PAUSEFILE__", PAUSE_FLAG)
          .replace("__VOLFILE__", VOL_FILE)
          .replace("__SELFPATH__", remote_ps)
          .replace("__OUTFILE__", outfile)
          .replace("__STATEFILE__", STATE_FILE))
    with open(local_out, "w", encoding="utf-8-sig") as fh:
        fh.write(ps)
    # ★ 不用自己上傳：run_in_session1_file 會把腳本用檔案傳遞的方式上傳
    #   （Windows 命令列長度上限 8191 字元，base64 會爆掉）
    try:
        run_in_session1_file(ps, wait=wait, wait_for_file=outfile,
                             name_prefix="oc_play_", uniq=uniq,
                             keep_running=True, task_prefix="OpenClawPlay_")
        info = fetch_remote_text(outfile) or ""
        del_remote(outfile)
    finally:
        try:
            os.unlink(local_out)
        except OSError:
            pass
    has_audio = "HasAudio=True" in info
    advanced = "ADVANCED=True" in info
    if has_audio and advanced:
        _AUDIO_STATE["stopfile"] = STOP_FLAG
        _AUDIO_STATE["psfile"] = remote_ps
        _AUDIO_STATE["title"] = title
        return True, "playing", {"info": info, "stopfile": STOP_FLAG}
    # 失敗 → 順便清掉，不要留垃圾
    del_remote(outfile)
    _remote_kill_playback()
    del_remote(STOP_FLAG)
    return False, info.strip() or "no response", {"info": info}


# ★ Wake-on-LAN：目標機的 MAC
#   ★ 為什麼要有這個：
#     被控的 Windows 常常自己睡著（.238 / .79 都發生過好幾次）。
#     醒來之後才能被遠端控制、播放音訊、抓 Chrome 內容。
#   ★ 目標機的 MAC 從設定檔來（不要寫死在程式裡）。
TARGET_MAC = os.environ.get("PC_TARGET_MAC", "").strip().lower()


def wake_on_lan(mac=None, repeat=5, gap=1.0):
    """送 Wake-on-LAN magic packet 喚醒遠端電腦。

    ★ 封包格式：6 個 0xFF + 16 次目標 MAC = 102 bytes，
      送 UDP port 9 與 7 到廣播位址。
    ★ 不依賴 wakeonlan/etherwake 指令（HA OS 上沒有）→ 用 raw socket 自己組。
    ★ 回傳 (ok, message, info)。
    """
    mac = (mac or TARGET_MAC or "").strip().lower()
    if not mac:
        return False, "no MAC configured (PC_TARGET_MAC)", {}
    raw = bytes.fromhex(mac.replace(":", "").replace("-", ""))
    if len(raw) != 6:
        return False, "bad MAC: %s" % mac, {}
    pkt = b"\xff" * 6 + raw * 16
    sent = 0
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        # ★ 同時送全域廣播與 subnet 廣播（有些網路只收其中一個）
        targets = [("255.255.255.255", 9), ("255.255.255.255", 7),
                   ("255.255.255.255", 9), ("255.255.255.255", 7)]
        for i in range(max(1, int(repeat))):
            for addr in targets:
                try:
                    sock.sendto(pkt, addr)
                    sent += 1
                except OSError:
                    pass
            time.sleep(float(gap))
        sock.close()
    except Exception as e:  # noqa: BLE001
        return False, "ERROR: %s" % e, {"sent": sent}
    return True, "magic packet sent", {"sent": sent, "mac": mac,
                                       "bytes": len(pkt)}


def audio_pause(paused=True):
    """暫停／繼續遠端播放。

    ★ 做法：寫／刪「暫停旗標檔」，播放器每 500ms 看一次。
      - paused=True  → 建立旗標 → 播放器呼叫 MediaPlayer.Pause()
      - paused=False → 刪掉旗標 → 播放器呼叫 MediaPlayer.Play()
    ★ 為什麼不用行程訊號 / 遠端 API：
      遠端播放器在 console session 1、呼叫端在 .42，
      沒有共用的 IPC；檔案是唯一跨主機又不需常駐腳本的做法。
    ★ 寫旗標用 write_remote_text（smb put 0.05 秒 / scp），
      不走 atexec（3.5 秒）→ 按下去立刻有反應。
    """
    try:
        if paused:
            ok = write_remote_text(PAUSE_FLAG, "1")
            return ok, ("paused" if ok else "pause failed")
        # 繼續 → 刪掉旗標
        try:
            del_remote(PAUSE_FLAG)
        except Exception:  # noqa: BLE001
            pass
        return True, "resumed"
    except Exception as e:  # noqa: BLE001
        return False, "ERROR: %s" % e


def audio_stop(stopfile=None, quiet=False):
    """停止遠端播放。

    ★ 三層保險（任一層成功就停）：
      1. 寫 stop flag（正常路徑，播放器自己收尾 → 零殘留）
      2. 直接殺掉播放器行程（flag 寫入失敗時的備援）
      3. 清掉 flag 檔

    ★ 舊版只做第 1 層，而且用 cmd.exe 重導向 → 靜靜失敗 → 停不掉。
    """
    sf = stopfile or _AUDIO_STATE.get("stopfile") or STOP_FLAG
    # ★★ 一趟完成：寫 stop flag + 殺播放器 + 清殘留 ★★
    #   原本是三趟獨立的 atexec RPC（每趟 ~3.5s）→ 12.6s
    #   再加 time.sleep(1.5) → 實測 audio_stop 整整 19.55 秒。
    #   「停止」按下去要等 20 秒 = 使用者感覺就是「沒反應」。
    ok, _msg = _remote_audio_reset(stop_path=sf)
    # 刪 stop flag（本地端走 smb 讀寫，很快）
    try:
        del_remote(sf)
    except Exception:  # noqa: BLE001
        pass
    if not quiet:
        return True, ("stopped" if ok else "stopped (forced)")
    return True, "stopped"


def _read_remote_state_file():
    """讀遠端播放器狀態檔（回傳字串或 None）。

    ★ 狀態檔內容格式（播放器自己寫，ascii）：
      PLAYING <position_sec> <remain_sec>
      ENDED <position_sec>
      STOPPED stopflag
      FAIL <message>
    """
    try:
        if TRANSPORT == "ssh":
            tmp = _tmp("oc_state.txt")
            if not ssh_get(STATE_FILE.replace("\\", "/"), tmp):
                return None
            with open(tmp, "rb") as fh:
                raw = fh.read()
            try:
                os.unlink(tmp)
            except OSError:
                pass
            return raw.decode("utf-8", "replace").strip()
        rp = STATE_FILE.replace("\\", "/")
        if len(rp) > 1 and rp[1] == ":":
            rp = rp[2:]
        rp = rp.lstrip("/")
        local = _tmp("oc_state.txt")
        if os.path.exists(local):
            os.unlink(local)
        subprocess.run(
            ["smbclient", f"//{WIN_IP}/C$", "-U", f"{WIN_USER}%{WIN_PASS}",
             "-c", f'get "{rp}" "{local}"'],
            capture_output=True, timeout=60)
        if not os.path.exists(local):
            return None
        with open(local, "rb") as fh:
            raw = fh.read()
        return raw.decode("utf-8", "replace").strip()
    except Exception:  # noqa: BLE001
        return None


def audio_status():
    """遠端音訊狀態。

    ★ 判定「還在不在播」改讀播放器自己寫的狀態檔，
      不再用 session-0 WMI 枚舉行程：
        - 舊做法（Get-CimInstance 數行程）常常回 0 → 明明在播卻說沒播，
          而且 atexec 每次約 3.5 秒 → /audio/status 很慢。
        - 狀態檔由播放器本人每 500ms 更新 → 一定準、而且快。
    """
    state_raw = _read_remote_state_file()
    paused = False
    position = None
    duration = None
    if state_raw:
        parts = state_raw.split()
        head = parts[0].upper() if parts else ""
        if head == "PLAYING":
            playing = True
        elif head == "PAUSED":
            # ★ PAUSED：遠端播放器被暫停旗標停住
            #   → playing 仍算 True（音訊沒停，只是暫停）
            #   → 否則 HA 端會顯示 idle，暫停鍵變成「播放」
            playing = True
            paused = True
        elif head in ("ENDED", "STOPPED", "FAIL"):
            playing = False
            _AUDIO_STATE["stopfile"] = None
            _AUDIO_STATE["title"] = None
        else:
            playing = bool(_AUDIO_STATE.get("stopfile"))
        # ★ 解析 position / duration（狀態檔格式：<STATE> <pos> <remain>）
        #   duration = pos + remain
        if len(parts) >= 3:
            try:
                position = float(parts[1])
                remain = float(parts[2])
                duration = position + remain
            except ValueError:
                position = None
                duration = None
    else:
        # 讀不到狀態檔（沒在播、或遠端暫時連不上）
        playing = bool(_AUDIO_STATE.get("stopfile"))
    return {
        "playing": playing,
        "paused": paused,
        "title": _AUDIO_STATE.get("title") if playing else None,
        "position": position,
        "duration": duration,
        # ★ 保留原始字串（相容舊用法）
        "position_raw": state_raw,
    }


# ★ HA 音檔解析（把 media-source:// 變成可公開 GET 的 URL）★
#
# 為什麼需要這一層：
#   HA 的 /media/local/xxx 需要認證。WS media_source/resolve_media 會回
#   「/media/local/xxx?authSig=...」—— 簽章讓任何人 GET 就能拿音檔，
#   不需要把 HA token 給遠端 Windows。
#   簽章 6 小時後過期 → 每次播放都重新解析，不要快取。
HA_BASE = os.environ.get("PC_HA_BASE", "")
# ★ client_id：建立 refresh token 時用的那個（HA 會比對）。
#   留空 → 程式會自己試候選（見 _ha_client_id_candidates）。
HA_CLIENT_ID = os.environ.get("PC_HA_CLIENT_ID", "")
HA_TOKEN_FILE = os.environ.get("PC_HA_TOKEN_FILE", "/app/ha_token.json")
HA_TOKEN_CANDIDATES = [HA_TOKEN_FILE, "/app/ha_token.json"]

# ★★ SSL：HA OS 的 HTTPS 是「自簽憑證 + 私有 Root CA」★★
#   實測（某台 HA OS 機器，2026-12-16）：
#     urllib.request.urlopen("https://<HA 位址>:8123/...")
#     → URLError: [SSL: CERTIFICATE_VERIFY_FAILED]
#       self-signed certificate in certificate chain
#   → HA OS 只開 HTTPS（8123 的 http 沒在監聽）→ 沒有這段就完全連不上 HA。
#   ★ 優先做法：掛載 supervisor 的 /ssl（config.yaml 需加 map: - ssl:ro），
#     從裡面拿 ha_root_ca.crt 當 CA bundle → 憑證「有驗證」而不是關掉驗證。
#   ★ 拿不到 CA 檔時才退回「不驗證」（僅限區網自簽環境的最後手段）。
HA_CA_CANDIDATES = [
    "/ssl/ha_root_ca.crt",
    "/ssl/fullchain.pem",
    "/ssl/homeassistant.crt",
]
_SSL_CTX_CACHE = {}


def _ha_ssl_context():
    """回傳 urllib / socket 用的 SSL context（能驗證 HA OS 的自簽憑證）。

    ★ 快取結果（建立 context 要讀檔，之後每次請求都重建太慢）。
    """
    if "ctx" in _SSL_CTX_CACHE:
        return _SSL_CTX_CACHE["ctx"]
    ctx = None
    try:
        import ssl
        ctx = ssl.create_default_context()
        loaded = False
        for path in HA_CA_CANDIDATES:
            try:
                if os.path.exists(path):
                    ctx.load_verify_locations(path)
                    loaded = True
                    break
            except OSError:
                continue
        if not loaded:
            # ★ 沒有 CA 檔 → 不驗證（自簽環境的最後手段）
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
    except Exception:  # noqa: BLE001
        ctx = None
    _SSL_CTX_CACHE["ctx"] = ctx
    return ctx


def _ha_urlopen(req, timeout=30):
    """開啟 URL（https 時套用 _ha_ssl_context）。

    ★ 統一入口：所有對 HA 的請求都要走這裡，
      否則自簽憑證環境會全部 CERTIFICATE_VERIFY_FAILED。
    """
    ctx = _ha_ssl_context()
    if ctx is None:
        return urllib.request.urlopen(req, timeout=timeout)
    return urllib.request.urlopen(req, timeout=timeout, context=ctx)


# ★ 換 token 成功後記住 (端點, client_id)，下次直接用 → 不用每次都重試。
_HA_TOKEN_CACHE = {"key": None, "token": None, "endpoint": None}


def _ha_refresh_token():
    """讀出 HA refresh token（token 檔）。"""
    for path in HA_TOKEN_CANDIDATES:
        try:
            with open(path) as fh:
                return json.load(fh)["refresh_token"]
        except (OSError, KeyError, ValueError):
            continue
    return ""


def _ha_endpoint_candidates():
    """候選的 /auth/token 端點（依序嘗試）。

    ★ PC_HA_BASE 可以用逗號分隔多個網址（依序嘗試）。
      原因：HA 的 /auth/token 會比對 client_id，
      而 client_id 要跟建立 refresh token 時用的完全一致。
      → 讓使用者/entrypoint 把「當初建立 token 用的網址」一起列進來最直接。
    """
    out = []
    for raw in HA_BASE.split(","):
        u = raw.strip().rstrip("/")
        if u and u not in out:
            out.append(u)
    for c in ("http://homeassistant:8123", "http://127.0.0.1:8123"):
        if c not in out:
            out.append(c)
    return out


def _ha_client_id_candidates():
    """候選的 client_id（依序嘗試）。

    ★★ 為什麼 client_id 這麼挑剔（實測 .42，2026-12-15）：
      HA 的 /auth/token 會比對 client_id 跟「這個 refresh token 當初是
      用哪個 client_id 建立的」。對不上 → 400 invalid_request。
      實測（refresh token 是用 HA 的實際位址建立的）：
        client_id=<HA 的實際位址>/  -> OK
        client_id=http://homeassistant:8123/    -> 400
        client_id=http://homeassistant.local:8123/ -> 400
      ★ 而且「端點網址」與「client_id」是兩個獨立的东西：
        用 http://<HA 位址>/auth/token 當端點、
        配任何 client_id 都會比對成功。
      → 所以兩邊都要各自嘗試（_ha_token_attempts）。
    """
    out = []
    if HA_CLIENT_ID:
        out.append(HA_CLIENT_ID)
    if HA_BASE:
        out.append(HA_BASE.rstrip("/") + "/")
    # ★ external_url 也算一種 client_id 候選
    #   （HA 建立的 refresh token 通常就是用 external_url 當 client_id）
    ext = _HA_TOKEN_CACHE.get("external_url")
    if ext:
        out.append(ext.rstrip("/") + "/")
    # ★ 端點網址本身通常就是正確的 client_id
    #   （refresh token 多半是用「當時能連到 HA 的那個網址」建立的）
    for ep in _ha_endpoint_candidates():
        c = ep.rstrip("/") + "/"
        if c not in out:
            out.append(c)
    # ★★ 本機所有 IP 也都試一遍（通用解法，不需要使用者設定任何選項）：
    #   HA 的 refresh token 與 client_id 綁定，只有「建立時用的那個網址」會通過
    #   （實測：只有 <HA 位址>/ 過，
    #     http://homeassistant:8123/ 與 http://172.30.32.1:8123/ 都回 400）。
    #   而 add-on 是 host_network: true → 容器看得到 host 的所有網路介面
    #   → 把本機 IP 全部列出來當 client_id 候選，總會有一個對。
    for ip in _local_ips():
        for port in (8123,):
            c = f"http://{ip}:{port}/"
            if c not in out:
                out.append(c)
    # 固定常見的兩個
    for c in ("http://homeassistant:8123/", "http://127.0.0.1:8123/"):
        if c not in out:
            out.append(c)
    seen = set()
    uniq = []
    for c in out:
        if c and c not in seen:
            seen.add(c)
            uniq.append(c)
    return uniq


def _local_ips():
    """列出本機所有 IP 位址（不含 loopback）。

    ★ 用途：當作 HA OAuth client_id 的候選
      （HA 的 refresh token 與建立時的 client_id 綁定，
        見 _ha_client_id_candidates）。
    """
    import socket
    ips = []
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None,
                                       socket.AF_INET):
            ip = info[4][0]
            if ip and not ip.startswith("127.") and ip not in ips:
                ips.append(ip)
    except Exception:  # noqa: BLE001
        pass
    # 補上常見的網路介面（getaddrinfo 常常漏掉）
    # ★ 用 `ip -4 addr show` 解析（實測 .42：/proc/net/fib_trie 的格式
    #   在這個環境抓不到 host 的 HA 內網 IP，但 ip addr 有）。
    try:
        out = subprocess.run(["ip", "-4", "addr", "show"],
                             capture_output=True, timeout=10)
        for line in (out.stdout or b"").decode("utf-8", "replace").splitlines():
            line = line.strip()
            if line.startswith("inet "):
                ip = line.split()[1].split("/")[0]
                if ip and not ip.startswith("127.") and ip not in ips:
                    ips.append(ip)
    except Exception:  # noqa: BLE001
        pass
    # ★ 再補 fib_trie（有些環境 ip 指令不存在）
    try:
        with open("/proc/net/fib_trie") as fh:
            for line in fh:
                line = line.strip()
                if line.startswith("|--") and "/32 host LOCAL" in line:
                    ip = line.split()[0]
                    if ip and not ip.startswith("127.") and ip not in ips:
                        ips.append(ip)
    except Exception:  # noqa: BLE001
        pass
    return ips


def _ha_external_url():
    """讀出 HA 的 external_url（best-effort）。

    ★ /api/config 需要認證（實測回 401），拿不到就回空字串，
      反正 client_id 候選還有別的來源（見 _ha_client_id_candidates）。
    """
    import urllib.request
    # ★ 用「目前已取得的 token」就好，不要在這裡再換一次 token
    #   → 否則 _ha_access_token → _ha_client_id_candidates → _ha_external_url
    #     → _ha_access_token → 無限遞迴（踩過了）。
    tok = _HA_TOKEN_CACHE.get("token")
    if not tok:
        return ""
    for base in _ha_endpoint_candidates():
        try:
            req = urllib.request.Request(
                f"{base}/api/config",
                headers={"Authorization": f"Bearer {tok}"})
            with _ha_urlopen(req, timeout=10) as resp:
                data = json.loads(resp.read().decode())
            url = data.get("external_url") or ""
            if url:
                return url
        except Exception:  # noqa: BLE001
            continue
    return ""


def _ha_token_attempts():
    """產生 (端點, client_id) 的嘗試配對。

    ★ 端點與 client_id 各自獨立嘗試（理由見 _ha_client_id_candidates）。
    """
    pairs = []
    for ep in _ha_endpoint_candidates():
        for cid in _ha_client_id_candidates():
            pairs.append((ep, cid))
    # 端點固定、client_id 換 → 反過來也加一輪（有些環境只有這組對）
    for cid in _ha_client_id_candidates():
        for ep in _ha_endpoint_candidates():
            if (ep, cid) not in pairs:
                pairs.append((ep, cid))
    return pairs


def _ha_access_token():
    """用 refresh token 換 HA access token。

    ★ 用 urllib 而不是 curl：
      Alpine base image 沒有 curl（而且 subprocess 呼叫外部指令較慢）。
    ★ 依序試多組 (端點, client_id)，成功的組合會被記住。
    """
    import urllib.request
    import urllib.parse
    rt = _ha_refresh_token()
    if not rt:
        return None
    # ★ 先試上次成功的組合（省掉重複的 400 往返）
    if _HA_TOKEN_CACHE["key"]:
        ep, cid = _HA_TOKEN_CACHE["key"]
        tok = _ha_try_token(ep, cid, rt)
        if tok:
            _HA_TOKEN_CACHE["token"] = tok
            return tok
    for ep, cid in _ha_token_attempts():
        tok = _ha_try_token(ep, cid, rt)
        if tok:
            _HA_TOKEN_CACHE["key"] = (ep, cid)
            _HA_TOKEN_CACHE["token"] = tok
            _HA_TOKEN_CACHE["endpoint"] = ep
            # ★ 順便記下 external_url（當 client_id 候選，下次換 token 用得到）
            if not _HA_TOKEN_CACHE.get("external_url"):
                try:
                    import urllib.request as _ur
                    req = _ur.Request(f"{ep}/api/config",
                                      headers={"Authorization": f"Bearer {tok}"})
                    with _ur.urlopen(req, timeout=8) as resp:
                        _d = json.loads(resp.read().decode())
                    _u = _d.get("external_url") or ""
                    if _u:
                        _HA_TOKEN_CACHE["external_url"] = _u
                except Exception:  # noqa: BLE001
                    pass
            return tok
    return None


def _ha_try_token(endpoint, client_id, refresh_token):
    """試一組 (端點, client_id) 換 token。回傳 token 或 None。"""
    import urllib.request
    import urllib.parse
    try:
        body = urllib.parse.urlencode({
            "grant_type": "refresh_token",
            "client_id": client_id,
            "refresh_token": refresh_token,
        }).encode()
        req = urllib.request.Request(
            f"{endpoint}/auth/token", data=body, method="POST")
        with _ha_urlopen(req, timeout=20) as resp:
            tok = json.loads(resp.read().decode()).get("access_token")
        return tok or None
    except Exception:  # noqa: BLE001
        return None


def _ha_ws_call(command, **kwargs):
    """直接用 WebSocket 呼叫 HA 的 WS API（不依賴外部模組）。

    ★ 為什麼內嵌：
      原本是 import ha_ws42b（放在 .70 的 workspace/tools/）。
      搬到 .42 的 add-on 容器後，那個路徑不存在 → 必須自帶。
      ★ 只用到 media_source/resolve_media 一個指令，所以只實作最小的 client。

    回傳 WS 的 result（dict）。
    """
    import socket
    import urllib.parse
    import urllib.request
    token = _ha_access_token()
    if not token:
        raise RuntimeError("no HA access token")
    # ★ 用「能成功換到 token 的那個端點」來連 WS
    #   （_ha_access_token 會把成功的端點記在 _HA_TOKEN_CACHE["endpoint"]）
    base = (_HA_TOKEN_CACHE["endpoint"] or HA_BASE).rstrip("/")
    if not base:
        base = "http://homeassistant:8123"
    host = base.split("//")[-1].split(":")[0]
    port = int(base.rsplit(":", 1)[-1]) if ":" in base else 8123
    # ★★ wss:// 支援（HA OS 的 HTTPS 環境）★★
    #   實測（某台 HA OS 機器，2026-12-16）：HA OS 只開 HTTPS，
    #   而原本的實作只有明文 socket → https 端點連 WS 會失敗
    #   （用 TLS 連到明文 port → handshake 直接斷）。
    is_tls = base.startswith("https://")
    key = base64.b64encode(os.urandom(16)).decode()
    sock = socket.create_connection((host, port), timeout=20)
    if is_tls:
        # ★ 用 _ha_ssl_context() → 能驗證 HA OS 的自簽憑證
        ctx = _ha_ssl_context()
        if ctx is None:
            import ssl as _ssl
            ctx = _ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = _ssl.CERT_NONE
        sock = ctx.wrap_socket(sock, server_hostname=host)
    try:
        sock.send((
            f"GET /api/websocket HTTP/1.1\r\nHost: {host}:{port}\r\n"
            "Upgrade: websocket\r\nConnection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n"
            f"Authorization: Bearer {token}\r\n\r\n").encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = sock.recv(4096)
            if not chunk:
                raise RuntimeError("handshake closed")
            buf += chunk
        head, _, rest = buf.partition(b"\r\n\r\n")
        if b"101" not in head.split(b"\r\n", 1)[0]:
            raise RuntimeError("ws handshake failed")

        def send(obj):
            data = json.dumps(obj).encode()
            mask = os.urandom(4)
            n = len(data)
            if n < 126:
                h = bytes([0x81, 0x80 | n])
            elif n < 65536:
                h = bytes([0x81, 0x80 | 126]) + n.to_bytes(2, "big")
            else:
                h = bytes([0x81, 0x80 | 127]) + n.to_bytes(8, "big")
            sock.sendall(h + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))

        def read_frame():
            nonlocal rest
            def rd(n):
                nonlocal rest
                while len(rest) < n:
                    c = sock.recv(65536)
                    if not c:
                        raise RuntimeError("closed")
                    rest += c
                out, rest = rest[:n], rest[n:]
                return out
            h = rd(2)
            ln = h[1] & 0x7F
            if ln == 126:
                ln = int.from_bytes(rd(2), "big")
            elif ln == 127:
                ln = int.from_bytes(rd(8), "big")
            if h[1] & 0x80:
                rd(4)
            return json.loads(rd(ln).decode("utf-8", "replace"))

        send({"type": "auth", "access_token": token})
        for _ in range(5):
            res = read_frame()
            if res.get("type") == "auth_ok":
                break
            if res.get("type") == "auth_invalid":
                raise RuntimeError("HA auth invalid")

        msg_id = 1
        send({"id": msg_id, "type": command, **kwargs})
        while True:
            res = read_frame()
            if res.get("id") != msg_id:
                continue
            if not res.get("success"):
                raise RuntimeError(json.dumps(res.get("error"), ensure_ascii=False))
            return res.get("result")
    finally:
        try:
            sock.close()
        except OSError:
            pass


def _lan_ha_base():
    """回傳遠端 Windows 連得到的 HA 位址（例：http://<HA 位址>:8123）。

    ★ 為什麼不能直接用 http://homeassistant:8123：
      那是「容器之間」用的名稱，遠端 Windows 解析不到。
    ★ 優先序：
      1. PC_HA_BASE（使用者明確設定）→ 最可靠
      2. 本機的「區網 IP」（排除 172.30.x 這類 docker 內部網段）
      3. 換到 token 的那個 endpoint（可能是 homeassistant:8123，不理想但可用）
    """
    explicit = (HA_BASE or "").strip()
    if explicit:
        # 可能是逗號分隔多個 → 取第一個
        first = explicit.split(",")[0].strip().rstrip("/")
        if first:
            return first
    # 本機區網 IP
    for ip in _local_ips():
        # 排除 docker / 內部網段（172.16-31.x 是 docker 預設 bridge）
        if ip.startswith("172.1") or ip.startswith("172.2") or ip.startswith("172.3"):
            continue
        if ip.startswith("10.") or ip.startswith("192.168."):
            return "http://%s:8123" % ip
    # 退而求其次
    ep = (_HA_TOKEN_CACHE.get("endpoint") or "").rstrip("/")
    if ep:
        return ep
    return "http://homeassistant:8123"


def _ha_base_for_clients():
    """回傳「遠端 Windows 連得到」的 HA 位址（保留 https://）。

    ★ 與 _lan_ha_base 的差別：
      _lan_ha_base 是「add-on 自己連 HA」用的（容器內 → 走 http://homeassistant:8123 最快）。
      這裡是「音檔 URL 要給遠端 Windows 用」用的 → 必須是區網 IP + 對外協定。
    ★ 為什麼要保留 https：
      HA OS 只對外開 HTTPS（8123 的 http 未監聽）
      → 若補成 http://<ip>:8123 → 遠端 Windows 取音檔會連線失敗。
    ★ 音檔的 authSig 只涵蓋「路徑」→ 換主機不影響驗簽。
    """
    explicit = (HA_BASE or "").strip()
    if explicit:
        first = explicit.split(",")[0].strip().rstrip("/")
        if first:
            return first
    # 換到 token 的端點（最可靠：它一定連得到）
    ep = (_HA_TOKEN_CACHE.get("endpoint") or "").rstrip("/")
    if ep.startswith("https://"):
        return ep
    # 本機區網 IP → 沿用 endpoint 的協定
    scheme = "https" if ep.startswith("https://") else "http"
    for ip in _local_ips():
        if ip.startswith("172.1") or ip.startswith("172.2") or ip.startswith("172.3"):
            continue
        if ip.startswith("10.") or ip.startswith("192.168."):
            return "%s://%s:8123" % (scheme, ip)
    return ep or "http://homeassistant:8123"


def resolve_ha_media(media_id):
    """把 media-source:// ID 解析成可公開 GET 的 URL。

    回傳 (ok, url_or_message)。

    ★ HA 沒有 media_source 的 REST 端點，只有 WS
      （media_source/resolve_media）→ 走 WebSocket。
    """
    if not media_id or not media_id.startswith("media-source://"):
        return False, "not a media-source id"
    try:
        data = _ha_ws_call("media_source/resolve_media",
                            media_content_id=media_id)
    except Exception as e:  # noqa: BLE001
        return False, "resolve failed: %s" % e
    path = (data or {}).get("url") or ""
    if not path:
        return False, (data or {}).get("message") or "no url"
    if path.startswith("http"):
        return True, path
    # ★★★ 關鍵修正（實測 .42，2026-12-15）★★★
    #   HA 的 resolve_media 只回「相對路徑」（例：/api/tts_proxy/xxx.mp3），
    #   必須自己補上主機 → 這裡絕對不能用空的 HA_BASE。
    #   ★ 為什麼 HA_BASE 會是空的：
    #     add-on 選項 ha_base_url 預設是空字串，而且 Supervisor 未必持久化
    #     設定值 → 容器裡 PC_HA_BASE="" 是常態。
    #   ★ 正確做法：用「實際換到 access token 的那個端點」
    #     (_HA_TOKEN_CACHE["endpoint"]) —— 那一定是對的 HA 位址，
    #     因為 token 只有端點正確時才換得到。
    #   ★ 沒換到 token 時（endpoint 為 None）→ 退回 HA_BASE / 猜測值。
    # ★★★ 音檔 URL 的主機必須是「遠端 Windows 連得到」的位址 ★★★
    #   HA 的 resolve_media 只回相對路徑（例：/media/local/xxx.mp3?authSig=...），
    #   主機要自己補。
    #   ★ 踩坑（實測 .42，2026-12-15）：
    #     補上 http://homeassistant:8123 → WS 端完全正常（容器間可連），
    #     但遠端 Windows 連不到那個名稱 → 音檔下載失敗 → 播放 2.6 秒就 ENDED，
    #     使用者只會覺得「播不到」。
    #   ★ 簽章 authSig 只涵蓋「路徑」→ 換主機不影響驗簽 → 可以放心用區網 IP。
    base = _ha_base_for_clients()
    return True, base + path


# ★ 台灣國語（TTS）預設聲音
#   HA 的 edge_tts 整合（config/custom_components/edge_tts）支援台灣國語：
#     zh-TW-HsiaoChenNeural（女聲）、zh-TW-HsiaoYuNeural（女聲）、zh-TW-YunJheNeural（男聲）
#   ★ 為什麼在 daemon 端指定 voice：
#     media-source://tts/<engine>?message=..&language=<voice> 會直接帶進 TTS 的 options，
#     不需要改 HA 的設定檔、不需要重啟 HA → 使用者想換聲音隨時可換。
DEFAULT_TTS_VOICE = os.environ.get("PC_TTS_VOICE", "zh-TW-HsiaoChenNeural")


def broadcast_tts(text, engine="tts.edge_tts", volume=None, voice=None):
    """把一段文字用 HA 的 TTS 轉成音檔，在遠端喇叭廣播。

    回傳 (ok, message)。

    ★ 為什麼走 media-source://tts/<engine>：
      HA 的 TTS 就是一個 media source → media-source://tts/tts.edge_tts?message=xxx
      resolve 出來是 /api/tts_proxy/<id>.mp3
      ★ 實測：tts_proxy 的 URL 不需要認證（免 token 直接 GET 就是 http=200）
        → 遠端 Windows 不需要 HA token 就能拿到音檔。
    """
    import urllib.parse
    text = (text or "").strip()
    if not text:
        return False, "empty text"
    # ★ language=<voice> → 直接指定聲音（台灣國語）。
    #   實測 HA 能正確解析：
    #     media-source://tts/tts.edge_tts?message=測試&language=zh-TW-HsiaoChenNeural&cache=true
    voice = voice or DEFAULT_TTS_VOICE
    media_id = ("media-source://tts/%s?message=%s&language=%s&cache=true"
                % (engine, urllib.parse.quote(text), urllib.parse.quote(voice)))
    ok, url = resolve_ha_media(media_id)
    if not ok:
        return False, "resolve failed: %s" % url
    ok, msg, _info = audio_play(url, volume=volume, title=text[:40])
    if not ok:
        return False, "play failed: %s" % msg
    return True, "broadcasting: %s" % text[:60]


def _prefix_match_url(title, urls, min_len=12):
    """標題對不上時用前綴比對。

    Chrome 分頁標題常有後綴（「- YouTube - 音訊播放中」），
    History 裡的標題沒有 → 精確比對失敗。
    去掉常見後綴後再比對。
    """
    if not title:
        return ""
    cleaned = title
    for suffix in (" - 音訊播放中", " - Google Chrome", " - YouTube"):
        if cleaned.endswith(suffix):
            cleaned = cleaned[: -len(suffix)]
    # 先找完全相同的 cleaned
    if cleaned in urls:
        return urls[cleaned]
    # 再找以 cleaned 開頭的（分頁標題可能比 History 多一些字）
    for key, url in urls.items():
        if len(key) >= min_len and key.startswith(cleaned[:min_len]):
            return url
    return ""


def run_cmd(cmd):
    """跑任意指令並回讀輸出（session 0，無 GUI）。"""
    return atexec(f'cmd.exe /c "{cmd}"')


# ★ 電源動作：關機／重啟／睡眠／休眠／登出／取消
#   ★ 為什麼要有延遲（delay）：
#     關機是不可逆的（沒存檔的東西會不見）。
#     → 預設給 60 秒倒數 → 按錯還能取消（shutdown /a）。
#     → 使用者要「立刻」關才把 delay 設 0。
#   ★ 為什麼不預設 /f：
#     /f 會強制結束應用程式 → 未存檔資料直接消失。
#     → 預設不強制，讓 Windows 自己做關機流程（會提示存檔）。
POWER_ACTIONS = {
    "shutdown": "shutdown.exe /s",
    "reboot": "shutdown.exe /r",
    "off": "shutdown.exe /s /f",
    "sleep": "rundll32.exe powrprof.dll,SetSuspendState 0,1,0",
    "hibernate": "shutdown.exe /h",
    "logoff": "shutdown.exe /l",
    "cancel": "shutdown.exe /a",
}


def _count_power_events():
    """回傳最近 3 分鐘內「有程序發起關機/重啟」(ID=1074) 的事件數量。

    ★ 用 wevtutil，不要用 Get-WinEvent -FilterHashtable：
      實測（2026-12-16）在 daemon 的 run_ps 環境裡，
      Get-WinEvent -FilterHashtable @{LogName='System'; Id=1074}
      會回「找不到指定的記錄」（ERROR_RECORD_NOT_FOUND）→ 誤判成失敗，
      但 wevtutil qe 讀得到（事件明明存在）。
      → wevtutil 是原生工具，不依賴 PowerShell 的事件記錄 provider。
    """
    ps = (
        "$ErrorActionPreference='SilentlyContinue';"
        "$n = (wevtutil qe System "
        "/q:\"*[System[(EventID=1074)]][System[TimeCreated[timediff(@SystemTime) <= 180000]]]\" "
        "/f:text 2>$null | Select-String -Pattern 'Event ID: 1074').Count;"
        "Write-Output ('CNT=' + $n)"
    )
    try:
        out = run_ps(ps, timeout=45)
    except Exception as e:  # noqa: BLE001
        return -1
    out = (out or "").strip()
    m = re.search(r"CNT=(\d+)", out)
    if m:
        return int(m.group(1))
    return -1


def _verify_power_action(action="shutdown", before_count=None):
    """用事件記錄確認關機／重啟指令真的生效。

    回傳 (ok, detail)。

    ★ 為什麼需要：
      關機指令執行時遠端 session 會被中斷 → 拿不到 stdout。
      → 唯一的可靠判準是系統事件記錄 ID=1074。
    ★ 比對「執行前後的事件數量」：
      只看「有沒有 1074」不夠 → 3 分鐘內若有舊事件會誤判成成功。
      → 執行前先記下數量，執行後數量增加 → 確定是這次造成的。
    ★ 只讀事件記錄，不改任何狀態。
    """
    if action not in ("shutdown", "reboot", "off", "logoff", "hibernate"):
        # sleep / logoff / cancel 沒有 1074 事件 → 不做事件驗證
        return True, "action does not emit event 1074 (skipped verify)"
    # ★ 必須重試：事件記錄有寫入延遲
    #   實測（2026-12-16）：shutdown.exe 明明排定成功、事件 1074 也存在，
    #   但「下指令完立刻查」會查不到 → 誤判成失敗（端點回 500）。
    last = ""
    for _attempt in range(4):
        cnt = _count_power_events()
        last = "count=%s (before=%s)" % (cnt, before_count)
        if before_count is not None and cnt > before_count:
            return True, "EV1074_OK " + last
        time.sleep(3)
    return False, "EV1074_NONE " + last


def power_action(action="shutdown", delay=60):
    """對遠端 Windows 下達電源指令。

    回傳 (ok, message, info)。

    ★ 走 run_ps（-EncodedCommand）：
      這樣內層引號、$、反引號都不會被 cmd.exe / ssh 拆掉。
    ★ sleep 用 rundll32 SetSuspendState（與 session 1 播放器相同的方式）。
    """
    act = (action or "shutdown").strip().lower()
    if act not in POWER_ACTIONS:
        return False, "unknown action: %s" % act, {}
    cmd = POWER_ACTIONS[act]
    # ★ 只有需要倒數的動作（關機／重啟／登出）才加 /t
    if act in ("shutdown", "reboot", "off", "logoff"):
        try:
            d = max(0, int(delay))
        except (TypeError, ValueError):
            d = 60
        cmd += " /t %d" % d
    # ★★ 關機／重啟要附上原因註解 ★★
    #   事件記錄 ID=1074 會記下這段文字 → 事後看得出是誰發動的。
    if act in ("shutdown", "reboot", "off"):
        cmd += ' /c "OpenClaw remote control"'
    # ★★★★★ 為什麼「直接執行」而不是包在 Start-Process 裡 ★★★★★
    #   ★★ 這是關機按鈕一直沒反應的真正原因（實測 2026-12-16）★★
    #   舊寫法：
    #       Start-Process cmd.exe -ArgumentList '/c shutdown.exe /s /t 60'
    #   → PowerShell 執行完立刻結束 → SSH session 關閉
    #     → Windows OpenSSH 用 job object 把「整個 process tree」砍掉
    #     → cmd.exe 還沒跑到 shutdown.exe 就被殺
    #     → 端點回 200「ok」，但電腦完全沒反應。
    #   ★ 證據：
    #     手動測試時（PowerShell 後面還有其他指令，session 活得夠久）
    #     → 排定成功；
    #     改成直接執行 → 事件記錄 ID=1074 正確出現
    #     「The process C:\WINDOWS\system32\shutdown.exe ... on behalf of
    #      <主機名>\<使用者>」
    #   → 直接執行時，shutdown.exe 在 session 死掉前就完成系統狀態登記。
    #
    #   ★ 副作用（可接受）：
    #     關機指令執行後，這個遠端 session 會被中斷（電腦在倒數中仍會斷）
    #     → atexec / ssh 拿不到輸出 → 回傳空字串是正常的。
    #     → 所以「有沒有成功」不能靠 stdout，要靠「查事件記錄 ID=1074」。
    # ★ 執行前先記下 1074 事件數量 → 執行後比對「有沒有增加」
    before = _count_power_events() if act in (
        "shutdown", "reboot", "off", "logoff", "hibernate") else None
    try:
        raw = atexec('cmd.exe /c %s' % cmd, timeout=60)
    except Exception as e:  # noqa: BLE001
        return False, "ERROR: %s" % e, {}
    # ★ 驗證：事件記錄 ID=1074 = 「有程序發起了關機／重啟」
    #   這是唯一可靠的成功判準（stdout 會是空的）。
    ok, detail = _verify_power_action(act, before_count=before)
    info = {"action": act, "command": cmd}
    if detail:
        info["detail"] = detail
    if ok:
        return True, "power action confirmed: %s" % act, info
    # 沒驗證到 → 不要假裝成功
    return False, (raw or "no confirmation from event log"), info


def status():
    out = atexec('cmd.exe /c "query session"')
    procs = atexec('cmd.exe /c "tasklist /fo CSV | findstr /i CalculatorApp"')
    return {"sessions": out, "calc_procs": procs}


# =============================================================================
# ★ 學業提醒（study guard）
#
# 需求（Eric, 2026-12-16）：
#   「分辨 Chrome 的內容是否是學業相關的，如果不是 → 用電腦說話：
#     『請好好看書 不要再看』」
#
# ★ 為什麼全部放 daemon 端：
#   - 改 HA 端自訂整合要重啟日常使用的 HA Core → Eric 的硬規則是不准動。
#     daemon 重啟不影響 HA（Supervisor 會自己拉回來）→ 安全。
#   - TTS 廣播路徑 daemon 端本來就通（broadcast_tts → /audio/play）。
#   - 分類規則放公開版 add-on → 保持通用，不含任何使用者個人資訊。
#
# ★ 設計上的三個「不動作」優先序（寧可少講，不可亂講）：
#   1. 安靜時段（23:00-07:00 台北）→ 絕不發聲（Eric 的硬規則）。
#   2. 正在播放音訊時 → 不插話（避免蓋掉正在聽的東西）。
#   3. cooldown 內 → 不重複念（否則切一下分頁就能洗掉 cooldown）。
#   4. 分類結果是 unknown → 不動作（誤報比漏報更煩人）。
# =============================================================================

# ── 設定 ──
# ★★ 為什麼要「執行期讀檔」而不只用環境變數 ★★
#   環境變數在容器啟動時就固定了 → 改設定必須重啟 add-on。
#   實測（2026-12-16）：.42 上跑的 add-on 仍是「寫死版」entrypoint
#   （.79/.238 的 IP 與密碼寫在腳本裡），而 supervisor 的 source 目錄
#   裡的 ps_tabs.ps1 還是舊版 → 直接重建 image 會蓋掉剛修好的
#   「Chrome 全螢幕抓不到分頁」修正。
#   → 所以設定改成執行期讀 /data/study_guard_<port>.json：
#     寫完檔就生效，不用重啟容器，也不用重建 image。
#   → 環境變數仍保留作為「首次啟動的預設值」。
STUDY_GUARD_CONFIG_FILE = os.environ.get("PC_STUDY_GUARD_CONFIG_FILE", "") or (
    "/data/study_guard_%s.json" % PC_PORT)
# ★ 狀態檔（cooldown）→ /data 是 add-on 資料卷 → 容器重建後保留。
#   每個 daemon 用不同檔名（同一個容器裡有 8900 / 8901 兩個 daemon）。
STUDY_GUARD_STATE_FILE = os.environ.get("PC_STUDY_GUARD_STATE_FILE", "") or (
    "/data/pc_study_guard_state_%s.json" % PC_PORT)

# ★ 設定的預設值（環境變數 → 內建預設）
_STUDY_DEFAULTS = {
    "enabled": os.environ.get("PC_STUDY_GUARD", "off"),
    "interval": os.environ.get("PC_STUDY_GUARD_INTERVAL", "120"),
    "cooldown": os.environ.get("PC_STUDY_GUARD_COOLDOWN", "1800"),
    "quiet_start": os.environ.get("PC_STUDY_GUARD_QUIET_START", "23"),
    "quiet_end": os.environ.get("PC_STUDY_GUARD_QUIET_END", "7"),
    "message": os.environ.get("PC_STUDY_GUARD_MESSAGE", ""),
    "volume": os.environ.get("PC_STUDY_GUARD_VOLUME", ""),
    # ★ speak_interval：發聲頻率（單位：秒）→ 兩次提醒之間最短間隔。
    #   空字串代表「沒指定」→ 往下走相容邏輯（見 load_config）。
    "speak_interval": os.environ.get("PC_STUDY_GUARD_SPEAK_INTERVAL", ""),
    # ★ close_non_study：嚴苛模式 → 判定非學業時，除了發聲還「直接關閉該分頁」。
    #   預設 off → 一般監控只有聲音，關閉分頁是使用者另外開啟的開關。
    "close_non_study": os.environ.get("PC_STUDY_GUARD_CLOSE_NON_STUDY", "off"),
    "extra_study": os.environ.get("PC_STUDY_GUARD_EXTRA_STUDY", ""),
    "extra_non_study": os.environ.get("PC_STUDY_GUARD_EXTRA_NON_STUDY", ""),
}

# ★ 執行期設定（每次檢查前重讀 → 改檔即生效）
_STUDY_CFG = {}


def _truthy(value) -> bool:
    """把各種寫法轉成 True/False。"""
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in ("1", "true", "on", "yes", "enabled")


def study_guard_load_config() -> dict:
    """讀取學業提醒的設定（執行期重讀 → 改檔即生效）。

    ★ 優先序：設定檔 > 環境變數預設。
    ★ 讀檔失敗 → 用環境變數預設（不要讓 daemon 因為設定檔壞掉而整個死掉）。
    """
    cfg = dict(_STUDY_DEFAULTS)
    file_keys = set()
    # ★ data 必須先初始化：讀檔失敗時後面仍會用到（取值來源）。
    data = {}
    try:
        with open(STUDY_GUARD_CONFIG_FILE, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            file_keys = set(data.keys())
            for key in cfg:
                if key in data and data[key] is not None:
                    cfg[key] = data[key]
    except (OSError, ValueError):
        pass

    # 正規化
    out = {
        "enabled": _truthy(cfg.get("enabled")),
        "interval": 120.0,
        "cooldown": 1800.0,
        "quiet_start": 23,
        "quiet_end": 7,
        "message": str(cfg.get("message") or "").strip() or "請好好看書，不要再看",
        "volume": None,
        "extra_study": str(cfg.get("extra_study") or ""),
        "extra_non_study": str(cfg.get("extra_non_study") or ""),
    }
    for key, default in (("interval", 120.0), ("cooldown", 1800.0)):
        try:
            out[key] = max(1.0, float(cfg.get(key)))
        except (TypeError, ValueError):
            out[key] = default

    # ★ speak_interval（發聲頻率，單位秒）→ 兩次提醒之間的最短間隔。
    #   ★ 優先序：
    #     1) 設定檔的 speak_interval（使用者從 HA 端改的就是這個 → 最高優先）
    #     2) 環境變數 PC_STUDY_GUARD_SPEAK_INTERVAL（add-on 選項 → 初始值）
    #     3) 預設 60 秒
    #   ★ 為什麼設定檔優先於環境變數：
    #     環境變數是「啟動時的初始值」，但使用者可以在 HA 端隨時改。
    #     → 若環境變數優先 → HA 端改了會被蓋回去（實測踩到：
    #       寫入 33 卻讀回 90，因為環境變數是 90）。
    #     → 設定檔是「執行期最新狀態」→ 必須優先。
    #   ★ 為什麼不沿用舊的 cooldown：
    #     舊設定檔的 cooldown=1800 是「30 分鐘才念一次」，
    #     若拿它當 speak_interval 的 fallback → 使用者要求「預設 60 秒」
    #     卻拿到 30 分鐘 → 設定看起來沒生效。
    #     → cooldown 欄位保留（不再當門檻），門檻一律由 speak_interval 決定。
    _si = None
    if "speak_interval" in file_keys:
        try:
            # ★ 要從「檔案原始內容」取值，不是從 cfg（cfg 已被環境變數預設填滿）。
            #   否則環境變數 90 會蓋掉檔案裡的 33。
            _si = float(data.get("speak_interval"))
        except (TypeError, ValueError):
            _si = None
    if _si is None:
        env_si = str(_STUDY_DEFAULTS.get("speak_interval") or "").strip()
        if env_si:
            try:
                _si = float(env_si)
            except ValueError:
                _si = None
    if _si is None:
        _si = 60.0
    # 最小 1 秒 → 0 或負數會變成「無限速轟炸」
    out["speak_interval"] = max(1.0, _si)

    # ★ close_non_study（嚴苛模式）：開啟 → 非學業時發聲 + 直接關閉該分頁。
    #   優先序：設定檔 > 環境變數 > 預設 off。
    #   ★ 設定檔優先的理由同 speak_interval：環境變數只是啟動初始值，
    #     使用者可在 HA 端隨時改 → 設定檔是執行期最新狀態。
    _cns = None
    if "close_non_study" in file_keys:
        _cns = _truthy(data.get("close_non_study"))
    if _cns is None:
        env_cns = str(_STUDY_DEFAULTS.get("close_non_study") or "").strip()
        _cns = _truthy(env_cns) if env_cns else False
    out["close_non_study"] = bool(_cns)
    for key, default in (("quiet_start", 23), ("quiet_end", 7)):
        try:
            out[key] = int(float(cfg.get(key)))
        except (TypeError, ValueError):
            out[key] = default
    vol_raw = str(cfg.get("volume") or "").strip()
    if vol_raw:
        try:
            out["volume"] = max(0.0, min(1.0, float(vol_raw)))
        except ValueError:
            out["volume"] = None
    return out


def study_guard_save_config(patch: dict) -> tuple[bool, str]:
    """把設定寫回設定檔（原子寫）。

    ★ 為什麼要寫回檔案而不是只放記憶體：
      daemon 的設定是「執行期讀檔」→ 寫完檔下一輪檢查就生效，
      不需要重啟容器，也不需要重新載入 HA 端的自訂整合。
    ★ 原子寫（tmp + rename）：
      背景迴圈可能在同一瞬間讀這個檔 → 避免讀到寫到一半的爛檔。
    ★ 保留其他既有欄位（interval / cooldown / message ...）：
      只改 enabled 不要把使用者的其他設定洗掉。
    """
    data = {}
    try:
        with open(STUDY_GUARD_CONFIG_FILE, "r", encoding="utf-8") as fh:
            loaded = json.load(fh)
        if isinstance(loaded, dict):
            data = loaded
    except (OSError, ValueError):
        data = {}
    data.update(patch)
    try:
        os.makedirs(os.path.dirname(STUDY_GUARD_CONFIG_FILE), exist_ok=True)
        tmp = STUDY_GUARD_CONFIG_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
        os.replace(tmp, STUDY_GUARD_CONFIG_FILE)
    except OSError as err:
        return False, "failed to write config: %s" % err
    return True, "saved"


def study_guard_set_enabled(enabled: bool) -> tuple[bool, str]:
    """開／關學業提醒（Chrome 監控）。

    ★ 關掉時的行為（重點）：
      study_guard_check() 會在讀 Chrome 之前就 return
      → 背景迴圈完全不會去掃描遠端 Chrome
      → 不只有「不發聲」，連讀分頁的負載都一起省掉。
    ★ 開啟時：下一輪檢查（最多 interval 秒）就恢復。
    """
    ok, msg = study_guard_save_config({"enabled": bool(enabled)})
    if not ok:
        return False, msg
    state = "enabled" if enabled else "disabled"
    sys.stderr.write("[pc-remote] study guard: %s (%s)\n"
                     % (state, STUDY_GUARD_CONFIG_FILE))
    return True, state


# ★ 執行期狀態（供 /study/status 查詢）
_STUDY_STATE = {
    "last_check_ts": 0.0,
    "last_status": "",
    "last_rule": "",
    "last_title": "",
    "last_url": "",
    "last_warn_ts": 0.0,
    "warn_count": 0,
    "last_error": "",
    "skipped": "",
}


def _taipei_hour():
    """回傳台北時區的目前小時（0-23）。

    ★ 為什麼手算 +8 而不用 zoneinfo：
      台灣沒有日光節約時間 → UTC+8 永遠正確。
      而 Alpine 容器不一定有 tzdata → zoneinfo 會直接炸掉。
      這裡用 gmtime + 8h → 不依賴任何系統資料，結果一樣準。
    """
    return (time.gmtime().tm_hour + 8) % 24


def study_guard_quiet_time(now_hour=None, cfg=None):
    """現在是否在安靜時段（台北時間）。

    ★ 與 Eric 的硬規則一致：23:00-07:00 不得播放任何音訊。
      相機與喇叭在屋內 → 測試推播 = 全家聽得到。
    """
    if cfg is None:
        cfg = study_guard_load_config()
    hour = _taipei_hour() if now_hour is None else int(now_hour)
    start = int(cfg.get("quiet_start", 23))
    end = int(cfg.get("quiet_end", 7))
    if start > end:
        # 跨午夜
        return hour >= start or hour < end
    return start <= hour < end


def _study_guard_state():
    """取得（並建立）狀態物件。"""
    global _STUDY_STATE_OBJ
    try:
        obj = _STUDY_STATE_OBJ
    except NameError:
        obj = None
    if obj is None:
        obj = StudyGuardState(STUDY_GUARD_STATE_FILE)
        globals()["_STUDY_STATE_OBJ"] = obj
    return obj


def _close_current_non_study_tab(data, title, url):
    """嚴苛模式：關閉「目前被判非學業」的那個分頁。

    回傳 (closed, message, info)。

    ★ 為什麼要用 index 而不是標題：
      標題可能被網站改寫（實測 YouTube 把「琅琊榜」改寫成「琉珀榜」），
      也可能多個同名分頁 → 用 index 才不會關錯頁。
      index 與 chrome_state() 回傳的 tabs 順序一致
      → 也與 ps_close_tab.ps1 用的視窗選擇規則一致。

    ★ 安全考量：
      - 找不到對應分頁 → 不動手（寧可不要關，也不要關錯）。
      - 關閉的是「被判非學業的那一頁」→ 學業頁、使用者其他頁都不受影響。
    """
    tabs = data.get("tabs") or []
    if not tabs:
        return False, "no tabs to close", {}
    # 找出「目前分頁」在清單中的 index
    index = None
    for i, t in enumerate(tabs):
        if t.get("selected"):
            index = i
            break
    if index is None:
        # 沒有 selected 標記 → 用標題+網址比對第一個相符的
        for i, t in enumerate(tabs):
            if (t.get("title") or "") == title and (t.get("url") or "") == url:
                index = i
                break
    if index is None:
        return False, "cannot locate current tab index", {"tab_count": len(tabs)}
    ok, msg, cinfo = close_chrome_tab(title, mode="exact", index=index)
    return ok, msg, cinfo


def study_guard_check(force=False):
    """檢查目前的 Chrome 分頁 → 必要時提醒。

    回傳 (ok, message, info)
    """
    cfg = study_guard_load_config()
    if not cfg.get("enabled"):
        return False, "study guard is disabled", {}
    now = time.time()
    state = _study_guard_state()

    # ── 1) 安靜時段 → 絕不發聲 ──
    if study_guard_quiet_time(cfg=cfg):
        _STUDY_STATE["skipped"] = "quiet hours"
        return False, "安靜時段，不提醒", {"skipped": "quiet_hours"}

    # ── 2) 正在播放 → 不插話 ──
    try:
        astat = audio_status()
        if astat and astat.get("playing"):
            _STUDY_STATE["skipped"] = "audio playing"
            return False, "正在播放音訊，不插話", {"skipped": "audio_playing"}
    except Exception as err:  # noqa: BLE001
        # 讀不到播放狀態 → 不要因為這個就跳過整個檢查
        _STUDY_STATE["last_error"] = str(err)

    # ── 3) 取目前分頁 ──
    data = chrome_state(force=force)
    if data.get("error"):
        _STUDY_STATE["last_error"] = str(data.get("error"))
        return False, "無法取得 Chrome 狀態", {"error": data.get("error")}
    title = data.get("current_tab_title") or ""
    url = data.get("current_tab_url") or ""
    _STUDY_STATE["last_check_ts"] = now
    _STUDY_STATE["last_title"] = title
    _STUDY_STATE["last_url"] = url

    # ★ 沒 Chrome 或沒有分頁 → 不動作
    if not data.get("chrome_open") or not title:
        _STUDY_STATE["last_status"] = STATUS_UNKNOWN
        return False, "沒有 Chrome 分頁", {"status": STATUS_UNKNOWN}

    # ── 4) 分類 ──
    verdict, rule = classify(title, url,
                             extra_study=cfg.get("extra_study", ""),
                             extra_non_study=cfg.get("extra_non_study", ""))
    _STUDY_STATE["last_status"] = verdict
    _STUDY_STATE["last_rule"] = rule

    if verdict == STATUS_STUDY:
        _STUDY_STATE["skipped"] = ""
        return False, "學業中，不打擾", {"status": verdict, "rule": rule}
    if verdict != STATUS_NON_STUDY:
        # unknown → 保守不動作
        _STUDY_STATE["skipped"] = "unknown"
        return False, "無法判定，不動作", {"status": verdict}

    # ── 5) cooldown ──
    #   ★ 用「分頁簽章」而不是純時間：同一個分頁不重複念，
    #     換了別的非學業分頁 → 可以馬上念（真的在偷看新的東西）。
    signature = "%s|%s" % (title, url)
    # ★ 間隔用 speak_interval（發聲頻率，秒）→ 使用者可在 HA 端直接改。
    #   舊設定檔沒寫 speak_interval 時，load_config 已把 cooldown 帶進來 → 相容。
    _gap = float(cfg.get("speak_interval") or 60.0)
    if not state.should_warn(signature, _gap, now=now):
        _STUDY_STATE["skipped"] = "cooldown"
        return False, "冷卻中", {"status": verdict, "skipped": "cooldown"}

    # ── 6) 廣播提醒 ──
    message = cfg.get("message") or "請好好看書，不要再看"
    ok, msg = broadcast_tts(message, volume=cfg.get("volume"))
    if not ok:
        _STUDY_STATE["last_error"] = str(msg)
        return False, "廣播失敗: %s" % msg, {"status": verdict}

    state.mark_warned(signature, now=now)
    _STUDY_STATE["last_warn_ts"] = now
    _STUDY_STATE["warn_count"] = int(_STUDY_STATE.get("warn_count") or 0) + 1
    _STUDY_STATE["skipped"] = ""
    sys.stderr.write("[pc-remote] study guard: 提醒一次（非學業：%s / %s）\n"
                     % (title[:60], rule))

    # ── 7) 嚴苛模式：直接關閉該分頁 ──
    #   ★ 只有「嚴苛監控」開關開啟時才做；一般監控只有聲音。
    #   ★ 預設 off → 不會誤關使用者正在看的頁。
    info = {"status": verdict, "rule": rule, "message": message}
    if cfg.get("close_non_study"):
        closed, close_msg, close_info = _close_current_non_study_tab(
            data, title, url)
        info["closed_tab"] = closed
        info["close_message"] = close_msg
        if close_info:
            info["close_info"] = close_info
        _STUDY_STATE["closed_tab"] = closed
        sys.stderr.write("[pc-remote] study guard: 嚴苛模式關閉分頁 %s（%s）\n"
                         % ("OK" if closed else "失敗", close_msg))
    return True, "已提醒", info


def _study_guard_loop():
    """背景檢查迴圈。

    ★ 間隔「每次重讀設定」→ 改設定檔後下一輪就生效，不用重啟。
    """
    while True:
        try:
            cfg = study_guard_load_config()
            time.sleep(max(1.0, float(cfg.get("interval", 120))))
            study_guard_check()
        except Exception as err:  # noqa: BLE001
            sys.stderr.write("[pc-remote] study guard loop error: %s\n" % err)
            time.sleep(30)


def study_guard_status():
    """回傳學業提醒的狀態（給 /study/status 端點）。"""
    cfg = study_guard_load_config()
    data = chrome_state(force=False)
    title = data.get("current_tab_title") or ""
    url = data.get("current_tab_url") or ""
    verdict, rule = classify(title, url,
                             extra_study=cfg.get("extra_study", ""),
                             extra_non_study=cfg.get("extra_non_study", ""))
    return {
        "enabled": cfg.get("enabled", False),
        "interval": cfg.get("interval", 120),
        "cooldown": cfg.get("cooldown", 1800),
        "quiet_hours": study_guard_quiet_time(cfg=cfg),
        "quiet_start": cfg.get("quiet_start", 23),
        "quiet_end": cfg.get("quiet_end", 7),
        "message": cfg.get("message", ""),
        "volume": cfg.get("volume"),
        "speak_interval": cfg.get("speak_interval", 60),
        "close_non_study": bool(cfg.get("close_non_study")),
        "config_file": STUDY_GUARD_CONFIG_FILE,
        "current_tab_title": title,
        "current_tab_url": url,
        "classify": verdict,
        "rule": rule,
        "runtime": dict(_STUDY_STATE),
    }


def study_guard_state_brief():
    """★ 只回傳開關狀態，不讀 Chrome（給 HA 的 rest switch 輪詢用）。

    ★ 為什麼要另外做一個端點：
      /study/status 會呼叫 chrome_state() → 觸發遠端 Windows 的 UIA 掃描
      （約 12–14 秒，會在桌面彈隱藏視窗）。
      開關本身只需要「on/off」→ 用這個輕量端點 → 零遠端負載。
    ★ 開關關閉時更不能有任何遠端掃描 → 這個端點完全不做 chrome_state。
    """
    cfg = study_guard_load_config()
    return {
        "enabled": bool(cfg.get("enabled")),
        "interval": cfg.get("interval", 120),
        "cooldown": cfg.get("cooldown", 1800),
        "quiet_hours": study_guard_quiet_time(cfg=cfg),
        # ★ message / volume：提醒文字與音量（2026-12-19 加入）。
        #   一起放在這個輕量端點 → HA 端不必打 /study/status（那會掃 Chrome）。
        "message": cfg.get("message", ""),
        "volume": cfg.get("volume"),
        # ★ speak_interval：發聲頻率（秒）→ 兩次提醒之間的最短間隔。
        "speak_interval": cfg.get("speak_interval", 60),
        # ★ close_non_study：嚴苛模式（發聲 + 直接關閉該分頁）。
        "close_non_study": bool(cfg.get("close_non_study")),
        "config_file": STUDY_GUARD_CONFIG_FILE,
        "warn_count": int(_STUDY_STATE.get("warn_count") or 0),
        "last_warn_ts": float(_STUDY_STATE.get("last_warn_ts") or 0.0),
    }


# =============================================================================
# 藍牙開關（Windows 端）
#
# ★★★ 實測結論（2026-12-19，.238）★★★ 走過三條路才找到對的那條：
#
#  1) Set-PnpDevice / Enable-PnpDevice / Disable-PnpDevice
#     → HRESULT 0x80041001（WMI 一般失敗）。讀沒問題、只有寫失敗。
#     原因：走 WMI provider 的寫入路徑，session 0 的非互動工作階段會被
#     權限檢查擋掉。
#
#  2) pnputil /enable-device、pnputil /disable-device
#     → 指令本身成功（且 $LASTEXITCODE 永遠是 0，不能拿來判成敗）。
#     ★ 但「停用」會被 Windows 擋下，訊息是
#       「需將系統重新開機以完成設定作業!」
#       → 停用要等重開機才生效 → 不能當即時開關。
#     ★ 「啟用」則可以立即生效。
#     → 所以 pnputil 只能當「開啟」用的後備手段。
#
#  3) ★ WinRT：[Windows.Devices.Radios.Radio]::SetStateAsync() ★
#     → 這就是 Windows 設定面板 →「藍牙」開關背後用的 API。
#     → 實測 off → on 立刻生效，不需要重開機。★ 這是正解。
#     ★ 注意兩個坑：
#       a) PowerShell 5.1 要用 AsTask + MakeGenericMethod 才有辦法 await
#          IAsyncOperation；IAsyncAction（SetStateAsync 的回傳）則是
#          「就算 await 拋錯，操作其實已經生效」。
#          → 所以 ★ 不要 await，直接送出後輪詢狀態。
#       b) 狀態翻轉要 1～3 秒 → 送出後輪詢回讀，不要 sleep 固定秒數就當完成。
#
# ★ 怎麼找到「真正的 radio」：
#   WinRT GetRadiosAsync() 會同時回傳 Bluetooth 與 WiFi radio
#   → 只取 Kind = Bluetooth 的那個。
#   PnP 層 Get-PnpDevice -Class Bluetooth 會回傳一大堆東西：
#     - Microsoft Bluetooth Enumerator / LE Enumerator（軟體介面，沒有 USB 前綴）
#     - BTHENUM\...（已配對的裝置，例如耳機 M62）
#     - USB\VID_xxxx&PID_yyyy\... ← ★ 只有這個才是實體 radio 控制器
#   而且同一台機器上可能同時存在「舊的幻影 radio」與「現在的 radio」
#   （.238 實測：USB\VID_05AC&PID_828D\6&... 是 CM_PROB_PHANTOM/Present=False，
#     USB\VID_05AC&PID_828D\7&... 才是 Present=True 的真的那個）
#   → 篩選條件：InstanceId -like 'USB\*' **且** Present -eq $true
#
# ★ 讀狀態的判斷（WinRT 優先，PnP 後備）：
#   WinRT RadioState.On  → 開啟
#   WinRT RadioState.Off → 關閉
#   WinRT 不可用（舊系統／沒權限）→ 退回 PnP：
#     Problem = CM_PROB_NONE 且 Status = OK → 開啟
#     Problem = CM_PROB_DISABLED            → 關閉
#     Problem = CM_PROB_PHANTOM / Present=False → 這台機器沒有藍牙硬體
#
# ★ 輸出用 ASCII 標記行（BTRADIO|...）→ 避開中文編碼問題，
#   也跟既有的 SYSVOLGET| 解析風格一致。
BLUETOOTH_HELPER_PS = r"""
$ErrorActionPreference = 'SilentlyContinue'
$ProgressPreference = 'SilentlyContinue'
Add-Type -AssemblyName System.Runtime.WindowsRuntime | Out-Null
[Windows.Devices.Radios.Radio,Windows.Devices.Radios,ContentType=WindowsRuntime] | Out-Null
function Oc-AwaitOp($op, $resultType) {
    $m = [System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
        $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and
        $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
    } | Select-Object -First 1
    if (-not $m) { return $null }
    $task = $m.MakeGenericMethod($resultType).Invoke($null, @($op))
    $task.Wait(20000) | Out-Null
    $task.Result
}
function Oc-BtRadios {
    try {
        $op = [Windows.Devices.Radios.Radio]::GetRadiosAsync()
        $t = [System.Collections.Generic.IReadOnlyList[Windows.Devices.Radios.Radio]]
        $all = Oc-AwaitOp $op $t
        if (-not $all) { return @() }
        return @($all | Where-Object { $_.Kind -eq [Windows.Devices.Radios.RadioKind]::Bluetooth })
    } catch { return @() }
}
function Oc-BtState {
    $r = @(Oc-BtRadios)
    if ($r.Count -eq 0) { return 'unknown' }
    $s = $r[0].State
    if ($s -eq [Windows.Devices.Radios.RadioState]::On) { return 'on' }
    if ($s -eq [Windows.Devices.Radios.RadioState]::Off) { return 'off' }
    return 'unknown'
}
"""

BLUETOOTH_STATE_PS = BLUETOOTH_HELPER_PS + r"""
$state = Oc-BtState
$name = ''
$bt = @(Oc-BtRadios)
if ($bt.Count -gt 0) { $name = $bt[0].Name }
$id = ''
$live = @(Get-PnpDevice -Class Bluetooth -ErrorAction SilentlyContinue |
    Where-Object { $_.InstanceId -like 'USB\*' -and $_.Present -eq $true })
if ($live.Count -gt 0) { $id = $live[0].InstanceId }
# ★ WinRT 不可用（unknown）→ 退回 PnP 判斷
if ($state -eq 'unknown') {
    if ($live.Count -gt 0) {
        $p = $live[0].Problem
        if ($p -eq 'CM_PROB_NONE' -and $live[0].Status -eq 'OK') { $state = 'on' }
        elseif ($p -eq 'CM_PROB_DISABLED') { $state = 'off' }
        else { $state = 'no_radio' }
    } else {
        $state = 'no_radio'
    }
}
$present = 0
if ($state -eq 'on' -or $state -eq 'off') { $present = 1 }
$en = 0
if ($state -eq 'on') { $en = 1 }
'BTRADIO|present={0}|enabled={1}|state={2}|name={3}|instanceid={4}' -f
    $present, $en, $state, $name, $id
"""

# ★ 切換：__WANT__ 會被換成 on / off。
#
# ★ 流程（實測 .238）：
#   1. 讀目前狀態（WinRT）
#   2. 已經是目標狀態 → 直接回 rc=0（冪等，不重複送）
#   3. 否則呼叫 SetStateAsync(target)
#      ★ 不要 await（await 會拋錯，但操作其實已經生效）
#      ★ 用 $act = ... 持有參考，避免被 GC 掉
#   4. 輪詢回讀狀態（最多 ~16 秒）→ 翻轉成目標狀態就算成功
#   5. WinRT 不可用 → 回 rc=2（沒有 radio）
#
# ★ 輸出：rc=0 成功 / rc=1 狀態沒變 / rc=2 沒有 radio / rc=3 其他錯誤
#   msg 用 base64 帶回來 → 避開中文編碼問題。
BLUETOOTH_SET_PS = BLUETOOTH_HELPER_PS + r"""
$want = '__WANT__'
$cur = Oc-BtState
if ($cur -eq $want) {
    $en = 0
    if ($cur -eq 'on') { $en = 1 }
    'BTRADIO|rc=0|enabled={0}|state={1}|msgb64=' -f $en, $cur
} else {
    $bt = @(Oc-BtRadios)
    if ($bt.Count -eq 0) {
        'BTRADIO|rc=2|enabled=0|state=no_radio|msgb64='
    } else {
        $target = if ($want -eq 'on') {
            [Windows.Devices.Radios.RadioState]::On
        } else {
            [Windows.Devices.Radios.RadioState]::Off
        }
        $err = ''
        try {
            $act = $bt[0].SetStateAsync($target)
            # ★ 刻意不 await（await 會拋錯，但操作其實已經生效）
        } catch { $err = $_.Exception.Message }
        # ★ 輪詢回讀：狀態翻轉要 1～3 秒
        $st = $cur
        $ok = $false
        for ($i = 0; $i -lt 8; $i++) {
            Start-Sleep -Seconds 2
            $st = Oc-BtState
            if ($st -eq $want) { $ok = $true; break }
        }
        $rc = 0
        if (-not $ok) { $rc = 1 }
        $en = 0
        if ($st -eq 'on') { $en = 1 }
        $b = [Convert]::ToBase64String([System.Text.Encoding]::UTF8.GetBytes($err))
        'BTRADIO|rc={0}|enabled={1}|state={2}|msgb64={3}' -f $rc, $en, $st, $b
    }
}
"""

# ★ 狀態快取：HA 的 command_line switch 會定期輪詢 state。
#   每次輪詢都跑一次遠端 PowerShell（session 0）→ 太頻繁會有負載，
#   也會在桌面上閃隱藏視窗（.79 實測過的問題）。
#   → 快取 TTL 30 秒；切換成功後主動失效（讓下一次輪詢立刻回新狀態）。
_BT_CACHE = {"data": None, "ts": 0.0}
_BT_CACHE_TTL = 30.0


def bluetooth_state(force=False):
    """讀遠端 Windows 的藍牙 radio 狀態。

    回傳 dict：
      {"ok": bool, "present": bool, "enabled": bool, "name": str,
       "instance_id": str, "message": str}
      ★ present=False → 這台機器沒有可用的藍牙 radio（硬體不存在）。
    """
    now = time.time()
    if (not force and _BT_CACHE["data"]
            and now - _BT_CACHE["ts"] < _BT_CACHE_TTL):
        return dict(_BT_CACHE["data"])

    out = ""
    try:
        if TRANSPORT == "ssh":
            out = ssh_run("__PS__" + BLUETOOTH_STATE_PS, timeout=90)
        else:
            out = run_ps(BLUETOOTH_STATE_PS, timeout=90)
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "present": False, "enabled": False,
                "name": "", "instance_id": "", "message": str(e)}

    m = re.search(r"BTRADIO\|present=([01])\|enabled=([01])\|state=([^|]*)\|"
                  r"name=([^|]*)\|instanceid=([^|]*)", out or "")
    if not m:
        return {"ok": False, "present": False, "enabled": False,
                "name": "", "instance_id": "",
                "message": (out or "").strip()[:160] or "no state"}
    state = m.group(3).strip()
    data = {
        "ok": True,
        "present": m.group(1) == "1",
        "enabled": m.group(2) == "1",
        "state": state,
        "name": m.group(4).strip(),
        "instance_id": m.group(5).strip(),
        "message": "" if state != "no_radio" else "no bluetooth radio",
    }
    _BT_CACHE["data"] = dict(data)
    _BT_CACHE["ts"] = now
    return data


def bluetooth_set(enable):
    """開／關遠端 Windows 的藍牙 radio。回傳 (ok, message)。

    ★ 一定回讀驗證：指令回成功不代表狀態真的改變
      （實測：pnputil 的 exit code 永遠是 0，狀態要 1～15 秒才翻轉）。
    ★ 走 WinRT SetStateAsync（Windows 設定面板背後的 API）→ 不需重開機。
    """
    want = "on" if enable else "off"
    ps = BLUETOOTH_SET_PS.replace("__WANT__", want)
    out = ""
    try:
        if TRANSPORT == "ssh":
            out = ssh_run("__PS__" + ps, timeout=180)
        else:
            out = run_ps(ps, timeout=180)
    except Exception as e:  # noqa: BLE001
        return False, str(e)

    m = re.search(r"BTRADIO\|rc=(\d+)\|enabled=([01])\|", out or "")
    if not m:
        return False, (out or "").strip()[:160] or "no result"
    rc = int(m.group(1))
    enabled = m.group(2) == "1"
    # ★ 把 pnputil 的原始訊息解出來（中文）→ 失敗時才知道原因。
    msg = ""
    mb = re.search(r"msgb64=([A-Za-z0-9+/=]*)", out or "")
    if mb and mb.group(1):
        try:
            msg = base64.b64decode(mb.group(1)).decode("utf-8", "replace").strip()
        except Exception:  # noqa: BLE001
            msg = ""
    if rc == 2:
        return False, "no bluetooth radio on this machine"
    if rc != 0:
        return False, ("state did not change: want %s, readback=%s%s"
                       % (want, "on" if enabled else "off",
                          (" | " + msg[:200]) if msg else ""))
    if enabled != bool(enable):
        return False, ("want %s but readback=%s" % (want, "on" if enabled else "off"))
    # ★ 切換後主動失效快取 → 下一輪輪詢立刻反映新狀態
    _BT_CACHE["data"] = None
    _BT_CACHE["ts"] = 0.0
    return True, ("bluetooth %s" % ("on" if enabled else "off"))


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        sys.stderr.write("[pc-remote] " + (fmt % args) + "\n")

    def _send(self, code, body, ctype="text/plain; charset=utf-8"):
        data = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _auth_ok(self):
        if not TOKEN:
            return True
        q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        supplied = (q.get("token", [""])[0]
                    or self.headers.get("X-PC-Token", ""))
        return supplied == TOKEN

    def do_GET(self):
        if not self._auth_ok():
            self._send(403, "forbidden")
            return
        u = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(u.query)
        path = u.path.rstrip("/") or "/"

        try:
            if path in ("/", "/status"):
                self._send(200, json.dumps(status(), ensure_ascii=False, indent=2),
                           "application/json")
            elif path == "/open":
                prog = q.get("prog", ["calc.exe"])[0]
                args = q.get("args", [""])[0]
                if not is_safe_target(prog):
                    self._send(400, "bad prog")
                    return
                r = open_gui(prog, args)
                last, err = parse_result(r)
                if last == "0":
                    self._send(200, "LastResult=0 OK\n")
                elif err:
                    self._send(500, f"ERROR: {err}\n")
                else:
                    self._send(500, f"ERROR: unexpected output\n{r}\n")
            elif path == "/close":
                prog = q.get("prog", ["CalculatorApp.exe"])[0]
                if not is_safe_target(prog):
                    self._send(400, "bad prog")
                    return
                r = close_gui(prog)
                self._send(200, f"closed: {r}\n")
            elif path == "/chrome/tab/close":
                title = q.get("title", [""])[0]
                mode = (q.get("mode", ["contains"])[0] or "contains").strip().lower()
                # ★ index：分頁序號（0 起算）→ 精準定位，可關掉重複標題的其中一頁
                idx_raw = (q.get("index", [""])[0] or "").strip()
                index = None
                if idx_raw:
                    try:
                        index = int(idx_raw)
                    except ValueError:
                        index = None
                ok, msg, info = close_chrome_tab(title, mode=mode, index=index)
                self._send(200 if ok else 400,
                           json.dumps({"ok": ok, "message": msg, **info},
                                      ensure_ascii=False),
                           "application/json")
            elif path == "/chrome/tab/open":
                # ★ 在 Chrome 開一個新分頁（不動既有分頁）★
                #   url=  → 直接開指定網址
                #   q=    → 開 Google 搜尋結果（指定搜尋字詞）
                #   engine=google|youtube|bing → 搜尋引擎
                url = (q.get("url", [""])[0] or "").strip()
                query = (q.get("q", [""])[0] or "").strip()
                engine = (q.get("engine", ["google"])[0] or "google").strip().lower()
                if not url and not query:
                    self._send(400, json.dumps({"ok": False, "message": "missing url or q"},
                                               ensure_ascii=False), "application/json")
                    return
                if not url:
                    url = build_search_url(query, engine)
                if not is_safe_url(url):
                    self._send(400, json.dumps({"ok": False, "message": "unsafe url"},
                                               ensure_ascii=False), "application/json")
                    return
                ok, msg, info = open_chrome_tab(url)
                self._send(200 if ok else 500,
                           json.dumps({"ok": ok, "message": msg, "url": url, **info},
                                      ensure_ascii=False),
                           "application/json")
            elif path == "/chrome/tabs":
                self._send(200, json.dumps(chrome_tabs(force=True), ensure_ascii=False, indent=2),
                           "application/json")
            elif path == "/chrome/state":
                # ★ force 參數（2026-12-15 修）：
                #   原本這個端點完全忽略 force → 就算呼叫端明確要求最新資料，
                #   也會拿到最舊的 TTL 快取（現在 TTL = 120 秒）。
                #   → HA 的「重新整理 Chrome 狀態」按鈕按了沒反應，
                #     使用者看到「Chrome 內容不及時」。
                #   現在 force=1 會真正穿透快取，重新掃一次遠端。
                _force = q.get("force", ["0"])[0].strip().lower() in (
                    "1", "true", "on", "yes")
                self._send(200, json.dumps(chrome_state(force=_force),
                                           ensure_ascii=False),
                           "application/json")
            elif path == "/audio/play":
                url = q.get("url", [""])[0]
                media_id = q.get("media_id", [""])[0]
                # media_id 是 media-source:// → 先解析成帶 authSig 的 URL
                if media_id:
                    ok, resolved = resolve_ha_media(media_id)
                    if not ok:
                        self._send(400, json.dumps(
                            {"ok": False, "message": resolved},
                            ensure_ascii=False), "application/json")
                        return
                    url = resolved
                # ★ volume 缺省 → None → 不覆寫遠端音量檔
                #   → 播放器沿用使用者的音量拉桿值。
                vol_raw = (q.get("volume", [""])[0] or "").strip()
                vol = None
                if vol_raw:
                    try:
                        vol = float(vol_raw)
                    except ValueError:
                        vol = None
                    if vol is not None:
                        vol = max(0.0, min(1.0, vol))
                ok, msg, info = audio_play(url, volume=vol)
                self._send(200 if ok else 500,
                           json.dumps({"ok": ok, "message": msg,
                                       "info": info.get("info", "")},
                                      ensure_ascii=False),
                           "application/json")
            elif path == "/audio/stop":
                ok, msg = audio_stop(q.get("stopfile", [""])[0] or None)
                self._send(200 if ok else 400,
                           json.dumps({"ok": ok, "message": msg},
                                      ensure_ascii=False),
                           "application/json")
            elif path == "/audio/pause":
                # ★ 暫停／繼續：?paused=0 為繼續
                raw = q.get("paused", ["1"])[0].strip().lower()
                want_pause = raw not in ("0", "false", "off", "no")
                ok, msg = audio_pause(want_pause)
                self._send(200 if ok else 500,
                           json.dumps({"ok": ok, "message": msg,
                                       "paused": want_pause},
                                      ensure_ascii=False),
                           "application/json")
            elif path == "/power":
                # ★ 遠端電源指令（關機／重啟／睡眠／取消…）
                #   action=shutdown|reboot|off|sleep|hibernate|logoff|cancel
                #   delay= 倒數秒數（預設 60 → 誤按還能取消）
                act = (q.get("action", ["shutdown"])[0] or "shutdown").strip()
                raw_delay = q.get("delay", ["60"])[0]
                try:
                    delay = int(raw_delay)
                except ValueError:
                    delay = 60
                ok, msg, info = power_action(act, delay=delay)
                self._send(200 if ok else 500,
                           json.dumps({"ok": ok, "message": msg, **info},
                                      ensure_ascii=False),
                           "application/json")
            elif path == "/wake":
                # ★ Wake-on-LAN：喚醒睡著的遠端電腦
                #   mac 參數可覆寫設定檔的 PC_TARGET_MAC。
                mac = q.get("mac", [""])[0].strip() or None
                try:
                    repeat = int(q.get("repeat", ["5"])[0])
                except ValueError:
                    repeat = 5
                ok, msg, info = wake_on_lan(mac=mac, repeat=repeat)
                self._send(200 if ok else 500,
                           json.dumps({"ok": ok, "message": msg, **info},
                                      ensure_ascii=False),
                           "application/json")
            elif path == "/audio/volume":
                raw = q.get("volume", [""])[0]
                try:
                    vol = float(raw)
                except ValueError:
                    self._send(400, "bad volume\n")
                    return
                ok, msg = audio_set_volume(vol)
                self._send(200 if ok else 500,
                           json.dumps({"ok": ok, "message": msg},
                                      ensure_ascii=False),
                           "application/json")
            elif path == "/audio/system-volume":
                # ★ 設定遠端 Windows 的系統輸出音量（0..100）
                #   → MediaPlayer.Volume（應用音量）之外的那一層
                raw = (q.get("pct", [""])[0] or "").strip()
                if not raw:
                    self._send(400, "missing pct\n")
                    return
                try:
                    pct = float(raw)
                except ValueError:
                    self._send(400, "bad pct\n")
                    return
                ok, msg = audio_set_system_volume(pct)
                self._send(200 if ok else 500,
                           json.dumps({"ok": ok, "message": msg},
                                      ensure_ascii=False),
                           "application/json")
            elif path == "/audio/system-volume/get":
                # ★ 讀取（不寫入）音訊端點主音量。
                #   「拉桿 100% 卻沒比較大聲」時，這個值會直接顯示真正的瓶頸。
                ok, val = audio_get_system_volume()
                self._send(200 if ok else 500,
                           json.dumps({"ok": ok,
                                       "pct": val if ok else None,
                                       "message": ("system_volume=%.0f%%" % val)
                                       if ok else str(val)},
                                      ensure_ascii=False),
                           "application/json")
            elif path == "/audio/broadcast":
                # ★ 廣播：文字 → HA TTS → 遠端喇叭
                text = (q.get("text", [""])[0] or "").strip()
                if not text:
                    self._send(400, "missing text\n")
                    return
                engine = q.get("engine", ["tts.edge_tts"])[0] or "tts.edge_tts"
                # ★ voice（= edge_tts 的 language）→ 台灣國語預設
                voice = (q.get("voice", [""])[0] or "").strip() or None
                # ★ 同上：缺省 → None → 沿用拉桿音量
                vol_raw = (q.get("volume", [""])[0] or "").strip()
                vol = None
                if vol_raw:
                    try:
                        vol = float(vol_raw)
                    except ValueError:
                        vol = None
                    if vol is not None:
                        vol = max(0.0, min(1.0, vol))
                ok, msg = broadcast_tts(text, engine=engine, volume=vol,
                                        voice=voice)
                self._send(200 if ok else 500,
                           json.dumps({"ok": ok, "message": msg},
                                      ensure_ascii=False),
                           "application/json")
            elif path == "/audio/status":
                self._send(200, json.dumps(audio_status(), ensure_ascii=False),
                           "application/json")
            elif path == "/study/status":
                self._send(200, json.dumps(study_guard_status(),
                                           ensure_ascii=False),
                           "application/json")
            elif path == "/study/state":
                # ★ 輕量狀態（不讀 Chrome）→ 給 HA 的 rest switch 輪詢。
                #   開關輪詢不能觸發遠端 UIA 掃描 → 這裡完全不碰遠端 Windows。
                self._send(200, json.dumps(study_guard_state_brief(),
                                           ensure_ascii=False),
                           "application/json")
            elif path == "/study/check":
                # ★ 手動觸發一次檢查（force=True → 穿透 TTL 快取）。
                ok, msg, info = study_guard_check(force=True)
                self._send(200, json.dumps({"ok": ok, "message": msg,
                                           "info": info},
                                          ensure_ascii=False),
                           "application/json")
            elif path == "/bluetooth/state":
                # ★ 輕量狀態端點：給 HA 的 command_line switch 輪詢。
                #   ★ 內含 30 秒快取 → 避免每次輪詢都跑一次遠端 PowerShell。
                self._send(200, json.dumps(bluetooth_state(),
                                           ensure_ascii=False),
                           "application/json")
            elif path == "/chrome/screenshot/state":
                self._send(200, json.dumps(
                    {"screenshot_enabled": screenshot_enabled()}, ensure_ascii=False),
                    "application/json")
            elif path == "/chrome/screenshot/toggle":
                want = q.get("enabled", [""])[0].strip().lower()
                if want in ("", "toggle"):
                    enabled = not screenshot_enabled()
                elif want in ("1", "true", "on", "yes"):
                    enabled = True
                elif want in ("0", "false", "off", "no"):
                    enabled = False
                else:
                    self._send(400, "bad enabled value\n")
                    return
                ok, msg = set_screenshot_enabled(enabled)
                self._send(200 if ok else 500,
                           json.dumps({"ok": ok, "message": msg,
                                       "screenshot_enabled": screenshot_enabled()},
                                      ensure_ascii=False),
                           "application/json")
            elif path == "/chrome/screenshot":
                local, err = chrome_screenshot()
                if not local:
                    self._send(500, f"ERROR: {err}\n")
                    return
                with open(local, "rb") as fh:
                    data = fh.read()
                self._send(200, data, "image/png")
            elif path in ("/chrome/shot.png", "/chrome/screenshot.png"):
                # 給 HA camera.generic 用的 polling 端點（回傳 image/png）
                # 使用者要求停止截圖 → 回靜態佔位圖，不碰遠端、不耗 CPU
                if not screenshot_enabled():
                    ph = _placeholder_png()
                    if ph:
                        self._send(200, ph, "image/png")
                        return
                    self._send(503, "screenshot disabled\n")
                    return
                local, err = chrome_screenshot()
                if not local:
                    self._send(500, f"ERROR: {err}\n")
                    return
                with open(local, "rb") as fh:
                    data = fh.read()
                self._send(200, data, "image/png")
            elif path in ("/chrome/shot.b64", "/chrome/screenshot.b64"):
                # 同張圖，但以 base64 純文字回傳。
                # 為什麼要有這支：HA 的 shell_command 若用
                # `curl ... | base64` 這種管線，HA 可能改走 shell=False 的
                # exec 路徑（shlex.split），管線會被拆成參數 → curl 單獨執行
                # → stdout 直接吐 PNG 二進位 → HA 以 utf-8 解碼失敗
                # → "Unable to handle non-utf8 output of command"。
                # 這支讓 HA 端只要 curl 一個網址，不需管線。
                local, err = chrome_screenshot()
                if not local:
                    self._send(500, f"ERROR: {err}\n")
                    return
                with open(local, "rb") as fh:
                    b64 = base64.b64encode(fh.read()).decode("ascii")
                self._send(200, b64 + "\n", "text/plain; charset=utf-8")
            elif path in ("/chrome/shot.ann.png", "/chrome/annotated.png"):
                # 標注版：截圖 + 在畫面上標出 Chrome 分頁標題與網址
                if not screenshot_enabled():
                    ph = _placeholder_png()
                    if ph:
                        self._send(200, ph, "image/png")
                        return
                    self._send(503, "screenshot disabled\n")
                    return
                local, err = chrome_screenshot_annotated()
                if not local:
                    self._send(500, f"ERROR: {err}\n")
                    return
                with open(local, "rb") as fh:
                    data = fh.read()
                self._send(200, data, "image/png")
            elif path == "/run":
                cmd = q.get("cmd", [""])[0]
                if not cmd:
                    self._send(400, "missing cmd")
                    return
                self._send(200, run_cmd(cmd) + "\n")
            else:
                self._send(404, "not found\n")
        except Exception as e:  # noqa: BLE001
            self._send(500, f"ERROR: {e}\n")

    def do_POST(self):
        """★ POST 端點（目前只有學業監控開關）。

        ★ 為什麼需要 do_POST：
          HA 內建的 rest switch 只支援 post / put / patch
          （SUPPORT_REST_METHODS = ["post", "put", "patch"]）→ 沒有 GET 的寫入路徑。
          → 開關必須走 POST。
        ★ 開關本身狀態由 state_resource（GET /study/status）讀取，
          POST 只負責寫入設定 → 兩邊都是 daemon 端，不用 HA 端自訂整合。
        """
        if not self._auth_ok():
            self._send(403, "forbidden")
            return
        u = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(u.query)
        path = u.path.rstrip("/") or "/"

        try:
            if path == "/study/toggle":
                # ★ 狀態來源：query 的 enabled 參數。
                #   HA 的 rest switch 會把 body_on / body_off 當作請求主體送出
                #   （內容像 "enabled=true"）→ 兩種都接受（query 優先，其次 body）。
                raw = (q.get("enabled", [""])[0] or "").strip().lower()
                if not raw:
                    length = int(self.headers.get("Content-Length") or 0)
                    if length:
                        body = self.rfile.read(length).decode("utf-8", "ignore")
                        body = body.strip()
                        # ★ body 可能是 "enabled=true" 這種 key=value 形式
                        #   → 用 parse_qs 取出 key 的值。
                        if "=" in body:
                            bq = urllib.parse.parse_qs(body)
                            raw = (bq.get("enabled", [""])[0] or "").strip().lower()
                        else:
                            raw = body.strip('"').lower()
                if raw in ("", "toggle"):
                    enabled = not study_guard_load_config().get("enabled")
                elif raw in ("1", "true", "on", "yes", "enabled"):
                    enabled = True
                elif raw in ("0", "false", "off", "no", "disabled"):
                    enabled = False
                else:
                    self._send(400, "bad enabled value\n")
                    return
                ok, msg = study_guard_set_enabled(enabled)
                self._send(200 if ok else 500,
                           json.dumps({"ok": ok, "message": msg,
                                       "enabled": enabled,
                                       "config_file": STUDY_GUARD_CONFIG_FILE},
                                      ensure_ascii=False),
                           "application/json")
            elif path == "/study/strict/toggle":
                # ★ 嚴苛模式開關（2026-12-19）：開啟 → 判定非學業時
                #   除了發聲，還直接關閉該分頁。
                #   ★ 與 /study/toggle（一般監控，只有聲音）是兩個獨立開關。
                #   ★ 參數用法與 /study/toggle 相同：enabled=true / enabled=false
                #     （query 優先，其次 body；都不給 = 反轉目前狀態）。
                raw = (q.get("enabled", [""])[0] or "").strip().lower()
                if not raw:
                    length = int(self.headers.get("Content-Length") or 0)
                    if length:
                        body = self.rfile.read(length).decode("utf-8", "ignore")
                        body = body.strip()
                        if "=" in body:
                            bq = urllib.parse.parse_qs(body)
                            raw = (bq.get("enabled", [""])[0] or "").strip().lower()
                        else:
                            raw = body.strip('"').lower()
                if raw in ("", "toggle"):
                    enabled = not study_guard_load_config().get("close_non_study")
                elif raw in ("1", "true", "on", "yes", "enabled"):
                    enabled = True
                elif raw in ("0", "false", "off", "no", "disabled"):
                    enabled = False
                else:
                    self._send(400, "bad enabled value\n")
                    return
                ok, msg = study_guard_save_config({"close_non_study": bool(enabled)})
                self._send(200 if ok else 500,
                           json.dumps({"ok": ok, "message": msg,
                                       "close_non_study": bool(enabled),
                                       "config_file": STUDY_GUARD_CONFIG_FILE},
                                      ensure_ascii=False),
                           "application/json")
            elif path == "/study/settings":
                # ★ 設定端點（2026-12-19）：改提醒文字與音量。
                #   HA 端用 rest_command POST（body 為 x-www-form-urlencoded）
                #   → 欄位：message=<文字>、volume=<0.0~1.0>
                #   ★ 只寫允許的欄位 → 不會蓋掉 enabled / interval / cooldown。
                #   ★ 寫回同一個設定檔 → 下一輪檢查直接生效，不需重啟。
                length = int(self.headers.get("Content-Length") or 0)
                raw_body = ""
                if length:
                    raw_body = self.rfile.read(length).decode("utf-8", "ignore")
                fields = urllib.parse.parse_qs(raw_body or "")
                # query 參數也接受（方便 curl 測試）
                for k, v in q.items():
                    fields.setdefault(k, v)

                patch = {}
                msg_text = (fields.get("message", [""])[0] or "").strip()
                if msg_text:
                    patch["message"] = msg_text
                vol_raw = (fields.get("volume", [""])[0] or "").strip()
                if vol_raw:
                    try:
                        vol = float(vol_raw)
                    except ValueError:
                        self._send(400, "bad volume\n")
                        return
                    patch["volume"] = max(0.0, min(1.0, vol))
                # ★ speak_interval：發聲頻率（單位秒）。
                #   最小 1 秒 → 不接受 0 或負數（否則會變成無限速轟炸）。
                si_raw = (fields.get("speak_interval", [""])[0] or "").strip()
                if si_raw:
                    try:
                        si = float(si_raw)
                    except ValueError:
                        self._send(400, "bad speak_interval\n")
                        return
                    patch["speak_interval"] = max(1.0, si)
                if not patch:
                    self._send(400, "nothing to update\n")
                    return
                ok, msg = study_guard_save_config(patch)
                cfg = study_guard_load_config()
                self._send(200 if ok else 500,
                           json.dumps({"ok": ok, "message": msg,
                                       "enabled": bool(cfg.get("enabled")),
                                       "text": cfg.get("message", ""),
                                       "volume": cfg.get("volume"),
                                       "speak_interval": cfg.get("speak_interval"),
                                       "config_file": STUDY_GUARD_CONFIG_FILE},
                                      ensure_ascii=False),
                           "application/json")
            elif path == "/bluetooth/toggle":
                # ★ 藍牙 radio 開關（2026-12-19）。
                #   參數用法與 /study/toggle 相同：enabled=true / enabled=false
                #   （query 優先，其次 body；都不給 = 反轉目前狀態）。
                #   ★ 只作用在「實體 radio」（USB\... 且 Present=True）。
                #   ★ 這台機器沒有 radio（例如 .79 硬體不存在）→ 回 409，不假裝成功。
                raw = (q.get("enabled", [""])[0] or "").strip().lower()
                if not raw:
                    length = int(self.headers.get("Content-Length") or 0)
                    if length:
                        body = self.rfile.read(length).decode("utf-8", "ignore")
                        body = body.strip()
                        if "=" in body:
                            bq = urllib.parse.parse_qs(body)
                            raw = (bq.get("enabled", [""])[0] or "").strip().lower()
                        else:
                            raw = body.strip('"').lower()
                if raw in ("", "toggle"):
                    st = bluetooth_state(force=True)
                    want = not st.get("enabled")
                elif raw in ("1", "true", "on", "yes", "enabled"):
                    want = True
                elif raw in ("0", "false", "off", "no", "disabled"):
                    want = False
                else:
                    self._send(400, "bad enabled value\n")
                    return
                ok, msg = bluetooth_set(want)
                st = bluetooth_state(force=True)
                self._send(200 if ok else 409,
                           json.dumps({"ok": ok, "message": msg,
                                       "enabled": bool(st.get("enabled")),
                                       "present": bool(st.get("present")),
                                       "name": st.get("name", ""),
                                       "instance_id": st.get("instance_id", "")},
                                      ensure_ascii=False),
                           "application/json")
            else:
                self._send(404, "not found\n")
        except Exception as e:  # noqa: BLE001
            self._send(500, f"ERROR: {e}\n")


class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


if __name__ == "__main__":
    port = int(os.environ.get("PC_REMOTE_PORT", "8900"))
    bind = os.environ.get("PC_REMOTE_BIND", "127.0.0.1")
    srv = Server((bind, port), Handler)
    sys.stderr.write(f"[pc-remote] listening on {bind}:{port} -> {WIN_IP}\n")
    # ★ 學業提醒的背景檢查。
    #   ★ 為什麼要在背景跑而不是靠 HA 輪詢：
    #     提醒是「看到非學業內容就說一句」→ 需要一個自己的節奏，
    #     而且不該干擾 HA 那邊的 30 秒輪詢。
    #   ★ 為什麼「無論有沒有啟用都開執行緒」：
    #     設定是執行期讀檔的 → 使用者寫完 /data/study_guard_<port>.json
    #     就生效，不必重啟 add-on，也不用重建 image。
    #     執行緒本身很便宜（睡著時不做事）。
    _cfg0 = study_guard_load_config()
    _t = threading.Thread(target=_study_guard_loop, daemon=True)
    _t.start()
    if _cfg0.get("enabled"):
        sys.stderr.write(
            "[pc-remote] study guard 已啟用：每 %ss 檢查一次，cooldown %ss，"
            "安靜時段 %02d:00-%02d:00（台北）\n"
            % (_cfg0.get("interval"), _cfg0.get("cooldown"),
               _cfg0.get("quiet_start"), _cfg0.get("quiet_end")))
    else:
        sys.stderr.write(
            "[pc-remote] study guard 目前未啟用"
            "（設定檔：%s，寫入後即生效）\n" % STUDY_GUARD_CONFIG_FILE)
    srv.serve_forever()
