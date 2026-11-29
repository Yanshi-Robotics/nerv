"use client";
import { useEffect, useRef, useState, type ReactNode } from "react";
import { useI18n } from "@/lib/i18n";
import LangToggle from "./LangToggle";
import { NodeTrust, TrustBadge } from "./NodeTrust";
import { StatusBadge } from "./StatusBadge";
import {
  getNerv,
  getNodeStatus,
  nervEventsUrl,
  POLL_NODES_MS,
  SIGNAL_LOG_SHOWN,
  type BodySpec,
  type MatrixCell,
  type NervOverview,
  type NodeInfo,
  type SignalEntry,
  type ToolSpec,
  type WorldSpec,
} from "@/lib/api";

const KIND_COLOR: Record<string, string> = {
  llm_call: "text-purple-400",
  body_call: "text-sky-400",
  world_call: "text-teal-400",
  tool_call: "text-emerald-400",
  gate: "text-amber-400",
  operator: "text-neutral-300",
};

function Json({ value }: { value: unknown }) {
  return (
    <pre className="mt-1 overflow-x-auto rounded-md border border-neutral-800 bg-neutral-950 p-2 text-[10px] leading-relaxed text-neutral-400">
      {JSON.stringify(value ?? {}, null, 2)}
    </pre>
  );
}

function Region({
  title,
  color,
  sub,
  children,
}: {
  title: string;
  color: string;
  sub?: string;
  children: ReactNode;
}) {
  return (
    <div className="border-l-2 pl-3" style={{ borderColor: color }}>
      <div className="mb-1.5 text-[11px] font-semibold uppercase tracking-wide" style={{ color }}>
        {title}{" "}
        {sub && (
          <span className="font-normal normal-case tracking-normal text-neutral-500">· {sub}</span>
        )}
      </div>
      <div className="space-y-1.5">{children}</div>
    </div>
  );
}

function Stat({ label, value }: { label: string; value: string | number }) {
  return (
    <div className="rounded-xl border border-neutral-800 bg-neutral-900 p-3">
      <div className="text-2xl font-semibold">{value}</div>
      <div className="text-xs text-neutral-500">{label}</div>
    </div>
  );
}

function Online({ node }: { node: NodeInfo | null }) {
  const { t } = useI18n();
  if (!node) return <span className="text-xs text-neutral-500">○ {t("not launched")}</span>;
  return (
    <span className={`text-xs ${node.online ? "text-green-400" : "text-red-400"}`}>
      ● {node.online ? t("online") : node.alive ? t("starting / unreachable") : t("exited")}
    </span>
  );
}

function StatusPeek({ nodeKey }: { nodeKey: string }) {
  const { t } = useI18n();
  const [st, setSt] = useState<Record<string, unknown> | null>(null);
  const [err, setErr] = useState("");
  return (
    <div>
      <button
        onClick={() =>
          getNodeStatus(nodeKey)
            .then((s) => {
              setSt(s);
              setErr("");
            })
            .catch((e) => setErr((e as Error).message))
        }
        className="nerv-control rounded border border-neutral-700 px-2 py-0.5 text-[11px] text-neutral-300 hover:bg-neutral-800"
      >
        {st ? t("Refresh status") : t("Peek at /status (god view, the brain cannot see this)")}
      </button>
      {err && <span className="ml-2 text-[11px] text-[var(--control-danger-text)]">{err}</span>}
      {st && <Json value={st} />}
    </div>
  );
}

function BodyCard({
  spec,
  matchingNodes,
  onChanged,
}: {
  spec: BodySpec;
  matchingNodes: NodeInfo[];
  onChanged: () => void;
}) {
  const { t } = useI18n();
  const primaryNode = matchingNodes[0] ?? null;
  return (
    <div className="rounded-xl border border-neutral-800 bg-neutral-900 p-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <span className="font-medium">
          {spec.label || spec.name}{" "}
          <span className="text-xs text-neutral-500">
            {spec.name} · {spec.family} · v{spec.version}
          </span>
        </span>
        <span className="flex items-center gap-2">
          {primaryNode?.trust && <TrustBadge trust={primaryNode.trust} />}
          <Online node={primaryNode} />
        </span>
      </div>
      <div className="mt-3 space-y-3">
        <Region title={t("Sensors")} color="#58a6ff" sub={t("what this body itself perceives")}>
          {spec.sensors.length ? (
            spec.sensors.map((s) => (
              <div key={s.name} className="text-[12px] text-neutral-300">
                <span className="font-mono">{s.name}</span>{" "}
                <span className="text-neutral-500">
                  {s.description} {s.width ? `· ${s.width}×${s.height}` : ""}
                </span>
              </div>
            ))
          ) : (
            <div className="text-xs text-neutral-500">{t("(none declared)")}</div>
          )}
        </Region>
        <Region title={t("Buses")} color="#a78bfa" sub={t("how it is driven in a sim world / on real hardware")}>
          {Object.keys(spec.buses).length ? (
            Object.entries(spec.buses).map(([k, v]) => (
              <div key={k} className="text-[12px] text-neutral-300">
                <span className="font-mono">{k}</span> → {v.kind}
                {!v.verified && k === "real" && (
                  <span className="ml-1 state-text-warn">
                    {t("(unverified — never run on hardware)")}
                  </span>
                )}
              </div>
            ))
          ) : (
            <div className="text-xs text-neutral-500">{t("(none declared)")}</div>
          )}
        </Region>
        {matchingNodes.map((node) => (
          <Region key={node.key} title={node.key} color="#f59e0b" sub={node.url}>
            {(node.robot_actions?.length || node.agent_tools?.length || 0) > 0 && (
              <div className="text-[12px] text-neutral-300">
                robot_actions:{" "}
                <span className="font-mono">
                  {(node.robot_actions?.length ? node.robot_actions : node.agent_tools)?.join(", ")}
                </span>
              </div>
            )}
            <NodeTrust node={node} onChanged={onChanged} />
            {node.online && <StatusPeek nodeKey={node.key} />}
          </Region>
        ))}
      </div>
    </div>
  );
}

