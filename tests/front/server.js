#!/usr/bin/env node
/**
 * Harnais de validation headless BxRGB (vagues 1-3).
 *
 * Sert BxRGB/static + mocke l'API /api/* + injecte les scripts de test
 * (?test=1|save|save2|kraken|themes) et d'aide (?tab=…, ?pack=…).
 *
 * Usage (depuis n'importe où) :
 *   node tests/front/server.js [port]        (défaut 8811)
 *
 * La racine servie est déduite de l'emplacement du fichier
 * (tests/front/*.js → repo BxRGB) ; surchargeable via BXRGB_DIR.
 *
 * Endpoints de contrôle :
 *   GET /__stats   → { apiCalls, thumbRequests, previewGenerations, themesParam }
 *
 * Pièges connus (carnet) : le serveur GARDE son état entre deux runs
 * chromium (comme un F5) → démarrer un serveur neuf par scénario.
 */
'use strict';

const http = require('http');
const fs = require('fs');
const path = require('path');

const PORT = parseInt(process.argv[2] || '8811', 10);
// Racine du repo BxRGB déduite de tests/front/ (surcharge : BXRGB_DIR).
const BXRGB = process.env.BXRGB_DIR || path.resolve(__dirname, '..', '..');
const STATIC_DIR = path.join(BXRGB, 'static');
const FIXTURES = path.join(__dirname, 'fixtures');

const PNG_1x1 = Buffer.from(
  'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==',
  'base64');

const REAL_PALETTES = [
  { key: 'data_center', label: 'Data Center', subtitle: 'Bleu Technique',
    default: true, is_new: false,
    colors: { bg: '#050f19', text: '#c8e6ff', accent: '#00a0ff',
              gauge_bg: '#0a1e32', gauge_start: '#003c78', gauge_end: '#00b4ff' } },
  { key: 'overclock', label: 'Overclock', subtitle: 'Rouge Agressif',
    is_new: false,
    colors: { bg: '#0f0505', text: '#f0f0f0', accent: '#ff0000',
              gauge_bg: '#2d0a0a', gauge_start: '#960000', gauge_end: '#ff2828' } },
  { key: 'fluid_flow', label: 'Fluid Flow', subtitle: 'Bleu Pastel',
    is_new: false,
    colors: { bg: '#19232d', text: '#e6f5ff', accent: '#78d2ff',
              gauge_bg: '#32465a', gauge_start: '#a0d2ff', gauge_end: '#c8e6ff' } },
  { key: 'graphite', label: 'Graphite', subtitle: 'Mono sobre · nouvelle',
    is_new: true,
    colors: { bg: '#101113', text: '#e8eaee', accent: '#aab1bc',
              gauge_bg: '#262a30', gauge_start: '#606874', gauge_end: '#c4cbd6' } },
  { key: 'amber', label: 'Amber', subtitle: 'Fort contraste · nouvelle',
    is_new: true,
    colors: { bg: '#0a0804', text: '#fff1d6', accent: '#ffb020',
              gauge_bg: '#302008', gauge_start: '#b06000', gauge_end: '#ffc840' } },
];
const REAL_LAYOUTS = [
  { key: 'duo', label: 'Duo', subtitle: 'Deux colonnes — valeurs XL',
    default: true, is_new: true },
  { key: 'classic', label: 'Classique', subtitle: 'Liste verticale — actuelle',
    is_new: false },
  { key: 'rings', label: 'Anneaux', subtitle: 'Jauges circulaires',
    is_new: true },
];
const FAKE_PALETTES = Array.from({ length: 7 }, (_, i) => ({
  key: `test_pal_${String(i + 1).padStart(2, '0')}`,
  label: `Palette ${String(i + 1).padStart(2, '0')}`,
  subtitle: `Variante ${String(i + 1).padStart(2, '0')}`,
  default: false, is_new: true,
  colors: { bg: '#0b0e14', text: '#c8d2e0', accent: '#8a93a6',
            gauge_bg: '#20242e', gauge_start: '#3a4150', gauge_end: '#8a93a6' },
}));
const FAKE_LAYOUTS = Array.from({ length: 3 }, (_, i) => ({
  key: `test_lay_${String(i + 1).padStart(2, '0')}`,
  label: `Disposition ${String(i + 1).padStart(2, '0')}`,
  subtitle: `Variante ${String(i + 1).padStart(2, '0')}`,
  default: false, is_new: true,
}));

/* Fuseaux simulés (miroir minimal de GET /api/kraken/timezones).
   ?tz=empty → catalogue vide (provoque le repli JS côté front). */
const MOCK_TIMEZONES = [
  { key: 'Africa/Abidjan', utc_offset: '+00:00', system: false },
  { key: 'America/Los_Angeles', utc_offset: '-08:00', system: false },
  { key: 'America/New_York', utc_offset: '-05:00', system: false },
  { key: 'America/Sao_Paulo', utc_offset: '-03:00', system: false },
  { key: 'Asia/Dubai', utc_offset: '+04:00', system: false },
  { key: 'Asia/Kolkata', utc_offset: '+05:30', system: false },
  { key: 'Asia/Shanghai', utc_offset: '+08:00', system: false },
  { key: 'Asia/Tokyo', utc_offset: '+09:00', system: false },
  { key: 'Australia/Sydney', utc_offset: '+10:00', system: false },
  { key: 'Europe/Berlin', utc_offset: '+01:00', system: false },
  { key: 'Europe/London', utc_offset: '+00:00', system: false },
  { key: 'Europe/Moscow', utc_offset: '+03:00', system: false },
  { key: 'Europe/Paris', utc_offset: '+01:00', system: false },
  { key: 'Pacific/Auckland', utc_offset: '+12:00', system: false },
  { key: 'UTC', utc_offset: '+00:00', system: true },
];

/* Registre d'effets — miroir minimal de ballistix/effects.py::EFFECTS
   (ids, libellés, params : type/bornes/défauts + paramètre de cycle). */
const MOCK_EFFECTS = [
  {
    id: 'incandescence', label: 'Incandescence', cycle_param: 'cycle_seconds',
    params: [
      { id: 'cycle_seconds', label: 'Durée de cycle (s)', type: 'float', default: 2.0, min: 0.2, max: 30.0 },
      { id: 'min_brightness', label: 'Luminosité minimale', type: 'float', default: 0.30, min: 0.0, max: 1.0 },
      { id: 'max_brightness', label: 'Luminosité maximale', type: 'float', default: 1.0, min: 0.0, max: 1.0 },
      { id: 'sparkle', label: 'Scintillement', type: 'float', default: 0.25, min: 0.0, max: 1.0 },
      { id: 'seed', label: 'Graine aléatoire', type: 'int', default: 0, min: 0, max: 2147483647 },
    ],
  },
  {
    id: 'rainbow', label: 'Rainbow', cycle_param: 'period_seconds',
    params: [
      { id: 'period_seconds', label: 'Période (s)', type: 'float', default: 6.0, min: 0.5, max: 60.0 },
      { id: 'hue_spread', label: 'Étalement des teintes', type: 'float', default: 1.0, min: 0.0, max: 2.0 },
    ],
  },
];

