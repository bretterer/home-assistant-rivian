/**
 * rivian-vehicle-bar.js
 *
 * Shared module for every Rivian card: the household's vehicle list, the
 * per-user vehicle SELECTION (which vehicles the dashboard currently shows),
 * and the `<rivian-vehicle-bar>` chip bar that edits it.
 *
 * Cards load this module dynamically so it carries their own `?v=` cache
 * buster (see CLAUDE.md):
 *   import(new URL("./rivian-vehicle-bar.js" + new URL(import.meta.url).search, import.meta.url))
 *
 * The selection is persisted per Home Assistant user through HA core's
 * `frontend/get_user_data` / `frontend/set_user_data` (key
 * `rivian_vehicle_selection`, value `{vins: [...]}`), falling back to
 * localStorage when user data is unavailable. Every change is broadcast on
 * `window` as a `rivian-vehicles-changed` CustomEvent (`detail.vins`), which
 * is how all cards on the page follow one selection.
 *
 * Pure helpers and the store are exported so Node tests can exercise them
 * without a DOM.
 */

export const SELECTION_KEY = "rivian_vehicle_selection";
export const CHANGE_EVENT = "rivian-vehicles-changed";
// Fired when a reload of the vehicle list finds it changed (e.g. a picture added)
export const VEHICLES_EVENT = "rivian-vehicle-list-changed";
const VEHICLES_TTL_MS = 5 * 60 * 1000;
// How long the bar waits before asking for a vehicle list that failed again
const LOAD_RETRY_MS = 30 * 1000;
const FALLBACK_COLOR = "#8a8a8a";

// -- pure helpers ----------------------------------------------------------

/** The vins of a vehicle list, in list order. */
export function vehicleVins(vehicles) {
  return (Array.isArray(vehicles) ? vehicles : []).map((v) => v.vin).filter(Boolean);
}

/**
 * Normalize a requested selection against the known vehicles: unknown VINs
 * and duplicates are dropped, the result follows the vehicle list's order,
 * and anything empty/invalid becomes "all vehicles" (a selection is never
 * empty).
 */
export function normalizeSelection(vins, vehicles) {
  const all = vehicleVins(vehicles);
  if (!Array.isArray(vins)) return all;
  const wanted = new Set(vins);
  const picked = all.filter((vin) => wanted.has(vin));
  return picked.length ? picked : all;
}

/** True when `a` and `b` hold the same vins (order-insensitive). */
export function sameSelection(a, b) {
  if (!Array.isArray(a) || !Array.isArray(b) || a.length !== b.length) return false;
  const set = new Set(a);
  return b.every((vin) => set.has(vin));
}

/** Whether two vehicle lists differ in anything the chips show. */
export function listChanged(a, b) {
  const keys = ["vin", "name", "letter", "color", "color_dark", "picture_entity", "picture_url"];
  if (!Array.isArray(a) || !Array.isArray(b) || a.length !== b.length) return true;
  return a.some((v, i) => keys.some((k) => (v && v[k]) !== (b[i] && b[i][k])));
}

/**
 * Toggle one vehicle in the selection. Deselecting the last selected vehicle
 * is blocked (the selection is returned unchanged): there is always at least
 * one vehicle in view.
 */
export function toggleVin(selected, vin, vehicles) {
  const current = normalizeSelection(selected, vehicles);
  if (!vehicleVins(vehicles).includes(vin)) return current;
  if (current.includes(vin)) {
    if (current.length === 1) return current;
    return current.filter((v) => v !== vin);
  }
  return normalizeSelection([...current, vin], vehicles);
}

/** A selection of just `vin` (all vehicles when `vin` is unknown). */
export function onlyVin(vin, vehicles) {
  return normalizeSelection([vin], vehicles);
}

/** A stable string for a set of vins (storage keys, cache dimensions). */
export function selectionKey(vins) {
  return [...(Array.isArray(vins) ? vins : [])].sort().join(",");
}

