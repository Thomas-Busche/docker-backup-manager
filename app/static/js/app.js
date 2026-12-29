// Docker Backup Manager - frontend (vanilla JS, no build step required)
(function() { const t = localStorage.getItem("dbm-theme"); if (t) document.documentElement.dataset.theme = t; })();
const root = document.getElementById("app");
const state = { route: "dashboard", user: null, jobs: {} };

// ---------- API helper ----------
async function api(path, options = {}) {
  const res = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    credentials: "same-origin",
    ...options,
  });
  if (res.status === 401) {
    render(loginScreen());
    throw new Error("not authenticated");
  }
  const isJson = res.headers.get("content-type")?.includes("application/json");
  const data = isJson ? await res.json() : null;
  if (!res.ok) {
    const detail = data && data.detail;
    const err = new Error((detail && typeof detail === "object" ? detail.message : detail) || `Request failed (${res.status})`);
    err.status = res.status;
    err.detail = detail;
    throw err;
  }
  return data;
}

function fmtBytes(bytes) {
  if (!bytes) return "0 B";
  const units = ["B", "KB", "MB", "GB", "TB"];
  let i = 0, n = bytes;
  while (n >= 1024 && i < units.length - 1) { n /= 1024; i++; }
  return `${n.toFixed(n < 10 && i > 0 ? 1 : 0)} ${units[i]}`;
}
function fmtDate(iso) {
  if (!iso) return "-";
  const d = new Date(iso);
  return d.toLocaleString("de-DE", { dateStyle: "short", timeStyle: "short" });
}
function fmtDateLong(iso) {
  if (!iso) return "-";
  const d = new Date(iso);
  return d.toLocaleString("de-DE", { dateStyle: "full", timeStyle: "medium" });
}
function fmtDuration(sec) {
  if (sec == null) return "-";
  if (sec < 60) return `${Math.round(sec)}s`;
  const m = Math.floor(sec / 60), s = Math.round(sec % 60);
  return `${m}m ${s}s`;
}
function escHtml(s) {
  return String(s).replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;");
}
function escAttr(s) {
  return escHtml(s == null ? "" : s).replace(/"/g, "&quot;");
}

// Target types that can receive a live byte-stream (volume streaming) and be
// scanned for a catalog import. Google Drive/OneDrive need a known size up front.
const STREAMABLE_TARGET_TYPES = ["local_path", "smb", "s3", "rclone",
  "sftp", "webdav", "ftp", "azure_blob", "dropbox", "rclone_cloud"];

// Pre-filled endpoints for S3-compatible providers. Only stable, documented
// endpoints are filled in as values; account-specific ones are placeholders.
const S3_PRESETS = {
  other: { label: "Eigene Angaben" },
  aws: { label: "Amazon S3 (AWS)", endpoint: "", region: "eu-central-1" },
  b2: { label: "Backblaze B2", endpoint: "https://s3.eu-central-003.backblazeb2.com", region: "eu-central-003",
    hint: "Endpoint und Region stehen in der Bucket-Übersicht (z. B. s3.us-west-004...). Access Key = keyID, Secret Key = applicationKey." },
  wasabi: { label: "Wasabi", endpoint: "https://s3.eu-central-1.wasabisys.com", region: "eu-central-1",
    hint: "Region an den Bucket-Standort anpassen (z. B. eu-central-2, us-east-1)." },
  hetzner: { label: "Hetzner Object Storage", endpoint: "https://fsn1.your-objectstorage.com", region: "fsn1",
    hint: "Standorte: fsn1 (Falkenstein), nbg1 (Nürnberg), hel1 (Helsinki) - Endpoint und Region gleich wählen." },
  r2: { label: "Cloudflare R2", endpoint: "", endpointPlaceholder: "https://<ACCOUNT_ID>.r2.cloudflarestorage.com", region: "auto",
    hint: "Account-ID aus dem R2-Dashboard in den Endpoint einsetzen. Zugang über „R2 API-Token verwalten“." },
  minio: { label: "MinIO / selbst gehostet", endpoint: "", endpointPlaceholder: "http://192.168.1.10:9000", region: "us-east-1", addressing: "path",
    hint: "Pfad-Stil ist vorausgewählt - nötig, wenn der Server per IP-Adresse erreicht wird." },
  idrive: { label: "IDrive e2", endpoint: "", endpointPlaceholder: "https://xxxx.fra.idrivee2-xx.com", region: "",
    hint: "Endpoint steht in der IDrive-e2-Konsole beim jeweiligen Standort." },
  synology_c2: { label: "Synology C2 Object Storage", endpoint: "", endpointPlaceholder: "Endpoint aus dem C2-Portal", region: "",
    hint: "Endpoint und Region aus dem Synology-C2-Portal übernehmen." },
  scaleway: { label: "Scaleway", endpoint: "https://s3.fr-par.scw.cloud", region: "fr-par",
    hint: "Regionen: fr-par, nl-ams, pl-waw - Endpoint entsprechend anpassen." },
  ovh: { label: "OVHcloud", endpoint: "", endpointPlaceholder: "https://s3.gra.io.cloud.ovh.net", region: "gra",
    hint: "Endpoint und Region aus dem OVH-Kundencenter beim Bucket übernehmen." },
  gcs: { label: "Google Cloud Storage (HMAC)", endpoint: "https://storage.googleapis.com", region: "auto",
    hint: "In der Cloud Console unter Cloud Storage > Einstellungen > Interoperabilität einen HMAC-Schlüssel anlegen." },
};

const WEBDAV_PRESETS = {
  nextcloud: { label: "Nextcloud", vendor: "nextcloud", url: "https://cloud.example.de/remote.php/dav/files/BENUTZER",
    hint: "Unter Persönliche Einstellungen > Sicherheit ein App-Passwort erzeugen und verwenden." },
  owncloud: { label: "ownCloud", vendor: "owncloud", url: "https://cloud.example.de/remote.php/webdav" },
  magentacloud: { label: "MagentaCLOUD (Telekom)", vendor: "nextcloud", url: "https://magentacloud.de/remote.php/dav/files/BENUTZER",
    hint: "URL und Benutzer stehen in der MagentaCLOUD unter Einstellungen > WebDAV. App-Passwort verwenden." },
  hidrive: { label: "IONOS / STRATO HiDrive", vendor: "other", fixedUrl: "https://webdav.hidrive.ionos.com", url: "https://webdav.hidrive.ionos.com",
    hint: "STRATO-Kunden: https://webdav.hidrive.strato.com. WebDAV muss im HiDrive-Konto für den Benutzer freigeschaltet sein." },
  koofr: { label: "Koofr (WebDAV)", vendor: "other", fixedUrl: "https://app.koofr.net/dav/Koofr", url: "https://app.koofr.net/dav/Koofr",
    hint: "App-Passwort unter Einstellungen > Passwörter erzeugen." },
  sharepoint: { label: "SharePoint / OneDrive for Business", vendor: "sharepoint", url: "https://firma.sharepoint.com/sites/xyz/Shared%20Documents" },
  other: { label: "Anderer WebDAV-Server (Synology, QNAP, ...)", vendor: "other", url: "https://nas.local:5006" },
};
function fmtSpeed(bytesPerSec) {
  if (bytesPerSec == null) return null;
  return `${fmtBytes(bytesPerSec)}/s`;
}

// ---------- toasts ----------
let toastStack;
function toast(message, type = "ok") {
  if (!toastStack) {
    toastStack = document.createElement("div");
    toastStack.className = "toast-stack";
    document.body.appendChild(toastStack);
  }
  const el = document.createElement("div");
  el.className = `toast ${type}`;
  el.textContent = message;
  toastStack.appendChild(el);
  setTimeout(() => el.remove(), 5000);
}

// ---------- global job tray (always visible, on every page) ----------
let jobTrayEl;
let settingsClockTimer = null;
const toastedJobIds = new Set();
const finishedJobHideAt = new Map(); // jobId -> timestamp when it should be removed from the tray

function ensureJobTray() {
  if (!jobTrayEl) {
    jobTrayEl = document.createElement("div");
    jobTrayEl.className = "job-tray";
    document.body.appendChild(jobTrayEl);
  }
  return jobTrayEl;
}

function _jobStatusBadge(status) {
  if (status === "running") return { cls: "running", label: "läuft" };
  if (status === "cancelling") return { cls: "running", label: "wird abgebrochen…" };
  if (status === "cancelled") return { cls: "neutral", label: "abgebrochen" };
  if (status === "success") return { cls: "ok", label: "fertig" };
  return { cls: "failed", label: "fehlgeschlagen" };
}

const JOB_ICONS = { backup: "💾", import: "⬆", export: "⬇", maintenance: "🧹" };

// "Schritt 2/3" - plus the percentage when the step has a known byte size
// (kept short: on phones this is the only line of a collapsed card).
function jobStepText(job) {
  const running = job.status === "running" || job.status === "cancelling";
  let text = `Schritt ${job.current_step}/${job.total_steps}`;
  if (job.bytes_total > 0 && running) {
    text += ` · ${job.percent} %`;
    if (job.eta_seconds != null) text += ` · noch ${fmtDuration(job.eta_seconds)}`;
  }
  return text;
}

function jobMetaText(job) {
  if (job.status !== "running" && job.status !== "cancelling") return fmtDuration(job.elapsed_seconds);
  if (job.bytes_total > 0) {
    return `${fmtBytes(Math.min(job.bytes_done, job.bytes_total))} von ${fmtBytes(job.bytes_total)}`
      + (fmtSpeed(job.speed_bytes_per_sec) ? " · " + fmtSpeed(job.speed_bytes_per_sec) : "")
      + " · Verstrichen: " + fmtDuration(job.elapsed_seconds);
  }
  return "Verstrichen: " + fmtDuration(job.elapsed_seconds)
    + (job.eta_seconds != null ? " · ETA " + fmtDuration(job.eta_seconds) : "")
    + (fmtSpeed(job.speed_bytes_per_sec) ? " · Leserate: " + fmtSpeed(job.speed_bytes_per_sec) : "")
    + (fmtSpeed(job.upload_speed_bytes_per_sec) ? " · Upload: " + fmtSpeed(job.upload_speed_bytes_per_sec) : "");
}

function renderJobCard(job) {
  const { cls, label } = _jobStatusBadge(job.status);
  const card = h(`
    <div class="card job-card" data-job-id="${job.id}">
      <div class="job-title"><span>${JOB_ICONS[job.kind] || "♻️"} ${escHtml(job.label)}</span>
        <span class="badge ${cls}">${label}</span></div>
      <div class="muted job-step" style="font-size:.8rem">${job.step_name}</div>
      <div class="progress-wrap">
        <div class="progress-bar"><div style="width:${job.percent}%"></div></div>
        <div class="progress-meta">
          <span class="job-step-count">${escHtml(jobStepText(job))}</span>
          <span class="job-elapsed">${escHtml(jobMetaText(job))}</span>
        </div>
      </div>
      ${job.error ? `<div class="error-msg">${job.error}</div>` : ""}
      <div class="job-log-wrap" style="margin-top:6px;">
        <button type="button" class="btn job-log-toggle" style="padding:2px 8px;font-size:.75rem;opacity:.7;">📋 Log</button>
        <div class="job-log-panel" style="display:none;margin-top:6px;background:#1a1a1a;color:#d0d0d0;border-radius:4px;padding:8px;max-height:200px;overflow-y:auto;font-family:monospace;font-size:.75rem;line-height:1.5;"></div>
      </div>
      ${job.cancellable ? `<div class="row-actions" style="margin-top:8px;"><button type="button" class="btn danger job-cancel-btn" style="padding:4px 10px; font-size:.8rem;">Abbrechen</button></div>` : ""}
    </div>
  `);
  _wireJobCancelButton(card, job.id);
  _wireJobLogToggle(card, job.id);
  // On phones the floating tray shows a compact card; tapping the title expands it.
  card.querySelector(".job-title").addEventListener("click", () => card.classList.toggle("expanded"));
  return card;
}

function _wireJobLogToggle(card, jobId) {
  const btn = card.querySelector(".job-log-toggle");
  const panel = card.querySelector(".job-log-panel");
  if (!btn || !panel) return;
  let pollTimer = null;

  async function refreshLog() {
    try {
      const data = await api(`/api/jobs/${jobId}/logs`);
      const atBottom = panel.scrollHeight - panel.scrollTop <= panel.clientHeight + 20;
      if (!data.lines.length) {
        panel.innerHTML = '<div style="opacity:.5;padding:4px 0">Noch keine Log-Einträge — Backup läuft noch oder wurde vor diesem Update gestartet.</div>';
        return;
      }
      panel.innerHTML = data.lines.map(l =>
        `<div><span style="opacity:.5">${l.ts}</span> ${escHtml(l.msg)}</div>`
      ).join("");
      if (atBottom) panel.scrollTop = panel.scrollHeight;
    } catch (e) {
      panel.innerHTML = `<div style="color:#f66">Fehler beim Laden: ${escHtml(e.message)}</div>`;
    }
  }

  btn.addEventListener("click", () => {
    const open = panel.style.display !== "none";
    panel.style.display = open ? "none" : "block";
    btn.style.opacity = open ? ".7" : "1";
    if (!open) {
      refreshLog();
      pollTimer = setInterval(refreshLog, 2000);
    } else {
      clearInterval(pollTimer);
    }
  });
}

function _wireJobCancelButton(card, jobId) {
  const btn = card.querySelector(".job-cancel-btn");
  if (!btn) return;
  btn.addEventListener("click", async () => {
    btn.disabled = true;
    btn.textContent = "Breche ab…";
    try {
      await api(`/api/jobs/${jobId}/cancel`, { method: "POST" });
    } catch (e) {
      toast(e.message, "error");
      btn.disabled = false;
      btn.textContent = "Abbrechen";
    }
  });
}

function updateJobCard(card, job) {
  const { cls, label } = _jobStatusBadge(job.status);
  const badge = card.querySelector(".badge");
  badge.className = `badge ${cls}`;
  badge.textContent = label;
  card.querySelector(".job-step").textContent = job.step_name;
  card.querySelector(".progress-bar > div").style.width = `${job.percent}%`;
  card.querySelector(".job-step-count").textContent = jobStepText(job);
  card.querySelector(".job-elapsed").textContent = jobMetaText(job);
  const existingError = card.querySelector(".error-msg");
  if (job.error && !existingError) {
    card.appendChild(h(`<div class="error-msg">${job.error}</div>`));
  } else if (job.error && existingError) {
    existingError.textContent = job.error;
  } else if (!job.error && existingError) {
    existingError.remove();
  }
  const existingCancelWrap = card.querySelector(".job-cancel-btn")?.closest(".row-actions");
  if (job.cancellable && !existingCancelWrap) {
    const wrap = h(`<div class="row-actions" style="margin-top:8px;"><button type="button" class="btn danger job-cancel-btn" style="padding:4px 10px; font-size:.8rem;">Abbrechen</button></div>`);
    card.appendChild(wrap);
    _wireJobCancelButton(card, job.id);
  } else if (!job.cancellable && existingCancelWrap) {
    existingCancelWrap.remove();
  }
}

function _syncJobCardsInContainer(container, jobs, emptyMessage) {
  if (!jobs.length) {
    container.querySelectorAll(".job-card:not(.local-job)").forEach(c => c.remove());
    if (emptyMessage && !container.querySelector(".empty-state")) {
      container.innerHTML = `<div class="empty-state">${emptyMessage}</div>`;
    }
    return;
  }
  const emptyState = container.querySelector(".empty-state");
  if (emptyState) emptyState.remove();
  const visibleIds = new Set(jobs.map((j) => String(j.id)));
  container.querySelectorAll(".job-card:not(.local-job)").forEach((card) => {
    if (!visibleIds.has(card.dataset.jobId)) card.remove();
  });
  jobs.forEach((job) => {
    const existing = container.querySelector(`.job-card[data-job-id="${job.id}"]`);
    if (existing) updateJobCard(existing, job);
    else container.appendChild(renderJobCard(job));
  });
}

// Single shared poll for both the floating tray (every page) and the
// Dashboard's "Letzte Jobs" list (only patched if that element is currently
// on screen) - one /api/jobs request per tick, not one per consumer.
async function pollGlobalJobs() {
  let jobs;
  try {
    jobs = (await api("/api/jobs")).jobs;
  } catch (e) { return; }

  const now = Date.now();
  for (const job of jobs) {
    const terminal = job.status === "success" || job.status === "failed" || job.status === "cancelled";
    if (terminal && !toastedJobIds.has(job.id)) {
      toastedJobIds.add(job.id);
      if (job.status === "success") {
        toast(`${job.label}: erfolgreich abgeschlossen`, "ok");
        if (job.download_url && pendingExportJobs.has(job.id)) {
          pendingExportJobs.delete(job.id);
          triggerDownload(job.download_url);
        }
        if (job.kind === "import" && state.route === "backups") navigate("backups");
      } else if (job.status === "cancelled") {
        toast(`${job.label}: abgebrochen`, "ok");
      } else {
        toast(`${job.label}: fehlgeschlagen – ${job.error}`, "error");
      }
      finishedJobHideAt.set(job.id, now + 5000);
    }
  }

  // "cancelling" is still active — keep it in the tray until it's fully done.
  const trayVisible = jobs.filter((j) => j.status === "running" || j.status === "cancelling" ||
    (finishedJobHideAt.has(j.id) && finishedJobHideAt.get(j.id) > now)).slice(0, 5);
  _syncJobCardsInContainer(ensureJobTray(), trayVisible, null);

  const dashboardContainer = document.getElementById("jobs-container");
  if (dashboardContainer) {
    _syncJobCardsInContainer(dashboardContainer, jobs.slice(0, 6), "Keine Jobs bisher");
  }
}

function startGlobalJobPoller() {
  pollGlobalJobs();
  setInterval(pollGlobalJobs, 1500);
}

// ---------- responsive tables ----------
// On phones every table is rendered as a stack of cards (see style.css).
// Each cell gets a data-label with its column header so the card can show
// "Header: value" pairs. Rows are added dynamically (live logs, refreshes),
// so a MutationObserver keeps the labels in sync.
function labelResponsiveTables(scope) {
  scope.querySelectorAll("table").forEach((table) => {
    const headers = [...table.querySelectorAll(":scope > thead th")].map((th) => th.textContent.trim());
    if (!headers.length) return;
    table.classList.add("rtable");
    table.querySelectorAll(":scope > tbody > tr").forEach((tr) => {
      let col = 0;
      [...tr.children].forEach((td) => {
        if (!td.hasAttribute("data-label")) {
          td.setAttribute("data-label", td.colSpan > 1 ? "" : (headers[col] || ""));
          if (td.querySelector(".btn") && !headers[col]) td.classList.add("cell-actions");
        }
        col += td.colSpan || 1;
      });
    });
  });
}
let _rtablePending = false;
new MutationObserver(() => {
  if (_rtablePending) return;
  _rtablePending = true;
  requestAnimationFrame(() => { _rtablePending = false; labelResponsiveTables(document); });
}).observe(document.body, { childList: true, subtree: true });

// ---------- render helpers ----------
function h(html) {
  const t = document.createElement("template");
  t.innerHTML = html.trim();
  return t.content.firstElementChild;
}
function render(el) {
  root.innerHTML = "";
  root.appendChild(el);
}

// ---------- Auth screens ----------
// BuscheHome-Logo (Marke des Autors). Runder dunkler Hintergrund, damit der weiße
// Schriftzug auch im hellen Farbschema lesbar bleibt.
function brandLogo(px, cls = "") {
  const src = px > 40 ? "/assets/img/buschehome-logo-128.webp" : "/assets/img/buschehome-logo-64.webp";
  const src2x = px > 40 ? "/assets/img/buschehome-logo-256.webp" : "/assets/img/buschehome-logo-128.webp";
  return `<img class="bh-logo ${cls}" src="${src}" srcset="${src} 1x, ${src2x} 2x" width="${px}" height="${px}" alt="BuscheHome" decoding="async" />`;
}
const BUSCHEHOME_URL = "https://www.buschehome.de";
const BUSCHEHOME_BYLINE = `<a class="bh-byline" href="${BUSCHEHOME_URL}" target="_blank" rel="noopener" title="Docker Backup Manager wird von Thomas Busche (BuscheHome) entwickelt – www.buschehome.de">by BuscheHome</a>`;

function loginScreen() {
  const wrap = h(`
    <div class="center-screen">
      <div class="auth-card">
        <div class="auth-brand">${brandLogo(72)}</div>
        <h1>Docker Backup Manager</h1>
        <p class="sub">Melde dich an, um fortzufahren</p>
        <div class="field"><label>Benutzername</label><input type="text" id="login-user" /></div>
        <div class="field"><label>Passwort</label><input type="password" id="login-pass" /></div>
        <button class="btn primary block" id="login-btn">Anmelden</button>
        <div class="error-msg" id="login-error"></div>
        <div class="auth-foot">${BUSCHEHOME_BYLINE}</div>
      </div>
    </div>
  `);
  wrap.querySelector("#login-btn").addEventListener("click", async () => {
    const username = wrap.querySelector("#login-user").value.trim();
    const password = wrap.querySelector("#login-pass").value;
    try {
      await api("/api/auth/login", { method: "POST", body: JSON.stringify({ username, password }) });
      await boot();
    } catch (e) {
      wrap.querySelector("#login-error").textContent = e.message;
    }
  });
  return wrap;
}

function setupScreen() {
  const wrap = h(`
    <div class="center-screen">
      <div class="auth-card">
        <div class="auth-brand">${brandLogo(72)}</div>
        <h1>Willkommen</h1>
        <p class="sub">Erstelle das erste Administrator-Konto</p>
        <div class="field"><label>Benutzername</label><input type="text" id="su-user" /></div>
        <div class="field"><label>Passwort (min. 8 Zeichen)</label><input type="password" id="su-pass" /></div>
        <button class="btn primary block" id="su-btn">Konto erstellen</button>
        <div class="error-msg" id="su-error"></div>
        <div class="auth-foot">${BUSCHEHOME_BYLINE}</div>
      </div>
    </div>
  `);
  wrap.querySelector("#su-btn").addEventListener("click", async () => {
    const username = wrap.querySelector("#su-user").value.trim();
    const password = wrap.querySelector("#su-pass").value;
    try {
      await api("/api/auth/setup", { method: "POST", body: JSON.stringify({ username, password }) });
      await boot();
    } catch (e) {
      wrap.querySelector("#su-error").textContent = e.message;
    }
  });
  return wrap;
}

// ---------- Shell / layout ----------
const NAV_ITEMS = [
  { key: "dashboard", label: "Dashboard", icon: "▦" },
  { key: "containers", label: "Container", icon: "⚙" },
  { key: "backups", label: "Backups", icon: "⭘" },
  { key: "schedules", label: "Zeitpläne", icon: "⏰" },
  { key: "logs", label: "Logs", icon: "📜" },
  { key: "settings", label: "Einstellungen", short: "Optionen", icon: "⚙️" },
];

function shell(activeKey, contentEl) {
  const wrap = h(`
    <div style="display:flex; width:100%;">
      <div class="sidebar">
        <div class="brand">
          ${brandLogo(32)}
          <div class="brand-text"><div>Backup Manager</div>${BUSCHEHOME_BYLINE}</div>
        </div>
        <div id="nav"></div>
        <div class="spacer"></div>
        <div class="user-row" id="user-row"></div>
      </div>
      <header class="mobile-topbar">
        <div class="brand">${brandLogo(26)}<span>Backup Manager</span></div>
        <div class="mobile-topbar-actions">
          <button type="button" class="icon-btn" id="m-theme-toggle" title="Dark / Light" aria-label="Farbschema wechseln">🌓</button>
          <button type="button" class="icon-btn" id="m-user-btn" aria-label="Benutzermenü" aria-expanded="false">👤</button>
        </div>
        <div class="mobile-user-menu hidden" id="m-user-menu">
          <div class="muted" id="m-user-name"></div>
          <button type="button" class="btn block" id="m-logout-btn">Abmelden</button>
        </div>
      </header>
      <div class="main" id="main"></div>
      <nav class="mobile-nav" id="mobile-nav"></nav>
    </div>
  `);
  const nav = wrap.querySelector("#nav");
  const mobileNav = wrap.querySelector("#mobile-nav");
  NAV_ITEMS.forEach((item) => {
    const navEl = h(`<div class="nav-item ${item.key === activeKey ? "active" : ""}">
      <span>${item.icon}</span><span>${item.label}</span></div>`);
    navEl.addEventListener("click", () => navigate(item.key));
    nav.appendChild(navEl);
    const mEl = h(`<div class="mobile-nav-item ${item.key === activeKey ? "active" : ""}">
      <span class="m-icon">${item.icon}</span><span class="m-label">${item.short || item.label}</span></div>`);
    mEl.addEventListener("click", () => navigate(item.key));
    mobileNav.appendChild(mEl);
  });
  const userRow = wrap.querySelector("#user-row");
  const adminBadge = state.user && state.user.is_admin ? ' <span class="badge ok" style="font-size:10px; padding:1px 5px;">Admin</span>' : "";
  userRow.innerHTML = `${state.user ? escHtml(state.user.username) : ""}${adminBadge} &middot; <a href="#" id="logout-link">Abmelden</a>
    <div style="font-size:10px; color:var(--muted); margin-top:2px; opacity:0.6;">v${state.appVersion || ""}</div>
    <button id="theme-toggle" style="margin-top:8px; width:100%; background:none; border:1px solid var(--border); border-radius:6px; color:var(--text-dim); cursor:pointer; padding:4px 8px; font-size:.75rem;">🌙 Dark / ☀️ Light</button>`;
  async function logout(e) {
    if (e) e.preventDefault();
    await api("/api/auth/logout", { method: "POST" });
    render(loginScreen());
  }
  userRow.querySelector("#logout-link").addEventListener("click", logout);
  wrap.querySelector("#m-logout-btn").addEventListener("click", logout);
  wrap.querySelector("#m-user-name").innerHTML = `${state.user ? escHtml(state.user.username) : ""}${adminBadge}
    <div style="font-size:.72rem; margin-top:2px; opacity:.7;">v${state.appVersion || ""}</div>`;
  const mUserBtn = wrap.querySelector("#m-user-btn");
  const mUserMenu = wrap.querySelector("#m-user-menu");
  mUserBtn.addEventListener("click", (e) => {
    e.stopPropagation();
    const open = mUserMenu.classList.toggle("hidden") === false;
    mUserBtn.setAttribute("aria-expanded", String(open));
  });
  wrap.addEventListener("click", (e) => {
    if (!mUserMenu.contains(e.target) && e.target !== mUserBtn) mUserMenu.classList.add("hidden");
  });
  (function() {
    const saved = localStorage.getItem("dbm-theme");
    if (saved) document.documentElement.dataset.theme = saved;
    const toggleTheme = () => {
      const cur = document.documentElement.dataset.theme
        || (window.matchMedia("(prefers-color-scheme: light)").matches ? "light" : "dark");
      const next = (cur === "light") ? "dark" : "light";
      document.documentElement.dataset.theme = next;
      localStorage.setItem("dbm-theme", next);
    };
    userRow.querySelector("#theme-toggle").addEventListener("click", toggleTheme);
    wrap.querySelector("#m-theme-toggle").addEventListener("click", toggleTheme);
  })();
  wrap.querySelector("#main").appendChild(contentEl);
  return wrap;
}

async function navigate(key) {
  state.route = key;
  if (settingsClockTimer) {
    clearInterval(settingsClockTimer);
    settingsClockTimer = null;
  }
  try {
    let content;
    if (key === "dashboard") content = await dashboardPage();
    else if (key === "containers") content = await containersPage();
    else if (key === "backups") content = await backupsPage();
    else if (key === "schedules") content = await schedulesPage();
    else if (key === "logs") content = await logsPage();
    else if (key === "settings") content = await settingsPage();
    render(shell(key, content));
    window.scrollTo(0, 0);
  } catch (e) {
    if (e.message !== "not authenticated") toast(e.message, "error");
  }
}

// ---------- Dashboard ----------
async function dashboardPage() {
  const [overview, backupsData, jobsData, targetsData] = await Promise.all([
    api("/api/settings/overview"), api("/api/backups"), api("/api/jobs"),
    api("/api/settings/storage-targets").catch(() => ({ targets: [] })),
  ]);

  const enabledTargets = (targetsData.targets || []).filter((t) => t.enabled && t.type !== "local_path");
  const spaceResults = await Promise.all(
    enabledTargets.map((t) =>
      api(`/api/settings/storage-targets/${t.id}/space`)
        .then((s) => ({ ...t, space: s }))
        .catch(() => ({ ...t, space: null }))
    )
  );
  const targetsWithSpace = spaceResults.filter((t) => t.space && t.space.total_bytes != null);
  // Collect member container names from landscape backups so they aren't
  // double-counted in the dashboard total (1 Immich landscape = 1 backup, not 5)
  const memberNames = new Set();
  Object.values(backupsData.groups).forEach((versions) => {
    versions.forEach((v) => {
      if (v.backup_type === "landscape") (v.member_names || []).forEach((n) => memberNames.add(n));
    });
  });
  const allRecords = Object.entries(backupsData.groups).flatMap(([name, versions]) =>
    versions
      .filter((v) => v.backup_type === "landscape" || !memberNames.has(name))
      .map((v) => ({ ...v, name })));
  const totalBackups = allRecords.length;
  const lastBackup = allRecords.sort((a, b) => new Date(b.created_at) - new Date(a.created_at))[0];

  const wrap = h(`<div>
    <div class="page-header"><h2>Dashboard</h2></div>
    <div class="grid cols-3">
      <div class="card stat-card">
        <div class="label">Docker-Status</div>
        <div class="value">${overview.docker_available ? "✅ Verbunden" : "⚠️ Nicht erreichbar"}</div>
        <div class="sub">${overview.docker_available ? "" : (overview.docker_error || "")}</div>
      </div>
      <div class="card stat-card">
        <div class="label">Backups gesamt</div>
        <div class="value">${totalBackups}</div>
      </div>
      <div class="card stat-card">
        <div class="label">Letztes Backup</div>
        <div class="value" style="font-size:1.1rem">${lastBackup ? lastBackup.name : "-"}</div>
        <div class="sub">${lastBackup ? fmtDate(lastBackup.created_at) : ""}</div>
      </div>
    </div>
    ${targetsWithSpace.length ? `
    <div class="section-title">Speicherplatz Ziele</div>
    <div class="grid cols-3">
      ${targetsWithSpace.map((t) => {
        const pct = t.space.total_bytes ? Math.round((t.space.used_bytes / t.space.total_bytes) * 100) : null;
        const barColor = pct == null ? "var(--accent)" : pct >= 90 ? "var(--error, #e05)" : pct >= 75 ? "var(--warn)" : "var(--accent)";
        return `<div class="card stat-card">
          <div class="label">${t.name} <span class="muted" style="font-size:.75rem">(${t.type})</span></div>
          <div class="value" style="font-size:1.15rem">${fmtBytes(t.space.free_bytes)} frei</div>
          <div class="sub">${fmtBytes(t.space.used_bytes)} / ${fmtBytes(t.space.total_bytes)}</div>
          ${pct != null ? `<div style="margin-top:8px; background:var(--bg); border-radius:4px; height:6px; overflow:hidden;">
            <div style="width:${pct}%; height:100%; background:${barColor}; transition:width .3s;"></div>
          </div>` : ""}
        </div>`;
      }).join("")}
    </div>` : ""}
    ${overview.encryption_error
      ? `<div class="card" style="margin-top:16px; border-color: var(--warn);">
           ⚠️ <span class="mono">DBM_ENCRYPTION_KEY</span> ist ungültig: ${overview.encryption_error}
           Backups werden deshalb aktuell <strong>unverschlüsselt</strong> gespeichert (siehe Einstellungen).
         </div>`
      : overview.encryption_enabled
      ? ""
      : `<div class="card" style="margin-top:16px; border-color: var(--warn);">
           ⚠️ Backups werden aktuell <strong>unverschlüsselt</strong> gespeichert. Setze
           <span class="mono">DBM_ENCRYPTION_KEY</span>, um Verschlüsselung zu aktivieren (siehe Einstellungen).
         </div>`}
    ${overview.timezone_error
      ? `<div class="card" style="margin-top:16px; border-color: var(--warn);">⚠️ ${overview.timezone_error}</div>`
      : ""}
    <div class="section-title">Letzte Jobs</div>
    <div id="jobs-container" class="grid cols-3"></div>
  </div>`);

  // Initial render only - pollGlobalJobs() (already running every 1.5s from
  // boot()) patches #jobs-container on every tick from here on, the same
  // single /api/jobs request that also drives the floating tray.
  const jobsContainer = wrap.querySelector("#jobs-container");
  if (!jobsData.jobs.length) {
    jobsContainer.appendChild(h(`<div class="empty-state">Keine Jobs bisher</div>`));
  } else {
    jobsData.jobs.slice(0, 6).forEach((job) => jobsContainer.appendChild(renderJobCard(job)));
  }

  return wrap;
}

// ---------- Shared: pick storage targets before starting a manual backup ----------
async function pickStorageTargetsAndRun(title, runFn) {
  let storageTargets = [];
  try { storageTargets = (await api("/api/settings/storage-targets")).targets; } catch (e) {}
  const targetsHtml = storageTargets.map((t) => `
    <label style="display:flex; align-items:center; gap:8px; padding:6px 0;">
      <input type="checkbox" class="b-storage-target" value="${t.id}" style="width:auto;" ${t.enabled ? "checked" : "disabled"} />
      ${t.name} <span class="muted" style="font-size:.78rem">(${t.type})</span>
      ${t.enabled ? "" : '<span class="badge neutral">deaktiviert</span>'}
    </label>`).join("");
  const STREAMABLE_TYPES = STREAMABLE_TARGET_TYPES;
  const streamTargetOptionsHtml = storageTargets
    .filter((t) => STREAMABLE_TYPES.includes(t.type) && t.enabled)
    .map((t) => `<option value="${t.id}">${t.name} (${t.type})</option>`).join("");
  const overlay = h(`
    <div class="modal-overlay">
      <div class="modal">
        <h3>${title}</h3>
        <div class="field">
          <label>Backup-Art</label>
          <select id="b-mode">
            <option value="full">Vollbackup</option>
            <option value="incremental">Inkrementell (setzt die Kette fort, sonst initiales Vollbackup)</option>
          </select>
          <div class="muted" style="font-size:.75rem; margin-top:4px;">
            Inkrementell sichert nur geänderte Dateien. Nach 7 Inkrementen fasst die App die Kette
            im Backup-Speicher zu einem neuen Vollbackup (Synthetic Full) zusammen.
          </div>
        </div>
        ${storageTargets.length ? `
        <div class="field">
          <label>Zusätzlich hochladen nach (neben dem lokalen Speicher)</label>
          <div>${targetsHtml}</div>
        </div>
        <div class="field">
          <label>Volumes direkt streamen, ohne lokal zu speichern (optional)</label>
          <select id="b-stream-target">
            <option value="">Nein - lokal speichern (Standard)</option>
            ${streamTargetOptionsHtml}
          </select>
          <div class="muted" style="font-size:.75rem; margin-top:4px;">
            Für große Volumes bei wenig lokalem Speicherplatz. Umgeht die AES-256-Verschlüsselung
            dieser App (die greift nur bei lokal geschriebenen Dateien) - nur bei vertrauenswürdigem
            Ziel nutzen. Nicht mit Google Drive oder OneDrive möglich.
          </div>
        </div>` : ""}
        <div class="field">
          <label style="display:flex; align-items:center; gap:8px;">
            <input type="checkbox" id="b-stop-containers" style="width:auto;" />
            Container(n) vor dem Backup stoppen, danach wieder starten
          </label>
          <div class="muted" style="font-size:.75rem; margin-top:4px;">
            Für ein anwendungskonsistentes statt nur crash-konsistentes Backup (z. B. bei
            Datenbanken). Bedeutet eine kurze Downtime für die Dauer des Backups.
          </div>
        </div>
        <div class="row-actions">
          <button class="btn" id="cancel-btn">Abbrechen</button>
          <button class="btn primary" id="start-btn">Backup starten</button>
        </div>
      </div>
    </div>
  `);
  overlay.querySelector("#cancel-btn").addEventListener("click", () => overlay.remove());
  overlay.querySelector("#start-btn").addEventListener("click", async () => {
    const ids = Array.from(overlay.querySelectorAll(".b-storage-target:checked")).map((el) => parseInt(el.value, 10));
    const streamTargetEl = overlay.querySelector("#b-stream-target");
    const streamTargetId = streamTargetEl && streamTargetEl.value ? parseInt(streamTargetEl.value, 10) : null;
    const stopContainers = overlay.querySelector("#b-stop-containers").checked;
    const mode = overlay.querySelector("#b-mode").value;
    overlay.remove();
    await runFn(ids, streamTargetId, stopContainers, mode);
  });
  document.body.appendChild(overlay);
}

// ---------- Containers ----------
async function containersPage() {
  const data = await api("/api/containers").catch((e) => { toast(e.message, "error"); return { containers: [], projects: {} }; });
  const wrap = h(`<div>
    <div class="page-header"><h2>Container</h2>
      <div class="actions"><button class="btn primary" id="backup-all-btn">Gesamte Landschaft sichern</button></div>
    </div>
    <div class="card" style="padding:0">
      <table>
        <thead><tr><th>Name</th><th>Image</th><th>Status</th><th>Projekt</th><th></th></tr></thead>
        <tbody id="containers-tbody"></tbody>
      </table>
    </div>
  </div>`);

  const tbody = wrap.querySelector("#containers-tbody");
  if (!data.containers.length) {
    tbody.appendChild(h(`<tr><td colspan="5"><div class="empty-state">Keine Container gefunden</div></td></tr>`));
  }
  data.containers.forEach((c) => {
    const row = h(`<tr>
      <td>${c.name}</td>
      <td class="mono">${c.image}</td>
      <td><span class="badge ${c.status === "running" ? "ok" : "neutral"}">${c.status}</span></td>
      <td>${c.project || "-"}</td>
      <td><button class="btn">Backup jetzt</button></td>
    </tr>`);
    row.querySelector("button").addEventListener("click", async (e) => {
      await pickStorageTargetsAndRun(`Backup für ${c.name}`, async (storageTargetIds, streamTargetId, stopContainers, mode) => {
        e.target.disabled = true;
        try {
          await api(`/api/containers/${encodeURIComponent(c.name)}/backup`, {
            method: "POST",
            body: JSON.stringify({
              storage_target_ids: storageTargetIds, stream_volumes_target_id: streamTargetId,
              stop_container: stopContainers, backup_mode: mode,
            }),
          });
          toast(`Backup für ${c.name} gestartet`);
          pollGlobalJobs();
        } catch (err) { toast(err.message, "error"); }
        e.target.disabled = false;
      });
    });
    tbody.appendChild(row);
  });

  wrap.querySelector("#backup-all-btn").addEventListener("click", async () => {
    await pickStorageTargetsAndRun("Gesamte Landschaft sichern", async (storageTargetIds, streamTargetId, stopContainers, mode) => {
      try {
        await api("/api/backups/landscape", {
          method: "POST",
          body: JSON.stringify({
            storage_target_ids: storageTargetIds, stream_volumes_target_id: streamTargetId,
            stop_containers: stopContainers, backup_mode: mode,
          }),
        });
        toast("Landschafts-Backup gestartet");
        pollGlobalJobs();
      } catch (err) { toast(err.message, "error"); }
    });
  });

  return wrap;
}

// ---------- Backups ----------
async function backupsPage() {
  const data = await api("/api/backups");
  const wrap = h(`<div>
    <div class="page-header"><h2>Backups</h2>
      <button class="btn" id="import-backup-btn" title="Eine mit „Komplett herunterladen“ erstellte Exportdatei einspielen">⬆ Sicherung importieren</button>
      <input type="file" id="import-backup-file" accept=".tar" style="display:none">
    </div>
    <div id="groups"></div>
  </div>`);
  const groupsEl = wrap.querySelector("#groups");
  const importInput = wrap.querySelector("#import-backup-file");
  wrap.querySelector("#import-backup-btn").addEventListener("click", () => importInput.click());
  importInput.addEventListener("change", () => { if (importInput.files[0]) importBackupFile(importInput.files[0]); importInput.value = ""; });
  const names = Object.keys(data.groups).sort((a, b) => a.localeCompare(b, undefined, { sensitivity: "base" }));
  if (!names.length) {
    groupsEl.appendChild(h(`<div class="empty-state">Noch keine Backups vorhanden</div>`));
    return wrap;
  }

  // Split into landscapes and standalone containers
  const landscapeNames = names.filter((n) => data.groups[n].some((v) => v.backup_type === "landscape"));

  // Collect all member container names from landscape backups so they can be hidden below
  const landscapeMembers = new Set();
  landscapeNames.forEach((n) => {
    data.groups[n].forEach((v) => {
      (v.member_names || []).forEach((m) => landscapeMembers.add(m));
    });
  });

  const containerNames = names.filter((n) => !landscapeNames.includes(n) && !landscapeMembers.has(n));

  const targetsMap = data.targets || {};
  const TARGET_ICONS = {
    smb: "🗂️", s3: "☁️", onedrive: "🔵", google_drive: "🟡", rclone: "📡",
    local_path: "💾", webdav: "🌐", sftp: "🔐", ftp: "📁", azure_blob: "🔷", dropbox: "📦",
    rclone_cloud: "☁️",
  };
  function targetBadges(ids, streamed) {
    const allIds = [...new Set([...(ids || []), ...(streamed != null ? [streamed] : [])])];
    if (!allIds.length) return '<span class="badge" style="background:var(--muted-bg,#555);color:var(--muted)">lokal</span>';
    return allIds.map((id) => {
      const t = targetsMap[id];
      if (!t) return "";
      const icon = TARGET_ICONS[t.type] || "📁";
      return `<span class="badge ok" style="font-size:.7rem;padding:2px 6px;" title="${escHtml(t.type)}">${icon} ${escHtml(t.name)}</span>`;
    }).join(" ");
  }

  // Chains per container: for a group backup those of its members (hidden in the list below)
  function chainGroupsFor(name, versions, isLandscape) {
    const groups = {};
    if (isLandscape) {
      const members = [...new Set(versions.flatMap((v) => v.member_names || []))].sort();
      // Always reachable for a group (also in full mode - then each backup is shown on its own)
      members.forEach((m) => { if ((data.groups[m] || []).length) groups[m] = data.groups[m]; });
    } else if (versions.some((v) => v.chain_id)) {
      groups[name] = versions;
    }
    return Object.keys(groups).length ? groups : null;
  }

  function buildAccordion(name, versions, isLandscape) {
    // For landscapes, sum the member_size_bytes across versions (the landscape
    // record itself is just a tiny metadata file — the real data is in the members)
    const totalSize = isLandscape
      ? versions.reduce((s, v) => s + (v.member_added_bytes ?? (v.member_size_bytes || v.size_bytes || 0)), 0)
      : versions.reduce((s, v) => s + (v.added_bytes ?? (v.size_bytes || 0)), 0);
    // Restic: every version is a complete state, the sum above only counts the
    // newly written blocks. Show the protected size next to it, otherwise
    // "457 GB" versions add up to a confusing "7.1 GB" group.
    const hasAdded = versions.some((v) => (isLandscape ? v.member_added_bytes : v.added_bytes) != null);
    const protectedSize = Math.max(0, ...versions.map((v) =>
      isLandscape ? (v.member_size_bytes || v.size_bytes || 0) : (v.size_bytes || 0)));
    const sizeLabel = hasAdded
      ? `<span title="Größe eines vollständigen Stands · Summe der Daten, die die Versionen neu ins Restic-Repository geschrieben haben (bereits vorhandene Datenblöcke werden wiederverwendet)">${fmtBytes(protectedSize)} gesichert · ${fmtBytes(totalSize)} neu geschrieben</span>`
      : fmtBytes(totalSize);
    const icon = isLandscape ? "🗺️" : "📦";

    // Collect all target IDs used across versions of this group for the header
    const groupTargetIds = [...new Set(versions.flatMap((v) => [
      ...(v.synced_target_ids || []),
      ...(v.streamed_target_id != null ? [v.streamed_target_id] : []),
    ]))];
    const groupStreamed = versions.some((v) => v.streamed_target_id != null);
    const headerBadges = targetBadges(groupTargetIds, groupStreamed ? null : undefined);

    const acc = h(`
      <div class="accordion${isLandscape ? " accordion-landscape" : ""}">
        <div class="accordion-head">
          <div style="display:flex; align-items:center; gap:8px; flex-wrap:wrap;">
            <span>${icon}</span>
            <strong>${escHtml(name)}</strong>
            <span class="muted">(${versions.length} Version${versions.length === 1 ? "" : "en"}, ${sizeLabel})</span>
            <span style="margin-left:4px;">${headerBadges}</span>
          </div>
          <div style="display:flex; align-items:center; gap:10px;">
            ${chainGroupsFor(name, versions, isLandscape) ? `<button class="btn chain-view-btn" style="font-size:.78rem; padding:5px 10px;">⛓ Sicherungskette${isLandscape ? "n" : ""}</button>` : ''}
            ${isLandscape ? '<button class="btn danger delete-all-btn" style="font-size:.78rem; padding:5px 10px;">Alle löschen</button>' : ''}
            <div class="muted">${fmtDate(versions[0].created_at)}</div>
          </div>
        </div>
        <div class="accordion-body" style="display:none">
          <div class="bulk-bar" style="display:none">
            <span class="bulk-count"></span>
            <button class="btn danger bulk-delete-btn" style="font-size:.8rem; padding:4px 10px;">Ausgewählte löschen</button>
          </div>
          <table>
            <thead><tr>
              <th style="width:36px; padding-right:0;"><input type="checkbox" class="select-all-cb" style="width:auto; margin:0; cursor:pointer;" title="Alle auswählen"></th>
              <th>Erstellt</th><th>Art</th><th>Größe</th><th>Speicherort</th><th>Status</th><th></th>
            </tr></thead>
            <tbody></tbody>
          </table>
        </div>
      </div>
    `);
    const head = acc.querySelector(".accordion-head");
    const body = acc.querySelector(".accordion-body");
    head.addEventListener("click", () => { body.style.display = body.style.display === "none" ? "block" : "none"; });
    const chainBtn = acc.querySelector(".chain-view-btn");
    if (chainBtn) chainBtn.addEventListener("click", (e) => { e.stopPropagation(); openChainModal(name, chainGroupsFor(name, versions, isLandscape)); });

    if (isLandscape) {
      const deleteAllBtn = acc.querySelector(".delete-all-btn");
      deleteAllBtn.addEventListener("click", async (e) => {
        e.stopPropagation();
        if (!confirm(`Alle ${versions.length} Backup-Version(en) für "${name}" wirklich löschen?\n\nDies löscht auch alle zugehörigen Container-Backups.`)) return;
        deleteAllBtn.disabled = true;
        deleteAllBtn.textContent = "Löschen …";
        try {
          for (const v of versions) {
            await api(`/api/backups/${v.id}`, { method: "DELETE" });
          }
          toast(`Alle Backups für "${name}" gelöscht`);
          navigate("backups");
        } catch (err) {
          toast(err.message, "error");
          deleteAllBtn.disabled = false;
          deleteAllBtn.textContent = "Alle löschen";
        }
      });
    }

    const tbody = acc.querySelector("tbody");
    const selectAllCb = acc.querySelector(".select-all-cb");
    const bulkBar = acc.querySelector(".bulk-bar");
    const bulkCount = acc.querySelector(".bulk-count");
    const bulkDeleteBtn = acc.querySelector(".bulk-delete-btn");

    function updateBulkUI() {
      const checked = tbody.querySelectorAll(".row-cb:checked").length;
      const total = tbody.querySelectorAll(".row-cb").length;
      bulkBar.style.display = checked > 0 ? "flex" : "none";
      bulkCount.textContent = `${checked} von ${total} ausgewählt`;
      selectAllCb.checked = checked === total && total > 0;
      selectAllCb.indeterminate = checked > 0 && checked < total;
    }

    selectAllCb.addEventListener("change", () => {
      tbody.querySelectorAll(".row-cb").forEach(cb => { cb.checked = selectAllCb.checked; });
      updateBulkUI();
    });

    bulkDeleteBtn.addEventListener("click", async () => {
      const ids = [...tbody.querySelectorAll(".row-cb:checked")].map(cb => parseInt(cb.dataset.id));
      if (!ids.length) return;
      if (!confirm(`${ids.length} Backup${ids.length === 1 ? "" : "s"} für "${name}" wirklich löschen?`)) return;
      bulkDeleteBtn.disabled = true;
      bulkDeleteBtn.textContent = "Löschen …";
      try {
        const res = await api("/api/backups/bulk-delete", { method: "POST", body: JSON.stringify({ ids }) });
        const skipped = (res.skipped_chain_bases || []).length;
        if (skipped) toast(`${res.deleted} gelöscht, ${skipped} übersprungen: werden von späteren Inkrementen noch benötigt`, "error");
        else toast(`${ids.length} Backup${ids.length === 1 ? "" : "s"} gelöscht`);
        navigate("backups");
      } catch (err) {
        toast(err.message, "error");
        bulkDeleteBtn.disabled = false;
        bulkDeleteBtn.textContent = "Ausgewählte löschen";
      }
    });

    versions.forEach((v) => {
      const isLsc = v.backup_type === "landscape";
      const displaySize = isLsc && v.member_size_bytes ? v.member_size_bytes : (v.size_bytes || 0);
      const row = h(`<tr>
        <td style="width:36px; padding-right:0; vertical-align:middle;"><input type="checkbox" class="row-cb" data-id="${v.id}" style="width:auto; margin:0; cursor:pointer;"></td>
        <td>${fmtDate(v.created_at)}</td>
        <td>${isLsc ? groupLevelBadge(v) : levelBadge(v)}</td>
        <td>${fmtBytes(displaySize)}${addedHint(isLsc ? v.member_added_bytes : v.added_bytes)}</td>
        <td>${targetBadges(v.synced_target_ids, v.streamed_target_id)}</td>
        <td><span class="badge ${v.status === "ok" ? "ok" : "failed"}">${v.status}</span></td>
        <td style="display:flex; gap:8px;">
          ${isLsc
            ? '<button class="btn primary members-btn">🗺️ Mitglieder &amp; Restore</button><button class="btn verify-btn" title="Integrität aller Container dieser Gruppensicherung prüfen">🔍 Prüfen</button>'
            : '<button class="btn restore-btn">↩ Wiederherstellen</button><button class="btn verify-btn" title="Integrität prüfen: Kette vollständig, Prüfsummen, jede Datei wiederherstellbar">🔍 Prüfen</button>'}
          <button class="btn download-btn" title="Komplette Sicherung als eine Datei herunterladen (alle Daten inkl. Image) - lässt sich auf jedem Backup Manager importieren">⬇ Komplett herunterladen</button>
          <button class="btn danger delete-btn">Löschen</button>
        </td>
      </tr>`);
      row.querySelector(".row-cb").addEventListener("change", updateBulkUI);
      const restoreBtn = row.querySelector(".restore-btn");
      if (restoreBtn) restoreBtn.addEventListener("click", () => openRestoreModal(v));
      const verifyBtn = row.querySelector(".verify-btn");
      if (verifyBtn) verifyBtn.addEventListener("click", () => startVerify(v));
      const membersBtn = row.querySelector(".members-btn");
      if (membersBtn) membersBtn.addEventListener("click", () => openLandscapeMembersModal(v));
      const downloadBtn = row.querySelector(".download-btn");
      if (downloadBtn) downloadBtn.addEventListener("click", () => startExport(v));
      row.querySelector(".delete-btn").addEventListener("click", async (e) => {
        if (!confirm(`Backup vom ${fmtDate(v.created_at)} für "${name}" wirklich löschen?`)) return;
        const btn = e.currentTarget;
        btn.disabled = true;
        btn.textContent = "Löschen …";
        try {
          await deleteBackupVersion(v);
          navigate("backups");
        } catch (e) { toast(e.message, "error"); btn.disabled = false; btn.textContent = "Löschen"; }
      });
      tbody.appendChild(row);
    });
    return acc;
  }

  if (landscapeNames.length) {
    groupsEl.appendChild(h(`<div class="section-title" style="margin-top:0">🗺️ Landscape-Backups (Gruppen)</div>`));
    landscapeNames.forEach((name) => groupsEl.appendChild(buildAccordion(name, data.groups[name], true)));
  }
  if (containerNames.length) {
    groupsEl.appendChild(h(`<div class="section-title" style="margin-top:${landscapeNames.length ? "24px" : "0"}">📦 Einzelne Container</div>`));
    containerNames.forEach((name) => groupsEl.appendChild(buildAccordion(name, data.groups[name], false)));
  }
  return wrap;
}

const LEVEL_LABELS = { full: "Voll", incremental: "Inkrementell", synthetic_full: "Synthetic Full", restic: "Inkrementell (Restic)", restic_full: "Voll (Restic)" };

// Display level: the first restic snapshot of a container is its initial full upload
function displayLevel(v) {
  return v.restic_initial ? "restic_full" : (v.backup_level || "full");
}

// Restic: what a run really added to the repository (the size is the protected data)
function addedHint(added) {
  if (added == null) return "";
  return `<div class="muted" style="font-size:.72rem;" title="Restic speichert nur neue Datenblöcke - so viel hat diese Sicherung tatsächlich neu belegt">neu: ${fmtBytes(added)}</div>`;
}

// Group backup: what its member backups were (a run of an incremental schedule = "Gruppe · Inkrementell")
function groupLevelBadge(v) {
  const levels = v.member_levels || {};
  const kinds = Object.keys(levels);
  if (!kinds.length) return '<span class="badge neutral">Gruppe</span>';
  const main = ["incremental", "restic", "synthetic_full", "full", "restic_full"].find((k) => levels[k]) || kinds[0];
  const cls = { full: "neutral", incremental: "running", synthetic_full: "ok", restic: "running" }[main] || "neutral";
  const title = kinds.map((k) => `${levels[k]}× ${LEVEL_LABELS[k] || k}`).join(", ");
  return `<span class="badge ${cls}" title="Container-Sicherungen dieser Gruppe: ${escHtml(title)}">Gruppe · ${escHtml(LEVEL_LABELS[main] || main)}</span>`;
}

function levelBadge(v) {
  const level = displayLevel(v);
  const deps = (v.depends_on_ids || []).length;
  const cls = { full: "neutral", incremental: "running", synthetic_full: "ok", restic: "running" }[level] || "neutral";
  const missing = (v.missing_dependencies || []).length;
  let title = level === "incremental" ? `Braucht ${deps} ältere Sicherung(en) der Kette` : "Eigenständig wiederherstellbar";
  if (level === "synthetic_full" && v.data_as_of) title += ` · Datenstand ${fmtDateLong(v.data_as_of)}`;
  if (v.dependents_count) title += ` · Basis für ${v.dependents_count} spätere Sicherung(en)`;
  if (level === "restic") title = "Restic: dedupliziert, jeder Snapshot ist ein vollständiger Stand - gespeichert werden nur Änderungen";
  if (level === "restic_full") title = "Restic: erste Sicherung in dieses Repository - alle Daten inkl. Image";
  return `<span class="badge ${missing ? "failed" : cls}" title="${escAttr(title)}">${LEVEL_LABELS[level] || level}${missing ? " ⚠" : ""}</span>`;
}

async function deleteBackupVersion(v) {
  try {
    const res = await api(`/api/backups/${v.id}`, { method: "DELETE" });
    if (res && res.warning) toast(res.warning, "error"); else toast("Backup gelöscht");
  } catch (err) {
    if (err.status !== 409 || !err.detail || !err.detail.dependents) throw err;
    const n = err.detail.dependents.length;
    if (!confirm(`${err.detail.message}\n\nDie Kette ab hier komplett löschen (diese und ${n} spätere Sicherung(en))?`)) {
      throw new Error("Nicht gelöscht: wird von späteren Inkrementen benötigt");
    }
    await api(`/api/backups/${v.id}?with_dependents=true`, { method: "DELETE" });
    toast(`Kette gelöscht (${n + 1} Sicherungen)`);
  }
}

// ---------- complete export / import ----------
const pendingExportJobs = new Set();

function triggerDownload(url) {
  const a = document.createElement("a");
  a.href = url;
  a.download = "";
  document.body.appendChild(a);
  a.click();
  document.body.removeChild(a);
}

// "Komplett herunterladen": direct (passed straight through, starts at
// once, nothing stored on the server) or prepared as a file first.
function startExport(v) {
  const overlay = h(`
    <div class="modal-overlay">
      <div class="modal" style="width:520px">
        <h3>Komplett herunterladen</h3>
        <p class="muted" style="margin-bottom:12px; font-size:13px;">Alles in einer Datei (Image, Einstellungen, Daten) - lässt sich auf jedem Backup Manager importieren.</p>
        <div class="field">
          <label><input type="radio" name="export-mode" value="direct" checked style="width:auto; margin-right:6px;" />
          <strong>Direkt herunterladen</strong> <span class="muted">(empfohlen)</span></label>
          <p class="muted" style="font-size:12px; margin:2px 0 0 22px;">Der Download startet sofort. Die Daten werden Stück für Stück vom Speicherziel geholt und gleich weitergereicht, auf diesem System bleibt nichts liegen. Die Gesamtgröße ist vorher nicht bekannt, und bricht die Verbindung ab, muss neu gestartet werden.</p>
        </div>
        <div class="field">
          <label><input type="radio" name="export-mode" value="file" style="width:auto; margin-right:6px;" />
          <strong>Erst als Datei vorbereiten</strong></label>
          <p class="muted" style="font-size:12px; margin:2px 0 0 22px;">Die Datei wird zuerst hier zusammengebaut, danach startet der Download. Braucht so viel freien Platz wie die Sicherung groß ist; die Datei wird nach dem Download gelöscht, spätestens nach 24 Stunden. Gut für langsame oder wacklige Verbindungen.</p>
        </div>
        <div class="row-actions">
          <button class="btn" id="cancel-btn">Abbrechen</button>
          <button class="btn primary" id="confirm-btn">⬇ Herunterladen</button>
        </div>
      </div>
    </div>`);
  overlay.querySelector("#cancel-btn").addEventListener("click", () => overlay.remove());
  overlay.querySelector("#confirm-btn").addEventListener("click", async () => {
    const direct = overlay.querySelector('input[name="export-mode"]:checked').value === "direct";
    overlay.remove();
    try {
      const res = await api(`/api/backups/${v.id}/export${direct ? "?direct=1" : ""}`, { method: "POST" });
      if (direct) {
        triggerDownload(res.download_url);
        toast("Download gestartet - der Fortschritt steht in der Download-Leiste des Browsers");
      } else {
        pendingExportJobs.add(res.job_id);
        toast("Export wird vorbereitet - der Download startet automatisch, sobald die Datei fertig ist");
      }
      pollGlobalJobs();
    } catch (err) { toast(err.message, "error"); }
  });
  document.body.appendChild(overlay);
}

// Upload with a progress card in the job tray (step 1 of 3). Uses XHR because
// fetch() cannot report upload progress. Once the server has the file, the
// server-side job (Entpacken, In den Katalog übernehmen) takes over the tray.
function importBackupFile(file) {
  const tray = ensureJobTray();
  const card = h(`
    <div class="card job-card local-job expanded">
      <div class="job-title"><span>⬆ Import ${escHtml(file.name)}</span><span class="badge running">läuft</span></div>
      <div class="muted job-step" style="font-size:.8rem">Hochladen</div>
      <div class="progress-wrap">
        <div class="progress-bar"><div style="width:0%"></div></div>
        <div class="progress-meta">
          <span class="job-step-count">Schritt 1/3 · 0 %</span>
          <span class="job-elapsed">0 B von ${escHtml(fmtBytes(file.size))}</span>
        </div>
      </div>
      <div class="row-actions" style="margin-top:8px;"><button type="button" class="btn danger job-cancel-btn" style="padding:4px 10px; font-size:.8rem;">Abbrechen</button></div>
    </div>`);
  card.querySelector(".job-title").addEventListener("click", () => card.classList.toggle("expanded"));
  tray.prepend(card);
  const bar = card.querySelector(".progress-bar > div");
  const stepEl = card.querySelector(".job-step");
  const countEl = card.querySelector(".job-step-count");
  const metaEl = card.querySelector(".job-elapsed");

  const started = Date.now();
  const samples = []; // [ms, bytes] of the last ~5 s for a steady rate
  let finished = false;
  const warnLeave = (e) => { e.preventDefault(); e.returnValue = ""; };
  window.addEventListener("beforeunload", warnLeave);
  const done = (message, type) => {
    finished = true;
    window.removeEventListener("beforeunload", warnLeave);
    card.remove();
    if (message) toast(message, type);
  };

  const xhr = new XMLHttpRequest();
  xhr.open("POST", "/api/backups/import");
  xhr.setRequestHeader("Content-Type", "application/octet-stream");
  xhr.setRequestHeader("X-File-Name", encodeURIComponent(file.name));
  xhr.upload.onprogress = (e) => {
    if (finished) return;
    const total = e.lengthComputable ? e.total : file.size;
    const now = Date.now();
    samples.push([now, e.loaded]);
    while (samples.length > 2 && now - samples[0][0] > 5000) samples.shift();
    const [t0, b0] = samples[0];
    const rate = now - t0 > 500 ? (e.loaded - b0) / ((now - t0) / 1000) : null;
    const pct = total ? Math.min(100, Math.floor(e.loaded * 100 / total)) : 0;
    bar.style.width = `${pct}%`;
    const eta = rate ? (total - e.loaded) / rate : null;
    countEl.textContent = `Schritt 1/3 · ${pct} %` + (eta != null && pct < 100 ? ` · noch ${fmtDuration(eta)}` : "");
    metaEl.textContent = `${fmtBytes(e.loaded)} von ${fmtBytes(total)}`
      + (rate ? ` · ${fmtSpeed(rate)}` : "") + ` · Verstrichen: ${fmtDuration((now - started) / 1000)}`;
  };
  xhr.upload.onload = () => {
    if (finished) return;
    bar.style.width = "100%";
    stepEl.textContent = "Server prüft die Datei …";
    countEl.textContent = "Schritt 1/3 · 100 %";
    card.querySelector(".row-actions")?.remove();
  };
  xhr.onload = () => {
    let data = {};
    try { data = JSON.parse(xhr.responseText); } catch (e) { /* not JSON */ }
    if (xhr.status === 401) { done(); render(loginScreen()); return; }
    if (xhr.status < 200 || xhr.status >= 300) {
      done((data && data.detail) || `Import fehlgeschlagen (${xhr.status})`, "error");
      return;
    }
    done();
    pollGlobalJobs();
  };
  xhr.onerror = () => done("Upload abgebrochen - Verbindung zum Server verloren", "error");
  xhr.onabort = () => done("Upload abgebrochen", "ok");
  card.querySelector(".job-cancel-btn").addEventListener("click", () => xhr.abort());
  xhr.send(file);
}

function describeRetention(s) {
  const parts = [];
  if (s.retention_chains > 0) parts.push(`${s.retention_chains} Kette${s.retention_chains === 1 ? "" : "n"}`);
  else if (s.retention_count > 0) parts.push(`${s.retention_count} Versionen`);
  if (s.retention_days > 0) parts.push(`max. ${s.retention_days} Tage`);
  const gfs = [s.keep_daily && `${s.keep_daily} T`, s.keep_weekly && `${s.keep_weekly} W`, s.keep_monthly && `${s.keep_monthly} M`].filter(Boolean);
  if (gfs.length) parts.push(`+ ${gfs.join(" / ")}`);
  return parts.join(" · ") || "unbegrenzt";
}

async function startVerify(v) {
  try {
    await api(`/api/backups/${v.id}/verify`, { method: "POST" });
    toast("Integritätsprüfung gestartet - Ergebnis im Job-Fenster");
    pollGlobalJobs();
  } catch (err) { toast(err.message, "error"); }
}

function openChainModal(name, groups) {
  const multi = Object.keys(groups).length > 1;
  const sections = Object.entries(groups).map(([container, versions]) => {
    // Oldest first; group by chain, chains in order of their first backup
    const ordered = [...versions].filter((v) => v.backup_type === "container").sort((a, b) => a.created_at.localeCompare(b.created_at));
    const chains = [];
    const byChain = {};
    ordered.forEach((v) => {
      const key = v.chain_id || (v.backup_level === "restic" ? `restic-${v.streamed_target_id}` : `single-${v.id}`);
      if (!byChain[key]) { byChain[key] = []; chains.push({ key, items: byChain[key] }); }
      byChain[key].push(v);
    });
    return { container, ordered, chains };
  });
  const nodeHtml = (v, idx) => {
    const level = displayLevel(v);
    const label = level === "incremental" ? `Inkrementell ${idx}` : (LEVEL_LABELS[level] || level);
    const asOf = level === "synthetic_full" && v.data_as_of ? `<div class="chain-node-sub">Stand ${fmtDate(v.data_as_of)}</div>` : "";
    return `<div class="chain-node chain-${level}" data-id="${v.id}" tabindex="0">
      <div class="chain-node-title">${escHtml(label)}</div>
      <div class="chain-node-sub">${fmtDate(v.created_at)}</div>${asOf}
      <div class="chain-node-sub">${fmtBytes(v.size_bytes || 0)}${v.added_bytes != null ? ` · neu ${fmtBytes(v.added_bytes)}` : ""}${(v.depends_on_ids || []).length ? ` · braucht ${(v.depends_on_ids || []).length}` : ""}</div>
      <div class="chain-node-actions">
        <button class="btn chain-restore" title="Diesen Zeitpunkt wiederherstellen">↩</button>
        <button class="btn chain-verify" title="Integrität prüfen">🔍</button>
      </div>
    </div>`;
  };
  const chainsHtml = sections.map(({ container, chains }) => `${multi ? `<div class="chain-container-title">📦 ${escHtml(container)}</div>` : ""}` + chains.map((c, ci) => {
    const first = c.items[0];
    const isChain = first.chain_id;
    const isRestic = first.backup_level === "restic";
    let incIdx = 0;
    const nodes = c.items.map((v) => nodeHtml(v, (v.backup_level === "incremental") ? ++incIdx : 0)).join('<div class="chain-arrow">→</div>');
    const synthHint = first.backup_level === "synthetic_full" ? '<div class="chain-merge">⇒ im Backup-Speicher aus der vorherigen Kette zusammengeführt</div>' : "";
    return `<div class="chain-row">
      <div class="chain-row-head">${isChain ? `Kette ${ci + 1}` : isRestic ? "Restic-Repository (dedupliziert)" : "Einzelne Sicherung"} <span class="muted">(${c.items.length} Sicherung${c.items.length === 1 ? "" : "en"}, ${fmtBytes(c.items.reduce((s, v) => s + (v.added_bytes ?? (v.size_bytes || 0)), 0))}${isRestic ? " neu geschrieben" : ""})</span></div>
      ${isRestic ? '<div class="chain-merge">Jeder Restic-Snapshot ist ein vollständiger Stand und einzeln wiederherstellbar. Restic speichert dabei nur neue Datenblöcke - unveränderte Daten belegen keinen Platz erneut.</div>' : ""}
      ${synthHint}
      <div class="chain-flow">${nodes}</div>
    </div>`;
  }).join("")).join("");
  const overlay = h(`
    <div class="modal-overlay">
      <div class="modal chain-modal">
        <h3>Sicherungskette: ${escHtml(name)}</h3>
        <p class="muted" style="font-size:.8rem; margin-top:0;">
          Ein initiales Vollbackup, danach nur Änderungen. Regelmäßig fasst die App die Kette im Backup-Speicher
          zu einem <strong>Synthetic Full</strong> zusammen - ohne den Container erneut zu sichern.
          Fahre über eine Sicherung, um zu sehen, welche Teile sie für die Wiederherstellung braucht.
        </p>
        <div class="chain-legend">
          <span class="badge neutral">Voll</span><span class="badge running">Inkrementell</span><span class="badge ok">Synthetic Full</span>
        </div>
        ${sections.some((sec) => sec.ordered.some((v) => v.chain_id || v.backup_level === "restic")) ? "" : `<div class="chain-merge" style="margin-bottom:10px;">
          Diese Sicherungen sind alle Vollbackups. Für Ketten im Zeitplan unter „Backup-Art" <strong>Inkrementell mit Synthetic Full</strong> wählen.
        </div>`}
        <div class="chain-list">${chainsHtml || '<div class="empty-state">Keine Container-Sicherungen</div>'}</div>
        <div class="row-actions"><button class="btn" id="close-btn">Schließen</button></div>
      </div>
    </div>`);
  const byId = Object.fromEntries(sections.flatMap((sec) => sec.ordered).map((v) => [v.id, v]));
  overlay.querySelectorAll(".chain-node").forEach((node) => {
    const v = byId[node.dataset.id];
    const highlight = (on) => {
      node.classList.toggle("chain-focus", on);
      (v.depends_on_ids || []).forEach((id) => {
        const dep = overlay.querySelector(`.chain-node[data-id="${id}"]`);
        if (dep) dep.classList.toggle("chain-needed", on);
      });
    };
    node.addEventListener("mouseenter", () => highlight(true));
    node.addEventListener("mouseleave", () => highlight(false));
    node.addEventListener("focus", () => highlight(true));
    node.addEventListener("blur", () => highlight(false));
    node.querySelector(".chain-restore").addEventListener("click", () => { overlay.remove(); openRestoreModal(v); });
    node.querySelector(".chain-verify").addEventListener("click", () => startVerify(v));
  });
  overlay.querySelector("#close-btn").addEventListener("click", () => overlay.remove());
  document.body.appendChild(overlay);
}

function openRestoreModal(version) {
  const overlay = h(`
    <div class="modal-overlay">
      <div class="modal" style="width:500px">
        <h3>Backup wiederherstellen</h3>
        <p style="margin-bottom:4px; font-size:14px;">Stand: <strong>${fmtDateLong(version.data_as_of || version.created_at)}</strong> ${levelBadge(version)}</p>
        <p class="muted" style="margin-bottom:12px; font-size:12px;">${version.backup_level === "incremental"
          ? "Dieser Zeitpunkt wird aus der Sicherungskette zusammengesetzt (jede Datei wird dabei per Prüfsumme kontrolliert). "
          : ""}Der Container wird auf genau diesen Zeitpunkt zurückgesetzt.</p>
        <div class="field">
          <label>Was wiederherstellen?</label>
          <select id="restore-scope">
            <option value="container">Ganzen Container (Image, Konfiguration, alle Volumes)</option>
          </select>
        </div>
        <div id="restore-mount-fields" style="display:none">
          <div class="field">
            <label>Wiederherstellen nach <span class="muted">(leer = Original)</span></label>
            <input type="text" id="restore-mount-target" placeholder="Volume-Name bzw. Verzeichnis auf dem Host" />
          </div>
          <div class="field">
            <label><input type="checkbox" id="restore-mount-replace" checked style="width:auto; margin-right:6px;" />
            Ziel vorher leeren <span class="muted">(exakter Stand, später entstandene Dateien werden entfernt)</span></label>
          </div>
        </div>
        <div id="restore-container-fields">
        <div class="field">
          <label>Neuer Container-Name <span class="muted">(leer = Originalname)</span></label>
          <input type="text" id="restore-name" placeholder="z.B. immich_server_01_test" />
        </div>
        <div class="field">
          <label><input type="checkbox" id="restore-rename-vols" checked style="width:auto; margin-right:6px;" />
          Volumes automatisch mit umbenennen <span class="muted">(empfohlen bei neuem Container-Namen)</span></label>
        </div>
        <div class="field">
          <label>Volumes in eigenem Verzeichnis wiederherstellen <span class="muted">(leer = Docker-Standard)</span></label>
          <input type="text" id="restore-vol-dir" placeholder="z.B. /mnt/ssd2/volumes/" />
          <p class="muted" style="font-size:11px; margin-top:4px;">Für anderes RAID / andere HDD: Volumes werden als Bind-Mounts in dieses Verzeichnis geschrieben statt als benannte Docker-Volumes.</p>
        </div>
        <div class="field">
          <label><input type="checkbox" id="restore-start" checked style="width:auto; margin-right:6px;" />Container nach Wiederherstellung starten</label>
        </div>
        </div>
        <div class="row-actions">
          <button class="btn" id="cancel-btn">Abbrechen</button>
          <button class="btn primary" id="confirm-btn">Wiederherstellen</button>
        </div>
      </div>
    </div>
  `);
  overlay.querySelector("#cancel-btn").addEventListener("click", () => overlay.remove());
  const scopeSel = overlay.querySelector("#restore-scope");
  api(`/api/backups/${version.id}/contents`).then((c) => {
    (c.volumes || []).forEach((vol) => scopeSel.appendChild(h(`<option value="volume:${escAttr(vol)}">Nur Volume: ${escHtml(vol)}</option>`)));
    (c.binds || []).forEach((b) => scopeSel.appendChild(h(`<option value="bind:${escAttr(b.destination)}">Nur Bind-Mount: ${escHtml(b.destination)} (${escHtml(b.source || "")})</option>`)));
  }).catch(() => {});
  scopeSel.addEventListener("change", () => {
    const single = scopeSel.value !== "container";
    overlay.querySelector("#restore-mount-fields").style.display = single ? "block" : "none";
    overlay.querySelector("#restore-container-fields").style.display = single ? "none" : "block";
  });
  overlay.querySelector("#confirm-btn").addEventListener("click", async (e) => {
    if (scopeSel.value !== "container") {
      const [kind, ...rest] = scopeSel.value.split(":");
      const btn = e.currentTarget;
      btn.disabled = true; btn.textContent = "Starte …";
      try {
        await api(`/api/backups/${version.id}/restore-mount`, {
          method: "POST", body: JSON.stringify({
            kind, name: rest.join(":"),
            target: overlay.querySelector("#restore-mount-target").value.trim() || null,
            replace: overlay.querySelector("#restore-mount-replace").checked,
          }),
        });
        toast("Wiederherstellung gestartet");
        pollGlobalJobs();
        overlay.remove();
      } catch (err) { toast(err.message, "error"); btn.disabled = false; btn.textContent = "Wiederherstellen"; }
      return;
    }
    const newName = overlay.querySelector("#restore-name").value.trim();
    const renameVolumes = overlay.querySelector("#restore-rename-vols").checked;
    const volumeBaseDir = overlay.querySelector("#restore-vol-dir").value.trim();
    const start = overlay.querySelector("#restore-start").checked;
    const btn = e.currentTarget;
    btn.disabled = true; btn.textContent = "Starte …";
    try {
      await api(`/api/backups/${version.id}/restore`, {
        method: "POST", body: JSON.stringify({
          new_name: newName || null,
          rename_volumes: renameVolumes,
          volume_base_dir: volumeBaseDir || null,
          start,
          overwrite: !newName,
        }),
      });
      toast("Wiederherstellung gestartet");
      pollGlobalJobs();
      overlay.remove();
    } catch (e) { toast(e.message, "error"); btn.disabled = false; btn.textContent = "Wiederherstellen"; }
  });
  document.body.appendChild(overlay);
}

async function openLandscapeMembersModal(version) {
  const data = await api(`/api/backups/${version.id}/members`);
  const restorableCount = data.members.filter((m) => m.backup_id && m.status === "ok").length;
  const overlay = h(`
    <div class="modal-overlay">
      <div class="modal" style="max-width:560px">
        <h3>Gruppe wiederherstellen</h3>
        <p style="margin-bottom:4px; font-size:14px;">Stand: <strong>${fmtDateLong(version.created_at)}</strong></p>
        <p class="muted" style="margin-bottom:12px; font-size:12px;">${restorableCount} wiederherstellbare Container</p>

        <div id="members-list" style="margin-bottom:16px;"></div>

        <div class="field" style="margin-bottom:8px;">
          <label>Modus</label>
          <select id="restore-mode">
            <option value="replace">Überschreiben — bestehende Container ersetzen</option>
            <option value="parallel">Parallel — unter neuem Namen neben dem laufenden System</option>
          </select>
        </div>
        <div id="prefix-field" class="field" style="display:none; margin-bottom:8px;">
          <label>Namenspräfix (z.B. <code>staging_</code>)</label>
          <input type="text" id="restore-prefix" placeholder="staging_" />
          <p class="muted" style="margin-top:4px; font-size:12px;">Alle Container und Volumes werden mit diesem Präfix neu erstellt und laufen unabhängig vom Produktivsystem.</p>
        </div>
        <div class="field">
          <label><input type="checkbox" id="restore-start" checked style="width:auto; margin-right:6px;" />Container nach Wiederherstellung starten</label>
        </div>

        <div class="row-actions">
          <button class="btn" id="close-btn">Abbrechen</button>
          <button class="btn primary" id="restore-all-btn" ${restorableCount ? "" : "disabled"}>Alle ${restorableCount} wiederherstellen</button>
        </div>
      </div>
    </div>
  `);

  const list = overlay.querySelector("#members-list");
  data.members.forEach((m) => {
    const ok = m.backup_id && m.status === "ok";
    const statusBadge = m.status === "ok" ? '<span class="badge ok">ok</span>' : `<span class="badge failed">${m.status || "kein Backup"}</span>`;
    const row = h(`<div style="display:flex; justify-content:space-between; align-items:center; padding:6px 0; border-bottom:1px solid var(--border); gap:8px;">
      <span style="font-weight:500">${escHtml(m.container_name)}</span>
      <div style="display:flex; align-items:center; gap:8px;">
        ${m.backup_level ? levelBadge({ backup_level: m.backup_level }) : ""}
        ${statusBadge}
        ${ok ? '<button class="btn" style="padding:2px 10px; font-size:13px;">Einzeln</button>' : ''}
      </div>
    </div>`);
    const btn = row.querySelector("button");
    if (btn) btn.addEventListener("click", () => {
      overlay.remove();
      openRestoreModal({ id: m.backup_id, created_at: m.created_at || version.created_at, backup_level: m.backup_level });
    });
    list.appendChild(row);
  });

  overlay.querySelector("#restore-mode").addEventListener("change", (e) => {
    overlay.querySelector("#prefix-field").style.display = e.target.value === "parallel" ? "block" : "none";
  });

  overlay.querySelector("#restore-all-btn").addEventListener("click", async () => {
    const mode = overlay.querySelector("#restore-mode").value;
    const prefix = mode === "parallel" ? (overlay.querySelector("#restore-prefix").value.trim() || "restored_") : "";
    const start = overlay.querySelector("#restore-start").checked;
    const restorable = data.members.filter((m) => m.backup_id && m.status === "ok");

    const names = restorable.map((m) => prefix ? `${prefix}${m.container_name}` : m.container_name).join(", ");
    if (!confirm(`${restorable.length} Container wiederherstellen?\n\n${names}\n\nDies startet ${restorable.length} separate Wiederherstellungs-Jobs.`)) return;

    overlay.remove();
    let started = 0;
    for (const m of restorable) {
      try {
        const newName = prefix ? `${prefix}${m.container_name}` : null;
        await api(`/api/backups/${m.backup_id}/restore`, {
          method: "POST",
          body: JSON.stringify({ new_name: newName, start, overwrite: mode === "replace" }),
        });
        started++;
      } catch (e) { toast(`${m.container_name}: ${e.message}`, "error"); }
    }
    if (started) toast(`${started} Wiederherstellungs-Jobs gestartet`);
    pollGlobalJobs();
  });

  overlay.querySelector("#close-btn").addEventListener("click", () => overlay.remove());
  document.body.appendChild(overlay);
}

// ---------- Schedules ----------
const WEEKDAY_LABELS = ["So", "Mo", "Di", "Mi", "Do", "Fr", "Sa"];

function describeCron(cron) {
  const parts = (cron || "").trim().split(/\s+/);
  if (parts.length !== 5) return cron;
  const [minute, hour, dayOfMonth, , dayOfWeek] = parts;
  const hourlyMatch = /^\*\/(\d+)$/.exec(hour);
  if (hourlyMatch && dayOfMonth === "*" && dayOfWeek === "*") {
    return `Alle ${hourlyMatch[1]} Stunden`;
  }
  const time = `${hour.padStart(2, "0")}:${minute.padStart(2, "0")} Uhr`;
  if (dayOfMonth !== "*") return `Monatlich am ${dayOfMonth}. um ${time}`;
  if (dayOfWeek !== "*") {
    const days = dayOfWeek.split(",").map((d) => WEEKDAY_LABELS[parseInt(d, 10)] || d).join(", ");
    return `Wöchentlich (${days}) um ${time}`;
  }
  return `Täglich um ${time}`;
}

async function schedulesPage() {
  const [data, targetsData] = await Promise.all([api("/api/schedules"), api("/api/settings/storage-targets")]);
  const targetById = Object.fromEntries(targetsData.targets.map((t) => [t.id, t.name]));
  const wrap = h(`<div>
    <div class="page-header"><h2>Zeitpläne</h2>
      <div class="actions"><button class="btn primary" id="new-schedule-btn">Neuer Zeitplan</button></div>
    </div>
    <div class="card" style="padding:0">
      <table>
        <thead><tr><th>Name</th><th>Quelle</th><th>Zeitplan</th><th>Aufbewahrung</th><th>Speicherziele</th><th>Letzter Lauf</th><th>Status</th><th></th></tr></thead>
        <tbody id="sched-tbody"></tbody>
      </table>
    </div>
  </div>`);
  const tbody = wrap.querySelector("#sched-tbody");
  if (!data.schedules.length) tbody.appendChild(h(`<tr><td colspan="8"><div class="empty-state">Keine Zeitpläne konfiguriert</div></td></tr>`));
  data.schedules.forEach((s) => {
    const targetNames = (s.storage_target_ids || []).map((id) => targetById[id] || `#${id}`);
    const row = h(`<tr>
      <td>${s.name}</td>
      <td>${s.target_type === "container" ? "Container: " + s.target_ref
        : s.name_contains ? `Name enthält: ${s.name_contains}`
        : s.project_filter ? `Projekt: ${s.project_filter}` : "Gesamte Landschaft"}</td>
      <td>${describeCron(s.cron_expression)}</td>
      <td>${describeRetention(s)}
          ${s.backup_mode === "incremental" ? `<div><span class="badge running" title="Inkrementell, Synthetic Full nach ${s.synthetic_full_every} Inkrementen">Inkrementell${s.synthetic_full_every ? ` · SF/${s.synthetic_full_every}` : ""}</span></div>` : ""}</td>
      <td>${targetNames.length ? targetNames.join(", ") : '<span class="muted">nur lokal</span>'}</td>
      <td>${fmtDate(s.last_run_at)}</td>
      <td>${s.last_status ? `<span class="badge ${s.last_status === "ok" ? "ok" : "failed"}">${s.last_status}</span>` : '<span class="badge neutral">nie ausgeführt</span>'}
          ${s.enabled ? "" : '<span class="badge neutral">deaktiviert</span>'}</td>
      <td style="display:flex; gap:8px;">
        <button class="btn edit-btn">Bearbeiten</button>
        <button class="btn run-btn">Jetzt ausführen</button>
        <button class="btn danger del-btn">Löschen</button>
      </td>
    </tr>`);
    row.querySelector(".edit-btn").addEventListener("click", () => openScheduleModal(s));
    row.querySelector(".run-btn").addEventListener("click", async () => {
      try { await api(`/api/schedules/${s.id}/run-now`, { method: "POST" }); toast("Zeitplan gestartet"); }
      catch (e) { toast(e.message, "error"); }
    });
    row.querySelector(".del-btn").addEventListener("click", async () => {
      if (!confirm(`Zeitplan "${s.name}" löschen?`)) return;
      await api(`/api/schedules/${s.id}`, { method: "DELETE" });
      navigate("schedules");
    });
    tbody.appendChild(row);
  });
  wrap.querySelector("#new-schedule-btn").addEventListener("click", () => openScheduleModal(null));
  return wrap;
}

function parseCronToFrequencyFields(cron) {
  const parts = (cron || "").trim().split(/\s+/);
  const fallback = { freq: "daily", hour: 3, minute: 0, weekdays: ["1"], monthday: "1", hourInterval: 6 };
  if (parts.length !== 5) return fallback;
  const [minuteStr, hourStr, dayOfMonth, , dayOfWeek] = parts;
  const hourlyMatch = /^\*\/(\d+)$/.exec(hourStr);
  if (hourlyMatch && dayOfMonth === "*" && dayOfWeek === "*") {
    return { ...fallback, freq: "hourly", hourInterval: parseInt(hourlyMatch[1], 10) };
  }
  const hour = parseInt(hourStr, 10) || 0;
  const minute = parseInt(minuteStr, 10) || 0;
  if (dayOfMonth !== "*") return { ...fallback, freq: "monthly", hour, minute, monthday: dayOfMonth };
  if (dayOfWeek !== "*") return { ...fallback, freq: "weekly", hour, minute, weekdays: dayOfWeek.split(",") };
  return { ...fallback, freq: "daily", hour, minute };
}

async function openScheduleModal(existing) {
  let containers = [];
  let projects = {};
  let storageTargets = [];
  try {
    const data = await api("/api/containers");
    containers = data.containers;
    projects = data.projects;
  } catch (e) {}
  try { storageTargets = (await api("/api/settings/storage-targets")).targets; } catch (e) {}

  const targetsHtml = storageTargets.length
    ? storageTargets.map((t) => `
        <label style="display:flex; align-items:center; gap:8px; padding:6px 0;">
          <input type="checkbox" class="s-storage-target" value="${t.id}" style="width:auto;" ${t.enabled ? "" : "disabled"} />
          ${t.name} <span class="muted" style="font-size:.78rem">(${t.type})</span>
          ${t.enabled ? "" : '<span class="badge neutral">deaktiviert</span>'}
        </label>`).join("")
    : `<p class="muted" style="font-size:.85rem">Noch keine Speicherziele konfiguriert. Unter <strong>Einstellungen</strong> anlegen (SMB, S3, Google Drive/OneDrive via rclone, ...).</p>`;

  // Only these target types can receive a live byte-stream; Google Drive/OneDrive
  // need a known size/seekable content up front, so they're not offered here.
  const STREAMABLE_TYPES = STREAMABLE_TARGET_TYPES;
  const streamableTargets = storageTargets.filter((t) => STREAMABLE_TYPES.includes(t.type) && t.enabled);
  const streamTargetOptionsHtml = streamableTargets.map((t) =>
    `<option value="${t.id}">${t.name} (${t.type})</option>`).join("");

  const cronFields = parseCronToFrequencyFields(existing ? existing.cron_expression : null);
  const timeValue = `${String(cronFields.hour).padStart(2, "0")}:${String(cronFields.minute).padStart(2, "0")}`;

  const overlay = h(`
    <div class="modal-overlay">
      <div class="modal">
        <h3>${existing ? "Zeitplan bearbeiten" : "Neuer Zeitplan"}</h3>
        <div class="field"><label>Name</label><input type="text" id="s-name" value="${existing ? existing.name : ""}" /></div>
        <div class="field"><label>Sicherungsquelle (was wird gesichert)</label>
          <select id="s-target-type">
            <option value="landscape">Gesamte Docker-Landschaft</option>
            <option value="container">Einzelner Container</option>
          </select>
        </div>
        <div class="field" id="s-container-field" style="display:none">
          <label>Container</label>
          <select id="s-target-ref">${containers.map((c) => `<option value="${c.name}">${c.name}</option>`).join("")}</select>
        </div>
        <div class="field" id="s-project-field">
          <label>Was sichern?</label>
          <select id="s-project-filter">
            <option value="">Alle Container (gesamte Landschaft)</option>
            ${Object.keys(projects).sort().map((p) => `<option value="${p}">Nur Projekt „${p}" (${projects[p].length} Container, z. B. Immich/Nextcloud-Stack)</option>`).join("")}
          </select>
          <div class="muted" style="font-size:.75rem; margin-top:6px;">
            Setups ohne Docker-Compose-Projekt (z. B. Nextcloud AIO) tauchen hier nicht auf.
            Stattdessen unten einen Namensbestandteil eintragen, den alle zugehörigen Container gemeinsam haben.
          </div>
          <label style="margin-top:8px; display:block;">Oder: Name enthält (überschreibt die Auswahl oben)</label>
          <input type="text" id="s-name-contains" placeholder="z. B. nextcloud-aio" />
          <label style="margin-top:8px; display:block;">Container ausschließen (kommagetrennt)</label>
          <input type="text" id="s-exclude-names" placeholder="z. B. borgbackup,watchtower" />
          <div class="muted" style="font-size:.75rem; margin-top:4px;">Container deren Name einen dieser Begriffe enthält werden übersprungen.</div>
        </div>
        <div class="field"><label>Wie oft?</label>
          <select id="s-freq">
            <option value="hourly">Alle X Stunden</option>
            <option value="daily">Täglich</option>
            <option value="weekly">Wöchentlich</option>
            <option value="monthly">Monatlich</option>
          </select>
        </div>
        <div class="field" id="s-hourly-field" style="display:none">
          <label>Alle wie viele Stunden?</label>
          <input type="number" id="s-hour-interval" value="${cronFields.hourInterval}" min="1" max="23" />
        </div>
        <div class="field" id="s-time-field"><label>Uhrzeit</label><input type="time" id="s-time" value="${timeValue}" /></div>
        <div class="field" id="s-weekdays-field" style="display:none">
          <label>An welchen Tagen?</label>
          <div style="display:flex; gap:10px; flex-wrap:wrap;">
            ${[["Mo", 1], ["Di", 2], ["Mi", 3], ["Do", 4], ["Fr", 5], ["Sa", 6], ["So", 0]].map(([label, cronDow]) => `
              <label style="display:flex; align-items:center; gap:4px;">
                <input type="checkbox" class="s-weekday" value="${cronDow}" style="width:auto;" ${cronFields.weekdays.includes(String(cronDow)) ? "checked" : ""} /> ${label}
              </label>`).join("")}
          </div>
        </div>
        <div class="field" id="s-monthday-field" style="display:none">
          <label>An welchem Tag im Monat?</label>
          <select id="s-monthday">
            ${Array.from({ length: 28 }, (_, i) => i + 1).map((d) => `<option value="${d}" ${String(d) === cronFields.monthday ? "selected" : ""}>${d}.</option>`).join("")}
          </select>
        </div>
        <div class="field">
          <label>Backup-Art</label>
          <select id="s-backup-mode">
            <option value="full">Jedes Mal Vollbackup</option>
            <option value="incremental">Inkrementell mit Synthetic Full (empfohlen)</option>
          </select>
          <div class="muted" style="font-size:.75rem; margin-top:4px;">
            Inkrementell: einmal ein Vollbackup, danach werden nur geänderte, neue und gelöschte Dateien gesichert.
            Regelmäßig fasst die App die Kette direkt im Backup-Speicher zu einem neuen Vollbackup zusammen
            (Synthetic Full) - der Container wird dafür nicht erneut gesichert. Jeder Zeitpunkt bleibt wiederherstellbar.
          </div>
        </div>
        <div id="s-chain-fields">
          <div class="field"><label>Synthetic Full nach so vielen Inkrementen (0 = nie)</label>
            <input type="text" id="s-synth-every" value="${existing && existing.synthetic_full_every != null ? existing.synthetic_full_every : 7}" /></div>
          <div class="field">
            <label>Nach einem Synthetic Full: zusammengeführte Inkremente …</label>
            <select id="s-keep-merged">
              <option value="keep">behalten (für ältere Zeitpunkte, Aufbewahrung entscheidet)</option>
              <option value="delete">sofort löschen (spart Platz, ältere Zwischenstände entfallen; nicht bei Gruppen)</option>
            </select>
          </div>
          <div class="muted" style="font-size:.75rem; margin:-6px 0 12px;">
            Die Aufbewahrung löscht nie eine Sicherung, die ein behaltener Stand noch braucht - eine Kette
            verschwindet erst, wenn keiner ihrer Zeitpunkte mehr behalten wird.
          </div>
        </div>
        <div class="section-title" style="margin:14px 0 6px;">Aufbewahrung</div>
        <div class="field"><label>Anzahl Versionen behalten (0 = unbegrenzt)</label><input type="text" id="s-ret-count" value="${existing ? existing.retention_count : 7}" /></div>
        <div class="field" id="s-ret-chains-field"><label>Oder: Anzahl Ketten behalten (0 = aus; ersetzt die Versionen)</label>
          <input type="text" id="s-ret-chains" value="${existing ? (existing.retention_chains || 0) : 0}" />
          <div class="muted" style="font-size:.75rem; margin-top:4px;">Eine Kette = Vollbackup (bzw. Synthetic Full) plus die Inkremente danach. Beispiel: Synthetic Full nach 7, 3 Ketten behalten = die letzten 3 × (1 Voll + 7 Inkremente). Ältere Ketten werden komplett gelöscht.</div></div>
        <div class="field"><label>Höchstalter in Tagen (0 = aus)</label><input type="text" id="s-ret-days" value="${existing ? existing.retention_days : 0}" /></div>
        <div class="field"><label>Zusätzlich langfristig behalten (je die neueste Sicherung, 0 = aus)</label>
          <div style="display:flex; gap:8px; flex-wrap:wrap;">
            <label style="display:flex; align-items:center; gap:6px; font-weight:normal;">Tage <input type="text" id="s-keep-daily" style="width:70px" value="${existing ? (existing.keep_daily || 0) : 0}" /></label>
            <label style="display:flex; align-items:center; gap:6px; font-weight:normal;">Wochen <input type="text" id="s-keep-weekly" style="width:70px" value="${existing ? (existing.keep_weekly || 0) : 0}" /></label>
            <label style="display:flex; align-items:center; gap:6px; font-weight:normal;">Monate <input type="text" id="s-keep-monthly" style="width:70px" value="${existing ? (existing.keep_monthly || 0) : 0}" /></label>
          </div>
          <div class="muted" style="font-size:.75rem; margin-top:4px;">Generationenprinzip: z. B. 7 Tage, 4 Wochen, 12 Monate = je eine Sicherung der letzten 7 Tage, der letzten 4 Wochen und der letzten 12 Monate - auch über das Höchstalter hinaus. Was eine behaltene Sicherung zur Wiederherstellung braucht, bleibt immer erhalten.</div></div>
        <div class="field">
          <label>Speicherziele für diesen Zeitplan (wohin zusätzlich hochgeladen wird)</label>
          <div id="s-storage-targets">${targetsHtml}</div>
        </div>
        <div class="field">
          <label>Volumes direkt streamen, ohne lokal zu speichern (optional)</label>
          <select id="s-stream-target">
            <option value="">Nein - lokal speichern (Standard)</option>
            ${streamTargetOptionsHtml}
          </select>
          <div class="muted" style="font-size:.75rem; margin-top:4px;">
            Für große Volumes (z. B. Immich), wenn lokal nicht genug Speicherplatz frei ist: die
            Volume-Daten gehen direkt an das gewählte Ziel, ohne je auf der lokalen Platte zu landen.
            <strong>Wichtig:</strong> dabei wird die AES-256-Verschlüsselung dieser App umgangen (die
            greift nur bei lokal geschriebenen Dateien) - nur nutzen, wenn du dem Zielsystem selbst
            vertraust (z. B. eigenes NAS im LAN). Nicht mit Google Drive oder OneDrive möglich.
          </div>
        </div>
        <div class="field">
          <label style="display:flex; align-items:center; gap:8px;">
            <input type="checkbox" id="s-stop-containers" style="width:auto;" />
            Container(n) vor dem Backup stoppen, danach wieder starten
          </label>
          <div class="muted" style="font-size:.75rem; margin-top:4px;">
            Für ein anwendungskonsistentes statt nur crash-konsistentes Backup (z. B. bei
            Datenbanken). Bedeutet eine kurze Downtime während jedes Laufs dieses Zeitplans.
            Standardmäßig aus, damit bestehende Zeitpläne sich nicht ändern.
          </div>
        </div>
        <div class="row-actions">
          <button class="btn" id="cancel-btn">Abbrechen</button>
          <button class="btn primary" id="save-btn">${existing ? "Speichern" : "Erstellen"}</button>
        </div>
      </div>
    </div>
  `);
  overlay.querySelector("#s-freq").value = cronFields.freq;
  if (existing) {
    overlay.querySelector("#s-target-type").value = existing.target_type;
    if (existing.target_type === "container") overlay.querySelector("#s-target-ref").value = existing.target_ref || "";
    overlay.querySelector("#s-project-filter").value = existing.project_filter || "";
    overlay.querySelector("#s-name-contains").value = existing.name_contains || "";
    overlay.querySelector("#s-exclude-names").value = existing.exclude_names || "";
    (existing.storage_target_ids || []).forEach((id) => {
      const cb = overlay.querySelector(`.s-storage-target[value="${id}"]`);
      if (cb) cb.checked = true;
    });
    if (existing.stream_volumes_target_id) {
      overlay.querySelector("#s-stream-target").value = String(existing.stream_volumes_target_id);
    }
    overlay.querySelector("#s-stop-containers").checked = !!existing.stop_containers;
    overlay.querySelector("#s-backup-mode").value = existing.backup_mode || "full";
    overlay.querySelector("#s-keep-merged").value = existing.keep_merged_incrementals === false ? "delete" : "keep";
  }
  const modeSel = overlay.querySelector("#s-backup-mode");
  const syncChainFields = () => { overlay.querySelector("#s-chain-fields").style.display = modeSel.value === "incremental" ? "block" : "none"; };
  modeSel.addEventListener("change", syncChainFields);
  syncChainFields();
  overlay.querySelector("#s-target-type").addEventListener("change", (e) => {
    overlay.querySelector("#s-container-field").style.display = e.target.value === "container" ? "block" : "none";
    overlay.querySelector("#s-project-field").style.display = e.target.value === "landscape" ? "block" : "none";
  });
  overlay.querySelector("#s-target-type").dispatchEvent(new Event("change"));
  function updateFrequencyFields() {
    const freq = overlay.querySelector("#s-freq").value;
    overlay.querySelector("#s-hourly-field").style.display = freq === "hourly" ? "block" : "none";
    overlay.querySelector("#s-time-field").style.display = freq === "hourly" ? "none" : "block";
    overlay.querySelector("#s-weekdays-field").style.display = freq === "weekly" ? "block" : "none";
    overlay.querySelector("#s-monthday-field").style.display = freq === "monthly" ? "block" : "none";
  }
  overlay.querySelector("#s-freq").addEventListener("change", updateFrequencyFields);
  updateFrequencyFields();

  function buildCronExpression() {
    const freq = overlay.querySelector("#s-freq").value;
    if (freq === "hourly") {
      const interval = Math.min(23, Math.max(1, parseInt(overlay.querySelector("#s-hour-interval").value || "6", 10)));
      return `0 */${interval} * * *`;
    }
    const [hour, minute] = overlay.querySelector("#s-time").value.split(":").map((n) => parseInt(n, 10));
    if (freq === "weekly") {
      const days = Array.from(overlay.querySelectorAll(".s-weekday:checked")).map((el) => el.value);
      return `${minute} ${hour} * * ${days.length ? days.join(",") : "0"}`;
    }
    if (freq === "monthly") {
      const day = overlay.querySelector("#s-monthday").value;
      return `${minute} ${hour} ${day} * *`;
    }
    return `${minute} ${hour} * * *`;
  }

  overlay.querySelector("#cancel-btn").addEventListener("click", () => overlay.remove());
  overlay.querySelector("#save-btn").addEventListener("click", async () => {
    const storageTargetIds = Array.from(overlay.querySelectorAll(".s-storage-target:checked")).map((el) => parseInt(el.value, 10));
    const payload = {
      name: overlay.querySelector("#s-name").value.trim() || "Backup",
      target_type: overlay.querySelector("#s-target-type").value,
      target_ref: overlay.querySelector("#s-target-ref").value || null,
      project_filter: overlay.querySelector("#s-name-contains").value.trim()
        ? null : (overlay.querySelector("#s-project-filter").value || null),
      name_contains: overlay.querySelector("#s-name-contains").value.trim() || null,
      cron_expression: buildCronExpression(),
      retention_count: parseInt(overlay.querySelector("#s-ret-count").value || "0", 10),
      retention_days: parseInt(overlay.querySelector("#s-ret-days").value || "0", 10),
      retention_chains: parseInt(overlay.querySelector("#s-ret-chains").value || "0", 10),
      keep_daily: parseInt(overlay.querySelector("#s-keep-daily").value || "0", 10),
      keep_weekly: parseInt(overlay.querySelector("#s-keep-weekly").value || "0", 10),
      keep_monthly: parseInt(overlay.querySelector("#s-keep-monthly").value || "0", 10),
      storage_target_ids: storageTargetIds,
      stream_volumes_target_id: overlay.querySelector("#s-stream-target").value
        ? parseInt(overlay.querySelector("#s-stream-target").value, 10) : null,
      exclude_names: overlay.querySelector("#s-exclude-names").value.trim() || null,
      stop_containers: overlay.querySelector("#s-stop-containers").checked,
      backup_mode: overlay.querySelector("#s-backup-mode").value,
      synthetic_full_every: parseInt(overlay.querySelector("#s-synth-every").value || "0", 10),
      keep_merged_incrementals: overlay.querySelector("#s-keep-merged").value !== "delete",
      enabled: existing ? existing.enabled : true,
    };
    try {
      if (existing) {
        await api(`/api/schedules/${existing.id}`, { method: "PUT", body: JSON.stringify(payload) });
      } else {
        await api("/api/schedules", { method: "POST", body: JSON.stringify(payload) });
      }
      overlay.remove();
      navigate("schedules");
    } catch (e) { toast(e.message, "error"); }
  });
  document.body.appendChild(overlay);
}

// ---------- Logs ----------
const LOG_CATEGORY_LABEL = {
  backup:    "Backup",
  restore:   "Restore",
  schedule:  "Zeitplan",
  scheduler: "Zeitplan",
  cleanup:   "Bereinigung",
  restic:    "Restic",
  space:     "Speicher",
  database:  "Datenbank",
};

const LOG_CATEGORY_COLOR = {
  backup:    "#3b82f6",
  restore:   "#8b5cf6",
  schedule:  "#0ea5e9",
  scheduler: "#0ea5e9",
  cleanup:   "#f59e0b",
  restic:    "#10b981",
  space:     "#6366f1",
  database:  "#64748b",
};

function logRetentionLabel(st) {
  const parts = [];
  if (st.retention_days > 0) parts.push(`${st.retention_days} Tage`);
  if (st.max_entries > 0) parts.push(`max. ${Number(st.max_entries).toLocaleString("de-DE")} Einträge`);
  return parts.length ? parts.join(", ") : "unbegrenzt";
}

function logCategoryBadge(cat) {
  const label = LOG_CATEGORY_LABEL[cat] || cat;
  const color = LOG_CATEGORY_COLOR[cat] || "var(--accent)";
  return `<span style="display:inline-block;padding:2px 8px;border-radius:99px;font-size:.72rem;font-weight:600;background:${color}22;color:${color};border:1px solid ${color}44">${label}</span>`;
}

function logLevelBadge(level) {
  if (level === "error")   return `<span style="color:#ef4444;font-weight:700;font-size:.8rem;">● Fehler</span>`;
  if (level === "warning") return `<span style="color:#f59e0b;font-weight:700;font-size:.8rem;">● Warnung</span>`;
  return `<span style="color:var(--muted);font-size:.8rem;">● Info</span>`;
}

async function logsPage() {
  const [data, settings] = await Promise.all([
    api("/api/logs?limit=2000").catch((e) => { toast(e.message, "error"); return { entries: [], total: 0 }; }),
    api("/api/logs/settings").catch(() => ({ retention_days: 90, max_entries: 50000, db_size_bytes: null })),
  ]);

  const catsPresent = [...new Set(data.entries.map((e) => e.category))].sort();
  let activeCategory = "all";
  let activeLevel = "all";
  let liveMode = false;
  let liveTimer = null;
  let maxId = data.entries.reduce((m, e) => Math.max(m, e.id), 0);

  const wrap = h(`<div>
    <div class="page-header">
      <h2>Logs</h2>
      <div class="actions">
        <span class="muted" style="font-size:.82rem;" id="log-count">${data.total} Einträge gesamt</span>
        ${settings.db_size_bytes != null ? `<span class="muted" style="font-size:.82rem;" title="Größe der Datenbankdatei auf der Festplatte">Datenbank: ${fmtBytes(settings.db_size_bytes)}</span>` : ""}
        <button class="btn" id="live-btn" title="Neue Einträge alle 3 s automatisch laden">▶ Live</button>
        <button class="btn" id="log-settings-btn" style="font-size:.82rem;">Aufbewahrung: ${logRetentionLabel(settings)}</button>
        <button class="btn danger" id="log-purge-btn" style="font-size:.82rem;" title="Alte Einträge löschen und die Datenbankdatei verkleinern">Jetzt bereinigen</button>
      </div>
    </div>

    <div style="display:flex;flex-wrap:wrap;gap:8px;margin-bottom:12px;align-items:center;">
      <span class="muted" style="font-size:.8rem;margin-right:4px;">Kategorie:</span>
      <button class="log-filter-cat btn active-filter" data-cat="all">Alle</button>
      ${catsPresent.map((c) => `<button class="log-filter-cat btn" data-cat="${c}">${LOG_CATEGORY_LABEL[c] || c}</button>`).join("")}
      <span class="muted" style="font-size:.8rem;margin-left:12px;margin-right:4px;">Level:</span>
      <button class="log-filter-lvl btn active-filter" data-lvl="all">Alle</button>
      <button class="log-filter-lvl btn" data-lvl="warning" style="color:#f59e0b;">Warnungen</button>
      <button class="log-filter-lvl btn" data-lvl="error" style="color:#ef4444;">Fehler</button>
    </div>

    <div class="card" style="padding:0;overflow-x:auto;">
      <table style="table-layout:fixed;width:100%;">
        <colgroup>
          <col style="width:155px">
          <col style="width:115px">
          <col style="width:90px">
          <col>
        </colgroup>
        <thead><tr>
          <th>Zeitpunkt</th>
          <th>Kategorie</th>
          <th>Level</th>
          <th>Meldung</th>
        </tr></thead>
        <tbody id="logs-tbody"></tbody>
      </table>
    </div>
    <div id="log-empty" class="empty-state" style="display:none;">Keine Einträge für diesen Filter</div>
  </div>`);

  const tbody = wrap.querySelector("#logs-tbody");
  const emptyEl = wrap.querySelector("#log-empty");
  const countEl = wrap.querySelector("#log-count");
  const liveBtn = wrap.querySelector("#live-btn");
  const catBar  = wrap.querySelector(".log-filter-cat[data-cat='all']").parentElement;

  function makeRow(entry) {
    const levelStyle = entry.level === "error"
      ? "background:rgba(239,68,68,.06);"
      : entry.level === "warning" ? "background:rgba(245,158,11,.06);" : "";
    return h(`<tr style="${levelStyle}">
      <td class="mono" style="white-space:nowrap;font-size:.78rem;">${fmtDate(entry.created_at)}</td>
      <td>${logCategoryBadge(entry.category)}</td>
      <td>${logLevelBadge(entry.level)}</td>
      <td style="word-break:break-word;font-size:.85rem;">${escHtml(entry.message)}</td>
    </tr>`);
  }

  function entryVisible(e) {
    if (activeCategory !== "all" && e.category !== activeCategory) return false;
    if (activeLevel === "warning" && !["warning", "error"].includes(e.level)) return false;
    if (activeLevel === "error"   && e.level !== "error") return false;
    return true;
  }

  function renderRows() {
    tbody.innerHTML = "";
    const filtered = data.entries.filter(entryVisible);
    emptyEl.style.display = filtered.length ? "none" : "";
    countEl.textContent = `${filtered.length} / ${data.entries.length} Einträge`;
    filtered.forEach((e) => tbody.appendChild(makeRow(e)));
  }

  function addCatFilterBtn(cat) {
    if (wrap.querySelector(`.log-filter-cat[data-cat="${cat}"]`)) return;
    const btn = h(`<button class="log-filter-cat btn" data-cat="${cat}">${LOG_CATEGORY_LABEL[cat] || cat}</button>`);
    btn.addEventListener("click", () => activateCat(cat, btn));
    // Insert before the level label (find first non-cat child after cat buttons)
    const levelSpan = catBar.querySelector(`span[style*="margin-left"]`);
    catBar.insertBefore(btn, levelSpan);
  }

  function activateCat(cat, btn) {
    wrap.querySelectorAll(".log-filter-cat").forEach((b) => b.classList.remove("active-filter"));
    btn.classList.add("active-filter");
    activeCategory = cat;
    renderRows();
  }

  // Live polling — only fetches new entries (since_id), prepends to table
  async function pollOnce() {
    if (!liveMode || !tbody.isConnected) { stopLive(); return; }
    try {
      const fresh = await api(`/api/logs?since_id=${maxId}&limit=200`);
      if (fresh.entries.length) {
        maxId = fresh.entries.reduce((m, e) => Math.max(m, e.id), maxId);
        data.entries.unshift(...fresh.entries);
        fresh.entries.forEach((e) => {
          if (!catsPresent.includes(e.category)) { catsPresent.push(e.category); addCatFilterBtn(e.category); }
          if (entryVisible(e)) tbody.insertBefore(makeRow(e), tbody.firstChild);
        });
        countEl.textContent = `${data.entries.filter(entryVisible).length} / ${data.entries.length} Einträge`;
        emptyEl.style.display = data.entries.filter(entryVisible).length ? "none" : "";
      }
    } catch (_) { /* ignore poll errors */ }
    if (liveMode && tbody.isConnected) liveTimer = setTimeout(pollOnce, 3000);
  }

  function startLive() {
    liveMode = true;
    liveBtn.textContent = "⏹ Live läuft";
    liveBtn.classList.add("active-filter");
    pollOnce();
  }

  function stopLive() {
    liveMode = false;
    if (liveTimer) { clearTimeout(liveTimer); liveTimer = null; }
    liveBtn.textContent = "▶ Live";
    liveBtn.classList.remove("active-filter");
  }

  liveBtn.addEventListener("click", () => liveMode ? stopLive() : startLive());

  renderRows();

  wrap.querySelectorAll(".log-filter-cat").forEach((btn) => {
    btn.addEventListener("click", () => activateCat(btn.dataset.cat, btn));
  });

  wrap.querySelectorAll(".log-filter-lvl").forEach((btn) => {
    btn.addEventListener("click", () => {
      wrap.querySelectorAll(".log-filter-lvl").forEach((b) => b.classList.remove("active-filter"));
      btn.classList.add("active-filter");
      activeLevel = btn.dataset.lvl;
      renderRows();
    });
  });

  wrap.querySelector("#log-settings-btn").addEventListener("click", () => {
    const overlay = h(`
      <div class="modal-overlay">
        <div class="modal">
          <h3>Log-Aufbewahrung</h3>
          <div class="field"><label>Einträge löschen nach (Tage, 0 = nie)</label>
            <input type="number" min="0" id="log-ret-days" value="${settings.retention_days}" /></div>
          <div class="field"><label>Höchstens so viele Einträge behalten (0 = unbegrenzt)</label>
            <input type="number" min="0" step="1000" id="log-max-entries" value="${settings.max_entries}" />
            <div class="muted" style="font-size:.75rem; margin-top:4px;">
              Ältere Einträge werden jede Nacht um 03:30 gelöscht, danach wird die Datenbank verkleinert.
            </div></div>
          <div class="row-actions">
            <button class="btn" id="log-cancel-btn">Abbrechen</button>
            <button class="btn primary" id="log-save-btn">Speichern</button>
          </div>
        </div>
      </div>`);
    overlay.querySelector("#log-cancel-btn").addEventListener("click", () => overlay.remove());
    overlay.querySelector("#log-save-btn").addEventListener("click", async () => {
      const days = parseInt(overlay.querySelector("#log-ret-days").value, 10);
      const maxEntries = parseInt(overlay.querySelector("#log-max-entries").value, 10);
      if (isNaN(days) || days < 0 || isNaN(maxEntries) || maxEntries < 0) { toast("Ungültige Eingabe", "error"); return; }
      try {
        const res = await api("/api/logs/settings", { method: "PUT", body: JSON.stringify({ retention_days: days, max_entries: maxEntries }) });
        overlay.remove();
        toast(`Aufbewahrung: ${logRetentionLabel(res)}`);
        navigate("logs");
      } catch (e) { toast(e.message, "error"); }
    });
    document.body.appendChild(overlay);
  });

  wrap.querySelector("#log-purge-btn").addEventListener("click", async () => {
    if (!confirm(`Einträge außerhalb der Aufbewahrung (${logRetentionLabel(settings)}) löschen und die Datenbank verkleinern?`)) return;
    const res = await api("/api/logs/purge", { method: "POST" });
    toast(`${res.deleted} Einträge gelöscht, Datenbank ${fmtBytes(res.size_before)} → ${fmtBytes(res.size_after)}`);
    navigate("logs");
  });

  return wrap;
}

// ---------- Settings ----------
async function settingsPage() {
  const [overview, targetsData] = await Promise.all([
    api("/api/settings/overview"), api("/api/settings/storage-targets"),
  ]);
  const wrap = h(`<div>
    <div class="page-header">
      <h2>Einstellungen</h2>
      <span class="muted" style="font-size:13px;">Version ${overview.app_version}</span>
    </div>

    <div class="section-title">Software-Update</div>
    <div class="card" id="update-card">
      <span class="muted" style="font-size:.88rem;">Wird geprüft …</span>
    </div>

    <div class="section-title">Konfiguration sichern &amp; wiederherstellen</div>
    <div class="card" style="display:flex; flex-wrap:wrap; gap:12px; align-items:center;">
      <div style="flex:1; min-width:200px;">
        <div style="font-size:.88rem; margin-bottom:4px;">Exportiert Zeitpläne, Speicherziele und Benutzer als JSON-Datei.</div>
        <div class="muted" style="font-size:.78rem;">Backup-Daten selbst sind nicht enthalten — nur die Programmeinstellungen.</div>
      </div>
      <div style="display:flex; gap:8px; flex-wrap:wrap;">
        <button class="btn primary" id="config-export-btn">↓ Einstellungen exportieren</button>
        <label class="btn" style="cursor:pointer;">
          ↑ Einstellungen importieren
          <input type="file" id="config-import-file" accept=".json" style="display:none">
        </label>
      </div>
    </div>

    <div class="section-title">Sitzung &amp; Sicherheit</div>
    <div class="card">
      <p style="margin:0 0 4px">Sitzungs-Timeout: <strong>${overview.session_max_age_hours} Stunden</strong>
        <span class="muted">(Umgebungsvariable <span class="mono">DBM_SESSION_MAX_AGE</span> in Sekunden)</span></p>
      <p class="muted" style="margin:0; font-size:12px;">Nach Ablauf der Sitzung wird automatisch abgemeldet.
        Standard: 168 Stunden (7 Tage). Für erhöhte Sicherheit z. B. auf 3600 (1 Stunde) setzen.</p>
    </div>

    <div class="section-title">Serverzeit</div>
    <div class="card">
      <span class="mono" id="server-clock" style="font-size:1.1rem"></span>
      <span class="muted">(Zeitzone: <span class="mono">${overview.timezone}</span> — maßgeblich für Zeitpläne)</span>
      ${overview.timezone_error
        ? `<div style="font-size:.8rem; margin-top:6px; color: var(--warn);">⚠️ ${overview.timezone_error}</div>`
        : overview.timezone === "UTC" ? `<div class="muted" style="font-size:.8rem; margin-top:6px;">
        Läuft ein Zeitplan nicht zur erwarteten Uhrzeit: die Standard-Zeitzone ist UTC. Setze die
        Umgebungsvariable <span class="mono">DBM_TZ</span> auf deine Zeitzone (z. B. <span class="mono">Europe/Berlin</span>)
        und starte den Container neu.</div>` : ""}
    </div>

    <div class="section-title">Speicherort</div>
    <div class="card mono">${overview.backups_dir}</div>

    <div class="section-title">Verschlüsselung</div>
    <div class="card">
      ${overview.encryption_error
        ? `<span class="badge failed">⚠️ Ungültiger Schlüssel</span> <span class="muted"><span class="mono">DBM_ENCRYPTION_KEY</span> ${overview.encryption_error}
           Erzeuge einen echten Schlüssel mit <span class="mono">openssl rand -base64 32</span> (nicht abtippen, sondern das Kommando ausführen und die Ausgabe kopieren) und starte den Container neu.</span>`
        : overview.encryption_enabled
        ? `<span class="badge ok">🔒 Aktiv</span> <span class="muted">Backups werden mit AES-256 verschlüsselt abgelegt (Schlüssel aus <span class="mono">DBM_ENCRYPTION_KEY</span>).</span>`
        : `<span class="badge failed">⚠️ Inaktiv</span> <span class="muted">Backups werden unverschlüsselt gespeichert. Setze die Umgebungsvariable
           <span class="mono">DBM_ENCRYPTION_KEY</span> (z. B. <span class="mono">openssl rand -base64 32</span>) und starte den Container neu.
           Wichtig: Schlüssel sicher aufbewahren – ohne ihn sind bestehende Backups nicht wiederherstellbar.</span>`}
    </div>

    <div class="section-title">Passwort ändern</div>
    <div class="card">
      <div class="grid cols-3">
        <div class="field"><label>Aktuelles Passwort</label><input type="password" id="cur-pass" /></div>
        <div class="field"><label>Neues Passwort</label><input type="password" id="new-pass" /></div>
        <div class="field" style="display:flex; align-items:flex-end;"><button class="btn primary" id="change-pass-btn">Ändern</button></div>
      </div>
    </div>

    <div id="user-mgmt-section" style="display:none">
      <div class="section-title">Benutzerverwaltung</div>
      <div class="card" style="padding:0; margin-bottom:8px;">
        <table>
          <thead><tr><th>Benutzername</th><th>Rolle</th><th>Erstellt</th><th>Status</th><th></th></tr></thead>
          <tbody id="users-tbody"></tbody>
        </table>
      </div>
      <div class="toolbar"><button class="btn primary" id="new-user-btn">Neuen Benutzer anlegen</button></div>
    </div>

    <div id="netpulse-section" style="display:none">
      <div class="section-title">NetPulse-Überwachung (optional)</div>
      <div class="card" id="netpulse-card"><span class="muted">Lade …</span></div>
    </div>

    <div class="section-title">Externe Speicherziele (SMB / NFS / S3 / Google Drive / OneDrive / ...)</div>
    <p class="muted" style="margin-top:-4px">Nach jedem Backup wird zusätzlich auf alle aktivierten Ziele hochgeladen/repliziert.</p>
    <div class="toolbar"><button class="btn primary" id="new-target-btn">Neues Ziel</button></div>
    <div class="card" style="padding:0">
      <table>
        <thead><tr><th>Name</th><th>Typ</th><th>Status</th><th>Letzter Sync</th><th></th></tr></thead>
        <tbody id="targets-tbody"></tbody>
      </table>
    </div>

    <div class="section-title">Über</div>
    <div class="card about-card">
      ${brandLogo(64)}
      <div class="about-text">
        <div style="font-weight:600;">Docker Backup Manager <span class="muted" style="font-weight:400;">v${escHtml(overview.app_version || "")}</span></div>
        <div class="muted" style="font-size:.85rem; margin-top:2px;">Entwickelt von Thomas Busche · <a href="${BUSCHEHOME_URL}" target="_blank" rel="noopener">BuscheHome</a></div>
        <div style="font-size:.85rem; margin-top:6px;"><a href="https://github.com/Sirbuschi2003/docker-backup-manager" target="_blank" rel="noopener">Quellcode auf GitHub</a></div>
        <div class="muted" style="font-size:.74rem; margin-top:8px;">Quellcode unter GPL-3.0. „BuscheHome“ und das BuscheHome-Logo sind Marken des Autors und nicht Teil dieser Lizenz.</div>
      </div>
    </div>
  </div>`);

  // Live-ticking server clock: compute the offset between server and browser time once,
  // then keep displaying server-time-equivalent using the browser's own clock (no repeated polling).
  const serverTimeOffsetMs = new Date(overview.server_time).getTime() - Date.now();
  const clockEl = wrap.querySelector("#server-clock");
  function tickClock() {
    const now = new Date(Date.now() + serverTimeOffsetMs);
    clockEl.textContent = now.toLocaleString("de-DE", { dateStyle: "medium", timeStyle: "medium" });
  }
  tickClock();
  settingsClockTimer = setInterval(tickClock, 1000);

  // ── Update check (non-blocking) ──────────────────────────────────────────
  const updateCard = wrap.querySelector("#update-card");

  function showReconnecting(version) {
    updateCard.innerHTML = `
      <div style="display:flex; align-items:center; gap:12px;">
        <span class="badge running" style="font-size:.82rem; padding:4px 10px; animation: pulse 1s infinite;">↻ Update wird eingespielt …</span>
        <span class="muted" style="font-size:.88rem;">Container startet neu – Seite lädt automatisch neu …</span>
      </div>`;
    // Poll until server is back up, then reload
    const poll = setInterval(async () => {
      try {
        await fetch("/api/settings/overview", { credentials: "same-origin" });
        clearInterval(poll);
        window.location.reload();
      } catch (_) { /* still restarting */ }
    }, 2000);
  }

  api("/api/settings/update-check").then((upd) => {
    if (upd.error) {
      updateCard.innerHTML = `<span class="muted" style="font-size:.88rem;">Update-Prüfung fehlgeschlagen: ${escHtml(upd.error)}</span>`;
      return;
    }
    const repoUrl = `https://github.com/${upd.github_repo}`;
    if (upd.update_available) {
      updateCard.innerHTML = `
        <div style="display:flex; align-items:center; gap:12px; flex-wrap:wrap;">
          <span class="badge running" style="font-size:.82rem; padding:4px 10px;">▲ Update verfügbar</span>
          <span>Version <strong>${escHtml(upd.latest_version)}</strong> ist verfügbar
            <span class="muted">(aktuell: ${escHtml(upd.current_version)})</span></span>
          <a href="${repoUrl}/releases/tag/${encodeURIComponent(upd.tag || upd.latest_version)}" target="_blank" class="btn" style="font-size:.8rem; padding:5px 10px;">Release-Notes</a>
          <button class="btn primary" id="do-update-btn" style="padding:5px 14px;">Jetzt installieren</button>
        </div>
        <div class="muted" style="margin-top:8px; font-size:.8rem;">Der Container lädt das Update von GitHub herunter und startet automatisch neu (~10–20 s).</div>`;
      updateCard.querySelector("#do-update-btn").addEventListener("click", async (e) => {
        const btn = e.currentTarget;
        btn.disabled = true;
        btn.textContent = "Wird geladen …";
        try {
          await api("/api/settings/apply-update", { method: "POST" });
          showReconnecting(upd.latest_version);
        } catch (err) {
          toast(err.message, "error");
          btn.disabled = false;
          btn.textContent = "Jetzt installieren";
        }
      });
    } else {
      updateCard.innerHTML = `
        <div style="display:flex; align-items:center; gap:10px;">
          <span class="badge ok" style="font-size:.82rem; padding:4px 10px;">✓ Aktuell</span>
          <span class="muted" style="font-size:.88rem;">Version ${escHtml(upd.current_version)} ist die neueste
            — <a href="${repoUrl}/releases" target="_blank">GitHub Releases</a></span>
        </div>`;
    }
  }).catch(() => {
    updateCard.innerHTML = `<span class="muted" style="font-size:.88rem;">Update-Prüfung nicht möglich (kein Internetzugang?).</span>`;
  });

  wrap.querySelector("#config-export-btn").addEventListener("click", async () => {
    try {
      const resp = await fetch("/api/settings/export", { credentials: "same-origin" });
      if (!resp.ok) { const e = await resp.json(); throw new Error(e.detail || "Export fehlgeschlagen"); }
      const cd = resp.headers.get("Content-Disposition") || "";
      const fnMatch = cd.match(/filename="([^"]+)"/);
      const filename = fnMatch ? fnMatch[1] : "dbm-config.json";
      const blob = await resp.blob();
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url; a.download = filename; a.click();
      URL.revokeObjectURL(url);
    } catch (e) { toast(e.message, "error"); }
  });

  wrap.querySelector("#config-import-file").addEventListener("change", async (evt) => {
    const file = evt.target.files[0];
    if (!file) return;
    evt.target.value = "";
    let data;
    try { data = JSON.parse(await file.text()); }
    catch { toast("Ungültige JSON-Datei", "error"); return; }
    const overwrite = confirm("Bereits vorhandene Einträge (gleicher Name) überschreiben?\n\nOK = überschreiben, Abbrechen = überspringen");
    try {
      const result = await api("/api/settings/import", { method: "POST", body: JSON.stringify({ data, overwrite }) });
      toast(`Import abgeschlossen: ${result.targets} Ziele, ${result.schedules} Zeitpläne, ${result.users} Nutzer importiert (${result.skipped} übersprungen)`);
    } catch (e) { toast(e.message, "error"); }
  });

  wrap.querySelector("#change-pass-btn").addEventListener("click", async () => {
    const current_password = wrap.querySelector("#cur-pass").value;
    const new_password = wrap.querySelector("#new-pass").value;
    try {
      await api("/api/auth/change-password", { method: "POST", body: JSON.stringify({ current_password, new_password }) });
      toast("Passwort geändert");
      wrap.querySelector("#cur-pass").value = ""; wrap.querySelector("#new-pass").value = "";
    } catch (e) { toast(e.message, "error"); }
  });

  // User management (admin only)
  if (state.user && state.user.is_admin) {
    wrap.querySelector("#user-mgmt-section").style.display = "";
    async function refreshUsers() {
      const data = await api("/api/auth/users");
      const tbody = wrap.querySelector("#users-tbody");
      tbody.innerHTML = "";
      data.users.forEach((u) => {
        const isSelf = u.username === state.user.username;
        const row = h(`<tr>
          <td><strong>${escHtml(u.username)}</strong>${isSelf ? ' <span class="muted">(ich)</span>' : ""}</td>
          <td>${u.is_admin ? '<span class="badge ok">Admin</span>' : '<span class="badge neutral">Nutzer</span>'}</td>
          <td class="muted">${fmtDate(u.created_at)}</td>
          <td>${u.locked ? '<span class="badge failed">Gesperrt</span>' : '<span class="badge ok">Aktiv</span>'}</td>
          <td style="display:flex; gap:6px;">
            ${u.locked ? `<button class="btn" data-unlock="${u.id}">Entsperren</button>` : ""}
            ${!isSelf ? `<button class="btn danger" data-del="${u.id}">Löschen</button>` : ""}
          </td>
        </tr>`);
        const unlockBtn = row.querySelector("[data-unlock]");
        if (unlockBtn) unlockBtn.addEventListener("click", async () => {
          try { await api(`/api/auth/users/${u.id}/unlock`, { method: "POST" }); toast("Entsperrt"); refreshUsers(); }
          catch (e) { toast(e.message, "error"); }
        });
        const delBtn = row.querySelector("[data-del]");
        if (delBtn) delBtn.addEventListener("click", async () => {
          if (!confirm(`Benutzer "${u.username}" wirklich löschen?`)) return;
          try { await api(`/api/auth/users/${u.id}`, { method: "DELETE" }); toast("Benutzer gelöscht"); refreshUsers(); }
          catch (e) { toast(e.message, "error"); }
        });
        tbody.appendChild(row);
      });
    }
    refreshUsers();
    wrap.querySelector("#new-user-btn").addEventListener("click", () => {
      const overlay = h(`
        <div class="modal-overlay">
          <div class="modal">
            <h3>Neuen Benutzer anlegen</h3>
            <div class="field"><label>Benutzername</label><input type="text" id="nu-name" /></div>
            <div class="field"><label>Passwort (mind. 8 Zeichen)</label><input type="password" id="nu-pass" /></div>
            <div class="field">
              <label><input type="checkbox" id="nu-admin" style="width:auto; margin-right:6px;" />Administrator-Rechte</label>
            </div>
            <div class="row-actions">
              <button class="btn" id="nu-cancel">Abbrechen</button>
              <button class="btn primary" id="nu-save">Anlegen</button>
            </div>
          </div>
        </div>`);
      overlay.querySelector("#nu-cancel").addEventListener("click", () => overlay.remove());
      overlay.querySelector("#nu-save").addEventListener("click", async () => {
        const username = overlay.querySelector("#nu-name").value.trim();
        const password = overlay.querySelector("#nu-pass").value;
        const is_admin = overlay.querySelector("#nu-admin").checked;
        try {
          await api("/api/auth/users", { method: "POST", body: JSON.stringify({ username, password, is_admin }) });
          toast(`Benutzer "${username}" angelegt`);
          overlay.remove();
          refreshUsers();
        } catch (e) { toast(e.message, "error"); }
      });
      document.body.appendChild(overlay);
    });
  }

  const tbody = wrap.querySelector("#targets-tbody");
  const typeLabels = {
    local_path: "SMB/NFS-Pfad (lokal gemountet)",
    smb: "SMB/CIFS (Benutzername/Passwort)",
    s3: "S3-kompatibel",
    rclone: "rclone (eigene rclone.conf)",
    google_drive: "Google Drive",
    onedrive: "OneDrive",
    sftp: "SFTP / SSH",
    webdav: "WebDAV",
    ftp: "FTP / FTPS",
    azure_blob: "Azure Blob Storage",
    dropbox: "Dropbox",
    rclone_cloud: "Weitere Cloud (pCloud, Box, Mega, ...)",
  };
  if (!targetsData.targets.length) tbody.appendChild(h(`<tr><td colspan="5"><div class="empty-state">Keine externen Ziele konfiguriert</div></td></tr>`));
  targetsData.targets.forEach((t) => {
    const lay = t.layout || {};
    let layoutBadge = "";
    let layoutButtons = "";
    if (lay.move_error) {
      layoutBadge = ` <span class="badge failed" title="${escHtml(lay.move_error)}">Aufräumen unterbrochen</span>`;
      layoutButtons = '<button class="btn layout-btn" data-to="2">Aufräumen fortsetzen</button>'
        + '<button class="btn layout-btn" data-to="1">Alte Ablage wiederherstellen</button>';
    } else if (lay.moving) {
      layoutBadge = ' <span class="badge neutral">Ablage wird aufgeräumt …</span>';
    } else if (lay.layout === 2) {
      layoutBadge = ' <span class="badge ok" title="Ordner Container/ und Gruppen/ plus LIESMICH.txt auf dem Ziel">Ablage aufgeräumt</span>';
    } else if (lay.can_move) {
      layoutButtons = '<button class="btn layout-btn" data-to="2" title="Ordnet die Sicherungen auf dem Ziel in Container/ und Gruppen/ - nur Umbenennen, nichts wird neu hochgeladen">Ablage aufräumen</button>';
    }
    const row = h(`<tr>
      <td>${t.name}${t.enabled ? "" : ' <span class="badge neutral">deaktiviert</span>'}${layoutBadge}</td>
      <td>${typeLabels[t.type] || t.type}</td>
      <td>${t.last_sync_status ? `<span class="badge ${t.last_sync_status === "ok" ? "ok" : "failed"}">${t.last_sync_status}</span>` : '<span class="badge neutral">noch nicht synchronisiert</span>'}</td>
      <td>${fmtDate(t.last_sync_at)}</td>
      <td style="display:flex; gap:8px;">
        <button class="btn edit-btn">Bearbeiten</button>
        <button class="btn test-btn">Testen</button>
        ${STREAMABLE_TARGET_TYPES.includes(t.type) ? '<button class="btn import-btn">Katalog importieren</button>' : ""}
        ${layoutButtons}
        <button class="btn danger del-btn">Löschen</button>
      </td>
    </tr>`);
    row.querySelector(".edit-btn").addEventListener("click", () => openStorageTargetModal(t));
    row.querySelector(".test-btn").addEventListener("click", async () => {
      try { await api(`/api/settings/storage-targets/${t.id}/test`, { method: "POST" }); toast("Verbindung erfolgreich"); }
      catch (e) { toast(e.message, "error"); }
    });
    const importBtn = row.querySelector(".import-btn");
    if (importBtn) importBtn.addEventListener("click", async () => {
      if (!confirm(`Speicherziel "${t.name}" nach vorhandenen Backups durchsuchen und in den Katalog übernehmen?`)) return;
      importBtn.disabled = true;
      importBtn.textContent = "Durchsuche...";
      try {
        const res = await api(`/api/settings/storage-targets/${t.id}/import-catalog`, { method: "POST" });
        toast(`${res.found} Backup(s) gefunden, ${res.imported} neu übernommen, ${res.skipped} bereits bekannt`);
        if (res.imported > 0 && state.route === "backups") navigate("backups");
      } catch (e) { toast(e.message, "error"); }
      importBtn.disabled = false;
      importBtn.textContent = "Katalog importieren";
    });
    row.querySelectorAll(".layout-btn").forEach((btn) => btn.addEventListener("click", async () => {
      const to = Number(btn.dataset.to);
      const question = to === 2
        ? `Ablage auf "${t.name}" aufräumen?\n\nDie Ordner der Sicherungen werden in "Container/" und "Gruppen/" verschoben, dazu kommt eine LIESMICH.txt. `
          + "Es werden nur Ordner umbenannt, keine Daten kopiert oder neu hochgeladen. "
          + "Andere Ordner auf dem Ziel bleiben, wo sie sind.\n\n"
          + "Bei einem Abbruch wird alles zurückgestellt, nach einem Neustart läuft es weiter. Währenddessen warten neue Sicherungen."
        : `Alte Ablage auf "${t.name}" wiederherstellen?\n\nDie Ordner werden wieder direkt in den Zielordner verschoben.`;
      if (!confirm(question)) return;
      btn.disabled = true;
      try {
        await api(`/api/settings/storage-targets/${t.id}/layout`, { method: "POST", body: JSON.stringify({ to }) });
        toast(to === 2 ? "Ablage wird aufgeräumt" : "Alte Ablage wird wiederhergestellt");
        navigate("settings");
      } catch (e) { toast(e.message, "error"); btn.disabled = false; }
    }));
    row.querySelector(".del-btn").addEventListener("click", async () => {
      if (!confirm(`Speicherziel "${t.name}" löschen?`)) return;
      await api(`/api/settings/storage-targets/${t.id}`, { method: "DELETE" });
      navigate("settings");
    });
    tbody.appendChild(row);
  });
  wrap.querySelector("#new-target-btn").addEventListener("click", () => openStorageTargetModal());
  if (state.user && state.user.is_admin) {
    wrap.querySelector("#netpulse-section").style.display = "";
    renderNetPulseCard(wrap.querySelector("#netpulse-card"));
  }
  return wrap;
}

