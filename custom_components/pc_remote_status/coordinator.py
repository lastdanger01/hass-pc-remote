"""PC Remote Status 的資料協調器。

負責定期向 pc-remote 服務要 Chrome 狀態，並把截圖開關同步到兩層：
  1. pc-remote 端（/chrome/screenshot/toggle）—— 真的去不去 Windows 擷取畫面
  2. HA 端 generic camera 整合（config_entries/update）—— HA 是否輪詢截圖

★ 為什麼要動 HA 的 config entry：
  HA 的 generic camera 每 10 秒輪詢一次 still_image_url，
  即使遠端回的是佔位圖，HA 端仍會重載卡片 → 畫面一直跳。
  要真正靜默，必須讓 HA 不再輪詢。
  停用整合是可逆的（disabled_by: user ↔ null），一條 API 即可回復。
"""

from __future__ import annotations

import asyncio
from datetime import timedelta
import logging

from aiohttp import ClientError, ClientSession
from homeassistant.config_entries import ConfigEntry, ConfigEntryDisabler
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import (
    CONF_BASE_URL,
    CONF_CAMERA_ENTRY_ID,
    CONF_INSTANCE,
    CONF_TOKEN,
    DEFAULT_BASE_URL,
    DEFAULT_CAMERA_ENTRY_ID,
    DEFAULT_TOKEN,
    DOMAIN,
    instance_suffix,
)

_LOGGER = logging.getLogger(__name__)

SCAN_INTERVAL = timedelta(seconds=30)


