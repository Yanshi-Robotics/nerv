import type { ReactNode } from "react";

export type NavigationIconName =
  | "home"
  | "new"
  | "robot"
  | "sessions"
  | "settings"
  | "panel"
  | "close"
  | "console"
  | "world"
  | "orchestrator"
  | "control"
  | "check"
  | "agents"
  | "library"
  | "play"
  | "pause"
  | "plus"
  | "trash"
  | "refresh"
  | "spark"
  | "globe"
  | "sun"
  | "moon"
  | "monitor"
  | "map"
  | "target";

export default function NavigationIcon({
  name,
  expanded = false,
  className = "navigation-icon",
}: {
  name: NavigationIconName;
  expanded?: boolean;
  className?: string;
}) {
  const shapes: Record<NavigationIconName, ReactNode> = {
    home: (
      <>
        <path d="M3 10.5 12 3l9 7.5" />
        <path d="M5 9.5V20a1 1 0 0 0 1 1h12a1 1 0 0 0 1-1V9.5" />
        <path d="M9 21v-6h6v6" />
      </>
    ),
    new: (
      <>
        <path d="M12 4H6a2 2 0 0 0-2 2v12a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-6" />
        <path d="m16 3 5 5-9 9-5 1 1-5Z M14 5l5 5" />
      </>
    ),
    robot: (
      <>
        <rect x="4" y="7" width="16" height="13" rx="3" />
        <path d="M12 3v4 M2 12v4 M22 12v4 M8 12v2 M16 12v2 M9 17h6" />
      </>
    ),
    sessions: (
      <path d="M20 15a3 3 0 0 1-3 3H9l-5 3V7a3 3 0 0 1 3-3h10a3 3 0 0 1 3 3Z" />
    ),
    settings: (
      <>
        <path d="m9 3-1 3-3 1-2 3 2 2-1 3 2 3 3-1 2 3h3l1-3 3-1 2-3-2-2 1-3-2-3-3 1-2-3Z" />
        <circle cx="11.5" cy="11.5" r="3" />
      </>
    ),
    panel: (
      <>
        <rect x="3" y="4" width="18" height="16" rx="3" />
        <path d="M9 4v16" />
        {expanded && <path d="M5 7h2v10H5Z" fill="currentColor" stroke="none" />}
      </>
    ),
    console: (
      <>
        <rect x="3" y="3" width="7" height="7" rx="1.5" />
        <rect x="14" y="3" width="7" height="7" rx="1.5" />
        <rect x="3" y="14" width="7" height="7" rx="1.5" />
        <rect x="14" y="14" width="7" height="7" rx="1.5" />
      </>
    ),
    world: (
      <>
        <circle cx="12" cy="12" r="9" />
        <ellipse cx="12" cy="12" rx="4" ry="9" />
        <path d="M3 12h18" />
      </>
    ),
    orchestrator: (
      <>
        <rect x="8.5" y="3" width="7" height="5" rx="1.5" />
        <rect x="2.5" y="16" width="5" height="5" rx="1.5" />
        <rect x="9.5" y="16" width="5" height="5" rx="1.5" />
        <rect x="16.5" y="16" width="5" height="5" rx="1.5" />
        <path d="M12 8v8 M12 12H5v4 M12 12h7v4" />
      </>
    ),
    control: (
      <>
        <path d="M4 7h16 M4 17h16" />
        <circle cx="9" cy="7" r="3" />
        <circle cx="15" cy="17" r="3" />
      </>
    ),
    check: (
      <>
        <circle cx="12" cy="12" r="9" />
        <path d="m8 12 3 3 5-6" />
      </>
    ),
    agents: (
      <>
        <circle cx="12" cy="6" r="3" />
        <circle cx="5" cy="18" r="3" />
        <circle cx="19" cy="18" r="3" />
        <path d="M10.5 8.6 6.5 15.4 M13.5 8.6 17.5 15.4 M8 18h8" />
      </>
    ),
    library: (
      <>
        <path d="M4 5.5A2.5 2.5 0 0 1 6.5 3H20v16H6.5A2.5 2.5 0 0 0 4 21.5Z" />
        <path d="M4 5.5V21" />
        <path d="M9 8h6 M9 12h6" />
      </>
    ),
    play: <polygon points="7 5 19 12 7 19 7 5" fill="currentColor" stroke="none" />,
    pause: (
      <>
        <rect x="6" y="5" width="4" height="14" rx="1" fill="currentColor" stroke="none" />
        <rect x="14" y="5" width="4" height="14" rx="1" fill="currentColor" stroke="none" />
      </>
    ),
    plus: <path d="M12 5v14 M5 12h14" />,
    trash: (
      <>
        <path d="M4 7h16" />
        <path d="M9 7V4h6v3" />
        <path d="M6 7l1 13h10l1-13" />
      </>
    ),
    refresh: (
      <>
        <path d="M21 12a9 9 0 1 1-2.64-6.36" />
        <path d="M21 4v5h-5" />
      </>
    ),
    spark: (
      <path d="M12 2 14.4 9.6 22 12l-7.6 2.4L12 22l-2.4-7.6L2 12l7.6-2.4Z" />
    ),
    globe: (
      <>
        <circle cx="12" cy="12" r="9" />
        <ellipse cx="12" cy="12" rx="3.8" ry="9" />
        <path d="M3.5 9h17 M3.5 15h17" />
      </>
    ),
    sun: (
      <>
        <circle cx="12" cy="12" r="4" />
        <path d="M12 2.5v2.2 M12 19.3v2.2 M4.9 4.9l1.6 1.6 M17.5 17.5l1.6 1.6 M2.5 12h2.2 M19.3 12h2.2 M4.9 19.1l1.6-1.6 M17.5 6.5l1.6-1.6" />
      </>
    ),
    moon: (
      <path d="M20.2 14.8A8.5 8.5 0 1 1 9.2 3.8a6.8 6.8 0 0 0 11 11Z" />
    ),
    monitor: (
      <>
        <rect x="3" y="4" width="18" height="12" rx="2" />
        <path d="M8 20h8 M12 16v4" />
      </>
    ),
    map: (
      <>
        <polygon points="3 6 9 3.5 15 6 21 3.5 21 18 15 20.5 9 18 3 20.5 3 6" />
        <path d="M9 3.5V18 M15 6v14.5" />
      </>
    ),
    target: (
      <>
        <circle cx="12" cy="12" r="7" />
        <circle cx="12" cy="12" r="2.2" />
        <path d="M12 2.5v3 M12 18.5v3 M2.5 12h3 M18.5 12h3" />
      </>
    ),
    close: <path d="m6 6 12 12 M18 6 6 18" />,
  };
  return (
    <svg
      className={className}
      width="20"
      height="20"
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.8"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
    >
      {shapes[name]}
    </svg>
  );
}
