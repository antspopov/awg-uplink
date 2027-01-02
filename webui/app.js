function $(id) {
  const el = document.getElementById(id);
  if (!el) throw new Error(`Missing element: #${id}`);
  return el;
}

let __busyOverlayCounter = 0;
let __reconnectToastVisible = false;
let __reconnectNoticeVisible = false;

function ensureBusyOverlay() {
  let root = document.getElementById("busyOverlay");
  if (root) return root;
  root = document.createElement("div");
  root.id = "busyOverlay";
  root.className = "busy-overlay hidden";
  root.setAttribute("aria-live", "polite");
  root.innerHTML = `
    <div class="busy-overlay-card" role="status" aria-label="Выполняется">
      <div class="busy-spinner" aria-hidden="true"></div>
      <div class="busy-text" id="busyOverlayText">Выполняется…</div>
    </div>
  `;
  document.body.appendChild(root);
  return root;
}

function showBusyOverlay(text = "Выполняется…") {
  const root = ensureBusyOverlay();
  const label = root.querySelector("#busyOverlayText");
  if (label) label.textContent = text;
  __busyOverlayCounter += 1;
  root.classList.remove("hidden");
}

function hideBusyOverlay() {
  const root = document.getElementById("busyOverlay");
  if (!root) return;
  __busyOverlayCounter = Math.max(0, __busyOverlayCounter - 1);
  if (__busyOverlayCounter === 0) root.classList.add("hidden");
}

function setBusyOverlayText(text = "Выполняется…") {
  const root = document.getElementById("busyOverlay");
  const label = root && root.querySelector("#busyOverlayText");
  if (label) label.textContent = text;
}

async function withBusyOverlay(text, fn) {
  showBusyOverlay(text);
  try {
    return await fn();
  } finally {
    hideBusyOverlay();
  }
}

function basePath() {
  return (window.__AWG_BASE_PATH__ || "/").replace(/\/?$/, "/");
}

const SAVE_NEEDED_TEXT = "Изменения нужно сохранить.";
const SAVE_WATCH = {
  interfaces: { btn: "ifaceSaveBtn", notice: "ifaceSaveNotice" },
  access: { btn: "accessSaveBtn", notice: "accessSaveNotice" },
  tunnels: { btn: "tunnelSettingsSaveBtn", notice: "tunnelSaveNotice" },
  routing: { btn: "geoApplyBtn", notice: "routingSaveNotice" },
  dns: { btn: "dnsApplyBtn", notice: "dnsSaveNotice" },
  notify: { btn: "notifySaveBtn", notice: "notifySaveNotice" },
  cover: { btn: "coverSaveBtn", notice: "coverSaveNotice" },
};
window.__savedPanelForms = window.__savedPanelForms || {};
window.__panelFormLoaded = window.__panelFormLoaded || {};
window.__dialogSaveBaselines = window.__dialogSaveBaselines || {};

function fieldValue(id) {
  const el = document.getElementById(id);
  if (!el) return "";
  if (el.type === "checkbox") return el.checked ? "1" : "0";
  return String(el.value || "");
}

function panelFormIsLoaded(key) {
  if (key === "routing") {
    return Boolean(window.__awgState && window.__awgState.routingFormLoaded);
  }
  return Boolean(window.__panelFormLoaded[key]);
}

function markPanelFormLoaded(key) {
  if (key === "routing") {
    if (window.__awgState) window.__awgState.routingFormLoaded = true;
    return;
  }
  window.__panelFormLoaded[key] = true;
}

function saveFormCanApply(key) {
  return panelFormIsLoaded(key) && saveFormIsDirty(key);
}

function currentSaveSnapshot(key) {
  if (key === "interfaces") {
    let firewall = "";
    try {
      firewall = JSON.stringify(ifaceFirewallSaveBody());
    } catch {
      firewall = "";
    }
    return JSON.stringify({
      egressDev: fieldValue("egressDev"),
      egressIp: fieldValue("egressIp"),
      egressGw: fieldValue("egressGw").trim(),
      ingressDev: fieldValue("ingressDev"),
      ingressIp: fieldValue("ingressIp"),
      ingressGw: fieldValue("ingressGw").trim(),
      firewall,
    });
  }
  if (key === "access") {
    return JSON.stringify({
      ip: fieldValue("accessPublicIp").trim(),
      domain: fieldValue("accessDomain").trim(),
    });
  }
  if (key === "tunnels") {
    return JSON.stringify({
      targets: fieldValue("tunnelHealthTargets").trim(),
      interval: fieldValue("tunnelHealthInterval").trim(),
    });
  }
  if (key === "routing") {
    const state = window.__awgState;
    if (!state) return "";
    return JSON.stringify({
      routeMode: state.routeMode || "",
      persisted: state.persistedRouteMode || "",
      geo: geoSettingsFingerprint(state.geo),
    });
  }
  if (key === "dns") {
    return JSON.stringify({
      upstream: fieldValue("dnsUpstreamTa"),
      dnscrypt: fieldValue("dnsDnscryptTa"),
      watch: fieldValue("dnsAmneziaWatchToggle"),
      lock: fieldValue("dnsTransportLockToggle"),
    });
  }
  if (key === "notify") {
    return JSON.stringify({
      enabled: fieldValue("notifyEnabledToggle"),
      tunnels: fieldValue("notifyAlertTunnels"),
      lists: fieldValue("notifyAlertListErrors"),
      services: fieldValue("notifyAlertServiceErrors"),
    });
  }
  if (key === "cover") {
    return JSON.stringify({
      site: fieldValue("coverSiteName"),
      title: fieldValue("coverTitle"),
      html: fieldValue("coverHtml"),
      favicon: coverFaviconPayload ? "new" : "",
    });
  }
  return "";
}

function saveFormIsDirty(key) {
  if (!panelFormIsLoaded(key) && key !== "routing") return false;
  if (key === "routing") {
    const state = window.__awgState;
    if (!state || !state.routingFormLoaded) return false;
    if ((state.routeMode || "") !== (state.persistedRouteMode || "")) return true;
    if (state.routeMode !== "georouting") return false;
    return geoSettingsFingerprint(state.geo) !== state.savedGeoFingerprint;
  }
  const saved = window.__savedPanelForms[key];
  if (typeof saved !== "string") return false;
  return currentSaveSnapshot(key) !== saved;
}

function setSaveNeeded(key, needed) {
  const spec = SAVE_WATCH[key];
  if (!spec) return;
  const btn = document.getElementById(spec.btn);
  const notice = document.getElementById(spec.notice);
  if (btn) btn.classList.toggle("btn--save-needed", Boolean(needed));
  if (notice) {
    notice.hidden = !needed;
    notice.textContent = SAVE_NEEDED_TEXT;
  }
}

function syncSaveButtonEnabled(key) {
  const spec = SAVE_WATCH[key];
  if (!spec) return;
  const btn = document.getElementById(spec.btn);
  if (!btn) return;
  if (key === "routing") {
    if (!panelFormIsLoaded("routing")) btn.disabled = true;
    return;
  }
  btn.disabled = !saveFormCanApply(key);
}

function refreshSaveNeeded(key) {
  const dirty = saveFormIsDirty(key);
  setSaveNeeded(key, dirty);
  syncSaveButtonEnabled(key);
}

function captureSaveSnapshot(key) {
  if (key !== "dns" && key !== "routing") {
    window.__savedPanelForms[key] = currentSaveSnapshot(key);
  }
  if (key === "dns") {
    window.__savedPanelForms[key] = currentSaveSnapshot(key);
    window.__dnsPanelDirty = false;
  }
  markPanelFormLoaded(key);
  setSaveNeeded(key, false);
  syncSaveButtonEnabled(key);
}

const DIALOG_SAVE = {
  ifacePort: {
    btn: "ifacePortModalSaveBtn",
    fields: ["ifacePortModalInput"],
    snapshot: () => fieldValue("ifacePortModalInput").trim(),
  },
  import: {
    btn: "importModalSaveBtn",
    fields: ["confText"],
    snapshot: () => fieldValue("confText"),
  },
  mtpUser: {
    btn: "mtpUserSaveBtn",
    fields: ["mtpUserName", "mtpUserSecret"],
    snapshot: () =>
      JSON.stringify({
        name: fieldValue("mtpUserName").trim(),
        secret: fieldValue("mtpUserSecret").trim(),
      }),
  },
  mtpConfig: {
    btn: "mtpConfigSaveBtn",
    fields: ["mtpConfigText"],
    snapshot: () => fieldValue("mtpConfigText"),
  },
  geoList: {
    btn: "geoListSaveBtn",
    fields: ["geoListText"],
    snapshot: () => fieldValue("geoListText"),
  },
  netplan: {
    btn: "netplanSaveBtn",
    fields: ["netplanText"],
    snapshot: () => fieldValue("netplanText"),
  },
  panelAdmin: {
    btn: "panelAdminSaveBtn",
    fields: ["panelAdminUsername", "panelAdminPassword"],
    snapshot: () =>
      JSON.stringify({
        mode: typeof panelAdminModalMode === "string" ? panelAdminModalMode : "",
        user: fieldValue("panelAdminUsername").trim(),
        pass: fieldValue("panelAdminPassword"),
      }),
  },
  amneziaUser: {
    btn: "amneziaUserSaveBtn",
    fields: ["amneziaUserName", "amneziaUserContainer"],
    snapshot: () =>
      JSON.stringify({
        mode: typeof amneziaUserModalMode === "string" ? amneziaUserModalMode : "",
        name: fieldValue("amneziaUserName").trim(),
        container: fieldValue("amneziaUserContainer"),
      }),
  },
};

function dialogSaveIsDirty(key) {
  const baseline = window.__dialogSaveBaselines[key];
  if (typeof baseline !== "string") return false;
  const spec = DIALOG_SAVE[key];
  if (!spec) return false;
  return spec.snapshot() !== baseline;
}

function refreshDialogSave(key) {
  const spec = DIALOG_SAVE[key];
  if (!spec) return;
  const btn = document.getElementById(spec.btn);
  if (btn) btn.disabled = !dialogSaveIsDirty(key);
}

function captureDialogSave(key) {
  const spec = DIALOG_SAVE[key];
  if (!spec) return;
  window.__dialogSaveBaselines[key] = spec.snapshot();
  refreshDialogSave(key);
}

function initDialogSaveWatchers() {
  for (const [key, spec] of Object.entries(DIALOG_SAVE)) {
    const bump = () => refreshDialogSave(key);
    for (const id of spec.fields) {
      const el = document.getElementById(id);
      if (!el) continue;
      el.addEventListener("input", bump);
      el.addEventListener("change", bump);
    }
    refreshDialogSave(key);
  }
}

function refreshAllSaveNeeded() {
  for (const key of Object.keys(SAVE_WATCH)) refreshSaveNeeded(key);
}

function initSaveWatchers() {
  const roots = {
    interfaces: "screen-interfaces",
    access: "screen-access",
    tunnels: "screen-tunnels",
    dns: "screen-dns",
    notify: "screen-notify",
    cover: "screen-cover",
  };
  for (const [key, id] of Object.entries(roots)) {
    const root = document.getElementById(id);
    if (!root) continue;
    const bump = () => refreshSaveNeeded(key);
    root.addEventListener("input", bump);
    root.addEventListener("change", bump);
  }
}

function applyAppVersionLabels(metricsVersion) {
  const fromWindow =
    typeof window.__AWG_APP_VERSION__ === "string" ? window.__AWG_APP_VERSION__.trim() : "";
  const fromMetrics =
    typeof metricsVersion === "string" && metricsVersion.trim() ? metricsVersion.trim() : "";
  const v = fromMetrics || fromWindow;
  const label = v ? `Версия ${v}` : "";
  const foot = document.getElementById("footerAppVersion");
  if (foot) foot.textContent = label;
}

let __updateBranchDirty = false;
let __updateBranchSaving = false;

function normalizeUpdateChannel(channel) {
  const v = String(channel || "").trim().toLowerCase();
  return v === "dev" || v === "develop" ? "dev" : "main";
}

function applyUpdateBranchChoice(channel) {
  const sel = document.getElementById("footerUpdateBranch");
  if (!sel || __updateBranchDirty || __updateBranchSaving) return;
  const next = normalizeUpdateChannel(channel);
  if (sel.value !== next) sel.value = next;
}

function showFooterUpdateError(text) {
  const el = document.getElementById("footerUpdateError");
  if (!el) return;
  const msg = String(text || "").trim();
  el.textContent = msg;
  el.classList.toggle("hidden", !msg);
}

function initUpdateBranchChoice() {
  const sel = document.getElementById("footerUpdateBranch");
  if (!sel) return;
  sel.addEventListener("change", async () => {
    const next = normalizeUpdateChannel(sel.value);
    sel.value = next;
    __updateBranchDirty = true;
    __updateBranchSaving = true;
    try {
      await postJson("/api/update/branch", { branch: next });
      toast("Ветка обновления сохранена.", "ok");
      if (window.__awgState) await refreshSystemMetrics(window.__awgState);
    } catch (e) {
      const msg = String((e && e.message) || e || "не удалось сохранить ветку");
      toast(msg, "err", 7000);
      showFooterUpdateError(msg);
    } finally {
      __updateBranchSaving = false;
      __updateBranchDirty = false;
    }
  });
}

/** Session expired or missing: return to the public cover, not the login form. */
function redirectToWebUiLogin() {
  window.location.href = basePath();
}

function fmtBytesPerSec(n) {
  const v = Number(n) || 0;
  if (v < 1024) return `${v.toFixed(0)} B/s`;
  if (v < 1024 * 1024) return `${(v / 1024).toFixed(1)} KB/s`;
  if (v < 1024 * 1024 * 1024) return `${(v / (1024 * 1024)).toFixed(1)} MB/s`;
  return `${(v / (1024 * 1024 * 1024)).toFixed(2)} GB/s`;
}

function fmtBytes(n) {
  const v = Number(n) || 0;
  if (v < 1024) return `${v.toFixed(0)} B`;
  if (v < 1024 * 1024) return `${(v / 1024).toFixed(1)} KB`;
  if (v < 1024 * 1024 * 1024) return `${(v / (1024 * 1024)).toFixed(1)} MB`;
  return `${(v / (1024 * 1024 * 1024)).toFixed(2)} GB`;
}

function fmtUptime(sec) {
  const s = Math.max(0, Number(sec) || 0);
  const d = Math.floor(s / 86400);
  const h = Math.floor((s % 86400) / 3600);
  const m = Math.floor((s % 3600) / 60);
  if (d > 0) return `${d}д ${h}ч ${m}м`;
  if (h > 0) return `${h}ч ${m}м`;
  return `${m}м`;
}

function fmtUnixLocal(ts) {
  const n = Number(ts);
  if (!n || Number.isNaN(n)) return "";
  try {
    return new Date(n * 1000).toLocaleString();
  } catch {
    return String(ts);
  }
}

function setOptions(selectEl, options, preferred) {
  selectEl.innerHTML = "";
  for (const opt of options) {
    const o = document.createElement("option");
    o.value = opt.value;
    o.textContent = opt.label;
    selectEl.appendChild(o);
  }
  if (preferred) {
    const found = options.find((o) => o.value === preferred);
    if (found) selectEl.value = preferred;
  }
}

const OVERVIEW_STATUS_MAP = {
  egressStatus: "ovEgressStatus",
  ingressStatus: "ovIngressStatus",
  tunnel1Status: "ovTunnel1Status",
  tunnel2Status: "ovTunnel2Status",
  tunnelFailoverStatus: "ovTunnelFailoverStatus",
  routingModeStatus: "ovRoutingStatus",
  geoRoutingStatus: "ovGeoStatus",
  geoIpReadyStatus: "ovGeoIpStatus",
  geoDomainReadyStatus: "ovGeoDomainStatus",
  dnsHealthOverallStatus: "ovDnsStatus",
  notifyServiceStatus: "ovNotifyStatus",
  mtprotoServiceStatus: "ovMtprotoStatus",
  amneziaServiceStatus: "ovAmneziaStatus",
};

function applyStatusToRoot(rootId, kind, text) {
  const root = document.getElementById(rootId);
  if (!root) return;
  const dot = root.querySelector(".dot");
  const statusText = root.querySelector(".status-text");
  if (!dot || !statusText) return;
  dot.classList.remove("dot--unknown", "dot--ok", "dot--warn", "dot--bad", "dot--muted");
  dot.classList.add(kind);
  statusText.textContent = text;
}

function mirrorOverviewStatus(sourceId, kind, text) {
  const dest = OVERVIEW_STATUS_MAP[sourceId];
  if (dest) applyStatusToRoot(dest, kind, text);
}

function setTunnelLineStatus(tunnelId, kind, text) {
  applyStatusToRoot(`${tunnelId}Status`, kind, text);
  mirrorOverviewStatus(`${tunnelId}Status`, kind, text);
}

function setTunnelPingLine(tunnelId, text, kind) {
  const el = document.querySelector(`.tunnel-ping-line[data-tunnel-id="${tunnelId}"]`);
  if (!el) return;
  el.textContent = text || "";
  el.classList.remove("is-bad", "is-ok", "is-warn");
  if (kind) el.classList.add(kind);
}

function setTunnelFailoverStatus(kind, text) {
  const root = $("tunnelFailoverStatus");
  if (root) {
    const dot = root.querySelector(".dot");
    const statusText = $("tunnelFailoverStatusText") || root.querySelector(".status-text");
    if (dot) {
      dot.classList.remove("dot--unknown", "dot--ok", "dot--warn", "dot--bad", "dot--muted");
      dot.classList.add(kind);
    }
    if (statusText) statusText.textContent = text;
  }
  mirrorOverviewStatus("tunnelFailoverStatus", kind, text);
}

function setStatusById(rootId, kind, text) {
  applyStatusToRoot(rootId, kind, text);
  mirrorOverviewStatus(rootId, kind, text);
}

function setHealthRowStatus(statusId, kind, text) {
  setStatusById(statusId, kind, text);
  const root = document.getElementById(statusId);
  if (!root) return;
  const row = root.closest(".mt-health-row");
  if (!row) return;
  row.classList.remove(
    "mt-health-row--ok",
    "mt-health-row--warn",
    "mt-health-row--bad",
    "mt-health-row--unknown",
    "mt-health-row--muted"
  );
  const tone = kind.replace(/^dot--/, "");
  if (tone === "ok" || tone === "warn" || tone === "bad" || tone === "unknown" || tone === "muted") {
    row.classList.add(`mt-health-row--${tone}`);
  }
}

function systemdStateRu(s) {
  const x = String(s || "").trim().toLowerCase();
  if (x === "active") return "активен";
  if (x === "inactive") return "не активен";
  if (x === "enabled") return "включён";
  if (x === "disabled") return "выключен";
  if (x === "failed") return "ошибка";
  if (x === "unknown") return "неизвестно";
  if (!x) return "неизвестно";
  return String(s);
}

function ruUsersCount(n) {
  const k = Math.abs(Number(n) || 0);
  const mod10 = k % 10;
  const mod100 = k % 100;
  if (mod10 === 1 && mod100 !== 11) return `${k} пользователь`;
  if (mod10 >= 2 && mod10 <= 4 && (mod100 < 10 || mod100 >= 20)) return `${k} пользователя`;
  return `${k} пользователей`;
}

/** Список причин, почему masking_health.ok === false (для текста в шапке карточки). */
function maskingIssueSummaryLines(mh) {
  const issues = [];
  const epOk = mh.endpoint_ok === true || String(mh.endpoint_status || "").toUpperCase() === "OK";
  if (!epOk) issues.push("конечная точка недоступна");
  const ngx = mh.nginx || {};
  if (ngx.ok === false) issues.push("Nginx не в норме");
  const tm = mh.health_timer || {};
  if (tm.ok === false) issues.push("таймер health не в норме");
  if (mh.mask_port_open_local === false) issues.push("локальный порт маскировки недоступен");
  return issues;
}

function maskingIssueSummaryText(mh) {
  const issues = maskingIssueSummaryLines(mh);
  return issues.length ? issues.join(" · ") : "не все проверки пройдены (см. строки ниже)";
}

const AMNEZIA_DNS_MISSING_MSG =
  "Отсутствует сервис AmneziaDNS — установите его на экране AmneziaVPN.";
const AMNEZIA_DNS_GEO_HINT = "Отсутствует сервис AmneziaDNS смотри настройку DNS";

function isValidIpv4(ip) {
  const p = String(ip || "").trim().split(".");
  if (p.length !== 4) return false;
  return p.every((n) => /^\d+$/.test(n) && Number(n) >= 0 && Number(n) <= 255);
}

function cidrPrefixLen(cidr) {
  const c = String(cidr || "").trim();
  if (!c.includes("/")) return null;
  const pfx = Number(c.split("/")[1]);
  if (!Number.isInteger(pfx) || pfx < 0 || pfx > 32) return null;
  return pfx;
}

function guessGateway(ip, cidr = "") {
  const pfx = cidrPrefixLen(cidr);
  // /32 и /31 не содержат отдельный шлюз: его нельзя угадать как x.x.x.1.
  if (pfx !== null && pfx >= 31) return "";
  const m = String(ip || "").match(/^(\d+)\.(\d+)\.(\d+)\.(\d+)$/);
  if (!m) return "";
  return `${m[1]}.${m[2]}.${m[3]}.1`;
}

function ipv4MetaForDevice(ifaces, devName, ip) {
  const dev = ifaces.find((d) => d.name === devName);
  if (!dev) return null;
  const infos = Array.isArray(dev.ipv4_info) ? dev.ipv4_info : [];
  return infos.find((x) => x && x.ip === ip) || null;
}

function gatewayFitsSubnet(gw, cidr) {
  const g = String(gw || "").trim();
  const c = String(cidr || "").trim();
  if (!g || !c || !c.includes("/")) return false;
  const [netIp, pfxRaw] = c.split("/");
  const pfx = Number(pfxRaw);
  if (!Number.isInteger(pfx) || pfx < 0 || pfx > 32) return false;
  const toInt = (ip) => {
    const p = String(ip).split(".").map((n) => Number(n));
    if (p.length !== 4 || p.some((n) => !Number.isInteger(n) || n < 0 || n > 255)) return null;
    return ((p[0] << 24) >>> 0) + ((p[1] << 16) >>> 0) + ((p[2] << 8) >>> 0) + (p[3] >>> 0);
  };
  const gwInt = toInt(g);
  const ipInt = toInt(netIp);
  if (gwInt == null || ipInt == null) return false;
  const mask = pfx === 0 ? 0 : ((0xffffffff << (32 - pfx)) >>> 0);
  return (gwInt & mask) === (ipInt & mask);
}

function gatewayAcceptable(gw, cidr, suggested) {
  const current = String(gw || "").trim();
  if (!isValidIpv4(current)) return false;
  if (suggested && current === suggested) return true;
  if (gatewayFitsSubnet(current, cidr)) return true;
  const pfx = cidrPrefixLen(cidr);
  // Off-link шлюз: адрес /32 или /31, шлюз в другой сети, но на том же интерфейсе.
  if (pfx !== null && pfx >= 31) return true;
  return false;
}

function autoFillGateway(gwInput, selectedIp, selectedMeta = null) {
  const cidr = selectedMeta && selectedMeta.cidr ? selectedMeta.cidr : "";
  const auto = (selectedMeta && selectedMeta.suggested_gw) || guessGateway(selectedIp, cidr);
  const current = gwInput.value.trim();
  const prevAuto = gwInput.dataset.autoValue || "";
  const untouched = current === "" || current === prevAuto;
  const invalid = current !== "" && !gatewayAcceptable(current, cidr, auto);
  if (untouched || invalid) {
    gwInput.value = auto;
  }
  gwInput.dataset.autoValue = auto;
}

function ipv4OptionsForDevice(ifaces, devName) {
  const dev = ifaces.find((d) => d.name === devName);
  const infos = dev && Array.isArray(dev.ipv4_info) ? dev.ipv4_info : [];
  if (infos.length > 0) {
    return infos.map((it) => ({
      value: it.ip,
      label: it.cidr || it.ip,
    }));
  }
  const ips = dev ? dev.ipv4 : [];
  if (ips.length === 0) return [{ value: "", label: "(нет IPv4)" }];
  return ips.map((ip) => ({ value: ip, label: ip }));
}

function initSelectPairs(devId, ipId, gwId, ifaces, preferredDev) {
  const devSel = $(devId);
  const ipSel = $(ipId);
  const gwInput = $(gwId);

  const devOpts = ifaces.map((d) => ({ value: d.name, label: d.name }));
  setOptions(devSel, devOpts, preferredDev || (devOpts[0] ? devOpts[0].value : ""));

  setOptions(ipSel, ipv4OptionsForDevice(ifaces, devSel.value));
  autoFillGateway(gwInput, ipSel.value, ipv4MetaForDevice(ifaces, devSel.value, ipSel.value));

  devSel.addEventListener("change", () => {
    setOptions(ipSel, ipv4OptionsForDevice(ifaces, devSel.value));
    autoFillGateway(gwInput, ipSel.value, ipv4MetaForDevice(ifaces, devSel.value, ipSel.value));
  });
  ipSel.addEventListener("change", () => {
    autoFillGateway(gwInput, ipSel.value, ipv4MetaForDevice(ifaces, devSel.value, ipSel.value));
  });
}

function openTunnelImportModal() {
  const ov = $("importModalOverlay");
  ov.classList.remove("hidden");
  ov.setAttribute("aria-hidden", "false");
  resetTunnelQrScanUi();
  $("confText").focus();
}

function closeTunnelImportModal() {
  stopTunnelQrScan();
  const ov = $("importModalOverlay");
  ov.classList.add("hidden");
  ov.setAttribute("aria-hidden", "true");
}

function initWebUiUpdateBanner() {
  const overlay = $("webuiUpdateModalOverlay");
  const applyBtn = $("webuiUpdateModalApplyBtn");
  const blockedHint = $("webuiUpdateBlockedHint");

  function syncApplyEnabled() {
    const inf = window.__awgUpdateInfo || {};
    const err = String(inf.checkError || "").trim();
    const ok = Boolean(inf.canApply) && !err;
    applyBtn.disabled = !ok;
    const parts = [];
    if (err) parts.push(`Проверка версии: ${err}`);
    if (!inf.canApply && inf.blocked) parts.push(inf.blocked);
    if (parts.length) {
      blockedHint.textContent = parts.join(" ");
      blockedHint.hidden = false;
    } else {
      blockedHint.textContent = "";
      blockedHint.hidden = true;
    }
  }

  function renderWebUiUpdateChanges(inf) {
    const labelEl = $("webuiUpdateChangesLabel");
    const box = $("webuiUpdateChanges");
    if (!labelEl || !box) return;
    const changelog = String((inf && inf.changelog) || "").trim();
    const commits = Array.isArray(inf && inf.commits) ? inf.commits : [];
    box.textContent = "";
    box.classList.add("hidden");
    labelEl.hidden = true;
    if (changelog) {
      labelEl.hidden = false;
      box.classList.remove("hidden");
      box.textContent = changelog;
      return;
    }
    if (commits.length) {
      labelEl.hidden = false;
      const cur = String((inf && inf.current) || "").trim();
      const lat = String((inf && inf.latest) || "").trim();
      labelEl.textContent =
        cur && lat
          ? `Коммиты (${cur} → ${lat}, ${commits.length})`
          : commits.length > 1
            ? `Коммиты (${commits.length})`
            : "Коммит";
      box.classList.remove("hidden");
      box.classList.remove("webui-update-changes--pre");
      for (const c of commits) {
        const row = document.createElement("div");
        row.className = "webui-update-commit";
        const sha = String(c.sha || "").trim();
        const msg = String(c.message || "").trim();
        row.textContent = "";
        const msgSpan = document.createElement("span");
        msgSpan.textContent = msg || "—";
        row.appendChild(msgSpan);
        if (sha) {
          row.appendChild(document.createTextNode(" "));
          const code = document.createElement("code");
          code.textContent = sha;
          row.appendChild(code);
        }
        box.appendChild(row);
      }
    }
  }

  function openWebUiUpdateModal() {
    const inf = window.__awgUpdateInfo || {};
    $("webuiUpdateCurrentVer").textContent = inf.current || "—";
    $("webuiUpdateLatestVer").textContent = inf.latest || "—";
    $("webuiUpdateRepoLabel").textContent = inf.repo || "—";
    $("webuiUpdateBranchLabel").textContent = inf.branch || "main";
    const changesLabel = $("webuiUpdateChangesLabel");
    if (changesLabel) changesLabel.textContent = "Изменения";
    renderWebUiUpdateChanges(inf);
    syncApplyEnabled();
    overlay.classList.remove("hidden");
    overlay.setAttribute("aria-hidden", "false");
    applyBtn.focus();
  }

  function closeWebUiUpdateModal() {
    overlay.classList.add("hidden");
    overlay.setAttribute("aria-hidden", "true");
  }

  $("updateNoticeDetailsBtn").addEventListener("click", openWebUiUpdateModal);
  $("webuiUpdateModalCloseBtn").addEventListener("click", closeWebUiUpdateModal);
  $("webuiUpdateModalCancelBtn").addEventListener("click", closeWebUiUpdateModal);
  overlay.addEventListener("click", (ev) => {
    if (ev.target && ev.target.id === "webuiUpdateModalOverlay") closeWebUiUpdateModal();
  });
  document.addEventListener("keydown", (ev) => {
    if (ev.key === "Escape" && !overlay.classList.contains("hidden")) closeWebUiUpdateModal();
  });

  $("webuiUpdateModalApplyBtn").addEventListener("click", async () => {
    if (applyBtn.disabled) return;
    closeWebUiUpdateModal();
    try {
      await withBusyOverlay("Загрузка и обновление (это может занять несколько минут)…", async () => {
        await postJsonAwaitTask("/api/update/start", {}, 50 * 60 * 1000);
      });
      toast("Обновление завершено. Панель перезапускается…", "ok", 4500);
      const oldUrl = currentPanelUrl();
      const host = location.hostname;
      setTimeout(async () => {
        const candidates = [oldUrl, panelHttpsUrl(host, 443), panelHttpsUrl(host, 5000)];
        for (const url of candidates) {
          if (await panelAddressAnswers(url)) {
            if (url !== oldUrl) window.location.replace(url);
            else window.location.reload();
            return;
          }
        }
        showPanelMoveError("После обновления панель не ответила ни на старом, ни на новом адресе.");
      }, 6500);
    } catch (e) {
      const msg = String((e && e.message) || e || "ошибка");
      showFooterUpdateError(msg);
      if (/fetch|network|failed/i.test(msg)) {
        toast("Соединение прервалось — если обновление уже шло, подождите и обновите страницу (F5).", "warn", 7000);
      } else {
        toast(msg, "err", 9000);
      }
    }
  });
}

