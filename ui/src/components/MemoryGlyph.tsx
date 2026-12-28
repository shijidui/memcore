import { memo } from "react";

export type PrismTone = "jade" | "amber" | "ochre" | "indigo" | "sage" | "slate";

export function categoryTone(memoryType?: string): PrismTone {
  switch (memoryType) {
    case "hard_constraint":
      return "jade";
    case "preference":
      return "amber";
    case "project_decision":
      return "ochre";
    case "milestone":
      return "indigo";
    case "fact":
      return "sage";
    default:
      return "slate";
  }
}

function hashSeed(input: string): number {
  let h = 2166136261;
  for (let i = 0; i < input.length; i++) {
    h ^= input.charCodeAt(i);
    h = Math.imul(h, 16777619);
  }
  return h >>> 0;
}

interface MemoryGlyphProps {
  memId: string;
  memoryType?: string;
  entityCount?: number;
  className?: string;
}

/**
 * Deterministic architectural optical micro-engraving etched inside each crystal glass plate.
 * Pure declarative SVG — zero inline styles, zero external resources, CSP-safe.
 */
export const MemoryGlyph = memo(function MemoryGlyph({ memId, memoryType, entityCount = 0, className = "" }: MemoryGlyphProps) {
  const tone = categoryTone(memoryType);
  const seed = hashSeed(`${memId}:${memoryType || ""}`);
  const angleDeg = (seed % 12) * 30;
  const angleRad = (angleDeg * Math.PI) / 180;
  const satX = 60 + Math.cos(angleRad) * 38;
  const satY = 60 + Math.sin(angleRad) * 38;
  const sat2Rad = angleRad + 2.15;
  const sat2X = 60 + Math.cos(sat2Rad) * 24;
  const sat2Y = 60 + Math.sin(sat2Rad) * 24;
  const innerR = 16 + (seed % 7);
  const nodes = Math.min(4, Math.max(1, entityCount));

  return (
    <svg
      viewBox="0 0 120 120"
      fill="none"
      className={className}
      aria-hidden="true"
    >
      {/* Shared outer precision calibration ring */}
      <circle cx="60" cy="60" r="50" stroke="currentColor" strokeOpacity="0.22" strokeWidth="0.7" />
      <circle
        cx="60"
        cy="60"
        r="38"
        stroke="var(--card-prism)"
        strokeOpacity="0.42"
        strokeWidth="0.85"
        strokeDasharray="2.5 4.5"
      />
      <line x1="60" y1="6" x2="60" y2="14" stroke="currentColor" strokeOpacity="0.34" strokeWidth="0.8" />
      <line x1="60" y1="106" x2="60" y2="114" stroke="currentColor" strokeOpacity="0.24" strokeWidth="0.8" />
      <line x1="6" y1="60" x2="14" y2="60" stroke="currentColor" strokeOpacity="0.24" strokeWidth="0.8" />
      <line x1="106" y1="60" x2="114" y2="60" stroke="currentColor" strokeOpacity="0.34" strokeWidth="0.8" />

      {/* Motif per memory category */}
      {tone === "jade" && (
        <g>
          {/* Hard constraint: calibrated octagonal prism boundary */}
          <polygon
            points="60,20 88,32 100,60 88,88 60,100 32,88 20,60 32,32"
            stroke="var(--card-prism)"
            strokeOpacity="0.52"
            strokeWidth="0.85"
          />
          <rect
            x="40"
            y="40"
            width="40"
            height="40"
            transform={`rotate(${(angleDeg % 90) === 0 ? 45 : 45} 60 60)`}
            stroke="currentColor"
            strokeOpacity="0.32"
            strokeWidth="0.75"
          />
          <circle cx="60" cy="60" r={innerR * 0.55} stroke="var(--card-prism)" strokeOpacity="0.65" strokeWidth="0.9" />
        </g>
      )}

      {tone === "amber" && (
        <g>
          {/* Preference: harmonic concentric astrolabe orbits */}
          <ellipse
            cx="60"
            cy="60"
            rx="42"
            ry="20"
            transform={`rotate(${angleDeg} 60 60)`}
            stroke="var(--card-prism)"
            strokeOpacity="0.55"
            strokeWidth="0.85"
          />
          <ellipse
            cx="60"
            cy="60"
            rx="42"
            ry="20"
            transform={`rotate(${angleDeg + 60} 60 60)`}
            stroke="currentColor"
            strokeOpacity="0.28"
            strokeWidth="0.75"
          />
          <circle cx="60" cy="60" r={innerR * 0.6} stroke="var(--card-prism)" strokeOpacity="0.6" strokeWidth="0.85" />
        </g>
      )}

      {tone === "ochre" && (
        <g>
          {/* Project decision: branching vector compass prism */}
          <polygon
            points="60,18 96,82 24,82"
            transform={`rotate(${angleDeg % 120} 60 60)`}
            stroke="var(--card-prism)"
            strokeOpacity="0.54"
            strokeWidth="0.85"
          />
          <line x1="60" y1="22" x2="60" y2="98" stroke="currentColor" strokeOpacity="0.28" strokeWidth="0.75" />
          <path d="M 30 60 Q 60 40 90 60" stroke="var(--card-prism)" strokeOpacity="0.52" strokeWidth="0.85" />
          <circle cx="60" cy="60" r="14" stroke="currentColor" strokeOpacity="0.3" strokeWidth="0.75" />
        </g>
      )}

      {tone === "indigo" && (
        <g>
          {/* Milestone: zenith meridian & polar star reticle */}
          <path d="M 60 16 L 66 54 L 104 60 L 66 66 L 60 104 L 54 66 L 16 60 L 54 54 Z" stroke="var(--card-prism)" strokeOpacity="0.54" strokeWidth="0.8" />
          <circle cx="60" cy="60" r="26" stroke="currentColor" strokeOpacity="0.30" strokeWidth="0.75" />
          <circle cx="60" cy="60" r="11" stroke="var(--card-prism)" strokeOpacity="0.65" strokeWidth="0.9" />
        </g>
      )}

      {tone === "sage" && (
        <g>
          {/* Fact: equatorial optical lattice */}
          <circle cx="60" cy="60" r="30" stroke="var(--card-prism)" strokeOpacity="0.48" strokeWidth="0.85" />
          <ellipse cx="60" cy="60" rx="30" ry="12" stroke="currentColor" strokeOpacity="0.34" strokeWidth="0.75" />
          <ellipse cx="60" cy="60" rx="12" ry="30" stroke="currentColor" strokeOpacity="0.30" strokeWidth="0.75" />
          <line x1="26" y1="60" x2="94" y2="60" stroke="var(--card-prism)" strokeOpacity="0.38" strokeWidth="0.75" />
        </g>
      )}

      {tone === "slate" && (
        <g>
          {/* Lifestyle / pulse / untyped: serene harmonic arc */}
          <path d="M 20 60 C 36 30, 84 90, 100 60" stroke="var(--card-prism)" strokeOpacity="0.56" strokeWidth="0.9" />
          <path d="M 20 60 C 36 90, 84 30, 100 60" stroke="currentColor" strokeOpacity="0.28" strokeWidth="0.75" />
          <circle cx="60" cy="60" r={innerR} stroke="currentColor" strokeOpacity="0.26" strokeWidth="0.75" />
        </g>
      )}

      {/* Deterministic orbital satellite nodes reflecting memory identity & entity links */}
      <circle cx="60" cy="60" r="2.2" fill="var(--card-prism)" fillOpacity="0.85" />
      <circle cx={satX.toFixed(1)} cy={satY.toFixed(1)} r="2.6" fill="var(--card-prism)" fillOpacity="0.9" />
      <circle cx={satX.toFixed(1)} cy={satY.toFixed(1)} r="6" stroke="var(--card-prism)" strokeOpacity="0.35" strokeWidth="0.75" />
      {nodes >= 2 && (
        <circle cx={sat2X.toFixed(1)} cy={sat2Y.toFixed(1)} r="1.9" fill="currentColor" fillOpacity="0.55" />
      )}
    </svg>
  );
});
