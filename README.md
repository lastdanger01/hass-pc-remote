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
| **學業提醒** | Chrome 目前分頁不是學業內容時，用喇叭說一句話（見下文） |
| **嚴苛監控** | 獨立開關：開啟後提醒之外，**直接關閉被判為非學業的那一個分頁**（只關那一頁） |
| **藍牙開關** | 開／關遠端電腦的藍牙 radio（立即生效，不需重開機） |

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

## 學業提醒（study guard）

當遠端 Chrome 的「目前分頁」不是學業相關內容時，用那台電腦的喇叭說一句話
（例如「請好好看書，不要再看」）。

### 怎麼開？

兩種方式，**設定檔改了立刻生效，不用重啟 add-on**：

**方式一：直接寫設定檔**（add-on 的 `/data` 是資料卷，容器重建後保留）

```json
// /data/study_guard_8900.json（第一台）
{
  "enabled": true,
  "interval": 300,
  "speak_interval": 60,
  "cooldown": 1800,
  "quiet_start": 23,
  "quiet_end": 7,
  "message": "請好好看書，不要再看",
  "volume": 0.35
}
```

- 檔名裡的埠號對應被控電腦：`8900` = 第一台、`8901` = 第二台。
- 兩個 daemon 各讀各的檔 → 兩台電腦的規則可以不同。
- `speak_interval` = **發聲頻率**（單位秒）：兩次提醒之間的最短間隔，預設 60。
  最小值 1 秒；設 0 或負數會被夾成 1。
- `interval` = 檢查頻率（多久看一次 Chrome），`speak_interval` = 發聲頻率（多久才念一次）。
  檢查很頻繁不代表會一直念。

**方式二：用 add-on 選項**（會寫進 add-on 設定，變更會重啟 add-on）

| 選項 | 說明 |
| --- | --- |
| `pc1_study_guard` | 開啟／關閉（`on` / `off`） |
| `pc1_study_guard_interval` | 檢查間隔（秒，預設 120） |
| `pc1_study_guard_speak_interval` | **發聲頻率**：兩次提醒之間最短隔幾秒（預設 60） |
| `pc1_study_guard_cooldown` | 兩次提醒至少隔幾秒（預設 1800；新版以 `speak_interval` 為準） |
| `pc1_study_guard_quiet_start` / `_quiet_end` | 安靜時段（台北時間，預設 23:00-07:00） |
| `pc1_study_guard_message` | 要說的話 |
| `pc1_study_guard_volume` | 音量；**留空 = 不覆寫**，沿用使用者自己的音量拉桿 |
| `pc1_study_guard_extra_study` | 額外的學業關鍵字（逗號分隔） |
| `pc1_study_guard_extra_non_study` | 額外的非學業關鍵字（逗號分隔） |

（`pc2_` 前綴對應第二台。）

### 怎麼判斷「學業相關」？

依序檢查，**先命中學業就算學業**：

1. **學業關鍵字**（中文課程／考試／學科、英文 `homework` `exam` `lecture` `course` …）
2. **非學業網域**（YouTube、Instagram、Threads、Facebook、遊戲、購物 …）
3. **非學業關鍵字**（電影、電視劇、動漫、綜藝、實況 …）
4. 都不命中 → **不動作**（保守起見，誤報比漏報更煩人）

★ 所以「YouTube 上看 Python 教學」會判成**學業**（關鍵字優先於網域），
  而「YouTube 上看《琅琊榜》」會判成**非學業**。

★ 英文關鍵字用「詞邊界」比對 → `exam` 不會誤判 `example.com`；
  中文用子字串比對（中文沒有空白分詞）。

### 嚴苛監控（關閉分頁）

除了開關與發聲頻率，還有一個**獨立的開關**控制要不要「直接關閉分頁」：

| 模式 | 行為 |
| --- | --- |
| 一般監控（預設） | 只發聲提醒，**不動任何分頁** |
| 嚴苛監控開啟 | 發聲提醒之後，**關閉被判為非學業的那一個分頁** |

★ 嚴苛監控是**預設關閉**的獨立開關，與一般監控互不影響。
★ 只關閉**那一個**分頁：不會關掉 Chrome 本體，也不會關掉其他分頁。
★ 關閉分頁用分頁索引（index）定位，不靠標題比對 → 標題被網站改寫時不會關錯頁。
★ 找不到目標分頁時**不動作**（寧可漏關，也不要關錯）。

設定檔欄位：

```json
{
  "enabled": true,
  "close_non_study": false
}
```

端點：

```bash
curl "http://<daemon>:8900/study/state"          # 看 enabled / close_non_study / speak_interval
curl -X POST -d "enabled=true" \
     "http://<daemon>:8900/study/strict/toggle"    # 開／關嚴苛監控
```

## 藍牙開關

可以從 HA 開關遠端 Windows 電腦的藍牙 radio。

```bash
curl "http://<daemon>:8900/bluetooth/state"        # 目前狀態
curl -X POST -d "enabled=true" \
     "http://<daemon>:8900/bluetooth/toggle"        # 開／關
```

回應範例：

```json
{"ok": true, "present": true, "enabled": true, "state": "on",
 "name": "Bluetooth", "instance_id": "USB\\VID_05AC&PID_828D\\..."}
```

- `present: false` = 這台機器**沒有藍牙硬體**（`state: "no_radio"`）→ 開關沒有作用。
- `state`: `on` / `off` / `no_radio`。

### ★ 為什麼走 WinRT 而不是 pnputil？

實測 Windows 三種做法都試過：

| 方法 | 結果 |
| --- | --- |
| `Set-PnpDevice` / `Enable-PnpDevice` | `HRESULT 0x80041001`（WMI 寫入失敗） |
| `pnputil /disable-device` | Windows 回「需將系統重新開機才能完成」→ 不能當即時開關 |
| `Windows.Devices.Radios.Radio.SetStateAsync()` | **立即生效**（Windows 設定面板背後的 API） |

★ 所以實作走 WinRT → **開關不需要重開機**。

★ 兩個實測踩到的坑：
- `SetStateAsync` 回傳的 `IAsyncAction` **不能 await**（await 會拋錯，但操作其實已經生效）
  → 實作改成「送出後輪詢回讀狀態」。
- 狀態翻轉要 1～3 秒 → 輪詢最多 16 秒，確認翻轉才算成功。

### 什麼時候**不**提醒？

寧可少講，不可亂講。以下情況一律不動作：

| 情況 | 原因 |
| --- | --- |
| 安靜時段（預設 23:00-07:00 台北） | 喇叭在屋內，半夜出聲會吵到家人 |
| 正在播放音訊 | 不插話蓋掉正在聽的東西 |
| cooldown 內（預設 30 分鐘） | 切一下分頁再切回來，不該能洗掉 cooldown |
| 判定結果是「不確定」 | 保守不動作 |

### 除錯

```bash
curl "http://<daemon>:8900/study/status"   # 看目前判定與設定
curl "http://<daemon>:8900/study/check"    # 手動觸發一次檢查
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