function escapeHtml(text) {
  return String(text || "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function shortClientId(id) {
  const s = String(id || "");
  if (s.length <= 12) return s;
  return `${s.slice(0, 6)}…${s.slice(-4)}`;
}

let amneziaUserModalMode = "create";
let amneziaRenameTarget = null;
let amneziaStateCache = null;
const AMNEZIA_ROUTE_OPTIONS = [
  { value: "common", label: "Как на шлюзе" },
  { value: "egress", label: "Через egress" },
  { value: "tunnel", label: "Через туннель" },
  { value: "geo", label: "Геомаршрутизация" },
];

function closeModal(overlayId) {
  const overlay = document.getElementById(overlayId);
  if (!overlay) return;
  overlay.classList.add("hidden");
  overlay.setAttribute("aria-hidden", "true");
}

function openModal(overlayId) {
  const overlay = document.getElementById(overlayId);
  if (!overlay) return;
  overlay.classList.remove("hidden");
  overlay.setAttribute("aria-hidden", "false");
}

let deleteConfirmResolve = null;

function finishDeleteConfirm(confirmed) {
  const overlay = document.getElementById("deleteConfirmOverlay");
  if (overlay) {
    overlay.classList.add("hidden");
    overlay.setAttribute("aria-hidden", "true");
  }
  const resolve = deleteConfirmResolve;
  deleteConfirmResolve = null;
  if (typeof resolve === "function") resolve(Boolean(confirmed));
}

function confirmDelete({ title, text, confirmLabel = "Удалить" }) {
  return new Promise((resolve) => {
    if (deleteConfirmResolve) finishDeleteConfirm(false);
    deleteConfirmResolve = resolve;
    $("deleteConfirmTitle").textContent = title || "Удаление";
    $("deleteConfirmText").textContent = text || "";
    $("deleteConfirmOkBtn").textContent = confirmLabel || "Удалить";
    const overlay = $("deleteConfirmOverlay");
    overlay.classList.remove("hidden");
    overlay.setAttribute("aria-hidden", "false");
    $("deleteConfirmCancelBtn").focus();
  });
}

function initDeleteConfirm() {
  $("deleteConfirmCloseBtn").addEventListener("click", () => finishDeleteConfirm(false));
  $("deleteConfirmCancelBtn").addEventListener("click", () => finishDeleteConfirm(false));
  $("deleteConfirmOkBtn").addEventListener("click", () => finishDeleteConfirm(true));
  $("deleteConfirmOverlay").addEventListener("click", (ev) => {
    if (ev.target && ev.target.id === "deleteConfirmOverlay") finishDeleteConfirm(false);
  });
  document.addEventListener("keydown", (ev) => {
    if (ev.key !== "Escape") return;
    const overlay = document.getElementById("deleteConfirmOverlay");
    if (!overlay || overlay.classList.contains("hidden")) return;
    ev.preventDefault();
    finishDeleteConfirm(false);
  });
}

function overlayIsOpen(id) {
  const overlay = document.getElementById(id);
  return Boolean(overlay && !overlay.classList.contains("hidden"));
}

function openDialogWithDefaultAction() {
  if (overlayIsOpen("deleteConfirmOverlay")) return document.getElementById("deleteConfirmOverlay");
  const overlayIds = [
    "mtpInstallWarnOverlay",
    "panelAdminModalOverlay",
    "amneziaAdminModalOverlay",
    "amneziaUserModalOverlay",
    "mtpUserModalOverlay",
    "ifaceFwCustomModalOverlay",
  ];
  for (const id of overlayIds) {
    if (overlayIsOpen(id)) return document.getElementById(id);
  }
  return null;
}

function initDialogDefaultEnter() {
  document.addEventListener("keydown", (ev) => {
    if (ev.key !== "Enter" || ev.defaultPrevented || ev.isComposing || ev.repeat) return;
    if (ev.altKey || ev.ctrlKey || ev.metaKey) return;
    const overlay = openDialogWithDefaultAction();
    if (!overlay) return;
    const target = ev.target;
    if (target instanceof HTMLElement) {
      if (target.closest("textarea, [contenteditable='true']")) return;
      if (target.closest("button, a[href], [role='button']")) return;
    }
    const btn = overlay.querySelector("[data-default-action]");
    if (!(btn instanceof HTMLButtonElement) || btn.disabled) return;
    ev.preventDefault();
    btn.click();
  });
}

function amneziaDnsStateText(dns, attached) {
  if (!dns || !dns.present) return "не установлен";
  if (!dns.running) return "контейнер есть, не запущен";
  if (attached === false) return "запущен, контейнер не в сети DNS";
  return "запущен";
}

function amneziaImageOrVersion(item) {
  const image = String((item && item.image) || "").trim();
  const version = String((item && item.version) || "").trim();
  if (image && version && version !== image) return `${image} · ${version}`;
  return image || version;
}

function isAmneziaDnsContainer(item) {
  const dialect = String((item && item.dialect) || "").trim();
  const name = String((item && item.name) || "").trim();
  return dialect === "dns" || name === "amnezia-dns";
}

function appendAmneziaContainerCard(body, item, { userCount = null, dns = null, dnsAttached = null } = {}) {
  const row = document.createElement("div");
  row.className = "amnezia-container-row";
  const meta = document.createElement("div");
  meta.className = "amnezia-container-meta";
  const addMeta = (label, value) => {
    const cell = document.createElement("div");
    cell.innerHTML = `<span>${escapeHtml(label)}</span> ${escapeHtml(value)}`;
    meta.appendChild(cell);
  };
  const dnsCard = isAmneziaDnsContainer(item);
  addMeta("Состояние", item.running ? "запущен" : "остановлен");
  if (userCount !== null) addMeta("Пользователи", String(userCount));
  const image = String((item && item.image) || "").trim();
  if (image) addMeta("Образ", image);
  if (!dnsCard) {
    const amneziaVersion = String((item && item.amnezia_version) || "").trim();
    addMeta("Версия", amneziaVersion || "не удалось прочитать");
  }
  if (dnsCard && dns) {
    addMeta("DNS", amneziaDnsStateText(dns, dnsAttached));
  }
  const title = document.createElement("div");
  title.className = "amnezia-container-title";
  const dialect = item.dialect ? ` · ${escapeHtml(item.dialect)}` : "";
  title.innerHTML = `<strong>${escapeHtml(item.name || "—")}</strong>${dialect}`;
  row.appendChild(title);
  row.appendChild(meta);
  body.appendChild(row);
}

function renderAmneziaState(state) {
  amneziaStateCache = state || {};
  const containers = Array.isArray(state.containers) ? state.containers : [];
  const dns = state.dns || {};
  const install = state.install || {};
  const body = $("amneziaContainersBody");
  body.innerHTML = "";
  if (!containers.length && !dns.present) {
    body.innerHTML = `<div class="help">Контейнеры AmneziaVPN пока не найдены.</div>`;
  }
  for (const c of containers) {
    appendAmneziaContainerCard(body, c, {
      userCount: (c.users || []).length,
    });
  }
  if (dns.present) {
    appendAmneziaContainerCard(body, {
      name: dns.name || "amnezia-dns",
      dialect: "dns",
      running: Boolean(dns.running),
      image: dns.image || "",
      version: dns.version || "",
    }, {
      dns,
      dnsAttached: Object.prototype.hasOwnProperty.call(dns, "dns_attached") ? Boolean(dns.dns_attached) : null,
    });
  }
  if (dns.present && dns.running) {
    setStatusById("amneziaDnsStatus", "dot--ok", "AmneziaDNS: запущен");
  } else if (dns.present) {
    setStatusById("amneziaDnsStatus", "dot--warn", "AmneziaDNS: контейнер есть, не запущен");
  } else {
    setStatusById("amneziaDnsStatus", "dot--warn", "AmneziaDNS: не установлен");
  }
  const users = [];
  for (const c of containers) {
    for (const u of c.users || []) {
      users.push({ ...u, container: c.name });
    }
  }
  $("amneziaUsersMeta").textContent = `${users.length} пользователей`;
  const list = $("amneziaUsersBody");
  list.innerHTML = "";
  for (const u of users) {
    const row = document.createElement("div");
    row.className = "amnezia-user-item";
    const hs = u.latest_handshake ? `handshake: ${u.latest_handshake}` : "нет handshake";
    const route = String(u.route || "common");
    row.innerHTML = `
      <div class="mtp-user-main">
        <div class="mtp-user-name">${escapeHtml(u.name || "Без имени")}</div>
        <div class="mtp-user-meta">${escapeHtml(u.container)} · ${escapeHtml(shortClientId(u.id))}</div>
      </div>
      <div>${escapeHtml(u.address || "—")}</div>
      <div class="mtp-user-meta">${escapeHtml(hs)}</div>
      <div class="amnezia-route-cell">
        <select class="amnezia-route-select" data-amn-route-container="${escapeHtml(u.container)}" data-amn-route-id="${escapeHtml(u.id)}" data-amn-route-address="${escapeHtml(u.address || "")}" aria-label="Маршрут пользователя">
          ${AMNEZIA_ROUTE_OPTIONS.map(
            (opt) =>
              `<option value="${escapeHtml(opt.value)}"${opt.value === route ? " selected" : ""}>${escapeHtml(opt.label)}</option>`
          ).join("")}
        </select>
      </div>
      <div class="mtp-user-actions amnezia-user-actions">
        <button class="mini-btn user-action" data-amn-rename="${escapeHtml(u.id)}" data-amn-container="${escapeHtml(u.container)}" data-amn-name="${escapeHtml(u.name || "")}" type="button">Переименовать</button>
        <button class="mini-btn mini-btn--danger user-action" data-amn-revoke="${escapeHtml(u.id)}" data-amn-container="${escapeHtml(u.container)}" type="button">Отозвать</button>
      </div>
    `;
    list.appendChild(row);
  }
  const vpnOk = Boolean(state.vpn_present) && containers.some((c) => c.running);
  if (install.running) {
    setStatusById("amneziaServiceStatus", "dot--warn", "идёт установка");
    setStatusById("amneziaUsersStatus", "dot--warn", "идёт установка");
  } else if (vpnOk && dns.running) {
    setStatusById("amneziaServiceStatus", "dot--ok", "контейнеры на месте");
    setStatusById("amneziaUsersStatus", "dot--ok", `${users.length} пользователей`);
  } else if (vpnOk) {
    setStatusById("amneziaServiceStatus", "dot--warn", "VPN есть, DNS нет");
    setStatusById("amneziaUsersStatus", "dot--ok", `${users.length} пользователей`);
  } else {
    setStatusById("amneziaServiceStatus", "dot--warn", "стек не установлен");
    setStatusById("amneziaUsersStatus", "dot--muted", "нет контейнеров");
  }
  const installBtn = $("amneziaInstallBtn");
  const vpnRunning = containers.length > 0 && containers.every((c) => c.running);
  const stackReady = vpnRunning && Boolean(dns.present) && Boolean(dns.running);
  const hideInstall = stackReady && !install.running;
  installBtn.disabled = Boolean(install.running);
  installBtn.hidden = hideInstall;
  installBtn.classList.toggle("hidden", hideInstall);
  const installActions = installBtn.closest(".panel-actions");
  if (installActions) installActions.classList.toggle("hidden", hideInstall);
  installBtn.textContent = vpnOk && dns.present ? "Проверить и дополнить установку" : "Установить AmneziaVPN и DNS";
  const select = $("amneziaUserContainer");
  const prev = select.value;
  select.innerHTML = "";
  for (const c of containers) {
    const opt = document.createElement("option");
    opt.value = c.name;
    opt.textContent = c.name;
    select.appendChild(opt);
  }
  if ([...select.options].some((o) => o.value === prev)) select.value = prev;
  $("amneziaOpenAddUserBtn").disabled = !containers.length;
}

async function refreshAmneziaState() {
  try {
    const s = await fetchJson("/api/amnezia/state");
    if (!s) return;
    renderAmneziaState(s);
  } catch (e) {
    setStatusById("amneziaServiceStatus", "dot--bad", "ошибка загрузки");
    setStatusById("amneziaUsersStatus", "dot--bad", "ошибка загрузки");
  }
}

let amneziaQrText = "";
let amneziaQrChunks = [];
let amneziaQrChunkIndex = 0;
let amneziaQrRotateTimer = 0;
let amneziaQrRotateBusy = false;
const AMNEZIA_QR_ROTATE_MS = 2000;

function currentAmneziaUserQrText() {
  return amneziaQrChunks[amneziaQrChunkIndex] || amneziaQrText;
}

function stopAmneziaUserQrRotate() {
  if (amneziaQrRotateTimer) {
    clearInterval(amneziaQrRotateTimer);
    amneziaQrRotateTimer = 0;
  }
}

function startAmneziaUserQrRotate() {
  if (amneziaQrRotateTimer || amneziaQrChunks.length <= 1) return;
  amneziaQrRotateTimer = setInterval(() => {
    const overlay = $("amneziaConfigModalOverlay");
    if (!overlay || overlay.classList.contains("hidden") || amneziaQrChunks.length <= 1) {
      stopAmneziaUserQrRotate();
      return;
    }
    if (amneziaQrRotateBusy) return;
    amneziaQrChunkIndex = (amneziaQrChunkIndex + 1) % amneziaQrChunks.length;
    amneziaQrRotateBusy = true;
    renderAmneziaQr(amneziaQrText)
      .catch(() => {})
      .finally(() => {
        amneziaQrRotateBusy = false;
      });
  }, AMNEZIA_QR_ROTATE_MS);
}

function amneziaQrPixelSize(kind) {
  const vw = window.innerWidth || 1024;
  const vh = window.innerHeight || 768;
  if (kind === "scan") {
    return Math.max(280, Math.min(820, Math.floor(Math.min(vw - 64, vh - 220))));
  }
  return Math.max(280, Math.min(560, Math.floor(Math.min(vw - 72, vh * 0.58))));
}

function paintAmneziaQrCanvas(canvas, size) {
  canvas.style.width = `${size}px`;
  canvas.style.height = `${size}px`;
}

async function drawAmneziaQr(canvas, text, size) {
  const QR = await loadNotifyQrLib();
  const qr = typeof QR.create === "function" ? QR.create(text, { errorCorrectionLevel: "M" }) : null;
  if (!qr || !qr.modules || typeof qr.modules.get !== "function") {
    await QR.toCanvas(canvas, text, {
      width: size,
      margin: 4,
      errorCorrectionLevel: "M",
      color: { dark: "#000000", light: "#ffffff" },
    });
    paintAmneziaQrCanvas(canvas, size);
    return;
  }
  const quiet = 4;
  const modules = qr.modules.size;
  const total = modules + quiet * 2;
  const dpr = Math.max(1, Math.min(3, window.devicePixelRatio || 1));
  const scale = Math.max(2, Math.floor((size * dpr) / total));
  const pixel = total * scale;
  canvas.width = pixel;
  canvas.height = pixel;
  const ctx = canvas.getContext("2d");
  ctx.imageSmoothingEnabled = false;
  ctx.fillStyle = "#ffffff";
  ctx.fillRect(0, 0, pixel, pixel);
  ctx.fillStyle = "#000000";
  for (let y = 0; y < modules; y += 1) {
    for (let x = 0; x < modules; x += 1) {
      if (!qr.modules.get(x, y)) continue;
      ctx.fillRect((x + quiet) * scale, (y + quiet) * scale, scale, scale);
    }
  }
  const display = Math.max(1, Math.round(pixel / dpr));
  paintAmneziaQrCanvas(canvas, display);
}

async function renderAmneziaQr(text, chunks) {
  if (chunks !== undefined) {
    amneziaQrChunks = Array.isArray(chunks) ? chunks.map((item) => String(item || "")).filter(Boolean) : [];
    amneziaQrChunkIndex = 0;
  }
  amneziaQrText = String(text || "");
  const shown = currentAmneziaUserQrText();
  const canvas = $("amneziaConfigQrCanvas");
  const err = $("amneziaConfigQrError");
  const expandBtn = $("amneziaConfigQrExpandBtn");
  const qrBtn = $("amneziaConfigQrBtn");
  const meta = $("amneziaConfigQrMeta");
  const prevBtn = $("amneziaConfigQrPrevBtn");
  const nextBtn = $("amneziaConfigQrNextBtn");
  const nav = $("amneziaConfigQrNav");
  err.classList.add("hidden");
  const total = amneziaQrChunks.length;
  if (prevBtn) prevBtn.disabled = amneziaQrChunkIndex <= 0;
  if (nextBtn) nextBtn.disabled = amneziaQrChunkIndex >= total - 1;
  if (nav) nav.classList.toggle("hidden", total <= 1);
  if (meta) {
    meta.textContent = total > 1
      ? `QR ${amneziaQrChunkIndex + 1} из ${total}. Коды листаются сами, в приложении AmneziaVPN отсканируйте все фрагменты.`
      : "QR для приложения AmneziaVPN";
  }
  if (!shown) {
    const ctx = canvas.getContext("2d");
    if (ctx) ctx.clearRect(0, 0, canvas.width, canvas.height);
    expandBtn.disabled = true;
    qrBtn.disabled = true;
    return;
  }
  try {
    await drawAmneziaQr(canvas, shown, amneziaQrPixelSize("modal"));
    expandBtn.disabled = false;
    qrBtn.disabled = false;
    const scanOpen = !$("amneziaQrScanOverlay").classList.contains("hidden");
    if (scanOpen) await drawAmneziaQr($("amneziaConfigQrScanCanvas"), shown, amneziaQrPixelSize("scan"));
    startAmneziaUserQrRotate();
  } catch {
    const ctx = canvas.getContext("2d");
    if (ctx) ctx.clearRect(0, 0, canvas.width, canvas.height);
    expandBtn.disabled = true;
    qrBtn.disabled = true;
    err.classList.remove("hidden");
  }
}

function closeAmneziaQrScan() {
  const overlay = $("amneziaQrScanOverlay");
  overlay.classList.add("hidden");
  overlay.setAttribute("aria-hidden", "true");
}

async function openAmneziaQrScan() {
  const shown = currentAmneziaUserQrText();
  if (!shown) return;
  const overlay = $("amneziaQrScanOverlay");
  overlay.classList.remove("hidden");
  overlay.setAttribute("aria-hidden", "false");
  try {
    await drawAmneziaQr($("amneziaConfigQrScanCanvas"), shown, amneziaQrPixelSize("scan"));
  } catch {
    closeAmneziaQrScan();
    $("amneziaConfigQrError").classList.remove("hidden");
  }
}

function clearAmneziaConfigModal() {
  stopAmneziaUserQrRotate();
  closeAmneziaQrScan();
  amneziaQrText = "";
  amneziaQrChunks = [];
  amneziaQrChunkIndex = 0;
  $("amneziaConfigText").value = "";
  $("amneziaVpnUri").value = "";
  const canvas = $("amneziaConfigQrCanvas");
  const ctx = canvas.getContext("2d");
  if (ctx) ctx.clearRect(0, 0, canvas.width, canvas.height);
  $("amneziaConfigQrError").classList.add("hidden");
}

let amneziaShareChunks = [];
let amneziaShareChunkIndex = 0;
let amneziaShareQrRotateTimer = 0;
let amneziaShareQrRotateBusy = false;

function stopAmneziaShareQrRotate() {
  if (amneziaShareQrRotateTimer) {
    clearInterval(amneziaShareQrRotateTimer);
    amneziaShareQrRotateTimer = 0;
  }
}

function startAmneziaShareQrRotate() {
  if (amneziaShareQrRotateTimer || amneziaShareChunks.length <= 1) return;
  amneziaShareQrRotateTimer = setInterval(() => {
    const overlay = $("amneziaShareModalOverlay");
    if (!overlay || overlay.classList.contains("hidden") || amneziaShareChunks.length <= 1) {
      stopAmneziaShareQrRotate();
      return;
    }
    if (amneziaShareQrRotateBusy) return;
    amneziaShareChunkIndex = (amneziaShareChunkIndex + 1) % amneziaShareChunks.length;
    amneziaShareQrRotateBusy = true;
    renderAmneziaShareQr()
      .catch(() => {})
      .finally(() => {
        amneziaShareQrRotateBusy = false;
      });
  }, AMNEZIA_QR_ROTATE_MS);
}

function clearAmneziaShareModal() {
  stopAmneziaShareQrRotate();
  amneziaShareChunks = [];
  amneziaShareChunkIndex = 0;
  $("amneziaShareHost").textContent = "—";
  $("amneziaSharePort").textContent = "—";
  $("amneziaShareUser").textContent = "—";
  $("amneziaShareVpnUri").value = "";
  $("amneziaSharePrivateKey").value = "";
  $("amneziaShareQrMeta").textContent = "QR для приложения AmneziaVPN";
  $("amneziaShareQrError").classList.add("hidden");
  const canvas = $("amneziaShareQrCanvas");
  const ctx = canvas && canvas.getContext("2d");
  if (ctx) ctx.clearRect(0, 0, canvas.width, canvas.height);
}

async function renderAmneziaShareQr() {
  const canvas = $("amneziaShareQrCanvas");
  const err = $("amneziaShareQrError");
  err.classList.add("hidden");
  const chunk = amneziaShareChunks[amneziaShareChunkIndex] || "";
  const total = amneziaShareChunks.length;
  $("amneziaShareQrPrevBtn").disabled = amneziaShareChunkIndex <= 0;
  $("amneziaShareQrNextBtn").disabled = amneziaShareChunkIndex >= total - 1;
  $("amneziaShareQrMeta").textContent = total > 1
    ? `QR ${amneziaShareChunkIndex + 1} из ${total}. Коды листаются сами, в приложении AmneziaVPN отсканируйте все фрагменты.`
    : "QR для приложения AmneziaVPN";
  if (!chunk) {
    const ctx = canvas.getContext("2d");
    if (ctx) ctx.clearRect(0, 0, canvas.width, canvas.height);
    return;
  }
  try {
    await drawAmneziaQr(canvas, chunk, amneziaQrPixelSize("modal"));
    startAmneziaShareQrRotate();
  } catch {
    err.classList.remove("hidden");
  }
}

async function openAmneziaShare(share) {
  const data = share || {};
  $("amneziaShareHost").textContent = data.host || "—";
  $("amneziaSharePort").textContent = data.port ? String(data.port) : "—";
  $("amneziaShareUser").textContent = data.username || "—";
  $("amneziaShareVpnUri").value = data.vpn_uri || "";
  $("amneziaSharePrivateKey").value = data.private_key || "";
  amneziaShareChunks = Array.isArray(data.qr_chunks) ? data.qr_chunks.map((item) => String(item || "")).filter(Boolean) : [];
  amneziaShareChunkIndex = 0;
  openModal("amneziaShareModalOverlay");
  await renderAmneziaShareQr();
}

function renderAmneziaAdmins(payload) {
  const admins = Array.isArray(payload && payload.admins) ? payload.admins : [];
  const active = admins.filter((row) => !row.disabled);
  $("amneziaAdminsMeta").textContent = `${active.length} администраторов`;
  const list = $("amneziaAdminsBody");
  list.innerHTML = "";
  if (!active.length) {
    list.innerHTML = `<div class="help">Администраторов AmneziaVPN пока нет.</div>`;
  }
  for (const admin of active) {
    const row = document.createElement("div");
    row.className = "amnezia-user-item";
    const host = admin.host ? `${admin.host}:${admin.port || 22}` : "—";
    row.innerHTML = `
      <div class="mtp-user-main">
        <div class="mtp-user-name">${escapeHtml(admin.name || "Без имени")}</div>
        <div class="mtp-user-meta">${escapeHtml(admin.username || "")}</div>
      </div>
      <div>${escapeHtml(host)}</div>
      <div class="mtp-user-meta">активен</div>
      <div class="mtp-user-actions amnezia-user-actions">
        <button class="mini-btn user-action" data-amn-admin-share="${escapeHtml(admin.id || "")}" type="button">Показать доступ</button>
        <button class="mini-btn mini-btn--danger user-action" data-amn-admin-revoke="${escapeHtml(admin.id || "")}" type="button">Отозвать</button>
      </div>
    `;
    list.appendChild(row);
  }
  setStatusById("amneziaAdminsStatus", active.length ? "dot--ok" : "dot--muted", active.length ? `${active.length} активных` : "нет администраторов");
}

async function refreshAmneziaAdmins() {
  try {
    const payload = await fetchJson("/api/amnezia/admins");
    if (!payload) return;
    renderAmneziaAdmins(payload);
  } catch {
    setStatusById("amneziaAdminsStatus", "dot--bad", "ошибка загрузки");
  }
}

function initAmneziaAdmins() {
  $("amneziaOpenAddAdminBtn").addEventListener("click", () => {
    $("amneziaAdminName").value = "";
    openModal("amneziaAdminModalOverlay");
    $("amneziaAdminName").focus();
  });
  $("amneziaAdminModalCloseBtn").addEventListener("click", () => closeModal("amneziaAdminModalOverlay"));
  $("amneziaAdminCancelBtn").addEventListener("click", () => closeModal("amneziaAdminModalOverlay"));
  $("amneziaAdminSaveBtn").addEventListener("click", async () => {
    const name = $("amneziaAdminName").value;
    try {
      const created = await postJson("/api/amnezia/admins/create", { name });
      closeModal("amneziaAdminModalOverlay");
      await refreshAmneziaAdmins();
      await openAmneziaShare(created.share || {});
    } catch (e) {
      toast(String(e.message || e), "error", 3200);
    }
  });
  $("amneziaAdminsBody").addEventListener("click", async (ev) => {
    const shareBtn = ev.target.closest("[data-amn-admin-share]");
    const revokeBtn = ev.target.closest("[data-amn-admin-revoke]");
    if (shareBtn) {
      const id = shareBtn.getAttribute("data-amn-admin-share") || "";
      try {
        const payload = await postJson("/api/amnezia/admins/share", { id });
        await openAmneziaShare(payload.share || {});
      } catch (e) {
        toast(String(e.message || e), "error", 2800);
      }
      return;
    }
    if (!revokeBtn) return;
    const id = revokeBtn.getAttribute("data-amn-admin-revoke") || "";
    const ok = await confirmDelete({
      title: "Отзыв администратора",
      text: "Отозвать этого администратора AmneziaVPN? Ключ будет удалён, пользователь сервера отключён.",
      confirmLabel: "Отозвать",
    });
    if (!ok) return;
    revokeBtn.disabled = true;
    try {
      await withBusyOverlay("Отзываем администратора…", async () => {
        await postJson("/api/amnezia/admins/revoke", { id });
      });
      toast("Администратор отозван", "ok", 1800);
    } catch (e) {
      toast(String(e.message || e), "error", 2800);
    } finally {
      await refreshAmneziaAdmins();
    }
  });
  const closeShare = () => {
    clearAmneziaShareModal();
    closeModal("amneziaShareModalOverlay");
  };
  $("amneziaShareModalCloseBtn").addEventListener("click", closeShare);
  $("amneziaShareOkBtn").addEventListener("click", closeShare);
  $("amneziaShareQrPrevBtn").addEventListener("click", () => {
    if (amneziaShareChunkIndex <= 0) return;
    amneziaShareChunkIndex -= 1;
    renderAmneziaShareQr().catch(() => {});
  });
  $("amneziaShareQrNextBtn").addEventListener("click", () => {
    if (amneziaShareChunkIndex >= amneziaShareChunks.length - 1) return;
    amneziaShareChunkIndex += 1;
    renderAmneziaShareQr().catch(() => {});
  });
  $("amneziaShareCopyBtn").addEventListener("click", () => {
    const text = $("amneziaShareVpnUri").value || "";
    navigator.clipboard.writeText(text).then(() => toast("Строка доступа скопирована", "ok", 1600)).catch(() => toast("Не удалось скопировать", "error", 2000));
  });
}

function initAmneziaPanel() {
  $("amneziaInstallBtn").addEventListener("click", async () => {
    await withBusyOverlay("Установка AmneziaVPN…", async () => {
      await postJson("/api/amnezia/install", {});
      for (let i = 0; i < 180; i += 1) {
        await sleepMs(2000);
        const st = await fetchJson("/api/amnezia/install/status");
        if (!st || !st.running) {
          if (st && st.ok === false) throw new Error(st.error || "установка не удалась");
          break;
        }
      }
      await refreshAmneziaState();
    }).catch((e) => toast(String(e.message || e), "error", 3200));
  });
  $("amneziaOpenAddUserBtn").addEventListener("click", () => {
    amneziaUserModalMode = "create";
    amneziaRenameTarget = null;
    $("amneziaUserModalTitle").textContent = "Новый пользователь AmneziaVPN";
    $("amneziaUserName").value = "";
    $("amneziaUserContainer").disabled = false;
    $("amneziaUserModalError").textContent = "";
    $("amneziaUserModalError").classList.add("hidden");
    captureDialogSave("amneziaUser");
    openModal("amneziaUserModalOverlay");
    $("amneziaUserName").focus();
  });
  $("amneziaUserModalCloseBtn").addEventListener("click", () => closeModal("amneziaUserModalOverlay"));
  $("amneziaUserCancelBtn").addEventListener("click", () => closeModal("amneziaUserModalOverlay"));
  $("amneziaUserSaveBtn").addEventListener("click", async () => {
    if (!dialogSaveIsDirty("amneziaUser")) return;
    const name = $("amneziaUserName").value;
    const container = $("amneziaUserContainer").value;
    const errBox = $("amneziaUserModalError");
    errBox.textContent = "";
    errBox.classList.add("hidden");
    try {
      if (amneziaUserModalMode === "rename" && amneziaRenameTarget) {
        await withBusyOverlay("Сохраняем имя…", async () => {
          await postJson("/api/amnezia/users/rename", {
            container: amneziaRenameTarget.container,
            id: amneziaRenameTarget.id,
            name,
          });
        });
        closeModal("amneziaUserModalOverlay");
        await refreshAmneziaState();
        toast("Имя сохранено", "ok", 1800);
        return;
      }
      const created = await withBusyOverlay("Создаём пользователя…", async () =>
        postJson("/api/amnezia/users/create", { container, name })
      );
      if (!created || !created.config_text) {
        throw new Error("Сервер не вернул конфиг пользователя.");
      }
      closeModal("amneziaUserModalOverlay");
      $("amneziaConfigText").value = created.config_text || "";
      $("amneziaVpnUri").value = created.vpn_uri || "";
      openModal("amneziaConfigModalOverlay");
      await renderAmneziaQr(created.vpn_uri || created.config_text || "", created.qr_chunks || []);
      await refreshAmneziaState();
    } catch (e) {
      const message = String(e.message || e);
      errBox.textContent = message;
      errBox.classList.remove("hidden");
      toast(message, "error", 4200);
    }
  });
  $("amneziaUsersBody").addEventListener("change", async (ev) => {
    const sel = ev.target && ev.target.closest ? ev.target.closest("select.amnezia-route-select") : null;
    if (!sel) return;
    const container = sel.getAttribute("data-amn-route-container") || "";
    const id = sel.getAttribute("data-amn-route-id") || "";
    const address = sel.getAttribute("data-amn-route-address") || "";
    const route = sel.value;
    const prev = sel.getAttribute("data-amn-route-prev") || route;
    sel.disabled = true;
    try {
      const res = await postJson("/api/amnezia/users/route", { container, id, route, address });
      if (res && res.routing_apply_error) {
        setStatusById("amneziaUsersStatus", "dot--warn", "маршрут сохранён, apply: ошибка");
      } else {
        setStatusById("amneziaUsersStatus", "dot--ok", "маршрут применён");
      }
      sel.setAttribute("data-amn-route-prev", route);
      await refreshAmneziaState();
    } catch (e) {
      sel.value = prev;
      setStatusById("amneziaUsersStatus", "dot--bad", "не удалось сохранить маршрут");
    } finally {
      sel.disabled = false;
    }
  });

  $("amneziaUsersBody").addEventListener("click", async (ev) => {
    const renameBtn = ev.target.closest("[data-amn-rename]");
    const revokeBtn = ev.target.closest("[data-amn-revoke]");
    if (renameBtn) {
      amneziaUserModalMode = "rename";
      amneziaRenameTarget = {
        id: renameBtn.getAttribute("data-amn-rename") || "",
        container: renameBtn.getAttribute("data-amn-container") || "",
      };
      $("amneziaUserModalTitle").textContent = "Переименовать пользователя";
      $("amneziaUserName").value = renameBtn.getAttribute("data-amn-name") || "";
      $("amneziaUserModalError").textContent = "";
      $("amneziaUserModalError").classList.add("hidden");
      $("amneziaUserContainer").value = amneziaRenameTarget.container;
      $("amneziaUserContainer").disabled = true;
      captureDialogSave("amneziaUser");
      openModal("amneziaUserModalOverlay");
      return;
    }
    if (revokeBtn) {
      const id = revokeBtn.getAttribute("data-amn-revoke") || "";
      const container = revokeBtn.getAttribute("data-amn-container") || "";
      const ok = await confirmDelete({
        title: "Отзыв пользователя",
        text: "Отозвать этого пользователя? Подключение перестанет работать.",
        confirmLabel: "Отозвать",
      });
      if (!ok) return;
      try {
        await withBusyOverlay("Отзываем пользователя…", async () => {
          await postJson("/api/amnezia/users/revoke", { container, id });
        });
        await refreshAmneziaState();
        toast("Пользователь отозван", "ok", 1800);
      } catch (e) {
        toast(String(e.message || e), "error", 3200);
      }
    }
  });
  $("amneziaConfigModalCloseBtn").addEventListener("click", () => {
    clearAmneziaConfigModal();
    closeModal("amneziaConfigModalOverlay");
  });
  $("amneziaConfigOkBtn").addEventListener("click", () => {
    clearAmneziaConfigModal();
    closeModal("amneziaConfigModalOverlay");
  });
  $("amneziaConfigQrBtn").addEventListener("click", () => {
    openAmneziaQrScan().catch(() => {});
  });
  $("amneziaConfigQrExpandBtn").addEventListener("click", () => {
    openAmneziaQrScan().catch(() => {});
  });
  $("amneziaConfigQrPrevBtn").addEventListener("click", () => {
    if (amneziaQrChunkIndex <= 0) return;
    amneziaQrChunkIndex -= 1;
    renderAmneziaQr(amneziaQrText).catch(() => {});
  });
  $("amneziaConfigQrNextBtn").addEventListener("click", () => {
    if (amneziaQrChunkIndex >= amneziaQrChunks.length - 1) return;
    amneziaQrChunkIndex += 1;
    renderAmneziaQr(amneziaQrText).catch(() => {});
  });
  $("amneziaQrScanCloseBtn").addEventListener("click", closeAmneziaQrScan);
  $("amneziaQrScanDoneBtn").addEventListener("click", closeAmneziaQrScan);
  $("amneziaQrScanOverlay").addEventListener("click", (ev) => {
    if (ev.target === $("amneziaQrScanOverlay")) closeAmneziaQrScan();
  });
  document.addEventListener("keydown", (ev) => {
    if (ev.key !== "Escape") return;
    if ($("amneziaQrScanOverlay").classList.contains("hidden")) return;
    ev.preventDefault();
    closeAmneziaQrScan();
  });
  window.addEventListener("resize", () => {
    if (!currentAmneziaUserQrText()) return;
    if ($("amneziaConfigModalOverlay").classList.contains("hidden")) return;
    renderAmneziaQr(amneziaQrText).catch(() => {});
  });
  $("amneziaConfigCopyBtn").addEventListener("click", () => {
    const text = $("amneziaConfigText").value || "";
    navigator.clipboard.writeText(text).then(() => toast("Конфиг скопирован", "ok", 1600)).catch(() => toast("Не удалось скопировать", "error", 2000));
  });
}

let panelAdminModalMode = "create";
let panelAdminTarget = "";

function renderPanelAdmins(payload) {
  const admins = Array.isArray(payload && payload.admins) ? payload.admins : [];
  const current = String((payload && payload.current) || "");
  $("panelAdminsMeta").textContent = `${admins.length} администраторов`;
  const list = $("panelAdminsBody");
  list.innerHTML = "";
  for (const admin of admins) {
    const name = String(admin.username || "");
    const row = document.createElement("div");
    row.className = "panel-admin-item";
    const you = name === current ? " · текущая сессия" : "";
    const last = admins.length <= 1;
    row.innerHTML = `
      <div class="mtp-user-main">
        <div class="mtp-user-name">${escapeHtml(name)}</div>
        <div class="mtp-user-meta">${escapeHtml(you ? you.slice(3) : "администратор")}</div>
      </div>
      <div class="mtp-user-actions">
        <button class="mini-btn user-action" data-admin-rename="${escapeHtml(name)}" type="button">Переименовать</button>
        <button class="mini-btn user-action" data-admin-password="${escapeHtml(name)}" type="button">Пароль</button>
        <button class="mini-btn mini-btn--danger user-action" data-admin-delete="${escapeHtml(name)}" type="button" ${last ? "disabled" : ""}>Удалить</button>
      </div>
    `;
    list.appendChild(row);
  }
  setStatusById("panelAdminsStatus", admins.length ? "dot--ok" : "dot--warn", `${admins.length} администраторов`);
}

async function refreshPanelAdmins() {
  try {
    const payload = await fetchJson("/api/admins");
    if (!payload) return;
    renderPanelAdmins(payload);
  } catch (e) {
    setStatusById("panelAdminsStatus", "dot--bad", "ошибка загрузки");
  }
}

function openPanelAdminModal(mode, username = "") {
  panelAdminModalMode = mode;
  panelAdminTarget = username;
  $("panelAdminUsername").value = mode === "rename" ? username : "";
  $("panelAdminPassword").value = "";
  const userField = $("panelAdminUserField");
  const passField = $("panelAdminPassField");
  if (mode === "create") {
    $("panelAdminModalTitle").textContent = "Новый администратор";
    $("panelAdminModalHelp").textContent = "Пароль сохраняется только в виде хеша и повторно не показывается.";
    userField.classList.remove("hidden");
    passField.classList.remove("hidden");
  } else if (mode === "rename") {
    $("panelAdminModalTitle").textContent = "Переименовать администратора";
    $("panelAdminModalHelp").textContent = "Новый логин нужен для следующего входа.";
    userField.classList.remove("hidden");
    passField.classList.add("hidden");
  } else {
    $("panelAdminModalTitle").textContent = "Сменить пароль";
    $("panelAdminModalHelp").textContent = "Старый пароль после сохранения больше не действует.";
    userField.classList.add("hidden");
    passField.classList.remove("hidden");
  }
  openModal("panelAdminModalOverlay");
  if (mode === "password") $("panelAdminPassword").focus();
  else $("panelAdminUsername").focus();
  captureDialogSave("panelAdmin");
}

function initPanelAdmins() {
  $("panelAdminAddBtn").addEventListener("click", () => openPanelAdminModal("create"));
  $("panelAdminModalCloseBtn").addEventListener("click", () => closeModal("panelAdminModalOverlay"));
  $("panelAdminCancelBtn").addEventListener("click", () => closeModal("panelAdminModalOverlay"));
  $("panelAdminSaveBtn").addEventListener("click", async () => {
    if (!dialogSaveIsDirty("panelAdmin")) return;
    const username = $("panelAdminUsername").value.trim();
    const password = $("panelAdminPassword").value;
    try {
      if (panelAdminModalMode === "create") {
        await postJson("/api/admins/create", { username, password });
        toast("Администратор создан", "ok", 1800);
      } else if (panelAdminModalMode === "rename") {
        await postJson("/api/admins/rename", { username: panelAdminTarget, new_username: username });
        toast("Логин сохранён", "ok", 1800);
      } else {
        await postJson("/api/admins/password", { username: panelAdminTarget, password });
        toast("Пароль сохранён", "ok", 1800);
      }
      $("panelAdminPassword").value = "";
      closeModal("panelAdminModalOverlay");
      await refreshPanelAdmins();
    } catch (e) {
      toast(String(e.message || e), "error", 3200);
    }
  });
  $("panelAdminsBody").addEventListener("click", async (ev) => {
    const renameBtn = ev.target.closest("[data-admin-rename]");
    const passBtn = ev.target.closest("[data-admin-password]");
    const deleteBtn = ev.target.closest("[data-admin-delete]");
    if (renameBtn) {
      openPanelAdminModal("rename", renameBtn.getAttribute("data-admin-rename") || "");
      return;
    }
    if (passBtn) {
      openPanelAdminModal("password", passBtn.getAttribute("data-admin-password") || "");
      return;
    }
    if (deleteBtn) {
      if (deleteBtn.disabled) return;
      const name = deleteBtn.getAttribute("data-admin-delete") || "";
      const ok = await confirmDelete({
        title: "Удаление администратора",
        text: `Удалить администратора ${name}?`,
      });
      if (!ok) return;
      try {
        const result = await postJson("/api/admins/delete", { username: name });
        if (result && result.current === "") {
          window.location.href = `${basePath()}`;
          return;
        }
        await refreshPanelAdmins();
        toast("Администратор удалён", "ok", 1800);
      } catch (e) {
        toast(String(e.message || e), "error", 3200);
      }
    }
  });
}

function initAmneziaSetupBanner() {
  const overlay = $("amneziaSetupModalOverlay");
  function openAmneziaSetupModal() {
    overlay.classList.remove("hidden");
    overlay.setAttribute("aria-hidden", "false");
    $("amneziaSetupModalOkBtn").focus();
  }
  function closeAmneziaSetupModal() {
    overlay.classList.add("hidden");
    overlay.setAttribute("aria-hidden", "true");
  }
  $("amneziaSetupDetailsBtn").addEventListener("click", openAmneziaSetupModal);
  $("amneziaSetupModalCloseBtn").addEventListener("click", closeAmneziaSetupModal);
  $("amneziaSetupModalOkBtn").addEventListener("click", closeAmneziaSetupModal);
  overlay.addEventListener("click", (ev) => {
    if (ev.target && ev.target.id === "amneziaSetupModalOverlay") closeAmneziaSetupModal();
  });
  window.addEventListener("keydown", (ev) => {
    if (ev.key !== "Escape") return;
    if (overlay.classList.contains("hidden")) return;
    closeAmneziaSetupModal();
  });
}

function tunnelDraft(state, tunnelId) {
  if (!state.tunnelDraft) state.tunnelDraft = {};
  if (!state.tunnelDraft[tunnelId]) state.tunnelDraft[tunnelId] = { importMode: "", confText: "" };
  return state.tunnelDraft[tunnelId];
}

function clearTunnelImportDraft(state, tunnelId) {
  const draft = tunnelDraft(state, tunnelId);
  draft.confText = "";
  draft.importMode = "";
  const fileInput = document.querySelector(`.tunnel-file-input[data-tunnel-id="${tunnelId}"]`);
  if (fileInput) fileInput.value = "";
  if (state && state.importTunnelId === tunnelId && $("confText")) $("confText").value = "";
}

function tunnelImportPayload(state, tunnelId) {
  const draft = tunnelDraft(state, tunnelId);
  const fileInput = document.querySelector(`.tunnel-file-input[data-tunnel-id="${tunnelId}"]`);
  const hasText = Boolean((draft.confText || "").trim());
  const f = fileInput && fileInput.files && fileInput.files[0];
  const hasFile = Boolean(f);
  const mode = draft.importMode || (hasText ? "text" : hasFile ? "file" : "");
  if (mode === "text" && hasText) {
    return { ready: true, kind: "text", len: draft.confText.trim().length };
  }
  if (mode === "file" && hasFile) {
    return { ready: true, kind: "file", name: f.name };
  }
  return { ready: false, mode };
}

function renderTunnelImportHelp(state, tunnelId, tunnelMeta = null) {
  const help = document.querySelector(`.tunnel-help[data-tunnel-id="${tunnelId}"]`);
  const btn = document.querySelector(`.tunnel-import-btn[data-tunnel-id="${tunnelId}"]`);
  if (!help || !btn) return;
  const payload = tunnelImportPayload(state, tunnelId);
  const t = tunnelMeta && typeof tunnelMeta === "object" ? tunnelMeta : {};
  if (payload.ready) {
    if (payload.kind === "text") {
      help.textContent = `Готово к импорту: текст (${payload.len} символов).`;
    } else {
      help.textContent = `Готово к импорту: файл (${payload.name}).`;
    }
    btn.disabled = false;
    btn.classList.add("is-ready");
    applyTunnelRestartButton(tunnelId, t);
    return;
  }
  const draft = tunnelDraft(state, tunnelId);
  if (draft.importMode) draft.importMode = "";
  if (t.configured && t.ifname) {
    const proto = tunnelProtocolLabel(t.protocol);
    help.textContent = proto
      ? `Конфиг задан (${t.ifname}.conf), ${proto}`
      : `Конфиг задан (${t.ifname}.conf)`;
  } else {
    help.textContent = "Конфиг не задан.";
  }
  btn.disabled = true;
  btn.classList.remove("is-ready");
  applyTunnelRestartButton(tunnelId, t);
}

function applyTunnelToggles(cfg) {
  for (const tid of ["tunnel1", "tunnel2"]) {
    const t = (cfg.tunnels && cfg.tunnels[tid]) || {};
    const el = document.getElementById(tid === "tunnel1" ? "tunnel1Enabled" : "tunnel2Enabled");
    if (!el) continue;
    const label = el.closest("label.toggle-switch");
    el.checked = Boolean(t.enabled);
    el.disabled = Boolean(t.toggle_locked);
    if (label) {
      label.classList.toggle("is-locked", Boolean(t.toggle_locked));
      label.title = t.toggle_lock_reason || "";
    }
  }
}

function applyTunnelDeleteButtons(cfg) {
  for (const tid of ["tunnel1", "tunnel2"]) {
    const btn = document.querySelector(`.tunnel-delete-btn[data-tunnel-id="${tid}"]`);
    if (!btn) continue;
    const t = (cfg.tunnels && cfg.tunnels[tid]) || {};
    const locked = Boolean(t.delete_locked);
    btn.disabled = locked;
    btn.title =
      t.delete_lock_reason ||
      (locked ? "" : "Удалить файл конфигурации и остановить туннель");
  }
}

function applyTunnelRestartButton(tunnelId, tunnelMeta = null) {
  const btn = document.querySelector(`.tunnel-restart-btn[data-tunnel-id="${tunnelId}"]`);
  if (!btn) return;
  const t = tunnelMeta && typeof tunnelMeta === "object" ? tunnelMeta : {};
  const canRestart = Boolean(t.configured && t.enabled);
  btn.disabled = !canRestart;
  btn.title = canRestart
    ? "Перезапустить awg-quick для этого туннеля"
    : t.configured
      ? "Туннель выключен — включите переключатель"
      : "Сначала импортируйте конфиг (.conf)";
}

function buildTunnelSaveBody() {
  const iv = parseInt($("tunnelHealthInterval") && $("tunnelHealthInterval").value, 10);
  return {
    tunnel1: {
      enabled: Boolean($("tunnel1Enabled") && $("tunnel1Enabled").checked),
    },
    tunnel2: {
      enabled: Boolean($("tunnel2Enabled") && $("tunnel2Enabled").checked),
    },
    health: {
      targets: $("tunnelHealthTargets") ? $("tunnelHealthTargets").value : "",
      interval_sec: Number.isFinite(iv) ? Math.max(5, iv) : 30,
    },
  };
}

async function saveTunnelSettings(state, options = {}) {
  const { silent = false, skipBusy = false } = options;
  const body = buildTunnelSaveBody();
  const wanted = {
    tunnel1: Boolean(body.tunnel1 && body.tunnel1.enabled),
    tunnel2: Boolean(body.tunnel2 && body.tunnel2.enabled),
  };
  const run = async () => postJson("/api/tunnels/save", body);
  const res = skipBusy ? await run() : await withBusyOverlay("Сохраняем проверку связи…", run);
  let rejected = false;
  if (res && res.config) {
    applyTunnelsConfigToForm(res.config);
    for (const tid of ["tunnel1", "tunnel2"]) {
      const t = (res.config.tunnels && res.config.tunnels[tid]) || {};
      if (typeof t.enabled === "boolean" && t.enabled !== wanted[tid]) {
        rejected = true;
        toast(t.toggle_lock_reason || "Состояние туннеля не изменено", "warn", 4500);
        break;
      }
    }
  } else {
    await refreshTunnelsState(state, { skipFormApply: false });
  }
  if (!silent && !rejected) toast("Параметры проверки связи сохранены.", "ok");
  if (!rejected) captureSaveSnapshot("tunnels");
  return res;
}

function tunnelProtocolLabel(proto) {
  const p = String(proto || "").trim();
  if (p === "3.1") return "AWG 3.1";
  if (p === "2.0") return "AWG 2.0";
  if (p === "1.x") return "AWG 1.x";
  return "";
}

function applyTunnelProtocolBadges(cfg) {
  for (const tid of ["tunnel1", "tunnel2"]) {
    const badge = document.querySelector(`.tunnel-proto-badge[data-tunnel-id="${tid}"]`);
    if (!badge) continue;
    const t = (cfg.tunnels && cfg.tunnels[tid]) || {};
    const label = t.configured ? tunnelProtocolLabel(t.protocol) : "";
    badge.classList.remove("is-31", "is-20");
    if (!label) {
      badge.hidden = true;
      badge.textContent = "";
      continue;
    }
    badge.hidden = false;
    badge.textContent = label;
    if (t.protocol === "3.1") badge.classList.add("is-31");
    else if (t.protocol === "2.0") badge.classList.add("is-20");
  }
}

function applyTunnelStackLine(cfg) {
  const el = $("tunnelStackLine");
  if (!el) return;
  const stack = (cfg && cfg.stack) || {};
  const tools = String(stack.tools_version || "").trim() || "—";
  const module = String(stack.module_version || "").trim() || "—";
  el.classList.remove("is-ok", "is-warn");
  if (stack.supports_awg31) {
    el.classList.add("is-ok");
    el.textContent = `Стек AmneziaWG 3.1 · tools ${tools} · модуль ${module}`;
  } else {
    el.classList.add("is-warn");
    el.textContent = `Стек AmneziaWG устарел (нужен ≥ 3.1, конфиги 3.1 не поднимутся) · tools ${tools} · модуль ${module}`;
  }
}

function applyTunnelsConfigToForm(cfg) {
  applyTunnelToggles(cfg);
  applyTunnelDeleteButtons(cfg);
  applyTunnelProtocolBadges(cfg);
  applyTunnelStackLine(cfg);
  for (const tid of ["tunnel1", "tunnel2"]) {
    applyTunnelRestartButton(tid, (cfg.tunnels && cfg.tunnels[tid]) || {});
  }
  const h = cfg.health || {};
  if (!saveFormIsDirty("tunnels")) {
    if ($("tunnelHealthTargets")) {
      const targets = Array.isArray(h.targets) ? h.targets.map((x) => String(x).trim()).filter(Boolean) : [];
      $("tunnelHealthTargets").value = targets.length ? targets.join(", ") : "1.1.1.1, 8.8.8.8";
    }
    const intervalEl = $("tunnelHealthInterval");
    if (intervalEl && document.activeElement !== intervalEl) {
      intervalEl.value = h.interval_sec || 30;
    }
    captureSaveSnapshot("tunnels");
  } else {
    refreshSaveNeeded("tunnels");
  }
  for (const tid of ["tunnel1", "tunnel2"]) {
    const panel = document.querySelector(`.tunnel-panel[data-tunnel-id="${tid}"]`);
    const t = (cfg.tunnels && cfg.tunnels[tid]) || {};
    if (panel) panel.classList.toggle("is-active", Boolean(t.is_active));
    const title = panel && panel.querySelector(".tunnel-ifname");
    if (title && t.ifname) title.textContent = `(${t.ifname})`;
  }
}

const AMNEZIA_QR_MAGIC = 1984;
let tunnelQrScan = {
  stream: null,
  raf: 0,
  running: false,
  chunks: null,
  chunksTotal: 0,
  jsQrPromise: null,
};

function setTunnelQrStatus(text) {
  const el = document.getElementById("importQrStatus");
  if (el) el.textContent = text;
}

function resetTunnelQrScanUi() {
  stopTunnelQrScan();
  setTunnelQrStatus("Камера нужна только для сканирования QR. Если камеры нет, вставьте текст или выберите файл.");
}

function loadTunnelQrDecoder() {
  if (typeof window.jsQR === "function") return Promise.resolve(window.jsQR);
  if (tunnelQrScan.jsQrPromise) return tunnelQrScan.jsQrPromise;
  tunnelQrScan.jsQrPromise = new Promise((resolve, reject) => {
    const script = document.createElement("script");
    script.src = `${basePath()}vendor/jsQR.min.js`;
    script.async = true;
    script.onload = () => {
      if (typeof window.jsQR === "function") resolve(window.jsQR);
      else reject(new Error("QR decoder missing"));
    };
    script.onerror = () => reject(new Error("QR decoder load failed"));
    document.head.appendChild(script);
  });
  return tunnelQrScan.jsQrPromise;
}

function decodeBase64UrlToBytes(text) {
  const compact = String(text || "").replace(/\s+/g, "");
  if (!compact) return null;
  const pad = "=".repeat((4 - (compact.length % 4)) % 4);
  try {
    const bin = atob(compact.replace(/-/g, "+").replace(/_/g, "/") + pad);
    const out = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i += 1) out[i] = bin.charCodeAt(i);
    return out;
  } catch {
    return null;
  }
}

