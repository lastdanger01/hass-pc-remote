# PC Remote

遠端控制 Windows PC 的 Home Assistant add-on + 整合。

- **add-on**（`pc_remote`）：跑在 HA 主機上，透過 SMB / SSH 通道在遠端 Windows 上執行短命腳本。**Windows 端零常駐殘留** —— 呼叫結束就清掉。
- **整合**（`pc_remote_status`）：把遠端狀態帶進 HA（Chrome 分頁、前景視窗、截圖），並提供服務讓 Lovelace 控制。

## 功能

| 功能 | 說明 |
| --- | --- |
| Chrome 分頁清單 | 列出遠端 Chrome 目前所有分頁（標題 + 序號） |
| **單獨關閉任一分頁** | 每個分頁各自獨立關閉，只關那一頁，不動其他分頁、不關 Chrome |
| **開新分頁（網址）** | 在遠端 Chrome 開一個指定網址，既有分頁不受影響 |
| **開新分頁（搜尋）** | 開一個搜尋結果分頁，引擎可選 google / tw / youtube / bing / duckduckgo |
| 前景視窗 | 目前前景視窗的標題與程式 |
| 桌面截圖 | 抓遠端桌面畫面（可整體關閉，預設關閉） |
| Windows 當喇叭 | 用 HA 的 TTS 把文字念出來，從遠端 PC 的喇叭播放 |

### 為什麼用「分頁索引」而不是標題來關閉？

標題會被網站改寫（例如搜尋引擎把片名自動糾錯成另一個片名），也可能重複。
`index` 是分頁在視窗內的實際序號 → **精準、不會關錯**。

## 安裝

### 1. 安裝 add-on

在 Home Assistant → 設定 → 附加元件 → 右上角選單 → **儲存庫**，加入：

```
https://github.com/lastdanger01/hass-pc-remote
```

（HA OS 使用者需在「進階模式」下才能新增儲存庫。）

安裝 **PC Remote**，然後到 add-on 設定頁填入：

| 選項 | 說明 |
| --- | --- |
| `pc1_ip` | 第一台 Windows PC 的 IP |
| `pc1_user` | 遠端帳號（需有本機管理員權限） |
| `pc1_password` | 遠端帳號密碼 |
| `pc1_session_user` | 該 PC 上正在登入的使用者名稱（截圖需要，因為要在登入的 session 裡執行） |
| `pc1_transport` | `smb`（預設）或 `ssh` |
| `pc1_token` | API 密鑰（選用但建議設定；不設＝不驗證） |
| `pc2_*` | 第二台 PC，欄位相同；`pc2_ip` 留空＝不啟用 |
| `ha_base_url` | HA 位址，預設 `http://homeassistant:8123` |
| `ha_refresh_token` | 長效存取權杖；**只有**「Windows 當喇叭播音」需要它 |

填完按「儲存」，Supervisor 會自動重啟 add-on。

> Windows 端需求：SMB 需要開啟檔案共用（管理性共用 `C$`）；SSH 通道需要 OpenSSH Server。

### 2. 安裝整合

在 Home Assistant → 設定 → 裝置與服務 → 右上角 **＋** → 搜尋 **PC Remote Status** → 設定：

| 欄位 | 說明 |
| --- | --- |
| `base_url` | add-on 的 API 位址，預設 `http://homeassistant:8123`（Supervisor 網路內可直連 add-on） |
| `token` | 對應 add-on 的 token |
| `instance` | 多台 PC 時的實例代號（第一台留空） |
| `camera_entry_id` | 想讓 HA 端 camera 整合抓截圖時，填既有 generic camera 的 entry id（選用） |

整合會自動註冊 Lovelace 卡片資源（`/pc_remote_status/chrome-tabs-card.js`），
**不需要**手動建立 resource 或複製檔案。

### 3. 加入 Lovelace 卡片

Dashboard → 編輯 → 新增卡片 → 選擇 **Chrome 分頁**（自訂卡片）：

```yaml
type: custom:chrome-tabs-card
sensor: sensor.chrome_mu_qian_fen_ye
engine: youtube
title: Chrome 分頁
```

第二台 PC：

```yaml
type: custom:chrome-tabs-card
sensor: sensor.chrome_mu_qian_fen_ye_238
instance: "238"
engine: google
title: Chrome 分頁（.238）
```

卡片會列出所有分頁，每頁一顆 ✕，並可輸入關鍵字開新的搜尋分頁。

## 服務

| 服務 | 用途 |
| --- | --- |
| `pc_remote_status.refresh` | 立即重新取得狀態 |
| `pc_remote_status.close_chrome_tab` | 關閉指定分頁（`index` 或 `title`＋`mode`） |
| `pc_remote_status.open_chrome_tab` | 開新分頁（`url`） |
| `pc_remote_status.open_chrome_search` | 開搜尋分頁（`query`＋`engine`） |
| `pc_remote_status.set_screenshot` | 切換截圖開關 |
| `pc_remote_status.set_camera_polling` | 啟用／停用 HA 端 camera 輪詢 |
| `pc_remote_status.broadcast` | 廣播文字到遠端喇叭 |

範例（關掉第 2 頁）：

```yaml
action: pc_remote_status.close_chrome_tab
data:
  index: 2
```

## 截圖預設關閉

為避免遠端 Windows 被 Defender 持續掃描，**截圖預設停用**。
每台 PC 各用一個開關檔（放在 add-on 的 `/data`，容器重建後保留）：

- `/data/pc_screenshot_off_pc1`
- `/data/pc_screenshot_off_pc2`

檔案存在 = 停用。要開啟截圖，呼叫 `pc_remote_status.set_screenshot`（`enabled: true`）。

## 安全性

- 截圖預設關閉。
- API token 選用但建議設定；不設 token 時 API 不驗證，僅適合內網測試。
- `open_chrome_tab` 只允許 `http` / `https` 網址。
- Windows 端不留常駐腳本或排程，呼叫結束即清理。

## 授權

MIT
