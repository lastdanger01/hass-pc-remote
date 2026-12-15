"""switch 平台：Windows 截圖開關。

  switch.windows_jie_tu（第一台）
  switch.windows_jie_tu_238（第二台）

  開啟時：
    - 遠端真的去 Windows 擷取畫面（/chrome/shot.png 回真圖）
    - 但有 TTL 快取（預設 3 秒），儀表板卡片 0.5 秒拉一次時，
      遠端實際只跑約每 3 秒一次截圖

  關閉時：
    - 遠端回靜態佔位圖，完全不碰遠端 Windows（回應 <1ms）

★ 這顆 switch 只動 pc-remote 端，不動 HA 的 camera 整合。
  原因：實測 HA 後端不會自己輪詢 still_image_url
  （camera entity should_poll = False），抓圖的是儀表板卡片。
  停用 HA 整合會讓卡片變紅色「找不到實體」，得不償失。
  要連卡片也不要圖 → 用 switch.pc_camera_polling。

★ 多實體：第二台電腦的 entity_id 帶 instance 後綴。
  第一台沒有 instance → 沿用舊 entity_id，既有儀表板卡片不受影響。
"""

from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN, LEGACY_ENTITY_IDS
from .coordinator import PcRemoteCoordinator


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry,
                            async_add_entities: AddEntitiesCallback) -> None:
    """設定 switch 平台。"""
    coordinator: PcRemoteCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([
        PcScreenshotSwitch(coordinator),
        PcCameraPollingSwitch(coordinator),
    ])


class PcScreenshotSwitch(CoordinatorEntity, SwitchEntity):
    """截圖開關（只動 pc-remote 端）。"""

    _attr_name = "Windows 截圖"
    _attr_should_poll = False
    _attr_icon = "mdi:monitor-screenshot"

    def __init__(self, coordinator: PcRemoteCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = "pc_screenshot" + coordinator.suffix
        if coordinator.suffix:
            self.entity_id = LEGACY_ENTITY_IDS["screenshot"] + coordinator.suffix
        else:
            self.entity_id = LEGACY_ENTITY_IDS["screenshot"]

    @property
    def is_on(self) -> bool:
        """截圖是否開啟。"""
        data = self.coordinator.data or {}
        return bool(data.get("screenshot_enabled"))

    async def async_turn_on(self, **kwargs: Any) -> None:
        """開啟截圖。"""
        ok = await self.coordinator.async_set_screenshot(True)
        if not ok:
            raise HomeAssistantError("開啟截圖失敗（pc-remote 端未成功）")

    async def async_turn_off(self, **kwargs: Any) -> None:
        """關閉截圖。"""
        ok = await self.coordinator.async_set_screenshot(False)
        if not ok:
            raise HomeAssistantError("關閉截圖失敗（pc-remote 端未成功）")


class PcCameraPollingSwitch(CoordinatorEntity, SwitchEntity):
    """HA 端 generic camera 整合的啟用／停用。

    停用它 → HA 完全不抓圖，卡片變成紅色「找不到實體」。
    正常情況不需要動這個；單純不想截圖用 PcScreenshotSwitch 就好。
    """

    _attr_name = "Windows 相機輪詢"
    _attr_should_poll = False
    _attr_icon = "mdi:camera-off"

    def __init__(self, coordinator: PcRemoteCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = "pc_camera_polling" + coordinator.suffix
        # 指定 entity_id → 卡片可以直接引用。
        # HA 2025.12 的 entity_platform 會讀 entity.entity_id 當 suggested_object_id。
        if coordinator.suffix:
            self.entity_id = LEGACY_ENTITY_IDS["camera_polling"] + coordinator.suffix
        else:
            self.entity_id = LEGACY_ENTITY_IDS["camera_polling"]

    @property
    def is_on(self) -> bool:
        """camera 整合是否啟用。"""
        data = self.coordinator.data or {}
        return bool(data.get("camera_polling_enabled"))

    async def async_turn_on(self, **kwargs: Any) -> None:
        """啟用 camera 整合。"""
        ok = await self.coordinator.async_set_camera_polling(True)
        if not ok:
            raise HomeAssistantError("啟用 camera 整合失敗")

    async def async_turn_off(self, **kwargs: Any) -> None:
        """停用 camera 整合。"""
        ok = await self.coordinator.async_set_camera_polling(False)
        if not ok:
            raise HomeAssistantError("停用 camera 整合失敗")
