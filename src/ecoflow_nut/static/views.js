/**
 * The four views. Each exports `needs` (which endpoints the scheduler should
 * poll while it is showing), plus mount/unmount so its timers and listeners die
 * on navigation.
 */

import {
  api, applyTheme, autoStore, el, els, escapeHtml, fmtMinutes, fmtMoney,
  fmtRuntime, getRefresh, getTheme, getToken, setRefresh, settingsStore,
  stateStore, toast,
} from "./core.js";
import { createChart, formatBucket } from "./chart.js";

const MINUTE = 60 * 1000;

/** History and Energy share one window, so switching tabs keeps your place. */
const sharedWindow = {
  since: Date.now() - 24 * 60 * MINUTE,
  until: Date.now(),
  live: true,
  presetMinutes: 1440,
};

// ---------------------------------------------------------------------- //
// Dashboard
// ---------------------------------------------------------------------- //

/** Power into (+) or out of (-) the battery, and where the figure came from.
 *
 * The BMS reports the pack's own volts and amps, and that product is the
 * answer whenever it is there. Inputs-minus-outputs is a poor substitute: on
 * an E2000 taking solar it claimed +112 W while the pack was actually drawing
 * about 46 W, the difference being conversion loss the ports cannot see.
 *
 * Zero from this source is a real zero -- an idle pack -- so it is trusted as
 * one. That is not true of every field the BMS sends: input_watts and
 * output_watts are dead on this firmware, which is why the driver reads volts
 * and amps instead and leaves battery_watts null when it cannot.
 */
function batteryFlow(s) {
  if (s.battery_watts != null) return { watts: s.battery_watts, measured: true };
  const inferred = netFlow(s);
  return inferred == null ? null : { watts: inferred, measured: false };
}

/** Inputs minus outputs, in watts. Positive means the battery is gaining. */
function netFlow(s) {
  const parts = [
    s.ac_input_watts, s.solar_input_watts,
    s.ac_output_watts, s.dc_output_watts, s.usb_output_watts, s.usbc_output_watts,
  ];
  if (parts.every(v => v == null)) return null;
  const supply = (s.ac_input_watts ?? 0) + (s.solar_input_watts ?? 0);
  const draw = (s.ac_output_watts ?? 0) + (s.dc_output_watts ?? 0)
    + (s.usb_output_watts ?? 0) + (s.usbc_output_watts ?? 0);
  return supply - draw;
}

/** Which way the battery is going, and how long it has -- with a source.
 *
 * Direction cannot come from ups.status: OL means the mains are present, not
 * that anything is charging. A station covering its load from solar reports OL
 * while the battery falls, and reading the charge estimate there gave a dash
 * next to a device that was plainly telling us six hours of discharge.
 *
 * The device's own estimate wins when it has one -- it knows its chemistry and
 * temperature -- and our SoC-and-load figure, the one NUT publishes, stands in
 * when it does not.
 */
function timeLeft(s) {
  const flow = batteryFlow(s)?.watts ?? 0;
  const charging = flow > 0;
  const device = charging ? s.remain_charge_minutes : s.remain_discharge_minutes;
  const other = charging ? s.remain_discharge_minutes : s.remain_charge_minutes;

  if (device != null) return { charging, text: fmtMinutes(device), source: "device" };
  // The device gave an estimate for the other direction only: honour that
  // rather than the flow, since a real number beats an inferred direction.
  if (other != null) {
    return { charging: !charging, text: fmtMinutes(other), source: "device" };
  }
  const ours = fmtRuntime(s.runtime_seconds);
  if (charging || ours === "idle") return { charging, text: "–", source: null };
  return { charging: false, text: ours, source: "estimate" };
}

/** Controls need both a configured token on the bridge and one in this browser. */
export function applyControlLock() {
  const s = stateStore.get() || {};
  const controlEnabled = s.control_enabled === true;
  // getToken(), not localStorage: a token entered without "remember" lives only
  // in memory, and reading storage directly would leave the UI locked.
  const hasToken = !!getToken();
  const locked = !controlEnabled || !hasToken;
  for (const b of els("[data-out], #sbPress")) b.disabled = locked;
  const saveBtn = el("#saveSettings");
  if (saveBtn) saveBtn.disabled = locked;
  const note = el("#controlNote");
  if (note) {
    note.textContent = !controlEnabled
      ? "Commandes désactivées (aucun auth_token configuré sur le pont)."
      : !hasToken ? "Saisissez le jeton de contrôle (icône 🔑) pour activer les commandes." : "";
  }
  const locked_note = el("#settingsLocked");
  if (locked_note) {
    locked_note.textContent = locked
      ? "Settings are read-only until you enter the control token."
      : "";
  }
}

// ---------------------------------------------------------------------- //
// Dashboard (v2, en français)
// ---------------------------------------------------------------------- //

const DEFAULT_THRESHOLDS = {
  low_battery_percent: 25, trigger_soc_percent: 10,
  recover_soc_percent: 30, restore_on_recovery: false,
};
const FR = new Intl.NumberFormat("fr-FR", { maximumFractionDigits: 1 });
const watts = w => (w == null ? "–" : `${Math.round(w)} W`);

/** « 12 min », « 4 h 15 », « 2 j » : une durée lisible en français. */
function frDuration(minutes) {
  if (minutes == null || !isFinite(minutes) || minutes < 0) return "–";
  const m = Math.round(minutes);
  if (m < 60) return `${m} min`;
  if (m < 48 * 60) {
    const h = Math.floor(m / 60), r = m % 60;
    return r ? `${h} h ${String(r).padStart(2, "0")}` : `${h} h`;
  }
  return `${Math.round(m / 1440)} j`;
}

const dashState = { s: null, forecast: null, events: [], openServer: null };

/** Ce que la batterie fait, en un mot : secteur, batterie ou batterie faible. */
/**
 * Tuile solaire : la récolte du jour (kWh et part solaire de l'énergie entrée)
 * quand le pont garde un historique, sinon la puissance du moment.
 */
function solarTile(solar, producing) {
  const t = dashState.today;
  if (t && t.solar_reported) {
    const share = t.solar_share == null ? null : Math.round(t.solar_share * 100);
    return ["Solaire aujourd'hui", FR.format(Math.round((t.solar_kwh ?? 0) * 10) / 10), "kWh",
      (share == null ? "" : `${share} % solaire · ${100 - share} % réseau`) +
        (solar > 0 ? ` · ${Math.round(solar)} W maintenant` : ""), "sun", share];
  }
  return ["Solaire", String(Math.round(solar)), "W", solar > 0 ? producing : "pas de production", "sun"];
}

