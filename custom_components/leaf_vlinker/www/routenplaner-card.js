/* Routenplaner-Karte für Home Assistant (leaf_vlinker).
 * Planung mit Ladestopps für Leaf (CHAdeMO) und MG4 (CCS), Karte, Ladestand-Verlauf, Live-Fahrt.
 * Karte: type: custom:routenplaner-card  (optional: entity: sensor.routenplaner_status)
 */
const RP_VERSION = "1.0.1";
// Leaflet comes with the integration (served by Home Assistant itself), CDN only as fallback
const LEAFLET_LOCAL = "/leaf_vlinker_static/leaflet/";
const LEAFLET_CDN = "https://unpkg.com/leaflet@1.9.4/dist/";
const LEAFLET_JS = LEAFLET_LOCAL + "leaflet.js";
const LEAFLET_CSS = LEAFLET_LOCAL + "leaflet.css";

function esc(v) {
  return String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}
function hm(iso) {
  if (!iso) return "–";
  const d = new Date(iso);
  return d.toLocaleTimeString("de-DE", { hour: "2-digit", minute: "2-digit" });
}
function dayhm(iso) {
  if (!iso) return "–";
  const d = new Date(iso);
  const today = new Date();
  const same = d.toDateString() === today.toDateString();
  return (same ? "" : d.toLocaleDateString("de-DE", { weekday: "short", day: "2-digit", month: "2-digit" }) + " ") + hm(iso);
}
function dur(min) {
  if (min == null) return "–";
  const h = Math.floor(min / 60), m = Math.round(min % 60);
  return h ? `${h} h ${String(m).padStart(2, "0")} min` : `${m} min`;
}
function num(v, d = 0) {
  return v == null || isNaN(v) ? "–" : Number(v).toLocaleString("de-DE", { maximumFractionDigits: d, minimumFractionDigits: d });
}
let leafletPromise = null;
function loadLeaflet() {
  if (window.L) return Promise.resolve(window.L);
  if (!leafletPromise) {
    const load = (src) => new Promise((resolve, reject) => {
      const s = document.createElement("script");
      s.src = src;
      s.onload = () => resolve(window.L);
      s.onerror = reject;
      document.head.appendChild(s);
    });
    leafletPromise = load(LEAFLET_JS).catch(() => load(LEAFLET_CDN + "leaflet.js"));
  }
  return leafletPromise;
}

class RoutenplanerCard extends HTMLElement {
  setConfig(config) {
    this._config = config || {};
    this._vehicle = this._config.vehicle || null;
    this._planKey = null;
    this._liveKey = null;
    this._busy = false;
    this._msg = "";
  }

  getCardSize() {
    return 12;
  }

  static getStubConfig() {
    return {};
  }

  set hass(hass) {
    this._hass = hass;
    const ent = this._entity();
    if (!this.shadowRoot) this._build();
    if (!ent) {
      this._root.querySelector("#result").innerHTML = `<div class="err">Routenplaner-Sensor nicht gefunden. Ist der Routenplaner in der Integration „Leaf Akku“ eingerichtet?</div>`;
      return;
    }
    const a = ent.attributes;
    if (!this._vehicle) this._vehicle = (a.plan && a.plan.fahrzeug) || "mg4";
    this._updateHeader(ent);
    const planKey = (a.plan && a.plan.erstellt) || "none";
    if (planKey !== this._planKey) {
      this._planKey = planKey;
      this._renderPlan(a.plan);
    }
    const liveKey = ent.state + JSON.stringify(a.fahrt || {}) + (a.fehler || "");
    if (liveKey !== this._liveKey) {
      this._liveKey = liveKey;
      this._renderLive(ent);
    }
  }

  _entity() {
    const h = this._hass;
    if (!h) return null;
    if (this._config.entity) return h.states[this._config.entity];
    if (!this._eid) this._eid = Object.keys(h.states).find((k) => k.startsWith("sensor.") && h.states[k].attributes.routenplaner === true);
    return this._eid ? h.states[this._eid] : null;
  }

