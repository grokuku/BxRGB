/**
 * Assertions du harnais BxRGB (?test=1|save|save2|kraken|kraken-empty|kraken-nodevice|themes|anim|anim2|timezone).
 * Injecté en <head> par server.js AVANT app.js pour :
 *   - collecter les erreurs JS dès le premier script ;
 *   - capter le log « Ballistix RGB Controller prêt » (window.__appReady).
 * Le résultat final est écrit dans <pre id="__result"> (dump-dom).
 * anim : hot-swap des modes, dirty/Save/Cancel avec animation, vitesse en
 * temps réel, gestion du 400. anim2 : « F5 », réhydratation sans faux dirty.
 */
(function () {
  'use strict';

  const params = new URLSearchParams(location.search);
  const mode = params.get('test');
  window.__bxErrors = [];
  window.addEventListener('error', (e) =>
    window.__bxErrors.push('error: ' + (e.message || e.type || e)));
  window.addEventListener('unhandledrejection', (e) => {
    const r = e.reason;
    window.__bxErrors.push('rejection: ' + (r && r.message ? r.message : String(r)));
  });

  const origLog = console.log.bind(console);
  console.log = function (...args) {
    try {
      if (String(args[0]).indexOf('Ballistix RGB Controller prêt') !== -1) {
        window.__appReady = true;
      }
    } catch (_) { /* jamais bloquant */ }
    return origLog(...args);
  };

  if (!mode) return;

  const results = [];
  function check(name, cond, extra) {
    results.push({
      name: name,
      pass: !!cond,
      extra: extra === undefined ? undefined : String(extra),
    });
  }
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  async function waitFor(fn, timeout = 8000, step = 40) {
    const t0 = Date.now();
    while (Date.now() - t0 < timeout) {
      try { if (fn()) return true; } catch (_) { /* retente */ }
      await sleep(step);
    }
    return false;
  }
  async function stats() {
    const r = await fetch('/__stats');
    return r.json();
  }
  function calls(state, path) {
    return state.apiCalls.filter((c) => c.path === path);
  }

  function finish() {
    const pass = results.filter((r) => r.pass).length;
    const payload = {
      mode: mode,
      pass: pass,
      total: results.length,
      failures: results.filter((r) => !r.pass),
      jsErrors: window.__bxErrors,
    };
    const pre = document.createElement('pre');
    pre.id = '__result';
    pre.textContent = JSON.stringify(payload, null, 2);
    document.body.appendChild(pre);
    origLog('RESULT ' + mode + ' ' + pass + '/' + results.length);
  }

  /* ═══════════════════ ?test=1 — socle ═══════════════════ */
  async function suiteBase() {
    check('app prête', window.__appReady === true);
    check('2 barrettes rendues', document.querySelectorAll('.dnd-stick').length === 2);
    check('4 slots DnD', document.querySelectorAll('.dnd-slot').length === 4);
    check('connexion REST (mock sans WS)',
      document.getElementById('connection-mode').textContent.indexOf('REST') !== -1);
    check('statut connecté affiché',
      document.getElementById('status-text').textContent.trim().length > 0);
    check('palette rapide peuplée',
      document.querySelectorAll('#quick-colors button, #quick-colors .quick-color-btn').length > 0);
    check('onglets = 4', document.querySelectorAll('.tab-btn').length === 4);

    const st = await stats();
    check('GET /status appelé', calls(st, '/api/status').length >= 1);
    check('GET /saved appelé', calls(st, '/api/saved').length >= 1);
    check('GET /kraken/status appelé', calls(st, '/api/kraken/status').length >= 1);
    check('GET /ws-status appelé', calls(st, '/api/ws-status').length >= 1);

    // Onglet Kraken
    document.querySelector('.tab-btn[data-tab="kraken"]').click();
    await sleep(120);
    check('onglet Kraken actif', document.getElementById('tab-kraken').classList.contains('active'));
    await waitFor(() => document.getElementById('kraken-badge').textContent.indexOf('Détecté') !== -1, 3000);
    check('Kraken détecté', document.getElementById('kraken-badge').textContent.indexOf('Détecté') !== -1);
    check('contrôles Kraken actifs', document.getElementById('kraken-btn-monitor').disabled === false);
    check('température liquide affichée',
      document.getElementById('kraken-status').textContent.indexOf('32.4') !== -1);

    // Thèmes UI (packs) — noms complets « bxrgb-* » attendus par apply().
    check('BxRGBPacks expose 4 packs',
      !!(window.BxRGBPacks && window.BxRGBPacks.list && window.BxRGBPacks.list().length === 4));
    window.BxRGBPacks.apply('bxrgb-clair');
    await sleep(80);
    check('pack clair appliqué',
      document.documentElement.getAttribute('data-pack') === 'clair',
      document.documentElement.getAttribute('data-pack'));
    window.BxRGBPacks.apply('bxrgb-neon');
    await sleep(80);
    check('retour pack néon',
      document.documentElement.getAttribute('data-pack') === 'neon');
  }

  /* ═══════════════ ?test=save — modèle Save/Cancel ═══════════════ */
  async function suiteSave() {
    await waitFor(() =>
      document.querySelectorAll('#layout-gallery .layout-thumb').length >= 3, 5000);

    check('repos : Enregistrer désactivé', document.getElementById('btn-save').disabled === true);
    check('repos : badge dirty masqué', document.getElementById('dirty-badge').hidden === true);

    // Sélectionne la barrette #1 puis change la luminosité (temps réel).
    document.querySelectorAll('.dnd-stick')[0].click();
    await sleep(60);
    check('barrette sélectionnée', document.querySelectorAll('.dnd-stick.selected').length === 1);
    const slider = document.getElementById('brightness-slider');
    slider.value = '111';
    slider.dispatchEvent(new Event('input', { bubbles: true }));
    await waitFor(() => document.getElementById('btn-save').disabled === false, 2500);
    check('modification → Enregistrer actif', document.getElementById('btn-save').disabled === false);
    check('modification → badge dirty visible', document.getElementById('dirty-badge').hidden === false);
    check('PUT luminosité immédiat (temps réel)',
      calls(await stats(), '/api/sticks/stick_0/brightness').length >= 1);

    // Palette LCD : temps réel débouncé.
    document.querySelector('#palette-gallery .palette-card[data-palette="overclock"]').click();
    await sleep(700);
    const updates = calls(await stats(), '/api/kraken/display/update');
    const lastUpdate = updates[updates.length - 1];
    check('palette appliquée en temps réel (display/update)',
      !!lastUpdate && lastUpdate.body && lastUpdate.body.palette === 'overclock',
      lastUpdate && lastUpdate.body && lastUpdate.body.palette);

    // Save fige la référence.
    document.getElementById('btn-save').click();
    await waitFor(() => document.getElementById('btn-save').disabled === true &&
      document.getElementById('dirty-badge').hidden === true, 5000);
    check('Enregistrer → POST /api/save', calls(await stats(), '/api/save').length >= 1);
    check('après save : badge dirty masqué', document.getElementById('dirty-badge').hidden === true);

    // Nouvelle modif → Cancel restaure la référence.
    slider.value = '33';
    slider.dispatchEvent(new Event('input', { bubbles: true }));
    await waitFor(() => document.getElementById('btn-save').disabled === false, 2500);
    check('nouvelle modif → dirty', document.getElementById('btn-save').disabled === false);
    document.getElementById('btn-cancel').click();
    await waitFor(() => document.getElementById('btn-save').disabled === true &&
      document.getElementById('dirty-badge').hidden === true, 6000);
    check('Annuler → POST /api/restore', calls(await stats(), '/api/restore').length >= 1);
    await waitFor(() => slider.value === '111', 4000);
    check('luminosité restaurée (111)', slider.value === '111', slider.value);
    check('palette restaurée (overclock)',
      document.getElementById('palette-key').textContent === 'overclock',
      document.getElementById('palette-key').textContent);
    check('après cancel : badge dirty masqué', document.getElementById('dirty-badge').hidden === true);
  }

  /* ═══════════ ?test=save2 — F5 : hydratation depuis la référence ═══════════ */
  async function suiteSave2() {
    await waitFor(() =>
      document.querySelectorAll('#layout-gallery .layout-thumb').length >= 3, 5000);
    check('palette hydratée depuis la référence (overclock)',
      document.getElementById('palette-key').textContent === 'overclock',
      document.getElementById('palette-key').textContent);
    const selected = document.querySelector('#palette-gallery .palette-card.selected');
    check('carte palette selected = overclock',
      !!selected && selected.dataset.palette === 'overclock');
    check('disposition hydratée (duo)',
      document.getElementById('layout-key').textContent === 'duo',
      document.getElementById('layout-key').textContent);
    check('luminosité hydratée (111)',
      document.getElementById('brightness-slider').value === '111',
      document.getElementById('brightness-slider').value);
    check('repos : Enregistrer désactivé', document.getElementById('btn-save').disabled === true);
    check('repos : badge dirty masqué', document.getElementById('dirty-badge').hidden === true);
    check('capteur CPU coché', document.getElementById('kraken-cpu').checked === true);
    check('capteur liquid coché', document.getElementById('kraken-liquid-temp').checked === true);
    check('intervalle hydraté (10 s)', document.getElementById('kraken-interval').value === '10');
  }

  /* ═══════════ ?test=kraken-empty — statut illisible : diagnostic visible ═══════════ */
  async function suiteKrakenEmpty() {
    document.querySelector('.tab-btn[data-tab="kraken"]').click();
    await waitFor(() =>
      document.getElementById('kraken-badge').textContent.indexOf('Détecté') !== -1, 3000);
    const el = document.getElementById('kraken-status');
    check('badge Détecté (device vu)',
      document.getElementById('kraken-badge').textContent.indexOf('Détecté') !== -1);
    const values = Array.prototype.slice.call(el.querySelectorAll('.kraken-stat-value'));
    check('les 3 valeurs restent en tiret',
      values.length === 3 && values.every((v) => v.textContent.trim() === '—'),
      values.map((v) => v.textContent.trim()).join('|'));
    check('bandeau « statut illisible » affiché',
      el.querySelector('.kraken-status-error') !== null);
    check('cause remontée par le serveur affichée',
      el.textContent.indexOf('Sortie liquidctl non reconnue') !== -1);
    check('commande de diagnostic affichée',
      el.textContent.indexOf('liquidctl --match Kraken status') !== -1);
    const raw = el.querySelector('details.kraken-raw pre');
    check('sortie brute consultable',
      raw !== null && raw.textContent.indexOf('Liquid temperature') !== -1);
    check('contrôles encore actifs (device détecté)',
      document.getElementById('kraken-btn-monitor').disabled === false);
  }
  /* ═══════════ ?test=kraken-nodevice — cause réelle affichée ═══════════ */
  async function suiteKrakenNodevice() {
    document.querySelector('.tab-btn[data-tab="kraken"]').click();
    await waitFor(() =>
      document.getElementById('kraken-badge').textContent.indexOf('Non détecté') !== -1, 3000);
    const el = document.getElementById('kraken-status');
    check('badge « Non détecté »',
      document.getElementById('kraken-badge').textContent.indexOf('Non détecté') !== -1);
    check('message « Aucun périphérique NZXT » affiché',
      el.textContent.indexOf('Aucun périphérique NZXT détecté') !== -1);
    check('cause remontée par le serveur affichée',
      el.textContent.indexOf("krakenctl list n'a renvoyé aucun périphérique") !== -1,
      el.textContent.slice(0, 200));
    check('les deux raisons (native + repli) visibles',
      el.textContent.indexOf('repli liquidctl') !== -1 &&
      el.textContent.indexOf('introuvable dans le PATH') !== -1);
    check('contrôles désactivés (aucun device)',
      document.getElementById('kraken-btn-monitor').disabled === true);
  }
  /* ═══════════ ?test=kraken — temps réel vague 2 ═══════════ */
  async function suiteKraken() {
    document.querySelector('.tab-btn[data-tab="kraken"]').click();
    await waitFor(() =>
      document.querySelectorAll('#layout-gallery .layout-thumb').length >= 3, 5000);
    await waitFor(() =>
      document.getElementById('kraken-badge').textContent.indexOf('Détecté') !== -1, 3000);
    check('statut complet : aucun avertissement affiché',
      document.querySelectorAll('#kraken-status .kraken-status-error').length === 0);
    check('statut complet : pas de note de valeur manquante',
      document.querySelectorAll('#kraken-status .kraken-status-note').length === 0);

    // Capteurs : décocher GPU + liquid → display/update débouncé 400 ms.
    document.getElementById('kraken-gpu').click();
    document.getElementById('kraken-liquid-temp').click();
    await sleep(750);
    let updates = calls(await stats(), '/api/kraken/display/update');
    let last = updates[updates.length - 1];
    check('décocher capteurs → display/update', updates.length >= 1);
    check('options transmises sans gpu/liquid',
      !!last && last.body && Array.isArray(last.body.options) &&
      last.body.options.indexOf('gpu') === -1 &&
      last.body.options.indexOf('liquid') === -1,
      last && last.body && JSON.stringify(last.body.options));

    // Intervalle 2 s.
    const iv = document.getElementById('kraken-interval');
    iv.value = '2';
    iv.dispatchEvent(new Event('input', { bubbles: true }));
    await sleep(750);
    updates = calls(await stats(), '/api/kraken/display/update');
    last = updates[updates.length - 1];
    check('intervalle 2 s transmis', !!last && Number(last.body.interval) === 2,
      last && last.body && last.body.interval);

    // Option « asap ».
    const asap = document.getElementById('kraken-interval-asap');
    asap.checked = true;
    asap.dispatchEvent(new Event('change', { bubbles: true }));
    await sleep(750);
    updates = calls(await stats(), '/api/kraken/display/update');
    last = updates[updates.length - 1];
    check('« asap » transmis', !!last && last.body.interval === 'asap',
      last && last.body && last.body.interval);
    check('slider désactivé en asap', iv.disabled === true);

    // Démarrage monitoring.
    document.getElementById('kraken-btn-monitor').click();
    await waitFor(() => document.getElementById('kraken-btn-stop-display').disabled === false, 3000);
    check('monitoring → bouton Arrêter actif',
      document.getElementById('kraken-btn-stop-display').disabled === false);
    const starts = calls(await stats(), '/api/kraken/monitor/start');
    check('POST monitor/start', starts.length >= 1);
    check('monitor/start porte palette + disposition + options',
      !!starts[starts.length - 1] && !!starts[starts.length - 1].body.palette &&
      !!starts[starts.length - 1].body.layout &&
      Array.isArray(starts[starts.length - 1].body.options));

    // Aperçu manuel 👁.
    const before = (await stats()).previewGenerations;
    document.getElementById('kraken-btn-preview').click();
    await sleep(900);
    check('👁 → POST preview', (await stats()).previewGenerations > before);
    check('aperçu affiché',
      document.getElementById('kraken-preview-img').classList.contains('hidden') === false);
    check('src aperçu = endpoint PNG',
      document.getElementById('kraken-preview-img').src.indexOf('/api/kraken/monitor/preview.png') !== -1);

    // Arrêt.
    document.getElementById('kraken-btn-stop-display').click();
    await waitFor(() => document.getElementById('kraken-btn-stop-display').disabled === true, 3000);
    check('arrêt → bouton Arrêter désactivé',
      document.getElementById('kraken-btn-stop-display').disabled === true);
    check('POST display/stop', calls(await stats(), '/api/kraken/display/stop').length >= 1);
  }

  /* ═══ ?test=themes — deux sélecteurs : palette + disposition ═══ */
  async function suiteThemes() {
    const many = params.get('themes') === 'many';
    const expPalettes = many ? 12 : 5;
    const expLayouts = many ? 6 : 3;
    document.querySelector('.tab-btn[data-tab="kraken"]').click();

    const loaded = await waitFor(() =>
      document.querySelectorAll('#layout-gallery .layout-thumb').length >= 3, 6000);
    check('vignettes de disposition <img> servies', loaded);

    const imgs = Array.prototype.slice.call(
      document.querySelectorAll('#layout-gallery .layout-thumb'));
    check('src = /api/kraken/layouts/{key}/thumb.png',
      imgs.length > 0 && imgs.every((i) =>
        i.getAttribute('src').indexOf('/api/kraken/layouts/') === 0 &&
        i.getAttribute('src').slice(-10) === '/thumb.png'));
    check('loading=lazy + decoding=async',
      imgs.every((i) => i.loading === 'lazy' && i.decoding === 'async'));
    check('simulation CSS retirée après chargement',
      document.querySelectorAll('#layout-gallery .lcd').length === 0);

    const paletteCards = document.querySelectorAll('#palette-gallery .palette-card');
    check('nuancier palette = catalogue',
      paletteCards.length === expPalettes, paletteCards.length);
    check('chaque palette a 6 couleurs',
      Array.from(paletteCards).every((c) =>
        c.querySelectorAll('.palette-swatches i').length === 6));

    const st = await stats();
    check('requêtes de vignettes observées côté serveur',
      st.thumbRequests.length >= Math.min(expLayouts, 8), st.thumbRequests.length);
    check('compteur palettes · dispositions',
      document.getElementById('theme-count').textContent.trim() ===
        expPalettes + ' palettes · ' + expLayouts + ' dispositions',
      document.getElementById('theme-count').textContent.trim());
    check('cartes disposition = catalogue',
      document.querySelectorAll('#layout-gallery .layout-card').length === expLayouts);

    // Sélection palette (non défaut) → temps réel + aperçu + dirty.
    const beforePreview = (await stats()).previewGenerations;
    const palTarget = document.querySelector(
      '#palette-gallery .palette-card[data-palette="graphite"]') || paletteCards[2];
    palTarget.click();
    await sleep(1000);
    check('palette : sélection unique',
      document.querySelectorAll('#palette-gallery .palette-card.selected').length === 1);
    check('badge palette mis à jour',
      document.getElementById('palette-key').textContent === palTarget.dataset.palette,
      document.getElementById('palette-key').textContent);
    check('aperçu rafraîchi (palette)',
      (await stats()).previewGenerations > beforePreview);
    check('display/update porte la palette',
      calls(await stats(), '/api/kraken/display/update')
        .some((c) => c.body && c.body.palette === palTarget.dataset.palette));
    check('dirty alimenté après palette',
      document.getElementById('btn-save').disabled === false &&
      document.getElementById('dirty-badge').hidden === false);

    // Sélection disposition → temps réel + aperçu + dirty.
    const beforeLay = (await stats()).previewGenerations;
    const layCards = document.querySelectorAll('#layout-gallery .layout-card');
    const layTarget = layCards[2] || layCards[1];
    layTarget.click();
    await sleep(1000);
    check('disposition : sélection unique',
      document.querySelectorAll('#layout-gallery .layout-card.selected').length === 1);
    check('badge disposition mis à jour',
      document.getElementById('layout-key').textContent === layTarget.dataset.layout,
      document.getElementById('layout-key').textContent);
    check('aperçu rafraîchi (disposition)',
      (await stats()).previewGenerations > beforeLay);
    check('display/update porte la disposition',
      calls(await stats(), '/api/kraken/display/update')
        .some((c) => c.body && c.body.layout === layTarget.dataset.layout));

    // Cancel restaure palette + disposition de la référence.
    document.getElementById('btn-cancel').click();
    await waitFor(() => document.getElementById('btn-save').disabled === true &&
      document.getElementById('dirty-badge').hidden === true, 6000);
    check('Cancel restaure la palette (data_center)',
      document.getElementById('palette-key').textContent === 'data_center',
      document.getElementById('palette-key').textContent);
    check('Cancel restaure la disposition (duo)',
      document.getElementById('layout-key').textContent === 'duo',
      document.getElementById('layout-key').textContent);

    // Densité / débordement.
    check('page sans débordement horizontal',
      document.documentElement.scrollWidth <= 1440, document.documentElement.scrollWidth);
    check('vignette disposition ≈ 140 px',
      Math.round(document.querySelector('.layout-thumb').getBoundingClientRect().width) === 140,
      Math.round(document.querySelector('.layout-thumb').getBoundingClientRect().width));
    check('pas de requête de vignette inattendue',
      (await stats()).thumbRequests.every((r) => Array.from(
        document.querySelectorAll('#layout-gallery .layout-card'))
        .some((c) => c.dataset.layout === r.key)));

    if (many) {
      const gallery = document.getElementById('palette-gallery');
      check('scroll interne palette disponible',
        gallery.scrollHeight > gallery.clientHeight + 10,
        gallery.scrollHeight + '>' + gallery.clientHeight);
    }
  }

  /* ═══ ?test=anim — refonte du sous-système animations (étape D) ═══ */
  async function suiteAnim() {
    // Catalogue dynamique : la source est GET /api/animation/effects.
    const loaded = await waitFor(() =>
      document.querySelectorAll('#anim-modes .anim-mode-btn').length >= 2, 6000);
    check('boutons de mode générés depuis /animation/effects', loaded);
    const incBtn = document.querySelector('#anim-modes .anim-mode-btn[data-mode="incandescence"]');
    const rainbowBtn = document.querySelector('#anim-modes .anim-mode-btn[data-mode="rainbow"]');
    const fakeBtn = document.querySelector('#anim-modes .anim-mode-btn[data-mode="pulse_fake"]');
    check('libellés issus du registre (Incandescence / Rainbow)',
      !!incBtn && !!rainbowBtn && incBtn.textContent === 'Incandescence' &&
      rainbowBtn.textContent === 'Rainbow',
      incBtn && incBtn.textContent + '|' + (rainbowBtn && rainbowBtn.textContent));
    check('catalogue test : effet factice présent (?anim=fake)', !!fakeBtn);
    check('repos : Stop désactivé', document.getElementById('btn-anim-stop').disabled === true);
    check('repos : aucun mode actif',
      document.querySelectorAll('#anim-modes .anim-mode-btn.active').length === 0);

    // 1) Démarrage incandescence.
    incBtn.click();
    await waitFor(() => document.getElementById('btn-anim-stop').disabled === false, 5000);
    let st = await stats();
    let starts = calls(st, '/api/animation/start');
    check('démarrage → POST /animation/start', starts.length >= 1);
    check('start porte mode=incandescence',
      !!starts[0] && starts[0].body.mode === 'incandescence',
      JSON.stringify(starts[0] && starts[0].body));
    check('start porte le framerate du status (24, non codé en dur)',
      !!starts[0] && Number(starts[0].body.framerate) === 24,
      starts[0] && starts[0].body.framerate);
    check('incandescence active (aria-pressed)',
      incBtn.getAttribute('aria-pressed') === 'true');
    check('libellé dirty exact « Éclairage : Statique → Incandescence (en marche) »',
      await waitFor(() => document.getElementById('dirty-badge').title.indexOf(
        'Éclairage : Statique → Incandescence (en marche)') !== -1, 2500),
      document.getElementById('dirty-badge').title);
    check('moteur en marche : Stop actif',
      document.getElementById('btn-anim-stop').disabled === false);
    check('paramètres d\'effet rendus (détails visibles)',
      document.getElementById('anim-params-wrap').hidden === false);
    check('paramètre cycle_seconds rendu',
      document.querySelector('#anim-params input[data-param-id="cycle_seconds"]') !== null);

    // Paramètre modifié → hot-swap /start avec params (rendu générique).
    const paramInput = document.querySelector(
      '#anim-params input[data-param-id="cycle_seconds"]');
    if (paramInput) {
      paramInput.value = '4';
      paramInput.dispatchEvent(new Event('input', { bubbles: true }));
      paramInput.dispatchEvent(new Event('change', { bubbles: true }));
      await sleep(500);
      st = await stats();
      const paramStarts = calls(st, '/api/animation/start').filter((c) =>
        c.body && c.body.params && Number(c.body.params.cycle_seconds) === 4);
      check('paramètre d\'effet appliqué à chaud (params.cycle_seconds=4)',
        paramStarts.length >= 1, 'starts=' + paramStarts.length);
    } else {
      check('paramètre d\'effet appliqué à chaud (params.cycle_seconds=4)',
        false, 'input param absent');
    }

    // 2) Hot-swap vers Rainbow SANS Stop (symptôme 1).
    rainbowBtn.click();
    await waitFor(() => rainbowBtn.getAttribute('aria-pressed') === 'true', 5000);
    st = await stats();
    starts = calls(st, '/api/animation/start');
    check('hot-swap : nouveau /start sans aucun Stop préalable',
      starts.length >= 2 && calls(st, '/api/animation/stop').length === 0,
      'starts=' + starts.length);
    check('hot-swap porte mode=rainbow',
      !!starts[starts.length - 1] && starts[starts.length - 1].body.mode === 'rainbow',
      JSON.stringify(starts[starts.length - 1] && starts[starts.length - 1].body));
    check('rainbow obtient le badge actif',
      rainbowBtn.getAttribute('aria-pressed') === 'true');
    check('incandescence perd son badge actif',
      incBtn.getAttribute('aria-pressed') === 'false');
    check('boutons de mode jamais désactivés en marche',
      incBtn.disabled === false && rainbowBtn.disabled === false);

    // 3) Dirty + Save avec l'animation (symptôme 2, décision A).
    await waitFor(() => document.getElementById('btn-save').disabled === false, 3000);
    check('animation → Enregistrer actif',
      document.getElementById('btn-save').disabled === false);
    const dirtyBadge = document.getElementById('dirty-badge');
    await waitFor(() => dirtyBadge.title.indexOf('Éclairage') !== -1, 2500);
    check('item d\'éclairage dans le dirty',
      dirtyBadge.title.indexOf('Éclairage') !== -1, dirtyBadge.title);
    await waitFor(() => dirtyBadge.title.indexOf('Rainbow') !== -1 &&
      dirtyBadge.title.indexOf('en marche') !== -1, 2500);
    check('libellé « Rainbow … (en marche) »',
      dirtyBadge.title.indexOf('Rainbow') !== -1 &&
      dirtyBadge.title.indexOf('en marche') !== -1, dirtyBadge.title);
    document.getElementById('btn-save').click();
    await waitFor(() => document.getElementById('btn-save').disabled === true &&
      document.getElementById('dirty-badge').hidden === true, 6000);
    check('Save part réellement (POST /api/save)',
      calls(await stats(), '/api/save').length >= 1);
    check('après Save : plus de dirty',
      document.getElementById('btn-save').disabled === true);

    // 4) Vitesse en temps réel + durée de cycle (symptôme 3).
    const speedEl = document.getElementById('anim-speed');
    const cycleBefore = document.getElementById('anim-cycle').textContent;
    check('avant : borne slider conforme backend (0.1–10)',
      speedEl.min === '0.1' && speedEl.max === '10');
    const refreshEl = document.getElementById('anim-refresh');
    check('avant : bornes refresh conformes backend (1–30)',
      refreshEl.min === '1' && refreshEl.max === '30');
    speedEl.value = '3';
    speedEl.dispatchEvent(new Event('input', { bubbles: true }));
    await sleep(700);
    const updates = calls(await stats(), '/api/animation/update');
    check('slider vitesse → POST /animation/update (temps réel)', updates.length >= 1);
    check('update porte speed=3',
      !!updates[updates.length - 1] && Number(updates[updates.length - 1].body.speed) === 3,
      JSON.stringify(updates[updates.length - 1] && updates[updates.length - 1].body));
    const cycleText = document.getElementById('anim-cycle').textContent;
    check('durée de cycle recalculée', cycleText !== cycleBefore, cycleText);
    check('cycle = 6 s / 3 = « 2,0 s »', cycleText.indexOf('2,0 s') !== -1, cycleText);
    check('libellé vitesse 3.0×',
      document.getElementById('anim-speed-value').textContent === '3.0×',
      document.getElementById('anim-speed-value').textContent);
    check('modif vitesse → dirty actif',
      document.getElementById('btn-save').disabled === false);

    // 5) Cancel restaure mode + état + vitesse de la référence.
    document.getElementById('btn-cancel').click();
    await waitFor(() => document.getElementById('btn-save').disabled === true &&
      document.getElementById('dirty-badge').hidden === true, 8000);
    check('Cancel part réellement (POST /api/restore)',
      calls(await stats(), '/api/restore').length >= 1);
    check('Cancel restaure Rainbow en marche',
      rainbowBtn.getAttribute('aria-pressed') === 'true');
    check('Cancel restaure la vitesse 1×',
      document.getElementById('anim-speed').value === '1',
      document.getElementById('anim-speed').value);
    check('Cancel restaure le cycle (6,0 s)',
      document.getElementById('anim-cycle').textContent.indexOf('6,0 s') !== -1,
      document.getElementById('anim-cycle').textContent);

    // 5 bis) SÉLECTION D'UNE LED PENDANT L'ANIMATION.
    // Bug signalé : impossible de sélectionner la 1re barrette pendant
    // l'animation (canvas inerte en mode matrice, tuiles DnD reconstruites
    // à chaque frame, hit-test décalé de LED_GAP).
    const canvasEl = document.getElementById('led-canvas');
    const ledCanvas = canvasEl && canvasEl.__ledCanvas;
    check('canvas : instance exposée (seam de test)', !!ledCanvas);
    check('animation en cours : vue matrice active',
      !!ledCanvas && ledCanvas.orientation === 'matrix',
      ledCanvas && ledCanvas.orientation);

    // (a) Les frames WS ne doivent plus reconstruire les tuiles DnD.
    const tileBefore = document.querySelectorAll('.dnd-stick')[0];
    for (let i = 0; i < 30; i++) {
      window.handleWSMessage({
        type: 'animation_frame',
        colors: {
          stick_0: Array.from({ length: 8 }, () => [i, 0, 0]),
          stick_1: Array.from({ length: 8 }, () => [0, i, 0]),
        },
      });
    }
    const tileAfter = document.querySelectorAll('.dnd-stick')[0];
    check('frames d\'animation : tuile DnD conservée (pas reconstruite)',
      !!tileBefore && tileBefore === tileAfter);
    check('frames d\'animation : affichage canvas mis à jour',
      state.colors.stick_0[0][0] === 29,
      JSON.stringify(state.colors.stick_0 && state.colors.stick_0[0]));

    // (b) Clic sur une LED en mode matrice → LED sélectionnée.
    const clickDraw = (x, y) => {
      const rect = canvasEl.getBoundingClientRect();
      const dpr = window.devicePixelRatio || 1;
      const scaleX = (canvasEl.width / dpr) / rect.width || 1;
      const scaleY = (canvasEl.height / dpr) / rect.height || 1;
      canvasEl.dispatchEvent(new MouseEvent('click', {
        bubbles: true,
        clientX: rect.left + x / scaleX,
        clientY: rect.top + y / scaleY,
      }));
    };
    const cell = ledCanvas.getMatrixCellRect(0, 3);
    check('géométrie matrice disponible (cellule ligne 0 / colonne 3)', !!cell);
    clickDraw(cell.x + cell.w / 2, cell.y + cell.h / 2);
    await sleep(60);
    check('clic en mode matrice : LED sélectionnée (stick_0 / LED 4)',
      !!state.selected && state.selected.stick_id === 'stick_0' &&
      state.selected.led_idx === 3, JSON.stringify(state.selected));
    check('clic en mode matrice : panneau couleur actif',
      document.getElementById('led-info').textContent.indexOf('LED') !== -1,
      document.getElementById('led-info').textContent);

    // (c) Le bouton ⊟ ne doit plus arrêter l'animation en passant en classique.
    const stopsBeforeToggle = calls(await stats(), '/api/animation/stop').length;
    document.getElementById('btn-toggle-mode').click();
    await sleep(120);
    check('bascule ⊟ : l\'animation continue (aucun /animation/stop)',
      calls(await stats(), '/api/animation/stop').length === stopsBeforeToggle,
      'stops=' + calls(await stats(), '/api/animation/stop').length);
    check('bascule ⊟ : vue classique affichée',
      document.getElementById('mode-indicator').textContent.indexOf('classique') !== -1,
      document.getElementById('mode-indicator').textContent);

    // (d) Hit-test vertical aligné sur le rendu (bord gauche = bonne LED).
    state.selected = null;
    state.emit('selected');
    const vpos = ledCanvas._getLedPosition(0, 0);
    clickDraw(vpos.x + 1, vpos.y + 1);
    await sleep(60);
    check('hit-test vertical aligné sur le rendu (bord gauche = LED 7 de stick_0)',
      !!state.selected && state.selected.stick_id === 'stick_0' &&
      state.selected.led_idx === 7, JSON.stringify(state.selected));

    // Retour en vue matrice pour la suite du scénario.
    document.getElementById('btn-toggle-mode').click();
    await sleep(80);

    // 6) Couleurs éditées PENDANT l'animation : base_colors + dirty.
    document.querySelectorAll('.dnd-stick')[0].click();
    await sleep(80);
    document.querySelector('#quick-colors .quick-color-btn').click();
    await waitFor(() => document.getElementById('btn-save').disabled === false, 4000);
    check('couleur éditée en marche → PUT couleurs',
      calls(await stats(), '/api/sticks/stick_0/colors').length >= 1);
    check('couleur éditée en marche → dirty couleurs',
      document.getElementById('dirty-badge').title.indexOf('Couleurs') !== -1,
      document.getElementById('dirty-badge').title);
    document.getElementById('btn-cancel').click();
    await waitFor(() => document.getElementById('btn-save').disabled === true &&
      document.getElementById('dirty-badge').hidden === true, 8000);
    check('Cancel restaure aussi les couleurs de base',
      document.getElementById('btn-save').disabled === true);

    // 7) 400 « mode inconnu » : état inchangé + message clair.
    fakeBtn.click();
    const toastFound = await waitFor(() => Array.prototype.some.call(
      document.querySelectorAll('.holaf-toast__message'),
      (el) => el.textContent.indexOf('refusé') !== -1), 4000);
    const toastTexts = Array.prototype.map.call(
      document.querySelectorAll('.holaf-toast__message'), (el) => el.textContent);
    check('400 : message d\'erreur clair affiché', toastFound,
      toastTexts.join(' | '));
    const fakeStarts = calls(await stats(), '/api/animation/start')
      .filter((c) => c.body && c.body.mode === 'pulse_fake');
    check('mode inconnu : la requête part bien (réponse 400)', fakeStarts.length >= 1);
    check('400 : mode actif inchangé (Rainbow)',
      rainbowBtn.getAttribute('aria-pressed') === 'true');
    check('400 : le moteur tourne toujours',
      document.getElementById('btn-anim-stop').disabled === false);

    // 8) Densité / débordement.
    check('page sans débordement horizontal',
      document.documentElement.scrollWidth <= 1440, document.documentElement.scrollWidth);
  }

  /* ═══ ?test=anim2 — « F5 » : réhydratation, aucun faux dirty ═══ */
  async function suiteAnim2() {
    const loaded = await waitFor(() =>
      document.querySelectorAll('#anim-modes .anim-mode-btn').length >= 2, 6000);
    check('F5 : catalogue rechargé', loaded);
    const rainbowBtn = document.querySelector('#anim-modes .anim-mode-btn[data-mode="rainbow"]');
    await waitFor(() => rainbowBtn &&
      rainbowBtn.getAttribute('aria-pressed') === 'true', 6000);
    check('F5 : mode courant réhydraté (Rainbow actif)',
      !!rainbowBtn && rainbowBtn.getAttribute('aria-pressed') === 'true');
    check('F5 : moteur repris (Stop actif)',
      document.getElementById('btn-anim-stop').disabled === false);
    check('F5 : vue matrice resynchronisée',
      document.getElementById('mode-indicator').textContent.indexOf('matrice') !== -1,
      document.getElementById('mode-indicator').textContent);
    check('F5 : vitesse réhydratée (1×)',
      document.getElementById('anim-speed').value === '1',
      document.getElementById('anim-speed').value);
    check('F5 : cycle affiché (6,0 s)',
      document.getElementById('anim-cycle').textContent.indexOf('6,0 s') !== -1,
      document.getElementById('anim-cycle').textContent);
    check('F5 : paramètres d\'effet rendus',
      document.getElementById('anim-params-wrap').hidden === false);
    check('F5 : aucun faux dirty (Enregistrer désactivé)',
      document.getElementById('btn-save').disabled === true);
    check('F5 : badge dirty masqué',
      document.getElementById('dirty-badge').hidden === true);
    check('F5 : page sans débordement horizontal',
      document.documentElement.scrollWidth <= 1440,
      document.documentElement.scrollWidth);
  }

  /* ═══ ?test=timezone — fuseau horaire de l'horloge LCD ═══ */
  async function suiteTimezone() {
    const empty = params.get('tz') === 'empty';
    document.querySelector('.tab-btn[data-tab="kraken"]').click();
    await waitFor(() =>
      document.querySelectorAll('#layout-gallery .layout-thumb').length >= 3, 6000);

    const input = document.getElementById('kraken-tz-input');
    const statusEl = document.getElementById('kraken-tz-status');
    const datalist = document.getElementById('kraken-tz-list');
    const options = datalist ? datalist.querySelectorAll('option') : [];
    check('champ fuseau présent', !!input);
    check('datalist peuplée (local + fuseaux)', options.length >= 2, options.length);
    check('option « local » disponible',
      Array.prototype.some.call(options, (o) => o.value === 'local'));
    check('statut initial = heure locale du processus',
      statusEl.textContent.toLowerCase().indexOf('locale du processus') !== -1,
      statusEl.textContent);
    if (empty) {
      // Catalogue serveur vide (tzdata absente) : repli JS + hint visible.
      check('repli sans catalogue : hint visible',
        document.getElementById('kraken-tz-hint').hidden === false);
      check('repli sans catalogue : liste de décalages utilisable',
        options.length >= 10, options.length);
    } else {
      check('Europe/Paris proposé',
        Array.prototype.some.call(options, (o) => o.value === 'Europe/Paris'));
      check('décalage UTC affiché dans la liste',
        Array.prototype.some.call(options, (o) => /UTC[+-]\d{2}:\d{2}/.test(o.textContent)));
      check('pas de hint quand le catalogue est complet',
        document.getElementById('kraken-tz-hint').hidden === true);
    }

    // Sélection → temps réel (débounce 400 ms) + statut + dirty.
    input.value = 'Europe/Paris';
    input.dispatchEvent(new Event('change', { bubbles: true }));
    await sleep(900);
    let updates = calls(await stats(), '/api/kraken/display/update');
    let last = updates[updates.length - 1];
    check('display/update porte timezone Europe/Paris',
      !!last && last.body && last.body.timezone === 'Europe/Paris',
      last && JSON.stringify(last.body));
    check('statut affiche le fuseau sélectionné',
      statusEl.textContent.indexOf('Europe/Paris') !== -1, statusEl.textContent);
    check('statut affiche le décalage UTC',
      /UTC[+-]\d{2}:\d{2}/.test(statusEl.textContent), statusEl.textContent);
    check('statut affiche l\'heure résultante',
      /\d{2}:\d{2}/.test(statusEl.textContent), statusEl.textContent);
    check('dirty alimenté après fuseau',
      document.getElementById('btn-save').disabled === false &&
      document.getElementById('dirty-badge').hidden === false);
    check('badge dirty mentionne « Fuseau horaire … → Europe/Paris »',
      document.getElementById('dirty-badge').title.indexOf('Fuseau horaire') !== -1 &&
      document.getElementById('dirty-badge').title.indexOf('Europe/Paris') !== -1,
      document.getElementById('dirty-badge').title);

    // L'aperçu part avec le fuseau → le PNG reflète la nouvelle heure.
    document.getElementById('kraken-btn-preview').click();
    await sleep(900);
    const previews = calls(await stats(), '/api/kraken/monitor/preview');
    check('aperçu : POST avec le fuseau sélectionné',
      previews.length >= 1 &&
      previews[previews.length - 1].body.timezone === 'Europe/Paris');
    check('aperçu affiché',
      document.getElementById('kraken-preview-img').classList.contains('hidden') === false);

    // Démarrage monitoring : le fuseau voyage avec les autres réglages.
    document.getElementById('kraken-btn-monitor').click();
    await waitFor(() =>
      document.getElementById('kraken-btn-stop-display').disabled === false, 3000);
    const starts = calls(await stats(), '/api/kraken/monitor/start');
    check('monitor/start porte le fuseau',
      starts.length >= 1 && starts[starts.length - 1].body.timezone === 'Europe/Paris',
      starts.length && JSON.stringify(starts[starts.length - 1].body));

    // Save fige le fuseau ; un autre fuseau est annulé par Cancel.
    document.getElementById('btn-save').click();
    await waitFor(() => document.getElementById('btn-save').disabled === true &&
      document.getElementById('dirty-badge').hidden === true, 6000);
    check('save : dirty retombé',
      document.getElementById('btn-save').disabled === true);
    input.value = 'Asia/Tokyo';
    input.dispatchEvent(new Event('change', { bubbles: true }));
    await sleep(900);
    updates = calls(await stats(), '/api/kraken/display/update');
    last = updates[updates.length - 1];
    check('nouveau fuseau → display/update Asia/Tokyo',
      !!last && last.body.timezone === 'Asia/Tokyo');
    check('nouveau fuseau → dirty',
      document.getElementById('btn-save').disabled === false);
    document.getElementById('btn-cancel').click();
    await waitFor(() => document.getElementById('btn-save').disabled === true &&
      document.getElementById('dirty-badge').hidden === true, 8000);
    check('Cancel restaure le fuseau de la référence',
      input.value === 'Europe/Paris', input.value);
    check('Cancel restaure le statut (Europe/Paris)',
      statusEl.textContent.indexOf('Europe/Paris') !== -1, statusEl.textContent);

    // Bouton ⟲ : retour à l'heure locale du processus.
    document.getElementById('kraken-tz-reset').click();
    await sleep(900);
    updates = calls(await stats(), '/api/kraken/display/update');
    last = updates[updates.length - 1];
    check('reset ⟲ → display/update timezone local',
      !!last && last.body.timezone === 'local',
      last && JSON.stringify(last.body));
    check('reset ⟲ → champ vide', input.value === '', input.value);
    check('reset ⟲ → statut heure locale',
      statusEl.textContent.toLowerCase().indexOf('locale du processus') !== -1,
      statusEl.textContent);

    // Nom inconnu : refusé côté front, aucune requête, champ restauré.
    const beforeKo = calls(await stats(), '/api/kraken/display/update').length;
    input.value = 'Nope/Nope';
    input.dispatchEvent(new Event('change', { bubbles: true }));
    const toastFound = await waitFor(() => Array.prototype.some.call(
      document.querySelectorAll('.holaf-toast__message'),
      (el) => el.textContent.indexOf('inconnu') !== -1), 3000);
    check('fuseau inconnu → toast d\'erreur', toastFound,
      Array.prototype.map.call(document.querySelectorAll('.holaf-toast__message'),
        (el) => el.textContent).join(' | '));
    check('fuseau inconnu → champ restauré', input.value === '', input.value);
    await sleep(600);
    check('fuseau inconnu → aucune requête display/update',
      calls(await stats(), '/api/kraken/display/update').length === beforeKo,
      calls(await stats(), '/api/kraken/display/update').length + ' vs ' + beforeKo);

    // Fin propre : la référence (Europe/Paris) revient.
    document.getElementById('btn-cancel').click();
    await waitFor(() => input.value === 'Europe/Paris' &&
      document.getElementById('btn-save').disabled === true, 8000);
    check('fin : fuseau de référence restauré', input.value === 'Europe/Paris', input.value);
    document.getElementById('kraken-btn-stop-display').click();

    check('page sans débordement horizontal',
      document.documentElement.scrollWidth <= 1440, document.documentElement.scrollWidth);
  }

  /* ═══ ?test=codi6 — onglet CODI6 : connecteurs, quota, temps réel, flash ═══ */
  async function suiteCodi6() {
    const loaded = await waitFor(() =>
      document.querySelectorAll('#codi6-channels .codi6-ch').length === 6, 8000);
    check('6 connecteurs rendus', loaded,
      document.querySelectorAll('#codi6-channels .codi6-ch').length);
    check('bouton d\'onglet CODI6 présent',
      !!document.querySelector('.tab-btn[data-tab="codi6"]'));

    document.querySelector('.tab-btn[data-tab="codi6"]').click();
    await sleep(200);
    check('onglet CODI6 actif',
      document.getElementById('tab-codi6').classList.contains('active'));
    check('4 connecteurs câblés + 2 libres',
      document.querySelectorAll('#codi6-channels .codi6-ch:not(.idle)').length === 4 &&
      document.querySelectorAll('#codi6-channels .codi6-ch.idle').length === 2,
      document.querySelectorAll('#codi6-channels .codi6-ch:not(.idle)').length + '+' +
      document.querySelectorAll('#codi6-channels .codi6-ch.idle').length);
    check('quota initial 72 / 192 LED',
      document.getElementById('codi6-quota-badge').textContent.trim() === '72 / 192 LED',
      document.getElementById('codi6-quota-badge').textContent.trim());
    check('quota : compteur texte',
      document.getElementById('codi6-quota-text').textContent.indexOf('72') !== -1,
      document.getElementById('codi6-quota-text').textContent);
    check('badge statut « Connecté » (commandes acquittées)',
      document.getElementById('codi6-badge').textContent.indexOf('Connecté') !== -1,
      document.getElementById('codi6-badge').textContent);
    check('port série affiché',
      document.getElementById('codi6-status').textContent.indexOf('/dev/ttyUSB0') !== -1,
      document.getElementById('codi6-status').textContent);
    check('bandeau honnête (readback STATE annoncé)',
      document.querySelector('#tab-codi6 .scope-note').textContent
        .indexOf('boîtier est relu') !== -1);
    check('readback : état du boîtier conforme',
      document.getElementById('codi6-status').textContent
        .indexOf('État du boîtier conforme') !== -1,
      document.getElementById('codi6-status').textContent.slice(0, 200));
    check('deux sélecteurs par canal (palette + animation)',
      !!document.getElementById('codi6-ch-1-anim') &&
      !!document.getElementById('codi6-ch-1-palette'));
    check('palette uni : pas de seconde couleur affichée',
      document.getElementById('codi6-ch-1-color2-block')
        .classList.contains('hidden'));
    check('incandescence : curseur de profondeur affiché',
      !document.getElementById('codi6-ch-1-depth-row').classList.contains('hidden'));
    check('incandescence : sens du défilement masqué',
      document.getElementById('codi6-ch-1-dir-block').classList.contains('hidden'));
    check('aperçu canvas présent + pastilles dessinées',
      (function () {
        const c = document.getElementById('codi6-preview');
        if (!c || !c.getContext) return false;
        const d = c.getContext('2d').getImageData(0, 0, c.width, c.height).data;
        let lit = 0;
        for (let i = 0; i < d.length; i += 4) {
          if (d[i] + d[i + 1] + d[i + 2] > 60) lit += 1;
        }
        return lit > 200;
      })());

    // Carte firmware
    const fwReady = await waitFor(() =>
      document.getElementById('codi6-btn-flash').disabled === false, 5000);
    check('firmware embarqué détecté : bouton Installer actif', fwReady);
    check('firmware : version + taille affichées',
      document.getElementById('codi6-fw-info').textContent.indexOf('2.0.0') !== -1 &&
      document.getElementById('codi6-fw-info').textContent.indexOf('12345') !== -1,
      document.getElementById('codi6-fw-info').textContent.slice(0, 160));
    check('firmware : badge Prêt',
      document.getElementById('codi6-fw-badge').textContent.trim() === 'Prêt',
      document.getElementById('codi6-fw-badge').textContent);
    check('avertissement « ne pas débrancher »',
      document.getElementById('codi6-firmware-card').textContent.indexOf('ne débranchez pas') !== -1);

    // Repos : aucun dirty.
    check('repos : Enregistrer désactivé',
      document.getElementById('btn-save').disabled === true);

    // 1) Nombre de LED du connecteur 2 → 36 (temps réel, débounce 400 ms).
    const leds2 = document.getElementById('codi6-ch-2-leds');
    leds2.value = '36';
    leds2.dispatchEvent(new Event('input', { bubbles: true }));
    leds2.dispatchEvent(new Event('change', { bubbles: true }));
    await sleep(800);
    let applies = calls(await stats(), '/api/codi6/apply');
    let last = applies[applies.length - 1];
    check('temps réel : POST /api/codi6/apply', applies.length >= 1);
    check('apply porte le canal 2 à 36 LED',
      !!last && Array.isArray(last.body.channels) &&
      last.body.channels.some((c) => Number(c.id) === 2 && Number(c.leds) === 36),
      last && JSON.stringify(last.body.channels && last.body.channels[1]));
    check('quota mis à jour : 90 / 192 LED',
      document.getElementById('codi6-quota-badge').textContent.trim() === '90 / 192 LED',
      document.getElementById('codi6-quota-badge').textContent.trim());
    check('dirty : « CODI6 canal 2 : longueur 18 → 36 »',
      await waitFor(() => document.getElementById('dirty-badge').title
        .indexOf('CODI6 canal 2 : longueur 18 → 36') !== -1, 2500),
      document.getElementById('dirty-badge').title);

    // 2) Deux axes indépendants sur le connecteur 1 : animation + palette.
    const anim1 = document.getElementById('codi6-ch-1-anim');
    anim1.value = 'scroll';
    anim1.dispatchEvent(new Event('change', { bubbles: true }));
    await sleep(800);
    let palette1 = document.getElementById('codi6-ch-1-palette');
    palette1.value = 'arcenciel';
    palette1.dispatchEvent(new Event('change', { bubbles: true }));
    await sleep(800);
    applies = calls(await stats(), '/api/codi6/apply');
    last = applies[applies.length - 1];
    check('apply porte animation scroll + palette arcenciel (canal 1)',
      !!last && last.body.channels.some((c) => Number(c.id) === 1 &&
        c.effect && c.effect.anim === 'scroll' &&
        c.effect.palette === 'arcenciel'),
      last && JSON.stringify(last.body.channels && last.body.channels[0]));
    check('dirty : « CODI6 canal 1 : animation Incandescence → Défilement »',
      await waitFor(() => document.getElementById('dirty-badge').title
        .indexOf('CODI6 canal 1 : animation Incandescence → Défilement') !== -1, 2500),
      document.getElementById('dirty-badge').title);
    check('dirty : « CODI6 canal 1 : palette Uni → Arc-en-ciel »',
      await waitFor(() => document.getElementById('dirty-badge').title
        .indexOf('CODI6 canal 1 : palette Uni → Arc-en-ciel') !== -1, 2500),
      document.getElementById('dirty-badge').title);
    // Contrôles conditionnels : le défilement affiche le sens, arc-en-ciel
    // n'a qu'une couleur.
    check('scroll : sens du défilement affiché',
      !document.getElementById('codi6-ch-1-dir-block').classList.contains('hidden'));
    check('scroll : trois sens proposés (aller / retour / aller-retour)',
      document.querySelectorAll('#codi6-ch-1-dir option').length === 3);
    check('arc-en-ciel : toujours une seule couleur',
      document.getElementById('codi6-ch-1-color2-block')
        .classList.contains('hidden'));
    // Palette « deux couleurs » → la 2e couleur apparaît.
    palette1 = document.getElementById('codi6-ch-1-palette');
    palette1.value = 'degrade';
    palette1.dispatchEvent(new Event('change', { bubbles: true }));
    await sleep(800);
    check('palette dégradé : la seconde couleur apparaît',
      !document.getElementById('codi6-ch-1-color2-block').classList.contains('hidden'));
    palette1 = document.getElementById('codi6-ch-1-palette');
    palette1.value = 'arcenciel';
    palette1.dispatchEvent(new Event('change', { bubbles: true }));
    await sleep(800);

    // 2bis) Combinaison sans effet visible : uni × défilement ⇒ badge.
    const anim2 = document.getElementById('codi6-ch-2-anim');
    anim2.value = 'scroll';
    anim2.dispatchEvent(new Event('change', { bubbles: true }));
    await sleep(800);
    check('uni × défilement : avertissement affiché (non bloquant)',
      !document.getElementById('codi6-ch-2-note').classList.contains('hidden') &&
      document.getElementById('codi6-ch-2-note').textContent
        .indexOf('Palette unie') !== -1,
      document.getElementById('codi6-ch-2-note').textContent);
    anim2.value = 'incandescence';
    anim2.dispatchEvent(new Event('change', { bubbles: true }));
    await sleep(800);
    check('incandescence : plus d\'avertissement',
      document.getElementById('codi6-ch-2-note').classList.contains('hidden'));

    // 3) Couleur du connecteur 1 → #112233 (pastille hex).
    const color1 = document.getElementById('codi6-ch-1-color');
    color1.value = '#112233';
    color1.dispatchEvent(new Event('input', { bubbles: true }));
    await sleep(800);
    check('pastille hex : #112233',
      document.getElementById('codi6-ch-1-color-hex').textContent === '#112233',
      document.getElementById('codi6-ch-1-color-hex').textContent);
    check('dirty : « CODI6 canal 1 : couleur #ff5000 → #112233 »',
      await waitFor(() => document.getElementById('dirty-badge').title
        .indexOf('CODI6 canal 1 : couleur #ff5000 → #112233') !== -1, 2500),
      document.getElementById('dirty-badge').title);

    // 4) Vitesse + luminosité (curseurs) du connecteur 3.
    const speed3 = document.getElementById('codi6-ch-3-speed');
    speed3.value = '80';
    speed3.dispatchEvent(new Event('input', { bubbles: true }));
    await sleep(800);
    check('lecture vitesse = 80',
      document.getElementById('codi6-ch-3-speed-val').textContent === '80',
      document.getElementById('codi6-ch-3-speed-val').textContent);
    applies = calls(await stats(), '/api/codi6/apply');
    last = applies[applies.length - 1];
    check('apply porte speed=80 sur le canal 3',
      !!last && last.body.channels.some((c) => Number(c.id) === 3 &&
        c.effect && Number(c.effect.speed) === 80),
      last && JSON.stringify(last.body.channels && last.body.channels[2]));

    // 5) Activer le connecteur libre 5 (D10) → 18 LED.
    const beforeWired = document.querySelectorAll('#codi6-channels .codi6-ch.idle').length;
    document.querySelector('#codi6-channels .codi6-ch-action[data-ch="5"]').click();
    await sleep(800);
    check('connecteur 5 activé (un seul libre restant)',
      document.querySelectorAll('#codi6-channels .codi6-ch.idle').length === beforeWired - 1,
      document.querySelectorAll('#codi6-channels .codi6-ch.idle').length);
    check('broche D10 attribuée au connecteur 5',
      document.querySelector('#codi6-channels .codi6-ch[data-channel="5"] .codi6-ch-pin')
        .textContent.trim() === 'D10',
      document.querySelector('#codi6-channels .codi6-ch[data-channel="5"] .codi6-ch-pin')
        .textContent.trim());
    check('quota : 108 / 192 LED après activation',
      document.getElementById('codi6-quota-badge').textContent.trim() === '108 / 192 LED',
      document.getElementById('codi6-quota-badge').textContent.trim());

    // 6) Quota dépassé : 90 LED sur le canal 4 → le canal 5 est tronqué,
    //    et le total ne dépasse jamais 192 (quota partagé).
    let leds4 = document.getElementById('codi6-ch-4-leds');
    leds4.value = '90';
    leds4.dispatchEvent(new Event('input', { bubbles: true }));
    await sleep(800);
    let leds5 = document.getElementById('codi6-ch-5-leds');
    leds5.value = '60';
    leds5.dispatchEvent(new Event('input', { bubbles: true }));
    await sleep(800);
    check('quota plafonné à 192 LED (jamais dépassé)',
      document.getElementById('codi6-quota-badge').textContent.trim() === '192 / 192 LED',
      document.getElementById('codi6-quota-badge').textContent.trim());
    check('quota : le connecteur 5 est tronqué à 30 LED',
      document.getElementById('codi6-ch-5-leds').value === '30',
      document.getElementById('codi6-ch-5-leds').value);
    // Retour à la situation de départ (18 LED par connecteur câblé).
    leds4 = document.getElementById('codi6-ch-4-leds');
    leds4.value = '18';
    leds4.dispatchEvent(new Event('input', { bubbles: true }));
    await sleep(800);
    leds5 = document.getElementById('codi6-ch-5-leds');
    leds5.value = '18';
    leds5.dispatchEvent(new Event('input', { bubbles: true }));
    await sleep(800);
    check('quota revenu à 108 / 192 LED',
      document.getElementById('codi6-quota-badge').textContent.trim() === '108 / 192 LED',
      document.getElementById('codi6-quota-badge').textContent.trim());
    check('connecteur 5 retrouve ses 18 LED',
      document.getElementById('codi6-ch-5-leds').value === '18',
      document.getElementById('codi6-ch-5-leds').value);

    // 7) Cadence globale → 40 i/s (temps réel + dirty).
    const fpsEl = document.getElementById('codi6-fps');
    fpsEl.value = '40';
    fpsEl.dispatchEvent(new Event('input', { bubbles: true }));
    await sleep(800);
    applies = calls(await stats(), '/api/codi6/apply');
    last = applies[applies.length - 1];
    check('apply porte device.fps=40',
      !!last && last.body.device && Number(last.body.device.fps) === 40,
      last && JSON.stringify(last.body.device));
    check('libellé cadence 40 i/s',
      document.getElementById('codi6-fps-value').textContent === '40 i/s',
      document.getElementById('codi6-fps-value').textContent);
    check('dirty : « CODI6 : cadence 25 → 40 i/s »',
      await waitFor(() => document.getElementById('dirty-badge').title
        .indexOf('CODI6 : cadence 25 → 40 i/s') !== -1, 2500),
      document.getElementById('dirty-badge').title);

    // 8) Enregistrer fige la référence CODI6.
    document.getElementById('btn-save').click();
    await waitFor(() => document.getElementById('btn-save').disabled === true &&
      document.getElementById('dirty-badge').hidden === true, 6000);
    check('Enregistrer → POST /api/save',
      calls(await stats(), '/api/save').length >= 1);
    const savedRef = await (await fetch('/api/saved')).json();
    check('référence : canal 2 = 36 LED',
      !!savedRef.codi6 && savedRef.codi6.channels[1].leds === 36,
      savedRef.codi6 && savedRef.codi6.channels[1].leds);
    check('référence : canal 1 scroll × arcenciel + couleur #112233',
      savedRef.codi6.channels[0].effect.anim === 'scroll' &&
      savedRef.codi6.channels[0].effect.palette === 'arcenciel' &&
      savedRef.codi6.channels[0].effect.colors[0].join(',') === '17,34,51',
      JSON.stringify(savedRef.codi6.channels[0].effect));
    check('après save : plus de dirty',
      document.getElementById('btn-save').disabled === true);

    // 8bis) Renommage d'un connecteur (champ de la carte, validé sur change/blur).
    const label4 = document.getElementById('codi6-ch-4-label');
    check('champ de renommage présent (connecteur 4, libellé neutre)',
      !!label4 && label4.tagName === 'INPUT' &&
      label4.value === 'Connecteur 4', label4 && label4.value);
    // NB : un <input type="text"> retire les retours à la ligne de sa valeur
    // (spec HTML) — on éprouve ici les espaces multiples + les bords
    // (les \n sont couverts côté serveur par normalize_codi6_label).
    label4.value = '  Façade    avant  ';
    label4.dispatchEvent(new Event('change', { bubbles: true }));
    label4.dispatchEvent(new Event('blur', { bubbles: true }));
    await sleep(800);
    applies = calls(await stats(), '/api/codi6/apply');
    last = applies[applies.length - 1];
    check('renommage : POST /api/codi6/apply porte label (normalisé)',
      !!last && Array.isArray(last.body.channels) &&
      last.body.channels.some((c) => Number(c.id) === 4 &&
        c.label === 'Façade avant'),
      last && JSON.stringify(last.body.channels && last.body.channels[3]));
    check('renommage : champ normalisé (espaces multiples + bords)',
      document.getElementById('codi6-ch-4-label').value === 'Façade avant',
      document.getElementById('codi6-ch-4-label').value);
    check('dirty : « CODI6 canal 4 : nom Connecteur 4 → Façade avant »',
      await waitFor(() => document.getElementById('dirty-badge').title
        .indexOf('CODI6 canal 4 : nom Connecteur 4 → Façade avant') !== -1, 2500),
      document.getElementById('dirty-badge').title);
    check('renommage : libellé mémorisé côté serveur',
      await waitFor(() => (document.getElementById('codi6-ch-4-label').value
        === 'Façade avant'), 2000));
    document.getElementById('btn-save').click();
    await waitFor(() => document.getElementById('btn-save').disabled === true &&
      document.getElementById('dirty-badge').hidden === true, 6000);
    const savedRef2 = await (await fetch('/api/saved')).json();
    check('référence : libellé du canal 4 = Façade avant',
      !!savedRef2.codi6 && savedRef2.codi6.channels[3].label === 'Façade avant',
      savedRef2.codi6 && savedRef2.codi6.channels[3].label);

    // 9) Nouvelle modification → Cancel restaure la référence.
    const leds3 = document.getElementById('codi6-ch-3-leds');
    leds3.value = '9';
    leds3.dispatchEvent(new Event('input', { bubbles: true }));
    await waitFor(() => document.getElementById('btn-save').disabled === false, 3000);
    check('nouvelle modif → dirty', document.getElementById('btn-save').disabled === false);
    check('dirty : « CODI6 canal 3 : longueur 18 → 9 »',
      await waitFor(() => document.getElementById('dirty-badge').title
        .indexOf('CODI6 canal 3 : longueur 18 → 9') !== -1, 2500),
      document.getElementById('dirty-badge').title);
    await sleep(700);
    document.getElementById('btn-cancel').click();
    await waitFor(() => document.getElementById('btn-save').disabled === true &&
      document.getElementById('dirty-badge').hidden === true, 9000);
    check('Annuler → POST /api/restore',
      calls(await stats(), '/api/restore').length >= 1);
    check('Cancel restaure le canal 3 à 18 LED',
      document.getElementById('codi6-ch-3-leds').value === '18',
      document.getElementById('codi6-ch-3-leds').value);
    check('Cancel restaure le canal 2 à 36 LED',
      document.getElementById('codi6-ch-2-leds').value === '36',
      document.getElementById('codi6-ch-2-leds').value);
    check('Cancel restaure l\'animation défilement du canal 1',
      document.getElementById('codi6-ch-1-anim').value === 'scroll',
      document.getElementById('codi6-ch-1-anim').value);
    check('Cancel restaure la palette arc-en-ciel du canal 1',
      document.getElementById('codi6-ch-1-palette').value === 'arcenciel',
      document.getElementById('codi6-ch-1-palette').value);
    check('après cancel : badge dirty masqué',
      document.getElementById('dirty-badge').hidden === true);

    // 10) Flash du firmware depuis l'UI.
    const flashesBefore = (await stats()).codi6Flashes.length;
    document.getElementById('codi6-btn-flash').click();
    const flashed = await waitFor(() =>
      document.getElementById('codi6-flash-result').classList.contains('ok'), 8000);
    check('flash → POST /api/codi6/firmware/flash',
      (await stats()).codi6Flashes.length > flashesBefore,
      (await stats()).codi6Flashes.length);
    check('résultat de succès affiché', flashed,
      document.getElementById('codi6-flash-result').textContent);
    check('résultat : message + durée',
      document.getElementById('codi6-flash-result').textContent
        .indexOf('Firmware 2.0.0 installé') !== -1 &&
      document.getElementById('codi6-flash-result').textContent.indexOf('4.5') !== -1,
      document.getElementById('codi6-flash-result').textContent);
    check('toast de succès affiché', await waitFor(() => Array.prototype.some.call(
      document.querySelectorAll('.holaf-toast__message'),
      (el) => el.textContent.indexOf('Firmware 2.0.0 installé') !== -1), 3000),
      Array.prototype.map.call(document.querySelectorAll('.holaf-toast__message'),
        (el) => el.textContent).join(' | '));
    check('progression masquée après le flash',
      document.getElementById('codi6-flash-progress').classList.contains('hidden'));
    check('bouton Installer réactivé après le flash',
      await waitFor(() => document.getElementById('codi6-btn-flash').disabled === false, 4000));

    check('pas de faux dirty après le flash',
      document.getElementById('btn-save').disabled === true,
      document.getElementById('dirty-badge').title);
    check('page sans débordement horizontal',
      document.documentElement.scrollWidth <= 1440, document.documentElement.scrollWidth);
  }

  /* ═══ ?test=codi6b — « F5 » : hydratation CODI6 sans faux dirty ═══ */
  async function suiteCodi6b() {
    const loaded = await waitFor(() =>
      document.querySelectorAll('#codi6-channels .codi6-ch').length === 6, 8000);
    check('F5 : 6 connecteurs rendus', loaded);
    await sleep(300);
    check('F5 : longueur du canal 2 réhydratée (36)',
      document.getElementById('codi6-ch-2-leds').value === '36',
      document.getElementById('codi6-ch-2-leds').value);
    check('F5 : libellé du canal 4 réhydraté (Façade avant)',
      document.getElementById('codi6-ch-4-label').value === 'Façade avant',
      document.getElementById('codi6-ch-4-label').value);
    check('F5 : libellé neutre conservé pour le canal 1',
      document.getElementById('codi6-ch-1-label').value === 'Connecteur 1',
      document.getElementById('codi6-ch-1-label').value);
    check('F5 : animation du canal 1 réhydratée (scroll)',
      document.getElementById('codi6-ch-1-anim').value === 'scroll',
      document.getElementById('codi6-ch-1-anim').value);
    check('F5 : palette du canal 1 réhydratée (arcenciel)',
      document.getElementById('codi6-ch-1-palette').value === 'arcenciel',
      document.getElementById('codi6-ch-1-palette').value);
    check('F5 : couleur du canal 1 réhydratée (#112233)',
      document.getElementById('codi6-ch-1-color-hex').textContent === '#112233',
      document.getElementById('codi6-ch-1-color-hex').textContent);
    check('F5 : connecteur 5 toujours activé (1 libre)',
      document.querySelectorAll('#codi6-channels .codi6-ch.idle').length === 1,
      document.querySelectorAll('#codi6-channels .codi6-ch.idle').length);
    check('F5 : quota 108 / 192 LED',
      document.getElementById('codi6-quota-badge').textContent.trim() === '108 / 192 LED',
      document.getElementById('codi6-quota-badge').textContent.trim());
    check('F5 : cadence réhydratée (40 i/s)',
      document.getElementById('codi6-fps').value === '40',
      document.getElementById('codi6-fps').value);
    check('F5 : aucun faux dirty (Enregistrer désactivé)',
      document.getElementById('btn-save').disabled === true,
      document.getElementById('dirty-badge').title);
    check('F5 : badge dirty masqué',
      document.getElementById('dirty-badge').hidden === true);
    check('F5 : page sans débordement horizontal',
      document.documentElement.scrollWidth <= 1440, document.documentElement.scrollWidth);
  }

  /* ═══ ?test=aura — onglet Carte mère (ASUS Aura · HID 0b05:18f3) ═══ */
  async function suiteAura() {
    const loaded = await waitFor(() =>
      document.querySelectorAll('#aura-zones .aura-zone').length === 2, 8000);
    check('2 zones du contrôleur rendues', loaded,
      document.querySelectorAll('#aura-zones .aura-zone').length);
    check('bouton d\'onglet Carte mère présent',
      !!document.querySelector('.tab-btn[data-tab="aura"]'));
    check('onglet CODI6 renommé « Boîtier »',
      document.querySelector('.tab-btn[data-tab="codi6"]').textContent
        .indexOf('Boîtier') !== -1,
      document.querySelector('.tab-btn[data-tab="codi6"]').textContent);

    document.querySelector('.tab-btn[data-tab="aura"]').click();
    await sleep(250);
    check('onglet Carte mère actif',
      document.getElementById('tab-aura').classList.contains('active'));

    // Colonne 1 : statut + topologie lue
    await waitFor(() => document.getElementById('aura-badge').textContent
      .indexOf('Détecté') !== -1, 5000);
    check('badge statut « Détecté »',
      document.getElementById('aura-badge').textContent.trim() === 'Détecté',
      document.getElementById('aura-badge').textContent);
    check('nœud hidraw élu affiché',
      document.getElementById('aura-status').textContent.indexOf('/dev/hidraw3') !== -1,
      document.getElementById('aura-status').textContent.slice(0, 160));
    check('firmware affiché',
      document.getElementById('aura-status').textContent.indexOf('AULA3-6K75-0109') !== -1);
    check('bandeau honnête (aucun readback d\'état)',
      document.querySelector('#tab-aura .scope-note').textContent
        .indexOf('ne renvoie pas son état courant') !== -1);
    const topo = document.getElementById('aura-topology').textContent;
    check('topologie lue : 1 canal ARGB · 8 LED carte · 2 headers 12V',
      topo.indexOf('1 canal ARGB') !== -1 && topo.indexOf('8 LED carte') !== -1 &&
      topo.indexOf('2 headers 12V') !== -1, topo.replace(/\s+/g, ' ').trim());
    check('topologie : source = lue sur la carte',
      topo.indexOf('EC B0') !== -1);

    // Colonne 3 : adresses matérielles + limite du canal 0
    const zonesEl = document.getElementById('aura-zones');
    check('adresse matérielle du canal 0',
      zonesEl.textContent.indexOf('Aura 0b05:18f3 · canal 0') !== -1);
    check('adresse matérielle du canal 1',
      zonesEl.textContent.indexOf('Aura 0b05:18f3 · canal 1') !== -1);
    check('bandeau « inclut les 2 headers RGB 12V »',
      document.querySelector('#aura-zones .aura-zone[data-zone="0"] .aura-zone-note')
        .textContent.indexOf('inclut les 2 headers RGB 12V') !== -1);
    check('bouton 🧪 Identifier présent par zone',
      document.querySelectorAll('#aura-zones .aura-zone [data-action="identify"]').length === 2);

    // Contrôles du mode global (colonne 2)
    check('sélecteur de mode : 5 modes',
      document.querySelectorAll('#aura-mode option').length === 5,
      document.querySelectorAll('#aura-mode option').length);
    check('mode initial Statique',
      document.getElementById('aura-mode').value === 'static',
      document.getElementById('aura-mode').value);
    check('repos : Enregistrer désactivé',
      document.getElementById('btn-save').disabled === true,
      document.getElementById('dirty-badge').title);

    // 1) Mode → Respiration : temps réel + zones verrouillées + dirty.
    const modeSel = document.getElementById('aura-mode');
    modeSel.value = 'breathing';
    modeSel.dispatchEvent(new Event('change', { bubbles: true }));
    await sleep(800);
    let applies = calls(await stats(), '/api/aura/apply');
    let last = applies[applies.length - 1];
    check('temps réel : POST /api/aura/apply', applies.length >= 1);
    check('apply porte mode=breathing',
      !!last && last.body.mode === 'breathing',
      last && JSON.stringify(last.body.mode));
    check('dirty : « Aura : mode Statique → Respiration »',
      await waitFor(() => document.getElementById('dirty-badge').title
        .indexOf('Aura : mode Statique → Respiration') !== -1, 2500),
      document.getElementById('dirty-badge').title);
    check('mode dynamique : couleurs de zone désactivées',
      document.getElementById('aura-zone-0-color').disabled === true &&
      document.getElementById('aura-zone-0-on').disabled === true);
    check('mode dynamique : explication affichée',
      document.querySelector('#aura-zones .aura-zone-locked') !== null);

    // 2) Retour en Statique : zones réactivées.
    const modeSel2 = document.getElementById('aura-mode');
    modeSel2.value = 'static';
    modeSel2.dispatchEvent(new Event('change', { bubbles: true }));
    await sleep(800);
    check('retour Statique : couleurs de zone réactivées',
      document.getElementById('aura-zone-0-color').disabled === false);
    applies = calls(await stats(), '/api/aura/apply');
    last = applies[applies.length - 1];
    check('apply porte mode=static',
      !!last && last.body.mode === 'static');

    // 3) Couleur de la zone 0 → #112233.
    const color0 = document.getElementById('aura-zone-0-color');
    color0.value = '#112233';
    color0.dispatchEvent(new Event('input', { bubbles: true }));
    await sleep(800);
    check('pastille hex de la zone : #112233',
      document.getElementById('aura-zone-0-color-hex').textContent === '#112233',
      document.getElementById('aura-zone-0-color-hex').textContent);
    applies = calls(await stats(), '/api/aura/apply');
    last = applies[applies.length - 1];
    check('apply porte la couleur de la zone 0',
      !!last && Array.isArray(last.body.zones) &&
      last.body.zones.some((z) => Number(z.id) === 0 &&
        Array.isArray(z.color) && z.color[0] === 17 && z.color[1] === 34 &&
        z.color[2] === 51),
      last && JSON.stringify(last.body.zones && last.body.zones[0]));
    check('dirty : « Aura zone 0 : couleur #ff0000 → #112233 »',
      await waitFor(() => document.getElementById('dirty-badge').title
        .indexOf('Aura zone 0 : couleur #ff0000 → #112233') !== -1, 2500),
      document.getElementById('dirty-badge').title);

    // 4) Vitesse (curseur) → dirty + apply.
    const speed = document.getElementById('aura-speed');
    speed.value = '80';
    speed.dispatchEvent(new Event('input', { bubbles: true }));
    await sleep(800);
    check('lecture vitesse = 80',
      document.getElementById('aura-speed-value').textContent === '80',
      document.getElementById('aura-speed-value').textContent);
    check('dirty : « Aura : vitesse 50 → 80 »',
      await waitFor(() => document.getElementById('dirty-badge').title
        .indexOf('Aura : vitesse 50 → 80') !== -1, 2500),
      document.getElementById('dirty-badge').title);
    applies = calls(await stats(), '/api/aura/apply');
    last = applies[applies.length - 1];
    check('apply porte speed=80',
      !!last && Number(last.body.speed) === 80,
      last && JSON.stringify(last.body.speed));

    // 5) 🧪 Identification de la zone 0.
    document.querySelector('#aura-zones [data-action="identify"][data-zone="0"]').click();
    await sleep(500);
    const st = await stats();
    const identifies = calls(st, '/api/aura/identify');
    check('POST /api/aura/identify émis', identifies.length >= 1);
    check('identify porte zone_id=0',
      !!identifies.length && Number(identifies[0].body.zone_id) === 0,
      identifies.length && JSON.stringify(identifies[0].body));
    check('toast d\'identification affiché', await waitFor(() =>
      Array.prototype.some.call(document.querySelectorAll('.holaf-toast__message'),
        (el) => el.textContent.indexOf('Zone 0') !== -1), 3000));

    // 6) Save → la référence fige l'état Aura, le dirty retombe.
    document.getElementById('btn-save').click();
    await waitFor(() => document.getElementById('btn-save').disabled === true, 6000);
    await sleep(200);
    const stSaved = await stats();
    const saves = calls(stSaved, '/api/save');
    check('POST /api/save émis', saves.length >= 1);
    check('après Save : aucun dirty',
      document.getElementById('btn-save').disabled === true,
      document.getElementById('dirty-badge').title);
    check('page sans débordement horizontal',
      document.documentElement.scrollWidth <= 1440, document.documentElement.scrollWidth);
  }

  /* ═══ ?test=aurab — « F5 » après Save : réhydratation sans faux dirty ═══ */
  async function suiteAurab() {
    const loaded = await waitFor(() =>
      document.querySelectorAll('#aura-zones .aura-zone').length === 2, 8000);
    check('F5 : zones réhydratées', loaded,
      document.querySelectorAll('#aura-zones .aura-zone').length);
    document.querySelector('.tab-btn[data-tab="aura"]').click();
    await sleep(250);
    check('F5 : onglet Carte mère actif',
      document.getElementById('tab-aura').classList.contains('active'));
    check('F5 : mode Statique réhydraté',
      document.getElementById('aura-mode').value === 'static',
      document.getElementById('aura-mode').value);
    check('F5 : couleur de zone 0 réhydratée (#112233)',
      document.getElementById('aura-zone-0-color').value === '#112233',
      document.getElementById('aura-zone-0-color').value);
    check('F5 : vitesse réhydratée (80)',
      document.getElementById('aura-speed-value').textContent === '80',
      document.getElementById('aura-speed-value').textContent);
    check('F5 : aucun faux dirty (Enregistrer désactivé)',
      document.getElementById('btn-save').disabled === true,
      document.getElementById('dirty-badge').title);
    check('F5 : badge dirty masqué',
      document.getElementById('dirty-badge').hidden === true);
    check('F5 : page sans débordement horizontal',
      document.documentElement.scrollWidth <= 1440, document.documentElement.scrollWidth);
  }

  /* ═══ ?test=codi6-flashfail — échec avrdude affiché honnêtement ═══ */
  async function suiteCodi6FlashFail() {
    const ready = await waitFor(() =>
      document.getElementById('codi6-btn-flash').disabled === false, 8000);
    check('bouton Installer actif', ready);
    document.getElementById('codi6-btn-flash').click();
    const failed = await waitFor(() =>
      document.getElementById('codi6-flash-result').classList.contains('err'), 8000);
    check('résultat d\'échec affiché', failed,
      document.getElementById('codi6-flash-result').textContent);
    check('échec : message avrdude remonté',
      document.getElementById('codi6-flash-result').textContent
        .indexOf('programmer is not responding') !== -1,
      document.getElementById('codi6-flash-result').textContent);
    check('échec : toast d\'erreur', await waitFor(() => Array.prototype.some.call(
      document.querySelectorAll('.holaf-toast__message'),
      (el) => el.textContent.indexOf('avrdude') !== -1), 3000));
    check('échec : bouton réactivé', await waitFor(() =>
      document.getElementById('codi6-btn-flash').disabled === false, 4000));
  }

  /* ═══ ?test=codi6-pushfail — flash OK mais poussée de l'état refusée ═══ */
  async function suiteCodi6PushFail() {
    const ready = await waitFor(() =>
      document.getElementById('codi6-btn-flash').disabled === false, 8000);
    check('bouton Installer actif', ready);
    document.getElementById('codi6-btn-flash').click();
    const failed = await waitFor(() =>
      document.getElementById('codi6-flash-result').classList.contains('err'), 8000);
    check('poussée refusée : résultat d\'échec affiché', failed,
      document.getElementById('codi6-flash-result').textContent);
    check('poussée refusée : reconnect.error affiché',
      document.getElementById('codi6-flash-result').textContent
        .indexOf('ERR BAD_VALUE') !== -1,
      document.getElementById('codi6-flash-result').textContent);
    check('poussée refusée : pas de « état courant ré-appliqué » mensonger',
      document.getElementById('codi6-flash-result').textContent
        .indexOf('état courant ré-appliqué') === -1,
      document.getElementById('codi6-flash-result').textContent);
    check('poussée refusée : bouton réactivé', await waitFor(() =>
      document.getElementById('codi6-btn-flash').disabled === false, 4000));
  }

  /* ═══ ?test=codi6-mismatch — le MCU ne suit pas : badge « MCU ≠ mémoire » ═══ */
  async function suiteCodi6Mismatch() {
    await waitFor(() => document.querySelectorAll('#codi6-channels .codi6-ch').length === 6, 8000);
    await waitFor(() => document.getElementById('codi6-status').textContent
      .indexOf('MCU ≠ mémoire') !== -1, 6000);
    check('statut : divergence MCU signalée',
      document.getElementById('codi6-status').textContent
        .indexOf('MCU ≠ mémoire') !== -1,
      document.getElementById('codi6-status').textContent.slice(0, 200));
    check('statut : canaux divergents listés',
      document.getElementById('codi6-status').textContent.indexOf('1, 2, 3') !== -1,
      document.getElementById('codi6-status').textContent.slice(0, 220));
    check('statut : état réel du boîtier affiché',
      document.getElementById('codi6-status').textContent.indexOf('incandescence') !== -1 ||
      document.getElementById('codi6-status').textContent.indexOf('off') !== -1);
    check('badge de statut « MCU ≠ mémoire »',
      document.getElementById('codi6-badge').textContent.trim() === 'MCU ≠ mémoire',
      document.getElementById('codi6-badge').textContent);
    check('page sans débordement horizontal',
      document.documentElement.scrollWidth <= 1440, document.documentElement.scrollWidth);
  }

  const suites = { '1': suiteBase, save: suiteSave, save2: suiteSave2,
                   kraken: suiteKraken, 'kraken-empty': suiteKrakenEmpty,
                   'kraken-nodevice': suiteKrakenNodevice,
                   themes: suiteThemes, anim: suiteAnim, anim2: suiteAnim2,
                   timezone: suiteTimezone, codi6: suiteCodi6,
                   codi6b: suiteCodi6b, 'codi6-flashfail': suiteCodi6FlashFail,
                   'codi6-pushfail': suiteCodi6PushFail,
                   'codi6-mismatch': suiteCodi6Mismatch,
                   aura: suiteAura, aurab: suiteAurab };

  window.addEventListener('load', async () => {
    const ready = await waitFor(() => window.__appReady === true, 15000);
    check('init app terminée', ready);
    const suite = suites[mode];
    if (suite) {
      try { await suite(); } catch (e) {
        check('suite sans exception', false, e && e.message);
      }
    } else {
      check('mode de test connu', false, mode);
    }
    check('aucune erreur JS', window.__bxErrors.length === 0, window.__bxErrors.join(' | '));
    finish();
  });
})();
