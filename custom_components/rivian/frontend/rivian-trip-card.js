/**
 * Rivian trip card: the route of a vehicle's active navigation trip on a map.
 *
 * Served and loaded by the Rivian integration. Configuration:
 *
 *   type: custom:rivian-trip-card
 *   entity: sensor.<vehicle>_destination   # required, the Destination sensor
 *   title: Trip                            # optional card header
 *   vehicle: device_tracker.<vehicle>      # optional, found automatically
 *   search: true                           # optional, a place search
 *
 * It uses Home Assistant's own map (tiles, theme and markers). While the vehicle
 * is navigating, it shows the route with the vehicle, its stops numbered in
 * trip order and the destination; otherwise, it follows the vehicle's location.
 * It can be set up with the visual editor.
 *
 * With `search`, a search box over the map lists places as you type (Search
 * places), with their address, driving distance and time. A chosen place shows
 * at the bottom of the map with Go (Add stop during a trip), which sends it to
 * the vehicle's navigation (Send location, with its place ID, so the vehicle
 * shows its name), as the trip's next stop during a trip, like the Rivian app.
 * During a trip, the bottom shows the destination, arrival time and charge, and
 * End trip. Stops lists the trip's stops with the vehicle's charging stops and
 * their charge; a stop's name zooms the map to it. The chosen stops can be
 * reordered (drag, or arrow keys on the handle) or removed; Update route sends
 * them again as a new trip, and the vehicle plans its charging stops again. A
 * button under the map's zoom buttons fits the whole route again.
 *
 * The route and numbered stops are drawn through the map's engine. That's
 * internal to Home Assistant's map, so when it isn't available, the route falls
 * back to the map's paths, which mark every point (thinned, with the estimated
 * time it's passed), and the next stop and destination are shown as entities.
 */

const CARD_TYPE = "rivian-trip-card";
const EDITOR_TYPE = "rivian-trip-card-editor";
// The map's paths mark every point, so for them a route is thinned to this many
const MAX_ROUTE_POINTS = 100;
const MAP_LOAD_TIMEOUT_MS = 10000;
// How often to check again for the map's engine, so a map without one isn't
// polled forever (10 seconds at 500 ms)
const ENGINE_RETRY_LIMIT = 20;
// Places are searched for once typing pauses for this long
const SEARCH_DELAY_MS = 500;
const SEARCH_MAX_RESULTS = 8;
// A sleeping vehicle takes up to about a minute to pick up a place. One falling
// asleep can drop it even though Rivian accepted it, so it's sent once more if
// the trip hasn't changed after the first wait.
const SEND_RETRY_MS = 70000;
const SEND_CONFIRM_MS = 90000;
// mdi:map-marker, for the search results' rows
const PIN_PATH =
  "M12,11.5A2.5,2.5 0 0,1 9.5,9A2.5,2.5 0 0,1 12,6.5A2.5,2.5 0 0,1 14.5,9A2.5,2.5 0 0,1 12,11.5M12,2A7,7 0 0,0 5,9C5,14.25 12,22 12,22C12,22 19,14.25 19,9A7,7 0 0,0 12,2Z";
// How close (in degrees) a stop must be to a sent place to be that place
const STOP_MATCH_DEGREES = 0.002;

/** Decode a Google-encoded polyline into [latitude, longitude] pairs. */
export function decodePolyline(encoded, precision = 5) {
  const factor = 10 ** precision;
  const points = [];
  let index = 0;
  let lat = 0;
  let lng = 0;
  while (index < encoded.length) {
    for (const axis of [0, 1]) {
      let result = 0;
      let shift = 0;
      let byte;
      do {
        byte = encoded.charCodeAt(index++) - 63;
        result |= (byte & 0x1f) << shift;
        shift += 5;
      } while (byte >= 0x20 && index < encoded.length);
      const delta = result & 1 ? ~(result >> 1) : result >> 1;
      if (axis === 0) lat += delta;
      else lng += delta;
    }
    points.push([lat / factor, lng / factor]);
  }
  return points;
}

/**
 * Decode a route polyline. Rivian's precision isn't documented, so use the
 * first precision whose coordinates are all valid (5 is the Google default).
 */
export function decodeRoute(encoded) {
  if (typeof encoded !== "string" || !encoded) return [];
  for (const precision of [5, 6]) {
    const points = decodePolyline(encoded, precision);
    if (
      points.length >= 2 &&
      points.every(([lat, lng]) => Math.abs(lat) <= 90 && Math.abs(lng) <= 180)
    ) {
      return points;
    }
  }
  return [];
}

/** Approximate distance between two [lat, lng] points, in kilometers. */
function distanceKm([lat1, lng1], [lat2, lng2]) {
  const rad = Math.PI / 180;
  const x = (lng2 - lng1) * rad * Math.cos(((lat1 + lat2) / 2) * rad);
  const y = (lat2 - lat1) * rad;
  return Math.sqrt(x * x + y * y) * 6371;
}

/**
 * Thin a route to at most `maxPoints` evenly spaced (by distance) points,
 * keeping the first and last, each with its distance along the route.
 */
export function thinRoute(points, maxPoints = MAX_ROUTE_POINTS) {
  if (points.length === 0) return [];
  const along = [0];
  for (let i = 1; i < points.length; i++) {
    along.push(along[i - 1] + distanceKm(points[i - 1], points[i]));
  }
  const total = along[along.length - 1];
  if (points.length <= maxPoints) {
    return points.map((point, i) => ({ point, along: along[i], total }));
  }
  if (total === 0) {
    // Every point is the same: just the endpoints
    return [
      { point: points[0], along: 0, total },
      { point: points[points.length - 1], along: 0, total },
    ];
  }
  const spacing = total / (maxPoints - 1);
  const kept = [{ point: points[0], along: 0, total }];
  let next = spacing;
  for (let i = 1; i < points.length - 1; i++) {
    if (along[i] >= next) {
      kept.push({ point: points[i], along: along[i], total });
      next = along[i] + spacing;
    }
  }
  kept.push({ point: points[points.length - 1], along: total, total });
  return kept;
}

/**
 * Build the map path: the thinned route, each point with the estimated time
 * the vehicle passes it (spread between the trip start and arrival by
 * distance), which the map shows when hovering a point.
 */
export function buildRoutePath(encoded, tripStart, arrival, now = new Date()) {
  const thinned = thinRoute(decodeRoute(encoded));
  if (thinned.length < 2) return null;
  const start = toDate(tripStart) ?? now;
  const end = toDate(arrival) ?? start;
  const span = Math.max(0, end - start);
  return {
    name: "Route",
    points: thinned.map(({ point, along, total }) => ({
      point,
      timestamp: new Date(start.getTime() + (total ? (span * along) / total : 0)),
    })),
  };
}

function toDate(value) {
  if (!value) return null;
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? null : date;
}

/** The route as a map engine path: just the line, as the stops are numbered markers. */
export function buildRouteLayer(encoded, color) {
  const points = decodeRoute(encoded);
  if (points.length < 2) return null;
  return { color, segments: [{ points }], markers: [] };
}

/** A driving distance in meters, in the user's unit system's length unit. */
export function formatDriveDistance(meters, lengthUnit) {
  if (typeof meters !== "number") return null;
  const value = lengthUnit === "mi" ? meters / 1609.344 : meters / 1000;
  return `${value < 10 ? value.toFixed(1) : Math.round(value)} ${lengthUnit === "mi" ? "mi" : "km"}`;
}

/** A driving time in seconds, as minutes or hours and minutes. */
export function formatDriveDuration(seconds) {
  if (typeof seconds !== "number") return null;
  const minutes = Math.max(1, Math.round(seconds / 60));
  if (minutes < 60) return `${minutes} min`;
  return `${Math.floor(minutes / 60)} h ${minutes % 60} min`;
}

/**
 * The trip's stops for its summary, the vehicle's charging stops counted apart:
 * "3 stops", "2 charging stops", "3 stops · 2 charging". Nothing for one stop.
 */
export function stopCount(stops) {
  const charging = (stops ?? []).filter((stop) => stop.charging).length;
  const chosen = (stops ?? []).length - charging;
  const parts = [];
  if (chosen > 1) parts.push(`${chosen} stops`);
  if (charging && parts.length) parts.push(`${charging} charging`);
  else if (charging) parts.push(`${charging} charging stop${charging > 1 ? "s" : ""}`);
  return parts.join(" · ");
}

/** Search results, the shortest drive first (Rivian returns them in the search's own order). */
export function sortByDriveTime(results) {
  return [...(results ?? [])].sort(
    (a, b) => (a.drive_duration ?? Infinity) - (b.drive_duration ?? Infinity)
  );
}

/** The trip's stops by place, leaving out their arrival times, which change while driving. */
export function stopPlacesKey(stops) {
  return JSON.stringify((stops ?? []).map((s) => [s.name, s.latitude, s.longitude]));
}

/** The stops a person chose, leaving out the charging stops the vehicle plans. */
export function chosenStops(stops) {
  return (stops ?? []).filter((stop) => !stop.charging);
}

/**
 * A charging stop's place and network from its name, as the vehicle sends it:
 * "Main Street [Tesla]" is "Main Street" on "Tesla".
 */
export function chargerName(name) {
  const match = /^(.*?)\s*\[([^\]]+)\]\s*$/.exec(name ?? "");
  return match ? { place: match[1], network: match[2] } : { place: name ?? "", network: null };
}

/**
 * What a charging stop charges, as "Charge 60% → 77% · 16 min" (or just
 * "Charging" when the vehicle didn't say).
 */
