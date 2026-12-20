"use strict";
// ZMIG dashboard — JavaScript sans dépendance (pas de CDN : fonctionne hors ligne).
const $ = (s, r = document) => r.querySelector(s);
const $$ = (s, r = document) => [...r.querySelectorAll(s)];
const esc = v => String(v ?? "").replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const LABEL = { none: "Non démarré", running: "En cours", done: "Terminé", error: "Erreur", pending: "À faire", ok: "OK",
  idle: "—", queued: "En file", retry: "Nouvel essai", cancelled: "Annulé", info: "Info", success: "Succès",
  warning: "Alerte", critical: "Critique" };
const badge = s => `<span class="badge s-${esc(s)}">${esc(LABEL[s] || s)}</span>`;
const yes = v => v === true ? `<span class="okc">✔</span>` : v === false ? `<span class="err">✖</span>` : `<span class="muted">?</span>`;
function fmtBytes(n) { n = Number(n || 0); const u = ["o", "Ko", "Mo", "Go", "To", "Po"]; let i = 0; while (Math.abs(n) >= 1024 && i < u.length - 1) { n /= 1024; i++; } return `${n.toFixed(i ? 1 : 0)} ${u[i]}`; }
const fmtN = n => Number(n || 0).toLocaleString("fr-FR");

async function api(path, opts = {}) {
  const init = { headers: { "Content-Type": "application/json" }, method: opts.method || "GET" };
  if (opts.body !== undefined) init.body = JSON.stringify(opts.body);
  const r = await fetch(path, init);
  if (!r.ok) {
    let d; try { d = await r.json(); } catch { d = { detail: r.statusText }; }
    const det = d.detail;
    const e = new Error(typeof det === "string" ? det : (det && det.message) || JSON.stringify(det));
    e.status = r.status; e.detail = det; throw e;
  }
  return (r.headers.get("content-type") || "").includes("json") ? r.json() : r.text();
}
const post = (p, b = {}) => api(p, { method: "POST", body: b });
const put = (p, b = {}) => api(p, { method: "PUT", body: b });

function toast(msg, kind = "") {
  const t = document.createElement("div"); t.className = `toast ${kind}`; t.textContent = msg;
  $("#toasts").appendChild(t); setTimeout(() => t.remove(), kind === "err" ? 9000 : 4500);
}
async function run(fn, okMsg) { try { const r = await fn(); if (okMsg) toast(typeof okMsg === "function" ? okMsg(r) : okMsg); await render(); return r; } catch (e) { toast(e.message, "err"); } }

// Lancement de masse : avertissement explicite si la phase de test n'est pas validée.
// Chaque refus 409 (test non validé, disque cible insuffisant…) demande une confirmation explicite.
const CONFIRM_FLAGS = { test_not_validated: "confirm_untested", target_disk: "confirm_disk" };
async function massAction(path, body, label) {
  body = { ...body };
  for (let i = 0; i < 4; i++) {
    try {
      const r = await post(path, body);
      toast(r.queued === undefined ? label : `${label} : ${r.queued} job(s) en file${r.skipped_not_created ? `, ${r.skipped_not_created} ignoré(s) (non créés)` : ""}`);
      break;
    } catch (e) {
      const flag = e.status === 409 && CONFIRM_FLAGS[e.detail && e.detail.code];
      if (!flag) { toast(e.message, "err"); break; }
      if (!confirm(`⚠ ATTENTION\n\n${e.message}\n\nLancer quand même ?`)) break;
      body[flag] = true;
    }
  }
  render();
}

function openModal(html) { $("#modal-body").innerHTML = html; $("#modal").classList.remove("hidden"); }
function closeModal() { $("#modal").classList.add("hidden"); }
const modalOpen = () => !$("#modal").classList.contains("hidden");

// Le rafraîchissement toutes les 5 s ne touche au DOM que si le contenu a changé (défilement, cases
// cochées et sélection intacts) ; quand il change, la position de défilement de la page et de chaque
// tableau est relevée juste avant la réécriture et remise juste après, au même instant.
(() => {
  const d = Object.getOwnPropertyDescriptor(Element.prototype, "innerHTML"), el = document.getElementById("main");
  let last = null;
  Object.defineProperty(el, "innerHTML", {
    configurable: true,
    get() { return d.get.call(this); },
    set(v) {
      if (v === last) return;
      last = v;
      const y = window.scrollY, tw = [...this.querySelectorAll(".tablewrap")].map(e => e.scrollTop);
      d.set.call(this, v);
      this.querySelectorAll(".tablewrap").forEach((e, i) => { if (tw[i]) e.scrollTop = tw[i]; });
      if (y && window.scrollY !== y) window.scrollTo(0, y);
    },
  });
})();

// ------------------------------------------------------------------ navigation
let current = location.hash.slice(1) || "overview";
function show(tab) { current = tab; location.hash = tab; window.scrollTo(0, 0); $$("#nav a").forEach(a => a.classList.toggle("active", a.dataset.tab === tab)); $("#main").innerHTML = `<p class="muted">Chargement…</p>`; render(); }
$$("#nav a").forEach(a => a.onclick = () => show(a.dataset.tab));
const NO_AUTO = new Set(["config", "test", "cutover"]);
// Le rafraîchissement automatique redessine l'onglet : on garde la position de défilement de la page
// et de chaque tableau défilant, sinon ils reviennent en haut toutes les 5 s.
async function render() {
  try { await TABS[current](); } catch (e) { $("#main").innerHTML = `<div class="errbox">${esc(e.message)}</div>`; }
}
async function refreshHeader() {
  try {
    const o = await api("/api/overview");
    $("#hdr-unread").textContent = o.unread;
    const c = $("#hdr-cutover");
    c.textContent = o.throttle.cutover_active ? "FENÊTRE DE BASCULE ACTIVE" : "Hors fenêtre de bascule";
    c.className = "pill" + (o.throttle.cutover_active ? " cut" : "");
    $("#hdr-proxy").textContent = `IMAP source ${o.throttle.imap.active}/${o.throttle.imap.limit}${o.throttle.imap.waiting ? ` (+${o.throttle.imap.waiting} en attente)` : ""} · REST ${o.throttle.rest.active}/${o.throttle.rest.limit} · ${fmtBytes(o.throttle.source_bps || 0)}/s`;
    return o;
  } catch { return null; }
}
setInterval(() => {
  refreshHeader();
  const typing = document.activeElement && ["INPUT", "TEXTAREA", "SELECT"].includes(document.activeElement.tagName);
  if (!NO_AUTO.has(current) && !modalOpen() && !typing) render();
}, 5000);

// ------------------------------------------------------------------ barre de progression
const pbar = (pct, label = "") => `<div class="pbar"><div style="width:${Math.max(0, Math.min(100, pct || 0))}%"></div><span>${label || (pct || 0) + " %"}</span></div>`;
const STATE_BADGE = { "terminé": "done", "en cours": "running", "en file": "queued", "ignoré": "warning", "non lancé": "none" };
const fmtRate = bps => bps ? `${(bps / 1048576).toFixed(1)} Mo/s (${(bps * 3600 / 2 ** 30).toFixed(0)} Go/h)` : "—";
function progressBlock(p) {
  const a = p.autopilot;
  return `<div class="panel">
    <div class="actions" style="justify-content:space-between"><b>Avancement global</b>
      <span class="small muted">${fmtN(p.migrated)}/${fmtN(p.accounts)} comptes · ${fmtBytes(p.done_bytes)} / ${fmtBytes(p.total_bytes)}
      ${p.rate_bps ? ` · ${fmtRate(p.rate_bps)} · fin estimée ${esc((p.eta || "").slice(11, 16))}` : ""}</span></div>
    ${pbar(p.pct, `${p.pct} %`)}
    <div class="small muted">Migration automatique : ${badge(a.status === "running" ? "running" : a.status === "done" ? "done" : a.status === "stopped" ? "warning" : "none")} ${esc(a.message || "")}
      · disque cible : ${fmtBytes(p.free_bytes)} libres</div></div>`;
}

