"""binary_sensor 平台：Chrome 是否在畫面前景。

  binary_sensor.pc_chrome_foreground  on = Chrome 在前景，off = 不在

★ 多實體：第二台電腦的 entity_id 會帶 instance 後綴（例：binary_sensor.chrome_zai_qian_jing_238）。
  第一台沒有 instance → 沿用舊 entity_id，既有儀表板卡片不受影響。
"""

from __future__ import annotations

from homeassistant.components.binary_sensor import BinarySensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN, LEGACY_ENTITY_IDS
from .coordinator import PcRemoteCoordinator


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry,
                            async_add_entities: AddEntitiesCallback) -> None:
    """設定 binary_sensor 平台。"""
    coordinator: PcRemoteCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([PcChromeForegroundBinarySensor(coordinator)])


class PcChromeForegroundBinarySensor(CoordinatorEntity, BinarySensorEntity):
    """Chrome 是否是畫面前景的應用程式。"""

    _attr_name = "Chrome 在前景"
    _attr_should_poll = False
    _attr_icon = "mdi:google-chrome"

    def __init__(self, coordinator: PcRemoteCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = "pc_chrome_foreground" + coordinator.suffix
        if coordinator.suffix:
            self.entity_id = (LEGACY_ENTITY_IDS["chrome_foreground"]
                              + coordinator.suffix)
        else:
            self.entity_id = LEGACY_ENTITY_IDS["chrome_foreground"]

    @property
    def is_on(self) -> bool:
        """Chrome 在前景 → on。"""
        data = self.coordinator.data or {}
        return bool(data.get("chrome_foreground"))

    @property
    def extra_state_attributes(self) -> dict:
        """附帶完整資訊：目前分頁、前景視窗、分頁清單。"""
        data = self.coordinator.data or {}
        return {
            "foreground_app": data.get("foreground_app", ""),
            "foreground_title": data.get("foreground_title", ""),
            "chrome_open": bool(data.get("chrome_open")),
            "tab_count": data.get("tab_count", 0),
            "current_tab_title": data.get("current_tab_title", ""),
            "current_tab_url": data.get("current_tab_url", ""),
            "window_title": data.get("window_title", ""),
            "tabs": data.get("tabs", []),
            "screenshot_enabled": bool(data.get("screenshot_enabled")),
            "camera_polling_enabled": bool(data.get("camera_polling_enabled")),
        }
