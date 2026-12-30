/* Dashboard: lädt /api/compare und zeichnet Kennzahlen + Diagramme (Chart.js, lokal eingebunden). */
const $ = (s) => document.querySelector(s);
const nf = (d) => new Intl.NumberFormat("de-DE", { minimumFractionDigits: d, maximumFractionDigits: d });
const eur0 = (v) => new Intl.NumberFormat("de-DE", { style: "currency", currency: "EUR", maximumFractionDigits: 0 }).format(v);
const eur2 = (v) => new Intl.NumberFormat("de-DE", { style: "currency", currency: "EUR" }).format(v);
const signed = (v, f) => (v > 0 ? "+" : v < 0 ? "−" : "") + f(Math.abs(v));
const dDE = (iso) => new Date(iso + "T12:00:00").toLocaleDateString("de-DE", { day: "2-digit", month: "2-digit", year: "numeric" });
const dShort = (iso) => new Date(iso + "T12:00:00").toLocaleDateString("de-DE", { day: "2-digit", month: "2-digit" });
const mDE = (k) => new Date(k + "-15T12:00:00").toLocaleDateString("de-DE", { month: "short", year: "numeric" });
const cssv = (n) => getComputedStyle(document.documentElement).getPropertyValue(n).trim();

const SCEN = [
  { id: "octopus", v: "--s1", short: "Octopus", dash: [] },
  { id: "tibber", v: "--s2", short: "Tibber", dash: [] },
  { id: "tibber_ev", v: "--s3", short: "Tibber optimiert", dash: [7, 4] },
  { id: "octopus_ev", v: "--s4", short: "Octopus optimiert", dash: [7, 4] },
];

let charts = [];
let DATA = null;
let SOLAR_MODEL = "autarky";  // Umlagemodell: "autarky" (Autarkiegrad x Verbrauch) oder "surplus" (nur Überschuss-PV an die Heizung)
const solarCats = (m) => (SOLAR_MODEL === "surplus" && m.cats_surplus ? m.cats_surplus : m.cats);
const MODEL_TEXT = {
  autarky: "Autarkiegrad x Verbrauch je Kategorie: jede Kategorie bekommt denselben Solaranteil, Netzkosten zum Ø-Netzpreis des Zeitraums.",
  surplus: "Überschuss-PV: Haus und Auto nutzen die PV zuerst (tageweise gerechnet) und zählen zum jeweiligen Preis des Tarifs, auch den PV-Anteil. Nur der PV-Strom, der sonst exportiert worden wäre, geht an Heizung und Warmwasser, gratis oder mit Einspeisevergütung bewertet. Deren übriger Strom kostet den jeweiligen Preis.",
};

/* ---------- Direkt-Beschriftung am Linienende (Legende bleibt zusätzlich) ---------- */
const endLabels = {
  id: "endLabels",
  afterDatasetsDraw(chart) {
    if (chart.width < 620) return;
    const { ctx, chartArea } = chart;
    const items = [];
    chart.data.datasets.forEach((ds, i) => {
      if (!chart.isDatasetVisible(i)) return;
      const pts = chart.getDatasetMeta(i).data;
      const p = pts[pts.length - 1];
      if (p) items.push({ y: p.y, x: p.x, label: ds.short, color: ds.borderColor });
    });
    items.sort((a, b) => a.y - b.y);
    for (let i = 1; i < items.length; i++) items[i].y = Math.max(items[i].y, items[i - 1].y + 15);
    ctx.save();
    ctx.font = "12px system-ui, sans-serif";
    ctx.textBaseline = "middle";
    items.forEach((it) => {
      ctx.fillStyle = it.color;
      ctx.beginPath();
      ctx.arc(chartArea.right + 10, it.y, 4, 0, 7);
      ctx.fill();
      ctx.fillStyle = cssv("--text-secondary");
      ctx.fillText(it.label, chartArea.right + 19, it.y);
    });
    ctx.restore();
  },
};

/* Senkrechte Linie bei der aktuellen Viertelstunde (idx < 0: keine) */
const nowLine = (idx) => ({
  id: "nowLine",
  beforeDatasetsDraw({ ctx, chartArea, scales }) {
    if (idx < 0) return;
    const x = scales.x.getPixelForValue(idx);
    ctx.save();
    ctx.strokeStyle = cssv("--text-secondary");
    ctx.setLineDash([3, 3]);
    ctx.beginPath();
    ctx.moveTo(x, chartArea.top);
    ctx.lineTo(x, chartArea.bottom);
    ctx.stroke();
    ctx.restore();
  },
});

function baseOptions(extra = {}) {
  const tick = cssv("--text-secondary"), grid = cssv("--grid");
  return {
    responsive: true, maintainAspectRatio: false, animation: false,
    interaction: { mode: "index", intersect: false },
    plugins: { legend: { labels: { color: tick, usePointStyle: true, boxWidth: 8, font: { size: 12 } } }, ...(extra.plugins || {}) },
    scales: {
      x: { ticks: { color: tick, maxRotation: 0, autoSkipPadding: 18 }, grid: { display: false }, border: { color: grid } },
      y: { ticks: { color: tick }, grid: { color: grid }, border: { display: false }, ...(extra.y || {}) },
    },
  };
}

function lineDs(s, data, label) {
  return { label: label || s.short, short: s.short, data, borderColor: cssv(s.v), backgroundColor: cssv(s.v),
    borderWidth: 2, borderDash: s.dash, pointRadius: 0, pointHoverRadius: 4, tension: 0 };
}

function mk(id, cfg, plugins = []) {
  const c = new Chart($(id), { ...cfg, plugins });
  charts.push(c);
  return c;
}