function heroModel(s) {
  const th = { ...DEFAULT_THRESHOLDS, ...(s.thresholds || {}) };
  const soc = s.soc_percent;
  const status = String(s.status || "");
  const onBattery = status.split(" ").includes("OB");
  const low = status.split(" ").includes("LB") || (onBattery && soc != null && soc <= th.low_battery_percent);
  const solar = s.solar_input_watts ?? 0;
  const servers = s.servers || [];
  const online = servers.filter(x => x.connected).length;
  const flow = batteryFlow(s)?.watts ?? null;
  let dischargeMin = s.remain_discharge_minutes;
  if (dischargeMin == null && s.runtime_seconds > 0) dischargeMin = s.runtime_seconds / 60;
  const runtimeStop = th.shutdown_runtime_seconds ? th.shutdown_runtime_seconds / 60 : null;
  let toLow = dischargeMin != null && soc ? dischargeMin * Math.max(0, soc - th.low_battery_percent) / soc : null;
  // Arrêt sur l'autonomie : il a lieu quand il reste runtimeStop minutes, ou au
  // plancher en %, selon ce qui arrive en premier.
  if (runtimeStop != null && dischargeMin != null) {
    const byRuntime = Math.max(0, dischargeMin - runtimeStop);
    toLow = toLow == null ? byRuntime : Math.min(toLow, byRuntime);
  }
  const stopWhen = runtimeStop != null ? `quand il restera ${frDuration(runtimeStop)} d'autonomie` : `à ${th.low_battery_percent} %`;
  const toCut = dischargeMin != null && soc ? dischargeMin * Math.max(0, soc - th.trigger_soc_percent) / soc : null;
  const total = servers.length;
  if (soc == null) return { key: "idle", th, title: "En attente des premières mesures", text: "", tiles: [], online, total };

  if (low) {
    return {
      key: "cr", th, online, total,
      title: "Batterie faible",
      text: `La batterie est à ${Math.round(soc)} %. Sous ${th.low_battery_percent} % les serveurs s'éteignent proprement` +
        `, et la sortie AC est coupée à ${th.trigger_soc_percent} %.`,
      tiles: [
        ["Serveurs en ligne", String(online), total ? `/ ${total}` : "", total ? "encore connectés à NUT" : "aucun serveur déclaré"],
        ["Sortie", String(Math.round(s.output_watts ?? s.ac_output_watts ?? 0)), "W", "ce que la batterie fournit"],
        solarTile(solar, "aide à tenir"),
        [`Avant ${th.trigger_soc_percent} %`, frDuration(toCut), "", "avant la coupure de l'AC"],
      ],
    };
  }
  if (onBattery) {
    return {
      key: "wa", th, online, total,
      title: solar > 0 ? "Sur batterie et solaire" : "Sur batterie",
      text: toLow != null
        ? `Coupure secteur. Au rythme actuel, les serveurs s'éteindront dans environ ${frDuration(toLow)}, ${stopWhen}.`
        : `Coupure secteur. Les serveurs s'éteindront ${stopWhen}.`,
      tiles: [
        ["Avant l'arrêt", frDuration(toLow), "", `arrêt des serveurs ${stopWhen}`],
        ["Sortie", String(Math.round(s.output_watts ?? s.ac_output_watts ?? 0)), "W", "ce que la batterie fournit"],
        solarTile(solar, "réduit la décharge"),
        ["Batterie", flow == null ? "–" : `${flow < 0 ? "−" : "+"}${Math.abs(Math.round(flow))}`, "W", flow != null && flow < 0 ? "se vide" : "se charge"],
      ],
    };
  }
  const charging = (flow ?? 0) > 8;
  const full = soc >= 99;
  return {
    key: "ok", th, online, total,
    title: total ? "Sur secteur, tout est protégé" : "Sur secteur",
    text: full
      ? "La batterie est pleine." + (dischargeMin != null ? ` Si le courant coupe, elle tient environ ${frDuration(dischargeMin)}.` : "")
      : charging && s.remain_charge_minutes != null
        ? `La batterie sera pleine dans ${frDuration(s.remain_charge_minutes)}.`
        : "Le secteur alimente la sortie.",
    tiles: [
      full ? ["Batterie", "Pleine", "", `${Math.round(soc)} %`]
        : charging ? ["Recharge", frDuration(s.remain_charge_minutes), "", "avant 100 %"]
        : ["Batterie", "Stable", "", "ni charge ni décharge"],
      ["Sortie", String(Math.round(s.output_watts ?? s.ac_output_watts ?? 0)), "W", total ? `${total} serveur${total > 1 ? "s" : ""} + le pont` : "branché sur la batterie"],
      solarTile(solar, "en production"),
      ["Sur batterie", frDuration(dischargeMin), "", "si coupure maintenant"],
    ],
  };
}

function renderHero(s, m) {
  const hero = el("#hero");
  hero.dataset.state = m.key;
  const soc = s.soc_percent;
  const pct = soc == null ? 0 : Math.max(0, Math.min(100, soc));
  el("#heroLevel").style.height = `${pct}%`;
  el("#heroSoc").textContent = soc == null ? "–" : String(Math.round(soc));
  el("#heroTitle").textContent = m.title;
  el("#heroText").textContent = m.text;
  el("#heroCap").textContent = `${s.device_model || "EcoFlow"} · charge`;
  for (const [id, v, label] of [["#tickLow", m.th.low_battery_percent, "arrêt"], ["#tickCut", m.th.trigger_soc_percent, "AC"]]) {
    const t = el(id);
    t.style.bottom = `${v}%`;
    t.textContent = String(v);
    t.dataset.v = String(v);
    t.title = `${label} à ${v} %`;
  }
}

function renderTiles(m) {
  el("#tiles").innerHTML = m.tiles.map(([k, v, u, d, cls, share]) =>
    `<div class="tile${cls ? " " + cls : ""}"><span class="cap">${escapeHtml(k)}</span>` +
    `<div><div class="v">${escapeHtml(v)}${u ? `<small>${escapeHtml(u)}</small>` : ""}</div>` +
    (share != null ? `<div class="mix" role="img" aria-label="${share} % solaire"><i style="width:${share}%"></i></div>` : "") +
    `<div class="d">${escapeHtml(d)}</div></div></div>`).join("");
}

function row(name, value, tag, color) {
  return `<div class="row" style="--c:${color}"><span class="dt"></span>` +
    `<span class="nm">${escapeHtml(name)}</span><span class="vl">${escapeHtml(value)}</span>` +
    `<span class="tg">${escapeHtml(tag)}</span></div>`;
}

function renderNow(s, m) {
  const solar = s.solar_input_watts ?? 0;
  const grid = s.ac_input_watts ?? 0;
  const flow = batteryFlow(s)?.watts ?? null;
  const usbW = (s.usb_output_watts ?? 0) + (s.usbc_output_watts ?? 0);
  const servers = m.total ? `Serveurs (${m.online} en ligne)` : "Sortie AC";
  const acOff = s.ac_output_on === false;
  el("#nowRows").innerHTML =
    `<div class="sub first">Entrées</div>` +
    row("Solaire", watts(solar), solar > 0 ? "produit" : "nuit", solar > 0 ? "var(--sun)" : "var(--text-dim)") +
    row("Réseau", watts(grid), grid > 0 ? "branché" : "coupé", grid > 0 ? "var(--c-acin)" : "var(--crit)") +
    row("Batterie", flow == null ? "–" : watts(Math.abs(flow)),
      flow == null ? "" : flow > 8 ? "se charge" : flow < -8 ? "se vide" : "stable",
      flow != null && flow < -8 ? "var(--warn)" : "var(--signal)") +
    `<div class="sub">Sorties</div>` +
    row(servers, watts(s.ac_output_watts), acOff ? "coupée" : "en ligne", acOff ? "var(--crit)" : "var(--signal)") +
    row("Pont (USB)", watts(usbW),
      s.usb_output_on === false ? "coupée" : s.usb_output_on == null ? "inconnu" : "en ligne",
      s.usb_output_on === false ? "var(--crit)" : s.usb_output_on == null ? "var(--text-dim)" : "var(--signal)");
  let text;
  if (solar > 0 && grid <= 0) text = `<b>Le solaire</b> fournit ${watts(solar)}` +
    (flow != null && flow < -8 ? `, la batterie complète avec ${watts(-flow)}.` : ".");
  else if (grid > 0) text = "<b>Le réseau</b> alimente la sortie" + (flow != null && flow > 8 ? " et recharge la batterie." : ".");
  else text = "<b>La batterie</b> alimente seule la sortie.";
  el("#nowText").innerHTML = text;
}

