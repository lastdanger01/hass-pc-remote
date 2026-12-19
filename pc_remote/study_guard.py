"""判斷 Chrome 目前分頁是不是「學業相關」，需要的話提醒對方去念書。

★ 為什麼要放在 pc-remote daemon 端，而不是 HA 端：
  - 改 HA 端自訂整合要重啟日常使用的 HA Core → 使用者的硬規則是不准動。
    daemon 重啟不影響 HA（Supervisor 會自己拉回來）→ 安全。
  - TTS 廣播路徑 daemon 端本來就通（broadcast_tts → /audio/play）。
  - 分類規則放公開版 add-on → 保持通用，不含任何使用者個人資訊。

★ 判定順序（這個順序很重要）：
  0. 先看「一律非學業網域」→ 命中就是非學業（★ 優先於學業關鍵字）
     ★ 2026-12-18 使用者要求：只要是 YouTube 就會觸發，
       連 YouTube 上的教學影片也要念。
     ★ 所以這一層必須放在「學業關鍵字」之前，
       否則標題裡有「教學」「課程」就會被第 1 步擋掉 → 不會提醒。
  1. 再看「學業關鍵字」→ 命中就算學業
     ★ 即使網域在非學業清單也算學業。
     例：說明影片網站看「Python 教學」→ 學業（不是偷看娛樂）。
  2. 再看「非學業網域」→ 命中就算非學業
  3. 再看「非學業關鍵字」→ 命中就算非學業
  4. 都不命中 → unknown（保守起見不動作）

★ 為什麼要留 unknown：
  「天氣」「Google 搜尋」「Notion」這類頁面 → 不該被算成在偷看娛樂
  → 不動作。誤報比漏報更煩人（會一直被念）。
  unknown 的頁面使用者可以自己加規則（options flow 有「額外關鍵字」）。

★ 這支模組刻意不做任何「發聲」的事：
  分類（純函式）與「要不要提醒」（有 cooldown、安靜時段、播放中跳過）
  分開寫 → 好測試，也避免邏輯糾在一起。

★ 為什麼放在 pc-remote daemon 而不是 HA 端：
  - 改 HA 端自訂整合要重啟日常使用的 HA Core → 使用者的硬規則是不准動。
  - daemon 重啟不影響 HA（Supervisor 會自己拉回來）→ 安全。
  - TTS 廣播路徑 daemon 端本來就通（broadcast_tts → /audio/play）。
  - 分類規則放公開版 add-on → 保持通用（沒有任何使用者個人資訊）。
"""

from __future__ import annotations

import json
import os
import re
import time
from urllib.parse import urlparse

STATUS_STUDY = "study"
STATUS_NON_STUDY = "non_study"
STATUS_UNKNOWN = "unknown"

STATUS_LABELS = {
    STATUS_STUDY: "學業中",
    STATUS_NON_STUDY: "非學業",
    STATUS_UNKNOWN: "不確定",
}

# ★ 學業關鍵字（比對「標題 + 網址」的小寫文字）★
#   用小寫比對 → 這裡一律寫小寫。
STUDY_KEYWORDS: tuple[str, ...] = (
    # ── 中文：課程 / 作業 / 考試 ──
    "課堂", "課程", "講義", "講堂", "筆記", "考試", "期末", "期中",
    "考古題", "題庫", "作業", "報告", "論文", "實驗", "教材", "課本",
    "必修", "選修", "學分", "成績", "教授", "學校", "大學", "研究所",
    "碩士", "博士", "題解", "解題", "簡報", "投影片",
    # ★ 「教學」：YouTube 上最常見的學業內容形式
    #   （實測 .238 開著 YouTube 教學影片時，沒有這個字會被判成非學業）
    "教學", "教學影片", "教學課程",
    # ── 中文：學科 ──
    "國文", "數學", "物理", "化學", "生物", "歷史", "地理", "政治",
    "公民", "計算機", "演算法", "資料結構", "機器學習", "深度學習",
    "作業系統", "計算機網路", "微積分", "線性代數", "機率", "統計",
    "經濟", "管理", "行銷", "會計", "法律", "哲學", "心理",
    # ── 英文 ──
    "homework", "assignment", "exam", "quiz", "lecture", "course",
    "syllabus", "textbook", "studying", "solutions", "problem set",
    "midterm", "final exam", "thesis", "dissertation", "arxiv",
    "khan academy", "coursera", "udemy", "edx", "moodle",
    "canvas.instructure", "classroom", "quizlet", "anki", "leetcode",
    "hackerrank", "codeforces", "w3schools", "stackoverflow",
    "notebook.google", "docs.google", "drive.google",
)

