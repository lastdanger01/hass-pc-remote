"""sensor 平台：Chrome 目前分頁標題。

  sensor.pc_chrome_current_tab  狀態 = 目前分頁標題，attributes 帶全部分頁

★ 多實體：第二台電腦的 entity_id 會帶 instance 後綴（例：sensor.chrome_mu_qian_fen_ye_238）。
  第一台沒有 instance → 沿用舊 entity_id，既有儀表板卡片不受影響。
"""

from __future__ import annotations

from homeassistant.components.sensor import SensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN, LEGACY_ENTITY_IDS
from .coordinator import PcRemoteCoordinator


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry,
                            async_add_entities: AddEntitiesCallback) -> None:
    """設定 sensor 平台。"""
    coordinator: PcRemoteCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([PcChromeCurrentTabSensor(coordinator)])


class PcChromeCurrentTabSensor(CoordinatorEntity, SensorEntity):
    """Chrome 目前分頁標題。"""

    _attr_name = "Chrome 目前分頁"
    _attr_should_poll = False
    _attr_icon = "mdi:tab"

    def __init__(self, coordinator: PcRemoteCoordinator) -> None:
        super().__init__(coordinator)
        # 第一台沿用舊的 entity_id（既有儀表板卡片已引用它，不能改）
        self._attr_unique_id = "pc_chrome_current_tab" + coordinator.suffix
        # ★ entity_id 必須顯式指定 ★
        # 沒有指定時 HA 會從名稱「Chrome 目前分頁」自動產生
        # → 第二台會拿到 sensor.chrome_mu_qian_fen_ye_2（_2 是 HA 的流水號，
        #   不是我們要的 _238）。所以第一台沿用舊 id，其餘用 instance 後綴。
        if coordinator.suffix:
            self.entity_id = LEGACY_ENTITY_IDS["chrome_current_tab"] + coordinator.suffix
        else:
            self.entity_id = LEGACY_ENTITY_IDS["chrome_current_tab"]

    @property
    def native_value(self) -> str:
        """目前分頁標題。"""
        data = self.coordinator.data or {}
        return data.get("current_tab_title", "") or "無"

    @property
    def extra_state_attributes(self) -> dict:
        """附帶全部分頁清單。"""
        data = self.coordinator.data or {}
        return {
            "current_tab_url": data.get("current_tab_url", ""),
            "window_title": data.get("window_title", ""),
            "tab_count": data.get("tab_count", 0),
            "tabs": data.get("tabs", []),
            "foreground_app": data.get("foreground_app", ""),
            "foreground_title": data.get("foreground_title", ""),
            "chrome_open": bool(data.get("chrome_open")),
            "chrome_foreground": bool(data.get("chrome_foreground")),
            "screenshot_enabled": bool(data.get("screenshot_enabled")),
            "camera_polling_enabled": bool(data.get("camera_polling_enabled")),
        }
