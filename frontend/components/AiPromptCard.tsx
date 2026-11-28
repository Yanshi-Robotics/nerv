"use client";
import { useState } from "react";
import { useI18n } from "@/lib/i18n";

export default function AiPromptCard({
  title,
  subtitle,
  prompt,
  fileLabel = "agent-prompt.md",
  defaultExpanded = false,
  onOpenForAi,
}: {
  title: string;
  subtitle: string;
  prompt: string;
  fileLabel?: string;
  defaultExpanded?: boolean;
  onOpenForAi?: () => void;
}) {
  const { t } = useI18n();
  const [copied, setCopied] = useState(false);
  const [expanded, setExpanded] = useState(defaultExpanded);

  async function copyPrompt() {
    try {
      await navigator.clipboard.writeText(prompt);
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1800);
    } catch {
      /* ignore clipboard refusal */
    }
  }

  return (
    <section className="ai-prompt-card space-y-3">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="space-y-1 min-w-0">
          <div className="flex flex-wrap items-center gap-2">
            <h3 className="text-sm font-semibold">{title}</h3>
            <span className="spec-chip">{t("Hand to your AI agent")}</span>
          </div>
          <p className="muted text-xs leading-relaxed">{subtitle}</p>
        </div>
        <div className="flex flex-wrap items-center gap-2 shrink-0">
          <button
            type="button"
            className="nerv-control nerv-primary action action-xs"
            onClick={copyPrompt}
          >
            {copied ? t("Copied!") : t("Copy AI Prompt")}
          </button>
          <button
            type="button"
            className="nerv-control action action-xs"
            onClick={() => setExpanded((v) => !v)}
          >
            {expanded ? t("Collapse prompt") : t("Preview prompt")}
          </button>
          {onOpenForAi && (
            <button
              type="button"
              className="nerv-control action action-xs"
              onClick={onOpenForAi}
            >
              {t("For AI")} →
            </button>
          )}
        </div>
      </div>

      {expanded && (
        <div className="orch-terminal">
          <div className="orch-terminal-bar">
            <span className="orch-code-tab orch-code-tab-active">{fileLabel}</span>
            <button type="button" className="orch-copy-btn" onClick={copyPrompt}>
              {copied ? t("Copied!") : t("Copy")}
            </button>
          </div>
          <pre className="orch-terminal-body ai-prompt-pre">
            <code>{prompt}</code>
          </pre>
        </div>
      )}
    </section>
  );
}
