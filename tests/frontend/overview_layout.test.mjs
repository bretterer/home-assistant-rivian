// Node tests for the Overview card's multi-vehicle layout helpers.
import assert from "node:assert/strict";
import { test } from "node:test";

import {
  householdKey,
  pictureCandidates,
  selectionAfterSave,
  selectionForList,
  ROW_BREAKPOINT_PX,
  householdRows,
  isDimmed,
  overviewLayout,
} from "../../custom_components/rivian/frontend/rivian-overview-card.js";
import { normalizeSelection, sameSelection } from "../../custom_components/rivian/frontend/rivian-vehicle-bar.js";

test("overviewLayout: a wide root is a horizontal row, a narrow one a column", () => {
  assert.equal(ROW_BREAKPOINT_PX, 900);
  assert.equal(overviewLayout(900), "row");
  assert.equal(overviewLayout(1400), "row");
  assert.equal(overviewLayout(899), "column");
  assert.equal(overviewLayout(390), "column");
  assert.equal(overviewLayout(0), "column");
  assert.equal(overviewLayout(undefined), "column");
});

test("isDimmed: cards outside the selection dim; no selection yet dims nothing", () => {
  assert.equal(isDimmed("VA", ["VA", "VB"]), false);
  assert.equal(isDimmed("VC", ["VA", "VB"]), true);
  assert.equal(isDimmed("VA", null), false);
});

test("householdRows: miles, drives, kWh and mi/kWh across the four windows", () => {
  const w = (miles, drives, kwh, eff) => ({ miles, drives, kwh, efficiency_mi_kwh: eff, mpge: 90, hours: 1 });
  const rows = householdRows({
    "7d": w(120, 5, 40, 3.0),
    "30d": w(500, 20, 170, 2.94),
    "365d": w(6000, 240, 2000, 3.0),
    all: w(12000, 480, 4000, 3.0),
  });
  assert.deepEqual(rows.map((r) => r.label), ["Miles", "Drives", "kWh", "mi/kWh"]);
  // formatNumber follows the locale; build the expectations the same way
  const n = (value, decimals = 0) =>
    value.toLocaleString(undefined, { minimumFractionDigits: decimals, maximumFractionDigits: decimals });
  assert.deepEqual(rows[0].values, [n(120), n(500), n(6000), n(12000)]);
  assert.deepEqual(rows[3].values, [n(3, 2), n(2.94, 2), n(3, 2), n(3, 2)]);
});

test("householdRows: missing windows are dashes", () => {
  const rows = householdRows({});
  assert.deepEqual(rows[0].values, ["–", "–", "–", "–"]);
});

test("pictureCandidates: the dashboard's id, then the list's after a rename", () => {
  assert.deepEqual(pictureCandidates({ picture: "image.old" }, { picture_entity: "image.new" }), ["image.old", "image.new"]);
  assert.deepEqual(pictureCandidates({ picture: "image.p" }, { picture_entity: "image.p" }), ["image.p"]);
  assert.deepEqual(pictureCandidates({}, null), []);
  assert.deepEqual(pictureCandidates({}, { picture_entity: "image.new" }), ["image.new"]);
});

test("selectionAfterSave: shows what the store kept unless a newer selection came", () => {
  const same = (a, b) => a.length === b.length && a.every((v) => b.includes(v));
  // Narrowed to [A] without a change event: the checkbox follows
  assert.deepEqual(selectionAfterSave(["A", "B"], ["A"], ["A", "B"], same), ["A"]);
  // Accepted as asked: nothing to do
  assert.equal(selectionAfterSave(["A", "B"], ["B", "A"], ["A", "B"], same), null);
  // A newer shared selection arrived meanwhile: it wins
  assert.equal(selectionAfterSave(["A", "B"], ["A"], ["C"], same), null);
  assert.equal(selectionAfterSave(["A", "B"], undefined, ["A", "B"], same), null);
});

test("householdKey: the same set in any order", () => {
  assert.equal(householdKey(["B", "A"]), householdKey(["A", "B"]));
  assert.notEqual(householdKey(["A", "B"]), householdKey(["B", "C"]));
});

test("selectionForList: a vehicle that left the list leaves the selection", () => {
  const list = [{ vin: "VA" }, { vin: "VB" }];
  const pick = (sel, vehicles) => selectionForList(sel, vehicles, normalizeSelection, sameSelection);
  assert.deepEqual(pick(["VB", "VC"], list), ["VB"]);
  // The only selected vehicle gone: every vehicle, so no card stays dimmed
  assert.deepEqual(pick(["VC"], list), ["VA", "VB"]);
  assert.equal(pick(["VA", "VB"], list), null);
  assert.equal(pick(null, list), null);
  assert.equal(pick(["VA"], []), null);
});
