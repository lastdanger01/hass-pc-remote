#!/usr/bin/env python3
"""study guard 的本機邏輯測試（不碰任何遠端電腦、不發聲）。

★ 為什麼要寫這個：
  分類 + 冷卻 + 安靜時段 + 播放中跳過，這四件事組合起來很容易出錯
  → 寫成可重複執行的測試，改規則後跑一次就知道有沒有壞。
★ 用法：python3 tests/test_study_guard.py
"""

import importlib.util
import json
import os
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "pc_remote"))

spec = importlib.util.spec_from_file_location(
    "study_guard", os.path.join(ROOT, "pc_remote", "study_guard.py"))
sg = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sg)

FAILED = []
PASSED = [0]


def check(name, got, want):
    if got == want:
        PASSED[0] += 1
    else:
        FAILED.append("%s: got=%r want=%r" % (name, got, want))
        print("  FAIL %s: got=%r want=%r" % (name, got, want))


def test_speak_interval():
    """發聲頻率（speak_interval）的正規化。

    ★ 這支測試直接驗 pc_remote.py 裡的 load_config 邏輯
      → 抽出那一段程式碼來跑（避免 import 整個 daemon 造成副作用）。
    """
    print("[發聲頻率]")
    import json as _json
    import tempfile as _tf

    ROOT_DIR = ROOT
    src = open(os.path.join(ROOT_DIR, "pc_remote", "pc_remote.py"), encoding="utf-8").read()
    ns = {"os": os, "json": _json}
    d_start = src.index("_STUDY_DEFAULTS = {")
    d_end = src.index("# ★ 執行期設定（每次檢查前重讀 → 改檔即生效）")
    exec(src[d_start:d_end], ns)
    exec(src[src.index("def _truthy(value)"):
             src.index("def study_guard_save_config")], ns)
    load = ns["study_guard_load_config"]

    tmp = _tf.mktemp(suffix=".json")
    ns["STUDY_GUARD_CONFIG_FILE"] = tmp

    def _wf(d):
        with open(tmp, "w", encoding="utf-8") as fh:
            _json.dump(d, fh)
        return load()

    check("預設 60 秒", _wf({"enabled": True})["speak_interval"], 60.0)
    check("舊檔只有 cooldown → 仍 60",
          _wf({"enabled": True, "cooldown": 1800})["speak_interval"], 60.0)
    check("指定 30 秒", _wf({"enabled": True, "speak_interval": 30})["speak_interval"], 30.0)
    check("指定 45 秒", _wf({"enabled": True, "speak_interval": 45})["speak_interval"], 45.0)
    check("0 → 夾到 1", _wf({"enabled": True, "speak_interval": 0})["speak_interval"], 1.0)
    check("負數 → 夾到 1", _wf({"enabled": True, "speak_interval": -5})["speak_interval"], 1.0)
    ns["STUDY_GUARD_CONFIG_FILE"] = os.path.join(_tf.gettempdir(), "nope_xyz.json")
    check("檔案不存在 → 60", load()["speak_interval"], 60.0)
    # ★ 測完要改回來 → 否則後面的 _wf 寫 tmp 但 load 讀別的檔 → 結果錯亂
    ns["STUDY_GUARD_CONFIG_FILE"] = tmp

    # ★ 環境變數 vs 設定檔：設定檔必須優先
    #   （實測踩到：環境變數 90 + 寫入 33 → 讀回 90 → HA 端改了沒用）
    ns["_STUDY_DEFAULTS"]["speak_interval"] = "90"
    check("只有環境變數 90 → 90",
          _wf({"enabled": True})["speak_interval"], 90.0)
    check("設定檔 33 + 環境變數 90 → 33（設定檔優先）",
          _wf({"enabled": True, "speak_interval": 33})["speak_interval"], 33.0)
    ns["_STUDY_DEFAULTS"]["speak_interval"] = ""

    # ★ close_non_study（嚴苛模式）：預設 off → 一般監控只有聲音
    check("預設 close_non_study = False",
          _wf({"enabled": True})["close_non_study"], False)
    check("明確開啟 → True",
          _wf({"enabled": True, "close_non_study": True})["close_non_study"], True)
    check("字串 'true' → True",
          _wf({"enabled": True, "close_non_study": "true"})["close_non_study"], True)
    check("字串 'false' → False",
          _wf({"enabled": True, "close_non_study": "false"})["close_non_study"], False)
    # 環境變數只當初始值 → 設定檔優先
    ns["_STUDY_DEFAULTS"]["close_non_study"] = "on"
    check("只有環境變數 on → True",
          _wf({"enabled": True})["close_non_study"], True)
    check("設定檔 false + 環境變數 on → False（設定檔優先）",
          _wf({"enabled": True, "close_non_study": False})["close_non_study"], False)
    ns["_STUDY_DEFAULTS"]["close_non_study"] = "off"
    if os.path.exists(tmp):
        os.unlink(tmp)


