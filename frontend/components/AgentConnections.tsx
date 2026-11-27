"use client";
import { useEffect, useState } from "react";
import { useI18n } from "@/lib/i18n";
import type { Registry } from "@/lib/api";
import {
  listWorldInstances,
  projectRequest,
  type AgentConnection,
  type Project,
  type WorldInstance,
} from "@/lib/projects";
import NavigationIcon from "./NavigationIcon";
import AgentPairModal from "./AgentPairModal";

export default function AgentConnections({
  projects,
  registry,
  onNavigate,
}: {
  projects: Project[];
  registry: Registry | null;
  onNavigate?: (route: string) => void;
}) {
  const { t } = useI18n();
  const [items, setItems] = useState<AgentConnection[]>([]);
  const [worlds, setWorlds] = useState<WorldInstance[]>([]);
  const [bindings, setBindings] = useState<Record<string, string>>({});
  const [pairOpen, setPairOpen] = useState(false);
  const [pairMode, setPairMode] = useState<"attach" | "world">("attach");
  const [busy, setBusy] = useState(false);
  const [copiedId, setCopiedId] = useState("");
  const [error, setError] = useState("");

  const refresh = async () => {
    const [connRes, worldRes] = await Promise.all([
      projectRequest("agent-connections"),
      listWorldInstances(),
    ]);
    setItems(Array.isArray(connRes) ? connRes : connRes.connections || []);
    setWorlds(worldRes || []);
  };

  useEffect(() => {
    refresh().catch((e) => setError((e as Error).message));
  }, []);

  function brainIdFor(item: AgentConnection, pid: string): string {
    if (bindings[`${item.id}:${pid}`]) return bindings[`${item.id}:${pid}`];
    if (bindings[pid]) return bindings[pid];
    const proj = projects.find((p) => p.id === pid);
    if (proj?.resource?.brain_instance_id && (!proj.resource.client_id || proj.resource.client_id === item.id)) {
      return proj.resource.brain_instance_id;
    }
    if (proj?.active_run?.brain_instance_id && (!proj.active_run.client_id || proj.active_run.client_id === item.id)) {
      return proj.active_run.brain_instance_id;
    }
    return "";
  }

  function mcpCommandFor(item: AgentConnection): string {
    if (item.world_grants?.length) {
      return `nerv mcp --client ${item.id}`;
    }
    const firstPid = item.projects[0];
    const knownBrain = firstPid ? brainIdFor(item, firstPid) : "";
    if (knownBrain) {
      return `nerv mcp --brain ${knownBrain} --client ${item.id}`;
    }
    return `nerv mcp --client ${item.id}`;
  }

  async function copy(id: string, text: string) {
    try {
      await navigator.clipboard.writeText(text);
      setCopiedId(id);
      setTimeout(() => setCopiedId(""), 1800);
    } catch (e) {
      setError((e as Error).message);
    }
  }

  return (
    <div className="console-page space-y-6">
      <header className="console-page-header">
        <div>
          <h1>{t("Agents")}</h1>
          <p className="muted">
            {t(
              "Connect external MCP agents (Claude Code, Codex, custom Python clients, or swarm orchestrators) to existing projects or grant dynamic robot allocation in shared simulation worlds.",
            )}
          </p>
        </div>
        <div className="flex flex-wrap gap-2">
          {onNavigate && (
            <button
              className="nerv-control action"
              onClick={() => onNavigate("orchestrator")}
            >
              <NavigationIcon name="orchestrator" className="h-4 w-4" />
              {t("Orchestration guide")}
            </button>
          )}
          <button
            className="nerv-control action"
            onClick={() => {
              setPairMode("world");
              setPairOpen(true);
            }}
          >
            <NavigationIcon name="world" className="h-4 w-4" />
            {t("Grant Dynamic World")}
          </button>
          <button
            className="nerv-control nerv-primary action"
            onClick={() => {
              setPairMode("attach");
              setPairOpen(true);
            }}
          >
            <NavigationIcon name="plus" className="h-4 w-4" />
            {t("Quick Pair Agent")}
          </button>
        </div>
      </header>

      <div className="grid gap-4 md:grid-cols-2">
        <div className="rounded-2xl border border-neutral-800 bg-neutral-900/70 p-4 space-y-2">
          <span className="state-pill state-pill-agent">{t("Mode A · Project Brain")}</span>
          <h2 className="text-base font-semibold">{t("Attach to an existing project")}</h2>
          <p className="muted text-xs">
            {t(
              "Best for Claude Code, Codex, or custom MCP agents controlling a specific SO-101, LeKiwi, G1, or Kite 1 project. Reserves a BrainInstance automatically.",
            )}
          </p>
        </div>
        <div className="rounded-2xl border border-neutral-800 bg-neutral-900/70 p-4 space-y-2">
          <span className="state-pill state-pill-sim">{t("Mode B · Shared World")}</span>
          <h2 className="text-base font-semibold">{t("Dynamic multi-robot allocation")}</h2>
          <p className="muted text-xs">
            {t(
              "Best for multi-robot swarm orchestrators (such as nerv-harness). Grants a quota and collision-free spawn slots so the external agent can call robot_allocate autonomously.",
            )}
          </p>
        </div>
      </div>

      {error && (
        <p role="alert" className="error-text">
          {error}
        </p>
      )}

      <section className="space-y-3">
        <h2 className="section-title">
          {t("Paired agents")} ({items.filter((i) => !i.revoked).length})
        </h2>
        {items.length === 0 ? (
          <div className="project-empty">
            <NavigationIcon name="agents" />
            <h2>{t("No external agents paired yet")}</h2>
            <p>
              {t(
                "Click Quick Pair Agent to issue a local credential and copy a ready-to-run `nerv mcp` command.",
              )}
            </p>
            <button
              className="nerv-control nerv-primary action"
              onClick={() => {
                setPairMode("attach");
                setPairOpen(true);
              }}
            >
              {t("Quick Pair Agent")}
            </button>
          </div>
        ) : (
          <div className="space-y-3">
            {items.map((item) => {
              const cmd = mcpCommandFor(item);
              return (
                <article
                  key={item.id}
                  className="rounded-2xl border border-neutral-800 bg-neutral-900/70 p-5 space-y-3"
                >
                  <div className="flex flex-wrap items-start justify-between gap-3">
                    <div className="space-y-1">
                      <div className="flex flex-wrap items-center gap-2">
                        <h3 className="text-base font-semibold">{item.name}</h3>
                        <span
                          className={`state-pill ${
                            item.revoked ? "state-pill-danger" : "state-pill-live"
                          }`}
                        >
                          {t(item.revoked ? "Revoked" : "Paired")}
                        </span>
                        {item.permissions.map((perm) => (
                          <span key={perm} className="state-pill state-pill-neutral">
                            {t(perm)}
                          </span>
                        ))}
                        {item.world_grants && item.world_grants.length > 0 && (
                          <span className="state-pill state-pill-agent">
                            {t("Dynamic world grant")} ({item.world_grants.length})
                          </span>
                        )}
                      </div>
                      <p className="font-mono text-xs text-neutral-400">
                        {t("Client ID")}: {item.id}
                      </p>
                    </div>
                    <div className="flex flex-wrap gap-2">
                      <button
                        className="nerv-control action action-sm"
                        onClick={() => copy(item.id, cmd)}
                      >
                        {copiedId === item.id ? t("Copied!") : t("Copy MCP command")}
                      </button>
                      <button
                        disabled={item.revoked || busy}
                        className="nerv-control nerv-danger-quiet action action-sm"
                        onClick={async () => {
                          setBusy(true);
                          setError("");
                          try {
                            await projectRequest(
                              `agent-connections/${encodeURIComponent(item.id)}/revoke`,
                              "POST",
                              {},
                            );
                            await refresh();
                          } catch (e) {
                            setError((e as Error).message);
                          } finally {
                            setBusy(false);
                          }
                        }}
                      >
                        {t("Revoke")}
                      </button>
                    </div>
                  </div>

                  <pre className="project-code font-mono text-xs">{cmd}</pre>

                  {item.projects.length > 0 && (
                    <div className="flex flex-wrap items-center gap-2 pt-1">
                      {item.projects.map((pid) => (
                        <div key={pid} className="flex flex-wrap items-center gap-2">
                          <button
                            className="nerv-control action action-xs"
                            disabled={busy || item.revoked}
                            onClick={async () => {
                              setBusy(true);
                              setError("");
                              try {
                                const res = await projectRequest(
                                  `projects/${encodeURIComponent(pid)}/brain`,
                                  "POST",
                                  { client_id: item.id },
                                );
                                setBindings((old) => ({
                                  ...old,
                                  [`${item.id}:${pid}`]: res.brain_instance_id,
                                  [pid]: res.brain_instance_id,
                                }));
                              } catch (e) {
                                setError((e as Error).message);
                              } finally {
                                setBusy(false);
                              }
                            }}
                          >
                            {t("Allocate Brain")} ·{" "}
                            {projects.find((p) => p.id === pid)?.name || pid}
                          </button>
                          {brainIdFor(item, pid) && (
                            <code className="rounded bg-neutral-950 px-2 py-1 text-xs">
                              {brainIdFor(item, pid)}
                            </code>
                          )}
                        </div>
                      ))}
                    </div>
                  )}

                  {item.world_grants && item.world_grants.length > 0 && (
                    <div className="flex flex-wrap gap-2 text-xs text-neutral-400">
                      {item.world_grants.map((g, idx) => (
                        <span
                          key={`${g.world_instance_id}-${idx}`}
                          className="rounded-lg border border-neutral-800 bg-neutral-950/60 px-2.5 py-1 font-mono"
                        >
                          {t("World")}: {g.world_instance_id} · max {g.max_instances ?? 1}
                        </span>
                      ))}
                    </div>
                  )}
                </article>
              );
            })}
          </div>
        )}
      </section>

      <p className="muted text-xs">
        {t(
          "A connected MCP client is not proof of active supervision. Verify live observation acknowledgements inside the project Workbench.",
        )}
      </p>

      <AgentPairModal
        open={pairOpen}
        projects={projects}
        worlds={worlds}
        registry={registry}
        initialMode={pairMode}
        onClose={() => setPairOpen(false)}
        onPaired={(paired) => {
          if (paired?.brain_instance_id && paired.project_id) {
            setBindings((old) => ({
              ...old,
              [`${paired.connection.id}:${paired.project_id}`]: paired.brain_instance_id!,
              [paired.project_id!]: paired.brain_instance_id!,
            }));
          }
          refresh().catch(() => {});
        }}
      />
    </div>
  );
}