function renderServers(s) {
  const servers = s.servers || [];
  const all = s.unknown_clients || [];
  // upsmon du pont lui-même : ce n'est pas un serveur protégé, juste le Pi.
  const isLocal = ip => ip === "::1" || ip === "127.0.0.1" || ip === "localhost";
  const local = all.filter(isLocal);
  const unknown = all.filter(ip => !isLocal(ip));
  el("#srvEmpty").hidden = servers.length > 0 || unknown.length > 0;
  const stop = (s.thresholds || DEFAULT_THRESHOLDS).low_battery_percent;
  el("#srvList").innerHTML = servers.map((x, i) => `
    <div class="srv" tabindex="0" role="button" data-i="${i}" aria-label="Détail de ${escapeHtml(x.name)}">
      <span class="dt${x.connected ? "" : " off"}"></span>
      <div><div class="n">${escapeHtml(x.name)}</div><div class="ip">${escapeHtml(x.host)}</div></div>
      <span class="st${x.connected ? "" : " off"}">${x.connected ? "En ligne" : "Hors ligne"}</span>
      <span class="chev">›</span></div>`).join("") +
    local.slice(0, 1).map(() => `<div class="srv local"><span class="dt"></span>` +
      `<div><div class="n">Ce pont</div><div class="ip">upsmon local</div></div>` +
      `<span class="st">Surveille</span><span></span></div>`).join("") +
    unknown.map((ip, i) => `<div class="unk${i === 0 ? " first" : ""}"><span class="dt"></span>Client NUT inconnu : ` +
      `<span class="mono">${escapeHtml(ip)}</span></div>`).join("") +
    (unknown.length ? `<p class="unk-hint">Déclarez ${unknown.length > 1 ? "ces machines" : "cette machine"} dans <code>servers:</code> pour ${unknown.length > 1 ? "leur" : "lui"} donner un nom.</p>` : "");
  dashState.stop = stop;
  if (dashState.openServer != null) renderServerPanel();
}

function renderServerPanel() {
  const s = dashState.s;
  const x = (s?.servers || [])[dashState.openServer];
  const panel = el("#srvPanel");
  if (!x) { closeServerPanel(); return; }
  const th = { ...DEFAULT_THRESHOLDS, ...(s.thresholds || {}) };
  el("#srvPName").textContent = x.name;
  el("#srvPState").textContent = x.connected ? "● Connecté à NUT" : "● Hors ligne";
  el("#srvPState").className = "cap " + (x.connected ? "ok" : "crit");
  const reprise = th.restore_on_recovery
    ? `L'AC est rallumée au retour du secteur (batterie à ${th.recover_soc_percent} %). Le serveur redémarre seul si son BIOS est réglé sur « Restore on AC power loss ».`
    : "À configurer (restore_on_recovery est désactivé).";
  el("#srvPDl").innerHTML =
    `<dt>Adresse</dt><dd class="mono">${escapeHtml(x.host)}</dd>` +
    `<dt>S'éteint à</dt><dd>${th.low_battery_percent} %, avec les autres serveurs</dd>` +
    `<dt>Reprise</dt><dd>${escapeHtml(reprise)}</dd>`;
  panel.classList.add("open");
  panel.setAttribute("aria-hidden", "false");
}

function closeServerPanel() {
  dashState.openServer = null;
  const panel = el("#srvPanel");
  panel.classList.remove("open");
  panel.setAttribute("aria-hidden", "true");
}

function renderScale(s, m) {
  const th = m.th;
  const soc = s.soc_percent;
  const pos = (id, v, text, extra) => {
    const n = el(id);
    n.hidden = v == null;
    if (v == null) return;
    n.style.left = `${v}%`;
    n.textContent = text;
    // Près du bord gauche, le libellé part vers la droite au lieu de déborder.
    n.classList.toggle("edge", v < 15);
    // Près du bord droit, il part vers la gauche.
    n.classList.toggle("edge-r", v > 75);
  };
  const same = Math.abs(th.trigger_soc_percent - th.low_battery_percent) < 1;
  pos("#mkCut", same ? null : th.trigger_soc_percent, `${th.trigger_soc_percent} % · AC coupée`);
  pos("#mkLow", th.low_battery_percent,
    th.shutdown_runtime_seconds ? `${th.low_battery_percent} % · plancher` :
      same ? `${th.low_battery_percent} % · arrêt + AC coupée` : `${th.low_battery_percent} % · arrêt serveurs`);
  pos("#mkBack", th.restore_on_recovery ? th.recover_soc_percent : null, `${th.recover_soc_percent} % · reprise`);
  el("#scaleFill").style.width = `${soc ?? 0}%`;
  const now = el("#scaleNow");
  now.hidden = soc == null;
  now.style.left = `${soc ?? 0}%`;
  const autoCut = s.thresholds?.auto_shutdown_enabled !== false;
  const items = [
    [th.low_battery_percent, 0, th.shutdown_runtime_seconds
      ? `Plancher : les serveurs s'éteignent au plus tard ici.`
      : "Les serveurs s'éteignent proprement, ensemble."],
    [th.trigger_soc_percent, 1, autoCut
      ? (th.min_load_watts != null ? "Filet de sécurité : le pont coupe la sortie AC." : "Le pont coupe la sortie AC pour protéger la batterie.")
      : "Coupure de l'AC par le pont : désactivée dans les réglages."],
  ];
  if (th.restore_on_recovery) items.push([th.recover_soc_percent, 2, "Retour du secteur : AC rallumée, les serveurs redémarrent."]);
  // Du plus haut au plus bas : l'ordre dans lequel la batterie les franchit en se vidant.
  items.sort((a, b) => b[0] - a[0] || a[1] - b[1]);
  const rules = [];
  if (th.shutdown_runtime_seconds) rules.push(`<div><b>${escapeHtml(frDuration(th.shutdown_runtime_seconds / 60))}</b>Les serveurs s'éteignent proprement, ensemble, quand il reste cette autonomie.</div>`);
  if (autoCut && th.min_load_watts != null) rules.push(`<div><b>&lt; ${th.min_load_watts} W</b>Serveurs éteints : le pont coupe la sortie AC.</div>`);
  el("#scaleLegend").innerHTML = rules.join("") + items.map(([v, , t]) => `<div><b>${v} %</b>${t}</div>`).join("");
}

/** Une sortie : l'interrupteur reflète l'état réellement rapporté par la batterie. */
function setSwitch(id, on, text) {
  const sw = el(id);
  sw.setAttribute("aria-checked", String(on === true));
  sw.classList.toggle("unknown", on == null);
  const label = el(id.replace("#sw", "#st"));
  if (label) label.textContent = text;
}