/** Catalogue exposé par /api/animation/effects (effet factice ?anim=fake). */
function effectsForRequest() {
  const list = MOCK_EFFECTS.map((e) => ({
    id: e.id, label: e.label, params: e.params.map((spec) => Object.assign({}, spec)),
  }));
  if (S.animParam === 'fake') {
    // Effet que le « backend » ne connaît pas : sert à prouver la gestion du 400.
    list.push({ id: 'pulse_fake', label: 'Pulse (factice)', params: [] });
  }
  return list;
}

/** Effet RÉELLEMENT connu du backend mocké (le factice n'en est pas un). */
function mockEffectById(id) {
  return MOCK_EFFECTS.find((e) => e.id === id) || null;
}

function normalizeMockParams(effect, raw) {
  const src = (raw && typeof raw === 'object') ? raw : {};
  const out = {};
  effect.params.forEach((spec) => {
    let v = src[spec.id] !== undefined ? src[spec.id] : spec.default;
    v = spec.type === 'int' ? parseInt(v, 10) : parseFloat(v);
    if (!isFinite(v)) v = spec.default;
    v = Math.max(spec.min, Math.min(spec.max, v));
    out[spec.id] = v;
  });
  return out;
}

function mockCycle(effect, params, speed) {
  const base = params[effect.cycle_param];
  const s = Number(speed) > 0 ? Number(speed) : 1;
  return Math.round((base / s) * 10000) / 10000;
}

/** Section `codi6` par défaut — miroir de ballistix/config.py:DEFAULT_CONFIG.
   4 connecteurs câblés (18 LED chacun) + 2 libres (0 LED), quota 192.
   Modèle d'effet « PALETTE × ANIMATION » (firmware 2.0.0). */
function codi6DefaultSection() {
  const effect = (anim) => ({
    anim: anim, palette: 'uni', colors: [[255, 80, 0], [255, 0, 0]],
    speed: 50, brightness: 60, direction: 'fwd', depth: 30,
  });
  const labels = ['Connecteur 1', 'Connecteur 2', 'Connecteur 3',
    'Connecteur 4', 'Connecteur 5', 'Connecteur 6'];
  const pins = [6, 5, 3, 9, null, null];
  const channels = labels.map((label, i) => ({
    id: i + 1, label: label, pin: pins[i], wired: i < 4,
    leds: i < 4 ? 18 : 0,
    effect: effect(i < 4 ? 'incandescence' : 'off'),
  }));
  return {
    enabled: true, port: null, baudrate: 115200,
    device: { max_channels: 6, max_total_leds: 192,
              max_leds_per_channel: 90, fps: 25 },
    channels: channels,
  };
}

/** Migration des anciens effets monolithiques → [anim, palette]. */
const CODI6_LEGACY_EFFECTS_MOCK = {
  off: ['off', 'uni'],
  static: ['static', 'uni'],
  rainbow: ['scroll', 'arcenciel'],
  breathe: ['pulse', 'uni'],
  chase: ['scroll', 'deux'],
  fire: ['incandescence', 'uni'],
};

/** Normalisation minimale (miroir de config.normalize_codi6). */
function normalizeCodi6Mock(section) {
  const src = (section && typeof section === 'object') ? section : {};
  const defaults = codi6DefaultSection();
  const device = Object.assign({}, defaults.device, src.device || {});
  const maxLeds = Number(device.max_leds_per_channel) || 90;
  const quota = Number(device.max_total_leds) || 192;
  const incoming = {};
  (Array.isArray(src.channels) ? src.channels : []).forEach((ch, i) => {
    if (!ch || typeof ch !== 'object') return;
    const id = parseInt(ch.id, 10) || (i + 1);
    if (id >= 1 && id <= 6 && !incoming[id]) incoming[id] = ch;
  });
  const anims = ['off', 'static', 'pulse', 'incandescence', 'scroll'];
  const palettes = ['uni', 'deux', 'degrade', 'arcenciel', 'feu'];
  const clamp = (v, lo, hi, d) => {
    const n = parseInt(v, 10);
    return Number.isFinite(n) ? Math.max(lo, Math.min(hi, n)) : d;
  };
  const triplet = (v, fb) => [0, 1, 2].map((i) =>
    clamp(Array.isArray(v) ? v[i] : fb[i], 0, 255, fb[i]));
  const normalizeEffect = (eff) => {
    const src2 = (eff && typeof eff === 'object') ? eff : {};
    let anim = src2.anim;
    let palette = src2.palette;
    if (anims.indexOf(anim) === -1) {
      const legacy = CODI6_LEGACY_EFFECTS_MOCK[src2.mode];
      if (legacy) {
        anim = legacy[0];
        if (palettes.indexOf(palette) === -1) palette = legacy[1];
      } else {
        anim = 'off';
      }
    }
    if (palettes.indexOf(palette) === -1) palette = 'uni';
    const colors = (Array.isArray(src2.colors) && src2.colors.length)
      ? [triplet(src2.colors[0], [255, 80, 0]),
        triplet(src2.colors[1] || src2.colors[0], [255, 0, 0])]
      : [triplet(src2.color, [255, 80, 0]), triplet(src2.color2, [255, 0, 0])];
    return {
      anim: anim,
      palette: palette,
      colors: colors,
      speed: clamp(src2.speed, 0, 100, 50),
      brightness: clamp(src2.brightness, 0, 100, 60),
      direction: ['fwd', 'rev', 'bounce'].indexOf(src2.direction) !== -1
        ? src2.direction : 'fwd',
      depth: clamp(src2.depth, 0, 100, 30),
    };
  };
  // Libellé : miroir de config.normalize_codi6_label (espaces normalisés,
  // borne 48, repli sur le libellé par défaut du canal s'il est vide).
  const labelMax = 48;
  const normalizeLabel = (value, fb) => {
    if (typeof value !== 'string') return fb;
    const text = value.replace(/\s+/g, ' ').trim();
    if (!text) return fb;
    return text.slice(0, labelMax).trim() || fb;
  };
  let remaining = quota;
  const channels = [];
  for (let id = 1; id <= 6; id++) {
    const fb = defaults.channels[id - 1];
    const entry = incoming[id] || {};
    const wired = entry.wired === undefined ? fb.wired : !!entry.wired;
    const eff = Object.assign({}, fb.effect, entry.effect || {});
    let leds = wired ? clamp(entry.leds, 0, maxLeds, fb.leds) : 0;
    leds = Math.max(0, Math.min(leds, remaining));
    remaining -= leds;
    channels.push({
      id: id,
      label: normalizeLabel(entry.label, fb.label),
      pin: wired ? (entry.pin === undefined ? fb.pin : entry.pin) : null,
      wired: wired,
      leds: leds,
      effect: normalizeEffect(eff),
    });
  }
  return {
    enabled: src.enabled === undefined ? true : !!src.enabled,
    port: src.port === undefined ? null : src.port,
    baudrate: 115200,
    device: device,
    channels: channels,
  };
}

/** Section `aura` par défaut — miroir de ballistix/config.py:DEFAULT_CONFIG.
   Topologie : 1 canal ARGB · 8 LED soudées · 2 headers 12 V (lue sur EC B0). */
