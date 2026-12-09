interface BrandLogoProps {
  className?: string;
  /** The surrounding control already supplies an accessible name when true. */
  decorative?: boolean;
}

/**
 * The PlaceDesk mark: a person whose body is two rising chevrons.
 *
 * Drawn as vector rather than shipped as a bitmap so it stays sharp at every
 * size the shell asks for. The colours are the brand's own and do not follow
 * the light/dark theme; only the wordmark beside it does.
 */
export function PlaceDeskMark({ className = "" }: { className?: string }) {
  return (
    <svg className={className} viewBox="0 0 64 92" fill="none" aria-hidden="true" focusable="false">
      <circle cx="32" cy="14" r="13" fill="var(--brand-blue, #0077fc)" />
      <path d="M5.75 60.5 32 38l26.25 22.5" stroke="var(--brand-blue, #0077fc)" strokeWidth="14" strokeLinejoin="round" />
      <path d="M5.75 86.5 32 64l26.25 22.5" stroke="var(--brand-blue-soft, #6db3ff)" strokeWidth="14" strokeLinejoin="round" />
    </svg>
  );
}

/** The PlaceDesk lockup: the mark beside the wordmark, on one line. */
export default function BrandLogo({ className = "", decorative = false }: BrandLogoProps) {
  return (
    <span
      className={`brand-lockup ${className}`.trim()}
      role={decorative ? undefined : "img"}
      aria-label={decorative ? undefined : "PlaceDesk"}
      aria-hidden={decorative || undefined}
    >
      <span className="brand-mark" aria-hidden="true">
        <PlaceDeskMark />
      </span>
      <span className="brand-copy" aria-hidden="true">
        <span className="brand-name">PlaceDesk</span>
      </span>
    </span>
  );
}