/** The vehicle with `vin`, or null. */
export function vehicleByVin(vehicles, vin) {
  return (Array.isArray(vehicles) ? vehicles : []).find((v) => v.vin === vin) || null;
}

/** A vehicle's categorical color for the light or dark theme. */
export function vehicleColor(vehicle, dark = false) {
  if (!vehicle) return FALLBACK_COLOR;
  const color = dark ? vehicle.color_dark || vehicle.color : vehicle.color;
  return typeof color === "string" && color ? color : FALLBACK_COLOR;
}

/** The vehicle's letter (A, B, ...), or "" when unknown. */
export function vehicleLetter(vehicle) {
  return vehicle && typeof vehicle.letter === "string" ? vehicle.letter : "";
}

/** Readable text color (white or near-black) on a filled `#rrggbb` color. */
export function inkOn(hex) {
  const m = /^#?([0-9a-f]{6})$/i.exec(String(hex || ""));
  if (!m) return "#ffffff";
  const n = parseInt(m[1], 16);
  const lin = (c) => {
    const s = c / 255;
    return s <= 0.03928 ? s / 12.92 : Math.pow((s + 0.055) / 1.055, 2.4);
  };
  const lum = 0.2126 * lin((n >> 16) & 255) + 0.7152 * lin((n >> 8) & 255) + 0.0722 * lin(n & 255);
  // Contrast against white vs. near-black (#111): pick the better one.
  const white = 1.05 / (lum + 0.05);
  const black = (lum + 0.05) / 0.0668;
  return white >= black ? "#ffffff" : "#111111";
}

/** The chip's visible name. */
export function chipLabel(vehicle) {
  if (!vehicle) return "Vehicle";
  return String(vehicle.name || vehicle.model || "Rivian");
}

/** The chip's tooltip: "A · Rivi (R1S)". */
export function chipTitle(vehicle) {
  if (!vehicle) return "";
  const letter = vehicleLetter(vehicle);
  const name = chipLabel(vehicle);
  const model = vehicle.model && vehicle.model !== name ? ` (${vehicle.model})` : "";
  return `${letter ? `${letter} · ` : ""}${name}${model}`;
}

/** The chip's full hover/tap hint: identity plus what its two click targets do. */
export function chipHint(vehicle) {
  if (!vehicle) return "";
  return `${chipTitle(vehicle)} — tap to toggle, tap name to show only this vehicle`;
}

/** `url` with the image's state (its last-updated time) as a `v` query parameter. */
export function versionedUrl(url, version) {
  if (!url || version === undefined || version === null || version === "") return url;
  return `${url}${url.includes("?") ? "&" : "?"}v=${encodeURIComponent(version)}`;
}

/**
 * A vehicle's picture URL from live hass state, else its public render URL,
 * else null. The entity's URL carries its state, so a replaced picture is a
 * new URL even before the access token rotates.
 */
export function vehiclePictureUrl(vehicle, hass) {
  if (!vehicle) return null;
  if (vehicle.picture_entity && hass && hass.states) {
    const stateObj = hass.states[vehicle.picture_entity];
    const url = stateObj && stateObj.attributes && stateObj.attributes.entity_picture;
    if (url) return versionedUrl(url, stateObj.state);
  }
  return vehicle.picture_url || null;
}

/** Selected vehicles in selection order. */
export function selectedVehicles(vehicles, vins) {
  const list = Array.isArray(vehicles) ? vehicles : [];
  return normalizeSelection(vins, list)
    .map((vin) => vehicleByVin(list, vin))
    .filter(Boolean);
}

// -- selection store -------------------------------------------------------

const store = {
  vehicles: null,
  vehiclesAt: 0,
  vehiclesPromise: null,
  selection: null,
  selectionPromise: null,
};

/** Forget everything (tests, and a hard refresh of the vehicle list). */
export function _resetStore() {
  store.vehicles = null;
  store.vehiclesAt = 0;
  store.vehiclesLoaded = false;
  store.vehiclesPromise = null;
  store.selection = null;
  store.selectionPromise = null;
}

