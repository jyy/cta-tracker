"""Zero-dependency responsive web control UI for CTA Bus Tracker LED Matrix.

Served directly by ``cta_tracker.py``'s built-in HTTP server (port 8080 by default)
so brightness, display options, demo presets, and config persistence can be
controlled live from any phone or computer on the local network.
"""

WEB_UI_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="color-scheme" content="dark">
<title>CTA Bus Tracker — LED Matrix Control</title>
<style>
  :root {
    --bg: #0c0f15;
    --surface: #141923;
    --surface-2: #1b2230;
    --border: #263042;
    --text: #edf2f7;
    --muted: #8b99b0;
    --accent: #1eafff;
    --green: #00e64d;
    --amber: #ffb400;
    --orange: #ff8700;
    --red: #ff3b3b;
    --radius: 14px;
    --page-max: 560px;
    --page-px: 14px;
    --gap: 12px;
  }
  * { box-sizing: border-box; }
  html, body {
    margin: 0;
    padding: 0;
    background: var(--bg);
    color: var(--text);
    font-family: -apple-system, BlinkMacSystemFont, "SF Pro Text", "Segoe UI", Roboto, sans-serif;
    -webkit-font-smoothing: antialiased;
  }
  .wrap {
    max-width: var(--page-max);
    margin: 0 auto;
    padding: 14px var(--page-px) 96px;
  }
  .layout {
    display: grid;
    grid-template-columns: minmax(0, 1fr);
    gap: var(--gap);
    align-items: start;
  }
  .board-rail {
    display: flex;
    flex-direction: column;
    gap: var(--gap);
    min-width: 0;
  }
  .controls-grid {
    display: grid;
    grid-template-columns: minmax(0, 1fr);
    gap: var(--gap);
    align-items: start;
    min-width: 0;
  }
  .col-stack {
    display: flex;
    flex-direction: column;
    gap: var(--gap);
    min-width: 0;
  }
  .top-bar {
    position: sticky;
    top: 0;
    z-index: 20;
    background: rgba(15, 20, 29, 0.94);
    backdrop-filter: blur(10px);
    -webkit-backdrop-filter: blur(10px);
    border-bottom: 1px solid var(--border);
    padding: calc(10px + env(safe-area-inset-top)) var(--page-px) 10px;
  }
  .top-inner {
    max-width: var(--page-max);
    margin: 0 auto;
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
  }
  .title-block h1 {
    font-size: 1.15rem;
    margin: 0;
    letter-spacing: -0.01em;
    display: flex;
    align-items: center;
    gap: 8px;
  }
  .lt-badge {
    display: inline-grid;
    grid-template-columns: 7px 7px;
    grid-template-rows: 7px 7px;
    gap: 1px;
    flex-shrink: 0;
  }
  .lt-badge span:nth-child(1), .lt-badge span:nth-child(4) { background: #009b41; border-radius: 1px; }
  .lt-badge span:nth-child(2), .lt-badge span:nth-child(3) { background: #ebb40f; border-radius: 1px; }
  .subtitle {
    font-size: 0.78rem;
    color: var(--muted);
    margin-top: 2px;
  }
  .status-pill {
    font-size: 0.74rem;
    font-weight: 600;
    padding: 5px 10px;
    border-radius: 999px;
    background: var(--surface-2);
    border: 1px solid var(--border);
    white-space: nowrap;
  }
  .status-pill.live { color: var(--green); border-color: rgba(0, 230, 77, 0.35); }
  .status-pill.demo { color: var(--amber); border-color: rgba(255, 180, 0, 0.35); }
  .status-pill.sleep { color: var(--muted); }

  .card {
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: var(--radius);
    padding: 14px;
    min-width: 0;
  }
  .card-title {
    font-size: 0.75rem;
    font-weight: 700;
    text-transform: uppercase;
    letter-spacing: 0.06em;
    color: var(--muted);
    margin: 0 0 12px;
    display: flex;
    align-items: center;
    justify-content: space-between;
  }
  details.card > summary.card-toggle {
    list-style: none;
    cursor: pointer;
    user-select: none;
    margin: 0;
    gap: 10px;
  }
  details.card > summary.card-toggle::-webkit-details-marker {
    display: none;
  }
  details.card > summary.card-toggle:hover {
    color: var(--text);
  }
  .toggle-right {
    display: inline-flex;
    align-items: center;
    gap: 8px;
  }
  .summary-tag {
    font-size: 0.7rem;
    font-weight: 600;
    text-transform: none;
    letter-spacing: 0;
    padding: 2px 8px;
    border-radius: 999px;
    background: var(--surface-2);
    border: 1px solid var(--border);
    color: var(--muted);
  }
  .summary-tag.live { color: var(--green); border-color: rgba(0, 230, 77, 0.35); }
  .summary-tag.demo { color: var(--amber); border-color: rgba(255, 180, 0, 0.35); }
  .chevron {
    display: inline-block;
    width: 8px;
    height: 8px;
    border-right: 1.8px solid currentColor;
    border-bottom: 1.8px solid currentColor;
    transform: rotate(45deg) translateY(-2px);
    transition: transform 0.16s ease;
    opacity: 0.75;
    flex-shrink: 0;
  }
  details.card[open] > summary.card-toggle .chevron {
    transform: rotate(-135deg) translateY(-2px);
  }
  .details-body {
    margin-top: 12px;
    padding-top: 12px;
    border-top: 1px solid rgba(38, 48, 66, 0.65);
  }

  .slider-group { margin-bottom: 14px; }
  .slider-group:last-child { margin-bottom: 0; }
  .slider-header {
    display: flex;
    justify-content: space-between;
    align-items: baseline;
    margin-bottom: 6px;
  }
  .slider-label { font-size: 0.92rem; font-weight: 600; }
  .slider-hint { font-size: 0.74rem; color: var(--muted); margin-top: 2px; }
  .slider-val {
    font-variant-numeric: tabular-nums;
    font-weight: 700;
    font-size: 0.95rem;
    color: var(--accent);
    min-width: 42px;
    text-align: right;
  }
  input[type="range"] {
    width: 100%;
    height: 30px;
    accent-color: var(--accent);
    cursor: pointer;
    margin: 0;
  }
  .quick-row {
    display: grid;
    grid-template-columns: repeat(4, 1fr);
    gap: 6px;
    margin-top: 6px;
  }
  .chip {
    background: var(--surface-2);
    color: var(--text);
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 7px 6px;
    font-size: 0.8rem;
    font-weight: 600;
    cursor: pointer;
    text-align: center;
    transition: border-color 0.12s, background 0.12s;
  }
  .chip:hover { border-color: var(--accent); }
  .chip.active {
    background: rgba(30, 175, 255, 0.16);
    border-color: var(--accent);
    color: #fff;
  }

  .control-row {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
    padding: 9px 0;
    border-top: 1px solid rgba(38, 48, 66, 0.65);
  }
  .control-row:first-of-type { border-top: none; padding-top: 0; }
  .control-row:last-of-type { padding-bottom: 0; }
  .control-label { font-size: 0.9rem; font-weight: 500; }
  .control-sub { font-size: 0.73rem; color: var(--muted); margin-top: 2px; }

  .seg {
    display: inline-flex;
    background: var(--bg);
    border: 1px solid var(--border);
    border-radius: 9px;
    padding: 2px;
    gap: 2px;
    flex-shrink: 0;
  }
  .seg button {
    background: transparent;
    color: var(--muted);
    border: none;
    border-radius: 7px;
    padding: 7px 11px;
    font-size: 0.8rem;
    font-weight: 600;
    cursor: pointer;
    min-height: 34px;
  }
  .seg button.active {
    background: var(--accent);
    color: #06131f;
  }
  .seg button:disabled {
    opacity: 0.35;
    cursor: not-allowed;
  }

  .btn-grid {
    display: grid;
    grid-template-columns: repeat(2, 1fr);
    gap: 8px;
  }
  .btn-grid-3 {
    display: grid;
    grid-template-columns: repeat(3, 1fr);
    gap: 8px;
    margin-top: 8px;
  }
  .btn {
    background: var(--surface-2);
    color: var(--text);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 10px 10px;
    font-size: 0.84rem;
    font-weight: 600;
    cursor: pointer;
    min-height: 42px;
    display: flex;
    align-items: center;
    justify-content: center;
    gap: 6px;
    text-align: center;
  }
  .btn:hover { border-color: #465878; }
  .btn.active {
    background: rgba(30, 175, 255, 0.18);
    border-color: var(--accent);
    color: #fff;
  }
  .btn.live-btn.active {
    background: rgba(0, 230, 77, 0.16);
    border-color: var(--green);
    color: #caffdb;
  }
  .btn.warn { border-color: rgba(255, 135, 0, 0.4); }
  .btn.danger { border-color: rgba(255, 59, 59, 0.4); }
  .btn.primary {
    background: var(--accent);
    color: #05131f;
    border-color: var(--accent);
  }
  .btn.primary:disabled { opacity: 0.45; cursor: default; }

  .bus-list {
    display: flex;
    flex-direction: column;
    gap: 6px;
  }
  .bus-item {
    display: flex;
    align-items: center;
    justify-content: space-between;
    background: var(--surface-2);
    border-radius: 9px;
    padding: 8px 11px;
    font-size: 0.88rem;
    font-variant-numeric: tabular-nums;
  }
  .bus-left { display: flex; align-items: center; gap: 9px; font-weight: 600; }
  .dot {
    width: 9px;
    height: 9px;
    border-radius: 50%;
    flex-shrink: 0;
  }
  .bus-cd { font-weight: 700; }
  .empty-note { color: var(--muted); font-size: 0.84rem; text-align: center; padding: 6px 0; }
  .log-box {
    background: #090c11;
    border: 1px solid var(--border);
    border-radius: 9px;
    padding: 8px 10px;
    max-height: 190px;
    overflow-y: auto;
    font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
    font-size: 0.72rem;
    line-height: 1.45;
  }
  .log-line { word-break: break-word; padding: 1px 0; }
  .log-ts { color: var(--muted); margin-right: 6px; }
  .log-INFO { color: #b8c7dc; }
  .log-WARN { color: var(--amber); }
  .log-ERR { color: var(--red); font-weight: 600; }
  .mini-btn {
    background: var(--surface-2);
    color: var(--muted);
    border: 1px solid var(--border);
    border-radius: 6px;
    padding: 3px 8px;
    font-size: 0.7rem;
    font-weight: 600;
    cursor: pointer;
  }
  .mini-btn:hover { color: var(--text); border-color: var(--accent); }

  .save-bar {
    position: fixed;
    left: 0;
    right: 0;
    bottom: 0;
    z-index: 20;
    background: rgba(15, 20, 29, 0.94);
    backdrop-filter: blur(10px);
    -webkit-backdrop-filter: blur(10px);
    border-top: 1px solid var(--border);
    padding: 10px var(--page-px) calc(10px + env(safe-area-inset-bottom));
  }
  .save-inner {
    max-width: var(--page-max);
    margin: 0 auto;
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
  }
  .save-meta {
    min-width: 0;
    flex: 1;
  }
  .save-status {
    font-size: 0.8rem;
    font-weight: 600;
  }
  .save-status.dirty { color: var(--amber); }
  .save-status.clean { color: var(--green); }
  .save-path {
    font-size: 0.69rem;
    color: var(--muted);
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }
  .save-actions {
    display: flex;
    gap: 6px;
    flex-shrink: 0;
  }
  .save-actions .btn {
    min-height: 38px;
    padding: 8px 13px;
    font-size: 0.82rem;
  }
  .matrix-wrap {
    display: flex;
    justify-content: center;
    margin-bottom: 12px;
  }
  .matrix-bezel {
    background: #07080b;
    border: 2px solid #232a38;
    border-radius: 10px;
    padding: 8px;
    box-shadow: inset 0 0 14px rgba(0, 0, 0, 0.85), 0 4px 16px rgba(0, 0, 0, 0.45);
    line-height: 0;
  }
  #ledCanvas {
    width: 256px;
    height: 256px;
    max-width: min(256px, calc(100vw - 80px));
    max-height: min(256px, calc(100vw - 80px));
    display: block;
    border-radius: 4px;
  }
  .color-grid {
    display: grid;
    grid-template-columns: repeat(2, 1fr);
    gap: 8px;
    margin-top: 10px;
  }
  .color-item {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    background: var(--surface-2);
    border: 1px solid var(--border);
    border-radius: 9px;
    padding: 7px 9px;
  }
  .color-item.full {
    grid-column: 1 / -1;
  }
  .zone-card {
    grid-column: 1 / -1;
    background: var(--surface-2);
    border: 1px solid var(--border);
    border-radius: 9px;
    padding: 8px 10px;
    display: flex;
    flex-direction: column;
    gap: 7px;
  }
  .zone-head {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    cursor: pointer;
  }
  .zone-eff-rows {
    display: flex;
    flex-direction: column;
    gap: 5px;
    padding-top: 6px;
    border-top: 1px solid rgba(255, 255, 255, 0.06);
  }
  .zone-eff-row {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
  }
  .zone-eff-lbl {
    font-size: 0.72rem;
    font-weight: 600;
    color: var(--muted);
    min-width: 38px;
  }
  .seg.compact {
    flex-wrap: wrap;
    justify-content: flex-end;
  }
  .seg.compact button {
    padding: 4px 7px;
    font-size: 0.7rem;
  }
  .card-actions {
    display: flex;
    gap: 6px;
    align-items: center;
  }
  .color-meta {
    min-width: 0;
  }
  .color-name {
    font-size: 0.78rem;
    font-weight: 600;
    line-height: 1.2;
  }
  .color-hex {
    font-size: 0.68rem;
    color: var(--muted);
    font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
    text-transform: uppercase;
  }
  input[type="color"] {
    width: 34px;
    height: 28px;
    padding: 0;
    border: 1px solid var(--border);
    border-radius: 6px;
    background: transparent;
    cursor: pointer;
    flex-shrink: 0;
  }
  input[type="color"]::-webkit-color-swatch-wrapper { padding: 2px; }
  input[type="color"]::-webkit-color-swatch { border: none; border-radius: 4px; }
  .zone-bar {
    display: flex;
    height: 24px;
    border-radius: 8px;
    overflow: hidden;
    border: 1px solid var(--border);
    margin-bottom: 12px;
    font-size: 0.7rem;
    font-weight: 700;
    font-variant-numeric: tabular-nums;
  }
  .zone-seg {
    display: flex;
    align-items: center;
    justify-content: center;
    white-space: nowrap;
    overflow: hidden;
    padding: 0 4px;
    transition: flex-grow 0.15s ease;
  }
  .zone-seg:not(:last-child) { border-right: 1px solid rgba(255,255,255,0.12); }
  .zone-wait { background: rgba(220, 230, 255, 0.14); color: #dce6ff; }
  .zone-leave { background: rgba(0, 230, 77, 0.24); color: #7dffab; }
  .zone-hurry { background: rgba(255, 135, 0, 0.28); color: #ffb966; }
  .zone-now { background: rgba(255, 59, 59, 0.28); color: #ff8a8a; }
  .stepper {
    display: inline-flex;
    align-items: center;
    background: var(--bg);
    border: 1px solid var(--border);
    border-radius: 9px;
    padding: 2px;
    gap: 2px;
    flex-shrink: 0;
  }
  .stepper button {
    width: 34px;
    height: 32px;
    border: none;
    border-radius: 7px;
    background: var(--surface-2);
    color: var(--text);
    font-size: 1rem;
    font-weight: 700;
    cursor: pointer;
    line-height: 1;
  }
  .stepper button:hover:not(:disabled) { background: rgba(30, 175, 255, 0.25); }
  .stepper button:disabled { opacity: 0.28; cursor: not-allowed; }
  .stepper-val {
    min-width: 58px;
    text-align: center;
    font-size: 0.82rem;
    font-weight: 700;
    font-variant-numeric: tabular-nums;
  }
  .zone-pill {
    display: inline-block;
    padding: 4px 10px;
    border-radius: 7px;
    font-size: 0.82rem;
    font-weight: 700;
    font-variant-numeric: tabular-nums;
    background: var(--surface-2);
    border: 1px solid var(--border);
    color: #dce6ff;
  }

  @media (min-width: 780px) {
    :root {
      --page-max: 1020px;
      --page-px: 20px;
      --gap: 14px;
    }
    .wrap {
      padding-top: 16px;
    }
    .layout {
      grid-template-columns: minmax(310px, 336px) minmax(0, 1fr);
    }
    #ledCanvas {
      max-width: 256px;
      max-height: 256px;
    }
  }

  @media (min-width: 780px) and (min-height: 800px) {
    .board-rail {
      position: sticky;
      top: 76px;
      max-height: calc(100vh - 156px);
      max-height: calc(100dvh - 156px);
      overflow-y: auto;
    }
  }

  @media (min-width: 1160px) {
    :root {
      --page-max: 1480px;
      --page-px: 24px;
      --gap: 16px;
    }
    .layout {
      grid-template-columns: minmax(316px, 344px) minmax(0, 1fr);
    }
    .controls-grid {
      grid-template-columns: repeat(2, minmax(0, 1fr));
    }
    .card-modes {
      grid-column: 1 / -1;
    }
    .card-modes .btn-grid {
      grid-template-columns: repeat(4, 1fr);
    }
  }
</style>
</head>
<body>
<header class="top-bar">
  <div class="top-inner">
    <div class="title-block">
      <h1>
        <span class="lt-badge" aria-hidden="true"><span></span><span></span><span></span><span></span></span>
        CTA Matrix Control
      </h1>
      <div class="subtitle" id="headerSub">Route 49 • Berteau → Lane Tech</div>
    </div>
    <span class="status-pill" id="statusPill">Connecting…</span>
  </div>
</header>

<div class="wrap">
  <div class="layout">
    <aside class="board-rail">
      <section class="card">
        <div class="card-title">
          <span>Current Board</span>
          <span style="display:flex;align-items:center;gap:8px;">
            <span id="providerTag" style="color:var(--muted);">—</span>
            <span id="clockTag" style="color:var(--amber);font-variant-numeric:tabular-nums;">--:--</span>
          </span>
        </div>
        <div class="matrix-wrap">
          <div class="matrix-bezel">
            <canvas id="ledCanvas" width="256" height="256" aria-label="Live 32x32 LED matrix preview"></canvas>
          </div>
        </div>
        <div class="bus-list" id="busList">
          <div class="empty-note">Loading board state…</div>
        </div>
      </section>

      <section class="card card-logs">
        <div class="card-title">
          <span>Recent Logs</span>
          <button type="button" class="mini-btn" id="btnClearLogs">Clear</button>
        </div>
        <div class="log-box" id="logBox">
          <div class="empty-note">No log entries yet</div>
        </div>
      </section>
    </aside>

    <main class="controls-grid">
      <div class="col-stack">
        <section class="card">
    <div class="card-title">
      <span>Brightness &amp; Bloom Control</span>
    </div>

    <div class="slider-group">
      <div class="slider-header">
        <div>
          <div class="slider-label">Panel Brightness</div>
          <div class="slider-hint">Total hardware LED PWM brightness — bus dots always stay at 100% of total</div>
        </div>
        <div class="slider-val" id="brightVal">45%</div>
      </div>
      <input id="brightSlider" type="range" min="5" max="100" step="1" value="45">
      <div class="quick-row" id="brightChips">
        <button type="button" class="chip" data-bright="20">20%</button>
        <button type="button" class="chip" data-bright="35">35%</button>
        <button type="button" class="chip" data-bright="50">50%</button>
        <button type="button" class="chip" data-bright="75">75%</button>
      </div>
    </div>

    <div class="slider-group">
      <div class="slider-header">
        <div>
          <div class="slider-label">ETA &amp; Minutes Brightness</div>
          <div class="slider-hint">Relative to panel brightness — dims 3×5 clock, ETA &amp; minutes to tame bloom</div>
        </div>
        <div class="slider-val" id="textBrightVal">75%</div>
      </div>
      <input id="textBrightSlider" type="range" min="30" max="100" step="1" value="75">
      <div class="quick-row" id="textChips">
        <button type="button" class="chip" data-text="45">45%</button>
        <button type="button" class="chip" data-text="65">65%</button>
        <button type="button" class="chip" data-text="80">80%</button>
        <button type="button" class="chip" data-text="100">100%</button>
      </div>
    </div>

    <div class="slider-group">
      <div class="slider-header">
        <div>
          <div class="slider-label">Lead Line Brightness</div>
          <div class="slider-hint">Relative to panel brightness — dims lead lines while keeping bus dots bright</div>
        </div>
        <div class="slider-val" id="leaderBrightVal">35%</div>
      </div>
      <input id="leaderBrightSlider" type="range" min="10" max="100" step="1" value="35">
      <div class="quick-row" id="leaderChips">
        <button type="button" class="chip" data-leader="20">20%</button>
        <button type="button" class="chip" data-leader="35">35%</button>
        <button type="button" class="chip" data-leader="50">50%</button>
        <button type="button" class="chip" data-leader="75">75%</button>
      </div>
    </div>

    <div class="slider-group">
      <div class="slider-header">
        <div>
          <div class="slider-label">Corridor Line Brightness</div>
          <div class="slider-hint">Relative to panel brightness — dims Western Ave road line (0% = off)</div>
        </div>
        <div class="slider-val" id="corridorBrightVal">25%</div>
      </div>
      <input id="corridorBrightSlider" type="range" min="0" max="100" step="1" value="25">
      <div class="quick-row" id="corridorChips">
        <button type="button" class="chip" data-corridor="0">0%</button>
        <button type="button" class="chip" data-corridor="15">15%</button>
        <button type="button" class="chip" data-corridor="25">25%</button>
        <button type="button" class="chip" data-corridor="50">50%</button>
      </div>
    </div>

    <div class="slider-group">
      <div class="slider-header">
        <div>
          <div class="slider-label">ESP32 AMOLED Mirror Brightness</div>
          <div class="slider-hint">Independent brightness sent to /api/stream.bin &amp; /api/frame.bin</div>
        </div>
        <div class="slider-val" id="amoledBrightVal">65%</div>
      </div>
      <input id="amoledBrightSlider" type="range" min="5" max="100" step="1" value="65">
      <div class="quick-row" id="amoledChips">
        <button type="button" class="chip" data-amoled="25">25%</button>
        <button type="button" class="chip" data-amoled="50">50%</button>
        <button type="button" class="chip" data-amoled="75">75%</button>
        <button type="button" class="chip" data-amoled="100">100%</button>
      </div>
    </div>
  </section>

  <section class="card">
    <div class="card-title"><span>Display &amp; Feed</span></div>

    <div class="control-row">
      <div>
        <div class="control-label">Layout View</div>
        <div class="control-sub">Western Ave map vs. Classic runner</div>
      </div>
      <div class="seg" role="group" aria-label="Display view">
        <button type="button" id="viewCorridor" data-view="corridor">Corridor</button>
        <button type="button" id="viewClassic" data-view="classic">Classic</button>
      </div>
    </div>

    <div class="control-row">
      <div>
        <div class="control-label">Past-Berteau ETA</div>
        <div class="control-sub">Show Lane Tech ETA after passing Berteau</div>
      </div>
      <div class="seg" role="group" aria-label="Past-Berteau ETA">
        <button type="button" id="pastShow" data-past="true">Show</button>
        <button type="button" id="pastHide" data-past="false">Dot Only</button>
      </div>
    </div>

    <div class="control-row">
      <div>
        <div class="control-label">Bus Position Mode</div>
        <div class="control-sub">Scale corridor dots by live GPS (Lawrence → Addison) or ETA</div>
      </div>
      <div class="seg" role="group" aria-label="Bus position mode">
        <button type="button" id="posEta" data-gps="false">ETA</button>
        <button type="button" id="posGps" data-gps="true">GPS</button>
      </div>
    </div>

    <div class="control-row">
      <div>
        <div class="control-label">CTA API Provider</div>
        <div class="control-sub">Hot-swap live transit feed</div>
      </div>
      <div class="seg" role="group" aria-label="API Provider">
        <button type="button" id="provGtfs" data-prov="gtfs">GTFS-RT</button>
        <button type="button" id="provBustime" data-prov="bustime">BusTime</button>
      </div>
    </div>

    <div class="control-row">
      <div>
        <div class="control-label">Matrix Power</div>
        <div class="control-sub" id="wakeupSub">Triggers /wakeup (10m live display)</div>
      </div>
      <div class="seg" role="group" aria-label="Matrix power">
        <button type="button" id="btnWake">Wakeup (10m)</button>
        <button type="button" id="btnSleep">Sleep</button>
      </div>
    </div>
  </section>
      </div>

      <div class="col-stack">
  <section class="card">
    <div class="card-title">
      <span>Minute Thresholds</span>
      <button type="button" class="mini-btn" id="btnResetThr">Reset</button>
    </div>

    <div class="zone-bar" aria-label="Minute urgency zones">
      <div class="zone-seg zone-wait" id="barWait">≥8m</div>
      <div class="zone-seg zone-leave" id="barLeave">4–7m</div>
      <div class="zone-seg zone-hurry" id="barHurry">2–3m</div>
      <div class="zone-seg zone-now" id="barNow">≤1m</div>
    </div>

    <div class="control-row">
      <div>
        <div class="control-label" id="thr_lbl_wait" style="color:#e1ebff;">Wait</div>
        <div class="control-sub">Heads-up, stay inside (auto above Leave)</div>
      </div>
      <span class="zone-pill" id="thr_wait_val">≥ 8m</span>
    </div>

    <div class="control-row">
      <div>
        <div class="control-label" id="thr_lbl_leave" style="color:#00ff32;">Leave</div>
        <div class="control-sub">Ideal walk-out-the-door window</div>
      </div>
      <div class="stepper">
        <button type="button" id="thr_leave_dec" data-thr="leave_max" data-delta="-1" aria-label="Decrease Leave max">−</button>
        <span class="stepper-val" id="thr_leave_val">4–7m</span>
        <button type="button" id="thr_leave_inc" data-thr="leave_max" data-delta="1" aria-label="Increase Leave max">+</button>
      </div>
    </div>

    <div class="control-row">
      <div>
        <div class="control-label" id="thr_lbl_hurry" style="color:#ff8700;">Hurry</div>
        <div class="control-sub">Tight walk / jog to stop</div>
      </div>
      <div class="stepper">
        <button type="button" id="thr_hurry_dec" data-thr="hurry_max" data-delta="-1" aria-label="Decrease Hurry max">−</button>
        <span class="stepper-val" id="thr_hurry_val">2–3m</span>
        <button type="button" id="thr_hurry_inc" data-thr="hurry_max" data-delta="1" aria-label="Increase Hurry max">+</button>
      </div>
    </div>

    <div class="control-row">
      <div>
        <div class="control-label" id="thr_lbl_now" style="color:#ff2323;">Now</div>
        <div class="control-sub">Too late / arriving at Berteau</div>
      </div>
      <div class="stepper">
        <button type="button" id="thr_now_dec" data-thr="now_max" data-delta="-1" aria-label="Decrease Now max">−</button>
        <span class="stepper-val" id="thr_now_val">≤ 1m</span>
        <button type="button" id="thr_now_inc" data-thr="now_max" data-delta="1" aria-label="Increase Now max">+</button>
      </div>
    </div>
  </section>

  <section class="card">
    <div class="card-title">
      <span>Colors &amp; Effects</span>
      <div class="card-actions">
        <button type="button" class="mini-btn" id="btnResetEffects">All Solid</button>
        <button type="button" class="mini-btn" id="btnResetColors">Reset Colors</button>
      </div>
    </div>

    <div class="color-grid">
      <label class="color-item">
        <span class="color-meta"><div class="color-name">Clock</div><div class="color-hex" id="hex_clock">#ffb400</div></span>
        <input type="color" id="col_clock" data-color="clock" value="#ffb400">
      </label>
      <label class="color-item">
        <span class="color-meta"><div class="color-name">Berteau Stop</div><div class="color-hex" id="hex_berteau">#1eafff</div></span>
        <input type="color" id="col_berteau" data-color="berteau" value="#1eafff">
      </label>

      <div class="zone-card">
        <label class="zone-head">
          <span class="color-meta"><div class="color-name" id="lbl_leader_wait">Wait (≥8m)</div><div class="color-hex" id="hex_leader_wait">#e1ebff</div></span>
          <input type="color" id="col_leader_wait" data-color="leader_wait" value="#e1ebff">
        </label>
        <div class="zone-eff-rows">
          <div class="zone-eff-row">
            <span class="zone-eff-lbl">Dot</span>
            <div class="seg compact" role="group" aria-label="Wait dot effect">
              <button type="button" data-eff-kind="dot_effects" data-eff-zone="wait" data-eff-val="solid">Solid</button>
              <button type="button" data-eff-kind="dot_effects" data-eff-zone="wait" data-eff-val="pulse">Pulse</button>
              <button type="button" data-eff-kind="dot_effects" data-eff-zone="wait" data-eff-val="flash">Flash</button>
            </div>
          </div>
          <div class="zone-eff-row">
            <span class="zone-eff-lbl">Lead</span>
            <div class="seg compact" role="group" aria-label="Wait lead effect">
              <button type="button" data-eff-kind="leader_effects" data-eff-zone="wait" data-eff-val="solid">Solid</button>
              <button type="button" data-eff-kind="leader_effects" data-eff-zone="wait" data-eff-val="pulse">Pulse</button>
              <button type="button" data-eff-kind="leader_effects" data-eff-zone="wait" data-eff-val="flash">Flash</button>
              <button type="button" data-eff-kind="leader_effects" data-eff-zone="wait" data-eff-val="chase_right" aria-label="Chase right">Chase →</button>
              <button type="button" data-eff-kind="leader_effects" data-eff-zone="wait" data-eff-val="chase_left" aria-label="Chase left">← Chase</button>
            </div>
          </div>
        </div>
      </div>

      <div class="zone-card">
        <label class="zone-head">
          <span class="color-meta"><div class="color-name" id="lbl_leader_leave">Leave (4–7m)</div><div class="color-hex" id="hex_leader_leave">#00ff32</div></span>
          <input type="color" id="col_leader_leave" data-color="leader_leave" value="#00ff32">
        </label>
        <div class="zone-eff-rows">
          <div class="zone-eff-row">
            <span class="zone-eff-lbl">Dot</span>
            <div class="seg compact" role="group" aria-label="Leave dot effect">
              <button type="button" data-eff-kind="dot_effects" data-eff-zone="leave" data-eff-val="solid">Solid</button>
              <button type="button" data-eff-kind="dot_effects" data-eff-zone="leave" data-eff-val="pulse">Pulse</button>
              <button type="button" data-eff-kind="dot_effects" data-eff-zone="leave" data-eff-val="flash">Flash</button>
            </div>
          </div>
          <div class="zone-eff-row">
            <span class="zone-eff-lbl">Lead</span>
            <div class="seg compact" role="group" aria-label="Leave lead effect">
              <button type="button" data-eff-kind="leader_effects" data-eff-zone="leave" data-eff-val="solid">Solid</button>
              <button type="button" data-eff-kind="leader_effects" data-eff-zone="leave" data-eff-val="pulse">Pulse</button>
              <button type="button" data-eff-kind="leader_effects" data-eff-zone="leave" data-eff-val="flash">Flash</button>
              <button type="button" data-eff-kind="leader_effects" data-eff-zone="leave" data-eff-val="chase_right" aria-label="Chase right">Chase →</button>
              <button type="button" data-eff-kind="leader_effects" data-eff-zone="leave" data-eff-val="chase_left" aria-label="Chase left">← Chase</button>
            </div>
          </div>
        </div>
      </div>

      <div class="zone-card">
        <label class="zone-head">
          <span class="color-meta"><div class="color-name" id="lbl_leader_hurry">Hurry (2–3m)</div><div class="color-hex" id="hex_leader_hurry">#ff8700</div></span>
          <input type="color" id="col_leader_hurry" data-color="leader_hurry" value="#ff8700">
        </label>
        <div class="zone-eff-rows">
          <div class="zone-eff-row">
            <span class="zone-eff-lbl">Dot</span>
            <div class="seg compact" role="group" aria-label="Hurry dot effect">
              <button type="button" data-eff-kind="dot_effects" data-eff-zone="hurry" data-eff-val="solid">Solid</button>
              <button type="button" data-eff-kind="dot_effects" data-eff-zone="hurry" data-eff-val="pulse">Pulse</button>
              <button type="button" data-eff-kind="dot_effects" data-eff-zone="hurry" data-eff-val="flash">Flash</button>
            </div>
          </div>
          <div class="zone-eff-row">
            <span class="zone-eff-lbl">Lead</span>
            <div class="seg compact" role="group" aria-label="Hurry lead effect">
              <button type="button" data-eff-kind="leader_effects" data-eff-zone="hurry" data-eff-val="solid">Solid</button>
              <button type="button" data-eff-kind="leader_effects" data-eff-zone="hurry" data-eff-val="pulse">Pulse</button>
              <button type="button" data-eff-kind="leader_effects" data-eff-zone="hurry" data-eff-val="flash">Flash</button>
              <button type="button" data-eff-kind="leader_effects" data-eff-zone="hurry" data-eff-val="chase_right" aria-label="Chase right">Chase →</button>
              <button type="button" data-eff-kind="leader_effects" data-eff-zone="hurry" data-eff-val="chase_left" aria-label="Chase left">← Chase</button>
            </div>
          </div>
        </div>
      </div>

      <div class="zone-card">
        <label class="zone-head">
          <span class="color-meta"><div class="color-name" id="lbl_leader_now">Now (≤1m)</div><div class="color-hex" id="hex_leader_now">#ff2323</div></span>
          <input type="color" id="col_leader_now" data-color="leader_now" value="#ff2323">
        </label>
        <div class="zone-eff-rows">
          <div class="zone-eff-row">
            <span class="zone-eff-lbl">Dot</span>
            <div class="seg compact" role="group" aria-label="Now dot effect">
              <button type="button" data-eff-kind="dot_effects" data-eff-zone="now" data-eff-val="solid">Solid</button>
              <button type="button" data-eff-kind="dot_effects" data-eff-zone="now" data-eff-val="pulse">Pulse</button>
              <button type="button" data-eff-kind="dot_effects" data-eff-zone="now" data-eff-val="flash">Flash</button>
            </div>
          </div>
          <div class="zone-eff-row">
            <span class="zone-eff-lbl">Lead</span>
            <div class="seg compact" role="group" aria-label="Now lead effect">
              <button type="button" data-eff-kind="leader_effects" data-eff-zone="now" data-eff-val="solid">Solid</button>
              <button type="button" data-eff-kind="leader_effects" data-eff-zone="now" data-eff-val="pulse">Pulse</button>
              <button type="button" data-eff-kind="leader_effects" data-eff-zone="now" data-eff-val="flash">Flash</button>
              <button type="button" data-eff-kind="leader_effects" data-eff-zone="now" data-eff-val="chase_right" aria-label="Chase right">Chase →</button>
              <button type="button" data-eff-kind="leader_effects" data-eff-zone="now" data-eff-val="chase_left" aria-label="Chase left">← Chase</button>
            </div>
          </div>
        </div>
      </div>

      <div class="zone-card">
        <label class="zone-head">
          <span class="color-meta"><div class="color-name">Past-Berteau</div><div class="color-hex" id="hex_past_leader">#1eafff</div></span>
          <input type="color" id="col_past_leader" data-color="past_leader" value="#1eafff">
        </label>
        <div class="zone-eff-rows">
          <div class="zone-eff-row">
            <span class="zone-eff-lbl">Dot</span>
            <div class="seg compact" role="group" aria-label="Past-Berteau dot effect">
              <button type="button" data-eff-kind="dot_effects" data-eff-zone="past" data-eff-val="solid">Solid</button>
              <button type="button" data-eff-kind="dot_effects" data-eff-zone="past" data-eff-val="pulse">Pulse</button>
              <button type="button" data-eff-kind="dot_effects" data-eff-zone="past" data-eff-val="flash">Flash</button>
            </div>
          </div>
          <div class="zone-eff-row">
            <span class="zone-eff-lbl">Lead</span>
            <div class="seg compact" role="group" aria-label="Past-Berteau lead effect">
              <button type="button" data-eff-kind="leader_effects" data-eff-zone="past" data-eff-val="solid">Solid</button>
              <button type="button" data-eff-kind="leader_effects" data-eff-zone="past" data-eff-val="pulse">Pulse</button>
              <button type="button" data-eff-kind="leader_effects" data-eff-zone="past" data-eff-val="flash">Flash</button>
              <button type="button" data-eff-kind="leader_effects" data-eff-zone="past" data-eff-val="chase_right" aria-label="Chase right">Chase →</button>
              <button type="button" data-eff-kind="leader_effects" data-eff-zone="past" data-eff-val="chase_left" aria-label="Chase left">← Chase</button>
            </div>
          </div>
        </div>
      </div>
    </div>
  </section>
      </div>

      <details class="card card-modes" id="modesDetails">
        <summary class="card-title card-toggle">
          <span>Live &amp; Demo Modes</span>
          <span class="toggle-right">
            <span class="summary-tag" id="modesSummaryTag">—</span>
            <span class="chevron" aria-hidden="true"></span>
          </span>
        </summary>
        <div class="details-body">
          <div class="btn-grid">
            <button type="button" class="btn live-btn" id="modeLive">Live CTA Data</button>
            <button type="button" class="btn" id="modeAuto">Auto Demo</button>
            <button type="button" class="btn" data-preset="1">Preset 1: 6m + Past</button>
            <button type="button" class="btn" data-preset="2">Preset 2: Bunched</button>
            <button type="button" class="btn" data-preset="3">Preset 3: Hurry 2m</button>
            <button type="button" class="btn" data-preset="4">Preset 4: &lt;1m DUE</button>
            <button type="button" class="btn" data-preset="5">Preset 5: Wait 10m</button>
            <button type="button" class="btn" id="btnCycleDiag">Cycle Diag</button>
          </div>
          <div class="btn-grid-3">
            <button type="button" class="btn" data-diag="NONE">NONE</button>
            <button type="button" class="btn warn" data-diag="LOAD">LOAD</button>
            <button type="button" class="btn danger" data-diag="ERR">ERR</button>
          </div>
        </div>
      </details>
    </main>
  </div>
</div>

<div class="save-bar">
  <div class="save-inner">
    <div class="save-meta">
      <div class="save-status clean" id="saveStatus">Saved</div>
      <div class="save-path" id="configPath">~/.config/cta-tracker/cta-tracker.json</div>
    </div>
    <div class="save-actions">
      <button type="button" class="btn" id="btnRevert" title="Reload saved values from config file">Revert</button>
      <button type="button" class="btn primary" id="btnSave">Save Config</button>
    </div>
  </div>
</div>

<script>
const $ = (id) => document.getElementById(id);
let latestState = null;
let draggingSlider = false;
let sliderTimer = null;

async function postJson(url, payload) {
  const res = await fetch(url, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload || {})
  });
  const data = await res.json();
  if (!res.ok) throw new Error(data.error || "Request failed");
  applyState(data);
  pollFrame();
  return data;
}

function sendBrightnessDebounced() {
  clearTimeout(sliderTimer);
  sliderTimer = setTimeout(async () => {
    try {
      await postJson("/api/settings", {
        brightness: parseInt($("brightSlider").value, 10),
        amoled_brightness: parseInt($("amoledBrightSlider").value, 10),
        text_brightness: parseInt($("textBrightSlider").value, 10),
        leader_brightness: parseInt($("leaderBrightSlider").value, 10),
        corridor_brightness: parseInt($("corridorBrightSlider").value, 10)
      });
    } catch (e) {
      console.error(e);
    }
  }, 55);
}

function isDirty(s) {
  if (!s || !s.saved_config) return true;
  const c = s.saved_config;
  const savedCols = c.colors || {};
  const curCols = s.colors || {};
  const defCols = s.default_colors || {};
  const colorsChanged = Object.keys(curCols).some((k) => {
    const sv = (savedCols[k] || defCols[k] || "").toLowerCase();
    return sv !== (curCols[k] || "").toLowerCase();
  });
  const savedThr = c.thresholds || {};
  const curThr = s.thresholds || {};
  const defThr = s.default_thresholds || { now_max: 1, hurry_max: 3, leave_max: 7 };
  const thrChanged = ["now_max", "hurry_max", "leave_max"].some((k) => {
    const sv = savedThr[k] !== undefined ? savedThr[k] : defThr[k];
    return sv !== curThr[k];
  });
  const effZones = ["wait", "leave", "hurry", "now", "past"];
  const savedDotEff = c.dot_effects || {};
  const curDotEff = s.dot_effects || {};
  const savedLeadEff = c.leader_effects || {};
  const curLeadEff = s.leader_effects || {};
  const effChanged = effZones.some((z) =>
    (savedDotEff[z] || "solid") !== (curDotEff[z] || "solid") ||
    (savedLeadEff[z] || "solid") !== (curLeadEff[z] || "solid")
  );
  return (
    c.brightness !== s.brightness ||
    (c.amoled_brightness !== undefined ? c.amoled_brightness : 65) !== s.amoled_brightness ||
    c.text_brightness !== s.text_brightness ||
    (c.leader_brightness !== undefined ? c.leader_brightness : 35) !== s.leader_brightness ||
    (c.corridor_brightness !== undefined ? c.corridor_brightness : 25) !== s.corridor_brightness ||
    c.display_mode !== s.display_mode ||
    Boolean(c.show_past_eta) !== Boolean(s.show_past_eta) ||
    Boolean(c.use_gps) !== Boolean(s.use_gps) ||
    effChanged ||
    colorsChanged ||
    thrChanged ||
    (c.provider && s.provider && c.provider !== "auto" && c.provider !== s.provider)
  );
}

function fmtRange(lo, hi) {
  return lo === hi ? `${lo}m` : `${lo}–${hi}m`;
}

function hexToRgba(hex, alpha) {
  if (!hex || !/^#[0-9a-fA-F]{6}$/.test(hex)) return `rgba(225, 235, 255, ${alpha})`;
  const r = parseInt(hex.slice(1, 3), 16);
  const g = parseInt(hex.slice(3, 5), 16);
  const b = parseInt(hex.slice(5, 7), 16);
  return `rgba(${r}, ${g}, ${b}, ${alpha})`;
}

function busDotColor(b, colors, thresholds) {
  const c = colors || {};
  if (b.past_origin) return c.past_leader || "#1eafff";
  const t = thresholds || { now_max: 1, hurry_max: 3, leave_max: 7 };
  const mins = b.text === "DUE" ? 0 : b.sort_val;
  if (mins <= t.now_max) return c.leader_now || "#ff2323";
  if (mins <= t.hurry_max) return c.leader_hurry || "#ff8700";
  if (mins <= t.leave_max) return c.leader_leave || "#00ff32";
  return c.leader_wait || "#e1ebff";
}

function applyState(s) {
  latestState = s;

  const route = s.route || "49";
  const stop = s.stop_id || "8189";
  $("headerSub").textContent = `Route ${route} • Stop ${stop} → Lane Tech`;
  $("clockTag").textContent = s.display_clock || "--:--";
  if (s.colors && s.colors.clock) $("clockTag").style.color = s.colors.clock;
  $("providerTag").textContent = (s.provider || "none").toUpperCase();
  $("configPath").textContent = s.config_path || "~/.config/cta-tracker/cta-tracker.json";

  const pill = $("statusPill");
  const modeTag = $("modesSummaryTag");
  if (!s.active_hours) {
    pill.textContent = "Sleeping";
    pill.className = "status-pill sleep";
    if (modeTag) {
      modeTag.textContent = s.demo_mode ? (s.demo_label || "Demo") : "Sleeping";
      modeTag.className = "summary-tag";
    }
  } else if (s.demo_mode) {
    pill.textContent = s.demo_label || "Demo";
    pill.className = "status-pill demo";
    if (modeTag) {
      modeTag.textContent = s.demo_label || "Demo";
      modeTag.className = "summary-tag demo";
    }
  } else {
    pill.textContent = `Live • ${(s.provider || "").toUpperCase()}`;
    pill.className = "status-pill live";
    if (modeTag) {
      modeTag.textContent = "Live";
      modeTag.className = "summary-tag live";
    }
  }

  if (!draggingSlider) {
    $("brightSlider").value = s.brightness;
    if (s.amoled_brightness !== undefined) $("amoledBrightSlider").value = s.amoled_brightness;
    $("textBrightSlider").value = s.text_brightness;
    if (s.leader_brightness !== undefined) $("leaderBrightSlider").value = s.leader_brightness;
    if (s.corridor_brightness !== undefined) $("corridorBrightSlider").value = s.corridor_brightness;
  }
  $("brightVal").textContent = `${$("brightSlider").value}%`;
  $("amoledBrightVal").textContent = `${$("amoledBrightSlider").value}%`;
  $("textBrightVal").textContent = `${$("textBrightSlider").value}%`;
  $("leaderBrightVal").textContent = `${$("leaderBrightSlider").value}%`;
  $("corridorBrightVal").textContent = `${$("corridorBrightSlider").value}%`;

  document.querySelectorAll("#brightChips .chip").forEach((el) => {
    el.classList.toggle("active", parseInt(el.dataset.bright, 10) === s.brightness);
  });
  document.querySelectorAll("#amoledChips .chip").forEach((el) => {
    el.classList.toggle("active", parseInt(el.dataset.amoled, 10) === s.amoled_brightness);
  });
  document.querySelectorAll("#textChips .chip").forEach((el) => {
    el.classList.toggle("active", parseInt(el.dataset.text, 10) === s.text_brightness);
  });
  document.querySelectorAll("#leaderChips .chip").forEach((el) => {
    el.classList.toggle("active", parseInt(el.dataset.leader, 10) === s.leader_brightness);
  });
  document.querySelectorAll("#corridorChips .chip").forEach((el) => {
    el.classList.toggle("active", parseInt(el.dataset.corridor, 10) === s.corridor_brightness);
  });

  $("viewCorridor").classList.toggle("active", s.display_mode === "corridor");
  $("viewClassic").classList.toggle("active", s.display_mode === "classic");
  $("pastShow").classList.toggle("active", Boolean(s.show_past_eta));
  $("pastHide").classList.toggle("active", !s.show_past_eta);
  $("posGps").classList.toggle("active", Boolean(s.use_gps));
  $("posEta").classList.toggle("active", !s.use_gps);

  const dotEff = s.dot_effects || {};
  const leadEff = s.leader_effects || {};
  document.querySelectorAll("[data-eff-kind]").forEach((el) => {
    const kind = el.dataset.effKind;
    const zone = el.dataset.effZone;
    const val = el.dataset.effVal;
    const cur = (kind === "dot_effects" ? dotEff[zone] : leadEff[zone]) || "solid";
    el.classList.toggle("active", cur === val);
  });
  const hasAnim = Object.values(dotEff).some((v) => v && v !== "solid") ||
                  Object.values(leadEff).some((v) => v && v !== "solid");
  syncFramePollRate(hasAnim ? "anim" : "solid");

  if (s.thresholds) {
    const n = s.thresholds.now_max;
    const h = s.thresholds.hurry_max;
    const l = s.thresholds.leave_max;
    const nowTxt = n === 0 ? "<1m" : `≤${n}m`;
    const hurryTxt = fmtRange(n + 1, h);
    const leaveTxt = fmtRange(h + 1, l);
    const waitTxt = `≥${l + 1}m`;

    $("thr_now_val").textContent = nowTxt;
    $("thr_hurry_val").textContent = hurryTxt;
    $("thr_leave_val").textContent = leaveTxt;
    $("thr_wait_val").textContent = waitTxt;

    $("barNow").textContent = nowTxt;
    $("barHurry").textContent = hurryTxt;
    $("barLeave").textContent = leaveTxt;
    $("barWait").textContent = waitTxt;

    $("barNow").style.flexGrow = String(Math.max(1, n + 1));
    $("barHurry").style.flexGrow = String(Math.max(1, h - n));
    $("barLeave").style.flexGrow = String(Math.max(1, l - h));
    $("barWait").style.flexGrow = String(Math.max(2, Math.max(15, l + 4) - l));

    // Strictly enforce non-overlapping bounds: 0 <= now_max < hurry_max < leave_max <= 30
    $("thr_now_dec").disabled = n <= 0;
    $("thr_now_inc").disabled = n >= h - 1;
    $("thr_hurry_dec").disabled = h <= n + 1;
    $("thr_hurry_inc").disabled = h >= l - 1;
    $("thr_leave_dec").disabled = l <= h + 1;
    $("thr_leave_inc").disabled = l >= 30;

    $("lbl_leader_now").textContent = `Now (${nowTxt})`;
    $("lbl_leader_hurry").textContent = `Hurry (${hurryTxt})`;
    $("lbl_leader_leave").textContent = `Leave (${leaveTxt})`;
    $("lbl_leader_wait").textContent = `Wait (${waitTxt})`;
  }

  if (s.colors) {
    Object.entries(s.colors).forEach(([k, hex]) => {
      const inp = $(`col_${k}`);
      const lbl = $(`hex_${k}`);
      if (inp && document.activeElement !== inp) inp.value = hex;
      if (lbl) lbl.textContent = hex;
    });
    const zoneStyles = [
      ["leader_wait", "thr_lbl_wait", "barWait", "#e1ebff"],
      ["leader_leave", "thr_lbl_leave", "barLeave", "#00ff32"],
      ["leader_hurry", "thr_lbl_hurry", "barHurry", "#ff8700"],
      ["leader_now", "thr_lbl_now", "barNow", "#ff2323"],
    ];
    zoneStyles.forEach(([key, lblId, barId, fallback]) => {
      const hex = s.colors[key] || fallback;
      const lblEl = $(lblId);
      const barEl = $(barId);
      if (lblEl) lblEl.style.color = hex;
      if (barEl) {
        barEl.style.background = hexToRgba(hex, 0.24);
        barEl.style.color = hex;
      }
    });
  }

  const avail = new Set(s.available_providers || []);
  $("provGtfs").disabled = !avail.has("gtfs");
  $("provBustime").disabled = !avail.has("bustime");
  $("provGtfs").classList.toggle("active", s.provider === "gtfs");
  $("provBustime").classList.toggle("active", s.provider === "bustime");

  $("btnWake").classList.toggle("active", Boolean(s.active_hours));
  $("btnSleep").classList.toggle("active", !s.active_hours);
  if (s.active_hours && s.wakeup_remaining_seconds > 0) {
    const mins = Math.floor(s.wakeup_remaining_seconds / 60);
    const secs = String(s.wakeup_remaining_seconds % 60).padStart(2, "0");
    $("wakeupSub").textContent = `Awake via /wakeup • ${mins}m ${secs}s left`;
  } else if (s.active_hours) {
    $("wakeupSub").textContent = "Awake (scheduled commute hours or demo)";
  } else {
    $("wakeupSub").textContent = "Triggers /wakeup (10m live display)";
  }

  $("modeLive").classList.toggle("active", !s.demo_mode && Boolean(s.active_hours));
  $("modeAuto").classList.toggle("active", s.demo_mode === "auto");
  document.querySelectorAll("[data-preset]").forEach((el) => {
    el.classList.toggle("active", s.demo_mode === "preset" && s.active_preset === el.dataset.preset);
  });
  document.querySelectorAll("[data-diag]").forEach((el) => {
    el.classList.toggle("active", s.demo_mode === "preset" && s.diag_state === el.dataset.diag);
  });

  const busList = $("busList");
  if (!s.active_hours) {
    busList.innerHTML = `<div class="empty-note">Matrix is blank (sleeping). Tap <strong>Wake</strong> to display.</div>`;
  } else if (s.fetch_error) {
    busList.innerHTML = `<div class="empty-note" style="color:var(--red);">ERR — API error state</div>`;
  } else if (!s.first_fetch_done) {
    busList.innerHTML = `<div class="empty-note">LOAD — Waiting for CTA feed…</div>`;
  } else if (!s.buses || s.buses.length === 0) {
    busList.innerHTML = `<div class="empty-note">NONE — No upcoming buses</div>`;
  } else {
    busList.innerHTML = s.buses.map((b) => {
      const color = busDotColor(b, s.colors, s.thresholds);
      const label = b.past_origin ? "Past Berteau" : (b.text === "DUE" ? "<1 min" : `${b.text.replace("m", "")} min`);
      const eta = b.dest_eta ? `Lane Tech ${b.dest_eta}` : "";
      let gpsTag = "";
      if (s.use_gps && b.has_gps) {
        gpsTag = `<span style="font-size:0.68rem;color:var(--accent);border:1px solid rgba(30,175,255,0.4);border-radius:4px;padding:1px 4px;">GPS</span>`;
      } else if (s.use_gps && b.gps_state === "pre_trip") {
        gpsTag = `<span style="font-size:0.68rem;color:var(--amber);border:1px solid rgba(255,180,0,0.4);border-radius:4px;padding:1px 4px;">PRE-TRIP</span>`;
      }
      return `<div class="bus-item">
        <div class="bus-left">
          <span class="dot" style="background:${color};"></span>
          <span>${eta || "Approaching"}</span>
          ${gpsTag}
        </div>
        <span class="bus-cd" style="color:${color};">${label}</span>
      </div>`;
    }).join("");
  }

  const dirty = isDirty(s);
  const saveStatus = $("saveStatus");
  if (s.config_exists && !dirty) {
    saveStatus.textContent = "Saved to config";
    saveStatus.className = "save-status clean";
  } else if (!s.config_exists) {
    saveStatus.textContent = "Not yet saved";
    saveStatus.className = "save-status dirty";
  } else {
    saveStatus.textContent = "Unsaved changes";
    saveStatus.className = "save-status dirty";
  }
  $("btnRevert").disabled = !s.config_exists;

  const logBox = $("logBox");
  const logs = s.logs || [];
  if (logs.length === 0) {
    logBox.innerHTML = `<div class="empty-note">No log entries yet</div>`;
  } else {
    const esc = (str) => String(str).replace(/[&<>"]/g, (ch) => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;"}[ch]));
    const wasBottom = (logBox.scrollHeight - logBox.scrollTop - logBox.clientHeight) < 24;
    logBox.innerHTML = logs.map((e) =>
      `<div class="log-line log-${esc(e.level)}"><span class="log-ts">${esc(e.ts)}</span>[${esc(e.level)}] ${esc(e.msg)}</div>`
    ).join("");
    if (wasBottom) logBox.scrollTop = logBox.scrollHeight;
  }
}

$("brightSlider").addEventListener("pointerdown", () => { draggingSlider = true; });
$("brightSlider").addEventListener("pointerup", () => { draggingSlider = false; });
$("brightSlider").addEventListener("input", () => {
  $("brightVal").textContent = `${$("brightSlider").value}%`;
  sendBrightnessDebounced();
});
$("brightSlider").addEventListener("change", () => {
  draggingSlider = false;
  sendBrightnessDebounced();
});

$("textBrightSlider").addEventListener("pointerdown", () => { draggingSlider = true; });
$("textBrightSlider").addEventListener("pointerup", () => { draggingSlider = false; });
$("textBrightSlider").addEventListener("input", () => {
  $("textBrightVal").textContent = `${$("textBrightSlider").value}%`;
  sendBrightnessDebounced();
});
$("textBrightSlider").addEventListener("change", () => {
  draggingSlider = false;
  sendBrightnessDebounced();
});

$("leaderBrightSlider").addEventListener("pointerdown", () => { draggingSlider = true; });
$("leaderBrightSlider").addEventListener("pointerup", () => { draggingSlider = false; });
$("leaderBrightSlider").addEventListener("input", () => {
  $("leaderBrightVal").textContent = `${$("leaderBrightSlider").value}%`;
  sendBrightnessDebounced();
});
$("leaderBrightSlider").addEventListener("change", () => {
  draggingSlider = false;
  sendBrightnessDebounced();
});

$("corridorBrightSlider").addEventListener("pointerdown", () => { draggingSlider = true; });
$("corridorBrightSlider").addEventListener("pointerup", () => { draggingSlider = false; });
$("corridorBrightSlider").addEventListener("input", () => {
  $("corridorBrightVal").textContent = `${$("corridorBrightSlider").value}%`;
  sendBrightnessDebounced();
});
$("corridorBrightSlider").addEventListener("change", () => {
  draggingSlider = false;
  sendBrightnessDebounced();
});

$("amoledBrightSlider").addEventListener("pointerdown", () => { draggingSlider = true; });
$("amoledBrightSlider").addEventListener("pointerup", () => { draggingSlider = false; });
$("amoledBrightSlider").addEventListener("input", () => {
  $("amoledBrightVal").textContent = `${$("amoledBrightSlider").value}%`;
  sendBrightnessDebounced();
});
$("amoledBrightSlider").addEventListener("change", () => {
  draggingSlider = false;
  sendBrightnessDebounced();
});

document.querySelectorAll("#brightChips .chip").forEach((el) => {
  el.addEventListener("click", () => postJson("/api/settings", { brightness: parseInt(el.dataset.bright, 10) }));
});
document.querySelectorAll("#amoledChips .chip").forEach((el) => {
  el.addEventListener("click", () => postJson("/api/settings", { amoled_brightness: parseInt(el.dataset.amoled, 10) }));
});
document.querySelectorAll("#textChips .chip").forEach((el) => {
  el.addEventListener("click", () => postJson("/api/settings", { text_brightness: parseInt(el.dataset.text, 10) }));
});
document.querySelectorAll("#leaderChips .chip").forEach((el) => {
  el.addEventListener("click", () => postJson("/api/settings", { leader_brightness: parseInt(el.dataset.leader, 10) }));
});
document.querySelectorAll("#corridorChips .chip").forEach((el) => {
  el.addEventListener("click", () => postJson("/api/settings", { corridor_brightness: parseInt(el.dataset.corridor, 10) }));
});
document.querySelectorAll("[data-view]").forEach((el) => {
  el.addEventListener("click", () => postJson("/api/settings", { display_mode: el.dataset.view }));
});
document.querySelectorAll("[data-past]").forEach((el) => {
  el.addEventListener("click", () => postJson("/api/settings", { show_past_eta: el.dataset.past === "true" }));
});
document.querySelectorAll("[data-gps]").forEach((el) => {
  el.addEventListener("click", () => postJson("/api/settings", { use_gps: el.dataset.gps === "true" }));
});
document.querySelectorAll("[data-eff-kind]").forEach((el) => {
  el.addEventListener("click", () => {
    const kind = el.dataset.effKind;
    const zone = el.dataset.effZone;
    const val = el.dataset.effVal;
    const body = {};
    body[kind] = {};
    body[kind][zone] = val;
    postJson("/api/settings", body).catch(console.error);
  });
});
$("btnResetEffects").addEventListener("click", () => postJson("/api/settings", { reset_effects: true }));
let colorTimer = null;
document.querySelectorAll("[data-color]").forEach((el) => {
  el.addEventListener("input", () => {
    const key = el.dataset.color;
    const val = el.value;
    const lbl = $(`hex_${key}`);
    if (lbl) lbl.textContent = val;
    clearTimeout(colorTimer);
    colorTimer = setTimeout(() => {
      const patch = {};
      patch[key] = val;
      postJson("/api/settings", { colors: patch }).catch(console.error);
    }, 65);
  });
});
$("btnResetColors").addEventListener("click", () => postJson("/api/settings", { reset_colors: true }));
$("btnResetThr").addEventListener("click", () => postJson("/api/settings", { reset_thresholds: true }));
document.querySelectorAll("[data-thr]").forEach((el) => {
  el.addEventListener("click", () => {
    if (!latestState || !latestState.thresholds) return;
    const key = el.dataset.thr;
    const delta = parseInt(el.dataset.delta, 10);
    const t = Object.assign({}, latestState.thresholds);
    const nextVal = t[key] + delta;
    // Guard client-side against any overlap before posting
    if (key === "now_max" && (nextVal < 0 || nextVal >= t.hurry_max)) return;
    if (key === "hurry_max" && (nextVal <= t.now_max || nextVal >= t.leave_max)) return;
    if (key === "leave_max" && (nextVal <= t.hurry_max || nextVal > 30)) return;
    const patch = {};
    patch[key] = nextVal;
    postJson("/api/settings", { thresholds: patch }).catch(console.error);
  });
});
document.querySelectorAll("[data-prov]").forEach((el) => {
  el.addEventListener("click", () => postJson("/api/settings", { provider: el.dataset.prov }));
});

$("btnWake").addEventListener("click", async () => {
  try {
    const res = await fetch("/wakeup");
    const msg = (await res.text()).trim();
    if (msg) $("wakeupSub").textContent = msg;
    await pollState();
    await pollFrame();
  } catch (e) {
    console.error(e);
  }
});
$("btnSleep").addEventListener("click", () => postJson("/api/action", { action: "sleep" }));
$("modeLive").addEventListener("click", () => postJson("/api/action", { action: "live" }));
$("modeAuto").addEventListener("click", () => postJson("/api/action", { action: "auto" }));
$("btnCycleDiag").addEventListener("click", () => postJson("/api/action", { action: "diag_cycle" }));
document.querySelectorAll("[data-preset]").forEach((el) => {
  el.addEventListener("click", () => postJson("/api/action", { action: "preset", preset: el.dataset.preset }));
});
document.querySelectorAll("[data-diag]").forEach((el) => {
  el.addEventListener("click", () => postJson("/api/action", { action: "diag", state: el.dataset.diag }));
});

$("btnSave").addEventListener("click", async () => {
  const btn = $("btnSave");
  btn.disabled = true;
  try {
    await postJson("/api/save", {});
    $("saveStatus").textContent = "Saved!";
    $("saveStatus").className = "save-status clean";
  } catch (e) {
    $("saveStatus").textContent = `Save failed: ${e.message}`;
    $("saveStatus").className = "save-status dirty";
  } finally {
    btn.disabled = false;
  }
});

$("btnRevert").addEventListener("click", () => postJson("/api/reload_config", {}));
$("btnClearLogs").addEventListener("click", () => postJson("/api/clear_logs", {}));

const ledCanvas = $("ledCanvas");
const ledCtx = ledCanvas.getContext("2d");
let frameInFlight = false;

function drawLedFrame(frame) {
  const w = frame.w || 32;
  const h = frame.h || 32;
  const dpr = Math.min(window.devicePixelRatio || 1, 2);
  const cssSize = ledCanvas.clientWidth || 256;
  const pxSize = Math.round(cssSize * dpr);
  if (ledCanvas.width !== pxSize || ledCanvas.height !== pxSize) {
    ledCanvas.width = pxSize;
    ledCanvas.height = pxSize;
  }

  const ctx = ledCtx;
  ctx.fillStyle = "#07080b";
  ctx.fillRect(0, 0, pxSize, pxSize);

  const bin = atob(frame.rgb_b64 || "");
  const cell = pxSize / w;
  const radius = cell * 0.40;
  const bScale = 0.22 + 0.78 * (Math.max(5, Math.min(100, frame.brightness || 45)) / 100.0);

  // Pass 1: unlit dark diode lenses
  ctx.shadowBlur = 0;
  ctx.fillStyle = "#13161e";
  for (let y = 0; y < h; y++) {
    const cy = (y + 0.5) * cell;
    for (let x = 0; x < w; x++) {
      ctx.beginPath();
      ctx.arc((x + 0.5) * cell, cy, radius, 0, Math.PI * 2);
      ctx.fill();
    }
  }

  // Pass 2: lit LEDs with subtle optical bloom
  for (let y = 0; y < h; y++) {
    const cy = (y + 0.5) * cell;
    for (let x = 0; x < w; x++) {
      const idx = (y * w + x) * 3;
      const r = bin.charCodeAt(idx) || 0;
      const g = bin.charCodeAt(idx + 1) || 0;
      const b = bin.charCodeAt(idx + 2) || 0;
      if (r === 0 && g === 0 && b === 0) continue;

      const er = Math.min(255, Math.round(Math.pow(r / 255, 0.76) * 255 * bScale));
      const eg = Math.min(255, Math.round(Math.pow(g / 255, 0.76) * 255 * bScale));
      const eb = Math.min(255, Math.round(Math.pow(b / 255, 0.76) * 255 * bScale));
      const color = `rgb(${er},${eg},${eb})`;
      ctx.fillStyle = color;
      ctx.shadowColor = color;
      ctx.shadowBlur = cell * 0.55;
      ctx.beginPath();
      ctx.arc((x + 0.5) * cell, cy, radius, 0, Math.PI * 2);
      ctx.fill();
    }
  }
  ctx.shadowBlur = 0;
}

async function pollFrame() {
  if (document.hidden || frameInFlight) return;
  frameInFlight = true;
  try {
    const res = await fetch("/api/frame");
    if (res.ok) drawLedFrame(await res.json());
  } catch (_) {
  } finally {
    frameInFlight = false;
  }
}

async function pollState() {
  if (document.hidden) return;
  try {
    const res = await fetch("/api/state");
    if (res.ok) applyState(await res.json());
  } catch (_) {}
}

document.addEventListener("visibilitychange", () => {
  if (!document.hidden) {
    pollState();
    pollFrame();
  }
});

let frameIntervalId = null;
let framePollMs = 500;
function syncFramePollRate(eff) {
  const desired = (eff && eff !== "solid") ? 150 : 500;
  if (desired !== framePollMs || !frameIntervalId) {
    framePollMs = desired;
    if (frameIntervalId) clearInterval(frameIntervalId);
    frameIntervalId = setInterval(pollFrame, framePollMs);
  }
}

pollState();
pollFrame();
setInterval(pollState, 2000);
syncFramePollRate("solid");
</script>
</body>
</html>
"""