export function chargeDetail(stop) {
  const percent = (value) => (typeof value === "number" ? `${Math.round(value)}%` : null);
  const from = percent(stop?.arrival_state_of_charge);
  const to = percent(stop?.departure_state_of_charge);
  const levels = from && to ? `${from} → ${to}` : to ? `to ${to}` : null;
  const time =
    typeof stop?.charge_duration === "number" ? formatDriveDuration(stop.charge_duration) : null;
  if (!levels && !time) return "Charging";
  return `Charge ${[levels, time].filter(Boolean).join(" · ")}`;
}

/** A copy of a list with one item moved. */
export function moveItem(list, from, to) {
  const copy = [...list];
  const [item] = copy.splice(from, 1);
  copy.splice(to, 0, item);
  return copy;
}

/** Whether a trip's chosen stops are these, in this order. */
export function sameStops(stops, wanted) {
  const chosen = chosenStops(stops);
  return (
    chosen.length === wanted.length &&
    chosen.every(
      (stop, i) =>
        (!wanted[i].name || stop.name === wanted[i].name) &&
        Math.abs(stop.latitude - wanted[i].latitude) < STOP_MATCH_DEGREES &&
        Math.abs(stop.longitude - wanted[i].longitude) < STOP_MATCH_DEGREES
    )
  );
}

/**
 * Whether a sent place is among the trip's stops. Sending while navigating adds
 * the place as a stop, so the Destination sensor's state (the final stop) can
 * stay the same: the stops are checked by name and position. A sent place's
 * stop can be named as sent but routed further away (an airport's entrance),
 * so a name is enough; `byName: false` checks position only, for places that
 * share a name, such as a chain's other branches.
 */
export function placeInStops(stops, place, { byName = true } = {}) {
  const { latitude, longitude } = place?.location ?? {};
  return (stops ?? []).some(
    (stop) =>
      (byName && place?.name && stop.name === place.name) ||
      (typeof latitude === "number" &&
        Math.abs(stop.latitude - latitude) < STOP_MATCH_DEGREES &&
        Math.abs(stop.longitude - longitude) < STOP_MATCH_DEGREES)
  );
}

/**
 * Time format options for arrival times that follow the user's Home Assistant
 * settings: its 12 or 24 hour format, and the server's time zone if chosen.
 */
export function timeFormatOptions(locale, serverTimeZone) {
  const options = { hour: "numeric", minute: "2-digit" };
  const format = locale?.time_format;
  if (format === "12" || format === "24") {
    options.hour12 = format === "12";
  } else if (format === "system") {
    const { hourCycle } = new Intl.DateTimeFormat(undefined, {
      hour: "numeric",
    }).resolvedOptions();
    options.hour12 = hourCycle === "h11" || hourCycle === "h12";
  }
  // "language" (the default) leaves the hour format to the language
  if (locale?.time_zone === "server" && serverTimeZone) {
    options.timeZone = serverTimeZone;
  }
  return options;
}

/**
 * The stops' markers, numbered in trip order, each with its name and arrival
 * time. The next stop (flagged by the Destination sensor) stands out, and the
 * final stop is the destination, marked with a flag rather than its number.
 */
export function stopMarkers(stops, { formatTime }) {
  const all = stops ?? [];
  const last = all.length - 1;
  return all
    .map((stop, index) => ({ stop, number: index + 1 }))
    .filter(
      ({ stop }) => typeof stop.latitude === "number" && typeof stop.longitude === "number"
    )
    .map(({ stop, number }) => {
      const name = stop.name || (stop.charging ? "Charging stop" : "Stop");
      const arrival = toDate(stop.arrival);
      const time = arrival ? formatTime(arrival) : null;
      return {
        number,
        location: [stop.latitude, stop.longitude],
        name,
        time,
        title: `${number}. ${name}${time ? ` · ${time}` : ""}`,
        charging: Boolean(stop.charging),
        next: Boolean(stop.next),
        destination: number - 1 === last,
      };
    });
}

/** Whether the map's engine can draw the route with numbered stops. */
function canNumberStops(engine) {
  return typeof engine?.addPath === "function" && typeof engine?.addMarker === "function";
}

// The stop tooltip opened by a tap, closed when another opens
let openTooltip;

// mdi:flag, for the destination's marker
const FLAG_PATH = "M14.4,6L14,4H5V21H7V14H12.6L13,16H20V6H14.4Z";
// mdi:fit-to-screen-outline, for the button showing the whole route
const OVERVIEW_PATH =
  "M17,4H20C21.1,4 22,4.9 22,6V8H20V6H17V4M4,8V6H7V4H4C2.9,4 2,4.9 2,6V8H4M20,16V18H17V20H20C21.1,20 22,19.1 22,18V16H20M7,18H4V16H2V18C2,19.1 2.9,20 4,20H7V18M18,8H6V16H18V8Z";
// mdi:drag, for a stop's handle in the trip's list
const DRAG_PATH =
  "M7,19V17H9V19H7M11,19V17H13V19H11M15,19V17H17V19H15M7,15V13H9V15H7M11,15V13H13V15H11M15,15V13H17V15H15M7,11V9H9V11H7M11,11V9H13V11H11M15,11V9H17V11H15M7,7V5H9V7H7M11,7V5H13V7H11M15,7V5H17V7H15Z";

/**
 * A numbered stop marker (a flag for the destination), with a tooltip of the
 * stop's name and arrival time shown on hover or keyboard focus, and toggled by
 * a tap. `onOpen`, if given, is called when the marker is activated (see the
 * click handler). Styled inline, as it's placed inside the map.
 *
 * Returns the element and `relabel`, which updates its name and arrival time in
 * place, keeping an open tooltip and keyboard focus.
 */
function markerElement(
  { number, charging, next, destination, ...labels },
  { color, chargingColor, onOpen }
) {
  const element = document.createElement("div");
  if (destination) {
    const svgNs = "http://www.w3.org/2000/svg";
    const icon = document.createElementNS(svgNs, "svg");
    icon.setAttribute("viewBox", "0 0 24 24");
    icon.setAttribute("aria-hidden", "true");
    Object.assign(icon.style, { width: "60%", height: "60%", fill: "currentColor" });
    const path = document.createElementNS(svgNs, "path");
    path.setAttribute("d", FLAG_PATH);
    icon.append(path);
    element.append(icon);
  } else {
    element.textContent = String(number);
  }
  // The map sets these for interactive markers too, and keeps ones already set
  element.setAttribute("role", "button");
  element.tabIndex = 0;
  // Not positioned here: the map positions the marker (or its wrapper), and a
  // position set on it would stack each marker below the ones before it
  Object.assign(element.style, {
    // Fills the size the map gives it (some maps size only a wrapper)
    width: "100%",
    height: "100%",
    boxSizing: "border-box",
    display: "flex",
    alignItems: "center",
    justifyContent: "center",
    borderRadius: "50%",
    border: `${next ? 3 : 2}px solid #fff`,
    boxShadow: "0 1px 3px rgba(0, 0, 0, 0.4)",
    background: charging ? chargingColor : color,
    color: "#fff",
    font: `bold ${next ? 16 : 12}px sans-serif`,
    cursor: "pointer",
  });

  const tooltip = document.createElement("div");
  const title = document.createElement("div");
  title.style.fontWeight = "bold";
  const arrival = document.createElement("div");
  tooltip.append(title, arrival);
  const relabel = ({ name, time, title: label }) => {
    element.setAttribute("aria-label", label);
    title.textContent = name;
    arrival.textContent = time ?? "";
    arrival.hidden = !time;
  };
  relabel(labels);
  Object.assign(tooltip.style, {
    display: "none",
    position: "absolute",
    bottom: "calc(100% + 6px)",
    left: "50%",
    transform: "translateX(-50%)",
    padding: "4px 8px",
    borderRadius: "4px",
    background: "var(--card-background-color, #fff)",
    color: "var(--primary-text-color, #212121)",
    boxShadow: "0 1px 4px rgba(0, 0, 0, 0.3)",
    font: "12px sans-serif",
    textAlign: "center",
    whiteSpace: "nowrap",
    pointerEvents: "none",
  });
  element.append(tooltip);

  // Raised while shown, so it isn't covered by the markers around it
  let zIndex;
  const show = () => {
    if (tooltip.style.display !== "none") return;
    if (openTooltip && openTooltip !== hide) openTooltip();
    openTooltip = hide;
    zIndex = element.style.zIndex;
    element.style.zIndex = "1000";
    tooltip.style.display = "block";
  };
  function hide() {
    if (tooltip.style.display === "none") return;
    tooltip.style.display = "none";
    element.style.zIndex = zIndex;
    if (openTooltip === hide) openTooltip = undefined;
  }
  // A tap also emulates hovering, so only a mouse hovers, and only a tap toggles
  let pointer;
  element.addEventListener("pointerdown", (event) => {
    pointer = event.pointerType;
  });
  element.addEventListener("pointerenter", (event) => {
    if (event.pointerType === "mouse") show();
  });
  element.addEventListener("pointerleave", (event) => {
    if (event.pointerType === "mouse") hide();
  });
  // With onOpen, a click, a second tap or a key press opens it; the tooltip is
  // already shown by hovering, the first tap or focus
  const open = () => {
    hide();
    onOpen();
  };
  element.addEventListener("click", (event) => {
    event.stopPropagation();
    if (pointer && pointer !== "mouse") {
      if (tooltip.style.display === "none") show();
      else if (onOpen) open();
      else hide();
    } else if (onOpen) {
      open();
    }
  });
  element.addEventListener("focus", () => {
    if (element.matches?.(":focus-visible")) show();
  });
  element.addEventListener("keydown", (event) => {
    if (event.key !== "Enter" && event.key !== " ") return;
    event.preventDefault();
    event.stopPropagation();
    if (onOpen) open();
    else if (tooltip.style.display === "none") show();
    else hide();
  });
  element.addEventListener("blur", hide);
  return { element, relabel };
}