function bytesToVpnUri(bytes) {
  let bin = "";
  const step = 0x8000;
  for (let i = 0; i < bytes.length; i += step) {
    bin += String.fromCharCode.apply(null, bytes.subarray(i, i + step));
  }
  return `vpn://${btoa(bin).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/g, "")}`;
}

function parseAmneziaQrChunk(text) {
  const bytes = decodeBase64UrlToBytes(text);
  if (!bytes || bytes.length < 8) return null;
  const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
  if (view.getInt16(0, false) !== AMNEZIA_QR_MAGIC) return null;
  const chunksTotal = bytes[2];
  const chunkId = bytes[3];
  if (!chunksTotal || chunkId >= chunksTotal) return null;
  const len = view.getUint32(4, false);
  if (len === 0xffffffff) return { chunksTotal, chunkId, payload: new Uint8Array() };
  if (8 + len > bytes.length) return null;
  return { chunksTotal, chunkId, payload: bytes.slice(8, 8 + len) };
}

function looksLikeTunnelImportText(text) {
  const s = String(text || "").trim();
  if (!s) return false;
  if (/^vpn:\/\//i.test(s)) return true;
  return s.includes("[Interface]") && s.includes("[Peer]");
}

function applyScannedTunnelText(text) {
  $("confText").value = text;
  refreshDialogSave("import");
  setTunnelQrStatus("QR-код считан. Проверьте текст и нажмите «Сохранить в форме».");
  stopTunnelQrScan({ keepStatus: true });
}

function handleScannedQrPayload(raw) {
  const text = String(raw || "").trim();
  if (!text) return false;
  if (looksLikeTunnelImportText(text)) {
    applyScannedTunnelText(text);
    return true;
  }
  const chunk = parseAmneziaQrChunk(text);
  if (!chunk) {
    setTunnelQrStatus("QR-код не похож на конфиг туннеля или строку AmneziaVPN. Наведите камеру ещё раз.");
    return false;
  }
  if (!tunnelQrScan.chunks || tunnelQrScan.chunksTotal !== chunk.chunksTotal) {
    tunnelQrScan.chunks = {};
    tunnelQrScan.chunksTotal = chunk.chunksTotal;
  }
  tunnelQrScan.chunks[chunk.chunkId] = chunk.payload;
  const got = Object.keys(tunnelQrScan.chunks).length;
  if (got < chunk.chunksTotal) {
    setTunnelQrStatus(`Считан фрагмент QR ${got} из ${chunk.chunksTotal}. Покажите следующий код.`);
    return false;
  }
  const parts = [];
  let total = 0;
  for (let i = 0; i < chunk.chunksTotal; i += 1) {
    const part = tunnelQrScan.chunks[i];
    if (!part) {
      setTunnelQrStatus(`Считан фрагмент QR ${got} из ${chunk.chunksTotal}. Покажите следующий код.`);
      return false;
    }
    parts.push(part);
    total += part.length;
  }
  const assembled = new Uint8Array(total);
  let offset = 0;
  for (const part of parts) {
    assembled.set(part, offset);
    offset += part.length;
  }
  applyScannedTunnelText(bytesToVpnUri(assembled));
  return true;
}

function stopTunnelQrScan(opts = null) {
  const keepStatus = Boolean(opts && opts.keepStatus);
  tunnelQrScan.running = false;
  if (tunnelQrScan.raf) {
    cancelAnimationFrame(tunnelQrScan.raf);
    tunnelQrScan.raf = 0;
  }
  if (tunnelQrScan.stream) {
    for (const track of tunnelQrScan.stream.getTracks()) track.stop();
    tunnelQrScan.stream = null;
  }
  const video = document.getElementById("importQrVideo");
  if (video) video.srcObject = null;
  const wrap = document.getElementById("importQrVideoWrap");
  if (wrap) wrap.classList.add("hidden");
  const stopBtn = document.getElementById("importModalScanStopBtn");
  if (stopBtn) stopBtn.classList.add("hidden");
  const scanBtn = document.getElementById("importModalScanBtn");
  if (scanBtn) scanBtn.disabled = false;
  tunnelQrScan.chunks = null;
  tunnelQrScan.chunksTotal = 0;
  if (!keepStatus) {
    setTunnelQrStatus("Камера нужна только для сканирования QR. Если камеры нет, вставьте текст или выберите файл.");
  }
}

function cameraUnavailableMessage(err) {
  const name = err && err.name ? String(err.name) : "";
  if (name === "NotAllowedError" || name === "PermissionDeniedError") {
    return "Нет разрешения на камеру. Разрешите доступ к камере по HTTPS в браузере или вставьте конфиг текстом / выберите файл.";
  }
  if (name === "NotFoundError" || name === "DevicesNotFoundError") {
    return "Камера не найдена. Вставьте конфиг текстом или выберите файл.";
  }
  if (name === "NotReadableError" || name === "TrackStartError") {
    return "Камера занята другим приложением. Закройте его или вставьте конфиг текстом / выберите файл.";
  }
  return "Не удалось включить камеру. Вставьте конфиг текстом или выберите файл.";
}

async function startTunnelQrScan() {
  if (tunnelQrScan.running) return;
  if (!window.isSecureContext) {
    setTunnelQrStatus(
      "Камера доступна только по HTTPS. Откройте панель по HTTPS либо вставьте конфиг текстом или выберите файл."
    );
    return;
  }
  if (!navigator.mediaDevices || typeof navigator.mediaDevices.getUserMedia !== "function") {
    setTunnelQrStatus("Браузер не даёт доступ к камере. Вставьте конфиг текстом или выберите файл.");
    return;
  }
  const scanBtn = document.getElementById("importModalScanBtn");
  const stopBtn = document.getElementById("importModalScanStopBtn");
  const wrap = document.getElementById("importQrVideoWrap");
  const video = document.getElementById("importQrVideo");
  const canvas = document.getElementById("importQrCanvas");
  if (!video || !canvas) return;
  if (scanBtn) scanBtn.disabled = true;
  setTunnelQrStatus("Запрашиваем доступ к камере…");
  try {
    await loadTunnelQrDecoder();
    const stream = await navigator.mediaDevices.getUserMedia({
      audio: false,
      video: { facingMode: { ideal: "environment" } },
    });
    tunnelQrScan.stream = stream;
    tunnelQrScan.running = true;
    tunnelQrScan.chunks = null;
    tunnelQrScan.chunksTotal = 0;
    video.srcObject = stream;
    video.setAttribute("playsinline", "true");
    video.muted = true;
    await video.play();
    if (wrap) wrap.classList.remove("hidden");
    if (stopBtn) stopBtn.classList.remove("hidden");
    setTunnelQrStatus("Наведите камеру на QR-код конфига или строки AmneziaVPN.");
    const tick = () => {
      if (!tunnelQrScan.running) return;
      if (video.readyState >= 2 && video.videoWidth && video.videoHeight) {
        canvas.width = video.videoWidth;
        canvas.height = video.videoHeight;
        const ctx = canvas.getContext("2d", { willReadFrequently: true });
        if (ctx) {
          ctx.drawImage(video, 0, 0, canvas.width, canvas.height);
          const image = ctx.getImageData(0, 0, canvas.width, canvas.height);
          const decoded = window.jsQR(image.data, image.width, image.height, {
            inversionAttempts: "dontInvert",
          });
          if (decoded && decoded.data) handleScannedQrPayload(decoded.data);
        }
      }
      if (tunnelQrScan.running) tunnelQrScan.raf = requestAnimationFrame(tick);
    };
    tunnelQrScan.raf = requestAnimationFrame(tick);
  } catch (err) {
    stopTunnelQrScan({ keepStatus: true });
    setTunnelQrStatus(cameraUnavailableMessage(err));
  }
}

function initDualTunnels(state) {
  state.importTunnelId = "tunnel1";
  state.tunnelDraft = { tunnel1: { importMode: "", confText: "" }, tunnel2: { importMode: "", confText: "" } };

  for (const btn of document.querySelectorAll(".tunnel-open-text")) {
    btn.addEventListener("click", () => {
      const tid = btn.getAttribute("data-tunnel-id") || "tunnel1";
      state.importTunnelId = tid;
      const draft = tunnelDraft(state, tid);
      $("confText").value = draft.confText || "";
      captureDialogSave("import");
      openTunnelImportModal();
    });
  }
  $("importModalCloseBtn").addEventListener("click", closeTunnelImportModal);
  $("importModalCancelBtn").addEventListener("click", closeTunnelImportModal);
  $("importModalOverlay").addEventListener("click", (ev) => {
    if (ev.target && ev.target.id === "importModalOverlay") closeTunnelImportModal();
  });
  window.addEventListener("keydown", (ev) => {
    if (ev.key === "Escape") closeTunnelImportModal();
  });
  $("importModalSaveBtn").addEventListener("click", () => {
    if (!dialogSaveIsDirty("import")) return;
    const tid = state.importTunnelId || "tunnel1";
    const draft = tunnelDraft(state, tid);
    draft.confText = $("confText").value;
    draft.importMode = "text";
    closeTunnelImportModal();
    renderTunnelImportHelp(state, tid);
  });
  $("importModalScanBtn").addEventListener("click", () => {
    startTunnelQrScan();
  });
  $("importModalScanStopBtn").addEventListener("click", () => {
    stopTunnelQrScan();
  });

  for (const btn of document.querySelectorAll(".tunnel-choose-file")) {
    btn.addEventListener("click", () => {
      const tid = btn.getAttribute("data-tunnel-id") || "tunnel1";
      const inp = document.querySelector(`.tunnel-file-input[data-tunnel-id="${tid}"]`);
      if (inp) inp.click();
    });
  }
  for (const inp of document.querySelectorAll(".tunnel-file-input")) {
    inp.addEventListener("change", () => {
      const tid = inp.getAttribute("data-tunnel-id") || "tunnel1";
      const draft = tunnelDraft(state, tid);
      const f = inp.files && inp.files[0];
      if (!f) {
        draft.importMode = "";
        draft.confText = "";
        renderTunnelImportHelp(state, tid);
        return;
      }
      draft.importMode = "file";
      draft.confText = "";
      renderTunnelImportHelp(state, tid);
    });
  }

  for (const btn of document.querySelectorAll(".tunnel-import-btn")) {
    btn.addEventListener("click", async () => {
      if (btn.disabled) return;
      const tid = btn.getAttribute("data-tunnel-id") || "tunnel1";
      const draft = tunnelDraft(state, tid);
      const fileInput = document.querySelector(`.tunnel-file-input[data-tunnel-id="${tid}"]`);
      try {
        let cfgText = "";
        const f = fileInput && fileInput.files && fileInput.files[0];
        if (draft.importMode === "file" && f) cfgText = await f.text();
        else cfgText = String(draft.confText || "");
        if (!cfgText.trim()) {
          toast("Конфиг не задан.", "error", 2200);
          renderTunnelImportHelp(state, tid);
          return;
        }
        setTunnelLineStatus(tid, "dot--warn", "импорт…");
        await withBusyOverlay(`Импорт ${tid}…`, async () => {
          await postJson("/api/tunnel/validate", { config_text: cfgText, tunnel_id: tid });
          await postJson("/api/tunnel/import", { config_text: cfgText, tunnel_id: tid });
        });
        clearTunnelImportDraft(state, tid);
        toast(`Конфиг ${tid} импортирован.`, "ok");
        await refreshTunnelsState(state);
      } catch (e) {
        setTunnelLineStatus(tid, "dot--bad", "ошибка импорта");
        toast(`Ошибка импорта: ${e?.message || "unknown"}`, "error", 3000);
      }
    });
  }

  for (const btn of document.querySelectorAll(".tunnel-restart-btn")) {
    btn.addEventListener("click", async () => {
      if (btn.disabled) return;
      const tid = btn.getAttribute("data-tunnel-id") || "tunnel1";
      try {
        setTunnelLineStatus(tid, "dot--warn", "перезапуск…");
        await withBusyOverlay(`Перезапуск ${tid}…`, async () => {
          await postJson("/api/tunnel/restart", { tunnel_id: tid });
        });
        toast(`Туннель ${tid} перезапущен.`, "ok");
        await refreshTunnelsState(state);
      } catch (e) {
        setTunnelLineStatus(tid, "dot--bad", "ошибка перезапуска");
        toast(`Ошибка: ${e?.message || "unknown"}`, "error", 2800);
      }
    });
  }

  for (const btn of document.querySelectorAll(".tunnel-delete-btn")) {
    btn.addEventListener("click", async () => {
      if (btn.disabled) return;
      const tid = btn.getAttribute("data-tunnel-id") || "tunnel1";
      const panel = document.querySelector(`.tunnel-panel[data-tunnel-id="${tid}"]`);
      const ifname =
        (panel && panel.querySelector(".tunnel-ifname") && panel.querySelector(".tunnel-ifname").textContent) ||
        tid;
      const ok = await confirmDelete({
        title: "Удаление конфигурации туннеля",
        text: `Удалить конфигурацию ${ifname}? Файл .conf будет удалён, туннель остановлен и отключён.`,
      });
      if (!ok) return;
      try {
        setTunnelLineStatus(tid, "dot--warn", "удаление…");
        const res = await withBusyOverlay(`Удаление ${tid}…`, async () =>
          postJson("/api/tunnel/delete", { tunnel_id: tid })
        );
        clearTunnelImportDraft(state, tid);
        if (res && res.config) {
          applyTunnelsConfigToForm(res.config);
        }
        toast(`Конфиг ${tid} удалён.`, "ok");
        await refreshTunnelsState(state, { skipFormApply: Boolean(res && res.config) });
      } catch (e) {
        setTunnelLineStatus(tid, "dot--bad", "ошибка удаления");
        toast(`Ошибка: ${e?.message || "unknown"}`, "error", 3000);
      }
    });
  }

  $("tunnelSettingsSaveBtn").addEventListener("click", async () => {
    if (!saveFormCanApply("tunnels")) return;
    const btn = $("tunnelSettingsSaveBtn");
    try {
      btn.disabled = true;
      await saveTunnelSettings(state);
      await refreshTunnelsState(state);
    } catch (e) {
      toast(`Ошибка: ${e?.message || "unknown"}`, "error", 3000);
    } finally {
      refreshSaveNeeded("tunnels");
    }
  });

  for (const el of [$("tunnel1Enabled"), $("tunnel2Enabled")]) {
    if (!el) continue;
    el.addEventListener("change", async () => {
      if (el.disabled) return;
      try {
        await saveTunnelSettings(state, { silent: true, skipBusy: true });
        await refreshTunnelsState(state, { skipFormApply: true });
      } catch (e) {
        toast(`Ошибка: ${e?.message || "unknown"}`, "error", 3000);
        await refreshTunnelsState(state);
      }
    });
  }

  const intervalEl = $("tunnelHealthInterval");
  if (intervalEl) {
    intervalEl.addEventListener("change", async () => {
      try {
        await saveTunnelSettings(state, { silent: true, skipBusy: true });
      } catch (e) {
        toast(`Ошибка: ${e?.message || "unknown"}`, "error", 3000);
      }
    });
  }

}

function applyTunnelHealthDefaults() {
  const el = $("tunnelHealthTargets");
  if (el && !String(el.value || "").trim()) {
    el.value = "1.1.1.1, 8.8.8.8";
  }
  const intervalEl = $("tunnelHealthInterval");
  if (intervalEl && !String(intervalEl.value || "").trim()) {
    intervalEl.value = "30";
  }
}

async function refreshTunnelsState(state = null, options = {}) {
  try {
    const cfg = await fetchJson("/api/tunnels/config");
    if (!cfg) return;
    if (!options.skipFormApply) {
      applyTunnelsConfigToForm(cfg);
    } else {
      applyTunnelProtocolBadges(cfg);
      applyTunnelStackLine(cfg);
    }
    const activeId = cfg.active || "tunnel1";
    let activeUp = false;
    for (const tid of ["tunnel1", "tunnel2"]) {
      const st = await fetchJson(`/api/status/awg-uplink?tunnel_id=${encodeURIComponent(tid)}`);
      const t = (cfg.tunnels && cfg.tunnels[tid]) || {};
      const label = t.ifname || tid;
      const activeMark = t.is_active || (st && st.is_active) ? " · активный для трафика" : "";
      const pingStatus = t.ping_status || "";
      const pingChecked = Boolean(t.ping_checked);
      const pingOk = t.ping_ok;

      if (!t.enabled) {
        setTunnelLineStatus(tid, "dot--muted", `${label}: выкл`);
        setTunnelPingLine(tid, "", null);
        continue;
      }

      if (!t.configured && !(st && st.configured)) {
        setTunnelLineStatus(tid, "dot--bad", `${label}: не настроен`);
        setTunnelPingLine(tid, "", null);
        continue;
      }

      const up = Boolean(st && st.exists && st.state === "UP");
      const trafficOk = !(pingChecked && pingOk === false);
      if (tid === activeId && up && trafficOk) activeUp = true;

      if (!up) {
        setTunnelLineStatus(tid, "dot--warn", `${label}: ${(st && st.state) || "DOWN"}${activeMark}`);
        setTunnelPingLine(tid, pingChecked ? pingStatus : "интерфейс DOWN — ping не выполнялся", pingChecked && !pingOk ? "is-bad" : "is-warn");
      } else if (pingChecked && pingOk === false) {
        setTunnelLineStatus(tid, "dot--bad", `${label}: UP · нет связи${activeMark}`);
        setTunnelPingLine(tid, pingStatus, "is-bad");
      } else if (pingChecked && pingOk === true) {
        setTunnelLineStatus(tid, "dot--ok", `${label}: UP${activeMark}`);
        setTunnelPingLine(tid, pingStatus, "is-ok");
      } else {
        setTunnelLineStatus(tid, "dot--warn", `${label}: UP · ${pingStatus || "проверка…"}${activeMark}`);
        setTunnelPingLine(tid, pingStatus || "ожидает проверки ping", "is-warn");
      }

      if (state) renderTunnelImportHelp(state, tid, t);
    }
    if (state) state.tunnelUp = activeUp;
    setRoutingAvailability(activeUp, state);
    if (state && typeof state.refreshGeoUi === "function") state.refreshGeoUi();
    if (state) await refreshMtprotoState(state);
    const act = cfg.tunnels && cfg.tunnels[cfg.active];
    const interval = (cfg.health && cfg.health.interval_sec) || 30;
    if (cfg.failover_enabled) {
      setTunnelFailoverStatus("dot--ok", `ping каждые ${interval} с · failover (${act && act.ifname ? act.ifname : cfg.active})`);
    } else if (cfg.health_watch_enabled) {
      setTunnelFailoverStatus("dot--ok", `ping каждые ${interval} с · один туннель`);
    } else {
      setTunnelFailoverStatus("dot--warn", "нет включённого туннеля");
    }
  } catch {
    if (state) state.tunnelUp = false;
    setRoutingAvailability(false, state);
    if (state && typeof state.refreshGeoUi === "function") state.refreshGeoUi();
    setTunnelFailoverStatus("dot--bad", "ошибка статуса");
    for (const tid of ["tunnel1", "tunnel2"]) setTunnelLineStatus(tid, "dot--unknown", "ошибка");
    applyTunnelHealthDefaults();
  }
}

async function fetchJson(path) {
  const res = await fetchWithReconnect(`${basePath()}${path.replace(/^\//, "")}`, { credentials: "include" }, { retries: 12, delayMs: 1000 });
  if (res.status === 401) {
    redirectToWebUiLogin();
    return null;
  }
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  return await res.json();
}

function setRoutingNoTunnelStatus() {
  setStatusById(
    "routingModeStatus",
    "dot--warn",
    "Нет рабочего туннельного интерфейса. Проверьте туннельные интерфейсы или переключите на Egress."
  );
}

function setRoutingAvailability(tunnelModesEnabled, state) {
  const root = $("routingModes");
  for (const btn of root.querySelectorAll(".routing-mode-btn")) {
    const mode = btn.getAttribute("data-route-mode") || "";
    // Egress всегда доступен — при обрыве туннеля можно уйти на прямой выход.
    btn.disabled = mode !== "egress" && !tunnelModesEnabled;
  }
  if (state) syncRoutingModeStatus(state);
}

/** Обновить строку статуса режима маршрутизации по текущему UI и состоянию туннеля. */
function syncRoutingModeStatus(state) {
  if (!state) return;
  if (!state.tunnelUp) {
    syncRoutingModeStatusWhenTunnelDown(state);
    return;
  }
  const mode = state.routeMode || "egress";
  if (mode === "georouting") {
    if (state.persistedRouteMode === "georouting") {
      setStatusById("routingModeStatus", "dot--ok", "georouting: применено");
    } else {
      setStatusById("routingModeStatus", "dot--warn", "georouting: пока не применено");
    }
    return;
  }
  setRouteModeStatus(mode, state.persistedRouteMode === mode);
}

/** Статус режима маршрутизации, когда активный туннель не работает (DOWN / нет ping). */
function syncRoutingModeStatusWhenTunnelDown(state) {
  const uiMode = (state && state.routeMode) || "egress";
  const persisted = (state && state.persistedRouteMode) || "egress";
  // На сервере может остаться georouting/tunnel, но без рабочего туннеля трафик не пойдёт.
  if (uiMode === "egress" && persisted === "egress") {
    setRouteModeStatus("egress", true);
  } else {
    setRoutingNoTunnelStatus();
  }
}

function setRouteModeStatus(mode, applied = true) {
  const st = window.__awgState;
  if (st && !st.tunnelUp && mode !== "egress") {
    syncRoutingModeStatusWhenTunnelDown(st);
    return;
  }
  if (!applied) {
    setStatusById("routingModeStatus", "dot--warn", `не применено: ${routeModeLabel(mode)}`);
    return;
  }
  if (mode === "tunnel") {
    setStatusById("routingModeStatus", "dot--ok", "применено: весь трафик в туннель");
  } else if (mode === "egress") {
    setStatusById("routingModeStatus", "dot--ok", "применено: маршрутизируем в egress");
  } else if (mode === "georouting") {
    setStatusById("routingModeStatus", "dot--ok", "georouting: применено");
  } else {
    setStatusById("routingModeStatus", "dot--warn", `не применено: ${routeModeLabel(mode)}`);
  }
}

function isInterfaceConfigReady(cfg) {
  if (!cfg || typeof cfg !== "object") return false;
  return Boolean(String(cfg.egress_dev || "").trim() && String(cfg.egress_ip || "").trim());
}

const ADMIN_SCREENS = ["overview", "interfaces", "access", "tunnels", "routing", "dns", "amnezia", "mtproto", "admins", "cover", "notify"];
let requestedAdminScreen = "";

function currentAdminScreen() {
  const hash = String(location.hash || "").replace(/^#/, "");
  if (ADMIN_SCREENS.includes(hash)) return hash;
  if (ADMIN_SCREENS.includes(requestedAdminScreen)) return requestedAdminScreen;
  return "overview";
}

function showAdminScreen(name) {
  const locked = !(window.__awgState && window.__awgState.interfaceConfigReady);
  let screen = ADMIN_SCREENS.includes(name) ? name : "overview";
  requestedAdminScreen = screen;
  const gated = document.querySelector(`.admin-nav__btn[data-screen="${screen}"]`);
  const gatedWhileLocked = Boolean(locked && gated && gated.getAttribute("data-gated") === "1");
  if (gatedWhileLocked) {
    screen = "interfaces";
  }
  for (const el of document.querySelectorAll(".admin-screen")) {
    el.classList.toggle("is-active", el.getAttribute("data-screen") === screen);
  }
  for (const btn of document.querySelectorAll(".admin-nav__btn")) {
    btn.classList.toggle("is-active", btn.getAttribute("data-screen") === screen);
  }
  syncIfaceConfigGateOverlay();
  // Keep the requested hash until the interface gate opens, otherwise a later restore lands on Interfaces.
  if (!gatedWhileLocked && location.hash !== `#${screen}`) {
    history.replaceState(null, "", `#${screen}`);
  }
}

function syncIfaceConfigGateOverlay() {
  const overlay = document.getElementById("ifaceConfigGateOverlay");
  if (!overlay) return;
  const locked = !(window.__awgState && window.__awgState.interfaceConfigReady);
  const active = document.querySelector(".admin-screen.is-active");
  const gatedActive = Boolean(active && active.getAttribute("data-gated") === "1");
  overlay.classList.toggle("hidden", !(locked && gatedActive));
}

function initAdminNav() {
  const nav = document.getElementById("adminNav");
  if (!nav) return;
  nav.addEventListener("click", (ev) => {
    const btn = ev.target.closest(".admin-nav__btn");
    if (!btn || btn.disabled) return;
    showAdminScreen(btn.getAttribute("data-screen"));
  });
  window.addEventListener("hashchange", () => showAdminScreen(currentAdminScreen()));
  showAdminScreen(currentAdminScreen());
}

function setInterfaceConfigGateLocked(locked) {
  const gate = document.getElementById("ifaceConfigGate");
  if (gate) gate.classList.toggle("is-locked", Boolean(locked));
  syncIfaceConfigGateOverlay();
  for (const btn of document.querySelectorAll(".admin-nav__btn[data-gated='1']")) {
    btn.disabled = Boolean(locked);
    btn.title = locked ? "Сначала сохраните интерфейсы" : "";
  }
  if (locked) {
    const active = document.querySelector(".admin-screen.is-active");
    if (active && active.getAttribute("data-gated") === "1") showAdminScreen("interfaces");
  }
}


async function refreshSystemMetrics(state) {
  try {
    const m = await fetchJson("/api/metrics/system");
    if (!m) return;

    // CPU %
    let cpuPct = 0;
    if (state.prevCpu && m.cpu_total > state.prevCpu.total) {
      const dt = m.cpu_total - state.prevCpu.total;
      const di = m.cpu_idle - state.prevCpu.idle;
      cpuPct = Math.max(0, Math.min(100, ((dt - di) / dt) * 100));
    }
    state.prevCpu = { total: m.cpu_total, idle: m.cpu_idle };

    // Memory %
    const memUsedKb = Math.max(0, (m.mem_total_kb || 0) - (m.mem_avail_kb || 0));
    const memPct = m.mem_total_kb > 0 ? (memUsedKb / m.mem_total_kb) * 100 : 0;

    // Net rate
    let rxRate = 0;
    let txRate = 0;
    if (state.prevNet && m.ts > state.prevNet.ts) {
      const dt = m.ts - state.prevNet.ts;
      rxRate = Math.max(0, (m.net_rx_bytes - state.prevNet.rx) / dt);
      txRate = Math.max(0, (m.net_tx_bytes - state.prevNet.tx) / dt);
    }
    state.prevNet = { ts: m.ts, rx: m.net_rx_bytes, tx: m.net_tx_bytes };

    $("mCpu").textContent = `${cpuPct.toFixed(1)}%`;
    $("mCpuBar").style.width = `${cpuPct.toFixed(1)}%`;
    $("mMem").textContent = `${memPct.toFixed(1)}%`;
    $("mMemBar").style.width = `${Math.max(0, Math.min(100, memPct)).toFixed(1)}%`;
    $("mMemDetails").textContent = `${fmtBytes(memUsedKb * 1024)} / ${fmtBytes((m.mem_total_kb || 0) * 1024)}`;
    $("mNet").textContent = `${fmtBytesPerSec(rxRate)} / ${fmtBytesPerSec(txRate)}`;
    $("mNetTotals").textContent = `Σ ${fmtBytes(m.net_rx_bytes)} / ${fmtBytes(m.net_tx_bytes)}`;
    $("mLoad").textContent = `${(m.load1 || 0).toFixed(2)} ${(m.load5 || 0).toFixed(2)} ${(m.load15 || 0).toFixed(2)}`;
    $("mCpuCount").textContent = `CPU: ${m.cpu_count || 0}`;
    $("mUptime").textContent = fmtUptime(m.uptime_sec || 0);
    const d = new Date();
    $("mUpdatedAt").textContent = `обновление: ${d.toLocaleTimeString()}`;

    const notice = $("amneziaSetupNotice");
    notice.classList.toggle("hidden", m.amnezia_setup_banner !== true);

    const updNotice = $("updateAvailableNotice");
    const curV = m.update_current_version;
    const latV = m.update_latest_version;
    const updAvail =
      m.update_check_enabled !== false &&
      Boolean(m.update_available) &&
      !(m.update_check_error && String(m.update_check_error).trim());
    updNotice.classList.toggle("hidden", !updAvail);
    if (updAvail) {
      $("updateNoticeVersionBrief").textContent = `${curV || "?"} → ${latV || "?"}`;
    }
    window.__awgUpdateInfo = {
      current: curV,
      latest: latV,
      repo: m.update_repo,
      branch: m.update_branch,
      channel: m.update_channel,
      canApply: Boolean(m.update_can_apply),
      blocked: m.update_apply_blocked_reason || "",
      checkError: m.update_check_error || "",
      lastError: m.update_last_error || "",
      changelog: m.update_changelog || "",
      commits: Array.isArray(m.update_commits) ? m.update_commits : [],
    };
    applyAppVersionLabels(m.update_current_version);
    applyUpdateBranchChoice(m.update_channel || m.update_branch);
    showFooterUpdateError(m.update_last_error || m.update_check_error || "");

    const fwToggle = document.getElementById("ifaceFwEnabled");
    if (
      fwToggle &&
      typeof m.iface_firewall_enabled === "boolean" &&
      state &&
      !state.ifaceFwSyncDirty
    ) {
      fwToggle.checked = m.iface_firewall_enabled;
    }
  } catch {
    // keep last values on temporary errors
  }
}

function isTransientFetchError(err) {
  const msg = String((err && err.message) || err || "").toLowerCase();
  return msg.includes("failed to fetch") || msg.includes("networkerror") || msg.includes("network error");
}

async function fetchWithReconnect(url, options = {}, cfg = {}) {
  const retries = Math.max(0, Number(cfg.retries) || 0);
  const delayMs = Math.max(100, Number(cfg.delayMs) || 1000);
  const retryStatuses = Array.isArray(cfg.retryStatuses) ? cfg.retryStatuses : [502, 503, 504];
  const showReconnectToast = cfg.showReconnectToast !== false;
  let reconnectNotified = false;
  const showReconnectNotice = cfg.showReconnectNotice !== false;
  for (let attempt = 0; ; attempt += 1) {
    try {
      const res = await fetch(url, options);
      if (res.status === 401) return res;
      if (retryStatuses.includes(res.status) && attempt < retries) {
        if (showReconnectNotice) showReconnectNoticeBanner();
        if (showReconnectToast && !reconnectNotified && !__reconnectToastVisible) {
          __reconnectToastVisible = true;
          reconnectNotified = true;
          toast("Соединение временно прервано, пытаемся переподключиться…", "warn", Math.max(2500, delayMs + 1200));
        }
        await sleepMs(delayMs);
        continue;
      }
      if (reconnectNotified) __reconnectToastVisible = false;
      hideReconnectNoticeBanner();
      return res;
    } catch (e) {
      if (attempt >= retries || !isTransientFetchError(e)) throw e;
      if (showReconnectNotice) showReconnectNoticeBanner();
      if (showReconnectToast && !reconnectNotified && !__reconnectToastVisible) {
        __reconnectToastVisible = true;
        reconnectNotified = true;
        toast("Соединение временно прервано, пытаемся переподключиться…", "warn", Math.max(2500, delayMs + 1200));
      }
      await sleepMs(delayMs);
    }
  }
}

async function postJson(path, body, retryCfg = null) {
  const res = await fetchWithReconnect(
    `${basePath()}${path.replace(/^\//, "")}`,
    {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    credentials: "include",
    body: JSON.stringify(body || {}),
    },
    retryCfg || { retries: 0 }
  );
  if (res.status === 401) {
    redirectToWebUiLogin();
    throw new Error("Unauthorized");
  }
  if (!res.ok) {
    const raw = await res.text().catch(() => `HTTP ${res.status}`);
    try {
      const parsed = JSON.parse(raw);
      if (parsed && parsed.error) throw new Error(String(parsed.error));
    } catch (e) {
      if (!(e instanceof SyntaxError)) throw e;
    }
    throw new Error(raw || `HTTP ${res.status}`);
  }
  return res.json().catch(() => ({}));
}

async function sleepMs(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

async function postJsonAwaitTask(path, body, timeoutMs = 20 * 60 * 1000) {
  const started = await postJson(path, body, { retries: 5, delayMs: 1200, retryStatuses: [502, 503, 504] });
  const taskId = started && started.task_id;
  if (!taskId) return started;
  const t0 = Date.now();
  while (true) {
    const st = await fetchJson(`/api/op/status?task_id=${encodeURIComponent(taskId)}`);
    if (!st || st.running !== true) {
      if (st && st.ok === false) throw new Error(st.error || "operation failed");
      return (st && st.result) || {};
    }
    if (Date.now() - t0 > timeoutMs) throw new Error("Превышено время ожидания выполнения операции.");
    await sleepMs(2000);
  }
}

async function copyText(text) {
  const t = String(text || "");
  if (!t) return false;
  try {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(t);
      return true;
    }
  } catch {
    // fallback below
  }
  try {
    const ta = document.createElement("textarea");
    ta.value = t;
    ta.style.position = "fixed";
    ta.style.left = "-9999px";
    ta.style.top = "0";
    document.body.appendChild(ta);
    ta.focus();
    ta.select();
    const ok = document.execCommand("copy");
    document.body.removeChild(ta);
    return ok;
  } catch {
    return false;
  }
}

function shortSecret(s) {
  if (!s) return "";
  return s.length <= 12 ? s : `${s.slice(0, 6)}...${s.slice(-6)}`;
}

function tgToTme(link) {
  if (!link) return "";
  if (link.startsWith("tg://")) return `https://t.me/${link.slice("tg://".length)}`;
  return link;
}

function randomHex(nBytes) {
  const a = new Uint8Array(nBytes);
  crypto.getRandomValues(a);
  return Array.from(a)
    .map((b) => b.toString(16).padStart(2, "0"))
    .join("");
}

function isSecretValid(secret) {
  return /^[0-9a-fA-F]{32}$/.test(secret);
}

function setUserFormStatus(text, kind = "") {
  const el = $("mtpUserFormStatus");
  el.textContent = text || "";
  el.classList.remove("error", "ok");
  if (kind) el.classList.add(kind);
}

function setMtprotoPanelLocked(locked) {
  const root = document.getElementById("mtprotoPanelRoot");
  if (!root) return;
  root.classList.toggle("mtproto-panel--locked", Boolean(locked));
}

function toast(message, kind = "ok", ttlMs = 1800) {
  let wrap = document.getElementById("toastWrap");
  if (!wrap) {
    wrap = document.createElement("div");
    wrap.id = "toastWrap";
    wrap.className = "toast-wrap";
    document.body.appendChild(wrap);
  }
  const el = document.createElement("div");
  el.className = `toast ${kind}`;
  el.textContent = message;
  wrap.appendChild(el);
  requestAnimationFrame(() => el.classList.add("show"));
  setTimeout(() => {
    el.classList.remove("show");
    setTimeout(() => el.remove(), 220);
  }, ttlMs);
}

function showReconnectNoticeBanner() {
  let el = document.getElementById("reconnectNotice");
  if (!el) {
    el = document.createElement("div");
    el.id = "reconnectNotice";
    el.className = "reconnect-notice hidden";
    el.setAttribute("aria-live", "polite");
    el.innerHTML = `
      <div class="reconnect-notice__spinner" aria-hidden="true"></div>
      <div class="reconnect-notice__text">Соединение временно прервано, пытаемся переподключиться…</div>
    `;
    document.body.appendChild(el);
  }
  __reconnectNoticeVisible = true;
  el.classList.remove("hidden");
}

function hideReconnectNoticeBanner() {
  __reconnectNoticeVisible = false;
  const el = document.getElementById("reconnectNotice");
  if (el) el.classList.add("hidden");
}

/** Drop mtproto toggle pending entries once /api/mtproto/state matches expected enabled per user. */
function reconcileMtprotoPendingToggles(users, pending) {
  if (!pending || typeof pending !== "object") return;
  const list = users || [];
  for (const uname of Object.keys(pending)) {
    const req = pending[uname];
    if (!req || typeof req.enabled !== "boolean") continue;
    const row = list.find((u) => String(u.username || "") === String(uname));
    if (!row) continue;
    if (Boolean(row.enabled) === Boolean(req.enabled)) {
      delete pending[uname];
    }
  }
}

function renderMtprotoUsers(users, pendingToggles = {}) {
  const body = $("mtpUsersBody");
  body.innerHTML = "";
  const enabledCount = users.filter((u) => Boolean(u && u.enabled)).length;
  for (const u of users) {
    const row = document.createElement("div");
    row.className = "mtp-user-item";
    const link = u.link || "";
    const pending = pendingToggles && pendingToggles[u.username || ""];
    const baseEnabled = Boolean(u.enabled);
    const enabled = pending ? Boolean(pending.enabled) : baseEnabled;
    const lastActiveLock = baseEnabled && enabledCount <= 1;
    const sessions = Number(u.sessions || 0);
    const linkTme = u.link_tme || tgToTme(link);
    const linkWeb = u.link_web || "";
    row.innerHTML = `
      <button class="switch ${enabled ? "is-on" : ""}" data-toggle-user="${u.username || ""}" data-enabled="${enabled ? "1" : "0"}" type="button" ${pending || lastActiveLock ? "disabled" : ""} title="${pending ? "Применяется..." : lastActiveLock ? "Нельзя выключить последнего активного пользователя" : enabled ? "Выключить" : "Включить"}"></button>
      <div class="mtp-user-main">
        <div class="mtp-user-name">${u.username || ""}</div>
        <div class="mtp-user-meta">secret: ${shortSecret(u.secret || "")}</div>
      </div>
      <div class="mtp-user-sessions">${sessions}</div>
      <div class="mtp-user-link" title="${link}">
        <div>${link || "tg://—"}</div>
        ${linkWeb ? `<div class="mtp-user-link-web" title="${linkWeb}">${linkWeb}</div>` : ""}
      </div>
      <div class="mtp-user-actions">
        <button class="mini-btn user-action" data-copy-link="${u.username || ""}" type="button" ${link ? "" : "disabled"}>Copy tg://</button>
        <button class="mini-btn user-action" data-copy-tme="${u.username || ""}" type="button" ${link ? "" : "disabled"}>Copy t.me</button>
        ${linkWeb ? `<button class="mini-btn user-action" data-copy-web="${u.username || ""}" type="button">Copy WEB</button>` : ""}
        <button class="mini-btn user-action" data-edit-user="${u.username || ""}" type="button">✎</button>
        <button class="mini-btn mini-btn--danger user-action" data-del-user="${u.username || ""}" type="button" ${lastActiveLock ? "disabled" : ""} title="${lastActiveLock ? "Нельзя удалить последнего активного пользователя" : "Удалить"}">✕</button>
      </div>
    `;
    row.dataset.link = link;
    row.dataset.linkTme = linkTme;
    row.dataset.linkWeb = linkWeb;
    row.dataset.linkWebTme = u.link_web_tme || "";
    row.dataset.secret = u.secret || "";
    row.dataset.sessions = String(sessions);
    body.appendChild(row);
  }
}

let mtpWebUiBusy = false;
let mtpWebUiTarget = false;
let mtpWebUiMessage = "";
let mtpWebUiToken = 0;

function paintMtprotoWebControl(web, cfgOk) {
  const info = web || {};
  const row = document.getElementById("mtpWebRow");
  const webToggle = document.getElementById("mtpWebToggle");
  const webHelp = document.getElementById("mtpWebHelp");
  const spinner = document.getElementById("mtpWebSpinner");
  const outbound = document.getElementById("mtpOutboundMode");
  const busy = mtpWebUiBusy || Boolean(info.busy);
  const message = busy ? String(info.phase_message || mtpWebUiMessage || "Выполняется…") : "";
  if (row) {
    row.classList.toggle("is-busy", busy);
    if (busy) row.setAttribute("aria-busy", "true");
    else row.removeAttribute("aria-busy");
  }
  if (spinner) spinner.classList.toggle("hidden", !busy);
  if (webToggle) {
    if (busy) {
      webToggle.checked = mtpWebUiBusy ? mtpWebUiTarget : Boolean(info.target_enabled);
      webToggle.disabled = true;
    } else {
      webToggle.checked = Boolean(info.enabled);
      webToggle.disabled = !cfgOk || !info.available;
    }
  }
  if (outbound) outbound.disabled = !cfgOk || busy;
  if (webHelp && !busy) {
    webHelp.textContent = info.available
      ? "Ссылки tg://webproxy рядом с обычными tg://. Обычный заход на домен открывает обложку сайта. Мост Telegram (/?bridge=) остаётся у релея. Смена домена обнуляет уже выданные WEB-ссылки."
      : String(info.unavailable_reason || "");
  }
  if (document.getElementById("mtpWebStatus")) {
    if (busy) {
      setStatusById("mtpWebStatus", "dot--warn", message);
      const overlay = document.getElementById("busyOverlay");
      if (overlay && !overlay.classList.contains("hidden") && message) setBusyOverlayText(message);
    } else if (!info.available) {
      setStatusById("mtpWebStatus", "dot--warn", "недоступен");
    } else if (info.phase === "failed" && info.phase_message) {
      setStatusById("mtpWebStatus", "dot--bad", info.phase_message);
    } else if (info.enabled && info.relay_active) {
      setStatusById("mtpWebStatus", "dot--ok", `включён · ${info.domain || ""}`.trim());
    } else if (info.enabled) {
      setStatusById("mtpWebStatus", "dot--bad", "включён, релей не активен");
    } else {
      setStatusById("mtpWebStatus", "dot--muted", "выключен");
    }
  }
}

async function refreshMtprotoState(state) {
  try {
    const s = await fetchJson("/api/mtproto/state");
    if (!s) return;

    state.mtproto = s;
    $("mtpConfigPathLabel").textContent = `Путь: ${s.config_path || "--"}`;
    const mtpCfgOverlay = $("mtpConfigModalOverlay");
    const mtpCfgEditorOpen = Boolean(mtpCfgOverlay && !mtpCfgOverlay.classList.contains("hidden"));
    if (!mtpCfgEditorOpen) {
      $("mtpConfigText").value = s.config_text || "";
    }

    const cfgOk = Boolean(s.config_exists);
    const mtInstallBtn = document.getElementById("mtpInstallBtn");
    if (mtInstallBtn) {
      mtInstallBtn.textContent = cfgOk ? "Обновить MTProto" : "Установить MTProto";
      mtInstallBtn.dataset.action = cfgOk ? "update" : "install";
    }
    setMtprotoPanelLocked(!cfgOk);
    const up = s.upstream || {};
    const outboundMode = up.mode === "egress" ? "egress" : up.mode === "tunnel" ? "tunnel" : "direct";
    const ob = $("mtpOutboundMode");
    if (ob) {
      ob.value = outboundMode;
      ob.disabled = !cfgOk;
    }
    const om = $("mtpOutboundMeta");
    if (om) {
      const parts = [];
      if (up.public_ip_derived) parts.push(`public_ip → ${up.public_ip_derived}`);
      if (up.middle_proxy_nat_ip_derived) parts.push(`middle_proxy_nat_ip → ${up.middle_proxy_nat_ip_derived}`);
      parts.push(`egress ${up.egress_dev || "—"} · ingress ${up.ingress_dev || "—"}`);
      const cfgIf = String(up.tunnel_interface_config || "").trim();
      if (cfgIf) parts.push(`[upstream.tunnel] ${cfgIf}`);
      if (up.tunnel_iface_up === false) parts.push("туннель не UP");
      om.textContent = parts.join(" · ");
    }
    const tunnelOutboundBroken =
      outboundMode === "tunnel" && (!state.tunnelUp || up.tunnel_iface_up === false);
    if ($("mtpOutboundStatus")) {
      if (tunnelOutboundBroken) {
        setStatusById(
          "mtpOutboundStatus",
          "dot--bad",
          "Туннельный интерфейс не работает — проверьте туннели или переключите исходящий на «Через egress»"
        );
      } else if (outboundMode === "tunnel" && state.tunnelUp) {
        setStatusById("mtpOutboundStatus", "dot--ok", "Туннельный интерфейс активен");
      } else {
        setStatusById("mtpOutboundStatus", "dot--muted", "—");
      }
    }

    const users = s.users || [];
    const pending = state.mtprotoPendingToggles || {};
    reconcileMtprotoPendingToggles(users, pending);
    renderMtprotoUsers(users, pending);
    const usersCount = Number(s.users_total ?? users.length);
    const sessionsOpen = Number(s.sessions_total ?? users.reduce((acc, u) => acc + Number(u.sessions || 0), 0));
    const sessionsCap = Number(s.sessions_cap ?? usersCount * 9);
    const unassigned = Number(s.unassigned ?? Math.max(0, sessionsCap - sessionsOpen));
    $("mtpUsersMeta").textContent = `${usersCount} users · sessions ${sessionsOpen}/${sessionsCap} · unassigned ${unassigned}`;

    const svcOk = Boolean((s.service || {}).ok);
    const n = users.length;
    if (!cfgOk) {
      setStatusById("mtprotoUsersStatus", "dot--warn", "MTProto не настроен (нет config.toml)");
    } else if (!svcOk) {
      setStatusById("mtprotoUsersStatus", "dot--warn", "конфиг есть, прокси не активен");
    } else if (n === 0) {
      setStatusById("mtprotoUsersStatus", "dot--muted", "в конфиге нет пользователей");
    } else {
      setStatusById("mtprotoUsersStatus", "dot--ok", `загружено — ${ruUsersCount(n)}`);
    }

    paintMtprotoWebControl(s.web || {}, cfgOk);

    setStatusById("mtpConfigStatus", s.config_exists ? "dot--ok" : "dot--warn", s.config_exists ? "загружен" : "не найден");
    const svc = s.service || {};
    const svcName = svc.name || "mtproto-proxy";
    const svcState = svc.state || "unknown";
    setStatusById(
      "mtprotoServiceStatus",
      svcOk ? "dot--ok" : "dot--bad",
      `health: ${svcName} ${svcState}`
    );

    const mh = s.masking_health || {};
    const ok = Boolean(mh.ok);
    const enabled = mh.enabled !== false;
    const mode = mh.mode || "local";
    const maskStatusRoot = document.getElementById("mtpMaskStatus");
    if (!enabled) {
      setStatusById("mtpMaskStatus", "dot--warn", "Выключено");
      if (maskStatusRoot) maskStatusRoot.title = "";
    } else if (ok) {
      if (mode === "remote") {
        setStatusById("mtpMaskStatus", "dot--ok", "Удалённый режим");
      } else {
        setStatusById("mtpMaskStatus", "dot--ok", "Норма");
      }
      if (maskStatusRoot) maskStatusRoot.title = "";
    } else {
      const detail = maskingIssueSummaryText(mh);
      const headline = mode === "remote" ? "Удалённый режим — " : "";
      setStatusById("mtpMaskStatus", "dot--warn", `${headline}${detail}`);
      if (maskStatusRoot) maskStatusRoot.title = detail;
    }

    if (!enabled) {
      setHealthRowStatus("mtpMaskModeStatus", "dot--warn", "выключено");
    } else if (mode === "remote") {
      setHealthRowStatus("mtpMaskModeStatus", "dot--ok", "удалённый");
    } else {
      setHealthRowStatus("mtpMaskModeStatus", "dot--ok", "локальный");
    }

    const endpoint = mh.endpoint || `127.0.0.1:${String(s.censorship?.mask_port ?? "--")}`;
    const endpointStateRaw = mh.endpoint_status || (mh.endpoint_ok ? "OK" : "DOWN");
    const epUp = String(endpointStateRaw).toUpperCase() === "OK" || mh.endpoint_ok === true;
    if (!enabled) {
      setHealthRowStatus("mtpMaskEndpointStatus", "dot--warn", "не используется");
    } else if (epUp) {
      setHealthRowStatus("mtpMaskEndpointStatus", "dot--ok", `${endpoint} (доступна)`);
    } else {
      setHealthRowStatus("mtpMaskEndpointStatus", "dot--bad", `${endpoint} (недоступна)`);
    }

    const nginx = mh.nginx || {};
    const na = String(nginx.active || "").toLowerCase();
    let ngxDot = "dot--unknown";
    if (na === "active") ngxDot = "dot--ok";
    else if (na === "inactive" || na === "failed") ngxDot = "dot--bad";
    else if (na) ngxDot = "dot--warn";
    const nginxText = `${systemdStateRu(nginx.active)} / ${systemdStateRu(nginx.enabled)}`;
    setHealthRowStatus("mtpMaskNginxStatus", ngxDot, nginxText);

    const timer = mh.health_timer || {};
    const ta = String(timer.active || "").toLowerCase();
    let timerDot = "dot--unknown";
    if (ta === "active") timerDot = "dot--ok";
    else if (ta === "inactive" || ta === "failed") timerDot = "dot--bad";
    else if (ta) timerDot = "dot--warn";
    const timerText = `${systemdStateRu(timer.active)} / ${systemdStateRu(timer.enabled)}`;
    setHealthRowStatus("mtpMaskTimerStatus", timerDot, timerText);
  } catch {
    setStatusById("mtprotoUsersStatus", "dot--bad", "ошибка загрузки");
    setStatusById("mtprotoServiceStatus", "dot--bad", "health: ошибка");
    setStatusById("mtpMaskStatus", "dot--bad", "ошибка загрузки");
    const upMetaErr = $("mtpOutboundMeta");
    if (upMetaErr) upMetaErr.textContent = "";
    const maskErrRoot = document.getElementById("mtpMaskStatus");
    if (maskErrRoot) maskErrRoot.title = "";
    setHealthRowStatus("mtpMaskModeStatus", "dot--bad", "ошибка загрузки");
    setHealthRowStatus("mtpMaskEndpointStatus", "dot--bad", "ошибка загрузки");
    setHealthRowStatus("mtpMaskNginxStatus", "dot--bad", "ошибка загрузки");
    setHealthRowStatus("mtpMaskTimerStatus", "dot--bad", "ошибка загрузки");
    setStatusById("mtpConfigStatus", "dot--bad", "ошибка загрузки");
    if ($("mtpOutboundStatus")) setStatusById("mtpOutboundStatus", "dot--bad", "ошибка загрузки");
  }
}

function findMtprotoUserInState(mtprotoState, username) {
  const list = (mtprotoState && mtprotoState.users) || [];
  return list.find((x) => String(x.username || "") === String(username));
}

/**
 * Server returns quickly and restarts MTProto in the background (same :443 would drop an in-flight request).
 * Poll /api/mtproto/state until the unit is healthy and optional predicate matches (config on disk).
 */
async function waitMtprotoHealthyAfterMutation(state, predicate, opts = {}) {
  const minWaitMs = opts.minWaitMs ?? 400;
  const timeoutMs = opts.timeoutMs ?? 90000;
  const pollMs = opts.pollMs ?? 300;
  const stableOkRounds = opts.stableOkRounds ?? 2;

  await sleepMs(minWaitMs);
  let streak = 0;
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    await refreshMtprotoState(state);
    const m = state.mtproto;
    const svcOk = Boolean(m && m.service && m.service.ok);
    const predOk = !predicate || predicate(m);
    if (svcOk && predOk) {
      streak++;
      if (streak >= stableOkRounds) return;
    } else {
      streak = 0;
    }
    await sleepMs(pollMs);
  }
  throw new Error("MTProto не поднялся после перезапуска или состояние не совпало с ожиданием");
}

function normalizeMtprotoConfigText(s) {
  return String(s || "")
    .replace(/\r\n/g, "\n")
    .replace(/\r/g, "\n");
}

async function waitMtprotoHealthyAfterConfigSave(state, appliedText) {
  const want = normalizeMtprotoConfigText(appliedText);
  await waitMtprotoHealthyAfterMutation(
    state,
    (m) => normalizeMtprotoConfigText(m && m.config_text) === want,
    {}
  );
}

async function waitMtprotoHealthyAfterUserMutation(state, spec) {
  const kind = spec.kind;
  if (kind === "upsert") {
    const un = spec.username;
    const sec = String(spec.secret || "");
    await waitMtprotoHealthyAfterMutation(
      state,
      (m) => {
        const u = findMtprotoUserInState(m, un);
        return Boolean(u && u.enabled !== false && String(u.secret || "").toLowerCase() === sec.toLowerCase());
      },
      {}
    );
    return;
  }
  if (kind === "delete") {
    const un = spec.username;
    await waitMtprotoHealthyAfterMutation(state, (m) => !findMtprotoUserInState(m, un), {});
    return;
  }
  if (kind === "toggle") {
    const un = spec.username;
    const want = Boolean(spec.enabled);
    await waitMtprotoHealthyAfterMutation(
      state,
      (m) => {
        const u = findMtprotoUserInState(m, un);
        if (!u) return false;
        return Boolean(u.enabled) === want;
      },
      {}
    );
    return;
  }
  throw new Error("waitMtprotoHealthyAfterUserMutation: unknown kind");
}

function dnsCfgBool(v, defaultVal = false) {
  if (v === true) return true;
  if (v === false) return false;
  if (v === "true" || v === 1) return true;
  if (v === "false" || v === 0 || v === "") return false;
  return defaultVal;
}

function markDnsPanelDirty() {
  window.__dnsPanelDirty = true;
  refreshSaveNeeded("dns");
}

function clearDnsPanelDirty() {
  window.__dnsPanelDirty = false;
  refreshSaveNeeded("dns");
}

async function refreshDnsPanel() {
  try {
    const data = await fetchJson("/api/dns/config");
    if (!data || !data.config) return;
    const c = data.config;
    const dirty = saveFormIsDirty("dns");
    if (!dirty) {
      $("dnsUpstreamTa").value = Array.isArray(c.upstream_servers) ? c.upstream_servers.join("\n") : "";
      $("dnsDnscryptTa").value = Array.isArray(c.dnscrypt_server_names) ? c.dnscrypt_server_names.join("\n") : "";
    }

    const dmOk = Boolean(data.dnsmasq_active);
    const dcOk = Boolean(data.dnscrypt_active);
    setHealthRowStatus("dnsHealthDnsmasqStatus", dmOk ? "dot--ok" : "dot--bad", dmOk ? "активен" : "не активен");
    setHealthRowStatus("dnsHealthDnscryptStatus", dcOk ? "dot--ok" : "dot--bad", dcOk ? "активен" : "не активен");

    const tl = data.dns_transport_lock || {};
    const tlOn = dnsCfgBool(c.dns_transport_lock_enabled);
    const tlToggle = $("dnsTransportLockToggle");
    if (!dirty && tlToggle) tlToggle.checked = tlOn;
    const tlActive = Boolean(tl.nft_active);
    let tlWarn = false;
    let tlDot = "dot--ok";
    let tlText = "—";
    if (!tlOn) {
      if (tlActive) {
        tlWarn = true;
        tlDot = "dot--warn";
        tlText =
          "в конфиге разблокировано, nft ещё есть — проверьте awg-uplink-dns-transport-lock.service";
      } else {
        tlDot = "dot--muted";
        tlText = "разблокировано";
      }
    } else if (tlActive) {
      tlDot = "dot--ok";
      tlText = "заблокировано";
    } else {
      tlWarn = true;
      tlDot = "dot--warn";
      tlText = "включено, nft не применён (journalctl -u awg-uplink-dns-transport-lock)";
    }
    setHealthRowStatus("dnsHealthDotStatus", tlDot, tlText);

    const w = data.amnezia_dns_watch || {};
    const present = w.container_present === undefined ? true : Boolean(w.container_present);
    const domainReq = Boolean(w.domain_routing_requires);
    const locked = w.toggle_locked === undefined ? false : Boolean(w.toggle_locked);
    const checked =
      w.toggle_checked === undefined ? dnsCfgBool(c.amnezia_dns_watch_enabled, true) : Boolean(w.toggle_checked);
    const toggleEl = $("dnsAmneziaWatchToggle");
    toggleEl.disabled = locked;
    if (!dirty || locked) toggleEl.checked = checked;

    const missingMsg = AMNEZIA_DNS_MISSING_MSG;
    const detail = String(w.detail || "").trim();

    let amDot = "dot--unknown";
    let amText = "ожидание";
    if (!present) {
      amDot = "dot--bad";
      amText = detail || missingMsg;
    } else if (!w.service_active) {
      amDot = "dot--bad";
      amText = "сервис контроля не активен";
    } else if (!dnsCfgBool(c.amnezia_dns_watch_enabled, true) && !domainReq) {
      amDot = "dot--warn";
      amText = "подмена выкл";
    } else {
      const st = w.status || "";
      const gw = w.forward_ip ? ` → ${w.forward_ip}` : "";
      if (st === "ok") {
        amDot = "dot--ok";
        amText = domainReq ? `подмена ок${gw} (обязательно для доменов)` : `подмена ок${gw}`;
      } else if (st === "disabled") {
        amDot = "dot--warn";
        amText = "подмена выкл";
      } else if (st === "no_container") {
        amDot = "dot--bad";
        amText = detail || missingMsg;
      } else if (st === "error") {
        amDot = "dot--bad";
        amText = detail ? `ошибка: ${detail}` : "ошибка подмены";
      } else {
        amDot = "dot--warn";
        amText = String(st || "ожидание");
      }
    }
    setHealthRowStatus("dnsHealthAmneziaStatus", amDot, amText);
    const amRoot = document.getElementById("dnsHealthAmneziaStatus");
    if (amRoot) amRoot.title = detail || (!present ? missingMsg : "");
    window.__amneziaDnsContainerPresent = present;

    let overallKind = "dot--ok";
    let overallText = "Норма";
    let sev = 0;
    if (!dmOk && !dcOk) sev = 2;
    else if (!dmOk || !dcOk) sev = 1;
    if (amDot === "dot--bad") sev = Math.max(sev, 2);
    else if (amDot === "dot--warn") sev = Math.max(sev, 1);
    if (tlWarn) sev = Math.max(sev, 1);
    if (sev >= 2) {
      overallKind = "dot--bad";
      if (!dmOk && !dcOk) overallText = "dnsmasq и dnscrypt-proxy не активны";
      else if (amDot === "dot--bad") overallText = "Проблема Amnezia DNS";
      else overallText = "Ошибка";
    } else if (sev === 1) {
      overallKind = "dot--warn";
      overallText = "Есть замечания";
    }
    setStatusById("dnsHealthOverallStatus", overallKind, overallText);

    const ts = data.domains_list_updated_at;
    $("dnsLastUpdated").textContent = ts
      ? `Списки доменов: ${fmtUnixLocal(ts)}`
      : "Списки доменов: не обновлялись";
    if (!dirty) {
      captureSaveSnapshot("dns");
    } else {
      refreshSaveNeeded("dns");
    }
  } catch {
    setStatusById("dnsHealthOverallStatus", "dot--bad", "ошибка загрузки");
    setHealthRowStatus("dnsHealthDnsmasqStatus", "dot--unknown", "—");
    setHealthRowStatus("dnsHealthDnscryptStatus", "dot--unknown", "—");
    setHealthRowStatus("dnsHealthAmneziaStatus", "dot--unknown", "—");
    setHealthRowStatus("dnsHealthDotStatus", "dot--unknown", "—");
    const amRoot = document.getElementById("dnsHealthAmneziaStatus");
    if (amRoot) amRoot.title = "";
  }
}

function initDnsPanel() {
  for (const id of ["dnsUpstreamTa", "dnsDnscryptTa"]) {
    $(id).addEventListener("input", () => markDnsPanelDirty());
  }
  $("dnsTransportLockToggle").addEventListener("change", () => markDnsPanelDirty());
  $("dnsAmneziaWatchToggle").addEventListener("change", () => markDnsPanelDirty());

  $("dnsApplyBtn").addEventListener("click", async () => {
    if (!saveFormCanApply("dns")) return;
    const btn = $("dnsApplyBtn");
    try {
      btn.disabled = true;
      const payload = {
        upstream_servers: $("dnsUpstreamTa").value,
        dnscrypt_server_names: $("dnsDnscryptTa").value,
        amnezia_dns_watch_enabled: $("dnsAmneziaWatchToggle").checked,
        dns_transport_lock_enabled: $("dnsTransportLockToggle").checked,
      };
      const res = await withBusyOverlay("Сохраняем настройки DNS…", async () => {
        return await postJsonAwaitTask("/api/dns/save", payload);
      });
      clearDnsPanelDirty();
      await refreshDnsPanel();
      captureSaveSnapshot("dns");
      const wr = res && res.amnezia_dns_watch;
      if (wr && wr.container_present === false && wr.domain_routing_requires) {
        toast(wr.detail || AMNEZIA_DNS_MISSING_MSG, "warn", 7000);
      }
      toast("DNS сохранён.", "ok", 2600);
    } catch (e) {
      toast(`Ошибка применения DNS: ${e?.message || "unknown"}`, "error", 3200);
    } finally {
      refreshSaveNeeded("dns");
    }
  });
  const dnsRefreshBtn = document.getElementById("dnsListsRefreshBtn");
  if (dnsRefreshBtn) {
    dnsRefreshBtn.addEventListener("click", async () => {
      try {
        dnsRefreshBtn.disabled = true;
        await withBusyOverlay("Обновляем списки доменов…", async () => {
          return await postJsonAwaitTask("/api/dns/lists/refresh", {});
        });
        await refreshDnsPanel();
        toast("Списки доменов обновлены.", "ok", 2600);
      } catch (e) {
        toast(`Ошибка обновления списков: ${e?.message || "unknown"}`, "error", 3200);
      } finally {
        dnsRefreshBtn.disabled = false;
      }
    });
  }
}

async function refreshNotificationsPanel() {
  try {
    const res = await fetchJson("/api/notifications/config");
    const cfg = (res && res.config) || {};
    const dirty = saveFormIsDirty("notify");
    if (!dirty) {
      $("notifyEnabledToggle").checked = Boolean(cfg.enabled);
      $("notifyServerUrl").value = cfg.server_url || "";
      $("notifyTopic").value = cfg.topic || "";
      await renderNotifyQr(cfg.subscribe_deeplink || "");
      const alerts = cfg.alerts || {};
      const tunnelsOn =
        alerts.tunnels !== undefined
          ? alerts.tunnels !== false
          : alerts.tunnel_failover !== false || alerts.tunnel_down !== false;
      $("notifyAlertTunnels").checked = tunnelsOn;
      $("notifyAlertListErrors").checked = alerts.list_update_errors !== false;
      $("notifyAlertServiceErrors").checked = alerts.service_start_errors !== false;
      captureSaveSnapshot("notify");
    } else {
      $("notifyServerUrl").value = cfg.server_url || "";
      $("notifyTopic").value = cfg.topic || "";
      await renderNotifyQr(cfg.subscribe_deeplink || "");
      refreshSaveNeeded("notify");
    }

    syncNotifySettingsLock();
    const svcOk = Boolean(cfg.ntfy_service_active);
    const hasTopic = Boolean(cfg.topic);
    const enabledNow = Boolean($("notifyEnabledToggle") && $("notifyEnabledToggle").checked);
    if (!hasTopic) {
      setStatusById("notifyServiceStatus", "dot--warn", "не настроено (запустите bootstrap)");
    } else if (!enabledNow) {
      setStatusById("notifyServiceStatus", "dot--warn", "уведомления выключены");
    } else if (!svcOk) {
      setStatusById("notifyServiceStatus", "dot--bad", "сервис ntfy не активен");
    } else {
      setStatusById("notifyServiceStatus", "dot--ok", "готово к отправке");
    }
  } catch (e) {
    setStatusById("notifyServiceStatus", "dot--bad", "ошибка загрузки");
  }
}

function syncNotifySettingsLock() {
  const enabled = Boolean($("notifyEnabledToggle") && $("notifyEnabledToggle").checked);
  const locked = !enabled;
  const notice = $("notifyOffNotice");
  if (notice) notice.hidden = enabled;
  const card = document.querySelector("#screen-notify .notify-card");
  if (card) card.classList.toggle("notify-card--off", locked);
  for (const id of ["notifyAlertTunnels", "notifyAlertListErrors", "notifyAlertServiceErrors"]) {
    const el = $(id);
    if (el) el.disabled = locked;
  }
  const alerts = document.querySelector("#screen-notify .notify-alerts-grid");
  if (alerts) alerts.classList.toggle("is-locked", locked);
  if ($("notifyTestBtn") && !$("notifyTestBtn").dataset.busy) $("notifyTestBtn").disabled = locked;

  const subscribe = document.querySelector("#screen-notify .notify-subscribe-block");
  if (subscribe) {
    subscribe.classList.toggle("is-locked", locked);
    subscribe.setAttribute("aria-disabled", locked ? "true" : "false");
  }
  for (const id of ["notifyServerUrl", "notifyTopic", "notifyCopyServerBtn", "notifyCopyTopicBtn"]) {
    const el = $(id);
    if (el) el.disabled = locked;
  }
  const qrWrap = $("notifyQrWrap");
  if (qrWrap) qrWrap.setAttribute("aria-disabled", locked ? "true" : "false");
  const qrCanvas = $("notifyQrCanvas");
  if (qrCanvas) {
    qrCanvas.setAttribute("aria-disabled", locked ? "true" : "false");
    qrCanvas.title = locked ? "Подписка недоступна, пока отправка выключена" : "";
  }
}

function copyNotifyField(inputId, label) {
  if (!$("notifyEnabledToggle") || !$("notifyEnabledToggle").checked) {
    toast("Уведомления выключены.", "warn", 2600);
    return;
  }
  const el = $(inputId);
  const text = (el && el.value) || "";
  if (!text) {
    toast(`${label}: пусто`, "warn", 2200);
    return;
  }
  navigator.clipboard
    .writeText(text)
    .then(() => toast(`${label} скопирован`, "ok", 1800))
    .catch(() => toast("Не удалось скопировать", "error", 2200));
}

let notifyQrLibPromise = null;

function loadNotifyQrLib() {
  if (window.QRCode) return Promise.resolve(window.QRCode);
  if (notifyQrLibPromise) return notifyQrLibPromise;
  notifyQrLibPromise = new Promise((resolve, reject) => {
    const script = document.createElement("script");
    script.src = `${basePath()}vendor/qrcode.min.js`;
    script.async = true;
    script.onload = () => {
      if (window.QRCode) resolve(window.QRCode);
      else reject(new Error("QRCode library missing"));
    };
    script.onerror = () => reject(new Error("QR library load failed"));
    document.head.appendChild(script);
  });
  return notifyQrLibPromise;
}

async function renderNotifyQr(deeplink) {
  const wrap = $("notifyQrWrap");
  const canvas = $("notifyQrCanvas");
  const err = $("notifyQrError");
  if (!wrap || !canvas) return;
  const link = String(deeplink || "").trim();
  if (err) err.classList.add("hidden");
  if (!link) {
    wrap.classList.add("hidden");
    return;
  }
  try {
    const QRCode = await loadNotifyQrLib();
    wrap.classList.remove("hidden");
    await QRCode.toCanvas(canvas, link, {
      width: 200,
      margin: 1,
      errorCorrectionLevel: "M",
    });
  } catch (e) {
    wrap.classList.add("hidden");
    if (err) err.classList.remove("hidden");
    console.warn("notify QR render failed", e);
  }
}

let coverFaviconPayload = null;

function readFileAsDataUrl(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result || ""));
    reader.onerror = () => reject(new Error("Не удалось прочитать файл"));
    reader.readAsDataURL(file);
  });
}