class PcRemoteCoordinator(DataUpdateCoordinator):
    """向 pc-remote 服務輪詢 Chrome 狀態。"""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry,
                 session: ClientSession) -> None:
        self.entry = entry
        self.session = session
        # ★ options 優先於 data ★
        #   data  = 建立 entry 時的初始值（改了也不會自動更新）
        #   options = options flow 寫入的值（可透過 UI / API 改）
        # ★ 2026-12-15：pc-remote 從 .70 搬到 .42 的 supervisor add-on，
        #   base_url 必須能改 → 走 options flow → 這裡讀 options。
        opts = dict(entry.options or {})
        merged = {**dict(entry.data or {}), **opts}

        self.base_url = (merged.get(CONF_BASE_URL) or DEFAULT_BASE_URL).rstrip("/")
        self.token = merged.get(CONF_TOKEN) or DEFAULT_TOKEN
        self.camera_entry_id = (merged.get(CONF_CAMERA_ENTRY_ID)
                                or DEFAULT_CAMERA_ENTRY_ID)
        # ★ instance：多台被控電腦的區分標籤 ★
        # 第一台沒有 instance → suffix 為空 → entity_id 與舊的完全相同。
        self.instance = (merged.get(CONF_INSTANCE) or "").strip()
        self.suffix = instance_suffix(self.instance)

        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=SCAN_INTERVAL,
        )

    def _url(self, path: str, **params) -> str:
        p = dict(params)
        p["token"] = self.token
        from urllib.parse import urlencode
        return f"{self.base_url}{path}?{urlencode(p)}"

    async def _async_fetch_state(self, force: bool = False) -> dict:
        """抓 Chrome 狀態。

        ★ force=True 時穿透 daemon 端的 TTL 快取（2026-12-15 修）：
          daemon 的 /chrome/state 原本完全忽略 force 參數，
          → 「重新整理 Chrome 狀態」按鈕按下去只是重新抓同一份 90 秒前的快取，
            使用者看到「按了沒反應、Chrome 內容不及時」。
          現在 force 會一路傳到 daemon → 真的重新掃一次遠端。
        """
        try:
            async with self.session.get(self._url("/chrome/state",
                                                  force="1" if force else "0"),
                                        timeout=aiohttp_timeout()) as resp:
                resp.raise_for_status()
                return await resp.json()
        except (ClientError, asyncio.TimeoutError, ValueError) as err:
            raise UpdateFailed(f"無法取得 Chrome 狀態: {err}") from err

    async def _async_fetch_shot_state(self) -> bool:
        """查 pc-remote 端截圖開關。"""
        try:
            async with self.session.get(self._url("/chrome/screenshot/state"),
                                        timeout=aiohttp_timeout()) as resp:
                resp.raise_for_status()
                data = await resp.json()
                return bool(data.get("screenshot_enabled"))
        except (ClientError, asyncio.TimeoutError, ValueError) as err:
            _LOGGER.debug("查截圖開關失敗: %s", err)
            return False

    async def _async_fetch_json(self, path: str, **params) -> dict:
        """抓一個 JSON 端點並回傳 dict。"""
        try:
            async with self.session.get(self._url(path, **params),
                                        timeout=aiohttp_timeout()) as resp:
                resp.raise_for_status()
                return await resp.json()
        except (ClientError, asyncio.TimeoutError, ValueError) as err:
            raise UpdateFailed(f"{path} 失敗: {err}") from err

    async def _async_update_data(self) -> dict:
        """定期更新：Chrome 狀態 + 截圖開關狀態 + camera 整合停用狀態。"""
        # ★ 定期更新一律用快取（force=False）：
        #   每次穿透快取都要在遠端 Windows 跑一次 UIA 掃描（約 12–14 秒、
        #   會在桌面彈出隱藏視窗）→ 30 秒輪詢穿透一次太吵。
        #   真正需要最新資料時由 refresh 服務明確 force。
        force = bool(getattr(self, "_force_next", False))
        # 用完就清掉 → 只影響這一次刷新
        self._force_next = False
        state = await self._async_fetch_state(force=force)
        shot = await self._async_fetch_shot_state()
        state["screenshot_enabled"] = shot
        state["camera_polling_enabled"] = self._camera_polling_enabled()
        return state

    def _camera_polling_enabled(self) -> bool:
        """HA 端 camera 整合是否啟用（未停用 = 啟用）。"""
        entry = self.hass.config_entries.async_get_entry(self.camera_entry_id)
        if entry is None:
            return False
        return entry.disabled_by is None

    async def async_force_refresh(self) -> None:
        """強制刷新（穿透 daemon 端 TTL 快取）。

        ★ 這是「Chrome 內容不及時」的正解：
          使用者按「重新整理 Chrome 狀態」→ 這裡會讓下一次更新帶 force=1
          → daemon 真的重新掃一次遠端 Windows 的 Chrome 分頁 → 回最新資料。
        """
        self._force_next = True
        await self.async_request_refresh()

    async def async_set_screenshot(self, enabled: bool) -> bool:
        """切換截圖（只動 pc-remote 端）。

        ★ 為什麼不動 HA 的 camera 整合：
        實測發現 HA 後端根本不會自己輪詢 still_image_url
        （camera entity 的 should_poll = False，HA 核心註解寫「No need to poll cameras」）。
        抓圖的是儀表板 picture-entity 卡片，以 frame_interval = 1/framerate
        = 0.5 秒的間隔向 camera_proxy 要圖。
        停用整合會讓卡片變成紅色「找不到實體」，代價大於效益。
        真正的負載問題用遠端的截圖 TTL 快取解決
        （TTL 內回同一張圖，遠端執行頻率從 0.5 秒一次降到 TTL 一次）。

        回傳 True 表示成功。
        """
        ok = True
        try:
            data = await self._async_fetch_json(
                "/chrome/screenshot/toggle", enabled="true" if enabled else "false")
            if not data.get("ok"):
                ok = False
        except UpdateFailed as err:
            _LOGGER.error("切換 .70 截圖開關失敗: %s", err)
            ok = False
        try:
            await self.async_request_refresh()
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("刷新狀態失敗: %s", err)
        return ok

    async def async_set_camera_polling(self, enabled: bool) -> bool:
        """啟用／停用 HA 端的 generic camera 整合（選用功能）。

        enabled=True  → disabled_by=None（HA 恢復抓圖）
        enabled=False → disabled_by="user"（HA 停用整合，卡片會變紅色）

        ★ 這是給「連卡片都不要有圖」用的選用功能。
        單純不想截圖 → 用 switch.pc_screenshot 就夠，不需要動 HA。

        ★ 為什麼用 async_set_disabled_by 而不是 async_update_entry：
          - async_update_entry(entry, disabled_by=...) 在停用時會拋錯
            （HA 的 entry 卸載流程會回報 OperationNotAllowed），
            服務端就變成 500。
          - HA 自己的 WS 命令 config_entries/disable 就是呼叫
            async_set_disabled_by(entry_id, ConfigEntryDisabler.USER | None)，
            它內部會自動 reload（停用→卸載、啟用→載入）。
        ★ 為什麼動 config entry 而不是 entity：
          輪詢是由整合排程的，只停 entity 不會停止請求，
          整合仍會在跑、狀態卡在 unavailable。
        """
        if not self.camera_entry_id:
            return False
        hass = self.hass
        entry = hass.config_entries.async_get_entry(self.camera_entry_id)
        if entry is None:
            _LOGGER.warning("找不到 camera config entry %s", self.camera_entry_id)
            return False
        target = (ConfigEntryDisabler.USER if not enabled else None)
        try:
            await hass.config_entries.async_set_disabled_by(
                self.camera_entry_id, target)
            return True
        except Exception as err:  # noqa: BLE001
            _LOGGER.error("切換 camera 整合停用狀態失敗: %s", err)
            return False

    async def async_close(self) -> None:
        """關閉時的清理。"""

    async def async_audio_play(self, url: str, volume: float = 0.35) -> tuple[bool, str]:
        """在遠端 Windows 播音。

        回傳 (ok, message)。
        """
        try:
            data = await self._async_fetch_json(
                "/audio/play", url=url, volume=str(volume))
            return bool(data.get("ok")), str(data.get("message") or "")
        except UpdateFailed as err:
            _LOGGER.error("遠端播音失敗: %s", err)
            return False, str(err)

    async def async_audio_stop(self) -> bool:
        """停止遠端 Windows 播音。"""
        try:
            data = await self._async_fetch_json("/audio/stop")
            return bool(data.get("ok"))
        except UpdateFailed as err:
            _LOGGER.error("停止遠端播音失敗: %s", err)
            return False

    async def async_audio_set_volume(self, volume: float) -> bool:
        """設定遠端音量（即時，不必重播）。

        ★ 為什麼要真的送到遠端：
          HA 端的 media_player 只存在自己的 _volume 狀態，
          遠端 MediaPlayer 不會自動知道 → 音量條會「看起來有動但沒聲音變化」。
        """
        try:
            data = await self._async_fetch_json(
                "/audio/volume", volume=str(float(volume)))
            return bool(data.get("ok"))
        except UpdateFailed as err:
            _LOGGER.error("設定遠端音量失敗: %s", err)
            return False

    async def async_audio_set_system_volume(self, pct: float) -> tuple[bool, str]:
        """設定遠端 Windows 的「音訊端點主音量」（0..100）。

        ★ 這是「應用音量」之外的那一層：
          實際響度 ≈ 應用音量 × 系統主音量
          → 主音量只有 26% 時，拉桿拉到 100% 聽起來一樣小。
        ★ daemon 端已改用 CoreAudio（waveOut 是假成功）。
        """
        try:
            data = await self._async_fetch_json(
                "/audio/system-volume", pct=str(float(pct)))
            return bool(data.get("ok")), str(data.get("message") or "")
        except UpdateFailed as err:
            _LOGGER.error("設定系統主音量失敗: %s", err)
            return False, str(err)

    async def async_audio_get_system_volume(self) -> float | None:
        """讀回遠端 Windows 的音訊端點主音量（%）；讀不到回 None。"""
        try:
            data = await self._async_fetch_json("/audio/system-volume/get")
            if not data.get("ok"):
                return None
            pct = data.get("pct")
            return float(pct) if pct is not None else None
        except UpdateFailed as err:
            _LOGGER.debug("讀取系統主音量失敗: %s", err)
            return None

    async def async_audio_pause(self, paused: bool = True) -> bool:
        """暫停／繼續遠端播放。

        ★ 真正送到遠端 → 遠端播放器真的暫停（舊版只改 HA 顯示）。
        """
        try:
            data = await self._async_fetch_json(
                "/audio/pause", paused="1" if paused else "0")
            return bool(data.get("ok"))
        except UpdateFailed as err:
            _LOGGER.error("暫停遠端播音失敗: %s", err)
            return False

    async def async_wake(self) -> tuple[bool, str]:
        """用 Wake-on-LAN 喚醒睡著的遠端電腦。

        ★ 為什麼需要：
          被控的 Windows 會自己睡著（.238 / .79 都發生過）。
          睡著時所有功能都不能用 → 先喚醒再操作。
        ★ 走 daemon 的 /wake 端點（daemon 自己組 magic packet）。
        ★ 喚醒要時間 → 用長一點的 timeout（magic packet 送出很快，
          但網路回應可能慢）。
        """
        try:
            async with self.session.get(
                    self._url("/wake"),
                    timeout=aiohttp_timeout(total=30)) as resp:
                resp.raise_for_status()
                data = await resp.json()
                return bool(data.get("ok")), str(data.get("message") or "")
        except (ClientError, asyncio.TimeoutError, ValueError) as err:
            _LOGGER.error("喚醒遠端電腦失敗: %s", err)
            return False, str(err)

    async def async_audio_status(self) -> dict | None:
        """讀遠端播放狀態（position / duration / paused）。

        ★ 用於畫進度條。
        ★ 不丟例外：讀不到就回 None（呼叫端自己處理）。
        """
        try:
            return await self._async_fetch_json("/audio/status")
        except UpdateFailed as err:
            _LOGGER.debug("讀遠端播放狀態失敗: %s", err)
            return None

    async def async_close_chrome_tab(self, title: str,
                                     mode: str = "contains",
                                     index: int | None = None
                                     ) -> tuple[bool, str]:
        """關閉遠端 Chrome 的某個分頁（只關那一個，其他分頁不動）。

        ★ 兩種定位方式（擇一）：
          - index=<int>：分頁在目標視窗內的序號（0 起算）→ 精準、不受標題影響。
          - title="..."：標題比對（contains / exact）。

        ★ 為什麼需要 index：
          使用者要「每個分頁各自有獨立開關」→ 必須能在有重複標題時
          精準指定其中一個。而且標題可能被網站改寫
          （搜尋引擎會把片名自動糾錯成另一個片名）→ 純靠標題比對不可靠。
          index 的順序與 pc-remote 端回報的 tabs 順序一致。

        ★ 遠端用 UI Automation 呼叫分頁上的「關閉」按鈕 → 不需要搶焦點、
          不會誤點、不影響使用者正在看的分頁。
        ★ 同名分頁有多個時遠端會回 ambiguous → 不猜、不誤關。
        """
        title = (title or "").strip()
        if index is None and not title:
            return False, "empty title"
        params = {"title": title, "mode": mode}
        if index is not None:
            params["index"] = index
        try:
            data = await self._async_fetch_json("/chrome/tab/close", **params)
        except UpdateFailed as err:
            _LOGGER.error("關閉分頁失敗: %s", err)
            return False, str(err)
        ok = bool(data.get("ok"))
        msg = str(data.get("message") or "")
        if not ok and data.get("matches"):
            msg += " | 符合的分頁: " + ", ".join(data.get("matches"))
        return ok, msg

    async def async_open_chrome_tab(self, url: str = "",
                                    query: str = "",
                                    engine: str = "google") -> tuple[bool, str]:
        """在遠端 Chrome 開一個新分頁（既有分頁不動）。

        ★ url 與 query 擇一：
          - url="https://..."  → 直接開這個網址
          - query="關鍵字"    → 開搜尋結果頁（engine 決定搜尋引擎）
        ★ 開新分頁而不是切換：既有分頁完全不受影響。
        """
        url = (url or "").strip()
        query = (query or "").strip()
        if not url and not query:
            return False, "missing url or query"
        params = {}
        if url:
            params["url"] = url
        else:
            params["q"] = query
            params["engine"] = engine or "google"
        try:
            data = await self._async_fetch_json("/chrome/tab/open", **params)
        except UpdateFailed as err:
            _LOGGER.error("開新分頁失敗: %s", err)
            return False, str(err)
        ok = bool(data.get("ok"))
        msg = str(data.get("message") or "")
        if ok:
            # 開完順便刷新，讓感測器上的分頁清單立刻更新
            await self.async_request_refresh()
        return ok, msg

    async def async_audio_broadcast(self, text: str,
                                    volume: float = 0.35) -> tuple[bool, str]:
        """用 HA 的 TTS 把文字廣播到遠端喇叭。

        ★ media_id 是 media-source://tts/tts.edge_tts?message=...
          → pc-remote 端解析成 /api/tts_proxy/xxx.mp3（免認證）→ 遠端直接 GET。
        """
        import urllib.parse
        text = (text or "").strip()
        if not text:
            return False, "empty text"
        media_id = ("media-source://tts/tts.edge_tts?message=%s&cache=true"
                    % urllib.parse.quote(text))
        try:
            data = await self._async_fetch_json(
                "/audio/play", media_id=media_id, volume=str(volume))
            return bool(data.get("ok")), str(data.get("message") or "")
        except UpdateFailed as err:
            _LOGGER.error("廣播失敗: %s", err)
            return False, str(err)


def aiohttp_timeout(total: int = 20):
    """回傳 aiohttp 用的逾時物件。

    ★ 為什麼要能調 total：
      喚醒遠端（/wake）與播放音檔需要比較長的時間，
      20 秒不夠時會被 aiohttp 提前砍掉 → 服務回失敗。
    """
    import aiohttp
    return aiohttp.ClientTimeout(total=total)
