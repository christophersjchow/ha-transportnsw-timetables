const CARD_TYPE = "transportnsw-journey-map-card";
const WS_TYPE = "transportnsw_timetables/route_map";
const MAP_VERSION = 1;
const DEFAULT_TILE_URL = "https://tile.openstreetmap.org/{z}/{x}/{y}.png";
const DEFAULT_TILE_ATTRIBUTION = "© OpenStreetMap contributors";
const TILE_SIZE = 256;
const MIN_ZOOM = 3;
const MAX_ZOOM = 18;
const ROUTE_COLORS = [
  "#1665a8",
  "#a3438b",
  "#087f5b",
  "#b45309",
  "#5b54b2",
  "#ae3f46",
  "#147a88",
  "#595b63",
];

const MODE_DETAILS = {
  bus: { label: "Bus", icon: "mdi:bus" },
  train: { label: "Train", icon: "mdi:train" },
  metro: { label: "Metro", icon: "mdi:subway" },
  ferry: { label: "Ferry", icon: "mdi:ferry" },
  tram: { label: "Light rail", icon: "mdi:tram" },
  other: { label: "Other", icon: "mdi:transit-connection-variant" },
};

const HTMLElementBase = globalThis.HTMLElement ?? class {};

export function isCoordinate(value) {
  return (
    Array.isArray(value) &&
    value.length === 2 &&
    Number.isFinite(value[0]) &&
    Number.isFinite(value[1]) &&
    Math.abs(value[0]) <= 90 &&
    Math.abs(value[1]) <= 180
  );
}

export function validateCatalog(value, entityId) {
  if (!isRecord(value) || value.version !== MAP_VERSION) {
    throw new Error("This journey map version is not supported.");
  }
  if (value.entity_id !== entityId || typeof value.revision !== "string") {
    throw new Error("The journey map response does not match this sensor.");
  }
  if (!isRecord(value.journey) || !Array.isArray(value.variants)) {
    throw new Error("The journey map response is incomplete.");
  }

  const variants = value.variants.map((variant, index) => {
    if (
      !isRecord(variant) ||
      typeof variant.id !== "string" ||
      !Array.isArray(variant.legs)
    ) {
      throw new Error("The journey map contains an invalid route.");
    }
    const legs = variant.legs.map((leg) => validateLeg(leg));
    return {
      id: variant.id,
      mode: validMode(variant.mode) ? variant.mode : "other",
      legs,
      color: ROUTE_COLORS[index % ROUTE_COLORS.length],
    };
  });

  return {
    version: value.version,
    entityId,
    revision: value.revision,
    status: validStatus(value.status) ? value.status : "unavailable",
    attribution:
      typeof value.attribution === "string"
        ? value.attribution
        : "Transport for NSW",
    journey: {
      name: textValue(value.journey.name, "Configured journey"),
      feedId: textValue(value.journey.feed_id, ""),
      feedName: textValue(value.journey.feed_name, "Transport for NSW"),
      origin: normalizeStop(value.journey.origin),
      destination: normalizeDestination(value.journey.destination),
    },
    variants,
    truncated: value.truncated === true,
    omittedVariantCount: finiteNonnegativeInteger(value.omitted_variant_count),
  };
}

export function getVisibleRoutes(catalogs, modeFilter, hiddenRoutes) {
  const results = [];
  for (const catalog of catalogs) {
    for (const variant of catalog.variants) {
      if (modeFilter !== "all" && variant.mode !== modeFilter) continue;
      const key = routeKey(catalog.entityId, variant.id);
      if (hiddenRoutes.has(key)) continue;
      results.push({ catalog, variant, key });
    }
  }
  return results;
}

export function modeForRouteKey(catalogs, selectedRouteKey) {
  if (typeof selectedRouteKey !== "string") return null;
  for (const catalog of catalogs) {
    for (const variant of catalog.variants) {
      if (routeKey(catalog.entityId, variant.id) === selectedRouteKey) {
        return variant.mode;
      }
    }
  }
  return null;
}

export function departureRowsForRoute(entityState, variantId) {
  const attributes = entityState?.attributes;
  const departures = Array.isArray(attributes?.departures)
    ? attributes.departures
    : [];
  const associations = isRecord(attributes?.route_map_departures)
    ? attributes.route_map_departures
    : {};
  return departures.filter(
    (departure) =>
      isRecord(departure) &&
      typeof departure.id === "string" &&
      associations[departure.id] === variantId,
  );
}

export function catalogResponseIsCurrent(state, revision) {
  return (
    state?.attributes?.route_map_revision === revision &&
    state?.attributes?.route_map_status !== "loading"
  );
}

function validateLeg(leg) {
  if (!isRecord(leg)) throw new Error("The journey map contains an invalid leg.");
  const paths = Array.isArray(leg.paths)
    ? leg.paths
        .filter(
          (line) =>
            Array.isArray(line) && line.length >= 2 && line.every(isCoordinate),
        )
        .map((line) => line.map((point) => [point[0], point[1]]))
    : [];
  const stops = Array.isArray(leg.stops)
    ? leg.stops.filter(isRecord).map(normalizeStop)
    : [];
  return {
    routeId: textValue(leg.route_id, ""),
    line: textValue(leg.line, "Service"),
    mode: validMode(leg.mode) ? leg.mode : "other",
    color: isColor(leg.color) ? leg.color : null,
    geometrySource: ["shape", "stops", "none"].includes(leg.geometry_source)
      ? leg.geometry_source
      : "none",
    paths,
    stops,
  };
}

function normalizeStop(stop) {
  if (!isRecord(stop)) {
    return { stopId: "", name: "Stop", coordinates: null, platform: "" };
  }
  return {
    stopId: textValue(stop.stop_id, ""),
    name: textValue(stop.name, "Stop"),
    coordinates: isCoordinate(stop.coordinates)
      ? [stop.coordinates[0], stop.coordinates[1]]
      : null,
    platform: textValue(stop.platform, ""),
    parentStopId: textValue(stop.parent_stop_id, ""),
    coordinateSource: textValue(stop.coordinate_source, ""),
  };
}

function normalizeDestination(destination) {
  if (!isRecord(destination)) return { name: "Destination", stopIds: [] };
  return {
    name: textValue(destination.name, "Destination"),
    stopIds: Array.isArray(destination.stop_ids)
      ? destination.stop_ids.filter((item) => typeof item === "string")
      : [],
  };
}

