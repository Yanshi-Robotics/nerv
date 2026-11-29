"use client";
import { useI18n } from "@/lib/i18n";
import type { SessionSummary } from "@/lib/api";

export function StatusBadge({ status }: { status: SessionSummary["status"] }) {
  const { t } = useI18n();
  const cls =
    status === "active"
      ? "state-pill-live"
      : status === "frozen"
        ? "state-pill-warn"
        : "state-pill-danger";
  const label =
    status === "active"
      ? t("active")
      : status === "frozen"
        ? t("frozen")
        : t("reconnect required");
  return <span className={`state-pill ${cls}`}>{label}</span>;
}

export default StatusBadge;