function renderOutputs(s, m) {
  const ac = s.ac_output_watts;
  setSwitch("#swAc", s.ac_output_on,
    s.ac_output_on === false ? "Coupée" :
      m.total ? `Alimente ${m.online} serveur${m.online > 1 ? "s" : ""} · ${watts(ac)}` : `En service · ${watts(ac)}`);
  const usbW = (s.usb_output_watts ?? 0) + (s.usbc_output_watts ?? 0);
  setSwitch("#swUsb", s.usb_output_on,
    s.usb_output_on === false ? "Coupée" : s.usb_output_on == null
      ? `État inconnu · ${watts(usbW)}` : `Alimente le pont · ${watts(usbW)}`);
  const dc = s.dc_output_watts;
  setSwitch("#swDc", s.dc_output_on,
    s.dc_output_on === false ? "Coupée" : dc > 0 ? `En service · ${watts(dc)}` : "Rien de branché");

  el("#eveCtl").hidden = s.eve_enabled !== true;
  if (s.eve_enabled === true) {
    const on = s.eve_on;
    const node = el("#stEve");
    const kind = on === true ? "on" : on === false ? "off" : "unknown";
    node.className = "pstat " + (on === true ? "on" : "");
    node.innerHTML = `<span class="led ${kind}"></span>${on === true ? "ON" : on === false ? "OFF" : "?"}`;
  }
  el("#sbCtl").hidden = s.switchbot_enabled !== true;
}

function renderStorm(s) {
  const w = s.weather;
  const banner = el("#stormBanner");
  const active = w?.storm_active === true;
  banner.hidden = !active;
  if (active) {
    const why = (w.reasons || []).join(" · ");
    banner.textContent = "Mode intempéries : la batterie est chargée à " +
      `${w.target_max_charge_percent ?? 100} % pour tenir une coupure.` + (why ? ` (${why})` : "");
  }
}

function renderState(s) {
  if (!s) return;
  dashState.s = s;
  if (s.device_model) {
    const heading = el("#deviceModel");
    if (heading && heading.textContent !== s.device_model) {
      heading.textContent = s.device_model;
      document.title = `${s.device_model} · Pont`;
    }
  }
  const m = heroModel(s);
  renderHero(s, m);
  renderTiles(m);
  renderNow(s, m);
  renderServers(s);
  renderScale(s, m);
  renderOutputs(s, m);
  renderStorm(s);
  renderForecastText();
  applyControlLock();
  // Le journal change quand le statut change : on le recharge à ce moment.
  if (dashState.lastStatus !== undefined && dashState.lastStatus !== s.status) loadLog(true);
  dashState.lastStatus = s.status;
}

// -- Récolte solaire du jour (rechargée au plus toutes les 5 min) ----------- //

const TODAY_EVERY_MS = 5 * MINUTE;

async function loadToday(force = false) {
  const now = Date.now();
  if (!force && dashState.todayAt && now - dashState.todayAt < TODAY_EVERY_MS) return;
  dashState.todayAt = now;
  const midnight = new Date();
  midnight.setHours(0, 0, 0, 0);
  try {
    const d = await api("api/energy?" + new URLSearchParams({
      since: Math.floor(midnight.getTime() / 1000),
      until: Math.ceil(now / 1000),
    }));
    dashState.today = d && d.enabled !== false ? d : null;
  } catch {
    return;
  }
  if (dashState.s) renderState(dashState.s);
}

// -- Prévision solaire (rechargée au plus toutes les 30 min) --------------- //

const FORECAST_EVERY_MS = 30 * MINUTE;
const LOG_EVERY_MS = 30 * 1000;
const DAY_NAMES = ["Aujourd'hui", "Demain", "Après-demain"];

async function loadForecast(force = false) {
  const now = Date.now();
  if (!force && dashState.forecastAt && now - dashState.forecastAt < FORECAST_EVERY_MS) return;
  dashState.forecastAt = now;
  try {
    dashState.forecast = await api("api/solar_forecast");
    el("#forecastCard").hidden = false;
    el("#fcOff").hidden = true;
  } catch (err) {
    // 404 : météo désactivée dans la config. La carte reste, avec la marche à suivre,
    // pour qu'on sache que la prévision existe et comment l'allumer.
    if (err.status === 404) {
      dashState.forecast = null;
      el("#forecastCard").hidden = false;
      el("#fcOff").hidden = false;
      for (const id of ["#fcDays", "#fcHours", "#fcText"]) el(id).innerHTML = "";
      el("#fcText").hidden = true;
      return;
    }
    if (!dashState.forecast) el("#forecastCard").hidden = true;
    return;
  }
  renderForecast();
}

const svgIcon = d => `<svg class="ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" aria-hidden="true">${d}</svg>`;
const ICON = {
  sun: svgIcon('<circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M2 12h2M20 12h2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4"/>'),
  moon: svgIcon('<path d="M20 14.5A8 8 0 0 1 9.5 4a8 8 0 1 0 10.5 10.5z"/>'),
};
// Haut de la piste des points dans une colonne : icône 18 + écart 4 + valeur ~16 + écart 4.
const TRACE_TOP = 42;

function renderForecast() {
  const f = dashState.forecast;
  if (!f) return;
  const days = (f.days || []).slice(0, 3);
  el("#fcDays").innerHTML = days.map((d, i) => {
    const value = d.pv_kwh != null ? `${FR.format(d.pv_kwh)}<small> kWh</small>`
      : d.sun_hours != null ? `${FR.format(d.sun_hours)}<small> h de soleil</small>` : "–";
    const note = d.pv_kwh != null && d.sun_hours != null ? `${FR.format(d.sun_hours)} h de soleil` : "";
    return `<div class="day"><span class="cap">${DAY_NAMES[i] ?? escapeHtml(d.date)}</span>` +
      `<div class="v">${value}</div><span class="d">${escapeHtml(note)}</span></div>`;
  }).join("");

  const hours = (f.hours || []).filter(h => h.pv_w != null);
  const hrs = el("#fcHours");
  hrs.hidden = hours.length === 0;
  const peak = Math.max(1, ...hours.map(h => h.pv_w));
  const cells = [];
  let night = 0;
  const pts = [];
  let x = 0;
  const flush = () => {
    if (!night) return;
    cells.push(`<div class="h night">${ICON.moon}<span class="w">—</span><span class="track"></span><span class="t">nuit</span></div>`);
    x += 52; night = 0;
  };
  for (const h of hours) {
    if (h.pv_w <= 0) { night++; continue; }
    flush();
    const d = new Date(h.t * 1000);
    const label = `${d.getHours()} h`;
    const first = d.getHours() <= 8 || cells.length === 0;
    const icon = ICON.sun;
    cells.push(`<div class="h${first ? " dv" : ""}">${icon}<span class="w">${Math.round(h.pv_w)}</span>` +
      `<span class="track"></span><span class="t">${label}</span></div>`);
    pts.push([x + 21, h.pv_w]);
    x += 42;
  }
  flush();
  const y = w => (44 - (w / peak) * 40).toFixed(1);
  const trace = pts.length ? `<svg class="trace" style="top:${TRACE_TOP}px" width="${x}" height="48" viewBox="0 0 ${x} 48">` +
    `<polyline fill="none" stroke="var(--text-dim)" stroke-width="1" stroke-dasharray="2 3" points="${pts.map(([a, w]) => `${a},${y(w)}`).join(" ")}"/>` +
    pts.map(([a, w]) => `<circle cx="${a}" cy="${y(w)}" r="3" fill="var(--sun)"/>`).join("") + `</svg>` : "";
  hrs.innerHTML = `<div class="hrs-in" title="Production estimée, en watts">${cells.join("")}${trace}</div>`;
  renderForecastText();
}

