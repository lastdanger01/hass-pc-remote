"""PC Remote Status — 顯示遠端 Windows PC 上 Chrome 的內容。

實體：
  binary_sensor.pc_chrome_foreground  Chrome 是否在畫面前景（on/off）
  sensor.pc_chrome_current_tab        目前分頁標題，attributes 帶全部分頁
  switch.pc_screenshot                截圖開關（同時控制遠端與 HA 端輪詢）

背景：資料來自 pc-remote 服務（add-on 或獨立執行，見 README）。
該服務用 UI Automation 讀出 Chrome 分頁，並以 History DB 補齊非目前分頁的網址。
"""

from __future__ import annotations

import logging
import os

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import DOMAIN
from .config_flow import PcRemoteStatusOptionsFlow
from .coordinator import PcRemoteCoordinator
from .services import async_setup as _async_setup_services

_LOGGER = logging.getLogger(__name__)

PLATFORMS = [Platform.BINARY_SENSOR, Platform.SENSOR, Platform.SWITCH,
             Platform.MEDIA_PLAYER]

# ★ 自訂卡片 ★
#   卡片 JS 放在整合自己的目錄 → 整合用 http 的 static path 把它伺服出去
#   → 使用者不需要手動把檔案丟到 /config/www。
#   每個項目：(檔名, 對外路徑)
CARDS = [
    ("chrome-tabs-card.js", "/pc_remote_status/chrome-tabs-card.js"),
    ("pc-volume-card.js", "/pc_remote_status/pc-volume-card.js"),
]


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    """YAML 設定時註冊服務。"""
    await _async_setup_card(hass)
    return await _async_setup_services(hass)


async def _async_setup_card(hass: HomeAssistant) -> None:
    """把自訂卡片伺服出去，並自動註冊成 Lovelace 資源。

    ★ 為什麼要在整合裡做：
      讓別人安裝後「不需要再手動做任何設定」就能用卡片。
      如果要求使用者自己去 /config/www 放檔案 + 手動加 Lovelace 資源，
      安裝門檻會高很多，也很容易卡住。
    """
    for filename, url_path in CARDS:
        await _async_setup_one_card(hass, filename, url_path)


def _copy_card_to_www(src: str, dst: str) -> str:
    """把卡片檔複製到 /config/www，回傳內容雜湊（當版本號用）。

    ★ 為什麼走 /config/www 而不是自己註冊靜態路徑：
      HA 的 aiohttp router 在啟動後就被 freeze，
      在執行期呼叫 hass.http.async_register_static_paths 會被丟掉
      → 卡片路徑 404、卡片靜默不渲染。
      /local/ 是 HA 內建的靜態服務（伺服 /config/www），
      完全不需要動 router → 任何時候都拿得到。
    """
    import hashlib
    import shutil

    with open(src, "rb") as fh:
        data = fh.read()
    digest = hashlib.md5(data).hexdigest()[:8]
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    # 內容沒變就不重寫（避免每次 reload 都動到檔案 → 前端快取失效）
    try:
        with open(dst, "rb") as fh:
            if fh.read() == data:
                return digest
    except OSError:
        pass
    shutil.copyfile(src, dst)
    return digest


