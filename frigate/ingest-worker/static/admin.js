// Yard Stats admin dashboard -- talks to this same origin's /admin/*, /retention/purge,
// /embeddings/backfill, /reports/generate, /object-types. No external requests, no build step --
// vanilla JS + Alpine.js (vendored locally in vendor/alpine.min.js). Shares the api_key cookie
// with the main report UI (app.js) -- logging in on either page logs you in on both.


// This page is served from /ui/admin, while the API it calls lives one level above it. Deriving
// the API root from the page's own location rather than hardcoding a leading "/" keeps every call
// correct both at the domain root and behind a reverse proxy serving this under a sub-path (Home
// Assistant ingress, for one) -- a leading-"/" URL would resolve against the ORIGIN and escape the
// sub-path entirely. Same derivation as app.js; see its comment for the resolution table. Relies
// on the page keeping its trailing slash, which api.py's /ui redirect preserves.
const API_BASE = new URL("..", document.baseURI).href.replace(/\/$/, "");

// Every API URL in this file goes through here -- _get/_post below apply it for you, so their
// callers pass a bare "/admin/overview"-style path and never build a prefix themselves.
function apiUrl(path) {
  return `${API_BASE}${path}`;
}

const API_KEY_COOKIE = "api_key";
const COOKIE_MAX_AGE_SECONDS = 10 * 365 * 24 * 60 * 60; // ~10 years -- "never" isn't representable

function getCookie(name) {
  const match = document.cookie.match(new RegExp("(?:^|; )" + name + "=([^;]*)"));
  return match ? decodeURIComponent(match[1]) : null;
}

function setCookie(name, value, maxAgeSeconds) {
  document.cookie = `${name}=${encodeURIComponent(value)}; max-age=${maxAgeSeconds}; path=/; samesite=lax`;
}

function clearCookie(name) {
  document.cookie = `${name}=; max-age=0; path=/`;
}

function fmtBytes(bytes) {
  if (bytes === null || bytes === undefined) return "...";
  if (bytes === 0) return "0 B";
  const units = ["B", "KB", "MB", "GB", "TB"];
  const i = Math.min(units.length - 1, Math.floor(Math.log(bytes) / Math.log(1024)));
  return (bytes / Math.pow(1024, i)).toFixed(i === 0 ? 0 : 1) + " " + units[i];
}

function fmtNum(n) {
  if (n === null || n === undefined) return "...";
  return n.toLocaleString();
}