  _build() {
    this.attachShadow({ mode: "open" });
    this.shadowRoot.innerHTML = `
      <link rel="stylesheet" href="${LEAFLET_CSS}">
      <style>
        :host { --rp-blue: #2196F3; --rp-red: #F44336; --rp-green: #43A047; --rp-amber: #FB8C00; }
        ha-card { padding: 14px; }
        h2 { margin: 0 0 8px; font-size: 1.25em; display: flex; align-items: center; gap: 8px; }
        h2 .state { margin-left: auto; font-size: .7em; padding: 3px 10px; border-radius: 12px; background: var(--secondary-background-color); }
        .veh { display: flex; gap: 8px; margin-bottom: 10px; }
        .veh button { flex: 1; padding: 10px; border-radius: 12px; border: 2px solid var(--divider-color); background: none; color: var(--primary-text-color); font-size: 1em; cursor: pointer; text-align: left; }
        .veh button.on { border-color: var(--rp-blue); background: rgba(33,150,243,.12); }
        .veh small { display: block; opacity: .7; }
        label { display: block; font-size: .85em; opacity: .8; margin: 6px 0 2px; }
        input[type=text], input[type=number], input[type=datetime-local] { width: 100%; box-sizing: border-box; padding: 10px; border-radius: 10px; border: 1px solid var(--divider-color); background: var(--card-background-color); color: var(--primary-text-color); font-size: 1em; }
        .row { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; }
        .row3 { display: grid; grid-template-columns: 1fr 1fr 1fr; gap: 8px; }
        .chips { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 6px; }
        .chip { padding: 4px 10px; border-radius: 14px; background: var(--secondary-background-color); font-size: .85em; cursor: pointer; border: none; color: var(--primary-text-color); }
        details { margin-top: 8px; }
        summary { cursor: pointer; opacity: .85; padding: 6px 0; }
        .checks label { display: inline-flex; align-items: center; gap: 4px; margin-right: 12px; opacity: 1; }
        .btns { display: flex; flex-wrap: wrap; gap: 8px; margin: 12px 0 4px; }
        .btn { flex: 1 1 auto; padding: 11px 14px; border-radius: 12px; border: none; font-size: 1em; cursor: pointer; background: var(--secondary-background-color); color: var(--primary-text-color); text-decoration: none; text-align: center; }
        .btn.pri { background: var(--rp-blue); color: #fff; }
        .btn.go { background: var(--rp-green); color: #fff; }
        .btn.stop { background: var(--rp-red); color: #fff; }
        .btn[disabled] { opacity: .5; }
        .msg { margin: 6px 0; font-size: .9em; }
        .err { color: var(--rp-red); margin: 8px 0; }
        .warn { background: rgba(251,140,0,.15); border-left: 4px solid var(--rp-amber); padding: 6px 10px; border-radius: 6px; margin: 4px 0; font-size: .9em; }
        .tiles { display: grid; grid-template-columns: repeat(auto-fill, minmax(105px, 1fr)); gap: 8px; margin: 10px 0; }
        .tile { background: var(--secondary-background-color); border-radius: 12px; padding: 8px 10px; }
        .tile b { display: block; font-size: 1.25em; }
        .tile span { font-size: .78em; opacity: .75; }
        #map { height: 320px; border-radius: 12px; margin: 10px 0; z-index: 0; }
        .stop { border: 1px solid var(--divider-color); border-radius: 12px; padding: 10px; margin: 8px 0; }
        .stop .t { display: flex; gap: 8px; align-items: baseline; }
        .stop .n { background: var(--rp-blue); color: #fff; border-radius: 50%; width: 24px; height: 24px; display: inline-flex; align-items: center; justify-content: center; font-weight: bold; flex: none; }
        .stop .name { font-weight: bold; }
        .stop .meta { font-size: .88em; opacity: .85; margin: 4px 0 0 32px; }
        .bar { height: 8px; border-radius: 4px; background: var(--divider-color); position: relative; margin: 6px 0 0 32px; }
        .bar i { position: absolute; top: 0; bottom: 0; border-radius: 4px; background: var(--rp-blue); }
        .tag { display: inline-block; font-size: .75em; padding: 1px 6px; border-radius: 8px; background: rgba(251,140,0,.25); margin-left: 4px; }
        a { color: var(--rp-blue); }
        .alt { font-size: .85em; margin: 4px 0 0 32px; }
        .live { border: 2px solid var(--rp-blue); border-radius: 14px; padding: 10px; margin: 10px 0; }
        .live h3 { margin: 0 0 6px; font-size: 1em; }
        svg text { fill: var(--primary-text-color); font-size: 10px; }
        .endpoint { margin: 6px 0; font-size: .95em; }
        .spin { display: inline-block; width: 14px; height: 14px; border: 2px solid var(--rp-blue); border-top-color: transparent; border-radius: 50%; animation: s 1s linear infinite; vertical-align: middle; }
        @keyframes s { to { transform: rotate(360deg); } }
      </style>
      <ha-card>
        <h2><ha-icon icon="mdi:map-marker-path"></ha-icon>Routenplaner<span class="state" id="state"></span></h2>
        <div class="veh" id="veh"></div>
        <label>Ziel</label>
        <input type="text" id="dest" placeholder="Adresse, Ort oder „lat, lon“" autocomplete="off">
        <div class="chips" id="recent"></div>
        <details id="more">
          <summary>Start, Zwischenziele, Abfahrt, Einstellungen</summary>
          <label>Start (leer = Standort des Autos)</label>
          <input type="text" id="start" placeholder="Standort des Autos">
          <label>Zwischenziele (mit ; trennen)</label>
          <input type="text" id="via" placeholder="z. B. Koblenz; Cochem">
          <div class="row">
            <div><label>Abfahrt (leer = jetzt)</label><input type="datetime-local" id="dep"></div>
            <div><label>Ladestand bei Abfahrt %</label><input type="number" id="soc" min="1" max="100" placeholder="aus dem Auto"></div>
          </div>
          <div class="row3">
            <div><label>Am Ziel min. %</label><input type="number" id="arr" value="15" min="0" max="90"></div>
            <div><label>An Säule min. %</label><input type="number" id="cmin" value="10" min="0" max="50"></div>
            <div><label>Laden bis max. %</label><input type="number" id="cmax" min="50" max="100"></div>
          </div>
          <div class="row3">
            <div><label>Autobahn km/h</label><input type="number" id="cruise" min="60" max="180"></div>
            <div><label>Zuladung kg</label><input type="number" id="payload" value="0" min="0" max="800"></div>
            <div><label>Säulen ab kW</label><input type="number" id="minkw" min="10" max="350"></div>
          </div>
          <div class="row3">
            <div><label>Verbrauch %</label><input type="number" id="factor" min="50" max="200" placeholder="gelernt"></div>
            <div><label>Tempo Land %</label><input type="number" id="speedf" value="100" min="70" max="130"></div>
            <div><label>Weniger Stopps (min)</label><input type="number" id="penalty" value="0" min="0" max="60"></div>
          </div>
          <label>Betreiber bevorzugen (Komma)</label><input type="text" id="prefer" placeholder="z. B. EnBW, Ionity">
          <label>Betreiber ausschließen (Komma)</label><input type="text" id="exclude" placeholder="z. B. Tesla">
          <div class="checks" style="margin-top:8px">
            <label><input type="checkbox" id="nomw"> Autobahn meiden</label>
            <label><input type="checkbox" id="notoll"> Maut meiden</label>
            <label><input type="checkbox" id="noferry"> Fähren meiden</label>
          </div>
        </details>
        <div class="btns">
          <button class="btn pri" id="plan">Route planen</button>
        </div>
        <div class="msg" id="msg"></div>
        <div id="live"></div>
        <div id="result"></div>
      </ha-card>`;
    this._root = this.shadowRoot;
    const $ = (id) => this._root.getElementById(id);
    $("plan").addEventListener("click", () => this._plan());
    $("dest").addEventListener("keydown", (e) => { if (e.key === "Enter") this._plan(); });
    this._renderVehicles();
  }

