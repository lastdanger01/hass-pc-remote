"""安靜時段防護：半夜（23:00–07:00）不讓這台電腦發出聲音。

★ 為什麼需要這份檔案：
  Eric 的硬規則是「23:00–07:00 不得播放任何音訊，相機與喇叭在屋內，
  測試推播 = 全家聽得到」。
  ★ 原本只有 hass-webrtc-mic 那一套有防護，
    pc_remote_status 這個整合（Windows PC 當喇叭）完全沒有 →
    我在 2026-12-16 清晨 06:19–06:45 做播放測試時，
    遠端喇叭真的出了聲 → 這個缺口要補上。

★ 設計沿用 hass-webrtc-mic/tools/quiet_hours.py 的規則：
  - 安靜時段 23:00 → 07:00（Asia/Taipei）
  - 只擋「會發聲」的服務；停止（media_stop）任何時候都允許
  - 使用者當場明確要求時可以略過（force=True 或 ALLOW_AUDIO=1）
"""
from __future__ import annotations

import os
from datetime import datetime

# Eric 在 Asia/Taipei（GMT+8）
QUIET_START_HOUR = 23
QUIET_END_HOUR = 7


def is_quiet_time(moment: datetime | None = None) -> bool:
    """現在（或指定的時刻）是否在安靜時段。"""
    moment = moment or datetime.now()
    hour = moment.hour
    if QUIET_START_HOUR > QUIET_END_HOUR:
        # 安靜時段跨過午夜
        return hour >= QUIET_START_HOUR or hour < QUIET_END_HOUR
    return QUIET_START_HOUR <= hour < QUIET_END_HOUR


def allowed(force: bool = False) -> bool:
    """現在是否允許發聲。"""
    if force:
        return True
    if os.environ.get("ALLOW_AUDIO", "").strip() in ("1", "true", "yes"):
        return True
    return not is_quiet_time()


def guard(force: bool = False) -> None:
    """要在安靜時段發聲時丟出例外。

    ★ 停止播放不經過這裡（media_stop 照常可用）。
    """
    if allowed(force=force):
        return
    raise PermissionError(
        "現在是安靜時段（%02d:00-%02d:00），不播放音訊。"
        "使用者明確要求時可略過（force=True 或 ALLOW_AUDIO=1）。"
        % (QUIET_START_HOUR, QUIET_END_HOUR))
