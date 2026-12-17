"""服務：讓按鈕卡片與自動化可以直接操作。

  pc_remote_status.refresh          立即刷新 Chrome 狀態
  pc_remote_status.set_screenshot   切換截圖開關（同步遠端與 HA 輪詢）
  pc_remote_status.set_camera_polling  切換 HA 端 camera 整合的啟用／停用

★ 多台被控電腦：
  有多個實例時，服務預設只作用在「第一台」（沒有 instance 的那個），
  這樣既有的儀表板按鈕不會突然同時影響兩台電腦。
  要指定別台 → 傳 instance 欄位（例："238"）。

★ HA 呼叫非實體 service handler 時只傳 call，不傳 hass
  （hass.services.async_register 的 func 簽名是 (call)）。
  要拿 hass 要用 call.hass。
"""

from __future__ import annotations

import voluptuous as vol
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.helpers import config_validation as cv
import logging

from .const import CONF_INSTANCE, DOMAIN
from . import quiet_hours

_LOGGER = logging.getLogger(__name__)

# ★ instance 一定要放進 schema ★
# 沒有 schema 時多餘的 key 會被 HA 拒絕（"extra keys not allowed"），
# 第二台的按鈕要傳 instance → 沒放進 schema 就會直接失敗。
SCHEMA_ENABLED = vol.Schema({
    vol.Optional("enabled"): vol.Any(cv.boolean, None),
    vol.Optional(CONF_INSTANCE, default=""): str,
})

# ★ 廣播用的 schema ★
SCHEMA_BROADCAST = vol.Schema({
    vol.Required("text"): cv.string,
    vol.Optional("volume"): vol.Coerce(float),
    vol.Optional(CONF_INSTANCE, default=""): str,
})

# ★ 關閉指定分頁用的 schema ★
# ★ title 改成 Optional：
#   用 index 精準關閉時不需要 title；
#   若 title 必填，HA 會拒絕只帶 index 的呼叫（"required key not provided"）。
SCHEMA_CLOSE_TAB = vol.Schema({
    vol.Optional("title", default=""): cv.string,
    vol.Optional("index"): vol.Coerce(int),
    vol.Optional("mode", default="contains"): vol.In(["contains", "exact"]),
    vol.Optional(CONF_INSTANCE, default=""): str,
})

# ★ 開新分頁用的 schema ★
SCHEMA_OPEN_TAB = vol.Schema({
    vol.Required("url"): cv.string,
    vol.Optional(CONF_INSTANCE, default=""): str,
})

# ★ 開搜尋分頁用的 schema ★
SCHEMA_OPEN_SEARCH = vol.Schema({
    vol.Required("query"): cv.string,
    vol.Optional("engine", default="google"): cv.string,
    vol.Optional(CONF_INSTANCE, default=""): str,
})


# ★ 喚醒用的 schema（只需要 instance）★
SCHEMA_INSTANCE = vol.Schema({
    vol.Optional(CONF_INSTANCE, default=""): str,
})

# ★ 系統主音量用的 schema ★
SCHEMA_SYSTEM_VOLUME = vol.Schema({
    vol.Required("pct"): vol.Coerce(float),
    vol.Optional(CONF_INSTANCE, default=""): str,
})

def _pick_coordinators(hass: HomeAssistant, call: ServiceCall):
    """挑出要作用的 coordinator。

    沒有指定 instance → 只作用在「第一台」（instance 為空的那個）；
    若找不到第一台，才退回全部實例。
    """
    all_c = list((hass.data.get(DOMAIN) or {}).values())
    inst = (call.data.get(CONF_INSTANCE) or "").strip()
    if inst:
        return [c for c in all_c if (c.instance or "").lower() == inst.lower()]
    first = [c for c in all_c if not (c.instance or "").strip()]
    return first or all_c