def test_host():
    print("[host 解析]")
    check("no scheme", sg._host_of("youtube.com/watch?v=1"), "youtube.com")
    check("https", sg._host_of("https://www.google.com/x"), "google.com")
    check("www strip", sg._host_of("https://www.instagram.com/a/"), "instagram.com")
    check("port", sg._host_of("https://example.com:8080/a"), "example.com")
    check("empty", sg._host_of(""), "")
    check("none", sg._host_of(None), "")
    check("userinfo", sg._host_of("https://u:p@example.com/a"), "example.com")


def test_classify():
    print("[分類]")
    # ★ 2026-12-18 使用者要求：「只要是 youtube 就會觸發」
    #   → YouTube 最高優先於學業關鍵字（教學影片也要念）。
    check("yt lecture = non_study",
          sg.classify("Python 教學 完整課程", "youtube.com/watch?v=1")[0],
          sg.STATUS_NON_STUDY)
    check("youtu.be = non_study",
          sg.classify("教學", "youtu.be/abc")[0],
          sg.STATUS_NON_STUDY)
    check("music.youtube = non_study",
          sg.classify("教學", "music.youtube.com/watch?v=1")[0],
          sg.STATUS_NON_STUDY)
    check("youtube-nocookie = non_study",
          sg.classify("教學", "www.youtube-nocookie.com/embed/1")[0],
          sg.STATUS_NON_STUDY)
    # ★ 非 YouTube 的教學頁仍是學業（沒有被新規則影響）
    check("other site lecture = study",
          sg.classify("Python 教學 完整課程", "some-courses.example.org/x")[0],
          sg.STATUS_STUDY)
    # 純娛樂影片 → 非學業
    check("yt drama = non_study",
          sg.classify("(134) 《琅琊榜》第44集 - YouTube",
                      "youtube.com/watch?v=DQI_QNYaqqU")[0],
          sg.STATUS_NON_STUDY)
    # 社群 → 非學業
    check("instagram",
          sg.classify("(2) Instagram", "instagram.com/reels/x/")[0],
          sg.STATUS_NON_STUDY)
    check("threads",
          sg.classify("(9+) 單行戀", "threads.com/@a/post/b")[0],
          sg.STATUS_NON_STUDY)
    # 學業關鍵字
    check("notebooklm",
          sg.classify("NotebookLM - Google Notebook",
                      "notebook.google.com/notebook/x")[0],
          sg.STATUS_STUDY)
    check("ocw 課程",
          sg.classify("作業系統 課程", "ocw.cu.edu.tw/")[0],
          sg.STATUS_STUDY)
    # 未知 → 不動作
    check("weather = unknown",
          sg.classify("天氣 - 中央氣象署", "www.cwa.gov.tw/")[0],
          sg.STATUS_UNKNOWN)
    check("google search = unknown",
          sg.classify("毒唯 - Google 搜尋",
                      "https://www.google.com/search?q=x")[0],
          sg.STATUS_UNKNOWN)
    check("line = unknown",
          sg.classify("LINE 聊天", "web.line.me")[0],
          sg.STATUS_UNKNOWN)
    # 使用者自訂關鍵字優先
    # ★ 例外：YouTube 屬於「一律非學業」→ 連使用者自訂的學業關鍵字也蓋不掉。
    check("extra study on non-yt",
          sg.classify("密室逃脫", "example.com/watch?v=x",
                      extra_study="密室逃脫")[0],
          sg.STATUS_STUDY)
    check("yt beats extra study",
          sg.classify("密室逃脫", "youtube.com/watch?v=x",
                      extra_study="密室逃脫")[0],
          sg.STATUS_NON_STUDY)
    check("extra non study",
          sg.classify("我的部落格", "myblog.example.com",
                      extra_non_study="我的部落格")[0],
          sg.STATUS_NON_STUDY)