function auraDefaultSection() {
  return {
    enabled: true,
    device: { vid: '0b05', pid: '18f3', hidraw: null },
    board: 'ASUS TUF Gaming X570-PLUS',
    firmware: 'AULA3-6K75-0109',
    mode: 'static',
    color: [255, 0, 0],
    speed: 50,
    brightness: 100,
    zones: [
      { id: 0, key: 'mb-board', kind: 'board',
        label: 'LED soudées (+ headers RGB 12V)', on: true, color: [255, 0, 0] },
      { id: 1, key: 'mb-argb1', kind: 'argb', label: 'Header ARGB Gen2',
        on: false, color: [0, 0, 0], leds: 0 },
    ],
    topology: { argb_channels: 1, onboard_leds: 8,
                rgb12v_headers: 2, mainboard_leds: 10 },
    commit_nvram: false,
  };
}

/** Normalisation minimale (miroir de config.normalize_aura). */
function normalizeAuraMock(section) {
  const src = (section && typeof section === 'object') ? section : {};
  const def = auraDefaultSection();
  const clamp = (v, lo, hi, d) => {
    const n = parseInt(v, 10);
    return Number.isFinite(n) ? Math.max(lo, Math.min(hi, n)) : d;
  };
  const triplet = (v, fb) => [0, 1, 2].map((i) =>
    clamp(Array.isArray(v) ? v[i] : fb[i], 0, 255, fb[i]));
  const modes = ['off', 'static', 'breathing', 'cycle', 'rainbow'];
  const topology = (src.topology && typeof src.topology === 'object')
    ? {
      argb_channels: clamp(src.topology.argb_channels, 0, 8, 0),
      onboard_leds: clamp(src.topology.onboard_leds, 0, 1024, 0),
      rgb12v_headers: clamp(src.topology.rgb12v_headers, 0, 1024, 0),
      mainboard_leds: clamp(src.topology.mainboard_leds, 0, 1024, 0),
    } : null;
  const incoming = {};
  (Array.isArray(src.zones) ? src.zones : []).forEach((z, i) => {
    if (!z || typeof z !== 'object') return;
    const id = clamp(z.id, 0, 8, i);
    if (!incoming[id]) incoming[id] = z;
  });
  let highest = Math.max(1, ...Object.keys(incoming).map((k) => Number(k)));
  if (topology) highest = Math.max(highest, topology.argb_channels);
  const zones = [];
  for (let id = 0; id <= highest; id++) {
    const fb = def.zones[id] || { id: id, key: 'mb-argb' + id, kind: 'argb',
      label: 'Header ARGB ' + id, on: false, color: [0, 0, 0], leds: 0 };
    const z = incoming[id] || {};
    const zone = {
      id: id,
      key: typeof z.key === 'string' && z.key ? z.key : fb.key,
      kind: id === 0 ? 'board' : 'argb',
      label: typeof z.label === 'string' && z.label ? z.label : fb.label,
      on: z.on === undefined ? !!fb.on : !!z.on,
      color: triplet(z.color, id === 0 ? [255, 0, 0] : [0, 0, 0]),
    };
    if (id !== 0) zone.leds = clamp(z.leds, 0, 500, 0);
    zones.push(zone);
  }
  const dev = (src.device && typeof src.device === 'object') ? src.device : {};
  return {
    enabled: src.enabled === undefined ? true : !!src.enabled,
    device: {
      vid: '0b05', pid: '18f3',
      hidraw: typeof dev.hidraw === 'string' && dev.hidraw.startsWith('/dev/')
        ? dev.hidraw : null,
    },
    board: typeof src.board === 'string' && src.board ? src.board : def.board,
    firmware: typeof src.firmware === 'string' && src.firmware ? src.firmware : null,
    mode: modes.indexOf(src.mode) !== -1 ? src.mode : 'static',
    color: triplet(src.color, [255, 0, 0]),
    speed: clamp(src.speed, 0, 100, 50),
    brightness: clamp(src.brightness, 0, 100, 100),
    zones: zones,
    topology: topology,
    commit_nvram: !!src.commit_nvram,
  };
}

/** Zones effectives du contrôleur (miroir de ballistix/aura.py:aura_zones). */
function auraZonesMock(section) {
  const topo = section.topology || {};
  const fixed = (topo.onboard_leds || 0) + (topo.rgb12v_headers || 0);
  const ar32 = String(section.firmware || '').indexOf('AULA3-AR32') === 0;
  const out = [];
  let slot = 0;
  if (fixed > 0 || topo.argb_channels === undefined) {
    const zone = section.zones[0] || {};
    const channel = ar32 ? (topo.argb_channels || 0) : 0;
    out.push({
      zone_id: 0, kind: 'board', label: zone.label || 'LED soudées',
      slots: fixed || 1, slot_start: 0, effect_channel: channel,
      address: 'Aura 0b05:18f3 · canal ' + channel,
      includes_12v_headers: topo.rgb12v_headers || 0,
      onboard_leds: topo.onboard_leds === undefined ? null : topo.onboard_leds,
    });
    slot = fixed || 1;
  }
  (topo.argb_channels || 0) && Array.from({ length: topo.argb_channels })
    .forEach((_, i) => {
      const zone = section.zones[i + 1] || {};
      const channel = ar32 ? i : (fixed > 0 ? i + 1 : i);
      out.push({
        zone_id: i + 1, kind: 'argb', label: zone.label || ('Header ARGB ' + (i + 1)),
        slots: 1, slot_start: slot + i, effect_channel: channel,
        address: 'Aura 0b05:18f3 · canal ' + channel,
        includes_12v_headers: 0, onboard_leds: null,
      });
    });
  return out;
}

/** Fusion d'un patch de zones Aura (par id). */
function mergeAuraZones(base, patch) {
  const byId = {};
  (base || []).forEach((z) => { byId[z.id] = JSON.parse(JSON.stringify(z)); });
  (Array.isArray(patch) ? patch : []).forEach((entry) => {
    if (!entry || typeof entry !== 'object') return;
    const id = parseInt(entry.id, 10);
    if (!Number.isFinite(id)) return;
    const target = byId[id] || { id: id };
    Object.keys(entry).forEach((key) => { if (key !== 'id') target[key] = entry[key]; });
    byId[id] = target;
  });
  return Object.keys(byId).map((k) => byId[k]).sort((a, b) => a.id - b.id);
}

/** Fusion d'un patch de canaux (par id, `effect` clé par clé). */
function mergeCodi6Channels(base, patch) {
  const byId = {};
  (base || []).forEach((ch) => { byId[ch.id] = JSON.parse(JSON.stringify(ch)); });
  (Array.isArray(patch) ? patch : []).forEach((entry) => {
    if (!entry || typeof entry !== 'object') return;
    const id = parseInt(entry.id, 10);
    if (!Number.isFinite(id)) return;
    const target = byId[id] || { id: id };
    Object.keys(entry).forEach((key) => {
      if (key === 'id') return;
      if (key === 'effect' && entry.effect && typeof entry.effect === 'object') {
        target.effect = Object.assign({}, target.effect || {}, entry.effect);
      } else {
        target[key] = entry[key];
      }
    });
    byId[id] = target;
  });
  return Object.keys(byId).map((k) => byId[k]).sort((a, b) => a.id - b.id);
}