  _renderVehicles() {
    const ent = this._entity();
    const veh = (ent && ent.attributes.fahrzeuge) || { leaf: { name: "Nissan Leaf", stecker: "CHAdeMO" }, mg4: { name: "MG4", stecker: "CCS" } };
    const box = this._root.getElementById("veh");
    box.innerHTML = Object.entries(veh).map(([k, v]) =>
      `<button data-v="${k}" class="${k === this._vehicle ? "on" : ""}">${esc(k === "leaf" ? "Leaf" : "MG4")}<small>${esc(v.stecker)} · ${v.soc == null ? "–" : num(v.soc)} %${k === "leaf" ? " (BMS)" : ""}</small></button>`
    ).join("");
    box.querySelectorAll("button").forEach((b) => b.addEventListener("click", () => {
      this._vehicle = b.dataset.v;
      this._applyDefaults(true);
      this._renderVehicles();
    }));
    this._applyDefaults(false);
  }

  _applyDefaults(force) {
    const ent = this._entity();
    if (!ent) return;
    const v = (ent.attributes.fahrzeuge || {})[this._vehicle];
    if (!v) return;
    const $ = (id) => this._root.getElementById(id);
    const set = (id, val) => { if (force || !$(id).value) $(id).value = val; };
    set("cruise", v.reisetempo);
    set("cmax", v.max_soc);
    set("minkw", v.min_leistung_kw);
    $("factor").placeholder = `gelernt ${(ent.attributes.verbrauchsfaktoren || {})[this._vehicle] ?? 100}`;
  }

