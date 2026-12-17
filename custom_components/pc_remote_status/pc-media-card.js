/**
 * pc-media-card —— Windows 喇叭播放控制（自帶會動的進度條）
 *
 * ★ 為什麼要自己寫（不用內建 media-control）：
 *   HA 2025.12 的 hui-media-control-card 算進度條的式子是：
 *     progress = f(stateObj) / media_duration
 *   而 f() 會做「本機插值」：
 *     let t = media_position;
 *     if (state === "playing")
 *        t += (Date.now() - new Date(media_position_updated_at).getTime()) / 1000;
 *   → 整合沒有提供 media_position_updated_at 這個屬性時：
 *     new Date(undefined) → NaN → t = NaN
 *     → 進度條的 aria-valuenow = "NaN" → 條完全不動
 *     （畫面上看不出任何錯誤，只有「不會動」，極難查）
 *   ★ 本卡片自己記「這個 position 是什麼時候量的」→ 自己插值 → 條會動。
 *     不依賴 media_position_updated_at，所以 HA 重不重啟都一樣。
 *
 * ★ 為什麼不放棄內建卡片：
 *   內建 media-control 還有其他 bug（前端已移除 media-player 卡片、
 *   350px 以下自動隱藏進度條），而且它自己算的進度條是壞的。
 *   → 本卡片提供相同的控制（播放/暫停、停止、音量、靜音）
 *     加上一條真正會動的進度條。
 *
 * ★ 設定範例：
 *   type: custom:pc-media-card
 *   entity: media_player.windows_speaker
 *   title: 播放控制（進度條）
 */