// ---------- NetPulse-Kopplung ----------
async function renderNetPulseCard(card) {
  let cfg;
  try { cfg = await api("/api/netpulse"); } catch (e) { card.innerHTML = `<span class="muted">${escHtml(e.message)}</span>`; return; }
  const st = cfg.status || {};
  card.innerHTML = `
    <p style="margin:0 0 10px; font-size:.88rem;">Verbindet den Backup Manager mit <b>NetPulse</b>: Solange Container für ein Backup oder eine
      Wiederherstellung gestoppt sind, pausiert NetPulse die Überwachung der zugehörigen Dienste – <b>keine Fehlalarme, keine Ausfälle im Verlauf</b>.
      Nach dem Neustart überwacht NetPulse nach einer kurzen Nachlaufzeit wieder. Außerdem meldet der Backup Manager jedes Backup-Ergebnis an NetPulse
      (dort gibt es Alarme für „Backup fehlgeschlagen“ und „Backup überfällig“). Den Schlüssel erzeugst du in NetPulse unter
      <i>Verwaltung → Verbundene Programme → Programm verbinden</i>.</p>
    <label style="display:flex; gap:8px; align-items:center; margin-bottom:12px;"><input type="checkbox" id="np-enabled" style="width:auto;" ${cfg.enabled ? "checked" : ""}/> Kopplung eingeschaltet</label>
    <div class="grid cols-3">
      <div class="field"><label>NetPulse-Adresse</label><input type="text" id="np-url" placeholder="z. B. http://10.10.10.15:18081" value="${escHtml(cfg.url || "")}" /></div>
      <div class="field"><label>Schlüssel (npi_…)</label><input type="password" id="np-token" autocomplete="off" placeholder="${cfg.token_set ? "gespeichert – leer lassen zum Behalten" : "aus NetPulse kopieren"}" /></div>
      <div class="field"><label>Nachlaufzeit nach dem Neustart (Sekunden)</label><input type="number" id="np-grace" min="0" max="1800" value="${cfg.grace_s}" /></div>
      <div class="field"><label>Pause endet spätestens nach (Minuten)</label><input type="number" id="np-max" min="10" max="720" value="${cfg.max_minutes}" /></div>
    </div>
    <div style="display:flex; flex-wrap:wrap; gap:18px; margin-bottom:12px; font-size:.88rem;">
      <label><input type="checkbox" id="np-pause" style="width:auto; margin-right:6px;" ${cfg.pause ? "checked" : ""}/>Überwachung während Backup/Restore pausieren</label>
      <label><input type="checkbox" id="np-report" style="width:auto; margin-right:6px;" ${cfg.report ? "checked" : ""}/>Backup-Ergebnisse melden</label>
      <label><input type="checkbox" id="np-verify" style="width:auto; margin-right:6px;" ${cfg.verify_tls ? "checked" : ""}/>Zertifikat prüfen (bei https mit eigenem Zertifikat ausschalten)</label>
    </div>
    <div class="toolbar" style="margin-bottom:6px;"><button class="btn primary" id="np-save">Speichern</button><button class="btn" id="np-test">Verbindung testen</button>
      <span class="muted" style="font-size:.8rem;">${st.last_error ? `<span class="badge failed">Fehler</span> ${escHtml(st.last_error)} (${fmtDate(st.last_error_at)})`
        : st.last_ok_at ? `<span class="badge ok">verbunden</span> zuletzt ${fmtDate(st.last_ok_at)}` : ""}</span></div>
    <div id="np-result"></div>`;
  const payload = () => ({
    enabled: card.querySelector("#np-enabled").checked,
    url: card.querySelector("#np-url").value.trim(),
    token: card.querySelector("#np-token").value.trim() || null,
    verify_tls: card.querySelector("#np-verify").checked,
    pause: card.querySelector("#np-pause").checked,
    report: card.querySelector("#np-report").checked,
    grace_s: Number(card.querySelector("#np-grace").value || 0),
    max_minutes: Number(card.querySelector("#np-max").value || 240),
  });
  card.querySelector("#np-save").addEventListener("click", async () => {
    try {
      await api("/api/netpulse", { method: "PUT", body: JSON.stringify(payload()) });
      toast("NetPulse-Einstellungen gespeichert");
      renderNetPulseCard(card);
    } catch (e) { toast(e.message, "error"); }
  });
  card.querySelector("#np-test").addEventListener("click", async () => {
    const out = card.querySelector("#np-result");
    out.innerHTML = '<span class="muted">Teste …</span>';
    try {
      const r = await api("/api/netpulse/test", { method: "POST", body: JSON.stringify(payload()) });
      const rows = r.subjects.map((s) => `<tr><td class="mono">${escHtml(s.name)}</td><td>${s.matches.length
        ? s.matches.map((m) => `<span class="badge neutral" title="${escHtml(m.why)}">${m.kind === "device" ? "Gerät" : "Dienst"}: ${escHtml(m.label)}</span>`).join(" ")
        : '<span class="muted">nichts zugeordnet</span>'}</td></tr>`).join("");
      out.innerHTML = `<p style="font-size:.88rem;"><span class="badge ok">✓ Verbunden</span> mit ${escHtml(r.hello.app)} ${escHtml(r.hello.version || "")} als „${escHtml(r.hello.integration)}“.
        So ordnet NetPulse deine Container zu (anpassen kannst du das in NetPulse unter <i>Verbundene Programme</i>):</p>
        <div style="max-height:320px; overflow:auto;"><table><thead><tr><th>Container</th><th>Wird während des Backups pausiert</th></tr></thead><tbody>${rows}</tbody></table></div>`;
    } catch (e) {
      out.innerHTML = `<span class="badge failed">Fehler</span> <span style="font-size:.88rem;">${escHtml(e.message)}</span>`;
    }
  });
}

