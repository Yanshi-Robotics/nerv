"use client";
import { useEffect, useRef, useState } from "react";
import { useI18n } from "@/lib/i18n";
import NavigationIcon from "./NavigationIcon";
import RenderingQualityMenu from "./RenderingQualityMenu";
import {
  applyThemePreference,
  readThemePreference,
  type ThemePreference,
} from "./ThemeToggle";

/**
 * Compact header icon buttons placed beside Settings:
 * 1. Globe button -> language dropdown populated dynamically from locale registry.
 * 2. Theme button -> Light / Dark / Follow system dropdown synced with SettingsPage.
 */
export default function HeaderQuickPreferences() {
  const { lang, setLang, availableLangs, localeMeta, t } = useI18n();
  const langs = availableLangs();
  const [openMenu, setOpenMenu] = useState<"lang" | "theme" | null>(null);
  const [theme, setTheme] = useState<ThemePreference>("light");
  const containerRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    const sync = () => setTheme(readThemePreference());
    sync();
    window.addEventListener("storage", sync);
    window.addEventListener("nerv-theme-change", sync);
    return () => {
      window.removeEventListener("storage", sync);
      window.removeEventListener("nerv-theme-change", sync);
    };
  }, []);

  useEffect(() => {
    if (!openMenu) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") setOpenMenu(null);
    };
    const onPointerDown = (e: PointerEvent) => {
      if (containerRef.current && !containerRef.current.contains(e.target as Node)) {
        setOpenMenu(null);
      }
    };
    window.addEventListener("keydown", onKey);
    window.addEventListener("pointerdown", onPointerDown);
    return () => {
      window.removeEventListener("keydown", onKey);
      window.removeEventListener("pointerdown", onPointerDown);
    };
  }, [openMenu]);

  const themeIcon = theme === "dark" ? "moon" : theme === "system" ? "monitor" : "sun";
  const themeOptions: { value: ThemePreference; label: string; icon: "sun" | "moon" | "monitor" }[] = [
    { value: "light", label: t("Light"), icon: "sun" },
    { value: "dark", label: t("Dark"), icon: "moon" },
    { value: "system", label: t("Follow system"), icon: "monitor" },
  ];

  return (
    <div ref={containerRef} className="header-quick-prefs">
      <RenderingQualityMenu variant="header" />

      {langs.length >= 2 && (
        <div className="relative">
          <button
            type="button"
            className={`nerv-control icon-button ${openMenu === "lang" ? "nerv-selected" : ""}`}
            aria-label={t("Interface language")}
            aria-expanded={openMenu === "lang"}
            aria-haspopup="menu"
            title={t("Interface language")}
            onClick={() => setOpenMenu((m) => (m === "lang" ? null : "lang"))}
          >
            <NavigationIcon name="globe" />
          </button>

          {openMenu === "lang" && (
            <div
              className="header-dropdown-menu"
              role="menu"
              aria-label={t("Interface language")}
            >
              {langs.map((code) => {
                const selected = code === lang;
                return (
                  <button
                    key={code}
                    type="button"
                    role="menuitemradio"
                    aria-checked={selected}
                    className={`header-dropdown-item ${selected ? "header-dropdown-item-active" : ""}`}
                    onClick={() => {
                      setLang(code);
                      setOpenMenu(null);
                    }}
                  >
                    <span>{localeMeta(code)?.label ?? code}</span>
                    {selected && <span className="header-dropdown-check" aria-hidden="true">✓</span>}
                  </button>
                );
              })}
            </div>
          )}
        </div>
      )}

      <div className="relative">
        <button
          type="button"
          className={`nerv-control icon-button ${openMenu === "theme" ? "nerv-selected" : ""}`}
          aria-label={t("Appearance")}
          aria-expanded={openMenu === "theme"}
          aria-haspopup="menu"
          title={t("Appearance")}
          onClick={() => setOpenMenu((m) => (m === "theme" ? null : "theme"))}
        >
          <NavigationIcon name={themeIcon} />
        </button>

        {openMenu === "theme" && (
          <div
            className="header-dropdown-menu"
            role="menu"
            aria-label={t("Appearance")}
          >
            {themeOptions.map((opt) => {
              const selected = opt.value === theme;
              return (
                <button
                  key={opt.value}
                  type="button"
                  role="menuitemradio"
                  aria-checked={selected}
                  className={`header-dropdown-item ${selected ? "header-dropdown-item-active" : ""}`}
                  onClick={() => {
                    applyThemePreference(opt.value);
                    setTheme(opt.value);
                    setOpenMenu(null);
                  }}
                >
                  <span className="flex items-center gap-2">
                    <NavigationIcon name={opt.icon} className="h-3.5 w-3.5" />
                    <span>{opt.label}</span>
                  </span>
                  {selected && <span className="header-dropdown-check" aria-hidden="true">✓</span>}
                </button>
              );
            })}
          </div>
        )}
      </div>
    </div>
  );
}
