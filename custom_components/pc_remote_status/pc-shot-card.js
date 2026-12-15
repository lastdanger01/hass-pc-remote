/**
 * pc-shot-card —— 「立即截圖」卡片
 *
 * ★ 使用者需求（2026-12-15）：
 *   1. 不要一直截圖（干擾打字）→ 截圖只能手動觸發。
 *   2. 立即截圖的結果要「留下最後一張」→ 截完後畫面固定，不再自動重繪。
 *
 * ★ 為什麼要自己寫卡片（不用內建 picture-entity）：
 *   內建 picture-entity 會以 frame_interval = 1/framerate = 0.5 秒
 *   的間隔持續向 camera_proxy 要圖 → 遠端 Windows 每 0.5 秒被拉起來截圖
 *   → 使用者打字時桌面反覆被擷取（實測 .79 抱怨）。
 *   本卡片只在「按按鈕」時抓一張，之後 img.src 不再變 → 畫面完全靜止。
 *
 * ★ 為什麼截完要把截圖開關關掉：
 *   daemon 端截圖開關開著時，任何東西打 /chrome/shot.png 都會真的去截遠端。
 *   關掉之後 daemon 回佔位圖 → 瀏覽器已載入的 bytes 仍留在畫面上（= 最後一張），
 *   且之後不會再有任何截圖動作。
 */
class PcShotCard extends HTMLElement {
  setConfig(cfg) {
    this._cfg = cfg || {};
    this._render();
  }

  set hass(h) {
    this._hass = h;
  }

  get hass() {
    return this._hass;
  }

  getCardSize() {
    return 3;
  }

  _render() {
    const cfg = this._cfg || {};
    this._camera = cfg.camera || "camera.windows_desktop";
    this._instance = cfg.instance || "";
    this._title = cfg.title || "立即截圖";

    this.innerHTML = `
      <style>
        pc-shot-card .shot-wrap { position: relative; }
        pc-shot-card .shot-img {
          display: block;
          width: 100%;
          height: auto;
          border-radius: 8px;
          background: #000;
        }
        pc-shot-card .shot-empty {
          padding: 32px 12px;
          text-align: center;
          color: var(--secondary-text-color, #888);
          background: rgba(127,127,127,.12);
          border-radius: 8px;
        }
        pc-shot-card .shot-btn {
          margin: 8px 0 0 0;
          padding: 8px 16px;
          width: 100%;
          border: none;
          border-radius: 8px;
          background: var(--primary-color, #03a9f4);
          color: var(--text-primary-color, #fff);
          font-size: 15px;
          cursor: pointer;
        }
        pc-shot-card .shot-btn:disabled { opacity: .6; cursor: wait; }
      </style>
      <ha-card header="${this._title}">
        <div class="shot-wrap">
          <img class="shot-img" alt="截圖" style="display:none" />
          <div class="shot-empty">尚未截圖</div>
          <button class="shot-btn">立即截圖</button>
        </div>
      </ha-card>
    `;

    this.querySelector(".shot-btn").addEventListener("click", () => this._take());
  }

  async _callService(enabled) {
    const data = { enabled: enabled };
    if (this._instance) {
      data.instance = this._instance;
    }
    await this._hass.callService("pc_remote_status", "set_screenshot", data);
  }

  async _take() {
    const btn = this.querySelector(".shot-btn");
    const img = this.querySelector(".shot-img");
    const empty = this.querySelector(".shot-empty");
    btn.disabled = true;
    btn.textContent = "截圖中…";
    empty.style.display = "none";
    img.style.display = "block";

    let opened = false;
    try {
      // 1) 打開截圖開關（daemon 端才會真的去擷取桌面）
      await this._callService(true);
      opened = true;

      // 2) 抓一張。走 HA camera_proxy（同一個 https origin，不會被 mixed content 擋）
      const st = this._hass.states[this._camera];
      const pic = st && st.attributes ? st.attributes.entity_picture : null;
      if (!pic) {
        throw new Error("camera " + this._camera + " 不可用（entity_picture 為空）");
      }
      const url = pic + (pic.includes("?") ? "&" : "?") + "_t=" + Date.now();
      await new Promise((resolve, reject) => {
        img.onload = resolve;
        img.onerror = () => reject(new Error("抓圖失敗"));
        img.src = url;
      });
      // 圖片已載入到瀏覽器 → 之後 img.src 不再變 → 畫面靜止＝留下最後一張
    } catch (err) {
      img.style.display = "none";
      empty.style.display = "block";
      empty.textContent = "截圖失敗：" + (err && err.message ? err.message : err);
    } finally {
      // 3) 一律關回去 → 之後不會再有任何自動截圖
      if (opened) {
        try {
          await this._callService(false);
        } catch (e) {
          /* 關閉失敗不影響已顯示的畫面 */
        }
      }
      btn.disabled = false;
      btn.textContent = "立即截圖";
    }
  }
}

customElements.define("pc-shot-card", PcShotCard);
window.customCards = window.customCards || [];
window.customCards.push({
  type: "pc-shot-card",
  name: "PC Remote 立即截圖",
  description: "按一次截一張，截完固定顯示最後一張，不再自動重繪。",
});