function freshState() {
  const makeColors = (base) =>
    Array.from({ length: 8 }, (_, i) => [(base[0] + i * 7) & 255, base[1], (base[2] + i * 3) & 255]);
  const sticks = [
    { id: 'stick_0', bus_num: 0, address: 0x30, num_leds: 8,
      brightness: 255, version: 'A1', colors: makeColors([10, 20, 30]) },
    { id: 'stick_1', bus_num: 0, address: 0x31, num_leds: 8,
      brightness: 200, version: 'A1', colors: makeColors([200, 10, 40]) },
  ];
  const codi6 = codi6DefaultSection();
  return {
    sticks,
    saved: savedPayload(sticks, codi6),
    animation: {
      running: false, mode: 'static', effect: null,
      speed: 1.0, framerate: 24, refresh: 20,
      cycle_seconds: null, params: {}, fps: 0, phase: 0,
    },
    lcd: { brightness: 80, orientation: 0, mode: 'liquid' },
    display: { running: false, mode: null, theme: 'data_center',
               palette: 'data_center', layout: 'duo',
               timezone: null,
               options: ['cpu', 'gpu', 'ram', 'vram', 'disks', 'liquid'],
               interval: 10.0 },
    galleryFiles: [],
    codi6: codi6,
    aura: auraDefaultSection(),
    auraIdentify: [],
    codi6Flashes: [],
    codi6FlashFails: false,
    codi6PushFails: false,
    codi6McuMismatch: false,
    themesParam: '3',
    animParam: null,
    tzParam: null,
    krakenMode: null,
    apiCalls: [],
    thumbRequests: [],
    previewGenerations: 0,
  };
}

function savedPayload(sticks, codi6) {
  const colors = {};
  sticks.forEach((s) => { colors[s.id] = s.colors.map((c) => c.slice()); });
  return {
    colors,
    brightness: sticks[0] ? sticks[0].brightness : 255,
    stick_order: sticks.map((s) => `${s.bus_num}:0x${s.address.toString(16)}`),
    // Schéma v4 : `lighting` canonique + miroir legacy `animation`.
    // framerate=24 ≠ défaut front (30) : prouve que le front lit le status.
    lighting: {
      mode: 'static', running: false, speed: 1.0,
      framerate: 24, refresh: 20, params: {},
    },
    animation: { speed: 1.0, framerate: 24, refresh: 20, enabled: false, type: 'static' },
    kraken: {
      lcd: { brightness: 80, orientation: 0, mode: 'liquid' },
      display: { mode: null, theme: 'data_center',
                 palette: 'data_center', layout: 'duo',
                 timezone: null,
                 options: ['cpu', 'gpu', 'ram', 'vram', 'disks', 'liquid'],
                 interval: 10.0 },
    },
    // Référence CODI6 (le boîtier n'a aucun readback : c'est la seule
    // connaissance de l'état de repos).
    codi6: JSON.parse(JSON.stringify(codi6 || codi6DefaultSection())),
    // Référence Aura (carte mère) : même modèle, le contrôleur ne renvoie
    // ni mode ni couleur courants.
    aura: JSON.parse(JSON.stringify(auraDefaultSection())),
  };
}

let S = freshState();

function catalogForRequest() {
  const many = S.themesParam === 'many' || parseInt(S.themesParam, 10) > 5;
  return {
    palettes: many ? REAL_PALETTES.concat(FAKE_PALETTES) : REAL_PALETTES.slice(),
    layouts: many ? REAL_LAYOUTS.concat(FAKE_LAYOUTS) : REAL_LAYOUTS.slice(),
  };
}

function publicStick(s) {
  return {
    id: s.id,
    label: `i2c-${s.bus_num} @ 0x${s.address.toString(16).padStart(2, '0')}`,
    bus_num: s.bus_num,
    address: '0x' + s.address.toString(16),
    version: s.version,
    num_leds: s.num_leds,
    brightness: s.brightness,
  };
}

function json(res, code, obj, headers) {
  const body = Buffer.from(JSON.stringify(obj));
  res.writeHead(code, Object.assign({
    'Content-Type': 'application/json; charset=utf-8',
    'Cache-Control': 'no-store',
    'Content-Length': body.length,
  }, headers || {}));
  res.end(body);
}

function readBody(req) {
  return new Promise((resolve) => {
    const chunks = [];
    req.on('data', (c) => chunks.push(c));
    req.on('end', () => {
      const raw = Buffer.concat(chunks).toString('utf8');
      if (!raw) return resolve({});
      try { resolve(JSON.parse(raw)); } catch (_) { resolve({}); }
    });
  });
}

function logCall(req, urlPath, body) {
  S.apiCalls.push({ method: req.method, path: urlPath, body: body || null, at: Date.now() });
}

/* ── API mockée ─────────────────────────────────────────────── */

