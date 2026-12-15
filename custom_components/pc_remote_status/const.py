"""PC Remote Status 常數。"""

from __future__ import annotations

DOMAIN = "pc_remote_status"

CONF_BASE_URL = "base_url"
CONF_TOKEN = "token"
CONF_CAMERA_ENTRY_ID = "camera_entry_id"
# ★ instance：區分「多台被控電腦」的實例標籤 ★
# 同一台 HA 上可以有多個 pc_remote_status 實例（每台被控電腦一個）。
CONF_INSTANCE = "instance"

# 預設值：add-on 跑在 HA 主機上 → 預設連 HA 自己的 8900 埠。
# ★ 使用者安裝後必須在設定頁填入實際的 base_url 與 token。
DEFAULT_BASE_URL = "http://homeassistant:8123"
DEFAULT_TOKEN = ""

# HA 端 generic camera 整合（截圖用）的 entry id。
# ★ 這是「某一台 HA 上某個既有 camera 整合」的識別碼，
#   別人的環境沒有 → 留空 → 整合不會去停用任何東西（安全）。
DEFAULT_CAMERA_ENTRY_ID = ""

# ★ 既有第一台（.79）實體的 entity_id ★
# ★ 為什麼要寫死：
#   這顆整合原本是單例設計，entity_id 是 HA 從中文名「Chrome 目前分頁」轉拼音
#   自動產生的（sensor.chrome_mu_qian_fen_ye）。改成多實例後，
#   若讓 HA 重新推導，第一台的 entity_id 可能變掉 → 既有儀表板卡片會壞。
#   所以第一台沿用原 id，新實體才加 instance 後綴。
LEGACY_ENTITY_IDS = {
    "chrome_foreground": "binary_sensor.chrome_zai_qian_jing",
    "chrome_current_tab": "sensor.chrome_mu_qian_fen_ye",
    "screenshot": "switch.windows_jie_tu",
    "camera_polling": "switch.pc_camera_polling",
    # ★ Windows 喇叭（media_player）★
    "speaker": "media_player.windows_speaker",
}


def instance_suffix(instance: str | None) -> str:
    """回傳 instance 的 entity_id 後綴。

    第一台（沒有 instance 或 instance 為空）→ 空字串（沿用舊 entity_id）。
    其他台 → "_<instance>"（例如 "_238"）。
    """
    inst = (instance or "").strip()
    if not inst:
        return ""
    return "_" + inst.replace("_", "-").lower()