async function openStorageTargetModal(existing) {
  const overlay = h(`
    <div class="modal-overlay">
      <div class="modal">
        <h3>${existing ? "Speicherziel bearbeiten" : "Neues Speicherziel"}</h3>
        <div class="field"><label>Name</label><input type="text" id="t-name" /></div>
        <div class="field"><label>Typ</label>
          <select id="t-type">
            <option value="smb">SMB/CIFS (Server + Benutzername/Passwort)</option>
            <option value="local_path">Bereits gemounteter Pfad (SMB/NFS am Host)</option>
            <option value="s3">S3-kompatibel (AWS, Backblaze B2, Wasabi, Hetzner, R2, MinIO, ...)</option>
            <option value="sftp">SFTP / SSH (Hetzner Storage Box, rsync.net, Linux-Server, NAS)</option>
            <option value="webdav">WebDAV (Nextcloud, ownCloud, HiDrive, MagentaCLOUD, ...)</option>
            <option value="ftp">FTP / FTPS (Fritz!Box, ältere NAS)</option>
            <option value="google_drive">Google Drive (Anmelden per Browser)</option>
            <option value="onedrive">OneDrive (Anmelden per Browser)</option>
            <option value="dropbox">Dropbox (Anmelden per Browser)</option>
            <option value="azure_blob">Azure Blob Storage</option>
            <option value="rclone_cloud">Weitere Cloud (pCloud, Box, Mega, Koofr, Storj, ...)</option>
            <option value="rclone">rclone-Remote aus eigener rclone.conf (Experten)</option>
          </select>
        </div>
        <div id="t-config-fields"></div>
        <div class="row-actions">
          <button class="btn" id="cancel-btn">Abbrechen</button>
          <button class="btn" id="test-btn">Verbindung testen</button>
          <button class="btn primary" id="save-btn">Speichern</button>
        </div>
      </div>
    </div>
  `);
  let oauthPending = null; // { provider, state } once a Google/OneDrive login popup succeeds
  let dropboxPending = null; // { pending_id, account } once the Dropbox code was exchanged
  const fieldsEl = overlay.querySelector("#t-config-fields");
  async function renderFields(type, cfg) {
    cfg = cfg || {};
    if (type === "smb") {
      fieldsEl.innerHTML = `
        <div class="field"><label>Server (IP oder Hostname)</label><input type="text" id="cfg-server" placeholder="192.168.1.50" value="${cfg.server || ""}" /></div>
        <div class="field"><label>Benutzername</label><input type="text" id="cfg-username" value="${cfg.username || ""}" /></div>
        <div class="field"><label>Passwort</label><input type="password" id="cfg-password" value="${cfg.password || ""}" /></div>
        <div class="field">
          <label>Freigabename (Share)</label>
          <div style="display:flex; gap:8px;">
            <input type="text" id="cfg-share" placeholder="backups" value="${cfg.share || ""}" style="flex:1" />
            <button type="button" class="btn" id="load-shares-btn">Freigaben anzeigen</button>
          </div>
          <div id="cfg-share-results" style="display:flex; flex-wrap:wrap; gap:6px; margin-top:6px;"></div>
          <div class="muted" style="font-size:.75rem; margin-top:4px;">Server, Benutzername und Passwort oben ausfüllen, dann auf "Freigaben anzeigen" klicken.</div>
        </div>
        <div class="field"><label>Unterordner (optional)</label><input type="text" id="cfg-base-path" placeholder="docker-backup-manager" value="${cfg.base_path || ""}" /></div>
        <div class="field"><label>Domain (optional)</label><input type="text" id="cfg-domain" value="${cfg.domain || ""}" /></div>
        <div class="field"><label>Port</label><input type="text" id="cfg-port" value="${cfg.port || "445"}" /></div>`;
      fieldsEl.querySelector("#load-shares-btn").addEventListener("click", async () => {
        const btn = fieldsEl.querySelector("#load-shares-btn");
        btn.disabled = true;
        btn.textContent = "Lade...";
        try {
          const res = await api("/api/settings/smb/shares", {
            method: "POST",
            body: JSON.stringify({
              server: fieldsEl.querySelector("#cfg-server").value.trim(),
              username: fieldsEl.querySelector("#cfg-username").value.trim(),
              password: fieldsEl.querySelector("#cfg-password").value,
              domain: fieldsEl.querySelector("#cfg-domain").value.trim(),
              port: fieldsEl.querySelector("#cfg-port").value.trim() || "445",
            }),
          });
          const results = fieldsEl.querySelector("#cfg-share-results");
          results.innerHTML = "";
          res.shares.forEach((s) => {
            const chip = h(`<button type="button" class="btn" style="padding:4px 10px; font-size:.85rem;">${s}</button>`);
            chip.addEventListener("click", () => { fieldsEl.querySelector("#cfg-share").value = s; });
            results.appendChild(chip);
          });
          if (res.shares.length) toast(`${res.shares.length} Freigabe(n) gefunden - anklicken zum Übernehmen`);
          else toast("Keine Freigaben gefunden", "error");
        } catch (e) {
          toast(e.message, "error");
        } finally {
          btn.disabled = false;
          btn.textContent = "Freigaben anzeigen";
        }
      });
    } else if (type === "local_path") {
      fieldsEl.innerHTML = `
        <div class="field"><label>Pfad im Container (z.B. gemountete SMB/NFS-Freigabe)</label>
          <input type="text" id="cfg-path" placeholder="/mnt/remote-backup" value="${cfg.path || ""}" /></div>`;
    } else if (type === "s3") {
      const presetOpts = Object.entries(S3_PRESETS).map(([k, p]) =>
        `<option value="${k}" ${(cfg.provider || "other") === k ? "selected" : ""}>${p.label}</option>`).join("");
      const sc = (cfg.storage_class || "STANDARD").toUpperCase();
      fieldsEl.innerHTML = `
        <div class="field"><label>Anbieter-Vorlage</label><select id="cfg-s3-provider">${presetOpts}</select>
          <div class="muted" id="cfg-s3-hint" style="font-size:.75rem; margin-top:4px;"></div></div>
        <div class="field"><label>Bucket</label><input type="text" id="cfg-bucket" value="${escAttr(cfg.bucket)}" /></div>
        <div class="field"><label>Endpoint-URL (leer = AWS S3)</label><input type="text" id="cfg-endpoint" placeholder="https://s3.eu-central-1.amazonaws.com" value="${escAttr(cfg.endpoint_url)}" /></div>
        <div class="field"><label>Region</label><input type="text" id="cfg-region" placeholder="eu-central-1" value="${escAttr(cfg.region)}" /></div>
        <div class="field"><label>Access Key</label><input type="text" id="cfg-access" value="${escAttr(cfg.access_key)}" /></div>
        <div class="field"><label>Secret Key</label><input type="password" id="cfg-secret" value="${escAttr(cfg.secret_key)}" /></div>
        <div class="field"><label>Präfix (optional)</label><input type="text" id="cfg-prefix" value="${escAttr(cfg.prefix)}" /></div>
        <div class="field"><label>Adressierung</label><select id="cfg-addressing">
          <option value="auto" ${!cfg.addressing_style || cfg.addressing_style === "auto" ? "selected" : ""}>Automatisch</option>
          <option value="path" ${cfg.addressing_style === "path" ? "selected" : ""}>Pfad-Stil (MinIO, Server per IP)</option>
          <option value="virtual" ${cfg.addressing_style === "virtual" ? "selected" : ""}>Virtual-Host-Stil</option></select></div>
        <div class="field"><label>Speicherklasse (nur AWS)</label><select id="cfg-storage-class">
          ${["STANDARD", "STANDARD_IA", "ONEZONE_IA", "INTELLIGENT_TIERING", "GLACIER_IR"].map((c) =>
            `<option value="${c}" ${sc === c ? "selected" : ""}>${c}</option>`).join("")}</select>
          <div class="muted" style="font-size:.75rem; margin-top:4px;">Andere Anbieter ignorieren das oder lehnen es ab - dort STANDARD lassen. Glacier Flexible/Deep Archive werden nicht angeboten, weil eine Wiederherstellung erst nach Stunden möglich wäre.</div></div>`;
      const providerSel = fieldsEl.querySelector("#cfg-s3-provider");
      const showHint = () => {
        const p = S3_PRESETS[providerSel.value] || {};
        fieldsEl.querySelector("#cfg-s3-hint").textContent = p.hint || "";
      };
      showHint();
      providerSel.addEventListener("change", () => {
        const p = S3_PRESETS[providerSel.value] || {};
        const ep = fieldsEl.querySelector("#cfg-endpoint");
        const rg = fieldsEl.querySelector("#cfg-region");
        ep.value = p.endpoint || "";
        ep.placeholder = p.endpointPlaceholder || "https://...";
        rg.value = p.region || "";
        rg.placeholder = p.regionPlaceholder || "";
        fieldsEl.querySelector("#cfg-addressing").value = p.addressing || "auto";
        if (providerSel.value !== "aws") fieldsEl.querySelector("#cfg-storage-class").value = "STANDARD";
        showHint();
      });
    } else if (type === "google_drive" || type === "onedrive") {
      const provider = type === "google_drive" ? "google" : "onedrive";
      const providerLabel = type === "google_drive" ? "Google Drive" : "OneDrive";
      const connected = cfg.connected || (oauthPending && oauthPending.provider === provider);

      // Load OAuth app config to know if credentials are already set
      let oauthApps = null;
      try { oauthApps = await api("/api/settings/oauth-apps"); } catch (_) {}
      const appCfg = oauthApps ? oauthApps[provider] : null;
      const credConfigured = appCfg && appCfg.configured;

      if (!credConfigured) {
        const isOneDrive = provider === "onedrive";
        const googleUrl = "https://console.cloud.google.com/apis/credentials/oauthclient";
        const redirectPlaceholder = appCfg && appCfg.redirect_uri
          ? escHtml(appCfg.redirect_uri)
          : (appCfg && appCfg.public_url
              ? escHtml(appCfg.public_url + `/api/settings/oauth/${provider}/callback`)
              : `<em>DBM_PUBLIC_URL muss in docker-compose.yml gesetzt sein, z.B. http://192.168.1.10:8420</em>`);

        if (isOneDrive) {
          // ── OneDrive: Device Code Flow (primary) + Azure wizard (fallback) ──
          fieldsEl.innerHTML = `
            <div class="oauth-wizard">
              <div id="device-flow-wrapper">
                <p style="margin:0 0 6px;font-weight:600">Mit Microsoft anmelden – kein Azure-Konto nötig</p>
                <div id="device-start-area">
                  <p class="muted" style="margin:0 0 10px;font-size:.88rem">Klicke auf den Button. Du bekommst dann einen Code und einen Link zu Microsoft. Gib den Code dort ein – fertig.</p>
                  <button type="button" class="btn primary" id="device-start-btn">Mit Microsoft anmelden</button>
                </div>
                <div id="device-code-panel" class="hidden">
                  <p style="margin:0 0 6px">1. Öffne diesen Link: <a id="device-verify-link" href="" target="_blank" rel="noopener" style="font-weight:600">microsoft.com/devicelogin</a></p>
                  <p style="margin:0 0 8px">2. Gib diesen Code ein:</p>
                  <div class="wizard-uri-box" style="margin-bottom:10px;">
                    <code id="device-user-code" style="font-size:1.5rem;letter-spacing:.15em;font-weight:700">----</code>
                    <button type="button" class="btn" id="device-copy-btn">📋</button>
                  </div>
                  <div id="device-status" class="muted" style="font-size:.88rem">⏳ Warte auf Anmeldung…</div>
                  <button type="button" class="btn" id="device-cancel-btn" style="margin-top:8px; font-size:.82rem">Abbrechen</button>
                </div>
              </div>

              <details style="margin-top:16px;border-top:1px solid var(--border);padding-top:12px;">
                <summary style="cursor:pointer;font-size:.82rem;color:var(--muted);list-style:none;display:flex;align-items:center;gap:6px;">
                  <span style="font-size:.7rem">▶</span> Eigene Azure-App verwenden (für Firmen / falls der Button oben nicht funktioniert)
                </summary>
                <div id="azure-wizard-inner" style="margin-top:14px;">
                  <div class="wizard-steps">
                    <div class="wizard-step active" data-step="1"><div class="step-num">1</div><div class="step-label">App registrieren</div></div>
                    <div class="wizard-step" data-step="2"><div class="step-num">2</div><div class="step-label">Redirect-URI</div></div>
                    <div class="wizard-step" data-step="3"><div class="step-num">3</div><div class="step-label">Zugangsdaten</div></div>
                    <div class="wizard-step" data-step="4"><div class="step-num">4</div><div class="step-label">Anmelden</div></div>
                  </div>
                  <div class="wizard-panel" data-panel="1">
                    <p>Du brauchst eine <strong>Azure App Registration</strong>.</p>
                    <div class="wizard-warning" style="margin-bottom:10px;">
                      ℹ️ <strong>Fehlermeldung „außerhalb eines Verzeichnisses"?</strong><br>
                      Dein Microsoft-Konto hat noch kein Azure-Verzeichnis. Einmalig <a href="https://azure.microsoft.com/free/" target="_blank" rel="noopener">kostenlos bei Azure registrieren</a> (nur zur Identitätsprüfung, keine Kosten).
                    </div>
                    <ol>
                      <li>Öffne das <a href="https://portal.azure.com/#view/Microsoft_AAD_RegisteredApps/CreateApplicationBlade" target="_blank" rel="noopener">Azure-Portal → App registrieren</a></li>
                      <li>Name: <code>Docker Backup Manager</code></li>
                      <li>Kontotypen: <strong>Konten in einem beliebigen Organisationsverzeichnis und persönliche Microsoft-Konten</strong></li>
                      <li>Redirect-URI: noch leer lassen</li>
                      <li>Klicke <strong>Registrieren</strong></li>
                    </ol>
                    <button type="button" class="btn primary az-next" data-next="2">Weiter →</button>
                  </div>
                  <div class="wizard-panel hidden" data-panel="2">
                    ${!appCfg || !appCfg.public_url_set ? `
                    <div class="wizard-warning" style="margin-bottom:12px;">
                      <strong>Zuerst: DBM-Adresse eintragen</strong>
                      <div style="display:flex;gap:8px;margin-top:8px;align-items:center;flex-wrap:wrap;">
                        <input type="text" id="wizard-public-url" placeholder="http://192.168.1.10:8420" style="flex:1;min-width:200px;" />
                        <button type="button" class="btn" id="wizard-save-url-btn">Speichern</button>
                      </div>
                      <div id="wizard-url-result" style="margin-top:4px;font-size:.82rem;"></div>
                    </div>` : ""}
                    <p>Trage diese <strong>Redirect-URI</strong> in Azure ein (Authentifizierung → Plattform hinzufügen → Web):</p>
                    <div class="wizard-uri-box">
                      <code id="wizard-redirect-uri">${redirectPlaceholder}</code>
                      <button type="button" class="btn wizard-copy-btn" title="Kopieren" ${!appCfg || !appCfg.redirect_uri ? "disabled" : ""}>📋</button>
                    </div>
                    <p style="font-size:.85rem;color:var(--muted);">Danach: Azure → Zertifikate &amp; Geheimnisse → Neuer geheimer Clientschlüssel → Wert kopieren.</p>
                    <div style="display:flex;gap:8px;">
                      <button type="button" class="btn az-back" data-back="1">← Zurück</button>
                      <button type="button" class="btn primary az-next" data-next="3">Weiter →</button>
                    </div>
                  </div>
                  <div class="wizard-panel hidden" data-panel="3">
                    <div class="field"><label>Anwendungs-ID (Client-ID)</label>
                      <input type="text" id="wizard-client-id" placeholder="xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx" autocomplete="off" /></div>
                    <div class="field"><label>Geheimer Clientschlüssel</label>
                      <input type="password" id="wizard-client-secret" autocomplete="off" /></div>
                    <div id="wizard-save-result"></div>
                    <div style="display:flex;gap:8px;">
                      <button type="button" class="btn az-back" data-back="2">← Zurück</button>
                      <button type="button" class="btn primary" id="wizard-save-btn">Speichern &amp; weiter →</button>
                    </div>
                  </div>
                  <div class="wizard-panel hidden" data-panel="4">
                    <p>✅ Zugangsdaten gespeichert.</p>
                    <button type="button" class="btn primary" id="oauth-connect-btn">Mit OneDrive anmelden</button>
                  </div>
                </div>
              </details>
            </div>
            <div class="field" style="margin-top:12px;"><label>Zielordner (optional, wird angelegt falls nötig)</label>
              <input type="text" id="cfg-folder-path" placeholder="docker-backups" value="${cfg.folder_path || ""}" /></div>`;

          // ── Device Code Flow logic ──
          let devicePollInterval = null;
          const stopPolling = () => { if (devicePollInterval) { clearInterval(devicePollInterval); devicePollInterval = null; } };

          fieldsEl.querySelector("#device-start-btn").addEventListener("click", async () => {
            const startArea = fieldsEl.querySelector("#device-start-area");
            const codePanel = fieldsEl.querySelector("#device-code-panel");
            const statusEl = fieldsEl.querySelector("#device-status");
            startArea.querySelector("#device-start-btn").disabled = true;
            startArea.querySelector("#device-start-btn").textContent = "Starte…";
            try {
              const res = await api("/api/settings/oauth/onedrive/device-start", { method: "POST", body: "{}" });
              startArea.classList.add("hidden");
              codePanel.classList.remove("hidden");
              fieldsEl.querySelector("#device-user-code").textContent = res.user_code;
              const link = fieldsEl.querySelector("#device-verify-link");
              link.href = res.verification_uri;
              link.textContent = res.verification_uri.replace("https://", "");

              devicePollInterval = setInterval(async () => {
                try {
                  const poll = await api(`/api/settings/oauth/onedrive/device-poll?key=${encodeURIComponent(res.key)}`);
                  if (poll.status === "ready") {
                    stopPolling();
                    oauthPending = { provider: "onedrive", state: poll.state };
                    statusEl.innerHTML = `<span style="color:#2d7a46;font-weight:600">✅ Angemeldet! Jetzt Speichern klicken.</span>`;
                    fieldsEl.querySelector("#device-cancel-btn").remove();
                  } else if (poll.status === "expired") {
                    stopPolling();
                    statusEl.innerHTML = `<span style="color:var(--danger)">Code abgelaufen. <button type="button" class="btn" id="retry-btn" style="font-size:.82rem;padding:2px 10px;">Erneut versuchen</button></span>`;
                    fieldsEl.querySelector("#retry-btn")?.addEventListener("click", () => { stopPolling(); codePanel.classList.add("hidden"); startArea.classList.remove("hidden"); startArea.querySelector("#device-start-btn").disabled = false; startArea.querySelector("#device-start-btn").textContent = "Mit Microsoft anmelden"; });
                  } else if (poll.status === "error") {
                    stopPolling();
                    statusEl.innerHTML = `<span style="color:var(--danger)">Fehler: ${escHtml(poll.detail || "unbekannt")}</span>`;
                  }
                } catch (_) {}
              }, (res.interval || 5) * 1000);

            } catch (e) {
              startArea.querySelector("#device-start-btn").disabled = false;
              startArea.querySelector("#device-start-btn").textContent = "Mit Microsoft anmelden";
              toast(`Fehler: ${e.message}`, "error");
            }
          });

          fieldsEl.querySelector("#device-copy-btn").addEventListener("click", () => {
            navigator.clipboard.writeText(fieldsEl.querySelector("#device-user-code").textContent).catch(() => {});
          });

          fieldsEl.querySelector("#device-cancel-btn").addEventListener("click", () => {
            stopPolling();
            fieldsEl.querySelector("#device-code-panel").classList.add("hidden");
            fieldsEl.querySelector("#device-start-area").classList.remove("hidden");
            fieldsEl.querySelector("#device-start-btn").disabled = false;
            fieldsEl.querySelector("#device-start-btn").textContent = "Mit Microsoft anmelden";
          });

          // ── Azure wizard logic (scoped to #azure-wizard-inner) ──
          const azEl = fieldsEl.querySelector("#azure-wizard-inner");
          const showPanel = (n) => {
            azEl.querySelectorAll(".wizard-panel").forEach((p) => p.classList.toggle("hidden", p.dataset.panel != n));
            azEl.querySelectorAll(".wizard-step").forEach((s) => {
              s.classList.toggle("active", s.dataset.step == n);
              s.classList.toggle("done", s.dataset.step < n);
            });
          };
          azEl.querySelectorAll(".az-next").forEach((btn) => btn.addEventListener("click", () => showPanel(btn.dataset.next)));
          azEl.querySelectorAll(".az-back").forEach((btn) => btn.addEventListener("click", () => showPanel(btn.dataset.back)));

          const copyBtn = azEl.querySelector(".wizard-copy-btn");
          if (copyBtn) copyBtn.addEventListener("click", () => {
            navigator.clipboard.writeText(azEl.querySelector("#wizard-redirect-uri").textContent).catch(() => {});
            copyBtn.textContent = "✓"; setTimeout(() => { copyBtn.textContent = "📋"; }, 1500);
          });

          const saveUrlBtn = azEl.querySelector("#wizard-save-url-btn");
          if (saveUrlBtn) saveUrlBtn.addEventListener("click", async () => {
            const urlInput = azEl.querySelector("#wizard-public-url");
            const urlResult = azEl.querySelector("#wizard-url-result");
            const url = urlInput.value.trim().replace(/\/$/, "");
            if (!url) { urlResult.innerHTML = '<span style="color:var(--danger)">Bitte eine Adresse eingeben.</span>'; return; }
            saveUrlBtn.disabled = true;
            try {
              await api("/api/settings/public-url", { method: "PUT", body: JSON.stringify({ url }) });
              const redirectUri = `${url}/api/settings/oauth/onedrive/callback`;
              azEl.querySelector("#wizard-redirect-uri").textContent = redirectUri;
              if (copyBtn) copyBtn.disabled = false;
              urlResult.innerHTML = '<span style="color:#2d7a46">✓ Gespeichert</span>';
            } catch (e) {
              urlResult.innerHTML = `<span style="color:var(--danger)">${escHtml(e.message)}</span>`;
            } finally { saveUrlBtn.disabled = false; }
          });

          azEl.querySelector("#wizard-save-btn").addEventListener("click", async () => {
            const btn = azEl.querySelector("#wizard-save-btn");
            const result = azEl.querySelector("#wizard-save-result");
            const clientId = azEl.querySelector("#wizard-client-id").value.trim();
            const clientSecret = azEl.querySelector("#wizard-client-secret").value.trim();
            if (!clientId || !clientSecret) { result.innerHTML = '<span class="badge failed">Client-ID und Secret müssen ausgefüllt sein.</span>'; return; }
            btn.disabled = true;
            result.innerHTML = '<span class="muted">Speichere …</span>';
            try {
              await api("/api/settings/oauth-apps/onedrive", { method: "PUT", body: JSON.stringify({ client_id: clientId, client_secret: clientSecret }) });
              showPanel(4);
            } catch (e) {
              result.innerHTML = `<span class="badge failed">${escHtml(e.message)}</span>`;
            } finally { btn.disabled = false; }
          });

        } else {
          // ── Google Drive: existing 4-step wizard (unchanged) ──
          fieldsEl.innerHTML = `
            <div class="oauth-wizard">
              <div class="wizard-steps">
                <div class="wizard-step active" data-step="1"><div class="step-num">1</div><div class="step-label">OAuth-Client anlegen</div></div>
                <div class="wizard-step" data-step="2"><div class="step-num">2</div><div class="step-label">Redirect-URI eintragen</div></div>
                <div class="wizard-step" data-step="3"><div class="step-num">3</div><div class="step-label">Client-ID &amp; Secret eingeben</div></div>
                <div class="wizard-step" data-step="4"><div class="step-num">4</div><div class="step-label">Anmelden</div></div>
              </div>
              <div class="wizard-panel" data-panel="1">
                <div class="wizard-warning" style="margin-bottom:10px;">
                  ⚠️ <strong>Google erlaubt keine privaten IP-Adressen</strong> (10.x, 192.168.x) als Redirect-URI.<br>
                  Als DBM-Adresse muss daher <strong>eine dieser Optionen</strong> funktionieren:<br>
                  <ul style="margin:6px 0 0; padding-left:18px;">
                    <li><code>http://localhost:8420</code> – nur wenn Browser und DBM auf <em>demselben</em> Rechner laufen</li>
                    <li>Ein lokaler Hostname, z.B. <code>http://dbm.home:8420</code> – eingetragen in lokaler DNS oder <code>/etc/hosts</code></li>
                    <li>Ein echter Domain-Name mit Reverse Proxy</li>
                  </ul>
                  <strong>Einfachste Alternative:</strong> Google Drive über <strong>rclone</strong> einbinden – kein eigenes OAuth nötig (Speicherziel-Typ „rclone").
                </div>
                <p>Du brauchst einen <strong>Google OAuth-Client</strong> in der Google Cloud Console.</p>
                <ol>
                  <li>Öffne die <a href="${googleUrl}" target="_blank" rel="noopener">Google Cloud Console → OAuth-Client-ID erstellen</a></li>
                  <li>Anwendungstyp: <strong>Webanwendung</strong></li>
                  <li>Gib einen beliebigen Namen ein, z.B. <code>Docker Backup Manager</code></li>
                  <li>Autorisierte Redirect-URIs: kommt im nächsten Schritt</li>
                </ol>
                <button type="button" class="btn primary wizard-next" data-next="2">Weiter →</button>
              </div>
              <div class="wizard-panel hidden" data-panel="2">
                ${!appCfg || !appCfg.public_url_set ? `
                <div class="wizard-warning" style="margin-bottom:12px;">
                  <strong>Zuerst: Deine DBM-Adresse eintragen</strong>
                  <div style="display:flex; gap:8px; margin-top:8px; align-items:center; flex-wrap:wrap;">
                    <input type="text" id="wizard-public-url" placeholder="http://192.168.1.10:8420" style="flex:1; min-width:200px;" />
                    <button type="button" class="btn" id="wizard-save-url-btn">Speichern</button>
                  </div>
                  <div id="wizard-url-result" style="margin-top:4px; font-size:.82rem;"></div>
                </div>` : ""}
                <p>Trage diese <strong>Redirect-URI</strong> in die Google Cloud Console ein:</p>
                <div class="wizard-uri-box">
                  <code id="wizard-redirect-uri">${redirectPlaceholder}</code>
                  <button type="button" class="btn wizard-copy-btn" title="Kopieren" ${!appCfg || !appCfg.redirect_uri ? "disabled" : ""}>📋</button>
                </div>
                <div style="display:flex; gap:8px;">
                  <button type="button" class="btn wizard-back" data-back="1">← Zurück</button>
                  <button type="button" class="btn primary wizard-next" data-next="3">Weiter →</button>
                </div>
              </div>
              <div class="wizard-panel hidden" data-panel="3">
                <p>Trage jetzt die Zugangsdaten aus Google Cloud ein:</p>
                <div class="field"><label>Client-ID</label>
                  <input type="text" id="wizard-client-id" placeholder="xxxxx.apps.googleusercontent.com" autocomplete="off" /></div>
                <div class="field"><label>Clientschlüssel</label>
                  <input type="password" id="wizard-client-secret" autocomplete="off" /></div>
                <div id="wizard-save-result"></div>
                <div style="display:flex; gap:8px;">
                  <button type="button" class="btn wizard-back" data-back="2">← Zurück</button>
                  <button type="button" class="btn primary" id="wizard-save-btn">Speichern &amp; weiter →</button>
                </div>
              </div>
              <div class="wizard-panel hidden" data-panel="4">
                <p>✅ Zugangsdaten gespeichert. Klicke jetzt auf <strong>Anmelden</strong>.</p>
                <button type="button" class="btn primary" id="oauth-connect-btn">Mit Google Drive anmelden</button>
              </div>
            </div>
            <div class="field" style="margin-top:12px;"><label>Zielordner (optional, wird angelegt falls nötig)</label>
              <input type="text" id="cfg-folder-path" placeholder="docker-backups" value="${cfg.folder_path || ""}" /></div>`;

          const showPanel = (n) => {
            fieldsEl.querySelectorAll(".wizard-panel").forEach((p) => p.classList.toggle("hidden", p.dataset.panel != n));
            fieldsEl.querySelectorAll(".wizard-step").forEach((s) => {
              s.classList.toggle("active", s.dataset.step == n);
              s.classList.toggle("done", s.dataset.step < n);
            });
          };
          fieldsEl.querySelectorAll(".wizard-next").forEach((btn) => btn.addEventListener("click", () => showPanel(btn.dataset.next)));
          fieldsEl.querySelectorAll(".wizard-back").forEach((btn) => btn.addEventListener("click", () => showPanel(btn.dataset.back)));

          const copyBtn = fieldsEl.querySelector(".wizard-copy-btn");
          if (copyBtn) copyBtn.addEventListener("click", () => {
            navigator.clipboard.writeText(fieldsEl.querySelector("#wizard-redirect-uri").textContent).catch(() => {});
            copyBtn.textContent = "✓"; setTimeout(() => { copyBtn.textContent = "📋"; }, 1500);
          });

          const saveUrlBtn = fieldsEl.querySelector("#wizard-save-url-btn");
          if (saveUrlBtn) saveUrlBtn.addEventListener("click", async () => {
            const urlInput = fieldsEl.querySelector("#wizard-public-url");
            const urlResult = fieldsEl.querySelector("#wizard-url-result");
            const url = urlInput.value.trim().replace(/\/$/, "");
            if (!url) { urlResult.innerHTML = '<span style="color:var(--danger)">Bitte eine Adresse eingeben.</span>'; return; }
            saveUrlBtn.disabled = true;
            try {
              await api("/api/settings/public-url", { method: "PUT", body: JSON.stringify({ url }) });
              const redirectUri = `${url}/api/settings/oauth/google/callback`;
              fieldsEl.querySelector("#wizard-redirect-uri").textContent = redirectUri;
              if (copyBtn) copyBtn.disabled = false;
              urlResult.innerHTML = '<span style="color:#2d7a46">✓ Gespeichert</span>';
              urlInput.closest(".wizard-warning").style.border = "1px solid #2d7a46";
            } catch (e) {
              urlResult.innerHTML = `<span style="color:var(--danger)">${escHtml(e.message)}</span>`;
            } finally { saveUrlBtn.disabled = false; }
          });

          fieldsEl.querySelector("#wizard-save-btn").addEventListener("click", async () => {
            const btn = fieldsEl.querySelector("#wizard-save-btn");
            const result = fieldsEl.querySelector("#wizard-save-result");
            const clientId = fieldsEl.querySelector("#wizard-client-id").value.trim();
            const clientSecret = fieldsEl.querySelector("#wizard-client-secret").value.trim();
            if (!clientId || !clientSecret) { result.innerHTML = '<span class="badge failed">Client-ID und Secret müssen ausgefüllt sein.</span>'; return; }
            btn.disabled = true;
            result.innerHTML = '<span class="muted">Speichere …</span>';
            try {
              await api("/api/settings/oauth-apps/google", { method: "PUT", body: JSON.stringify({ client_id: clientId, client_secret: clientSecret }) });
              showPanel(4);
            } catch (e) {
              result.innerHTML = `<span class="badge failed">${escHtml(e.message)}</span>`;
            } finally { btn.disabled = false; }
          });
        }
      } else {
        // ── Credentials already configured: show normal connect button ──
        fieldsEl.innerHTML = `
          <div class="field">
            <div id="oauth-status" class="muted" style="margin-bottom:8px;">
              ${connected
                ? `✅ Verbunden${cfg.account ? " als <strong>" + escHtml(cfg.account) + "</strong>" : ""}`
                : (appCfg.from_env
                    ? "App via Umgebungsvariablen konfiguriert."
                    : "App über den Assistenten konfiguriert.")}
            </div>
            <div style="display:flex; gap:8px; flex-wrap:wrap;">
              <button type="button" class="btn primary" id="oauth-connect-btn">${connected ? "Neu verbinden" : "Mit " + providerLabel + " anmelden"}</button>
              ${!appCfg.from_env ? `<button type="button" class="btn" id="oauth-reconfigure-btn">App-Zugangsdaten ändern</button>` : ""}
            </div>
          </div>
          <div class="field"><label>Zielordner (optional, wird angelegt falls nötig)</label>
            <input type="text" id="cfg-folder-path" placeholder="docker-backups" value="${cfg.folder_path || ""}" /></div>`;

        const reconfigBtn = fieldsEl.querySelector("#oauth-reconfigure-btn");
        if (reconfigBtn) reconfigBtn.addEventListener("click", () => {
          // Clear DB credentials and re-render wizard
          api(`/api/settings/oauth-apps/${provider}`, {
            method: "PUT", body: JSON.stringify({ client_id: "", client_secret: " " }),
          }).then(() => renderFields(type, cfg)).catch((e) => toast(e.message, "error"));
        });
      }

      const connectBtn = fieldsEl.querySelector("#oauth-connect-btn");
      if (connectBtn) connectBtn.addEventListener("click", () => {
        const popup = window.open(`/api/settings/oauth/${provider}/start`, "dbm-oauth", "width=520,height=650");
        const onMessage = (event) => {
          if (event.origin !== window.location.origin || !event.data || !event.data.dbmOAuth) return;
          window.removeEventListener("message", onMessage);
          if (!event.data.ok) { toast(`Anmeldung fehlgeschlagen: ${event.data.error}`, "error"); return; }
          oauthPending = { provider, state: event.data.state };
          toast("Erfolgreich verbunden – Speichern nicht vergessen");
          renderFields(type, cfg);
        };
        window.addEventListener("message", onMessage);
      });
    } else if (type === "sftp") {
      fieldsEl.innerHTML = `
        <p class="muted" style="font-size:.8rem; margin-top:0">Hetzner Storage Box: Host <code>uXXXXX.your-storagebox.de</code>, Port <b>23</b>. rsync.net und normale Linux-Server: Port 22.</p>
        <div class="field"><label>Host</label><input type="text" id="cfg-host" placeholder="u123456.your-storagebox.de" value="${escAttr(cfg.host)}" /></div>
        <div class="field"><label>Port</label><input type="text" id="cfg-port" value="${escAttr(cfg.port || "22")}" /></div>
        <div class="field"><label>Benutzername</label><input type="text" id="cfg-username" value="${escAttr(cfg.username)}" /></div>
        <div class="field"><label>Passwort (leer lassen bei Schlüssel-Anmeldung)</label><input type="password" id="cfg-password" value="${escAttr(cfg.password)}" /></div>
        <div class="field"><label>Privater SSH-Schlüssel (optional, statt Passwort)</label>
          <textarea id="cfg-private-key" rows="4" placeholder="-----BEGIN OPENSSH PRIVATE KEY-----" style="width:100%; font-family:monospace; font-size:.75rem">${escHtml(cfg.private_key || "")}</textarea></div>
        <div class="field"><label>Passphrase des Schlüssels (optional)</label><input type="password" id="cfg-key-passphrase" value="${escAttr(cfg.key_passphrase)}" />
          <div class="muted" style="font-size:.75rem; margin-top:4px;">rclone kann nur Schlüssel im alten PEM-Format entschlüsseln. Am einfachsten einen eigenen Schlüssel ohne Passphrase nur für Backups anlegen.</div></div>
        <div class="field"><label>Host-Key (empfohlen)</label><input type="text" id="cfg-host-key" placeholder="ssh-ed25519 AAAAC3Nza..." value="${escAttr(cfg.host_key)}" />
          <div class="muted" style="font-size:.75rem; margin-top:4px;">Schützt vor gefälschten Servern. Ausgabe von <code>ssh-keyscan -p PORT HOST</code> einfügen. Leer = jeder Server-Schlüssel wird akzeptiert.</div></div>
        <div class="field"><label>Zielordner</label><input type="text" id="cfg-path" placeholder="docker-backups" value="${escAttr(cfg.path)}" />
          <div class="muted" style="font-size:.75rem; margin-top:4px;">Ohne führenden Schrägstrich relativ zum Home-Verzeichnis.</div></div>`;
    } else if (type === "webdav") {
      const vendor = cfg.vendor || "nextcloud";
      fieldsEl.innerHTML = `
        <div class="field"><label>Anbieter</label><select id="cfg-webdav-preset">
          ${Object.entries(WEBDAV_PRESETS).map(([k, p]) => `<option value="${k}" ${(cfg.preset || vendor) === k ? "selected" : ""}>${p.label}</option>`).join("")}
        </select><div class="muted" id="cfg-webdav-hint" style="font-size:.75rem; margin-top:4px;"></div></div>
        <div class="field"><label>WebDAV-URL</label><input type="text" id="cfg-url" placeholder="https://cloud.example.de/remote.php/dav/files/BENUTZER" value="${escAttr(cfg.url)}" /></div>
        <div class="field"><label>Benutzername</label><input type="text" id="cfg-username" value="${escAttr(cfg.username)}" /></div>
        <div class="field"><label>Passwort / App-Passwort</label><input type="password" id="cfg-password" value="${escAttr(cfg.password)}" /></div>
        <div class="field"><label>Zielordner</label><input type="text" id="cfg-path" placeholder="docker-backups" value="${escAttr(cfg.path)}" /></div>`;
      const sel = fieldsEl.querySelector("#cfg-webdav-preset");
      const apply = (fill) => {
        const p = WEBDAV_PRESETS[sel.value];
        fieldsEl.querySelector("#cfg-webdav-hint").textContent = p.hint || "";
        const url = fieldsEl.querySelector("#cfg-url");
        url.placeholder = p.url || "https://...";
        if (fill) url.value = p.fixedUrl || "";
      };
      apply(false);
      sel.addEventListener("change", () => apply(true));
    } else if (type === "ftp") {
      const tls = cfg.tls || "explicit";
      fieldsEl.innerHTML = `
        <p class="muted" style="font-size:.8rem; margin-top:0">Fritz!Box: Host <code>192.168.178.1</code> (oder fritz.box), Benutzer und Passwort eines FRITZ!Box-Benutzers mit NAS-Recht, TLS „explizit" und Zertifikatsprüfung aus (die Fritz!Box nutzt ein selbst signiertes Zertifikat).</p>
        <div class="field"><label>Host</label><input type="text" id="cfg-host" placeholder="192.168.178.1" value="${escAttr(cfg.host)}" /></div>
        <div class="field"><label>Port</label><input type="text" id="cfg-port" value="${escAttr(cfg.port || "21")}" /></div>
        <div class="field"><label>Benutzername</label><input type="text" id="cfg-username" value="${escAttr(cfg.username)}" /></div>
        <div class="field"><label>Passwort</label><input type="password" id="cfg-password" value="${escAttr(cfg.password)}" /></div>
        <div class="field"><label>Verschlüsselung</label><select id="cfg-tls">
          <option value="explicit" ${tls === "explicit" ? "selected" : ""}>FTPS explizit (empfohlen)</option>
          <option value="implicit" ${tls === "implicit" ? "selected" : ""}>FTPS implizit (Port 990)</option>
          <option value="none" ${tls === "none" ? "selected" : ""}>Keine - Passwort und Daten unverschlüsselt!</option></select></div>
        <div class="field"><label><input type="checkbox" id="cfg-skip-cert" ${cfg.skip_cert_check ? "checked" : ""} /> Zertifikat nicht prüfen (nur für selbst signierte Zertifikate im eigenen Netz)</label></div>
        <div class="field"><label>Zielordner</label><input type="text" id="cfg-path" placeholder="USB-Stick/docker-backups" value="${escAttr(cfg.path)}" /></div>`;
    } else if (type === "azure_blob") {
      const tier = cfg.access_tier || "";
      fieldsEl.innerHTML = `
        <div class="field"><label>Speicherkonto (Account-Name)</label><input type="text" id="cfg-account" value="${escAttr(cfg.account)}" /></div>
        <div class="field"><label>Zugriffsschlüssel (Access Key)</label><input type="password" id="cfg-key" value="${escAttr(cfg.key)}" /></div>
        <div class="field"><label>oder SAS-URL (statt Konto + Schlüssel)</label><input type="password" id="cfg-sas" placeholder="https://konto.blob.core.windows.net/container?sv=..." value="${escAttr(cfg.sas_url)}" /></div>
        <div class="field"><label>Container</label><input type="text" id="cfg-container" placeholder="docker-backups" value="${escAttr(cfg.container)}" /></div>
        <div class="field"><label>Präfix (optional)</label><input type="text" id="cfg-prefix" value="${escAttr(cfg.prefix)}" /></div>
        <div class="field"><label>Zugriffsebene</label><select id="cfg-tier">
          <option value="" ${!tier ? "selected" : ""}>Standard des Kontos</option>
          <option value="hot" ${tier === "hot" ? "selected" : ""}>Hot</option>
          <option value="cool" ${tier === "cool" ? "selected" : ""}>Cool</option>
          <option value="cold" ${tier === "cold" ? "selected" : ""}>Cold</option></select>
          <div class="muted" style="font-size:.75rem; margin-top:4px;">„Archive" wird bewusst nicht angeboten: archivierte Daten brauchen Stunden, bevor eine Wiederherstellung starten kann.</div></div>`;
    } else if (type === "dropbox") {
      const connected = cfg.connected || dropboxPending;
      fieldsEl.innerHTML = `
        <details ${cfg.app_key ? "" : "open"}><summary style="cursor:pointer; font-weight:600">Einmalig: eigene Dropbox-App anlegen</summary>
          <ol class="muted" style="font-size:.8rem; padding-left:18px">
            <li><a href="https://www.dropbox.com/developers/apps/create" target="_blank" rel="noopener">dropbox.com/developers/apps</a> öffnen, „Scoped access" und „App folder" (oder „Full Dropbox") wählen.</li>
            <li>Unter <i>Permissions</i> <code>files.content.write</code>, <code>files.content.read</code> und <code>account_info.read</code> aktivieren und speichern.</li>
            <li>Unter <i>Settings</i> App key und App secret kopieren und unten eintragen.</li>
          </ol></details>
        <div class="field"><label>App-Key</label><input type="text" id="cfg-app-key" value="${escAttr(cfg.app_key)}" /></div>
        <div class="field"><label>App-Secret</label><input type="password" id="cfg-app-secret" value="${escAttr(cfg.app_secret)}" /></div>
        <div class="field"><label>Anmeldung</label>
          <div>${connected ? `<span class="badge ok">✓ Verbunden${escHtml((dropboxPending && dropboxPending.account) || cfg.account ? " mit " + ((dropboxPending && dropboxPending.account) || cfg.account) : "")}</span>` : '<span class="badge neutral">nicht verbunden</span>'}</div>
          <ol class="muted" style="font-size:.8rem; padding-left:18px; margin-bottom:6px">
            <li><button type="button" class="btn" id="dbx-open-btn">Bei Dropbox anmelden</button> - öffnet Dropbox in einem neuen Fenster.</li>
            <li>Zugriff erlauben und den angezeigten Code hier einfügen:</li>
          </ol>
          <div style="display:flex; gap:8px;"><input type="text" id="dbx-code" placeholder="Code von Dropbox" style="flex:1" />
            <button type="button" class="btn primary" id="dbx-exchange-btn">Verbinden</button></div></div>
        <div class="field"><label>Zielordner</label><input type="text" id="cfg-folder-path" placeholder="docker-backups" value="${escAttr(cfg.folder_path)}" /></div>`;
      fieldsEl.querySelector("#dbx-open-btn").addEventListener("click", async () => {
        try {
          const r = await api("/api/settings/dropbox/auth-url", { method: "POST", body: JSON.stringify({ app_key: fieldsEl.querySelector("#cfg-app-key").value.trim() }) });
          window.open(r.url, "dbm-dropbox", "width=600,height=700");
        } catch (e) { toast(e.message, "error"); }
      });
      fieldsEl.querySelector("#dbx-exchange-btn").addEventListener("click", async () => {
        const btn = fieldsEl.querySelector("#dbx-exchange-btn");
        btn.disabled = true;
        try {
          const appKey = fieldsEl.querySelector("#cfg-app-key").value.trim();
          const appSecret = fieldsEl.querySelector("#cfg-app-secret").value;
          const r = await api("/api/settings/dropbox/exchange", { method: "POST", body: JSON.stringify({
            app_key: appKey, app_secret: appSecret,
            code: fieldsEl.querySelector("#dbx-code").value.trim(), target_id: existing ? existing.id : null,
          }) });
          dropboxPending = { pending_id: r.pending_id, account: r.account };
          toast("Mit Dropbox verbunden - Speichern nicht vergessen");
          renderFields(type, { ...cfg, app_key: appKey, app_secret: appSecret, folder_path: fieldsEl.querySelector("#cfg-folder-path").value });
        } catch (e) { toast(e.message, "error"); btn.disabled = false; }
      });
    } else if (type === "rclone_cloud") {
      const provider = cfg.provider || "pcloud";
      fieldsEl.innerHTML = `
        <div class="field"><label>Dienst</label><select id="cfg-cloud-provider">
          <option value="pcloud">pCloud</option>
          <option value="box">Box</option>
          <option value="mega">Mega</option>
          <option value="koofr">Koofr</option>
          <option value="storj">Storj</option>
          <option value="custom">Anderes rclone-Backend (Experten)</option>
        </select></div>
        <div id="cfg-cloud-fields"></div>
        <div class="field"><label>Zielordner</label><input type="text" id="cfg-path" placeholder="docker-backups" value="${escAttr(cfg.path)}" /></div>`;
      const sel = fieldsEl.querySelector("#cfg-cloud-provider");
      sel.value = provider;
      const sub = fieldsEl.querySelector("#cfg-cloud-fields");
      const tokenHelp = (name) => `<div class="muted" style="font-size:.75rem; margin-top:4px;">Auf einem Rechner mit Browser <a href="https://rclone.org/downloads/" target="_blank" rel="noopener">rclone</a> installieren und <code>rclone authorize "${name}"</code> ausführen. Nach der Anmeldung die ausgegebene JSON-Zeile <code>{"access_token":...}</code> komplett hier einfügen.</div>`;
      const renderSub = () => {
        const p = sel.value;
        const same = p === provider;
        const v = (k) => same ? escAttr(cfg[k]) : "";
        if (p === "pcloud") sub.innerHTML = `
          <div class="field"><label>Region</label><select id="cfg-hostname">
            <option value="eapi.pcloud.com" ${!same || cfg.hostname !== "api.pcloud.com" ? "selected" : ""}>EU (Luxemburg)</option>
            <option value="api.pcloud.com" ${same && cfg.hostname === "api.pcloud.com" ? "selected" : ""}>USA</option></select></div>
          <div class="field"><label>Token</label><input type="password" id="cfg-token" value="${v("token")}" />${tokenHelp("pcloud")}</div>`;
        else if (p === "box") sub.innerHTML = `
          <div class="field"><label>Token</label><input type="password" id="cfg-token" value="${v("token")}" />${tokenHelp("box")}</div>`;
        else if (p === "mega" || p === "koofr") sub.innerHTML = `
          <div class="field"><label>E-Mail</label><input type="text" id="cfg-username" value="${v("username")}" /></div>
          <div class="field"><label>${p === "koofr" ? "App-Passwort (Koofr: Einstellungen > Passwörter)" : "Passwort"}</label><input type="password" id="cfg-password" value="${v("password")}" /></div>
          ${p === "mega" ? '<div class="muted" style="font-size:.75rem">Zwei-Faktor-Anmeldung muss für dieses Mega-Konto ausgeschaltet sein.</div>' : ""}`;
        else if (p === "storj") sub.innerHTML = `
          <div class="field"><label>Access Grant</label><input type="password" id="cfg-access-grant" value="${v("access_grant")}" />
          <div class="muted" style="font-size:.75rem; margin-top:4px;">In der Storj-Konsole unter <i>Access Keys</i> einen Zugang vom Typ „Access Grant" erzeugen.</div></div>`;
        else sub.innerHTML = `
          <div class="field"><label>rclone-Backend</label><input type="text" id="cfg-backend" placeholder="z. B. b2, swift, seafile, sharefile" value="${v("backend")}" /></div>
          <div class="field"><label>Optionen (eine pro Zeile: schluessel = wert)</label>
            <textarea id="cfg-options" rows="5" style="width:100%; font-family:monospace; font-size:.8rem" placeholder="account = ...&#10;key = ...">${same ? escHtml(cfg.options || "") : ""}</textarea>
            <div class="muted" style="font-size:.75rem; margin-top:4px;">Namen wie in der <a href="https://rclone.org/overview/" target="_blank" rel="noopener">rclone-Dokumentation</a>. Werte für <code>pass</code>/<code>password</code> werden automatisch verschleiert. Beim Bearbeiten erscheinen gespeicherte Optionen als ***; zum Ändern alle Zeilen neu eingeben.</div></div>`;
      };
      renderSub();
      sel.addEventListener("change", renderSub);
    } else {
      fieldsEl.innerHTML = `
        <div class="field"><label>rclone Remote-Name (aus rclone.conf)</label><input type="text" id="cfg-remote" placeholder="mein-sftp" value="${cfg.remote || ""}" /></div>
        <div class="field"><label>Remote-Pfad</label><input type="text" id="cfg-remote-path" placeholder="docker-backups" value="${cfg.remote_path || ""}" /></div>
        <p class="muted" style="font-size:.8rem">Für SFTP, WebDAV, Backblaze B2 und andere Dienste. Den Remote einmalig per <code>rclone config</code> in der gemounteten <code>/data/rclone.conf</code> anlegen, danach hier den Namen eintragen. Für Google Drive und OneDrive die eigenen Optionen oben verwenden.</p>`;
    }
  }
  if (existing) {
    overlay.querySelector("#t-name").value = existing.name;
    overlay.querySelector("#t-type").value = existing.type;
    renderFields(existing.type, existing.config);
  } else {
    renderFields("smb");
  }
  overlay.querySelector("#t-type").addEventListener("change", (e) => renderFields(e.target.value));

  function readConfig() {
    const type = overlay.querySelector("#t-type").value;
    const q = (sel) => overlay.querySelector(sel);
    let config = {};
    if (type === "smb") config = {
      server: overlay.querySelector("#cfg-server").value.trim(),
      share: overlay.querySelector("#cfg-share").value.trim(),
      base_path: overlay.querySelector("#cfg-base-path").value.trim(),
      username: overlay.querySelector("#cfg-username").value.trim(),
      password: overlay.querySelector("#cfg-password").value,
      domain: overlay.querySelector("#cfg-domain").value.trim(),
      port: overlay.querySelector("#cfg-port").value.trim() || "445",
    };
    else if (type === "local_path") config = { path: overlay.querySelector("#cfg-path").value.trim() };
    else if (type === "s3") config = {
      provider: overlay.querySelector("#cfg-s3-provider").value,
      addressing_style: overlay.querySelector("#cfg-addressing").value,
      storage_class: overlay.querySelector("#cfg-storage-class").value,
      bucket: overlay.querySelector("#cfg-bucket").value.trim(),
      endpoint_url: overlay.querySelector("#cfg-endpoint").value.trim(),
      region: overlay.querySelector("#cfg-region").value.trim(),
      access_key: overlay.querySelector("#cfg-access").value.trim(),
      secret_key: overlay.querySelector("#cfg-secret").value,
      prefix: overlay.querySelector("#cfg-prefix").value.trim(),
    };
    else if (type === "google_drive" || type === "onedrive") config = {
      folder_path: overlay.querySelector("#cfg-folder-path").value.trim(),
    };
    else if (type === "sftp") config = {
      host: q("#cfg-host").value.trim(), port: q("#cfg-port").value.trim() || "22",
      username: q("#cfg-username").value.trim(), password: q("#cfg-password").value,
      private_key: q("#cfg-private-key").value.trim(), key_passphrase: q("#cfg-key-passphrase").value,
      host_key: q("#cfg-host-key").value.trim(), path: q("#cfg-path").value.trim(),
    };
    else if (type === "webdav") {
      const preset = q("#cfg-webdav-preset").value;
      config = {
        preset, vendor: (WEBDAV_PRESETS[preset] || {}).vendor || "other",
        url: q("#cfg-url").value.trim(), username: q("#cfg-username").value.trim(),
        password: q("#cfg-password").value, path: q("#cfg-path").value.trim(),
      };
    }
    else if (type === "ftp") config = {
      host: q("#cfg-host").value.trim(), port: q("#cfg-port").value.trim() || "21",
      username: q("#cfg-username").value.trim(), password: q("#cfg-password").value,
      tls: q("#cfg-tls").value, skip_cert_check: q("#cfg-skip-cert").checked, path: q("#cfg-path").value.trim(),
    };
    else if (type === "azure_blob") config = {
      account: q("#cfg-account").value.trim(), key: q("#cfg-key").value.trim(), sas_url: q("#cfg-sas").value.trim(),
      container: q("#cfg-container").value.trim(), prefix: q("#cfg-prefix").value.trim(), access_tier: q("#cfg-tier").value,
    };
    else if (type === "dropbox") {
      config = {
        app_key: q("#cfg-app-key").value.trim(), app_secret: q("#cfg-app-secret").value,
        folder_path: q("#cfg-folder-path").value.trim(),
      };
      if (dropboxPending) config.pending_id = dropboxPending.pending_id;
    }
    else if (type === "rclone_cloud") {
      const provider = q("#cfg-cloud-provider").value;
      config = { provider, path: q("#cfg-path").value.trim() };
      const opt = (sel, key, trim = true) => { const el = q(sel); if (el) config[key] = trim ? el.value.trim() : el.value; };
      opt("#cfg-hostname", "hostname");
      opt("#cfg-token", "token");
      opt("#cfg-username", "username");
      opt("#cfg-password", "password", false);
      opt("#cfg-access-grant", "access_grant");
      opt("#cfg-backend", "backend");
      opt("#cfg-options", "options", false);
    }
    else config = {
      remote: overlay.querySelector("#cfg-remote").value.trim(),
      remote_path: overlay.querySelector("#cfg-remote-path").value.trim(),
    };
    return { type, config };
  }

  function updateTestButtonVisibility() {
    const isOAuth = ["google_drive", "onedrive"].includes(overlay.querySelector("#t-type").value);
    overlay.querySelector("#test-btn").style.display = isOAuth ? "none" : "";
  }
  updateTestButtonVisibility();
  overlay.querySelector("#t-type").addEventListener("change", updateTestButtonVisibility);

  overlay.querySelector("#cancel-btn").addEventListener("click", () => overlay.remove());
  overlay.querySelector("#test-btn").addEventListener("click", async () => {
    const { type, config } = readConfig();
    const btn = overlay.querySelector("#test-btn");
    btn.disabled = true;
    btn.textContent = "Teste...";
    try {
      await api("/api/settings/storage-targets/test", { method: "POST", body: JSON.stringify({ type, config, target_id: existing ? existing.id : null }) });
      toast("Verbindung erfolgreich");
    } catch (e) {
      toast(e.message, "error");
    } finally {
      btn.disabled = false;
      btn.textContent = "Verbindung testen";
    }
  });
  overlay.querySelector("#save-btn").addEventListener("click", async () => {
    const { type, config } = readConfig();
    const name = overlay.querySelector("#t-name").value.trim() || type;

    if (type === "google_drive" || type === "onedrive") {
      if (oauthPending) {
        try {
          await api("/api/settings/storage-targets/oauth-complete", {
            method: "POST",
            body: JSON.stringify({
              state: oauthPending.state, name, folder_path: config.folder_path,
              target_id: existing ? existing.id : null,
            }),
          });
          overlay.remove();
          navigate("settings");
        } catch (e) { toast(e.message, "error"); }
        return;
      }
      if (!existing || !existing.config.connected) {
        toast("Bitte zuerst über den Button oben anmelden", "error");
        return;
      }
    }

    if (type === "dropbox" && !dropboxPending && !(existing && existing.type === "dropbox" && existing.config.connected)) {
      toast("Bitte zuerst bei Dropbox anmelden und den Code verbinden", "error");
      return;
    }
    const payload = { name, type, config, enabled: existing ? existing.enabled : true };
    try {
      if (existing) {
        await api(`/api/settings/storage-targets/${existing.id}`, { method: "PUT", body: JSON.stringify(payload) });
      } else {
        await api("/api/settings/storage-targets", { method: "POST", body: JSON.stringify(payload) });
      }
      overlay.remove();
      navigate("settings");
    } catch (e) { toast(e.message, "error"); }
  });
  document.body.appendChild(overlay);
}

// ---------- Boot ----------
async function boot() {
  try {
    const authStatus = await fetch("/api/auth/status").then((r) => r.json());
    if (authStatus.setup_required) { render(setupScreen()); return; }
    const me = await api("/api/auth/me").catch(() => null);
    if (!me) { render(loginScreen()); return; }
    state.user = me;
    // Fetch version once at boot so the sidebar always shows it
    api("/api/settings/overview").then((o) => { state.appVersion = o.app_version; }).catch(() => {});
    await navigate("dashboard");
    startGlobalJobPoller();
  } catch (e) {
    render(loginScreen());
  }
}
boot();
