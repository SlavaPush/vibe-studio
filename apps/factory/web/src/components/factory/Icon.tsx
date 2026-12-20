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

const graphics = {
  qa: <path d="M7 2h6M8 2v5l-5.4 8.6A1.6 1.6 0 0 0 4 18h12a1.6 1.6 0 0 0 1.4-2.4L12 7V2M6 11c3-2 5.2 2.2 8.3.6"/>,
  factory: <path d="m10 2 8.3 4.4L10 11 1.7 6.4zM2 10.1l8 4.4 8-4.4M2 13.8l8 4.3 8-4.3"/>,
  system: <><rect x="2" y="3" width="16" height="11.5" rx="1.7"/><path d="M10 15v2M6.5 17.5h7"/></>,
  light: <><circle cx="10" cy="10" r="3.6"/><path d="M10 1v2m0 14v2M1 10h2m14 0h2M3.6 3.6 5 5m10 10 1.4 1.4m0-12.8L15 5M5 15l-1.4 1.4"/></>,
  dark: <path d="M9.2 2a8 8 0 1 0 8.8 9.7A6.3 6.3 0 0 1 9.2 2Z"/>,
  user: <><circle cx="10" cy="6" r="3.5"/><path d="M3 17v-1.1A4.5 4.5 0 0 1 7.5 12h5a4.5 4.5 0 0 1 4.5 3.9V17"/></>,
  plus: <path d="M10 3v14M3 10h14"/>,
  down: <path d="m5.5 8 4.5 4.5L14.5 8"/>,
  next: <path d="m8 5.5 4.5 4.5L8 14.5"/>,
  arrow: <path d="M3 10h14M11.5 4.5 17 10l-5.5 5.5"/>,
  back: <path d="M17 10H3m5.5-5.5L3 10l5.5 5.5"/>,
  good: <><circle cx="10" cy="10" r="7.75"/><path d="m6.5 10.2 2.4 2.4 4.6-5"/></>,
  bad: <><circle cx="10" cy="10" r="7.75"/><path d="m7.6 7.6 4.8 4.8m0-4.8-4.8 4.8"/></>,
  stop: <><circle cx="10" cy="10" r="7.75"/><path d="m4.6 4.6 10.8 10.8"/></>,
  pending: <><circle cx="10" cy="10" r="7.75"/><path d="M10 5.2v5.1l3 1.7"/></>,
  alert: <><circle cx="10" cy="10" r="7.75"/><path d="M10 5.8V10"/><circle cx="10" cy="13.6" r=".9" fill="currentColor" stroke="none"/></>,
  run: <><circle cx="10" cy="10" r="7.75"/><path d="m8.5 6.5 5.5 3.5-5.5 3.5z" fill="currentColor" strokeWidth=".9"/></>,
  filter: <><path d="M2 5h2m4 0h10m-16 10h10m4 0h2M2 10h6m4 0h6"/><circle cx="6" cy="5" r="1.9"/><circle cx="10" cy="10" r="1.9"/><circle cx="14" cy="15" r="1.9"/></>,
  file: <path d="M4 3.5A1.5 1.5 0 0 1 5.5 2H11l5 5v9.5a1.5 1.5 0 0 1-1.5 1.5h-9A1.5 1.5 0 0 1 4 16.5zM11 2v5h5m-9 3h6m-6 3.5h4"/>,
  clipboard: <><rect x="7" y="7" width="10.5" height="11" rx="2"/><path d="M12.7 4V3.7c0-1.1-.6-1.7-1.8-1.7H4.3C3 2 2.5 2.7 2.5 4v6.9q0 2 2 2"/></>,
  box: <path d="m10 1.5 7.5 4.2v8.6L10 18.5l-7.5-4.2V5.7zM10 18.5V10L2.5 5.7m15 0L10 10m3.8-2.1L6.2 3.6"/>,
}

export function Icon({ name }: { name: keyof typeof graphics }) {
  return (
    <svg
      className="icon"
      viewBox="0 0 20 20"
      aria-hidden="true"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.6"
      strokeLinejoin="round"
      strokeLinecap="round"
    >
      {graphics[name]}
    </svg>
  )
}