/* ---------- Rendering ---------- */
function render(d) {
  charts.forEach((c) => c.destroy());
  charts = [];
  DATA = d;
  const sc = d.scenarios, ids = SCEN.filter((s) => sc[s.id]);
  const dayMode = !!d.range.from && d.range.from === d.range.to && !!d.intraday;
  document.body.classList.toggle("day-mode", dayMode);
  if (!d.range.from) {
    $("#range-text").textContent = "Noch keine auswertbaren Daten";
    $("#verdict").innerHTML = '<div class="empty">Noch keine Verbrauchs- und Preisdaten vorhanden. Siehe „Datenstand &amp; Jobs“ unten.</div>';
    $("#cards").innerHTML = "";
    return;
  }
  const today = iso(new Date());
  $("#range-text").textContent = dayMode
    ? `${new Date(d.range.from + "T12:00:00").toLocaleDateString("de-DE", { weekday: "long", day: "2-digit", month: "2-digit", year: "numeric" })}${d.range.from === today ? " · bis " + d.intraday[d.intraday.length - 1].t + " Uhr" : ""} · ${nf(1).format(d.kpi.import_kwh)} kWh Netzbezug`
    : `${dDE(d.range.from)} – ${dDE(d.range.to)} · ${nf(0).format(d.range.days_equiv)} Tage · ${nf(0).format(d.kpi.import_kwh)} kWh Netzbezug`;
  if (!$("#from").value) $("#from").placeholder = d.range.from;

  /* Fazit */
  const dl = d.deltas, main = dl.switch || dl.asis;
  const word = (x) => (x.eur < 0 ? '<span class="down">günstiger</span>' : '<span class="up">teurer</span>');
  const line = (x, txt) => `${txt}: <b>${word(x)} um ${eur0(Math.abs(x.eur))}</b>${x.pct != null ? ` (${nf(1).format(Math.abs(x.pct))} %)` : ""}`;
  let html = `<span class="big">Tibber wäre ${word(main)} gewesen: ${signed(main.eur, eur0)} (${signed(main.pct ?? 0, (v) => nf(1).format(v) + " %")})</span>`;
  const what = [d.has_ev && "Auto-Laden in den günstigsten Nachtviertelstunden", d.has_dhw && "Warmwasser in der günstigsten Stunde", d.has_bat && "Batterie-Netzladung bei niedrigen Preisen"].filter(Boolean);
  html += dl.switch
    ? `Verglichen mit deinem Octopus-Tarif – bei Tibber mit ${what.join(" und ")}.`
    : "Verglichen mit deinem Octopus-Tarif, bei gleichem Verbrauch.";
  html += '<span class="more">';
  if (dl.asis) html += line(dl.asis, "Ohne Verhaltensänderung") + " · ";
  if (dl.fair) html += line(dl.fair, "Fairer Vergleich (beide optimiert)") + " · ";
  html = html.replace(/ · $/, "") + "</span>";
  $("#verdict").innerHTML = html;

  /* Karten */
  const base = sc.octopus.total_eur;
  $("#cards").innerHTML = ids.map((s) => {
    const x = sc[s.id], diff = x.total_eur - base;
    const meta = s.id === "octopus" ? "Referenz" : `${signed(diff, eur0)} gegenüber Octopus (Ist)`;
    return `<div class="card"><div class="name"><span class="chip ${s.dash.length ? "dash" : ""}" style="background-color:${cssv(s.v)};color:${cssv("--surface-1")}"></span>${x.label}</div>
      <div class="val">${eur0(x.total_eur)}</div>
      <div class="meta">Ø ${nf(1).format(x.avg_ct_per_kwh)} ct/kWh · ${meta}</div></div>`;
  }).join("");

  /* Kumuliert */
  const fee = d.fee_per_day;
  $("#cum-title").textContent = dayMode ? "Kosten im Tagesverlauf" : "Kumulierte Kosten";
  $("#cum-hint").textContent = dayMode
    ? "Kumuliert je Viertelstunde, inklusive anteiliger Grundgebühr. Gestrichelt: optimiert (Auto, Warmwasser und Batterie in die günstigsten Zeiten verschoben)." + (d.range.from === iso(new Date()) ? " Der laufende Tag ist unvollständig: die optimierten Szenarien können nur in schon vergangene Viertelstunden verschieben und sind daher erst am Tagesende aussagekräftig." : "")
    : "Inklusive anteiliger Grundgebühren (falls konfiguriert). Gestrichelt: optimiert (Auto-Laden, Warmwasser und Batterie in die günstigsten Zeiten verschoben).";
  if (dayMode) {
    const it = d.intraday;
    mk("#c-cum", { type: "line", data: { labels: it.map((r) => r.t), datasets: ids.map((s) => lineDs(s, it.map((r) => r.cum[s.id]))) },
      options: { ...baseOptions({ y: { title: { display: true, text: "€ kumuliert", color: cssv("--text-secondary") } } }),
        layout: { padding: { right: window.innerWidth < 620 ? 4 : 190 } },
        scales: { ...baseOptions().scales, y: { ...baseOptions().scales.y, title: { display: true, text: "€ kumuliert", color: cssv("--text-secondary") } },
          x: { ...baseOptions().scales.x, ticks: { color: cssv("--text-secondary"), maxRotation: 0, callback: (v, i) => (i % 8 === 0 ? it[i].t : "") } } },
        plugins: { legend: { labels: { color: cssv("--text-secondary"), usePointStyle: true, boxWidth: 8 } },
          tooltip: { callbacks: { label: (c) => `${c.dataset.label}: ${eur2(c.parsed.y)}` } } } } }, [endLabels]);
  } else {
    const cum = {};
    ids.forEach((s) => {
      let acc = 0;
      cum[s.id] = d.daily.map((r) => (acc += r[s.id] + (s.id.startsWith("octopus") ? fee.octopus : fee.tibber) * r.days));
    });
    mk("#c-cum", { type: "line", data: { labels: d.daily.map((r) => dShort(r.key)), datasets: ids.map((s) => lineDs(s, cum[s.id])) },
      options: { ...baseOptions({ y: { title: { display: true, text: "€ kumuliert", color: cssv("--text-secondary") } } }),
        layout: { padding: { right: window.innerWidth < 620 ? 4 : 190 } },
        plugins: { legend: { labels: { color: cssv("--text-secondary"), usePointStyle: true, boxWidth: 8 } },
          tooltip: { callbacks: { label: (c) => `${c.dataset.label}: ${eur0(c.parsed.y)}` } } } } }, [endLabels]);
  }

  /* Preisprofil */
  const p = dayMode
    ? d.day_prices.map((r) => ({ t: r.t, octopus: r.octopus_ct, tibber_avg: r.tibber_ct, import_kwh_avg: r.import_kwh }))
    : d.profile;
  const tb = SCEN[1], oc = SCEN[0];
  const nowIdx = dayMode ? d.day_prices.findIndex((r) => Date.now() / 1000 >= r.ts && Date.now() / 1000 < r.ts + 900) : -1;
  $("#profile-hint").textContent = dayMode ? "ct/kWh brutto je Viertelstunde (Tibber aus Börsenpreis + Aufschlag modelliert)." + (nowIdx >= 0 ? " Preise für den ganzen Tag, senkrechte Linie: jetzt." : "")
    : "ct/kWh brutto. Tibber: Mittelwert und mittlere 80 % der Viertelstunden (10.–90. Perzentil).";
  $("#load-title").textContent = dayMode ? "Netzbezug je Viertelstunde" : "Ø Netzbezug je Viertelstunde";
  mk("#c-profile", { type: "line", data: { labels: p.map((r) => r.t), datasets: [
      { ...lineDs(oc, p.map((r) => r.octopus), "Octopus"), stepped: true },
      lineDs(tb, p.map((r) => r.tibber_avg), dayMode ? "Tibber" : "Tibber Ø"),
      ...(dayMode ? [] : [
        { label: "Tibber 10.–90. Perzentil", data: p.map((r) => r.tibber_p90), borderColor: cssv("--s2"), borderWidth: 1, borderDash: [2, 3], pointRadius: 0, fill: "+1", backgroundColor: cssv("--s2") + "26" },
        { label: "Tibber P10", data: p.map((r) => r.tibber_p10), borderColor: cssv("--s2"), borderWidth: 1, borderDash: [2, 3], pointRadius: 0, fill: false }]),
    ] },
    options: { ...baseOptions({ y: { title: { display: true, text: "ct/kWh", color: cssv("--text-secondary") } } }),
      scales: { ...baseOptions().scales, x: { ...baseOptions().scales.x, ticks: { color: cssv("--text-secondary"), maxRotation: 0, callback: (v, i) => (i % 8 === 0 ? p[i].t : "") } } },
      plugins: { legend: { labels: { color: cssv("--text-secondary"), usePointStyle: true, boxWidth: 8, filter: (l) => l.text !== "Tibber P10" } },
        tooltip: { callbacks: { label: (c) => `${c.dataset.label}: ${nf(1).format(c.parsed.y)} ct` } } } } }, [nowLine(nowIdx)]);

  mk("#c-load", { type: "bar", data: { labels: p.map((r) => r.t), datasets: [
      { label: dayMode ? "Netzbezug" : "Ø Netzbezug", data: p.map((r) => r.import_kwh_avg), backgroundColor: cssv("--s1"), borderRadius: 3, borderSkipped: "bottom", barPercentage: 0.9, categoryPercentage: 1 } ] },
    options: { ...baseOptions({ y: { title: { display: true, text: "kWh", color: cssv("--text-secondary") } } }),
      scales: { ...baseOptions().scales, y: { ...baseOptions().scales.y, title: { display: true, text: "kWh", color: cssv("--text-secondary") } },
        x: { ...baseOptions().scales.x, ticks: { color: cssv("--text-secondary"), maxRotation: 0, callback: (v, i) => (i % 8 === 0 ? p[i].t : "") } } },
      plugins: { legend: { display: false }, tooltip: { callbacks: { label: (c) => `${dayMode ? "" : "Ø "}${nf(2).format(c.parsed.y)} kWh` } } } } });

  /* Tagesdifferenz */
  const a = d.optimized ? "tibber_ev" : "tibber";
  const dd = d.daily.map((r) => r[a] - r.octopus + (fee.tibber - fee.octopus) * r.days);
  $("#delta-hint").textContent = `${sc[a].label} minus Octopus (Ist) je Tag (inkl. Grundgebühr-Differenz).`;
  if (!dayMode) mk("#c-delta", { type: "bar", data: { labels: d.daily.map((r) => dShort(r.key)), datasets: [
      { label: "Differenz", data: dd, backgroundColor: dd.map((v) => (v < 0 ? cssv("--pole-a") : cssv("--pole-b"))), borderRadius: 3, borderSkipped: "start", barPercentage: 0.85, categoryPercentage: 1 } ] },
    options: { ...baseOptions({ y: { title: { display: true, text: "€ pro Tag", color: cssv("--text-secondary") } } }),
      plugins: { legend: { display: false }, tooltip: { callbacks: { label: (c) => (c.parsed.y < 0 ? "Tibber günstiger um " : "Tibber teurer um ") + eur2(Math.abs(c.parsed.y)) } } } } });
  $("#delta-legend").innerHTML =
    `<span><i class="chip" style="background:${cssv("--pole-a")}"></i>▼ Tibber günstiger</span><span><i class="chip" style="background:${cssv("--pole-b")}"></i>▲ Tibber teurer</span>`;

  /* Risiko */
  const r = d.risk;
  $("#risk").innerHTML = r.days ? [
    ["Tage, an denen Tibber günstiger war", `${nf(0).format(r.share_days_tibber_cheaper * 100)} %`],
    ["Bester Tag", `${dShort(r.best_day[0])}: ${signed(r.best_day[1], eur2)}`],
    ["Schlechtester Tag", `${dShort(r.worst_day[0])}: ${signed(r.worst_day[1], eur2)}`],
    ["Typische Streuung (10.–90. Perzentil)", `${signed(r.p10_eur, eur2)} … ${signed(r.p90_eur, eur2)}`],
    [`Netzbezug über ${nf(1).format(r.octopus_max_ct)} ct (Octopus-Höchstpreis)`, `${nf(0).format(r.share_kwh_above_octopus_max * 100)} %`],
    ["Höchster Tibber-Viertelstundenpreis", `${nf(1).format(r.max_tibber_ct)} ct`],
  ].map(([k, v]) => `<dt>${k}</dt><dd>${v}</dd>`).join("") : "<dt>Zu wenige volle Tage</dt><dd></dd>";

  /* Monate */
  const m = d.monthly;
  if (!dayMode) mk("#c-month", { type: "bar", data: { labels: m.map((r) => mDE(r.key)), datasets: ids.map((s) => ({
      label: s.short, data: m.map((r) => r[s.id]), backgroundColor: cssv(s.v), borderRadius: 4, borderSkipped: "bottom" })) },
    options: { ...baseOptions({ y: { title: { display: true, text: "€ pro Monat", color: cssv("--text-secondary") } } }),
      plugins: { legend: { labels: { color: cssv("--text-secondary"), usePointStyle: true, boxWidth: 8 } }, tooltip: { callbacks: { label: (c) => `${c.dataset.label}: ${eur0(c.parsed.y)}` } } } } });
  $("#t-month").innerHTML = `<thead><tr><th>Monat</th><th>kWh</th>${ids.map((s) => `<th>${s.short}</th>`).join("")}</tr></thead><tbody>` +
    m.map((r) => `<tr><td>${mDE(r.key)}${r.days < 27 ? " (teilw.)" : ""}</td><td>${nf(0).format(r.import_kwh)}</td>${ids.map((s) => `<td>${eur0(r[s.id])}</td>`).join("")}</tr>`).join("") + "</tbody>";

  /* Tabelle Tage */
  $("#t-day").innerHTML = `<thead><tr><th>Tag</th><th>kWh</th>${ids.map((s) => `<th>${s.short}</th>`).join("")}<th>Differenz</th></tr></thead><tbody>` +
    d.daily.slice().reverse().map((r, i) => `<tr><td>${dDE(r.key)}</td><td>${nf(1).format(r.import_kwh)}</td>${ids.map((s) => `<td>${eur2(r[s.id])}</td>`).join("")}<td>${signed(dd[dd.length - 1 - i], eur2)}</td></tr>`).join("") + "</tbody>";

  /* Verbraucher */
  renderCons(d);

  /* Solarumlage */
  renderSolar(d);

  /* Kennzahlen */
  const k = d.kpi, cov = d.coverage;
  const kp = [
    ["Netzbezug", `${nf(0).format(k.import_kwh)} kWh`],
    ["Einspeisung", `${nf(0).format(k.export_kwh)} kWh`],
    ["Auto: Netz-Ladeenergie", d.has_ev ? `${nf(0).format(k.ev_grid_kwh)} kWh` : "kein Kanal „ev“"],
    ["… davon verschoben", d.has_ev ? `${nf(0).format(k.ev_moved_kwh)} kWh` : "–"],
    ["Tibber: Ersparnis durch Auto-Verschiebung", d.has_ev ? eur0(d.breakdown.ev_eur) : "–"],
    ["Batterie-Arbitrage: Ersparnis Tibber / Octopus", d.has_bat ? `${eur0(d.breakdown.bat_eur)} / ${eur0(d.breakdown.bat_octopus_eur)}` : "aus"],
    ["… entladene Energie Tibber / Octopus", d.has_bat ? `${nf(0).format(k.bat_discharge_kwh_tibber)} / ${nf(0).format(k.bat_discharge_kwh_octopus)} kWh` : "–"],
    ["Warmwasser: Netz-Energie", d.has_dhw ? `${nf(0).format(k.dhw_grid_kwh)} kWh` : "kein Kanal „dhw“"],
    ["… davon verschoben", d.has_dhw ? `${nf(0).format(k.dhw_moved_kwh)} kWh` : "–"],
    ["Tibber: Ersparnis durch Warmwasser-Verschiebung", d.has_dhw ? eur0(d.breakdown.dhw_eur) : "–"],
    ["Warmwasser-Verlauf je Viertelstunde (" + d.dhw_profile.source + ")", d.has_dhw ? d.dhw_profile.shares.map((x) => nf(0).format(x * 100) + " %").join(" · ") : "–"],
    ["Ø Börsenpreis (netto)", k.spot_avg_ct != null ? `${nf(1).format(k.spot_avg_ct)} ct/kWh` : "–"],
    ["Ø Tibber-Preis (verbrauchsgewichtet)", `${nf(1).format(k.tibber_avg_ct_weighted)} ct/kWh`],
    ["Ø Octopus-Preis (verbrauchsgewichtet)", `${nf(1).format(k.octopus_avg_ct_weighted)} ct/kWh`],
    ["Tibber-Preise aus API / modelliert", `${nf(0).format(k.quarters_with_tibber_api)} / ${nf(0).format(k.quarters_modelled)} Viertelstunden`],
    ["Verbrauchsdaten gemessen / aus Stundenwerten / Lücken", `${cov.res.q || 0} / ${cov.res.h || 0} / ${cov.res.gap || 0}`],
    ["Viertelstunden ohne Preis (ausgeschlossen)", `${cov.missing_price_quarters}`],
  ];
  $("#kpi").innerHTML = kp.map(([a2, b]) => `<div><dt>${a2}</dt><dd>${b}</dd></div>`).join("");
}

