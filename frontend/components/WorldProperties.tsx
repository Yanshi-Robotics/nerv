"use client";
import { useI18n } from "@/lib/i18n";
import type { PropertySchema } from "@/lib/api";
import { isPropertyVisible, resolveActiveConfiguration } from "@/lib/world-config";

export default function WorldProperties({
  schema,
  values,
  onChange,
}: {
  schema: PropertySchema;
  values: Record<string, unknown>;
  onChange: (values: Record<string, unknown>) => void;
}) {
  const { t, lang } = useI18n();
  const visibleEntries = Object.entries(schema.properties ?? {}).filter(([, field]) =>
    isPropertyVisible(field, values, schema),
  );

  function updateField(key: string, nextVal: unknown) {
    const next = { ...values };
    if (nextVal === undefined) {
      delete next[key];
    } else {
      next[key] = nextVal;
    }
    onChange(resolveActiveConfiguration(schema, next));
  }

  return (
    <div className="space-y-2.5">
      {visibleEntries.map(([key, field]) => {
        const value = values[key] !== undefined ? values[key] : field.default;
        const label = field.title_locales?.[lang] || t(field.title || key);
        const fieldDesc =
          field.description_locales?.[lang] || (field.description ? t(field.description) : "");
        const choices =
          field.oneOf ??
          field.enum?.map((item) => ({
            const: item,
            title: item,
            description: "",
            title_locales: {} as Record<string, string>,
            description_locales: {} as Record<string, string>,
          }));
        const selectedChoice = choices?.find((c) => c.const === value);
        const choiceDesc =
          selectedChoice?.description_locales?.[lang] || selectedChoice?.description;

        return (
          <label className="block text-xs space-y-1" key={key}>
            <span className="block font-medium text-neutral-300">{label}</span>
            {choices ? (
              <>
                <select
                  aria-label={label}
                  className="nerv-input !min-h-0 !py-1.5 text-xs"
                  value={value === undefined || value === null ? "" : String(value)}
                  onChange={(e) => updateField(key, e.target.value)}
                >
                  <option value="" disabled>
                    {t("Choose a value")}
                  </option>
                  {choices.map((choice) => (
                    <option key={choice.const} value={choice.const}>
                      {choice.title_locales?.[lang] || t(choice.title)}
                    </option>
                  ))}
                </select>
                {choiceDesc && (
                  <span className="block text-[11px] text-neutral-400">{choiceDesc}</span>
                )}
              </>
            ) : field.type === "boolean" ? (
              <span className="flex items-center gap-2 pt-0.5">
                <input
                  type="checkbox"
                  checked={Boolean(value)}
                  onChange={(e) => updateField(key, e.target.checked)}
                />
                {fieldDesc && <span className="text-[11px] text-neutral-400">{fieldDesc}</span>}
              </span>
            ) : (
              <>
                <input
                  type={field.type === "number" || field.type === "integer" ? "number" : "text"}
                  min={field.minimum}
                  max={field.maximum}
                  step={field.type === "integer" ? 1 : field.type === "number" ? "any" : undefined}
                  value={value === undefined || value === null ? "" : String(value)}
                  onChange={(e) => {
                    if (field.type === "number" || field.type === "integer") {
                      if (e.target.value.trim() === "") {
                        updateField(key, undefined);
                      } else {
                        const parsed = Number(e.target.value);
                        updateField(
                          key,
                          field.type === "integer" ? Math.trunc(parsed) : parsed,
                        );
                      }
                    } else {
                      updateField(key, e.target.value);
                    }
                  }}
                  className="nerv-input !min-h-0 !py-1.5 text-xs"
                />
                {fieldDesc && (
                  <span className="block text-[11px] text-neutral-400">{fieldDesc}</span>
                )}
              </>
            )}
          </label>
        );
      })}
    </div>
  );
}