def test_keyword_boundary():
    """★ 回歸測試：英文關鍵字必須用詞邊界比對。

    ★ 這是 2026-12-16 寫測試時實際抓到的 bug：
      純子字串比對會讓 "exam" 命中 "example.com"
      → 誤判成學業中 → 永遠不提醒 → 功能形同虛設。
    """
    print("[英文詞邊界]")
    # "exam" 不該命中 "example"
    check("exam not in example",
          sg.classify("我的部落格", "myblog.example.com")[0],
          sg.STATUS_UNKNOWN)
    check("exam not in 'example' word",
          sg.classify("for example only", "example.com")[0],
          sg.STATUS_UNKNOWN)
    # 但真的考試還是學業
    check("real exam = study",
          sg.classify("期末考試", "example.edu/exam")[0],
          sg.STATUS_STUDY)
    check("exam alone = study",
          sg.classify("exam", "site.edu/x")[0],
          sg.STATUS_STUDY)
    # 其他常見誤判
    check("history not in chrome://history",
          sg.classify("chrome://history", "chrome://history")[0],
          sg.STATUS_UNKNOWN)
    check("course not in of-course.com",
          sg.classify("shop", "of-course.com")[0],
          sg.STATUS_UNKNOWN)
    # 中文維持子字串比對
    check("中文課程 = study",
          sg.classify("線上課程進度", "x.com")[0],
          sg.STATUS_STUDY)


def test_state_cooldown():
    print("[冷卻 / 狀態檔]")
    with tempfile.TemporaryDirectory() as td:
        path = os.path.join(td, "state.json")
        st = sg.StudyGuardState(path)
        now = time.time()

        check("first should warn", st.should_warn("sig", 1800, now=now), True)
        st.mark_warned("sig", now=now)
        check("after warn -> cooldown", st.should_warn("sig", 1800, now=now), False)
        check("after cooldown -> warn",
              st.should_warn("sig", 1800, now=now + 1801), True)

        # 換簽章也擋住（cooldown 是時間窗，不是簽章）
        st.mark_warned("sig2", now=now)
        check("different sig still cooldown",
              st.should_warn("sig3", 1800, now=now + 10), False)

        # 重讀檔 → 狀態要保留（daemon 重啟不該又念一次）
        st2 = sg.StudyGuardState(path)
        check("persisted across restart",
              st2.should_warn("sig", 1800, now=now + 10), False)
        check("persisted ts", int(st2.last_warn_ts), int(now))

        # 壞檔不讓整合爆掉
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("{not json")
        st3 = sg.StudyGuardState(path)
        check("corrupt file -> default", st3.last_warn_ts, 0.0)


def test_state_external_reset():
    """★ 回歸測試：外部刪掉狀態檔 → cooldown 要能重置。

    ★ 這是 2026-12-16 實測時踩到的 bug：
      狀態只在 __init__ 讀檔 → 使用者手動刪掉狀態檔後，
      記憶體裡的 last_warn_ts 還是舊的 → 一直被 cooldown 擋住。
    """
    print("[外部重設 cooldown]")
    with tempfile.TemporaryDirectory() as td:
        path = os.path.join(td, "state.json")
        st = sg.StudyGuardState(path)
        now = time.time()
        st.mark_warned("sig", now=now)
        check("warned -> blocked", st.should_warn("sig", 1800, now=now), False)

        # 外部刪掉狀態檔
        os.unlink(path)
        check("deleted file -> can warn again",
              st.should_warn("sig", 1800, now=now), True)

        # 外部改成舊的時間戳 → 也應該能提醒
        st.mark_warned("sig", now=now)
        check("warned again -> blocked", st.should_warn("sig", 1800, now=now), False)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({"last_warn_ts": now - 9999, "last_signature": "x"}, fh)
        check("externally rewound -> can warn",
              st.should_warn("sig", 1800, now=now), True)


def test_quiet_hours():
    print("[安靜時段]")
    # 這段邏輯在 pc_remote.py 裡（daemon 端），這裡用同樣的規則驗證
    def quiet(hour, start=23, end=7):
        if start > end:
            return hour >= start or hour < end
        return start <= hour < end

    check("22:00 not quiet", quiet(22), False)
    check("23:00 quiet", quiet(23), True)
    check("00:00 quiet", quiet(0), True)
    check("06:59 quiet", quiet(6), True)
    check("07:00 not quiet", quiet(7), False)
    check("12:00 not quiet", quiet(12), False)


def test_split_keywords():
    print("[關鍵字拆分]")
    check("comma", sg._split_keywords("a, b ,c"), ["a", "b", "c"])
    check("chinese comma", sg._split_keywords("a，b、c"), ["a", "b", "c"])
    check("newline", sg._split_keywords("a\nb"), ["a", "b"])
    check("empty", sg._split_keywords(""), [])
    check("none", sg._split_keywords(None), [])


def main():
    print("=== study guard 測試 ===")
    test_speak_interval()
    test_host()
    test_classify()
    test_keyword_boundary()
    test_state_cooldown()
    test_state_external_reset()
    test_quiet_hours()
    test_split_keywords()
    print()
    if FAILED:
        print("失敗 %d 項 / 通過 %d 項" % (len(FAILED), PASSED[0]))
        for f in FAILED:
            print("  -", f)
        return 1
    print("全部通過（%d 項）" % PASSED[0])
    return 0


if __name__ == "__main__":
    sys.exit(main())
