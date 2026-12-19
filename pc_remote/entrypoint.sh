#!/bin/sh
# =============================================================================
# PC Remote add-on entrypoint（通用版）
#
# 依 add-on 選項啟動 0～2 個 daemon：
#   pc1 → 預設 :8900
#   pc2 → 預設 :8901
#
# ★ 為什麼在同一個容器跑多個 daemon：
#   supervisor 一個 add-on 只給一個容器 → 一個容器多個行程最直接。
#   兩者用不同的 port / token / 目標機，互不干擾。
#
# ★ token 來源：supervisor 把 add-on 選項寫在 /data/options.json
#   （容器內的 /data 是該 add-on 自己的資料卷，不是全域的）
#
# ★ 環境無綁定：所有目標機資訊都來自選項，沒有任何寫死的 IP / 帳密 / token。
#
# ★ MAC（pc1_mac / pc2_mac）：Wake-on-LAN 用。
#   被控的 Windows 自己睡著時，/wake 端點靠它送 magic packet。
#   留空 → /wake 會回 "no MAC configured"，其他功能不受影響。
# =============================================================================
set -e

read_opt() {
    # read_opt <key> [default]
    python3 - "$1" "${2:-}" <<'PY'
import json, sys
key, default = sys.argv[1], sys.argv[2]
try:
    with open("/data/options.json") as fh:
        val = json.load(fh).get(key, default)
except Exception:
    val = default
print(val)
PY
}

# ★ HA base URL：daemon 用它換 access token、解析 media-source://。
#   ★ 留空時 daemon 會自己試候選（見 pc_remote.py 的 _ha_client_id_candidates）。
#   ★ 不要填 http://homeassistant:8123：
#     HA 的 /auth/token 會比對 client_id，內部 hostname 通常會回 400。
#   ★ 可用逗號分隔多個網址 → daemon 會依序嘗試。
HA_BASE="$(read_opt ha_base_url '')"

# ★ HA refresh token → 寫成 add-on 可讀的 token 檔。
#   pc_remote.py 用它換 access token，再走 WS 解析 media-source://。
#   ★ 這是 add-on 選項（密碼欄位），不用寫死在 image 裡。
HA_REFRESH="$(read_opt ha_refresh_token '')"
if [ -n "$HA_REFRESH" ]; then
    mkdir -p /app
    printf '{"refresh_token": "%s"}' "$HA_REFRESH" > /app/ha_token.json
    chmod 600 /app/ha_token.json
    echo "[pc-remote] HA refresh token 已設定"
else
    echo "[pc-remote] 警告：未設定 ha_refresh_token → /audio/play 與廣播會失敗"
fi

# ★ 學業提醒（study guard）的選項 → 環境變數
#   ★ 預設 off → 不填就完全不啟用，不會有任何發聲行為。
#   ★ 每台 PC 分開設（pc1_ / pc2_）→ 兩台電腦的規則可以不同。
read_study_opt() {
    # read_study_opt <prefix> <key> [default]
    prefix="$1"; key="$2"; default="${3:-}"
    read_opt "${prefix}${key}" "$default"
}

STUDY_GUARD_OPT="off"
STUDY_GUARD_INTERVAL_OPT="120"
STUDY_GUARD_COOLDOWN_OPT="1800"
STUDY_GUARD_QUIET_START_OPT="23"
STUDY_GUARD_QUIET_END_OPT="7"
STUDY_GUARD_MESSAGE_OPT=""
STUDY_GUARD_VOLUME_OPT=""
# ★ 發聲頻率（單位：秒）→ 兩次提醒之間的最短間隔。留空 = 用預設 60 秒。
STUDY_GUARD_SPEAK_INTERVAL_OPT=""
STUDY_GUARD_EXTRA_STUDY_OPT=""
STUDY_GUARD_EXTRA_NON_STUDY_OPT=""
# ★ 嚴苛監控（預設 off）→ 開啟後，判定非學業時除了發聲，還直接關閉那一個分頁。
#   ★ 只關該分頁 → 不關 Chrome 本體、不關其他分頁。
STUDY_GUARD_CLOSE_NON_STUDY_OPT="off"

# ★ 每台 PC 的 study guard 選項分別讀出（pc1_ / pc2_ 前綴）。
load_study_opts() {
    # load_study_opts <prefix>
    prefix="$1"
    STUDY_GUARD_OPT="$(read_opt "${prefix}study_guard" 'off')"
    STUDY_GUARD_INTERVAL_OPT="$(read_opt "${prefix}study_guard_interval" '120')"
    STUDY_GUARD_COOLDOWN_OPT="$(read_opt "${prefix}study_guard_cooldown" '1800')"
    STUDY_GUARD_QUIET_START_OPT="$(read_opt "${prefix}study_guard_quiet_start" '23')"
    STUDY_GUARD_QUIET_END_OPT="$(read_opt "${prefix}study_guard_quiet_end" '7')"
    STUDY_GUARD_MESSAGE_OPT="$(read_opt "${prefix}study_guard_message" '')"
    STUDY_GUARD_VOLUME_OPT="$(read_opt "${prefix}study_guard_volume" '')"
    STUDY_GUARD_SPEAK_INTERVAL_OPT="$(read_opt "${prefix}study_guard_speak_interval" '')"
    STUDY_GUARD_EXTRA_STUDY_OPT="$(read_opt "${prefix}study_guard_extra_study" '')"
    STUDY_GUARD_EXTRA_NON_STUDY_OPT="$(read_opt "${prefix}study_guard_extra_non_study" '')"
    STUDY_GUARD_CLOSE_NON_STUDY_OPT="$(read_opt "${prefix}study_guard_close_non_study" 'off')"
}

