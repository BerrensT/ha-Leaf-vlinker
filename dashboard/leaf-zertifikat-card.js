// Leaf-Akku-Zertifikat: eine A4-Seite mit allen Akku-Werten, druckbar oder als PDF. Teil von ha-leaf-vlinker.
const LZ_RATING = { sehr_gut: "Sehr gut", gut: "Gut", befriedigend: "Befriedigend", auffaellig: "Auffällig", kritisch: "Kritisch" };
const LZ_CSS = `
  .paper { --ink:#16211d; --soft:#5b6a64; --line:#d5deda; --accent:#0b7a5b; --tint:#e8f3ee; --bad:#b3261e;
    background:#fff; color:var(--ink); font:400 12.5px/1.45 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;
    font-variant-numeric:tabular-nums; }
  .paper * { box-sizing:border-box; }
  .paper h1 { font-size:27px; line-height:1.1; font-weight:650; letter-spacing:-.01em; margin:0; }
  .paper h2 { font-size:13px; font-weight:650; margin:0 0 6px; }
  .head { display:flex; justify-content:space-between; gap:16px; align-items:flex-end; border-bottom:2px solid var(--ink); padding-bottom:10px; }
  .head .sub { color:var(--soft); margin-top:3px; font-size:13.5px; }
  .head .when { text-align:right; color:var(--soft); }
  .ids { display:grid; grid-template-columns:repeat(4,auto); justify-content:space-between; gap:6px 18px; padding:10px 0 14px; }
  .ids dt, .kv dt { color:var(--soft); }
  .ids dd { margin:0; font-weight:600; }
  .hero { display:grid; grid-template-columns:auto 1fr; gap:26px; align-items:center; background:var(--tint); border-radius:10px; padding:16px 20px; }
  .soh { font-size:58px; line-height:1; font-weight:680; letter-spacing:-.03em; color:var(--accent); white-space:nowrap; }
  .soh small { font-size:27px; font-weight:600; letter-spacing:0; }
  .hero .cap { color:var(--soft); margin-top:4px; }
  .verdict { font-size:16px; font-weight:620; margin-bottom:9px; }
  .bars { display:grid; grid-template-columns:repeat(12,1fr); gap:3px; height:16px; }
  .bars i { background:#c9d8d1; border-radius:2px; } .bars i.on { background:var(--accent); }
  .barlabel { color:var(--soft); margin-top:5px; }
  .block { margin-top:16px; }
  .cells svg { width:100%; height:92px; display:block; }
  .cells rect { fill:var(--accent); opacity:.62; } .cells rect.lo { fill:var(--bad); opacity:1; }
  .cells rect.hi { fill:var(--ink); opacity:1; }
  .axis { display:flex; justify-content:space-between; color:var(--soft); font-size:11px; }
  .cells p { margin:4px 0 0; color:var(--soft); }
  .cols { display:grid; grid-template-columns:1fr 1fr; gap:0 28px; }
  .kv { margin:0; } .kv div { display:flex; justify-content:space-between; gap:12px; border-bottom:1px solid var(--line); padding:3.5px 0; }
  .kv dd { margin:0; font-weight:600; text-align:right; }
  .note { margin:0; }
  .foot { margin-top:16px; border-top:1px solid var(--line); padding-top:8px; color:var(--soft); font-size:11px; }
  @media (max-width:560px) {
    .head { flex-direction:column; align-items:flex-start; } .head .when { text-align:left; }
    .ids { grid-template-columns:1fr 1fr; justify-content:stretch; } .hero { grid-template-columns:1fr; gap:14px; }
    .cols { grid-template-columns:1fr; } .cols > div + div { margin-top:14px; }
    .ids dd { overflow-wrap:anywhere; }
  }`;

class LeafZertifikatCard extends HTMLElement {
  setConfig(config) {
    this._cfg = Object.assign({ prefix: "sensor.leaf_akku_", modell: "Nissan Leaf 40 kWh (ZE1)" }, config || {});
    if (!this.shadowRoot) this.attachShadow({ mode: "open" });
  }
  getCardSize() { return 14; }
  getGridOptions() { return { columns: "full" }; }