function renderForecastText() {
  const f = dashState.forecast, s = dashState.s;
  const node = el("#fcText");
  if (!f || !node) return;
  const tomorrow = (f.days || [])[1];
  const onBattery = String(s?.status || "").split(" ").includes("OB");
  if (!tomorrow || (tomorrow.pv_kwh == null && tomorrow.sun_hours == null)) { node.hidden = true; return; }
  node.hidden = false;
  const amount = tomorrow.pv_kwh != null
    ? `environ ${FR.format(tomorrow.pv_kwh)} kWh` : `${FR.format(tomorrow.sun_hours)} h de soleil`;
  node.innerHTML = `<b>Demain : ${escapeHtml(amount)}.</b> ` + (onBattery
    ? "Sans retour du secteur, le soleil aidera à recharger la batterie."
    : "Le soleil rechargera la batterie en partie, sans solliciter le secteur.") +
    chargeCapText(s?.weather);
}

// Pourquoi la charge max est à ce niveau : panneau branché ou non, alerte.
function chargeCapText(w) {
  if (!w || w.enabled !== true || w.storm_active === true) return "";
  const cap = w.target_max_charge_percent;
  if (cap == null) return "";
  const why = w.solar_present === true ? "Panneau branché" : w.solar_present === false ? "Pas de panneau" : null;
  return why ? ` <span style="color:var(--text-dim)">${why} · charge max ${cap} %.</span>` : "";
}

// -- Journal des événements ------------------------------------------------- //

async function loadLog(force = false) {
  const now = Date.now();
  if (!force && dashState.logAt && now - dashState.logAt < LOG_EVERY_MS) return;
  dashState.logAt = now;
  try {
    dashState.events = (await api("api/log?limit=8")).events || [];
  } catch (err) {
    if (err.status === 404) dashState.events = [];
    else return;
  }
  renderLog();
}

function renderLog() {
  const events = dashState.events;
  el("#evEmpty").hidden = events.length > 0;
  const today = new Date().toDateString();
  el("#evList").innerHTML = events.map(e => {
    const d = new Date(e.ts * 1000);
    const when = d.toDateString() === today
      ? d.toLocaleTimeString("fr-FR", { hour: "2-digit", minute: "2-digit" })
      : d.toLocaleDateString("fr-FR", { day: "numeric", month: "short" });
    return `<div class="ev"><time>${escapeHtml(when)}</time><em>${escapeHtml(e.kind)}</em>` +
      `<span>${escapeHtml(e.text)}</span></div>`;
  }).join("");
}

// -- Coupures confirmées ----------------------------------------------------- //

/** Dialogue de confirmation : liste ce qui va perdre le courant, case à cocher obligatoire. */
function askCut(output) {
  const s = dashState.s || {};
  const dialog = el("#cutDialog");
  let title, lead, items, ack, confirm;
  if (output === "ac") {
    const online = (s.servers || []).filter(x => x.connected).map(x => x.name);
    title = "Couper la sortie AC ?";
    lead = online.length
      ? "Ces serveurs perdent le courant immédiatement, sans arrêt propre :"
      : "Tout ce qui est branché sur la sortie AC perd le courant immédiatement.";
    items = online;
    ack = "J'ai compris, ils vont s'éteindre brutalement";
    confirm = "Couper l'AC";
  } else {
    title = "Couper la sortie USB ?";
    lead = "Si le pont est alimenté par cette sortie USB, il s'arrête avec elle :";
    items = ["Le pont (cette page et NUT s'arrêtent)"];
    ack = "J'ai compris, le pont va s'arrêter";
    confirm = "Couper l'USB";
  }
  el("#cutTitle").textContent = title;
  el("#cutLead").textContent = lead;
  el("#cutList").innerHTML = items.map(n => `<li>${escapeHtml(n)}</li>`).join("");
  el("#cutAckText").textContent = ack;
  el("#cutOk").textContent = confirm;
  el("#cutAck").checked = false;
  el("#cutOk").disabled = true;
  dialog.dataset.output = output;
  if (dialog.showModal) dialog.showModal(); else dialog.setAttribute("open", "");
}

function onSwitchClick(e) {
  const sw = e.target.closest("[data-sw]");
  if (!sw || sw.disabled) return;
  const output = sw.dataset.out;
  const isOn = sw.getAttribute("aria-checked") === "true";
  if (!isOn) { control(output, true); return; }
  if (output === "ac" || output === "usb") askCut(output);
  else control(output, false);
}

async function control(output, enabled) {
  try {
    const d = await api("api/control", { method: "POST", body: { output, enabled } });
    toast(d.message || "ok", "ok");
  } catch (err) {
    toast(err.reason || err.message, "error");
  }
}

export const dashboard = {
  needs: ["state"],
  mount() {
    this._offState = stateStore.subscribe(renderState);
    const on = (target, type, fn) => { target.addEventListener(type, fn); (this._off ||= []).push(() => target.removeEventListener(type, fn)); };
    on(el("#swAc").closest(".card"), "click", onSwitchClick);
    on(el("#cutAck"), "change", e => { el("#cutOk").disabled = !e.target.checked; });
    on(el("#cutDialog"), "close", () => {
      const d = el("#cutDialog");
      if (d.returnValue === "ok" && el("#cutAck").checked) control(d.dataset.output, false);
      d.returnValue = "";
    });
    const openFrom = e => {
      const r = e.target.closest(".srv");
      if (!r) return;
      if (e.type === "keydown" && e.key !== "Enter" && e.key !== " ") return;
      e.preventDefault();
      dashState.openServer = Number(r.dataset.i);
      renderServerPanel();
    };
    on(el("#srvList"), "click", openFrom);
    on(el("#srvList"), "keydown", openFrom);
    on(el("#srvPanelClose"), "click", closeServerPanel);
    // La prévision (30 min) et le journal (30 s) se rechargent à part, sans
    // nouveau polling rapide : l'état, lui, arrive par SSE.
    loadForecast(true);
    loadLog(true);
    loadToday(true);
    this._timer = setInterval(() => {
      if (document.hidden) return;
      loadLog();
      loadForecast();
      loadToday();
    }, LOG_EVERY_MS);
  },
  unmount() {
    this._offState?.();
    clearInterval(this._timer);
    for (const off of this._off || []) off();
    this._off = [];
    dashState.lastStatus = undefined;
    closeServerPanel();
  },
};

// ---------------------------------------------------------------------- //
// History
// ---------------------------------------------------------------------- //

const SERIES = [
  { key: "soc_percent", label: "SoC", unit: "%", color: "--c-soc", axis: "pct" },
  { key: "ac_output_watts", label: "AC out", unit: "W", color: "--c-acout", axis: "w" },
  { key: "ac_input_watts", label: "AC in", unit: "W", color: "--c-acin", axis: "w" },
  { key: "solar_input_watts", label: "Solar", unit: "W", color: "--c-solar", axis: "w" },
  { key: "usb_output_watts", label: "USB", unit: "W", color: "--c-usb", axis: "w" },
  { key: "input_watts", label: "Input", unit: "W", color: "--c-in", axis: "w" },
  { key: "output_watts", label: "Output", unit: "W", color: "--c-out", axis: "w" },
];
const HIDDEN_KEY = "ecoflow_hidden_series";
const DEFAULT_HIDDEN = ["usb_output_watts", "input_watts", "output_watts"];