  _updateHeader(ent) {
    const names = { bereit: "Bereit", plant: "Plant …", geplant: "Geplant", unterwegs: "Unterwegs", laedt: "Lädt", angekommen: "Angekommen", fehler: "Fehler" };
    this._root.getElementById("state").textContent = names[ent.state] || ent.state;
    const recent = ent.attributes.letzte_ziele || [];
    const rbox = this._root.getElementById("recent");
    const key = recent.map((r) => r.name).join("|");
    if (rbox.dataset.key !== key) {
      rbox.dataset.key = key;
      rbox.innerHTML = recent.slice(0, 6).map((r, i) => `<button class="chip" data-i="${i}">${esc(r.name.split(",")[0])}</button>`).join("");
      rbox.querySelectorAll(".chip").forEach((c) => c.addEventListener("click", () => {
        this._root.getElementById("dest").value = recent[c.dataset.i].name;
      }));
    }
    const vkey = JSON.stringify(ent.attributes.fahrzeuge || {});
    if (vkey !== this._vkey) {
      this._vkey = vkey;
      this._renderVehicles();
    }
  }

  async _call(service, data = {}) {
    try {
      return await this._hass.callService("leaf_vlinker", service, data);
    } catch (e) {
      this._setMsg(`<span class="err">${esc(e.message || e)}</span>`);
      throw e;
    }
  }

  _setMsg(html) {
    this._root.getElementById("msg").innerHTML = html;
  }

  async _plan() {
    const $ = (id) => this._root.getElementById(id);
    const dest = $("dest").value.trim();
    if (!dest) {
      this._setMsg(`<span class="err">Bitte ein Ziel eingeben.</span>`);
      return;
    }
    const data = { vehicle: this._vehicle, destination: dest };
    const txt = (id, key) => { const v = $(id).value.trim(); if (v) data[key] = v; };
    const n = (id, key) => { const v = $(id).value; if (v !== "") data[key] = Number(v); };
    txt("start", "start"); txt("via", "via"); txt("dep", "departure"); txt("prefer", "prefer_operators"); txt("exclude", "exclude_operators");
    n("soc", "start_soc"); n("arr", "arrival_soc"); n("cmin", "charger_min_soc"); n("cmax", "max_charge_soc"); n("cruise", "cruise_speed");
    n("payload", "payload_kg"); n("minkw", "min_charger_power"); n("factor", "consumption_factor"); n("speedf", "speed_factor"); n("penalty", "stop_penalty_min");
    if ($("nomw").checked) data.avoid_motorways = true;
    if ($("notoll").checked) data.avoid_tolls = true;
    if ($("noferry").checked) data.avoid_ferries = true;
    $("plan").disabled = true;
    this._setMsg(`<span class="spin"></span> Plane Route, suche Ladesäulen, hole Höhen und Wetter …`);
    try {
      await this._call("route_plan", data);
      this._setMsg("");
      $("more").open = false;
    } catch (e) { /* message shown */ }
    $("plan").disabled = false;
  }