/* ---------- Solarumlage ---------- */
function renderCons(d) {
  const wrap = $("#cons-solar-wrap"), hasSolar = !!(d.solar && d.solar.total && d.solar.total.cats.length);
  wrap.hidden = !hasSolar;
  const withSolar = hasSolar && $("#cons-solar").checked;
  if (withSolar) {
    // Solarumlage wie im Tab Solar: Verbrauch je Kategorie = Netzanteil + Solaranteil (Autarkiegrad x Verbrauch);
    // Kosten = Netzanteil zum Ø-Netzpreis + Solaranteil zur Einspeisevergütung (Opportunitätskosten).
    const m = d.solar.total, mc = solarCats(m), cats = mc.filter((c) => c.id !== "all"), all = mc.find((c) => c.id === "all");
    const co = (c) => c.cost_octopus_eur + c.solar_value_octopus_eur, ct = (c) => c.cost_tibber_eur + c.solar_value_tibber_eur;
    $("#cons-hint").textContent = `${SOLAR_MODEL === "surplus" ? "Umlagemodell Überschuss-PV" : `Solarumlage (Autarkiegrad ${nf(0).format(m.autarky * 100)} %)`}. Kosten = Netzanteil plus Solaranteil zur Einspeisevergütung (${nf(1).format(m.feed_in_octopus_ct)} ct Octopus, ${nf(1).format(m.feed_in_tibber_ct)} ct Tibber). Ohne Grundgebühr und ohne Einspeisegutschrift.`;
    $("#t-cons").innerHTML = `<thead><tr><th>Verbraucher</th><th>kWh</th><th>davon Solar</th><th>Octopus</th><th>Tibber</th><th>Differenz</th><th>Ø Octopus</th><th>Ø Tibber</th></tr></thead><tbody>` +
      cats.map((c) => `<tr${c.id === "heat" ? ' class="focus"' : ""}><td>${c.label}</td><td>${nf(0).format(c.kwh)}</td><td>${nf(0).format(c.solar_kwh)}</td><td>${eur0(co(c))}</td><td>${eur0(ct(c))}</td><td>${signed(ct(c) - co(c), eur0)}</td><td>${c.kwh > 0 ? nf(1).format(co(c) / c.kwh * 100) + " ct" : "–"}</td><td>${c.kwh > 0 ? nf(1).format(ct(c) / c.kwh * 100) + " ct" : "–"}</td></tr>`).join("") +
      `<tr class="total"><td><b>Summe</b></td><td><b>${nf(0).format(all.kwh)}</b></td><td><b>${nf(0).format(all.solar_kwh)}</b></td><td><b>${eur0(co(all))}</b></td><td><b>${eur0(ct(all))}</b></td><td><b>${signed(ct(all) - co(all), eur0)}</b></td><td></td><td></td></tr></tbody>`;
    return;
  }
  const cs = d.consumers || [];
  const sum = (f) => cs.reduce((a2, c) => a2 + c[f], 0);
  $("#cons-hint").textContent = "Wie gemessen, ohne Verschiebung: was derselbe Verbrauch bei Octopus und bei Tibber kostet. Negative Werte bei Einspeisung sind Gutschriften.";
  $("#t-cons").innerHTML = `<thead><tr><th>Verbraucher</th><th>kWh</th><th>Octopus</th><th>Tibber</th><th>Differenz</th><th>Ø Octopus</th><th>Ø Tibber</th></tr></thead><tbody>` +
    cs.map((c) => `<tr><td>${c.label}</td><td>${c.id === "exp" && c.kwh > 0.5 ? "−" : ""}${nf(0).format(c.kwh)}</td><td>${eur0(c.octopus_eur)}</td><td>${eur0(c.tibber_eur)}</td><td>${signed(c.diff_eur, eur0)}</td><td>${c.octopus_ct != null ? nf(1).format(c.octopus_ct) + " ct" : "–"}</td><td>${c.tibber_ct != null ? nf(1).format(c.tibber_ct) + " ct" : "–"}</td></tr>`).join("") +
    `<tr><td><b>Summe (ohne Grundgebühr)</b></td><td></td><td><b>${eur0(sum("octopus_eur"))}</b></td><td><b>${eur0(sum("tibber_eur"))}</b></td><td><b>${signed(sum("diff_eur"), eur0)}</b></td><td></td><td></td></tr></tbody>`;
}