function loadHidden() {
  try {
    return new Set(JSON.parse(localStorage.getItem(HIDDEN_KEY)) ?? DEFAULT_HIDDEN);
  } catch { return new Set(DEFAULT_HIDDEN); }
}
const saveHidden = set => localStorage.setItem(HIDDEN_KEY, JSON.stringify([...set]));

export const history = {
  needs: ["state"],
  chart: null,
  generation: 0,

  mount() {
    const canvas = el("#chart");
    this.chart = createChart(canvas, { series: SERIES });
    const hidden = loadHidden();
    for (const key of hidden) this.chart.setVisible(key, false);
    this.renderLegend(hidden);

    this.chart.setWindow(sharedWindow.since, sharedWindow.until,
      { live: sharedWindow.live, silent: true });
    this.chart.on("windowchange", w => {
      sharedWindow.since = w.since;
      sharedWindow.until = w.until;
      sharedWindow.live = w.live;
      this.syncLiveButton();
      this.fetch();
    });

    this._onRange = e => {
      const btn = e.target.closest("[data-min]");
      if (!btn) return;
      for (const b of els(".range button")) b.classList.toggle("active", b === btn);
      sharedWindow.presetMinutes = Number(btn.dataset.min);
      const now = Date.now();
      this.chart.setWindow(now - sharedWindow.presetMinutes * MINUTE, now,
        { live: true, immediate: true });
    };
    el(".range").addEventListener("click", this._onRange);

    this._onLive = () => {
      const now = Date.now();
      const span = sharedWindow.until - sharedWindow.since;
      this.chart.setWindow(now - span, now, { live: true, immediate: true });
    };
    el("#chartLive").addEventListener("click", this._onLive);

    this._onReset = () => {
      const now = Date.now();
      this.chart.setWindow(now - sharedWindow.presetMinutes * MINUTE, now,
        { live: true, immediate: true });
    };
    el("#chartReset").addEventListener("click", this._onReset);

    this._offState = stateStore.subscribe(s => this.onTick(s), { immediate: false });
    this.syncLiveButton();
    this.fetch();
  },

  renderLegend(hidden) {
    const host = el("#chartLegend");
    host.innerHTML = SERIES.map(s => `
      <button type="button" class="legend-chip${hidden.has(s.key) ? " off" : ""}"
              data-series="${s.key}" aria-pressed="${!hidden.has(s.key)}">
        <i style="background:var(${s.color})"></i>${s.label}
      </button>`).join("");
    this._onLegend = e => {
      const btn = e.target.closest("[data-series]");
      if (!btn) return;
      const key = btn.dataset.series;
      const next = !this.chart.isVisible(key);
      this.chart.setVisible(key, next);
      btn.classList.toggle("off", !next);
      btn.setAttribute("aria-pressed", String(next));
      const set = loadHidden();
      if (next) set.delete(key); else set.add(key);
      saveHidden(set);
    };
    host.addEventListener("click", this._onLegend);
  },

  syncLiveButton() {
    el("#chartLive")?.classList.toggle("active", sharedWindow.live);
  },

  /**
   * In live mode each state tick slides the window forward to "now". The data
   * is only re-queried once a new bucket can have filled: a 7-day chart has
   * ~25-minute buckets, so re-reading it every 5 s cost the Pi a full history
   * scan for a picture that could not have changed.
   */
  onTick() {
    if (!sharedWindow.live || !this.chart) return;
    const span = sharedWindow.until - sharedWindow.since;
    const now = Date.now();
    sharedWindow.since = now - span;
    sharedWindow.until = now;
    this.chart.setWindow(now - span, now, { live: true, silent: true });
    if (now - (this.lastFetchAt || 0) >= (this.bucketMs || 0)) this.fetch();
  },

  async fetch() {
    const s = stateStore.get();
    if (s && s.history_enabled === false) {
      el("#historyNote").textContent =
        "History logging is off. Enable sqlite: or postgres: in the bridge's " +
        "config to record and chart telemetry.";
      return;
    }
    // Ask for roughly one bucket per 3 px, so zooming in genuinely raises the
    // resolution instead of stretching the same buckets.
    const width = el("#chart")?.clientWidth || 600;
    const maxPoints = Math.min(1000, Math.max(60, Math.round(width / 3)));
    const gen = ++this.generation;
    this.lastFetchAt = Date.now();
    try {
      const d = await api("api/history?" + new URLSearchParams({
        since: Math.floor(sharedWindow.since / 1000),
        until: Math.ceil(sharedWindow.until / 1000),
        max_points: maxPoints,
      }));
      if (gen !== this.generation || !this.chart) return;   // a newer request won
      this.bucketMs = (d.bucket_seconds || 0) * 1000;
      this.chart.setData(d.points || [], { bucketSeconds: d.bucket_seconds });
      const bucket = formatBucket(d.bucket_seconds);
      el("#historyNote").textContent = d.points?.length
        ? `${d.points.length} points · ${bucket} average`
        : "No samples in this window.";
    } catch (err) {
      if (gen === this.generation) {
        el("#historyNote").textContent = `History unavailable: ${err.reason || err.message}`;
      }
    }
  },

  unmount() {
    el(".range")?.removeEventListener("click", this._onRange);
    el("#chartLive")?.removeEventListener("click", this._onLive);
    el("#chartReset")?.removeEventListener("click", this._onReset);
    el("#chartLegend")?.removeEventListener("click", this._onLegend);
    this._offState?.();
    this.chart?.destroy();
    this.chart = null;
  },
};

// ---------------------------------------------------------------------- //
// Energy
// ---------------------------------------------------------------------- //

/**
 * The two labels for one split, so they always describe the same thing.
 *
 * Rounding each share on its own prints "51%" beside "50%" often enough to
 * notice, so one is rounded and the other is its complement. A contribution
 * too small to round to a whole percent is still a contribution: it reads
 * "<1%", never a flat "0%" that says it never happened.
 */
function shareLabels(solar) {
  const pct = Math.round(solar * 100);
  if (solar > 0 && pct === 0) return ["<1%", ">99%"];
  if (solar < 1 && pct === 100) return [">99%", "<1%"];
  return [`${pct}%`, `${100 - pct}%`];
}

/**
 * The solar/grid split of everything that came in, as one stacked bar.
 *
 * Segment widths carry the ratio; the figures beside them carry it again in
 * words, so nothing here depends on telling two colours apart -- and the
 * numbers are all present as text for a screen reader without a table.
 */
function renderMix(d) {
  const solar = d.solar_share;
  const grid = d.grid_share;
  const known = solar != null && grid != null;
  const [solarLabel, gridLabel] = known ? shareLabels(solar) : ["–", "–"];

  const bar = el("#mixBar");
  const solarSeg = el("#mixSolar");
  const gridSeg = el("#mixGrid");

  // Widths come from the raw shares, not the rounded label: an hour of weak
  // winter sun rounds to 0% but is not nothing, and a bar that drops it while
  // the label beside it says "<1%" contradicts itself. min-width in the CSS
  // keeps that sliver visible. Only a true zero is hidden -- a zero-width flex
  // child still shows the 2px gap, which reads as a colour that contributed.
  solarSeg.hidden = !known || solar <= 0;
  gridSeg.hidden = !known || grid <= 0;
  solarSeg.style.flexGrow = known ? solar * 100 : 0;
  gridSeg.style.flexGrow = known ? grid * 100 : 0;
  bar.classList.toggle("unknown", !known);

  el("#mixSolarPct").textContent = solarLabel;
  el("#mixGridPct").textContent = gridLabel;
  el("#mixSolarKwh").textContent = `${(d.solar_kwh ?? 0).toFixed(2)} kWh`;
  el("#mixGridKwh").textContent = `${(d.grid_kwh ?? 0).toFixed(2)} kWh`;

  bar.setAttribute("aria-label", known
    ? `Energy in: ${solarLabel} solar, ${gridLabel} grid, ` +
      `${(d.input_kwh ?? 0).toFixed(2)} kWh total.`
    : "Energy mix unavailable.");

  el("#mixNote").textContent = !known && d.solar_reported === false
    ? "This model does not report solar input, so the split is unknown — a " +
      "station with no PV sensor is not the same as one harvesting nothing."
    : !known
      ? "Nothing came in over this window."
      : `${(d.input_kwh ?? 0).toFixed(2)} kWh in. What came in, not what ` +
        `powered the load — the battery sits in between.`;
}