  _renderLive(ent) {
    const box = this._root.getElementById("live");
    const a = ent.attributes;
    const st = ent.state;
    let html = "";
    if (st === "fehler" && a.fehler) html += `<div class="err">${esc(a.fehler)}</div>`;
    if (st === "plant") html += `<div class="msg"><span class="spin"></span> Plane …</div>`;
    const f = a.fahrt;
    if (f && (st === "unterwegs" || st === "laedt")) {
      html += `<div class="live"><h3>${st === "laedt" ? "⚡ Laden an " + esc(f.an_ladesaeule || "") : "🚗 Unterwegs"}</h3><div class="tiles">
        <div class="tile"><b>${hm(f.ankunft)}</b><span>Ankunft (geschätzt)</span></div>
        <div class="tile"><b>${num(f.rest_km)} km</b><span>bis zum Ziel</span></div>
        <div class="tile"><b>${f.soc_jetzt == null ? "–" : num(f.soc_jetzt) + " %"}</b><span>Ladestand jetzt</span></div>
        <div class="tile"><b>${f.soc_ziel == null ? "–" : num(f.soc_ziel) + " %"}</b><span>am Ziel</span></div>
        ${f.naechster_stopp ? `<div class="tile"><b>${num(f.km_naechster_stopp)} km</b><span>bis ${esc(f.naechster_stopp)}</span></div>
        <div class="tile"><b>${f.soc_naechster_stopp == null ? "–" : num(f.soc_naechster_stopp) + " %"}</b><span>Ankunft dort</span></div>` : ""}
        ${st === "laedt" && f.soc_noetig_zum_weiterfahren ? `<div class="tile"><b>${num(f.soc_noetig_zum_weiterfahren)} %</b><span>nötig zum Weiterfahren</span></div>` : ""}
        <div class="tile"><b>${num(f.verbrauch_ggue_planung)} %</b><span>Verbrauch ggü. Plan</span></div>
        </div><div class="msg" style="opacity:.7">Abweichung von der Route ${num(f.abweichung_km, 1)} km · aktualisiert ${hm(f.aktualisiert)}</div></div>`;
    }
    box.innerHTML = html;
    // buttons depend on state
    const btns = this._root.querySelector(".btns");
    const running = st === "unterwegs" || st === "laedt";
    const p = a.plan;
    const extra = [];
    if (p && !running) extra.push(`<button class="btn go" id="b_start">Fahrt starten</button>`);
    if (running) extra.push(`<button class="btn" id="b_replan">Neu planen</button>`, `<button class="btn stop" id="b_stop">Fahrt beenden</button>`);
    if (p) extra.push(`<a class="btn" href="${esc(p.apple_maps)}" target="_blank" rel="noopener">Apple Karten</a>`);
    const dep = p && new Date(p.abfahrt);
    if (p && !running && dep && dep - new Date() > 30 * 60000) extra.push(`<button class="btn" id="b_home">Bis Abfahrt zu Hause laden</button>`);
    btns.innerHTML = `<button class="btn pri" id="plan">Route planen</button>` + extra.join("");
    const $ = (id) => this._root.getElementById(id);
    $("plan").addEventListener("click", () => this._plan());
    if ($("b_start")) $("b_start").addEventListener("click", () => this._call("route_start"));
    if ($("b_stop")) $("b_stop").addEventListener("click", () => this._call("route_stop"));
    if ($("b_replan")) $("b_replan").addEventListener("click", () => this._call("route_replan"));
    if ($("b_home")) $("b_home").addEventListener("click", async () => {
      try {
        await this._call("route_home_charge");
        this._setMsg("Ladeplan in evcc gesetzt.");
      } catch (e) { /* shown */ }
    });
    if (this._map && f) this._moveCar(ent);
  }