async def _async_setup_one_card(hass: HomeAssistant, filename: str,
                                url_path: str) -> None:
    """把卡片複製到 /config/www，並註冊成 Lovelace 資源。"""
    card_path = os.path.join(os.path.dirname(__file__), filename)
    if not os.path.exists(card_path):
        _LOGGER.warning("找不到卡片檔 %s → 該卡片不可用", card_path)
        return

    # 1) 複製到 /config/www → 前端用 /local/<filename> 載入
    www_path = hass.config.path("www", filename)
    try:
        digest = await hass.async_add_executor_job(
            _copy_card_to_www, card_path, www_path)
    except Exception as err:  # noqa: BLE001
        _LOGGER.warning("無法複製卡片到 www: %s", err)
        return

    # 2) 註冊成 Lovelace 資源（storage mode 的前端才吃 resources）
    local_url = f"/local/{filename}"
    try:
        from homeassistant.components.lovelace import DOMAIN as LL_DOMAIN
        from homeassistant.components.lovelace.const import LOVELACE_DATA

        ll_data = hass.data.get(LOVELACE_DATA)
        collection = getattr(ll_data, "resources", None)
        if collection is None:
            # YAML mode 的 Lovelace → 沒有 resources collection，跳過即可
            _LOGGER.debug("Lovelace 非 storage mode → 不註冊卡片資源")
            return
        url = f"{local_url}?v={digest}"
        # 先清掉同一個檔案的舊資源（避免每次 reload 多一筆重複項目）
        for item in list(collection.items):
            if (item.get("url") or "").split("?")[0] == local_url:
                if item.get("url") == url:
                    return
                try:
                    await collection.async_delete_item(item["id"])
                except Exception:  # noqa: BLE001
                    pass
        await collection.async_create_item({"res_type": "module", "url": url})
        _LOGGER.info("已註冊 Lovelace 卡片資源: %s", url)
    except Exception as err:  # noqa: BLE001
        _LOGGER.warning("無法註冊 Lovelace 卡片資源 %s: %s", local_url, err)

    # 3) 另外也註冊 /pc_remote_status/... 路徑（安裝當下 router 還沒 freeze 時有效）
    try:
        from homeassistant.components.http import StaticPathConfig

        await hass.http.async_register_static_paths(
            [StaticPathConfig(url_path, card_path, False)]
        )
    except Exception as err:  # noqa: BLE001
        _LOGGER.debug("整合靜態路徑 %s 未註冊（router 可能已 freeze）: %s",
                      url_path, err)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """設定一個 config entry。"""
    # 服務要註冊在 async_setup_entry：
    # 只有 YAML 設定的整合才會呼叫 async_setup，
    # 走 config flow 新增的整合不會 → 服務會漏掉。
    # ★ 無條件註冊服務（不要用「refresh 已存在就跳過」）：
    #   舊邏輯只在第一個 entry 設定時註冊一次，
    #   之後新增的服務（例如 close_chrome_tab）在 reload config entry 時
    #   永遠不會被註冊 → 服務呼叫找不到。
    #   hass.services.async_register 對已註冊的服務是覆蓋（冪等），
    #   多個 entry 各自呼叫也不會出錯。
    await _async_setup_card(hass)
    await _async_setup_services(hass)
    session = async_get_clientsession(hass)
    coordinator = PcRemoteCoordinator(hass, entry, session)
    await coordinator.async_config_entry_first_refresh()
    # 用 hass.data 共享，不用 entry.runtime_data（後者需要較新的 HA）
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_reload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """重載這個 config entry（HA 設定頁的「重新載入」按鈕）。

    ★ 為什麼要自己實作：
      沒有這個的話，HA 對這個整合的「重新載入」會回 404
      → 改了程式碼只能重啟 HA Core。
      實作之後，使用者在 UI 點一下就能套用新程式碼，不用重啟整個 HA。
    """
    await hass.config_entries.async_reload(entry.entry_id)
    return True


async def async_get_options_flow(hass: HomeAssistant,
                                entry: ConfigEntry) -> PcRemoteStatusOptionsFlow:
    """提供 options flow → 使用者可在 UI 改 base_url / token。

    ★ 2026-12-15：pc-remote 搬到 .42 的 supervisor local add-on，
      base_url 跟著變。沒有這個的話只能改 .storage（會被 HA 覆蓋回去）。
    """
    return PcRemoteStatusOptionsFlow()


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """卸載 config entry。"""
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        coordinator = (hass.data.get(DOMAIN) or {}).pop(entry.entry_id, None)
        if coordinator is not None:
            await coordinator.async_close()
    return unloaded


CONFIG_SCHEMA = vol.Schema(
    {DOMAIN: vol.Schema({}, extra=vol.ALLOW_EXTRA)},
    extra=vol.ALLOW_EXTRA,
)
