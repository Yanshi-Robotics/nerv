"use client";
import { useCallback, useEffect, useRef, useState } from "react";
import {
  getRenderingSettings,
  setOperatorView,
  updateRenderingSettings,
  type OperatorViewState,
  type RenderMode,
  type RenderingSettings,
  type ViewportQuality,
} from "@/lib/api";
import { useI18n } from "@/lib/i18n";

function shortQualityBadge(resolved: string): string {
  switch ((resolved || "").toLowerCase()) {
    case "2k":
      return "2K";
    case "1080p":
      return "1080p";
    case "720p":
      return "720p";
    case "450p":
      return "450p";
    default:
      return "HD";
  }
}

function formatGpuSummary(settings: RenderingSettings | null, t: (k: string) => string): string {
  if (!settings) return t("Detecting GPU…");
  const { gpu, effective_mode } = settings;
  if (effective_mode === "cpu" || !gpu.has_gpu) {
    return gpu.has_gpu ? t("CPU software (manual)") : t("CPU software rendering");
  }
  const vram = gpu.vram_mb >= 1024 ? ` · ${(gpu.vram_mb / 1024).toFixed(0)} GB` : "";
  return `${gpu.name || t("Hardware GPU")}${vram}`;
}

export default function RenderingQualityMenu({
  variant = "header",
  worldUrl,
  liveView,
  onViewUpdated,
}: {
  variant?: "header" | "stage";
  worldUrl?: string;
  liveView?: OperatorViewState | null;
  onViewUpdated?: (view: OperatorViewState) => void;
}) {
  const { t } = useI18n();
  const [open, setOpen] = useState(false);
  const [settings, setSettings] = useState<RenderingSettings | null>(null);
  const [busy, setBusy] = useState(false);
  const [restartNotice, setRestartNotice] = useState(false);
  const [error, setError] = useState("");
  const containerRef = useRef<HTMLDivElement | null>(null);

  const load = useCallback(async (refresh = false) => {
    try {
      const data = await getRenderingSettings(refresh);
      setSettings(data);
      setError("");
    } catch {
      // Keep previous settings if host is temporarily busy
    }
  }, []);

  useEffect(() => {
    void load(false);
    const onSync = (ev: Event) => {
      const detail = (ev as CustomEvent<RenderingSettings>).detail;
      if (detail && typeof detail === "object") {
        setSettings(detail);
        if (detail.restart_required) setRestartNotice(true);
      } else {
        void load(false);
      }
    };
    window.addEventListener("nerv-rendering-change", onSync);
    return () => window.removeEventListener("nerv-rendering-change", onSync);
  }, [load]);

  useEffect(() => {
    if (!open) return;
    void load(false);
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") setOpen(false);
    };
    const onPointerDown = (e: PointerEvent) => {
      if (containerRef.current && !containerRef.current.contains(e.target as Node)) {
        setOpen(false);
      }
    };
    window.addEventListener("keydown", onKey);
    window.addEventListener("pointerdown", onPointerDown);
    return () => {
      window.removeEventListener("keydown", onKey);
      window.removeEventListener("pointerdown", onPointerDown);
    };
  }, [open, load]);

  async function selectQuality(quality: ViewportQuality) {
    if (busy) return;
    setBusy(true);
    setError("");
    try {
      const updated = await updateRenderingSettings({ quality });
      setSettings(updated);
      if (worldUrl) {
        try {
          const view = await setOperatorView(worldUrl, { quality });
          onViewUpdated?.(view);
        } catch {
          // Host already forwarded quality best-effort
        }
      }
    } catch (e) {
      setError((e as Error).message || t("Failed to update rendering settings"));
    } finally {
      setBusy(false);
    }
  }

  async function selectMode(mode: RenderMode) {
    if (busy) return;
    setBusy(true);
    setError("");
    try {
      const updated = await updateRenderingSettings({ mode });
      setSettings(updated);
      setRestartNotice(Boolean(updated.restart_required));
    } catch (e) {
      setError((e as Error).message || t("Failed to update rendering settings"));
    } finally {
      setBusy(false);
    }
  }

  const activeBackendIsCpu =
    liveView?.backend === "software_egl" || settings?.effective_mode === "cpu";
  const resolvedId = liveView?.resolved_quality || settings?.resolved_quality || "720p";
  const badgeText = shortQualityBadge(resolvedId);
  const triggerClass =
    variant === "stage"
      ? `nerv-control stage-pill-btn quality-stage-btn ${open ? "nerv-selected" : ""}`
      : `nerv-control quality-header-btn ${open ? "nerv-selected" : ""}`;

  return (
    <div className="relative" ref={containerRef}>
      <button
        type="button"
        className={triggerClass}
        aria-expanded={open}
        aria-haspopup="dialog"
        aria-label={t("Viewport quality and GPU rendering")}
        title={t("Viewport quality and GPU rendering")}
        onClick={() => setOpen((v) => !v)}
      >
        <span
          className={`quality-hw-dot ${activeBackendIsCpu ? "quality-hw-dot-cpu" : "quality-hw-dot-gpu"}`}
          aria-hidden="true"
        />
        <span>{badgeText}</span>
        <span className="opacity-70" aria-hidden="true">▾</span>
      </button>

      {open && (
        <div
          className={variant === "stage" ? "stage-cameras-popover quality-popover" : "header-dropdown-menu quality-popover"}
          role="dialog"
          aria-label={t("Viewport quality and GPU rendering")}
        >
          <div className="quality-popover-head">
            <div className="min-w-0">
              <strong className="block text-xs">{t("Graphics & Quality")}</strong>
              <span className="block truncate text-[10px] text-neutral-400" title={formatGpuSummary(settings, t)}>
                {formatGpuSummary(settings, t)}
              </span>
            </div>
            <span className={`state-pill text-[10px] ${activeBackendIsCpu ? "state-pill-warn" : "state-pill-live"}`}>
              {activeBackendIsCpu ? "CPU" : "GPU"}
            </span>
          </div>

          {liveView && liveView.width && liveView.height ? (
            <div className="quality-live-meta">
              <span>{liveView.width}×{liveView.height}</span>
              {typeof liveView.measured_fps === "number" && liveView.measured_fps > 0 && (
                <span>· {liveView.measured_fps.toFixed(0)} FPS</span>
              )}
              {typeof liveView.render_ms === "number" && liveView.render_ms > 0 && (
                <span>· {liveView.render_ms.toFixed(1)} ms</span>
              )}
            </div>
          ) : null}

          <div className="space-y-1">
            <span className="inspector-label block text-[10px]">{t("Resolution (instant)")}</span>
            <div className="space-y-1" role="radiogroup" aria-label={t("Resolution (instant)")}>
              {(settings?.presets ?? []).map((preset) => {
                const selected = settings?.quality === preset.id;
                const disabled = busy || !preset.available;
                return (
                  <button
                    key={preset.id}
                    type="button"
                    role="radio"
                    aria-checked={selected}
                    disabled={disabled}
                    title={preset.reason ? t(preset.reason) : undefined}
                    className={`quality-preset-row ${selected ? "quality-preset-row-active" : ""}`}
                    onClick={() => void selectQuality(preset.id)}
                  >
                    <span className="flex items-center gap-1.5 min-w-0">
                      <span className="font-medium text-xs">
                        {preset.id === "auto" ? t("Auto") : preset.label}
                      </span>
                      {preset.id !== "auto" && preset.recommended && (
                        <span className="quality-rec-tag">{t("Recommended")}</span>
                      )}
                    </span>
                    <span className="flex items-center gap-1.5 shrink-0 text-[10px] text-neutral-400 tabular-nums">
                      {preset.available ? (
                        <span>
                          {preset.width}×{preset.height} · {preset.fps} FPS
                        </span>
                      ) : (
                        <span className="opacity-80">{t(preset.reason || "GPU required")}</span>
                      )}
                      {selected && <span className="header-dropdown-check" aria-hidden="true">✓</span>}
                    </span>
                  </button>
                );
              })}
            </div>
          </div>

          <div className="border-t border-neutral-800/70 pt-2.5 space-y-1.5">
            <div className="flex items-center justify-between gap-2">
              <span className="inspector-label text-[10px]">{t("GPU rendering")}</span>
              {!settings?.gpu.has_gpu && (
                <span className="text-[10px] text-neutral-400">{t("No hardware GPU detected")}</span>
              )}
            </div>
            <div className="quality-mode-bar" role="radiogroup" aria-label={t("GPU rendering")}>
              {(
                [
                  ["auto", t("Auto")],
                  ["gpu", t("GPU")],
                  ["cpu", t("CPU")],
                ] as const
              ).map(([id, label]) => {
                const active = (settings?.mode ?? "auto") === id;
                const disabled = busy || (id === "gpu" && settings !== null && !settings.gpu.has_gpu);
                return (
                  <button
                    key={id}
                    type="button"
                    role="radio"
                    aria-checked={active}
                    disabled={disabled}
                    className={`quality-mode-btn ${active ? "quality-mode-btn-active" : ""}`}
                    onClick={() => void selectMode(id)}
                  >
                    {label}
                  </button>
                );
              })}
            </div>
            {restartNotice && (
              <p className="text-[10px] leading-snug text-amber-400">
                {t("Render engine saved — restart the active simulation to apply.")}
              </p>
            )}
            {error && (
              <p role="alert" className="error-text text-[10px]">
                {error}
              </p>
            )}
          </div>
        </div>
      )}
    </div>
  );
}
