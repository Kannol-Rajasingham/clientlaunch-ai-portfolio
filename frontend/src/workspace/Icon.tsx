// Selected Lucide outlines. See the bundled Lucide license.
const outlines = {
  dashboard: ['M3 3h7v9H3z', 'M14 3h7v5h-7z', 'M14 12h7v9h-7z', 'M3 16h7v5H3z'],
  contracts: ['M6 22h12a2 2 0 0 0 2-2V7l-5-5H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2z', 'M14 2v6h6', 'M8 13h8m-8 4h8'],
  projects: ['M20 20H4a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2h4l2 2h10a2 2 0 0 1 2 2v10a2 2 0 0 1-2 2z'],
  clients: ['M6 22V4a2 2 0 0 1 2-2h8a2 2 0 0 1 2 2v18z', 'M6 12H3v10h18V9h-3', 'M10 6h4m-4 4h4m-4 4h4m-4 4h4'],
  team: ['M16 21v-2a4 4 0 0 0-4-4H6a4 4 0 0 0-4 4v2', 'M22 21v-2a4 4 0 0 0-3-3.87', 'M16 3.13a4 4 0 0 1 0 7.75', 'M13 7a4 4 0 1 1-8 0 4 4 0 0 1 8 0z'],
  knowledge: ['M12 7v14', 'M3 18V5a1 1 0 0 1 1-1h3a5 5 0 0 1 5 5 5 5 0 0 1 5-5h3a1 1 0 0 1 1 1v13a1 1 0 0 1-1 1h-4a4 4 0 0 0-4 2 4 4 0 0 0-4-2H4a1 1 0 0 1-1-1z'],
  sidebar: ['M3 3h18v18H3z', 'M9 3v18'],
  menu: ['M4 6h16M4 12h16M4 18h16'],
  close: ['M18 6 6 18M6 6l12 12'],
  plus: ['M12 5v14m-7-7h14'],
  next: ['m9 18 6-6-6-6'],
  previous: ['m15 18-6-6 6-6'],
  arrow: ['M5 12h14m-7-7 7 7-7 7'],
  logout: ['M10 17l5-5-5-5m5 5H3', 'M15 3h4a2 2 0 0 1 2 2v14a2 2 0 0 1-2 2h-4'],
  clock: ['M12 8v4l3 2', 'M22 12a10 10 0 1 1-20 0 10 10 0 0 1 20 0z'],
  check: ['m20 6-11 11-5-5'],
  report: ['M6 22h12a2 2 0 0 0 2-2V7l-5-5H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2z', 'M14 2v6h6', 'M8 12h8m-8 4h8'],
  mail: ['M4 4h16a2 2 0 0 1 2 2v12a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2z', 'm22 7-10 7L2 7'],
  print: ['M6 9V2h12v7', 'M6 18H4a2 2 0 0 1-2-2v-5a2 2 0 0 1 2-2h16a2 2 0 0 1 2 2v5a2 2 0 0 1-2 2h-2', 'M6 14h12v8H6z'],
  refresh: ['M20 7v5h-5M4 17v-5h5', 'M6 6a8 8 0 0 1 13 3M5 15a8 8 0 0 0 13 3'],
  eye: ['M2 12s3.64-7 10-7 10 7 10 7-3.64 7-10 7-10-7-10-7z', 'M15 12a3 3 0 1 1-6 0 3 3 0 0 1 6 0z'],
  eyeOff: ['m3 3 18 18M10.6 10.6a2 2 0 0 0 2.8 2.8', 'M9.8 5.3A10.7 10.7 0 0 1 12 5c6 0 10 7 10 7a15 15 0 0 1-2.5 3.3M6.2 6.2A15.6 15.6 0 0 0 2 12s4 7 10 7a9 9 0 0 0 4-.9'],
}

export type IconName = keyof typeof outlines

export function Icon({ name, size = 18 }: { name: IconName; size?: number }) {
  return <svg className="icon" aria-hidden="true" viewBox="0 0 24 24" width={size} height={size}
    fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round">
    {outlines[name].map((path) => <path d={path} key={path} />)}
  </svg>
}
