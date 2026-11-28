"use client";
import { useEffect, useRef, useState } from "react";
import type { BodyPreview } from "@/lib/api";
import { useI18n } from "@/lib/i18n";
import NavigationIcon from "./NavigationIcon";

type Axis = "x" | "y" | "z";
type PoseValue = number | { axis?: Axis; deg: number };
type IdleRigEntry = {
  node: string;
  axis?: Axis;
  mode: "spin" | "wave";
  speed: number;
  ampDeg?: number;
  phase?: number;
};

type ViewConfig = {
  up?: [number, number, number];
  restPoseDegrees?: Record<string, PoseValue>;
  cameraDirection?: [number, number, number];
  hideNodes?: string[];
  idleRig?: IdleRigEntry[];
  stage?: {
    fillIntensity?: number;
    keyIntensity?: number;
    keyPosition?: [number, number, number];
    keyAngle?: number;
    keyPenumbra?: number;
    shadowResolution?: number;
    shadowNormalBias?: number;
    rimIntensity?: number;
    rimPosition?: [number, number, number];
    radiusRatio?: number;
    height?: number;
    segments?: number;
    roughness?: number;
    metalness?: number;
    lightColor?: string;
    darkColor?: string;
    targetHeightRatio?: number;
    cameraDistance?: number;
    minDistance?: number;
    maxDistance?: number;
  };
};

// Built-in idle rig fallback for untouched so101/view.json when preview.idle === "arm"
const FALLBACK_IDLE_RIGS: Record<string, IdleRigEntry[]> = {
  arm: [
    { node: "shoulder_pan", axis: "z", mode: "wave", ampDeg: 8, speed: 0.55, phase: 0 },
    { node: "shoulder_lift", axis: "z", mode: "wave", ampDeg: 4, speed: 0.85, phase: 0.4 },
    { node: "elbow_flex", axis: "z", mode: "wave", ampDeg: 5, speed: 0.85, phase: 1.1 },
    { node: "wrist_flex", axis: "z", mode: "wave", ampDeg: 4, speed: 0.9, phase: 1.8 },
    { node: "gripper", axis: "z", mode: "wave", ampDeg: 9, speed: 1.25, phase: 0.6 },
  ],
};

function prefersReducedMotion(): boolean {
  if (typeof window === "undefined" || !window.matchMedia) return false;
  return window.matchMedia("(prefers-reduced-motion: reduce)").matches;
}