// ------------------------------------------------------------------ migration automatique
const apSel = new Set(), apOpts = { order: "small_first", verify: true, delta: true };
async function tabAutopilot() {
  const p = await api("/api/autopilot"), a = p.autopilot, running = a.status === "running";
  $("#main").innerHTML = `<h1>Migration automatique</h1>
  ${progressBlock(p)}
  <div class="panel">
    ${running ? `<div class="actions"><b>En cours.</b> Rien à faire : la migration passe seule au domaine suivant, vérifie chaque domaine terminé et active le delta.
      <button class="danger" onclick="if(confirm('Arrêter ? Les comptes déjà lancés vont jusqu\'au bout, aucun nouveau domaine ne démarre.'))run(()=>post('/api/autopilot/stop'),'Arrêtée')">Arrêter</button></div>`
    : `<p style="margin-top:0">Cochez les domaines (aucun = <b>tous</b>), puis <b>Démarrer</b>. Ensuite vous pouvez partir : domaine après domaine, ZMIG crée les comptes, copie tout, vérifie, puis passe au suivant, sans rien vous demander.</p>
    <div class="actions">
      <label>Ordre <select id="ap-order" onchange="apOpts.order=this.value">${[["small_first", "petits domaines d'abord"], ["big_first", "gros domaines d'abord"], ["alpha", "alphabétique"]].map(([v, l]) => `<option value="${v}" ${apOpts.order === v ? "selected" : ""}>${l}</option>`).join("")}</select></label>
      <label><input type="checkbox" id="ap-verify" ${apOpts.verify ? "checked" : ""} onchange="apOpts.verify=this.checked"> vérifier chaque domaine</label>
      <label><input type="checkbox" id="ap-delta" ${apOpts.delta ? "checked" : ""} onchange="apOpts.delta=this.checked"> activer le delta</label>
      <button class="primary" onclick="apStart()">Démarrer la migration automatique</button></div>
    <p class="small muted">Sécurité disque : un domaine qui ne tient pas dans l'espace libre est sauté (indiqué ci-dessous). Sous ${p.min_free_gb} Go libres, tout s'arrête proprement.</p>`}
  </div>
  <div class="tablewrap" style="max-height:60vh"><table><tr>${running ? "" : `<th><input type="checkbox" onclick="$$('.apsel').forEach(c=>{c.checked=this.checked;c.checked?apSel.add(c.value):apSel.delete(c.value)})"></th>`}
    <th>Domaine</th><th>État</th><th style="width:30%">Avancement</th><th class="num">Comptes</th><th class="num">Erreurs</th><th class="num">Vérifiés</th><th class="num">Taille</th></tr>
  ${p.domains.map(d => `<tr>${running ? "" : `<td><input type="checkbox" class="apsel" value="${esc(d.domain)}" ${apSel.has(d.domain) ? "checked" : ""} onchange="this.checked?apSel.add(this.value):apSel.delete(this.value)"></td>`}
    <td>${esc(d.domain)}</td><td>${badge(STATE_BADGE[d.state] || "none")} <span class="small muted">${esc(d.state)}</span>${d.reason ? `<div class="small warn">${esc(d.reason)}</div>` : ""}</td>
    <td>${pbar(d.size ? Math.round(100 * d.done_size / d.size) : Math.round(100 * d.migrated / Math.max(1, d.accounts)))}</td>
    <td class="num">${d.migrated}/${d.accounts}${d.running ? ` <span class="small muted">(${d.running} en cours)</span>` : ""}</td>
    <td class="num ${d.errors ? "err" : ""}">${d.errors}</td>
    <td class="num">${d.verified ? `${d.complete} ✔${d.gaps ? ` <span class="err">${d.gaps} ✖</span>` : ""}` : "—"}</td>
    <td class="num">${fmtBytes(d.size)}</td></tr>`).join("")}</table></div>`;
}
function apStart() {
  const domains = [...apSel];
  if (!confirm(`Démarrer la migration automatique de ${domains.length ? domains.length + " domaine(s)" : "TOUS les domaines"} ?\n\nAucune autre confirmation ne sera demandée.`)) return;
  massAction("/api/autopilot/start", { domains, order: apOpts.order, verify: apOpts.verify,
    enable_delta: apOpts.delta }, "Migration automatique démarrée");
}

// ------------------------------------------------------------------ rapport de migration
async function tabReport() {
  const r = await api("/api/report");
  const ok = r.domains.reduce((n, d) => n + d.complete, 0), gaps = r.domains.reduce((n, d) => n + d.gaps, 0);
  $("#main").innerHTML = `<h1>Rapport de migration</h1>
  ${progressBlock(r)}
  <div class="tiles">
    <div class="tile"><div class="v">${fmtN(r.migrated)}/${fmtN(r.accounts)}</div><div class="l">comptes migrés</div></div>
    <div class="tile"><div class="v okc">${fmtN(ok)}</div><div class="l">vérifiés complets</div></div>
    <div class="tile"><div class="v ${gaps ? "err" : ""}">${fmtN(gaps)}</div><div class="l">avec écart</div></div>
    <div class="tile"><div class="v ${r.errors.length ? "err" : ""}">${fmtN(r.errors.length)}</div><div class="l">en erreur</div></div>
    <div class="tile"><div class="v">${fmtBytes(r.done_bytes)}</div><div class="l">migrés sur ${fmtBytes(r.total_bytes)}</div></div>
  </div>
  <div class="actions"><button onclick="run(()=>post('/api/verify'),x=>x.started+' compte(s) en vérification (lecture seule)')">Vérifier tous les comptes migrés</button>
    <span class="small muted">Compare, dossier par dossier, le nombre d'éléments sur la source et sur la cible.</span></div>
  <h2>Par domaine</h2>
  <div class="tablewrap" style="max-height:50vh"><table><tr><th>Domaine</th><th>État</th><th style="width:25%">Avancement</th><th class="num">Migrés</th><th class="num">Complets</th><th class="num">Écarts</th><th class="num">Erreurs</th><th class="num">Taille</th></tr>
  ${r.domains.map(d => `<tr><td>${esc(d.domain)}</td><td>${esc(d.state)}</td>
    <td>${pbar(d.size ? Math.round(100 * d.done_size / d.size) : Math.round(100 * d.migrated / Math.max(1, d.accounts)))}</td>
    <td class="num">${d.migrated}/${d.accounts}</td><td class="num okc">${d.complete || ""}</td>
    <td class="num ${d.gaps ? "err" : ""}">${d.gaps || ""}</td><td class="num ${d.errors ? "err" : ""}">${d.errors || ""}</td>
    <td class="num">${fmtBytes(d.size)}</td></tr>`).join("")}</table></div>
  <h2>Comptes avec écart (${r.problems.length})</h2>
  ${r.problems.length ? `<div class="tablewrap" style="max-height:40vh"><table><tr><th>Compte</th><th>Ce qui manque sur la cible</th><th></th></tr>
  ${r.problems.map(x => `<tr><td class="click" onclick="accDetail(${x.id})">${esc(x.email)}</td>
    <td class="small">${x.error ? `<span class="err">non vérifiable : ${esc(x.error)}</span>` : x.gaps.map(g => `${esc(g.path)} (${esc(g.view)}) : ${g.src} → ${g.tgt}`).join("<br>")}</td>
    <td><button class="small" onclick="run(()=>post('/api/accounts/${x.id}/sync_now'),'Resynchro en file')">Resynchroniser</button>
    <button class="small" onclick="run(()=>post('/api/verify',{ids:[${x.id}]}),'Vérification lancée')">Revérifier</button></td></tr>`).join("")}</table></div>`
    : `<p class="muted">Aucun écart parmi les comptes vérifiés.</p>`}
  <h2>Comptes en erreur (${r.errors.length})</h2>
  ${r.errors.length ? `<div class="tablewrap" style="max-height:40vh"><table><tr><th>Compte</th><th>Erreur</th></tr>
  ${r.errors.map(x => `<tr class="click" onclick="accDetail(${x.id})"><td>${esc(x.email)}</td><td class="small err">${esc((x.error || "").slice(0, 300))}</td></tr>`).join("")}</table></div>`
    : `<p class="muted">Aucun compte en erreur.</p>`}`;
}

// ------------------------------------------------------------------ vue d'ensemble
const PHASE_TAB = { discovery: "discovery", config: "configrep", test: "test", accounts: "accounts", initial: "accounts",
  delta: "delta", services: "services", surveillance: "surveillance", cutover: "cutover" };