function _storage() {
  try {
    const s = globalThis.localStorage;
    return s && typeof s.getItem === "function" ? s : null;
  } catch (_err) {
    return null;
  }
}

function _events() {
  return typeof window !== "undefined" && window && typeof window.dispatchEvent === "function"
    ? window
    : null;
}

/**
 * The household's vehicles (`rivian/vehicles/list`), cached for a few minutes,
 * with whether this request got them: `{vehicles, ok}`. A failed load gives the
 * last list known (else []) and `ok: false`, so a caller never takes it for an
 * empty household.
 */
export async function loadVehicles(hass, { refresh = false } = {}) {
  const fresh = store.vehicles && Date.now() - store.vehiclesAt < VEHICLES_TTL_MS;
  if (!refresh && fresh) return { vehicles: store.vehicles, ok: true };
  if (!store.vehiclesPromise) {
    store.vehiclesPromise = (async () => {
      try {
        const list = await hass.callWS({ type: "rivian/vehicles/list" });
        const previous = store.vehiclesLoaded ? store.vehicles : null;
        store.vehicles = Array.isArray(list) ? list : [];
        store.vehiclesAt = Date.now();
        store.vehiclesLoaded = true;
        // Every mounted card hears of it, not just the one that asked
        const target = _events();
        if (previous && listChanged(previous, store.vehicles) && target && typeof CustomEvent !== "undefined") {
          target.dispatchEvent(new CustomEvent(VEHICLES_EVENT, { detail: { vehicles: store.vehicles } }));
        }
        _reconcileSelection(hass);
        return { vehicles: store.vehicles, ok: true };
      } catch (err) {
        console.warn("rivian-vehicle-bar: could not load the vehicle list", err);
        if (!store.vehicles) store.vehicles = [];
        return { vehicles: store.vehicles, ok: false };
      } finally {
        store.vehiclesPromise = null;
      }
    })();
  }
  return store.vehiclesPromise;
}

/**
 * Match the shared selection against a vehicle list that really loaded: a
 * vehicle that's gone leaves it, every card hears of the change, and the saved
 * choice drops it too.
 */
function _reconcileSelection(hass) {
  if (!store.selection) return;
  const next = normalizeSelection(store.selection, store.vehicles);
  if (sameSelection(store.selection, next)) return;
  store.selection = next;
  const target = _events();
  if (target && typeof CustomEvent !== "undefined") {
    target.dispatchEvent(new CustomEvent(CHANGE_EVENT, { detail: { vins: [...next] } }));
  }
  _persistSelection(hass, next).catch(() => {});
}

/** The household's vehicles (see loadVehicles); [] when they never loaded. */
export async function getVehicles(hass, options) {
  return (await loadVehicles(hass, options)).vehicles;
}

/** Whether the vehicle list has loaded at least once (a failed load returns []). */
export function vehiclesLoaded() {
  return !!store.vehiclesLoaded;
}

/**
 * This browser's copy of the selection, per Home Assistant user (two users can
 * share a browser): `{vins, pending}`, `pending` when the server never got it.
 */
export function localSelectionKey(hass) {
  const user = hass && hass.user && hass.user.id;
  return `${SELECTION_KEY}:${user || "unknown"}`;
}

function _readLocal(hass) {
  try {
    const s = _storage();
    const raw = s ? s.getItem(localSelectionKey(hass)) : null;
    const parsed = raw ? JSON.parse(raw) : null;
    return parsed && Array.isArray(parsed.vins) ? parsed : null;
  } catch (_err) {
    return null;
  }
}

function _writeLocal(hass, value) {
  try {
    const s = _storage();
    if (!s) return;
    if (value) s.setItem(localSelectionKey(hass), JSON.stringify(value));
    else s.removeItem(localSelectionKey(hass));
  } catch (_err) {
    // Not kept in this browser; the choice still applies for this session.
  }
}