async function refreshCoverPanel() {
  try {
    const res = await fetchJson("/api/cover");
    if (!res) return;
    if (saveFormIsDirty("cover")) return;
    $("coverSiteName").value = res.site_name || "";
    $("coverTitle").value = res.title || "";
    $("coverHtml").value = res.html || "";
    const preview = $("coverFaviconPreview");
    preview.src = `${basePath()}cover-favicon?ts=${Date.now()}`;
    coverFaviconPayload = null;
    $("coverFaviconFile").value = "";
    setCoverFaviconFileName("");
    if (res.custom_html || res.custom_favicon) {
      setStatusById("coverStatus", "dot--ok", "сохранена своя обложка");
    } else {
      setStatusById("coverStatus", "dot--muted", "стандартная обложка");
    }
    captureSaveSnapshot("cover");
  } catch (e) {
    setStatusById("coverStatus", "dot--bad", "ошибка загрузки");
  }
}

function setCoverFaviconFileName(name) {
  const el = $("coverFaviconFileName");
  if (el) el.textContent = name || "Файл не выбран";
}

function initCoverPanel() {
  $("coverFaviconPickBtn").addEventListener("click", () => {
    $("coverFaviconFile").click();
  });
  $("coverFaviconFile").addEventListener("change", async () => {
    const file = $("coverFaviconFile").files && $("coverFaviconFile").files[0];
    if (!file) {
      coverFaviconPayload = null;
      setCoverFaviconFileName("");
      return;
    }
    try {
      const dataUrl = await readFileAsDataUrl(file);
      coverFaviconPayload = {
        favicon_base64: dataUrl,
        favicon_type: file.type || "",
      };
      $("coverFaviconPreview").src = dataUrl;
      setCoverFaviconFileName(file.name || "Файл выбран");
      refreshSaveNeeded("cover");
    } catch (e) {
      coverFaviconPayload = null;
      setCoverFaviconFileName("");
      toast(`Favicon: ${e?.message || "ошибка чтения"}`, "error", 2800);
    }
  });

  $("coverPreviewBtn").addEventListener("click", () => {
    window.open(`${basePath()}index.html`, "_blank", "noopener");
  });

  $("coverResetBtn").addEventListener("click", async () => {
    const btn = $("coverResetBtn");
    try {
      btn.disabled = true;
      await postJson("/api/cover/reset", {});
      coverFaviconPayload = null;
      delete window.__savedPanelForms.cover;
      delete window.__panelFormLoaded.cover;
      await refreshCoverPanel();
      toast("Обложка сброшена к стандартной.", "ok", 2400);
    } catch (e) {
      toast(`Ошибка сброса: ${e?.message || "unknown"}`, "error", 3200);
    } finally {
      btn.disabled = false;
    }
  });

  $("coverSaveBtn").addEventListener("click", async () => {
    if (!saveFormCanApply("cover")) return;
    const btn = $("coverSaveBtn");
    try {
      btn.disabled = true;
      const payload = {
        site_name: $("coverSiteName").value.trim(),
        title: $("coverTitle").value.trim(),
        html: $("coverHtml").value,
      };
      if (coverFaviconPayload) Object.assign(payload, coverFaviconPayload);
      await postJson("/api/cover/save", payload);
      await refreshCoverPanel();
      captureSaveSnapshot("cover");
      toast("Обложка сохранена.", "ok", 2400);
    } catch (e) {
      toast(`Ошибка сохранения: ${e?.message || "unknown"}`, "error", 3200);
    } finally {
      refreshSaveNeeded("cover");
    }
  });
}