  _st(key) {
    const s = this._hass.states[this._cfg.prefix + key];
    return s && !["unknown", "unavailable"].includes(s.state) ? s : null;
  }
  _attr(key) { return (this._hass.states[this._cfg.prefix + key] || { attributes: {} }).attributes; }
  _num(key, digits = 0, unit = "") {
    const s = this._st(key);
    if (!s || isNaN(s.state)) return null;
    return this._fmt(Number(s.state), digits) + (unit ? "\u00a0" + unit : "");
  }
  _fmt(n, digits = 0) {
    return n.toLocaleString("de-DE", { minimumFractionDigits: digits, maximumFractionDigits: digits });
  }
  _date(value, time) {
    const d = new Date(value);
    if (isNaN(d)) return null;
    const o = { timeZone: (this._hass.config || {}).time_zone, day: "2-digit", month: "2-digit", year: "numeric" };
    return d.toLocaleString("de-DE", time ? Object.assign(o, { hour: "2-digit", minute: "2-digit" }) : o);
  }
  _esc(t) { return String(t).replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c])); }
  _rows(list) {
    return `<dl class="kv">${list.filter((r) => r[1] != null).map(([k, v]) => `<div><dt>${k}</dt><dd>${this._esc(v)}</dd></div>`).join("")}</dl>`;
  }

  set hass(hass) {
    this._hass = hass;
    const key = Object.keys(hass.states).filter((e) => e.startsWith(this._cfg.prefix)).map((e) => hass.states[e].last_updated).join();
    if (key === this._key) return;
    this._key = key;
    this._render();
  }

  _cells() {
    const cells = this._attr("zellspannung_differenz").zellen_mv;
    if (!cells || !cells.length) return "";
    const valid = cells.filter((c) => c != null);
    const min = Math.min(...valid), max = Math.max(...valid), lo = min - 6, span = Math.max(max - lo, 20), w = 960 / cells.length;
    const iMin = cells.indexOf(min), iMax = cells.indexOf(max);
    const bars = cells.map((c, i) => {
      if (c == null) return "";
      const h = ((c - lo) / span) * 100;
      return `<rect${i === iMin ? ' class="lo"' : i === iMax ? ' class="hi"' : ""} x="${(i * w + 1).toFixed(1)}" y="${(100 - h).toFixed(1)}" width="${(w - 2).toFixed(1)}" height="${h.toFixed(1)}"/>`;
    }).join("");
    return `<div class="block cells"><h2>Alle ${cells.length} Zellen</h2>
      <svg viewBox="0 0 960 100" preserveAspectRatio="none" role="img" aria-label="Spannung jeder Zelle">${bars}</svg>
      <div class="axis"><span>Zelle 1</span><span>Zelle ${cells.length}</span></div>
      <p>Niedrigste Zelle: Nr.\u00a0${iMin + 1} mit ${this._fmt(min)}\u00a0mV (rot). Höchste: Nr.\u00a0${iMax + 1} mit ${this._fmt(max)}\u00a0mV (dunkel).
      Unterschied ${max - min}\u00a0mV. Die Balken zeigen nur den oberen Bereich, damit man Unterschiede sieht.</p></div>`;
  }

  _paper() {
    const soh = this._st("soh"), rating = this._st("akku_gesundheit"), bars = this._st("kapazitatsbalken");
    const life = this._st("akku_lebensdauer_bis_70"), lifeA = this._attr("akku_lebensdauer_bis_70");
    const neu = this._attr("vollzyklen_geschatzt").kapazitaet_neu_kwh;
    const ac = this._st("ac_ladungen"), dc = this._st("schnellladungen_chademo");
    const last = this._st("letzte_abfrage"), scan = this._attr("fehlercodes");
    const codes = scan.fehlercodes || [], active = codes.filter((c) => c.aktiv);
    const batt = codes.filter((c) => /LBC/.test(c.steuergeraet || ""));
    const cap = this._num("kapazitat_geschatzt", 1), weak = this._st("schwache_zellen");
    const part = this._attr("akku_seriennummer").teilenummer;
    const tMin = this._num("akkutemperatur_min"), tMax = this._num("akkutemperatur_max");
    const n = bars ? Number(bars.state) : 0;
    const share = ac && dc ? Math.round((Number(dc.state) / (Number(dc.state) + Number(ac.state))) * 100) : null;
    const ids = [
      ["Fahrgestellnummer", (this._st("fahrgestellnummer") || {}).state], ["Kilometerstand", this._num("kilometerstand", 0, "km")],
      ["Akku-Seriennummer", (this._st("akku_seriennummer") || {}).state], ["Akku-Teilenummer", part],
    ].filter((r) => r[1]);
    const mv = (this._attr("zellspannung_differenz").zellen_mv || []).filter((c) => c != null);
    const spread = mv.length ? `${Math.max(...mv) - Math.min(...mv)}\u00a0mV` : this._num("zellspannung_differenz", 0, "mV");
    let forecast = "";
    if (life && Number(life.state) > 0) {
      forecast = `<div class="block"><h2>Prognose</h2><p class="note">Bei gleichbleibendem Verlust (${this._fmt(lifeA.verlust_je_10000km || 0, 1)}\u00a0% je 10.000\u00a0km)
        erreicht der Akku 70\u00a0% Restkapazität bei etwa ${this._fmt(Number(life.state))}\u00a0km${lifeA.jahr_bei_70 ? `, ungefähr im Jahr ${Math.floor(lifeA.jahr_bei_70)}` : ""}.
        Linear gerechnet, daher nur ein Richtwert.</p></div>`;
    }
    let faults = "";
    if (scan.ausgelesen) {
      const list = (l) => l.map((c) => this._esc(`${c.code} ${c.text || c.titel || ""}`.trim())).join(", ");
      faults = `<div class="block"><h2>Fehlerspeicher</h2><p class="note">Ausgelesen am ${this._date(scan.ausgelesen)}.
        ${active.length ? `Aktive Fehler: ${list(active)}.` : "Kein aktiver Fehler in den lesbaren Steuergeräten."}
        ${batt.length ? `Im Akku-Steuergerät gespeichert: ${list(batt)}.` : "Im Akku-Steuergerät ist kein Fehler gespeichert."}
        ${codes.length ? `Einträge im ganzen Fahrzeug: ${codes.length}.` : ""}</p></div>`;
    }
    return `<article class="paper">
      <header class="head"><div><h1>Akku-Zertifikat</h1><div class="sub">${this._esc(this._cfg.modell)}</div></div>
        <div class="when">Erstellt am ${this._date(Date.now())}${last ? `<br>Messwerte vom ${this._date(last.state, true)}\u00a0Uhr` : ""}</div></header>
      <dl class="ids">${ids.map(([k, v]) => `<div><dt>${k}</dt><dd>${this._esc(v)}</dd></div>`).join("")}</dl>
      <section class="hero"><div><div class="soh">${soh ? this._fmt(Number(soh.state), 1) : "–"}<small>\u00a0%</small></div>
          <div class="cap">Restkapazität (SOH)</div></div>
        <div><div class="verdict">${rating ? `Zustand: ${LZ_RATING[rating.state] || this._esc(rating.state)}` : "Noch keine Bewertung"}</div>
          <div class="bars">${Array.from({ length: 12 }, (_, i) => `<i class="${i < n ? "on" : ""}"></i>`).join("")}</div>
          <div class="barlabel">${bars ? `${n} von 12 Kapazitätsbalken` : ""}</div></div></section>
      ${this._cells()}
      <div class="block cols"><div><h2>Messwerte</h2>${this._rows([
        ["Kapazität (geschätzt)", cap ? `${cap}\u00a0kWh${neu ? ` von ${this._fmt(neu, 1)}\u00a0kWh neu` : ""}` : null],
        ["Bei Ladungen gemessen", this._num("kapazitat_gemessen", 1, "kWh")],
        ["Kapazität in Ah", this._num("kapazitat", 1, "Ah")],
        ["Hx (Leitfähigkeit)", this._num("hx", 1, "%")],
        ["Innenwiderstand", this._num("innenwiderstand_geschatzt", 0, "mΩ")],
        ["Zellspreizung", spread],
        ["Schwache Zellen", weak ? (Number(weak.state) ? weak.state : "keine") : null],
        ["Akkutemperatur", tMin && tMax ? `${tMin} bis ${tMax}\u00a0°C` : null]])}</div>
      <div><h2>Nutzung bisher</h2>${this._rows([
        ["Normale Ladungen (AC)", this._num("ac_ladungen")],
        ["Schnellladungen (CHAdeMO)", dc ? `${this._num("schnellladungen_chademo")}${share != null ? ` (${share}\u00a0%)` : ""}` : null],
        ["Ladungen auf 100\u00a0%", this._num("ladungen_auf_100")],
        ["Vollzyklen (geschätzt)", this._num("vollzyklen_geschatzt")],
        ["Tief entladen (Schildkröte)", this._num("schildkroten_modus_anzahl")],
        ["Verlust je 10.000\u00a0km", this._num("soh_verlust_je_10_000_km", 1, "%")],
        ["Verlust pro Jahr", this._num("soh_verlust_pro_jahr", 1, "%")]])}</div></div>
      ${forecast}${faults}
      <footer class="foot">Die Werte stammen aus den Steuergeräten des Fahrzeugs und wurden über die OBD-Buchse nur gelesen. Als geschätzt gekennzeichnete Werte,
        Bewertung und Prognose sind eigene Berechnungen. Private Auswertung, kein Gutachten und kein Dokument von Nissan.</footer></article>`;
  }

  _print() {
    const win = window.open("", "_blank");
    const hint = this.shadowRoot.querySelector(".hint");
    if (!win) { hint.textContent = "Der Browser hat das Druckfenster blockiert. Bitte Pop-ups für Home Assistant erlauben."; return; }
    win.document.write(`<!DOCTYPE html><html lang="de"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width">
      <title>Akku-Zertifikat Nissan Leaf ${new Date().toISOString().slice(0, 10)}</title>
      <style>@page { size:A4; margin:14mm; } html { -webkit-print-color-adjust:exact; print-color-adjust:exact; } body { margin:0; }
      @media screen { body { max-width:182mm; margin:24px auto; padding:0 16px; } }${LZ_CSS}</style></head><body>${this._paper()}</body></html>`);
    win.document.close();
    win.focus();
    setTimeout(() => win.print(), 300);
  }

  _render() {
    const app = /Home ?Assistant\//i.test(navigator.userAgent);
    this.shadowRoot.innerHTML = `<style>${LZ_CSS}
      :host { display:block; } .bar { display:flex; flex-wrap:wrap; align-items:center; gap:8px 14px; max-width:820px; margin:0 auto 10px; }
      button { font:inherit; font-weight:600; border:0; border-radius:999px; padding:10px 18px; cursor:pointer;
        background:var(--primary-color,#03a9f4); color:var(--text-primary-color,#fff); }
      button:focus-visible { outline:2px solid var(--primary-text-color); outline-offset:2px; }
      .hint { color:var(--secondary-text-color); font-size:.9em; }
      ha-card { display:block; max-width:820px; margin:0 auto; padding:26px 30px; background:#fff; overflow:hidden; }
      @media (max-width:560px) { ha-card { padding:18px 16px; } }</style>
      <div class="bar">${app ? "" : `<button type="button">Drucken oder als PDF sichern</button>`}
        <span class="hint">${app ? "Zum Drucken oder als PDF: diese Seite in Safari, Chrome oder am PC öffnen." : ""}</span></div>
      <ha-card>${this._paper()}</ha-card>`;
    const b = this.shadowRoot.querySelector("button");
    if (b) b.addEventListener("click", () => this._print());
  }
}
customElements.define("leaf-zertifikat-card", LeafZertifikatCard);
window.customCards = window.customCards || [];
window.customCards.push({ type: "leaf-zertifikat-card", name: "Leaf Akku-Zertifikat", description: "Druckbare A4-Seite mit allen Akku-Werten" });
