export function applyBrand(accent?: string) {
  if (accent && /^#[0-9a-f]{3,8}$/i.test(accent)) document.documentElement.style.setProperty("--brand", accent);
}

export function BrandMark({ name, compact }: { name: string; compact?: boolean }) {
  return (
    <div className="flex items-center gap-2.5">
      <span className="grid size-8 place-items-center rounded-lg bg-signal text-canvas">
        <svg viewBox="0 0 24 24" className="size-4.5" fill="none" stroke="currentColor" strokeWidth="2.2" strokeLinecap="round" aria-hidden>
          <path d="M4 17c3-6 5-9 8-9s5 3 8 9" />
          <path d="M8 21h8" />
          <circle cx="12" cy="4" r="1.2" fill="currentColor" stroke="none" />
        </svg>
      </span>
      {!compact && <span className="text-body font-semibold tracking-tight">{name}</span>}
    </div>
  );
}