function initNotificationsPanel() {
  $("notifyCopyServerBtn").addEventListener("click", () => copyNotifyField("notifyServerUrl", "URL сервера"));
  $("notifyCopyTopicBtn").addEventListener("click", () => copyNotifyField("notifyTopic", "Topic"));
  $("notifyEnabledToggle")?.addEventListener("change", () => {
    syncNotifySettingsLock();
    const status = $("notifyServiceStatus");
    const text = status && status.querySelector(".status-text");
    if (text && (text.textContent === "уведомления выключены" || text.textContent === "готово к отправке" || text.textContent === "отключено")) {
      if ($("notifyEnabledToggle").checked) setStatusById("notifyServiceStatus", "dot--ok", "готово к отправке");
      else setStatusById("notifyServiceStatus", "dot--warn", "уведомления выключены");
    }
  });

  $("notifySaveBtn").addEventListener("click", async () => {
    if (!saveFormCanApply("notify")) return;
    const btn = $("notifySaveBtn");
    try {
      btn.disabled = true;
      await withBusyOverlay("Сохраняем настройки уведомлений…", async () => {
        await postJson("/api/notifications/save", {
          enabled: $("notifyEnabledToggle").checked,
          alerts: {
            tunnels: $("notifyAlertTunnels").checked,
            list_update_errors: $("notifyAlertListErrors").checked,
            service_start_errors: $("notifyAlertServiceErrors").checked,
          },
        });
      });
      await refreshNotificationsPanel();
      if (window.__awgState && !saveFormIsDirty("interfaces")) {
        await initNetworkForm(window.__awgState);
      }
      captureSaveSnapshot("notify");
      toast("Настройки уведомлений сохранены.", "ok", 2400);
    } catch (e) {
      toast(`Ошибка сохранения: ${e?.message || "unknown"}`, "error", 3200);
    } finally {
      refreshSaveNeeded("notify");
    }
  });

  $("notifyTestBtn").addEventListener("click", async () => {
    const btn = $("notifyTestBtn");
    try {
      btn.dataset.busy = "1";
      btn.disabled = true;
      if (!$("notifyEnabledToggle") || !$("notifyEnabledToggle").checked) {
        toast("Уведомления выключены.", "warn", 2600);
        return;
      }
      const res = await postJson("/api/notifications/test", {});
      if (res && res.ok) {
        toast("Тестовое уведомление отправлено.", "ok", 2600);
      } else {
        toast((res && res.error) || "Не удалось отправить", "error", 3600);
      }
    } catch (e) {
      toast(`Ошибка: ${e?.message || "unknown"}`, "error", 3200);
    } finally {
      delete btn.dataset.busy;
      syncNotifySettingsLock();
    }
  });
}