async function tabOverview() {
  const o = await refreshHeader() || await api("/api/overview");
  const s = o.summary || {}, d = o.delta, k = o.disk;
  const usedPct = k.total ? 100 - k.free_pct : 0;
  $("#main").innerHTML = `
  <h1>Vue d'ensemble</h1>
  ${progressBlock(await api("/api/autopilot"))}
  ${!o.test_validated ? `<div class="warnbox">La phase de test (3) n'est pas validée : les lancements en masse demanderont une confirmation explicite.</div>` : ""}
  ${o.proxy.blocked ? `<div class="errbox">${o.proxy.blocked} commande(s) IMAP d'écriture BLOQUÉE(S) par le proxy lecture seule (dernière : ${esc(o.proxy.last_blocked?.cmd)} à ${esc(o.proxy.last_blocked?.at)}). Rien n'a été transmis à la source.</div>` : ""}
  ${k.alert ? `<div class="errbox">Espace disque bas sur le site cible : ${k.free_pct} % libre (seuil ${k.alert_pct} %).</div>` : ""}
  <div class="tiles">
    <div class="tile"><div class="v">${fmtN(s.domains)}</div><div class="l">domaines</div></div>
    <div class="tile"><div class="v">${fmtN(s.accounts)}</div><div class="l">comptes (dont ${fmtN(s.system)} système)</div></div>
    <div class="tile"><div class="v">${fmtN(s.resources)}</div><div class="l">resources calendrier</div></div>
    <div class="tile"><div class="v">${fmtN(s.groups)}</div><div class="l">listes / groupes</div></div>
    <div class="tile"><div class="v">${fmtBytes(s.size_bytes)}</div><div class="l">volume source estimé</div></div>
    <div class="tile"><div class="v">${fmtBytes(d.bytes_transferred_total)}</div><div class="l">transféré au total</div></div>
    <div class="tile"><div class="v">${d.up_to_date}/${d.eligible}</div><div class="l">comptes delta à jour</div></div>
    <div class="tile"><div class="v ${d.late || d.error ? "err" : ""}">${d.late} / ${d.error}</div><div class="l">en retard / en erreur</div></div>
  </div>
  <div class="grid g2">
    <div class="panel" style="padding:0">
      ${o.phases.map(p => `<div class="phase" onclick="show('${PHASE_TAB[p.key]}')">
        <div class="num">${p.num}</div><div><div class="t">${esc(p.title)}</div><div class="m">${esc(p.message || "")}</div></div>
        <div class="b">${badge(p.status)}</div></div>`).join("")}
    </div>
    <div>
      <div class="panel"><h3 style="margin-top:0">Throttling vers la source</h3>
        <p>${o.throttle.cutover_active ? `<b class="err">Fenêtre de bascule active</b> : limites relevées.` : `Hors fenêtre de bascule : limites de production appliquées.`}
        <span class="muted small">(mode ${esc(o.throttle.mode)})</span></p>
        <p>Connexions IMAP source : <b>${o.throttle.imap.active}</b> / ${o.throttle.imap.limit} (${o.throttle.imap.waiting} en attente)<br>
        Exports REST source : <b>${o.throttle.rest.active}</b> / ${o.throttle.rest.limit} (${o.throttle.rest.waiting} en attente)</p>
        <p class="small muted">Proxy IMAP lecture seule : 127.0.0.1:${o.proxy.port} — ${o.proxy.active} session(s) active(s), ${fmtN(o.proxy.connections_total)} au total, ${o.proxy.blocked} commande(s) bloquée(s).</p>
      </div>
      <div class="panel"><h3 style="margin-top:0">Workers</h3>
        <p>${o.workers.paused ? `<b class="err">EN PAUSE</b>` : `${o.workers.configured} workers parallèles`} — en cours : <b>${o.jobs.running}</b>, en file : <b>${o.jobs.queued}</b>, nouvel essai : <b>${o.jobs.retry}</b>, en erreur : <b class="${o.jobs.error ? "err" : ""}">${o.jobs.error}</b></p>
      </div>
      <div class="panel"><h3 style="margin-top:0">Espace disque cible</h3>
        <div class="bar ${k.alert ? "alert" : ""}"><div style="width:${usedPct}%"></div></div>
        <p class="small">${fmtBytes(k.free)} libres sur ${fmtBytes(k.total)} (${k.free_pct} %) — ${esc(k.path)}<br>
        TGZ en attente d'import : ${fmtBytes(k.tgz_pending_bytes)} · réservé : ${fmtBytes(k.reserved_bytes)}</p>
      </div>
    </div>
  </div>`;
}

// ------------------------------------------------------------------ configuration
const SITE_FIELDS = [
  ["host", "Adresse IP / hôte"], ["soap_port", "Port SOAP admin", "number"], ["admin_user", "Utilisateur admin (admin@domaine)"],
  ["admin_password", "Mot de passe admin", "password"], ["verify_tls", "Vérifier les certificats TLS", "checkbox"],
  ["imap_port", "Port IMAP", "number"], ["imap_security", "Sécurité IMAP", "select", ["ssl", "starttls", "none"]],
  ["imap_admin_user", "Utilisateur IMAP admin (vide = admin)"], ["imap_admin_password", "Mot de passe IMAP admin (vide = admin)", "password"],
  ["ldap_url", "URL LDAP (vide = ldap://hôte:389)"], ["ldap_starttls", "LDAP StartTLS", "checkbox"],
  ["ldap_bind_dn", "Bind DN LDAP"], ["ldap_password", "Mot de passe LDAP (zmlocalconfig -s zimbra_ldap_password)", "password"],
  ["ldap_base", "Base LDAP (vide = racine)"],
  ["mail_port", "Port HTTPS utilisateur (comptages, test login)", "number"],
];
const TUNING_FIELDS = [
  ["storage_dir", "Répertoire de travail (4,5 To réservés)"], ["reserved_bytes", "Espace réservé (octets)", "number"],
  ["disk_alert_pct", "Alerte disque si libre < (%)", "number"],
  ["workers", "Workers parallèles (comptes simultanés)", "number"], ["max_attempts", "Tentatives max par job", "number"],
  ["imap_max_normal", "Connexions IMAP source max (production)", "number"], ["imap_max_cutover", "Connexions IMAP source max (bascule)", "number"],
  ["rest_max_normal", "Exports REST source max (production)", "number"], ["rest_max_cutover", "Exports REST source max (bascule)", "number"],
  ["cutover_mode", "Mode fenêtre de bascule", "select", ["auto", "on", "off"]],
  ["cutover_start", "Début fenêtre (ex. FRI 18:00)"], ["cutover_end", "Fin fenêtre (ex. MON 08:00)"],
  ["delta_interval_s", "Intervalle delta (s)", "number"],
  ["detect_enabled", "Détecter les comptes qui ont changé (lecture des compteurs de dossiers source)", "checkbox"],
  ["detect_interval_s", "Intervalle de détection (s)", "number"], ["detect_parallel", "Lectures source simultanées pour la détection", "number"],
  ["delta_sweep_min", "Delta de sécurité sans changement détecté toutes les (min)", "number"], ["tgz_delta_interval_s", "Intervalle delta contacts/agenda (s)", "number"],
  ["tgz_overlap_hours", "Chevauchement delta TGZ (h)", "number"], ["tgz_full_every_h", "Export TGZ complet toutes les (h)", "number"],
  ["tgz_types", "Types TGZ"], ["tgz_resolve_initial", "resolve import initial", "select", ["skip", "modify", "replace", "reset"]],
  ["tgz_resolve_delta", "resolve import delta", "select", ["skip", "modify", "replace", "reset"]],
  ["lag_threshold_min", "Seuil « en retard » (min)", "number"],
  ["imapsync_exclude", "imapsync --exclude (regex)"], ["imapsync_extra_args", "Arguments imapsync supplémentaires (options host1 interdites)"],
  ["imapsync_split_min_gb", "Grosse boîte à découper à partir de (Gio, 0 = jamais)", "number"], ["imapsync_split_parts", "imapsync en parallèle par grosse boîte (2-8)", "number"],
  ["imapsync_timeout_initial_h", "Délai max imapsync initial (h)", "number"], ["imapsync_timeout_delta_min", "Délai max imapsync delta (min)", "number"],
  ["sync_system_accounts", "Synchroniser le mail des comptes système (spam/ham…)", "checkbox"],
  ["preserve_zimbra_ids", "Préserver les zimbraId", "checkbox"], ["copy_identities_signatures", "Copier identités / signatures (LDAP)", "checkbox"],
  ["auto_reinject_password", "Ré-injecter automatiquement un mdp changé sur la source", "checkbox"],
  ["align_existing_cos", "Aligner les COS déjà présents sur la cible", "checkbox"],
  ["config_attr_whitelist", "Attributs de config globale à copier", "textarea"], ["server_attr_whitelist", "Attributs serveur à copier", "textarea"],
  ["surveillance_interval_s", "Intervalle surveillance source (s)", "number"], ["services_interval_s", "Intervalle vérif. services (s)", "number"],
  ["delta_summary_interval_min", "Résumé delta toutes les (min)", "number"],
  ["volatile_attrs", "Attributs ignorés par la surveillance (motifs)", "textarea"],
  ["sample_size", "Taille de l'échantillon de comparaison", "number"], ["sample_tolerance", "Tolérance d'écart (messages)", "number"],
];
const NOTIFY_FIELDS = [
  ["webhook_url", "Webhook (Slack / Teams)"], ["smtp_host", "Serveur SMTP"], ["smtp_port", "Port SMTP", "number"],
  ["smtp_starttls", "SMTP StartTLS", "checkbox"], ["smtp_user", "Utilisateur SMTP"], ["smtp_password", "Mot de passe SMTP", "password"],
  ["smtp_from", "Expéditeur"], ["smtp_to", "Destinataire(s)"],
];
function formHtml(section, fields, values) {
  return `<div class="form" data-section="${section}">` + fields.map(([k, label, type = "text", opts]) => {
    const v = values[k]; const id = `f-${section}-${k}`;
    let input;
    if (type === "checkbox") input = `<input type="checkbox" id="${id}" data-k="${k}" ${v ? "checked" : ""}>`;
    else if (type === "select") input = `<select id="${id}" data-k="${k}">${opts.map(o => `<option ${o === v ? "selected" : ""}>${o}</option>`).join("")}</select>`;
    else if (type === "textarea") input = `<textarea id="${id}" data-k="${k}">${esc(v)}</textarea>`;
    else input = `<input type="${type}" id="${id}" data-k="${k}" value="${esc(v)}" ${type === "password" ? `placeholder="${v ? "inchangé" : ""}" autocomplete="new-password"` : ""}>`;
    return `<label for="${id}">${esc(label)}</label>${input}`;
  }).join("") + `</div>`;
}
function readForm(section) {
  const out = {};
  $$(`.form[data-section="${section}"] [data-k]`).forEach(el => {
    out[el.dataset.k] = el.type === "checkbox" ? el.checked : el.value;
  });
  return out;
}
async function tabConfig() {
  const c = await api("/api/settings");
  $("#main").innerHTML = `<h1>Configuration des sites</h1>
  <div class="grid g2">
    <div class="panel"><h2 style="margin-top:0">Site SOURCE <span class="badge s-ok">lecture seule</span></h2>
      <p class="small muted">Utilisé uniquement en lecture : API admin (requêtes Get/Search), LDAP (recherche), IMAP via le proxy local lecture seule, export REST TGZ (GET).</p>
      ${formHtml("source", SITE_FIELDS, c.source)}
      <div class="actions"><button onclick="testSite('source')">Tester la connexion</button></div><div id="test-source"></div></div>
    <div class="panel"><h2 style="margin-top:0">Site CIBLE <span class="badge s-warning">écriture</span></h2>
      <p class="small muted">Toute l'écriture se fait ici : config, comptes, hash de mot de passe (LDAP), imports.</p>
      ${formHtml("target", SITE_FIELDS, c.target)}
      <div class="actions"><button onclick="testSite('target')">Tester la connexion</button></div><div id="test-target"></div></div>
  </div>
  <div class="panel"><h2 style="margin-top:0">Orchestration, throttling et synchronisation</h2>${formHtml("tuning", TUNING_FIELDS, c.tuning)}</div>
  <div class="panel"><h2 style="margin-top:0">Notifications externes (événements critiques)</h2>${formHtml("notify", NOTIFY_FIELDS, c.notify)}
    <div class="actions"><button onclick="run(()=>post('/api/notifications/test'),'Notification de test envoyée')">Envoyer un test</button></div></div>
  <div class="actions"><button class="primary" onclick="saveConfig()">Enregistrer la configuration</button></div>`;
}
async function saveConfig() {
  await run(() => put("/api/settings", { source: readForm("source"), target: readForm("target"), tuning: readForm("tuning"), notify: readForm("notify") }), "Configuration enregistrée");
}
async function testSite(side) {
  const box = $(`#test-${side}`); box.innerHTML = `<p class="muted">Enregistrement puis test en cours…</p>`;
  try {
    // on teste ce qui est saisi : la configuration est enregistrée avant le test
    await put("/api/settings", { source: readForm("source"), target: readForm("target"), tuning: readForm("tuning"), notify: readForm("notify") });
    const r = await post(`/api/sites/${side}/test`);
    box.innerHTML = `<table>${Object.entries(r).map(([k, v]) => `<tr><td>${k.toUpperCase()}</td><td>${yes(v.ok)}</td><td class="small">${esc(v.detail)}</td></tr>`).join("")}</table>`;
  } catch (e) { box.innerHTML = `<div class="errbox">${esc(e.message)}</div>`; }
}