async function _saveUserData(hass, vins) {
  await hass.callWS({ type: "frontend/set_user_data", key: SELECTION_KEY, value: { vins } });
}

/** Save a selection on the server (else keep it pending in this browser). */
async function _persistSelection(hass, vins) {
  try {
    await _saveUserData(hass, vins);
    _writeLocal(hass, null);
  } catch (_err) {
    // Kept here until the server can take it (see _selectionFor)
    _writeLocal(hass, { vins, pending: true });
  }
}

/**
 * The saved selection, `{vins, pending}` (null when none): a choice pending in
 * this browser (the server couldn't save it) is the newest one.
 */
async function _loadStoredVins(hass) {
  const local = _readLocal(hass);
  if (local && local.pending) return { vins: local.vins, pending: true };
  try {
    const result = await hass.callWS({ type: "frontend/get_user_data", key: SELECTION_KEY });
    const value = result && result.value;
    if (value && Array.isArray(value.vins)) return { vins: value.vins, pending: false };
    return null;
  } catch (_err) {
    // User data unavailable: fall back to this browser's copy.
  }
  return local ? { vins: local.vins, pending: false } : null;
}

/**
 * The selection matched against `vehicles`. It's kept only when `ok` (that
 * list really loaded), so a saved selection is never matched once against a
 * failed load and then lost.
 */
async function _selectionFor(hass, vehicles, ok) {
  if (store.selection) return normalizeSelection(store.selection, vehicles);
  if (!store.selectionPromise) {
    store.selectionPromise = _loadStoredVins(hass).finally(() => {
      store.selectionPromise = null;
    });
  }
  const stored = await store.selectionPromise;
  // setSelection, or another caller, may have decided meanwhile
  if (store.selection) return normalizeSelection(store.selection, vehicles);
  const selection = normalizeSelection(stored && stored.vins, vehicles);
  if (ok) {
    store.selection = selection;
    // Saved only once matched against a list that really loaded: a pending
    // choice is sent, and a vehicle that's gone leaves the saved one
    if (stored && (stored.pending || !sameSelection(stored.vins, selection))) {
      _persistSelection(hass, selection).catch(() => {});
    }
  }
  return selection;
}

/** The current selection (vins, vehicle-list order). Defaults to every vehicle. */
export async function getSelection(hass) {
  const { vehicles, ok } = await loadVehicles(hass);
  return _selectionFor(hass, vehicles, ok);
}

/**
 * The vehicles and the selection from one request: `{vehicles, ok, selection}`,
 * `ok` false when that request failed to load the list.
 */
export async function loadVehiclesAndSelection(hass) {
  const { vehicles, ok } = await loadVehicles(hass);
  const selection = await _selectionFor(hass, vehicles, ok);
  return { vehicles, ok, selection };
}

/**
 * Change the selection: normalize, remember, broadcast, then persist (user
 * data, else localStorage). Returns the normalized selection.
 */
export async function setSelection(hass, vins) {
  const vehicles = await getVehicles(hass);
  const next = normalizeSelection(vins, vehicles);
  const changed = !sameSelection(store.selection, next);
  store.selection = next;
  if (changed) {
    const target = _events();
    if (target && typeof CustomEvent !== "undefined") {
      target.dispatchEvent(new CustomEvent(CHANGE_EVENT, { detail: { vins: [...next] } }));
    }
  }
  await _persistSelection(hass, next);
  return next;
}

/** Listen for selection changes; returns an unsubscribe function. */
export function onSelectionChange(callback) {
  const target = _events();
  if (!target || typeof target.addEventListener !== "function") return () => {};
  const handler = (ev) => callback((ev && ev.detail && ev.detail.vins) || []);
  target.addEventListener(CHANGE_EVENT, handler);
  return () => target.removeEventListener(CHANGE_EVENT, handler);
}

