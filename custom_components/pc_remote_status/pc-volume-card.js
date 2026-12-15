/**
 * PC 音量拉桿（Home Assistant 自訂 Lovelace 卡片）
 *
 * 功能：
 *   1. 可拖曳的音量拉桿（0～100%）
 *   2. 拖曳時即時顯示百分比，放開才送出（避免拖一次送出十幾次遠端指令）
 *   3. 靜音／取消靜音按鈕
 *   4. 音量值跟著 media_player 實體狀態走（外部改音量，拉桿也會跟著動）
 *
 * ★ 為什麼要自己寫，不直接用 HA 內建的 media-player 卡片：
 *   內建卡片會把「播放控制」跟音量綁在一起，
 *   但這台 PC 的喇叭是由 pc-remote 服務負責播放（走 shell_command / 遠端 WPF 播放器），
 *   HA 端 media_player 主要只提供音量通道。
 *   單獨一個拉桿比較清楚，也不用放一堆用不到的播放鍵。
 *
 * ★ 音量怎麼送到遠端：
 *   卡片 → media_player.set_volume_level（target = 該 media_player）
 *        → pc_remote_status 整合的 async_set_volume_level
 *        → /audio/volume → 遠端音量檔
 *        → 遠端播放器每 500ms 讀一次 → 播放中也能即時變音量
 *
 * 設定範例：
 *   type: custom:pc-volume-card
 *   entity: media_player.windows_speaker
 *   title: 音量
 */

const CARD_TAG = 'pc-volume-card';

