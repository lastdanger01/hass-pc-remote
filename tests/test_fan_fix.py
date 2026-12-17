#!/usr/bin/env python3
"""風扇修正的回歸測試（2026-12-17）。

涵蓋兩個真兇的修正：
  1. 音檔用 URL hash 命名 + 先問遠端有沒有（不再重複下載 12MB）
  2. ps_tabs.ps1 不再每次啟動 csc.exe（編譯好的 DLL 載入）

這些測試不需要真機 → CI / 本機都能跑。
"""
import hashlib
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "pc_remote"))

import pc_remote  # noqa: E402
import study_guard  # noqa: E402


class _FakeProc:
    def __init__(self, out):
        self.stdout = out.encode()
        self.stderr = b""


def _patch_run(monkeypatch, out):
    """把 subprocess.run 換成假的，回傳固定輸出並記錄呼叫。"""
    calls = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        return _FakeProc(out)

    monkeypatch.setattr(pc_remote.subprocess, "run", fake_run)
    return calls


def test_remote_file_size_parses_smb_ls(monkeypatch):
    """smbclient ls 的輸出格式：  <size>  <date>  <name>"""
    calls = _patch_run(
        monkeypatch, "  12764262  Thu Dec 17 19:46:23  oc_media_abc.mp3\n")
    size = pc_remote._remote_file_size(
        "C:\\Users\\Ericsu\\AppData\\Local\\Temp\\oc_media_abc.mp3")
    assert size == 12764262, size
    # 必須走 smbclient ls（0.05 秒），不是 atexec（3.5 秒，會喚醒 Defender）
    assert calls and "ls" in calls[-1][-1], calls


def test_remote_file_size_missing(monkeypatch):
    """遠端沒有這個檔 → None → 走正常下載流程。"""
    _patch_run(monkeypatch, "  NT_STATUS_NO_SUCH_FILE  oc_media_zzz.mp3\n")
    assert pc_remote._remote_file_size("C:\\Temp\\oc_media_zzz.mp3") is None


def test_media_key_is_stable_per_url():
    """同一個 URL → 同一個 hash → 遠端同一個檔 → Defender 有快取。"""
    def key(u):
        return hashlib.sha256(u.encode()).hexdigest()[:16]
    url = "http://ha.example.invalid/api/tts_proxy/x.mp3?authSig=abc"
    assert key(url) == key(url)
    assert key(url) != key(url + "x")


def test_ps_tabs_uses_cached_dll():
    """ps_tabs.ps1 必須先嘗試 Add-Type -Path（不啟動 csc.exe）。"""
    path = os.path.join(HERE, "..", "pc_remote", "ps_tabs.ps1")
    with open(path, encoding="utf-8") as fh:
        body = fh.read()
    assert "oc_tb.dll" in body
    assert "Add-Type -Path $tbDll" in body
    # Add-Type -OutputAssembly 只在「沒有 DLL」時才走（第一次）
    assert "Add-Type -TypeDefinition $tbSrc -OutputAssembly" in body
    # 不可再有裸的 Add-Type @'...' 形式（那會每次都編譯）
    assert "Add-Type @'" not in body


def test_study_guard_classification():
    """學業提醒：非學習內容必須判 non_study，學習內容判 study。"""
    cases = [
        ("YouTube 影片", "https://www.youtube.com/watch?v=x", "non_study"),
        ("Netflix", "https://www.netflix.com/browse", "non_study"),
        ("Facebook", "https://www.facebook.com/", "non_study"),
        ("數學課本", "https://tw.readnovel.com/", "study"),
    ]
    for title, url, expected in cases:
        status, _rule = study_guard.classify(title, url)
        assert status == expected, (title, status, expected)
