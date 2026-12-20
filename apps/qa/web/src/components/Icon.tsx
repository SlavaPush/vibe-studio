const graphics = {
  compare: <path d="M2 6h15l-4-4m4 4-4 4M18 14H3l4-4m-4 4 4 4"/>,
  branch: <><circle cx="5" cy="4" r="2.2"/><circle cx="5" cy="16" r="2.2"/><circle cx="15" cy="5" r="2.2"/><path d="M5 6.2v7.6M15 7.2C15 15 5 10 5 14"/></>,
  qa: <><path d="M7 2h6M8 2v5l-5.4 8.6A1.6 1.6 0 0 0 4 18h12a1.6 1.6 0 0 0 1.4-2.4L12 7V2M6 11c3-2 5.2 2.2 8.3.6"/></>,
  factory: <><path d="m10 2 8.3 4.4L10 11 1.7 6.4zM2 10.1l8 4.4 8-4.4M2 13.8l8 4.3 8-4.3"/></>,
  system: <><rect x="2" y="3" width="16" height="11.5" rx="1.7"/><path d="M10 15v2M6.5 17.5h7"/></>,
  light: <><circle cx="10" cy="10" r="3.6"/><path d="M10 1v2m0 14v2M1 10h2m14 0h2M3.6 3.6 5 5m10 10 1.4 1.4m0-12.8L15 5M5 15l-1.4 1.4"/></>,
  dark: <><path d="M9.2 2a8 8 0 1 0 8.8 9.7A6.3 6.3 0 0 1 9.2 2Z"/></>,
  plus: <><path d="M10 3v14M3 10h14"/></>,
  down: <><path d="m5.5 8 4.5 4.5L14.5 8"/></>,
  next: <><path d="m8 5.5 4.5 4.5L8 14.5"/></>,
  arrow: <><path d="M3 10h14M11.5 4.5 17 10l-5.5 5.5"/></>,
  back: <><path d="M17 10H3m5.5-5.5L3 10l5.5 5.5"/></>,
  retry: <><path d="M3.6 6.7a7 7 0 1 1-.4 5.4M3 2.2V7h4.8"/></>,
  cross: <><path d="M5 5l10 10M5 15 15 5"/></>,
  good: <><circle cx="10" cy="10" r="7.75"/><path d="m6.5 10.2 2.4 2.4 4.6-5"/></>,
  bad: <><circle cx="10" cy="10" r="7.75"/><path d="m7.6 7.6 4.8 4.8m0-4.8-4.8 4.8"/></>,
  pending: <><circle cx="10" cy="10" r="7.75"/><path d="M10 5.2v5.1l3 1.7"/></>,
  warning: <><path d="M8.4 3.3a1.8 1.8 0 0 1 3.2 0l6.8 11.6a1.7 1.7 0 0 1-1.5 2.6H3.1a1.7 1.7 0 0 1-1.5-2.6zM10 7.6v3.7"/><circle cx="10" cy="14.3" r=".92" fill="currentColor" stroke="none"/></>,
  alert: <><circle cx="10" cy="10" r="7.75"/><path d="M10 5.8V10"/><circle cx="10" cy="13.6" r=".9" fill="currentColor" stroke="none"/></>,
  run: <><circle cx="10" cy="10" r="7.75"/><path d="m8.5 6.5 5.5 3.5-5.5 3.5z" fill="currentColor" strokeWidth=".9"/></>,
  database: <><rect x="2.5" y="2.5" width="15" height="6.1" rx="1.7"/><rect x="2.5" y="11.4" width="15" height="6.1" rx="1.7"/><path d="M5.6 5.5h.1m-.1 8.9h.1"/></>,
  calendar: <><rect x="2.5" y="4" width="15" height="13.5" rx="2.2"/><path d="M6.4 2v4m7.2-4v4m-11 2.6h14.8"/></>,
  filter: <><path d="M2 5h2m4 0h10m-16 10h10m4 0h2M2 10h6m4 0h6"/><circle cx="6" cy="5" r="1.9"/><circle cx="10" cy="10" r="1.9"/><circle cx="14" cy="15" r="1.9"/></>,
  report: <><rect x="3" y="2.2" width="14" height="15.6" rx="2"/><path d="M6.5 13.8v-3m3.5 3V6m3.5 7.8V8.7"/></>,
  file: <><path d="M4 3.5A1.5 1.5 0 0 1 5.5 2H11l5 5v9.5a1.5 1.5 0 0 1-1.5 1.5h-9A1.5 1.5 0 0 1 4 16.5zM11 2v5h5m-9 3h6m-6 3.5h4"/></>,
  clipboard: <><rect x="7" y="7" width="10.5" height="11" rx="2"/><path d="M12.7 4V3.7c0-1.1-.6-1.7-1.8-1.7H4.3C3 2 2.5 2.7 2.5 4v6.9q0 2 2 2"/></>,
  inbox: <><path d="M2 11h4l1.7 2.4h4.6L14 11h4m-16 0 3-8h10l3 8v4.5a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2z"/></>,
}

export type IconName = keyof typeof graphics

export function Icon({ name }: { name: IconName }) {
  return (
    <svg className="icon" viewBox="0 0 20 20" aria-hidden="true" fill="none" stroke="currentColor" strokeWidth="1.6" strokeLinejoin="round" strokeLinecap="round">
      {graphics[name]}
    </svg>
  )
}

export function Brand() {
  return (
    <div className="brand">
      <svg className="logo" viewBox="0 0 36 32" aria-hidden="true">
        <path fill="currentColor" d="M1 3.8Q.4 2.3 2.2 2.3h6.3c1.4 0 2 .4 2.6 1.6l7.3 16.6-4.2 9.3z"/>
        <path fill="var(--mark-shadow)" d="m14.2 29.8-3.1-7.1 4.5-8.6 2.8 6.4z"/>
        <path fill="currentColor" d="M14.2 29.8 26.5 3.6q.7-1.4 2.2-1.4h5.6q1.8 0 .9 1.8L22.8 28.1q-.9 1.7-2.7 1.7z"/>
        <path fill="var(--mark-accent)" d="M14.5 3.9q-.8-1.6 1-1.6h5.7q1.5 0 .9 1.5l-3.4 7.3q-.5 1-1 0z"/>
      </svg>
      Vibe
    </div>
  )
}