async function handleApi(req, res, u) {
  const p = u.pathname;
  const body = (req.method === 'POST' || req.method === 'PUT') ? await readBody(req) : {};
  logCall(req, p, body);
  const m = (re) => p.match(re);

  if (p === '/api/ws-status') return json(res, 200, { websocket: false });

  if (p === '/api/status') return json(res, 200, { sticks: S.sticks.map(publicStick) });

  if (p === '/api/config') {
    const colors = {};
    S.sticks.forEach((s) => { colors[s.id] = s.colors; });
    return json(res, 200, { sticks: S.sticks.map(publicStick), colors });
  }
  if (p === '/api/config' && req.method === 'PUT') return json(res, 200, { status: 'ok' });

  let mm = m(/^\/api\/sticks\/([^/]+)$/);
  if (mm) {
    const s = S.sticks.find((x) => x.id === mm[1]);
    if (!s) return json(res, 404, { detail: 'stick inconnu' });
    return json(res, 200, {
      stick_id: s.id, num_leds: s.num_leds, colors: s.colors,
      brightness: s.brightness, version: s.version, label: publicStick(s).label,
    });
  }
  mm = m(/^\/api\/sticks\/([^/]+)\/colors$/);
  if (mm && req.method === 'PUT') {
    const s = S.sticks.find((x) => x.id === mm[1]);
    if (!s) return json(res, 404, { detail: 'stick inconnu' });
    s.colors = (body.leds || []).map((c) => c.slice());
    return json(res, 200, { status: 'ok', stick_id: s.id });
  }
  mm = m(/^\/api\/sticks\/([^/]+)\/brightness$/);
  if (mm && req.method === 'PUT') {
    const s = S.sticks.find((x) => x.id === mm[1]);
    if (!s) return json(res, 404, { detail: 'stick inconnu' });
    s.brightness = body.level;
    return json(res, 200, { status: 'ok', stick_id: s.id, level: s.brightness });
  }

  if (p === '/api/apply' && req.method === 'POST') return json(res, 200, { status: 'ok' });
  if (p === '/api/rescan' && req.method === 'POST') {
    return json(res, 200, { status: 'ok', sticks: S.sticks.map(publicStick) });
  }

  if (p === '/api/saved') return json(res, 200, S.saved);
  if (p === '/api/save' && req.method === 'POST') {
    // Fige l'état courant + réglages d'affichage/écran.
    const colors = {};
    S.sticks.forEach((s) => { colors[s.id] = s.colors.map((c) => c.slice()); });
    const order = Array.isArray(body.stick_order) && body.stick_order.length
      ? body.stick_order
      : S.sticks.map((s) => `${s.bus_num}:0x${s.address.toString(16)}`);
    S.saved = {
      colors, brightness: S.sticks[0] ? S.sticks[0].brightness : 255,
      stick_order: order,
      // Le mode ET l'état marche/arrêt font partie de la référence (option A) :
      // `animation.enabled` MIRROITE `lighting.running` (plus de false forcé).
      lighting: {
        mode: S.animation.mode, running: S.animation.running,
        speed: S.animation.speed, framerate: S.animation.framerate,
        refresh: S.animation.refresh,
        params: Object.assign({}, S.animation.params),
      },
      animation: {
        speed: S.animation.speed, framerate: S.animation.framerate,
        refresh: S.animation.refresh, enabled: S.animation.running,
        type: S.animation.mode,
      },
      kraken: {
        lcd: Object.assign({}, S.lcd),
        display: Object.assign({}, S.display),
      },
      codi6: JSON.parse(JSON.stringify(S.codi6)),
      aura: JSON.parse(JSON.stringify(S.aura)),
    };
    return json(res, 200, { status: 'ok', reference: S.saved });
  }
  if (p === '/api/restore' && req.method === 'POST') {
    // Ré-applique la référence (best-effort : couleurs + luminosité + réglages).
    S.sticks.forEach((s) => {
      if (S.saved.colors[s.id]) s.colors = S.saved.colors[s.id].map((c) => c.slice());
      s.brightness = S.saved.brightness;
    });
    const light = S.saved.lighting || {
      mode: 'static', running: false, speed: 1.0,
      framerate: 30, refresh: 20, params: {},
    };
    S.animation.running = !!light.running && light.mode !== 'static';
    S.animation.mode = light.mode || 'static';
    S.animation.effect = S.animation.running ? S.animation.mode : null;
    S.animation.speed = light.speed;
    S.animation.framerate = light.framerate;
    S.animation.refresh = light.refresh;
    S.animation.params = Object.assign({}, light.params);
    const restoredEffect = mockEffectById(S.animation.mode);
    S.animation.cycle_seconds = (S.animation.running && restoredEffect)
      ? mockCycle(restoredEffect, S.animation.params, S.animation.speed) : null;
    Object.assign(S.lcd, S.saved.kraken.lcd);
    Object.assign(S.display, S.saved.kraken.display);
    // CODI6 : l'état « courant » (mémoire serveur) revient à la référence.
    if (S.saved.codi6) S.codi6 = JSON.parse(JSON.stringify(S.saved.codi6));
    // Aura : idem (le restore ré-émet 1 à 3 trames côté backend).
    if (S.saved.aura) S.aura = JSON.parse(JSON.stringify(S.saved.aura));
    return json(res, 200, { status: 'ok', reference: S.saved });
  }

  if (p === '/api/animation/effects' && req.method === 'GET') {
    return json(res, 200, effectsForRequest());
  }
  if (p === '/api/animation/status') return json(res, 200, S.animation);
  if (p === '/api/animation/start' && req.method === 'POST') {
    const mode = body.mode !== undefined ? body.mode
      : (body.effect !== undefined ? body.effect : 'incandescence');
    const effect = mockEffectById(mode);
    // Mode inconnu : 400 SANS toucher au moteur courant (contrat backend).
    if (mode !== 'static' && !effect) {
      return json(res, 400, {
        detail: `Mode d'animation inconnu: ${JSON.stringify(mode)}`,
      });
    }
    if (mode === 'static') {
      S.animation.running = false;
      S.animation.mode = 'static';
      S.animation.effect = null;
      S.animation.params = {};
      S.animation.cycle_seconds = null;
    } else {
      if (body.speed !== undefined) S.animation.speed = body.speed;
      if (body.framerate !== undefined) S.animation.framerate = body.framerate;
      if (body.refresh !== undefined) S.animation.refresh = body.refresh;
      S.animation.running = true;
      S.animation.mode = mode;
      S.animation.effect = mode;
      S.animation.params = normalizeMockParams(effect, body.params);
      S.animation.cycle_seconds = mockCycle(
        effect, S.animation.params, S.animation.speed);
    }
    return json(res, 200, Object.assign({ status: 'ok' }, S.animation));
  }
  if (p === '/api/animation/stop' && req.method === 'POST') {
    S.animation.running = false;
    S.animation.mode = 'static';
    S.animation.effect = null;
    S.animation.params = {};
    S.animation.cycle_seconds = null;
    return json(res, 200, Object.assign({ status: 'ok' }, S.animation));
  }
  if (p === '/api/animation/update' && req.method === 'POST') {
    if (body.speed !== undefined) S.animation.speed = body.speed;
    if (body.framerate !== undefined) S.animation.framerate = body.framerate;
    if (body.refresh !== undefined) S.animation.refresh = body.refresh;
    const effect = mockEffectById(S.animation.mode);
    S.animation.cycle_seconds = (S.animation.running && effect)
      ? mockCycle(effect, S.animation.params, S.animation.speed) : null;
    return json(res, 200, Object.assign({ status: 'ok' }, S.animation));
  }
  if (p === '/api/animation/speed' && req.method === 'POST') {
    S.animation.speed = body.speed;
    const effect = mockEffectById(S.animation.mode);
    if (S.animation.running && effect) {
      S.animation.cycle_seconds = mockCycle(
        effect, S.animation.params, S.animation.speed);
    }
    return json(res, 200, { status: 'ok', speed: S.animation.speed });
  }
  if (p === '/api/animation/refresh' && req.method === 'POST') {
    S.animation.refresh = body.rate;
    return json(res, 200, { status: 'ok', rate: S.animation.refresh });
  }

  if (p === '/api/kraken/status') {
    if (S.krakenMode === 'nodevice') {
      // Aucun device : le serveur remonte la raison réelle (ici un binaire
      // muet) — le front doit l'afficher au lieu du message générique.
      return json(res, 200, {
        available: true, detected: false, devices: [], status: {},
        status_ok: false, status_missing: [], status_source: 'text',
        status_raw: '',
        error: "krakenctl list n'a renvoyé aucun périphérique " +
               '(code 0, sortie vide) ; repli liquidctl : ' +
               'liquidctl introuvable dans le PATH',
      });
    }
    if (S.krakenMode === 'empty') {
      // Statut « illisible » (le bug vécu) : tirets + diagnostic côté front.
      return json(res, 200, {
        available: true, detected: true,
        devices: ['Device #0: NZXT Kraken Z (Z53, Z63 or Z73)',
                  'Device #1: ASUS Aura LED Controller'],
        status: {},
        status_ok: true,
        status_missing: ['liquid_temperature', 'pump_speed', 'fan_speed'],
        status_source: 'text',
        status_raw: 'NZXT Kraken Z (Z53, Z63 or Z73)\n' +
                    '├── Liquid temperature  N/A\n' +
                    '├── Fan speed           N/A\n' +
                    '└── Pump speed          N/A',
        error: 'Sortie liquidctl non reconnue : aucune valeur extraite ' +
               '(source=text) — voir la sortie brute',
      });
    }
    return json(res, 200, {
      available: true, detected: true, devices: ['NZXT Kraken Z53'],
      status: { liquid_temperature: 32.4, pump_speed: 2100, fan_speed: 1200 },
      status_ok: true, status_missing: [], status_source: 'text',
      status_raw: '', error: null,
    });
  }
  if (p === '/api/kraken/initialize' && req.method === 'POST') return json(res, 200, { ok: true });
  if (p === '/api/kraken/lcd/settings') return json(res, 200, S.lcd);
  if (p === '/api/kraken/lcd/brightness' && req.method === 'POST') {
    S.lcd.brightness = body.value;
    return json(res, 200, { ok: true, message: 'ok', error: null });
  }
  if (p === '/api/kraken/lcd/orientation' && req.method === 'POST') {
    S.lcd.orientation = body.value;
    return json(res, 200, { ok: true, message: 'ok', error: null });
  }
  if (p === '/api/kraken/lcd/mode' && req.method === 'POST') {
    S.lcd.mode = body.mode;
    return json(res, 200, { ok: true, message: 'ok', error: null });
  }
  if (p === '/api/kraken/lcd/image' && req.method === 'POST') {
    return json(res, 200, { ok: true, message: 'ok', error: null, path: '/tmp/screen.png' });
  }

  if (p === '/api/kraken/display/status') {
    return json(res, 200, {
      running: S.display.running,
      mode: S.display.mode,
      theme: S.display.palette || S.display.theme,
      palette: S.display.palette,
      layout: S.display.layout,
      timezone: S.display.timezone,
      options: S.display.options,
      interval: S.display.interval,
    });
  }
  if (p === '/api/kraken/timezones' && req.method === 'GET') {
    if (S.tzParam === 'empty') {
      // Base tzdata absente simulée : repli réduit côté front (hint visible).
      return json(res, 200, { ok: true, timezones: [], count: 0,
                              fallback: true, system_timezone: 'UTC',
                              system_offset: '+00:00', error: null });
    }
    return json(res, 200, {
      ok: true, timezones: MOCK_TIMEZONES, count: MOCK_TIMEZONES.length,
      fallback: false, system_timezone: 'UTC', system_offset: '+00:00',
      local_option: { key: 'local', label: 'Heure locale du processus' },
      error: null,
    });
  }
  if (p === '/api/kraken/display/update' && req.method === 'POST') {
    if (body.interval !== undefined) S.display.interval = body.interval;
    if (body.theme !== undefined) S.display.theme = body.theme;
    if (body.palette !== undefined) S.display.palette = body.palette;
    if (body.layout !== undefined) S.display.layout = body.layout;
    if (body.options !== undefined) S.display.options = body.options;
    if (body.timezone !== undefined) {
      // Miroir du backend : "local"/"" → null (heure locale du processus).
      S.display.timezone = (!body.timezone || body.timezone === 'local')
        ? null : body.timezone;
    }
    return json(res, 200, Object.assign({ ok: true, restarted: false }, S.display));
  }
  if (p === '/api/kraken/display/stop' && req.method === 'POST') {
    S.display.running = false;
    S.display.mode = null;
    return json(res, 200, { ok: true });
  }
  if (p === '/api/kraken/monitor/start' && req.method === 'POST') {
    S.display.running = true;
    S.display.mode = 'monitor';
    if (body.theme !== undefined) S.display.theme = body.theme;
    if (body.palette !== undefined) S.display.palette = body.palette;
    if (body.layout !== undefined) S.display.layout = body.layout;
    if (body.options !== undefined) S.display.options = body.options;
    if (body.interval !== undefined) S.display.interval = body.interval;
    if (body.timezone !== undefined) {
      S.display.timezone = (!body.timezone || body.timezone === 'local')
        ? null : body.timezone;
    }
    return json(res, 200, { ok: true });
  }
  if (p === '/api/kraken/gallery/start' && req.method === 'POST') {
    S.display.running = true;
    S.display.mode = 'gallery';
    if (body.interval !== undefined) S.display.interval = body.interval;
    return json(res, 200, { ok: true });
  }
  if (p === '/api/kraken/gallery' && req.method === 'GET') {
    return json(res, 200, { ok: true, files: S.galleryFiles, error: null });
  }
  if (p === '/api/kraken/gallery/add' && req.method === 'POST') {
    S.galleryFiles.push({ name: body.filename || 'x.png', size: 10, is_gif: false });
    return json(res, 200, { ok: true, name: body.filename });
  }
  if (p === '/api/kraken/gallery/delete' && req.method === 'POST') {
    return json(res, 200, { ok: true });
  }
  if (p === '/api/kraken/pending') {
    return json(res, 200, { ok: true, screens: [], gallery_added: [],
                            gallery_deleted: [], count: 0, error: null });
  }
  if (p === '/api/kraken/monitor/preview' && req.method === 'POST') {
    S.previewGenerations += 1;
    return json(res, 200, { ok: true, path: '/tmp/monitor_preview.png', error: null });
  }
  if (p === '/api/kraken/monitor/preview.png') {
    return sendFixture(res, 'preview.png', 'image/png', 640, 640);
  }

  /* ── CODI6 (contrôleur ARGB Gelid · Arduino UNO CH340) ──────── */
  if (p === '/api/codi6/status' && req.method === 'GET') {
    return json(res, 200, {
      available: true,
      detected: true,
      port: '/dev/ttyUSB0',
      connected: true,
      firmware: '2.0.0',
      legacy_firmware: false,
      firmware_note: null,
      channels: S.codi6.channels,
      // Readback STATE : le mock simule un boîtier conforme à la mémoire —
      // sauf en mode `?codi6=mismatch` où les ventilos 1-3 sont restés noirs.
      mcu_channels: S.codi6.channels.map((c) => ({
        id: c.id,
        leds: c.leds,
        anim: (S.codi6McuMismatch && c.id <= 3) ? 'off' : c.effect.anim,
        palette: c.effect.palette,
        colors: c.effect.colors,
        speed: c.effect.speed,
        brightness: c.effect.brightness,
        direction: c.effect.direction,
        depth: c.effect.depth,
      })),
      mcu_mismatch: S.codi6McuMismatch ? [1, 2, 3] : [],
      mcu_checked_at: Date.now() / 1000,
      error: null,
    });
  }
  if (p === '/api/codi6/settings' && req.method === 'GET') {
    return json(res, 200, S.codi6);
  }
  if (p === '/api/codi6/apply' && req.method === 'POST') {
    // Miroir du backend : fusion par id + normalisation (bornes, quota) ;
    // la poussée série est acquittée (le mock simule un boîtier connecté).
    let section = JSON.parse(JSON.stringify(S.codi6));
    if (body.device && typeof body.device === 'object') {
      section.device = Object.assign({}, section.device, body.device);
    }
    if (body.fps !== undefined) {
      section.device = Object.assign({}, section.device, { fps: body.fps });
    }
    if (Array.isArray(body.channels)) {
      section.channels = mergeCodi6Channels(section.channels, body.channels);
    }
    S.codi6 = normalizeCodi6Mock(section);
    return json(res, 200, {
      status: 'ok',
      settings: S.codi6,
      push: { ok: true, sent: ['OK'], errors: [], queued: 1, async: false,
              unchanged: false },
    });
  }
  if (p === '/api/codi6/channels' && req.method === 'POST') {
    if (!Array.isArray(body.channels)) {
      return json(res, 400, { detail: "Champ 'channels' (liste) requis" });
    }
    const section = JSON.parse(JSON.stringify(S.codi6));
    section.channels = mergeCodi6Channels(section.channels, body.channels);
    S.codi6 = normalizeCodi6Mock(section);
    return json(res, 200, { status: 'ok', settings: S.codi6,
      push: { ok: true, sent: ['OK'], errors: [], queued: 1 } });
  }
  if (p === '/api/codi6/firmware/info' && req.method === 'GET') {
    return json(res, 200, {
      version: '2.0.0',
      sha256: 'a1b2c3d4e5f60718293a4b5c6d7e8f90a1b2c3d4e5f60718293a4b5c6d7e8f90',
      built_at: '2026-01-02T03:04:05Z',
      built: true,
      ram_bytes: 1450,
      flash_bytes: 12345,
      source_sha256: '55046fcec442142a8059034ac255cb7339977d4623606636fe0ed8631f6bf5fc',
      max_channels: 6,
      max_total_leds: 192,
      max_leds_per_channel: 90,
      memory_model: 'shared_quota',
      protocol_version: '2.0.0',
      board_pins: { ch1: 6, ch2: 5, ch3: 3, ch4: 9, ch5: 10, ch6: 11 },
      path: '/app/firmware/codi6/codi6.info.json',
      hex_present: true,
      hex_path: '/app/firmware/codi6/build/codi6.ino.hex',
      avrdude: '/usr/bin/avrdude',
      error: null,
    });
  }
  if (p === '/api/codi6/firmware/flash' && req.method === 'POST') {
    S.codi6Flashes.push({ at: Date.now(), body: body });
    if (S.codi6FlashFails) {
      return json(res, 200, {
        ok: false, flashed: false, implemented: true, busy: false,
        port: '/dev/ttyUSB0', hex: '/app/firmware/codi6/build/codi6.ino.hex',
        duration_s: 3.2, returncode: 1,
        message: 'Flash impossible : avrdude a échoué (code 1) : ' +
                 'avrdude: stk500_recv(): programmer is not responding',
        error: 'avrdude a échoué (code 1) : ' +
               'avrdude: stk500_recv(): programmer is not responding',
      });
    }
    if (S.codi6PushFails) {
      // Flash réussi, port rouvert, MCU vivant — mais la poussée de l'état
      // post-flash est refusée : le daemon doit renvoyer ok=false et
      // reconnect.error doit être affiché (pas de « ré-appliqué » mensonger).
      const pushErr = 'CH 1 ANIM scroll → ERR BAD_VALUE';
      return json(res, 200, {
        ok: false, flashed: true, implemented: true, busy: false,
        port: '/dev/ttyUSB0', hex: '/app/firmware/codi6/build/codi6.ino.hex',
        duration_s: 4.1, returncode: 0,
        message: "Firmware installé, mais l'état n'a pas pu être ré-appliqué : " + pushErr,
        error: 'firmware flashé mais état non ré-appliqué : ' + pushErr,
        reconnect: { ok: true, connected: true, port: '/dev/ttyUSB0',
                     firmware: '2.0.0', applied: false, error: pushErr,
                     sent: ['GLOBAL FPS 25'], errors: [pushErr] },
      });
    }
    return json(res, 200, {
      ok: true, flashed: true, implemented: true, busy: false,
      port: '/dev/ttyUSB0', hex: '/app/firmware/codi6/build/codi6.ino.hex',
      duration_s: 4.5, returncode: 0,
      message: 'Firmware 2.0.0 installé (12345 octets) en 4.5 s',
      error: null,
      reconnect: { ok: true, connected: true, port: '/dev/ttyUSB0',
                   firmware: '2.0.0', error: null },
    });
  }

  /* ── Aura (contrôleur ASUS de la carte mère · HID 0b05:18f3) ── */
  if (p === '/api/aura/status' && req.method === 'GET') {
    const zones = auraZonesMock(S.aura);
    return json(res, 200, {
      available: true,
      detected: true,
      hidraw: '/dev/hidraw3',
      hidraw_source: 'probe',
      firmware: S.aura.firmware,
      topology: S.aura.topology,
      topology_source: S.aura.topology ? 'hidraw' : null,
      candidates: [
        { node: '/dev/hidraw3', name: 'ASUS AURA LED Controller',
          interface: 'input2', hid_id: '0003:00000B05:000018F3' },
        { node: '/dev/hidraw4', name: 'ASUS AURA LED Controller',
          interface: 'input3', hid_id: '0003:00000B05:000018F3' },
      ],
      probed: [
        { node: '/dev/hidraw3', is_aura: true, responded: true, error: null },
        { node: '/dev/hidraw4', is_aura: false, responded: false,
          error: 'écriture refusée sur /dev/hidraw4 : EIO' },
      ],
      zones: zones,
      board: S.aura.board,
      mode: S.aura.mode,
      commit_nvram: !!S.aura.commit_nvram,
      limits: { dynamic_modes_are_global: true, no_readback: true },
      last_push: null,
      error: null,
    });
  }
  if (p === '/api/aura/settings' && req.method === 'GET') {
    return json(res, 200, S.aura);
  }
  if (p === '/api/aura/zones' && req.method === 'GET') {
    return json(res, 200, { zones: auraZonesMock(S.aura) });
  }
  if (p === '/api/aura/apply' && req.method === 'POST') {
    const section = JSON.parse(JSON.stringify(S.aura));
    ['mode', 'color', 'speed', 'brightness', 'commit_nvram', 'board',
      'firmware', 'topology'].forEach((key) => {
      if (body[key] !== undefined) section[key] = body[key];
    });
    if (body.device && typeof body.device === 'object') {
      section.device = Object.assign({}, section.device, body.device);
    }
    if (Array.isArray(body.zones)) {
      section.zones = mergeAuraZones(section.zones, body.zones);
    }
    const before = JSON.stringify(S.aura);
    S.aura = normalizeAuraMock(section);
    const unchanged = JSON.stringify(S.aura) === before;
    return json(res, 200, {
      status: 'ok',
      settings: S.aura,
      push: {
        ok: true, written: unchanged ? 0 : 2, sent: [], errors: [],
        acknowledged: false, unchanged: unchanged, queued: unchanged ? 0 : 2,
        async: false, hidraw: '/dev/hidraw3',
      },
    });
  }
  if (p === '/api/aura/identify' && req.method === 'POST') {
    const zoneId = parseInt(body.zone_id, 10);
    const zones = S.aura.zones || [];
    if (!Number.isFinite(zoneId) || zoneId < 0 || zoneId >= zones.length) {
      return json(res, 400, { detail: 'zone ' + body.zone_id + ' inconnue du contrôleur' });
    }
    S.auraIdentify.push({ at: Date.now(), zone_id: zoneId });
    return json(res, 200, {
      ok: true, zone_id: zoneId, seconds: 8.0, written: 2, errors: [],
      error: null, acknowledged: false,
    });
  }

  if (p === '/api/kraken/themes' && req.method === 'GET') {
    const cat = catalogForRequest();
    const themes = cat.palettes.map((x) => ({
      key: x.key, label: x.label, subtitle: x.subtitle, default: !!x.default,
    }));
    return json(res, 200, {
      ok: true, themes, palettes: cat.palettes, layouts: cat.layouts,
      count: themes.length, palette_count: cat.palettes.length,
      layout_count: cat.layouts.length, error: null,
    });
  }
  if (p === '/api/kraken/palettes' && req.method === 'GET') {
    const cat = catalogForRequest();
    return json(res, 200, { ok: true, palettes: cat.palettes,
                            count: cat.palettes.length, error: null });
  }
  if (p === '/api/kraken/layouts' && req.method === 'GET') {
    const cat = catalogForRequest();
    return json(res, 200, { ok: true, layouts: cat.layouts,
                            count: cat.layouts.length, error: null });
  }
  // Vignettes génériques palette/disposition (mêmes clés disjointes).
  mm = m(/^\/api\/kraken\/(?:themes|palettes)\/([^/]+)\/thumb\.png$/);
  if (mm) {
    const key = decodeURIComponent(mm[1]);
    const cat = catalogForRequest();
    if (!cat.palettes.some((x) => x.key === key)) {
      return json(res, 404, { detail: `Palette ou disposition inconnue : ${key}` });
    }
    S.thumbRequests.push({ key, kind: 'palette', at: Date.now() });
    return sendFixture(res, `${key}.png`, 'image/png', 150, 150);
  }
  mm = m(/^\/api\/kraken\/layouts\/([^/]+)\/thumb\.png$/);
  if (mm) {
    const key = decodeURIComponent(mm[1]);
    const cat = catalogForRequest();
    if (!cat.layouts.some((x) => x.key === key)) {
      return json(res, 404, { detail: `Palette ou disposition inconnue : ${key}` });
    }
    S.thumbRequests.push({ key, kind: 'layout', at: Date.now() });
    return sendFixture(res, `layout-${key}.png`, 'image/png', 150, 150);
  }

  return json(res, 404, { detail: `route mock inconnue : ${req.method} ${p}` });
}

