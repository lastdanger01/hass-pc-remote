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
    # 學業優先於非學業網域：YouTube 上看教學 → 學業
    check("yt lecture = study",
          sg.classify("Python 教學 完整課程", "youtube.com/watch?v=1")[0],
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
    check("extra study",
          sg.classify("密室逃脫", "youtube.com/watch?v=x",
                      extra_study="密室逃脫")[0],
          sg.STATUS_STUDY)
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
