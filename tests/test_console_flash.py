#!/usr/bin/env python3
"""session 1 主控台閃現修正的邏輯測試（不碰任何遠端電腦）。

★ 背景：
  使用者桌面每 ~30 秒閃一次藍色「Windows PowerShell」視窗，打字會被打斷。
  真因是排程工作直接啟動 powershell.exe → 先建立 conhost（主控台宿主）
  → 視窗已被顯示 → 之後才套 -WindowStyle Hidden。
  修法：排程工作改由 wscript.exe（GUI 子系統）啟動 → 從頭到尾不建主控台。

★ 這個測試保護三件事：
  1. 預設走 wscript.exe 啟動器（不再直接 powershell.exe）
  2. PC_NO_CONSOLE_FLASH=0 可以退回舊行為（方便二分比對 / 緊急回退）
  3. 產生的 VBS 內容正確（引號正確、參數正確、隱藏啟動）

★ 用法：python3 tests/test_console_flash.py
"""

import importlib.util
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)

FAILED = []
PASSED = [0]


def check(name, got, want):
    if got == want:
        PASSED[0] += 1
        print("  [ok] %s" % name)
    else:
        FAILED.append(name)
        print("  [FAIL] %s\n         got:  %r\n         want: %r"
              % (name, got, want))


def check_true(name, cond, detail=""):
    if cond:
        PASSED[0] += 1
        print("  [ok] %s" % name)
    else:
        FAILED.append(name)
        print("  [FAIL] %s  %s" % (name, detail))


def load_module(env=None):
    """載入 pc_remote.py（可帶環境變數），但不啟動 HTTP server。"""
    old = dict(os.environ)
    if env:
        os.environ.update(env)
    try:
        spec = importlib.util.spec_from_file_location(
            "pc_remote_test", os.path.join(ROOT, "pc_remote", "pc_remote.py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    finally:
        os.environ.clear()
        os.environ.update(old)


print("=== 預設啟動器 ===")
p = load_module()
check("預設開啟閃現修正", p._NO_CONSOLE_FLASH, True)

tr, files = p._session1_launcher(r"C:\Users\Ericsu\AppData\Local\Temp\oc_tabs_stable.ps1")
check_true("使用 wscript.exe 啟動", "wscript.exe" in tr, tr)
check_true("不直接啟動 powershell.exe", "powershell.exe" not in tr, tr)
check_true("用 wscript 絕對路徑", "System32\\wscript.exe" in tr, tr)
check("額外檔案數量", len(files), 1)
vbs_path, vbs_body = files[0]
check_true("啟動器是 .vbs", vbs_path.endswith(".vbs"), vbs_path)
check_true("VBS 用 WScript.Shell", "WScript.Shell" in vbs_body, vbs_body[:80])
check_true("VBS 以 0 = SW_HIDE 啟動", "sh.Run cmd, 0, False" in vbs_body,
           vbs_body[:120])
check_true("VBS 帶 -WindowStyle Hidden", "-WindowStyle Hidden" in vbs_body)
check_true("VBS 指向正確的 ps1",
           "oc_tabs_stable.ps1" in vbs_body, vbs_body[:200])
check_true("VBS 用 CRLF 換行（Windows 慣例）", "\r\n" in vbs_body)

print("=== EncodedCommand 版本 ===")
tr2, files2 = p._session1_launcher_enc("QUJDRA==")
check_true("Enc 版也走 wscript.exe", "wscript.exe" in tr2, tr2)
check_true("Enc 版帶 base64 參數", "QUJDRA==" in files2[0][1], files2[0][1][:120])

print("=== 回退開關 ===")
p_off = load_module({"PC_NO_CONSOLE_FLASH": "0"})
check("PC_NO_CONSOLE_FLASH=0 關閉修正", p_off._NO_CONSOLE_FLASH, False)
tr_off, files_off = p_off._session1_launcher(r"C:\T\oc_x.ps1")
check_true("退回直接 powershell.exe", "powershell.exe" in tr_off, tr_off)
check("退回時不產生 vbs", len(files_off), 0)

p_on = load_module({"PC_NO_CONSOLE_FLASH": "1"})
check("PC_NO_CONSOLE_FLASH=1 開啟修正", p_on._NO_CONSOLE_FLASH, True)

print("=== /TR 引號完整性 ===")
# schtasks 的 /TR 必須整包用引號包住，否則 cmd.exe 會拆參數
check_true("/TR 開頭有引號", tr.startswith('"'), tr[:10])
check_true("/TR 結尾有引號", tr.endswith('"'), tr[-10:])
check_true("/TR 內部無未跳脫引號",
           tr.count('"') % 2 == 0, "引號數量=%d" % tr.count('"'))

print("=== 路徑斜線正規化 ===")
# 混合斜線（Temp/oc_x.ps1）會讓 WScript.Shell.Run 找不到腳本 → read failed
mixed = p._session1_launcher(r"C:\Users\Ericsu\AppData\Local\Temp\oc_x.ps1")
check_true("VBS 內的路徑全用反斜線",
           "/" not in mixed[1][0][1], mixed[1][0][1])
check_true("啟動器路徑全用反斜線",
           "Temp\\" in mixed[0] and "Temp/" not in mixed[0], mixed[0])

# 用 os.path.join 產生的混合斜線輸入也要被正規化
import tempfile as _tf  # noqa: E402
_joined = os.path.join("C:\\Users\\Ericsu\\AppData\\Local\\Temp", "oc_y.ps1")
check_true("os.path.join 產生的混合斜線被修正",
           "/" not in p._session1_launcher(_joined)[1][0][1],
           p._session1_launcher(_joined)[1][0][1])

print("=== Defender 快取 ===")
# 內容沒變就不重傳（避免每次呼叫都觸發 Defender 重掃）
calls = []
p.write_remote_text = lambda path, body: calls.append((path, body))
p._LAUNCHER_UPLOADED.clear()
p._write_launcher("/tmp/x.vbs", "body-A")
p._write_launcher("/tmp/x.vbs", "body-A")
check("相同內容只上傳一次", len(calls), 1)
p._write_launcher("/tmp/x.vbs", "body-B")
check("內容變了才重新上傳", len(calls), 2)

print()
if FAILED:
    print("失敗 %d 項：" % len(FAILED))
    for f in FAILED:
        print("  - %s" % f)
    sys.exit(1)
print("全部通過（%d 項）" % PASSED[0])