/** The entity IDs of every Rivian Destination sensor. */
export function destinationSensors(entities) {
  return Object.values(entities ?? {})
    .filter(
      (e) =>
        e.platform === "rivian" &&
        (e.translation_key === "destination" ||
          /^sensor\..+_destination$/.test(e.entity_id))
    )
    .map((e) => e.entity_id);
}

/**
 * The entities to show: with a route, the vehicle, the next stop (unless it's
 * the destination) and the destination; without one, just the vehicle.
 */
export function mapEntities({ route, vehicle, nextStop, destination, nextStopIsDestination }) {
  if (!route) return vehicle ? [vehicle] : [];
  return [vehicle, nextStopIsDestination ? null : nextStop, destination].filter(Boolean);
}

let mapLoaded;

/** Make sure Home Assistant's map element is defined, by loading the map card. */
function loadMap() {
  if (customElements.get("ha-map")) return Promise.resolve(true);
  mapLoaded ??= (async () => {
    let timer;
    let loaded = false;
    try {
      // Covers loading the card helpers too
      const timeout = new Promise((resolve) => {
        timer = setTimeout(() => resolve(false), MAP_LOAD_TIMEOUT_MS);
      });
      const load = (async () => {
        const helpers = await window.loadCardHelpers?.();
        helpers?.createCardElement({ type: "map", entities: ["zone.home"] });
        await customElements.whenDefined("ha-map");
        return true;
      })().catch((err) => {
        console.error("Rivian trip card: couldn't load the map", err);
        return false;
      });
      loaded = await Promise.race([load, timeout]);
    } finally {
      clearTimeout(timer);
    }
    // Let a later call try again
    if (!loaded) mapLoaded = undefined;
    return loaded;
  })();
  return mapLoaded;
}