function WorldCard({
  spec,
  nodes,
  matrix,
}: {
  spec: WorldSpec;
  nodes: NodeInfo[];
  matrix: MatrixCell[];
}) {
  const { t } = useI18n();
  const cells = matrix.filter((c) => c.world === spec.name);
  return (
    <div className="rounded-xl border border-neutral-800 bg-neutral-900 p-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <span className="font-medium">
          {spec.label || spec.name}{" "}
          <span className="text-xs text-neutral-500">
            {spec.name} · {spec.kind}
            {spec.engine ? ` · ${spec.engine}` : ""}
          </span>
        </span>
        <span className="text-xs text-neutral-500">
          {nodes.length} {t("instance(s) launched")}
        </span>
      </div>
      <div className="mt-3 space-y-3">
        <Region
          title={t("Bodies")}
          color="#3fb950"
          sub={t("who can stand here (the registry's compatibility matrix)")}
        >
          {cells.map((c) => (
            <div key={c.body} className="text-[12px]">
              <span className={c.ok ? "text-green-300" : "text-neutral-500 line-through"}>
                {c.body}
              </span>
              {!c.ok && <span className="ml-2 text-[11px] text-neutral-500">{c.reason}</span>}
            </div>
          ))}
          {cells.length === 0 && (
            <div className="text-xs text-neutral-500">{t("(no bodies in the registry)")}</div>
          )}
        </Region>
        {nodes.map((n) => (
          <Region key={n.key} title={n.key} color="#f59e0b" sub={n.url}>
            <div className="flex flex-wrap items-center gap-3 text-[12px]">
              <Online node={n} />
              {n.sensors && n.sensors.length > 0 && (
                <span className="text-neutral-400">
                  {t("sensors")}: <span className="font-mono">{n.sensors.join(", ")}</span>
                </span>
              )}
              {n.online && (
                <a
                  href={`${n.url}/stream`}
                  target="_blank"
                  rel="noreferrer"
                  className="text-blue-400 hover:underline"
                >
                  {t("chase camera")}
                </a>
              )}
            </div>
            {n.online && <StatusPeek nodeKey={n.key} />}
          </Region>
        ))}
      </div>
    </div>
  );
}

function ToolCard({
  spec,
  node,
  onChanged,
}: {
  spec: ToolSpec;
  node: NodeInfo | null;
  onChanged: () => void;
}) {
  const { t } = useI18n();
  return (
    <div className="rounded-xl border border-emerald-900/60 bg-neutral-900 p-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <span className="font-medium">
          {spec.label || spec.name} <span className="text-xs text-neutral-500">{spec.name}</span>
        </span>
        <span className="flex items-center gap-2">
          {node?.trust && <TrustBadge trust={node.trust} />}
          <Online node={node} />
        </span>
      </div>
      {node ? (
        <div className="mt-3 space-y-2">
          {(node.agent_tools?.length || 0) > 0 && (
            <div className="text-[12px] text-neutral-300">
              agent_tools: <span className="font-mono">{node.agent_tools?.join(", ")}</span>
            </div>
          )}
          <NodeTrust node={node} onChanged={onChanged} />
        </div>
      ) : (
        <div className="mt-2 text-xs text-neutral-500">
          {t("(launches with the next session that mounts it)")}
        </div>
      )}
    </div>
  );
}

