import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import {
  assignRouteColors,
  catalogResponseIsCurrent,
  departureRowsForRoute,
  getVisibleRoutes,
  isCoordinate,
  modeForRouteKey,
  normalizeAttributionUrl,
  normalizeTileUrl,
  validateCatalog,
} from "../src/transportnsw-journey-map-card.js";

const fixturePath = new URL(
  "../../tests/fixtures/route_map/v1/catalogs.json",
  import.meta.url,
);
const sensorFixturePath = new URL(
  "../../tests/fixtures/route_map/v1/sensor-states.json",
  import.meta.url,
);
const catalogs = JSON.parse(await readFile(fixturePath, "utf8"));
const sensorStates = JSON.parse(await readFile(sensorFixturePath, "utf8"));

test("coordinates reject invalid ranges and non-finite values", () => {
  assert.equal(isCoordinate([-33.8, 151.2]), true);
  assert.equal(isCoordinate([91, 151.2]), false);
  assert.equal(isCoordinate([-33.8, -181]), false);
  assert.equal(isCoordinate([Number.NaN, 151.2]), false);
  assert.equal(isCoordinate([-33.8]), false);
});

test("all supported feed fixtures validate and keep independent identities", () => {
  const normalized = catalogs.map((catalog) =>
    validateCatalog(catalog, catalog.entity_id),
  );
  assert.deepEqual(
    normalized.map((catalog) => catalog.journey.feedId),
    [
      "buses",
      "sydneytrains",
      "metro",
      "sydneyferries",
      "sydney_lightrail_innerwest",
      "sydney_lightrail_cbdandsoutheast",
      "parramatta_lightrail",
    ],
  );
  assert.equal(normalized[0].variants.length, 2);
  assert.equal(normalized[0].variants[1].legs[0].geometrySource, "stops");
  assert.equal(normalized[2].status, "partial");
  assert.equal(normalized[2].variants[0].legs[0].paths.length, 1);
  assert.equal(normalized[2].variants[0].legs[0].stops[1].coordinates, null);
  assert.notEqual(normalized[4].journey.feedId, normalized[5].journey.feedId);
  for (const catalog of normalized) {
    assert.ok(sensorStates.some((sensor) => sensor.entity_id === catalog.entityId));
  }
});

test("catalog response must match its requested entity and version", () => {
  assert.throws(
    () => validateCatalog(catalogs[0], "sensor.different"),
    /does not match this sensor/,
  );
  assert.throws(
    () => validateCatalog({ ...catalogs[0], version: 2 }, catalogs[0].entity_id),
    /version is not supported/,
  );
});

test("a catalog response only applies to its current sensor revision", () => {
  assert.equal(
    catalogResponseIsCurrent(
      { attributes: { route_map_revision: "r1", route_map_status: "ready" } },
      "r1",
    ),
    true,
  );
  assert.equal(
    catalogResponseIsCurrent(
      { attributes: { route_map_revision: "r2", route_map_status: "ready" } },
      "r1",
    ),
    false,
  );
  assert.equal(
    catalogResponseIsCurrent(
      { attributes: { route_map_revision: "r1", route_map_status: "loading" } },
      "r1",
    ),
    false,
  );
});

test("route filters include only selected modes and preserve other feed routes", () => {
  const normalized = catalogs.map((catalog) =>
    validateCatalog(catalog, catalog.entity_id),
  );
  const allRoutes = getVisibleRoutes(normalized, "all", new Set());
  const tramRoutes = getVisibleRoutes(normalized, "tram", new Set());
  assert.equal(allRoutes.length, 8);
  assert.equal(tramRoutes.length, 3);
  assert.deepEqual(
    new Set(tramRoutes.map(({ catalog }) => catalog.journey.feedId)),
    new Set([
      "sydney_lightrail_innerwest",
      "sydney_lightrail_cbdandsoutheast",
      "parramatta_lightrail",
    ]),
  );
});

test("selected route mode lookup is scoped to its entity and variant", () => {
  const normalized = catalogs.map((catalog) =>
    validateCatalog(catalog, catalog.entity_id),
  );
  const selected = normalized[0];
  assert.equal(
    modeForRouteKey(
      normalized,
      `${selected.entityId}::${selected.variants[0].id}`,
    ),
    "bus",
  );
  assert.equal(modeForRouteKey(normalized, "sensor.other::variant-550-a"), null);
});

test("departure rows follow their exact map variant association", () => {
  const state = sensorStates[0];
  assert.deepEqual(
    departureRowsForRoute(state, "variant-550-a").map((departure) => departure.line),
    ["550"],
  );
  assert.deepEqual(
    departureRowsForRoute(state, "variant-625-b").map((departure) => departure.line),
    ["625"],
  );
  assert.deepEqual(departureRowsForRoute(state, "missing"), []);
});

test("duplicate TfNSW route colours receive stable distinct map colours", () => {
  const normalizedBus = validateCatalog(catalogs[0], catalogs[0].entity_id);
  const routes = normalizedBus.variants.map((variant) => ({
    catalog: normalizedBus,
    variant,
  }));
  const colors = assignRouteColors(routes);
  const firstKey = `${normalizedBus.entityId}::${normalizedBus.variants[0].id}`;
  const secondKey = `${normalizedBus.entityId}::${normalizedBus.variants[1].id}`;
  assert.notEqual(colors.get(firstKey), colors.get(secondKey));
  assert.deepEqual([...colors], [...assignRouteColors(routes)]);
});

test("tile and attribution URLs accept only HTTP or HTTPS", () => {
  assert.equal(
    normalizeTileUrl(""),
    "https://tile.openstreetmap.org/{z}/{x}/{y}.png",
  );
  assert.equal(
    normalizeTileUrl("https://tiles.example.test/{z}/{x}/{y}.png"),
    "https://tiles.example.test/{z}/{x}/{y}.png",
  );
  assert.throws(() => normalizeTileUrl("javascript:alert(1)"), /must include/);
  assert.equal(
    normalizeAttributionUrl("https://tiles.example.test/terms"),
    "https://tiles.example.test/terms",
  );
  assert.throws(
    () => normalizeAttributionUrl("javascript:alert(1)"),
    /HTTP or HTTPS/,
  );
});