const MTPROTO_INSTALL_RESUME_KEY = "awgResumeMtprotoInstall";

function panelPortFromLocation() {
  if (location.port) return Number(location.port);
  return location.protocol === "https:" ? 443 : 80;
}

function rememberMtprotoInstallResume() {
  try {
    sessionStorage.setItem(MTPROTO_INSTALL_RESUME_KEY, "1");
  } catch {
    /* ignore */
  }
}

function takeMtprotoInstallResume() {
  try {
    const resume = sessionStorage.getItem(MTPROTO_INSTALL_RESUME_KEY) === "1";
    sessionStorage.removeItem(MTPROTO_INSTALL_RESUME_KEY);
    return resume;
  } catch {
    return false;
  }
}

async function readMtprotoInstallStatusOnce() {
  const res = await fetch(`${basePath()}api/mtproto/install/status`, {
    credentials: "include",
    cache: "no-store",
  });
  if (res.status === 401) {
    redirectToWebUiLogin();
    throw new Error("Unauthorized");
  }
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  return await res.json();
}

async function followMtprotoPanelIfNeeded(status) {
  const here = panelPortFromLocation();
  const next = Number(status && status.new_panel_port);
  const candidates = [];
  if (next && next !== here) candidates.push(next);
  if (here !== 5000 && !candidates.includes(5000)) candidates.push(5000);
  for (const port of candidates) {
    const url = panelHttpsUrl(location.hostname, port);
    if (!(await panelAddressAnswers(url))) continue;
    rememberMtprotoInstallResume();
    window.location.replace(url);
    return true;
  }
  return false;
}

async function waitForMtprotoInstallStatus() {
  const startedAt = Date.now();
  let lastStatus = null;
  while (true) {
    try {
      lastStatus = await readMtprotoInstallStatusOnce();
    } catch (e) {
      if (String(e?.message || "") === "Unauthorized") throw e;
      if (await followMtprotoPanelIfNeeded(lastStatus)) {
        await sleepMs(1500);
        continue;
      }
      if (Date.now() - startedAt > 45 * 60 * 1000) {
        throw new Error("Превышено время ожидания установки MTProto.");
      }
      await sleepMs(2000);
      continue;
    }
    if (
      lastStatus &&
      lastStatus.panel_reconnect &&
      Number(lastStatus.new_panel_port) &&
      Number(lastStatus.new_panel_port) !== panelPortFromLocation()
    ) {
      if (await followMtprotoPanelIfNeeded(lastStatus)) {
        await sleepMs(1500);
        continue;
      }
    }
    if (!lastStatus || lastStatus.running !== true) {
      if (lastStatus && lastStatus.ok === false) {
        throw new Error(lastStatus.error || "install failed");
      }
      return lastStatus || {};
    }
    if (Date.now() - startedAt > 45 * 60 * 1000) {
      throw new Error("Превышено время ожидания установки MTProto.");
    }
    await sleepMs(2000);
  }
}

async function resumeMtprotoInstallIfNeeded(state) {
  if (!takeMtprotoInstallResume()) return;
  try {
    const st = await withBusyOverlay("Устанавливаем MTProto…", async () => waitForMtprotoInstallStatus());
    if (st && st.ok === false) {
      throw new Error(st.error || "install failed");
    }
    const ws = st && st.warnings;
    if (Array.isArray(ws) && ws.length) {
      toast(ws.join(" "), "warn", 5200);
    }
    if (st && st.ok === true) {
      toast("MTProto установлен.", "ok", 2600);
    } else {
      const mt = await fetchJson("/api/mtproto/state");
      if (!(mt && mt.config_exists)) {
        throw new Error("статус установки MTProto не подтвердился");
      }
      toast("MTProto установлен.", "ok", 2600);
    }
    if (st && st.panel_reconnect) {
      await followMtprotoPanelIfNeeded(st);
    }
  } catch (e) {
    toast(`Ошибка установки MTProto: ${e?.message || "unknown"}`, "error", 4200);
  }
  await refreshMtprotoState(state);
}

function initMtprotoPanel(state) {
  const mtInstallBtn = $("mtpInstallBtn");
  let pendingMtprotoAction = "install";
  const mtpWarnOverlay = $("mtpInstallWarnOverlay");
  const pendingToggles = (state.mtprotoPendingToggles = state.mtprotoPendingToggles || {});
  const closeMtpWarn = () => {
    mtpWarnOverlay.classList.add("hidden");
    mtpWarnOverlay.setAttribute("aria-hidden", "true");
  };
  const openMtpWarn = () => {
    mtpWarnOverlay.classList.remove("hidden");
    mtpWarnOverlay.setAttribute("aria-hidden", "false");
    $("mtpInstallWarnContinueBtn").focus();
  };
  $("mtpInstallWarnCloseBtn").addEventListener("click", closeMtpWarn);
  $("mtpInstallWarnCancelBtn").addEventListener("click", closeMtpWarn);
  mtpWarnOverlay.addEventListener("click", (ev) => {
    if (ev.target && ev.target.id === "mtpInstallWarnOverlay") closeMtpWarn();
  });

  async function runMtprotoInstallAction(action) {
    const title = action === "update" ? "Обновляем MTProto…" : "Устанавливаем MTProto…";
    try {
      mtInstallBtn.disabled = true;
      const res = await withBusyOverlay(title, async () => {
        await postJson("/api/mtproto/install", { action });
        return await waitForMtprotoInstallStatus();
      });
      const ws = res && res.warnings;
      if (Array.isArray(ws) && ws.length) {
        toast(ws.join(" "), "warn", 5200);
      }
      toast(action === "update" ? "MTProto обновлен." : "MTProto установлен.", "ok", 2600);
      if (res && res.panel_reconnect) {
        await followMtprotoPanelIfNeeded(res);
      }
      await refreshMtprotoState(state);
    } catch (e) {
      toast(`Ошибка установки MTProto: ${e?.message || "unknown"}`, "error", 4200);
      await refreshMtprotoState(state);
    } finally {
      mtInstallBtn.disabled = false;
    }
  }

  $("mtpInstallWarnContinueBtn").addEventListener("click", async () => {
    closeMtpWarn();
    await runMtprotoInstallAction(pendingMtprotoAction);
  });

  mtInstallBtn.addEventListener("click", async () => {
    const action = String(mtInstallBtn.dataset.action || "auto").toLowerCase();
    pendingMtprotoAction = action === "update" ? "update" : "install";
    openMtpWarn();
  });

  $("mtpOpenAddUserBtn").addEventListener("click", () => {
    state.editingUser = "";
    $("mtpUserModalTitle").textContent = "Add User";
    $("mtpUserName").disabled = false;
    $("mtpUserName").value = "";
    $("mtpUserSecret").value = "";
    setUserFormStatus("");
    captureDialogSave("mtpUser");
    $("mtpUserModalOverlay").classList.remove("hidden");
  });
  $("mtpOpenConfigBtn").addEventListener("click", () => {
    captureDialogSave("mtpConfig");
    $("mtpConfigModalOverlay").classList.remove("hidden");
  });

  async function confirmMtprotoWebSave(enabled, previousStartedAt) {
    const deadline = Date.now() + 180000;
    let sawThisSave = false;
    while (Date.now() < deadline) {
      await sleepMs(800);
      let status = null;
      let state = null;
      try {
        const statusRes = await fetch(`${basePath()}api/mtproto/web/status`, {
          credentials: "include",
          cache: "no-store",
        });
        const stateRes = await fetch(`${basePath()}api/mtproto/state`, {
          credentials: "include",
          cache: "no-store",
        });
        if (statusRes.status === 401 || stateRes.status === 401) {
          redirectToWebUiLogin();
          throw new Error("Unauthorized");
        }
        if (statusRes.ok) status = await statusRes.json();
        if (stateRes.ok) state = await stateRes.json();
      } catch (e) {
        if (String(e?.message || "") === "Unauthorized") throw e;
        continue;
      }
      const startedAt = Number(status && status.started_at) || 0;
      if (startedAt > previousStartedAt) sawThisSave = true;
      if (!sawThisSave) continue;
      if (status && status.running) continue;
      if (status && status.ok === false) {
        throw new Error(String(status.error || "Не удалось переключить WEB-прокси"));
      }
      const webOn = Boolean(state && state.web && state.web.enabled);
      if (status && status.ok && webOn === Boolean(enabled)) return;
    }
    throw new Error("Не удалось подтвердить сохранение WEB-прокси");
  }

  const webToggle = $("mtpWebToggle");
  if (webToggle) {
    webToggle.addEventListener("change", async () => {
      const enabled = Boolean(webToggle.checked);
      if (!enabled) {
        const ok = await confirmDelete({
          title: "Выключить WEB-прокси?",
          text: "Уже выданные ссылки tg://webproxy перестанут работать. Ссылки tg:// для телефонов останутся.",
          confirmLabel: "Выключить",
        });
        if (!ok) {
          webToggle.checked = true;
          return;
        }
      }
      const token = ++mtpWebUiToken;
      mtpWebUiBusy = true;
      mtpWebUiTarget = enabled;
      mtpWebUiMessage = enabled ? "Включаем WEB-прокси…" : "Выключаем WEB-прокси…";
      paintMtprotoWebControl(
        { available: true, enabled, busy: true, phase_message: mtpWebUiMessage, target_enabled: enabled },
        true
      );
      let stopPoll = false;
      const poll = (async () => {
        while (!stopPoll && mtpWebUiToken === token) {
          await sleepMs(800);
          if (stopPoll || mtpWebUiToken !== token) return;
          try {
            const res = await fetch(`${basePath()}api/mtproto/web/status`, {
              credentials: "include",
              cache: "no-store",
            });
            if (!res.ok || stopPoll || mtpWebUiToken !== token) continue;
            const st = await res.json();
            if (!st || !st.running || !st.message || stopPoll || mtpWebUiToken !== token || !mtpWebUiBusy) continue;
            mtpWebUiMessage = String(st.message);
            paintMtprotoWebControl(
              {
                available: true,
                busy: true,
                phase_message: mtpWebUiMessage,
                target_enabled: Boolean(st.target_enabled),
                enabled: Boolean(st.target_enabled),
              },
              true
            );
          } catch (_) {}
        }
      })();
      let previousStartedAt = 0;
      try {
        const before = await fetch(`${basePath()}api/mtproto/web/status`, {
          credentials: "include",
          cache: "no-store",
        });
        if (before.ok) {
          const st = await before.json();
          previousStartedAt = Number(st && st.started_at) || 0;
        }
      } catch (_) {}
      try {
        await withBusyOverlay(mtpWebUiMessage, async () => {
          try {
            await postJson("/api/mtproto/web", { enabled });
          } catch (e) {
            if (!isTransientFetchError(e)) throw e;
            await confirmMtprotoWebSave(enabled, previousStartedAt);
          }
        });
        toast(enabled ? "WEB-прокси включён." : "WEB-прокси выключен.", "ok", 2600);
      } catch (e) {
        toast(String(e?.message || "Не удалось переключить WEB-прокси").replace(/^"|"$/g, ""), "error", 5200);
      } finally {
        stopPoll = true;
        if (mtpWebUiToken === token) {
          mtpWebUiBusy = false;
          mtpWebUiMessage = "";
        }
      }
      await refreshMtprotoState(state);
      void poll;
    });
  }

  const outboundSel = $("mtpOutboundMode");
  if (outboundSel) {
    outboundSel.addEventListener("change", async () => {
      const mode = String(outboundSel.value || "direct").trim();
      try {
        const res = await withBusyOverlay("Применяем исходящий интерфейс MTProto…", async () => {
          return await postJson("/api/mtproto/outbound/set", { mode });
        });
        if (!res || !res.ok) {
          toast((res && res.error) || "Не удалось применить исходящий интерфейс или перезапустить сервис.", "error", 4200);
        } else {
          toast("MTProto: config.toml обновлён, сервис перезапущен.", "ok", 2200);
        }
        const ws = res && res.warnings;
        if (ws && ws.length) toast(ws.join(" "), "warn", 5200);
        await refreshMtprotoState(state);
        await refreshTunnelsState(state);
      } catch (e) {
        toast(`Ошибка: ${e?.message || "unknown"}`, "error", 3200);
        await refreshMtprotoState(state);
        await refreshTunnelsState(state);
      }
    });
  }

  $("mtpUserModalCloseBtn").addEventListener("click", () => {
    setUserFormStatus("");
    $("mtpUserModalOverlay").classList.add("hidden");
  });
  $("mtpUserModalCancelBtn").addEventListener("click", () => {
    setUserFormStatus("");
    $("mtpUserModalOverlay").classList.add("hidden");
  });
  $("mtpConfigModalCloseBtn").addEventListener("click", () => $("mtpConfigModalOverlay").classList.add("hidden"));
  $("mtpConfigModalCancelBtn").addEventListener("click", () => $("mtpConfigModalOverlay").classList.add("hidden"));

  $("mtpUserSaveBtn").addEventListener("click", async () => {
    if (!dialogSaveIsDirty("mtpUser")) return;
    const username = $("mtpUserName").value.trim();
    let secret = $("mtpUserSecret").value.trim();
    if (!username) {
      setUserFormStatus("Введите имя пользователя.", "error");
      return;
    }
    if (!secret) {
      secret = randomHex(16);
      $("mtpUserSecret").value = secret;
      setUserFormStatus("Секрет сгенерирован автоматически.", "ok");
    }
    if (!isSecretValid(secret)) {
      setUserFormStatus("Неверный secret: нужен формат 32 hex-символа.", "error");
      $("mtpUserSecret").focus();
      return;
    }
    try {
      await withBusyOverlay("Сохраняем пользователя MTProto…", async () => {
        await postJson("/api/mtproto/users/upsert", { username, secret });
        setBusyOverlayText("Дожидаемся перезапуска MTProto…");
        await waitMtprotoHealthyAfterUserMutation(state, { kind: "upsert", username, secret });
      });
      setUserFormStatus("Сохранено.", "ok");
      toast("Пользователь сохранен.", "ok");
      $("mtpUserName").value = "";
      $("mtpUserSecret").value = "";
      $("mtpUserModalOverlay").classList.add("hidden");
    } catch (e) {
      setUserFormStatus(`Ошибка сохранения: ${e && e.message ? e.message : e}`, "error");
      toast("Ошибка сохранения пользователя.", "error", 2200);
    }
  });

  $("mtpUsersBody").addEventListener("click", async (ev) => {
    const t = ev.target;
    if (!(t instanceof HTMLElement)) return;
    const uname = t.getAttribute("data-del-user");
    const toggleUser = t.getAttribute("data-toggle-user");
    const copyUser = t.getAttribute("data-copy-link");
    const copyTmeUser = t.getAttribute("data-copy-tme");
    const editUser = t.getAttribute("data-edit-user");
    if (uname) {
      const ok = await confirmDelete({
        title: "Удаление пользователя MTProto",
        text: `Вы действительно хотите удалить пользователя "${uname}"? Это действие необратимо.`,
      });
      if (!ok) return;
      try {
        await withBusyOverlay("Удаляем пользователя MTProto…", async () => {
          await postJson("/api/mtproto/users/delete", { username: uname });
          setBusyOverlayText("Дожидаемся перезапуска MTProto…");
          await waitMtprotoHealthyAfterUserMutation(state, { kind: "delete", username: uname });
        });
        toast("Пользователь удален.", "ok");
      } catch {
        setStatusById("mtprotoUsersStatus", "dot--bad", "ошибка удаления");
        toast("Ошибка удаления пользователя.", "error", 2200);
      }
      return;
    }
    if (toggleUser) {
      const enabledNow = t.getAttribute("data-enabled") === "1";
      const targetEnabled = !enabledNow;
      pendingToggles[toggleUser] = { enabled: targetEnabled };
      if (state.mtproto && Array.isArray(state.mtproto.users)) {
        renderMtprotoUsers(state.mtproto.users, pendingToggles);
      }
      try {
        await withBusyOverlay("Переключаем пользователя MTProto…", async () => {
          await postJson("/api/mtproto/users/toggle", { username: toggleUser, enabled: targetEnabled });
          setBusyOverlayText("Дожидаемся перезапуска MTProto…");
          await waitMtprotoHealthyAfterUserMutation(state, {
            kind: "toggle",
            username: toggleUser,
            enabled: targetEnabled,
          });
        });
        delete pendingToggles[toggleUser];
        await refreshMtprotoState(state);
        toast(enabledNow ? "Пользователь выключен." : "Пользователь включен.", "ok");
      } catch {
        delete pendingToggles[toggleUser];
        await refreshMtprotoState(state);
        setStatusById("mtprotoUsersStatus", "dot--bad", "ошибка переключения");
        toast("Ошибка переключения пользователя.", "error", 2200);
      }
      return;
    }
    const copyWebUser = t.getAttribute("data-copy-web");
    if (copyUser || copyTmeUser) {
      const card = t.closest(".mtp-user-item");
      const link = card ? card.dataset.link || "" : "";
      const linkTme = card ? card.dataset.linkTme || "" : "";
      if (!link) return;
      if (copyUser) {
        const ok = await copyText(link);
        toast(ok ? "Ссылка tg:// скопирована." : "Не удалось скопировать ссылку.", ok ? "ok" : "error");
      } else if (copyTmeUser) {
        const ok = await copyText(linkTme || tgToTme(link));
        toast(ok ? "Ссылка t.me скопирована." : "Не удалось скопировать ссылку.", ok ? "ok" : "error");
      }
      return;
    }
    if (copyWebUser) {
      const card = t.closest(".mtp-user-item");
      const linkWeb = card ? card.dataset.linkWeb || "" : "";
      if (!linkWeb) return;
      const ok = await copyText(linkWeb);
      toast(ok ? "Ссылка tg://webproxy скопирована." : "Не удалось скопировать ссылку.", ok ? "ok" : "error");
      return;
    }
    if (editUser) {
      const card = t.closest(".mtp-user-item");
      $("mtpUserModalTitle").textContent = "Edit User";
      $("mtpUserName").value = editUser;
      $("mtpUserName").disabled = true;
      $("mtpUserSecret").value = card ? card.dataset.secret || "" : "";
      setUserFormStatus("");
      captureDialogSave("mtpUser");
      $("mtpUserModalOverlay").classList.remove("hidden");
      return;
    }
  });

  $("mtpConfigSaveBtn").addEventListener("click", async () => {
    if (!dialogSaveIsDirty("mtpConfig")) return;
    try {
      const res = await withBusyOverlay("Сохраняем config.toml MTProto…", async () => {
        const r = await postJson("/api/mtproto/config/save", { config_text: $("mtpConfigText").value });
        if (r && r.restart_deferred) {
          setBusyOverlayText("Дожидаемся перезапуска MTProto…");
          const applied =
            r && typeof r.config_text_applied === "string" ? r.config_text_applied : null;
          if (applied !== null) {
            await waitMtprotoHealthyAfterConfigSave(state, applied);
          } else {
            await waitMtprotoHealthyAfterMutation(state, null, {});
          }
        }
        return r;
      });
      setStatusById("mtpConfigStatus", "dot--ok", "сохранено");
      $("mtpConfigModalOverlay").classList.add("hidden");
      await refreshMtprotoState(state);
      toast("config.toml сохранен.", "ok");
      const sync = res && res.mtproto_sync;
      if (sync && sync.warnings && sync.warnings.length) toast(sync.warnings.join(" "), "warn", 5200);
      if (sync && !sync.ok && sync.error) toast(sync.error, "error", 3800);
    } catch {
      setStatusById("mtpConfigStatus", "dot--bad", "ошибка сохранения");
      toast("Ошибка сохранения config.toml.", "error", 2200);
    }
  });
}

function ifaceIngressSplitActive(cfg) {
  const ed = String((cfg && cfg.egress_dev) || $("egressDev")?.value || "").trim();
  const eip = String((cfg && cfg.egress_ip) || $("egressIp")?.value || "").trim();
  const id = String((cfg && cfg.ingress_dev) || $("ingressDev")?.value || "").trim();
  const iip = String((cfg && cfg.ingress_ip) || $("ingressIp")?.value || "").trim();
  return Boolean(iip && id && (iip !== eip || id !== ed));
}

function firewallServiceRows(fw) {
  if (fw && Array.isArray(fw.service_rows) && fw.service_rows.length) return fw.service_rows;
  return [];
}

function ifaceFwStatusItem(kind, text, title) {
  const item = document.createElement("div");
  item.className = "status";
  if (title) item.title = title;
  const dot = document.createElement("span");
  dot.className = "dot " + kind;
  const label = document.createElement("span");
  label.className = "status-text";
  label.textContent = text;
  item.appendChild(dot);
  item.appendChild(label);
  return item;
}

function ifaceFwToggle(checked, locked, datasetKey, serviceId, title) {
  const wrap = document.createElement("label");
  wrap.className = "toggle-switch" + (locked ? " is-locked" : "");
  wrap.title = title;
  const input = document.createElement("input");
  input.type = "checkbox";
  input.setAttribute("role", "switch");
  input.checked = Boolean(checked);
  input.disabled = Boolean(locked);
  input.dataset[datasetKey] = serviceId;
  const slider = document.createElement("span");
  slider.className = "toggle-switch-slider";
  slider.setAttribute("aria-hidden", "true");
  wrap.appendChild(input);
  wrap.appendChild(slider);
  return wrap;
}

function ifaceFirewallSplitNow(cfg) {
  return ifaceIngressSplitActive(cfg || currentIfaceCfgFromForm());
}

function renderIfaceFirewallServices(fw, cfg) {
  const box = $("ifaceFwServices");
  if (!box) return;
  const rows = firewallServiceRows(fw);
  const split = ifaceFirewallSplitNow(cfg);
  box.replaceChildren();
  box.classList.toggle("iface-fw-services--shared", !split);
  if (!rows.length) return;
  const head = document.createElement("div");
  head.className = "iface-fw-service iface-fw-service--head" + (split ? "" : " iface-fw-service--shared");
  const columns = split
    ? ["Служба", "Порт", "Ingress", "Egress", "Статус", "", ""]
    : ["Служба", "Порт", "Открыта", "Статус", "", ""];
  for (const text of columns) {
    const cell = document.createElement("div");
    cell.textContent = text;
    head.appendChild(cell);
  }
  box.appendChild(head);
  for (const row of rows) {
    const line = document.createElement("div");
    line.className = "iface-fw-service";
    line.dataset.service = row.id;
    line.dataset.prevIngress = row.ingress ? "1" : "0";
    line.dataset.prevEgress = row.egress ? "1" : "0";
    line.dataset.portEditable = row.port_editable ? "1" : "0";
    if (row.custom) {
      line.dataset.custom = "1";
      line.dataset.customName = row.name || "";
      line.dataset.customProto = String(row.proto || "tcp").toLowerCase();
      line.dataset.customPort = String(row.port || "");
    }
    const name = document.createElement("div");
    name.className = "iface-fw-service__name";
    name.textContent = row.label || row.id;
    const portWrap = document.createElement("div");
    portWrap.className = "iface-fw-service__port";
    const portValue = document.createElement("span");
    portValue.className = "iface-fw-service__port-value";
    const proto = String(row.proto || "tcp").toUpperCase();
    portValue.textContent = `${row.port || ""}/${proto}`;
    const port = document.createElement("input");
    port.className = "iface-fw-service__port-input";
    port.type = "number";
    port.min = "1";
    port.max = "65535";
    port.value = String(row.port || "");
    port.dataset.servicePort = row.id;
    port.hidden = true;
    port.setAttribute("aria-label", "Порт " + (row.label || row.id));
    portWrap.appendChild(portValue);
    portWrap.appendChild(port);
    const editCell = document.createElement("div");
    editCell.className = "iface-fw-service__action";
    const edit = document.createElement("button");
    edit.type = "button";
    edit.className = "mini-btn user-action iface-fw-service__edit";
    edit.dataset.serviceEdit = row.id;
    edit.textContent = "✎";
    if (row.port_editable) {
      edit.title = "Изменить порт";
      edit.setAttribute("aria-label", "Изменить порт " + (row.label || row.id));
      edit.addEventListener("click", () => {
        if (edit.disabled) return;
        openIfacePortModal(row.id, row.label || row.id, port.value || row.port);
      });
    } else {
      edit.disabled = true;
      edit.title = "Порт этой службы изменить нельзя";
      edit.setAttribute("aria-label", "Порт службы " + (row.label || row.id) + " изменить нельзя");
    }
    editCell.appendChild(edit);
    const removeCell = document.createElement("div");
    removeCell.className = "iface-fw-service__action";
    const remove = document.createElement("button");
    remove.type = "button";
    remove.className = "mini-btn user-action iface-fw-service__remove";
    remove.dataset.serviceRemove = row.id;
    remove.textContent = "✕";
    if (row.custom) {
      remove.title = "Удалить службу";
      remove.setAttribute("aria-label", "Удалить службу " + (row.label || row.id));
      remove.addEventListener("click", () => {
        if (remove.disabled) return;
        const fw = collectIfaceFirewallDraft();
        renderIfaceFirewallServices({ service_rows: fw.rows.filter((item) => item.id !== row.id) }, currentIfaceCfgFromForm());
        if (window.__awgState) window.__awgState.ifaceFwSyncDirty = true;
        refreshSaveNeeded("interfaces");
      });
    } else {
      remove.disabled = true;
      remove.title = "Встроенную службу удалить нельзя";
      remove.setAttribute("aria-label", "Встроенную службу " + (row.label || row.id) + " удалить нельзя");
    }
    removeCell.appendChild(remove);
    const sharedOn = Boolean(row.ingress || row.egress || row.open_ingress || row.open_egress);
    const sharedLocked = Boolean(row.ingress_locked || row.egress_locked);
    const status = document.createElement("div");
    status.className = "iface-fw-service__status";
    const runningText = row.running ? "запущена" : "не запущена";
    status.appendChild(ifaceFwStatusItem(row.running ? "dot--ok" : "dot--bad", runningText, runningText));
    line.appendChild(name);
    line.appendChild(portWrap);
    const sides = document.createElement("div");
    sides.className = "iface-fw-service__sides";
    if (split) {
      const ingress = document.createElement("div");
      ingress.className = "iface-fw-service__side";
      ingress.appendChild(
        ifaceFwToggle(row.ingress, row.ingress_locked, "serviceIngress", row.id, "Ingress " + (row.label || row.id)),
      );
      const egress = document.createElement("div");
      egress.className = "iface-fw-service__side";
      egress.appendChild(
        ifaceFwToggle(row.egress, row.egress_locked, "serviceEgress", row.id, "Egress " + (row.label || row.id)),
      );
      const ingressText = row.open_ingress ? "открыта на ingress" : "закрыта на ingress";
      const egressText = row.open_egress ? "открыта на egress" : "закрыта на egress";
      status.appendChild(
        ifaceFwStatusItem(row.open_ingress ? "dot--ok" : "dot--muted", ingressText, ingressText),
      );
      status.appendChild(
        ifaceFwStatusItem(row.open_egress ? "dot--ok" : "dot--muted", egressText, egressText),
      );
      sides.appendChild(ingress);
      sides.appendChild(egress);
    } else {
      line.classList.add("iface-fw-service--shared");
      const shared = document.createElement("div");
      shared.className = "iface-fw-service__side";
      line.dataset.sharedLocked = sharedLocked ? "1" : "0";
      shared.appendChild(
        ifaceFwToggle(sharedOn, sharedLocked, "serviceShared", row.id, "Открыта " + (row.label || row.id)),
      );
      const sharedText = sharedOn ? "открыта" : "закрыта";
      status.appendChild(ifaceFwStatusItem(sharedOn ? "dot--ok" : "dot--muted", sharedText, sharedText));
      sides.appendChild(shared);
    }
    line.appendChild(sides);
    line.appendChild(status);
    line.appendChild(editCell);
    line.appendChild(removeCell);
    box.appendChild(line);
  }
}

function ifaceFwCustomLabel(name, port, proto) {
  const cleaned = String(name || "").trim();
  if (cleaned) return cleaned;
  return `Порт ${port}/${String(proto || "tcp").toUpperCase()}`;
}

function collectIfaceFirewallServices() {
  const services = {};
  const ports = {};
  const custom = [];
  const box = $("ifaceFwServices");
  if (!box) return { services, ports, custom_services: custom };
  for (const line of box.querySelectorAll(".iface-fw-service")) {
    const id = line.dataset.service;
    if (!id) continue;
    const sides = ifaceFirewallSidesFromLine(line, id);
    const port = line.querySelector(`[data-service-port="${id}"]`);
    if (line.dataset.custom === "1") {
      custom.push({
        id,
        name: line.dataset.customName || "",
        port: Number(line.dataset.customPort || (port && port.value) || 0),
        proto: String(line.dataset.customProto || "tcp").toLowerCase(),
        ingress: sides.ingress,
        egress: sides.egress,
      });
      continue;
    }
    services[id] = {
      ingress: sides.ingress,
      egress: sides.egress,
    };
    if (port) ports[id] = port.value;
  }
  return { services, ports, custom_services: custom };
}

function ifaceFirewallSidesFromLine(line, id) {
  const shared = line.querySelector(`[data-service-shared="${id}"]`);
  if (shared) {
    const on = Boolean(shared.checked);
    const prevIngress = line.dataset.prevIngress === "1";
    const prevEgress = line.dataset.prevEgress === "1";
    if (on === (prevIngress || prevEgress)) {
      return { ingress: prevIngress, egress: prevEgress, shared: true, locked: line.dataset.sharedLocked === "1" || Boolean(shared.disabled) };
    }
    return { ingress: on, egress: on, shared: true, locked: line.dataset.sharedLocked === "1" || Boolean(shared.disabled) };
  }
  const ing = line.querySelector(`[data-service-ingress="${id}"]`);
  const eg = line.querySelector(`[data-service-egress="${id}"]`);
  return {
    ingress: Boolean(ing && ing.checked),
    egress: Boolean(eg && eg.checked),
    shared: false,
    ingressLocked: Boolean(ing && ing.disabled),
    egressLocked: Boolean(eg && eg.disabled),
  };
}