function fmtSignal(
  e: SignalEntry,
  tt: (k: string) => string,
): { head: string; tail: string; warn: boolean } {
  if (e.kind === "llm_call") {
    return {
      head: `${e.model} · ${e.n_history} ${tt("msgs")} · ${e.n_tools} ${tt("tools")}${
        e.has_image ? ` · ${tt("with image")}` : ""
      } (${e.ms}ms)`,
      tail: e.error
        ? `✗ ${e.error}`
        : `${e.tool_calls.length ? `→ ${e.tool_calls.join(", ")}` : ""} ${
            e.reply ? `“${e.reply.slice(0, 120)}${e.reply.length > 120 ? "…" : ""}”` : ""
          }`.trim(),
      warn: !!e.error,
    };
  }
  if (e.kind === "gate") {
    return {
      head: `${e.tool} · ${e.origin} · ${e.armed ? tt("armed") : tt("disarmed")}`,
      tail: e.allowed ? `✓ ${tt("allowed")}` : `✗ ${tt("refused")}: ${tt(e.reason)}`,
      warn: !e.allowed,
    };
  }
  if (e.kind === "operator") {
    const { id: _i, t: _t, ts: _ts, session: _s, kind: _k, event, ...rest } = e;
    return { head: event, tail: JSON.stringify(rest), warn: false };
  }
  const r = e.resp ?? {};
  const ok = (r as { ok?: boolean }).ok;
  return {
    head: `${e.node} ${e.method} → ${e.summary} (${e.ms}ms)`,
    tail: `← ${JSON.stringify(r).slice(0, 160)}`,
    warn: ok === false,
  };
}

