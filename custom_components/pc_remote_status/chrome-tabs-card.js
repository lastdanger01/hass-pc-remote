/**
 * Chrome 分頁管理器（Home Assistant 自訂 Lovelace 卡片）
 *
 * 功能：
 *   1. 列出遠端 Windows 上 Chrome 目前開啟的所有分頁
 *   2. 每個分頁各有一顆獨立的關閉按鈕（只關那一頁，不動其他分頁、不關 Chrome）
 *   3. 搜尋列：輸入字詞 → 開一個新的搜尋分頁（YouTube / Google / Bing 可選）
 *
 * ★ 為什麼用「分頁索引（index）」而不是標題來關閉：
 *   標題可能被網站改寫（搜尋引擎會把片名自動糾錯成另一個片名），
 *   也可能重複。index 是分頁在視窗內的實際序號 → 精準、不會關錯。
 *
 * ★ 預設走 pc_remote_status 整合的服務 → 安裝整合後不需要再設定任何 YAML。
 *
 * 設定範例：
 *   type: custom:chrome-tabs-card
 *   instance: ""            # 第二台 PC 填 "pc2" 之類的代號
 *   title: Chrome 分頁
 *   engine: youtube
 *
 * ★ sensor 可以不填 ★
 *   整合的 entity_id 是從中文名「Chrome 目前分頁」轉拼音來的
 *   （sensor.chrome_mu_qian_fen_ye）—— 那是特定語言環境的產物，
 *   別人裝完不一定長這樣。所以卡片會自己找：
 *     1) 先找 attributes.tabs 有內容、且 unique_id 符合的 sensor
 *     2) 找不到就用設定裡指定的 sensor
 */

const ENGINES = [
  { value: 'youtube', label: 'YouTube' },
  { value: 'google', label: 'Google' },
  { value: 'tw', label: 'Google TW' },
  { value: 'bing', label: 'Bing' },
  { value: 'duckduckgo', label: 'DuckDuckGo' },
];