function collectIfaceFirewallDraft() {
  const collected = collectIfaceFirewallServices();
  const rows = [];
  const box = $("ifaceFwServices");
  if (box) {
    for (const line of box.querySelectorAll(".iface-fw-service[data-service]")) {
      const id = line.dataset.service;
      const sides = ifaceFirewallSidesFromLine(line, id);
      const custom = line.dataset.custom === "1";
      const port = custom
        ? Number(line.dataset.customPort || 0)
        : Number((line.querySelector(`[data-service-port="${id}"]`) || {}).value || 0);
      const proto = custom ? String(line.dataset.customProto || "tcp").toLowerCase() : "tcp";
      const name = custom ? line.dataset.customName || "" : "";
      const labelNode = line.querySelector(".iface-fw-service__name");
      const statuses = [...line.querySelectorAll(".iface-fw-service__status .status-text")].map((el) => el.textContent.trim());
      const open = sides.ingress || sides.egress;
      rows.push({
        id,
        label: custom ? ifaceFwCustomLabel(name, port, proto) : (labelNode ? labelNode.textContent.trim() : id),
        name,
        port,
        proto,
        custom,
        ingress: sides.ingress,
        egress: sides.egress,
        ingress_locked: sides.shared ? Boolean(sides.locked) : Boolean(sides.ingressLocked),
        egress_locked: sides.shared ? Boolean(sides.locked) : Boolean(sides.egressLocked),
        port_editable: line.dataset.portEditable === "1",
        running: statuses.includes("запущена"),
        open_ingress: sides.shared ? open : sides.ingress,
        open_egress: sides.shared ? open : sides.egress,
        status: "",
      });
    }
  }
  return { ...collected, rows };
}

function ifaceFirewallSaveBody() {
  const collected = collectIfaceFirewallServices();
  return {
    enabled: !$("ifaceFwEnabled") || $("ifaceFwEnabled").checked,
    services: collected.services,
    ports: collected.ports,
    custom_services: collected.custom_services,
  };
}

let ifacePortEdit = null;

function closeIfacePortModal() {
  const overlay = $("ifacePortModalOverlay");
  if (!overlay) return;
  overlay.classList.add("hidden");
  overlay.setAttribute("aria-hidden", "true");
  ifacePortEdit = null;
}

function openIfacePortModal(serviceId, label, currentPort) {
  const overlay = $("ifacePortModalOverlay");
  const input = $("ifacePortModalInput");
  const result = $("ifacePortModalResult");
  if (!overlay || !input) return;
  ifacePortEdit = { id: serviceId, label: label || serviceId, current: String(currentPort || "") };
  $("ifacePortModalTitle").textContent = "Изменить порт: " + ifacePortEdit.label;
  $("ifacePortModalHelp").textContent = "Сейчас порт " + ifacePortEdit.current + ". Введите новый порт и сохраните. Отмена оставит текущий порт.";
  input.value = ifacePortEdit.current;
  if (result) result.textContent = "";
  if ($("ifacePortModalCancelBtn")) $("ifacePortModalCancelBtn").textContent = "Отмена";
  if ($("ifacePortModalSaveBtn")) {
    $("ifacePortModalSaveBtn").hidden = false;
    captureDialogSave("ifacePort");
  }
  overlay.classList.remove("hidden");
  overlay.setAttribute("aria-hidden", "false");
  input.focus();
  input.select();
}

function initIfacePortModal() {
  const overlay = $("ifacePortModalOverlay");
  if (!overlay) return;
  const cancel = () => closeIfacePortModal();
  $("ifacePortModalCancelBtn")?.addEventListener("click", cancel);
  $("ifacePortModalCloseBtn")?.addEventListener("click", cancel);
  if ($("ifacePortModalCancelBtn")) $("ifacePortModalCancelBtn").textContent = "Отмена";
  overlay.addEventListener("click", (ev) => {
    if (ev.target === overlay) cancel();
  });
  $("ifacePortModalSaveBtn")?.addEventListener("click", async () => {
    if (!ifacePortEdit) return;
    if (!dialogSaveIsDirty("ifacePort")) return;
    const input = $("ifacePortModalInput");
    const result = $("ifacePortModalResult");
    const next = Number(input && input.value);
    if (!Number.isInteger(next) || next < 1 || next > 65535) {
      if (result) result.textContent = "Укажите порт от 1 до 65535.";
      return;
    }
    const portInput = document.querySelector(`[data-service-port="${ifacePortEdit.id}"]`);
    if (!portInput) {
      if (result) result.textContent = "Не удалось найти порт этой службы.";
      return;
    }
    const previous = portInput.value;
    portInput.value = String(next);
    if (window.__awgState) window.__awgState.ifaceFwSyncDirty = true;
    refreshSaveNeeded("interfaces");
    if (result) result.textContent = "Сохраняю порт " + next + "…";
    const saved = await saveInterfaceConfig();
    if (!saved) {
      portInput.value = previous;
      if (result) result.textContent = "Порт не изменён. Исправьте значение и сохраните снова или нажмите «Отмена».";
      return;
    }
    const shown = document.querySelector(`[data-service="${ifacePortEdit.id}"] [data-service-port]`);
    const now = shown && shown.value ? shown.value : String(next);
    if (result) result.textContent = "Порт " + ifacePortEdit.label + " теперь " + now + ".";
    toast("Порт " + ifacePortEdit.label + " изменён на " + now + ".", "ok", 3200);
    if ($("ifacePortModalSaveBtn")) $("ifacePortModalSaveBtn").hidden = true;
    if ($("ifacePortModalCancelBtn")) $("ifacePortModalCancelBtn").textContent = "Закрыть";
    captureDialogSave("ifacePort");
  });
}

function fillIfaceFirewallForm(fw, cfg) {
  const data = fw || {};
  if ($("ifaceFwEnabled")) {
    $("ifaceFwEnabled").checked = data.enabled !== false;
  }
  renderIfaceFirewallServices(data, cfg);
  updateIfaceFwReservedUI(data, cfg);
}

function setIfaceCustomModalResult(text) {
  const result = $("ifaceFwCustomModalResult");
  if (result) result.textContent = text || "";
}

function closeIfaceCustomModal() {
  const overlay = $("ifaceFwCustomModalOverlay");
  if (!overlay) return;
  overlay.classList.add("hidden");
  overlay.setAttribute("aria-hidden", "true");
  setIfaceCustomModalResult("");
}

function syncIfaceCustomModalSides() {
  const split = ifaceFirewallSplitNow(currentIfaceCfgFromForm());
  const ingressRow = $("ifaceFwCustomIngressRow");
  const egressRow = $("ifaceFwCustomEgressRow");
  const sharedRow = $("ifaceFwCustomSharedRow");
  if (ingressRow) ingressRow.classList.toggle("hidden", !split);
  if (egressRow) egressRow.classList.toggle("hidden", !split);
  if (sharedRow) sharedRow.classList.toggle("hidden", split);
}

function ifaceCustomModalSides() {
  const split = ifaceFirewallSplitNow(currentIfaceCfgFromForm());
  if (!split) {
    const on = Boolean($("ifaceFwCustomShared") && $("ifaceFwCustomShared").checked);
    return { ingress: on, egress: on };
  }
  return {
    ingress: Boolean($("ifaceFwCustomIngress") && $("ifaceFwCustomIngress").checked),
    egress: Boolean($("ifaceFwCustomEgress") && $("ifaceFwCustomEgress").checked),
  };
}

function openIfaceCustomModal() {
  const overlay = $("ifaceFwCustomModalOverlay");
  if (!overlay) return;
  if ($("ifaceFwCustomName")) $("ifaceFwCustomName").value = "";
  if ($("ifaceFwCustomPort")) $("ifaceFwCustomPort").value = "";
  if ($("ifaceFwCustomProto")) $("ifaceFwCustomProto").value = "tcp";
  if ($("ifaceFwCustomIngress")) $("ifaceFwCustomIngress").checked = false;
  if ($("ifaceFwCustomEgress")) $("ifaceFwCustomEgress").checked = false;
  if ($("ifaceFwCustomShared")) $("ifaceFwCustomShared").checked = false;
  syncIfaceCustomModalSides();
  setIfaceCustomModalResult("");
  overlay.classList.remove("hidden");
  overlay.setAttribute("aria-hidden", "false");
  ($("ifaceFwCustomName") || $("ifaceFwCustomPort"))?.focus();
}

function initIfaceCustomModal() {
  const overlay = $("ifaceFwCustomModalOverlay");
  if (!overlay) return;
  $("ifaceFwCustomAdd")?.addEventListener("click", openIfaceCustomModal);
  $("ifaceFwCustomModalCancelBtn")?.addEventListener("click", closeIfaceCustomModal);
  $("ifaceFwCustomModalCloseBtn")?.addEventListener("click", closeIfaceCustomModal);
  overlay.addEventListener("click", (ev) => {
    if (ev.target === overlay) closeIfaceCustomModal();
  });
  $("ifaceFwCustomModalAddBtn")?.addEventListener("click", () => {
    addIfaceCustomService();
  });
}

function addIfaceCustomService() {
  const name = ($("ifaceFwCustomName") && $("ifaceFwCustomName").value) || "";
  const port = Number(($("ifaceFwCustomPort") && $("ifaceFwCustomPort").value) || 0);
  const proto = String(($("ifaceFwCustomProto") && $("ifaceFwCustomProto").value) || "tcp").toLowerCase();
  if (!Number.isInteger(port) || port < 1 || port > 65535) {
    setIfaceCustomModalResult("Укажите порт от 1 до 65535.");
    return;
  }
  if (proto !== "tcp" && proto !== "udp") {
    setIfaceCustomModalResult("Протокол должен быть TCP или UDP.");
    return;
  }
  const draft = collectIfaceFirewallDraft();
  if (proto === "tcp") {
    const builtin = draft.rows.filter((row) => !row.custom).map((row) => Number(row.port));
    if (builtin.includes(port)) {
      setIfaceCustomModalResult(`Порт ${port}/TCP уже занят встроенной службой.`);
      return;
    }
  }
  if (draft.custom_services.some((row) => Number(row.port) === port && row.proto === proto)) {
    setIfaceCustomModalResult(`Порт ${port}/${proto.toUpperCase()} уже добавлен.`);
    return;
  }
  const id = `custom-${proto}-${port}`;
  const sides = ifaceCustomModalSides();
  draft.rows.push({
    id,
    label: ifaceFwCustomLabel(name, port, proto),
    name: String(name || "").trim(),
    port,
    proto,
    custom: true,
    ingress: sides.ingress,
    egress: sides.egress,
    ingress_locked: false,
    egress_locked: false,
    port_editable: false,
    running: false,
    open_ingress: sides.ingress,
    open_egress: sides.egress,
    status: "",
  });
  renderIfaceFirewallServices({ service_rows: draft.rows }, currentIfaceCfgFromForm());
  if (window.__awgState) window.__awgState.ifaceFwSyncDirty = true;
  refreshSaveNeeded("interfaces");
  closeIfaceCustomModal();
  toast("Служба " + ifaceFwCustomLabel(name, port, proto) + " добавлена в форму. Сохраните изменения.", "ok", 3200);
}

function updateIfaceFwReservedUI(fw, cfg) {
  const note = $("ifaceFwReservedNote");
  if (!note) return;
  const reserved = Array.isArray(fw && fw.reserved_tcp_ports) ? fw.reserved_tcp_ports : [];
  const applyOn =
    fw && fw.reserved_apply_on === "ingress"
      ? "ingress"
      : fw && fw.reserved_apply_on === "egress"
        ? "egress"
        : ifaceIngressSplitActive(cfg)
          ? "ingress"
          : "egress";
  const ifaceLabel = applyOn === "ingress" ? "ingress" : "egress";
  const panelPort = fw && fw.panel_port ? fw.panel_port : "";
  note.textContent = reserved.length
    ? `На стороне ${ifaceLabel} нельзя закрыть порты ${reserved.join(", ")}. Панель сейчас на порту ${panelPort || "—"}.`
    : `Критические службы на стороне ${ifaceLabel} закрыть нельзя.`;
  const rows = firewallServiceRows(fw);
  if (rows.length) {
    renderIfaceFirewallServices({ ...(fw || {}), service_rows: rows }, cfg || currentIfaceCfgFromForm());
    return;
  }
  const box = $("ifaceFwServices");
  if (box && box.querySelector(".iface-fw-service[data-service]")) {
    const draft = collectIfaceFirewallDraft();
    renderIfaceFirewallServices({ service_rows: draft.rows }, cfg || currentIfaceCfgFromForm());
  }
}

function currentIfaceCfgFromForm() {
  return {
    egress_dev: $("egressDev")?.value || "",
    egress_ip: $("egressIp")?.value || "",
    ingress_dev: $("ingressDev")?.value || "",
    ingress_ip: $("ingressIp")?.value || "",
  };
}

async function initNetworkForm(state) {
  const data = await fetchJson("/api/net/ifaces");
  if (!data) return;
  const ifaces = data.ifaces || [];
  state.ifaces = ifaces;

  initSelectPairs("egressDev", "egressIp", "egressGw", ifaces, state.egressDev || "");
  initSelectPairs("ingressDev", "ingressIp", "ingressGw", ifaces, state.ingressDev || "");

  try {
    const saved = await fetchJson("/api/net/routing-config");
    const cfg = saved && saved.config ? saved.config : {};
    state.interfaceConfigReady = isInterfaceConfigReady(cfg);
    setInterfaceConfigGateLocked(!state.interfaceConfigReady);
    if (cfg.egress_dev) {
      $("egressDev").value = cfg.egress_dev;
      $("egressDev").dispatchEvent(new Event("change"));
    }
    if (cfg.egress_ip) $("egressIp").value = cfg.egress_ip;
    if (typeof cfg.egress_gw === "string") $("egressGw").value = cfg.egress_gw;
    if (!$("egressGw").value.trim()) {
      autoFillGateway($("egressGw"), $("egressIp").value, ipv4MetaForDevice(ifaces, $("egressDev").value, $("egressIp").value));
    }
    if (cfg.ingress_dev) {
      $("ingressDev").value = cfg.ingress_dev;
      $("ingressDev").dispatchEvent(new Event("change"));
    }
    if (cfg.ingress_ip) $("ingressIp").value = cfg.ingress_ip;
    if (typeof cfg.ingress_gw === "string") $("ingressGw").value = cfg.ingress_gw;
    if (!$("ingressGw").value.trim()) {
      autoFillGateway($("ingressGw"), $("ingressIp").value, ipv4MetaForDevice(ifaces, $("ingressDev").value, $("ingressIp").value));
    }
    const fw = cfg.firewall || {};
    fillIfaceFirewallForm(fw, cfg);
    if (cfg.route_mode) {
      state.routeMode = cfg.route_mode;
      state.persistedRouteMode = cfg.route_mode;
    }
    if (cfg.geo && typeof cfg.geo === "object") {
      const g = cfg.geo;
      state.geo.target = g.target === "egress" ? "egress" : "tunnel";
      state.geo.ipMode = Boolean(g.ipMode);
      state.geo.domainMode = Boolean(g.domainMode);
      if (g.readyLinks && typeof g.readyLinks === "object") {
        if (Array.isArray(g.readyLinks.ip)) state.geo.readyLinks.ip = g.readyLinks.ip;
        if (Array.isArray(g.readyLinks.domain)) state.geo.readyLinks.domain = g.readyLinks.domain;
      }
      if (g.lists && typeof g.lists === "object") {
        state.geo.lists.ipInclude = String(g.lists.ipInclude || "");
        state.geo.lists.ipExclude = String(g.lists.ipExclude || "");
        state.geo.lists.domainInclude = String(g.lists.domainInclude || "");
        state.geo.lists.domainExclude = String(g.lists.domainExclude || "");
      }
    }
    commitSavedGeoFingerprint(state, state.geo);
    state.ifaceFwSyncDirty = false;
    captureSaveSnapshot("interfaces");
    markPanelFormLoaded("routing");
    refreshSaveNeeded("routing");
    refreshInterfaceStatuses(saved && saved.runtime ? saved.runtime : null);
  } catch {
    commitSavedGeoFingerprint(state, state.geo);
    state.interfaceConfigReady = false;
    setInterfaceConfigGateLocked(true);
  }
}

function initIfaceFirewallSync(state) {
  const mark = () => {
    state.ifaceFwSyncDirty = true;
  };
  const refreshReserved = () => {
    updateIfaceFwReservedUI(
      {
        reserved_apply_on: ifaceIngressSplitActive(currentIfaceCfgFromForm()) ? "ingress" : "egress",
      },
      currentIfaceCfgFromForm(),
    );
  };
  for (const id of ["ifaceFwEnabled", "ifaceFwServices", "ifaceFwAdd"]) {
    const el = document.getElementById(id);
    if (!el) continue;
    el.addEventListener("change", mark);
    el.addEventListener("input", mark);
  }
  for (const id of ["egressDev", "egressIp", "ingressDev", "ingressIp"]) {
    const el = document.getElementById(id);
    if (!el) continue;
    el.addEventListener("change", refreshReserved);
  }
}

function refreshInterfaceStatuses(runtime) {
  const rt = runtime || {};
  if (!rt || typeof rt !== "object" || !("applied" in rt)) {
    setStatusById("egressStatus", "dot--warn", "не применено");
    setStatusById("ingressStatus", "dot--warn", "не применено");
    return;
  }
  if (rt.egress_ok) {
    setStatusById("egressStatus", "dot--ok", "применено");
  } else {
    setStatusById("egressStatus", "dot--bad", "не применено");
  }
  if (!rt.ingress_enabled) {
    setStatusById("ingressStatus", "dot--unknown", "не требуется (ingress=egress)");
    return;
  }
  if (rt.ingress_ok) {
    setStatusById("ingressStatus", "dot--ok", "применено");
  } else {
    setStatusById("ingressStatus", "dot--bad", "не применено");
  }
}

function formatAccessSavedAt(ts) {
  const n = Number(ts || 0);
  if (!n) return "—";
  try {
    return new Date(n * 1000).toLocaleString("ru-RU");
  } catch {
    return String(ts);
  }
}

function formatAccessCertUntil(cfg) {
  const unix = Number(cfg && cfg.cert_not_after_unix ? cfg.cert_not_after_unix : 0);
  if (unix > 0) {
    try {
      return new Date(unix * 1000).toLocaleString("ru-RU", {
        day: "numeric",
        month: "long",
        year: "numeric",
        hour: "2-digit",
        minute: "2-digit",
      });
    } catch {
      /* fall through */
    }
  }
  const raw = String((cfg && cfg.cert_not_after) || "").trim();
  return raw || "—";
}

function renderAccessConfig(cfg) {
  const data = cfg && typeof cfg === "object" ? cfg : {};
  const ipEl = document.getElementById("accessPublicIp");
  const domainEl = document.getElementById("accessDomain");
  if (ipEl && document.activeElement !== ipEl) {
    ipEl.value = String(data.public_ip || data.public_ip_default || "");
  }
  if (domainEl && document.activeElement !== domainEl) {
    domainEl.value = String(data.domain || "");
  }
  const savedAt = document.getElementById("accessSavedAt");
  if (savedAt) savedAt.textContent = formatAccessSavedAt(data.saved_at);
  const kind = document.getElementById("accessCertKind");
  if (kind) kind.textContent = String(data.cert_kind || "—");
  const until = document.getElementById("accessCertUntil");
  if (until) until.textContent = formatAccessCertUntil(data);
  const left = document.getElementById("accessCertLeft");
  if (left) left.textContent = String(data.cert_days_left_label || "—");
  const host = document.getElementById("accessClientHost");
  if (host) host.textContent = String(data.client_host || "—");
  const err = document.getElementById("accessSaveError");
  if (err) err.textContent = String(data.save_error || "");
  const certState = String(data.cert_state || "");
  const certLabel = String(data.cert_state_label || data.cert_status || "нет данных");
  const certCard = document.getElementById("accessCertCard");
  if (certCard) {
    certCard.classList.remove("is-ok", "is-warn", "is-bad");
    if (certState === "valid") certCard.classList.add("is-ok");
    else if (certState === "expiring") certCard.classList.add("is-warn");
    else if (certState) certCard.classList.add("is-bad");
  }
  if (certState === "valid") {
    setStatusById("accessCertStatus", "dot--ok", certLabel);
  } else if (certState === "expiring") {
    setStatusById("accessCertStatus", "dot--warn", certLabel);
  } else if (certState) {
    setStatusById("accessCertStatus", "dot--bad", certLabel);
  } else {
    setStatusById("accessCertStatus", "dot--unknown", certLabel);
  }
  const status = String(data.save_status || "");
  if (status === "ok") {
    setStatusById("accessSaveStatus", "dot--ok", "сохранено");
  } else if (status === "error") {
    setStatusById("accessSaveStatus", "dot--bad", "ошибка сохранения");
  } else if (status === "saving") {
    setStatusById("accessSaveStatus", "dot--warn", "сохраняется");
  } else {
    setStatusById("accessSaveStatus", "dot--unknown", "не сохранено");
  }
}

async function refreshAccessPanel() {
  try {
    const data = await fetchJson("/api/access/config");
    if (!data) return;
    renderAccessConfig(data || {});
    if (!saveFormIsDirty("access")) captureSaveSnapshot("access");
    else refreshSaveNeeded("access");
  } catch (e) {
    setStatusById("accessSaveStatus", "dot--bad", "ошибка загрузки");
  }
}

function panelHttpsUrl(host, port) {
  const name = String(host || "").trim();
  if (!name) return "";
  const usePort = String(port || location.port || "443");
  return `https://${name}:${usePort}/`;
}

function currentPanelUrl() {
  return `${location.protocol}//${location.host}/`;
}

async function panelAddressAnswers(url) {
  const target = String(url || "").trim();
  if (!target) return false;
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), 4000);
  try {
    await fetch(target, { mode: "no-cors", cache: "no-store", signal: ctrl.signal });
    return true;
  } catch {
    return false;
  } finally {
    clearTimeout(timer);
  }
}

function showPanelMoveError(message) {
  const box = document.getElementById("ifacePanelMoveError");
  if (!box) return;
  const text = String(message || "").trim();
  box.hidden = !text;
  box.textContent = text;
}

async function followAnsweredPanelAddress(oldUrl, newUrl) {
  const oldTarget = String(oldUrl || "").trim();
  const newTarget = String(newUrl || "").trim();
  const [oldOk, newOk] = await Promise.all([
    panelAddressAnswers(oldTarget),
    panelAddressAnswers(newTarget),
  ]);
  if (newOk) {
    if (oldOk && oldTarget && oldTarget !== newTarget) {
      toast("Старый адрес панели ещё отвечает. Открываю новый адрес.", "warn", 4000);
    }
    if (newTarget && newTarget !== currentPanelUrl()) {
      window.location.replace(newTarget);
    }
    return true;
  }
  if (oldOk) {
    showPanelMoveError(
      `Смена адреса панели не завершилась. Новый адрес не ответил: ${newTarget || "нет"}. Панель остаётся на ${oldTarget}.`,
    );
    toast("Новый адрес панели не ответил.", "error", 7000);
    return false;
  }
  showPanelMoveError(
    `Панель не ответила ни на старом адресе ${oldTarget || "нет"}, ни на новом адресе ${newTarget || "нет"}.`,
  );
  toast("Панель не ответила ни на старом, ни на новом адресе.", "error", 8000);
  return false;
}

function showIfaceReopenNotice(res) {
  const box = document.getElementById("ifaceReopenNotice");
  const text = document.getElementById("ifaceReopenText");
  const link = document.getElementById("ifaceReopenLink");
  if (!box || !text || !link) return;
  const url = String((res && res.reopen_url) || "").trim();
  const message = String((res && res.reopen_message) || "").trim();
  if (!url && !message) {
    box.hidden = true;
    return;
  }
  box.hidden = false;
  text.textContent =
    message ||
    "Роли ingress и egress изменены. Эта вкладка больше не является входом. Откройте панель снова по адресу ingress.";
  if (url) {
    link.href = url;
    link.textContent = url;
    link.hidden = false;
  } else {
    link.hidden = true;
  }
}

function initAccessPanel() {
  const btn = document.getElementById("accessSaveBtn");
  if (!btn) return;
  btn.addEventListener("click", async () => {
    if (!saveFormCanApply("access")) return;
    const body = {
      public_ip: (document.getElementById("accessPublicIp")?.value || "").trim(),
      domain: (document.getElementById("accessDomain")?.value || "").trim(),
    };
    try {
      btn.disabled = true;
      setStatusById("accessSaveStatus", "dot--warn", "сохраняется");
      const res = await withBusyOverlay(
        "Сохраняем конфигурацию доступа…",
        async () => postJsonAwaitTask("/api/access/save", body, 5 * 60 * 1000),
      );
      renderAccessConfig(res || {});
      captureSaveSnapshot("access");
      toast("Конфигурация доступа сохранена.", "ok");
      const nextUrl =
        (res && res.panel_url) ||
        panelHttpsUrl((body.domain || body.public_ip || "").trim());
      if (nextUrl) {
        toast((res && res.reopen_message) || `Проверяю адрес панели: ${nextUrl}`, "ok", 2500);
        await followAnsweredPanelAddress(currentPanelUrl(), nextUrl);
        return;
      }
    } catch (e) {
      const fallbackUrl = panelHttpsUrl((body.domain || body.public_ip || "").trim());
      const msg = String(e?.message || "unknown");
      if (fallbackUrl && /fetch|network|failed|сертификат|certificate|ssl|tls/i.test(msg)) {
        toast(`Сертификат обновлён. Проверяю адрес панели: ${fallbackUrl}`, "warn", 2500);
        await followAnsweredPanelAddress(currentPanelUrl(), fallbackUrl);
        return;
      }
      setStatusById("accessSaveStatus", "dot--bad", "ошибка сохранения");
      const err = document.getElementById("accessSaveError");
      if (err) err.textContent = msg;
      toast(`Ошибка сохранения доступа: ${msg}`, "error", 3200);
      await refreshAccessPanel();
    } finally {
      refreshSaveNeeded("access");
    }
  });
}

async function saveInterfaceConfig() {
  if (!saveFormCanApply("interfaces")) return false;
  const btn = $("ifaceSaveBtn");
  const body = {
    egress_dev: $("egressDev").value,
    egress_ip: $("egressIp").value,
    egress_gw: $("egressGw").value.trim(),
    ingress_dev: $("ingressDev").value,
    ingress_ip: $("ingressIp").value,
    ingress_gw: $("ingressGw").value.trim(),
    route_mode:
      window.__awgState && (window.__awgState.persistedRouteMode || window.__awgState.routeMode)
        ? window.__awgState.persistedRouteMode || window.__awgState.routeMode
        : "egress",
    geo: window.__awgState && window.__awgState.geo ? window.__awgState.geo : {},
    firewall: ifaceFirewallSaveBody(),
  };
  if (!body.egress_dev || !body.egress_ip) {
    toast("Нужно выбрать egress интерфейс и IPv4.", "error", 2200);
    return false;
  }
  try {
    if (btn) btn.disabled = true;
    const oldPanelUrl = currentPanelUrl();
    const res = await withBusyOverlay("Применяем маршрутизацию интерфейсов…", async () => {
      return await postJsonAwaitTask("/api/net/routing/save", body);
    });
    refreshInterfaceStatuses(res && res.runtime ? res.runtime : null);
    if (res && res.config && res.config.route_mode && window.__awgState) {
      window.__awgState.routeMode = res.config.route_mode;
      window.__awgState.persistedRouteMode = res.config.route_mode;
    }
    if (res && res.config && res.config.geo && window.__awgState) {
      commitSavedGeoFingerprint(window.__awgState, res.config.geo);
    } else if (window.__awgState) {
      commitSavedGeoFingerprint(window.__awgState, window.__awgState.geo);
    }
    if (window.__awgState) {
      window.__awgState.interfaceConfigReady = isInterfaceConfigReady(res && res.config ? res.config : body);
    }
    setInterfaceConfigGateLocked(!(window.__awgState && window.__awgState.interfaceConfigReady));
    toast("Сохранено успешно. Маршрутизация применена.", "ok");
    if (res && res.reopen_required) {
      showIfaceReopenNotice(res);
      toast(String(res.reopen_message || "Откройте панель снова по адресу ingress."), "warn", 8000);
      return true;
    }
    showIfaceReopenNotice(null);
    if (res && res.panel_reconnect) {
      const nextUrl = panelHttpsUrl(location.hostname, res.new_panel_port);
      await followAnsweredPanelAddress(oldPanelUrl, nextUrl);
    }
    await refreshAccessPanel();
    if (res && res.warning) toast(String(res.warning), "warn", 5200);
    if (res && res.mtproto_sync_warning) toast(String(res.mtproto_sync_warning), "warn", 5200);
    if (res && res.config && res.config.firewall) {
      fillIfaceFirewallForm(res.config.firewall, res.config);
    }
    if (window.__awgState) window.__awgState.ifaceFwSyncDirty = false;
    captureSaveSnapshot("interfaces");
    await refreshDnsPanel();
    if (window.__awgState) {
      await refreshMtprotoState(window.__awgState);
      await refreshTunnelsState(window.__awgState);
    }
    return true;
  } catch (e) {
    setStatusById("egressStatus", "dot--bad", "ошибка применения");
    setStatusById("ingressStatus", "dot--bad", "ошибка применения");
    toast(`Ошибка применения: ${e?.message || "unknown"}`, "error", 2600);
    return false;
  } finally {
    refreshSaveNeeded("interfaces");
  }
}

function initInterfaceSave() {
  $("ifaceSaveBtn").addEventListener("click", () => {
    saveInterfaceConfig();
  });
}

function initNetplanEditor() {
  const overlay = $("netplanModalOverlay");
  const text = $("netplanText");
  const hint = $("netplanPathHint");
  const errHint = $("netplanErrorHint");

  const close = () => {
    overlay.classList.add("hidden");
    errHint.textContent = "";
  };

  $("netplanOpenBtn").addEventListener("click", async () => {
    try {
      const res = await fetchJson("/api/netplan/config");
      if (!res) return;
      text.value = String(res.config_text || "");
      hint.textContent = `Файл: ${res.path || "—"}`;
      errHint.textContent = "";
      captureDialogSave("netplan");
      overlay.classList.remove("hidden");
    } catch (e) {
      toast(`Ошибка чтения netplan: ${e?.message || "unknown"}`, "error", 2600);
    }
  });

  $("netplanModalCloseBtn").addEventListener("click", close);
  $("netplanModalCancelBtn").addEventListener("click", close);
  overlay.addEventListener("click", (ev) => {
    if (ev.target && ev.target.id === "netplanModalOverlay") close();
  });

  $("netplanSaveBtn").addEventListener("click", async () => {
    if (!dialogSaveIsDirty("netplan")) return;
    const btn = $("netplanSaveBtn");
    try {
      btn.disabled = true;
      errHint.textContent = "";
      const res = await withBusyOverlay("Применяем netplan… связь может кратко пропасть, маршруты восстановятся автоматически.", async () => {
        await postJson("/api/netplan/validate", { config_text: text.value });
        return await postJsonAwaitTask("/api/netplan/save", { config_text: text.value });
      });
      hint.textContent = `Файл: ${res.path || "—"}`;
      toast("Netplan сохранен и применен.", "ok", 2200);
      close();
    } catch (e) {
      const msg = e?.message || "unknown";
      errHint.textContent = msg;
      toast("Ошибка синтаксиса/применения netplan.", "error", 3200);
    } finally {
      refreshDialogSave("netplan");
    }
  });
}