class PcMediaCard extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this._pos = null;          // 最近一次從 HA 拿到的 position（秒）
    this._posAt = 0;           // 拿到它時的 Date.now()
    this._duration = null;
    this._state = "idle";
    this._volume = 0;
    this._muted = false;
    this._title = "";
    this._timer = null;
    this._render();
  }

  setConfig(cfg) {
    this._cfg = Object.assign({ entity: "", title: "" }, cfg || {});
    this._render();
  }

  set hass(hass) {
    this._hass = hass;
    const st = hass && hass.states ? hass.states[this._cfg?.entity] : null;
    if (!st) {
      this._render();
      return;
    }
    const a = st.attributes || {};
    const pos = a.media_position;
    const dur = a.media_duration;
    // ★ 只有在 position 真的變了才重置插值基準，
    //   否則 HA 每 2 秒送一次相同數字 → 條會一直跳回原點。
    if (pos !== null && pos !== undefined && Number.isFinite(Number(pos))) {
      const np = Number(pos);
      if (np !== this._pos) {
        this._pos = np;
        this._posAt = Date.now();
      }
    } else {
      this._pos = null;
    }
    this._duration = dur !== null && dur !== undefined ? Number(dur) : null;
    this._state = st.state;
    this._volume = a.volume_level !== undefined ? Number(a.volume_level) : 0;
    this._muted = !!a.is_volume_muted;
    this._mediaTitle = a.media_title || "";
    this._render();
  }

  get hass() {
    return this._hass;
  }

  getCardSize() {
    return 4;
  }

  /* 目前應該顯示的播放位置（秒，含本機插值） */
  _currentPos() {
    if (this._pos === null || this._pos === undefined) return null;
    if (this._state !== "playing") return this._pos;
    // ★ 本機插值：把「上次拿到 position 到現在」的時間補上去 → 條平滑前進
    const elapsed = (Date.now() - this._posAt) / 1000;
    const p = this._pos + elapsed;
    if (this._duration && p > this._duration) return this._duration;
    return p;
  }

  _fmt(sec) {
    if (sec === null || sec === undefined || !Number.isFinite(sec)) return "--:--";
    const s = Math.max(0, Math.floor(sec));
    const m = Math.floor(s / 60);
    const r = s % 60;
    return `${m}:${r < 10 ? "0" : ""}${r}`;
  }

  async _call(service, data) {
    if (!this._hass || !this._cfg?.entity) return;
    try {
      await this._hass.callService("media_player", service, {
        entity_id: this._cfg.entity,
        ...(data || {}),
      });
    } catch (e) {
      // eslint-disable-next-line no-console
      console.error("[pc-media-card]", service, e);
    }
  }

  _render() {
    const root = this.shadowRoot;
    if (!root) return;
    const cfg = this._cfg || {};
    const playing = this._state === "playing";
    const paused = this._state === "paused";
    const hasMedia = this._state !== "idle" && this._state !== "unavailable";

    const cur = this._currentPos();
    const dur = this._duration;
    const pct = cur !== null && dur ? Math.min(100, Math.max(0, (cur / dur) * 100)) : 0;
    const remain = cur !== null && dur ? Math.max(0, dur - cur) : null;

    const stateText = playing ? "播放中" : paused ? "已暫停" : this._state === "idle" ? "停止" : this._state;

    root.innerHTML = `
      <style>
        :host { display: block; }
        ha-card { padding: 16px; }
        .head { display: flex; align-items: center; gap: 10px; margin-bottom: 6px; }
        .head .nm { font-size: 1.05rem; font-weight: 600; flex: 1;
                    overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
        .badge { font-size: .75rem; padding: 2px 8px; border-radius: 999px;
                 background: var(--secondary-background-color); color: var(--primary-text-color); }
        .badge.playing { background: var(--success-color, #43a047); color: #fff; }
        .badge.paused  { background: var(--warning-color, #fb8c00); color: #fff; }
        .meta { font-size: .9rem; opacity: .8; margin-bottom: 10px;
                overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
        .bar { position: relative; height: 6px; border-radius: 3px; overflow: hidden;
               background: var(--secondary-background-color); }
        .bar > i { position: absolute; inset: 0 auto 0 0; display: block;
                   background: var(--primary-color, #03a9f4); border-radius: 3px;
                   transition: width .25s linear; }
        .times { display: flex; justify-content: space-between; font-size: .75rem;
                 opacity: .65; margin-top: 4px; }
        .ctrls { display: flex; align-items: center; gap: 10px; margin-top: 12px; flex-wrap: wrap; }
        .ctrls button { display: inline-flex; align-items: center; gap: 6px;
                        padding: 8px 14px; border: none; border-radius: 8px;
                        background: var(--secondary-background-color);
                        color: var(--primary-text-color); cursor: pointer; font-size: .9rem; }
        .ctrls button.primary { background: var(--primary-color, #03a9f4);
                                color: var(--text-primary-color, #fff); }
        .ctrls button:disabled { opacity: .45; cursor: not-allowed; }
        .vol { display: flex; align-items: center; gap: 8px; margin-left: auto; min-width: 150px; }
        .vol ha-slider { flex: 1; }
        .vol .pct { font-size: .8rem; opacity: .75; width: 38px; text-align: right; }
        .none { opacity: .7; font-size: .9rem; padding: 10px 0; }
      </style>
      <ha-card>
        <div class="head">
          <div class="nm">${cfg.title || "播放控制"}</div>
          <div class="badge ${playing ? "playing" : paused ? "paused" : ""}">${stateText}</div>
        </div>
        ${hasMedia ? `
          <div class="meta">${this._mediaTitle || "(無標題)"}</div>
          <div class="bar"><i style="width:${pct}%"></i></div>
          <div class="times">
            <span>${this._fmt(cur)}</span>
            <span>${remain === null ? "--:--" : "-" + this._fmt(remain)}</span>
            <span>${this._fmt(dur)}</span>
          </div>
        ` : `<div class="none">目前沒有播放（選曲後按「播放所選歌曲」）</div>`}
        <div class="ctrls">
          <button class="primary" id="pp" ${hasMedia ? "" : "disabled"}>
            ${playing ? "⏸ 暫停" : "▶ 播放"}
          </button>
          <button id="stop" ${hasMedia ? "" : "disabled"}>⏹ 停止</button>
          <div class="vol">
            <button id="mute" title="靜音">${this._muted ? "🔇" : "🔊"}</button>
            <ha-slider id="sld" min="0" max="1" step="0.01"
                       value="${this._volume}"></ha-slider>
            <span class="pct">${Math.round(this._volume * 100)}%</span>
          </div>
        </div>
      </ha-card>`;

    const pp = root.getElementById("pp");
    if (pp) {
      pp.addEventListener("click", () => {
        if (playing) this._call("media_pause");
        else if (paused) this._call("media_play");
        else this._call("media_play");
      });
    }
    const stop = root.getElementById("stop");
    if (stop) stop.addEventListener("click", () => this._call("media_stop"));
    const mute = root.getElementById("mute");
    if (mute) {
      mute.addEventListener("click", () =>
        this._call("volume_mute", { is_volume_muted: !this._muted }));
    }
    const sld = root.getElementById("sld");
    if (sld) {
      sld.addEventListener("change", (ev) => {
        const v = Number(ev.target.value);
        this._call("volume_set", { volume_level: v });
      });
    }

    this._ensureTimer();
  }

  /* ★ 讓條自己動：每 250ms 重算一次插值後的位置
   * ★ 效能（2026-12-17 修正）：原本每 tick 都 `times.innerHTML = ...`
   *   → 每次都重建 3 個 DOM 子節點 → 強制 layout/paint
   *   → HA 儀表板分頁的 renderer 吃到 64~90% 單核（實測 .79, 19:21）
   *   → 風扇一直轉。
   *   改成：只改 textContent（不重建節點），且只在「顯示的字串真的變了」
   *   才寫入 → 每秒最多寫 3 次，其餘 tick 完全不碰 DOM。
   *   進度條的 width 用 CSS transition 平滑移動 → 視覺上仍是連續的。
   */
  _ensureTimer() {
    if (this._timer) return;
    this._lastTimes = null;
    this._timer = window.setInterval(() => {
      if (this._state !== "playing") return;
      const root = this.shadowRoot;
      if (!root) return;
      const cur = this._currentPos();
      const dur = this._duration;
      if (cur === null || !dur) return;
      const bar = root.querySelector(".bar > i");
      const times = root.querySelector(".times");
      const pct = Math.min(100, Math.max(0, (cur / dur) * 100));
      if (bar) bar.style.width = pct + "%";
      if (!times) return;
      const remain = Math.max(0, dur - cur);
      const s0 = this._fmt(cur);
      const s1 = "-" + this._fmt(remain);
      const s2 = this._fmt(dur);
      const key = s0 + "|" + s1 + "|" + s2;
      if (key === this._lastTimes) return;   // 字串沒變 → 完全不碰 DOM
      this._lastTimes = key;
      const spans = times.children;
      if (spans.length === 3) {
        if (spans[0].textContent !== s0) spans[0].textContent = s0;
        if (spans[1].textContent !== s1) spans[1].textContent = s1;
        if (spans[2].textContent !== s2) spans[2].textContent = s2;
      }
    }, 250);
  }

  disconnectedCallback() {
    if (this._timer) {
      window.clearInterval(this._timer);
      this._timer = null;
    }
  }
}

customElements.define("pc-media-card", PcMediaCard);
window.customCards = window.customCards || [];
window.customCards.push({
  type: "pc-media-card",
  name: "PC Remote 播放控制（會動的進度條）",
  description: "播放/暫停、停止、音量、靜音，加上一條真正會前進的進度條。",
});