class ChromeTabsCard extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: 'open' });
    this._tabs = [];
    this._busy = false;
    this._engine = 'youtube';
    this._q = '';
    this._searchOpen = false;
    this._render = this._render.bind(this);
  }

  setConfig(config) {
    this._config = Object.assign(
      {
        sensor: '',
        instance: '',
        close_service: 'pc_remote_status.close_chrome_tab',
        search_service: 'pc_remote_status.open_chrome_search',
        refresh_service: 'pc_remote_status.refresh',
        engine: 'youtube',
        title: 'Chrome 分頁',
      },
      config || {},
    );
    this._engine = this._config.engine || 'youtube';
    this._render();
  }

  set hass(hass) {
    this._hass = hass;
    const st = this._resolveState(hass);
    const attrs = st && st.attributes ? st.attributes : {};
    const tabs = Array.isArray(attrs.tabs) ? attrs.tabs : [];
    // 只在真的有變化時才重繪，避免每秒重繪打斷輸入
    const sig = tabs.map((t) => `${t.title}||${t.selected}`).join('#');
    if (sig !== this._sig) {
      this._sig = sig;
      this._tabs = tabs;
      this._render();
    }
  }

  /* ★ 找出對應的 sensor state ★
   * 優先序：
   *   1) 設定明確指定了 sensor → 用它
   *   2) instance 指定了 → 找 entity_id 帶該 instance 後綴的 Chrome 分頁 sensor
   *   3) 都沒有 → 找唯一一個帶 tabs 屬性的 Chrome 分頁 sensor
   *   4) 還是不行 → 找任何一個有 tabs 屬性的 sensor
   */
  _resolveState(hass) {
    const states = (hass && hass.states) || {};
    const wantInstance = (this._config.instance || '').trim().toLowerCase();

    // 1) 明確指定
    if (this._config.sensor && states[this._config.sensor]) {
      return states[this._config.sensor];
    }

    // 2) 有 instance → entity_id 後綴比對
    if (wantInstance) {
      const suffix = '_' + wantInstance.replace(/_/g, '-');
      for (const id of Object.keys(states)) {
        if (id.endsWith(suffix) && states[id].attributes
            && Array.isArray(states[id].attributes.tabs)) {
          return states[id];
        }
      }
    }

    // 3) 沒有 instance → 找「沒有 instance 後綴」的那顆
    const candidates = Object.keys(states).filter((id) => {
      const a = states[id].attributes || {};
      return Array.isArray(a.tabs) && id.startsWith('sensor.');
    });
    if (candidates.length) {
      // ★ base = 被其他候選當成前綴的那顆（也就是最短的那個）★
      //   例：sensor.chrome_current_tab 與 sensor.chrome_current_tab_pc2
      //       → base 是前者（後者以它為前綴）
      //   這樣不需要把某個環境的 instance 名稱寫死。
      const base = candidates.find((id) => candidates.some(
        (other) => other !== id && other.startsWith(id + '_'),
      ));
      return states[base || candidates[0]];
    }
    return null;
  }

  getCardSize() {
    return Math.max(3, Math.min(12, this._tabs.length + 4));
  }

  /* ★ 選用哪個服務來關分頁 ★
   * 優先用整合的服務（pc_remote_status.close_chrome_tab）。
   * 若整合服務不存在（整合版本舊、或模組被快取住）→ 退回 rest_command。
   *
   * ★ 為什麼需要 fallback：
   *   HA 的 loader 只在「該模組還沒被 import 過」時才重新讀檔。
   *   → 改了整合的 .py 之後，reload config entry 不會換掉已載入的模組
   *   → 舊版 schema（title 必填、沒有 index）會繼續生效
   *   → 卡片傳 index 進去被丟掉 → 「按打叉關不了網頁」。
   *   rest_command 是 HA 原生、reload 服務清單就生效 → 保底能用。
   */
  _pickCloseService() {
    const configured = this._config.close_service;
    if (configured) return configured;
    const svcs = this._hass && this._hass.services;
    if (svcs && svcs.pc_remote_status && svcs.pc_remote_status.close_chrome_tab) {
      return 'pc_remote_status.close_chrome_tab';
    }
    return 'rest_command.close_chrome_tab';
  }

  async _call(domain, service, data) {
    if (!this._hass) return;
    // ★ instance：多台 PC 時要帶上，否則服務預設只作用第一台
    if (this._config.instance) {
      data = Object.assign({}, data, { instance: this._config.instance });
    }
    this._busy = true;
    this._render();
    try {
      await this._hass.callService(domain, service, data || {}, {});
    } catch (e) {
      // eslint-disable-next-line no-console
      console.error('[chrome-tabs-card]', domain + '.' + service, e);
    }
    // 關閉/開啟後立刻刷新，讓清單同步
    if (this._config.refresh_service) {
      try {
        // ★ refresh_instance：多台時要指定實例，
        //   否則 .238 卡片刷新會打到 .79（refresh 預設只作用第一台）。
        const rdata = {};
        if (this._config.instance) rdata.instance = this._config.instance;
        await this._hass.callService(
          'pc_remote_status',
          this._config.refresh_service.replace(/^pc_remote_status\./, ''),
          rdata,
          {},
        );
      } catch (e) {
        /* 忽略 */
      }
    }
    this._busy = false;
    this._render();
  }

  _closeTab(index) {
    const configured = this._pickCloseService();
    const domain = configured.split('.')[0];
    const service = configured.split('.').slice(1).join('.');
    // ★ title 留空字串、index 給實際序號 ★
    //   兩種服務都吃 index；rest_command 的 title 預設值是空字串 → 不用給。
    this._call(domain, service, { index: index, title: '' });
  }

  _doSearch() {
    const domain = this._config.search_service.split('.')[0];
    const service = this._config.search_service.split('.').slice(1).join('.');
    this._call(domain, service, { query: this._q, engine: this._engine });
  }

  _render() {
    if (!this.shadowRoot) return;
    const cfg = this._config || {};
    const tabs = this._tabs || [];
    const rows = tabs
      .map((t, i) => {
        const title = (t.title || '(無標題)').replace(/[<>&]/g, '');
        const url = (t.url || '').replace(/[<>&]/g, '');
        const sel = t.selected ? ' sel' : '';
        return `
          <div class="row${sel}">
            <div class="meta">
              <div class="title">${i}. ${title}</div>
              ${url ? `<div class="url">${url}</div>` : ''}
            </div>
            <button class="x" data-idx="${i}" ${this._busy ? 'disabled' : ''}
                    title="關閉這個分頁">✕</button>
          </div>`;
      })
      .join('');

    const empty = tabs.length
      ? ''
      : '<div class="empty">目前沒有偵測到 Chrome 分頁（電腦可能未開機或 Chrome 未開啟）</div>';

    const engineOpts = ENGINES.map(
      (e) =>
        `<option value="${e.value}"${e.value === this._engine ? ' selected' : ''}>${e.label}</option>`,
    ).join('');

    this.shadowRoot.innerHTML = `
      <style>
        :host { display: block; }
        ha-card { padding: 12px 16px 16px; }
        .head { display: flex; align-items: center; justify-content: space-between; }
        .head h1 { font-size: 1.1rem; font-weight: 600; margin: 0 0 8px; }
        .row { display: flex; align-items: center; gap: 8px; padding: 6px 0;
               border-top: 1px solid var(--divider-color, rgba(127,127,127,.15)); }
        .row.sel .title { font-weight: 600; }
        .meta { flex: 1; min-width: 0; }
        .title { font-size: 0.95rem; overflow: hidden; text-overflow: ellipsis;
                 white-space: nowrap; }
        .url { font-size: 0.75rem; opacity: .6; overflow: hidden;
               text-overflow: ellipsis; white-space: nowrap; }
        .x { flex: 0 0 auto; width: 34px; height: 34px; border-radius: 50%;
             border: none; cursor: pointer; font-size: 1rem; line-height: 1;
             color: var(--primary-text-color); background: var(--secondary-background-color); }
        .x:hover { background: var(--error-color); color: #fff; }
        .x[disabled] { opacity: .4; cursor: not-allowed; }
        .empty { opacity: .7; font-size: .9rem; padding: 10px 0; }
        .search { display: flex; gap: 6px; align-items: center; margin-top: 12px;
                  padding-top: 10px; border-top: 1px solid var(--divider-color, rgba(127,127,127,.15)); }
        .search input { flex: 1; min-width: 0; padding: 8px 10px; font-size: .95rem;
                        border-radius: 8px; border: 1px solid var(--divider-color, rgba(127,127,127,.3));
                        background: var(--card-background-color); color: var(--primary-text-color); }
        .search select, .search button { padding: 8px 10px; font-size: .9rem;
                        border-radius: 8px; border: 1px solid var(--divider-color, rgba(127,127,127,.3));
                        background: var(--secondary-background-color); color: var(--primary-text-color);
                        cursor: pointer; }
        .search button.primary { background: var(--primary-color); color: var(--text-primary-color, #fff); }
        .toggle { background: none; border: none; color: var(--primary-text-color);
                  cursor: pointer; font-size: .95rem; padding: 4px 6px; }
        .hint { font-size: .75rem; opacity: .6; margin-top: 6px; }
      </style>
      <ha-card>
        <div class="head">
          <h1>${cfg.title || 'Chrome 分頁'}</h1>
          <button class="toggle" id="tg">${this._searchOpen ? '收起搜尋' : '搜尋'}</button>
        </div>
        <div class="list">${rows}${empty}</div>
        ${this._searchOpen ? `
        <div class="search">
          <input id="q" type="text" placeholder="輸入要搜尋的關鍵字…" value="${(this._q || '').replace(/[<>&"]/g, '')}" />
          <select id="eng">${engineOpts}</select>
          <button class="primary" id="go" ${this._busy ? 'disabled' : ''}>開分頁</button>
        </div>
        <div class="hint">搜尋會在遠端 Chrome 開一個新分頁，既有分頁不受影響。</div>` : ''}
      </ha-card>`;

    this.shadowRoot.querySelectorAll('button.x').forEach((b) => {
      b.addEventListener('click', (ev) => {
        ev.stopPropagation();
        this._closeTab(parseInt(b.dataset.idx, 10));
      });
    });
    const tg = this.shadowRoot.getElementById('tg');
    if (tg) {
      tg.addEventListener('click', () => {
        this._searchOpen = !this._searchOpen;
        this._render();
      });
    }
    const go = this.shadowRoot.getElementById('go');
    if (go) go.addEventListener('click', () => this._doSearch());
    const eng = this.shadowRoot.getElementById('eng');
    if (eng) {
      eng.addEventListener('change', (ev) => {
        this._engine = ev.target.value;
      });
    }
    const q = this.shadowRoot.getElementById('q');
    if (q) {
      q.addEventListener('input', (ev) => {
        this._q = ev.target.value;
      });
    }
  }
}

customElements.define('chrome-tabs-card', ChromeTabsCard);
window.customCards = window.customCards || [];
window.customCards.push({
  type: 'chrome-tabs-card',
  name: 'Chrome 分頁管理器',
  description: '列出遠端 Chrome 分頁，每頁一顆獨立關閉鈕，並可搜尋開新分頁',
});