# ★ 「一律非學業」網域（★ 最高優先，會蓋過學業關鍵字）★
# ★ 為什麼需要這一層：
#   使用者 2026-12-18 明確要求「只要是 youtube 就會觸發」→
#   YouTube 上的教學影片也算偷看，不因為標題有「教學」而放行。
#   原本「學業關鍵字」優先 → 教學影片永遠不會被提醒 → 需求做不到。
#   ★ 放最前面 → YouTube 一定被判 non_study。
# ★ 比對方式同樣是主機名後綴 → www./m./music. 都算。
ALWAYS_NON_STUDY_HOSTS: tuple[str, ...] = (
    "youtube.com",
    "youtu.be",
    "youtube-nocookie.com",
)

# ★ 非學業網域（含子網域比對）★
NON_STUDY_HOSTS: tuple[str, ...] = (
    # 影片 / 娛樂
    "youtube.com", "youtu.be", "netflix.com", "twitch.tv", "hulu.com",
    "disneyplus.com", "primevideo.com", "bilibili.com", "iqiyi.com",
    # 社群
    "facebook.com", "fb.com", "instagram.com", "threads.net",
    "threads.com", "tiktok.com", "douyin.com", "x.com", "twitter.com",
    "reddit.com", "discord.com", "discord.gg", "pinterest.com",
    "tumblr.com", "9gag.tw",
    # 成人（判定為非學業 → 提醒）
    "xvideos.com", "xhamster.com", "pornhub.com", "redtube.com",
    "youporn.com",
    # 遊戲
    "roblox.com", "itch.io", "steamcommunity.com", "kakaogame.com",
    "maplestory.com", "gamer.com.tw",
    # 購物
    "shopee.tw", "tw.momoshop.com", "carousell.com.tw", "ruten.com.tw",
    "露天拍賣", "蝦皮",
)

# ★ 非學業關鍵字（比對「標題 + 網址」的小寫文字）★
NON_STUDY_KEYWORDS: tuple[str, ...] = (
    # ── 中文：影視 / 娛樂 ──
    "電影", "電視劇", "綜藝", "動漫", "卡通", "漫畫", "韓劇", "日劇",
    "美劇", "電競", "網紅", "直播", "實況", "娛樂", "遊戲", "手遊",
    "電玩", "影集", "追劇", "免費看", "星座", "運勢", "戀愛", "偶像",
    # ── 英文 ──
    "full movie", "full episode", "official trailer", "reaction",
    "gameplay", "lets play", "gaming", "entertainment",
)


def _split_keywords(raw: str | None) -> list[str]:
    """把使用者自訂的關鍵字字串（逗號／頓號／換行分隔）拆開。"""
    if not raw:
        return []
    out = []
    for chunk in raw.replace("、", ",").replace("\n", ",").replace("，", ",").split(","):
        kw = chunk.strip().lower()
        if kw:
            out.append(kw)
    return out


def _is_ascii_word(kw: str) -> bool:
    """關鍵字是否為純 ASCII（英文／數字）。"""
    return all(ord(ch) < 128 for ch in kw)


def _keyword_hit(kw: str, blob: str) -> bool:
    """關鍵字是否出現在 blob 裡。

    ★★ 為什麼英文關鍵字要用「詞邊界」比對 ★★
      純子字串比對會造成大量誤報（實測 2026-12-16 寫測試時抓到）：
        - "exam" 會命中 "myblog.example.com"（example 裡的 exam）
        - "course" 會命中 "of-course.com"
        - "history" 會命中 "chrome://history"
      → 誤報成「學業中」就等於完全不提醒 → 功能形同虛設。
      → 所以英文關鍵字要求前後不是「英數字 / 底線 / 連字號」。
      ★ 為什麼連字號也算「詞內」：
        實測抓到的第二個 bug：若只擋英數字，"of-course.com" 的 "-" 會被
        當成邊界 → "course" 命中 → 誤判成學業。
        → 把 "-" 一併視為詞內字元，"of-course" 就不會命中 "course"。

    ★ 中文關鍵字維持子字串比對：
      中文沒有空白分詞，"課程" 就是完整的一個詞 → 不需要詞邊界。
    """
    if not kw or not blob:
        return False
    if _is_ascii_word(kw):
        # 英文：要求詞邊界（前後不是英數字／底線／連字號）
        pattern = r"(?<![a-z0-9_-])" + re.escape(kw) + r"(?![a-z0-9_-])"
        return re.search(pattern, blob) is not None
    # 中文：子字串即可
    return kw in blob


def _host_of(url: str | None) -> str:
    """取網址的主機名（小寫、不含 port）。

    ★ 實測：daemon 回來的網址常常沒有 scheme（例：youtube.com/watch?v=...）
      → 直接 urlparse 會把整串當成 path → netloc 是空的。
      → 沒有 "://" 時要先補 "//" 再解析。
    """
    url = (url or "").strip()
    if not url:
        return ""
    if "://" not in url:
        url = "//" + url
    try:
        host = urlparse(url).netloc.lower()
    except ValueError:
        return ""
    if "@" in host:
        host = host.split("@", 1)[1]
    if host.startswith("www."):
        host = host[4:]
    if ":" in host:
        host = host.split(":", 1)[0]
    return host


