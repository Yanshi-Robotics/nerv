"use client";
import { useEffect, useMemo, useState } from "react";
import {
  buildAssetCustomizePrompt,
  buildComponentCustomizePrompt,
  buildDiskFolderMap,
  buildMasterBootstrapPrompt,
  buildPolicyInstallPrompt,
  buildWorkspaceMcpJson,
  resolveHomeFlag,
  resolveNervHome,
} from "@/lib/ai-prompts";
import {
  API_BASE,
  getAiManifest,
  type AiManifest,
  type HostMode,
  type Registry,
} from "@/lib/api";
import { useI18n } from "@/lib/i18n";
import AiPromptCard from "./AiPromptCard";

type GuideTab = "prompt" | "workspace_mcp" | "brain_mcp" | "cli" | "http";

const WORKSPACE_TOOL_GROUPS = [
  {
    tool: "nerv_status / nerv_registry / nerv_library_status",
    roleKey: "Read live Host health, registered robots & worlds, disk folders, and installed policies.",
  },
  {
    tool: "nerv_projects_list / create / launch_sim / stop / delete",
    roleKey: "Full simulation project lifecycle (physical hardware launch stays strictly operator-gated).",
  },
  {
    tool: "nerv_worlds_list / create / start / stop / delete",
    roleKey: "Provision and manage shared multi-robot MuJoCo simulation worlds.",
  },
  {
    tool: "nerv_agent_quick_pair / connections_list / revoke",
    roleKey: "Pair or revoke external Robot Brain MCP clients with credentials stored safely on disk.",
  },
  {
    tool: "nerv_ui_focus",
    roleKey: "Drive the user's browser showcase route (e.g. robots/humanoid-unitree-g1, worlds/apt, project/<id>).",
  },
] as const;

