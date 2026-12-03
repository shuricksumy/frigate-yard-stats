// Yard Stats web report -- talks to this same origin's /events, /events/{id}/thumbnail,
// /events/{id}/image, /media/video/{id}. No external requests, no build step -- vanilla JS +
// Alpine.js (vendored locally in vendor/alpine.min.js).

// This page is served from /ui/, while the API it calls lives one level above it. Deriving the
// API root from the page's own location rather than hardcoding a leading "/" keeps every call
// correct both at the domain root and behind a reverse proxy serving this under a sub-path
// (Home Assistant ingress, for one) -- a leading-"/" URL would resolve against the ORIGIN and
// escape the sub-path entirely. Needs no server cooperation and no base-URL setting:
//   standalone   http://host:8080/ui/                    -> http://host:8080
//   HA ingress   https://ha/api/hassio_ingress/TOK/ui/   -> https://ha/api/hassio_ingress/TOK
// Note this relies on the page being served WITH its trailing slash, so that ".." resolves from
// /ui/ rather than from its parent -- api.py redirects /ui to /ui/ for exactly that reason.
const API_BASE = new URL("..", document.baseURI).href.replace(/\/$/, "");

// Every API URL in this file goes through here -- never write a bare "/path" into fetch() or a
// src/href, or it breaks under a sub-path deployment.
function apiUrl(path) {
  return `${API_BASE}${path}`;
}

const API_KEY_COOKIE = "api_key";
const COOKIE_MAX_AGE_SECONDS = 10 * 365 * 24 * 60 * 60; // ~10 years -- "never" isn't representable
const AUTO_REFRESH_SECONDS = 15;

// Search tab's precision dropdown -- named presets over POST /search's own max_distance param
// rather than exposing a raw cosine-distance number, since that's meaningless to a user. "High"
// is the default: without any cutoff, a query with fewer genuinely-relevant sightings than the
// requested limit still pads the result grid out with whatever's next-closest, which reads as
// "search is broken" rather than "there just isn't more to find" (confirmed in practice -- a
// small/general embedding model's false-positive distances can land within ~0.05 of true
// matches, so "no cutoff" and "very lenient cutoff" look almost identical in the noisiest cases).
// null means no filter at all (today's original, unfiltered behavior).
const SEARCH_PRECISION_OPTIONS = [
  { value: "high", label: "High precision", maxDistance: 0.45 },
  { value: "balanced", label: "Balanced", maxDistance: 0.55 },
  { value: "broad", label: "Show everything", maxDistance: null },
];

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