/** Listen for vehicle-list changes (`cb(vehicles)`); returns an unsubscribe function. */
export function onVehiclesChange(callback) {
  const target = _events();
  if (!target || typeof target.addEventListener !== "function") return () => {};
  const handler = (ev) => callback((ev && ev.detail && ev.detail.vehicles) || []);
  target.addEventListener(VEHICLES_EVENT, handler);
  return () => target.removeEventListener(VEHICLES_EVENT, handler);
}

/** The key of a bar button, to give focus back after the chips are redrawn. */
function _focusKey(el) {
  return el && el.dataset ? el.dataset.focusKey || null : null;
}

// -- the <rivian-vehicle-bar> element --------------------------------------

const _BAR_STYLE = `
  :host { display: block; }
  .vb {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 8px;
    color: var(--primary-text-color, #212121);
  }
  .vb-chip {
    --vb-c: #888;
    display: inline-flex;
    align-items: center;
    gap: 8px;
    padding: 4px 12px 4px 5px;
    border-radius: 999px;
    border: 1.5px solid var(--divider-color, #cfcfcf);
    background: transparent;
    cursor: pointer;
    max-width: 100%;
    box-sizing: border-box;
    transition: background 0.12s ease, border-color 0.12s ease, opacity 0.12s ease;
  }
  .vb-chip.on {
    border-color: var(--vb-c);
    background: color-mix(in srgb, var(--vb-c) 14%, transparent);
  }
  .vb-chip:not(.on) { opacity: 0.62; }
  .vb-chip:hover { opacity: 1; }
  .vb-dot {
    flex: none;
    display: inline-flex;
    align-items: center;
    justify-content: center;
    width: 24px;
    height: 24px;
    padding: 0;
    border-radius: 50%;
    border: 2px solid var(--vb-c);
    background: transparent;
    color: var(--primary-text-color, #212121);
    font: inherit;
    font-size: 12px;
    font-weight: 700;
    cursor: pointer;
    box-sizing: border-box;
  }
  .vb-chip.on .vb-dot { background: var(--vb-c); color: var(--vb-ink, #fff); }
  .vb-thumb {
    flex: none;
    position: relative;
    width: 44px;
    height: 22px;
    overflow: hidden;
    border-radius: 6px;
    background: var(--divider-color, rgba(127, 127, 127, 0.18));
  }
  .vb-thumb img {
    position: absolute;
    width: 140%;
    max-width: none;
    left: -18.6%;
    top: -92%;
  }
  .vb-thumb.full img {
    width: 100%;
    height: 100%;
    left: 0;
    top: 0;
    object-fit: contain;
  }
  .vb-name {
    min-width: 0;
    padding: 2px 0;
    border: none;
    background: none;
    font: inherit;
    font-size: 0.92em;
    font-weight: 500;
    color: var(--primary-text-color, #212121);
    cursor: pointer;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }
  .vb-name:hover { text-decoration: underline; }
  .vb-demo {
    font-size: 0.7em;
    padding: 1px 5px;
    border-radius: 6px;
    color: var(--secondary-text-color, #727272);
    border: 1px solid var(--divider-color, #cfcfcf);
  }
  .vb-all {
    border: none;
    background: none;
    padding: 4px 6px;
    font: inherit;
    font-size: 0.85em;
    color: var(--primary-color, #03a9f4);
    cursor: pointer;
  }
  .vb-all[disabled] { color: var(--disabled-text-color, #9e9e9e); cursor: default; }
  button:focus-visible, .vb-chip:focus-visible {
    outline: 2px solid var(--primary-color, #03a9f4);
    outline-offset: 2px;
  }
  @media (max-width: 600px) {
    .vb { gap: 6px; }
    .vb-thumb, .vb-demo { display: none; }
    .vb-chip { padding: 3px 10px 3px 4px; gap: 6px; }
    .vb-name { max-width: 9em; }
  }
`;

const BaseElement = typeof HTMLElement === "undefined" ? class {} : HTMLElement;

class RivianVehicleBar extends BaseElement {
  constructor() {
    super();
    this._vehicles = [];
    this._selection = [];
    this._ready = false;
    this._unsub = null;
    this._built = false;
  }