  _renderPlan(p) {
    const box = this._root.getElementById("result");
    if (!p) {
      box.innerHTML = "";
      return;
    }
    const w = p.wetter || {};
    const adv = p.laden_vor_abfahrt || {};
    let advice = "";
    if (adv.direkt_moeglich && p.stopps.length) advice = `Mit ${num(adv.soc_fuer_direkt)} % bei Abfahrt ginge es ohne Ladestopp.`;
    else if (adv.stopps_bei_100 != null && adv.stopps_bei_100 < p.stopps.length) advice = `Mit 100 % bei Abfahrt: ${adv.stopps_bei_100} Stopp(s), ${adv.minuten_gespart_bei_100} min schneller.`;
    else if (adv.minuten_gespart_bei_100 > 5) advice = `Mit 100 % bei Abfahrt ${adv.minuten_gespart_bei_100} min schneller.`;
    const stops = p.stopps.map((s) => this._stopHtml(s, p)).join("");
    box.innerHTML = `
      ${p.grund ? `<div class="warn">Neu geplant: ${esc(p.grund)}</div>` : ""}
      ${(p.warnungen || []).map((x) => `<div class="warn">${esc(x)}</div>`).join("")}
      <div class="endpoint">🏁 <b>${esc(p.start.name)}</b> → ${p.zwischenziele.map((v) => esc(v.name) + " → ").join("")}<b>${esc(p.ziel.name)}</b> · ${esc(p.fahrzeug_name)}</div>
      <div class="tiles">
        <div class="tile"><b>${dayhm(p.ankunft)}</b><span>Ankunft</span></div>
        <div class="tile"><b>${num(p.soc_ziel)} %</b><span>Ladestand am Ziel</span></div>
        <div class="tile"><b>${num(p.km)} km</b><span>Strecke</span></div>
        <div class="tile"><b>${dur(p.gesamt_min)}</b><span>gesamt</span></div>
        <div class="tile"><b>${dur(p.fahrzeit_min)}</b><span>Fahrzeit</span></div>
        <div class="tile"><b>${p.stopps.length ? dur(p.ladezeit_min) : "–"}</b><span>${p.stopps.length} Ladestopp${p.stopps.length === 1 ? "" : "s"}</span></div>
        <div class="tile"><b>${num(p.verbrauch_kwh_100km, 1)}</b><span>kWh/100 km</span></div>
        <div class="tile"><b>${num(p.kosten_eur, 2)} €</b><span>Laden unterwegs</span></div>
        <div class="tile"><b>${num(w.temp_min)}…${num(w.temp_max)} °C</b><span>${w.regen ? "Regen · " : ""}Wind ${num(w.gegenwind_max_ms)} m/s</span></div>
      </div>
      ${advice ? `<div class="msg">💡 ${esc(advice)}</div>` : ""}
      <div id="map"></div>
      <div id="chart"></div>
      <div class="msg">Abfahrt ${dayhm(p.abfahrt)} mit ${num(p.soc_start)} %${p.fahrzeug === "leaf" ? " (BMS)" : ""} · Akku ${num(p.kapazitaet_kwh, 1)} kWh · Verbrauchsfaktor ${num(p.einstellungen.verbrauchsfaktor)} %</div>
      ${stops || `<div class="msg">✅ Kein Ladestopp nötig.</div>`}
      <div class="msg" style="opacity:.6">Daten: OpenStreetMap (Route), OCPDB/Bundesnetzagentur bzw. OpenStreetMap (Ladesäulen, Belegung wo gemeldet), Open-Meteo (Höhe, Wetter). Ladezeiten sind Schätzungen.</div>`;
    this._chart(p);
    this._drawMap(p);
  }

