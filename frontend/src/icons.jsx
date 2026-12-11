// Line icons for the shell (spec 32 §3). Hand-drawn inline SVG on a 24-unit
// grid with a 2px round stroke — the Lucide visual language without the
// dependency (a new frontend package needs owner sign-off, CLAUDE.md §3).
// If `lucide-react` is ever approved, this file is the only one to change.
//
// Each entry is a list of SVG child elements as [tag, attrs]. Unknown names
// fall back to the legacy square glyph in primitives.jsx, so an icon added in
// a page before it is drawn here degrades instead of disappearing.

export const ICONS = {
  // Overview: a gauge.
  overview: [["path", { d: "M12 14l4-4" }], ["path", { d: "M3.3 19a9 9 0 1 1 17.4 0" }]],
  alert: [["path", { d: "M10.3 3.9L1.8 18a2 2 0 0 0 1.7 3h17a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0z" }],
          ["path", { d: "M12 9v4" }], ["path", { d: "M12 17h.01" }]],
  map: [["path", { d: "M9 3L3 6v15l6-3 6 3 6-3V3l-6 3-6-3z" }], ["path", { d: "M9 3v15" }], ["path", { d: "M15 6v15" }]],
  events: [["path", { d: "M22 12h-4l-3 9L9 3l-3 9H2" }]],
  changes: [["path", { d: "M3 7h13" }], ["path", { d: "M13 3l4 4-4 4" }],
            ["path", { d: "M21 17H8" }], ["path", { d: "M11 13l-4 4 4 4" }]],
  wifi: [["path", { d: "M5 12.6a10 10 0 0 1 14 0" }], ["path", { d: "M1.5 9a15 15 0 0 1 21 0" }],
         ["path", { d: "M8.5 16.1a5 5 0 0 1 7 0" }], ["path", { d: "M12 20h.01" }]],
  chart: [["path", { d: "M3 3v18h18" }], ["path", { d: "M7 15l4-4 3 3 6-7" }]],
  ethernet: [["rect", { x: 2, y: 4, width: 20, height: 8, rx: 2 }], ["rect", { x: 2, y: 14, width: 20, height: 6, rx: 2 }],
             ["path", { d: "M6 8h.01" }], ["path", { d: "M10 8h.01" }], ["path", { d: "M6 17h.01" }]],
  camera: [["path", { d: "M16 10l5-3v10l-5-3" }], ["rect", { x: 2, y: 6, width: 14, height: 12, rx: 2 }]],
  cctv: [["rect", { x: 3, y: 4, width: 18, height: 12, rx: 2 }], ["circle", { cx: 12, cy: 10, r: 3 }], ["path", { d: "M8 20h8" }], ["path", { d: "M12 16v4" }]],
  phone: [["path", { d: "M22 16.9v3a2 2 0 0 1-2.2 2 19.8 19.8 0 0 1-8.6-3.1 19.5 19.5 0 0 1-6-6A19.8 19.8 0 0 1 2.1 4.2 2 2 0 0 1 4.1 2h3a2 2 0 0 1 2 1.7c.1 1 .4 1.9.7 2.8a2 2 0 0 1-.5 2.1L8 9.9a16 16 0 0 0 6 6l1.3-1.3a2 2 0 0 1 2.1-.4c.9.3 1.8.6 2.8.7a2 2 0 0 1 1.7 2z" }]],
  shield: [["path", { d: "M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z" }]],
  headset: [["path", { d: "M3 14v-2a9 9 0 0 1 18 0v2" }], ["rect", { x: 2, y: 14, width: 5, height: 7, rx: 2 }], ["rect", { x: 17, y: 14, width: 5, height: 7, rx: 2 }]],
  ticket: [["path", { d: "M2 9a3 3 0 0 0 0 6v3a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2v-3a3 3 0 0 0 0-6V6a2 2 0 0 0-2-2H4a2 2 0 0 0-2 2z" }], ["path", { d: "M13 5v2" }], ["path", { d: "M13 11v2" }], ["path", { d: "M13 17v2" }]],
  issue: [["circle", { cx: 12, cy: 12, r: 10 }], ["path", { d: "M12 8v4" }], ["path", { d: "M12 16h.01" }]],
  pulse: [["rect", { x: 3, y: 3, width: 18, height: 18, rx: 2 }], ["path", { d: "M7 12h2l2-4 2 8 2-4h2" }]],
  server: [["rect", { x: 2, y: 3, width: 20, height: 8, rx: 2 }], ["rect", { x: 2, y: 13, width: 20, height: 8, rx: 2 }],
           ["path", { d: "M6 7h.01" }], ["path", { d: "M6 17h.01" }]],
  automation: [["path", { d: "M13 2L3 14h9l-1 8 10-12h-9l1-8z" }]],
  registry: [["path", { d: "M4 6h16" }], ["path", { d: "M4 12h16" }], ["path", { d: "M4 18h10" }]],
  gear: [["circle", { cx: 12, cy: 12, r: 3 }],
         ["path", { d: "M19.4 15a1.7 1.7 0 0 0 .3 1.8l.1.1a2 2 0 1 1-2.8 2.8l-.1-.1a1.7 1.7 0 0 0-1.8-.3 1.7 1.7 0 0 0-1 1.5V21a2 2 0 0 1-4 0v-.1a1.7 1.7 0 0 0-1.1-1.5 1.7 1.7 0 0 0-1.8.3l-.1.1a2 2 0 1 1-2.8-2.8l.1-.1a1.7 1.7 0 0 0 .3-1.8 1.7 1.7 0 0 0-1.5-1H3a2 2 0 0 1 0-4h.1a1.7 1.7 0 0 0 1.5-1.1 1.7 1.7 0 0 0-.3-1.8l-.1-.1a2 2 0 1 1 2.8-2.8l.1.1a1.7 1.7 0 0 0 1.8.3H9a1.7 1.7 0 0 0 1-1.5V3a2 2 0 0 1 4 0v.1a1.7 1.7 0 0 0 1 1.5 1.7 1.7 0 0 0 1.8-.3l.1-.1a2 2 0 1 1 2.8 2.8l-.1.1a1.7 1.7 0 0 0-.3 1.8V9a1.7 1.7 0 0 0 1.5 1H21a2 2 0 0 1 0 4h-.1a1.7 1.7 0 0 0-1.5 1z" }]],
  search: [["circle", { cx: 11, cy: 11, r: 7 }], ["path", { d: "M21 21l-4.3-4.3" }]],
  external: [["path", { d: "M15 3h6v6" }], ["path", { d: "M10 14L21 3" }], ["path", { d: "M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6" }]],
  chevron: [["path", { d: "M9 18l6-6-6-6" }]],
  check: [["path", { d: "M20 6L9 17l-5-5" }]],
  user: [["circle", { cx: 12, cy: 8, r: 4 }], ["path", { d: "M4 21a8 8 0 0 1 16 0" }]],
  clock: [["circle", { cx: 12, cy: 12, r: 10 }], ["path", { d: "M12 6v6l4 2" }]],
  bell_off: [["path", { d: "M8.7 3A6 6 0 0 1 18 8a21 21 0 0 0 .6 5" }], ["path", { d: "M17 17H3s3-2 3-9a5 5 0 0 1 .3-1.7" }],
             ["path", { d: "M10.3 21a1.9 1.9 0 0 0 3.4 0" }], ["path", { d: "M2 2l20 20" }]],
  layers: [["path", { d: "M12 2l10 5-10 5L2 7l10-5z" }], ["path", { d: "M2 17l10 5 10-5" }], ["path", { d: "M2 12l10 5 10-5" }]],
  list: [["path", { d: "M8 6h13" }], ["path", { d: "M8 12h13" }], ["path", { d: "M8 18h13" }],
         ["path", { d: "M3 6h.01" }], ["path", { d: "M3 12h.01" }], ["path", { d: "M3 18h.01" }]],
  database: [["ellipse", { cx: 12, cy: 5, rx: 9, ry: 3 }], ["path", { d: "M3 5v14a9 3 0 0 0 18 0V5" }], ["path", { d: "M3 12a9 3 0 0 0 18 0" }]],
};

export function SvgIcon({ name, size = 16, className = "" }) {
  const parts = ICONS[name];
  if (!parts) return null;
  return (
    <svg className={"svg-ico " + className} width={size} height={size} viewBox="0 0 24 24"
         fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round"
         strokeLinejoin="round" aria-hidden="true" focusable="false">
      {parts.map(([Tag, attrs], i) => <Tag key={i} {...attrs} />)}
    </svg>
  );
}
