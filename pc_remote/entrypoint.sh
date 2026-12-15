#!/bin/sh
# =============================================================================
# PC Remote add-on entrypoint
#
# 一次啟動最多兩個 daemon：
#   8900 → 第一台 Windows PC
#   8901 → 第二台 Windows PC（選用；沒設定就不啟動）
#
# ★ 為什麼在同一個容器跑多個 daemon：
#   Supervisor 一個 add-on 只給一個容器 → 一個容器多個行程最直接。
#   兩者用不同的 port / token / 目標機，互不干擾。
#
# ★ token 來源：supervisor 把 add-on 選項寫在 /data/options.json
#   （容器內的 /data 是該 add-on 自己的資料卷，不是全域的）
#   沒有 token → API 不驗證（僅適合測試，正式使用務必設定）。
# =============================================================================
set -e

OPTIONS=/data/options.json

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
print("" if val is None else val)
PY
}

TOKEN_1="$(read_opt pc1_token '')"
TOKEN_2="$(read_opt pc2_token '')"

# ★ HA refresh token → 寫成 add-on 可讀的 token 檔。
#   pc_remote.py 用它換 access token，再走 WS 解析 media-source://。
#   ★ 沒有這個 → /audio/play 與廣播都會失敗（resolve failed）。
HA_REFRESH="$(read_opt ha_refresh_token '')"
if [ -n "$HA_REFRESH" ]; then
    mkdir -p /app
    printf '{"refresh_token": "%s"}' "$HA_REFRESH" > /app/ha_token.json
    chmod 600 /app/ha_token.json
    echo "[pc-remote] HA refresh token 已設定"
else
    echo "[pc-remote] 未設定 ha_refresh_token → 音訊播放／廣播將不可用（其他功能正常）"
fi

HA_BASE="$(read_opt ha_base_url 'http://homeassistant:8123')"

# ── 啟動一個 daemon ──────────────────────────────────────────────────────────
# start_daemon <name> <port> <token> <ip> <user> <pass> <session_user> <transport>
start_daemon() {
    name="$1"; port="$2"; token="$3"
    ip="$4"; user="$5"; pass="$6"; session_user="$7"; transport="$8"

    if [ -z "$ip" ] || [ -z "$user" ]; then
        echo "[pc-remote] 略過 $name（未設定 IP 或使用者）"
        return 1
    fi
    if [ -z "$session_user" ]; then
        session_user="$user"
    fi
    # 遠端暫存目錄（session 1 的輸出檔都放這裡）
    remote_temp="C:\\Users\\${session_user}\\AppData\\Local\\Temp"

    # ★ 截圖預設停用（開關檔存在 = 停用）。
    #   放在 /data（add-on 資料卷）→ 容器重建後設定不會不見。
    #   要開啟截圖 → 呼叫 /chrome/screenshot/toggle?enabled=true 即可刪掉這個檔案。
    touch "/data/pc_screenshot_off_${name}"

    echo "[pc-remote] 啟動 $name → :$port（目標 $ip，通道 $transport）"
    PC_REMOTE_BIND=0.0.0.0 \
    PC_REMOTE_PORT="$port" \
    PC_REMOTE_TOKEN="$token" \
    PC_TARGET_IP="$ip" \
    PC_USER="$user" \
    PC_PASS="$pass" \
    PC_SESSION_USER="$session_user" \
    PC_TRANSPORT="$transport" \
    PC_REMOTE_TEMP="$remote_temp" \
    PC_HA_BASE="$HA_BASE" \
    PC_HA_TOKEN_FILE=/app/ha_token.json \
    PC_SCREENSHOT_OFF_FILE="/data/pc_screenshot_off_${name}" \
    python3 /app/pc_remote.py &
    return 0
}

PIDS=""
start_daemon pc1 8900 "$TOKEN_1" \
    "$(read_opt pc1_ip '')" "$(read_opt pc1_user '')" "$(read_opt pc1_password '')" \
    "$(read_opt pc1_session_user '')" "$(read_opt pc1_transport smb)" && PIDS="$PIDS $!"

if [ -n "$(read_opt pc2_ip '')" ]; then
    start_daemon pc2 8901 "$TOKEN_2" \
        "$(read_opt pc2_ip '')" "$(read_opt pc2_user '')" "$(read_opt pc2_password '')" \
        "$(read_opt pc2_session_user '')" "$(read_opt pc2_transport ssh)" && PIDS="$PIDS $!"
else
    echo "[pc-remote] 未設定第二台 PC → :8901 不啟動"
fi

# ★ 還沒設定任何 PC → 不要退出！
#   使用者常見流程是「先安裝 add-on，再去設定頁填 IP」。
#   若這裡 exit 1，supervisor 會一直重啟容器（add-on 顯示反覆重啟）。
#   → 改成原地等待，設定好後 supervisor 會重啟 add-on → 這時才真的啟動 daemon。
if [ -z "$PIDS" ]; then
    echo "[pc-remote] 尚未設定 PC（pc1_ip / pc2_ip 留空）→ 等待中，不啟動任何 daemon"
    echo "[pc-remote] 請到 add-on 設定頁填入 PC 位址與帳密，supervisor 會自動重啟本 add-on"
    while true; do
        sleep 3600
    done
fi

# ── 監看：任一 daemon 死掉就整個容器退出 → supervisor 自動重啟 ──────────────
# ★ 這點很重要：容器必須是「daemon 全死才結束」，
#   否則 supervisor 會以為 add-on 正常 → 不會拉回來。
term() {
    kill $PIDS 2>/dev/null || true
    wait 2>/dev/null || true
    exit 0
}
trap term TERM INT

while true; do
    alive=0
    for pid in $PIDS; do
        if kill -0 "$pid" 2>/dev/null; then
            alive=$((alive + 1))
        else
            echo "[pc-remote] daemon PID $pid 已結束 → 容器退出讓 supervisor 重啟"
            kill $PIDS 2>/dev/null || true
            wait 2>/dev/null || true
            exit 1
        fi
    done
    if [ "$alive" -eq 0 ]; then
        echo "[pc-remote] 沒有任何 daemon → 容器退出"
        exit 1
    fi
    sleep 5
done