function renderSolar(d) {
  const miss = !d.has_pv;
  $("#solar-missing").hidden = !miss;
  ["#solar-controls", "#solar-kpi", "#solar-table"].forEach((q) => { $(q).hidden = miss; });
  if (miss) return;
  const sel = $("#solar-month"), keep = sel.value || "_all";
  sel.innerHTML = `<option value="_all">Gesamter Zeitraum</option>` +
    d.solar.seasons.slice().reverse().map((y) => `<option value="S${y.key}">Heizsaison ${y.label}${y.days < y.days_expected - 3 ? " (teilw.)" : ""}</option>`).join("") +
    d.solar.months.slice().reverse().map((m) => `<option value="${m.key}">${mDE(m.key)}${m.days < 27 ? " (teilw.)" : ""}</option>`).join("");
  sel.value = [...sel.options].some((o) => o.value === keep) ? keep : "_all";
  const draw = () => {
    const m = sel.value === "_all" ? d.solar.total : sel.value[0] === "S" ? d.solar.seasons.find((x) => x.key === sel.value.slice(1)) : d.solar.months.find((x) => x.key === sel.value);
    const withVal = $("#solar-value").checked;
    const pct = (v) => (v == null ? "–" : nf(0).format(v * 100) + " %");
    $("#solar-kpi").innerHTML = [
      ["Autarkiegrad", `<b>${pct(m.autarky)}</b>`],
      ["Verbrauch gesamt", `${nf(0).format(m.consumption_kwh)} kWh`],
      ["Solarstrom erzeugt", `${nf(0).format(m.pv_kwh)} kWh`],
      ["… davon im Haus genutzt", `${nf(0).format(m.self_kwh)} kWh (${pct(m.self_share_of_pv)})`],
      ["Einspeisung", `${nf(0).format(m.export_kwh)} kWh`],
      ["Netzbezug", `${nf(0).format(m.import_kwh)} kWh`],
      ["Ø Netzpreis Octopus / Tibber", `${nf(1).format(m.price_octopus_ct)} / ${nf(1).format(m.price_tibber_ct)} ct`],
    ].map(([a2, b]) => `<div><dt>${a2}</dt><dd>${b}</dd></div>`).join("");
    const hc = solarCats(m).find((c) => c.id === "heat");
    if (hc) {
      $("#solar-kpi").insertAdjacentHTML("afterbegin", `<div class="focus"><dt>Heizkosten (Netzanteil)</dt><dd><b>${eur2(hc.cost_octopus_eur + (withVal ? hc.solar_value_octopus_eur : 0))}</b> Octopus · <b>${eur2(hc.cost_tibber_eur + (withVal ? hc.solar_value_tibber_eur : 0))}</b> Tibber · ${nf(0).format(hc.kwh)} kWh, davon ${nf(0).format(hc.solar_kwh)} kWh Solar</dd></div>`);
    }
    const bad = (m.deficit_kwh || 0) > 0.01 * m.consumption_kwh;  // Geräte zusammen > Gesamtverbrauch
    $("#solar-warn").hidden = !bad;
    $("#solar-warn").textContent = bad ? `Achtung: Auto, Heizung und Warmwasser ergeben zusammen ${nf(0).format(m.deficit_kwh)} kWh mehr als der Gesamtverbrauch (Netzbezug + PV - Einspeisung). Die Messwerte passen in diesem Zeitraum nicht zusammen, „Haus (Rest)“ lässt sich nicht berechnen, und die Aufteilung ist unzuverlässig. Prüfen mit: python -m tarifvergleich.check` : "";
    const cut = m.balanced_kwh || 0;
    $("#solar-balance").hidden = cut < 1;
    $("#solar-balance").textContent = cut < 1 ? "" : `Tagesbilanz: An einzelnen Tagen meldeten Auto, Heizung und Warmwasser zusammen mehr als der Gesamtverbrauch. Dort wurden sie anteilig gekürzt, insgesamt um ${nf(0).format(cut)} kWh.`;
    const cost = (c, t) => c[`cost_${t}_eur`] + (withVal ? c[`solar_value_${t}_eur`] : 0);
    $("#t-solar").innerHTML = `<thead><tr><th>Kategorie</th><th>Verbrauch</th><th>Solaranteil</th><th>Netzanteil</th><th>Kosten Octopus</th><th>Kosten Tibber</th><th>€ je kWh (Octopus / Tibber)</th></tr></thead><tbody>` +
      solarCats(m).map((c) => bad && c.id === "rest" ? `<tr><td>${c.label}</td><td colspan="6">nicht berechenbar (Messwerte widersprüchlich)</td></tr>` : `<tr${c.id === "all" ? ' class="total"' : c.id === "heat" ? ' class="focus"' : ""}><td>${c.id === "all" ? "<b>Gesamt</b>" : c.label}</td><td>${nf(0).format(c.kwh)} kWh</td><td>${nf(0).format(c.solar_kwh)} kWh</td><td>${nf(0).format(c.grid_kwh)} kWh</td><td>${eur2(cost(c, "octopus"))}</td><td>${eur2(cost(c, "tibber"))}</td><td>${c.kwh > 0 ? `${nf(3).format(cost(c, "octopus") / c.kwh)} / ${nf(3).format(cost(c, "tibber") / c.kwh)}` : "–"}</td></tr>`).join("") +
      (() => { if (withVal || SOLAR_MODEL === "surplus") return `<tr><td colspan="7" class="hint">Mit bewertetem Solarstrom oder im Überschuss-Modell lässt sich die Summe nicht mit dem Tab „Tarifvergleich“ abgleichen. Dafür Häkchen entfernen und das Modell „Autarkiegrad“ wählen.</td></tr>`; const r = m.recon;
        const row = (l, o, t, cls = "") => `<tr class="${cls}"><td colspan="4">${l}</td><td>${eur2(o)}</td><td>${eur2(t)}</td><td></td></tr>`;
        return row("− Einspeisevergütung (tatsächlich eingespeist)", -r.credit_octopus_eur, -r.credit_tibber_eur) +
          row("+ Grundgebühr", r.fee_octopus_eur, r.fee_tibber_eur) +
          row("<b>= Gesamtkosten (wie im Tab „Tarifvergleich“, Tibber ohne Optimierung)</b>", r.total_octopus_eur, r.total_tibber_eur, "total"); })() + "</tbody>";
  };
  sel.onchange = draw;
  $("#solar-value").onchange = draw;
  $("#solar-model").onchange = () => setModel($("#solar-model").value);
  $("#model-hint").textContent = MODEL_TEXT[SOLAR_MODEL];
  draw();
  renderHeatPv(d);
}