  get hass() {
    return this._hass;
  }

  set hass(hass) {
    const darkChanged =
      this._hass && hass && !!this._hass.themes?.darkMode !== !!hass.themes?.darkMode;
    const first = !this._hass;
    this._hass = hass;
    if (first && this.isConnected) this._load();
    // The vehicle list failed to load: try again, at most every 30 s
    else if (!this._ready && !this._loading && this.isConnected && Date.now() >= (this._retryAt || 0)) {
      this._load();
    }
    if (darkChanged) this._render();
    else if (this._ready) this._refreshPictures();
    if (this._ready && this.isConnected && Date.now() >= (this._listCheckAt || 0)) {
      this._listCheckAt = Date.now() + LOAD_RETRY_MS;
      this._checkList();
    }
  }

  connectedCallback() {
    if (!this._built) {
      this._built = true;
      this.attachShadow({ mode: "open" });
      const style = document.createElement("style");
      style.textContent = _BAR_STYLE;
      this.shadowRoot.appendChild(style);
      this._root = document.createElement("div");
      this._root.className = "vb";
      this._root.setAttribute("role", "group");
      this._root.setAttribute("aria-label", "Vehicles");
      this.shadowRoot.appendChild(this._root);
    }
    this._unsub = onSelectionChange((vins) => {
      this._selection = normalizeSelection(vins, this._vehicles);
      this._render();
    });
    if (this._hass) this._load();
  }

  disconnectedCallback() {
    if (this._unsub) this._unsub();
    this._unsub = null;
  }

  async _load() {
    if (!this._hass || this._loading) return;
    const hass = this._hass;
    this._loading = true;
    let loaded = null;
    try {
      loaded = await loadVehiclesAndSelection(hass);
    } catch (err) {
      console.warn("rivian-vehicle-bar:", err);
    } finally {
      this._loading = false;
    }
    if (!loaded || !loaded.ok) {
      // Not ready: the next hass update tries again (see set hass)
      this._retryAt = Date.now() + LOAD_RETRY_MS;
      return;
    }
    this._vehicles = loaded.vehicles;
    this._selection = loaded.selection;
    this._ready = true;
    this._listCheckAt = Date.now() + LOAD_RETRY_MS;
    this._render();
  }

  /**
   * Pick up vehicle-list changes, such as a picture entity added after the bar
   * loaded (rivian.set_vehicle_picture): the list is re-read once its cache
   * expires, and the chips are redrawn when a picture or vehicle changed.
   */
  async _checkList() {
    if (this._checking) return;
    this._checking = true;
    try {
      const { vehicles, ok } = await loadVehicles(this._hass);
      if (ok && vehicles !== this._vehicles && listChanged(this._vehicles, vehicles)) {
        this._vehicles = vehicles;
        this._selection = normalizeSelection(this._selection, vehicles);
        this._render();
      }
    } catch (_err) {
      // Kept as it was; tried again later
    } finally {
      this._checking = false;
    }
  }

  async _apply(vins) {
    const next = normalizeSelection(vins, this._vehicles);
    // Unchanged (e.g. the last vehicle can't be hidden): nothing to redraw
    if (sameSelection(next, this._selection)) return;
    this._selection = next;
    this._render();
    const seq = (this._applySeq = (this._applySeq || 0) + 1);
    try {
      const kept = await setSelection(this._hass, next);
      // The store may have narrowed it (a vehicle it no longer lists) with no
      // change event: show what it kept, unless a newer toggle came since
      if (seq === this._applySeq && Array.isArray(kept) && !sameSelection(kept, this._selection)) {
        this._selection = kept;
        this._render();
      }
    } catch (err) {
      console.warn("rivian-vehicle-bar: could not save the selection", err);
    }
  }

  _refreshPictures() {
    if (!this._root || this._vehicles.length < 2) return;
    for (const v of this._vehicles) {
      const url = vehiclePictureUrl(v, this._hass);
      const img = [...this._root.querySelectorAll("img[data-vin]")].find((el) => el.dataset.vin === v.vin);
      // A picture that appeared or went away: redraw the chips
      if (!img !== !url) {
        this._render();
        return;
      }
      if (img && img.getAttribute("src") !== url) img.src = url;
    }
  }

