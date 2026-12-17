"""media_player 平台：把 Windows PC 當喇叭用。

  media_player.windows_speaker      （第一台 .79）
  media_player.windows_speaker_238  （第二台 .238）

★ 為什麼自建整合而不用 HA 內建：
  HA 沒有「把音檔丟到遠端 Windows 喇叭」的整合。
  底層走 .70 的 pc-remote 服務 /audio/play 端點。

★ 播放原理（.79 / .238 實測）：
  1. HA 端 media_content_id 是 media-source://media_source/local/<檔名>
  2. 透過 WS media_source/resolve_media 換成 /media/local/<檔名>?authSig=...
     → authSig 是 HA 簽的短效簽章，遠端 Windows 直接 GET 就能拿到音檔，
       不需要把 HA token 放進 Windows。
  3. 遠端用 WPF MediaPlayer 播那個 URL（必須在 console session 1）
  4. /audio/stop 寫 stop flag → 遠端播放器自己結束

★ 多實體：entity_id 帶 instance 後綴；第一台沿用舊 id。
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from homeassistant.components.media_player import (
    MediaPlayerEntity,
    MediaPlayerEntityFeature,
    MediaPlayerState,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN, LEGACY_ENTITY_IDS
from .coordinator import PcRemoteCoordinator
from . import quiet_hours

_LOGGER = logging.getLogger(__name__)

# ★ 音量預設：0.35（Windows 喇叭在辦公室/家裡都不會太吵）
DEFAULT_VOLUME = 0.35

# ★ 播放進度的更新間隔（秒）
#   ★ 為什麼要自己定時輪詢：
#     coordinator 的 SCAN_INTERVAL 是 30 秒（那是抓 Chrome 分頁用的），
#     拿來更新播放進度太慢 → 進度條看起來卡住不動。
#     → media_player 自己每 2 秒問一次 daemon 的 /audio/status。
#   ★ 成本很低：/audio/status 只讀遠端一個小狀態檔（smb get / scp）。
PROGRESS_INTERVAL = 2


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry,
                            async_add_entities: AddEntitiesCallback) -> None:
    """設定 media_player 平台。"""
    coordinator: PcRemoteCoordinator = hass.data[DOMAIN][entry.entry_id]
    player = PcSpeakerMediaPlayer(coordinator)
    async_add_entities([player])

    # ★ 定時更新播放進度（讓進度條會動）
    #   不靠 coordinator（那是 30 秒一次，給 Chrome 分頁用的）。
    async def _tick(_now) -> None:
        await player.async_refresh_progress()

    entry.async_on_unload(
        async_track_time_interval(hass, _tick, timedelta(seconds=PROGRESS_INTERVAL)))


class PcSpeakerMediaPlayer(CoordinatorEntity, MediaPlayerEntity):
    """Windows PC 喇叭。"""

    _attr_name = "Windows 喇叭"
    _attr_icon = "mdi:speaker"
    _attr_should_poll = False
    _attr_supported_features = (
        MediaPlayerEntityFeature.PLAY_MEDIA
        | MediaPlayerEntityFeature.PLAY
        | MediaPlayerEntityFeature.PAUSE
        | MediaPlayerEntityFeature.STOP
        | MediaPlayerEntityFeature.VOLUME_SET
        | MediaPlayerEntityFeature.VOLUME_MUTE
        # ★ TURN_OFF：沒有這個旗標 → HA 不允許 media_player.turn_off
        #   → 內建 media-player 卡片的「停止」鍵會報
        #   ServiceNotSupported: does not support action media_player.turn_off
        | MediaPlayerEntityFeature.TURN_OFF
    )

    def __init__(self, coordinator: PcRemoteCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = "pc_speaker" + coordinator.suffix
        base = LEGACY_ENTITY_IDS.get("speaker", "media_player.windows_speaker")
        self.entity_id = base + coordinator.suffix if coordinator.suffix else base
        self._volume: float = DEFAULT_VOLUME
        self._muted = False
        self._state = MediaPlayerState.IDLE
        self._media_title: str | None = None
        self._media_url: str | None = None
        # ★ 播放進度（進度條用）
        #   來源 = 遠端播放器自己寫的狀態檔（PLAYING <pos> <remain>）
        #   → 遠端算 position/duration → HA 只負責顯示
        self._position: int | None = None
        self._duration: int | None = None
        self._paused = False
        # ★★★ media_position_updated_at（進度條會動的關鍵）★★★
        #   HA 前端 hui-media-control-card 的算式是：
        #     progress = f(stateObj) / media_duration
        #   而 f() 會做「本機插值」：
        #     let t = media_position;
        #     if (state === "playing")
        #        t += (Date.now() - new Date(media_position_updated_at)) / 1000;
        #   → 少了 media_position_updated_at 這個屬性時：
        #     new Date(undefined) → NaN → t 變成 NaN
        #     → progress = NaN → 進度條的 aria-valuenow="NaN"
        #     → 條完全不動（而且畫面上看不出任何錯誤，只有「不動」）。
        #   ★ 症狀：media_position / media_duration 都有值、狀態是 playing，
        #     但進度條就是不會前進。
        #   ★ 修法：每次更新 position 的同時，把「這個 position 是幾點量的」
        #     一起寫進屬性（寫 _attr_ 這個名字是 HA Core 的正式接口，
        #     它會自動清掉 cached_property 的快取並放進 state attributes）。
        self._attr_media_position_updated_at: datetime | None = None

    # ---------- 狀態 ----------

    @property
    def state(self) -> str:
        """目前狀態。"""
        return self._state

    @property
    def volume_level(self) -> float | None:
        """音量（0..1）。

        ★ HA 在整合還沒完全就緒時可能塞 'unavailable' 字串進來 →
          直接回傳會讓 float() 爆掉 → 整個播放失敗。
          → 一律自己存 float。
        """
        return 0.0 if self._muted else float(self._volume)

    @property
    def is_volume_muted(self) -> bool:
        """是否靜音。"""
        return self._muted

    @property
    def media_title(self) -> str | None:
        """目前曲目標題。"""
        return self._media_title

    @property
    def media_content_id(self) -> str | None:
        """目前曲目 ID。"""
        return self._media_url

    @property
    def media_position(self) -> int | None:
        """目前播放位置（秒）→ HA 卡片畫進度條。

        ★ 必須回整數秒（HA 的屬性型別是 int）。
          回 None = 不知道長度 → HA 的 media-player 卡片就不會畫進度條。
        """
        return self._position

    @property
    def media_duration(self) -> int | None:
        """總長度（秒）→ HA 卡片畫進度條的總長。"""
        return self._duration

    @property
    def media_position_updated_at(self) -> datetime | None:
        """這個 media_position 是什麼時候量到的 → 前端用來做本機插值。

        ★ 少了這個屬性，前端算出的進度會是 NaN → 進度條不動。
          （詳細說明見 __init__ 裡 _attr_media_position_updated_at 的註解。）
        ★ 必須是「有時區的 datetime」（aware），
          HA Core 會把它序列化成 ISO 字串給前端。
        """
        return self._attr_media_position_updated_at

    def _stamp_position(self) -> None:
        """記錄「現在這個 position 是剛剛量的」。"""
        # ★ 寫 _attr_ 這個名字 → HA Core 的 CachedProperties 會自動
        #   清掉 media_position_updated_at 的快取 → 屬性值會更新。
        self._attr_media_position_updated_at = datetime.now(timezone.utc)


    # ---------- 控制 ----------

    async def async_play_media(self, media_type: str, media_id: str,
                               **kwargs: Any) -> None:
        """播放指定的媒體。

        ★ HA 2025.12 的簽名是 (media_type, media_id, **kwargs)
          （media_type 在前），寫錯會回 500。

        ★ 這裡「刻意不擋」安靜時段：
          「播放所選歌曲」是使用者自己按按鈕選曲 → 屬於當場明確要求。
          真正需要在半夜擋掉的是「自動化觸發的廣播」→ 那個在
          services.py 的 _async_broadcast 擋。
          （停止播放任何時候都允許。）
        """
        url = await self._async_resolve_url(media_id)
        if not url:
            return
        vol = self.volume_level if self.volume_level is not None else DEFAULT_VOLUME
        ok, msg = await self.coordinator.async_audio_play(url, volume=vol)
        if ok:
            self._state = MediaPlayerState.PLAYING
            self._media_title = media_id.rsplit("/", 1)[-1]
            self._media_url = media_id
            self._paused = False
            # ★ 立刻抓一次遠端狀態 → 進度條馬上有總長度與位置
            await self._async_refresh_progress()
        else:
            self._state = MediaPlayerState.IDLE
            self._media_title = None
            self._position = None
            self._duration = None
            self._attr_media_position_updated_at = None
        self.async_write_ha_state()

    async def async_refresh_progress(self) -> None:
        """更新播放進度（由定時器呼叫）。

        ★ 只在「正在播放／暫停」時才真的去問遠端，
          閒置時不打擾遠端電腦。
        """
        if self._state not in (MediaPlayerState.PLAYING,
                               MediaPlayerState.PAUSED):
            return
        await self._async_refresh_progress()

    async def _async_refresh_progress(self) -> None:
        """從遠端播放器狀態檔更新 position / duration / paused。

        ★ 狀態檔格式（播放器自己寫，每 500ms 一次）：
          PLAYING <pos_sec> <remain_sec>
          PAUSED <pos_sec> <remain_sec>
          ENDED / STOPPED / FAIL
        """
        data = await self.coordinator.async_audio_status()
        if not data:
            return
        pos = data.get("position")
        dur = data.get("duration")
        if pos is not None:
            self._position = int(pos)
            # ★ 每次重新量到 position → 記錄量測時間（前端靠它做本機插值）
            self._stamp_position()
        if dur is not None:
            self._duration = int(dur)
        self._paused = bool(data.get("paused"))
        if self._paused:
            self._state = MediaPlayerState.PAUSED
        elif not data.get("playing"):
            # ★ 遠端說沒在播了（播完／被停掉）→ 回到 idle
            #   否則卡片會一直顯示 playing + 卡住的進度條。
            self._state = MediaPlayerState.IDLE
            self._media_title = None
            self._position = None
            self._duration = None
            self._attr_media_position_updated_at = None
            self.async_write_ha_state()
            return
        else:
            # ★★ 遠端在播且不是暫停 → state 必須設回 PLAYING ★★
            #   ★ 這行以前是漏的：
            #     使用者在 HA 按「繼續」→ async_media_play 把 state 設成 PLAYING，
            #     但如果那個按鈕走的是 media_play_pause（HA 端只切 state），
            #     或狀態是從 PAUSED 過來的，
            #     → state 會一直卡在 PAUSED，
            #       卡片顯示「已暫停」但遠端其實在唱歌（完全相反的效果）。
            #   → 這裡以遠端的實際狀態為準。
            self._state = MediaPlayerState.PLAYING
        self.async_write_ha_state()

    async def _async_resolve_url(self, media_id: str) -> str | None:
        """把 media-source:// ID 換成遠端可 GET 的 HTTP URL。

        ★ 為什麼要這一步：
          /media/local/xxx 需要認證（token 或 authSig）。
          authSig 是 HA 簽的、綁定路徑的短效簽章 →
          遠端 Windows 直接 GET 就能拿到音檔，不必把 HA token 給它。
          若 media_id 已經是 http(s) → 直接用。

        ★ 用 HA 自己的 media_source helper + http.auth.async_sign_path：
          - async_resolve_media → 路徑（/media/local/xxx）
          - async_sign_path     → 加上 authSig 簽章（遠端免 token 就能 GET）
          不要用外部 WS 工具 —— 那是外部主機上的路徑，在 HA 容器內不存在。
          簽名：async_resolve_media(hass, media_content_id, target_media_player)
        """
        if media_id.startswith(("http://", "https://")):
            return media_id
        if not media_id.startswith("media-source://"):
            return None
        try:
            from homeassistant.components.media_source import async_resolve_media
            resolved = await async_resolve_media(
                self.hass, media_id, self.entity_id)
        except Exception:  # noqa: BLE001
            return None
        if not resolved:
            return None
        # ★ PlayMedia 是 dataclass，不是 dict → 用屬性取，不是 ["url"]
        path = getattr(resolved, "url", "") or ""
        if not path:
            return None
        if path.startswith("http"):
            return path
        # 簽章 → 遠端 Windows 直接 GET 就能拿到音檔，不必給它 HA token
        try:
            from datetime import timedelta
            from homeassistant.components.http.auth import async_sign_path
            signed = async_sign_path(self.hass, path, timedelta(hours=6))
        except Exception:  # noqa: BLE001
            signed = path
        # ★ HA 2025.12 的 hass.config.api 是 ApiConfig，只有 host/port/use_ssl，
        #   沒有 base_url → 取它會直接 AttributeError（播放整個失敗）。
        #
        # ★ base 怎麼選（順序很重要）：
        #   1. hass.config.internal_url：使用者有設就用它。
        #   2. 從 coordinator.base_url 推導 HA 自己的內網位址。
        #      coordinator.base_url 是 pc-remote 的位址（例如 http://<主機>:8900）
        #      → 同一台 HA 主機 → 把 port 換成 8123 就是 HA 的 API 位址。
        #   3. 都不行 → 無法簽章（會記錄警告）。
        #   ★ 為什麼不要用 external_url：
        #     這台 HA 的 external_url 是 https://lasteric.duckdns.org:4321（反向代理），
        #     遠端 Windows 走外部網域 + HTTPS → 慢、可能拿不到 /media/local 的 authSig，
        #     而且 HA OS 上那個 port 是 proxy 的 → 會 404。
        #     遠端電腦在同網段 → 直接用內網 IP 最快最穩。
        base = getattr(self.hass.config, "internal_url", None)
        if not base:
            import re
            bu = getattr(self.coordinator, "base_url", "") or ""
            m = re.match(r"https?://([^:/]+)", bu)
            if m:
                base = "http://%s:8123" % m.group(1)
        if not base:
            # 連 coordinator 的 host 都推不出來 → 沒有可用的 HA 位址
            # ★ 不要寫死任何 IP：這支程式要能給別人安裝。
            _LOGGER.warning("無法決定 Home Assistant 的內網位址，媒體簽章可能失效")
            return signed
        return base.rstrip("/") + signed

    async def async_media_stop(self) -> None:
        """停止遠端播放（media_player.media_stop 服務會呼叫它）。

        ★ 方法名必須是 async_media_stop，不是 async_stop！
          寫錯 → HA 退回基底類別的 media_stop() → NotImplementedError → 500。
        """
        await self.async_stop()

    async def async_media_play_pause(self) -> None:
        """暫停／繼續切換（media_player.media_play_pause 服務會呼叫它）。

        ★ HA 基底類別有預設實作（看 state 決定 play 或 pause），
          但它只會切換 HA 端狀態 → 遠端不會真的暫停。
          → 自己實作，真的送到遠端。
        """
        if self._state == MediaPlayerState.PLAYING:
            await self.async_media_pause()
        else:
            await self.async_media_play()

    async def async_media_pause(self) -> None:
        """暫停遠端播放。

        ★ 舊版只改 HA 端的 _state → 遠端播放器完全不知道
          → 按「暫停」後聲音繼續出來，但卡片顯示已暫停（完全相反的效果）。
          → 現在真的送到 daemon（寫暫停旗標）→ 遠端播放器暫停。
        """
        ok = await self.coordinator.async_audio_pause(True)
        if ok:
            self._state = MediaPlayerState.PAUSED
            self._paused = True
            # ★ 暫停時前端不會插值（只有 playing 才會），
            #   但仍要更新時間戳 → 繼續播放時不會跳一大段。
            self._stamp_position()
        self.async_write_ha_state()

    async def async_media_play(self) -> None:
        """繼續播放（取消暫停）。"""
        ok = await self.coordinator.async_audio_pause(False)
        if ok:
            self._state = MediaPlayerState.PLAYING
            self._paused = False
            # ★ 繼續播放 → 重置時間戳。
            #   否則前端會拿「暫停前量的 position」加上「暫停期間的時間」
            #   → 進度條瞬間往前跳一大段（看起來像壞掉）。
            #   （2 秒後的定時輪詢會把真的 position 覆蓋回來。）
            self._stamp_position()
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: Any) -> None:
        """關閉媒體播放器（media_player.turn_off 服務會呼叫它）。

        ★ 和 async_stop 同一件事 → 直接委派。
          沒有這個方法 → HA 的 turn_off 會回
          "does not support action media_player.turn_off"。
        """
        await self.async_stop()

    async def async_stop(self) -> None:
        """停止播放。"""
        await self.coordinator.async_audio_stop()
        self._state = MediaPlayerState.IDLE
        self._media_title = None
        self._position = None
        self._duration = None
        self._attr_media_position_updated_at = None
        self._paused = False
        self.async_write_ha_state()

    async def async_set_volume_level(self, volume: float) -> None:
        """設定音量。

        ★ 必須真的送到遠端：
          HA 端的 media_player 只存在自己的 _volume 狀態，
          遠端 MediaPlayer 不會自動知道 → 音量條會「看起來有動但沒聲音變化」。
        """
        self._volume = max(0.0, min(1.0, float(volume)))
        if self._volume > 0:
            self._muted = False
        await self.coordinator.async_audio_set_volume(self._volume)
        # ★ 立刻把新音量寫回 HA state ★
        #   沒有這行的話：拉桿拖動 → 遠端音量真的變了，
        #   但 HA 端實體的 volume_level 還是舊值，
        #   等到下一次 coordinator 更新（30 秒）才會反映 →
        #   拉桿會「彈回去」，使用者以為沒作用。
        self.async_write_ha_state()

    async def async_mute_volume(self, mute: bool) -> None:
        """靜音 / 取消靜音。

        ★ 方法名必須是 async_mute_volume，不是 async_mute！
          HA 的 media_player.volume_mute 服務找 async_mute_volume；
          找不到就退回基底類別 → raise NotImplementedError → 服務呼叫回 500。
        """
        self._muted = bool(mute)
        await self.coordinator.async_audio_set_volume(
            0.0 if self._muted else self._volume)
        # ★ 同上：靜音狀態也要立刻寫回（否則靜音圖示不會馬上變）
        self.async_write_ha_state()
