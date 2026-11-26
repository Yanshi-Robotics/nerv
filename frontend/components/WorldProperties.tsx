"use client";
import { useI18n } from "@/lib/i18n";
import type { PropertySchema } from "@/lib/api";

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
  return (
    <div className="space-y-2.5">
      {Object.entries(schema.properties ?? {}).map(([key, field]) => {
        const value = values[key] ?? field.default ?? "";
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
            <span className="block font-medium text-neutral-300">
              {t(field.title || key)}
            </span>
            {choices ? (
              <>
                <select
                  aria-label={field.title || key}
                  className="nerv-input !min-h-0 !py-1.5 text-xs"
                  value={String(value)}
                  onChange={(e) => onChange({ ...values, [key]: e.target.value })}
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
                  onChange={(e) => onChange({ ...values, [key]: e.target.checked })}
                />
                {field.description && (
                  <span className="text-[11px] text-neutral-400">{t(field.description)}</span>
                )}
              </span>
            ) : (
              <input
                type={field.type === "number" || field.type === "integer" ? "number" : "text"}
                min={field.minimum}
                max={field.maximum}
                step={field.type === "integer" ? 1 : field.type === "number" ? "any" : undefined}
                value={String(value)}
                onChange={(e) =>
                  onChange({
                    ...values,
                    [key]:
                      field.type === "number" || field.type === "integer"
                        ? Number(e.target.value)
                        : e.target.value,
                  })
                }
                className="nerv-input !min-h-0 !py-1.5 text-xs"
              />
            )}
          </label>
        );
      })}
    </div>
  );
}