function sendFixture(res, name, type, w, h) {
  const file = path.join(FIXTURES, name);
  const data = fs.existsSync(file) ? fs.readFileSync(file) : PNG_1x1;
  res.writeHead(200, {
    'Content-Type': type,
    'Content-Length': data.length,
    'Cache-Control': 'public, max-age=3600',
  });
  res.end(data);
}

/* ── Statique + injection des scripts ───────────────────────── */

const MIME = {
  '.html': 'text/html; charset=utf-8',
  '.js': 'application/javascript; charset=utf-8',
  '.css': 'text/css; charset=utf-8',
  '.json': 'application/json; charset=utf-8',
  '.png': 'image/png',
  '.svg': 'image/svg+xml',
  '.ico': 'image/x-icon',
  '.woff2': 'font/woff2',
};

function serveStatic(req, res, u) {
  let rel = u.pathname === '/' ? '/index.html' : u.pathname;
  let file = path.join(STATIC_DIR, rel);
  if (!file.startsWith(STATIC_DIR)) return json(res, 403, { detail: 'hors static' });
  if (!fs.existsSync(file) || fs.statSync(file).isDirectory()) {
    return json(res, 404, { detail: 'fichier introuvable' });
  }
  const ext = path.extname(file);
  if (ext === '.html') {
    // Mémorise le paramètre ?themes= pour /api/kraken/themes.
    const themesParam = u.searchParams.get('themes');
    if (themesParam) S.themesParam = themesParam;
    // Mémorise ?anim=fake : ajoute un effet factice au catalogue pour
    // prouver que le front gère proprement un 400 « mode inconnu ».
    const animParam = u.searchParams.get('anim');
    if (animParam) S.animParam = animParam;
    // Mémorise ?kraken=empty pour /api/kraken/status.
    const krakenParam = u.searchParams.get('kraken');
    if (krakenParam) S.krakenMode = krakenParam;
    // Mémorise ?tz=empty : catalogue de fuseaux vide (repli front).
    const tzParam = u.searchParams.get('tz');
    if (tzParam) S.tzParam = tzParam;
    // Mémorise ?codi6=flashfail : simule un échec avrdude au flash.
    // ?codi6=pushfail : flash OK mais poussée de l'état post-flash en échec
    // (le port est rouvert, le MCU répond — c'est la poussée qui est refusée).
    const codi6Param = u.searchParams.get('codi6');
    if (codi6Param) {
      S.codi6FlashFails = codi6Param === 'flashfail';
      S.codi6PushFails = codi6Param === 'pushfail';
      S.codi6McuMismatch = codi6Param === 'mismatch';
    }
    let html = fs.readFileSync(file, 'utf8');
    html = html.replace('</head>',
      '<script src="/__test.js"></script></head>');
    html = html.replace('</body>',
      '<script src="/__helper.js"></script></body>');
    const body = Buffer.from(html);
    res.writeHead(200, { 'Content-Type': MIME['.html'], 'Content-Length': body.length });
    return res.end(body);
  }
  const data = fs.readFileSync(file);
  res.writeHead(200, {
    'Content-Type': MIME[ext] || 'application/octet-stream',
    'Content-Length': data.length,
    'Cache-Control': 'no-store',
  });
  res.end(data);
}