def classify(title: str | None = "",
             url: str | None = "",
             extra_study: str | None = "",
             extra_non_study: str | None = "") -> tuple[str, str]:
    """判斷一個分頁是不是學業相關。

    回傳 (status, matched_rule)
      status ∈ {study, non_study, unknown}
      matched_rule = 命中的關鍵字／網域（空字串代表沒命中）

    ★ 使用者自訂的關鍵字優先於內建清單 → 可以直接覆蓋預設判斷。
    """
    title_l = (title or "").strip().lower()
    url_l = (url or "").strip().lower()
    blob = f"{title_l} {url_l}"
    host = _host_of(url_l)

    # 0) 一律非學業網域（★ 最高優先，蓋過學業關鍵字）
    for h in ALWAYS_NON_STUDY_HOSTS:
        if host and (host == h or host.endswith("." + h)):
            return STATUS_NON_STUDY, h

    # 1) 學業關鍵字（含使用者自訂）
    for kw in _split_keywords(extra_study) + list(STUDY_KEYWORDS):
        if _keyword_hit(kw, blob):
            return STATUS_STUDY, kw

    # 2) 非學業網域
    for h in NON_STUDY_HOSTS:
        if host and (host == h or host.endswith("." + h)):
            return STATUS_NON_STUDY, h

    # 3) 非學業關鍵字（含使用者自訂）
    for kw in _split_keywords(extra_non_study) + list(NON_STUDY_KEYWORDS):
        if _keyword_hit(kw, blob):
            return STATUS_NON_STUDY, kw

    # 4) 都不知道 → 保守不動作
    return STATUS_UNKNOWN, ""


class StudyGuardState:
    """提醒狀態（上次提醒時間、最後一次的分頁簽章）。

    ★ 為什麼要存檔而不是放記憶體：
      daemon 重啟後記憶體清空 → 如果沒有 cooldown，
      重啟完馬上又念一次，很煩人。
    ★ 檔案放在 add-on 的 /data（容器重建後保留）。
    """

    def __init__(self, path: str) -> None:
        self.path = path
        self._data = {"last_warn_ts": 0.0, "last_signature": ""}
        self.load()

    def refresh(self) -> dict:
        """★ 重新讀檔（每次檢查前呼叫）。

        ★ 為什麼需要（實測 2026-12-16 踩到的）：
          原本只在 __init__ 讀一次 → 使用者（或管理員）手動刪掉狀態檔，
          記憶體裡的 last_warn_ts 還是舊的 → cooldown 一直被擋住，
          「已經提醒過」這個狀態變成無法重置。
        ★ 所以每次 should_warn 前都重讀 → 外部改檔立刻生效。
          檔案不存在 → 當作沒提醒過（= 可以重新提醒）。
        """
        try:
            mtime = os.path.getmtime(self.path)
        except OSError:
            # 檔案不存在 → 清空記憶體狀態 → 可以重新提醒
            self._data = {"last_warn_ts": 0.0, "last_signature": ""}
            return dict(self._data)
        if getattr(self, "_mtime", None) != mtime:
            self.load()
            self._mtime = mtime
        return dict(self._data)

    def load(self) -> dict:
        """讀檔（失敗就用預設值，不要讓整合載入失敗）。"""
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, dict):
                self._data.update({k: v for k, v in data.items()
                                   if k in self._data})
        except (OSError, ValueError):
            pass
        return dict(self._data)

    def save(self) -> None:
        """寫檔（原子寫，避免寫到一半被讀到壞檔）。"""
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(self._data, fh, ensure_ascii=False)
            os.replace(tmp, self.path)
        except OSError:
            pass

    @property
    def last_warn_ts(self) -> float:
        return float(self._data.get("last_warn_ts") or 0.0)

    @property
    def last_signature(self) -> str:
        return str(self._data.get("last_signature") or "")

    def mark_warned(self, signature: str, now: float | None = None) -> None:
        """記錄「剛剛提醒過」。"""
        self._data["last_warn_ts"] = float(now if now is not None else time.time())
        self._data["last_signature"] = signature or ""
        self.save()

    def should_warn(self, signature: str, cooldown_seconds: float,
                    now: float | None = None) -> bool:
        """現在該不該提醒。

        ★ cooldown 是「固定時間窗」，不會因為分頁換了就重置。
          → 否則切一下分頁再切回來就能洗掉 cooldown，一直被念。
        ★ 先 refresh() → 外部刪掉／修改狀態檔能立即生效。
        """
        self.refresh()
        now = float(now if now is not None else time.time())
        return (now - self.last_warn_ts) >= float(cooldown_seconds)
