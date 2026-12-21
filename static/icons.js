// Small, single-stroke interface glyphs on a 24 px grid.
const paths = {
  code: '<path d="m7 7-5 5 5 5m10-10 5 5-5 5M14 4l-4 16"/>',
  external: '<path d="M6 18 18 6M6.5 6H18v11.5"/>',
  history: '<path d="M3 11a9 9 0 1 1 2.5 7.2M3 4.5V11h6M12 7v5l3 2"/>',
  settings: '<path d="m9.3 4.1.5-2h4.4l.5 2 2.2 1.3 2-.6L21.2 9l-1.6 1.5v3L21.2 15l-2.3 4.2-2-.6-2.2 1.3-.5 2H9.8l-.5-2-2.2-1.3-2 .6L2.8 15l1.6-1.5v-3L2.8 9l2.3-4.2 2 .6z"/><circle cx="12" cy="12" r="3.3"/>',
  refresh: '<path d="M20 5v6h-6M4 19v-6h6M4.6 8.5a8 8 0 0 1 13-2.1L20 10M4 14l2.4 3.6a8 8 0 0 0 13-2.1"/>',
  plus: '<path d="M5 12h14M12 5v14"/>',
  edit: '<path d="m15 5 4 4M4 16 17 3a1.4 1.4 0 0 1 2 0l2 2a1.4 1.4 0 0 1 0 2L8 20l-5 1z"/>',
  trash: '<path d="M3 6h18M9 6V3h6v3M5 6l1 14a1 1 0 0 0 1 1h10a1 1 0 0 0 1-1l1-14M10 10v7m4-7v7"/>',
  chip: '<rect x="4" y="4" width="16" height="16" rx="3"/><rect x="8" y="8" width="8" height="8" rx="1"/><path d="M9 2v2m6-2v2m5 5h2m-2 6h2m-7 5v2m-6-2v2M2 9h2m-2 6h2"/>',
  pulse: '<path d="M2 12h5l3-9 4 18 3-9h5"/>',
  temp: '<path d="M9 13.2V5a3 3 0 1 1 6 0v8.2a5 5 0 1 1-6 0ZM12 10v7"/><circle cx="12" cy="17" r="1"/>',
  bolt: '<path d="m13 2-10 12h8l-1 8 11-13h-9z"/>',
  dots: '<g fill="currentColor" stroke="none"><circle cx="4.5" cy="12" r="1.65"/><circle cx="12" cy="12" r="1.65"/><circle cx="19.5" cy="12" r="1.65"/></g>',
  cube: '<path d="m4 6 7-4q1-.55 2 0l7 4q1 .6 1 1.7v8.6q0 1.1-1 1.7l-7 4q-1 .55-2 0l-7-4q-1-.6-1-1.7V7.7Q3 6.6 4 6ZM3.4 6.6 12 12l8.6-5.4M12 12v10"/>',
  memory: '<rect x="2" y="5" width="20" height="12" rx="2"/><path d="M6 9v4m4-4v4m4-4v4m4-4v4M5 17v2m3-2v2m8-2v2m3-2v2"/>',
  context: '<path d="M8 3H5a2 2 0 0 0-2 2v3M16 3h3a2 2 0 0 1 2 2v3M8 21H5a2 2 0 0 1-2-2v-3m13 5h3a2 2 0 0 0 2-2v-3M7 12h10"/>',
  layers: '<path d="m12 2 10 5-10 5L2 7zM2 12l10 5 10-5M2 17l10 5 10-5"/>',
  down: '<path d="m6 9 6 6 6-6"/>',
  stop: '<rect x="5" y="5" width="14" height="14" rx="2.5"/>',
  play: '<path d="M6 5a1 1 0 0 1 1.6-.9l12 7a1 1 0 0 1 0 1.8l-12 7A1 1 0 0 1 6 19z"/>',
  swap: '<path d="M3 7h17m-4-4 4 4-4 4m5 6H4m4 4-4-4 4-4"/>',
  moon: '<path d="M21 13A9 9 0 1 1 11 3a7 7 0 0 0 10 10Z"/>',
  check: '<path d="m5 12 4.5 4.5L19 7"/>',
  close: '<path d="m6 6 12 12M6 18 18 6"/>',
  copy: '<rect x="8" y="8" width="13" height="13" rx="2"/><path d="M15 5a2 2 0 0 0-2-2H5a2 2 0 0 0-2 2v8a2 2 0 0 0 2 2"/>',
  info: '<circle cx="12" cy="12" r="9"/><path d="M12 11v5m0-9v.25"/>',
  chat: '<path d="M21 11.6a9 9 0 0 1-9.2 8.9 10 10 0 0 1-4.3-1L3 21l1.4-4.7A8.8 8.8 0 0 1 3 11.6 9 9 0 0 1 12 3a9 9 0 0 1 9 8.6Z"/>',
};
export function icon(name, size = 18) {
  return `<svg width="${size}" height="${size}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${paths[name]}</svg>`;
}

export function artwork(name) {
  // Seed the ribbon from the container name so it survives refreshes and reordering.
  let seed = 2166136261;
  for (const ch of name) seed = Math.imul(seed ^ ch.charCodeAt(0), 16777619);
  const shape = seed & 1;
  const phase = (seed >>> 4) % 360;
  const bend = (seed >>> 16) % 37 - 18;
  const curves = [];
  for (let i=0; i<45; i++) {
    const t=i/44;
    const d = shape
      ? `M0 ${88+t*57} C105 ${8+t*170} 121 ${233-t*126} ${200+bend} ${112-t*37} S280 ${24+t*80} 394 ${71+t*53}`
      : `M0 ${108-t*21} C84 ${157-t*96} 118 ${28+t*154} ${181+bend} ${61+t*52} S295 ${214-t*198} 398 ${1+t*112}`;
    // Offset the pivots so the strands twist together as the ribbon moves.
    curves.push(`<path d="${d}" transform-origin="${60+t*240} 80" opacity="${.28+.57*Math.sin(t*2.7)}"/>`);
  }
  const svg = `<svg viewBox="0 0 360 160" preserveAspectRatio="none" class="art" fill="none" stroke="currentColor" stroke-width=".92" aria-hidden="true">${curves.join('')}</svg>`;
  return {svg, phase};
}