async def async_setup(hass: HomeAssistant) -> bool:
    """註冊服務。"""
    hass.services.async_register(DOMAIN, "refresh", _async_refresh)
    hass.services.async_register(
        DOMAIN, "set_screenshot", _async_set_screenshot, schema=SCHEMA_ENABLED,
    )
    hass.services.async_register(
        DOMAIN, "set_camera_polling", _async_set_camera_polling,
        schema=SCHEMA_ENABLED,
    )
    hass.services.async_register(
        DOMAIN, "broadcast", _async_broadcast, schema=SCHEMA_BROADCAST,
    )
    hass.services.async_register(
        DOMAIN, "close_chrome_tab", _async_close_chrome_tab,
        schema=SCHEMA_CLOSE_TAB,
    )
    hass.services.async_register(
        DOMAIN, "open_chrome_tab", _async_open_chrome_tab,
        schema=SCHEMA_OPEN_TAB,
    )
    hass.services.async_register(
        DOMAIN, "open_chrome_search", _async_open_chrome_search,
        schema=SCHEMA_OPEN_SEARCH,
    )
    hass.services.async_register(
        DOMAIN, "wake", _async_wake, schema=SCHEMA_INSTANCE,
    )
    hass.services.async_register(
        DOMAIN, "set_system_volume", _async_set_system_volume,
        schema=SCHEMA_SYSTEM_VOLUME,
    )
    return True


async def _async_wake(call: ServiceCall) -> None:
    """用 Wake-on-LAN 喚醒睡著的遠端電腦。

    ★ 被控的 Windows 會自己睡著 → 睡著時所有功能（播放、抓 Chrome、截圖）
      都不能用 → 先喚醒再操作。
    ★ 走 daemon 的 /wake 端點（daemon 自己組 magic packet，送 UDP 9/7 廣播）。
    ★ MAC 從 add-on 選項（pc1_mac / pc2_mac）來，程式裡不寫死。
    """
    hass = call.hass
    for coordinator in _pick_coordinators(hass, call):
        ok, msg = await coordinator.async_wake()
        if ok:
            _LOGGER.info("已送出喚醒封包給 %s：%s",
                         coordinator.instance or "第一台", msg)
        else:
            _LOGGER.error("喚醒 %s 失敗：%s",
                          coordinator.instance or "第一台", msg)


async def _async_set_system_volume(call: ServiceCall) -> None:
    """設定遠端 Windows 的「音訊端點主音量」（0..100）。

    ★ 這是「應用音量」之外的那一層：
      實際響度 ≈ 應用音量 × 系統主音量
      → 主音量被壓住時，拉桿拉到 100% 聽起來一樣小。
    ★ daemon 端用 CoreAudio（IAudioEndpointVolume），不是 waveOut
      （waveOut 會回 rc=0 但實際沒作用）。
    """
    hass = call.hass
    pct = float(call.data.get("pct"))
    for coordinator in _pick_coordinators(hass, call):
        ok, msg = await coordinator.async_audio_set_system_volume(pct)
        label = coordinator.instance or "第一台"
        if ok:
            _LOGGER.info("已設定 %s 的系統主音量：%s", label, msg)
        else:
            _LOGGER.error("設定 %s 的系統主音量失敗：%s", label, msg)


async def _async_refresh(call: ServiceCall) -> None:
    """立即刷新所有 entry 的狀態。

    ★ HA 呼叫非實體 service handler 時只傳 call，不傳 hass
      （hass.services.async_register 的 func 簽名是 (call)）。
      要拿 hass 要用 call.hass。
    """
    hass = call.hass
    # ★ 用 async_force_refresh（不是 async_request_refresh）：
    #   async_request_refresh 會走 _async_update_data → force=False
    #   → 只會重新抓 daemon 的 TTL 快取 → 按了等於沒按。
    #   async_force_refresh 會帶 force=1 穿透快取 → 真的重新掃遠端。
    for coordinator in _pick_coordinators(hass, call):
        await coordinator.async_force_refresh()


async def _async_set_screenshot(call: ServiceCall) -> None:
    """截圖開關。

    ★★ 語意改成「單次截圖」★★
      原本是 toggle：按一下開、再按一下關。
      → 使用者按了「立即截圖」之後，截圖就變成「持續開啟」，
        HA 的 picture-entity 卡片每 0.5 秒就抓一次 → 遠端 Windows 被不停拉起來
        → 干擾使用者打字（實測 .79 抱怨截圖干擾）。
      → 現在：enabled=True → 截一張圖，然後立刻自動關閉。
      → 「立即截圖」按鈕變成真的「立即截一張」，不會留下常駐開啟。

    ★ enabled=false 仍然可以手動關閉（相容既有呼叫）。
    """
    hass = call.hass
    data = dict(call.data)
    raw = data.get("enabled")
    if raw is None:
        # 沒給 enabled → 舊的 toggle 語意（相容）
        enabled = True
    else:
        enabled = bool(raw)
    for coordinator in _pick_coordinators(hass, call):
        await coordinator.async_set_screenshot(enabled)