// ------------------------------------------------------------------ 1. découverte
async function tabDiscovery() {
  const d = await api("/api/discovery"); const s = d.summary;
  $("#main").innerHTML = `<h1>1. Découverte du site source ${badge(d.phase.status)}</h1>
  <div class="actions"><button class="primary" onclick="run(()=>post('/api/discovery/run'),'Découverte lancée')">Lancer / relancer la découverte</button>
  <span class="muted small">${esc(d.phase.message)}</span></div>
  <div class="tiles">
    <div class="tile"><div class="v">${s.domains}</div><div class="l">domaines</div></div>
    <div class="tile"><div class="v">${s.accounts}</div><div class="l">comptes</div></div>
    <div class="tile"><div class="v">${s.system}</div><div class="l">dont comptes système</div></div>
    <div class="tile"><div class="v">${s.resources}</div><div class="l">resources</div></div>
    <div class="tile"><div class="v">${s.groups}</div><div class="l">listes / groupes</div></div>
    <div class="tile"><div class="v">${s.aliases}</div><div class="l">alias</div></div>
    <div class="tile"><div class="v">${s.cos}</div><div class="l">COS</div></div>
    <div class="tile"><div class="v">${fmtBytes(s.size_bytes)}</div><div class="l">taille estimée</div></div>
  </div>
  <div class="grid g2">
    <div><h2>Domaines</h2><div class="tablewrap"><table><tr><th>Domaine</th><th>Type</th><th class="num">Comptes</th><th class="num">Taille</th></tr>
      ${d.domains.map(x => `<tr><td>${esc(x.name)}</td><td>${esc(x.type)}</td><td class="num">${x.accounts}</td><td class="num">${fmtBytes(x.size)}</td></tr>`).join("")}</table></div></div>
    <div><h2>Comptes système et resources</h2><div class="tablewrap"><table><tr><th>Compte</th><th>Type</th><th class="num">Taille</th></tr>
      ${d.special.map(x => `<tr><td>${esc(x.email)}</td><td>${esc(x.kind)}</td><td class="num">${fmtBytes(x.size)}</td></tr>`).join("")}</table></div>
      <h2>COS</h2><p>${d.cos.map(c => esc(c.name)).join(", ") || "—"}</p></div>
  </div>
  <h2>Listes de distribution / groupes</h2><div class="tablewrap"><table><tr><th>Liste</th><th>Type</th><th class="num">Membres</th></tr>
  ${d.groups.map(g => `<tr><td>${esc(g.email)}</td><td>${g.dynamic ? "dynamique" : "statique"}</td><td class="num">${g.members}</td></tr>`).join("")}</table></div>`;
}

