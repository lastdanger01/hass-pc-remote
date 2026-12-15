"""config flow：讓使用者從 UI 新增這個整合。

★ 設計：提供表單讓使用者填 base_url / token，
  並在送出前實際探測一次服務是否可達（_async_can_reach），
  避免建立一個壞掉的 entry 後還要回來刪。

★ 多台被控電腦：
  同一台 HA 可以有多個實例（每台電腦一個），靠 CONF_INSTANCE 區分。
  unique_id 必須帶 instance → 否則第二台會被 _abort_if_unique_id_configured 擋掉。
  ★ instance 建議填有意義的代號（例如主機名或 "pc2"）→ entity_id 會是
    sensor.chrome_mu_qian_fen_ye_<instance>。
"""

from __future__ import annotations

from typing import Any

import voluptuous as vol
from homeassistant.config_entries import ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import (
    CONF_BASE_URL,
    CONF_CAMERA_ENTRY_ID,
    CONF_INSTANCE,
    CONF_TOKEN,
    DEFAULT_BASE_URL,
    DEFAULT_CAMERA_ENTRY_ID,
    DEFAULT_TOKEN,
    DOMAIN,
)

STEP_USER_DATA_SCHEMA = vol.Schema(
    {
        vol.Optional(CONF_BASE_URL, default=DEFAULT_BASE_URL): str,
        vol.Optional(CONF_TOKEN, default=DEFAULT_TOKEN): str,
        vol.Optional(CONF_CAMERA_ENTRY_ID, default=DEFAULT_CAMERA_ENTRY_ID): str,
        vol.Optional(CONF_INSTANCE, default=""): str,
    }
)


async def _async_can_reach(hass, url: str, token: str) -> bool:
    """探測 pc-remote 服務是否可達且認證通過。"""
    session = async_get_clientsession(hass)
    try:
        async with session.get(
            f"{url.rstrip('/')}/chrome/screenshot/state?token={token}",
            timeout=__import__("aiohttp").ClientTimeout(total=10),
        ) as resp:
            if resp.status != 200:
                return False
            return (await resp.json()).get("screenshot_enabled") is not None
    except Exception:  # noqa: BLE001
        return False


class PcRemoteStatusConfigFlow(ConfigFlow, domain=DOMAIN):
    """處理 pc_remote_status 的設定流程。"""

    VERSION = 1

    async def async_step_user(self,
                              user_input: dict[str, Any] | None = None
                              ) -> ConfigFlowResult:
        """第一步：使用者輸入（或用預設值）。"""
        if user_input is None:
            return self.async_show_form(step_id="user",
                                        data_schema=STEP_USER_DATA_SCHEMA)

        base_url = user_input.get(CONF_BASE_URL) or DEFAULT_BASE_URL
        token = user_input.get(CONF_TOKEN) or DEFAULT_TOKEN
        instance = (user_input.get(CONF_INSTANCE) or "").strip()

        if not await _async_can_reach(self.hass, base_url, token):
            return self.async_abort(reason="cannot_connect")

        # ★ unique_id 帶 instance ★
        # 沒有 instance → 用 DOMAIN（相容既有那筆 entry）；
        # 有 instance → DOMAIN_<instance>，第二台才不會被擋掉。
        unique = f"{DOMAIN}_{instance}" if instance else DOMAIN
        await self.async_set_unique_id(unique)
        self._abort_if_unique_id_configured()

        title = f"PC Remote Status {instance}" if instance else "PC Remote Status"
        return self.async_create_entry(
            title=title,
            data={
                CONF_BASE_URL: base_url,
                CONF_TOKEN: token,
                CONF_INSTANCE: instance,
                CONF_CAMERA_ENTRY_ID: (user_input.get(CONF_CAMERA_ENTRY_ID)
                                       or DEFAULT_CAMERA_ENTRY_ID),
            },
        )


class PcRemoteStatusOptionsFlow(OptionsFlow):
    """讓使用者隨時改 base_url / token（不必動 .storage）。

    ★ 為什麼需要：
      base_url 指向哪台跑 pc-remote 的主機（曾經是 .70，現在搬到 .42 的 add-on）。
      沒有 options flow 的話，換主機只能改 .storage 檔案再重啟 HA ——
      而改檔案時 HA 正在執行，記憶體中的舊值會覆蓋回去，改了等於沒改。
      ★ 有 options flow → 改的是記憶體中的 entry → 立即生效。

    ★ 也可用來在 add-on 搬家後改 base_url，不用動 .storage。
    """

    async def async_step_init(self,
                              user_input: dict[str, Any] | None = None
                              ) -> ConfigFlowResult:
        """顯示／處理選項。"""
        if user_input is not None:
            return self.async_create_entry(title="", data=user_input)

        entry = self._get_current_entry()
        current = dict(entry.data) if entry else {}
        schema = vol.Schema({
            vol.Optional(CONF_BASE_URL,
                         default=current.get(CONF_BASE_URL, DEFAULT_BASE_URL)): str,
            vol.Optional(CONF_TOKEN,
                         default=current.get(CONF_TOKEN, DEFAULT_TOKEN)): str,
            vol.Optional(CONF_CAMERA_ENTRY_ID,
                         default=current.get(CONF_CAMERA_ENTRY_ID,
                                             DEFAULT_CAMERA_ENTRY_ID)): str,
            vol.Optional(CONF_INSTANCE,
                         default=current.get(CONF_INSTANCE, "")): str,
        })
        return self.async_show_form(step_id="init", data_schema=schema)