  _stopHtml(s, p) {
    const alt = (s.alternativen || []).map((a) => `<div>↪ <a href="${esc(a.apple_maps)}" target="_blank" rel="noopener">${esc(a.name)}</a> · km ${num(a.km)} · ${a.leistung_kw ? a.leistung_kw + " kW" : "kW ?"} · Ankunft ≈ ${num(a.soc_ankunft)} %</div>`).join("");
    return `<div class="stop">
      <div class="t"><span class="n">${s.nr}</span><div><span class="name">${esc(s.name)}</span>
        ${s.temperatur_begrenzt ? `<span class="tag">${s.akku_temp_abfahrt >= 35 ? "warm, gedrosselt" : "kalt, langsamer"}</span>` : ""}
        ${s.nur_kunden ? `<span class="tag">nur Kunden</span>` : ""}
        ${s.live ? `<span class="tag" style="background:${s.live.frei ? "rgba(67,160,71,.3)" : "rgba(244,67,54,.3)"}">jetzt ${s.live.frei}/${s.live.gesamt} frei</span>` : ""}</div></div>
      <div class="meta">km ${num(s.km)} (+${num(s.km_seit_vorher)}) · an ${hm(s.ankunft)} · ab ${hm(s.abfahrt)} · ${s.leistung_kw ? s.leistung_kw + " kW" : "Leistung unbekannt"} · ${s.anschluesse}× ${esc(p.stecker)}</div>
      <div class="meta"><b>${num(s.soc_ankunft)} % → ${num(s.soc_abfahrt)} %</b> in ${s.lade_min} min (${num(s.lade_kwh, 1)} kWh, Ø ${s.mittel_kw} kW, ≈ ${num(s.kosten_eur, 2)} €) · Akku ${num(s.akku_temp_ankunft)} → ${num(s.akku_temp_abfahrt)} °C</div>
      <div class="bar"><i style="left:${Math.max(0, s.soc_ankunft)}%;width:${Math.max(1, s.soc_abfahrt - s.soc_ankunft)}%"></i></div>
      <div class="meta"><a href="${esc(s.apple_maps)}" target="_blank" rel="noopener">In Apple Karten öffnen</a>${s.oeffnungszeiten ? " · " + esc(s.oeffnungszeiten) : ""}</div>
      ${alt ? `<details class="alt"><summary>Ausweich-Säulen</summary>${alt}</details>` : ""}
    </div>`;
  }

  _chart(p) {
    const el = this._root.getElementById("chart");
    const pts = p.soc_verlauf || [];
    if (pts.length < 2) { el.innerHTML = ""; return; }
    const W = 600, H = 170, L = 30, R = 8, T = 10, B = 20;
    const km = p.km || pts[pts.length - 1][0];
    const x = (s) => L + (s / km) * (W - L - R);
    const y = (v) => T + (1 - Math.max(0, Math.min(100, v)) / 100) * (H - T - B);
    const line = [[0, p.soc_start], ...pts].map((q, i) => `${i ? "L" : "M"}${x(q[0]).toFixed(1)},${y(q[1]).toFixed(1)}`).join("");
    const elev = p.hoehe || [];
    let area = "";
    if (elev.length > 1) {
      const hs = elev.map((e) => e[1]);
      const lo = Math.min(...hs), hi = Math.max(...hs), span = Math.max(50, hi - lo);
      const ye = (h) => H - B - ((h - lo) / span) * (H - T - B) * 0.45;
      area = `<path d="M${x(0)},${H - B} ${elev.map((e) => `L${x(e[0]).toFixed(1)},${ye(e[1]).toFixed(1)}`).join("")} L${x(km)},${H - B} Z" fill="currentColor" opacity=".08"/>`
        + `<text x="${W - R}" y="${H - B - 4}" text-anchor="end" opacity=".5">Höhe ${Math.round(lo)}–${Math.round(hi)} m</text>`;
    }
    const minc = p.einstellungen.min_soc_lader;
    const grid = [0, 25, 50, 75, 100].map((v) => `<line x1="${L}" x2="${W - R}" y1="${y(v)}" y2="${y(v)}" stroke="currentColor" opacity=".1"/><text x="${L - 4}" y="${y(v) + 3}" text-anchor="end">${v}</text>`).join("");
    const kmticks = [];
    const step = km > 400 ? 100 : km > 150 ? 50 : km > 60 ? 20 : 10;
    for (let s = 0; s <= km; s += step) kmticks.push(`<text x="${x(s)}" y="${H - 6}" text-anchor="middle">${s}</text>`);
    const stops = p.stopps.map((s) => `<line x1="${x(s.km)}" x2="${x(s.km)}" y1="${T}" y2="${H - B}" stroke="var(--rp-blue)" stroke-dasharray="3 3" opacity=".6"/><text x="${x(s.km)}" y="${T + 8}" text-anchor="middle" font-weight="bold">${s.nr}</text>`).join("");
    el.innerHTML = `<svg viewBox="0 0 ${W} ${H}" width="100%" style="color:var(--primary-text-color)">
      ${area}${grid}${kmticks.join("")}
      <line x1="${L}" x2="${W - R}" y1="${y(minc)}" y2="${y(minc)}" stroke="var(--rp-red)" stroke-dasharray="4 3" opacity=".7"/>
      ${stops}
      <path d="${line}" fill="none" stroke="var(--rp-blue)" stroke-width="2.5"/>
      <text x="${L + 2}" y="${T + 8}" opacity=".6">Ladestand %</text>
    </svg>`;
  }