if (typeof customElements !== "undefined" && !customElements.get(CARD_TYPE)) {
  class RivianTripCard extends HTMLElement {
    static getStubConfig(hass) {
      return { entity: destinationSensors(hass?.entities)[0] ?? "" };
    }

    static getConfigElement() {
      return document.createElement(EDITOR_TYPE);
    }

    setConfig(config) {
      if (!config?.entity) {
        throw new Error("Set entity to a Rivian Destination sensor");
      }
      this._config = config;
      this._routeKey = undefined;
      this._entitiesKey = undefined;
      this._timingKey = undefined;
      this._engineRetries = 0;
      // The search's DOM is drawn again: a send or a chosen place is dropped
      this._clearSearchState();
      this._render();
      // a mounted card's config can change without hass being set again
      this._update();
      if (this._hass) this._renderSheet();
    }

    /** Forget the search's place, send and results, and stop its timers. */
    _clearSearchState() {
      clearTimeout(this._searchTimer);
      clearTimeout(this._endTimer);
      this._finishSend();
      this._searchSeq = (this._searchSeq ?? 0) + 1;
      this._preview = undefined;
      this._notice = undefined;
      this._endedStops = undefined;
      this._results = [];
      this._pins = [];
    }

    set hass(hass) {
      this._hass = hass;
      this._update();
      this._refreshSearch();
      for (const waiter of [...(this._waiters ?? [])]) waiter.check();
    }

    getCardSize() {
      return this._config?.search ? 8 : 6;
    }

    getGridOptions() {
      // The search's results and the trip's sheet sit over the map: it needs room
      if (this._config?.search) return { columns: 12, rows: 8, min_columns: 6, min_rows: 6 };
      return { columns: 12, rows: 6, min_columns: 6, min_rows: 4 };
    }

    connectedCallback() {
      this._engineRetries = 0;
      loadMap().then((loaded) => {
        this._mapLoaded = loaded;
        this._update();
        // Another card (or a later try) may still load the map
        if (!loaded) {
          customElements.whenDefined("ha-map").then(() => {
            if (!this.isConnected) return;
            this._mapLoaded = true;
            this._update();
          });
        }
      });
    }

    disconnectedCallback() {
      clearTimeout(this._engineRetry);
      this._engineRetry = undefined;
      clearTimeout(this._searchTimer);
      clearTimeout(this._endTimer);
      // The trip isn't followed while away: show it as it is on return
      this._endedStops = undefined;
      this._finishSend();
      this._removeRouteLayer();
    }

    _render() {
      if (!this.shadowRoot) this.attachShadow({ mode: "open" });
      this.shadowRoot.innerHTML = `
        <style>
          [hidden] { display: none !important; }
          ha-card { height: 100%; display: flex; flex-direction: column; overflow: hidden; }
          .body { position: relative; flex: 1; display: flex; flex-direction: column; min-height: 240px; }
          .map { flex: 1; min-height: 240px; }
          ha-map { display: block; height: 100%; }
          .message { padding: 16px; color: var(--secondary-text-color); }
          .floating {
            background: var(--card-background-color); color: var(--primary-text-color);
            border-radius: 12px; box-shadow: 0 2px 6px rgba(0, 0, 0, 0.35);
          }
          .top {
            position: absolute; top: 10px; left: 52px; right: 10px; bottom: 10px;
            display: flex; flex-direction: column; gap: 6px; pointer-events: none; z-index: 5;
          }
          .top > * { pointer-events: auto; }
          .box { display: flex; align-items: center; border-radius: 24px; padding: 0 4px 0 16px; }
          .box input {
            flex: 1; min-width: 0; border: 0; outline: none; background: none;
            color: inherit; font: inherit; font-size: 16px; padding: 11px 0;
          }
          .box input::-webkit-search-cancel-button { display: none; }
          .icon-button {
            border: 0; background: none; color: var(--secondary-text-color); cursor: pointer;
            width: 36px; height: 36px; border-radius: 50%; font-size: 20px; line-height: 1;
          }
          .panel { flex: 0 1 auto; min-height: 0; overflow-y: auto; }
          .panel .status { padding: 12px 16px; color: var(--secondary-text-color); font-size: 14px; }
          .place {
            display: flex; gap: 12px; align-items: center; width: 100%; padding: 10px 16px;
            border: 0; border-top: 1px solid var(--divider-color); background: none;
            font: inherit; text-align: left; color: inherit; cursor: pointer;
          }
          .place:first-child { border-top: 0; }
          .place:hover, .place:focus-visible { background: var(--secondary-background-color); outline: none; }
          .place svg { flex: none; width: 20px; height: 20px; fill: var(--secondary-text-color); }
          .place .text { flex: 1; min-width: 0; }
          .place .drive { flex: none; text-align: right; font-size: 13px; color: var(--secondary-text-color); }
          .name { font-weight: 500; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
          .detail {
            font-size: 13px; color: var(--secondary-text-color);
            overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
          }
          /* Under the map's zoom buttons, in their style: 29px buttons 10px from
             the edge, two of them, with 10px between groups */
          .overview {
            position: absolute; left: 10px; top: 78px; z-index: 3; width: 29px; height: 29px;
            display: flex; align-items: center; justify-content: center; padding: 0;
            border: 0; border-radius: 4px; cursor: pointer;
            background: var(--card-background-color); color: var(--primary-text-color);
            box-shadow: 0 0 0 2px rgba(0, 0, 0, 0.1);
          }
          .overview svg { width: 18px; height: 18px; fill: currentColor; }
          .sheet {
            position: absolute; left: 10px; right: 10px; bottom: 10px; z-index: 4;
            display: flex; flex-wrap: wrap; gap: 8px 12px; align-items: center; padding: 12px 14px;
          }
          .sheet .text { flex: 1 1 180px; min-width: 0; }
          .sheet .name, .sheet .detail { white-space: normal; }
          .sheet .detail.error { color: var(--error-color); }
          .sheet .actions {
            flex: none; margin-left: auto; display: flex; gap: 8px; align-items: center;
          }
          .lead { flex: none; text-align: center; line-height: 1; color: var(--success-color, #0f9d58); }
          .lead span { display: block; font-size: 24px; font-weight: 500; }
          .lead small { font-size: 12px; }
          .pill {
            border: 0; border-radius: 18px; padding: 8px 18px; font: inherit; font-weight: 500;
            cursor: pointer; color: #fff;
          }
          .pill.primary { background: var(--primary-color); color: var(--text-primary-color, #fff); }
          .pill.danger { background: var(--error-color, #db4437); }
          .pill.secondary { background: var(--secondary-background-color); color: var(--primary-text-color); }
          .pill:disabled { opacity: 0.5; cursor: default; }
          .sheet.expanded {
            flex-direction: column; flex-wrap: nowrap; align-items: stretch; gap: 0;
            max-height: calc(100% - 20px); overflow-y: auto;
          }
          .editor-head { display: flex; align-items: center; justify-content: space-between; }
          .stops { list-style: none; margin: 4px 0 0; padding: 0; }
          .stop {
            display: flex; align-items: center; gap: 10px; padding: 8px 0;
            border-top: 1px solid var(--divider-color); background: var(--card-background-color);
          }
          .stop.dragging { opacity: 0.6; }
          .stop .text { flex: 1; min-width: 0; cursor: pointer; }
          .stop .marker { cursor: pointer; }
          .marker {
            flex: none; width: 24px; height: 24px; border-radius: 50%; display: flex;
            align-items: center; justify-content: center; color: #fff; font: bold 12px sans-serif;
            background: var(--dark-primary-color, #0288d1);
          }
          .marker svg { width: 14px; height: 14px; fill: currentColor; }
          .stop.charging .marker { background: var(--success-color, #43a047); }
          .handle {
            flex: none; touch-action: none; cursor: grab; user-select: none; padding: 4px;
            line-height: 0;
          }
          .handle svg { width: 22px; height: 22px; fill: var(--secondary-text-color); }
          .add-stop {
            width: 100%; margin-top: 8px; padding: 10px 12px; border: 1px dashed var(--divider-color);
            border-radius: 8px; background: none; color: var(--secondary-text-color);
            font: inherit; text-align: left; cursor: pointer;
          }
          .editor-foot { display: flex; gap: 8px; align-items: center; margin-top: 10px; }
          .editor-foot .note { flex: 1; font-size: 12px; color: var(--secondary-text-color); }
        </style>
        <ha-card>
          <div class="body">
            <div class="message" hidden></div>
            <div class="map"></div>
            <div class="top" hidden>
              <div class="box floating">
                <input type="search" enterkeyhint="search" autocomplete="off"
                  placeholder="Search for a place" aria-label="Search for a place">
                <button class="icon-button clear" aria-label="Clear" hidden>×</button>
              </div>
              <div class="panel floating" role="listbox" hidden></div>
            </div>
            <button class="overview" aria-label="Show the whole route" title="Show the whole route" hidden>
              <svg viewBox="0 0 24 24" aria-hidden="true"><path d="${OVERVIEW_PATH}"/></svg>
            </button>
            <div class="sheet floating" hidden></div>
          </div>
        </ha-card>`;
      if (this._config.title) {
        this.shadowRoot.querySelector("ha-card").header = this._config.title;
      }
      this._map = undefined;
      this._sheetKey = undefined;
      // The sheet is new and empty: an open stops list is drawn again in it
      this._editorShown = false;
      this.shadowRoot.querySelector(".overview").addEventListener("click", () => {
        const points = this._routePoints();
        if (points.length) this._map?.fitBounds?.(points, this._routeFit({ fly: true }));
      });
      if (this._config.search) this._setUpSearch();
    }

    _setUpSearch() {
      const root = this.shadowRoot;
      root.querySelector(".top").hidden = false;
      this._input = root.querySelector(".box input");
      this._clear = root.querySelector(".box .clear");
      this._panel = root.querySelector(".panel");
      this._input.addEventListener("input", () => {
        this._clear.hidden = !this._input.value;
        clearTimeout(this._searchTimer);
        this._searchTimer = setTimeout(() => this._search(), SEARCH_DELAY_MS);
      });
      this._input.addEventListener("keydown", (event) => {
        if (event.key === "Enter") {
          clearTimeout(this._searchTimer);
          this._search();
        } else if (event.key === "Escape") {
          this._closeSearch();
        }
      });
      this._input.addEventListener("focus", () => {
        if (this._results?.length) this._panel.hidden = false;
      });
      this._clear.addEventListener("click", () => {
        this._closeSearch();
        this._input.focus();
      });
      // Touching the map closes the list, like a map app
      root.querySelector(".map").addEventListener("pointerdown", () => {
        this._panel.hidden = true;
      });
    }

    /** The vehicle's device, which the search and send actions take. */
    _deviceId() {
      return this._hass?.entities?.[this._config.entity]?.device_id;
    }

    _closeSearch() {
      this._removePins();
      clearTimeout(this._searchTimer);
      this._searchSeq = (this._searchSeq ?? 0) + 1;
      this._input.value = "";
      this._clear.hidden = true;
      this._results = [];
      this._panel.hidden = true;
      this._panel.replaceChildren();
    }

    /**
     * Search as you type. Each search supersedes the one before, so a slower,
     * older response is dropped.
     */
    async _search() {
      const query = this._input.value.trim();
      if (query.length < 2) {
        this._searchSeq = (this._searchSeq ?? 0) + 1;
        this._results = [];
        this._panel.hidden = true;
        return;
      }
      const seq = (this._searchSeq = (this._searchSeq ?? 0) + 1);
      if (!this._results?.length) this._showPanelStatus("Searching…");
      let results;
      try {
        const response = await this._hass.callWS({
          type: "call_service",
          domain: "rivian",
          service: "search_places",
          service_data: { device_id: this._deviceId(), query, max_results: SEARCH_MAX_RESULTS },
          return_response: true,
        });
        if (seq !== this._searchSeq) return;
        results = sortByDriveTime(response?.response?.results);
      } catch (err) {
        if (seq !== this._searchSeq) return;
        this._results = [];
        this._showPanelStatus(`Couldn't search: ${err?.message ?? err}`);
        return;
      }
      this._results = results;
      if (!results.length) {
        this._showPanelStatus(`No places found for "${query}"`);
        return;
      }
      const lengthUnit = this._hass.config?.unit_system?.length;
      this._panel.replaceChildren(
        ...results.map((place) => {
          const row = document.createElement("button");
          row.className = "place";
          row.setAttribute("role", "option");
          row.innerHTML = `<svg viewBox="0 0 24 24" aria-hidden="true"><path d="${PIN_PATH}"/></svg>
            <div class="text"><div class="name"></div><div class="detail"></div></div>
            <div class="drive"><div class="distance"></div><div class="duration"></div></div>`;
          row.querySelector(".name").textContent = place.name;
          row.querySelector(".detail").textContent = place.address ?? "";
          row.querySelector(".distance").textContent =
            formatDriveDistance(place.drive_distance, lengthUnit) ?? "";
          row.querySelector(".duration").textContent =
            formatDriveDuration(place.drive_duration) ?? "";
          row.addEventListener("click", () => this._choose(place));
          return row;
        })
      );
      this._panel.hidden = false;
      this._showPins(results);
    }

    _showPanelStatus(text) {
      const status = document.createElement("div");
      status.className = "status";
      status.textContent = text;
      this._panel.replaceChildren(status);
      this._panel.hidden = false;
    }

    /** Show a chosen place in the sheet, to send it from there. */
    _choose(place) {
      this._panel.hidden = true;
      this._input.value = place.name;
      this._clear.hidden = false;
      this._input.blur();
      this._preview = place;
      this._notice = undefined;
      // The place's sheet first, so the pins are fitted clear of it
      this._renderSheet();
      this._showPins([place]);
    }

    /**
     * Mark places on the map (the search's results, or the chosen one) and bring
     * them into view with the vehicle, through the map's engine as the route's
     * stops are. A tap on a mark chooses that place. Without the engine, places
     * are only listed.
     */
    _showPins(places) {
      this._removePins(false);
      const engine = this._map?._engine;
      if (!canNumberStops(engine)) return;
      const points = [];
      this._pins = [];
      for (const place of places) {
        const { latitude, longitude } = place.location ?? {};
        if (typeof latitude !== "number" || typeof longitude !== "number") continue;
        const element = document.createElement("div");
        element.setAttribute("role", "button");
        element.setAttribute("aria-label", place.name);
        Object.assign(element.style, {
          width: "100%",
          height: "100%",
          boxSizing: "border-box",
          borderRadius: "50%",
          border: "3px solid #fff",
          boxShadow: "0 1px 3px rgba(0, 0, 0, 0.4)",
          background: "var(--error-color, #db4437)",
          cursor: "pointer",
        });
        element.addEventListener("click", (event) => {
          event.stopPropagation();
          this._choose(place);
        });
        try {
          this._pins.push(
            engine.addMarker(element, [latitude, longitude], {
              size: places.length > 1 ? [16, 16] : [22, 22],
              title: place.name,
              interactive: true,
              raised: true,
            })
          );
        } catch (err) {
          console.warn("Rivian trip card: couldn't mark a place", err);
          return;
        }
        points.push([latitude, longitude]);
      }
      const vehicle = this._hass.states[this._relatedEntities().vehicle]?.attributes;
      if (typeof vehicle?.latitude === "number") points.push([vehicle.latitude, vehicle.longitude]);
      if (points.length) this._map.fitBounds?.(points, { padding: this._clearOfCovers() });
    }

    /** Remove the places' marks, and fit the map to the trip or vehicle again. */
    _removePins(refit = true) {
      if (!this._pins?.length) return;
      for (const pin of this._pins) {
        try {
          pin.remove();
        } catch {
          // Already gone with a replaced engine
        }
      }
      this._pins = [];
      if (!refit) return;
      this._entitiesKey = undefined;
      this._update();
    }

    /**
     * Whether the trip was just ended here: the card hides it from the tap on
     * End, while the vehicle (up to a minute when asleep) catches up.
     */
    _tripEnded(destination) {
      return (
        this._endedStops !== undefined &&
        stopPlacesKey(destination?.attributes.stops) === this._endedStops
      );
    }

    /** The trip being navigated, from the Destination sensor, or null. */
    _trip() {
      const destination = this._hass?.states[this._config.entity];
      const stops = destination?.attributes.stops ?? [];
      if (!destination || !stops.length || this._tripEnded(destination)) return null;
      return { name: destination.state, attributes: destination.attributes, stops };
    }

    /** A time of day for the sheet, as the stops' markers show it, or null. */
    _timeText(date) {
      if (!date || Number.isNaN(date.getTime())) return null;
      return this._formatTime()(date);
    }

    /**
     * The sheet at the bottom of the map, like a map app's: a chosen place with
     * its drive and Go, a send in progress, the trip being navigated with the
     * time left, its arrival, Stops and End, the route being updated, or the
     * trip's stops when listed (see _renderEditor).
     */
    _renderSheet() {
      const sheet = this.shadowRoot?.querySelector(".sheet");
      if (!sheet || !this._hass) return;
      if (!this._config.search) {
        sheet.hidden = true;
        return;
      }
      if (this._editing && !this._dragging) this._followTrip();
      // The search box goes while the stops are listed, which take its place,
      // and while the route is updated, so nothing is sent in between
      this.shadowRoot.querySelector(".top").hidden = Boolean(this._editing || this._updating);
      this._showOverview();
      if (this._editing) {
        // Drawn once when opened, and again only by its own changes, so state
        // updates don't interrupt a drag
        if (!this._editorShown) this._renderEditor(sheet);
        return;
      }
      sheet.classList.remove("expanded");
      this._editorShown = false;
      const trip = this._trip();
      const lengthUnit = this._hass.config?.unit_system?.length;
      const now = Date.now();
      let lead;
      let lines = [];
      const buttons = [];
      if (this._updating) {
        const last = this._updating[this._updating.length - 1];
        lines = [last?.name, "Updating the route…"];
      } else if (this._sending) {
        // Shown as the trip it will be from the tap on Go, while the vehicle
        // (up to a minute when asleep) catches up
        const place = this._sending;
        const status = this._retrying
          ? "Not picked up yet, sent again…"
          : this._sendTimer
            ? "Starting the route on the vehicle…"
            : "Sending…";
        if (trip) {
          ({ lead, lines } = this._tripSummary(trip, now));
          lines.push(`Adding ${place.name}: ${status.toLowerCase()}`);
        } else {
          const seconds = place.drive_duration;
          const sentAt = this._sentAt ?? now;
          if (typeof seconds === "number") {
            lead = Math.max(1, Math.round((seconds - (now - sentAt) / 1000) / 60));
          }
          const arrival =
            typeof seconds === "number" ? this._timeText(new Date(sentAt + seconds * 1000)) : null;
          const drive = [
            arrival && `Arrive ${arrival}`,
            formatDriveDistance(place.drive_distance, lengthUnit),
          ].filter(Boolean);
          lines = [place.name, drive.join(" · "), status];
        }
      } else if (this._preview) {
        const place = this._preview;
        const seconds = place.drive_duration;
        lead = typeof seconds === "number" ? Math.max(1, Math.round(seconds / 60)) : undefined;
        const arrival =
          typeof seconds === "number" ? this._timeText(new Date(now + seconds * 1000)) : null;
        const drive = [
          arrival && `Arrive ${arrival}`,
          formatDriveDistance(place.drive_distance, lengthUnit),
        ].filter(Boolean);
        lines = [place.name, drive.join(" · "), place.address];
        if (trip && placeInStops(trip.stops, place, { byName: false })) {
          lines[1] = "Already in this trip";
        } else {
          buttons.push(["send", trip ? "Add stop" : "Go", "primary"]);
        }
        buttons.push(["cancel", "×", "icon"]);
      } else if (trip) {
        ({ lead, lines } = this._tripSummary(trip, now));
        buttons.push(["stops", "Stops", "secondary"]);
        buttons.push(["end", "End", "danger"]);
      }
      if (this._notice) lines.push(this._notice);

      const key = JSON.stringify([lead, lines, buttons, this._hass.locale]);
      if (key === this._sheetKey) return;
      this._sheetKey = key;
      if (!lines.length) {
        sheet.hidden = true;
        sheet.replaceChildren();
        return;
      }

      const parts = [];
      if (lead !== undefined) {
        const time = document.createElement("div");
        time.className = "lead";
        time.innerHTML = `<span></span><small></small>`;
        // An hour or more: the hours big, the minutes under them
        const hours = Math.floor(lead / 60);
        time.firstChild.textContent = hours ? `${hours} h` : String(lead);
        time.lastChild.textContent = hours ? (lead % 60 ? `${lead % 60} min` : "") : "min";
        parts.push(time);
      }
      const text = document.createElement("div");
      text.className = "text";
      lines.forEach((line, index) => {
        if (!line) return;
        const element = document.createElement("div");
        element.className = index === 0 ? "name" : "detail";
        if (line === this._notice) element.classList.add("error");
        element.textContent = line;
        text.append(element);
      });
      parts.push(text);
      const actions = document.createElement("div");
      actions.className = "actions";
      for (const [action, label, style] of buttons) {
        const button = document.createElement("button");
        button.className = style === "icon" ? "icon-button" : `pill ${style}`;
        button.textContent = label;
        if (style === "icon") button.setAttribute("aria-label", "Close");
        button.addEventListener("click", () => this._act(action));
        actions.append(button);
      }
      parts.push(actions);
      sheet.replaceChildren(...parts);
      sheet.hidden = false;
    }

    /** The trip's minutes left, destination and arrival, for the sheet. */
    _tripSummary(trip, now) {
      const arrivalDate = new Date(trip.attributes.arrival);
      const left = (arrivalDate - now) / 60000;
      const charge = trip.attributes.arrival_state_of_charge;
      const arrival = this._timeText(arrivalDate);
      const details = [
        arrival && `Arrive ${arrival}`,
        typeof charge === "number" && `${Math.round(charge)}% on arrival`,
        stopCount(trip.stops),
      ].filter(Boolean);
      return {
        lead: Number.isFinite(left) ? Math.max(0, Math.round(left)) : undefined,
        lines: [trip.name, details.join(" · ")],
      };
    }

    _act(action) {
      if (action === "send") this._send(this._preview);
      else if (action === "end") this._endTrip();
      else if (action === "stops") this._openStops();
      else {
        this._preview = undefined;
        this._notice = undefined;
        this._closeSearch();
        this._renderSheet();
      }
    }

    _openStops() {
      const trip = this._trip();
      if (!trip) return;
      this._editing = chosenStops(trip.stops).map((stop) => ({ ...stop }));
      this._editingFrom = stopPlacesKey(this._editing);
      this._editorShown = false;
      this._renderSheet();
    }

    _closeStops() {
      this._editing = undefined;
      this._renderSheet();
    }

    /**
     * Keep the open list in step with the trip: closed when the trip ends,
     * drawn again from the trip while unchanged here, and without the stops
     * the trip no longer has (a stop passed) once changed here.
     */
    _followTrip() {
      const trip = this._trip();
      if (!trip) {
        this._editing = undefined;
        return;
      }
      const tripStops = chosenStops(trip.stops);
      const tripKey = stopPlacesKey(tripStops);
      if (tripKey === this._editingFrom) return;
      if (stopPlacesKey(this._editing) === this._editingFrom) {
        this._editing = tripStops.map((stop) => ({ ...stop }));
      } else {
        const kept = new Set(tripStops.map((stop) => stopPlacesKey([stop])));
        this._editing = this._editing.filter((stop) => kept.has(stopPlacesKey([stop])));
      }
      this._editingFrom = tripKey;
      this._editorShown = false;
    }

    /**
     * The trip's stops, like the Rivian app's list: numbered in trip order with
     * the destination last, each with a handle to drag it and a button to remove
     * it. The vehicle's charging stops are listed where they fall, but can't be
     * moved: the vehicle plans them again, so they go once the stops change.
     */
    _renderEditor(sheet) {
      this._editorShown = true;
      this._sheetKey = undefined;
      sheet.classList.add("expanded");
      const head = document.createElement("div");
      head.className = "editor-head";
      head.innerHTML = `<div class="name">Stops</div>
        <button class="icon-button" aria-label="Close">×</button>`;
      head.querySelector("button").addEventListener("click", () => this._closeStops());

      const list = document.createElement("ol");
      list.className = "stops";
      // Arrival times are the trip's: once the stops change, they no longer apply
      const changed = stopPlacesKey(this._editing) !== this._editingFrom;
      const trip = this._trip();
      let chosen = 0;
      const shown =
        changed || !trip
          ? this._editing
          : trip.stops.map((stop) => (stop.charging ? stop : (this._editing[chosen++] ?? stop)));
      let editable = 0;
      const rows = shown.map((stop) => {
        if (stop.charging) return this._showOnTap(this._chargingRow(stop), stop);
        // With changes pending, a tap would drop them: Update route or close
        const tappable = !changed;
        const index = editable++;
        const row = document.createElement("li");
        row.className = "stop";
        row.stop = stop;
        row.innerHTML = `<div class="marker"></div>
          <div class="text"><div class="name"></div><div class="detail"></div></div>
          <div class="handle" role="button" tabindex="0" aria-label="Move (arrow keys)"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="${DRAG_PATH}"/></svg></div>
          <button class="icon-button remove" aria-label="Remove">×</button>`;
        row.querySelector(".text .name").textContent = stop.name;
        const arrival =
          !changed && this._timeText(stop.arrival ? new Date(stop.arrival) : null);
        const charge =
          !changed && typeof stop.arrival_state_of_charge === "number"
            ? `${Math.round(stop.arrival_state_of_charge)}%`
            : null;
        row.querySelector(".text .detail").textContent = [arrival && `Arrive ${arrival}`, charge]
          .filter(Boolean)
          .join(" · ");
        row.querySelector(".remove").addEventListener("click", () => {
          this._editing = this._editing.filter((_, i) => i !== index);
          this._renderEditor(sheet);
        });
        this._dragHandle(row, list, sheet);
        this._moveByKeys(row, index, sheet);
        return tappable ? this._showOnTap(row, stop) : row;
      });
      list.append(...rows);
      this._numberStops(list);

      // Adding goes through the search, which would drop changes pending here
      const add = document.createElement("button");
      add.className = "add-stop";
      add.textContent = "+ Add stop";
      add.hidden = changed;
      add.addEventListener("click", () => {
        this._closeStops();
        this._input?.focus();
      });

      const foot = document.createElement("div");
      foot.className = "editor-foot";
      const note = document.createElement("div");
      note.className = "note";
      const charging = shown.some((stop) => stop.charging);
      note.textContent = changed
        ? "Charging stops are planned again"
        : charging
          ? "The vehicle plans the charging stops"
          : "";
      const update = document.createElement("button");
      update.className = this._editing.length ? "pill primary" : "pill danger";
      update.textContent = this._editing.length ? "Update route" : "End trip";
      update.disabled = !changed;
      update.addEventListener("click", () => this._updateRoute(this._editing));
      foot.append(note, update);

      sheet.replaceChildren(head, list, add, foot);
      sheet.hidden = false;
    }

    /**
     * Tapping a stop's number or name (or Enter on its name) closes the list and
     * zooms the map to it.
     */
    _showOnTap(row, stop) {
      if (typeof stop.latitude !== "number" || typeof stop.longitude !== "number") return row;
      const show = () => {
        this._closeStops();
        this._map?.fitBounds?.([[stop.latitude, stop.longitude]], {
          zoom: 15,
          fly: true,
          padding: this._clearOfCovers(),
        });
      };
      for (const part of row.querySelectorAll(".marker, .text")) {
        part.addEventListener("click", show);
      }
      const text = row.querySelector(".text");
      text.tabIndex = 0;
      text.setAttribute("role", "button");
      text.addEventListener("keydown", (event) => {
        if (event.key !== "Enter" && event.key !== " ") return;
        event.preventDefault();
        show();
      });
      return row;
    }

    /** Move a stop with the arrow keys on its handle, keeping the handle focused. */
    _moveByKeys(row, index, sheet) {
      row.querySelector(".handle").addEventListener("keydown", (event) => {
        const to = { ArrowUp: index - 1, ArrowDown: index + 1 }[event.key];
        if (to === undefined) return;
        event.preventDefault();
        if (to < 0 || to >= this._editing.length) return;
        this._editing = moveItem(this._editing, index, to);
        this._renderEditor(sheet);
        sheet.querySelectorAll(".stop:not(.charging) .handle")[to]?.focus();
      });
    }

    /** A charging stop the vehicle planned, in the list: it can't be moved or removed. */
    _chargingRow(stop) {
      const row = document.createElement("li");
      row.className = "stop charging";
      row.innerHTML = `<div class="marker"></div>
        <div class="text"><div class="name"></div><div class="detail"></div></div>`;
      const { place, network } = chargerName(stop.name);
      row.querySelector(".text .name").textContent = place || "Charging stop";
      const arrival = this._timeText(stop.arrival ? new Date(stop.arrival) : null);
      row.querySelector(".text .detail").textContent = [network, arrival && `Arrive ${arrival}`]
        .filter(Boolean)
        .join(" · ");
      const charge = document.createElement("div");
      charge.className = "detail";
      charge.textContent = chargeDetail(stop);
      row.querySelector(".text").append(charge);
      return row;
    }

    /** Number the listed stops, with a flag for the destination. */
    _numberStops(list) {
      const rows = [...list.children];
      rows.forEach((row, index) => {
        const marker = row.querySelector(".marker");
        if (index === rows.length - 1) {
          marker.innerHTML = `<svg viewBox="0 0 24 24" aria-hidden="true"><path d="${FLAG_PATH}"/></svg>`;
        } else {
          marker.textContent = String(index + 1);
        }
      });
    }

    /**
     * Drag a stop by its handle with a mouse, pen or finger: the row moves among
     * the others as it passes their middles, and the order is kept on release.
     */
    _dragHandle(row, list, sheet) {
      const handle = row.querySelector(".handle");
      handle.addEventListener("pointerdown", (event) => {
        event.preventDefault();
        this._dragging = true;
        // Charging stops are planned again for the new order
        list.querySelectorAll(".stop.charging").forEach((r) => r.remove());
        this._numberStops(list);
        // Followed on the window: moving the row in the list would release a
        // pointer capture on its handle
        const pointer = event.pointerId;
        row.classList.add("dragging");
        const move = (moveEvent) => {
          if (moveEvent.pointerId !== pointer) return;
          const others = [...list.children].filter((r) => r !== row);
          const before = others.find((r) => {
            const box = r.getBoundingClientRect();
            return moveEvent.clientY < box.top + box.height / 2;
          });
          if (before) {
            if (row.nextSibling !== before) list.insertBefore(row, before);
          } else if (list.lastChild !== row) {
            list.append(row);
          }
          this._numberStops(list);
        };
        const drop = (upEvent) => {
          if (upEvent.pointerId !== pointer) return;
          window.removeEventListener("pointermove", move);
          window.removeEventListener("pointerup", drop);
          window.removeEventListener("pointercancel", drop);
          row.classList.remove("dragging");
          this._dragging = false;
          this._editing = [...list.children].map((r) => r.stop);
          this._renderEditor(sheet);
        };
        window.addEventListener("pointermove", move);
        window.addEventListener("pointerup", drop);
        window.addEventListener("pointercancel", drop);
      });
    }

    /**
     * Wait for the Destination sensor to show something, checked on every state
     * update. Resolves true when it does, false after `ms`.
     */
    _waitFor(predicate, ms) {
      return new Promise((resolve) => {
        const waiter = {
          check: () => {
            if (!predicate(this._hass.states[this._config.entity])) return;
            done(true);
          },
        };
        const done = (value) => {
          clearTimeout(waiter.timer);
          this._waiters = (this._waiters ?? []).filter((w) => w !== waiter);
          resolve(value);
        };
        waiter.timer = setTimeout(() => done(false), ms);
        this._waiters = [...(this._waiters ?? []), waiter];
        waiter.check();
      });
    }

    /**
     * Send the stops again as a new trip, in their new order. Send trip ends
     * the trip first, but a sleeping vehicle loses a trip sent right after End
     * trip, so this ends it, waits until it's gone (or about a minute and a
     * half, for a vehicle that's offline), then sends the new one, once more if
     * it isn't picked up.
     */
    async _updateRoute(stops) {
      this._editing = undefined;
      if (!stops.length) {
        this._endTrip();
        return;
      }
      this._updating = stops;
      this._notice = undefined;
      this._dragging = false;
      this._endedStops = stopPlacesKey(this._trip()?.stops);
      this._refreshView();
      const fail = (notice) => {
        this._updating = undefined;
        this._endedStops = undefined;
        this._setNotice(notice);
        this._refreshView();
      };
      try {
        await this._hass.callService("rivian", "end_trip", { device_id: this._deviceId() });
        // Sent even if the vehicle doesn't report it gone: Rivian accepted End
        // trip, and Send trip ends the trip first anyway
        await this._waitFor(
          (destination) => !destination?.attributes.stops?.length,
          SEND_CONFIRM_MS
        );
        for (const wait of [SEND_RETRY_MS, SEND_CONFIRM_MS]) {
          await this._hass.callService("rivian", "send_trip", {
            device_id: this._deviceId(),
            // A stop without a name is named by the action
            stops: stops.map(({ name, latitude, longitude }) => ({
              ...(name ? { name } : {}),
              location: { latitude, longitude },
            })),
          });
          const sent = await this._waitFor(
            (destination) => sameStops(destination?.attributes.stops, stops),
            wait
          );
          // Removed meanwhile: the card no longer sees the trip, so it's sent
          // just once
          if (!this.isConnected) {
            this._updating = undefined;
            this._endedStops = undefined;
            return;
          }
          if (sent) {
            this._updating = undefined;
            this._refreshView();
            return;
          }
        }
        fail("The vehicle hasn't picked up the new route. It may be offline.");
      } catch (err) {
        fail(`Couldn't update the route: ${err?.message ?? err}`);
      }
    }

    /**
     * Send a place to the vehicle, then wait for it to show up in the trip's
     * stops: the action returns once Rivian accepts it, and a sleeping vehicle
     * takes up to about a minute to pick it up.
     */
    async _send(place, retry = false) {
      if (!place || (this._sending && !retry)) return;
      this._sending = place;
      this._preview = undefined;
      this._notice = undefined;
      if (!retry) {
        this._sentAt = Date.now();
        // Without the trip just ended here, which the vehicle may still report
        this._stopsBefore = stopPlacesKey(this._trip()?.stops);
      }
      clearTimeout(this._sendTimer);
      this._sendTimer = undefined;
      this._retrying = retry;
      this._renderSheet();
      try {
        await this._hass.callService("rivian", "send_location", {
          device_id: this._deviceId(),
          location: place.location,
          name: place.name,
          address: place.address,
          place_id: place.place_id,
        });
      } catch (err) {
        if (this._sending !== place) return;
        // The vehicle may have picked up the first send meanwhile
        if (retry && this._pickedUp(place)) {
          this._finishSend();
          this._closeSearch();
          this._renderSheet();
          return;
        }
        this._finishSend();
        this._preview = place;
        this._setNotice(`Couldn't send it: ${err?.message ?? err}`);
        this._renderSheet();
        return;
      }
      // Removed, or replaced by another send, while Rivian was answering
      if (!this.isConnected || this._sending !== place) return;
      this._sendTimer = setTimeout(
        () => {
          if (!retry) {
            // Sent again only while the trip is as it was: once it changed,
            // the vehicle has the place, perhaps under another name
            if (stopPlacesKey(this._trip()?.stops) === this._stopsBefore) {
              this._send(place, true);
            } else {
              this._finishSend();
              this._closeSearch();
              this._renderSheet();
            }
            return;
          }
          this._finishSend();
          this._preview = place;
          this._setNotice("The vehicle hasn't picked it up. It may be offline.");
          this._renderSheet();
        },
        retry ? SEND_CONFIRM_MS : SEND_RETRY_MS
      );
      this._renderSheet();
      this._checkSent();
    }

    /** Once the sent place is among the trip's new stops, show the trip. */
    _checkSent() {
      if (!this._sending || !this._sendTimer || !this._pickedUp(this._sending)) return;
      this._finishSend();
      this._closeSearch();
      this._renderSheet();
    }

    /** Whether the trip changed since the send, and has the place. */
    _pickedUp(place) {
      const stops = this._trip()?.stops ?? [];
      return stopPlacesKey(stops) !== this._stopsBefore && placeInStops(stops, place);
    }

    /**
     * A line under the sheet, kept until the next action or until the trip
     * changes, which makes it stale.
     */
    _setNotice(text) {
      this._notice = text;
      this._noticeStops = stopPlacesKey(this._hass?.states[this._config.entity]?.attributes.stops);
    }

    _finishSend() {
      clearTimeout(this._sendTimer);
      this._sendTimer = undefined;
      this._sending = undefined;
      this._retrying = false;
    }

    /** End the trip, hiding it at once, and again if Rivian refuses (see _tripEnded). */
    async _endTrip() {
      const destination = this._hass.states[this._config.entity];
      this._endedStops = stopPlacesKey(destination?.attributes.stops);
      this._notice = undefined;
      this._refreshView();
      try {
        await this._hass.callService("rivian", "end_trip", { device_id: this._deviceId() });
      } catch (err) {
        this._endedStops = undefined;
        this._setNotice(`Couldn't end the trip: ${err?.message ?? err}`);
        this._refreshView();
        return;
      }
      clearTimeout(this._endTimer);
      this._endTimer = setTimeout(() => {
        // Already gone (or replaced) by now
        if (this._endedStops === undefined) return;
        // Still the same trip: the vehicle didn't end it, so show it again
        const stops = this._hass.states[this._config.entity]?.attributes.stops;
        this._endedStops = undefined;
        if (stops?.length) this._setNotice("The vehicle hasn't ended the trip.");
        this._refreshView();
      }, SEND_CONFIRM_MS);
    }

    /** Redraw the map's route and the sheet, as the trip shown changed. */
    _refreshView() {
      this._routeKey = undefined;
      this._entitiesKey = undefined;
      this._update();
      this._renderSheet();
    }

    /** Called on every state update: a sent place or an ended trip may have arrived. */
    _refreshSearch() {
      if (!this._config?.search) return;
      this._checkSent();
      const destination = this._hass.states[this._config.entity];
      // The ended trip is gone (or replaced): stop hiding it
      if (this._endedStops !== undefined && !this._tripEnded(destination)) {
        this._endedStops = undefined;
        clearTimeout(this._endTimer);
      }
      if (
        this._notice &&
        stopPlacesKey(destination?.attributes.stops) !== this._noticeStops
      ) {
        this._notice = undefined;
      }
      this._renderSheet();
    }

    /**
     * The vehicle and next stop on the same device as the destination sensor.
     * The card gets every state update, so the entity registry is only searched
     * again when it or the card's configuration changes.
     */
    _relatedEntities() {
      const registry = this._hass.entities ?? {};
      const cache = this._relatedCache;
      if (cache?.registry === registry && cache.config === this._config) {
        return cache.related;
      }
      const device = registry[this._config.entity]?.device_id;
      const onDevice = Object.values(registry).filter(
        (e) => device && e.device_id === device && e.platform === "rivian"
      );
      const vehicle =
        this._config.vehicle ??
        onDevice.find((e) => e.entity_id.startsWith("device_tracker."))?.entity_id;
      const nextStop = onDevice.find((e) => e.translation_key === "next_stop")?.entity_id;
      const related = { vehicle, nextStop };
      this._relatedCache = { registry, config: this._config, related };
      return related;
    }

    _update() {
      if (!this._hass || !this._config || !this.shadowRoot) return;
      const message = this.shadowRoot.querySelector(".message");
      const container = this.shadowRoot.querySelector(".map");
      const destination = this._hass.states[this._config.entity];
      const show = (text) => {
        message.textContent = text;
        message.hidden = false;
        container.hidden = true;
        this.shadowRoot.querySelector(".overview").hidden = true;
      };

      if (!destination) return show(`Entity not found: ${this._config.entity}`);
      const { trip_start: tripStart, arrival } = destination.attributes;
      const route = this._tripEnded(destination) ? undefined : destination.attributes.route;
      const { vehicle, nextStop } = this._relatedEntities();
      if (!route && !vehicle) return show("Not navigating");
      if (this._mapLoaded === false) return show("The map couldn't be loaded");
      if (!this._mapLoaded) return show("Loading map…");

      message.hidden = true;
      container.hidden = false;
      if (!this._map) {
        this._map = document.createElement("ha-map");
        // The map's own entity markers, such as the vehicle's, smaller than their
        // usual 48px, to leave the stops around them in view; the map anchors
        // them to match
        this._map.style.setProperty("--ha-marker-size", "34px");
        this._map.style.setProperty("--ha-marker-font-size", "16px");
        container.append(this._map);
      }
      this._map.hass = this._hass;

      const next = this._hass.states[nextStop]?.attributes;
      // With numbered stops, the vehicle is the only entity shown: the destination
      // is drawn as the last stop, so it's labelled with its own name rather than
      // the sensor's
      const numbered =
        Boolean(route) &&
        canNumberStops(this._map._engine) &&
        this._map._engine !== this._failedEngine;
      const entities = numbered
        ? [vehicle].filter(Boolean)
        : mapEntities({
            route,
            vehicle,
            nextStop,
            destination: this._config.entity,
            nextStopIsDestination:
              next?.latitude === destination.attributes.latitude &&
              next?.longitude === destination.attributes.longitude,
          });
      // The live ETA changes often while driving: only refresh the stops (their
      // times, and which is next) then, and refit the map just when what's shown
      // changes (a trip starting, ending or being rerouted). Redraw too once the
      // map's engine is ready.
      const stops = destination.attributes.stops ?? [];
      const entitiesKey = entities.join(",");
      // Numbered stops only show the stops; the fallback path also times its points
      // with the time settings, so stops are relabeled when they change
      const { locale, config } = this._hass;
      const timeSettings = [
        locale?.language,
        locale?.time_format,
        locale?.time_zone,
        config?.time_zone,
      ];
      const timingKey = JSON.stringify(
        numbered ? [timeSettings, stops] : [tripStart, arrival, stops]
      );
      const viewChanged = route !== this._routeKey || entitiesKey !== this._entitiesKey;
      const engineChanged = numbered && this._map._engine !== this._routeEngine;
      if (route && !this._map._engine && this.isConnected) this._retryForEngine();
      // Shown again over the same route, after a message hid it
      this._showOverview();
      if (!viewChanged && !engineChanged && timingKey === this._timingKey) return;
      // The stops without their times: when only the times change, the numbered
      // markers are relabeled in place, so a tapped one's tooltip stays open (and
      // a second tap opens its sensor) and keyboard focus isn't lost
      const stopsKey = JSON.stringify(stops.map(({ arrival: _, ...stop }) => stop));
      if (
        !viewChanged &&
        !engineChanged &&
        numbered &&
        this._relabels &&
        stopsKey === this._stopsKey
      ) {
        this._timingKey = timingKey;
        this._relabelStops(stops);
        return;
      }
      this._routeKey = route;
      this._entitiesKey = entitiesKey;
      this._timingKey = timingKey;
      this._stopsKey = stopsKey;
      this._drawRoute({ route, tripStart, arrival, stops, nextStop });
      if (numbered && this._map._engine === this._failedEngine) {
        // Numbering the stops just failed: show the fallback's markers now
        this._entitiesKey = undefined;
        this._update();
        return;
      }
      this._showOverview();
      if (!viewChanged) return;

      // The vehicle keeps the map's usual marker; without numbered stops, the
      // destination and next stop show their icons rather than a name label,
      // which is large and splits emoji in names
      this._map.entities = entities.map((entity_id) =>
        entity_id === vehicle ? { entity_id } : { entity_id, label_mode: "icon" },
      );
      // Without a trip, follow the vehicle as it moves
      this._map.autoFit = !route;
      if (numbered && typeof this._map.fitBounds === "function") {
        // Fit the whole route, which isn't one of the map's own entities or
        // paths, clear of the trip's sheet: drawn first, for a new trip
        this._renderSheet();
        const points = this._routePoints();
        if (points.length) this._map.fitBounds(points, this._routeFit());
      } else {
        this._map.fitMap?.({ unpause_autofit: true });
      }
    }

    /**
     * The whole trip, to fit the map to: the route, its stops and the vehicle.
     * Empty without a route drawn with numbered stops, where the map fits itself.
     */
    _routePoints() {
      const destination = this._hass?.states[this._config.entity];
      const route = this._tripEnded(destination) ? undefined : destination?.attributes.route;
      if (!route || !this._routeHandles?.length) return [];
      const location = this._hass.states[this._relatedEntities().vehicle]?.attributes;
      const points = [
        ...decodeRoute(route),
        ...(destination.attributes.stops ?? []).map((s) => [s.latitude, s.longitude]),
      ];
      if (typeof location?.latitude === "number") {
        points.push([location.latitude, location.longitude]);
      }
      return points.filter(([lat, lng]) => typeof lat === "number" && typeof lng === "number");
    }

    /**
     * Padding for fitting the map, in pixels, so what's fitted isn't under the
     * search box at the top or the trip's sheet at the bottom.
     */
    _clearOfCovers() {
      const root = this.shadowRoot;
      const top = root?.querySelector(".top");
      const box = root?.querySelector(".box");
      const sheet = root?.querySelector(".sheet");
      const padding = {
        top: top && !top.hidden && box ? top.offsetTop + box.offsetHeight + 10 : 0,
        // The stops' list covers the map anyway: fitted as if it were closed
        bottom: sheet && !sheet.hidden && !this._editing ? sheet.offsetHeight + 20 : 0,
      };
      // A small map keeps some room to fit in, or the map can't fit at all
      const room = (root?.querySelector(".map")?.offsetHeight ?? 0) - 80;
      const covered = padding.top + padding.bottom;
      if (covered > room) {
        const scale = Math.max(room, 0) / covered;
        padding.top = Math.floor(padding.top * scale);
        padding.bottom = Math.floor(padding.bottom * scale);
      }
      return padding;
    }

    /** Fitting the whole route: clear of the covers, with a small margin. */
    _routeFit(options = {}) {
      const padding = this._clearOfCovers();
      // The vehicle's marker stands about 50px above its location (34px plus
      // its tail), so it isn't tucked under the search box at the top
      if (padding.top) padding.top += 50;
      return { ...options, pad: 0.1, padding };
    }

    /** The whole-route button: with a route drawn, while the stops aren't listed. */
    _showOverview() {
      const button = this.shadowRoot?.querySelector(".overview");
      if (!button) return;
      const map = this.shadowRoot.querySelector(".map");
      button.hidden = Boolean(this._editing) || !this._routeHandles?.length || map.hidden;
    }

    _removeRouteLayer() {
      for (const handle of this._routeHandles ?? []) {
        try {
          handle.remove();
        } catch {
          // Already gone with a failed or replaced engine
        }
      }
      this._routeHandles = undefined;
      this._routeEngine = undefined;
      this._relabels = undefined;
    }

    _drawRoute({ route, tripStart, arrival, stops, nextStop }) {
      this._removeRouteLayer();
      this._map.paths = [];
      if (!route) return;

      const engine = this._map._engine;
      if (canNumberStops(engine) && engine !== this._failedEngine) {
        try {
          this._drawNumbered({ engine, route, stops, nextStop });
          return;
        } catch (err) {
          // The engine is internal to Home Assistant's map, so its API can change
          console.warn("Rivian trip card: falling back to the map's paths", err);
          this._removeRouteLayer();
          this._failedEngine = engine;
        }
      }

      // The engine isn't ready yet (or can't number stops): use the map's
      // paths, and check again shortly if it's just not ready
      const path = buildRoutePath(route, tripStart, arrival);
      this._map.paths = path ? [path] : [];
      if (engine) return;
      this._retryForEngine();
    }

    /** Draw the route and numbered stops through the map's engine. */
    _drawNumbered({ engine, route, stops, nextStop }) {
      const style = typeof getComputedStyle === "function" ? getComputedStyle(this._map) : null;
      const color =
        style?.getPropertyValue("--dark-primary-color").trim() || "#03a9f4";
      const chargingColor =
        style?.getPropertyValue("--success-color").trim() || "#43a047";
      const layer = buildRouteLayer(route, color);
      // Drawn for this engine even when there's no usable route, so it isn't
      // redrawn on every state update
      this._routeEngine = engine;
      if (!layer) return;
      this._routeHandles = [engine.addPath(layer)];
      this._relabels = new Map();
      const markers = stopMarkers(stops, { formatTime: this._formatTime() });
      // The next stop is placed last, on top of any stops it overlaps
      const ordered = [...markers.filter((m) => !m.next), ...markers.filter((m) => m.next)];
      for (const marker of ordered) {
        const size = marker.next ? 34 : 22;
        const { element, relabel } = markerElement(marker, {
          color,
          chargingColor,
          // The next stop opens the Next stop sensor, and the others the
          // Destination sensor, which lists every stop. The destination's flag
          // always opens the Destination sensor, even when it's also next.
          // Looked up as it opens, as a marker is kept while only times change
          onOpen: () =>
            this._openMoreInfo(
              marker.next && !marker.destination
                ? this._relatedEntities().nextStop
                : undefined
            ),
        });
        this._routeHandles.push(
          engine.addMarker(element, marker.location, {
            size: [size, size],
            title: marker.title,
            // Its own tooltip replaces the browser's
            nativeTitle: false,
            interactive: true,
            raised: marker.next,
          })
        );
        // Above the vehicle's marker (the next stop above the other stops), and
        // still under the map's controls, at 2
        element.style.zIndex = marker.next ? "2" : "1";
        this._relabels.set(marker.number, relabel);
      }
      this._routeEngine = engine;
    }

    /** Format an arrival time with the user's time settings. */
    _formatTime() {
      const language = this._hass.locale?.language;
      const options = timeFormatOptions(this._hass.locale, this._hass.config?.time_zone);
      return (date) => date.toLocaleTimeString(language, options);
    }

    /** Update the numbered markers' names and arrival times in place. */
    _relabelStops(stops) {
      for (const marker of stopMarkers(stops, { formatTime: this._formatTime() })) {
        this._relabels.get(marker.number)?.(marker);
      }
    }

    /** Open an entity's more-info dialog, by default the Destination sensor's. */
    _openMoreInfo(entityId) {
      this.dispatchEvent(
        new CustomEvent("hass-more-info", {
          detail: { entityId: entityId || this._config.entity },
          bubbles: true,
          composed: true,
        })
      );
    }

    /** Check for the map's engine again shortly, until it's ready or the limit. */
    _retryForEngine() {
      if (this._engineRetry || (this._engineRetries ?? 0) >= ENGINE_RETRY_LIMIT) return;
      this._engineRetries = (this._engineRetries ?? 0) + 1;
      this._engineRetry = setTimeout(() => {
        this._engineRetry = undefined;
        this._update();
      }, 500);
    }
  }

  const LABELS = {
    entity: "Destination sensor",
    title: "Title",
    vehicle: "Vehicle location",
    search: "Place search",
  };
  const HELPERS = {
    vehicle: "Optional; found automatically from the destination sensor's vehicle",
    search: "Search for places and send one to the vehicle's navigation",
  };

  class RivianTripCardEditor extends HTMLElement {
    setConfig(config) {
      this._config = config;
      this._render();
    }

    set hass(hass) {
      this._hass = hass;
      this._render();
    }

    /**
     * The form's schema, rebuilt only when the Destination sensors change: the
     * editor gets every state update, and a new schema re-renders the form. The
     * entity registry is only searched again when it changes.
     */
    _schema() {
      const entities = this._hass.entities;
      if (this._schemaCache?.entities === entities) return this._schemaCache.schema;
      const destinations = destinationSensors(entities);
      const key = destinations.join(",");
      const schema =
        this._schemaCache?.key === key
          ? this._schemaCache.schema
          : this._buildSchema(destinations);
      this._schemaCache = { entities, key, schema };
      return schema;
    }

    _buildSchema(destinations) {
      return [
        {
          name: "entity",
          required: true,
          selector: {
            entity: destinations.length
              ? { include_entities: destinations }
              : { filter: { integration: "rivian", domain: "sensor" } },
          },
        },
        { name: "title", selector: { text: {} } },
        { name: "search", selector: { boolean: {} } },
        {
          name: "vehicle",
          selector: {
            entity: { filter: { integration: "rivian", domain: "device_tracker" } },
          },
        },
      ];
    }

    _render() {
      if (!this._hass || !this._config) return;
      if (!this._form) {
        this._form = document.createElement("ha-form");
        this._form.computeLabel = (schema) => LABELS[schema.name];
        this._form.computeHelper = (schema) => HELPERS[schema.name];
        this._form.addEventListener("value-changed", (ev) =>
          this._changed(ev.detail.value)
        );
        this.append(this._form);
      }
      this._form.hass = this._hass;
      this._form.data = this._config;
      this._form.schema = this._schema();
    }

    _changed(value) {
      const config = { ...value };
      for (const key of ["title", "vehicle", "search"]) {
        if (!config[key]) delete config[key];
      }
      this._config = config;
      this.dispatchEvent(
        new CustomEvent("config-changed", {
          detail: { config },
          bubbles: true,
          composed: true,
        })
      );
    }
  }

  customElements.define(CARD_TYPE, RivianTripCard);
  customElements.define(EDITOR_TYPE, RivianTripCardEditor);
  window.customCards = window.customCards || [];
  window.customCards.push({
    type: CARD_TYPE,
    name: "Rivian trip",
    description:
      "A Rivian vehicle's location, and the route of its active navigation trip, on a map.",
    preview: true,
    documentationURL: "https://github.com/bretterer/home-assistant-rivian",
  });
}