export default function ForAiPage({
  registry,
  hostMode,
  aiFollow,
  onToggleAiFollow,
  onNavigate,
}: {
  registry: Registry | null;
  hostMode: HostMode;
  aiFollow: boolean;
  onToggleAiFollow: () => void;
  onNavigate: (route: string) => void;
}) {
  const { t, lang } = useI18n();
  const [manifest, setManifest] = useState<AiManifest | null>(null);
  const [guideTab, setGuideTab] = useState<GuideTab>("prompt");
  const [copiedKey, setCopiedKey] = useState("");

  useEffect(() => {
    const controller = new AbortController();
    getAiManifest(controller.signal)
      .then((data) => setManifest(data))
      .catch(() => {});
    return () => controller.abort();
  }, []);

  const baseUrl = useMemo(() => {
    if (manifest?.base_url) return manifest.base_url;
    if (API_BASE) return API_BASE.replace(/\/$/, "");
    if (typeof window !== "undefined") return window.location.origin;
    return "http://127.0.0.1:8170";
  }, [manifest?.base_url]);

  const llmsUrl = `${baseUrl}/llms.txt`;
  const manifestUrl = `${baseUrl}/api/ai/manifest`;
  const nervHome = resolveNervHome(hostMode);
  const homeFlag = resolveHomeFlag(hostMode);

  const masterPrompt = useMemo(
    () => buildMasterBootstrapPrompt(lang, hostMode, baseUrl),
    [lang, hostMode, baseUrl],
  );
  const workspaceMcpSnippet = useMemo(
    () => buildWorkspaceMcpJson(hostMode),
    [hostMode],
  );
  const brainMcpSnippet = useMemo(
    () =>
      JSON.stringify(
        {
          mcpServers: {
            "nerv-robot": {
              command: "nerv",
              args: [
                "mcp",
                "--client",
                "<CLIENT_ID>",
                ...(hostMode === "dev" ? ["--home", nervHome] : []),
              ],
            },
          },
        },
        null,
        2,
      ),
    [hostMode, nervHome],
  );
  const cliSnippet = useMemo(
    () =>
      [
        `# Inspect live Host status, robots, worlds, and active UI focus`,
        `nerv status${homeFlag}`,
        `nerv projects list${homeFlag}`,
        `nerv worlds list${homeFlag}`,
        ``,
        `# Create and launch a simulation project, then focus the browser showcase`,
        `nerv projects create --name "G1 Apartment" --robot humanoid-unitree-g1 --world apt${homeFlag}`,
        `nerv projects launch <PROJECT_ID>${homeFlag}`,
        `nerv ui focus project/<PROJECT_ID>${homeFlag}`,
        ``,
        `# Pair an external Robot Brain MCP agent (token stays safely on disk)`,
        `nerv pair --name "claude-driver" --project <PROJECT_ID>${homeFlag}`,
        ``,
        `# Install a pinned NERV pre-trained motion policy (honors HF_ENDPOINT mirror)`,
        `nerv policy catalog`,
        `HF_ENDPOINT=https://hf-mirror.com nerv policy install-official g1-29dof-turn${homeFlag}`,
      ].join("\n"),
    [homeFlag],
  );
  const httpSnippet = useMemo(
    () =>
      [
        `# 1. Machine-readable LLM handbook (zero auth, loopback only)`,
        `curl -s ${llmsUrl}`,
        ``,
        `# 2. Live structured JSON manifest (robots, worlds, disk paths, MCP schemas)`,
        `curl -s ${manifestUrl} | jq`,
        ``,
        `# 3. Guide the user's browser showcase display (AI Display Follow)`,
        `curl -s -X POST ${baseUrl}/api/ui/focus \\`,
        `  -H "Content-Type: application/json" \\`,
        `  -d '{"route": "worlds/apt", "source": "agent"}'`,
      ].join("\n"),
    [baseUrl, llmsUrl, manifestUrl],
  );

  const activeCode = useMemo(() => {
    switch (guideTab) {
      case "prompt":
        return masterPrompt;
      case "workspace_mcp":
        return workspaceMcpSnippet;
      case "brain_mcp":
        return brainMcpSnippet;
      case "cli":
        return cliSnippet;
      case "http":
        return httpSnippet;
    }
  }, [guideTab, masterPrompt, workspaceMcpSnippet, brainMcpSnippet, cliSnippet, httpSnippet]);

  const folderMap = useMemo(() => buildDiskFolderMap(hostMode), [hostMode]);

  async function copy(key: string, text: string) {
    try {
      await navigator.clipboard.writeText(text);
      setCopiedKey(key);
      window.setTimeout(() => setCopiedKey(""), 1800);
    } catch {
      /* ignore clipboard refusal */
    }
  }

  return (
    <div className="console-page space-y-10">
      {/* Hero */}
      <section className="for-ai-hero space-y-5">
        <div className="flex flex-wrap items-start justify-between gap-4">
          <div className="space-y-2 max-w-3xl">
            <div className="flex flex-wrap items-center gap-2">
              <span className="spec-chip spec-chip-mono">AI-Native · v{manifest?.version || "1.0.0"}</span>
              <span className="spec-chip">
                {registry?.bodies.length ?? 6} {t("Robots")} · {registry?.worlds.length ?? 5}{" "}
                {t("Worlds")}
              </span>
            </div>
            <h1>{t("Let your AI agent operate NERV directly.")}</h1>
            <p className="muted text-sm leading-relaxed">
              {t(
                "NERV 1.0 is built AI-first: coding agents can read /llms.txt, call Workspace MCP tools to create and launch simulation projects, install policies cleanly via CLI, and guide this browser display—while the UI stays clean for visual supervision and E-STOP.",
              )}
            </p>
          </div>
          <div className="flex flex-wrap items-center gap-2">
            <button
              type="button"
              className="nerv-control nerv-primary action"
              onClick={() => copy("hero-master", masterPrompt)}
            >
              {copiedKey === "hero-master"
                ? t("Copied Master Prompt!")
                : t("Copy Master AI Prompt")}
            </button>
            <button
              type="button"
              className="nerv-control action"
              onClick={onToggleAiFollow}
            >
              <span
                className={`status-dot ${aiFollow ? "status-dot-live" : "status-dot-neutral"}`}
                aria-hidden="true"
              />
              {aiFollow ? t("AI Display Follow: On") : t("AI Display Follow: Off")}
            </button>
          </div>
        </div>

        {/* Live self-discovery endpoint pills */}
        <div className="flex flex-wrap items-center gap-2.5 pt-1">
          <div className="for-ai-endpoint-pill">
            <span className="text-[11px] font-medium text-neutral-400">llms.txt</span>
            <code className="font-mono text-xs">{llmsUrl}</code>
            <button
              type="button"
              className="orch-copy-btn"
              onClick={() => copy("llms-url", llmsUrl)}
            >
              {copiedKey === "llms-url" ? t("Copied!") : t("Copy")}
            </button>
          </div>
          <div className="for-ai-endpoint-pill">
            <span className="text-[11px] font-medium text-neutral-400">manifest</span>
            <code className="font-mono text-xs">{manifestUrl}</code>
            <button
              type="button"
              className="orch-copy-btn"
              onClick={() => copy("manifest-url", manifestUrl)}
            >
              {copiedKey === "manifest-url" ? t("Copied!") : t("Copy")}
            </button>
          </div>
          <div className="for-ai-endpoint-pill">
            <span className="text-[11px] font-medium text-neutral-400">NERV_HOME</span>
            <code className="font-mono text-xs">{nervHome}</code>
          </div>
        </div>
      </section>

      {/* 3-Layer AI-Native Architecture */}
      <section className="space-y-3">
        <h2 className="section-title">{t("AI-Native Control Plane Architecture")}</h2>
        <div className="for-ai-layer-grid">
          <article className="world-specs-card space-y-2">
            <div className="space-y-1.5">
              <strong className="block text-sm">{t("1. Workspace MCP")}</strong>
              <code className="spec-chip spec-chip-mono">nerv mcp --workspace</code>
            </div>
            <p className="muted text-xs leading-relaxed">
              {t(
                "Operates NERV's workspace for you: inspect robots and worlds, create/launch/stop simulation projects, pair Robot Brain MCP clients, and steer this showcase browser via nerv_ui_focus.",
              )}
            </p>
          </article>

          <article className="world-specs-card space-y-2">
            <div className="space-y-1.5">
              <strong className="block text-sm">{t("2. Robot Brain MCP")}</strong>
              <code className="spec-chip spec-chip-mono">nerv mcp --client &lt;ID&gt;</code>
            </div>
            <p className="muted text-xs leading-relaxed">
              {t(
                "Drives individual robots or multi-robot swarms through NERV's strict sensor-only contract: capabilities, observe (35s receipt), acknowledge, control_acquire, task_start, and bounded actions.",
              )}
            </p>
          </article>

          <article className="world-specs-card space-y-2">
            <div className="space-y-1.5">
              <strong className="block text-sm">{t("3. Visual Showcase & Safety UI")}</strong>
              <code className="spec-chip spec-chip-mono">AI Display Follow</code>
            </div>
            <p className="muted text-xs leading-relaxed">
              {t(
                "The web console becomes a clean visual monitor: follow the active robot or world automatically, inspect 3D models and live cameras, confirm physical hardware pre-flight, and hit E-STOP anytime.",
              )}
            </p>
          </article>
        </div>
      </section>

      {/* Interactive Setup & Code Terminal */}
      <section className="space-y-3">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div>
            <h2 className="section-title">{t("Zero-Friction AI Integration Snippets")}</h2>
            <p className="muted text-xs mt-0.5">
              {t(
                "Choose a Master Prompt, drop-in MCP config, CLI commands, or live HTTP self-discovery endpoints.",
              )}
            </p>
          </div>
          <div className="orch-segment-group" role="tablist" aria-label={t("Integration snippets")}>
            {(
              [
                ["prompt", "Master Prompt"],
                ["workspace_mcp", "Workspace MCP"],
                ["brain_mcp", "Robot Brain MCP"],
                ["cli", "CLI"],
                ["http", "HTTP & llms.txt"],
              ] as const
            ).map(([id, label]) => (
              <button
                key={id}
                type="button"
                role="tab"
                aria-selected={guideTab === id}
                className={`orch-segment ${guideTab === id ? "orch-segment-active" : ""}`}
                onClick={() => setGuideTab(id)}
              >
                {t(label)}
              </button>
            ))}
          </div>
        </div>

        <div className="orch-terminal">
          <div className="orch-terminal-bar">
            <span className="orch-code-tab orch-code-tab-active">
              {guideTab === "prompt"
                ? "nerv-master-prompt.md"
                : guideTab === "workspace_mcp"
                  ? ".mcp.json (workspace)"
                  : guideTab === "brain_mcp"
                    ? ".mcp.json (robot-brain)"
                    : guideTab === "cli"
                      ? "nerv-cli.sh"
                      : "llms-discovery.sh"}
            </span>
            <button
              type="button"
              className="orch-copy-btn"
              onClick={() => copy(`tab:${guideTab}`, activeCode)}
            >
              {copiedKey === `tab:${guideTab}` ? t("Copied!") : t("Copy")}
            </button>
          </div>
          <pre className="orch-terminal-body ai-prompt-pre">
            <code>{activeCode}</code>
          </pre>
        </div>
      </section>

      {/* Workspace MCP Tool Summary Table */}
      <section className="space-y-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div>
            <h2 className="section-title">{t("Workspace MCP Tool Surface")}</h2>
            <p className="muted text-xs mt-0.5">
              {t(
                "17 loopback-only tools exposed by nerv mcp --workspace. Physical hardware launch and secret tokens are strictly off-limits.",
              )}
            </p>
          </div>
          <button
            type="button"
            className="nerv-control action action-xs"
            onClick={() => onNavigate("orchestrator")}
          >
            {t("Robot Brain MCP & Harness")} →
          </button>
        </div>

        <div className="orch-table-wrap">
          <table className="orch-table">
            <thead>
              <tr>
                <th>{t("Workspace MCP tools")}</th>
                <th>{t("What your AI agent can automate")}</th>
              </tr>
            </thead>
            <tbody>
              {WORKSPACE_TOOL_GROUPS.map((row) => (
                <tr key={row.tool}>
                  <td className="font-mono text-xs font-medium">{row.tool}</td>
                  <td className="text-xs text-neutral-300">{t(row.roleKey)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </section>

      {/* Ready-to-Copy AI Task Prompts */}
      <section className="space-y-4">
        <div>
          <h2 className="section-title">{t("Copyable AI-Agent Setup & Customization Prompts")}</h2>
          <p className="muted text-xs mt-0.5">
            {t(
              "Hand any prompt below directly to Claude Code, Codex, or Cursor to install policies, add new maps, or extend NERV safely.",
            )}
          </p>
        </div>
        <div className="space-y-3">
          <AiPromptCard
            title={t("Install NERV Pre-trained or Custom Motion Policies")}
            subtitle={t(
              "Includes HF_ENDPOINT mirror setup, nerv policy install-official, and exact local disk verification paths.",
            )}
            prompt={buildPolicyInstallPrompt(lang, hostMode, "g1-29dof-turn")}
            fileLabel="policy-install-prompt.md"
          />
          <AiPromptCard
            title={t("Import or Author a Custom 3D Simulation World")}
            subtitle={t(
              "Guides your AI agent through World Pack v2 authoring, spawn slots, and validation checks.",
            )}
            prompt={buildAssetCustomizePrompt(lang, hostMode)}
            fileLabel="world-customize-prompt.md"
          />
          <AiPromptCard
            title={t("Install Optional Runtimes or Register a Custom Robot")}
            subtitle={t(
              "Covers body.yaml schema, driver packages, ROS 2 / LeRobot checks, and safety gates.",
            )}
            prompt={buildComponentCustomizePrompt(lang, hostMode)}
            fileLabel="robot-runtime-prompt.md"
          />
        </div>
      </section>

      {/* Local Disk Layout & Hard Safety Guardrails */}
      <section className="grid gap-6 lg:grid-cols-2">
        <div className="world-specs-card space-y-3">
          <div className="flex items-center justify-between gap-2">
            <h2 className="section-title">{t("Local Folder Mapping")}</h2>
            <button
              type="button"
              className="orch-inline-link text-xs"
              onClick={() => onNavigate("library/policies")}
            >
              {t("Open Library")} →
            </button>
          </div>
          <div className="space-y-2">
            {folderMap.map((entry) => (
              <div key={entry.id} className="sensor-spec-row">
                <span className="sensor-spec-name">
                  {lang === "zh" ? entry.categoryZh : entry.categoryEn}
                </span>
                <code className="font-mono text-[11px] text-neutral-300 break-all">
                  {entry.folder}
                </code>
              </div>
            ))}
          </div>
        </div>

        <div className="world-specs-card space-y-3">
          <h2 className="section-title">{t("Non-Negotiable Safety Boundaries")}</h2>
          <ul className="world-highlights space-y-1.5">
            <li>
              {t(
                "Physical hardware (mode == 'real') never auto-connects or auto-launches from Workspace MCP or Robot Brain MCP.",
              )}
            </li>
            <li>
              {t(
                "Human operators always own physical pre-flight clearance and instant E-STOP takeover in the UI.",
              )}
            </li>
            <li>
              {t(
                "Bearer tokens stay on disk inside NERV_HOME/agent-connections/clients/ and are never returned over /llms.txt, /api/ai/manifest, or MCP.",
              )}
            </li>
            <li>
              {t(
                "AI Display Follow never hijacks your browser while a modal is open or while you are typing in an input field.",
              )}
            </li>
          </ul>
        </div>
      </section>
    </div>
  );
}