function isRecord(value) {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

function textValue(value, fallback) {
  return typeof value === "string" ? value : fallback;
}

function validMode(value) {
  return typeof value === "string" && Object.hasOwn(MODE_DETAILS, value);
}

function validStatus(value) {
  return ["loading", "ready", "partial", "unavailable"].includes(value);
}

function finiteNonnegativeInteger(value) {
  return Number.isInteger(value) && value >= 0 ? value : 0;
}

function isColor(value) {
  return typeof value === "string" && /^#[0-9a-f]{6}$/i.test(value);
}

function routeKey(entityId, variantId) {
  return `${entityId}::${variantId}`;
}

export function assignRouteColors(routes) {
  const counts = new Map();
  for (const route of routes) {
    const providerColor = route.variant.legs.find((leg) => leg.color)?.color;
    if (providerColor) {
      const key = providerColor.toLowerCase();
      counts.set(key, (counts.get(key) ?? 0) + 1);
    }
  }
  const used = new Set(
    [...counts]
      .filter(([, count]) => count === 1)
      .map(([color]) => color),
  );
  const result = new Map();
  const duplicates = routes
    .filter((route) => {
      const providerColor = route.variant.legs.find((leg) => leg.color)?.color;
      return providerColor && (counts.get(providerColor.toLowerCase()) ?? 0) > 1;
    })
    .sort((left, right) =>
      routeKey(left.catalog.entityId, left.variant.id).localeCompare(
        routeKey(right.catalog.entityId, right.variant.id),
      ),
    );
  const duplicateColors = new Map();
  let paletteIndex = 0;
  for (const route of duplicates) {
    let color = alternateColor(paletteIndex);
    while (used.has(color.toLowerCase())) {
      paletteIndex += 1;
      color = alternateColor(paletteIndex);
    }
    duplicateColors.set(routeKey(route.catalog.entityId, route.variant.id), color);
    used.add(color.toLowerCase());
    paletteIndex += 1;
  }
  for (const [index, route] of routes.entries()) {
    const providerColor = route.variant.legs.find((leg) => leg.color)?.color;
    const duplicateColor = duplicateColors.get(
      routeKey(route.catalog.entityId, route.variant.id),
    );
    const color = duplicateColor ?? providerColor ?? ROUTE_COLORS[index % ROUTE_COLORS.length];
    result.set(routeKey(route.catalog.entityId, route.variant.id), color);
  }
  return result;
}

function alternateColor(index) {
  if (index < ROUTE_COLORS.length) return ROUTE_COLORS[index];
  const hue = Math.round(((index - ROUTE_COLORS.length) * 137.508) % 360);
  return `hsl(${hue} 64% 42%)`;
}

function project(longitude, latitude, zoom) {
  const scale = TILE_SIZE * 2 ** zoom;
  const clampedLatitude = Math.max(-85.05112878, Math.min(85.05112878, latitude));
  const radians = (clampedLatitude * Math.PI) / 180;
  return {
    x: ((longitude + 180) / 360) * scale,
    y:
      ((1 - Math.log(Math.tan(radians) + 1 / Math.cos(radians)) / Math.PI) /
        2) *
      scale,
  };
}

function unproject(x, y, zoom) {
  const scale = TILE_SIZE * 2 ** zoom;
  const longitude = (x / scale) * 360 - 180;
  const n = Math.PI - (2 * Math.PI * y) / scale;
  const latitude = (180 / Math.PI) * Math.atan(Math.sinh(n));
  return { longitude, latitude };
}

function allCoordinates(routes, showStops = true) {
  const points = [];
  for (const { variant } of routes) {
    for (const leg of variant.legs) {
      for (const line of leg.paths) points.push(...line);
      if (showStops) {
        for (const stop of leg.stops) {
          if (stop.coordinates) points.push(stop.coordinates);
        }
      }
    }
  }
  return points;
}

function routeColor(route) {
  return route.variant.legs.find((leg) => leg.color)?.color ?? route.variant.color;
}

function formatTime(value) {
  if (typeof value !== "string") return "Time unavailable";
  const date = new Date(value);
  if (Number.isNaN(date.valueOf())) return "Time unavailable";
  return new Intl.DateTimeFormat(undefined, {
    hour: "numeric",
    minute: "2-digit",
  }).format(date);
}

function modeDescription(mode) {
  return MODE_DETAILS[mode] ?? MODE_DETAILS.other;
}

function escapeHtml(value) {
  return String(value)
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#39;");
}

export class TransportNSWJourneyMapCard extends HTMLElementBase {
  constructor() {
    super();
    this.attachShadow?.({ mode: "open" });
    this._config = null;
    this._hass = null;
    this._cache = new Map();
    this._pending = new Map();
    this._errors = new Map();
    this._retryAfter = new Map();
    this._hiddenRoutes = new Set();
    this._selectedRoute = null;
    this._modeFilter = "all";
    this._mapView = null;
    this._fitSignature = "";
    this._renderScheduled = false;
    this._configVersion = 0;
    this._resizeObserver = null;
    this._drag = null;
    this._connection = null;
    this._connectionInitialized = false;
  }

  static getConfigElement() {
    return document.createElement(`${CARD_TYPE}-editor`);
  }

  static getStubConfig(hass) {
    const match = Object.entries(hass?.states ?? {}).find(
      ([, state]) =>
        state.entity_id?.startsWith("sensor.") &&
        state.attributes?.route_map_version === MAP_VERSION,
    );
    return { entities: match ? [match[0]] : [] };
  }

  setConfig(config) {
    const entities = Array.isArray(config?.entities)
      ? [...new Set(config.entities.filter((entity) => isEntityId(entity)))]
      : [];
    if (!entities.length) {
      throw new Error("Choose at least one Transport NSW journey sensor.");
    }
    const signature = entities.join("|");
    if (signature !== this._config?.entities?.join("|")) {
      this._configVersion += 1;
      this._cache.clear();
      this._pending.clear();
      this._errors.clear();
      this._retryAfter.clear();
      this._hiddenRoutes.clear();
      this._selectedRoute = null;
      this._mapView = null;
      this._fitSignature = "";
    }
    this._config = {
      ...config,
      entities,
      height: clampInteger(config.height, 250, 720, 390),
      showIntermediateStops: config.show_intermediate_stops !== false,
      tileUrl: normalizeTileUrl(config.tile_url),
      tileAttribution: textValue(config.tile_attribution, DEFAULT_TILE_ATTRIBUTION),
      tileAttributionUrl: normalizeAttributionUrl(config.tile_attribution_url),
      showBasemap: config.basemap !== false,
    };
    this._scheduleRender();
  }

  set hass(hass) {
    const connection = hass?.connection ?? null;
    if (this._connectionInitialized && connection !== this._connection) {
      this._invalidateCatalogRequests();
    }
    this._connection = connection;
    this._connectionInitialized = true;
    this._hass = hass;
    this._refreshCatalogs();
    this._scheduleRender();
  }

  get hass() {
    return this._hass;
  }

  connectedCallback() {
    this._scheduleRender();
    if (globalThis.ResizeObserver) {
      this._resizeObserver = new ResizeObserver(() => this._drawMap());
      this._resizeObserver.observe(this);
    }
  }

  disconnectedCallback() {
    this._resizeObserver?.disconnect();
    this._resizeObserver = null;
    this._drag = null;
    this._invalidateCatalogRequests();
  }

  _invalidateCatalogRequests() {
    this._configVersion += 1;
    this._cache.clear();
    this._pending.clear();
    this._retryAfter.clear();
    this._errors.clear();
  }

  getCardSize() {
    return 6;
  }

  _refreshCatalogs() {
    if (!this._hass || !this._config) return;
    const configVersion = this._configVersion;
    for (const entityId of this._config.entities) {
      const state = this._hass.states[entityId];
      if (!state) {
        this._cache.delete(entityId);
        this._pending.delete(entityId);
        this._retryAfter.delete(entityId);
        this._errors.set(entityId, "Journey sensor is unavailable.");
        continue;
      }
      const attributes = state.attributes ?? {};
      if (attributes.route_map_version !== MAP_VERSION) {
        this._cache.delete(entityId);
        this._pending.delete(entityId);
        this._retryAfter.delete(entityId);
        this._errors.set(
          entityId,
          "Update Transport NSW Timetables to add map support to this sensor.",
        );
        continue;
      }
      const status = validStatus(attributes.route_map_status)
        ? attributes.route_map_status
        : "unavailable";
      if (status === "loading") {
        this._cache.delete(entityId);
        this._retryAfter.delete(entityId);
        this._errors.delete(entityId);
        continue;
      }
      const revision = attributes.route_map_revision;
      if (typeof revision !== "string" || !revision) {
        this._cache.delete(entityId);
        this._pending.delete(entityId);
        this._errors.set(
          entityId,
          status === "unavailable"
            ? "Route geometry is unavailable for this journey."
            : "Waiting for the route catalog.",
        );
        continue;
      }
      const retry = this._retryAfter.get(entityId);
      if (retry?.revision === revision && Date.now() < retry.until) {
        continue;
      }
      const cached = this._cache.get(entityId);
      if (cached?.revision === revision) {
        this._errors.delete(entityId);
        this._retryAfter.delete(entityId);
        continue;
      }
      if (cached) this._cache.delete(entityId);
      if (this._pending.get(entityId)?.revision === revision) continue;
      void this._loadCatalog(entityId, revision, configVersion, cached);
    }
  }

  async _loadCatalog(entityId, revision, configVersion, cached) {
    if (typeof this._hass?.callWS !== "function") {
      this._errors.set(entityId, "Home Assistant WebSocket is unavailable.");
      this._scheduleRender();
      return;
    }
    const pending = { revision, configVersion };
    this._pending.set(entityId, pending);
    this._errors.delete(entityId);
    try {
      const response = await this._hass.callWS({
        type: WS_TYPE,
        entity_id: entityId,
        ...(cached ? { known_revision: cached.revision } : {}),
      });
      if (configVersion !== this._configVersion) return;
      if (this._pending.get(entityId) !== pending) return;
      const currentState = this._hass?.states?.[entityId];
      if (!catalogResponseIsCurrent(currentState, revision)) return;
      if (
        isRecord(response) &&
        response.unchanged === true &&
        cached?.revision === response.revision
      ) {
        this._cache.set(entityId, cached);
      } else {
        const catalog = validateCatalog(response, entityId);
        if (catalog.revision !== revision) {
          throw new Error("The route catalog is still updating. Try again shortly.");
        }
        this._cache.set(entityId, catalog);
      }
      this._errors.delete(entityId);
      this._retryAfter.delete(entityId);
    } catch (error) {
      if (configVersion === this._configVersion) {
        this._retryAfter.set(entityId, { revision, until: Date.now() + 30_000 });
        this._errors.set(
          entityId,
          error instanceof Error ? error.message : "Could not load route map data.",
        );
      }
    } finally {
      if (this._pending.get(entityId) === pending) {
        this._pending.delete(entityId);
      }
      this._scheduleRender();
    }
  }

  _catalogs() {
    return this._config?.entities
      .map((entityId) => this._cache.get(entityId))
      .filter(Boolean) ?? [];
  }

  _scheduleRender() {
    if (this._renderScheduled) return;
    this._renderScheduled = true;
    queueMicrotask(() => {
      this._renderScheduled = false;
      this._render();
    });
  }

  _render() {
    if (!this.shadowRoot || !this._config) return;
    const catalogs = this._catalogs();
    const allRoutes = catalogs.flatMap((catalog) =>
      catalog.variants.map((variant) => ({ catalog, variant })),
    );
    this._displayColors = assignRouteColors(allRoutes);
    const modes = [...new Set(allRoutes.map(({ variant }) => variant.mode))];
    const visibleRoutes = getVisibleRoutes(
      catalogs,
      this._modeFilter,
      this._hiddenRoutes,
    );
    const listedRoutes = getVisibleRoutes(catalogs, this._modeFilter, new Set());
    const title = this._config.title;
    const modeButtons = ["all", ...modes]
      .map((mode) => {
        const label = mode === "all" ? "All" : modeDescription(mode).label;
        const icon = mode === "all" ? "mdi:map-marker-path" : modeDescription(mode).icon;
        return `<button class="filter ${this._modeFilter === mode ? "active" : ""}" data-mode="${escapeHtml(mode)}" aria-pressed="${this._modeFilter === mode}"><ha-icon icon="${escapeHtml(icon)}" aria-hidden="true"></ha-icon>${escapeHtml(label)}</button>`;
      })
      .join("");
    const rows = this._renderRouteRows(listedRoutes);
    const errors = this._renderEntityStates();
    const selected = this._selectedRoute
      ? allRoutes.find((route) => routeKey(route.catalog.entityId, route.variant.id) === this._selectedRoute)
      : null;
    const details = selected ? this._renderRouteDetails(selected) : "";
    const isOpenStreetMap = this._config.tileUrl.includes("tile.openstreetmap.org");
    const attribution = this._config.showBasemap
      ? this._renderAttribution(isOpenStreetMap)
      : `<span>${escapeHtml(catalogs[0]?.attribution ?? "Transport for NSW")}</span>`;

    const previousMapLayer = this.shadowRoot.querySelector(".map-layer");
    const previousMapSignature = this._renderedMapSignature;
    const nextMapSignature = this._mapSignature(visibleRoutes);
    this.shadowRoot.innerHTML = `
      <style>${CARD_STYLE}</style>
      <ha-card>
        ${title ? `<div class="heading">${escapeHtml(title)}</div>` : ""}
        <div class="toolbar">
          <div class="filters" role="group" aria-label="Filter routes by transport mode">${modeButtons}</div>
          <div class="map-controls">
            <button class="control" data-action="zoom-in" aria-label="Zoom in">+</button>
            <button class="control" data-action="zoom-out" aria-label="Zoom out">−</button>
            <button class="fit" data-action="fit">Fit routes</button>
          </div>
        </div>
        <div class="map-shell" style="height:${this._config.height}px">
          <svg class="map" role="img" aria-label="Map of configured transport journeys" viewBox="0 0 800 ${this._config.height}" preserveAspectRatio="none"></svg>
          ${visibleRoutes.length === 0 ? `<div class="map-empty">${allRoutes.length ? "No routes match this filter." : catalogs.length ? "Configured journeys have no drawable route geometry." : "Waiting for route data."}</div>` : ""}
          <div class="attribution">${attribution}</div>
        </div>
        ${errors ? `<div class="messages">${errors}</div>` : ""}
        <div class="route-list" aria-label="Journey routes">${rows}</div>
        ${details}
      </ha-card>`;
    const newMap = this.shadowRoot.querySelector(".map");
    const mapWidth = this._mapMetrics?.width ?? 800;
    newMap?.setAttribute("viewBox", `0 0 ${mapWidth} ${this._config.height}`);
    if (previousMapLayer && previousMapSignature === nextMapSignature) {
      newMap?.append(previousMapLayer);
    }
    this._bindEvents();
    if (!previousMapLayer || previousMapSignature !== nextMapSignature) {
      this._drawMap(visibleRoutes);
    }
  }

  _renderEntityStates() {
    const messages = [];
    for (const entityId of this._config.entities) {
      const state = this._hass?.states?.[entityId];
      const error = this._errors.get(entityId);
      if (error) {
        messages.push(`<div class="message" role="status"><strong>${escapeHtml(state?.attributes?.journey_name ?? state?.attributes?.friendly_name ?? entityId)}</strong><span>${escapeHtml(error)}</span></div>`);
        continue;
      }
      const status = state?.attributes?.route_map_status;
      if (status === "loading") {
        messages.push(`<div class="message" role="status"><strong>${escapeHtml(state?.attributes?.journey_name ?? entityId)}</strong><span>Preparing scheduled route map…</span></div>`);
      }
      if (status === "partial") {
        messages.push(`<div class="message" role="status"><strong>${escapeHtml(state?.attributes?.journey_name ?? entityId)}</strong><span>Some route geometry or variants are unavailable.</span></div>`);
      }
      const catalog = this._cache.get(entityId);
      if (catalog?.status === "unavailable") {
        messages.push(`<div class="message" role="status"><strong>${escapeHtml(catalog.journey.name)}</strong><span>Stops are available, but route geometry is missing.</span></div>`);
      } else if (
        catalog?.variants.length &&
        !catalog.variants.some((variant) => variant.legs.some((leg) => leg.paths.length))
      ) {
        messages.push(`<div class="message" role="status"><strong>${escapeHtml(catalog.journey.name)}</strong><span>Stops are available, but route geometry is missing.</span></div>`);
      }
    }
    return messages.join("");
  }

  _renderAttribution(isOpenStreetMap) {
    const url = isOpenStreetMap
      ? "https://www.openstreetmap.org/copyright"
      : this._config.tileAttributionUrl;
    const attribution = url
      ? `<a href="${escapeHtml(url)}" target="_blank" rel="noopener">${escapeHtml(this._config.tileAttribution)}</a>`
      : `<span>${escapeHtml(this._config.tileAttribution)}</span>`;
    const issueLink = isOpenStreetMap
      ? ` <span>·</span> <a href="https://www.openstreetmap.org/fixthemap" target="_blank" rel="noopener">Report a map issue</a>`
      : "";
    return `${attribution}${issueLink}`;
  }

  _renderRouteRows(routes) {
    if (!routes.length) return "";
    return routes
      .map(({ catalog, variant }, index) => {
        const key = routeKey(catalog.entityId, variant.id);
        const hidden = this._hiddenRoutes.has(key);
        const selected = this._selectedRoute === key;
        const mode = modeDescription(variant.mode);
        const lineNames = variant.legs.map((leg) => leg.line).join(" · ");
        const destination = variant.legs.at(-1)?.stops.at(-1)?.name ?? catalog.journey.destination.name;
        const state = this._hass?.states?.[catalog.entityId];
        const departures = departureRowsForRoute(state, variant.id);
        const nextDeparture = departures
          .filter((departure) => departure.cancelled !== true)
          .sort((left, right) => Date.parse(left.estimated) - Date.parse(right.estimated))[0];
        const time = nextDeparture
          ? formatTime(nextDeparture.estimated)
          : "No upcoming departures";
        const color = this._displayColors.get(key) ?? variant.color ?? ROUTE_COLORS[index % ROUTE_COLORS.length];
        return `<button class="route-row ${hidden ? "hidden" : ""} ${selected ? "selected" : ""}" data-route="${escapeHtml(key)}" aria-pressed="${selected}" aria-label="${escapeHtml(mode.label)} ${escapeHtml(lineNames)}, ${escapeHtml(catalog.journey.feedName)}, ${escapeHtml(catalog.journey.name)}, ${hidden ? "show route" : "hide route"}">
          <span class="route-swatch" style="--route-color:${color}"></span>
          <span class="route-summary"><span class="route-title"><ha-icon class="mode-icon" icon="${escapeHtml(mode.icon)}" aria-hidden="true"></ha-icon><span class="mode-label">${escapeHtml(mode.label)}</span> ${escapeHtml(lineNames)}</span><span class="journey-label">${escapeHtml(catalog.journey.feedName)} · ${escapeHtml(catalog.journey.name)} · ${escapeHtml(destination)}</span></span>
          <span class="departure-time">${escapeHtml(time)}</span>
        </button>`;
      })
      .join("");
  }

  _renderRouteDetails(route) {
    const { catalog, variant } = route;
    const key = routeKey(catalog.entityId, variant.id);
    const state = this._hass?.states?.[catalog.entityId];
    const departures = departureRowsForRoute(state, variant.id)
      .filter((departure) => departure.cancelled !== true)
      .sort((left, right) => Date.parse(left.estimated) - Date.parse(right.estimated))
      .slice(0, 5);
    const legs = variant.legs
      .map((leg, index) => {
        const mode = modeDescription(leg.mode);
        const stops = this._config.showIntermediateStops
          ? leg.stops
          : [leg.stops[0], leg.stops.at(-1)].filter(Boolean);
        const stopList = stops
          .map((stop, stopIndex) => {
            const platform = stop.platform ? ` · Platform ${escapeHtml(stop.platform)}` : "";
            const label = stopIndex === 0 ? "Board" : stopIndex === stops.length - 1 ? "Alight" : "Stop";
            return `<li><span class="stop-kind">${label}</span><span>${escapeHtml(stop.name)}${platform}</span></li>`;
          })
          .join("");
        const geometry = leg.geometrySource === "stops" ? "Approximate path from scheduled stops" : leg.geometrySource === "none" ? "Route geometry unavailable" : "Scheduled route alignment";
        return `<section class="leg-detail"><h3>${index ? "Continue on " : ""}${escapeHtml(mode.label)} ${escapeHtml(leg.line)}</h3><p>${escapeHtml(geometry)}</p><ol>${stopList}</ol></section>`;
      })
      .join("");
    const departureList = departures.length
      ? `<ul class="next-departures">${departures.map((departure) => `<li><span>${escapeHtml(formatTime(departure.estimated))}${departure.cancelled ? " · Cancelled" : ""}</span>${departure.platform ? `<span>Platform ${escapeHtml(departure.platform)}</span>` : ""}${departure.occupancy ? `<span>Occupancy ${escapeHtml(departure.occupancy.replaceAll("_", " "))}</span>` : ""}</li>`).join("")}</ul>`
      : `<p>No upcoming departures for this route.</p>`;
    return `<section class="details" aria-label="Route details"><div class="details-header"><h2>${escapeHtml(catalog.journey.name)}</h2><button class="close-details" data-action="close-details" aria-label="Close route details">×</button></div><p class="network-name">${escapeHtml(catalog.journey.feedName)}</p>${legs}<h3>Upcoming departures</h3>${departureList}</section>`;
  }

  _bindEvents() {
    for (const button of this.shadowRoot.querySelectorAll("[data-mode]")) {
      button.addEventListener("click", () => {
        this._modeFilter = button.dataset.mode;
        const selectedMode = modeForRouteKey(
          this._catalogs(),
          this._selectedRoute,
        );
        if (
          selectedMode &&
          this._modeFilter !== "all" &&
          selectedMode !== this._modeFilter
        ) {
          this._selectedRoute = null;
        }
        this._render();
      });
    }
    for (const button of this.shadowRoot.querySelectorAll("[data-route]")) {
      button.addEventListener("click", () => {
        const key = button.dataset.route;
        if (this._selectedRoute === key) {
          this._hiddenRoutes.has(key)
            ? this._hiddenRoutes.delete(key)
            : this._hiddenRoutes.add(key);
        } else {
          this._selectedRoute = key;
        }
        this._fitSignature = "";
        this._render();
      });
    }
    for (const button of this.shadowRoot.querySelectorAll("[data-action]")) {
      button.addEventListener("click", () => this._handleAction(button.dataset.action));
    }
    const map = this.shadowRoot.querySelector(".map");
    map?.addEventListener("pointerdown", (event) => this._startDrag(event, map));
    map?.addEventListener("pointermove", (event) => this._moveDrag(event, map));
    map?.addEventListener("pointerup", (event) => this._endDrag(event, map));
    map?.addEventListener("pointercancel", () => {
      this._drag = null;
      this._drawMap();
    });
    map?.addEventListener("wheel", (event) => {
      event.preventDefault();
      this._zoomBy(event.deltaY < 0 ? 1 : -1);
    }, { passive: false });
  }

  _handleAction(action) {
    if (action === "zoom-in") this._zoomBy(1);
    if (action === "zoom-out") this._zoomBy(-1);
    if (action === "fit") {
      this._mapView = null;
      this._fitSignature = "";
      this._drawMap();
    }
    if (action === "close-details") {
      this._selectedRoute = null;
      this._render();
    }
  }

  _zoomBy(delta) {
    if (!this._mapView) this._drawMap();
    if (!this._mapView) return;
    const oldZoom = this._mapView.zoom;
    this._mapView.zoom = Math.max(MIN_ZOOM, Math.min(MAX_ZOOM, oldZoom + delta));
    const geographic = unproject(this._mapView.centerX, this._mapView.centerY, oldZoom);
    const center = project(geographic.longitude, geographic.latitude, this._mapView.zoom);
    this._mapView.centerX = center.x;
    this._mapView.centerY = center.y;
    this._drawMap();
  }

  _startDrag(event, map) {
    if (event.button !== 0 || !this._mapView) return;
    event.preventDefault();
    map.setPointerCapture(event.pointerId);
    this._drag = {
      pointerId: event.pointerId,
      startX: event.clientX,
      startY: event.clientY,
      centerX: this._mapView.centerX,
      centerY: this._mapView.centerY,
      scaleX: (this._mapMetrics?.width ?? 800) / Math.max(map.getBoundingClientRect().width, 1),
      scaleY: (this._mapMetrics?.height ?? this._config.height) / Math.max(map.getBoundingClientRect().height, 1),
    };
  }

  _moveDrag(event, map) {
    if (!this._drag || event.pointerId !== this._drag.pointerId) return;
    const dx = (event.clientX - this._drag.startX) * this._drag.scaleX;
    const dy = (event.clientY - this._drag.startY) * this._drag.scaleY;
    this.shadowRoot
      .querySelector(".map-layer")
      ?.setAttribute("transform", `translate(${dx} ${dy})`);
  }

  _endDrag(event, map) {
    if (!this._drag || event.pointerId !== this._drag.pointerId) return;
    if (map.hasPointerCapture(event.pointerId)) map.releasePointerCapture(event.pointerId);
    const dx = (event.clientX - this._drag.startX) * this._drag.scaleX;
    const dy = (event.clientY - this._drag.startY) * this._drag.scaleY;
    this._mapView.centerX = this._drag.centerX - dx;
    this._mapView.centerY = this._drag.centerY - dy;
    this._drag = null;
    this._drawMap();
  }

  _drawMap(routes = null) {
    const svg = this.shadowRoot?.querySelector(".map");
    if (!svg || !this._config) return;
    const renderedRoutes = routes ?? getVisibleRoutes(
      this._catalogs(),
      this._modeFilter,
      this._hiddenRoutes,
    );
    const bounds = svg.getBoundingClientRect();
    const width = Math.max(320, Math.round(bounds.width || 800));
    const height = this._config.height;
    this._mapMetrics = { width, height };
    svg.setAttribute("viewBox", `0 0 ${width} ${height}`);
    const points = allCoordinates(renderedRoutes, this._config.showIntermediateStops);
    if (!points.length) {
      svg.innerHTML = `<g class="map-layer"><rect width="${width}" height="${height}" fill="var(--map-background, #e8edf0)" /></g>`;
      this._renderedMapSignature = this._mapSignature(renderedRoutes);
      return;
    }
    const signature = `${renderedRoutes.map(({ key }) => key).sort().join("|")}::${width}x${height}`;
    if (!this._mapView || signature !== this._fitSignature) {
      this._mapView = fitView(points, width, height);
      this._fitSignature = signature;
    }
    const view = this._mapView;
    const topLeft = { x: view.centerX - width / 2, y: view.centerY - height / 2 };
    const tiles = this._config.showBasemap
      ? tileImages(topLeft, width, height, view.zoom, this._config.tileUrl)
      : `<rect width="${width}" height="${height}" fill="var(--map-background, #e8edf0)" />`;
    const routeMarkup = renderedRoutes
      .map(({ catalog, variant, key }, routeIndex) => {
        const color = this._displayColors.get(key) ?? routeColor({ catalog, variant });
        const selected = this._selectedRoute === key;
        const opacity = this._selectedRoute && !selected ? 0.42 : 0.96;
        const lines = variant.legs.flatMap((leg) =>
          leg.paths.map((line) => {
            const path = line
              .map((point, index) => {
                const projected = project(point[1], point[0], view.zoom);
                const x = projected.x - topLeft.x;
                const y = projected.y - topLeft.y;
                return `${index ? "L" : "M"}${x.toFixed(2)},${y.toFixed(2)}`;
              })
              .join(" ");
            const dashed = leg.geometrySource === "stops" ? 'stroke-dasharray="8 6"' : "";
            const marker = escapeHtml(`${modeDescription(leg.mode).label} ${leg.line}`);
            return `<path d="${path}" fill="none" stroke="${color}" stroke-width="${selected ? 8 : 5}" stroke-linecap="round" stroke-linejoin="round" opacity="${opacity}" ${dashed}><title>${marker}</title></path>`;
          }),
        ).join("");
        const markers = routeMarkers(variant, view, topLeft, width, height, this._config.showIntermediateStops, color);
        return `<g data-route-layer="${escapeHtml(key)}">${selected ? `<g class="route-halo">${lines.replaceAll(/stroke-width="\d+"/g, 'stroke-width="12"').replaceAll(/stroke="[^"]+"/g, 'stroke="white"').replaceAll(/opacity="[^"]+"/g, 'opacity="0.9"')}</g>` : ""}${lines}${markers}</g>`;
      })
      .join("");
    svg.innerHTML = `<g class="map-layer">${tiles}${routeMarkup}</g>`;
    this._renderedMapSignature = this._mapSignature(renderedRoutes);
  }

  _mapSignature(routes) {
    return JSON.stringify({
      routes: routes.map(({ catalog, variant }) => [catalog.entityId, catalog.revision, variant.id]),
      selected: this._selectedRoute,
      hidden: [...this._hiddenRoutes].sort(),
      mode: this._modeFilter,
      showStops: this._config?.showIntermediateStops,
      basemap: this._config?.showBasemap,
      tileUrl: this._config?.tileUrl,
      width: this._mapMetrics?.width ?? 800,
      height: this._config?.height,
      view: this._mapView
        ? [this._mapView.zoom, this._mapView.centerX, this._mapView.centerY]
        : null,
    });
  }
}

function fitView(points, width, height) {
  let best = null;
  for (let zoom = MAX_ZOOM; zoom >= MIN_ZOOM; zoom -= 1) {
    let minX = Number.POSITIVE_INFINITY;
    let maxX = Number.NEGATIVE_INFINITY;
    let minY = Number.POSITIVE_INFINITY;
    let maxY = Number.NEGATIVE_INFINITY;
    for (const [latitude, longitude] of points) {
      const point = project(longitude, latitude, zoom);
      minX = Math.min(minX, point.x);
      maxX = Math.max(maxX, point.x);
      minY = Math.min(minY, point.y);
      maxY = Math.max(maxY, point.y);
    }
    if (maxX - minX <= width - 72 && maxY - minY <= height - 72) {
      best = { zoom, centerX: (minX + maxX) / 2, centerY: (minY + maxY) / 2 };
      break;
    }
  }
  return best ?? { zoom: MIN_ZOOM, centerX: TILE_SIZE * 2 ** MIN_ZOOM / 2, centerY: TILE_SIZE * 2 ** MIN_ZOOM / 2 };
}

function tileImages(topLeft, width, height, zoom, template) {
  const count = 2 ** zoom;
  const left = Math.floor(topLeft.x / TILE_SIZE);
  const right = Math.floor((topLeft.x + width) / TILE_SIZE);
  const top = Math.floor(topLeft.y / TILE_SIZE);
  const bottom = Math.floor((topLeft.y + height) / TILE_SIZE);
  const tiles = [];
  for (let tileY = top; tileY <= bottom; tileY += 1) {
    if (tileY < 0 || tileY >= count) continue;
    for (let tileX = left; tileX <= right; tileX += 1) {
      const wrappedX = ((tileX % count) + count) % count;
      const x = tileX * TILE_SIZE - topLeft.x;
      const y = tileY * TILE_SIZE - topLeft.y;
      const url = template
        .replaceAll("{z}", String(zoom))
        .replaceAll("{x}", String(wrappedX))
        .replaceAll("{y}", String(tileY));
      tiles.push(`<image href="${escapeHtml(url)}" x="${x}" y="${y}" width="${TILE_SIZE}" height="${TILE_SIZE}" preserveAspectRatio="none" />`);
    }
  }
  return tiles.join("");
}

function routeMarkers(variant, view, topLeft, width, height, showStops, color) {
  const markers = [];
  const stops = variant.legs.flatMap((leg) => leg.stops);
  const lastIndex = stops.length - 1;
  stops.forEach((stop, index) => {
    if (!stop.coordinates || (!showStops && index !== 0 && index !== lastIndex)) return;
    const projected = project(stop.coordinates[1], stop.coordinates[0], view.zoom);
    const x = projected.x - topLeft.x;
    const y = projected.y - topLeft.y;
    if (x < -20 || x > width + 20 || y < -20 || y > height + 20) return;
    const markerType = index === 0 ? "Boarding" : index === lastIndex ? "Alighting" : "Stop";
    const radius = markerType === "Stop" ? 4 : 7;
    const label = escapeHtml(`${markerType}: ${stop.name}${stop.platform ? `, platform ${stop.platform}` : ""}`);
    markers.push(`<circle cx="${x}" cy="${y}" r="${radius + 2}" fill="white" opacity="0.96" /><circle cx="${x}" cy="${y}" r="${radius}" fill="${markerType === "Alighting" ? "#3e7d36" : markerType === "Boarding" ? "#354b99" : color}" stroke="white" stroke-width="1.5"><title>${label}</title></circle>`);
  });
  return markers.join("");
}

export function normalizeTileUrl(value) {
  if (typeof value !== "string" || !value.trim()) return DEFAULT_TILE_URL;
  const url = value.trim();
  if (!url.includes("{z}") || !url.includes("{x}") || !url.includes("{y}")) {
    throw new Error("Tile URL must include {z}, {x}, and {y}.");
  }
  const preview = url
    .replaceAll("{z}", "12")
    .replaceAll("{x}", "2047")
    .replaceAll("{y}", "1362");
  const parsed = new URL(preview, globalThis.location?.origin ?? "http://localhost");
  if (!["http:", "https:"].includes(parsed.protocol)) {
    throw new Error("Tile URL must use HTTP or HTTPS.");
  }
  return url;
}

export function normalizeAttributionUrl(value) {
  if (typeof value !== "string" || !value.trim()) return "";
  const parsed = new URL(
    value.trim(),
    globalThis.location?.origin ?? "http://localhost",
  );
  if (!["http:", "https:"].includes(parsed.protocol)) {
    throw new Error("Attribution URL must use HTTP or HTTPS.");
  }
  return parsed.href;
}

function isEntityId(value) {
  return typeof value === "string" && /^[a-z_]+\.[a-z0-9_]+$/i.test(value);
}

function clampInteger(value, minimum, maximum, fallback) {
  const parsed = Number(value);
  return Number.isFinite(parsed)
    ? Math.max(minimum, Math.min(maximum, Math.round(parsed)))
    : fallback;
}

const CARD_STYLE = `
  :host { display: block; color: var(--primary-text-color); }
  ha-card { overflow: hidden; color: var(--primary-text-color); background: var(--ha-card-background, var(--card-background-color, white)); }
  .heading { padding: 16px 16px 0; font-size: 1.2rem; font-weight: 500; }
  .toolbar { display: flex; align-items: center; justify-content: space-between; gap: 12px; padding: 12px 16px; }
  .filters, .map-controls { display: flex; flex-wrap: wrap; gap: 6px; align-items: center; }
  button { color: var(--primary-text-color); font: inherit; }
  .filter, .fit, .control, .close-details { min-height: 38px; border: 1px solid var(--divider-color); border-radius: 20px; background: var(--secondary-background-color, var(--ha-card-background)); padding: 5px 12px; cursor: pointer; }
  .filter { display: inline-flex; align-items: center; gap: 5px; }
  .filter ha-icon, .mode-icon { --mdc-icon-size: 18px; width: 18px; height: 18px; vertical-align: middle; }
  .filter.active { border-color: var(--primary-color); background: var(--primary-color); color: var(--text-primary-color, white); }
  .control { width: 38px; padding: 0; border-radius: 50%; font-size: 1.3rem; line-height: 1; }
  .fit { border-radius: 8px; }
  button:focus-visible { outline: 2px solid var(--primary-color); outline-offset: 2px; }
  .map-shell { position: relative; overflow: hidden; border-block: 1px solid var(--divider-color); background: var(--map-background, #e8edf0); }
  .map { width: 100%; height: 100%; display: block; cursor: grab; touch-action: none; }
  .map:active { cursor: grabbing; }
  .map-empty { position: absolute; inset: 0; display: grid; place-items: center; padding: 20px; text-align: center; color: var(--secondary-text-color); pointer-events: none; }
  .attribution { position: absolute; bottom: 3px; right: 3px; max-width: calc(100% - 8px); border-radius: 3px; background: rgb(255 255 255 / 88%); color: #202124; padding: 3px 5px; font: 11px/1.35 sans-serif; }
  .attribution a { color: #154f84; }
  .messages { display: grid; gap: 5px; padding: 10px 16px 0; }
  .message { display: flex; flex-wrap: wrap; justify-content: space-between; gap: 4px 12px; color: var(--secondary-text-color); font-size: 0.86rem; }
  .route-list { display: grid; padding: 4px 8px 8px; }
  .route-row { display: grid; grid-template-columns: 18px minmax(0, 1fr) auto; gap: 10px; align-items: center; width: 100%; border: 0; border-bottom: 1px solid var(--divider-color); padding: 10px 8px; text-align: left; background: transparent; cursor: pointer; }
  .route-row:last-child { border-bottom: 0; }
  .route-row:hover, .route-row.selected { background: var(--secondary-background-color, rgb(127 127 127 / 9%)); }
  .route-row.hidden { opacity: 0.5; }
  .route-swatch { width: 16px; height: 5px; border-radius: 3px; background: var(--route-color); }
  .route-summary { display: grid; gap: 3px; min-width: 0; }
  .route-title { font-weight: 600; }
  .journey-label, .departure-time, .network-name, .leg-detail > p { color: var(--secondary-text-color); font-size: 0.86rem; }
  .departure-time { white-space: nowrap; }
  .mode-label { display: inline-block; margin-right: 4px; color: var(--secondary-text-color); font-size: 0.8rem; font-weight: 500; }
  .details { border-top: 1px solid var(--divider-color); padding: 12px 16px 16px; }
  .details-header { display: flex; align-items: center; justify-content: space-between; gap: 12px; }
  .details h2, .details h3 { margin: 5px 0; font-size: 1rem; }
  .details-header h2 { font-size: 1.1rem; }
  .close-details { width: 36px; height: 36px; min-height: 36px; padding: 0; font-size: 1.4rem; }
  .network-name { margin: 0 0 8px; }
  .leg-detail { border-top: 1px solid var(--divider-color); padding: 8px 0; }
  .leg-detail > p { margin: 3px 0 8px; }
  .leg-detail ol { display: grid; gap: 6px; margin: 0; padding-left: 20px; }
  .leg-detail li { padding-left: 2px; }
  .stop-kind { display: inline-block; min-width: 52px; color: var(--secondary-text-color); font-size: 0.8rem; }
  .next-departures { display: grid; gap: 5px; margin: 6px 0 0; padding: 0; list-style: none; }
  .next-departures li { display: flex; flex-wrap: wrap; gap: 5px 12px; }
  @media (max-width: 500px) {
    .toolbar { align-items: flex-start; flex-direction: column; }
    .filters { width: 100%; }
    .map-controls { align-self: flex-end; }
    .route-row { grid-template-columns: 16px minmax(0, 1fr); }
    .departure-time { grid-column: 2; }
  }
`;

export class TransportNSWJourneyMapCardEditor extends HTMLElementBase {
  constructor() {
    super();
    this.attachShadow?.({ mode: "open" });
    this._config = { entities: [] };
    this._hass = null;
  }

  setConfig(config) {
    this._config = { ...config, entities: Array.isArray(config.entities) ? config.entities : [] };
    this._render();
  }

  set hass(hass) {
    this._hass = hass;
    this._render();
  }

  _render() {
    if (!this.shadowRoot) return;
    this.shadowRoot.innerHTML = `
      <style>
        .field { display: grid; gap: 6px; margin: 12px 0; }
        label { color: var(--primary-text-color); font-weight: 500; }
        input { box-sizing: border-box; width: 100%; min-height: 40px; border: 1px solid var(--input-idle-line-color, var(--divider-color)); border-radius: 4px; padding: 8px; color: var(--primary-text-color); background: var(--card-background-color); font: inherit; }
        p { margin: 6px 0 0; color: var(--secondary-text-color); font-size: 0.85rem; }
      </style>
        <div class="field"><label>Journey sensors</label><ha-selector id="entities"></ha-selector><p>Select Transport NSW journeys from any supported feed.</p><p id="available-entities"></p></div>
      <div class="field"><label for="title">Title</label><input id="title" value="${escapeHtml(this._config.title ?? "")}"></div>
      <div class="field"><label for="height">Map height</label><input id="height" type="number" min="250" max="720" value="${escapeHtml(this._config.height ?? 390)}"></div>
      <div class="field"><label for="tile_url">Tile URL template</label><input id="tile_url" value="${escapeHtml(this._config.tile_url ?? DEFAULT_TILE_URL)}"><p>Set this to an approved tile provider URL with {z}, {x}, and {y}. Leave blank to use OpenStreetMap's standard tiles.</p></div>
      <div class="field"><label for="tile_attribution">Tile attribution</label><input id="tile_attribution" value="${escapeHtml(this._config.tile_attribution ?? DEFAULT_TILE_ATTRIBUTION)}"></div>
      <div class="field"><label for="tile_attribution_url">Attribution link</label><input id="tile_attribution_url" value="${escapeHtml(this._config.tile_attribution_url ?? "")}"></div>
      <div class="field"><label><input id="basemap" type="checkbox" ${this._config.basemap === false ? "" : "checked"}> Show basemap</label></div>
      <div class="field"><label><input id="show_intermediate_stops" type="checkbox" ${this._config.show_intermediate_stops === false ? "" : "checked"}> Show intermediate stops</label></div>`;
    const selector = this.shadowRoot.querySelector("#entities");
    selector.hass = this._hass;
    selector.selector = {
      entity: {
        multiple: true,
        filter: { domain: "sensor", integration: "transportnsw_timetables" },
      },
    };
    selector.value = this._config.entities;
    const supportedEntities = Object.entries(this._hass?.states ?? {})
      .filter(([, state]) => state.attributes?.route_map_version === MAP_VERSION)
      .map(([entityId, state]) =>
        `${entityId} · ${state.attributes?.journey_name ?? state.attributes?.friendly_name ?? "Journey"}`,
      );
    const availability = this.shadowRoot.querySelector("#available-entities");
    if (availability) {
      availability.textContent = supportedEntities.length
        ? `Map-ready journeys: ${supportedEntities.join("; ")}`
        : "No map-ready journey sensors are currently available.";
    }
    selector.addEventListener("value-changed", (event) => {
      const entities = (event.detail.value ?? []).filter(
        (entityId) =>
          this._hass?.states?.[entityId]?.attributes?.route_map_version === MAP_VERSION,
      );
      this._update({ entities });
    });
    for (const input of this.shadowRoot.querySelectorAll("input")) {
      input.addEventListener("change", () => {
        const updates = {};
        if (input.id === "title") updates.title = input.value;
        if (input.id === "height") updates.height = clampInteger(input.value, 250, 720, 390);
        if (input.id === "tile_url") updates.tile_url = input.value;
        if (input.id === "tile_attribution") updates.tile_attribution = input.value;
        if (input.id === "tile_attribution_url") updates.tile_attribution_url = input.value;
        if (input.id === "basemap") updates.basemap = input.checked;
        if (input.id === "show_intermediate_stops") updates.show_intermediate_stops = input.checked;
        this._update(updates);
      });
    }
  }

  _update(changes) {
    this._config = { ...this._config, ...changes };
    this.dispatchEvent(new CustomEvent("config-changed", {
      detail: { config: this._config },
      bubbles: true,
      composed: true,
    }));
  }
}

function registerCard() {
  if (!globalThis.customElements) return;
  if (!customElements.get(CARD_TYPE)) {
    customElements.define(CARD_TYPE, TransportNSWJourneyMapCard);
  }
  const editorName = `${CARD_TYPE}-editor`;
  if (!customElements.get(editorName)) {
    customElements.define(editorName, TransportNSWJourneyMapCardEditor);
  }
  globalThis.window ??= globalThis;
  const registeredCards = globalThis.window.customCards ?? [];
  if (!registeredCards.some((card) => card.type === CARD_TYPE)) {
    registeredCards.push({
      type: CARD_TYPE,
      name: "Transport NSW Journey Map",
      description: "Map scheduled routes and upcoming departures for configured journeys.",
      preview: true,
      documentationURL: "https://github.com/christophersjchow/ha-transportnsw-timetables",
    });
  }
  globalThis.window.customCards = registeredCards;
}

registerCard();