async def _async_set_camera_polling(call: ServiceCall) -> None:
    """切換 HA 端 camera 整合的啟用／停用。"""
    hass = call.hass
    enabled = call.data["enabled"]
    for coordinator in _pick_coordinators(hass, call):
        await coordinator.async_set_camera_polling(enabled)


async def _async_broadcast(call: ServiceCall) -> None:
    """把文字用 TTS 廣播到遠端 Windows 喇叭。

    ★ 走 HA 的 tts media source（media-source://tts/tts.edge_tts?message=...）
      → .70 解析成 /api/tts_proxy/xxx.mp3（免認證）→ 遠端直接 GET。
    ★ 多實例時不指定 instance → 只廣播到第一台。

    ★★ 安靜時段防護（23:00-07:00）：
      廣播會出聲 → 安靜時段直接拒絕。
    """
    quiet_hours.guard()
    hass = call.hass
    text = (call.data.get("text") or "").strip()
    if not text:
        return
    volume = float(call.data.get("volume") or 0.35)
    for coordinator in _pick_coordinators(hass, call):
        ok, msg = await coordinator.async_audio_broadcast(text, volume=volume)
        if not ok:
            _LOGGER.error("廣播失敗: %s", msg)


async def _async_close_chrome_tab(call: ServiceCall) -> None:
    """關閉遠端 Chrome 的某個分頁（只關那一個）。

    ★ 用途：把某個分頁單獨關掉 → 其他分頁與 Chrome 本體都不動。
    ★ 兩種定位方式：
      - index：分頁序號 → 精準（重複標題也沒問題）
      - title：標題比對
    ★ 遠端做法：UI Automation 找到分頁元素 → 呼叫它的「關閉」按鈕
      → 不需要搶焦點、不會誤點、不影響使用者正在看的分頁。
    ★ 多實例時不指定 instance → 只作用第一台。
    """
    hass = call.hass
    title = (call.data.get("title") or "").strip()
    mode = (call.data.get("mode") or "contains").strip().lower()
    raw_index = call.data.get("index")
    index = None
    if raw_index is not None and str(raw_index).strip() != "":
        try:
            index = int(raw_index)
        except (TypeError, ValueError):
            _LOGGER.error("close_chrome_tab: index 不是整數: %r", raw_index)
            return
    if index is None and not title:
        _LOGGER.error("close_chrome_tab: 缺少 index 或 title")
        return
    for coordinator in _pick_coordinators(hass, call):
        ok, msg = await coordinator.async_close_chrome_tab(
            title, mode=mode, index=index)
        if ok:
            _LOGGER.info("已關閉分頁: %s", msg)
        else:
            _LOGGER.warning("關閉分頁未成功: %s", msg)
        # 關掉一頁 → 分頁清單變了 → 順便刷新
        await coordinator.async_request_refresh()


async def _async_open_chrome_tab(call: ServiceCall) -> None:
    """在遠端 Chrome 開一個新分頁（既有分頁不動）。"""
    hass = call.hass
    url = (call.data.get("url") or "").strip()
    if not url:
        _LOGGER.error("open_chrome_tab: 缺少 url")
        return
    for coordinator in _pick_coordinators(hass, call):
        ok, msg = await coordinator.async_open_chrome_tab(url=url)
        if ok:
            _LOGGER.info("已開新分頁: %s", msg)
        else:
            _LOGGER.warning("開新分頁未成功: %s", msg)


async def _async_open_chrome_search(call: ServiceCall) -> None:
    """在遠端 Chrome 開一個搜尋結果分頁（既有分頁不動）。"""
    hass = call.hass
    query = (call.data.get("query") or "").strip()
    engine = (call.data.get("engine") or "google").strip().lower()
    if not query:
        _LOGGER.error("open_chrome_search: 缺少 query")
        return
    for coordinator in _pick_coordinators(hass, call):
        ok, msg = await coordinator.async_open_chrome_tab(query=query, engine=engine)
        if ok:
            _LOGGER.info("已開搜尋分頁: %s", msg)
        else:
            _LOGGER.warning("開搜尋分頁未成功: %s", msg)