export default function RobotShowroomStage({
  robotName,
  label,
  preview,
}: {
  robotName: string;
  label: string;
  preview?: BodyPreview | null;
}) {
  const { t } = useI18n();
  const mountRef = useRef<HTMLDivElement>(null);
  const resetRef = useRef<() => void>(() => {});
  const playingRef = useRef<boolean>(!prefersReducedMotion());

  const [playing, setPlaying] = useState<boolean>(() => !prefersReducedMotion());
  const [loaded, setLoaded] = useState(false);
  const [progress, setProgress] = useState(0);
  const [stageKey, setStageKey] = useState("Initializing 3D viewer…");
  const [fallbackPoster, setFallbackPoster] = useState(false);

  const modelUrl = preview?.model || "";
  const viewUrl = preview?.view || "";
  const posterUrl = preview?.poster || "";

  useEffect(() => {
    playingRef.current = playing;
  }, [playing]);

  useEffect(() => {
    setLoaded(false);
    setProgress(modelUrl ? 8 : 0);
    setStageKey("Initializing 3D viewer…");
    setFallbackPoster(!modelUrl);
    if (!modelUrl || !mountRef.current) return;

    let disposed = false;
    let rafId = 0;
    let cleaned = false;
    let cleanupImpl = () => {};
    const runCleanup = () => {
      if (cleaned) return;
      cleaned = true;
      cleanupImpl();
    };
    const viewAbort = new AbortController();

    (async () => {
      const THREE = await import("three");
      const { GLTFLoader } = await import("three/addons/loaders/GLTFLoader.js");
      const { DRACOLoader } = await import("three/addons/loaders/DRACOLoader.js");
      const { OrbitControls } = await import("three/addons/controls/OrbitControls.js");

      if (disposed || !mountRef.current) return;
      setProgress(16);

      let view: ViewConfig = {};
      if (viewUrl) {
        try {
          const r = await fetch(viewUrl, { signal: viewAbort.signal });
          if (r.ok) view = (await r.json()) as ViewConfig;
        } catch {
          /* fall back to sensible defaults */
        }
      }
      if (disposed || !mountRef.current) return;
      setProgress(22);
      setStageKey("Loading 3D mesh…");

      const element = mountRef.current;
      element.replaceChildren();
      const renderer = new THREE.WebGLRenderer({ alpha: true, antialias: true });
      renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
      renderer.toneMapping = THREE.ACESFilmicToneMapping;
      renderer.toneMappingExposure = 1.15;
      renderer.shadowMap.enabled = true;
      renderer.shadowMap.type = THREE.PCFShadowMap;
      element.appendChild(renderer.domElement);

      const scene = new THREE.Scene();
      const up = view.up || [0, 0, 1];
      const camera = new THREE.PerspectiveCamera(35, 1, 0.01, 100);
      camera.up.fromArray(up);

      const controls = new OrbitControls(camera, renderer.domElement);
      controls.enablePan = false;
      controls.enableDamping = true;
      controls.dampingFactor = 0.08;
      let userDragging = false;
      controls.addEventListener("start", () => {
        userDragging = true;
      });
      controls.addEventListener("end", () => {
        userDragging = false;
      });

      const stage = {
        fillIntensity: 1.25,
        keyIntensity: 26,
        keyPosition: [1.2, -1.6, 2.5] as [number, number, number],
        keyAngle: 0.58,
        keyPenumbra: 0.78,
        shadowResolution: 1024,
        shadowNormalBias: 0.002,
        rimIntensity: 1.45,
        rimPosition: [-2.0, 1.2, 2.0] as [number, number, number],
        radiusRatio: 0.55,
        height: 0.036,
        segments: 96,
        roughness: 0.55,
        metalness: 0.28,
        lightColor: "#9baeb4",
        darkColor: "#2d3d45",
        targetHeightRatio: 0.44,
        cameraDistance: 1.32,
        minDistance: 0.75,
        maxDistance: 3.2,
        ...(view.stage || {}),
      };

      scene.add(new THREE.HemisphereLight(0xf6fbff, 0x3b4a52, stage.fillIntensity));
      const keyLight = new THREE.SpotLight(0xfff8ef, stage.keyIntensity);
      keyLight.position.fromArray(stage.keyPosition);
      keyLight.angle = stage.keyAngle;
      keyLight.penumbra = stage.keyPenumbra;
      keyLight.castShadow = true;
      keyLight.shadow.mapSize.set(stage.shadowResolution, stage.shadowResolution);
      keyLight.shadow.normalBias = stage.shadowNormalBias;
      scene.add(keyLight, keyLight.target);

      const rimLight = new THREE.DirectionalLight(0xc2e2f4, stage.rimIntensity);
      rimLight.position.fromArray(stage.rimPosition);
      scene.add(rimLight);

      const frontFill = new THREE.DirectionalLight(0xeef6ff, 0.55);
      frontFill.position.set(1.5, -2.0, 0.8);
      scene.add(frontFill);

      const draco = new DRACOLoader().setDecoderPath("/robots/draco/");
      const disposeTree = (root: import("three").Object3D) => {
        root.traverse((node) => {
          if (node instanceof THREE.Mesh) {
            node.geometry.dispose();
            const mats = Array.isArray(node.material) ? node.material : [node.material];
            mats.forEach((m) => m?.dispose());
          }
        });
      };

      const resize = new ResizeObserver(() => {
        const { width, height } = element.getBoundingClientRect();
        if (width < 2 || height < 2) return;
        renderer.setSize(width, height);
        camera.aspect = width / Math.max(height, 1);
        camera.updateProjectionMatrix();
        renderer.render(scene, camera);
      });
      resize.observe(element);

      cleanupImpl = () => {
        if (rafId) cancelAnimationFrame(rafId);
        resize.disconnect();
        controls.dispose();
        draco.dispose();
        keyLight.dispose();
        disposeTree(scene);
        renderer.dispose();
        renderer.domElement.remove();
      };

      const loader = new GLTFLoader().setDRACOLoader(draco);
      const gltf = await new Promise<import("three/addons/loaders/GLTFLoader.js").GLTF>(
        (resolve, reject) => {
          let fallbackPct = 24;
          loader.load(
            modelUrl,
            resolve,
            (xhr) => {
              if (disposed) return;
              if (xhr.lengthComputable && xhr.total > 0) {
                const ratio = Math.min(1, Math.max(0, xhr.loaded / xhr.total));
                setProgress(Math.round(22 + ratio * 64));
              } else {
                fallbackPct = Math.min(82, fallbackPct + 7);
                setProgress(fallbackPct);
              }
            },
            reject,
          );
        },
      );
      if (disposed) {
        disposeTree(gltf.scene);
        return;
      }
      setProgress(92);
      setStageKey("Preparing turntable…");

      // Hide excluded gallery nodes (e.g. SO-101 leader arm).
      const hideNodes = view.hideNodes || [];
      if (hideNodes.length) {
        const excluded: import("three").Object3D[] = [];
        gltf.scene.traverse((node) => {
          if (hideNodes.includes(node.name)) excluded.push(node);
        });
        excluded.forEach((node) => {
          node.removeFromParent();
          disposeTree(node);
        });
      }

      // Record rest pose radians per joint so idle animations oscillate cleanly around rest pose.
      const basePose = new Map<string, { axis: Axis; rad: number }>();
      for (const [joint, spec] of Object.entries(view.restPoseDegrees || {})) {
        const pivot = gltf.scene.getObjectByName(joint);
        if (!pivot) continue;
        const axis: Axis = typeof spec === "number" ? "z" : spec.axis || "z";
        const deg = typeof spec === "number" ? spec : Number(spec.deg || 0);
        const rad = THREE.MathUtils.degToRad(deg);
        pivot.rotation[axis] = rad;
        basePose.set(joint, { axis, rad });
      }

      // Normalize robot scale to unit bounding diagonal and rest bottom flush on Z=0.
      const turntable = new THREE.Group();
      turntable.add(gltf.scene);
      scene.add(turntable);

      gltf.scene.updateMatrixWorld(true);
      const box = new THREE.Box3().setFromObject(gltf.scene);
      const srcCenter = box.getCenter(new THREE.Vector3());
      const srcSize = box.getSize(new THREE.Vector3());
      const scale = 1 / Math.max(srcSize.length(), 0.001);
      gltf.scene.scale.multiplyScalar(scale);
      gltf.scene.position.set(
        -srcCenter.x * scale,
        -srcCenter.y * scale,
        -box.min.z * scale,
      );
      gltf.scene.traverse((node) => {
        if (node instanceof THREE.Mesh) {
          node.castShadow = true;
          node.receiveShadow = true;
        }
      });

      // Metallic circular turntable pedestal + subtle rim ring
      const radius = Math.max(
        0.28,
        Math.hypot(srcSize.x, srcSize.y) * scale * stage.radiusRatio,
      );
      const pedestalMat = new THREE.MeshStandardMaterial({
        roughness: stage.roughness,
        metalness: stage.metalness,
      });
      const pedestal = new THREE.Mesh(
        new THREE.CylinderGeometry(radius, radius * 1.04, stage.height, stage.segments),
        pedestalMat,
      );
      pedestal.rotation.x = Math.PI / 2;
      pedestal.position.z = -stage.height / 2;
      pedestal.castShadow = true;
      pedestal.receiveShadow = true;
      turntable.add(pedestal);

      const ringMat = new THREE.MeshStandardMaterial({
        color: 0x6ea0b0,
        roughness: 0.35,
        metalness: 0.7,
      });
      const ring = new THREE.Mesh(
        new THREE.TorusGeometry(radius * 0.99, 0.0035, 16, 96),
        ringMat,
      );
      ring.position.z = 0.001;
      turntable.add(ring);

      const center = new THREE.Vector3(0, 0, srcSize.z * scale * stage.targetHeightRatio);
      keyLight.target.position.copy(center);

      const applyTheme = () => {
        const isLight = document.documentElement.dataset.theme === "light";
        pedestalMat.color.set(isLight ? stage.lightColor : stage.darkColor);
        ringMat.color.set(isLight ? "#596D75" : "#7fa4b0");
      };
      const themeObserver = new MutationObserver(applyTheme);
      themeObserver.observe(document.documentElement, {
        attributes: true,
        attributeFilter: ["data-theme"],
      });
      applyTheme();

      const camDir = new THREE.Vector3(
        ...(view.cameraDirection || [1.05, -1.0, 0.58]),
      ).normalize();
      controls.minDistance = stage.minDistance;
      controls.maxDistance = stage.maxDistance;
      controls.maxPolarAngle = Math.PI * 0.49;

      const resetView = () => {
        turntable.rotation.z = 0;
        camera.position.copy(center).addScaledVector(camDir, stage.cameraDistance);
        controls.target.copy(center);
        controls.update();
      };
      resetRef.current = resetView;
      resetView();

      // Bind articulated idle animation nodes
      const idleEntries: IdleRigEntry[] =
        view.idleRig && view.idleRig.length > 0
          ? view.idleRig
          : preview?.idle && FALLBACK_IDLE_RIGS[preview.idle]
            ? FALLBACK_IDLE_RIGS[preview.idle]
            : [];
      const animatedNodes = idleEntries
        .map((entry) => {
          const obj = gltf.scene.getObjectByName(entry.node);
          if (!obj) return null;
          const axis: Axis = entry.axis || basePose.get(entry.node)?.axis || "z";
          const restRad = basePose.get(entry.node)?.rad ?? obj.rotation[axis];
          return { obj, axis, restRad, entry };
        })
        .filter((x): x is NonNullable<typeof x> => x !== null);

      const rect = element.getBoundingClientRect();
      if (rect.width > 1 && rect.height > 1) {
        renderer.setSize(rect.width, rect.height);
        camera.aspect = rect.width / Math.max(rect.height, 1);
        camera.updateProjectionMatrix();
      }
      // Render the first WebGL frame synchronously BEFORE revealing the canvas so zero blank/poster flash can occur.
      controls.update();
      renderer.render(scene, camera);

      let prevTime = performance.now();
      let animClock = 0;
      const animate = (now: number) => {
        if (disposed || document.hidden) {
          rafId = 0;
          return;
        }
        rafId = requestAnimationFrame(animate);
        const dt = Math.min((now - prevTime) / 1000, 0.1);
        prevTime = now;

        if (playingRef.current) {
          animClock += dt;
          if (!userDragging) {
            turntable.rotation.z += dt * 0.18;
          }
          for (const item of animatedNodes) {
            const { obj, axis, restRad, entry } = item;
            if (entry.mode === "spin") {
              obj.rotation[axis] = restRad + animClock * entry.speed;
            } else {
              const ampRad = THREE.MathUtils.degToRad(entry.ampDeg ?? 4);
              obj.rotation[axis] =
                restRad + Math.sin(animClock * entry.speed + (entry.phase ?? 0)) * ampRad;
            }
          }
        }
        controls.update();
        renderer.render(scene, camera);
      };

      const onVisibilityChange = () => {
        if (disposed) return;
        if (document.hidden) {
          if (rafId) {
            cancelAnimationFrame(rafId);
            rafId = 0;
          }
        } else if (!rafId) {
          prevTime = performance.now();
          rafId = requestAnimationFrame(animate);
        }
      };
      document.addEventListener("visibilitychange", onVisibilityChange);

      const prevCleanup = cleanupImpl;
      cleanupImpl = () => {
        document.removeEventListener("visibilitychange", onVisibilityChange);
        themeObserver.disconnect();
        resetRef.current = () => {};
        prevCleanup();
      };

      if (!disposed) {
        setProgress(100);
        setLoaded(true);
      }

      if (!document.hidden) {
        rafId = requestAnimationFrame(animate);
      }
    })().catch((err) => {
      console.warn("3D showroom preview unavailable for", robotName, err);
      runCleanup();
      if (!disposed) {
        setFallbackPoster(true);
        setLoaded(true);
      }
    });

    return () => {
      disposed = true;
      viewAbort.abort();
      runCleanup();
    };
  }, [robotName, modelUrl, viewUrl, preview?.idle]);

  return (
    <div className="showroom-stage-frame">
      <div className="showroom-stage-canvas">
        {/* Clean determinate progress bar during normal GLB load — never flash a mismatched 2D poster */}
        {!fallbackPoster && !loaded && (
          <div className="showroom-loading-overlay" role="status" aria-live="polite">
            <div className="showroom-loading-card">
              <div className="flex items-center justify-between gap-3 text-xs">
                <span className="font-medium text-neutral-200">{t(stageKey)}</span>
                <span className="font-mono text-neutral-400 tabular-nums">{progress}%</span>
              </div>
              <div
                className="showroom-progress-track"
                role="progressbar"
                aria-valuemin={0}
                aria-valuemax={100}
                aria-valuenow={progress}
                aria-label={t(stageKey)}
              >
                <div className="showroom-progress-fill" style={{ width: `${progress}%` }} />
              </div>
            </div>
          </div>
        )}

        {/* Fallback poster strictly when no GLB exists or WebGL initialization fails */}
        {fallbackPoster && (
          <div className="showroom-poster-overlay">
            {posterUrl ? (
              <img src={posterUrl} alt={label} className="showroom-poster-img" />
            ) : (
              <div className="showroom-poster-empty">
                <NavigationIcon name="robot" className="h-12 w-12 opacity-60" />
                <p className="muted text-sm">{t("3D preview coming soon for this robot.")}</p>
              </div>
            )}
          </div>
        )}

        <div
          ref={mountRef}
          className="h-full w-full showroom-webgl-mount"
          style={
            fallbackPoster
              ? { display: "none" }
              : { opacity: loaded ? 1 : 0 }
          }
        />
      </div>

      {!fallbackPoster && (
        <div className="showroom-stage-toolbar">
          <span className="text-xs text-neutral-400">
            {t("Drag to rotate 360° · Scroll to zoom")}
          </span>
          <div className="flex items-center gap-2">
            <button
              type="button"
              className="nerv-control action action-sm"
              onClick={() => setPlaying((p) => !p)}
            >
              <NavigationIcon name={playing ? "pause" : "play"} className="h-3.5 w-3.5" />
              {playing ? t("Pause animation") : t("Play animation")}
            </button>
            <button
              type="button"
              className="nerv-control action action-sm"
              onClick={() => resetRef.current()}
            >
              <NavigationIcon name="refresh" className="h-3.5 w-3.5" />
              {t("Reset view")}
            </button>
          </div>
        </div>
      )}
    </div>
  );
}