function routeModeLabel(mode) {
  if (mode === "tunnel") return "в тунельный интерфейс";
  if (mode === "georouting") return "georouting";
  return "в egress";
}

/** Сравнение geo без volatile полей (status списков после обновления таймером). */
function normalizeGeoReadyEntry(entry) {
  if (typeof entry === "string") {
    return { url: entry, enabled: true };
  }
  if (!entry || typeof entry !== "object") {
    return { url: "", enabled: true };
  }
  return {
    url: String(entry.url || ""),
    enabled: entry.enabled !== false,
  };
}

/** Строка-снимок «что считается сохранёнными настройками» для сравнения с UI. */
function geoSettingsFingerprint(geo) {
  if (!geo || typeof geo !== "object") return "{}";
  const lists = geo.lists || {};
  const ipRaw = Array.isArray(geo.readyLinks?.ip) ? geo.readyLinks.ip : [];
  const domRaw = Array.isArray(geo.readyLinks?.domain) ? geo.readyLinks.domain : [];
  const ip = ipRaw.map(normalizeGeoReadyEntry).sort((a, b) => a.url.localeCompare(b.url));
  const domain = domRaw.map(normalizeGeoReadyEntry).sort((a, b) => a.url.localeCompare(b.url));
  const payload = {
    target: geo.target === "egress" ? "egress" : "tunnel",
    ipMode: Boolean(geo.ipMode),
    domainMode: Boolean(geo.domainMode),
    lists: {
      ipInclude: String(lists.ipInclude || ""),
      ipExclude: String(lists.ipExclude || ""),
      domainInclude: String(lists.domainInclude || ""),
      domainExclude: String(lists.domainExclude || ""),
    },
    readyLinks: { ip, domain },
  };
  return JSON.stringify(payload);
}

function commitSavedGeoFingerprint(state, geoLike) {
  const src = geoLike && typeof geoLike === "object" ? geoLike : state.geo;
  state.savedGeoFingerprint = geoSettingsFingerprint(src);
}

/** Подтянуть status с сервера (обновляет geo-ip-refresh в georouting.json), не трогая url/enabled. */
function mergeReadyLinkStatusesFromServer(intoGeo, fromGeo) {
  if (!intoGeo || !fromGeo || !fromGeo.readyLinks || typeof fromGeo.readyLinks !== "object") return;
  const pairs = [
    [intoGeo.readyLinks?.ip, fromGeo.readyLinks.ip],
    [intoGeo.readyLinks?.domain, fromGeo.readyLinks.domain],
  ];
  for (const [locArr, remArr] of pairs) {
    if (!Array.isArray(locArr) || !Array.isArray(remArr)) continue;
    for (const loc of locArr) {
      const u = String(loc.url || "");
      if (!u) continue;
      const rem = remArr.find((x) => String(x.url || "") === u);
      if (rem && typeof rem.status === "string") {
        loc.status = rem.status;
      }
    }
  }
}

function initRoutingPanel(state) {
  const root = $("routingModes");
  const geoFieldset = $("geoRoutingFieldset");
  const geoTarget = $("geoRouteTarget");
  const geoIpModeBtn = $("geoIpModeBtn");
  const geoDomainModeBtn = $("geoDomainModeBtn");
  const geoApplyBtn = $("geoApplyBtn");
  const geoListModalOverlay = $("geoListModalOverlay");
  const geoListModalTitle = $("geoListModalTitle");
  const geoListText = $("geoListText");
  const geoLists = {
    ipInclude: $("geoEditIpIncludeBtn"),
    ipExclude: $("geoEditIpExcludeBtn"),
    domainInclude: $("geoEditDomainIncludeBtn"),
    domainExclude: $("geoEditDomainExcludeBtn"),
  };
  const geoReady = {
    ipStatus: $("geoIpReadyStatus"),
    domainStatus: $("geoDomainReadyStatus"),
    ipAdd: $("geoIpReadyAddBtn"),
    domainAdd: $("geoDomainReadyAddBtn"),
  };
  const geoReadyModal = {
    overlay: $("geoReadyModalOverlay"),
    title: $("geoReadyModalTitle"),
    list: $("geoReadyList"),
    input: $("geoReadyNewUrl"),
    addBtn: $("geoReadyAddBtn"),
    hint: $("geoReadyModalHint"),
  };
  const closeGeoReadyModal = () => geoReadyModal.overlay.classList.add("hidden");

  async function ensureAmneziaDnsWatchEnabledNow() {
    const data = await fetchJson("/api/dns/config");
    const c = (data && data.config) || {};
    const payload = {
      upstream_servers: Array.isArray(c.upstream_servers) ? c.upstream_servers.join("\n") : "",
      dnscrypt_server_names: Array.isArray(c.dnscrypt_server_names) ? c.dnscrypt_server_names.join("\n") : "",
      amnezia_dns_watch_enabled: true,
      dns_transport_lock_enabled: dnsCfgBool(c.dns_transport_lock_enabled),
    };
    await postJsonAwaitTask("/api/dns/save", payload);
    clearDnsPanelDirty();
    await refreshDnsPanel();
  }

  function refreshReadyStatus(kind) {
    const isIp = kind === "ip";
    const links = isIp ? state.geo.readyLinks.ip : state.geo.readyLinks.domain;
    const rootId = isIp ? "geoIpReadyStatus" : "geoDomainReadyStatus";
    const total = links.length;
    if (!links.length) {
      setStatusById(rootId, "dot--unknown", "Списков: 0, активных 0");
      return;
    }
    const enabledCount = links.filter((x) => x && x.enabled !== false).length;
    const checkingCount = links.filter(
      (x) => x && x.enabled !== false && (x.status === "на проверке" || x.status === "ожидает проверки")
    ).length;
    const errCount = links.filter((x) => x && x.enabled !== false && x.status === "с ошибкой").length;

    if (kind === "domain" && state.geo.domainMode && window.__amneziaDnsContainerPresent === false) {
      setStatusById("geoDomainReadyStatus", "dot--bad", AMNEZIA_DNS_GEO_HINT);
      return;
    }

    // Priority order from user:
    // 1) all active & checked => green
    // 2) any error => yellow (except all errors => red)
    // 3) any checking => yellow
    // 4) all active are errors => red
    if (enabledCount > 0 && checkingCount === 0 && errCount === 0) {
      setStatusById(rootId, "dot--ok", `Списков: ${total}, активных ${enabledCount}`);
      return;
    }
    if (enabledCount > 0 && errCount === enabledCount) {
      setStatusById(rootId, "dot--bad", `Списков: ${total}, активных 0, с ошибкой ${errCount}`);
      return;
    }
    if (errCount > 0) {
      setStatusById(
        rootId,
        "dot--warn",
        `Списков: ${total}, активных ${Math.max(0, enabledCount - errCount)}, с ошибкой ${errCount}`
      );
      return;
    }
    if (checkingCount > 0) {
      setStatusById(
        rootId,
        "dot--warn",
        `Списков: ${total}, активных ${Math.max(0, enabledCount - checkingCount)}, на проверке ${checkingCount}`
      );
    } else {
      setStatusById(rootId, "dot--unknown", `Списков: ${total}, активных ${enabledCount}`);
    }
  }

  function refreshGeoUi() {
    const geoSelected = state.routeMode === "georouting";
    const geoPanelEnabled = geoSelected && state.tunnelUp;
    geoFieldset.disabled = !geoPanelEnabled;
    if (!geoSelected) {
      setStatusById("geoRoutingStatus", "dot--unknown", "выберите режим georouting");
    } else if (!state.tunnelUp) {
      setStatusById(
        "geoRoutingStatus",
        "dot--bad",
        "Нет рабочего туннельного интерфейса — настройка georouting недоступна"
      );
    } else if (!state.geo.ipMode && !state.geo.domainMode) {
      setStatusById("geoRoutingStatus", "dot--warn", "Требуется включить хотя бы один режим");
    } else if (state.persistedRouteMode !== "georouting") {
      setStatusById("geoRoutingStatus", "dot--warn", "не применено");
    } else if (geoSettingsFingerprint(state.geo) !== state.savedGeoFingerprint) {
      setStatusById("geoRoutingStatus", "dot--warn", "не применено: есть несохранённые изменения");
    } else {
      setStatusById("geoRoutingStatus", "dot--ok", "применено");
    }

    geoTarget.value = state.geo.target;
    geoIpModeBtn.classList.toggle("is-on", Boolean(state.geo.ipMode));
    geoDomainModeBtn.classList.toggle("is-on", Boolean(state.geo.domainMode));
    geoIpModeBtn.setAttribute("aria-pressed", state.geo.ipMode ? "true" : "false");
    geoDomainModeBtn.setAttribute("aria-pressed", state.geo.domainMode ? "true" : "false");

    geoIpModeBtn.disabled = !geoPanelEnabled;
    geoDomainModeBtn.disabled = !geoPanelEnabled;
    geoTarget.disabled = !geoPanelEnabled;
    geoLists.ipInclude.disabled = !(geoPanelEnabled && state.geo.ipMode);
    geoLists.ipExclude.disabled = !(geoPanelEnabled && state.geo.ipMode);
    geoLists.domainInclude.disabled = !(geoPanelEnabled && state.geo.domainMode);
    geoLists.domainExclude.disabled = !(geoPanelEnabled && state.geo.domainMode);
    geoReady.ipAdd.disabled = !(geoPanelEnabled && state.geo.ipMode);
    geoReady.domainAdd.disabled = !(geoPanelEnabled && state.geo.domainMode);
    const modeDirty = (state.routeMode || "") !== (state.persistedRouteMode || "");
    const geoDirty =
      state.routeMode === "georouting" && geoSettingsFingerprint(state.geo) !== state.savedGeoFingerprint;
    const canSaveMode = state.routeMode === "egress" || state.tunnelUp;
    geoApplyBtn.disabled = !state.routingFormLoaded || !canSaveMode || !(modeDirty || geoDirty);
    refreshReadyStatus("ip");
    refreshReadyStatus("domain");
    refreshSaveNeeded("routing");
    const geoRefreshBtn = document.getElementById("geoListsRefreshBtn");
    if (geoRefreshBtn && !geoRefreshBtn.dataset.busy) {
      geoRefreshBtn.disabled = !state.routingFormLoaded;
    }
  }

  function openGeoListModal(kind) {
    const titles = {
      ipInclude: "Включить IP",
      ipExclude: "Исключить IP",
      domainInclude: "Включить домен",
      domainExclude: "Исключить домен",
    };
    state.geo.editingList = kind;
    geoListModalTitle.textContent = titles[kind] || "Правка списка";
    geoListText.value = state.geo.lists[kind] || "";
    captureDialogSave("geoList");
    geoListModalOverlay.classList.remove("hidden");
  }

  function readyEntries(kind) {
    const list = kind === "ip" ? state.geo.readyLinks.ip : state.geo.readyLinks.domain;
    for (let i = 0; i < list.length; i += 1) {
      if (typeof list[i] === "string") {
        list[i] = { url: list[i], status: "ожидает проверки", enabled: true, protected: false };
      }
    }
    return list;
  }

  function renderReadyModal(kind) {
    const entries = readyEntries(kind);
    geoReadyModal.list.innerHTML = "";
    if (!entries.length) {
      const empty = document.createElement("div");
      empty.className = "help";
      empty.textContent = "Списки не добавлены.";
      geoReadyModal.list.appendChild(empty);
      return;
    }
    for (const it of entries) {
      const enabled = it.enabled !== false;
      const statusText = enabled ? it.status || "на проверке" : "выключен (не проверяется)";
      const isProtected = Boolean(it.protected);
      const row = document.createElement("div");
      row.className = "geo-ready-item";
      row.innerHTML = `
        <div class="geo-ready-url">${it.url || ""}</div>
        <div class="geo-ready-status">${statusText}</div>
        <button class="switch geo-switch ${enabled ? "is-on" : ""}" data-toggle-ready="${it.url || ""}" type="button" title="${enabled ? "Выключить" : "Включить"}"></button>
        <button class="mini-btn mini-btn--danger" data-del-ready="${it.url || ""}" type="button" ${isProtected ? "disabled" : ""}>-</button>
      `;
      geoReadyModal.list.appendChild(row);
    }
  }

  function openReadyModal(kind) {
    state.geo.editingReadyKind = kind;
    geoReadyModal.title.textContent = kind === "ip" ? "Готовые списки IP" : "Готовые списки доменов";
    geoReadyModal.hint.textContent =
      kind === "ip"
        ? "Требуется URL до списка в формате .lst: один IP/сеть в одной строке."
        : "Требуется URL до списка в формате .lst: один домен в одной строке.";
    geoReadyModal.input.value = "";
    renderReadyModal(kind);
    geoReadyModal.overlay.classList.remove("hidden");
  }

  function closeGeoListModal() {
    geoListModalOverlay.classList.add("hidden");
  }

  const selectRouteMode = (mode) => {
    if (!state.tunnelUp && mode !== "egress") {
      setRoutingNoTunnelStatus();
      toast("Туннель недоступен — доступен только режим Egress.", "warn", 3200);
      return;
    }
    state.routeMode = mode;
    for (const btn of root.querySelectorAll(".routing-mode-btn")) {
      const active = btn.getAttribute("data-route-mode") === mode;
      btn.classList.toggle("is-active", active);
    }
    if (!state.tunnelUp) {
      syncRoutingModeStatusWhenTunnelDown(state);
    } else if (state.persistedRouteMode === mode) {
      setRouteModeStatus(mode, true);
    } else {
      setRouteModeStatus(mode, false);
    }
    refreshGeoUi();
    refreshSaveNeeded("routing");
  };

  const applySelectedRouteMode = async () => {
    const mode = state.routeMode || "egress";
    if (!state.tunnelUp && mode !== "egress") {
      setRoutingNoTunnelStatus();
      toast("Туннель недоступен — доступен только режим Egress.", "warn", 3200);
      return;
    }
    const btn = geoApplyBtn;
    try {
      btn.disabled = true;
      const res = await withBusyOverlay("Сохраняем маршрутизацию…", async () => {
        return await postJsonAwaitTask("/api/net/routing/mode", { route_mode: mode });
      });
      state.routeMode = (res && res.config && res.config.route_mode) || mode;
      state.persistedRouteMode = state.routeMode;
      if (res && res.config && res.config.geo) {
        commitSavedGeoFingerprint(state, res.config.geo);
      }
      for (const b of root.querySelectorAll(".routing-mode-btn")) {
        const active = b.getAttribute("data-route-mode") === state.routeMode;
        b.classList.toggle("is-active", active);
      }
      setRouteModeStatus(state.routeMode, true);
      toast(state.routeMode === "tunnel" ? "Режим туннеля сохранён." : "Режим egress сохранён.", "ok");
      refreshGeoUi();
      refreshSaveNeeded("routing");
      await refreshDnsPanel();
      if (res && res.mtproto_sync_warning) toast(String(res.mtproto_sync_warning), "warn", 5200);
      await refreshMtprotoState(state);
      await refreshTunnelsState(state);
    } catch (e) {
      setRouteModeStatus(mode, false);
      toast(`Ошибка сохранения режима: ${e?.message || "unknown"}`, "error", 2800);
      refreshGeoUi();
    } finally {
      refreshGeoUi();
    }
  };

  async function applyGeoRouting() {
    if (state.routeMode !== "georouting") {
      await applySelectedRouteMode();
      return;
    }
    const btn = geoApplyBtn;
    try {
      btn.disabled = true;
      // Reuse the same API as interface save to persist geo config + apply base routing + refresh services.
      const body = {
        egress_dev: $("egressDev").value,
        egress_ip: $("egressIp").value,
        egress_gw: $("egressGw").value.trim(),
        ingress_dev: $("ingressDev").value,
        ingress_ip: $("ingressIp").value,
        ingress_gw: $("ingressGw").value.trim(),
        route_mode: "georouting",
        geo: state.geo || {},
        apply_geo_ip_refresh: true,
        firewall: ifaceFirewallSaveBody(),
      };
      if (!body.egress_dev || !body.egress_ip) {
        toast("Нужно выбрать egress интерфейс и IPv4.", "error", 2200);
        return;
      }
      const res = await withBusyOverlay("Сохраняем маршрутизацию…", async () => {
        return await postJsonAwaitTask("/api/net/routing/save", body);
      });
      state.routeMode = (res && res.config && res.config.route_mode) || "georouting";
      state.persistedRouteMode = state.routeMode;
      for (const b of root.querySelectorAll(".routing-mode-btn")) {
        const active = b.getAttribute("data-route-mode") === state.routeMode;
        b.classList.toggle("is-active", active);
      }
      if (res && res.config && res.config.geo) {
        commitSavedGeoFingerprint(state, res.config.geo);
      } else {
        commitSavedGeoFingerprint(state, state.geo);
      }
      refreshInterfaceStatuses(res && res.runtime ? res.runtime : null);
      if (res && res.config && res.config.firewall) {
        fillIfaceFirewallForm(res.config.firewall, res.config);
      }
      toast("Маршрутизация сохранена. Сервисы обновления списков перезапущены.", "ok", 2600);
      refreshSaveNeeded("routing");
      if (res && res.mtproto_sync_warning) toast(String(res.mtproto_sync_warning), "warn", 5200);
      refreshGeoUi();
      state.ifaceFwSyncDirty = false;
      await refreshDnsPanel();
      await refreshMtprotoState(state);
      await refreshTunnelsState(state);
      if (!state.tunnelUp) {
        syncRoutingModeStatusWhenTunnelDown(state);
      } else {
        setStatusById("routingModeStatus", "dot--ok", "georouting: применено");
      }
      try {
        const d = await fetchJson("/api/dns/config");
        const wr = d && d.amnezia_dns_watch;
        if (state.geo && state.geo.domainMode && wr && wr.container_present === false) {
          toast(
            wr.detail || "Отсутствует сервис AmneziaDNS — установите его на экране AmneziaVPN.",
            "warn",
            7000,
          );
        }
      } catch {
        /* ignore */
      }
    } catch (e) {
      setStatusById("routingModeStatus", "dot--bad", "georouting: ошибка применения");
      toast(`Ошибка применения georouting: ${e?.message || "unknown"}`, "error", 3200);
      refreshGeoUi();
    } finally {
      refreshGeoUi();
    }
  }

  root.addEventListener("click", (ev) => {
    const t = ev.target;
    if (!(t instanceof HTMLElement)) return;
    const btn = t.closest(".routing-mode-btn");
    if (!(btn instanceof HTMLElement)) return;
    const mode = btn.getAttribute("data-route-mode") || "egress";
    if (!state.tunnelUp && mode !== "egress") return;
    selectRouteMode(mode);
  });

  geoApplyBtn.addEventListener("click", () => {
    if (geoApplyBtn.disabled) return;
    applyGeoRouting();
  });
  const geoListsRefreshBtn = document.getElementById("geoListsRefreshBtn");
  if (geoListsRefreshBtn) {
    geoListsRefreshBtn.addEventListener("click", async () => {
      try {
        geoListsRefreshBtn.dataset.busy = "1";
        geoListsRefreshBtn.disabled = true;
        await withBusyOverlay("Обновляем списки маршрутизации…", async () => {
          return await postJsonAwaitTask("/api/geo/lists/refresh", {});
        });
        await pollGeoReadyLinkStatuses();
        toast("Списки маршрутизации обновлены.", "ok", 2600);
      } catch (e) {
        toast(`Ошибка обновления списков: ${e?.message || "unknown"}`, "error", 3200);
      } finally {
        delete geoListsRefreshBtn.dataset.busy;
        refreshGeoUi();
      }
    });
  }

  geoTarget.addEventListener("change", () => {
    state.geo.target = geoTarget.value || "tunnel";
    refreshGeoUi();
  });
  geoIpModeBtn.addEventListener("click", () => {
    if (state.routeMode !== "georouting") return;
    state.geo.ipMode = !state.geo.ipMode;
    refreshGeoUi();
  });
  geoDomainModeBtn.addEventListener("click", async () => {
    if (state.routeMode !== "georouting") return;
    if (!state.geo.domainMode && window.__amneziaDnsContainerPresent === false) {
      setStatusById("geoDomainReadyStatus", "dot--bad", AMNEZIA_DNS_GEO_HINT);
      toast(AMNEZIA_DNS_MISSING_MSG, "warn", 7000);
      return;
    }
    const enabling = !state.geo.domainMode;
    state.geo.domainMode = enabling;
    refreshGeoUi();
    if (!enabling) return;
    try {
      await ensureAmneziaDnsWatchEnabledNow();
    } catch (e) {
      toast(`Не удалось включить подмену AmneziaDNS: ${e?.message || "unknown"}`, "error", 4200);
    }
  });

  geoLists.ipInclude.addEventListener("click", () => openGeoListModal("ipInclude"));
  geoLists.ipExclude.addEventListener("click", () => openGeoListModal("ipExclude"));
  geoLists.domainInclude.addEventListener("click", () => openGeoListModal("domainInclude"));
  geoLists.domainExclude.addEventListener("click", () => openGeoListModal("domainExclude"));
  $("geoListModalCloseBtn").addEventListener("click", closeGeoListModal);
  $("geoListCancelBtn").addEventListener("click", closeGeoListModal);
  geoListModalOverlay.addEventListener("click", (ev) => {
    if (ev.target && ev.target.id === "geoListModalOverlay") closeGeoListModal();
  });
  $("geoListSaveBtn").addEventListener("click", () => {
    if (!dialogSaveIsDirty("geoList")) return;
    const key = state.geo.editingList;
    if (!key) return;
    state.geo.lists[key] = geoListText.value || "";
    closeGeoListModal();
    toast(
      "Список сохранен локально. Нажмите «Сохранить», чтобы сохранить изменения на сервере.",
      "ok",
      3200
    );
    refreshGeoUi();
  });

  function addReadyLink(kind) {
    const url = (geoReadyModal.input.value || "").trim();
    if (!url) return;
    if (!/^https?:\/\//i.test(url)) {
      toast("Нужен URL, начинающийся с http:// или https://", "error", 2200);
      return;
    }
    const target = readyEntries(kind);
    const isLst = /\.lst($|\?)/i.test(url);
    target.push({ url, status: isLst ? "на проверке" : "с ошибкой" });
    geoReadyModal.input.value = "";
    refreshReadyStatus(kind);
    renderReadyModal(kind);
    toast(
      "Список добавлен. Нажмите «Сохранить», чтобы сохранить изменения на сервере.",
      "ok",
      3200
    );
    refreshGeoUi();
  }
  geoReady.ipAdd.addEventListener("click", () => openReadyModal("ip"));
  geoReady.domainAdd.addEventListener("click", () => openReadyModal("domain"));
  $("geoReadyModalCloseBtn").addEventListener("click", closeGeoReadyModal);
  $("geoReadyModalCloseBtn2").addEventListener("click", closeGeoReadyModal);
  geoReadyModal.overlay.addEventListener("click", (ev) => {
    if (ev.target && ev.target.id === "geoReadyModalOverlay") closeGeoReadyModal();
  });
  geoReadyModal.addBtn.addEventListener("click", () => {
    const kind = state.geo.editingReadyKind || "ip";
    addReadyLink(kind);
  });
  geoReadyModal.list.addEventListener("click", async (ev) => {
    const t = ev.target;
    if (!(t instanceof HTMLElement)) return;
    const toggleUrl = t.getAttribute("data-toggle-ready");
    if (toggleUrl) {
      const kind = state.geo.editingReadyKind || "ip";
      const target = readyEntries(kind);
      const item = target.find((x) => String(x.url || "") === toggleUrl);
      if (item) {
        item.enabled = item.enabled === false;
        if (item.enabled !== false && item.status !== "с ошибкой") item.status = "на проверке";
        refreshReadyStatus(kind);
        renderReadyModal(kind);
        refreshGeoUi();
      }
      return;
    }
    const url = t.getAttribute("data-del-ready");
    if (!url) return;
    const kind = state.geo.editingReadyKind || "ip";
    const target = readyEntries(kind);
    const item = target.find((x) => String(x.url || "") === url);
    if (!item || item.protected) return;
    const ok = await confirmDelete({
      title: "Удаление списка",
      text: `Удалить список ${url}? Изменение сохранится после «Сохранить».`,
    });
    if (!ok) return;
    const idx = target.findIndex((x) => String(x.url || "") === url);
    if (idx >= 0) {
      target.splice(idx, 1);
      refreshReadyStatus(kind);
      renderReadyModal(kind);
      toast(
        "Список удален. Нажмите «Сохранить», чтобы сохранить изменения на сервере.",
        "ok",
        3200
      );
      refreshGeoUi();
    }
  });

  const startMode = state.routeMode || "egress";
  for (const btn of root.querySelectorAll(".routing-mode-btn")) {
    const active = btn.getAttribute("data-route-mode") === startMode;
    btn.classList.toggle("is-active", active);
  }
  setRoutingAvailability(state.tunnelUp, state);
  state.refreshGeoUi = refreshGeoUi;
  refreshGeoUi();

  async function pollGeoReadyLinkStatuses() {
    if (state.routeMode !== "georouting" && state.persistedRouteMode !== "georouting") return;
    try {
      const saved = await fetchJson("/api/net/routing-config");
      const g = saved && saved.config && saved.config.geo;
      if (!g || typeof g !== "object") return;
      mergeReadyLinkStatusesFromServer(state.geo, g);
      refreshReadyStatus("ip");
      refreshReadyStatus("domain");
      const ek = state.geo.editingReadyKind;
      if (ek && !geoReadyModal.overlay.classList.contains("hidden")) {
        renderReadyModal(ek === "domain" ? "domain" : "ip");
      }
      refreshGeoUi();
    } catch {
      /* transient errors */
    }
  }
  setInterval(pollGeoReadyLinkStatuses, 15000);
  setTimeout(pollGeoReadyLinkStatuses, 2500);
}

async function logout() {
  await fetch(`${basePath()}api/auth/logout`, { method: "POST", credentials: "include" }).catch(() => {});
  window.location.href = `${basePath()}`;
}

async function main() {
  if (window.__AWG_AUTH_ENABLED__) {
    try {
      const me = await fetch(`${basePath()}api/auth/me`, { credentials: "include", cache: "no-store" });
      if (!me.ok) {
        window.location.replace(basePath());
        return;
      }
    } catch {
      window.location.replace(basePath());
      return;
    }
  }
  const state = {
    confText: "",
    importMode: "",
    prevCpu: null,
    prevNet: null,
    mtproto: null,
    mtprotoPendingToggles: {},
    tunnelUp: false,
    interfaceConfigReady: false,
    ifaceFwSyncDirty: false,
    routeMode: "egress",
    persistedRouteMode: "egress",
    routingFormLoaded: false,
    savedGeoFingerprint: "",
    geo: {
      target: "tunnel",
      ipMode: false,
      domainMode: false,
      editingList: "",
      editingReadyKind: "",
      readyLinks: {
        ip: [
          {
            url: "https://antifilter.download/list/allyouneed.lst",
            status: "ожидает проверки",
            enabled: true,
            protected: true,
          },
        ],
        domain: [
          {
            url: "https://raw.githubusercontent.com/itdoginfo/allow-domains/main/Russia/inside-raw.lst",
            status: "ожидает проверки",
            enabled: true,
            protected: true,
          },
        ],
      },
      lists: { ipInclude: "", ipExclude: "", domainInclude: "", domainExclude: "" },
    },
  };
  window.__awgState = state;

  const authEnabled = Boolean(window.__AWG_AUTH_ENABLED__);
  if (authEnabled) {
    $("logoutBtn").addEventListener("click", logout);
  } else {
    $("logoutBtn").style.display = "none";
  }

  applyAppVersionLabels("");
  initUpdateBranchChoice();
  initDeleteConfirm();
  initDialogDefaultEnter();
  initAdminNav();
  applyTunnelHealthDefaults();
  initDualTunnels(state);
  initAmneziaSetupBanner();
  initAmneziaPanel();
  initAmneziaAdmins();
  initWebUiUpdateBanner();
  initMtprotoPanel(state);
  initDnsPanel();
  initNotificationsPanel();
  initCoverPanel();
  initPanelAdmins();
  initInterfaceSave();
  initIfacePortModal();
  initIfaceCustomModal();
  initAccessPanel();
  initNetplanEditor();
  initSaveWatchers();
  initDialogSaveWatchers();
  setInterfaceConfigGateLocked(true);

  await initNetworkForm(state);
  await refreshAccessPanel();
  showAdminScreen(currentAdminScreen());
  initIfaceFirewallSync(state);
  await refreshTunnelsState(state);
  initRoutingPanel(state);
  await refreshSystemMetrics(state);
  await refreshMtprotoState(state);
  await refreshAmneziaState();
  await refreshAmneziaAdmins();
  await refreshDnsPanel();
  await refreshNotificationsPanel();
  await refreshCoverPanel();
  await refreshPanelAdmins();
  refreshAllSaveNeeded();
  await resumeMtprotoInstallIfNeeded(state);
  setInterval(() => refreshTunnelsState(state), 5000);
  setInterval(() => refreshSystemMetrics(state), 2000);
  setInterval(() => refreshMtprotoState(state), 5000);
  setInterval(() => refreshAmneziaState(), 8000);
  setInterval(() => refreshAmneziaAdmins(), 8000);
  setInterval(() => refreshDnsPanel(), 12000);
}

const PANEL_THEMES = {
  sage: { color: "#23292f" },
  slate: { color: "#23292f" },
  copper: { color: "#262320" },
  pine: { color: "#1c2420" },
  ink: { color: "#222830" },
  wine: { color: "#261f22" },
  amber: { color: "#26221c" },
  olive: { color: "#22261e" },
};

function currentPanelTheme() {
  const theme = document.documentElement.getAttribute("data-theme") || "sage";
  return PANEL_THEMES[theme] ? theme : "sage";
}

function applyPanelTheme(theme, persist) {
  const next = PANEL_THEMES[theme] ? theme : "sage";
  document.documentElement.setAttribute("data-theme", next);
  const meta = document.querySelector('meta[name="theme-color"]');
  if (meta) meta.setAttribute("content", PANEL_THEMES[next].color);
  const select = document.getElementById("footerTheme");
  if (select && select.value !== next) select.value = next;
  if (persist) {
    try {
      localStorage.setItem("awgPanelTheme", next);
    } catch {
      /* ignore */
    }
  }
}

function initPanelTheme() {
  const select = document.getElementById("footerTheme");
  applyPanelTheme(currentPanelTheme(), false);
  if (!select) return;
  select.addEventListener("change", () => {
    applyPanelTheme(select.value, true);
  });
}

window.addEventListener("DOMContentLoaded", () => {
  initPanelTheme();
  main();
});

