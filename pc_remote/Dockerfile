ARG BUILD_FROM=ghcr.io/home-assistant/amd64-base-python:3.13-alpine3.21
FROM ${BUILD_FROM}

# ★ pc_remote.py 需要的三件工具：
#   samba-client → 提供 smbclient 指令（走 SMB 通道：C$ share 读写、传 .ps1）
#   sshpass     → 走 SSH 通道（另一台 PC）
#   impacket    → atexec：在 session 0 建排程工作 → session 1 执行（Windows 端零残留）
#
# ★ 注意套件名称：
#   Alpine 3.20 没有 samba-client 套件（只有 3.21 起的 samba-client）。
#   → base image 必须是 alpine3.21。
RUN apk add --no-cache samba-client samba-common-tools sshpass openssh-client \
    font-wqy-zenhei \
 && pip3 install --no-cache-dir impacket \
 && (pip3 install --no-cache-dir pillow || echo "PIL 不可用 → 佔位圖走純 python fallback")


# ★ atexec.py：impacket 官方的 ATSVC 範例。
#   放在 /usr/local/bin/atexec.py，並給 -codec big5 的預設值
#   （Windows code page 常見為 Big5，可用 PC_ATEXEC_CODEC 覆寫）。
COPY atexec.py /usr/local/bin/atexec.py
RUN chmod +x /usr/local/bin/atexec.py

# ★ pc_remote.py 与它需要的 .ps1
COPY pc_remote.py /app/pc_remote.py
COPY ps_tabs.ps1 /app/ps_tabs.ps1
COPY ps_annotated_shot.ps1 /app/ps_annotated_shot.ps1
COPY ps_window_info.ps1 /app/ps_window_info.ps1
# ★ 關閉指定分頁用的腳本（/chrome/tab/close）
COPY ps_close_tab.ps1 /app/ps_close_tab.ps1
# ★ 學業提醒的分類模組（/study/* 端點）
COPY study_guard.py /app/study_guard.py

WORKDIR /app

# ★ 截圖開關檔由 entrypoint 在 /data（add-on 資料卷）建立：
#   存在 → 截圖端點回傳佔位圖，完全不碰遠端 Windows。
#   ★ 每台 PC 各用各的檔案 → 關掉一台不會連另一台一起關。
#   ★ 放在 /data 才能在執行期被建立／刪除且容器重建後保留。

# ★ entrypoint：一個容器最多跑兩個 daemon（pc1 → 8900 / pc2 → 8901）
COPY entrypoint.sh /app/entrypoint.sh
RUN chmod +x /app/entrypoint.sh

# ★ 容器層健康檢查
#   → 只檢查「容器主程式還在」，不檢查 8900 埠。
# ★ 為什麼不檢查 8900：
#   使用者常見流程是「先安裝 add-on，再去設定頁填 PC 的 IP」。
#   這段期間 daemon 還沒起來 → 若健康檢查去連 8900 會直接失敗
#   → docker 標記 UNHEALTHY → supervisor 反覆重啟 → 使用者看到 add-on 一直重啟。
#   daemon 真死掉時 entrypoint.sh 會讓容器結束 → supervisor 一樣會拉回來，
#   不需要靠 healthcheck 偵測。
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
  CMD pgrep -f entrypoint.sh > /dev/null || exit 1

CMD ["/app/entrypoint.sh"]