function setModel(v) {
  SOLAR_MODEL = v;
  $("#solar-model").value = $("#cons-model").value = v;
  if (DATA) { renderCons(DATA); renderSolar(DATA); }
}

/* ---------- Heizenergie aus PV ---------- */
function renderHeatPv(d) {
  const panel = $("#heatpv-panel");
  const hasHeat = d.has_heat && d.solar && d.solar.months.some((m) => solarCats(m).some((c) => (c.id === "heat" || c.id === "dhw") && c.kwh > 0));
  panel.hidden = !hasHeat;
  if (!hasHeat) return;
  const row = (m, label) => { const cs = solarCats(m).filter((x) => x.id === "heat" || x.id === "dhw"); if (!cs.length) return null; const sum = (f) => cs.reduce((t, c) => t + c[f], 0); const kwh = sum("kwh"), pv = sum("solar_kwh"); return { label, kwh, pv, grid: sum("grid_kwh"), pct: kwh > 0 ? pv / kwh * 100 : 0, days: m.days }; };
  const months = d.solar.months.map((m) => row(m, mDE(m.key) + (m.days < 27 ? "*" : ""))).filter(Boolean);
  const seasons = d.solar.seasons.map((m) => row(m, "Heizsaison " + m.label + (m.days < m.days_expected - 3 ? "*" : ""))).filter(Boolean);
  $("#heatpv-hint").textContent = `${SOLAR_MODEL === "surplus" ? "Modell Überschuss-PV" : "Modell Autarkiegrad"}, rechnerisch. ${MODEL_TEXT[SOLAR_MODEL]} * = unvollständiger Zeitraum.`;
  const pvc = cssv("--s4"), gridc = cssv("--s1");
  const old = Chart.getChart($("#c-heatpv"));  // beim Umschalten des Modells neu zeichnen
  if (old) { old.destroy(); charts = charts.filter((c) => c !== old); }
  charts.push(new Chart($("#c-heatpv"), { type: "bar", data: { labels: months.map((r) => r.label), datasets: [
      { label: "aus PV", data: months.map((r) => r.pv), backgroundColor: pvc, borderRadius: 3, borderSkipped: "bottom", stack: "h" },
      { label: "aus dem Netz", data: months.map((r) => r.grid), backgroundColor: gridc, borderRadius: 3, borderSkipped: "bottom", stack: "h" } ] },
    options: { ...baseOptions({ y: { stacked: true, title: { display: true, text: "kWh Wärmepumpe", color: cssv("--text-secondary") } } }),
      scales: { x: { stacked: true, ticks: { color: cssv("--text-secondary"), maxRotation: 0, autoSkipPadding: 18 }, grid: { display: false } },
                y: { stacked: true, ticks: { color: cssv("--text-secondary") }, grid: { color: cssv("--grid") }, border: { display: false }, title: { display: true, text: "kWh Wärmepumpe", color: cssv("--text-secondary") } } },
      plugins: { legend: { labels: { color: cssv("--text-secondary"), usePointStyle: true, boxWidth: 8 } },
        tooltip: { callbacks: { footer: (items) => { const r = months[items[0].dataIndex]; return `Anteil PV: ${nf(0).format(r.pct)} % von ${nf(0).format(r.kwh)} kWh`; } } } } } }));
  $("#t-heatpv").innerHTML = `<thead><tr><th>Zeitraum</th><th>Heizung + Warmwasser</th><th>aus PV</th><th>aus dem Netz</th><th>Anteil PV</th></tr></thead><tbody>` +
    [...seasons.slice().reverse().map((r) => ({ ...r, cls: "total" })), ...months.slice().reverse()].map((r) =>
      `<tr${r.cls ? ` class="${r.cls}"` : ""}><td>${r.label}</td><td>${nf(0).format(r.kwh)} kWh</td><td>${nf(0).format(r.pv)} kWh</td><td>${nf(0).format(r.grid)} kWh</td><td><b>${nf(0).format(r.pct)} %</b></td></tr>`).join("") + "</tbody>";
}