// ------------------------------------------------------------------ 2. réplication config
async function tabConfigrep() {
  const p = await api("/api/config/report"); const r = p.data.report || {};
  const tbl = (rows, cols) => rows && rows.length ? `<div class="tablewrap"><table><tr>${cols.map(c => `<th>${c[1]}</th>`).join("")}</tr>${rows.map(x => `<tr>${cols.map(c => `<td class="small">${c[0] === "status" ? statusCell(x.status) : esc(x[c[0]])}</td>`).join("")}</tr>`).join("")}</table></div>` : `<p class="muted">—</p>`;
  $("#main").innerHTML = `<h1>2. Réplication de la configuration ${badge(p.status)}</h1>
  <p class="muted">Recrée sur la CIBLE les COS, domaines (et domaines alias) et les paramètres globaux/serveur de la liste blanche, à partir de l'inventaire de la phase 1. Aucun appel au site source.</p>
  <div class="actions"><button class="primary" onclick="run(()=>post('/api/config/replicate'),'Réplication lancée')">Copier la config vers le site distant</button><span class="muted small">${esc(p.message)}</span></div>
  <h2>COS</h2>${tbl(r.cos, [["name", "COS"], ["status", "Résultat"], ["error", "Erreur"]])}
  <h2>Domaines</h2>${tbl(r.domains, [["name", "Domaine"], ["status", "Résultat"], ["notes", "Notes"], ["error", "Erreur"]])}
  <h2>Configuration globale (différences)</h2>${tbl(r.config, [["attr", "Attribut"], ["source", "Source"], ["target", "Cible (avant)"], ["status", "Résultat"]])}
  <h2>Serveur</h2>${tbl(r.servers, [["attr", "Attribut"], ["source", "Source"], ["target", "Cible (avant)"], ["status", "Résultat"]])}`;
}
function statusCell(s) { const k = /erreur/.test(s) ? "error" : /créé|appliqué|aligné/.test(s) ? "done" : "none"; return `<span class="badge s-${k}">${esc(s)}</span>`; }

// ------------------------------------------------------------------ 3. test
let testCheck = null;
async function tabTest() {
  const t = await api("/api/test");
  $("#main").innerHTML = `<h1>3. Phase de test ${badge(t.validated ? "done" : t.phase.status)}</h1>
  ${t.validated ? `<div class="okbox">${esc(t.phase.message)}</div>` : `<div class="warnbox">Obligatoire avant tout lancement en masse : tant qu'elle n'est pas validée ici, chaque lancement en masse affichera un avertissement.</div>`}
  <div class="panel"><h3 style="margin-top:0">Comptes de test (${t.accounts.length})</h3>
    ${t.accounts.length ? `<table><tr><th>Compte</th><th>Création</th><th>Mail</th><th>Contacts/agenda</th><th>Synchro initiale</th></tr>${t.accounts.map(a => `<tr><td>${esc(a.email)}</td><td>${badge(a.create_status)}</td><td>${badge(a.mail_status)}</td><td>${badge(a.tgz_status)}</td><td>${yes(a.initial_done)}</td></tr>`).join("")}</table>` : `<p class="muted">Aucun.</p>`}
    <div class="actions"><input type="text" id="test-q" placeholder="Rechercher un compte…"><button onclick="testSearch()">Rechercher</button></div>
    <div id="test-results"></div>
    <div class="actions"><button class="primary" onclick="run(()=>post('/api/test/run'),'Test lancé : création + mot de passe + synchro initiale')" ${t.accounts.length ? "" : "disabled"}>Lancer le test sur ces comptes</button>
    <button onclick="runCheck()" ${t.accounts.length ? "" : "disabled"}>Vérifier la checklist</button></div>
  </div>
  <div class="panel"><h3 style="margin-top:0">Checklist de validation</h3><div id="test-check">${testCheck ? checkHtml(testCheck) : `<p class="muted">Cliquer sur « Vérifier la checklist » une fois les jobs de test terminés.</p>`}</div></div>
  <div class="panel"><h3 style="margin-top:0">Décision</h3>
    <div class="actions"><input type="text" id="test-note" placeholder="Commentaire (optionnel)" style="flex:1">
    <button class="ok" onclick="validateTest(true)">Valider la phase de test</button><button class="danger" onclick="validateTest(false)">Marquer KO</button></div></div>`;
}
function checkHtml(rows) {
  return `<table><tr><th>Compte</th><th>Créé</th><th>Hash mdp identique</th><th>Login webmail cible</th><th>Mails src / cible</th><th>Contacts</th><th>Agenda</th><th>Tâches</th><th>Erreurs</th></tr>` +
    rows.map(r => {
      const c = r.counts; const cell = k => c ? `${yes(c.ok[k])} ${fmtN(c.source[k])} / ${fmtN(c.target[k])}` : "?";
      return `<tr><td>${esc(r.email)}</td><td>${yes(r.created)}</td><td>${yes(r.password_identical)}</td>
      <td>${yes(r.login_target)}<div class="actions"><input type="password" id="pw-${r.id}" placeholder="mot de passe utilisateur" autocomplete="off" style="width:150px"><button onclick="loginTest(${r.id})">Tester</button></div></td>
      <td>${cell("mail")}</td><td>${cell("contacts")}</td><td>${cell("calendar")}</td><td>${cell("tasks")}</td><td class="small err">${esc(r.errors.join(" ; "))}</td></tr>`;
    }).join("") + `</table><p class="small muted">Le login est testé sur la CIBLE uniquement (un login sur la source modifierait des horodatages). L'identité du hash source/cible prouve que le mot de passe est le même.</p>`;
}
async function testSearch() {
  const q = $("#test-q").value; const r = await api(`/api/accounts?q=${encodeURIComponent(q)}&size=30`);
  $("#test-results").innerHTML = `<table>${r.rows.map(a => `<tr><td><input type="checkbox" class="tsel" value="${a.id}" ${a.is_test ? "checked" : ""}></td><td>${esc(a.email)}</td><td>${esc(a.kind)}</td><td class="num">${fmtBytes(a.size)}</td></tr>`).join("")}</table>
  <div class="actions"><button onclick="setTest()">Définir la sélection comme comptes de test</button></div>`;
}
async function setTest() { const ids = $$(".tsel:checked").map(x => +x.value); await run(() => post("/api/test/select", { ids }), "Comptes de test enregistrés"); }
async function runCheck() { $("#test-check").innerHTML = `<p class="muted">Vérification en cours…</p>`; try { testCheck = await post("/api/test/check"); $("#test-check").innerHTML = checkHtml(testCheck); } catch (e) { $("#test-check").innerHTML = `<div class="errbox">${esc(e.message)}</div>`; } }
async function loginTest(id) { const pw = $(`#pw-${id}`).value; try { const r = await post("/api/test/login", { account_id: id, password: pw }); toast(r.ok ? "Login cible OK" : "Login cible KO", r.ok ? "" : "err"); runCheck(); } catch (e) { toast(e.message, "err"); } }
async function validateTest(ok) { if (!confirm(ok ? "Valider la phase de test ?" : "Marquer la phase de test KO ?")) return; await run(() => post("/api/test/validate", { ok, note: $("#test-note").value }), "Décision enregistrée"); }

