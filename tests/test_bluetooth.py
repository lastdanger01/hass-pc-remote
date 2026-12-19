#!/usr/bin/env python3
"""藍牙開關的本機邏輯測試（不碰任何遠端電腦、不切換任何藍牙）。

★ 為什麼要寫這個：
  藍牙開關踩過三個大坑，每一個都可能讓「看起來成功、實際沒生效」：
    1. Set-PnpDevice / Enable-PnpDevice → HRESULT 0x80041001（WMI 寫入失敗）
    2. pnputil → exit code 永遠是 0（不能判成敗）；
       而且「停用」會被 Windows 擋下 → 要等重開機才生效
    3. WinRT SetStateAsync → 操作其實有生效，但 await 會拋錯
  → 所以解析邏輯（rc / enabled / state 的意義）必須有測試守住。

★ 用法：python3 tests/test_bluetooth.py
"""

import importlib.util
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)

# ★ 兩種目錄結構都要能跑：
#   本機版 ha-addon-local_pc_remote/ → pc_remote.py 在根目錄
#   公開版 hass-pc-remote/pc_remote/ → pc_remote.py 在子目錄
_candidates = [
    os.path.join(ROOT, "pc_remote.py"),
    os.path.join(ROOT, "pc_remote", "pc_remote.py"),
]
_pc_path = next((c for c in _candidates if os.path.exists(c)), None)
if _pc_path is None:
    raise SystemExit("找不到 pc_remote.py（試過：%s）" % "、".join(_candidates))
sys.path.insert(0, os.path.dirname(_pc_path))

spec = importlib.util.spec_from_file_location("pc_remote", _pc_path)
# ★ pc_remote.py 匯入時會讀一堆環境變數 → 給最小值避免爆炸
os.environ.setdefault("PC_REMOTE_PORT", "18998")
os.environ.setdefault("PC_TRANSPORT", "ssh")
pc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pc)

FAILED = []
PASSED = [0]


def check(name, got, want):
    if got == want:
        PASSED[0] += 1
        print(f"  ok   {name}")
    else:
        FAILED.append(name)
        print(f"  FAIL {name}\n       got : {got!r}\n       want: {want!r}")


# =============================================================================
print("=== 狀態輸出解析 ===")

STATE_RE = re.compile(r"BTRADIO\|present=([01])\|enabled=([01])\|state=([^|]*)\|"
                      r"name=([^|]*)\|instanceid=([^|]*)")


def parse_state(out):
    m = STATE_RE.search(out or "")
    if not m:
        return None
    return {"present": m.group(1) == "1",
            "enabled": m.group(2) == "1",
            "state": m.group(3).strip(),
            "name": m.group(4).strip(),
            "instance_id": m.group(5).strip()}


check("開啟狀態解析",
      parse_state("BTRADIO|present=1|enabled=1|state=on|name=BT|instanceid=USB\\X"),
      {"present": True, "enabled": True, "state": "on",
       "name": "BT", "instance_id": "USB\\X"})
check("關閉狀態解析",
      parse_state("BTRADIO|present=1|enabled=0|state=off|name=BT|instanceid=USB\\X")["enabled"],
      False)
check("無 radio 狀態解析",
      parse_state("BTRADIO|present=0|enabled=0|state=no_radio|name=|instanceid=")["present"],
      False)
check("殘缺輸出不誤判",
      parse_state("random garbage"), None)

# =============================================================================
print("=== 切換輸出解析 ===")

SET_RE = re.compile(r"BTRADIO\|rc=(\d+)\|enabled=([01])\|state=([^|]*)\|msgb64=([A-Za-z0-9+/=]*)")


def parse_set(out):
    m = SET_RE.search(out or "")
    if not m:
        return None
    rc = int(m.group(1))
    msg = ""
    if m.group(4):
        import base64
        try:
            msg = base64.b64decode(m.group(4)).decode("utf-8", "replace")
        except Exception:  # noqa: BLE001
            msg = ""
    return {"rc": rc, "enabled": m.group(2) == "1",
            "state": m.group(3).strip(), "msg": msg}


check("成功關閉",
      parse_set("BTRADIO|rc=0|enabled=0|state=off|msgb64=")["rc"], 0)
check("成功開啟",
      parse_set("BTRADIO|rc=0|enabled=1|state=on|msgb64=")["enabled"], True)
check("沒有 radio → rc=2",
      parse_set("BTRADIO|rc=2|enabled=0|state=no_radio|msgb64=")["rc"], 2)
check("狀態沒變 → rc=1",
      parse_set("BTRADIO|rc=1|enabled=1|state=on|msgb64=")["rc"], 1)

import base64 as _b64
_msg_b64 = _b64.b64encode("裝置正在使用中".encode("utf-8")).decode()
check("中文錯誤訊息可解碼",
      parse_set(f"BTRADIO|rc=1|enabled=1|state=on|msgb64={_msg_b64}")["msg"],
      "裝置正在使用中")

# =============================================================================
print("=== 腳本內容檢查（防止日後改壞已驗證的路徑）===")

check("state 腳本用 WinRT Radio API",
      "Windows.Devices.Radios.Radio" in pc.BLUETOOTH_STATE_PS, True)
check("set 腳本用 WinRT Radio API",
      "Windows.Devices.Radios.Radio" in pc.BLUETOOTH_SET_PS, True)
check("set 腳本用 SetStateAsync",
      "SetStateAsync" in pc.BLUETOOTH_SET_PS, True)
check("state 腳本篩 Bluetooth kind",
      "RadioKind]::Bluetooth" in pc.BLUETOOTH_STATE_PS, True)
check("set 腳本不 await IAsyncAction",
      # await 會拋錯但操作其實生效 → 刻意只送出、不 await
      "Await-Action" in pc.BLUETOOTH_SET_PS, False)
check("set 腳本有輪詢回讀",
      "for ($i = 0; $i -lt 8; $i++)" in pc.BLUETOOTH_SET_PS, True)
check("狀態有 TTL 快取",
      pc._BT_CACHE_TTL > 0, True)
check("__WANT__ 佔位符存在",
      "__WANT__" in pc.BLUETOOTH_SET_PS, True)

# =============================================================================
print("=== 冪等（已在目標狀態就不送出）===")
# 腳本裡的冪等分支：$cur -eq $want → 直接 rc=0
check("冪等分支存在",
      "if ($cur -eq $want)" in pc.BLUETOOTH_SET_PS, True)

# =============================================================================
print()
if FAILED:
    print(f"失敗 {len(FAILED)} 項：")
    for f in FAILED:
        print("  -", f)
    sys.exit(1)
print(f"全部通過（{PASSED[0]} 項）")