/* ---------- Solar: Jahresvergleich ---------- */
const MONTHS = ["Jan", "Feb", "Mär", "Apr", "Mai", "Jun", "Jul", "Aug", "Sep", "Okt", "Nov", "Dez"];
function renderNormal(d) {
  const panel = $("#normal-panel");
  const rows = (d.normal || []).filter((r) => r.pct != null);
  panel.hidden = false;
  if (!rows.length) {
    $("#normal-hint").textContent = "Für einen Normalwert braucht es mindestens ein Vorjahr mit Daten. Die Historie kommt aus einer CSV (pv_history_csv) – siehe README.";
    $("#normal-hero").innerHTML = "";
    $("#t-normal").innerHTML = "";
    return;
  }
  const price = ((DATA && DATA.solar && DATA.solar.total.price_octopus_ct) || 25) / 100;
  const hasW = rows.some((r) => r.weather);
  $("#normal-hint").textContent = "Ertrag im Monat gegenüber dem Mittel derselben Tage in den anderen Jahren. Der laufende Monat wird nur bis gestern verglichen. Der Wert in Euro nimmt an, dass der fehlende Solarstrom stattdessen zum Ø-Netzpreis des gewählten Zeitraums bezogen wurde." + (hasW ? " Wetter: Open-Meteo, Heizgradtage nach Gt 20/15." : "");
  const cur = rows[rows.length - 1], loss = -cur.diff_kwh;
  if (cur.approx_years) $("#normal-hint").textContent += ` Für ${cur.approx_years} Vorjahr${cur.approx_years > 1 ? "e" : ""} liegen nur Monatswerte vor; der Teilmonat ist dort anteilig nach Tagen geschätzt.`;
  const word = cur.pct < 100 ? "unter" : "über";
  $("#normal-hero").innerHTML = `<span class="big">${mDE(cur.key)}${cur.complete ? "" : " (bis " + cur.days + ".)"}: ${nf(0).format(cur.pct)} % des üblichen Ertrags</span>` +
    `${nf(0).format(cur.actual_kwh)} kWh statt Ø ${nf(0).format(cur.normal_kwh)} kWh (${cur.n_years} Vorjahr${cur.n_years > 1 ? "e" : ""}, Spanne ${nf(0).format(cur.min_kwh)}–${nf(0).format(cur.max_kwh)} kWh) – ${nf(0).format(Math.abs(loss))} kWh ${word} dem Normalwert` +
    (loss > 0 ? `, das entspricht etwa ${eur0(loss * price)} Netzbezug.` : ".") +
    (cur.weather ? ` ${cur.weather.sun_pct != null ? "Sonnenscheindauer " + nf(0).format(cur.weather.sun_pct) + " % des Normalen, " : ""}Temperatur ${signed(cur.weather.temp_diff, (v) => nf(1).format(v) + " K")} gegenüber dem Mittel.` : "");
  const below = cssv("--pole-b"), above = cssv("--pole-a");
  charts.push(new Chart($("#c-normal"), { type: "bar", data: { labels: rows.map((r) => mDE(r.key) + (r.complete ? "" : "*")), datasets: [
      { type: "bar", label: "Ertrag in % vom Normalwert", data: rows.map((r) => r.pct), backgroundColor: rows.map((r) => (r.pct < 100 ? below : above)), borderRadius: 3, borderSkipped: "bottom" },
      { type: "line", label: "Normal (100 %)", data: rows.map(() => 100), borderColor: cssv("--text-secondary"), borderDash: [5, 4], borderWidth: 1.5, pointRadius: 0 } ] },
    options: { ...baseOptions({ y: { title: { display: true, text: "% vom Normalwert", color: cssv("--text-secondary") } } }),
      plugins: { legend: { labels: { color: cssv("--text-secondary"), usePointStyle: true, boxWidth: 8 } },
        tooltip: { callbacks: { label: (c) => (c.datasetIndex === 0 ? `${nf(0).format(c.parsed.y)} % (${nf(0).format(rows[c.dataIndex].actual_kwh)} kWh, normal ${nf(0).format(rows[c.dataIndex].normal_kwh)} kWh)` : "Normalwert") } } } } }));
  $("#t-normal").innerHTML = `<thead><tr><th>Monat</th><th>Ertrag</th><th>Normal (Spanne)</th><th>% vom Normal</th><th>Differenz</th><th>≈ Netzbezug</th>${hasW ? "<th>Temperatur Ø (Abw.)</th><th>Sonnenschein</th><th>Heizgradtage</th>" : ""}</tr></thead><tbody>` +
    rows.slice().reverse().map((r) => { const w = r.weather;
      return `<tr><td>${mDE(r.key)}${r.complete ? "" : " (bis " + r.days + ".)"}</td><td>${nf(0).format(r.actual_kwh)} kWh</td><td>${nf(0).format(r.normal_kwh)} kWh (${nf(0).format(r.min_kwh)}–${nf(0).format(r.max_kwh)})</td><td><b>${nf(0).format(r.pct)} %</b></td><td>${signed(r.diff_kwh, (v) => nf(0).format(v) + " kWh")}</td><td>${r.diff_kwh < 0 ? eur0(-r.diff_kwh * price) : "–"}</td>` +
        (hasW ? (w ? `<td>${nf(1).format(w.temp)} °C (${signed(w.temp_diff, (v) => nf(1).format(v) + " K")})</td><td>${w.sun_pct != null ? nf(0).format(w.sun_pct) + " %" : "–"}</td><td>${w.hdd_pct != null ? nf(0).format(w.hdd_pct) + " %" : "–"}</td>` : "<td>–</td><td>–</td><td>–</td>") : "") + "</tr>"; }).join("") + "</tbody>" +
    `<tfoot><tr><td colspan="${hasW ? 9 : 6}" class="hint">Mehr Heizgradtage bedeuten kälteres Wetter und damit mehr Heizbedarf.</td></tr></tfoot>`;
}

