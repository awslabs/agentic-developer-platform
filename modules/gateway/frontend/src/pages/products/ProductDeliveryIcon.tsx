import { LineIcon } from '@/components/ui/LineIcon';

type Kind = 'production' | 'development' | 'test' | 'staging' | 'other' | 'component' | 'build' | 'deployment' | 'promotion';

/** Decorative cues; the adjacent text always supplies the meaning. */
export function ProductDeliveryIcon({ kind, className = 'h-4 w-4 shrink-0' }: { kind: Kind; className?: string }) {
  const shape = (() => {
    switch (kind) {
      case 'production':
        return <><circle cx="12" cy="12" r="9" /><ellipse cx="12" cy="12" rx="4" ry="9" /><path d="M3 12h18" /></>;
      case 'development':
        return <path d="m7 7-5 5 5 5m10-10 5 5-5 5M14 4l-4 16" />;
      case 'test':
        return <><path d="M9 3h6m-5 0v6l-6 10a1.3 1.3 0 0 0 1 2h14a1.3 1.3 0 0 0 1-2L14 9V3M7 15h10" /></>;
      case 'staging':
      case 'other':
        return <path d="m12 3 10 5-10 5L2 8l10-5ZM2 12l10 5 10-5M2 16l10 5 10-5" />;
      case 'component':
      case 'build':
        return <><path d="m12 3 9 5v8l-9 5-9-5V8l9-5Zm-9 5 9 5 9-5M12 13v8M7.5 5.5l9 5V15" /></>;
      case 'deployment':
        return <><path d="M14 4c2-1 4-1 6-1 0 2 0 4-1 6l-7 7-5-5 7-7ZM7 11H3l3-5h6m0 10v5l5-3v-7M6 16l-3 5 5-3" /><circle cx="15.5" cy="7.5" r="1.5" /></>;
      case 'promotion':
        return <path d="M3 12h18m-7-7 7 7-7 7" />;
    }
  })();
  return <LineIcon className={className}>{shape}</LineIcon>;
}