class PcVolumeCard extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: 'open' });
    this._volume = 35;
    this._muted = false;
    this._dragging = false;
    this._built = false;
  }

  static getConfigElement() {
    return document.createElement('hui-card-config');
  }

  static getStubConfig() {
    return { entity: 'media_player.windows_speaker' };
  }

  setConfig(config) {
    if (!config || !config.entity) {
      throw new Error('請設定 entity（要控制的 media_player 實體）');
    }
    this._entity = config.entity;
    this._title = config.title || '音量';
    this._min = config.min === undefined ? 0 : config.min;
    this._max = config.max === undefined ? 100 : config.max;
    this._step = config.step === undefined ? 1 : config.step;
    this._build();
  }

  set hass(hass) {
    this._hass = hass;
    const st = hass && hass.states ? hass.states[this._entity] : null;
    if (st) {
      const v = st.attributes ? st.attributes.volume_level : undefined;
      // ★ 拖曳中不要被外部狀態拉回 → 否則手指還在滑桿會跳動
      if (!this._dragging && !this._localHold() && v !== undefined
          && v !== null && v !== 'unavailable') {
        this._volume = Math.round(parseFloat(v) * 100);
      }
      if (!this._localHold()) {
        this._muted = !!(st.attributes && st.attributes.is_volume_muted);
      }
    }
    this._sync();
  }

  /* ★ 本地變更的「Hold」機制 ★
   * 問題：拖完拉桿 → 遠端音量立刻變了，但 HA 端的 media_player 狀態
   *   要等下一次 coordinator 輪詢（30 秒）才會寫回。
   *   那 30 秒內如果卡片照著 HA 狀態更新 → 滑桿會「彈回去」，
   *   使用者會以為音量沒生效（其實遠端已經變了）。
   *
   * 解法：使用者主動操作後，暫時以本地值為準，
   *   等到 HA 狀態追上（或超過 Hold 時限）再交還控制權。
   */
  _localHold() {
    if (!this._holdUntil) return false;
    if (Date.now() > this._holdUntil) {
      this._holdUntil = 0;
      return false;
    }
    return true;
  }

  _startHold() {
    // ★ 45 秒 > coordinator 的 30 秒輪詢間隔
    //   → 覆蓋到 HA 狀態追上為止，之後交還給 HA 狀態。
    this._holdUntil = Date.now() + 45000;
  }

  getCardSize() {
    return 3;
  }

  // ---------- 畫面 ----------

  _build() {
    const root = this.shadowRoot;
    root.innerHTML = `
      <style>
        :host { display: block; }
        ha-card { padding: 12px 16px 8px; }
        .row { display: flex; align-items: center; gap: 8px; }
        .title { font-weight: 600; flex: 1; }
        .pct { font-variant-numeric: tabular-nums; font-size: 20px; min-width: 52px; text-align: right; }
        .sliderrow { margin: 10px 0 4px; }
        input[type=range] { width: 100%; height: 28px; accent-color: var(--primary-color, #03a9f4); }
        .bottom { margin-top: 2px; }
        button.mute {
          display: inline-flex; align-items: center; gap: 6px;
          background: none; border: none; cursor: pointer;
          color: var(--primary-text-color); font: inherit; padding: 4px 0;
        }
        .mutetext { opacity: .75; font-size: 13px; }
        .err { color: var(--error-color, #db4437); font-size: 13px; margin-top: 4px; }
      </style>
      <ha-card>
        <div class="row">
          <ha-icon icon="mdi:volume-high"></ha-icon>
          <span class="title"></span>
          <span class="pct" id="pct">--</span>
        </div>
        <div class="sliderrow">
          <input id="sld" type="range" />
        </div>
        <div class="row bottom">
          <button class="mute" type="button">
            <ha-icon id="muteicon" icon="mdi:volume-high"></ha-icon>
            <span class="mutetext" id="mutetext">取消靜音</span>
          </button>
        </div>
        <div class="err" id="err"></div>
      </ha-card>
    `;
    root.querySelector('.title').textContent = this._title;
    const sld = root.getElementById('sld');
    sld.min = this._min;
    sld.max = this._max;
    sld.step = this._step;
    // ★ 拖曳中只更新顯示，放開（change）才送出
    //   → 拖一次只會有一次遠端呼叫，不會塞十幾個 /audio/volume 進去
    sld.addEventListener('input', () => {
      this._dragging = true;
      this._volume = parseInt(sld.value, 10);
      this._sync(true);
    });
    sld.addEventListener('change', () => {
      this._dragging = false;
      this._startHold();
      this._sendVolume(this._volume / 100);
    });
    root.querySelector('button.mute').addEventListener('click', () => this._toggleMute());
    this._built = true;
    this._sync();
  }

  _sync(skipSlider) {
    if (!this._built) return;
    const root = this.shadowRoot;
    const sld = root.getElementById('sld');
    if (!skipSlider && document.activeElement !== sld) {
      sld.value = this._volume;
    }
    root.getElementById('pct').textContent = this._muted ? '靜音' : this._volume + '%';
    root.getElementById('muteicon').setAttribute('icon',
      this._muted ? 'mdi:volume-off' : 'mdi:volume-high');
    root.getElementById('mutetext').textContent = this._muted ? '已靜音（點一下取消）' : '靜音';
  }

  // ---------- 動作 ----------

  async _sendVolume(level) {
    if (!this._hass) return;
    const err = this.shadowRoot.getElementById('err');
    err.textContent = '';
    try {
      // ★ 服務名是 media_player.volume_set（不是 set_volume_level）
      //   set_volume_level 是 entity 的方法名，不是 HA 服務名 → 用錯會 404。
      await this._hass.callService(
        'media_player', 'volume_set',
        { volume_level: level },
        { entity_id: this._entity },
      );
    } catch (e) {
      // eslint-disable-next-line no-console
      console.error('[pc-volume-card] volume_set', e);
      err.textContent = '音量設定失敗：' + (e && e.message ? e.message : e);
    }
  }

  async _toggleMute() {
    if (!this._hass) return;
    const err = this.shadowRoot.getElementById('err');
    err.textContent = '';
    const next = !this._muted;
    try {
      await this._hass.callService(
        'media_player', 'volume_mute',
        { is_volume_muted: next },
        { entity_id: this._entity },
      );
      this._muted = next;
      this._startHold();
      this._sync();
    } catch (e) {
      // eslint-disable-next-line no-console
      console.error('[pc-volume-card] volume_mute', e);
      err.textContent = '靜音設定失敗：' + (e && e.message ? e.message : e);
    }
  }
}

if (!customElements.get(CARD_TAG)) {
  customElements.define(CARD_TAG, PcVolumeCard);
}
