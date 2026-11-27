import type { BodySpec, Registry } from "./api";

const tt = (key: string) => key;

const SHORT_NAMES: Record<string, { en: string; zh: string }> = {
  "arm-lerobot-so101": { en: "SO-101", zh: "SO-101 机械臂" },
  "drone-kite1": { en: "Kite-1", zh: "Kite-1 无人机" },
  "humanoid-unitree-g1": { en: "Unitree G1", zh: "Unitree G1 人形" },
  "mobile-lekiwi": { en: "LeKiwi Base", zh: "LeKiwi 底盘" },
  "mobile-manipulator-lekiwi": { en: "LeKiwi Arm", zh: "LeKiwi 移动臂" },
  "quadruped-unitree-go2": { en: "Unitree Go2", zh: "Unitree Go2 四足" },
};

const FAMILY_LABELS: Record<string, string> = {
  arm: tt("Desktop manipulator"),
  aerial_quadrotor: tt("Indoor quadrotor"),
  humanoid: tt("Bipedal humanoid"),
  mobile_base: tt("Mobile base"),
  mobile_manipulator: tt("Mobile manipulator"),
  quadruped: tt("Quadruped"),
};

export function robotShortName(body: Pick<BodySpec, "name" | "label">, lang = "en"): string {
  const known = SHORT_NAMES[body.name];
  if (known) return lang === "zh" ? known.zh : known.en;
  return (body.label || body.name).split(/[（(]/)[0].trim();
}

export function worldShortName(
  world: { name: string; label?: string; label_zh?: string },
  lang = "en",
): string {
  const raw = (lang === "zh" && world.label_zh ? world.label_zh : world.label) || world.name;
  return raw.split(/[（(]/)[0].trim();
}

export function robotFamilyLabelKey(family: string): string {
  return FAMILY_LABELS[family] || family;
}

export function managedPolicyIdForBody(body: Pick<BodySpec, "managed_policy_id" | "skills" | "policy_error">): string {
  if (body.managed_policy_id) return body.managed_policy_id;
  for (const skill of Object.values(body.skills || {})) {
    if (skill?.policy?.startsWith("managed:")) {
      return skill.policy.slice("managed:".length);
    }
  }
  const match = body.policy_error?.match(/policy\s+([a-z0-9_-]+)/i);
  return match ? match[1] : "";
}

export type BodyPolicyState =
  | { kind: "validation_gated"; policyId: string }
  | { kind: "official_installable"; policyId: string }
  | { kind: "custom_import_needed"; policyId: string }
  | { kind: "ready"; policyId: string }
  | { kind: "none"; policyId: "" };

export function bodyPolicyState(
  body: Pick<BodySpec, "actuators" | "managed_policy_id" | "skills" | "policy_error">,
  registry: Pick<Registry, "official_policies"> | null | undefined,
): BodyPolicyState {
  const policyId = managedPolicyIdForBody(body);
  if (String(body.actuators?.deployment_status || "") === "needs_validation") {
    return { kind: "validation_gated", policyId };
  }
  if (!body.policy_error) {
    return policyId ? { kind: "ready", policyId } : { kind: "none", policyId: "" };
  }
  const official = new Set(registry?.official_policies || []);
  if (policyId && official.has(policyId)) {
    return { kind: "official_installable", policyId };
  }
  return { kind: "custom_import_needed", policyId };
}

export function busSummaryLabel(body: Pick<BodySpec, "buses">): string {
  const parts: string[] = [];
  const real = body.buses?.real;
  const sim = body.buses?.sim;
  if (real?.enabled) {
    if (real.provider?.startsWith("lerobot") || real.kind === "lerobot") parts.push("LeRobot");
    else if (real.provider === "ros2" || real.kind === "ros2") parts.push("ROS 2");
    else if (real.kind) parts.push(real.kind.toUpperCase());
  }
  if (sim?.enabled) {
    if (sim.provider === "ros2" || sim.kind === "ros2") {
      if (!parts.includes("ROS 2")) parts.push("ROS 2");
      parts.push("MuJoCo");
    } else {
      parts.push("MuJoCo");
    }
  }
  return parts.join(" · ") || "—";
}