// ------------------------------------------------------------------ 4-5. comptes & synchro
const accState = { domain: "", status: "", kind: "", q: "", page: 1 };
// Options conservées entre deux rafraîchissements automatiques (toutes les 5 s) de l'onglet.
const accOpts = { sys: true, res: true, grp: true, chain: false };
async function tabAccounts() {
  const [doms, accs] = await Promise.all([api("/api/domains"),
    api(`/api/accounts?domain=${encodeURIComponent(accState.domain)}&status=${accState.status}&kind=${accState.kind}&q=${encodeURIComponent(accState.q)}&page=${accState.page}&size=100`)]);
  const checked = new Set($$(".dsel:checked").map(x => x.value));
  const pages = Math.max(1, Math.ceil(accs.total / 100));
  $("#main").innerHTML = `<h1>4-5. Comptes &amp; synchronisation</h1>
  <div class="panel">
    <div class="actions">
      ${[["sys", "comptes système"], ["res", "resources"], ["grp", "listes / groupes"], ["chain", "enchaîner la synchro initiale après création"]].map(([k, l]) =>
        `<label><input type="checkbox" id="o-${k}" ${accOpts[k] ? "checked" : ""} onchange="accOpts.${k}=this.checked"> ${l}</label>`).join("")}
    </div>
    <div class="actions">
      <button class="primary" onclick="accAction('create','domains')">Créer les comptes (domaines cochés)</button>
      <button class="primary" onclick="accAction('create','all')">Créer les comptes (tous)</button>
      <button onclick="accAction('initial_sync','domains')">Synchro initiale (domaines cochés)</button>
      <button onclick="accAction('initial_sync','all')">Synchro initiale globale</button>
    </div>
    <p class="small muted">Retry automatique sur échec, aucune validation manuelle une fois un lot lancé. Les connexions à la source sont plafonnées par le throttling (voir Vue d'ensemble).</p>
  </div>
  <h2>Par domaine</h2>
  <div class="tablewrap" style="max-height:40vh"><table><tr><th><input type="checkbox" onclick="$$('.dsel').forEach(c=>c.checked=this.checked)"></th><th>Domaine</th><th>Config</th><th class="num">Comptes</th><th class="num">Créés</th><th class="num">Synchro initiale</th><th class="num">Delta OK</th><th class="num">Erreurs</th><th class="num">Taille</th></tr>
  ${doms.map(d => `<tr><td><input type="checkbox" class="dsel" value="${esc(d.domain)}" ${checked.has(d.domain) ? "checked" : ""}></td>
    <td><a href="#" onclick="accState.domain='${esc(d.domain)}';accState.page=1;render();return false">${esc(d.domain)}</a></td><td>${badge(d.cfg_status)}</td>
    <td class="num">${d.accounts}</td><td class="num">${d.created}</td><td class="num">${d.synced}</td><td class="num">${d.delta_ok}</td>
    <td class="num ${d.create_error + d.sync_error + d.delta_error ? "err" : ""}">${d.create_error + d.sync_error + d.delta_error}</td><td class="num">${fmtBytes(d.size)}</td></tr>`).join("")}</table></div>
  <h2>Comptes (${fmtN(accs.total)})</h2>
  <div class="actions">
    <select id="f-dom" onchange="accState.domain=this.value;accState.page=1;render()"><option value="">Tous les domaines</option>${doms.map(d => `<option ${d.domain === accState.domain ? "selected" : ""}>${esc(d.domain)}</option>`).join("")}</select>
    <select id="f-st" onchange="accState.status=this.value;accState.page=1;render()">${[["", "Tous états"], ["not_created", "Non créés"], ["create_error", "Erreur création"], ["not_synced", "Synchro initiale à faire"], ["synced", "Synchro initiale faite"], ["sync_error", "Erreur synchro"], ["delta_needed", "Delta nécessaire"], ["delta_late", "Delta en retard"], ["delta_error", "Delta en erreur"], ["new", "Nouveaux (source)"], ["test", "Comptes de test"], ["excluded", "Exclus"]].map(([v, l]) => `<option value="${v}" ${v === accState.status ? "selected" : ""}>${l}</option>`).join("")}</select>
    <select id="f-kind" onchange="accState.kind=this.value;accState.page=1;render()">${[["", "Tous types"], ["user", "Utilisateurs"], ["system", "Système"], ["galsync", "GAL sync"], ["resource", "Resources"]].map(([v, l]) => `<option value="${v}" ${v === accState.kind ? "selected" : ""}>${l}</option>`).join("")}</select>
    <input type="text" id="f-q" placeholder="Rechercher…" value="${esc(accState.q)}" onkeydown="if(event.key==='Enter'){accState.q=this.value;accState.page=1;render()}">
    <span class="muted small">page ${accState.page}/${pages}</span>
    <button onclick="accState.page=Math.max(1,accState.page-1);render()">‹</button><button onclick="accState.page=Math.min(${pages},accState.page+1);render()">›</button>
  </div>
  <div class="tablewrap"><table><tr><th>Compte</th><th>Type</th><th class="num">Taille</th><th>Création</th><th>Mdp</th><th>Mail</th><th>Contacts/agenda</th><th>Initiale</th><th>Delta</th><th>Dernier delta OK</th></tr>
  ${accs.rows.map(a => `<tr class="click" onclick="accDetail(${a.id})"><td>${esc(a.email)} ${a.is_new ? `<span class="badge s-warning">nouveau</span>` : ""}${a.excluded ? `<span class="badge s-none">exclu</span>` : ""}</td>
    <td>${esc(a.kind)}</td><td class="num">${fmtBytes(a.size)}</td><td>${badge(a.create_status)}</td><td>${a.create_status === "done" ? yes(a.pwd_synced) : ""}</td>
    <td>${badge(a.mail_status)}</td><td>${badge(a.tgz_status)}</td><td>${yes(a.initial_done)}</td><td>${badge(a.delta_status)}</td><td class="small">${esc(a.delta_last_ok || "")}</td></tr>`).join("")}</table></div>`;
}
function accAction(kind, scope) {
  const domains = $$(".dsel:checked").map(x => x.value);
  if (scope === "domains" && !domains.length) return toast("Cocher au moins un domaine", "err");
  const body = { scope, domains, include_system: $("#o-sys").checked, include_resources: $("#o-res").checked,
    include_groups: $("#o-grp").checked, chain_sync: $("#o-chain").checked };
  const label = kind === "create" ? "Création des comptes" : "Synchro initiale";
  if (!confirm(`${label} — ${scope === "all" ? "TOUS les domaines" : domains.length + " domaine(s)"} ?`)) return;
  massAction(`/api/actions/${kind}`, body, label);
}
async function accDetail(id) {
  const a = await api(`/api/accounts/${id}`);
  openModal(`<h2 style="margin-top:0">${esc(a.email)} <span class="muted small">(${esc(a.kind)}, COS ${esc(a.cos || "—")})</span></h2>
  <div class="actions">
    <button onclick="run(()=>post('/api/accounts/${id}/sync_now'),'Synchro en file').then(()=>accDetail(${id}))">${a.initial_done ? "Delta maintenant" : "Synchro initiale maintenant"}</button>
    <button onclick="run(()=>post('/api/actions/create',{scope:'accounts',ids:[${id}],force:true,confirm_untested:true}),'Création / vérification en file')">(Re)créer / ré-injecter le mdp</button>
    <button onclick="run(()=>post('/api/actions/resync_attrs',{ids:[${id}]}),'Resync des attributs en file')">Re-synchroniser les attributs</button>
    <button onclick="run(()=>post('/api/accounts/${id}/exclude',{excluded:${!a.excluded}}),'OK').then(()=>accDetail(${id}))">${a.excluded ? "Inclure" : "Exclure de la migration"}</button>
  </div>
  <table>
    <tr><td>Création</td><td>${badge(a.create_status)} <span class="err small">${esc(a.create_error || "")}</span></td></tr>
    <tr><td>Mot de passe identique</td><td>${yes(a.pwd_synced)}</td></tr>
    <tr><td>Mail (imapsync)</td><td>${badge(a.mail_status)} ${esc(a.mail_last_sync || "")} — ${fmtN(a.msgs_total)} messages transférés <span class="err small">${esc(a.mail_error || "")}</span></td></tr>
    <tr><td>Contacts / agenda / tâches</td><td>${badge(a.tgz_status)} ${esc(a.tgz_last_sync || "")} <span class="err small">${esc(a.tgz_error || "")}</span></td></tr>
    <tr><td>Delta</td><td>${badge(a.delta_status)} dernier OK ${esc(a.delta_last_ok || "—")}, échecs consécutifs ${a.delta_failures} <span class="err small">${esc(a.delta_error || "")}</span></td></tr>
    <tr><td>État source (détection)</td><td>${mboxState(a.mailbox_state)}
      <button class="small" onclick="run(()=>post('/api/delta/detect',{ids:[${id}]}),'Vérifié').then(()=>accDetail(${id}))">Vérifier maintenant</button></td></tr>
    <tr><td>Alias</td><td>${esc(a.aliases.join(", ") || "—")}</td></tr>
    <tr><td>Total transféré</td><td>${fmtBytes(a.bytes_total)}</td></tr>
  </table>
  <h3>Jobs</h3><table><tr><th>#</th><th>Type</th><th>État</th><th>Essais</th><th>Créé</th><th>Erreur</th></tr>${a.jobs.map(j => `<tr><td>${j.id}</td><td>${esc(j.kind)}</td><td>${badge(j.status)}</td><td>${j.attempts}</td><td class="small">${esc(j.created)}</td><td class="small err">${esc(j.error || "")}</td></tr>`).join("")}</table>
  <h3>Journal du compte</h3><pre>${esc(a.log || "(vide)")}</pre>
  <h3>Logs imapsync</h3><div class="actions">${a.imapsync_logs.map(f => `<button class="small" onclick="showImapLog(${id},'${esc(f)}')">${esc(f)}</button>`).join("") || `<span class="muted">aucun</span>`}</div><pre id="imaplog" style="display:none"></pre>`);
}
async function showImapLog(id, f) { const t = await api(`/api/accounts/${id}/imapsync_log?file=${encodeURIComponent(f)}`); const p = $("#imaplog"); p.style.display = "block"; p.textContent = t; }

