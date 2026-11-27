import { test } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import {
  extractEnvironmentFields,
  extractObjectCatalog,
  extractPrimaryVariants,
  hasConfigurableProperties,
  isPropertyVisible,
  resolveActiveConfiguration,
  slotsForVariant,
} from "../lib/world-config.ts";
import { projectRoute } from "../lib/projects.ts";

const tabletopWorldPath = path.resolve(
  import.meta.dirname,
  "../../nerv-assets/tabletop-workbench/world.yaml",
);
const tabletopWorld = JSON.parse(fs.readFileSync(tabletopWorldPath, "utf8"));
const schema = tabletopWorld.configuration.schema;

test("tabletop-workbench schema drives conditional x-when visibility cleanly", () => {
  assert.equal(hasConfigurableProperties(schema), true);

  const pickValues = resolveActiveConfiguration(schema, { preset: "pick-place" });
  assert.deepEqual(pickValues, {
    preset: "pick-place",
    snack: "soft_snack",
    table_size: "compact",
  });
  assert.equal(isPropertyVisible(schema.properties.snack, pickValues, schema), true);
  assert.equal(isPropertyVisible(schema.properties.chips, pickValues, schema), false);

  const sortValues = resolveActiveConfiguration(schema, {
    preset: "sort-snacks",
    chips: "cloth",
    snack: "drink_can", // stale from another preset — must be pruned
  });
  assert.deepEqual(sortValues, {
    preset: "sort-snacks",
    chips: "cloth",
    cookies: "cookie_box",
    drink: "drink_can",
    table_size: "compact",
  });
  assert.equal("snack" in sortValues, false);

  const hanoiValues = resolveActiveConfiguration(schema, {
    preset: "hanoi-five",
    snack: "cloth",
    chips: "drink_can",
  });
  assert.deepEqual(hanoiValues, {
    preset: "hanoi-five",
    table_size: "compact",
  });

  const emptyValues = resolveActiveConfiguration(schema, {
    preset: "empty",
    table_size: "large",
  });
  assert.deepEqual(emptyValues, {
    preset: "empty",
    table_size: "large",
  });
});

test("World Detail view schema extractors derive variants, slots, object catalog, and bench sizes", () => {
  const variants = extractPrimaryVariants(schema);
  assert.ok(variants);
  assert.equal(variants.fieldKey, "preset");
  assert.deepEqual(
    variants.choices.map((c) => c.const),
    ["pick-place", "sort-snacks", "hanoi-five", "empty"],
  );
  assert.ok(variants.choices.every((c) => c.preview_image?.startsWith("/worlds/tabletop-workbench/")));

  assert.deepEqual(
    slotsForVariant(schema, "preset", "pick-place").map((s) => s.key),
    ["snack"],
  );
  assert.deepEqual(
    slotsForVariant(schema, "preset", "sort-snacks").map((s) => s.key),
    ["chips", "cookies", "drink"],
  );
  assert.deepEqual(slotsForVariant(schema, "preset", "hanoi-five"), []);
  assert.deepEqual(slotsForVariant(schema, "preset", "empty"), []);

  const catalog = extractObjectCatalog(schema);
  assert.deepEqual(
    catalog.map((c) => c.const),
    ["soft_snack", "cloth", "cookie_box", "drink_can", "snack_rigid"],
  );

  const envFields = extractEnvironmentFields(schema);
  assert.deepEqual(
    envFields.map((e) => e.key),
    ["table_size"],
  );
  assert.deepEqual(
    envFields[0].field.oneOf.map((o) => o.const),
    ["compact", "standard", "large"],
  );
});

test("projectRoute preserves #worlds/<name> deep links", () => {
  assert.equal(projectRoute("#worlds/tabletop-workbench"), "worlds/tabletop-workbench");
  assert.equal(projectRoute("#worlds/city-sandbox"), "worlds/city-sandbox");
  assert.equal(projectRoute("#worlds"), "worlds");
});
