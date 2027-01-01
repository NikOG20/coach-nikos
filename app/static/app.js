/* Chess Coach browser app. No build step and no external libraries. */
(function () {
  'use strict';

  const START_FEN = 'rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1';
  const FILES = 'abcdefgh';
  const FLAGGED = new Set(['Inaccuracy', 'Mistake', 'Blunder']);
  const CLASS_SLUG = { Best: 'best', Book: 'book', Inaccuracy: 'inaccuracy', Mistake: 'mistake', Blunder: 'blunder' };
  const CATEGORY_LABELS = {
    tactical_blunders: 'Tactical blunders', opening_prep: 'Opening preparation',
    endgame_conversion: 'Endgame conversion', endgame_defense: 'Endgame defense',
    king_safety: 'King safety', pawn_structure: 'Pawn structure',
    piece_development: 'Piece development', calculation: 'Calculation'
  };
  const CATEGORY_ICONS = {
    tactical_blunders: '♞', opening_prep: '♙', endgame_conversion: '♔', endgame_defense: '♔',
    king_safety: '♚', pawn_structure: '♟', piece_development: '♗', calculation: '✦'
  };
  const PIECE_NAMES = { K: 'king', Q: 'queen', R: 'rook', B: 'bishop', N: 'knight', P: 'pawn' };
  const SOURCE_LABELS = { pgn: 'PGN', lichess: 'Lichess', chesscom: 'Chess.com' };
  const DEPTHS = [10, 12, 14, 16];
  const SAMPLE_PGN = `[Event "Club Rapid"]
[Site "Local"]
[Date "2026.11.08"]
[Round "3"]
[White "You"]
[Black "Opponent"]
[Result "0-1"]
[WhiteElo "1420"]
[BlackElo "1495"]
[ECO "C20"]
[Opening "King's Pawn Game"]

1. e4 e5 2. Nf3 Nc6 3. Bc4 Nd4 4. Nxe5?? Qg5 5. Nxf7?? Qxg2 6. Rf1 Qxe4+ 7. Be2 Nf3# 0-1`;

  class ApiError extends Error {
    constructor(message, status) { super(message); this.status = status; }
  }

  const state = {
    engine: null,
    view: 'import',
    platform: 'pgn',
    games: [],
    detail: null,
    currentPly: null,
    boardView: 'before',
    sandbox: null,
    pollTimer: null,
    pollGameId: null,
    patterns: null,
    patternsLoading: false,
    patternsError: null,
    depth: readStoredDepth(),
    toastTimer: null
  };

  const $ = (selector, root = document) => root.querySelector(selector);
  const $$ = (selector, root = document) => Array.from(root.querySelectorAll(selector));

  function esc(value) {
    return String(value ?? '').replace(/[&<>"']/g, (ch) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[ch]));
  }
  function readStoredDepth() {
    try { const d = Number(localStorage.getItem('cc_depth')); return DEPTHS.includes(d) ? d : 12; } catch (e) { return 12; }
  }
  function saveDepth(d) { try { localStorage.setItem('cc_depth', String(d)); } catch (e) { /* private mode */ } }
  function phaseLabel(phase) { return String(phase || '').charAt(0).toUpperCase() + String(phase || '').slice(1); }
  function clsSlug(classification) { return CLASS_SLUG[classification] || 'neutral'; }
  function categoryLabel(key) { return CATEGORY_LABELS[key] || String(key || '').replace(/_/g, ' '); }

  async function api(path, options = {}) {
    const opts = { ...options, headers: { ...(options.headers || {}) } };
    if (opts.body && !opts.headers['Content-Type']) opts.headers['Content-Type'] = 'application/json';
    let res;
    try { res = await fetch(path, opts); } catch (err) { throw new ApiError('Cannot reach the server. Is it still running?', 0); }
    let data = null;
    try { data = await res.json(); } catch (err) { /* non-JSON error */ }
    if (!res.ok) {
      const detail = data && data.detail;
      let message = `Request failed (HTTP ${res.status}).`;
      if (typeof detail === 'string') message = detail;
      else if (Array.isArray(detail)) message = detail.map((item) => item.msg || JSON.stringify(item)).join(' ');
      throw new ApiError(message, res.status);
    }
    return data;
  }

  function toast(message, type = 'info') {
    const el = $('#toast');
    if (!el) return;
    el.textContent = message;
    el.className = `toast ${type === 'error' ? 'error' : ''}`;
    clearTimeout(state.toastTimer);
    state.toastTimer = setTimeout(() => { el.className = 'toast hidden'; }, 4200);
  }

  // ---------------------------------------------------------------------------
  // Evaluation helpers (mirror the server's White-POV math for display)
  // ---------------------------------------------------------------------------
  function evalToCp(ev) {
    const type = ev && ev.type ? ev.type : 'cp';
    const value = Number(ev && ev.value ? ev.value : 0);
    if (type === 'mate') {
      const mag = 10000 - 10 * Math.min(Math.abs(value), 100);
      return value > 0 ? mag : value < 0 ? -mag : 0;
    }
    return value;
  }
  function winPctFromEval(ev) {
    const cp = Math.max(-10000, Math.min(10000, evalToCp(ev)));
    return 50 + 50 * (2 / (1 + Math.exp(-0.00368208 * cp)) - 1);
  }
  function formatEval(ev, perspective = 'white') {
    const mult = perspective === 'white' ? 1 : -1;
    const value = Number(ev && ev.value ? ev.value : 0) * mult;
    if (ev && ev.type === 'mate') {
      if (value > 0) return `+M${Math.abs(value)}`;
      if (value < 0) return `-M${Math.abs(value)}`;
      return '0.00';
    }
    return `${value >= 0 ? '+' : '-'}${(Math.abs(value) / 100).toFixed(2)}`;
  }

  // ---------------------------------------------------------------------------
  // Lookups and board helpers
  // ---------------------------------------------------------------------------
  function getAnalysisByPly(ply) {
    if (!state.detail || ply == null) return null;
    return state.detail.analyses.find((a) => a.ply === ply) || null;
  }
  function getMoveByPly(ply) {
    if (!state.detail || ply == null) return null;
    return state.detail.move_list.find((m) => m.ply === ply) || null;
  }
  function chooseInitialPly(detail) {
    if (!detail || !detail.analyses.length) return null;
    const flagged = detail.analyses.find((a) => FLAGGED.has(a.classification));
    return (flagged || detail.analyses[0]).ply;
  }
  function applyDefaultViewForPly(ply) {
    const a = getAnalysisByPly(ply);
    if (!a) { state.boardView = ply ? 'after' : 'before'; return; }
    state.boardView = FLAGGED.has(a.classification) ? 'after' : 'before';
  }
  function squareToXY(square, orient) {
    const file = FILES.indexOf(square[0]);
    const rank = Number(square[1]) - 1;
    const col = orient === 'white' ? file : 7 - file;
    const row = orient === 'white' ? 7 - rank : rank;
    return { x: col + 0.5, y: row + 0.5 };
  }
  function squareFromRC(row, col, orient) {
    const file = orient === 'white' ? col : 7 - col;
    const rank = orient === 'white' ? 7 - row : row;
    return FILES[file] + String(rank + 1);
  }
  function fenToGrid(fen, orient) {
    const grid = Array.from({ length: 8 }, () => Array(8).fill(null));
    const placement = String(fen || START_FEN).split(' ')[0];
    const rows = placement.split('/');
    for (let fr = 0; fr < 8; fr++) {
      let file = 0;
      for (const ch of (rows[fr] || '')) {
        if (/\d/.test(ch)) { file += Number(ch); continue; }
        const row = orient === 'white' ? fr : 7 - fr;
        const col = orient === 'white' ? file : 7 - file;
        if (row >= 0 && row < 8 && col >= 0 && col < 8) {
          grid[row][col] = { color: ch === ch.toUpperCase() ? 'w' : 'b', type: ch.toLowerCase() };
        }
        file += 1;
      }
    }
    return grid;
  }
  function pieceHTML(piece) {
    if (!piece) return '';
    const type = String(piece.type || '').toUpperCase();
    const name = PIECE_NAMES[type] || 'Piece';
    return `<span class="piece ${piece.color}"><img class="piece-img" src="/static/pieces/${piece.color}${type}.svg" alt="${piece.color === 'w' ? 'White' : 'Black'} ${name}" draggable="false"></span>`;
  }
  function arrowHTML(uci, color, orient) {
    if (!uci || uci.length < 4) return '';
    const from = squareToXY(uci.slice(0, 2), orient);
    const to = squareToXY(uci.slice(2, 4), orient);
    const dx = to.x - from.x, dy = to.y - from.y;
    const len = Math.hypot(dx, dy) || 1;
    const ux = dx / len, uy = dy / len;
    const sx = from.x + ux * 0.14, sy = from.y + uy * 0.14;
    const ex = to.x - ux * 0.24, ey = to.y - uy * 0.24;
    const colors = { green: '#1f9a63', red: '#d43f31', blue: '#2a6f97' };
    const stroke = colors[color] || colors.green;
    return `<circle cx="${from.x.toFixed(3)}" cy="${from.y.toFixed(3)}" r="0.075" fill="${stroke}" opacity="0.92"/><line x1="${sx.toFixed(3)}" y1="${sy.toFixed(3)}" x2="${ex.toFixed(3)}" y2="${ey.toFixed(3)}" stroke="${stroke}" stroke-width="0.135" stroke-linecap="round" marker-end="url(#arrow-${color})" opacity="0.93"/>`;
  }

  // ---------------------------------------------------------------------------
  // Engine status and modal
  // ---------------------------------------------------------------------------
  function renderEngineStatus() {
    const e = state.engine;
    if (!e) return;
    const pill = $('#engine-pill');
    pill.classList.toggle('fallback', !e.available);
    $('#engine-pill-text').textContent = e.available ? `${e.version || 'Stockfish'} ready` : 'Fallback engine';
    pill.title = e.available ? 'Stockfish is ready. Click for engine details.' : 'Stockfish was not found. Click for setup help.';
    const hero = $('#hero-engine-note');
    if (!hero) return;
    hero.classList.toggle('fallback', !e.available);
    if (e.available) {
      hero.innerHTML = `<span class="engine-ok" aria-hidden="true">✓</span><div><strong>${esc(e.version || 'Stockfish')} is ready.</strong><small>Every move is checked before and after it is played, with the top 3 engine lines at depth ${state.depth}.</small></div>`;
    } else {
      hero.innerHTML = `<span class="engine-warn" aria-hidden="true">!</span><div><strong>Stockfish is not installed.</strong><small>The app will use a material-only fallback, which is not real engine analysis. <button type="button" class="text-btn" id="hero-setup-btn">Setup help</button></small></div>`;
    }
  }

  function openEngineModal() {
    const modal = $('#engine-modal');
    const e = state.engine || {};
    const title = $('#engine-modal-title');
    const body = $('#engine-modal-body');
    if (e.available) {
      title.textContent = `${e.version || 'Stockfish'} is ready.`;
      body.innerHTML = `<span class="modal-status ok">Stockfish detected</span>
        <p>Every move in the game, yours and your opponent's, is checked before and after it is played with MultiPV set to 3. Each position is searched once and reused for the next move. The coach only describes these engine facts. An optional LLM can reword the coaching text, but it never supplies moves or scores.</p>
        <h3>Binary in use</h3><pre>${esc(e.path || '')}</pre>
        <h3>Use a different binary</h3>
        <p>Set <code>STOCKFISH_PATH</code> before starting the server:</p>
        <pre>STOCKFISH_PATH=/path/to/stockfish uvicorn app.main:app --port 3000</pre>`;
    } else {
      title.textContent = 'Install Stockfish for real analysis.';
      const commands = (e.install_commands || []).map((line) => `# ${line}`).join('\n');
      body.innerHTML = `<span class="modal-status warn">Stockfish not found</span>
        <p>The app is running with a visible fallback: a one-ply material check. It is useful for practice only and is <strong>not</strong> Stockfish analysis.</p>
        <h3>Easiest install (no admin rights)</h3>
        <pre>python scripts/install_stockfish.py</pre>
        <h3>Or use a package manager</h3><pre>${esc(commands)}</pre>
        <h3>Custom binary</h3>
        <pre>STOCKFISH_PATH=/path/to/stockfish uvicorn app.main:app --port 3000</pre>
        <p>Restart the server after installing. The engine badge in the top bar should turn green.</p>`;
    }
    modal.classList.remove('hidden');
    $('#engine-modal-close').focus();
  }
  function closeEngineModal() { $('#engine-modal').classList.add('hidden'); }

  // ---------------------------------------------------------------------------
  // Views
  // ---------------------------------------------------------------------------
  function applyVisibility() {
    const showPatterns = state.view === 'patterns';
    const showReview = state.view === 'review' && !!state.detail;
    const showImport = !showPatterns && !showReview;
    $('#import-view').classList.toggle('hidden', !showImport);
    $('#review-view').classList.toggle('hidden', !showReview);
    $('#patterns-view').classList.toggle('hidden', !showPatterns);
    $('#nav-review').classList.toggle('active', !showPatterns);
    $('#nav-patterns').classList.toggle('active', showPatterns);
  }

  function showView(view) {
    if (view === 'review' && !state.detail) view = 'import';
    state.view = view;
    applyVisibility();
    if (view === 'review') renderAll();
    if (view === 'patterns') loadPatterns(false);
    if (view === 'import') window.scrollTo({ top: 0, behavior: 'smooth' });
  }

  function renderAll() {
    applyVisibility();
    renderGames();
    if (state.detail) {
      renderBoardTop();
      renderBoard();
      renderEvalBar();
      renderBoardControls();
      renderMoves();
      renderCoach();
      renderProgress();
    }
  }

  // ---------------------------------------------------------------------------
  // Import form
  // ---------------------------------------------------------------------------
  function setPlatform(platform) {
    state.platform = platform;
    $$('.import-tab').forEach((btn) => btn.classList.toggle('active', btn.dataset.platform === platform));
    $('#pgn-panel').classList.toggle('hidden', platform !== 'pgn');
    $('#username-panel').classList.toggle('hidden', platform === 'pgn');
    $('#pgn-color-field').classList.toggle('hidden', platform !== 'pgn');
    $('#max-games-field').classList.toggle('hidden', platform === 'pgn');
    if (platform === 'lichess') {
      $('#username-label').textContent = 'Lichess username';
      $('#username-input').placeholder = 'e.g. DrNykterstein';
      $('#username-hint').textContent = 'Fetches your most recent public Lichess games. Your side is detected from each game.';
    } else if (platform === 'chesscom') {
      $('#username-label').textContent = 'Chess.com username';
      $('#username-input').placeholder = 'e.g. Hikaru';
      $('#username-hint').textContent = 'Fetches your most recent public Chess.com games. Your side is detected from each game.';
    }
    hideImportError();
  }
  function showImportError(message) {
    const el = $('#import-error');
    el.textContent = message;
    el.classList.remove('hidden');
  }
  function hideImportError() { $('#import-error').classList.add('hidden'); }
  function setImportBusy(busy) {
    const btn = $('#import-submit');
    btn.disabled = busy;
    btn.innerHTML = busy ? '<span class="spinner light"></span> Importing…' : 'Import &amp; review';
  }
  function loadSample() {
    setPlatform('pgn');
    $('#pgn-input').value = SAMPLE_PGN;
    $('#pgn-color').value = 'white';
    hideImportError();
    toast('Sample game loaded. Press "Import & review" to analyse it.');
  }

  async function handleImportSubmit(event) {
    event.preventDefault();
    const platform = state.platform;
    const body = { platform };
    if (platform === 'pgn') {
      body.pgn = $('#pgn-input').value;
      body.user_color = $('#pgn-color').value;
      body.max_games = 10;
      if (!body.pgn.trim()) { showImportError('Paste a PGN first, or load the sample game.'); return; }
    } else {
      body.username = $('#username-input').value.trim();
      body.user_color = 'auto';
      body.max_games = Number($('#max-games').value) || 5;
      if (!body.username) { showImportError(platform === 'lichess' ? 'Enter a Lichess username first.' : 'Enter a Chess.com username first.'); return; }
    }
    hideImportError();
    setImportBusy(true);
    try {
      const result = await api('/api/games/import', { method: 'POST', body: JSON.stringify(body) });
      await refreshGames();
      const first = result.games[0];
      if (result.created > 0) {
        toast(`Imported ${result.created} new game${result.created === 1 ? '' : 's'}.`);
      } else {
        toast('That game is already in your library. Opening it.');
      }
      await openGame(first.id);
      if (state.detail && state.detail.game.status === 'pending') await startAnalysis(first.id);
    } catch (err) {
      showImportError(err.message);
    } finally {
      setImportBusy(false);
    }
  }

  // ---------------------------------------------------------------------------
  // Games sidebar
  // ---------------------------------------------------------------------------
  function mergeGameSummary(game) {
    if (!game) return;
    const index = state.games.findIndex((g) => g.id === game.id);
    if (index >= 0) state.games[index] = { ...state.games[index], ...game };
    else state.games.unshift(game);
  }
  async function refreshGames() {
    try {
      const data = await api('/api/games');
      state.games = data.games || [];
    } catch (err) {
      toast(err.message, 'error');
    }
    renderGames();
  }
  function dateShort(date) {
    const s = String(date || '');
    if (/^\d{4}\.\d{2}\.\d{2}$/.test(s)) return s.replace(/\./g, '-');
    if (/^\d{4}-\d{2}-\d{2}/.test(s)) return s.slice(0, 10);
    return s;
  }
  function gameCardHTML(g) {
    const active = state.detail && state.detail.game.id === g.id;
    const status = g.status || 'pending';
    let statusText = 'Not analysed';
    if (status === 'queued') statusText = 'Queued';
    else if (status === 'analyzing') statusText = `Analysing ${g.progress_moves}/${g.total_moves || '?'}`;
    else if (status === 'done') statusText = 'Analysed';
    else if (status === 'error') statusText = 'Failed';
    const metaBits = [g.event, dateShort(g.date), g.opening].filter(Boolean);
    let foot = '';
    if (status === 'pending') {
      foot = `<div class="counts-line">Open the game to analyse every move.</div>`;
    } else if (status === 'queued' || status === 'analyzing') {
      const pct = g.total_moves > 0 ? Math.round(100 * g.progress_moves / g.total_moves) : 0;
      foot = `<div class="mini-progress"><span style="width:${pct}%"></span></div>`;
    } else if (status === 'done') {
      const c = g.counts || {};
      const parts = [];
      if (c.Blunder) parts.push(`<span class="c-blunder"><strong>${c.Blunder}</strong> blunder${c.Blunder === 1 ? '' : 's'}</span>`);
      if (c.Mistake) parts.push(`<span class="c-mistake"><strong>${c.Mistake}</strong> mistake${c.Mistake === 1 ? '' : 's'}</span>`);
      if (c.Inaccuracy) parts.push(`<span class="c-inaccuracy"><strong>${c.Inaccuracy}</strong> inaccurac${c.Inaccuracy === 1 ? 'y' : 'ies'}</span>`);
      if (parts.length) foot = `<div class="counts-line">${parts.join(' · ')}</div>`;
      else foot = `<div class="counts-line clean">No flagged moves in this game.</div>`;
    } else if (status === 'error') {
      foot = `<div class="counts-line failed" title="${esc(g.error || '')}">${esc(g.error || 'Analysis stopped. Open the game and try again.')}</div>`;
    }
    return `<div class="game-card ${active ? 'active' : ''}" role="button" tabindex="0" data-game-id="${g.id}" aria-label="Open game ${esc(g.white)} versus ${esc(g.black)}">
      <div class="game-card-top"><span class="source-pill">${esc(SOURCE_LABELS[g.source] || g.source || 'Game')}</span><span class="status-pill ${esc(status)}">${esc(statusText)}</span></div>
      <div class="gp-row"><span class="gp-color white"></span><span class="gp-name ${g.user_color === 'white' ? 'me' : ''}">${esc(g.white)}</span>${g.user_color === 'white' ? '<span class="you-pill">You</span>' : ''}<span class="gp-elo">${g.white_elo ? esc(g.white_elo) : ''}</span></div>
      <div class="gp-row"><span class="gp-color black"></span><span class="gp-name ${g.user_color === 'black' ? 'me' : ''}">${esc(g.black)}</span>${g.user_color === 'black' ? '<span class="you-pill">You</span>' : ''}<span class="gp-elo">${g.black_elo ? esc(g.black_elo) : ''}</span></div>
      <div class="game-foot"><span class="result-badge">${esc(g.result || '*')}</span><span class="game-meta-text">${esc(metaBits.join(' · ') || 'Chess game')}</span></div>
      ${foot}
    </div>`;
  }
  function renderGames() {
    const list = $('#games-list');
    const count = $('#games-count');
    if (!list || !count) return;
    count.textContent = String(state.games.length);
    if (!state.games.length) {
      list.innerHTML = '<p class="empty-note">No games yet. Import a PGN or a username.</p>';
      return;
    }
    list.innerHTML = state.games.map(gameCardHTML).join('');
  }
  function onGamesListClick(event) {
    const card = event.target.closest('[data-game-id]');
    if (!card) return;
    const id = Number(card.dataset.gameId);
    if (id && (!state.detail || state.detail.game.id !== id)) openGame(id);
  }
  function onGamesListKey(event) {
    if (event.key !== 'Enter' && event.key !== ' ') return;
    const card = event.target.closest('[data-game-id]');
    if (!card) return;
    event.preventDefault();
    const id = Number(card.dataset.gameId);
    if (id && (!state.detail || state.detail.game.id !== id)) openGame(id);
  }

  // ---------------------------------------------------------------------------
  // Opening games and polling analysis
  // ---------------------------------------------------------------------------
  function stopPolling() {
    if (state.pollTimer) clearTimeout(state.pollTimer);
    state.pollTimer = null;
    state.pollGameId = null;
  }

  async function openGame(id, targetPly = null) {
    stopPolling();
    const switching = !state.detail || state.detail.game.id !== id;
    state.sandbox = null;
    state.view = 'review';
    if (switching) { state.currentPly = null; state.boardView = 'before'; }
    let detail;
    try {
      detail = await api(`/api/games/${id}`);
    } catch (err) {
      toast(err.message, 'error');
      return;
    }
    state.detail = detail;
    if (targetPly != null && detail.move_list.some((m) => m.ply === targetPly)) {
      state.currentPly = targetPly;
      applyDefaultViewForPly(targetPly);
    } else if (switching) {
      state.currentPly = chooseInitialPly(detail);
      applyDefaultViewForPly(state.currentPly);
    } else if (!getAnalysisByPly(state.currentPly)) {
      state.currentPly = chooseInitialPly(detail);
      applyDefaultViewForPly(state.currentPly);
    }
    mergeGameSummary(detail.game);
    syncDepthSelects();
    renderAll();
    if (detail.game.status === 'queued' || detail.game.status === 'analyzing') startPolling(id);
  }

  function startPolling(gameId) {
    stopPolling();
    state.pollGameId = gameId;
    const tick = async () => {
      if (state.pollGameId !== gameId) return;
      let summary;
      try {
        const status = await api(`/api/games/${gameId}/status`);
        summary = status.game;
      } catch (err) {
        if (state.pollGameId === gameId) state.pollTimer = setTimeout(tick, 1500);
        return;
      }
      if (state.pollGameId !== gameId) return;
      const active = state.detail && state.detail.game.id === gameId;
      const finished = summary.status === 'done' || summary.status === 'error';
      const prev = active ? state.detail.game : null;
      const changed = !prev || summary.progress_moves !== prev.progress_moves || summary.status !== prev.status;
      if (active && changed) {
        // Only download the full game (all move explanations) when new rows arrived.
        let detail;
        try {
          detail = await api(`/api/games/${gameId}`);
        } catch (err) {
          if (state.pollGameId === gameId) state.pollTimer = setTimeout(tick, 1500);
          return;
        }
        if (state.pollGameId !== gameId) return;
        if (state.detail && state.detail.game.id === gameId) {
          state.detail = detail;
          if (finished && !getAnalysisByPly(state.currentPly)) {
            state.currentPly = chooseInitialPly(detail);
            applyDefaultViewForPly(state.currentPly);
          }
        }
      }
      mergeGameSummary(summary);
      renderGames();
      if (active) renderAll();
      if (finished) {
        stopPolling();
        state.patterns = null;
        if (summary.status === 'done') {
          if (active) toast('Analysis complete.');
          if (state.view === 'patterns') loadPatterns(true);
        } else if (active) {
          toast(`Analysis stopped: ${summary.error || 'engine error'}`, 'error');
        }
      } else {
        state.pollTimer = setTimeout(tick, 750);
      }
    };
    state.pollTimer = setTimeout(tick, 450);
  }

  async function startAnalysis(gameId = null) {
    const id = gameId || (state.detail && state.detail.game.id);
    if (!id) return;
    try {
      const result = await api(`/api/games/${id}/analyze`, {
        method: 'POST', body: JSON.stringify({ depth: state.depth, multi_pv: 3 })
      });
      mergeGameSummary(result.game);
      state.patterns = null;
      if (state.detail && state.detail.game.id === id) {
        state.detail.game = result.game;
        state.detail.analyses = [];
        state.detail.move_list.forEach((m) => { m.classification = null; });
        state.currentPly = null;
        state.sandbox = null;
        state.boardView = 'before';
        renderAll();
      }
      renderGames();
      startPolling(id);
    } catch (err) {
      if (err.status === 409) {
        toast('This game is already being analysed.');
        if (state.detail && state.detail.game.id === id) startPolling(id);
      } else {
        toast(err.message, 'error');
      }
    }
  }

  // ---------------------------------------------------------------------------
  // Board, eval bar and controls
  // ---------------------------------------------------------------------------
  function boardSituation() {
    const sb = state.sandbox;
    const orient = state.detail ? state.detail.user_color : 'white';
    const info = {
      orient, fen: START_FEN, lastMoveUci: null, greenUci: null, blueUci: null, redUci: null,
      selectedSq: null, legalTargets: null, overlay: null, interactive: false, text: 'Select a move from the list to see what happened.'
    };
    if (!state.detail) return info;

    if (sb && sb.active) {
      const base = getAnalysisByPly(sb.analysisPly);
      info.fen = sb.result ? sb.result.analysis.fen_after : sb.fenBefore;
      if (sb.pending) {
        info.overlay = `Checking ${sb.pendingLabel || 'your move'}…`;
        info.text = `${sb.pendingLabel || 'Your move'} is being checked with ${sb.engineLabel || 'the engine'}.`;
      } else if (sb.result) {
        const a = sb.result.analysis;
        info.lastMoveUci = a.uci;
        info.redUci = a.refutation ? a.refutation.uci : null;
        info.text = a.refutation
          ? `You tried ${a.san}. Red arrow: the opponent's refutation, ${a.refutation.san}.`
          : `You tried ${a.san}. There is no reply to show.`;
      } else if (sb.error) {
        info.text = 'Try another move, or go back to the review.';
      } else if (sb.selected) {
        info.selectedSq = sb.selected;
        info.interactive = true;
        info.text = 'Now click a highlighted square to try this move.';
      } else {
        info.interactive = !!sb.legalMoves && !sb.loadingLegal;
        info.text = sb.loadingLegal || !sb.legalMoves
          ? 'Setting up the position…'
          : `Pick a piece and try a different move instead of ${base ? base.san : 'the game move'}.`;
      }
      if (info.interactive && sb.legalMoves) {
        const targets = new Map();
        for (const mv of sb.legalMoves) if (mv.from === sb.selected) targets.set(mv.to, true);
        info.legalTargets = targets;
      }
      return info;
    }

    const move = getMoveByPly(state.currentPly);
    const analysis = getAnalysisByPly(state.currentPly);
    if (move) info.lastMoveUci = move.uci;
    if (analysis) {
      if (state.boardView === 'after') {
        info.fen = analysis.fen_after;
        info.redUci = analysis.refutation ? analysis.refutation.uci : null;
        const isUserMove = !move || move.is_user;
        if (analysis.refutation) {
          if (FLAGGED.has(analysis.classification)) {
            info.text = isUserMove
              ? `Red arrow: ${analysis.refutation.san} is how the opponent punishes ${analysis.san}. Switch to "Best move" to see what you should have played.`
              : `Red arrow: ${analysis.refutation.san} is your best reply to ${analysis.san}. Switch to "Best move" to see what your opponent should have played.`;
          } else {
            info.text = isUserMove
              ? `Red arrow: ${analysis.refutation.san} is the opponent's best reply. There is no punishment for a best move.`
              : `Red arrow: ${analysis.refutation.san} is your best reply to a good move by your opponent.`;
          }
        } else {
          info.text = `There is no reply to ${analysis.san}: the game ends here.`;
        }
      } else {
        info.fen = analysis.fen_before;
        info.greenUci = analysis.best_move.uci;
        info.blueUci = analysis.uci !== analysis.best_move.uci ? analysis.uci : null;
        const actor = move && !move.is_user ? 'your opponent' : 'you';
        info.text = info.blueUci
          ? `Green arrow: Stockfish's best move, ${analysis.best_move.san}. Blue arrow: the move ${actor} played, ${analysis.san}.`
          : `Green arrow: Stockfish's best move, ${analysis.best_move.san}. It is also the move ${actor} played.`;
      }
    } else if (move) {
      info.fen = move.fen_after;
      info.text = 'Waiting for the engine to review this move.';
      if (state.detail.game.status === 'pending') info.text = 'Analyse this game to review every move.';
    } else {
      info.fen = START_FEN;
      info.text = state.detail.game.status === 'done'
        ? 'Select a move from the list to see what happened.'
        : "Press \"Analyze game\" to check every move, yours and your opponent's.";
    }
    return info;
  }

  function renderBoard() {
    const boardEl = $('#board');
    const squaresEl = $('#board-squares');
    const arrowsEl = $('#board-arrows');
    if (!boardEl || !squaresEl || !arrowsEl) return;
    const info = boardSituation();
    const orient = info.orient;
    const grid = fenToGrid(info.fen, orient);
    const lastFrom = info.lastMoveUci ? info.lastMoveUci.slice(0, 2) : null;
    const lastTo = info.lastMoveUci ? info.lastMoveUci.slice(2, 4) : null;

    let html = '';
    for (let row = 0; row < 8; row++) {
      for (let col = 0; col < 8; col++) {
        const sq = squareFromRC(row, col, orient);
        const file = FILES.indexOf(sq[0]);
        const rank = Number(sq[1]) - 1;
        const light = (file + rank) % 2 === 1;
        const classes = ['square', light ? 'light' : 'dark'];
        if (info.lastMoveUci && (sq === lastFrom || sq === lastTo)) classes.push('last-move');
        if (info.selectedSq === sq) classes.push('selected');
        if (info.legalTargets && info.legalTargets.has(sq)) classes.push(grid[row][col] ? 'legal-capture' : 'legal-move');
        let coords = '';
        if (col === 0) coords += `<span class="coord coord-rank">${rank + 1}</span>`;
        if (row === 7) coords += `<span class="coord coord-file">${sq[0]}</span>`;
        html += `<button type="button" class="${classes.join(' ')}" data-square="${sq}" role="gridcell" aria-label="${sq}${grid[row][col] ? ', ' + (grid[row][col].color === 'w' ? 'white ' : 'black ') + grid[row][col].type : ', empty'}">${coords}${pieceHTML(grid[row][col])}</button>`;
      }
    }
    squaresEl.innerHTML = html;
    boardEl.classList.toggle('interactive', !!info.interactive);

    const defs = `<defs>
      <marker id="arrow-green" viewBox="0 0 10 10" refX="6.5" refY="5" markerWidth="4.6" markerHeight="4.6" orient="auto-start-reverse" markerUnits="strokeWidth"><path d="M0,0 L10,5 L0,10 z" fill="#1f9a63"/></marker>
      <marker id="arrow-red" viewBox="0 0 10 10" refX="6.5" refY="5" markerWidth="4.6" markerHeight="4.6" orient="auto-start-reverse" markerUnits="strokeWidth"><path d="M0,0 L10,5 L0,10 z" fill="#d43f31"/></marker>
      <marker id="arrow-blue" viewBox="0 0 10 10" refX="6.5" refY="5" markerWidth="4.6" markerHeight="4.6" orient="auto-start-reverse" markerUnits="strokeWidth"><path d="M0,0 L10,5 L0,10 z" fill="#2a6f97"/></marker>
    </defs>`;
    let arrows = '';
    if (info.greenUci) arrows += arrowHTML(info.greenUci, 'green', orient);
    if (info.blueUci) arrows += arrowHTML(info.blueUci, 'blue', orient);
    if (info.redUci) arrows += arrowHTML(info.redUci, 'red', orient);
    arrowsEl.innerHTML = defs + arrows;

    const oldOverlay = boardEl.querySelector('.board-overlay');
    if (oldOverlay) oldOverlay.remove();
    if (info.overlay) {
      const overlay = document.createElement('div');
      overlay.className = 'board-overlay';
      overlay.innerHTML = `<span class="spinner light"></span><span>${esc(info.overlay)}</span>`;
      boardEl.appendChild(overlay);
    }
    const hint = $('#board-hint');
    if (hint) hint.textContent = info.text;
  }

  function getEvalForBar() {
    if (!state.detail) return { type: 'cp', value: 0 };
    const sb = state.sandbox;
    if (sb && sb.active) {
      if (sb.result) return sb.result.analysis.eval_after;
      const base = getAnalysisByPly(sb.analysisPly);
      return base ? base.eval_before : { type: 'cp', value: 0 };
    }
    const a = getAnalysisByPly(state.currentPly);
    if (a) return state.boardView === 'after' ? a.eval_after : a.eval_before;
    if (state.currentPly != null) {
      const candidates = state.detail.analyses.filter((x) => x.ply <= state.currentPly);
      if (candidates.length) return candidates[candidates.length - 1].eval_after;
    }
    return { type: 'cp', value: 0 };
  }
  function renderEvalBar() {
    const ev = getEvalForBar();
    const winWhite = Math.max(0, Math.min(100, winPctFromEval(ev)));
    const fill = $('#eval-fill');
    if (fill) fill.style.height = `${Math.max(3, Math.min(97, winWhite))}%`;
    const tag = $('#eval-tag');
    if (tag) tag.textContent = formatEval(ev, 'white');
    const bar = $('#eval-bar');
    if (bar) {
      bar.title = `White win chance ${winWhite.toFixed(0)}% · Black ${(100 - winWhite).toFixed(0)}%`;
      bar.setAttribute('aria-label', bar.title);
    }
  }

  function renderBoardTop() {
    if (!state.detail) return;
    const g = state.detail.game;
    const sb = state.sandbox;
    const ply = state.currentPly;
    const move = getMoveByPly(ply);
    const a = getAnalysisByPly(ply);
    let eyebrow = 'Starting position';
    let title = 'Before move 1';
    let subtitle = state.detail.move_list.length ? 'Select a move from the list to start the review.' : 'This game has no moves.';
    if (sb && sb.active) {
      const base = getAnalysisByPly(sb.analysisPly);
      eyebrow = 'Try your move';
      if (sb.result) {
        title = `You tried ${base ? `${base.move_number}${base.color === 'black' ? '…' : '.'} ` : ''}${sb.result.analysis.san}`;
        subtitle = 'Engine feedback on your alternative.';
      } else {
        title = `Before ${base ? `${base.move_number}${base.color === 'black' ? '…' : '.'} ` : ''}${base ? base.san : 'your move'}`;
        subtitle = 'Test another move from this exact position.';
      }
    } else if (move) {
      const prefix = `${move.move_number}${move.color === 'black' ? '…' : '.'}`;
      eyebrow = `Move ${move.move_number} · ${move.is_user ? 'Your move' : 'Opponent'}`;
      title = `${prefix} ${move.san}`;
      if (a) {
        const mine = move.is_user;
        if (state.boardView === 'after') {
          if (FLAGGED.has(a.classification)) {
            subtitle = mine
              ? 'Board after your move. The red arrow shows the punishment.'
              : 'Board after the opponent\'s move. The red arrow shows your best reply.';
          } else {
            subtitle = mine
              ? 'Board after your move. The red arrow shows the opponent\'s best reply.'
              : 'Board after the opponent\'s move. The red arrow shows your best reply.';
          }
        } else {
          subtitle = mine
            ? 'Board before your move. The green arrow shows the best move.'
            : 'Board before the opponent\'s move. The green arrow shows their best move.';
        }
      } else if (move.is_user) {
        subtitle = g.status === 'pending' ? 'Not analysed yet. Run the engine to review this move.' : g.status === 'done' ? 'No saved analysis for this move.' : 'Board after your move.';
      } else {
        subtitle = g.status === 'done' ? 'No saved analysis for this move.' : 'Board after the opponent\'s move.';
      }
    }
    $('#board-eyebrow').textContent = eyebrow;
    $('#board-title').textContent = title;
    $('#board-subtitle').textContent = subtitle;

    const orient = state.detail.user_color;
    const topColor = orient === 'white' ? 'black' : 'white';
    const bottomColor = orient === 'white' ? 'white' : 'black';
    const strip = (color) => {
      const name = color === 'white' ? g.white : g.black;
      const elo = color === 'white' ? g.white_elo : g.black_elo;
      return `<span class="player-dot ${color}"></span><span class="player-name">${esc(name)}</span>${color === g.user_color ? '<span class="you-pill">You</span>' : ''}${elo ? `<span class="player-rating">${esc(elo)}</span>` : ''}`;
    };
    $('#player-top').innerHTML = strip(topColor);
    $('#player-bottom').innerHTML = strip(bottomColor);

    const btn = $('#analyze-btn');
    const busy = g.status === 'queued' || g.status === 'analyzing';
    btn.disabled = busy;
    if (busy) btn.innerHTML = '<span class="spinner light"></span> Analysing…';
    else if (g.status === 'pending') btn.textContent = 'Analyze game';
    else if (g.status === 'error') btn.textContent = 'Try analysis again';
    else btn.textContent = 'Re-analyze';
    $('#review-depth').value = String(state.depth);
  }

  function renderBoardControls() {
    const moves = state.detail ? state.detail.move_list : [];
    const index = currentIndex();
    $('#first-btn').disabled = !moves.length || state.currentPly == null;
    $('#prev-btn').disabled = !moves.length || index <= 0;
    $('#next-btn').disabled = !moves.length || index >= moves.length - 1;
    $('#last-btn').disabled = !moves.length || index >= moves.length - 1;
    const hasAnalysis = !!getAnalysisByPly(state.currentPly);
    const disabled = !hasAnalysis || !!(state.sandbox && state.sandbox.active);
    $$('#view-toggle .toggle-btn').forEach((btn) => {
      btn.disabled = disabled;
      btn.classList.toggle('active', !disabled && btn.dataset.view === state.boardView);
    });
  }
  function currentIndex() {
    if (!state.detail || state.currentPly == null) return -1;
    return state.detail.move_list.findIndex((m) => m.ply === state.currentPly);
  }
  function goToPly(ply) {
    if (!state.detail) return;
    state.sandbox = null;
    state.currentPly = ply;
    applyDefaultViewForPly(ply);
    renderAll();
  }
  function goPrev() {
    if (!state.detail) return;
    const moves = state.detail.move_list;
    const idx = currentIndex();
    const target = idx <= 0 ? null : moves[idx - 1].ply;
    if (target === null && state.currentPly == null) return;
    goToPly(target);
  }
  function goNext() {
    if (!state.detail) return;
    const moves = state.detail.move_list;
    const idx = currentIndex();
    if (idx >= moves.length - 1) return;
    goToPly(moves[idx + 1].ply);
  }
  function renderProgress() {
    if (!state.detail) return;
    const g = state.detail.game;
    const wrap = $('#analysis-progress');
    const busy = g.status === 'queued' || g.status === 'analyzing';
    wrap.classList.toggle('hidden', !busy);
    if (!busy) return;
    const total = Number(g.total_moves || 0);
    const done = Number(g.progress_moves || 0);
    const pct = total > 0 ? Math.round(100 * done / total) : 0;
    $('#progress-label').textContent = g.status === 'queued' ? 'Queued for analysis…' : `Analysing every move · ${done} of ${total || '?'} done`;
    $('#progress-pct').textContent = `${pct}%`;
    $('#progress-fill').style.width = `${pct}%`;
  }

  function uploadMovesHTML() {
    if (!state.detail) return '';
    const moves = state.detail.move_list;
    if (!moves.length) return '<p class="empty-note">This game has no moves.</p>';
    let html = '';
    for (let i = 0; i < moves.length; i += 2) {
      const white = moves[i];
      const black = moves[i + 1] || null;
      const activeRow = (white && white.ply === state.currentPly) || (black && black.ply === state.currentPly);
      const btn = (m) => {
        if (!m) return '<span class="move-btn placeholder">—</span>';
        const active = m.ply === state.currentPly;
        const mark = m.classification ? `<span class="move-mark ${clsSlug(m.classification)}"></span>` : '';
        const title = `${m.san}${m.classification ? ` — ${m.classification}` : ''}`;
        return `<button type="button" class="move-btn ${m.is_user ? 'user' : ''} ${active ? 'active' : ''}" data-ply="${m.ply}" title="${esc(title)}">${esc(m.san)}${mark}</button>`;
      };
      html += `<div class="move-row ${activeRow ? 'active' : ''}"><span class="move-num">${white ? white.move_number : Math.floor(i / 2) + 1}.</span>${btn(white)}${btn(black)}</div>`;
    }
    return html;
  }
  function renderMoves() {
    const list = $('#moves-list');
    if (!list) return;
    list.innerHTML = uploadMovesHTML();
    const active = list.querySelector('.move-btn.active');
    if (active) {
      const aRect = active.getBoundingClientRect();
      const lRect = list.getBoundingClientRect();
      if (aRect.top < lRect.top) list.scrollTop -= (lRect.top - aRect.top) + 8;
      else if (aRect.bottom > lRect.bottom) list.scrollTop += (aRect.bottom - lRect.bottom) + 8;
    }
  }

  // ---------------------------------------------------------------------------
  // Coach panel
  // ---------------------------------------------------------------------------
  function analysisPanelHTML(a, opts = {}) {
    const sandbox = !!opts.sandbox;
    const engineFallback = !!opts.engineFallback || !!(state.detail && state.detail.game.engine_fallback && !sandbox);
    const ex = a.explanation || {};
    const flagged = FLAGGED.has(a.classification);
    const slug = clsSlug(a.classification);
    const exFallback = sandbox && state.sandbox && state.sandbox.result ? !!state.sandbox.result.engine.is_fallback : !!(state.detail && state.detail.game.engine_fallback);
    const label = a.color === 'black' ? `${a.move_number}…` : `${a.move_number}.`;
    const isUserMove = sandbox ? true : !!(state.detail && a.color === state.detail.user_color);
    const eyebrow = sandbox ? 'Try your move · engine feedback' : (isUserMove ? 'Coach explanation' : 'Coach explanation · opponent');
    const title = sandbox ? `You tried ${label} ${esc(a.san)}` : `Move ${label} ${esc(a.san)}`;
    const weakLabel = a.weakness_primary ? categoryLabel(a.weakness_primary) : '';
    const statMain = flagged ? `−${Number(a.loss_win_pct).toFixed(1)}%` : a.classification === 'Best' ? 'Top pick' : 'Theory';
    const statSmall = flagged ? (isUserMove ? 'win chance lost' : 'opponent lost') : phaseLabel(a.phase);
    const points = Array.isArray(ex.points) && ex.points.length ? ex.points : [];
    const pointsHTML = points.map((p) => {
      const kind = ['best', 'played', 'refutation'].includes(p.kind) ? p.kind : 'played';
      const glyph = kind === 'best' ? 'B' : kind === 'refutation' ? 'R' : 'Y';
      return `<div class="coach-point"><span class="point-dot ${kind}" aria-hidden="true">${glyph}</span><div><h4>${esc(p.label || '')}</h4><p>${esc(p.text || '')}</p></div></div>`;
    }).join('');
    const alts = Array.isArray(a.alternatives) ? a.alternatives : [];
    const altsHTML = alts.length ? `<details class="alt-lines" open>
        <summary>Top ${alts.length} engine lines</summary>
        <div class="alt-lines-head"><span>Line</span><span>Eval · White POV</span></div>
        ${alts.map((line, idx) => `<div class="alt-line ${idx === 0 ? 'first' : ''}"><span class="alt-rank">${idx + 1}</span><span class="alt-moves">${esc(line.pv_text || '')}</span><span class="alt-eval">${esc(formatEval(line.eval, 'white'))}</span></div>`).join('')}
      </details>` : '';
    const themes = Array.isArray(a.themes) && a.themes.length ? `<div class="theme-row">${a.themes.slice(0, 5).map((theme) => `<span class="theme-chip">${esc(theme)}</span>`).join('')}</div>` : '';
    const actions = sandbox
      ? `<div class="sandbox-actions"><button type="button" class="btn btn-primary btn-wide" data-coach-action="sandbox-again">Try another move</button><button type="button" class="btn btn-ghost btn-wide" data-coach-action="exit-sandbox">Back to review</button></div>`
      : flagged && isUserMove
        ? `<button type="button" class="btn btn-primary btn-wide" data-coach-action="try-move">Try your move <span aria-hidden="true">→</span></button><p class="sandbox-teaser">Test a different move from this position and get instant engine feedback.</p>`
        : '';
    const sourceText = ex.source === 'llm'
      ? 'Coach wording refined by an LLM from the engine facts. The engine data was not generated by the LLM.'
      : 'Grounded in the pre-computed engine output.';
    const fallbackNote = exFallback ? ' <span class="fallback-warning">Material fallback, not Stockfish — install Stockfish for real coaching.</span>' : '';
    return `<div class="coach-head">
        <div><p class="eyebrow small">${eyebrow}</p><h2>${title}</h2>
          <div class="badge-row"><span class="badge ${slug}">${esc(a.classification)}</span>${!sandbox && !isUserMove ? '<span class="weak-tag">Opponent move</span>' : ''}${weakLabel && !sandbox ? `<span class="weak-tag">${esc(weakLabel)}</span>` : ''}</div>
        </div>
        <div class="loss-stat ${slug}"><strong>${statMain}</strong><small>${statSmall}</small></div>
      </div>
      <div class="coach-summary">${esc(ex.summary || '')}</div>
      <div class="coach-points">${pointsHTML}</div>
      <div class="takeaway"><span class="takeaway-label">Takeaway</span><p>${esc(ex.takeaway || '')}</p></div>
      <div class="eval-grid">
        <div class="eval-cell"><small>Eval before</small><strong>${esc(ex.eval_before_text || formatEval(a.eval_before, state.detail ? state.detail.user_color : 'white'))}</strong></div>
        <div class="eval-cell"><small>${sandbox ? 'After your try' : isUserMove ? 'After your move' : 'After opponent'}</small><strong>${esc(ex.eval_after_text || formatEval(a.eval_after, state.detail ? state.detail.user_color : 'white'))}</strong></div>
        <div class="eval-cell"><small>Win chance</small><strong>${Math.round(a.win_before)}% → ${Math.round(a.win_after)}%</strong></div>
      </div>
      ${actions}
      ${altsHTML}
      ${themes}
      <p class="coach-source">${sourceText}${fallbackNote}</p>`;
  }

  function sandboxPanelHTML() {
    const sb = state.sandbox;
    const base = getAnalysisByPly(sb.analysisPly);
    if (!base) return '';
    const label = base.color === 'black' ? `${base.move_number}…` : `${base.move_number}.`;
    const head = `<div class="coach-head"><div><p class="eyebrow small">Try your move</p><h2>Test an alternative</h2><div class="badge-row"><span class="badge neutral">Instead of ${label} ${esc(base.san)}</span></div></div></div>
      <p class="sandbox-copy">You are back at the position before your move. Click one of your pieces, then a highlighted square. The engine checks your idea.</p>`;
    if (sb.pending) return `${head}<div class="info-box"><span class="spinner"></span> Checking <strong>${esc(sb.pendingLabel || 'your move')}</strong> with ${esc(sb.engineLabel || 'the engine')}…</div>`;
    if (sb.error) return `${head}<div class="error-box">${esc(sb.error)}</div><div class="sandbox-actions"><button type="button" class="btn btn-primary btn-wide" data-coach-action="sandbox-again">Try another move</button><button type="button" class="btn btn-ghost btn-wide" data-coach-action="exit-sandbox">Back to review</button></div>`;
    if (sb.result) return analysisPanelHTML(sb.result.analysis, { sandbox: true, engineFallback: sb.result.engine.is_fallback });
    if (sb.loadingLegal || !sb.legalMoves) return `${head}<div class="info-box"><span class="spinner"></span> Setting up the position…</div><div class="sandbox-actions"><button type="button" class="btn btn-ghost btn-wide" data-coach-action="exit-sandbox">Back to review</button></div>`;
    return `${head}<div class="info-box">Pick a piece to start. Once the engine answers, the board flips to your new position and the red arrow shows the best reply.</div><div class="sandbox-actions"><button type="button" class="btn btn-ghost btn-wide" data-coach-action="exit-sandbox">Back to review</button></div>`;
  }

  function renderCoach() {
    const panel = $('#coach-panel');
    if (!panel || !state.detail) return;
    const g = state.detail.game;
    const sb = state.sandbox;
    if (sb && sb.active) { panel.innerHTML = sandboxPanelHTML(); return; }
    const ply = state.currentPly;
    const a = getAnalysisByPly(ply);
    if (a) { panel.innerHTML = analysisPanelHTML(a); return; }
    const move = getMoveByPly(ply);
    const running = g.status === 'queued' || g.status === 'analyzing';
    const progressText = g.total_moves > 0 ? `${g.progress_moves} of ${g.total_moves} moves checked` : '';

    if (move && !move.is_user) {
      const nextUserAnalysis = state.detail.analyses.find((x) => x.ply > ply);
      const nextUserMove = state.detail.move_list.find((m) => m.is_user && m.ply > ply);
      const prevUserMove = [...state.detail.move_list].reverse().find((m) => m.is_user && m.ply < ply);
      panel.innerHTML = `<div class="coach-empty">
        <p class="eyebrow small">Opponent move</p>
        <h2>${move.move_number}${move.color === 'black' ? '…' : '.'} ${esc(move.san)}</h2>
        <div class="badge-row"><span class="badge neutral">Not your move</span></div>
        <p style="margin-top:12px">Your opponent played <strong>${esc(move.san)}</strong>. The board shows the position after that move. ${running ? 'The engine is still checking the moves.' : 'Pick any move from the list to see the coach.'}</p>
        ${nextUserAnalysis ? `<button type="button" class="btn btn-primary btn-wide" data-coach-action="goto-ply" data-ply="${nextUserAnalysis.ply}">Review your next move · ${esc(nextUserAnalysis.san)}</button>` : ''}
        ${!nextUserAnalysis && prevUserMove ? `<button type="button" class="btn btn-ghost btn-wide" data-coach-action="goto-ply" data-ply="${prevUserMove.ply}">Back to your previous move · ${esc(prevUserMove.san)}</button>` : ''}
      </div>`;
      return;
    }

    if (running) {
      panel.innerHTML = `<div class="coach-empty">
        <div class="empty-icon"><span class="spinner"></span></div>
        <p class="eyebrow small">Game review</p>
        <h2>Analysing every move…</h2>
        <p>${g.status === 'queued' ? 'This game is in the queue. ' : ''}Stockfish is checking every move, yours and your opponent's${progressText ? ` (${progressText})` : ''}. The first finished moves are clickable as they arrive.</p>
        <p style="margin-top:10px">Depth ${g.depth || state.depth} · top ${g.multi_pv || 3} engine lines per position.</p>
      </div>`;
      return;
    }

    if (g.status === 'error') {
      panel.innerHTML = `<div class="coach-empty">
        <div class="empty-icon">!</div>
        <p class="eyebrow small">Analysis stopped</p>
        <h2>The engine could not finish.</h2>
        <p>${esc(g.error || 'An unknown error stopped the analysis.')}</p>
        <button type="button" class="btn btn-primary btn-wide" data-coach-action="analyze">Try analysis again</button>
      </div>`;
      return;
    }

    if (g.status === 'pending') {
      panel.innerHTML = `<div class="coach-empty">
        <div class="empty-icon">♞</div>
        <p class="eyebrow small">Game review</p>
        <h2>Ready to analyse.</h2>
        <p>Stockfish will check the position before and after every move, yours and your opponent's, at depth ${state.depth}. You will get move labels, the best line, the refutation and a short coaching note for every move.</p>
        <button type="button" class="btn btn-primary btn-wide" data-coach-action="analyze">Analyse this game</button>
      </div>`;
      return;
    }

    if (move && move.is_user) {
      panel.innerHTML = `<div class="coach-empty">
        <div class="empty-icon">♟</div>
        <p class="eyebrow small">No review for this move</p>
        <h2>${move.move_number}${move.color === 'black' ? '…' : '.'} ${esc(move.san)}</h2>
        <p>This move has no saved engine review. Re-analyse the game to check it again.</p>
        <button type="button" class="btn btn-primary btn-wide" data-coach-action="analyze">Re-analyse game</button>
      </div>`;
      return;
    }

    const flagged = state.detail.analyses.find((x) => FLAGGED.has(x.classification));
    panel.innerHTML = `<div class="coach-empty">
      <div class="empty-icon">♜</div>
      <p class="eyebrow small">Game review complete</p>
      <h2>Pick a move to review.</h2>
      <p>The whole game is analysed. Choose any move from the list, yours or your opponent's. Flagged moves open on the position after the move so you can see the reply first.</p>
      ${flagged ? `<button type="button" class="btn btn-primary btn-wide" data-coach-action="goto-ply" data-ply="${flagged.ply}">Jump to first ${esc(flagged.classification.toLowerCase())} · ${esc(flagged.san)}</button>` : state.detail.analyses.length ? `<button type="button" class="btn btn-primary btn-wide" data-coach-action="goto-ply" data-ply="${state.detail.analyses[0].ply}">Start with your first move</button>` : ''}
    </div>`;
  }

  // ---------------------------------------------------------------------------
  // Sandbox
  // ---------------------------------------------------------------------------
  async function enterSandbox() {
    const a = getAnalysisByPly(state.currentPly);
    if (!a) return;
    state.sandbox = {
      active: true, analysisPly: a.ply, fenBefore: a.fen_before, legalMoves: null, loadingLegal: true,
      selected: null, pending: false, pendingLabel: '', engineLabel: '', result: null, error: null
    };
    state.boardView = 'before';
    renderAll();
    try {
      const legal = await api(`/api/legal?fen=${encodeURIComponent(a.fen_before)}`);
      const sb = state.sandbox;
      if (sb && sb.active && sb.analysisPly === a.ply) {
        sb.legalMoves = legal.moves || [];
        sb.loadingLegal = false;
        renderAll();
      }
    } catch (err) {
      const sb = state.sandbox;
      if (sb && sb.active && sb.analysisPly === a.ply) {
        sb.loadingLegal = false;
        sb.error = err.message;
        renderAll();
      }
    }
  }
  function exitSandbox() {
    if (!state.sandbox) return;
    state.sandbox = null;
    applyDefaultViewForPly(state.currentPly);
    renderAll();
  }
  function resetSandbox() {
    if (!state.sandbox) return;
    state.sandbox.selected = null;
    state.sandbox.pending = false;
    state.sandbox.pendingLabel = '';
    state.sandbox.result = null;
    state.sandbox.error = null;
    state.sandbox.engineLabel = '';
    renderAll();
  }
  async function submitSandboxMove(uci, san) {
    const sb = state.sandbox;
    if (!sb || !sb.active || sb.pending) return;
    const gameId = state.detail.game.id;
    sb.pending = true;
    sb.pendingLabel = san || 'your move';
    sb.engineLabel = state.engine && state.engine.available ? (state.engine.version || 'Stockfish') : 'the engine';
    sb.selected = null;
    sb.error = null;
    sb.result = null;
    renderAll();
    try {
      const result = await api('/api/sandbox', {
        method: 'POST',
        body: JSON.stringify({ game_id: gameId, ply: sb.analysisPly, move_uci: uci })
      });
      const current = state.sandbox;
      if (current && current.active && current.analysisPly === sb.analysisPly && state.detail.game.id === gameId) {
        current.result = result;
        current.pending = false;
        current.pendingLabel = '';
        renderAll();
      }
    } catch (err) {
      const current = state.sandbox;
      if (current && current.active && current.analysisPly === sb.analysisPly) {
        current.pending = false;
        current.error = err.message;
        renderAll();
      }
    }
  }
  function handleBoardSquareClick(square) {
    const sb = state.sandbox;
    if (!sb || !sb.active || !sb.legalMoves || sb.pending || sb.result || sb.error) return;
    const fromMoves = sb.legalMoves.filter((m) => m.from === square);
    if (!sb.selected) {
      if (fromMoves.length) { sb.selected = square; renderBoard(); const hint = $('#board-hint'); if (hint) hint.textContent = 'Now click a highlighted square to try this move.'; }
      return;
    }
    if (sb.selected === square) {
      sb.selected = null;
      renderBoard();
      return;
    }
    const chosenMoves = sb.legalMoves.filter((m) => m.from === sb.selected && m.to === square);
    if (chosenMoves.length) {
      const chosen = chosenMoves.find((m) => m.promotion === 5) || chosenMoves.find((m) => m.promotion === 0) || chosenMoves[0];
      submitSandboxMove(chosen.uci, chosen.san);
      return;
    }
    if (fromMoves.length) { sb.selected = square; renderBoard(); const hint = $('#board-hint'); if (hint) hint.textContent = 'Now click a highlighted square to try this move.'; }
    else { sb.selected = null; renderBoard(); }
  }

  // ---------------------------------------------------------------------------
  // Patterns
  // ---------------------------------------------------------------------------
  function patternsHTML() {
    if (state.patternsLoading && !state.patterns) return '<div class="loading-block"><span class="spinner"></span> Loading your patterns…</div>';
    if (state.patternsError && !state.patterns) return `<div class="patterns-empty"><div class="empty-icon">!</div><h2>Could not load patterns.</h2><p>${esc(state.patternsError)}</p><button type="button" class="btn btn-primary" data-patterns-action="retry">Try again</button></div>`;
    const data = state.patterns;
    if (!data) return '<div class="loading-block"><span class="spinner"></span> Loading your patterns…</div>';
    const top = data.categories && data.categories.length ? data.categories[0] : null;
    let html = `<div class="pattern-stats">
      <div class="stat-card"><span>Games analysed</span><strong>${Number(data.games_analyzed) || 0}</strong><small>finished reviews in your library</small></div>
      <div class="stat-card"><span>Flagged moves</span><strong>${Number(data.flagged_total) || 0}</strong><small>inaccuracies, mistakes and blunders</small></div>
      <div class="stat-card"><span>Most common pattern</span><strong class="${top && top.label.length > 15 ? 'small' : ''}">${top ? esc(top.label) : 'None yet'}</strong><small>${top ? `${top.count} flagged move${top.count === 1 ? '' : 's'} · −${Number(top.avg_loss).toFixed(1)}% average win chance` : 'analyse a game with mistakes to see yours'}</small></div>
    </div>`;
    if (!data.categories || !data.categories.length) {
      html += `<div class="patterns-empty"><div class="empty-icon">♟</div><h2>No patterns yet.</h2><p>${data.games_analyzed > 0 ? 'The games you have analysed so far have no flagged moves. Import a longer or more complicated game to see your recurring weaknesses.' : 'Analyse a game first. Chess Coach will group your inaccuracies, mistakes and blunders by theme here.'}</p><button type="button" class="btn btn-primary" data-patterns-action="go-review">${state.detail ? 'Review a game' : 'Import a game'}</button></div>`;
      return html;
    }
    html += '<div class="patterns-grid">' + data.categories.map((cat) => `<article class="pattern-card">
        <div class="pattern-top"><span class="pattern-icon" aria-hidden="true">${CATEGORY_ICONS[cat.key] || '✦'}</span><div><h3>${esc(cat.label)}</h3><p>${esc(cat.description || '')}</p></div><span class="pattern-count" title="Flagged moves in this pattern">${cat.count}</span></div>
        <div class="pattern-bar"><span style="width:${Math.max(4, Math.min(100, Number(cat.relative) || 0))}%"></span></div>
        <div class="pattern-meta"><span>${cat.count} move${cat.count === 1 ? '' : 's'} across ${cat.games} game${cat.games === 1 ? '' : 's'} · ${Number(cat.share).toFixed(0)}% of flagged moves</span><span>−${Number(cat.avg_loss).toFixed(1)}% average win chance</span></div>
        <div class="pattern-tip"><strong>Focus</strong><p>${esc(cat.tip || '')}</p></div>
      </article>`).join('') + '</div>';
    if (data.recent && data.recent.length) {
      html += `<div class="recent-card"><h3>Biggest slips</h3><p>Click a move to open it in the review board.</p>${data.recent.map((item) => `<button type="button" class="recent-row" data-recent-game="${item.game_id}" data-recent-ply="${item.ply}">
          <span class="recent-move">${esc(item.san)}<small>Move ${item.move_number}</small></span>
          <span class="recent-game">${esc(item.white)} vs ${esc(item.black)}</span>
          <span class="recent-cat">${esc(item.category_label || categoryLabel(item.category))}</span>
          <span class="recent-loss">−${Number(item.loss_win_pct).toFixed(1)}%</span>
          <span class="recent-arrow" aria-hidden="true">→</span>
        </button>`).join('')}</div>`;
    }
    return html;
  }
  function renderPatterns() {
    const el = $('#patterns-content');
    if (el) el.innerHTML = patternsHTML();
  }
  async function loadPatterns(force) {
    if (state.patterns && !force) { renderPatterns(); return; }
    if (state.patternsLoading) return;
    state.patternsLoading = true;
    state.patternsError = null;
    if (!state.patterns) renderPatterns();
    try {
      state.patterns = await api('/api/weaknesses');
    } catch (err) {
      state.patternsError = err.message;
    } finally {
      state.patternsLoading = false;
      renderPatterns();
    }
  }

  // ---------------------------------------------------------------------------
  // Depth and event wiring
  // ---------------------------------------------------------------------------
  function syncDepthSelects() {
    $$('.depth-select').forEach((sel) => { sel.value = String(state.depth); });
  }
  function setDepth(value) {
    const d = Number(value);
    if (!DEPTHS.includes(d)) return;
    state.depth = d;
    saveDepth(d);
    syncDepthSelects();
    renderEngineStatus();
    if (state.detail) {
      if (!state.sandbox || !state.sandbox.pending) renderCoach();
    }
  }

  function bindEvents() {
    $('#import-form').addEventListener('submit', handleImportSubmit);
    $$('.import-tab').forEach((btn) => btn.addEventListener('click', () => setPlatform(btn.dataset.platform)));
    $('#sample-btn').addEventListener('click', loadSample);
    $('#clear-pgn-btn').addEventListener('click', () => { $('#pgn-input').value = ''; hideImportError(); $('#pgn-input').focus(); });
    $('#nav-review').addEventListener('click', () => showView(state.detail ? 'review' : 'import'));
    $('#nav-patterns').addEventListener('click', () => showView('patterns'));
    $('#brand-link').addEventListener('click', (e) => { e.preventDefault(); showView('import'); });
    $('#engine-pill').addEventListener('click', openEngineModal);
    $('#engine-modal-close').addEventListener('click', closeEngineModal);
    $('#engine-modal').addEventListener('click', (e) => { if (e.target === $('#engine-modal')) closeEngineModal(); });
    $('#hero-engine-note').addEventListener('click', (e) => { if (e.target.closest('#hero-setup-btn')) openEngineModal(); });
    $('#import-more-btn').addEventListener('click', () => { showView('import'); setTimeout(() => { const input = $('#pgn-input'); if (input) input.focus(); }, 80); });
    $('#games-list').addEventListener('click', onGamesListClick);
    $('#games-list').addEventListener('keydown', onGamesListKey);
    $('#board').addEventListener('click', (e) => { const sq = e.target.closest('[data-square]'); if (sq) handleBoardSquareClick(sq.dataset.square); });
    $('#moves-list').addEventListener('click', (e) => { const btn = e.target.closest('[data-ply]'); if (btn) goToPly(Number(btn.dataset.ply)); });
    $('#view-toggle').addEventListener('click', (e) => {
      const btn = e.target.closest('[data-view]');
      if (!btn || btn.disabled || !getAnalysisByPly(state.currentPly)) return;
      state.boardView = btn.dataset.view;
      renderAll();
    });
    $('#first-btn').addEventListener('click', () => { if (state.detail && state.detail.move_list.length) goToPly(null); });
    $('#last-btn').addEventListener('click', () => { if (state.detail && state.detail.move_list.length) goToPly(state.detail.move_list[state.detail.move_list.length - 1].ply); });
    $('#prev-btn').addEventListener('click', goPrev);
    $('#next-btn').addEventListener('click', goNext);
    $('#analyze-btn').addEventListener('click', () => startAnalysis());
    $$('.depth-select').forEach((sel) => sel.addEventListener('change', (e) => setDepth(e.target.value)));
    $('#patterns-refresh').addEventListener('click', () => loadPatterns(true));
    $('#patterns-content').addEventListener('click', (e) => {
      const recent = e.target.closest('[data-recent-game]');
      if (recent) { openGame(Number(recent.dataset.recentGame), Number(recent.dataset.recentPly)); return; }
      const actionBtn = e.target.closest('[data-patterns-action]');
      if (!actionBtn) return;
      const action = actionBtn.dataset.patternsAction;
      if (action === 'retry') loadPatterns(true);
      else if (action === 'go-import') { showView('import'); setTimeout(() => { const input = $('#pgn-input'); if (input) input.focus(); }, 80); }
      else if (action === 'go-review') { showView(state.detail ? 'review' : 'import'); if (!state.detail) setTimeout(() => { const input = $('#pgn-input'); if (input) input.focus(); }, 80); }
    });
    $('#coach-panel').addEventListener('click', (e) => {
      const btn = e.target.closest('[data-coach-action]');
      if (!btn) return;
      const action = btn.dataset.coachAction;
      if (action === 'try-move') enterSandbox();
      else if (action === 'exit-sandbox') exitSandbox();
      else if (action === 'sandbox-again') resetSandbox();
      else if (action === 'analyze') startAnalysis();
      else if (action === 'goto-ply') goToPly(Number(btn.dataset.ply));
    });
    document.addEventListener('keydown', (e) => {
      if (e.key === 'Escape' && !$('#engine-modal').classList.contains('hidden')) { closeEngineModal(); return; }
      const tag = (e.target && e.target.tagName) || '';
      if (['INPUT', 'TEXTAREA', 'SELECT'].includes(tag) || (e.target && e.target.isContentEditable)) return;
      if (!$('#engine-modal').classList.contains('hidden')) return;
      if (state.view !== 'review' || !state.detail) return;
      if (e.key === 'ArrowLeft') { e.preventDefault(); goPrev(); }
      else if (e.key === 'ArrowRight') { e.preventDefault(); goNext(); }
    });
  }

  async function init() {
    bindEvents();
    syncDepthSelects();
    renderEngineStatus();
    try {
      state.engine = await api('/api/engine');
    } catch (err) {
      state.engine = { available: false, is_fallback: true, name: 'Engine status unavailable', version: null, install_commands: [], install_hint: 'Could not read engine status.' };
    }
    renderEngineStatus();
    try {
      const data = await api('/api/games');
      state.games = data.games || [];
    } catch (err) {
      state.games = [];
      toast(err.message, 'error');
    }
    renderGames();
    if (state.games.length) {
      state.view = 'review';
      await openGame(state.games[0].id);
    } else {
      state.view = 'import';
      applyVisibility();
    }
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init);
  else init();
})();