function eventsApp() {
  return {
    apiKey: null,
    apiKeyInput: "",
    hasApiKey: false,
    loginError: "",

    // Footer build/version info (GET /status, unauthenticated) -- fetched regardless of login
    // state, since it's purely informational and /status needs no API key.
    versionInfo: null,

    events: [],
    visits: [],
    // Semantic search results (POST /search) -- a ranked top-N list, not a paginated browse like
    // events/visits, so there's no offset/totalCount concept for this one.
    searchResults: [],
    searchError: "",
    // Distinguishes "haven't searched yet" from "searched, zero results" for the empty-state text.
    searchAttempted: false,
    viewMode: "visits",
    loading: false,
    limit: 24,
    offset: 0,
    // Total rows matching the current filters (X-Total-Count response header) -- null until the
    // first successful fetch, so totalPages()/currentPage() can tell "unknown yet" apart from
    // "zero results" instead of guessing from currentList().length < limit.
    totalCount: null,
    objectTypes: [],
    cameras: [],
    advancedSearch: false,
    // Quick time-range presets for the default view's "Time range" selector -- the advanced
    // panel's From/To date pickers override this when set (see fetchEvents/fetchVisits).
    hoursOptions: [1, 3, 6, 12, 24],
    searchPrecisionOptions: SEARCH_PRECISION_OPTIONS,

    // Off by default: a refresh every few seconds re-renders the grid under you while browsing.
    // The checkbox next to Search turns it on for watching activity live.
    autoRefreshEnabled: false,
    lastUpdated: null,
    _autoRefreshTimer: null,

    filters: {
      objectType: "all", camera: "all", aiStatus: "all", q: "",
      hours: 1, start: "", end: "", precision: "high", maxDistanceOverride: "0.5",
    },

    // Shared by resetFilters/toggleAdvancedSearch/switchView -- every one of them resets to this
    // same clean slate, just triggered by a different action. Search defaults to a 24-hour window
    // (matching POST /search's own default) rather than Events/Visits' 1-hour default -- a semantic
    // search silently scoped to the last hour returned only the closest-available-but-irrelevant
    // matches with no indication why (e.g. searching "dog" found no dog sighting in the last hour
    // and fell back to ranking car/person sightings instead), which read as broken ranking rather
    // than an invisible, overly narrow time filter.
    _defaultFilters(mode) {
      return {
        objectType: "all", camera: "all", aiStatus: "all", q: "",
        hours: mode === "search" ? 24 : 1, start: "", end: "", precision: "high", maxDistanceOverride: "0.5",
      };
    },

    lightboxEvent: null,
    lightboxMode: "video",
    // Viewer: which card of currentList() is open (null when opened some other way), zoom/pan
    // state of the media stage, the natural size of the shown image/video (for pan limits), and
    // the custom video controls' state.
    lightboxIndex: null,
    zoom: { scale: 1, x: 0, y: 0, dragging: false },
    zoomMax: 8,
    media: { w: 0, h: 0 },
    video: { playing: false, time: 0, duration: 0, rate: 1, muted: true },
    viewerHint: "",
    fullscreenSupported: !!(document.fullscreenEnabled),
    _ptrs: {},
    _gesture: null,
    _lastTap: null,
    _ptrType: "mouse",
    _tapTimer: null,
    // Array of {title, fields}, one entry per sighting -- a plain event has at most one (vehicle
    // or person), but a visit can have several: one representative per distinct object type the
    // visit grouped together (see claim_ai_batch's only_visit_representative comment in db.py),
    // e.g. a car and a person in the same visit each get their own entry here.
    lightboxGroups: [],
    // Every raw_event a visit grouped together (GET /events?visit_id=...), for the "Connected
    // events" strip -- always empty for a plain event (no visitId to fetch by). Persists across
    // drilling into one connected event after another (see lightboxVisitId below) so the strip
    // stays usable as a navigation bar between siblings, not just a one-way door out of the visit.
    lightboxConnectedEvents: [],
    // Which visit's connected-events strip is currently relevant -- distinct from
    // lightboxEvent.visitId, which is only set on the visit's own representative-event lightbox.
    // Sourced from lightboxEvent.visitId when there, or lightboxParentVisit.id when the current
    // lightbox is one of that visit's connected events (drilled in via openConnectedEvent).
    // lightboxConnectedEvents is only re-fetched when this actually changes -- clicking between
    // siblings of the SAME visit reuses what's already loaded rather than refetching every click.
    lightboxVisitId: null,
    // visit_summary_worker.py's synthesized text for this visit (string) or null -- always null
    // for a plain event, and null for a visit until that stage is enabled and has finished.
    lightboxVisitSummary: null,
    lightboxLoading: false,
    // Set when a connected event's own lightbox was opened from a visit's "Connected events"
    // strip -- a plain EventSummary has no visitId of its own, so without remembering where we
    // came from, drilling into one connected event stranded you there with no way back to the
    // visit/alert view (openVisitLightbox's own shape: {id, representative_event_id, has_video,
    // has_image, ai_status}). Null whenever the lightbox wasn't reached that way.
    lightboxParentVisit: null,

    init() {
      this.fetchVersionInfo();
      const stored = getCookie(API_KEY_COOKIE);
      if (stored) {
        this.apiKey = stored;
        this.hasApiKey = true;
        this.fetchObjectTypes();
        this.fetchCameras();
        this.refresh();
        this.startAutoRefresh();
      }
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

    // Polls the currently active view (Events or Visits) on a timer so new items show up without
    // a manual reload or clicking Search. Deliberately conservative about when it actually fires
    // (see autoRefreshTick) so it can't clobber an in-progress pagination or filter edit.
    startAutoRefresh() {
      this.stopAutoRefresh();
      if (!this.autoRefreshEnabled) return;
      this._autoRefreshTimer = setInterval(() => this.autoRefreshTick(), AUTO_REFRESH_SECONDS * 1000);
    },

    stopAutoRefresh() {
      if (this._autoRefreshTimer) {
        clearInterval(this._autoRefreshTimer);
        this._autoRefreshTimer = null;
      }
    },

    toggleAutoRefresh() {
      if (this.autoRefreshEnabled) {
        this.startAutoRefresh();
      } else {
        this.stopAutoRefresh();
      }
    },

    autoRefreshTick() {
      if (document.hidden) return; // tab not visible -- nothing to update on screen right now
      // The lightbox is shared across Events/Visits/Search -- refreshing out from under it would
      // re-render the grid behind an open popup and (on the next page load) potentially shift or
      // drop the very row being viewed. One check here covers all three tabs' popups.
      if (this.lightboxEvent) return;
      // Only the first/most-recent page -- refetching a later page could silently shift which
      // rows are shown as newer items arrive ahead of it.
      if (this.offset !== 0) return;
      // Don't clobber an in-progress filter edit (e.g. mid-typing in the search box).
      const active = document.activeElement;
      if (active && ["INPUT", "SELECT", "TEXTAREA"].includes(active.tagName)) return;
      this.refresh();
    },

    // Dispatches to whichever list is active -- lets applyFilters/prevPage/nextPage stay
    // view-agnostic instead of each needing an if/else on viewMode.
    async refresh() {
      if (this.viewMode === "visits") {
        await this.fetchVisits();
      } else if (this.viewMode === "search") {
        await this.fetchSearchResults();
      } else {
        await this.fetchEvents();
      }
    },

    switchView(mode) {
      if (this.viewMode === mode) return;
      this.viewMode = mode;
      this.offset = 0;
      // A filter set in one view (an Events-only field, or even a shared one like q) otherwise
      // kept applying on the next fetch after switching -- same class of confusion the advanced/
      // simple mode toggle already resets for (see toggleAdvancedSearch). A clean slate on every
      // tab switch is simpler than reasoning about which values are still meaningful in the new view.
      this.filters = this._defaultFilters(mode);
      this.searchResults = [];
      this.searchAttempted = false;
      this.searchError = "";
      this.refresh();
    },

    currentList() {
      if (this.viewMode === "visits") return this.visits;
      if (this.viewMode === "search") return this.searchResults;
      return this.events;
    },

    currentPage() {
      return Math.floor(this.offset / this.limit) + 1;
    },

    // 1 while totalCount hasn't come back yet (or is 0) -- always at least one page, matching
    // currentPage()'s own floor of 1.
    totalPages() {
      if (!this.totalCount) return 1;
      return Math.max(1, Math.ceil(this.totalCount / this.limit));
    },

    hasNextPage() {
      if (this.totalCount === null) return this.currentList().length >= this.limit;
      return this.offset + this.limit < this.totalCount;
    },

    async fetchObjectTypes() {
      // Frigate's object labels aren't fixed (depends on your model/config) -- the Type dropdown
      // is populated from the server's OBJECT_TYPES config instead of being hardcoded here.
      try {
        const resp = await fetch(apiUrl("/object-types"), { headers: { "X-API-Key": this.apiKey } });
        if (!resp.ok) return;
        const data = await resp.json();
        this.objectTypes = data.object_types || [];
      } catch (err) {
        console.error(err);
      }
    },

    async fetchCameras() {
      // Unlike Type (a manually-maintained env var), the Camera dropdown is populated from
      // whatever cameras actually have data -- see db.get_distinct_cameras' own comment for why.
      try {
        const resp = await fetch(apiUrl("/cameras"), { headers: { "X-API-Key": this.apiKey } });
        if (!resp.ok) return;
        const data = await resp.json();
        this.cameras = data.cameras || [];
      } catch (err) {
        console.error(err);
      }
    },

    async saveApiKey() {
      // Validate by actually calling the API rather than trusting the input blindly -- a wrong
      // key should surface immediately, not on the first silent 401 later.
      this.loginError = "";
      const candidate = this.apiKeyInput.trim();
      if (!candidate) return;
      const ok = await this.testApiKey(candidate);
      if (!ok) {
        this.loginError = "That key was rejected by the server.";
        return;
      }
      setCookie(API_KEY_COOKIE, candidate, COOKIE_MAX_AGE_SECONDS);
      this.apiKey = candidate;
      this.hasApiKey = true;
      this.apiKeyInput = "";
      this.fetchObjectTypes();
      this.fetchCameras();
      this.refresh();
      this.startAutoRefresh();
    },

    logout() {
      clearCookie(API_KEY_COOKIE);
      this.apiKey = null;
      this.hasApiKey = false;
      this.events = [];
      this.stopAutoRefresh();
    },

    async testApiKey(key) {
      try {
        const resp = await fetch(apiUrl("/events?limit=1"), { headers: { "X-API-Key": key } });
        return resp.ok;
      } catch {
        return false;
      }
    },

    applyFilters() {
      // AI status is a per-raw_event concept fetchVisits() intentionally ignores (see there) and
      // is hidden entirely while on the Visits tab (see index.html), but a value can still be
      // left over from before a tab switch in edge cases -- auto-switching to Events when one is
      // actually set makes Search take effect instead of silently doing nothing. q (Search AI
      // analysis) is excluded here since GET /visits now supports it directly.
      const usesEventsOnlyFilter = !!(this.filters.aiStatus && this.filters.aiStatus !== "all");
      if (this.viewMode === "visits" && usesEventsOnlyFilter) {
        this.viewMode = "events";
      }
      this.offset = 0;
      this.refresh();
    },

    resetFilters() {
      this.filters = this._defaultFilters(this.viewMode);
      this.advancedSearch = false;
      this.applyFilters();
    },

    // Switching modes without resetting left stale advanced-only values (From/To, Type, ...)
    // in effect but invisible once their fields hid again -- e.g. leaving From/To set after
    // going back to simple mode silently overrode the reappeared Time range preset with no
    // indication why. Resetting on every toggle (either direction) avoids that class of
    // confusion entirely rather than only patching the one Time-range/From-To case.
    toggleAdvancedSearch() {
      this.advancedSearch = !this.advancedSearch;
      this.filters = this._defaultFilters(this.viewMode);
      this.applyFilters();
    },

    prevPage() {
      this.offset = Math.max(0, this.offset - this.limit);
      this.refresh();
    },

    nextPage() {
      this.offset += this.limit;
      this.refresh();
    },

    async fetchEvents() {
      this.loading = true;
      try {
        const q = String(this.filters.q || "").trim();
        const params = new URLSearchParams({
          limit: String(this.limit),
          offset: String(this.offset),
        });
        if (this.filters.objectType && this.filters.objectType !== "all") {
          params.set("object_type", this.filters.objectType);
        }
        if (this.filters.camera && this.filters.camera !== "all") {
          params.set("camera", this.filters.camera);
        }
        if (this.filters.aiStatus && this.filters.aiStatus !== "all") {
          params.set("ai_status", this.filters.aiStatus);
        }
        if (q) {
          params.set("q", q);
        }
        // The time window still applies alongside q -- a search only looks within the
        // currently selected range, same as every other filter, rather than spanning your
        // whole history regardless of what's selected.
        if (this.filters.start || this.filters.end) {
          // Advanced panel's custom From/To overrides the quick "Time range" preset when set.
          if (this.filters.start) params.set("start", new Date(this.filters.start).toISOString());
          if (this.filters.end) params.set("end", new Date(this.filters.end).toISOString());
        } else {
          params.set("hours", String(this.filters.hours));
        }

        const resp = await fetch(apiUrl(`/events?${params.toString()}`), {
          headers: { "X-API-Key": this.apiKey },
        });
        if (resp.status === 401) {
          this.logout();
          return;
        }
        if (!resp.ok) throw new Error(`GET /events failed: ${resp.status}`);
        this.events = await resp.json();
        const totalHeader = resp.headers.get("X-Total-Count");
        this.totalCount = totalHeader !== null ? Number(totalHeader) : null;
        this.lastUpdated = new Date();
      } catch (err) {
        console.error(err);
        this.events = [];
        this.totalCount = null;
      } finally {
        this.loading = false;
      }
    },

    async fetchVisits() {
      // Comparison view alongside fetchEvents -- one card per Frigate review/alert segment
      // (visit) instead of one per raw_event, so duplicate det_ids from tracker re-ID/label
      // flicker collapse into a single card. start/end/objectType/camera/q carry over from the
      // filter bar -- aiStatus is a per-raw_event concept that doesn't compose cleanly with a
      // grouped view, so this view intentionally ignores it rather than half-applying it (and is
      // hidden entirely in this view -- see index.html).
      this.loading = true;
      try {
        const q = String(this.filters.q || "").trim();
        const params = new URLSearchParams({
          limit: String(this.limit),
          offset: String(this.offset),
        });
        if (this.filters.objectType && this.filters.objectType !== "all") {
          params.set("object_type", this.filters.objectType);
        }
        if (this.filters.camera && this.filters.camera !== "all") {
          params.set("camera", this.filters.camera);
        }
        if (q) {
          params.set("q", q);
        }
        // Same as fetchEvents -- the time window still applies alongside q rather than a search
        // spanning your whole history regardless of what's selected.
        if (this.filters.start || this.filters.end) {
          if (this.filters.start) params.set("start", new Date(this.filters.start).toISOString());
          if (this.filters.end) params.set("end", new Date(this.filters.end).toISOString());
        } else {
          params.set("hours", String(this.filters.hours));
        }

        const resp = await fetch(apiUrl(`/visits?${params.toString()}`), {
          headers: { "X-API-Key": this.apiKey },
        });
        if (resp.status === 401) {
          this.logout();
          return;
        }
        if (!resp.ok) throw new Error(`GET /visits failed: ${resp.status}`);
        this.visits = await resp.json();
        const totalHeader = resp.headers.get("X-Total-Count");
        this.totalCount = totalHeader !== null ? Number(totalHeader) : null;
        this.lastUpdated = new Date();
      } catch (err) {
        console.error(err);
        this.visits = [];
        this.totalCount = null;
      } finally {
        this.loading = false;
      }
    },

    // Semantic search over both sightings (events) and visit_summaries (visits), server-embedded
    // (POST /search -- the browser can't call the embedding backend directly). Reuses the same
    // filter bar as Events/Visits (filters.q is the query text here, plus Time range/From-To/
    // Type), but there's no pagination -- this is a ranked top-N grid, not a browsable list, so
    // offset/totalCount don't apply and are left untouched.
    async fetchSearchResults() {
      const query = String(this.filters.q || "").trim();
      this.searchAttempted = true;
      this.searchError = "";
      if (!query) {
        // Nothing typed yet -- don't fire a request (and don't show "no results" for a search
        // that never ran); switching tabs alone shouldn't trigger a network call either.
        this.searchResults = [];
        this.searchAttempted = false;
        return;
      }
      this.loading = true;
      try {
        const body = { query, limit: this.limit };
        if (this.filters.objectType && this.filters.objectType !== "all") {
          body.object_types = [this.filters.objectType];
        }
        if (this.filters.camera && this.filters.camera !== "all") {
          body.camera = this.filters.camera;
        }
        // Advanced mode's exact-value override wins over the simple Precision preset -- the preset
        // is coarse on purpose (three named steps), but a user comparing results across borderline
        // cases (e.g. a cutoff of 0.45 vs. 0.46) wants finer control than three buckets offer.
        // Gated on advancedSearch itself (not just whether the field has a value) so the field's
        // own default (0.5, prefilled the moment advanced mode opens) never silently overrides the
        // simple/default search experience while the advanced panel isn't even shown.
        const override = this.advancedSearch ? String(this.filters.maxDistanceOverride || "").trim() : "";
        if (override !== "" && !Number.isNaN(Number(override))) {
          body.max_distance = Number(override);
        } else {
          const precisionOption = SEARCH_PRECISION_OPTIONS.find((p) => p.value === this.filters.precision);
          if (precisionOption && precisionOption.maxDistance !== null) {
            body.max_distance = precisionOption.maxDistance;
          }
        }
        // Same From/To-overrides-preset precedence fetchEvents/fetchVisits already use.
        if (this.filters.start || this.filters.end) {
          if (this.filters.start) body.start = new Date(this.filters.start).toISOString();
          if (this.filters.end) body.end = new Date(this.filters.end).toISOString();
        } else {
          body.hours = Number(this.filters.hours);
        }

        const resp = await fetch(apiUrl("/search"), {
          method: "POST",
          headers: { "X-API-Key": this.apiKey, "Content-Type": "application/json" },
          body: JSON.stringify(body),
        });
        if (resp.status === 401) {
          this.logout();
          return;
        }
        if (!resp.ok) {
          const detail = await resp.json().catch(() => null);
          throw new Error((detail && detail.detail) || `POST /search failed: ${resp.status}`);
        }
        const data = await resp.json();
        this.searchResults = data.results;
        this.lastUpdated = new Date();
      } catch (err) {
        console.error(err);
        this.searchResults = [];
        this.searchError = err.message || "Search failed.";
      } finally {
        this.loading = false;
      }
    },

    // Rough, human-friendly stand-in for cosine distance on a search result card -- not a
    // calibrated probability, just 1-distance clamped to [0, 100] so a result reads as "closer to
    // 100% = closer match" without exposing the raw distance number, which means nothing to a
    // user unfamiliar with the embedding space. The full distance is still available via the
    // badge's title tooltip for anyone who wants the exact number.
    matchPercent(distance) {
      return Math.max(0, Math.min(100, Math.round((1 - distance) * 100)));
    },

    // Whether a card is worth opening the lightbox for -- media (image/video) obviously qualifies,
    // but a row whose media was cleared by a retention purge (only_media mode keeps the row and
    // every text field, just clears crop_image_base64/video_path) still has its AI analysis
    // description worth reading, and previously had no way to reach it at all once
    // has_image/has_video both went false. Shared by Events/Visits/Search's card click handlers.
    isOpenable(row) {
      return !!(row.has_image || row.has_video || row.ai_status === "done");
    },

    // Routes a clicked search result into the same shared lightbox Events/Visits already use --
    // same {id, visitId, has_video, has_image, ai_status} shape openVisitLightbox builds below,
    // just sourced from the search result row instead of a VisitSummary/EventSummary (POST
    // /search already returns these fields for exactly this reason -- see db.py's
    // semantic_search_combined).
    openSearchResult(result) {
      if (result.kind === "visit") {
        this.openLightbox({
          id: result.id, visitId: result.id,
          has_video: result.has_video, has_image: result.has_image,
          ai_status: result.ai_status,
        });
      } else {
        this.openLightbox({
          id: result.id, has_video: result.has_video, has_image: result.has_image,
          ai_status: result.ai_status,
        });
      }
    },

    openVisitLightbox(visit) {
      // Reuses the existing per-event lightbox on the visit's representative (earliest-linked)
      // raw_event for the image/AI-analysis side -- but a visit's own video (STORE_VIDEO_ALERTS)
      // is a completely separate file from anything on that raw_event, so visitId is carried
      // alongside id and lightboxVideoUrl() picks the right endpoint based on which is set.
      this.openLightbox({
        id: visit.representative_event_id,
        visitId: visit.id,
        has_video: visit.has_video,
        has_image: visit.has_image,
        ai_status: visit.ai_status,
      });
    },

    // Opens a connected event's own lightbox (clicked from a visit's "Connected events" strip),
    // remembering the visit we came from first -- a plain EventSummary has no visitId of its own,
    // so without this the connected-events strip (and the whole visit context) was gone the
    // moment you drilled into one, with no way back to the alert you started from. Stored in the
    // same shape openVisitLightbox expects so "back" is just calling that again.
    openConnectedEvent(ev) {
      const current = this.lightboxEvent;
      if (current && current.visitId) {
        this.lightboxParentVisit = {
          id: current.visitId,
          representative_event_id: current.id,
          has_video: current.has_video,
          has_image: current.has_image,
          ai_status: current.ai_status,
        };
      }
      this.openLightbox(ev);
    },

    backToVisit() {
      const visit = this.lightboxParentVisit;
      if (!visit) return;
      this.lightboxParentVisit = null;
      this.openVisitLightbox(visit);
    },

    thumbnailUrl(eventId, full = false) {
      const path = full ? apiUrl(`/events/${eventId}/image`) : apiUrl(`/events/${eventId}/thumbnail`);
      return `${path}?api_key=${encodeURIComponent(this.apiKey)}`;
    },

    // Visits get their own image endpoints -- falls back to the representative event's own
    // crop server-side (see GET /visits/{id}/thumbnail|image), not something the UI branches on.
    visitThumbnailUrl(visitId, full = false) {
      const path = full ? apiUrl(`/visits/${visitId}/image`) : apiUrl(`/visits/${visitId}/thumbnail`);
      return `${path}?api_key=${encodeURIComponent(this.apiKey)}`;
    },

    videoUrl(eventId) {
      return apiUrl(`/media/video/${eventId}?api_key=${encodeURIComponent(this.apiKey)}`);
    },

    visitVideoUrl(visitId) {
      return apiUrl(`/media/video/visit/${visitId}?api_key=${encodeURIComponent(this.apiKey)}`);
    },

    // The lightbox is shared between the Events and Visits views -- lightboxEvent.visitId is
    // only set when opened from a visit card, in which case its video (if any) lives under a
    // completely separate visit-video endpoint, not the per-event one.
    lightboxVideoUrl() {
      const e = this.lightboxEvent;
      if (!e) return "";
      return e.visitId ? this.visitVideoUrl(e.visitId) : this.videoUrl(e.id);
    },

    // Same visitId branch as lightboxVideoUrl, for the still-image side of the lightbox.
    lightboxImageUrl() {
      const e = this.lightboxEvent;
      if (!e) return "";
      return e.visitId ? this.visitThumbnailUrl(e.visitId, true) : this.thumbnailUrl(e.id, true);
    },

    // Points at whichever of video/image is actually being shown right now (same lightboxMode
    // logic as the toggle buttons) -- the download button always saves what's on screen, not a
    // fixed choice between them.
    lightboxDownloadUrl() {
      const e = this.lightboxEvent;
      if (!e) return "";
      const showingVideo = e.has_video && this.lightboxMode === "video";
      return showingVideo ? this.lightboxVideoUrl() : this.lightboxImageUrl();
    },

    lightboxDownloadFilename() {
      const e = this.lightboxEvent;
      if (!e) return "";
      const label = e.visitId ? `visit-${e.visitId}` : `event-${e.id}`;
      const showingVideo = e.has_video && this.lightboxMode === "video";
      return `${label}.${showingVideo ? "mp4" : "jpg"}`;
    },

    async openLightbox(event) {
      this.lightboxEvent = event;
      this._viewerReset();
      document.body.classList.add("viewer-open");
      this._maybeHint();
      // Default to video when available, the still image as a last resort. The toggle buttons
      // (shown whenever both are available) let you switch between them freely.
      this.lightboxMode = event.has_video ? "video" : "image";
      this.lightboxGroups = [];
      this.lightboxVisitSummary = null;

      // event.visitId is only set on the visit's own representative-event lightbox; a connected
      // event opened via openConnectedEvent has none of its own, so fall back to
      // lightboxParentVisit (set by openConnectedEvent just before calling this) to keep treating
      // it as part of the same visit's navigation context.
      const visitId = event.visitId || (this.lightboxParentVisit && this.lightboxParentVisit.id) || null;
      if (visitId !== this.lightboxVisitId) {
        // Actually switching visit context (opened from the grid/search, or a different visit
        // entirely) -- whatever was loaded belongs to a different visit now, so drop it rather
        // than briefly showing a stale strip from before the fetch below completes.
        this.lightboxConnectedEvents = [];
        this.lightboxVisitId = visitId;
      }

      // A visit's own ai_status (event.ai_status) only reflects its single earliest-linked
      // event -- a second, different-object-type event in the same visit can still be
      // analyzed (or still pending) independently of that one, so the visit branch always
      // fetches rather than gating on it. A plain event has exactly one status, so that gate
      // still applies there.
      if (!event.visitId && event.ai_status !== "done") {
        if (visitId && this.lightboxConnectedEvents.length === 0) await this.fetchConnectedEvents(visitId);
        return;
      }
      // The AI analysis result (plate, color, description) isn't in the list response -- keeps
      // GET /events / GET /visits light -- so fetch it only when actually opening an item.
      this.lightboxLoading = true;
      try {
        if (event.visitId) {
          // Sightings and connected-events are independent fetches -- run them in parallel rather
          // than one after the other, since neither depends on the other's result.
          const [sightingsResp] = await Promise.all([
            fetch(apiUrl(`/visits/${event.visitId}/sightings`), { headers: { "X-API-Key": this.apiKey } }),
            this.fetchConnectedEvents(event.visitId),
          ]);
          if (sightingsResp.ok) {
            const data = await sightingsResp.json();
            this.lightboxGroups = data.sightings.map((s) => ({
              title: this.titleCase(s.object_label), fields: this.sightingFields(s),
            }));
            this.lightboxVisitSummary = data.visit_summary ? data.visit_summary.summary : null;
          }
        } else {
          const resp = await fetch(apiUrl(`/events/${event.id}`), { headers: { "X-API-Key": this.apiKey } });
          if (resp.ok) {
            const d = await resp.json();
            if (d.sighting) {
              this.lightboxGroups.push({
                title: this.titleCase(d.sighting.object_label), fields: this.sightingFields(d.sighting),
              });
            }
          }
          // Drilling into a connected event that's already loaded in the strip doesn't need a
          // refetch (visitId === lightboxVisitId, list untouched above) -- this only fires the
          // first time a visit's connected events are loaded via one of its own siblings.
          if (visitId && this.lightboxConnectedEvents.length === 0) await this.fetchConnectedEvents(visitId);
        }
      } catch (err) {
        console.error(err);
      } finally {
        this.lightboxLoading = false;
      }
    },

    // Earliest-first -- GET /events itself orders newest-first for normal browsing, but reading a
    // visit's connected events chronologically (what happened, in order) reads more naturally than
    // newest-first for this specific strip.
    async fetchConnectedEvents(visitId) {
      try {
        const resp = await fetch(apiUrl(`/events?visit_id=${visitId}&has_media=false&limit=50`), {
          headers: { "X-API-Key": this.apiKey },
        });
        if (resp.ok) this.lightboxConnectedEvents = (await resp.json()).reverse();
      } catch (err) {
        console.error(err);
      }
    },

    closeLightbox() {
      if (document.fullscreenElement) document.exitFullscreen().catch(() => {});
      document.body.classList.remove("viewer-open");
      this.lightboxIndex = null;
      this.lightboxEvent = null;
      this.lightboxGroups = [];
      this.lightboxConnectedEvents = [];
      this.lightboxVisitSummary = null;
      this.lightboxParentVisit = null;
      this.lightboxVisitId = null;
    },

    // ---- Viewer: open by list position, step through the list ----

    // Opens card i of the current view's list (Events/Visits/Search), remembering the position so
    // the viewer can step to the previous/next card.
    openAt(i) {
      const item = this.currentList()[i];
      if (!item) return;
      this.lightboxIndex = i;
      this.lightboxParentVisit = null;
      if (this.viewMode === "visits") this.openVisitLightbox(item);
      else if (this.viewMode === "search") this.openSearchResult(item);
      else this.openLightbox(item);
    },

    _viewerNeighbour(dir) {
      if (this.lightboxIndex === null) return null;
      const list = this.currentList();
      for (let j = this.lightboxIndex + dir; j >= 0 && j < list.length; j += dir) {
        if (this.isOpenable(list[j])) return j;
      }
      return null;
    },

    viewerHasPrev() { return this._viewerNeighbour(-1) !== null; },
    viewerHasNext() { return this._viewerNeighbour(1) !== null; },

    viewerStep(dir) {
      const j = this._viewerNeighbour(dir);
      if (j !== null) this.openAt(j);
    },

    // The card the viewer was opened from (for its title), or the drilled-into connected event.
    _viewerItem() {
      if (!this.lightboxParentVisit && this.lightboxIndex !== null) {
        const item = this.currentList()[this.lightboxIndex];
        if (item) return item;
      }
      return this.lightboxEvent || {};
    },

    viewerTitle() {
      const it = this._viewerItem();
      const what = String(it.object_label || it.objects || (this.lightboxEvent && this.lightboxEvent.visitId ? "visit" : "event"))
        .split(",").map((s) => s.trim()).filter(Boolean).join(", ");
      const cam = it.camera || it.cameras;
      return cam ? `${what} · ${cam}` : what;
    },

    viewerSubtitle() {
      const it = this._viewerItem();
      if (!it.start_ts) return "";
      return it.end_ts ? this.formatTsWithDuration(it.start_ts, it.end_ts) : this.formatTs(it.start_ts);
    },

    setViewerMode(mode) {
      if (this.lightboxMode === mode) return;
      this.lightboxMode = mode;
      this._viewerReset();
    },

    _viewerReset() {
      this.zoom = { scale: 1, x: 0, y: 0, dragging: false };
      this.media = { w: 0, h: 0 };
      this.video = { playing: false, time: 0, duration: 0, rate: 1, muted: true };
      this._ptrs = {};
      this._gesture = null;
    },

    // A short gesture hint the first few times the viewer opens.
    _maybeHint() {
      const seen = Number(localStorage.getItem("viewerHintSeen") || 0);
      if (seen >= 3) return;
      localStorage.setItem("viewerHintSeen", String(seen + 1));
      const touch = window.matchMedia("(pointer: coarse)").matches;
      this.viewerHint = touch ? "Pinch or double-tap to zoom · swipe for next" : "Scroll or double-click to zoom · ←/→ for next";
      setTimeout(() => { this.viewerHint = ""; }, 2600);
    },

    toggleFullscreen() {
      if (document.fullscreenElement) document.exitFullscreen().catch(() => {});
      else this.$refs.viewer.requestFullscreen().catch(() => {});
    },

    viewerKey(e) {
      const tag = (e.target && e.target.tagName) || "";
      if ((tag === "INPUT" && e.target.type !== "range") || tag === "TEXTAREA" || tag === "SELECT") return;
      const k = e.key;
      if (k === "Escape") {
        if (document.fullscreenElement) return;  // the browser leaves full screen first
        if (this.zoom.scale > 1.01) this.zoomReset(); else this.closeLightbox();
      } else if (k === "ArrowLeft") { this.viewerStep(-1); }
      else if (k === "ArrowRight") { this.viewerStep(1); }
      else if (k === "+" || k === "=") { this.zoomBy(1.5); }
      else if (k === "-" || k === "_") { this.zoomBy(1 / 1.5); }
      else if (k === "0") { this.zoomReset(); }
      else if (k === "f" || k === "F") { if (this.fullscreenSupported) this.toggleFullscreen(); }
      else if (k === " " || k === "k") {
        if (this.lightboxMode === "video" && this.lightboxEvent && this.lightboxEvent.has_video) this.videoToggle();
        else return;
      } else return;
      e.preventDefault();
    },

    // ---- Viewer: zoom and pan ----
    // The zoom layer covers the whole stage and is transformed with translate(x, y) scale(s)
    // around its top-left corner; the media inside is letterboxed (object-fit: contain), so pan
    // limits are computed from the media's displayed box, not the stage.

    _stageSize() {
      const r = this.$refs.stage.getBoundingClientRect();
      return { W: r.width, H: r.height, left: r.left, top: r.top };
    },

    _contentBox() {
      const { W, H } = this._stageSize();
      const { w, h } = this.media;
      if (!w || !h) return { W, H, cw: W, ch: H, ox: 0, oy: 0 };
      const fit = Math.min(W / w, H / h);
      const cw = w * fit, ch = h * fit;
      return { W, H, cw, ch, ox: (W - cw) / 2, oy: (H - ch) / 2 };
    },

    zoomClamp() {
      const z = this.zoom;
      if (z.scale <= 1.001) { z.scale = 1; z.x = 0; z.y = 0; return; }
      const { W, H, cw, ch, ox, oy } = this._contentBox();
      const axis = (t, L, c, o) => (c * z.scale <= L
        ? (L - c * z.scale) / 2 - o * z.scale
        : Math.min(-o * z.scale, Math.max(L - (o + c) * z.scale, t)));
      z.x = axis(z.x, W, cw, ox);
      z.y = axis(z.y, H, ch, oy);
    },

    // Zoom to `scale`, keeping stage point (px, py) fixed under the finger/cursor.
    zoomAt(px, py, scale) {
      const z = this.zoom;
      const ns = Math.min(this.zoomMax, Math.max(1, scale));
      z.x = px - (px - z.x) * (ns / z.scale);
      z.y = py - (py - z.y) * (ns / z.scale);
      z.scale = ns;
      this.zoomClamp();
    },

    zoomBy(factor) {
      const { W, H } = this._stageSize();
      this.zoomAt(W / 2, H / 2, this.zoom.scale * factor);
    },

    zoomReset() {
      this.zoom.scale = 1;
      this.zoomClamp();
    },

    _stagePoint(e) {
      const { left, top } = this._stageSize();
      return { x: e.clientX - left, y: e.clientY - top };
    },

    // Mouse double-click only: a touch double-tap is detected in stageUp, and the browser's own
    // dblclick that follows it would otherwise toggle the zoom straight back.
    zoomToggleAt(e) {
      if (this._ptrType !== "mouse") return;
      clearTimeout(this._tapTimer);
      if (this.zoom.scale > 1.01) { this.zoomReset(); return; }
      const p = this._stagePoint(e);
      this.zoomAt(p.x, p.y, 2.5);
    },

    zoomTransform() {
      const z = this.zoom;
      return `transform: translate(${z.x}px, ${z.y}px) scale(${z.scale});`
        + (z.dragging ? "" : "transition: transform 0.18s ease-out;");
    },

    stageWheel(e) {
      if (!this.media.w) return;
      const p = this._stagePoint(e);
      // Trackpad pinch arrives as ctrl+wheel with small deltas; a mouse wheel with large ones.
      const factor = Math.exp(-e.deltaY * (e.ctrlKey ? 0.01 : 0.0022));
      this.zoom.dragging = true;  // no easing while the wheel streams events
      this.zoomAt(p.x, p.y, this.zoom.scale * factor);
      clearTimeout(this._wheelTimer);
      this._wheelTimer = setTimeout(() => { this.zoom.dragging = false; }, 120);
    },

    // Pointer gestures: two fingers pinch-zoom; one finger pans when zoomed, otherwise swipes
    // (left/right = next/previous card, down = close); taps: double = zoom toggle, single on a
    // video = play/pause.
    stageDown(e) {
      if (e.button > 0 || e.target.closest("button, a, input")) return;
      // A new first finger starts a fresh gesture: drop pointers whose "up" got lost (e.g. one
      // finger lifted outside the stage after a pinch), or the next tap would count as a pinch.
      if (e.isPrimary) this._ptrs = {};
      this._ptrType = e.pointerType || "mouse";
      this.$refs.stage.setPointerCapture(e.pointerId);
      const p = this._stagePoint(e);
      this._ptrs[e.pointerId] = p;
      const pts = Object.values(this._ptrs);
      const z = this.zoom;
      if (pts.length === 2) {
        const [a, b] = pts;
        this._gesture = {
          type: "pinch", d0: Math.hypot(a.x - b.x, a.y - b.y) || 1,
          m0: { x: (a.x + b.x) / 2, y: (a.y + b.y) / 2 }, s0: z.scale, x0: z.x, y0: z.y, moved: true,
        };
      } else if (pts.length === 1) {
        this._gesture = { type: "drag", sx: p.x, sy: p.y, x0: z.x, y0: z.y, moved: false, t: Date.now() };
      }
    },

    stageMove(e) {
      if (!(e.pointerId in this._ptrs) || !this._gesture) return;
      const p = this._stagePoint(e);
      this._ptrs[e.pointerId] = p;
      const g = this._gesture, z = this.zoom;
      if (g.type === "pinch") {
        const pts = Object.values(this._ptrs);
        if (pts.length < 2) return;
        const [a, b] = pts;
        const d = Math.hypot(a.x - b.x, a.y - b.y);
        const m = { x: (a.x + b.x) / 2, y: (a.y + b.y) / 2 };
        const ns = Math.min(this.zoomMax, Math.max(1, g.s0 * d / g.d0));
        z.x = m.x - (g.m0.x - g.x0) * (ns / g.s0);
        z.y = m.y - (g.m0.y - g.y0) * (ns / g.s0);
        z.scale = ns;
        z.dragging = true;
        this.zoomClamp();
        return;
      }
      const dx = p.x - g.sx, dy = p.y - g.sy;
      if (Math.abs(dx) + Math.abs(dy) > 6) g.moved = true;
      if (z.scale > 1.01 && g.moved) {
        z.x = g.x0 + dx;
        z.y = g.y0 + dy;
        z.dragging = true;
        this.zoomClamp();
      }
    },

    stageUp(e) {
      if (!(e.pointerId in this._ptrs)) return;
      const p = this._stagePoint(e);
      delete this._ptrs[e.pointerId];
      const g = this._gesture;
      const left = Object.values(this._ptrs);
      if (g && g.type === "pinch") {
        // One finger still down: continue as a pan from where it is now.
        this._gesture = left.length === 1
          ? { type: "drag", sx: left[0].x, sy: left[0].y, x0: this.zoom.x, y0: this.zoom.y, moved: true, t: Date.now() }
          : null;
        if (!left.length) this.zoom.dragging = false;
        return;
      }
      this._gesture = null;
      this.zoom.dragging = false;
      if (!g) return;
      const dx = p.x - g.sx, dy = p.y - g.sy;
      if (g.moved) {
        if (this.zoom.scale <= 1.01) {
          if (Math.abs(dx) > 60 && Math.abs(dx) > Math.abs(dy) * 1.3) this.viewerStep(dx < 0 ? 1 : -1);
          else if (dy > 90 && dy > Math.abs(dx) * 1.3) this.closeLightbox();
        }
        return;
      }
      // A tap: two within 300 ms (and close together) zoom; a lone tap plays/pauses a video.
      // (A mouse double-click zooms through the dblclick handler instead.)
      const now = Date.now();
      const last = this._lastTap;
      if (this._ptrType !== "mouse" && last && now - last.t < 300 && Math.hypot(p.x - last.x, p.y - last.y) < 30) {
        clearTimeout(this._tapTimer);
        this._lastTap = null;
        if (this.zoom.scale > 1.01) this.zoomReset(); else this.zoomAt(p.x, p.y, 2.5);
        return;
      }
      this._lastTap = { t: now, x: p.x, y: p.y };
      clearTimeout(this._tapTimer);
      if (this.lightboxMode === "video" && this.lightboxEvent && this.lightboxEvent.has_video) {
        this._tapTimer = setTimeout(() => this.videoToggle(), 300);
      }
    },

    mediaLoaded(e) {
      const t = e.target;
      this.media = { w: t.naturalWidth || t.videoWidth || 0, h: t.naturalHeight || t.videoHeight || 0 };
      if (t.tagName === "VIDEO") {
        this.video.duration = t.duration || 0;
        this.video.muted = t.muted;
        this.video.playing = !t.paused;
      }
      this.zoomClamp();
    },

    // ---- Viewer: video controls ----

    _videoEl() {
      return this.$refs.stage ? this.$refs.stage.querySelector("video") : null;
    },

    videoTick() {
      const v = this._videoEl();
      if (v) { this.video.time = v.currentTime; this.video.duration = v.duration || this.video.duration; }
    },

    videoToggle() {
      const v = this._videoEl();
      if (!v) return;
      if (v.paused) v.play().catch(() => {}); else v.pause();
    },

    videoSeek(value) {
      const v = this._videoEl();
      if (v) { v.currentTime = Number(value); this.video.time = v.currentTime; }
    },

    videoRate() {
      const rates = [1, 2, 4, 0.5];
      const v = this._videoEl();
      const next = rates[(rates.indexOf(this.video.rate) + 1) % rates.length];
      this.video.rate = next;
      if (v) v.playbackRate = next;
    },

    videoMute() {
      const v = this._videoEl();
      if (v) v.muted = !v.muted;
    },

    fmtClock(sec) {
      if (!isFinite(sec) || sec < 0) sec = 0;
      const m = Math.floor(sec / 60), s = Math.floor(sec % 60);
      return `${m}:${String(s).padStart(2, "0")}`;
    },

    // A sighting is just {object_label, description} in this universal model -- no per-type
    // field table to build (color/body_type/make/model/... no longer exist as separate columns),
    // the model's own free-text answer already is the one-line "Description" to show.
    sightingFields(s) {
      return [["Description", s.description]].filter(([, value]) => value);
    },

    titleCase(label) {
      if (!label) return "Sighting";
      return label.charAt(0).toUpperCase() + label.slice(1);
    },

    formatTs(iso) {
      try {
        return new Date(iso).toLocaleString();
      } catch {
        return iso;
      }
    },

    // How long the tracked-object lifecycle (event) or the whole grouped review segment (visit)
    // actually lasted -- end_ts - start_ts, both already on EventSummary/VisitSummary. Omits
    // hours/minutes that are zero (e.g. "3s", "3m21s", "1h5m30s") rather than always padding to a
    // fixed width.
    formatDuration(startIso, endIso) {
      try {
        const ms = new Date(endIso) - new Date(startIso);
        if (!Number.isFinite(ms) || ms < 0) return "";
        const totalSeconds = Math.round(ms / 1000);
        const h = Math.floor(totalSeconds / 3600);
        const m = Math.floor((totalSeconds % 3600) / 60);
        const s = totalSeconds % 60;
        let out = "";
        if (h > 0) out += h + "h";
        if (h > 0 || m > 0) out += m + "m";
        out += s + "s";
        return out;
      } catch {
        return "";
      }
    },

    formatTsWithDuration(startIso, endIso) {
      const ts = this.formatTs(startIso);
      const duration = this.formatDuration(startIso, endIso);
      return duration ? `${ts} (${duration})` : ts;
    },
  };
}