const helperJs = `
/* Helper harnais : applique ?tab= et ?pack= une fois l'app prête. */
(function () {
  if (!location.search) return;
  const params = new URLSearchParams(location.search);
  const tab = params.get('tab');
  const pack = params.get('pack');
  if (!tab && !pack) return;
  async function ready() {
    for (let i = 0; i < 200 && !window.__appReady; i++) {
      await new Promise((r) => setTimeout(r, 50));
    }
    if (pack && window.BxRGBPacks) window.BxRGBPacks.apply(pack);
    if (tab) {
      const btn = document.querySelector('.tab-btn[data-tab="' + tab + '"]');
      if (btn) btn.click();
    }
  }
  window.addEventListener('load', ready);
})();
`;

/* ── Serveur ────────────────────────────────────────────────── */

const server = http.createServer((req, res) => {
  const u = new URL(req.url, 'http://127.0.0.1');
  if (u.pathname === '/__stats') {
    return json(res, 200, {
      apiCalls: S.apiCalls,
      thumbRequests: S.thumbRequests,
      previewGenerations: S.previewGenerations,
      themesParam: S.themesParam,
      codi6Flashes: S.codi6Flashes,
      auraIdentify: S.auraIdentify,
    });
  }
  if (u.pathname === '/__test.js') {
    const data = fs.readFileSync(path.join(__dirname, 'test.js'));
    res.writeHead(200, { 'Content-Type': MIME['.js'], 'Content-Length': data.length });
    return res.end(data);
  }
  if (u.pathname === '/__helper.js') {
    const data = Buffer.from(helperJs);
    res.writeHead(200, { 'Content-Type': MIME['.js'], 'Content-Length': data.length });
    return res.end(data);
  }
  if (u.pathname.startsWith('/api/')) {
    handleApi(req, res, u).catch((err) => json(res, 500, { detail: String(err) }));
    return;
  }
  serveStatic(req, res, u);
});

server.listen(PORT, '127.0.0.1', () => {
  console.log(`harnais BxRGB prêt : http://127.0.0.1:${PORT} (static=${STATIC_DIR})`);
});