PIDS=""

start_daemon() {
    # start_daemon <name> <port> <token> <ip> <user> <pass> <session_user> <transport> [mac]
    name="$1"; port="$2"; token="$3"
    ip="$4"; user="$5"; pass="$6"; session_user="$7"; transport="$8"
    mac="${9:-}"

    if [ -z "$ip" ] || [ -z "$user" ]; then
        echo "[pc-remote] 略過 $name（未設定 IP 或使用者）"
        return 0
    fi

    remote_temp=""
    if [ "$transport" = "ssh" ]; then
        # ssh 通道沒有管理 share → 暫存目錄要用 session 用户的 home
        remote_temp="C:\\Users\\${session_user}\\AppData\\Local\\Temp"
    fi

    # ★ 這台 PC 的 study guard 選項 → 環境變數
    load_study_opts "${name}_"

    echo "[pc-remote] 啟動 $name → :$port -> $ip ($transport)"
    PC_REMOTE_BIND=0.0.0.0 \
    PC_REMOTE_PORT="$port" \
    PC_REMOTE_TOKEN="$token" \
    PC_TARGET_IP="$ip" \
    PC_TARGET_MAC="$mac" \
    PC_USER="$user" \
    PC_PASS="$pass" \
    PC_SESSION_USER="$session_user" \
    PC_TRANSPORT="$transport" \
    PC_REMOTE_TEMP="$remote_temp" \
    PC_HA_BASE="$HA_BASE" \
    PC_HA_TOKEN_FILE=/app/ha_token.json \
    PC_SCREENSHOT_OFF_FILE="/data/pc_screenshot_off_${name}" \
    PC_STUDY_GUARD="$STUDY_GUARD_OPT" \
    PC_STUDY_GUARD_INTERVAL="$STUDY_GUARD_INTERVAL_OPT" \
    PC_STUDY_GUARD_COOLDOWN="$STUDY_GUARD_COOLDOWN_OPT" \
    PC_STUDY_GUARD_QUIET_START="$STUDY_GUARD_QUIET_START_OPT" \
    PC_STUDY_GUARD_QUIET_END="$STUDY_GUARD_QUIET_END_OPT" \
    PC_STUDY_GUARD_MESSAGE="$STUDY_GUARD_MESSAGE_OPT" \
    PC_STUDY_GUARD_VOLUME="$STUDY_GUARD_VOLUME_OPT" \
    PC_STUDY_GUARD_SPEAK_INTERVAL="$STUDY_GUARD_SPEAK_INTERVAL_OPT" \
    PC_STUDY_GUARD_EXTRA_STUDY="$STUDY_GUARD_EXTRA_STUDY_OPT" \
    PC_STUDY_GUARD_EXTRA_NON_STUDY="$STUDY_GUARD_EXTRA_NON_STUDY_OPT" \
    PC_STUDY_GUARD_CLOSE_NON_STUDY="$STUDY_GUARD_CLOSE_NON_STUDY_OPT" \
    python3 /app/pc_remote.py &
    return 0
}

start_daemon pc1 8900 "$(read_opt pc1_token '')" \
    "$(read_opt pc1_ip '')" "$(read_opt pc1_user '')" "$(read_opt pc1_password '')" \
    "$(read_opt pc1_session_user '')" "$(read_opt pc1_transport smb)" \
    "$(read_opt pc1_mac '')" && PIDS="$PIDS $!"

start_daemon pc2 8901 "$(read_opt pc2_token '')" \
    "$(read_opt pc2_ip '')" "$(read_opt pc2_user '')" "$(read_opt pc2_password '')" \
    "$(read_opt pc2_session_user '')" "$(read_opt pc2_transport ssh)" \
    "$(read_opt pc2_mac '')" && PIDS="$PIDS $!"

if [ -z "$(echo $PIDS | tr -d ' ')" ]; then
    echo "[pc-remote] 尚未設定任何 PC（pc1_ip / pc2_ip 留空）→ 不啟動任何 daemon"
    echo "[pc-remote] 請到 add-on 設定頁填入 PC 位址與帳密，supervisor 會自動重啟本 add-on"
    # ★ 沒有 daemon 時不能立刻退出 → 否則 supervisor 會一直重啟（迴圈）。
    #   停在這裡等 supervisor 重新啟動（設定改好後 supervisor 會 restart add-on）。
    while true; do
        sleep 30
    done
fi

# ---- 任一 daemon 死掉就整個容器退出 → supervisor 自動重啟 ----------------------
# ★ 這點很重要：容器必須是「daemon 全死才結束」，
#   否則 supervisor 會以為 add-on 正常 → 不會拉回來。
term() {
    for p in $PIDS; do
        kill "$p" 2>/dev/null || true
    done
    wait 2>/dev/null || true
    exit 0
}
trap term TERM INT

while true; do
    for p in $PIDS; do
        if ! kill -0 "$p" 2>/dev/null; then
            echo "[pc-remote] daemon $p 已結束 → 容器退出讓 supervisor 重啟"
            term
            exit 1
        fi
    done
    sleep 5
done
