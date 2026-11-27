import type { PropertyChoice, PropertyField, PropertySchema } from "./api";

export function isPropertyVisible(
  field: PropertyField,
  values: Record<string, unknown>,
  schema?: PropertySchema,
): boolean {
  const cond = field["x-when"];
  if (!cond || typeof cond !== "object") return true;
  const props = schema?.properties ?? {};
  for (const [driverKey, expected] of Object.entries(cond)) {
    const driverVal =
      values[driverKey] !== undefined ? values[driverKey] : props[driverKey]?.default;
    if (Array.isArray(expected)) {
      if (!expected.includes(String(driverVal ?? ""))) return false;
    } else if (driverVal !== expected) {
      return false;
    }
  }
  return true;
}

function defaultForField(field: PropertyField): unknown {
  if (field.default !== undefined) return field.default;
  if (field.oneOf?.length) return field.oneOf[0].const;
  if (field.enum?.length) return field.enum[0];
  if (field.type === "boolean") return false;
  return undefined;
}

export function resolveActiveConfiguration(
  schema: PropertySchema | undefined,
  supplied: Record<string, unknown> = {},
): Record<string, unknown> {
  const props = schema?.properties ?? {};
  // Pass 1: resolve unconditional driver fields
  const driverValues: Record<string, unknown> = {};
  for (const [key, field] of Object.entries(props)) {
    if (field["x-when"]) continue;
    const raw = supplied[key];
    if (raw !== undefined) {
      driverValues[key] = raw;
    } else {
      const def = defaultForField(field);
      if (def !== undefined) driverValues[key] = def;
    }
  }
  // Pass 2: include driver fields + currently visible conditional fields only
  const out: Record<string, unknown> = {};
  for (const [key, field] of Object.entries(props)) {
    if (!isPropertyVisible(field, driverValues, schema)) continue;
    const raw = supplied[key];
    if (raw !== undefined) {
      out[key] = raw;
    } else {
      const def = defaultForField(field);
      if (def !== undefined) out[key] = def;
    }
  }
  return out;
}

export function hasConfigurableProperties(schema: PropertySchema | undefined): boolean {
  return Boolean(schema && Object.keys(schema.properties ?? {}).length > 0);
}

export type PrimaryVariantGroup = {
  fieldKey: string;
  field: PropertyField;
  choices: PropertyChoice[];
};

export function extractPrimaryVariants(
  schema: PropertySchema | undefined,
): PrimaryVariantGroup | null {
  const entries = Object.entries(schema?.properties ?? {});
  const byCategory = entries.find(
    ([, field]) => !field["x-when"] && field.category === "layout" && (field.oneOf?.length ?? 0) > 0,
  );
  const fallback = entries.find(
    ([, field]) => !field["x-when"] && (field.oneOf?.length ?? 0) > 0,
  );
  const match = byCategory || fallback;
  if (!match) return null;
  const [fieldKey, field] = match;
  return { fieldKey, field, choices: field.oneOf ?? [] };
}

export function slotsForVariant(
  schema: PropertySchema | undefined,
  driverKey: string,
  variantConst: string,
): { key: string; field: PropertyField }[] {
  const props = schema?.properties ?? {};
  const probe = { [driverKey]: variantConst };
  return Object.entries(props)
    .filter(([key, field]) => key !== driverKey && Boolean(field["x-when"]) && isPropertyVisible(field, probe, schema))
    .map(([key, field]) => ({ key, field }));
}

export function extractObjectCatalog(schema: PropertySchema | undefined): PropertyChoice[] {
  const seen = new Set<string>();
  const items: PropertyChoice[] = [];
  for (const field of Object.values(schema?.properties ?? {})) {
    if (field.category !== "objects" || !field.oneOf) continue;
    for (const choice of field.oneOf) {
      if (seen.has(choice.const)) continue;
      seen.add(choice.const);
      items.push(choice);
    }
  }
  return items;
}

export function extractEnvironmentFields(
  schema: PropertySchema | undefined,
): { key: string; field: PropertyField }[] {
  return Object.entries(schema?.properties ?? {})
    .filter(([, field]) => field.category === "environment" && (field.oneOf?.length ?? 0) > 0)
    .map(([key, field]) => ({ key, field }));
}