  _render() {
    if (!this._root) return;
    const dark = !!(this._hass && this._hass.themes && this._hass.themes.darkMode);
    // Redrawing replaces the buttons: keyboard focus goes back to the same one
    const focused = _focusKey(this.shadowRoot && this.shadowRoot.activeElement);
    this._root.textContent = "";
    this._renderChips(dark);
    if (focused) {
      const again = [...this._root.querySelectorAll("button")].find((b) => _focusKey(b) === focused);
      if (again && !again.disabled) again.focus();
    }
  }

  _renderChips(dark) {
    // A single vehicle needs no selector.
    this.style.display = this._vehicles.length < 2 ? "none" : "";
    if (this._vehicles.length < 2) return;
    const selected = new Set(this._selection);

    for (const v of this._vehicles) {
      const on = selected.has(v.vin);
      const color = vehicleColor(v, dark);
      const chip = document.createElement("div");
      chip.className = "vb-chip" + (on ? " on" : "");
      chip.style.setProperty("--vb-c", color);
      chip.style.setProperty("--vb-ink", inkOn(color));
      chip.title = chipHint(v);
      chip.addEventListener("click", () => this._apply(toggleVin(this._selection, v.vin, this._vehicles)));

      const dot = document.createElement("button");
      dot.type = "button";
      dot.className = "vb-dot";
      dot.dataset.focusKey = `dot:${v.vin}`;
      dot.setAttribute("aria-pressed", String(on));
      dot.setAttribute("aria-label", `${on ? "Hide" : "Show"} ${chipLabel(v)}`);
      dot.title = `${on ? "Hide" : "Show"} ${chipLabel(v)} (${on ? "selected" : "not selected"}); the last vehicle can't be hidden`;
      dot.textContent = vehicleLetter(v);
      chip.appendChild(dot);

      const url = vehiclePictureUrl(v, this._hass);
      if (url) {
        const thumb = document.createElement("span");
        // Configurator renders are wide scenes (crop in on the car); a
        // bundled SVG illustration is shown whole.
        thumb.className = "vb-thumb" + (/\.svg(\?|$)/i.test(url) ? " full" : "");
        const img = document.createElement("img");
        img.dataset.vin = v.vin;
        img.alt = "";
        img.src = url;
        thumb.appendChild(img);
        chip.appendChild(thumb);
      }

      const name = document.createElement("button");
      name.type = "button";
      name.className = "vb-name";
      name.dataset.focusKey = `name:${v.vin}`;
      name.textContent = chipLabel(v);
      name.title = `Show only ${chipLabel(v)}`;
      name.setAttribute("aria-label", `Show only ${chipLabel(v)}`);
      name.addEventListener("click", (ev) => {
        ev.stopPropagation();
        this._apply(onlyVin(v.vin, this._vehicles));
      });
      chip.appendChild(name);

      if (v.is_demo) {
        const demo = document.createElement("span");
        demo.className = "vb-demo";
        demo.textContent = "demo";
        demo.title = "Demo vehicle with sample data, not a real Rivian";
        chip.appendChild(demo);
      }
      this._root.appendChild(chip);
    }

    const all = document.createElement("button");
    all.type = "button";
    all.className = "vb-all";
    all.dataset.focusKey = "all";
    all.textContent = "All";
    all.title = "Show all vehicles";
    all.setAttribute("aria-label", "Show all vehicles");
    all.disabled = this._selection.length === this._vehicles.length;
    all.addEventListener("click", () => this._apply(vehicleVins(this._vehicles)));
    this._root.appendChild(all);
  }
}

if (typeof customElements !== "undefined" && !customElements.get("rivian-vehicle-bar")) {
  customElements.define("rivian-vehicle-bar", RivianVehicleBar);
}