export const energy = {
  needs: ["state"],

  mount() { this.refresh(); this._timer = setInterval(() => this.refresh(), 60000); },
  unmount() { clearInterval(this._timer); },

  async refresh() {
    const s = stateStore.get();
    if (s && s.history_enabled === false) {
      el("#energyNote").textContent =
        "History logging is off, so there is nothing to cost. Enable sqlite: or " +
        "postgres: in the bridge's config.";
      return;
    }
    try {
      const d = await api("api/energy?" + new URLSearchParams({
        since: Math.floor(sharedWindow.since / 1000),
        until: Math.ceil(sharedWindow.until / 1000),
      }));
      const cur = d.currency || "€";
      const span = Math.round((sharedWindow.until - sharedWindow.since) / MINUTE);
      el("#energyRange").textContent = `· ${fmtMinutes(span)} window`;
      el("#eKwh").textContent = (d.grid_kwh ?? 0).toFixed(2);
      el("#eCost").textContent = d.pricing_enabled ? fmtMoney(d.total_cost, cur) : "—";
      el("#eHc").innerHTML = `${(d.hc_kwh ?? 0).toFixed(2)} kWh` +
        (d.pricing_enabled ? ` · <b>${fmtMoney(d.hc_cost, cur)}</b>` : "");
      el("#eHp").innerHTML = `${(d.hp_kwh ?? 0).toFixed(2)} kWh` +
        (d.pricing_enabled ? ` · <b>${fmtMoney(d.hp_cost, cur)}</b>` : "");
      el("#eAvg").textContent =
        `${Math.round(d.avg_grid_watts ?? 0)} / ${Math.round(d.peak_grid_watts ?? 0)} W`;
      el("#eProj").innerHTML = d.pricing_enabled
        ? `${fmtMoney(d.cost_per_day, cur)}/day · <b>${fmtMoney(d.cost_per_month, cur)}/mo</b>`
        : "—";
      el("#eSolarKwh").textContent = (d.solar_kwh ?? 0).toFixed(2);
      renderMix(d);
      el("#eLoadCost").textContent =
        d.pricing_enabled ? fmtMoney(d.load_cost, cur) : "—";
      el("#eSolarSaving").textContent =
        d.pricing_enabled ? fmtMoney(d.solar_savings, cur) : "—";
      // A negative net saving is real and worth showing rather than clamping:
      // it means the window bought more than it delivered, which is what
      // charging the battery from the grid looks like.
      const net = d.net_saving ?? 0;
      el("#eNetSaving").textContent = d.pricing_enabled
        ? (net < 0 ? `−${fmtMoney(-net, cur)}` : fmtMoney(net, cur)) : "—";

      el("#energyNote").textContent = d.pricing_enabled
        ? `Grid draw priced by HC window ${d.hc_window}. ` +
          `Load delivered: ${(d.load_kwh ?? 0).toFixed(2)} kWh. ` +
          `Over a window shorter than a full charge cycle these figures are ` +
          `skewed by the battery's own level moving; they settle over days.`
        : `Enable pricing in Settings to see cost. ` +
          `Load delivered: ${(d.load_kwh ?? 0).toFixed(2)} kWh.`;
    } catch (err) {
      el("#energyNote").textContent = `Energy unavailable: ${err.reason || err.message}`;
    }
  },
};

// ---------------------------------------------------------------------- //
// Settings
// ---------------------------------------------------------------------- //

const TIME_RE = /^([01]?\d|2[0-3]):[0-5]\d$/;
// Field types where an empty box means "off" rather than an invalid number.
const NULLABLE = new Set(["float_or_null", "int_or_null"]);
const fieldId = key => "set_" + key.replace(/[^a-z0-9]/gi, "_");
const isPercent = f => f.type === "int" && f.min === 0 && f.max === 100;

/**
 * Mirrors settings_store._coerce so the user gets an answer as they type. The
 * server stays authoritative; this only removes the round-trip.
 */
function validate(field, value) {
  if (field.type === "bool") return null;
  if (field.type === "str") return null;
  if (field.type === "time") {
    return TIME_RE.test(value ?? "") ? null : "expected HH:MM (00:00-23:59)";
  }
  if (NULLABLE.has(field.type) && (value === null || value === "")) return null;
  if (value === "" || value === null || Number.isNaN(Number(value))) {
    return "expected a number";
  }
  const num = Number(value);
  if (field.min != null && num < field.min) return `must be >= ${field.min}`;
  if (field.max != null && num > field.max) return `must be <= ${field.max}`;
  return null;
}