export default function NervDashboard({
  embedded = false,
  onOpenLogs,
  onNodesChanged,
}: {
  embedded?: boolean;
  onOpenLogs?: () => void;
  onNodesChanged?: () => void;
}) {
  const { t } = useI18n();
  const [data, setData] = useState<NervOverview | null>(null);
  const [events, setEvents] = useState<SignalEntry[]>([]);
  const termRef = useRef<HTMLDivElement>(null);
  const [tick, setTick] = useState(0);

  const liveSignals =
    typeof window === "undefined" ||
    new URLSearchParams(window.location.search).get("live") !== "0";

  useEffect(() => {
    const load = () => getNerv().then(setData).catch(() => {});
    load();
    const id = setInterval(load, POLL_NODES_MS);
    if (!liveSignals) return () => clearInterval(id);
    const es = new EventSource(nervEventsUrl(0));
    es.onmessage = (e) =>
      setEvents((prev) => [...prev.slice(-SIGNAL_LOG_SHOWN), JSON.parse(e.data) as SignalEntry]);
    return () => {
      clearInterval(id);
      es.close();
    };
  }, [liveSignals, tick]);

  useEffect(() => {
    termRef.current?.scrollTo(0, termRef.current.scrollHeight);
  }, [events]);

  const nodes = data?.nodes ?? [];
  const reg = data?.registry;
  const onChanged = () => {
    setTick((x) => x + 1);
    onNodesChanged?.();
  };

  // Match Brain Core keys (`body:<robot_instance_id>` with meta.robot_profile AND legacy `body:<profile>`).
  const bodyNodesFor = (bodyName: string) =>
    nodes.filter(
      (n) =>
        n.kind === "body" &&
        (n.key === `body:${bodyName}` || n.meta?.robot_profile === bodyName),
    );

  // Match both legacy `world:<scene>/<body>` and Brain Core `shared_world:<wid>` / `world:<wid>/<rid>` nodes.
  const worldNodesFor = (worldName: string) =>
    nodes.filter(
      (n) =>
        n.kind === "world" &&
        (n.key.startsWith(`world:${worldName}/`) || n.meta?.world === worldName),
    );

  return (
    <main
      className={`${
        embedded ? "h-full min-w-0 overflow-y-auto" : "min-h-screen"
      } bg-neutral-950 p-6 text-neutral-200`}
    >
      <div className="mx-auto max-w-6xl space-y-6">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h1 className="text-xl font-semibold">
            {t("NERV Diagnostics · Nodes, Trust & Signals")}
          </h1>
          {!embedded && (
            <div className="flex items-center gap-3 text-sm">
              <LangToggle />
              <a href="/session-logs" className="text-blue-400 hover:underline">
                {t("Session Logs (activity trace)")}
              </a>
              <a href="/" className="text-blue-400 hover:underline">
                {t("← Back to the app")}
              </a>
            </div>
          )}
        </div>

        <p className="text-sm leading-relaxed text-neutral-400">
          {t(
            "Inspect registered robot profiles, live Brain Core nodes, SHA-256 trust state, and real-time platform signals.",
          )}{" "}
          {embedded && onOpenLogs ? (
            <button onClick={onOpenLogs} className="nerv-control text-blue-400 hover:underline">
              {t("Session Logs")}
            </button>
          ) : (
            <a href="/session-logs" className="text-blue-400 hover:underline">
              {t("Session Logs")}
            </a>
          )}
        </p>

        {data && reg && (
          <div className="grid grid-cols-2 gap-3 sm:grid-cols-5">
            <Stat label={t("Bodies")} value={reg.bodies.length} />
            <Stat label={t("Worlds")} value={reg.worlds.length} />
            <Stat label={t("Tools")} value={reg.agent_tools.length} />
            <Stat
              label={t("nodes up")}
              value={`${nodes.filter((n) => n.online).length} / ${nodes.length}`}
            />
            <Stat label={t("Sessions")} value={data.sessions.length} />
          </div>
        )}

        <section>
          <h2 className="mb-2 text-sm font-medium text-neutral-400">
            {t("Bodies")}{" "}
            <span className="text-xs font-normal text-neutral-500">
              {t("· registered robots, active nodes, and SHA-256 trust approval")}
            </span>
          </h2>
          <div className="space-y-3">
            {reg?.bodies.map((b) => (
              <BodyCard
                key={b.name}
                spec={b}
                matchingNodes={bodyNodesFor(b.name)}
                onChanged={onChanged}
              />
            ))}
            {reg && reg.bodies.length === 0 && (
              <div className="rounded-xl border border-neutral-800 bg-neutral-900 p-4 text-xs text-neutral-500">
                {t("(no bodies in the registry)")}
              </div>
            )}
          </div>
        </section>

        <section>
          <h2 className="mb-2 text-sm font-medium text-neutral-400">
            {t("Worlds")}{" "}
            <span className="text-xs font-normal text-neutral-500">
              {t("· physics & hardware maps and running instances")}
            </span>
          </h2>
          <div className="space-y-3">
            {reg?.worlds.map((w) => (
              <WorldCard
                key={w.name}
                spec={w}
                matrix={reg.matrix}
                nodes={worldNodesFor(w.name)}
              />
            ))}
            {reg && reg.worlds.length === 0 && (
              <div className="rounded-xl border border-neutral-800 bg-neutral-900 p-4 text-xs text-neutral-500">
                {t("(no worlds in the registry)")}
              </div>
            )}
          </div>
        </section>

        {reg && reg.agent_tools.length > 0 && (
          <section>
            <h2 className="mb-2 text-sm font-medium text-neutral-400">{t("Tools")}</h2>
            <div className="space-y-3">
              {reg.agent_tools.map((x) => (
                <ToolCard
                  key={x.name}
                  spec={x}
                  node={nodes.find((n) => n.key === `tool:${x.name}`) ?? null}
                  onChanged={onChanged}
                />
              ))}
            </div>
          </section>
        )}

        <section>
          <h2 className="mb-2 text-sm font-medium text-neutral-400">{t("Live signals")}</h2>
          <div
            ref={termRef}
            className="h-72 overflow-y-auto rounded-xl border border-neutral-800 bg-neutral-950 p-3 font-mono text-xs leading-relaxed"
          >
            {events.length === 0 && (
              <div className="text-neutral-500">{t("(no signals yet)")}</div>
            )}
            {events.map((e) => {
              const f = fmtSignal(e, t);
              return (
                <div key={e.id} className="mb-1">
                  <div>
                    <span className="text-neutral-500">[{e.ts}]</span>{" "}
                    <span className={KIND_COLOR[e.kind] ?? "text-neutral-300"}>{e.kind}</span>{" "}
                    <span className="text-neutral-200">{f.head}</span>
                    {e.session && (
                      <span className="text-neutral-500"> ·{e.session.slice(0, 12)}</span>
                    )}
                  </div>
                  {f.tail && (
                    <div className={`pl-12 ${f.warn ? "state-text-warn" : "text-neutral-400"}`}>
                      {f.tail}
                    </div>
                  )}
                </div>
              );
            })}
          </div>
        </section>

        <section>
          <h2 className="mb-2 text-sm font-medium text-neutral-400">{t("Sessions")}</h2>
          <div className="space-y-1.5">
            {data?.sessions.length === 0 && (
              <div className="text-xs text-neutral-500">{t("(no sessions yet)")}</div>
            )}
            {data?.sessions.map((s) => (
              <div
                key={s.id}
                className="flex items-center justify-between gap-2 rounded-lg border border-neutral-800 bg-neutral-900 px-3 py-2 text-xs"
              >
                <span className="truncate">
                  {s.title}{" "}
                  <span className="text-neutral-500">
                    {s.world ? `${s.world} / ${s.body}` : s.body || t("Standby")}
                  </span>
                </span>
                <span className="flex items-center gap-2">
                  {s.armed && <span className="state-pill state-pill-danger">{t("ARMED")}</span>}
                  <StatusBadge status={s.status} />
                </span>
              </div>
            ))}
          </div>
        </section>
      </div>
    </main>
  );
}