async function loadYears() {
  const panel = $("#years-panel");
  let d;
  try { d = await (await fetch("/api/solar-years")).json(); } catch (_) { return; }
  if (!d.has_pv) { panel.hidden = true; $("#normal-panel").hidden = true; return; }
  renderNormal(d);
  panel.hidden = false;
  const ys = Object.keys(d.years), recent = ys.slice(-4);
  const clr = (y) => cssv(["--s1", "--s3", "--s4", "--s2"][recent.length - 1 - recent.indexOf(y)]);
  const col = (y) => (recent.includes(y) ? clr(y) : cssv("--text-secondary"));
  $("#years-hint").textContent = `Daten von ${dDE(d.first)} bis ${dDE(d.last)}. Unvollständige Monate sind in der Tabelle mit * markiert. Frühere Jahre: in der Config beim Kanal history_start setzen.`;
  charts.push(new Chart($("#c-years-month"), { type: "bar", data: { labels: MONTHS, datasets: ys.map((y) => ({
      label: y, data: d.years[y].months.map((v, i) => (d.years[y].days[i] ? v : null)), backgroundColor: col(y), borderRadius: 3, borderSkipped: "bottom" })) },
    options: { ...baseOptions({ y: { title: { display: true, text: "kWh", color: cssv("--text-secondary") } } }),
      plugins: { legend: { labels: { color: cssv("--text-secondary"), usePointStyle: true, boxWidth: 8 } },
        tooltip: { callbacks: { label: (c) => `${c.dataset.label}: ${nf(0).format(c.parsed.y)} kWh` } } } } }));
  charts.push(new Chart($("#c-years-cum"), { type: "line", data: { labels: Array.from({ length: 366 }, (_, i) => i + 1), datasets: ys.map((y) => ({
      label: y, data: d.years[y].cum, borderColor: col(y), backgroundColor: col(y), borderWidth: 2, pointRadius: 0, spanGaps: false, tension: 0.15 })) },
    options: { ...baseOptions({ y: { title: { display: true, text: "kWh kumuliert", color: cssv("--text-secondary") } } }),
      scales: { ...baseOptions().scales, y: { ...baseOptions().scales.y, title: { display: true, text: "kWh kumuliert", color: cssv("--text-secondary") } },
        x: { ...baseOptions().scales.x, ticks: { color: cssv("--text-secondary"), maxRotation: 0, callback: (v) => { const m = [1, 32, 60, 91, 121, 152, 182, 213, 244, 274, 305, 335].indexOf(Number(v) + 1); return m >= 0 ? MONTHS[m] : ""; } } } },
      plugins: { legend: { labels: { color: cssv("--text-secondary"), usePointStyle: true, boxWidth: 8 } },
        tooltip: { callbacks: { title: (it) => `Tag ${it[0].label}`, label: (c) => `${c.dataset.label}: ${nf(0).format(c.parsed.y)} kWh` } } } } }));
  const cell = (y, i) => { const Y = d.years[y]; return Y.days[i] ? `${nf(0).format(Y.months[i])}${Y.months_full[i] ? "" : "*"}` : "–"; };
  $("#t-years").innerHTML = `<thead><tr><th>Monat</th>${ys.map((y) => `<th>${y}</th>`).join("")}</tr></thead><tbody>` +
    MONTHS.map((m, i) => `<tr><td>${m}</td>${ys.map((y) => `<td>${cell(y, i)}</td>`).join("")}</tr>`).join("") +
    `<tr class="total"><td><b>Summe</b></td>${ys.map((y) => `<td><b>${nf(0).format(d.years[y].total)}</b></td>`).join("")}</tr></tbody>` +
    `<tfoot><tr><td colspan="${ys.length + 1}" class="hint">* Monat unvollständig. Kumulierte Kurve und Summe enden am letzten Datentag des Jahres (${ys.map((y) => `${y}: ${dDE(d.years[y].last_day)}`).join(", ")}).</td></tr></tfoot>`;
}

/* ---------- Status ---------- */
async function loadStatus() {
  const s = await (await fetch("/api/status")).json();
  const jobs = Object.entries(s.jobs || {});
  const when = (t) => (t ? new Date(t * 1000).toLocaleString("de-DE", { dateStyle: "short", timeStyle: "short" }) : "noch nie");
  let h = s.warnings.length ? s.warnings.map((w) => `<div class="warn"><b>⚠</b><span>${w}</span></div>`).join("") : "<p>Keine Hinweise.</p>";
  h += `<dl class="facts cols">
    <div><dt>Netzbezug</dt><dd>${s.energy_grid_import.quarters} Viertelstunden · ${s.energy_grid_import.from || "–"} bis ${s.energy_grid_import.to || "–"}</dd></div>
    <div><dt>Börsenpreise</dt><dd>${s.spot.quarters} · bis ${s.spot.to || "–"}</dd></div>
    <div><dt>Tibber-API-Preise</dt><dd>${s.tibber_api.quarters} · bis ${s.tibber_api.to || "–"}</dd></div>
    <div><dt>Tibber-Aufschlag (brutto)</dt><dd>${nf(2).format(s.calibration_used)} ct/kWh ${s.calibration ? `(kalibriert, n=${s.calibration.n})` : "(Standardwert)"}</dd></div>
    ${s.channels.map((c) => `<div><dt>Kanal ${c.channel}</dt><dd>${c.quarters} · zuletzt ${c.last}</dd></div>`).join("")}
  </dl>`;
  h += `<table class="jobs"><thead><tr><th>Job</th><th>Zuletzt</th><th>Ergebnis</th><th></th></tr></thead><tbody>` +
    jobs.map(([n, j]) => `<tr><td>${n}</td><td>${j ? when(j.at) : "noch nie"}</td><td class="${j && !j.ok ? "err" : ""}" style="white-space:normal;text-align:left">${j ? (j.ok ? "✓ " : "✗ ") + j.msg : ""}</td><td><button data-job="${n}">jetzt</button></td></tr>`).join("") + "</tbody></table>";
  $("#status").innerHTML = h;
  document.querySelectorAll("[data-job]").forEach((b) => (b.onclick = async () => {
    b.disabled = true;
    await fetch(`/api/jobs/${b.dataset.job}/run`, { method: "POST" });
    setTimeout(() => { loadStatus(); load(); }, 4000);
  }));
}