  async _drawMap(p) {
    const el = this._root.getElementById("map");
    if (!el) return;
    let L;
    try { L = await loadLeaflet(); } catch (e) { el.innerHTML = `<div class="err">Karte konnte nicht geladen werden.</div>`; return; }
    if (this._map) { this._map.remove(); this._map = null; this._car = null; }
    const map = L.map(el, { zoomControl: true, attributionControl: true });
    this._map = map;
    L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", { maxZoom: 18, attribution: "© OpenStreetMap" }).addTo(map);
    const line = L.polyline(p.geometrie, { color: "#2196F3", weight: 5, opacity: .85 }).addTo(map);
    (p.ladesaeulen_karte || []).forEach((c) => L.circleMarker([c.lat, c.lon], { radius: 4, color: "#888", weight: 1, fillOpacity: .5 }).bindPopup(`${esc(c.name)}<br>${c.kw ? c.kw + " kW" : "kW ?"}`).addTo(map));
    const icon = (txt, color) => L.divIcon({ className: "", html: `<div style="background:${color};color:#fff;border-radius:50%;width:26px;height:26px;display:flex;align-items:center;justify-content:center;font-weight:bold;border:2px solid #fff;box-shadow:0 1px 4px rgba(0,0,0,.4)">${txt}</div>`, iconSize: [26, 26], iconAnchor: [13, 13] });
    L.marker([p.start.lat, p.start.lon], { icon: icon("A", "#43A047") }).bindPopup(esc(p.start.name)).addTo(map);
    L.marker([p.ziel.lat, p.ziel.lon], { icon: icon("Z", "#E53935") }).bindPopup(esc(p.ziel.name)).addTo(map);
    p.stopps.forEach((s) => L.marker([s.lat, s.lon], { icon: icon(s.nr, "#2196F3") }).bindPopup(`<b>${esc(s.name)}</b><br>${num(s.soc_ankunft)} → ${num(s.soc_abfahrt)} % · ${s.lade_min} min`).addTo(map));
    map.fitBounds(line.getBounds(), { padding: [20, 20] });
    setTimeout(() => map.invalidateSize(), 200);
    const ent = this._entity();
    if (ent && ent.attributes.fahrt) this._moveCar(ent);
  }

  _moveCar(ent) {
    const h = this._hass;
    const p = ent.attributes.plan;
    if (!p || !window.L || !this._map) return;
    const ids = p.fahrzeug === "leaf" ? ["device_tracker.thomas_iphone_pro_max", "device_tracker.leaf_standort"] : ["device_tracker.lsjwh4098pn196435_vehicle_position"];
    const st = ids.map((i) => h.states[i]).find((s) => s && s.attributes.latitude != null);
    if (!st) return;
    const ll = [st.attributes.latitude, st.attributes.longitude];
    if (!this._car) {
      this._car = window.L.circleMarker(ll, { radius: 8, color: "#fff", weight: 3, fillColor: "#2196F3", fillOpacity: 1 }).addTo(this._map);
    } else this._car.setLatLng(ll);
  }
}

customElements.define("routenplaner-card", RoutenplanerCard);
window.customCards = window.customCards || [];
window.customCards.push({ type: "routenplaner-card", name: "Routenplaner", description: "Route mit Ladeplanung für Leaf und MG4" });
console.info(`%c ROUTENPLANER-CARD %c ${RP_VERSION} `, "background:#2196F3;color:#fff", "");