function adminApp() {
  return {
    apiKey: null,
    apiKeyInput: "",
    hasApiKey: false,
    loginError: "",
    loadError: "",
    lastRefreshed: null,

    // Footer build/version info (GET /status, unauthenticated) -- fetched regardless of login
    // state, since it's purely informational and /status needs no API key.
    versionInfo: null,

    overview: null,
    diskUsage: null,
    objectTypes: [],
    cameras: [],

    checkingEmbed: false,
    embedCheck: null,

    validatingProfile: false,
    profileCheck: null,

    backfilling: false,
    backfillResult: "",
    reindexing: false,
    reindexResult: "",

    requeuing: null,

    // Queue manager (Queue tab) -- GET /admin/queue/preview, POST /admin/queue/apply.
    qmStage: "raw_eventscrop",
    qmStatuses: ["failed"],
    qmAge: "any",
    qmOlderN: null, qmOlderUnit: "60",
    qmNewerN: null, qmNewerUnit: "60",
    qmCamera: "",
    qmObject: "",
    qmPreview: null,
    qmLoading: false,
    qmBusy: false,
    qmError: "",
    qmResult: "",
    _qmTimer: null,
    _qmSeq: 0,
    qmStatusOptions: [
      { key: "failed", label: "Failed", help: "Ran out of attempts" },
      { key: "retry", label: "Retrying", help: "Failed before, will be tried again" },
      { key: "new", label: "Waiting", help: "Not picked up yet" },
      { key: "skipped", label: "Skipped", help: "Closed without processing -- select to retry them" },
    ],
    qmAgeOptions: [
      { key: "any", label: "Any age" },
      { key: "60", label: "> 1 h" },
      { key: "360", label: "> 6 h" },
      { key: "1440", label: "> 1 day" },
      { key: "10080", label: "> 7 days" },
      { key: "43200", label: "> 30 days" },
      { key: "custom", label: "Custom" },
    ],
    requeueResult: {},


    purgeDays: 60,
    // Three independently toggleable media categories (only meaningful while purgeDeleteAll is
    // false) rather than one all-or-nothing "media" checkbox -- they have very different storage
    // cost and "still worth keeping" answers (a 4K video clip / a full-resolution event image
    // vs. a single small still crop). Defaults match this project's own judgment on what's safe to
    // routinely discard.
    purgeDeleteVideo: true,
    purgeDeleteSnapshots: false,
    purgeDeleteEventImages: true,
    // Full row delete (today's only_media=false) -- a separate, more drastic checkbox rather than
    // the old checkbox's inverse meaning, so its own destructive intent reads clearly at a glance
    // next to the (non-destructive-to-rows) media categories above.
    purgeDeleteAll: false,
    purgeObjectLabel: "",
    purgeCamera: "",
    purging: false,
    purgePreview: null,
    purgeResult: "",

    // Delete events (false-alarm cleanup) -- selective and interactive, unlike the age-based
    // purge above. delSelectedIds is what actually gets deleted: the preview narrows by filter,
    // then the operator unticks anything worth keeping.
    delCamera: "",
    delObjectLabel: "",
    delMaxDuration: "",
    delStart: "",
    delEnd: "",
    delAiStatus: "",
    delQ: "",
    delAdvanced: false,
    deleting: false,
    delPreview: null,
    // Selection PERSISTS across pages -- paging through a big cleanup and losing what you already
    // ticked would make the pager useless for the job it exists for. The Delete button and the
    // confirm dialog always show the full total, and the pager says so explicitly when the
    // selection reaches beyond the current page.
    delSelectedIds: [],
    delPage: 0,
    delPageSize: 48,
    // The row currently open in the preview popup, or null.
    delLightbox: null,
    deleteResult: "",

    reportSource: "events",
    reportObjectLabel: "",
    reportHours: 24,
    reportIncludeImage: true,
    generatingReport: false,
    reportError: "",

    // AI report card -- POST /reports/scheduled/preview (scheduled_reports.py).
    aiReportConfig: null,
    aiReportFrame: "h:24",
    aiReportCamera: "*",
    aiReportGroup: "all",
    aiReportSend: false,
    generatingAiReport: false,
    aiReportError: "",
    aiReportResult: "",
    aiReportResultMeta: "",
    aiReportSource: "hourly",
    aiReportFrom: "",
    aiReportTo: "",

    // Hourly digests -- GET /reports/hourly (hourly_summaries.py).
    hourly: null,
    hourlyView: "day",   // day | week | month -- a calendar period, paged with prev/next
    hourlyDate: "",      // any date inside the period (YYYY-MM-DD); "" = today
    hourlyCamera: "",
    hourlyLoading: false,
    hourlyError: "",
    hourlyDetail: null,
    hourlyRegenerating: false,

    // Report history -- GET /reports/scheduled/history, paged and filtered.
    hist: null,
    histMonth: "",       // YYYY-MM, "" = all time
    histCamera: "",
    histGroup: "",
    histSchedule: "",
    histStatus: "",
    histOffset: 0,
    histLimit: 50,
    histLoading: false,
    histError: "",
    histOpenId: null,

    // Page tabs -- kept in the URL hash so a reload or a bookmark lands on the same tab.
    tabs: [
      { key: "overview", label: "Overview" },
      { key: "queue", label: "Queue" },
      { key: "maintenance", label: "Maintenance" },
      { key: "reports", label: "Reports" },
      { key: "profile", label: "Profile" },
    ],
    tab: "overview",

    // Profile tab -- profiles.yaml editor (GET/PUT /admin/profile).
    profile: null,          // {path, text, sha256, writable, restart_needed}
    profileText: "",
    profileCheck2: null,    // live validation of the editor text (POST /admin/profile/validate)
    profileValidating: false,
    _profileSeq: 0,
    _profileTimer: null,
    profileSaving: false,
    profileRestarting: "",
    profileNotice: "",
    profileError: "",
    profileShowDiff: false,
    profileVersions: [],
    profileVersionPick: "",

    fmtBytes,
    fmtNum,

    init() {
      this._tabFromHash();
      window.addEventListener("hashchange", () => this._tabFromHash());
      window.addEventListener("beforeunload", (e) => {
        if (this.profileDirty()) { e.preventDefault(); e.returnValue = ""; }
      });
      this.fetchVersionInfo();
      const stored = getCookie(API_KEY_COOKIE);
      if (stored) {
        this.apiKey = stored;
        this.hasApiKey = true;
        this.refreshAll();
      }
    },

    _tabFromHash() {
      const key = (location.hash || "").replace("#", "");
      const t = this.tabs.some((x) => x.key === key) ? key : "overview";
      if (t !== this.tab) {
        this.tab = t;
        if (this.hasApiKey) this._loadTab();
      }
    },

    setTab(key) {
      if (location.hash !== "#" + key) history.replaceState(null, "", "#" + key);
      this.tab = key;
      this._loadTab();
    },

    // The Reports tab's data is only fetched while that tab is open.
    _loadTab() {
      if (this.tab === "reports") {
        this.loadHourly();
        this.loadHistory();
      }
      // Loaded once; never reloaded over unsaved edits.
      if (this.tab === "profile" && !this.profileDirty()) this.loadProfile();
      if (this.tab === "queue") this.qmRefresh(0);
    },

    // A small count next to a tab name when something there needs attention.
    tabBadge(key) {
      if (key === "queue" && this.overview) {
        const failed = this.stageList().reduce((n, st) => n + (st.counts.failed || 0), 0);
        return failed ? fmtNum(failed) + " failed" : "";
      }
      if (key === "reports" && this.hourly && this.hourly.totals) {
        const n = (this.hourly.totals.failed || 0);
        return n ? n + " failed" : "";
      }
      return "";
    },

    // GET /status is unauthenticated (same tier as /health) -- the footer shows regardless of
    // login state. Failure just leaves the footer blank rather than surfacing an error banner;
    // this is cosmetic, not worth alarming over.
    async fetchVersionInfo() {
      try {
        const resp = await fetch(apiUrl("/status"));
        if (!resp.ok) return;
        const data = await resp.json();
        this.versionInfo = {
          version: data.version, buildSha: data.build_sha,
          buildDate: data.build_date, githubUrl: data.github_url,
        };
      } catch (err) {
        console.error(err);
      }
    },

    // "Yard Stats | v1.1 (build: 74cd4c9) | 07.2026 |" -- the footer's own GitHub link is a
    // separate real <a> in the template, not part of this string.
    footerText() {
      if (!this.versionInfo) return "";
      const v = this.versionInfo;
      return `Yard Stats | ${v.version} (build: ${v.buildSha}) | ${v.buildDate} |`;
    },

    async saveApiKey() {
      this.loginError = "";
      const candidate = this.apiKeyInput.trim();
      if (!candidate) return;
      const ok = await this._testApiKey(candidate);
      if (!ok) {
        this.loginError = "That key was rejected by the server.";
        return;
      }
      setCookie(API_KEY_COOKIE, candidate, COOKIE_MAX_AGE_SECONDS);
      this.apiKey = candidate;
      this.hasApiKey = true;
      this.apiKeyInput = "";
      this.refreshAll();
    },

    logout() {
      clearCookie(API_KEY_COOKIE);
      this.apiKey = null;
      this.hasApiKey = false;
      this.overview = null;
      this.diskUsage = null;
    },

    async _testApiKey(key) {
      try {
        const resp = await fetch(apiUrl("/admin/overview"), { headers: { "X-API-Key": key } });
        return resp.ok;
      } catch {
        return false;
      }
    },

    _headers() {
      return { "X-API-Key": this.apiKey, "Content-Type": "application/json" };
    },

    async _get(path) {
      // no-store: live numbers -- a browser-cached copy would show an old state after a refresh.
      const resp = await fetch(apiUrl(path), { headers: this._headers(), cache: "no-store" });
      if (resp.status === 401) {
        this.logout();
        throw new Error("API key rejected");
      }
      if (!resp.ok) throw new Error(`${path} -> HTTP ${resp.status}`);
      return resp.json();
    },

    async _post(path) {
      const resp = await fetch(apiUrl(path), { method: "POST", headers: this._headers() });
      if (resp.status === 401) {
        this.logout();
        throw new Error("API key rejected");
      }
      if (!resp.ok) throw new Error(`${path} -> HTTP ${resp.status}`);
      return resp.json();
    },

    async refreshAll() {
      this.loadError = "";
      try {
        this.overview = await this._get("/admin/overview");
        this.lastRefreshed = new Date().toLocaleTimeString();
      } catch (e) {
        this.loadError = "Failed to load overview: " + e.message;
        return;
      }
      // Disk usage is a real filesystem walk -- loaded separately so a slow scan never blocks the
      // rest of the dashboard from showing up.
      this._get("/admin/disk-usage").then((d) => { this.diskUsage = d; }).catch((e) => {
        this.loadError = "Failed to load disk usage: " + e.message;
      });
      if (this.objectTypes.length === 0) {
        this._get("/object-types").then((d) => { this.objectTypes = d.object_types || []; }).catch(() => {});
      }
      if (this.cameras.length === 0) {
        // Queried live (not sourced from a config value) so a newly added camera shows up
        // without needing an env var edit -- same reasoning GET /cameras already documents for
        // the report UI's own Camera filter.
        this._get("/cameras").then((d) => { this.cameras = d.cameras || []; }).catch(() => {});
      }
      this._get("/reports/scheduled?limit=1").then((d) => { this.aiReportConfig = d; }).catch(() => {});
      this._loadTab();
    },

    // ---- Report history ----

    async loadHistory(resetOffset) {
      if (resetOffset) this.histOffset = 0;
      this.histLoading = true;
      this.histError = "";
      try {
        const params = new URLSearchParams({ limit: String(this.histLimit), offset: String(this.histOffset) });
        for (const [k, v] of [["month", this.histMonth], ["camera", this.histCamera], ["group", this.histGroup],
                              ["schedule", this.histSchedule], ["status", this.histStatus]]) {
          if (v) params.set(k, v);
        }
        this.hist = await this._get("/reports/scheduled/history?" + params);
      } catch (e) {
        this.histError = "Failed to load report history: " + e.message;
      } finally {
        this.histLoading = false;
      }
    },

    histPage(direction) {
      this.histOffset = Math.max(0, this.histOffset + direction * this.histLimit);
      this.histOpenId = null;
      this.loadHistory();
    },

    histThisMonth() {
      const d = new Date();
      return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}`;
    },

    histMonthStep(delta) {
      // From "all time", stepping back lands on this month itself.
      if (!this.histMonth) {
        if (delta > 0) return;
        this.histMonth = this.histThisMonth();
        return this.loadHistory(true);
      }
      const [y, m] = this.histMonth.split("-").map(Number);
      const d = new Date(y, m - 1 + delta, 1);
      const next = `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}`;
      this.histMonth = next > this.histThisMonth() ? this.histThisMonth() : next;
      this.loadHistory(true);
    },

    histScheduleNames() {
      const groups = (this.aiReportConfig && this.aiReportConfig.groups) || [];
      return [...new Set(groups.flatMap((g) => g.schedules.map((s) => s.name)))].sort();
    },

    // The page's rows grouped by (window, schedule, report group), in the order they arrive
    // (newest window first). Reports with something to read get a row each; the cameras whose
    // window had no activity collapse into one "skipped" line, since they are most of the rows
    // and carry no text.
    histGroups() {
      const groups = [];
      const byKey = {};
      for (const r of (this.hist ? this.hist.items : [])) {
        const key = `${r.window_start}|${r.window_end}|${r.schedule_name}|${r.group_key}`;
        let g = byKey[key];
        if (!g) {
          g = byKey[key] = {
            key, window_start: r.window_start, window_end: r.window_end,
            schedule_name: r.schedule_name, group_key: r.group_key, rows: [], skipped: [],
          };
          groups.push(g);
        }
        if (r.status === "skipped" && !r.report_text) g.skipped.push(r);
        else g.rows.push(r);
      }
      for (const g of groups) {
        const counts = {};
        for (const r of g.rows.concat(g.skipped)) counts[r.status] = (counts[r.status] || 0) + 1;
        g.counts = Object.entries(counts).map(([s, n]) => ({ status: s, n }));
      }
      return groups;
    },

    // histGroups() flattened into table lines: a heading per group, then its reports, then its
    // collapsed skipped cameras.
    histLines() {
      const lines = [];
      for (const g of this.histGroups()) {
        lines.push({ kind: "head", key: "h" + g.key, g });
        for (const r of g.rows) lines.push({ kind: "row", key: "r" + r.id, g, r });
        if (g.skipped.length) lines.push({ kind: "skipped", key: "s" + g.key, g });
      }
      return lines;
    },

    histCameraLabel(camera) {
      return camera === "*" ? "all cameras" : camera;
    },

    fmtDateTime(value) {
      const tz = (this.aiReportConfig && this.aiReportConfig.timezone) || undefined;
      return new Date(value).toLocaleString([], {
        timeZone: tz, day: "2-digit", month: "short", hour: "2-digit", minute: "2-digit", hourCycle: "h23",
      });
    },

    histStatusLabel(status) {
      return { done: "Sent", skipped: "Skipped", failed: "Failed", retry: "Retrying", processing: "Generating" }[status] || status;
    },

    histStatusClass(status) {
      return { done: "hs-done", skipped: "hs-no_text", failed: "hs-failed", retry: "hs-retry", processing: "hs-processing" }[status] || "";
    },

    // "Tue 01 Dec 21:00 – Wed 02 Dec 07:00", in the reports timezone; the end drops its date
    // when it falls on the same day.
    fmtWindow(start, end) {
      const tz = (this.aiReportConfig && this.aiReportConfig.timezone) || undefined;
      const day = (d) => new Date(d).toLocaleDateString([], { timeZone: tz, weekday: "short", day: "2-digit", month: "short" });
      const time = (d) => new Date(d).toLocaleTimeString([], { timeZone: tz, hour: "2-digit", minute: "2-digit", hourCycle: "h23" });
      return `${day(start)} ${time(start)} – ${day(end) === day(start) ? "" : day(end) + " "}${time(end)}`;
    },

    // Report text is Telegram HTML (the LLM's own text escaped server-side, plus a <b>/<i>
    // header) -- shown the way Telegram would, newlines as line breaks.
    reportHtml(text) {
      return (text || "").replace(/\n/g, "<br>");
    },

    // ---- Hourly digests ----

    async loadHourly() {
      this.hourlyLoading = true;
      this.hourlyError = "";
      try {
        const params = new URLSearchParams({ view: this.hourlyView });
        if (this.hourlyDate) params.set("date", this.hourlyDate);
        if (this.hourlyCamera) params.set("camera", this.hourlyCamera);
        this.hourlyDetail = null;
        this.hourly = await this._get("/reports/hourly?" + params);
      } catch (e) {
        this.hourlyError = "Failed to load hourly digests: " + e.message;
      } finally {
        this.hourlyLoading = false;
      }
    },

    // Display order and wording for each cell state (see hourly_summaries.coverage).
    hourlyStates: [
      { key: "done", label: "Ready" },
      { key: "no_text", label: "No AI text" },
      { key: "stale", label: "Updating" },
      { key: "pending", label: "Queued" },
      { key: "collecting", label: "Hour in progress" },
      { key: "processing", label: "Generating" },
      { key: "retry", label: "Retrying" },
      { key: "failed", label: "Failed" },
      { key: "off", label: "Not reported" },
    ],

    hourlySetView(view) {
      // Keep looking at the same moment: the period's own date carries over to the new view.
      if (this.hourly && this.hourly.date && !this.hourly.is_current) this.hourlyDate = this.hourly.date;
      this.hourlyView = view;
      this.loadHourly();
    },

    hourlyGo(date) {
      this.hourlyDate = date || "";
      this.loadHourly();
    },

    hourlyHasData() {
      if (!this.hourly) return false;
      return this.hourly.granularity === "day" ? this.hourly.day_cells.length > 0 : this.hourly.cells.length > 0;
    },

    // "2026-12-02" -> a Date at local noon (no timezone shift can move it to another day).
    _parseDay(day) {
      const [y, m, d] = day.split("-").map(Number);
      return new Date(y, m - 1, d, 12);
    },

    // Column headers for the current view: hours (day/week) or days (month).
    hourlyColumns() {
      if (!this.hourly) return [];
      const view = this.hourly.view;
      if (this.hourly.granularity === "day") {
        return this.hourly.days.map((day) => {
          const d = this._parseDay(day);
          const dow = d.getDay();
          return {
            key: day, label: String(d.getDate()), dayStart: dow === 1, weekend: dow === 0 || dow === 6,
            title: d.toLocaleDateString([], { weekday: "long", day: "numeric", month: "long" }),
          };
        });
      }
      return this.hourly.hours.map((h) => {
        const hh = this.hourlyHourLabel(h);
        const dayStart = hh === "00";
        let label = "";
        if (view === "day") label = hh;
        else if (dayStart) label = new Date(h).toLocaleDateString([], this._tzOpts({ weekday: "short", day: "2-digit" }));
        return { key: h, label, dayStart: view === "week" && dayStart, weekend: false,
                 title: this.hourlyDayLabel(h) + " " + hh + ":00" };
      });
    },

    hourlyStateLabel(state) {
      const s = this.hourlyStates.find((x) => x.key === state);
      return s ? s.label : "No events";
    },

    _tzOpts(extra) {
      return Object.assign({ timeZone: (this.hourly && this.hourly.timezone) || undefined }, extra);
    },

    hourlyHourLabel(iso) {
      return new Date(iso).toLocaleTimeString([], this._tzOpts({ hour: "2-digit", hourCycle: "h23" }));
    },

    hourlyIsDayStart(iso) {
      return this.hourlyHourLabel(iso) === "00";
    },

    hourlyDayLabel(iso) {
      return new Date(iso).toLocaleDateString([], this._tzOpts({ day: "2-digit", month: "short" }));
    },

    // One row per camera x object type, one cell per hour (empty when nothing happened).
    // Cells are keyed by epoch ms (hours) or by the YYYY-MM-DD day (month view), since the API's
    // and psycopg2's ISO offsets can differ for the same instant.
    hourlyRows() {
      if (!this.hourly) return [];
      const byDay = this.hourly.granularity === "day";
      const source = byDay ? this.hourly.day_cells : this.hourly.cells;
      const cellKey = (c) => (byDay ? c.day : new Date(c.hour_start).getTime());
      const byRow = new Map();
      for (const c of source) {
        const key = c.camera + "\u0000" + c.object_type;
        if (!byRow.has(key)) byRow.set(key, { camera: c.camera, object_type: c.object_type, cells: new Map() });
        byRow.get(key).cells.set(cellKey(c), c);
      }
      const rows = [...byRow.values()].sort((a, b) =>
        a.camera.localeCompare(b.camera) || a.object_type.localeCompare(b.object_type));
      const columns = this.hourlyColumns();
      return rows.map((r) => ({
        key: r.camera + "·" + r.object_type,
        camera: r.camera,
        object_type: r.object_type,
        cells: columns.map((col) => {
          const c = r.cells.get(byDay ? col.key : new Date(col.key).getTime());
          const base = { key: col.key, dayStart: col.dayStart, weekend: col.weekend };
          if (!c) return Object.assign(base, byDay ? { state: "empty", day: col.key } : { state: "empty", hour_start: col.key });
          return Object.assign(base, c, byDay ? { done_hours: (c.states.done || 0) + (c.states.stale || 0) } : {});
        }),
      }));
    },

    hourlyCellTitle(row, cell) {
      if (cell.day) {
        const when = this._parseDay(cell.day).toLocaleDateString([], { weekday: "short", day: "2-digit", month: "short" });
        if (cell.state === "empty") return when + " -- no events";
        const parts = this.hourlyStates.filter((s) => cell.states[s.key])
          .map((s) => `${cell.states[s.key]} h ${s.label.toLowerCase()}`);
        return `${when} · ${row.camera} · ${row.object_type}\n${parts.join(", ")}\n` +
          `${cell.event_count} events, ${cell.sighting_count} with AI text\nClick to open this day`;
      }
      const when = this.hourlyDayLabel(cell.hour_start) + " " + this.hourlyHourLabel(cell.hour_start) + ":00";
      if (cell.state === "empty") return when + " -- no events";
      let t = `${when} · ${row.camera} · ${row.object_type}\n${this.hourlyStateLabel(cell.state)}`;
      t += ` · ${cell.event_count} event${cell.event_count === 1 ? "" : "s"}, ${cell.sighting_count} with AI text`;
      if (cell.pending_ai) t += ` · ${cell.pending_ai} still being analysed`;
      return t;
    },

    async openHourlyCell(row, cell) {
      if (cell.state === "empty") return;
      if (cell.day) {
        // Month view: drill into that day, keeping the same camera filter.
        this.hourlyDate = cell.day;
        this.hourlyView = "day";
        return this.loadHourly();
      }
      this.hourlyDetail = { row, cell, summary: null, loading: !!cell.summary_id };
      if (!cell.summary_id) return;
      try {
        const d = await this._get("/reports/hourly/" + cell.summary_id);
        if (this.hourlyDetail && this.hourlyDetail.cell === cell) {
          this.hourlyDetail = Object.assign({}, this.hourlyDetail, { summary: d, loading: false });
        }
      } catch (e) {
        this.hourlyDetail = Object.assign({}, this.hourlyDetail, { loading: false, error: e.message });
      }
    },

    hourlyDetailTitle() {
      const d = this.hourlyDetail;
      if (!d) return "";
      const start = d.cell.hour_start;
      const end = new Date(new Date(start).getTime() + 3600 * 1000).toISOString();
      return `${d.row.camera} · ${d.row.object_type} · ${this.hourlyDayLabel(start)} ` +
        `${this.hourlyHourLabel(start)}:00–${this.hourlyHourLabel(end)}:00`;
    },

    async regenerateHourly() {
      const d = this.hourlyDetail;
      if (!d || !d.cell.summary_id) return;
      this.hourlyRegenerating = true;
      try {
        const r = await fetch(apiUrl(`/reports/hourly/${d.cell.summary_id}/regenerate`), {
          method: "POST", headers: this._headers(),
        });
        if (!r.ok) throw new Error(`HTTP ${r.status}`);
        this.hourlyDetail = null;
        await this.loadHourly();
      } catch (e) {
        this.hourlyDetail = Object.assign({}, d, { error: "Regenerate failed: " + e.message });
      } finally {
        this.hourlyRegenerating = false;
      }
    },

    aiReportGroups() {
      const groups = (this.aiReportConfig && this.aiReportConfig.groups) || [];
      const list = groups.map((g) => ({
        key: g.key,
        label: g.key === "all"
          ? (g.exclude_object_types ? "All types except " + g.exclude_object_types.join(", ") : "All types")
          : g.object_types.join(" + ") + " only",
      }));
      // No schedules configured at all -- the backend still serves an "all" report.
      return list.length ? list : [{ key: "all", label: "All types" }];
    },

    aiReportSchedules() {
      const groups = (this.aiReportConfig && this.aiReportConfig.groups) || [];
      const group = groups.find((g) => g.key === this.aiReportGroup);
      return group ? group.schedules : [];
    },

    // Switching to "Custom range" pre-fills the last 24 hours, so the pickers start from something
    // sensible rather than empty.
    aiReportFrameChanged() {
      if (this.aiReportFrame !== "custom:") return;
      const pad = (n) => String(n).padStart(2, "0");
      const local = (d) => `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`;
      const now = new Date();
      if (!this.aiReportTo) this.aiReportTo = local(now);
      if (!this.aiReportFrom) this.aiReportFrom = local(new Date(now.getTime() - 24 * 3600 * 1000));
    },

    async generateAiReport() {
      this.generatingAiReport = true;
      this.aiReportError = "";
      this.aiReportResult = "";
      try {
        const params = new URLSearchParams({
          camera: this.aiReportCamera, group: this.aiReportGroup, send: String(this.aiReportSend),
          source: this.aiReportSource,
        });
        const [kind, value] = this.aiReportFrame.split(":");
        if (kind === "custom") {
          // <input type="datetime-local"> values are the browser's local time with no offset --
          // Date parses them as local, toISOString sends an unambiguous UTC instant.
          if (!this.aiReportFrom) throw new Error("Pick a start date/time for the custom range.");
          params.set("start", new Date(this.aiReportFrom).toISOString());
          if (this.aiReportTo) params.set("end", new Date(this.aiReportTo).toISOString());
        } else if (kind === "s" && this.aiReportSchedules().some((s) => s.name === value)) {
          params.set("schedule", value);
        } else {
          params.set("hours", kind === "h" ? value : "24");
        }
        const r = await fetch(apiUrl("/reports/scheduled/preview?" + params), {
          method: "POST", headers: this._headers(),
        });
        const d = await r.json().catch(() => ({}));
        if (!r.ok) throw new Error(d.detail || `HTTP ${r.status}`);
        // The text is Telegram HTML (the LLM's own text already escaped server-side, plus a
        // <b>/<i> header) -- render it the way Telegram would, newlines as line breaks.
        this.aiReportResult = this.reportHtml(d.text);
        let meta = "Window: " + new Date(d.window_start).toLocaleString() + " – " + new Date(d.window_end).toLocaleString();
        if (d.input_info) meta += " · built from " + d.input_info;
        if (this.aiReportSend) {
          meta += d.telegram_message_id ? " · sent to Telegram" : " · Telegram send FAILED (check bot token/chat id)";
        }
        this.aiReportResultMeta = meta;
      } catch (e) {
        this.aiReportError = "Failed: " + e.message;
      } finally {
        this.generatingAiReport = false;
      }
    },

    // Each flag from /admin/overview is now {value, source, overridden_for} -- source is
    // "defaults" (profiles.yaml's defaults: section set it) or "hardcoded" (neither defaults: nor
    // any per-type override set it, so this is just config.py's last-resort literal).
    // overridden_for lists any object types whose own object_types.<label> entry sets this key to
    // a *different* value than the summarized one, so a real per-type split isn't silently hidden.
    _flagSuffix(flag) {
      let suffix = flag.source === "defaults" ? " (defaults)" : " (hardcoded default)";
      if (flag.overridden_for && flag.overridden_for.length) {
        suffix += ` -- overridden for: ${flag.overridden_for.join(", ")}`;
      }
      return suffix;
    },

    flagEntries() {
      if (!this.overview) return [];
      const f = this.overview.feature_flags;
      // A per-type override is spelled out ("on for car, person") rather than reported as the
      // global default alone, which would read as "off" for a feature that is actually running.
      const types = (flag) => (flag.overridden_for || []).join(", ");
      const boolFlag = (label, flag) => {
        const ov = types(flag);
        if (!ov) return { label, short: flag.value ? "on" : "off", ok: !!flag.value, note: "" };
        return flag.value
          ? { label, short: "on", ok: true, note: "except " + ov }
          : { label, short: "on for " + ov, ok: true, note: "off for other types" };
      };
      const modeFlag = (label, flag) => ({
        label, short: flag.value, ok: flag.value !== "none",
        note: types(flag) ? "different for " + types(flag) : "",
      });
      return [
        boolFlag("AI descriptions", f.ai_events_stage_enabled),
        boolFlag("Store event videos", f.store_video_events),
        boolFlag("Store visit videos", f.store_video_alerts),
        boolFlag("Store event images", f.store_event_images),
        modeFlag("Telegram: events", f.telegram_events_mode),
        modeFlag("Telegram: visits", f.telegram_alerts_mode),
        { label: "Scheduled reports", short: this.aiReportConfig && this.aiReportConfig.enabled ? "on" : "off",
          ok: !!(this.aiReportConfig && this.aiReportConfig.enabled), note: "" },
      ];
    },

    // Three states, not two -- `null` (never received a frigate/available message yet, e.g. right
    // after an ingest-worker restart) reads differently from a confirmed "offline", which is why
    // this isn't a plain boolean flag like the feature flags above.
    frigateAvailableText() {
      const available = this.overview && this.overview.frigate_health.available;
      if (available === true) return "Frigate: online";
      if (available === false) return "Frigate: offline";
      return "Frigate: unknown (no heartbeat received yet)";
    },
    frigateAvailableClass() {
      const available = this.overview && this.overview.frigate_health.available;
      if (available === true) return "pill-ok";
      if (available === false) return "pill-bad";
      return "pill-muted";
    },

    // Note: each flag above already reflects profiles.yaml's real effective `defaults:` value (see
    // _flagSuffix), with any per-type overrides called out inline. The "By object type" section
    // below still shows what actually happened (row counts), which is the ultimate source of truth
    // regardless of what's currently configured.

    stageList() {
      if (!this.overview) return [];
      const sc = this.overview.stage_counts;
      const stage = (table, st, counts, label, desc) => ({ key: table + st, table, stage: st, counts: counts || {}, label, desc });
      return [
        stage("raw_events", "crop", sc.raw_events.crop_status, "Snapshots", "Fetch each event's snapshot from Frigate"),
        stage("raw_events", "ai", sc.raw_events.ai_status, "AI descriptions", "Describe each snapshot with the vision model"),
        stage("raw_events", "video", sc.raw_events.video_status, "Event videos", "Download each event's clip (if enabled)"),
        stage("visits", "video", sc.visits.video_status, "Visit videos", "Download one clip per visit (if enabled)"),
        stage("visits", "summary", sc.visits.summary_status, "Visit summaries", "Summarise each visit from its events' descriptions"),
      ];
    },

    _statusOrder: ["done", "skipped", "new", "processing", "retry", "failed"],

    // Proportional segments for a stage's stacked bar, in a fixed order.
    stageSegments(counts) {
      const total = Object.values(counts || {}).reduce((a, b) => a + b, 0);
      const order = [...this._statusOrder, ...Object.keys(counts || {}).filter((k) => !this._statusOrder.includes(k))];
      return order.filter((st) => counts && counts[st]).map((st) => ({
        status: st, count: counts[st], pct: total ? (counts[st] / total) * 100 : 0,
        // The overview only spells out what needs a look; the bar shows the rest.
        important: ["new", "processing", "retry", "failed"].includes(st) || (st === "done" && Object.keys(counts).length === 1),
      }));
    },

    stageTotal(stage) {
      return Object.values(stage.counts).reduce((a, b) => a + b, 0);
    },

    stageSummary(stage) {
      const total = this.stageTotal(stage);
      if (!total) return "no work yet";
      const done = stage.counts.done || 0;
      return done ? Math.round((done / total) * 100) + "% done" : "all skipped";
    },

    stageTitle(stage) {
      return stage.label + "\n" + this.stageSegments(stage.counts).map((s) => `${this.statusWord(s.status)}: ${fmtNum(s.count)}`).join("\n");
    },

    statusWord(status) {
      return { done: "done", skipped: "skipped", new: "waiting", processing: "in progress", retry: "retrying", failed: "failed" }[status] || status;
    },

    // Overview's top strip: one tile per subsystem, levels ok / warn / bad / muted.
    statusTiles() {
      if (!this.overview) return [];
      const tiles = [];
      const fa = this.overview.frigate_health.available;
      const cams = Object.keys((this.overview.frigate_health.stats && this.overview.frigate_health.stats.cameras) || {}).length;
      tiles.push({
        key: "frigate", title: "Frigate",
        level: fa === true ? "ok" : fa === false ? "bad" : "muted",
        value: fa === true ? "Online" : fa === false ? "Offline" : "No heartbeat yet",
        sub: cams ? cams + " camera" + (cams === 1 ? "" : "s") + " reporting" : "waiting for frigate/stats",
      });
      const stages = this.stageList();
      const failed = stages.reduce((n, st) => n + (st.counts.failed || 0), 0);
      const waiting = stages.reduce((n, st) => n + (st.counts.new || 0) + (st.counts.retry || 0) + (st.counts.processing || 0), 0);
      tiles.push({
        key: "queue", title: "Processing", tab: "queue",
        level: failed ? "bad" : waiting > 500 ? "warn" : "ok",
        value: failed ? fmtNum(failed) + " failed" : "Healthy",
        sub: fmtNum(waiting) + " waiting or in progress",
      });
      const e = this.overview.embeddings;
      const total = e.sightings_total + e.visit_summaries_total;
      const missing = e.sightings_missing + e.visit_summaries_missing;
      const badIndex = this.overview.vector_index.indexes.some((i) => !i.indisvalid);
      tiles.push({
        key: "search", title: "Search index", tab: "queue",
        level: badIndex ? "bad" : missing > 0 ? "warn" : "ok",
        value: badIndex ? "Index invalid" : total ? Math.floor(((total - missing) / total) * 100) + "% embedded" : "Empty",
        sub: missing ? fmtNum(missing) + " descriptions not searchable yet" : "all descriptions searchable",
      });
      const h = this.hourly;
      const rc = this.aiReportConfig;
      tiles.push({
        key: "reports", title: "Reports", tab: "reports",
        level: !rc || !rc.enabled ? "muted" : h && h.totals && h.totals.failed ? "warn" : "ok",
        value: !rc ? "…" : rc.enabled ? "Scheduled" : "Off",
        sub: rc && rc.enabled ? this._nextSendText() : "reports: enabled is false",
      });
      const disk = this.diskUsage
        ? this.diskUsage.video_storage.bytes + this.diskUsage.video_storage_alerts.bytes + this.diskUsage.event_images_storage.bytes
        : null;
      tiles.push({
        key: "storage", title: "Storage", level: "ok",
        value: fmtBytes(this.overview.db_size.database_bytes + (disk || 0)),
        sub: "database " + fmtBytes(this.overview.db_size.database_bytes) + (disk === null ? "" : " · files " + fmtBytes(disk)),
      });
      return tiles;
    },

    _nextSendText() {
      const all = ((this.aiReportConfig && this.aiReportConfig.groups) || []).flatMap((g) => g.schedules);
      if (!all.length) return "no schedules configured";
      const next = all.map((s) => new Date(s.next_send_at)).sort((a, b) => a - b)[0];
      return "next send " + next.toLocaleString([], { weekday: "short", hour: "2-digit", minute: "2-digit" });
    },

    kpis() {
      if (!this.overview) return [];
      const rc = this.overview.row_counts;
      const oldest = this.overview.retention.oldest_available_start_ts;
      const days = oldest ? Math.max(1, Math.round((Date.now() - new Date(oldest)) / 86400000)) : null;
      return [
        { label: "events", value: fmtNum(rc.raw_events) },
        { label: "visits", value: fmtNum(rc.visits) },
        { label: "AI descriptions", value: fmtNum(rc.sightings) },
        { label: "visit summaries", value: fmtNum(rc.visit_summaries) },
        { label: "events / day (avg)", value: days ? fmtNum(Math.round(rc.raw_events / days)) : "—" },
        { label: "days of history", value: days ? fmtNum(days) : "—" },
      ];
    },

    embeddingCoverage() {
      if (!this.overview) return [];
      const e = this.overview.embeddings;
      const row = (label, total, missing) => ({ label, total, done: total - missing, pct: total ? ((total - missing) / total) * 100 : 0 });
      return [
        row("AI descriptions", e.sightings_total, e.sightings_missing),
        row("Visit summaries", e.visit_summaries_total, e.visit_summaries_missing),
      ];
    },

    // Share of the largest value in a list, for the small inline bars.
    sharePct(value, rows, field) {
      const max = Math.max(0, ...rows.map((r) => r[field] || 0));
      return max ? Math.round(((value || 0) / max) * 100) : 0;
    },

    // Combines row_counts_by_object_type/db_size_by_object_type (from /admin/overview) and
    // video_storage[_alerts]_by_object_type/event_images_storage_by_object_type (from
    // /admin/disk-usage) into one row per object type -- otherwise-separate breakdowns (Postgres
    // row counts, approximate Postgres bytes, on-disk video/event-image bytes) sharing the same
    // "object_type" key, so a reader can see everything about one type (e.g. "car") in a single
    // row instead of cross-referencing several tables by hand.
    objectTypeRows() {
      if (!this.overview) return [];
      const rc = this.overview.row_counts_by_object_type || {};
      const dbSize = this.overview.db_size_by_object_type || {};
      const diskEvents = (this.diskUsage && this.diskUsage.video_storage_by_object_type) || {};
      const diskAlerts = (this.diskUsage && this.diskUsage.video_storage_alerts_by_object_type) || {};
      const diskEventImages = (this.diskUsage && this.diskUsage.event_images_storage_by_object_type) || {};

      const types = new Set();
      const addKeys = (list) => (list || []).forEach((r) => types.add(r.object_type));
      addKeys(rc.raw_events);
      addKeys(rc.sightings);
      Object.keys(diskEvents).forEach((t) => types.add(t));
      Object.keys(diskAlerts).forEach((t) => types.add(t));
      Object.keys(diskEventImages).forEach((t) => types.add(t));

      const lookup = (list, type) => {
        const row = (list || []).find((r) => r.object_type === type);
        return row ? (row.count !== undefined ? row.count : row.bytes) : 0;
      };

      return Array.from(types).sort().map((type) => ({
        type,
        events: lookup(rc.raw_events, type),
        sightings: lookup(rc.sightings, type),
        dbBytes: lookup(dbSize.raw_events, type) + lookup(dbSize.sightings, type),
        videoBytes: (diskEvents[type] ? diskEvents[type].bytes : 0) + (diskAlerts[type] ? diskAlerts[type].bytes : 0),
        eventImageBytes: diskEventImages[type] ? diskEventImages[type].bytes : 0,
      }));
    },

    // Same idea as objectTypeRows(), grouped by camera instead -- row counts come straight from
    // /admin/overview's row_counts_by_camera (a cheap query); video/event-image bytes come from
    // /admin/disk-usage's video_storage[_alerts]_by_camera/event_images_storage_by_camera, which
    // only work because store_clip/store_visit_clip/event_images.store_event_image all write
    // under a camera-named top-level directory (no filename parsing needed, unlike the
    // by-object-type breakdown). No per-camera DB-size figure -- that would need the same
    // join-back-to-raw_events cost for every table just for a "nice to have" duplicate of the
    // totals already shown elsewhere.
    cameraRows() {
      if (!this.overview) return [];
      const rc = this.overview.row_counts_by_camera || {};
      const diskEvents = (this.diskUsage && this.diskUsage.video_storage_by_camera) || {};
      const diskAlerts = (this.diskUsage && this.diskUsage.video_storage_alerts_by_camera) || {};
      const diskEventImages = (this.diskUsage && this.diskUsage.event_images_storage_by_camera) || {};

      const cams = new Set();
      const addKeys = (list) => (list || []).forEach((r) => cams.add(r.camera));
      addKeys(rc.raw_events);
      addKeys(rc.sightings);
      Object.keys(diskEvents).forEach((c) => cams.add(c));
      Object.keys(diskAlerts).forEach((c) => cams.add(c));
      Object.keys(diskEventImages).forEach((c) => cams.add(c));

      const lookup = (list, camera) => {
        const row = (list || []).find((r) => r.camera === camera);
        return row ? row.count : 0;
      };

      return Array.from(cams).sort().map((camera) => ({
        camera,
        events: lookup(rc.raw_events, camera),
        sightings: lookup(rc.sightings, camera),
        videoBytes: (diskEvents[camera] ? diskEvents[camera].bytes : 0) + (diskAlerts[camera] ? diskAlerts[camera].bytes : 0),
        eventImageBytes: diskEventImages[camera] ? diskEventImages[camera].bytes : 0,
      }));
    },

    async checkEmbeddingBackend() {
      this.checkingEmbed = true;
      this.embedCheck = null;
      try {
        this.embedCheck = await this._get("/admin/embedding-backend/check");
      } catch (e) {
        this.embedCheck = { ok: false, detail: e.message };
      } finally {
        this.checkingEmbed = false;
      }
    },

    // Re-reads profiles.yaml from disk and validates it -- check an edit before restarting.
    async validateProfile() {
      this.validatingProfile = true;
      this.profileCheck = null;
      try {
        this.profileCheck = await this._get("/admin/profile/validate");
      } catch (e) {
        this.profileCheck = { ok: false, errors: [{ line: null, path: "", message: e.message }], warnings: [] };
      } finally {
        this.validatingProfile = false;
      }
    },

    // ---- Profile tab: profiles.yaml editor ----

    async _send(method, path, body) {
      const resp = await fetch(apiUrl(path), {
        method, headers: this._headers(), body: body === undefined ? undefined : JSON.stringify(body),
      });
      if (resp.status === 401) {
        this.logout();
        throw new Error("API key rejected");
      }
      let data = null;
      try { data = await resp.json(); } catch (e) { /* empty body */ }
      return { ok: resp.ok, status: resp.status, data };
    },

    async loadProfile() {
      this.profileError = "";
      try {
        this.profile = await this._get("/admin/profile");
        this.profileText = this.profile.text;
        this.profileShowDiff = false;
        this.validateProfileText();
        this.loadProfileVersions();
      } catch (e) {
        this.profileError = "Failed to load profiles.yaml: " + e.message;
      }
    },

    async loadProfileVersions() {
      try {
        this.profileVersions = (await this._get("/admin/profile/versions")).versions || [];
      } catch (e) {
        this.profileVersions = [];
      }
    },

    async loadProfileVersion() {
      const id = this.profileVersionPick;
      this.profileVersionPick = "";
      if (!id) return;
      if (this.profileDirty() && !confirm("Replace your unsaved changes with this version?")) return;
      try {
        const v = await this._get("/admin/profile/versions/" + id);
        this.profileText = v.content;
        this.profileNotice = `Loaded version #${v.id} (the file as it was before the save of ${new Date(v.created_at).toLocaleString()}). Review it, then Save to restore it.`;
        this.profileShowDiff = true;
        this.validateProfileText();
      } catch (e) {
        this.profileError = "Failed to load version: " + e.message;
      }
    },

    profileDirty() {
      return !!this.profile && this.profileText !== this.profile.text;
    },

    profileCanSave() {
      return !!this.profile && this.profile.writable && this.profileDirty() && !this.profileSaving
        && !this.profileRestarting && !(this.profileCheck2 && this.profileCheck2.fatal);
    },

    onProfileInput() {
      this.profileNotice = "";
      clearTimeout(this._profileTimer);
      this._profileTimer = setTimeout(() => this.validateProfileText(), 500);
    },

    async validateProfileText() {
      const seq = ++this._profileSeq;
      this.profileValidating = true;
      try {
        const r = await this._send("POST", "/admin/profile/validate", { text: this.profileText });
        if (seq !== this._profileSeq) return;  // a newer check is on its way
        if (!r.ok) throw new Error("HTTP " + r.status);
        this.profileCheck2 = r.data;
      } catch (e) {
        if (seq === this._profileSeq) this.profileError = "Validation failed: " + e.message;
      } finally {
        if (seq === this._profileSeq) this.profileValidating = false;
      }
    },

    profileValidityText() {
      const c = this.profileCheck2;
      if (!c) return this.profileValidating ? "Checking…" : "Not checked";
      if (c.fatal) return "Can't be used: " + (c.errors[0] ? (c.errors[0].line ? "line " + c.errors[0].line + " -- " : "") + "invalid YAML" : "invalid");
      const parts = [];
      if (c.errors.length) parts.push(c.errors.length + " error" + (c.errors.length > 1 ? "s" : ""));
      if (c.warnings.length) parts.push(c.warnings.length + " warning" + (c.warnings.length > 1 ? "s" : ""));
      return (parts.length ? parts.join(", ") : "Valid") + (this.profileValidating ? " · checking…" : "");
    },

    profileValidityClass() {
      const c = this.profileCheck2;
      if (!c) return "v-unknown";
      if (c.fatal || c.errors.length) return "v-bad";
      return c.warnings.length ? "v-warn" : "v-ok";
    },

    // The full multi-line message (with its caret excerpt) of a YAML syntax error.
    profileSyntaxDetail() {
      const c = this.profileCheck2;
      const e = c && c.errors.find((x) => x.syntax);
      return e ? e.message : "";
    },

    _profileIssuesByLine() {
      const map = {};
      const c = this.profileCheck2;
      if (!c) return map;
      for (const e of c.errors) if (e.line) (map[e.line] = map[e.line] || { kind: "err", msgs: [] }).msgs.push(e.syntax ? e.message.split("\n")[0] : e.message);
      for (const w of c.warnings) if (w.line) {
        const m = map[w.line] = map[w.line] || { kind: "warn", msgs: [] };
        m.msgs.push(w.message);
      }
      return map;
    },

    profileLineCount() {
      return this.profileText.split("\n").length;
    },

    profileLineClass(n) {
      const m = this._profileIssuesByLine()[n];
      return m ? "gl-" + m.kind : "";
    },

    profileLineTitle(n) {
      const m = this._profileIssuesByLine()[n];
      return m ? m.msgs.join("\n") : "";
    },

    // YAML colouring for the layer under the (transparent-text) textarea. Line-based and
    // deliberately simple: comments, keys, quoted strings, numbers/booleans, anchors/aliases.
    profileHighlighted() {
      const esc = (t) => t.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
      const issues = this._profileIssuesByLine();
      const value = (v) => {
        // split off a trailing comment (a " #" outside quotes)
        let q = null, cut = -1;
        for (let i = 0; i < v.length; i++) {
          const ch = v[i];
          if (q) { if (ch === q) q = null; continue; }
          if (ch === '"' || ch === "'") q = ch;
          else if (ch === "#" && (i === 0 || /\s/.test(v[i - 1]))) { cut = i; break; }
        }
        const body = cut >= 0 ? v.slice(0, cut) : v;
        const comment = cut >= 0 ? v.slice(cut) : "";
        const t = body.trim();
        const lead = body.slice(0, body.length - body.trimStart().length);
        const trail = body.slice(body.trimEnd().length);
        const wrap = (cls) => esc(lead) + `<span class="${cls}">${esc(t)}</span>` + esc(trail);
        let html;
        const anchor = t.match(/^([&*][\w-]+)(.*)$/);
        if (!t) html = esc(body);
        else if (/^(["']).*\1$/.test(t)) html = wrap("y-str");
        else if (/^(true|false|yes|no|on|off|null|~)$/i.test(t)) html = wrap("y-kw");
        else if (/^-?\d+(\.\d+)?$/.test(t)) html = wrap("y-num");
        else if (/^[|>][-+]?$/.test(t)) html = wrap("y-kw");
        else if (anchor) html = esc(lead) + `<span class="y-anchor">${esc(anchor[1])}</span>` + esc(anchor[2]) + esc(trail);
        else html = esc(body);
        return html + (comment ? `<span class="y-comment">${esc(comment)}</span>` : "");
      };
      return this.profileText.split("\n").map((line, i) => {
        let html;
        const m = line.match(/^(\s*)(- +)?([^\s#'"][^:#]*?|"[^"]*"|'[^']*')(:)(?=\s|$)(.*)$/);
        if (/^\s*#/.test(line)) html = `<span class="y-comment">${esc(line)}</span>`;
        else if (m) html = esc(m[1]) + (m[2] ? `<span class="y-dash">${m[2]}</span>` : "")
          + `<span class="y-key">${esc(m[3])}</span><span class="y-punct">:</span>` + value(m[5]);
        else {
          const d = line.match(/^(\s*)(- +)(.*)$/);
          html = d ? esc(d[1]) + `<span class="y-dash">${d[2]}</span>` + value(d[3]) : value(line);
        }
        const iss = issues[i + 1];
        return `<div class="hl-line${iss ? " hl-" + iss.kind : ""}">${html || "&#8203;"}</div>`;
      }).join("");
    },

    syncProfileScroll() {
      const ta = this.$refs.ta;
      this.$refs.hl.style.transform = `translate(${-ta.scrollLeft}px, ${-ta.scrollTop}px)`;
      this.$refs.gutter.scrollTop = ta.scrollTop;
    },

    onProfileKeydown(e) {
      const ta = e.target;
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "s") {
        e.preventDefault();
        if (this.profileCanSave()) this.saveProfile(false);
        return;
      }
      const start = ta.selectionStart, end = ta.selectionEnd, text = this.profileText;
      const lineStart = text.lastIndexOf("\n", start - 1) + 1;
      if (e.key === "Tab") {
        e.preventDefault();
        if (e.shiftKey || start !== end) {
          // indent / outdent every selected line by two spaces
          const blockEnd = end > start && text[end - 1] === "\n" ? end - 1 : end;
          const lines = text.slice(lineStart, blockEnd).split("\n");
          const changed = lines.map((l) => e.shiftKey ? l.replace(/^ {1,2}/, "") : "  " + l).join("\n");
          this._profileReplace(lineStart, blockEnd, changed, lineStart, lineStart + changed.length);
        } else {
          this._profileReplace(start, end, "  ", start + 2, start + 2);
        }
      } else if (e.key === "Enter" && !e.isComposing) {
        e.preventDefault();
        const line = text.slice(lineStart, start);
        let indent = line.match(/^\s*/)[0];
        if (/^\s*- /.test(line) && !/:\s*$/.test(line)) indent += "  ";  // inside a list item's mapping
        if (/:\s*(#.*)?$/.test(line) || /:\s*[|>][-+]?\s*$/.test(line)) indent += "  ";
        this._profileReplace(start, end, "\n" + indent, start + 1 + indent.length, start + 1 + indent.length);
      }
    },

    _profileReplace(from, to, insert, selStart, selEnd) {
      const ta = this.$refs.ta;
      this.profileText = this.profileText.slice(0, from) + insert + this.profileText.slice(to);
      ta.value = this.profileText;
      ta.setSelectionRange(selStart, selEnd);
      this.onProfileInput();
    },

    gotoProfileLine(line) {
      if (!line) return;
      const ta = this.$refs.ta;
      const lines = this.profileText.split("\n");
      let pos = 0;
      for (let i = 0; i < line - 1 && i < lines.length; i++) pos += lines[i].length + 1;
      ta.focus();
      ta.setSelectionRange(pos, pos + (lines[line - 1] || "").length);
      const lh = parseFloat(getComputedStyle(ta).lineHeight) || 20;
      ta.scrollTop = Math.max(0, (line - 6) * lh);
      this.syncProfileScroll();
    },

    // Line diff of the editor against the saved file: an LCS table, then unchanged runs longer
    // than 6 lines collapsed to 3 lines of context either side.
    profileDiff() {
      if (!this.profile) return [];
      const a = this.profile.text.split("\n"), b = this.profileText.split("\n");
      const n = a.length, m = b.length;
      if (n * m > 4000000) return [{ t: "gap", text: "File too large to compare." }];
      const w = m + 1, L = new Uint16Array((n + 1) * w);
      for (let i = n - 1; i >= 0; i--)
        for (let j = m - 1; j >= 0; j--)
          L[i * w + j] = a[i] === b[j] ? L[(i + 1) * w + j + 1] + 1 : Math.max(L[(i + 1) * w + j], L[i * w + j + 1]);
      const out = [];
      let i = 0, j = 0;
      while (i < n || j < m) {
        if (i < n && j < m && a[i] === b[j]) { out.push({ t: "same", a: i + 1, b: j + 1, text: a[i] }); i++; j++; }
        else if (j < m && (i >= n || L[i * w + j + 1] >= L[(i + 1) * w + j])) { out.push({ t: "add", b: j + 1, text: b[j] }); j++; }
        else { out.push({ t: "del", a: i + 1, text: a[i] }); i++; }
      }
      const res = [];
      for (let k = 0; k < out.length;) {
        if (out[k].t !== "same") { res.push(out[k++]); continue; }
        let e = k;
        while (e < out.length && out[e].t === "same") e++;
        const run = out.slice(k, e), head = k === 0 ? 0 : 3, tail = e === out.length ? 0 : 3;
        if (run.length > head + tail + 1) {
          res.push(...run.slice(0, head));
          res.push({ t: "gap", text: `··· ${run.length - head - tail} unchanged lines ···` });
          res.push(...run.slice(run.length - tail));
        } else res.push(...run);
        k = e;
      }
      return res;
    },

    revertProfile() {
      if (!confirm("Discard your unsaved changes?")) return;
      this.profileText = this.profile.text;
      this.profileNotice = "";
      this.profileShowDiff = false;
      this.validateProfileText();
    },

    async saveProfile(restart) {
      this.profileError = "";
      this.profileNotice = "";
      await this.validateProfileText();
      const c = this.profileCheck2;
      if (c && c.fatal) return;
      let allowErrors = false;
      if (c && c.errors.length) {
        if (!confirm(`profiles.yaml has ${c.errors.length} error(s). The service still starts, but those settings fall back to their defaults. Save anyway?`)) return;
        allowErrors = true;
      }
      if (restart && !confirm("Save and restart the service now? Processing pauses for a few seconds.")) return;
      this.profileSaving = true;
      try {
        const r = await this._send("PUT", "/admin/profile", {
          text: this.profileText, base_sha256: this.profile.sha256, allow_errors: allowErrors, restart,
        });
        if (r.status === 409) {
          this.profileError = "profiles.yaml was changed on disk (e.g. over SSH) after you opened it. "
            + "Copy your edits somewhere, then reload the page to load the current file.";
          return;
        }
        if (!r.ok) {
          const d = r.data && r.data.detail;
          if (d && typeof d === "object" && d.errors) { this.profileCheck2 = { ...d, differs_from_running: false }; throw new Error(d.message); }
          throw new Error(typeof d === "string" ? d : "HTTP " + r.status);
        }
        const text = this.profileText.endsWith("\n") ? this.profileText : this.profileText + "\n";
        this.profile = { ...this.profile, text, sha256: r.data.sha256, restart_needed: true };
        this.profileText = text;
        this.profileShowDiff = false;
        this.loadProfileVersions();
        if (r.data.restarting) this._waitForRestart();
        else this.profileNotice = r.data.changed ? "Saved. Restart to apply it." : "No changes to save.";
      } catch (e) {
        this.profileError = "Save failed: " + e.message;
      } finally {
        this.profileSaving = false;
      }
    },

    async restartService() {
      if (!confirm("Restart the service now? Processing pauses for a few seconds.")) return;
      const r = await this._send("POST", "/admin/restart");
      if (!r.ok) { this.profileError = "Restart failed: HTTP " + r.status; return; }
      this._waitForRestart();
    },

    // Wait for the service to go down and come back (/health is unauthenticated), then reload.
    async _waitForRestart() {
      const sleep = (ms) => new Promise((res) => setTimeout(res, ms));
      const up = async () => {
        try { return (await fetch(apiUrl("/health"), { cache: "no-store" })).ok; } catch (e) { return false; }
      };
      this.profileRestarting = "Restarting the service…";
      const t0 = Date.now();
      while (Date.now() - t0 < 10000 && await up()) await sleep(700);  // until it goes down
      this.profileRestarting = "Waiting for the service to come back…";
      while (Date.now() - t0 < 120000) {
        if (await up()) {
          await sleep(1500);
          this.profileRestarting = "";
          this.profileNotice = "Restarted with the saved profiles.yaml.";
          await this.loadProfile();
          this.refreshAll();
          return;
        }
        await sleep(1500);
      }
      this.profileRestarting = "";
      this.profileError = "The service hasn't come back after 2 minutes -- check `docker compose logs ingest-worker`. "
        + "The container needs a restart policy (restart: unless-stopped) to come back on its own.";
    },

    profileIssueText(issue) {
      if (issue.syntax) return issue.message;
      let where = issue.line ? "line " + issue.line : "";
      if (issue.path) where = where ? where + " (" + issue.path + ")" : issue.path;
      return where ? where + ": " + issue.message : issue.message;
    },

    async backfillEmbeddings() {
      this.backfilling = true;
      this.backfillResult = "";
      try {
        const r = await fetch(apiUrl("/embeddings/backfill?confirm=true&limit=200"), {
          method: "POST", headers: this._headers(),
        });
        const d = await r.json();
        this.backfillResult = `Processed ${d.sightings_processed + d.visit_summaries_processed} rows ` +
          `(${d.sightings_updated} sighting(s), ${d.visit_summaries_updated} visit summary(ies) updated). Run again if counts above are still nonzero.`;
        await this.refreshAll();
      } catch (e) {
        this.backfillResult = "Failed: " + e.message;
      } finally {
        this.backfilling = false;
      }
    },

    async reindexVector() {
      this.reindexing = true;
      this.reindexResult = "";
      try {
        const d = await this._post("/admin/vector/reindex");
        this.reindexResult = "Reindexed: " + d.reindexed.join(", ");
      } catch (e) {
        this.reindexResult = "Failed: " + e.message;
      } finally {
        this.reindexing = false;
      }
    },

    // ---- Queue manager ----

    qmStageObj() {
      return this.stageList().find((st) => st.key === this.qmStage);
    },

    qmStageLabel() {
      const st = this.qmStageObj();
      return st ? st.label : "";
    },

    qmStageCounts() {
      const st = this.qmStageObj();
      return st ? st.counts : {};
    },

    qmSetStage(key) {
      this.qmStage = key;
      this.qmResult = "";
      this.qmRefresh(0);
    },

    // From a stage's "Manage…" button: select it and scroll the manager into view.
    qmOpen(key) {
      this.qmSetStage(key);
      this.$refs.qmCard.scrollIntoView({ behavior: "smooth", block: "start" });
    },

    qmToggleStatus(key) {
      const has = this.qmStatuses.includes(key);
      this.qmStatuses = has ? this.qmStatuses.filter((k) => k !== key) : [...this.qmStatuses, key];
      this.qmResult = "";
      this.qmRefresh(0);
    },

    qmOnlySkipped() {
      return this.qmStatuses.length === 1 && this.qmStatuses[0] === "skipped";
    },

    qmStatusClass(status) {
      return { failed: "hs-failed", retry: "hs-retry", new: "qs-new", skipped: "hs-no_text", processing: "hs-processing", done: "hs-done" }[status] || "";
    },

    // Query string shared by preview and apply.
    _qmParams() {
      const st = this.qmStageObj();
      if (!st) return null;
      const p = new URLSearchParams({ table: st.table, stage: st.stage, status: this.qmStatuses.join(",") });
      if (this.qmAge === "custom") {
        if (this.qmOlderN !== null && this.qmOlderN !== "") p.set("older_than_minutes", String(Math.round(this.qmOlderN * Number(this.qmOlderUnit))));
        if (this.qmNewerN !== null && this.qmNewerN !== "") p.set("newer_than_minutes", String(Math.round(this.qmNewerN * Number(this.qmNewerUnit))));
      } else if (this.qmAge !== "any") {
        p.set("older_than_minutes", this.qmAge);
      }
      if (this.qmCamera) p.set("camera", this.qmCamera);
      if (this.qmObject) p.set("object_type", this.qmObject);
      return p;
    },

    qmRefresh(delay = 300) {
      clearTimeout(this._qmTimer);
      this._qmTimer = setTimeout(() => this._qmLoad(), delay);
    },

    async _qmLoad() {
      if (!this.qmStatuses.length) {
        this.qmPreview = null;
        this.qmError = "Choose at least one status.";
        return;
      }
      const p = this._qmParams();
      if (!p) return;  // overview not loaded yet
      const seq = ++this._qmSeq;
      this.qmLoading = true;
      try {
        const d = await this._get("/admin/queue/preview?" + p);
        if (seq !== this._qmSeq) return;
        this.qmPreview = d;
        this.qmError = "";
      } catch (e) {
        if (seq === this._qmSeq) this.qmError = "Preview failed: " + e.message;
      } finally {
        if (seq === this._qmSeq) this.qmLoading = false;
      }
    },

    // Bar lists for the preview: by status, camera and object type (only the ones that split).
    qmBreakdowns() {
      const d = this.qmPreview;
      if (!d) return [];
      const make = (title, rows, clsFor, labelFor) => {
        const max = Math.max(1, ...rows.map((r) => r.count));
        return { title, rows: rows.map((r) => ({
          key: String(r.key), label: labelFor ? labelFor(r.key) : (r.key || "—"), count: r.count,
          pct: Math.max(2, Math.round((r.count / max) * 100)), cls: clsFor ? clsFor(r.key) : "qm-fill",
        })) };
      };
      const out = [make("By status", d.by_status, (k) => "qm-fill " + this.qmStatusClass(k), (k) => this.statusWord(k))];
      if (d.by_camera.length > 1) out.push(make("By camera", d.by_camera));
      if (d.by_object.length > 1) out.push(make("By object type", d.by_object));
      return out;
    },

    async qmApply(action) {
      const d = this.qmPreview;
      if (!d || !d.count) return;
      const what = `${fmtNum(d.count)} ${this.qmStageLabel()} row${d.count === 1 ? "" : "s"}`;
      const msg = action === "retry"
        ? `Retry ${what}? They get a fresh set of attempts and are picked up on the next poll.`
          + (d.beyond_max_age ? `\n\n${fmtNum(d.beyond_max_age)} of them are past the stage's max age and won't actually be processed.` : "")
        : `Skip ${what}? They won't be processed. The rows themselves are kept, and you can retry them later from here (status "Skipped").`;
      if (!confirm(msg)) return;
      this.qmBusy = true;
      this.qmResult = "";
      try {
        const r = await this._send("POST", "/admin/queue/apply?" + this._qmParams() + "&action=" + action);
        if (!r.ok) throw new Error((r.data && r.data.detail) || "HTTP " + r.status);
        this.qmResult = `${action === "retry" ? "Requeued" : "Skipped"} ${fmtNum(r.data.changed)} row${r.data.changed === 1 ? "" : "s"}.`;
        await this.refreshAll();
        this._qmLoad();
      } catch (e) {
        this.qmResult = "Failed: " + e.message;
      } finally {
        this.qmBusy = false;
      }
    },

    async requeueFailed(table, stage) {
      const key = table + stage;
      this.requeuing = key;
      try {
        const r = await fetch(apiUrl(`/admin/queue/requeue-failed?table=${table}&stage=${stage}`), {
          method: "POST", headers: this._headers(),
        });
        const d = await r.json();
        this.requeueResult = { ...this.requeueResult, [key]: `Requeued ${d.requeued}` };
        await this.refreshAll();
      } catch (e) {
        this.requeueResult = { ...this.requeueResult, [key]: "Failed: " + e.message };
      } finally {
        this.requeuing = null;
      }
    },

    _purgeUrl(confirm) {
      const onlyMedia = !this.purgeDeleteAll;
      let url = apiUrl(`/retention/purge?older_than_days=${this.purgeDays}&confirm=${confirm}&only_media=${onlyMedia}`);
      if (onlyMedia) {
        url += `&delete_video=${this.purgeDeleteVideo}&delete_snapshots=${this.purgeDeleteSnapshots}` +
          `&delete_event_images=${this.purgeDeleteEventImages}`;
      }
      if (this.purgeObjectLabel) url += `&object_label=${encodeURIComponent(this.purgeObjectLabel)}`;
      if (this.purgeCamera) url += `&camera=${encodeURIComponent(this.purgeCamera)}`;
      return url;
    },

    async previewPurge() {
      this.purging = true;
      this.purgeResult = "";
      try {
        const r = await fetch(this._purgeUrl(false), { method: "POST", headers: this._headers() });
        this.purgePreview = await r.json();
      } catch (e) {
        this.purgeResult = "Preview failed: " + e.message;
      } finally {
        this.purging = false;
      }
    },

    async confirmPurge() {
      if (!this.purgePreview) return;
      const c = this.purgePreview.counts;
      const scopeParts = [];
      scopeParts.push(this.purgeObjectLabel ? `object type: ${this.purgeObjectLabel}` : "all object types");
      if (this.purgeCamera) scopeParts.push(`camera: ${this.purgeCamera}`);
      const scope = ` (${scopeParts.join(", ")})`;
      let ok;
      if (this.purgeDeleteAll) {
        ok = confirm(
          `This will PERMANENTLY delete ${c.raw_events} events, ${c.visits} visits, ` +
          `${c.sightings} sightings, and ${c.visit_summaries} visit summaries ` +
          `older than ${this.purgeDays} days${scope}, then rebuild the vector search index. This cannot be undone. Continue?`
        );
      } else {
        // Summarize only the categories actually checked -- an unchecked category's count still
        // shows in the preview grid below, but shouldn't be implied as "about to be cleared" here.
        const parts = [];
        if (this.purgeDeleteVideo) parts.push(`${c.raw_events_video_files + c.visits_video_files} video files`);
        if (this.purgeDeleteSnapshots) parts.push(`${c.raw_events_snapshots} event snapshots`);
        if (this.purgeDeleteEventImages) parts.push(`${c.raw_events_image_files} full-resolution event images`);
        if (parts.length === 0) {
          this.purgeResult = "Select at least one category to clear (or check \"Delete ALL\").";
          return;
        }
        ok = confirm(
          `This will clear ${parts.join(", ")} older than ${this.purgeDays} days${scope}. ` +
          `Rows and all AI analysis text are kept. This cannot be undone. Continue?`
        );
      }
      if (!ok) return;
      this.purging = true;
      try {
        const r = await fetch(this._purgeUrl(true), { method: "POST", headers: this._headers() });
        const d = await r.json();
        this.purgeResult = this.purgeDeleteAll
          ? `Deleted: ${JSON.stringify(d.counts)}` + (d.reindexed ? ` -- reindexed: ${d.reindexed.join(", ")}` : "")
          : `Cleared: ${JSON.stringify(d.counts)}`;
        this.purgePreview = null;
        await this.refreshAll();
      } catch (e) {
        this.purgeResult = "Delete failed: " + e.message;
      } finally {
        this.purging = false;
      }
    },

    // Same cookie-in-query-param trick the report UI uses -- an <img> tag can't send an
    // X-API-Key header, and these thumbnails are the whole point of previewing before deleting.
    deleteThumbnailUrl(eventId) {
      return apiUrl(`/events/${eventId}/thumbnail?api_key=${encodeURIComponent(this.apiKey)}`);
    },

    formatTs(iso) {
      try {
        return new Date(iso).toLocaleString();
      } catch {
        return iso;
      }
    },

    _deleteSelection() {
      // Only the filters, for the preview call. The confirm call sends explicit ids instead.
      const body = {};
      if (this.delCamera) body.camera = this.delCamera;
      if (this.delObjectLabel) body.object_label = this.delObjectLabel;
      if (String(this.delMaxDuration).trim() !== "") body.max_duration_seconds = Number(this.delMaxDuration);
      if (this.delStart) body.start = new Date(this.delStart).toISOString();
      if (this.delEnd) body.end = new Date(this.delEnd).toISOString();
      if (this.delAiStatus) body.ai_status = this.delAiStatus;
      if (this.delQ.trim()) body.q = this.delQ.trim();
      return body;
    },

    // A fresh preview (filters changed) resets to page 1 and drops any previous selection, since
    // it may refer to events this filter no longer matches. Paging keeps both.
    async previewDelete(keepSelection = false) {
      this.deleting = true;
      this.deleteResult = "";
      this.delLightbox = null;
      if (!keepSelection) {
        this.delPage = 0;
        this.delSelectedIds = [];
      }
      try {
        const body = this._deleteSelection();
        if (Object.keys(body).length === 0) {
          this.delPreview = null;
          this.deleteResult = "Set at least one filter -- this never matches every event by default.";
          return;
        }
        body.limit = this.delPageSize;
        body.offset = this.delPage * this.delPageSize;
        const r = await fetch(apiUrl("/events/delete"), {
          method: "POST", headers: this._headers(), body: JSON.stringify(body),
        });
        const d = await r.json();
        if (!r.ok) throw new Error(d.detail || `HTTP ${r.status}`);
        this.delPreview = d;
        // Nothing is selected by default. Deleting is irreversible, so it should take a
        // deliberate act to include a row rather than a deliberate act to spare one -- a filter
        // that matches more than you expected then costs you nothing. "Select all shown" is one
        // click away when the filter really is exactly right. Selections already made on other
        // pages are preserved.
        if (d.events === 0) this.deleteResult = "No events match those filters.";
      } catch (e) {
        this.deleteResult = "Preview failed: " + e.message;
      } finally {
        this.deleting = false;
      }
    },

    delTotalPages() {
      if (!this.delPreview || !this.delPreview.events) return 0;
      return Math.ceil(this.delPreview.events / this.delPageSize);
    },

    async delNextPage() {
      if (this.delPage + 1 >= this.delTotalPages()) return;
      this.delPage += 1;
      await this.previewDelete(true);
    },

    async delPrevPage() {
      if (this.delPage === 0) return;
      this.delPage -= 1;
      await this.previewDelete(true);
    },

    // Card click opens this; the checkbox toggles selection instead. Clicking a thumbnail to
    // silently (de)select it made the grid easy to mis-click, and gave no way to look closer at a
    // borderline event before deciding.
    delOpenPreview(row) {
      this.delLightbox = row;
    },

    delClosePreview() {
      this.delLightbox = null;
    },

    // Full-size image for the preview popup, falling back to the thumbnail endpoint's own
    // resolution chain when there's no stored full-resolution copy.
    delImageUrl(eventId) {
      return apiUrl(`/events/${eventId}/image?api_key=${encodeURIComponent(this.apiKey)}`);
    },

    delToggle(id) {
      const i = this.delSelectedIds.indexOf(id);
      if (i === -1) this.delSelectedIds.push(id);
      else this.delSelectedIds.splice(i, 1);
    },

    // Scoped to the rows currently on screen -- "Select all shown" says shown, and silently
    // clearing choices made on other pages would be worse than making the operator go back.
    delSelectAll(select) {
      if (!this.delPreview) return;
      const shown = this.delPreview.sample.map((r) => r.id);
      if (select) {
        this.delSelectedIds = [...new Set([...this.delSelectedIds, ...shown])];
      } else {
        this.delSelectedIds = this.delSelectedIds.filter((id) => !shown.includes(id));
      }
    },

    async confirmDelete() {
      const count = this.delSelectedIds.length;
      if (count === 0) return;
      const emptied = (this.delPreview && this.delPreview.visits) || 0;
      const visitNote = emptied
        ? `\n\nUp to ${emptied} visit(s) left with no events at all will also be removed.`
        : "";
      if (!confirm(
        `Permanently delete ${count} event(s), their AI analysis, and any stored images/clips?` +
        `${visitNote}\n\nThis cannot be undone.`
      )) return;
      this.deleting = true;
      this.deleteResult = "";
      try {
        // Explicit ids, not the filters -- deletes exactly what is ticked, even if a matching
        // event appeared since the preview.
        const r = await fetch(apiUrl("/events/delete"), {
          method: "POST", headers: this._headers(),
          body: JSON.stringify({ event_ids: this.delSelectedIds, confirm: true }),
        });
        const d = await r.json();
        if (!r.ok) throw new Error(d.detail || `HTTP ${r.status}`);
        const summary =
          `Deleted ${d.events} event(s), ${d.sightings} sighting(s), ` +
          `${d.visits} emptied visit(s), ${d.files_deleted} file(s).`;
        this.delSelectedIds = [];
        this.delPage = 0;
        this.refreshAll();
        // Re-preview rather than clearing: after deleting a page of a large cleanup, the next
        // batch is what you want on screen, not an empty panel to re-filter from scratch.
        await this.previewDelete();
        // Set AFTER the re-preview, not before -- previewDelete clears deleteResult on entry, so
        // assigning first meant the confirmation of what was just deleted flashed and vanished.
        this.deleteResult = summary;
      } catch (e) {
        this.deleteResult = "Delete failed: " + e.message;
      } finally {
        this.deleting = false;
      }
    },

    async generateReport() {
      this.generatingReport = true;
      this.reportError = "";
      try {
        let url = apiUrl(`/reports/generate?source=${this.reportSource}&hours=${this.reportHours}&include_image=${this.reportIncludeImage}`);
        if (this.reportObjectLabel) url += `&object_label=${encodeURIComponent(this.reportObjectLabel)}`;
        const r = await fetch(url, { headers: this._headers() });
        if (!r.ok) throw new Error(`HTTP ${r.status}`);
        const d = await r.json();
        // The endpoint returns JSON with the rendered HTML report as one field -- opening it
        // directly in the browser would just show that raw JSON, so write it into a fresh tab
        // instead so it renders as a real page (same content n8n would email/Telegram).
        const win = window.open("", "_blank");
        if (win) {
          win.document.write(d.html);
          win.document.close();
        } else {
          this.reportError = "Report generated, but the browser blocked the popup -- allow popups for this site and try again.";
        }
      } catch (e) {
        this.reportError = "Failed: " + e.message;
      } finally {
        this.generatingReport = false;
      }
    },
  };
}
