// Leaf-Zellen-Karte: 96 Zellspannungen als Balken (wie LeafSpy). Teil von ha-leaf-vlinker.
class LeafZellenCard extends HTMLElement {
  setConfig(config) {
    this._cfg = Object.assign({
      entity: "sensor.leaf_akku_zellspannung_differenz",
      langzeit: "sensor.leaf_akku_auffallige_zellen_langzeit",
      title: "Zellspannungen",
    }, config || {});
    if (!this.shadowRoot) this.attachShadow({ mode: "open" });
  }
  getCardSize() { return 4; }
  getGridOptions() { return { columns: 12, min_rows: 4 }; }
  set hass(hass) {
    const st = hass.states[this._cfg.entity];
    const cells = st && st.attributes.zellen_mv;
    const key = st ? st.last_updated + (hass.states[this._cfg.langzeit] || {}).last_updated : "none";
    if (key === this._key) return;
    this._key = key;
    const lz = ((hass.states[this._cfg.langzeit] || {}).attributes || {}).zellen || [];
    const sus = new Set(lz.map((z) => z.zelle));
    const bal = new Set((st && st.attributes.balancing_zellen) || []);
    let body;
    if (!cells || !cells.length) {
      body = `<div class="empty">Noch keine Zelldaten – sie kommen bei der ersten Abfrage, wenn der Leaf wach ist.</div>`;
    } else {
      const valid = cells.filter((c) => c != null);
      const min = Math.min(...valid), max = Math.max(...valid);
      const avg = valid.reduce((a, b) => a + b, 0) / valid.length;
      const lo = min - 5, span = Math.max(max - lo, 10);
      const w = 100 / cells.length;
      const bars = cells.map((c, i) => {
        if (c == null) return "";
        const h = Math.max(2, ((c - lo) / span) * 100);
        let cls = "b";
        if (c === min) cls += " min";
        else if (c === max) cls += " max";
        if (sus.has(i + 1)) cls += " sus";
        const mark = bal.has(i + 1) ? `<rect x="${i * w + w * 0.2}" y="0" width="${w * 0.6}" height="3" class="bal"/>` : "";
        return `<rect class="${cls}" x="${i * w + w * 0.12}" y="${100 - h}" width="${w * 0.76}" height="${h}"><title>Zelle ${i + 1}: ${c} mV (${(c - avg).toFixed(0)} mV)</title></rect>${mark}`;
      }).join("");
      const avgY = 100 - ((avg - lo) / span) * 100;
      body = `
        <div class="stats">
          <span><b>${min}</b> mV min (Nr. ${cells.indexOf(min) + 1})</span>
          <span><b>${Math.round(avg)}</b> mV Mittel</span>
          <span><b>${max}</b> mV max (Nr. ${cells.indexOf(max) + 1})</span>
          <span class="d"><b>${max - min}</b> mV Differenz</span>
        </div>
        <svg viewBox="0 0 100 100" preserveAspectRatio="none">${bars}
          <line x1="0" x2="100" y1="${avgY}" y2="${avgY}" class="avg"/></svg>
        <div class="axis"><span>1</span><span>24</span><span>48</span><span>72</span><span>96</span></div>
        <div class="legend"><i class="lmin"></i>schwächste <i class="lmax"></i>stärkste <i class="lsus"></i>auffällig (Langzeit) <i class="lbal"></i>Balancing
        ${lz.length ? `<br>Langzeit: ${lz.map((z) => `Nr. ${z.zelle} (${z.abweichung_mv} mV)`).join(", ")}` : ""}</div>`;
    }
    this.shadowRoot.innerHTML = `
      <style>
        ha-card { padding: 12px 14px; }
        .t { font-size: 1.1em; font-weight: 500; margin-bottom: 6px; }
        .stats { display: flex; flex-wrap: wrap; gap: 4px 14px; font-size: .85em; color: var(--secondary-text-color); }
        .stats b { color: var(--primary-text-color); }
        .stats .d b { color: var(--warning-color, #ffa600); }
        svg { width: 100%; height: 140px; margin-top: 8px; display: block; }
        .b { fill: var(--primary-color, #03a9f4); opacity: .8; }
        .b.min { fill: var(--error-color, #db4437); opacity: 1; }
        .b.max { fill: var(--success-color, #43a047); opacity: 1; }
        .b.sus { stroke: var(--warning-color, #ffa600); stroke-width: .5; fill: var(--warning-color, #ffa600); }
        .bal { fill: #ab47bc; }
        .avg { stroke: var(--secondary-text-color); stroke-width: .4; stroke-dasharray: 1.5 1; vector-effect: non-scaling-stroke; }
        .axis { display: flex; justify-content: space-between; font-size: .7em; color: var(--secondary-text-color); }
        .legend { font-size: .75em; color: var(--secondary-text-color); margin-top: 6px; line-height: 1.6; }
        .legend i { display: inline-block; width: 10px; height: 10px; border-radius: 2px; margin: 0 3px 0 8px; vertical-align: -1px; }
        .lmin { background: var(--error-color, #db4437); } .lmax { background: var(--success-color, #43a047); }
        .lsus { background: var(--warning-color, #ffa600); } .lbal { background: #ab47bc; }
        .empty { color: var(--secondary-text-color); padding: 18px 0; }
      </style>
      <ha-card><div class="t">${this._cfg.title}</div>${body}</ha-card>`;
  }
}
customElements.define("leaf-zellen-card", LeafZellenCard);
window.customCards = window.customCards || [];
window.customCards.push({ type: "leaf-zellen-card", name: "Leaf Zellspannungen", description: "96 Zellen des Leaf-Akkus als Balken" });