export const settings = {
  needs: ["state"],
  saved: {},
  draft: {},
  fields: [],

  async mount() {
    this._onSearch = () => this.applyFilter();
    el("#settingsSearch").addEventListener("input", this._onSearch);
    this._onSave = () => this.save();
    el("#saveSettings").addEventListener("click", this._onSave);
    this._onRevert = () => this.revert();
    el("#revertSettings").addEventListener("click", this._onRevert);

    el("#prefTheme").value = getTheme();
    this._onTheme = e => applyTheme(e.target.value);
    el("#prefTheme").addEventListener("change", this._onTheme);

    el("#prefRefresh").value = getRefresh();
    this._onRefresh = e => {
      setRefresh(e.target.value);
      toast("Refresh rate updated", "ok");
    };
    el("#prefRefresh").addEventListener("change", this._onRefresh);

    await this.load();
    applyControlLock();
  },

  unmount() {
    el("#settingsSearch")?.removeEventListener("input", this._onSearch);
    el("#saveSettings")?.removeEventListener("click", this._onSave);
    el("#revertSettings")?.removeEventListener("click", this._onRevert);
    el("#prefTheme")?.removeEventListener("change", this._onTheme);
    el("#prefRefresh")?.removeEventListener("change", this._onRefresh);
    el("#saveBar").hidden = true;
  },

  isDirty() {
    return Object.keys(this.draft).some(k => !Object.is(this.draft[k], this.saved[k]));
  },

  /** The router calls this before leaving, so edits are never silently lost. */
  canLeave() {
    if (!this.isDirty()) return true;
    return confirm("You have unsaved settings. Leave and discard them?");
  },

  async load() {
    try {
      const d = await api("api/settings");
      this.fields = d.fields || [];
      this.saved = { ...d.values };
      this.draft = { ...d.values };
      settingsStore.set(d);
      this.render();
    } catch (err) {
      el("#settingsGroups").innerHTML =
        `<div class="card muted">Settings unavailable: ${escapeHtml(err.reason || err.message)}</div>`;
    }
  },

  render() {
    const groups = new Map();
    for (const f of this.fields) {
      if (!groups.has(f.group)) groups.set(f.group, []);
      groups.get(f.group).push(f);
    }
    el("#settingsGroups").innerHTML = [...groups].map(([group, fields]) => `
      <details class="card group" data-group="${escapeHtml(group)}" open>
        <summary><span>${escapeHtml(group)}</span><span class="badge" hidden></span></summary>
        ${fields.map(f => this.fieldRow(f)).join("")}
      </details>`).join("");

    this._onInput = e => this.onInput(e);
    el("#settingsGroups").addEventListener("input", this._onInput);
    el("#settingsGroups").addEventListener("change", this._onInput);
    this.updateDirty();
  },

  fieldRow(f) {
    const id = fieldId(f.key);
    const value = this.draft[f.key];
    const help = f.help ? `<span class="help">${escapeHtml(f.help)}</span>` : "";
    let input;
    if (f.type === "bool") {
      input = `<label class="switch"><input type="checkbox" id="${id}" data-key="${f.key}"
        ${value ? "checked" : ""}><span></span></label>`;
    } else if (f.type === "time") {
      input = `<input type="time" id="${id}" data-key="${f.key}" value="${escapeHtml(value ?? "")}">`;
    } else if (f.type === "str") {
      input = `<input type="text" id="${id}" data-key="${f.key}" value="${escapeHtml(value ?? "")}">`;
    } else if (isPercent(f)) {
      input = `<span class="slider-combo">
        <input type="range" min="0" max="100" step="1" value="${value ?? 0}"
               data-slider-for="${f.key}" aria-label="${escapeHtml(f.label)} slider">
        <input type="number" id="${id}" data-key="${f.key}" data-type="${f.type}"
               min="0" max="100" step="1" value="${value ?? ""}"></span>`;
    } else {
      const attrs = [
        f.step != null ? `step="${f.step}"` : "",
        f.min != null ? `min="${f.min}"` : "",
        f.max != null ? `max="${f.max}"` : "",
      ].join(" ");
      const placeholder = NULLABLE.has(f.type) ? ' placeholder="off"' : "";
      input = `<input type="number" id="${id}" data-key="${f.key}" data-type="${f.type}"
        ${attrs}${placeholder} value="${value ?? ""}">`;
    }
    return `<div class="frow" data-row="${f.key}"
      data-search="${escapeHtml((f.label + " " + f.key + " " + (f.help || "")).toLowerCase())}">
      <label for="${id}">${escapeHtml(f.label)}${help}</label>
      ${input}
      <span class="field-error" hidden></span>
    </div>`;
  },

  onInput(e) {
    const slider = e.target.dataset.sliderFor;
    if (slider) {
      const number = el(`[data-key="${slider}"]`);
      number.value = e.target.value;
      this.setValue(slider, Number(e.target.value));
      return;
    }
    const key = e.target.dataset.key;
    if (!key) return;
    const field = this.fields.find(f => f.key === key);
    let value;
    if (e.target.type === "checkbox") value = e.target.checked;
    else if (e.target.type === "number") {
      value = e.target.value === ""
        ? (NULLABLE.has(field.type) ? null : "")
        : Number(e.target.value);
    } else value = e.target.value;
    if (isPercent(field)) {
      const range = el(`[data-slider-for="${key}"]`);
      if (range) range.value = e.target.value;
    }
    this.setValue(key, value);
  },

  setValue(key, value) {
    this.draft[key] = value;
    const field = this.fields.find(f => f.key === key);
    const row = el(`[data-row="${key}"]`);
    const error = row?.querySelector(".field-error");
    let message = validate(field, value);
    // Cross-field rule from settings_store.apply_updates, surfaced where it bites.
    if (!message && key === "auto_shutdown.recover_soc_percent") {
      const trigger = this.draft["auto_shutdown.trigger_soc_percent"];
      if (trigger != null && Number(value) < Number(trigger)) {
        message = `must be >= trigger SoC (${trigger}%)`;
      }
    }
    if (error) {
      error.textContent = message || "";
      error.hidden = !message;
    }
    row?.classList.toggle("invalid", !!message);
    row?.querySelector("input")?.setAttribute("aria-invalid", String(!!message));
    this.updateDirty();
  },

  hasErrors() { return els("#settingsGroups .frow.invalid").length > 0; },

  updateDirty() {
    const changed = Object.keys(this.draft)
      .filter(k => !Object.is(this.draft[k], this.saved[k]));
    for (const row of els("#settingsGroups .frow")) {
      row.classList.toggle("dirty", changed.includes(row.dataset.row));
    }
    for (const group of els("#settingsGroups .group")) {
      const n = [...group.querySelectorAll(".frow")]
        .filter(r => changed.includes(r.dataset.row)).length;
      const badge = group.querySelector(".badge");
      badge.hidden = n === 0;
      badge.textContent = n;
    }
    const bar = el("#saveBar");
    bar.hidden = changed.length === 0;
    el("#saveBarText").textContent =
      `${changed.length} unsaved change${changed.length === 1 ? "" : "s"}`;
    el("#saveSettings").disabled = this.hasErrors() || !getToken();
  },

  revert() {
    this.draft = { ...this.saved };
    this.render();
  },

  async save() {
    const updates = {};
    for (const key of Object.keys(this.draft)) {
      if (!Object.is(this.draft[key], this.saved[key])) updates[key] = this.draft[key];
    }
    if (!Object.keys(updates).length) return;
    try {
      const d = await api("api/settings", { method: "POST", body: { updates } });
      // Adopt the server's coerced values rather than our own drafts, so e.g. an
      // int field that was typed as 10.6 shows the 10 that was actually stored.
      this.saved = { ...this.saved, ...(d.values || updates) };
      this.draft = { ...this.saved };
      this.render();
      toast(`Saved ${(d.changed || []).length} change(s)`, "ok");
    } catch (err) {
      // Server errors read "<key>: <message>"; pin them to the field they name.
      const reason = err.reason || err.message;
      const [maybeKey, ...rest] = reason.split(": ");
      const row = el(`[data-row="${maybeKey}"]`);
      if (row && rest.length) {
        const error = row.querySelector(".field-error");
        error.textContent = rest.join(": ");
        error.hidden = false;
        row.classList.add("invalid");
      }
      toast(reason, "error");
    }
  },

  applyFilter() {
    const query = el("#settingsSearch").value.trim().toLowerCase();
    let matches = 0;
    for (const group of els("#settingsGroups .group")) {
      let visible = 0;
      for (const row of group.querySelectorAll(".frow")) {
        const hit = !query || row.dataset.search.includes(query);
        row.hidden = !hit;
        if (hit) visible++;
      }
      group.hidden = visible === 0;
      if (query && visible) group.open = true;
      matches += visible;
    }
    el("#settingsCount").textContent = query
      ? `${matches} setting${matches === 1 ? "" : "s"} match`
      : "";
  },
};

/** Auto-shutdown's dashboard toggle writes the same key the settings page does. */
export async function setAutoShutdown(enabled) {
  try {
    await api("api/settings", {
      method: "POST",
      body: { updates: { "auto_shutdown.enabled": enabled } },
    });
    toast(`Auto-shutdown ${enabled ? "enabled" : "disabled"}`, "ok");
    return true;
  } catch (err) {
    toast(err.reason || err.message, "error");
    return false;
  }
}

export { control, sharedWindow };