/* ---------- Laden / Steuerung ---------- */
async function load() {
  const q = new URLSearchParams();
  if ($("#from").value) q.set("from", $("#from").value);
  if ($("#to").value) q.set("to", $("#to").value);
  try {
    const r = await fetch("/api/compare?" + q);
    if (!r.ok) {
      let m = "HTTP " + r.status;
      try { m += ": " + (await r.json()).error; } catch (_) {}
      throw new Error(m);
    }
    render(await r.json());
  } catch (e) {
    $("#verdict").innerHTML = `<div class="empty err">Fehler beim Laden: ${e.message}</div>`;
  }
}
const iso = (d) => d.toLocaleDateString("sv-SE"); // lokales Datum YYYY-MM-DD (nicht UTC)
document.querySelectorAll("[data-preset]").forEach((b) => (b.onclick = () => {
  const t = new Date(), p = b.dataset.preset;
  if (p === "today") { $("#from").value = $("#to").value = iso(t); }
  if (p === "all") { $("#from").value = ""; $("#to").value = ""; }
  if (p === "30") { $("#to").value = iso(t); $("#from").value = iso(new Date(t - 29 * 864e5)); }
  if (p === "billing" || p === "billing_prev") { // Abrechnungsmonat: vom Abrechnungstag (Standard 12.) bis zum Tag davor im Folgemonat
    const bd = (DATA && DATA.billing_day) || 12, y = t.getFullYear();
    const m = t.getMonth() - (t.getDate() < bd ? 1 : 0);  // Monat, in dem der laufende Abrechnungsmonat begann
    if (p === "billing") { $("#from").value = iso(new Date(y, m, bd)); $("#to").value = iso(t); }
    else { $("#from").value = iso(new Date(y, m - 1, bd)); $("#to").value = iso(new Date(y, m, bd - 1)); }
  }
  if (p === "season") { // Heizsaison laut Konfiguration (Standard September bis Mai); außerhalb der Saison die zuletzt beendete
    const a = (DATA && DATA.solar && DATA.solar.season_months) || [9, 5], mo = t.getMonth() + 1;
    const y = mo >= a[0] ? t.getFullYear() : t.getFullYear() - 1;
    $("#from").value = `${y}-${String(a[0]).padStart(2, "0")}-01`; $("#to").value = iso(t);
  }
  if (p === "week") { const wd = (t.getDay() + 6) % 7; $("#from").value = iso(new Date(t.getFullYear(), t.getMonth(), t.getDate() - wd)); $("#to").value = iso(t); }  // Montag bis heute
  if (p === "year") { $("#from").value = t.getFullYear() + "-01-01"; $("#to").value = iso(t); }
  if (p === "month") { $("#from").value = iso(new Date(t.getFullYear(), t.getMonth(), 2)).slice(0, 8) + "01"; $("#to").value = iso(t); }
  load();
}));
$("#from").onchange = $("#to").onchange = load;
$("#cons-solar").onchange = () => { if (DATA) renderCons(DATA); };
$("#cons-model").onchange = () => setModel($("#cons-model").value);
matchMedia("(prefers-color-scheme: dark)").addEventListener("change", () => { if (DATA) { render(DATA); loadYears(); } });

/* Tabs */
function showTab(name) {
  ["compare", "solar"].forEach((t) => { $("#tab-" + t).hidden = t !== name; });
  document.querySelectorAll(".tabs button").forEach((b) => { const on = b.dataset.tab === name; b.classList.toggle("on", on); b.setAttribute("aria-selected", on); });
  document.body.classList.toggle("tab-solar", name === "solar");
  try { history.replaceState(null, "", "#" + name); } catch (_) {}
  setTimeout(() => charts.forEach((c) => c.resize()), 0);
}
document.querySelectorAll(".tabs button").forEach((b) => (b.onclick = () => showTab(b.dataset.tab)));
if (location.hash === "#solar") showTab("solar");

if (location.hash === "#heute") $("#from").value = $("#to").value = iso(new Date());
load().then(loadYears);
loadStatus();
setInterval(() => { load().then(loadYears); }, 5 * 60 * 1000);


/* ---------- Export nach Actual ---------- */
(function () {
  const res = $("#actual-result"), btnP = $("#actual-preview"), btnE = $("#actual-export");
  if (!res) return;
  const body = (confirm) => ({ from: $("#from").value, to: $("#to").value, bill_eur: $("#actual-bill").value.trim(), confirm });
  const post = async (mode, confirm) => {
    const r = await fetch("/api/actual/" + mode, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body(confirm)) });
    const j = await r.json();
    if (!r.ok) throw new Error(j.error || r.status);
    return j;
  };
  const show = (j, done) => {
    const t = j.transaction || {};
    res.innerHTML = `<p>${done ? "<b>Gebucht.</b> " : ""}Zeitraum ${j.from} bis ${j.to}, Rechnung ${eur2(j.bill_eur)} (berechnet ${eur2(j.computed_eur)}, Faktor ${nf(3).format(j.factor)}).` +
      ` Buchung in Actual: ${t.date || "–"}, ${t.payee || "ohne Payee"}${t.account ? ", " + t.account : ""}, ${eur2(t.eur)}.</p>` +
      `<table><thead><tr><th>Verbraucher</th><th>Kategorie in Actual</th><th>Betrag</th></tr></thead><tbody>` +
      j.parts.map((p) => `<tr><td>${p.label}</td><td>${p.category}</td><td>${eur2(p.eur)}</td></tr>`).join("") + "</tbody></table>";
  };
  btnP.onclick = async () => {
    btnE.disabled = true; res.textContent = "Verbinde mit Actual …";
    try { show(await post("preview", false)); btnE.disabled = false; } catch (e) { res.textContent = "Fehler: " + e.message; }
  };
  btnE.onclick = async () => {
    if (!confirm("Stromrechnung in Actual jetzt aufteilen? Die Buchung wird zu einem Split mit den angezeigten Beträgen.")) return;
    btnE.disabled = true; res.textContent = "Buche in Actual …";
    try { show(await post("export", true), true); } catch (e) { res.textContent = "Fehler: " + e.message; btnE.disabled = false; }
  };
  fetch("/api/config").then((r) => r.json()).then((c) => { $("#actual-panel").hidden = !c.actual_enabled; }).catch(() => {});
})();