// ------------------------------------------------------------------ 6. delta
const signed = n => n === null || n === undefined ? "?" : (n > 0 ? `+${fmtN(n)}` : fmtN(n));
function mboxState(m) {
  if (!m) return `<span class="muted">jamais vérifié</span>`;
  if (m.check_error) return `<span class="err small">illisible : ${esc(m.check_error)}</span>`;
  const st = m.pending ? `<span class="badge s-warning">Delta nécessaire</span>` : `<span class="badge s-ok">À jour</span>`;
  return `${st} source : ${fmtN(m.src_mail)} mails, ${fmtN(m.src_other)} contacts/évén./tâches (vérifié ${esc(m.checked_at || "—")})
    — à la dernière synchro : ${m.synced_mail === null ? "—" : fmtN(m.synced_mail) + " mails"} (${esc(m.synced_at || "jamais")})
    ${m.pending ? `— changé depuis ${esc(m.pending_since || "?")}` : ""}`;
}
async function tabDelta() {
  const d = await api("/api/delta");
  $("#main").innerHTML = `<h1>6. Synchronisation delta continue ${badge(d.enabled ? (d.error ? "error" : "running") : "none")}</h1>
  <div class="panel"><div class="actions">
    <button class="${d.enabled ? "danger" : "primary"}" onclick="run(()=>post('/api/delta',{delta_enabled:${!d.enabled}}))">${d.enabled ? "Désactiver le delta" : "Activer le delta automatique"}</button>
    <label>Intervalle (s) <input type="number" id="d-int" value="${d.interval_s}" style="width:90px"></label><button onclick="run(()=>post('/api/delta',{delta_interval_s:+$('#d-int').value}),'Intervalle enregistré')">Appliquer</button>
    <button onclick="run(()=>post('/api/delta/run'),'Cycle delta lancé')">Lancer un cycle maintenant</button></div>
    <p class="small muted">${d.detect_enabled
      ? `Détection active : toutes les ${d.detect_interval_s} s, ZMIG lit en lecture seule les compteurs de dossiers de chaque boîte source (GetFolderRequest). Un compte dont la boîte a changé depuis sa dernière synchro passe en « Delta nécessaire » et, si le delta automatique est actif, il est synchronisé aussitôt. Les autres reçoivent un delta de sécurité toutes les ${d.sweep_min} min.`
      : `Détection désactivée : rotation sur tous les comptes, les plus en retard d'abord.`}
      Copie : imapsync --usecache (ne copie que ce qui manque) + export TGZ « after: » pour contacts/agenda/tâches. Les suppressions ne sont pas propagées.</p></div>
  <div class="panel"><div class="actions">
    <h2 style="margin:0">Delta nécessaire (${d.pending})</h2>
    <button class="primary" ${d.pending ? "" : "disabled"} onclick="run(()=>post('/api/delta/run_pending'),r=>r.queued+' delta(s) en file')">Delta pour tous les comptes signalés</button>
    <button onclick="run(()=>post('/api/delta/detect'),r=>r.already_running?'Détection déjà en cours':'Détection lancée')">Vérifier maintenant</button>
    <span class="small muted">${d.detect.running ? "détection en cours…" : d.detect.last_run ? `dernière détection ${esc(d.detect.last_run)} : ${d.detect.checked} compte(s) en ${d.detect.duration_s} s${d.detect.errors ? `, <span class="err">${d.detect.errors} illisible(s)</span>` : ""}` : "aucune détection depuis le démarrage"}</span></div>
    <div class="tablewrap" style="max-height:45vh"><table><tr><th>Compte</th><th class="num">Mails source</th><th class="num">Mails à la dernière synchro</th><th class="num">Écart mails</th><th class="num">Écart contacts/agenda</th><th>Changé depuis</th><th>Delta</th><th></th></tr>
    ${d.pending_accounts.map(a => `<tr><td class="click" onclick="accDetail(${a.id})">${esc(a.email)}</td><td class="num">${fmtN(a.src_mail)}</td>
      <td class="num">${a.synced_mail === null ? `<span class="muted">jamais comparé</span>` : fmtN(a.synced_mail)}</td>
      <td class="num">${signed(a.diff_mail)}</td><td class="num">${signed(a.diff_other)}</td><td class="small">${esc(a.pending_since || "")}</td>
      <td>${a.in_progress ? badge("running") : badge(a.delta_status)}</td>
      <td><button class="small" ${a.in_progress ? "disabled" : ""} onclick="run(()=>post('/api/accounts/${a.id}/sync_now'),'Delta en file')">Delta</button></td></tr>`).join("")
      || `<tr><td colspan="8" class="muted">Aucun changement détecté sur la source depuis les dernières synchros.</td></tr>`}</table></div>
    <p class="small muted">« Écart » = différence de nombre d'éléments, qui peut être 0 si un mail a été déplacé, lu ou supprimé : la boîte a quand même changé.</p></div>
  <div class="tiles">
    <div class="tile"><div class="v">${d.eligible}</div><div class="l">comptes en delta</div></div>
    <div class="tile"><div class="v okc">${d.up_to_date}</div><div class="l">à jour</div></div>
    <div class="tile"><div class="v ${d.pending ? "warn" : ""}">${d.pending}</div><div class="l">delta nécessaire</div></div>
    <div class="tile"><div class="v ${d.late ? "err" : ""}">${d.late}</div><div class="l">en retard</div></div>
    <div class="tile"><div class="v ${d.error ? "err" : ""}">${d.error}</div><div class="l">en erreur</div></div>
    <div class="tile"><div class="v">${fmtN(d.last_hour_msgs)}</div><div class="l">mails (dernière heure)</div></div>
    <div class="tile"><div class="v">${fmtN(d.last_hour_items)}</div><div class="l">contacts/événements (1 h)</div></div>
    <div class="tile"><div class="v">${fmtBytes(d.bytes_transferred_total)}</div><div class="l">transféré au total</div></div>
  </div>
  <div class="grid g2">
    <div><h2>En erreur</h2><div class="tablewrap"><table><tr><th>Compte</th><th class="num">Échecs</th><th>Erreur</th></tr>${d.error_accounts.map(a => `<tr class="click" onclick="accDetail(${a.id})"><td>${esc(a.email)}</td><td class="num">${a.failures}</td><td class="small err">${esc(a.error)}</td></tr>`).join("")}</table></div></div>
    <div><h2>En retard</h2><div class="tablewrap"><table><tr><th>Compte</th><th>Dernier delta OK</th></tr>${d.late_accounts.map(a => `<tr class="click" onclick="accDetail(${a.id})"><td>${esc(a.email)}</td><td>${esc(a.last_ok || "jamais")}</td></tr>`).join("")}</table></div></div>
  </div>
  ${d.unknown ? `<h2>Non vérifiables par la détection (${d.unknown}) — delta en rotation</h2><div class="tablewrap" style="max-height:30vh"><table><tr><th>Compte</th><th>Raison</th></tr>${d.unknown_accounts.map(a => `<tr class="click" onclick="accDetail(${a.id})"><td>${esc(a.email)}</td><td class="small muted">${esc(a.error || "relevé trop ancien")}</td></tr>`).join("")}</table></div>` : ""}`;
}

// ------------------------------------------------------------------ 7. services
async function tabServices() {
  const p = await api("/api/services"); const d = p.data || {};
  const side = (name, s) => !s ? `<p class="muted">Pas encore vérifié.</p>` : `
    <p><b>${esc(s.host)}</b> — ping ${yes(s.ping)} <span class="muted small">${esc(s.at)}</span></p>
    ${s.error ? `<div class="warnbox small">${esc(s.error)}</div>` : ""}
    <table><tr><th>Port</th><th>Joignable</th></tr>${Object.entries(s.ports || {}).map(([k, v]) => `<tr><td>${esc(k)}</td><td>${yes(v)}</td></tr>`).join("")}</table>
    <h3>Services Zimbra</h3><table><tr><th>Serveur</th><th>Service</th><th>État</th></tr>${(s.services || []).map(x => `<tr><td class="small">${esc(x.server)}</td><td>${esc(x.service)}</td><td>${x.up ? badge("ok") : `<span class="badge s-error">ARRÊTÉ</span>`}</td></tr>`).join("")}</table>`;
  $("#main").innerHTML = `<h1>7. État des services ${badge(p.status)}</h1>
  <div class="actions"><button class="primary" onclick="run(()=>post('/api/services/check'),'Vérification terminée')">Vérifier maintenant</button><span class="muted small">${esc(p.message)} — source : lecture seule (ping, ports, GetServiceStatusRequest)</span></div>
  <div class="grid g2"><div class="panel"><h2 style="margin-top:0">Source</h2>${side("source", d.source)}</div><div class="panel"><h2 style="margin-top:0">Cible</h2>${side("target", d.target)}</div></div>`;
}

// ------------------------------------------------------------------ 8. surveillance
async function tabSurveillance() {
  const [ch, ov] = await Promise.all([api("/api/changes"), api("/api/overview")]);
  const ph = ov.phases.find(p => p.key === "surveillance");
  const open = ch.filter(c => !c.ack).length;
  $("#main").innerHTML = `<h1>8. Surveillance du site source ${badge(ph.status)}</h1>
  <p class="muted">Scan périodique en lecture seule comparé à l'inventaire de référence (mis à jour à chaque scan). Toute modification déclenche une notification immédiate. ${esc(ph.message)}</p>
  <div class="actions"><button class="primary" onclick="run(()=>post('/api/surveillance/run'),'Scan lancé')">Scanner maintenant</button>
  <button onclick="run(()=>post('/api/surveillance/include_new'),r=>r.queued+' job(s) de création en file')">Inclure les nouveaux comptes / listes (création + synchro)</button>
  <button onclick="run(()=>post('/api/changes/ack',{all:true}),'Modifications marquées comme traitées')" ${open ? "" : "disabled"}>Tout marquer comme traité (${open})</button></div>
  <div class="tablewrap"><table><tr><th>Date</th><th>Type</th><th>Objet</th><th>Nom</th><th>Détails</th><th></th></tr>
  ${ch.map(c => `<tr><td class="small">${esc(c.ts)}</td><td>${badge(c.kind === "deleted" ? "error" : c.kind === "created" ? "warning" : "info").replace(/>[^<]*</, `>${esc(c.kind)}<`)}</td><td>${esc(c.obj_type)}</td><td>${esc(c.obj_name)}</td>
    <td class="small">${Object.entries(c.details || {}).slice(0, 8).map(([k, v]) => `<div><b>${esc(k)}</b> ${typeof v === "object" ? `${esc(v.old)} → ${esc(v.new)}` : esc(v)}</div>`).join("")}</td>
    <td>${c.ack ? `<span class="muted small">traité</span>` : `<button class="small" onclick="run(()=>post('/api/changes/ack',{ids:[${c.id}]}))">Traité</button>`}</td></tr>`).join("") || `<tr><td colspan="6" class="muted">Aucune modification détectée.</td></tr>`}</table></div>`;
}

// ------------------------------------------------------------------ 9. bascule
async function tabCutover() {
  const c = await api("/api/cutover"); const s = c.sample;
  $("#main").innerHTML = `<h1>9. Checklist de bascule finale</h1>
  <div class="warnbox">Bascule guidée : l'outil n'effectue aucune action sur la source ni sur les adresses IP. Les étapes sensibles sont manuelles.</div>
  <div class="grid g2">
    <div class="panel"><h2 style="margin-top:0">Contrôles automatiques</h2>
      ${c.auto.map(a => `<div class="check"><div class="ic">${yes(a.ok)}</div><div>${esc(a.label)}</div></div>`).join("")}
      <div class="actions"><button onclick="run(()=>post('/api/cutover/sample'),'Comparaison lancée (onglet Jobs)')">Comparer un échantillon de comptes (source vs cible)</button>
        <button onclick="if(confirm('Réappliquer sur la CIBLE le statut source (locked, closed…) des comptes non actifs ?\nÀ faire APRÈS le dernier delta : ces comptes ne pourront plus être synchronisés.'))run(()=>post('/api/cutover/apply_status'),r=>r.queued+' compte(s) à remettre au statut source')">Réappliquer les statuts source</button><button onclick="render()">Actualiser</button></div>
    </div>
    <div class="panel"><h2 style="margin-top:0">Étapes manuelles</h2>
      ${c.manual.map(m => `<label class="check"><input type="checkbox" ${m.done ? "checked" : ""} onchange="run(()=>post('/api/cutover/manual',{key:'${m.key}',done:this.checked}))"><div>${esc(m.label)}</div></label>`).join("")}
    </div>
  </div>
  ${s ? `<h2>Échantillon (${s.ok_count}/${s.total} identiques, ${esc(s.at)})</h2><div class="tablewrap"><table><tr><th>Compte</th><th>Mails src/cible</th><th>Contacts</th><th>Agenda</th><th>Tâches</th></tr>
    ${s.rows.map(r => r.error ? `<tr><td>${esc(r.email)}</td><td colspan="4" class="err">${esc(r.error)}</td></tr>` : `<tr><td>${esc(r.email)}</td>${["mail", "contacts", "calendar", "tasks"].map(k => `<td>${yes(r.ok[k])} ${fmtN(r.source[k])} / ${fmtN(r.target[k])}</td>`).join("")}</tr>`).join("")}</table></div>` : ""}
  <h2>Procédure de bascule IP (manuelle)</h2><pre>${esc(c.ip_procedure)}</pre>`;
}

// ------------------------------------------------------------------ notifications / jobs
async function tabNotifications() {
  const n = await api("/api/notifications");
  $("#main").innerHTML = `<h1>Notifications</h1>
  <div class="actions"><button onclick="run(()=>post('/api/notifications/read',{all:true}),'Tout est marqué comme lu')">Tout marquer comme lu</button></div>
  <div class="panel" style="padding:0">${n.map(x => `<div class="notif ${x.read ? "" : "unread"}"><span class="small muted">${esc(x.ts)}</span> ${badge(x.level)} <span class="small muted">${esc(x.category)}</span> <b>${esc(x.title)}</b>${x.message ? `<div class="msg">${esc(x.message)}</div>` : ""}</div>`).join("") || `<p class="muted" style="padding:12px">Aucune notification.</p>`}</div>`;
}
const jobState = { status: "", kind: "" };
async function tabJobs() {
  const [j, ov] = await Promise.all([api(`/api/jobs?status=${jobState.status}&kind=${jobState.kind}`), api("/api/overview")]);
  $("#main").innerHTML = `<h1>Jobs &amp; workers</h1>
  <div class="actions">
    <button class="${ov.workers.paused ? "primary" : "danger"}" onclick="run(()=>post('/api/jobs/pause',{paused:${!ov.workers.paused}}))">${ov.workers.paused ? "Reprendre l'orchestrateur" : "Mettre en pause"}</button>
    <button onclick="run(()=>post('/api/jobs/retry',{kind:jobState.kind}),r=>r.requeued+' job(s) relancé(s)')">Relancer les jobs en erreur</button>
    <button onclick="if(confirm('Annuler les jobs en file ?'))run(()=>post('/api/jobs/cancel',{kind:jobState.kind}),r=>r.cancelled+' job(s) annulé(s)')">Annuler les jobs en file</button>
    <select onchange="jobState.status=this.value;render()">${["", "queued", "running", "retry", "done", "error", "cancelled"].map(s => `<option value="${s}" ${s === jobState.status ? "selected" : ""}>${s ? LABEL[s] : "Tous états"}</option>`).join("")}</select>
    <select onchange="jobState.kind=this.value;render()">${["", "discovery", "config_replicate", "test_pipeline", "create_account", "create_dl", "reinject_password", "initial_sync", "delta_sync", "sample_check", "apply_status"].map(s => `<option ${s === jobState.kind ? "selected" : ""}>${s}</option>`).join("")}</select>
    <span class="muted small">${ov.workers.configured} workers — en cours ${ov.jobs.running}, en file ${ov.jobs.queued}, nouvel essai ${ov.jobs.retry}, erreur ${ov.jobs.error}</span>
  </div>
  <div class="tablewrap"><table><tr><th>#</th><th>Type</th><th>Libellé</th><th>État</th><th class="num">Essais</th><th>Créé</th><th>Fin / prochain essai</th><th>Erreur</th></tr>
  ${j.map(x => `<tr><td>${x.id}</td><td class="small">${esc(x.kind)}</td><td>${esc(x.label)}</td><td>${badge(x.status)}</td><td class="num">${x.attempts}/${x.max_attempts}</td><td class="small">${esc(x.created)}</td><td class="small">${esc(x.status === "retry" ? x.next_run_at : x.finished || "")}</td><td class="small err">${esc(x.error || "")}</td></tr>`).join("")}</table></div>`;
}

const TABS = { overview: tabOverview, autopilot: tabAutopilot, report: tabReport, config: tabConfig, discovery: tabDiscovery, configrep: tabConfigrep, test: tabTest,
  accounts: tabAccounts, delta: tabDelta, services: tabServices, surveillance: tabSurveillance, cutover: tabCutover,
  notifications: tabNotifications, jobs: tabJobs };
if (!TABS[current]) current = "overview";
show(current);
