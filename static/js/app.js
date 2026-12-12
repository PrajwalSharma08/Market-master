/* App bootstrap — session hydration, plan limits, cloud layout sync, grid & pane lifecycle. */

(function () {
  "use strict";

  const SCHEMA_VERSION = 3;
  const COUNT_KEY      = "tvpro:pane_count";
  const SCHEMA_KEY     = "tvpro:schema_version";
  const PANE_KEY       = (i) => `tvpro:pane_${i}`;
  const VALID_COUNTS   = [1, 2, 4, 6, 8];

  const DEFAULT_LAYOUT = [
    { source: "hyperliquid", symbol: "BTC",          interval: "5m"  },
    { source: "hyperliquid", symbol: "ETH",          interval: "5m"  },
    { source: "yfinance",    symbol: "RELIANCE.NS",  interval: "15m" },
    { source: "yfinance",    symbol: "^NSEI",        interval: "15m" },
    { source: "forex",       symbol: "EURUSD=X",     interval: "15m" },
    { source: "hyperliquid", symbol: "SOL",          interval: "15m" },
    { source: "yfinance",    symbol: "TCS.NS",       interval: "1h"  },
    { source: "yfinance",    symbol: "INFY.NS",      interval: "1h"  },
  ];

  const grid       = document.getElementById("grid");
  const segRoot    = document.getElementById("pane-count");
  const connEl     = document.getElementById("hl-conn-status");
  const connLbl    = connEl.querySelector(".conn-pill__label");
  const walletPill = document.getElementById("wallet-pill");
  const logoutBtn  = document.getElementById("logout-btn");
  const upgModal   = document.getElementById("upgrade-modal");
  const upgText    = document.getElementById("upgrade-modal-msg");
  const upgClose   = document.getElementById("upgrade-modal-close");

  let _user = window.__INITIAL_USER__ || null;
  let _csrf = (document.querySelector('meta[name="csrf-token"]') || {}).content || "";
  let _cloudSaveTimer = null;

  /** @type {import('./pane.js').Pane[]} */
  const panes = [];

  /* ------------------------------------------------------------- session API */

  function maxPanesAllowed() {
    if (_user && _user.limits && Number.isFinite(_user.limits.max_panes)) {
      return _user.limits.max_panes;
    }
    return 2; // Guest / Free starter cap
  }

  function canUseReplay() {
    return !!(_user && _user.limits && _user.limits.replay_enabled);
  }

  function showUpgrade(msg) {
    if (upgModal && upgText) {
      upgText.textContent = msg || "Upgrade to Pro or join an Educator Cohort to unlock 4–8 charts and Bar-by-Bar Market Replay.";
      upgModal.hidden = false;
    } else {
      window.location.href = "/pricing";
    }
  }

  if (upgClose && upgModal) {
    upgClose.addEventListener("click", () => { upgModal.hidden = true; });
    upgModal.addEventListener("click", (e) => { if (e.target === upgModal) upgModal.hidden = true; });
  }

  window.AppSession = {
    user: () => _user,
    csrfToken: () => _csrf,
    maxPanes: maxPanesAllowed,
    canUseReplay,
    showUpgrade,
  };

  function syncToolbarLocks() {
    const cap = maxPanesAllowed();
    for (const btn of segRoot.querySelectorAll(".seg__btn")) {
      const c = parseInt(btn.dataset.count, 10);
      btn.classList.toggle("is-locked", c > cap);
      btn.title = c > cap ? `Unlock ${c} charts with Pro or Cohort` : `${c} charts`;
    }
  }

  async function refreshWalletPill() {
    if (!_user || !walletPill) return;
    try {
      const mode = _user.active_batch ? "batch" : "personal";
      const r = await fetch(`/api/paper/portfolio?mode=${mode}`);
      if (!r.ok) return;
      const d = await r.json();
      const label = _user.active_batch ? `${_user.active_batch.name}` : "Wallet";
      walletPill.textContent = `${label}: ₹${Number(d.cash).toLocaleString(undefined, { maximumFractionDigits: 0 })}`;
    } catch (_) {}
  }

  window.addEventListener("mm:portfolio-updated", refreshWalletPill);

  if (logoutBtn) {
    logoutBtn.addEventListener("click", async () => {
      try {
        await fetch("/api/auth/logout", {
          method: "POST",
          headers: { "X-CSRF-Token": _csrf },
        });
      } catch (_) {}
      window.location.href = "/login";
    });
  }

  /* ------------------------------------------------------------ persistence */

  function loadCount() {
    const raw = parseInt(localStorage.getItem(COUNT_KEY) || "", 10);
    const desired = VALID_COUNTS.includes(raw) ? raw : 2;
    const cap = maxPanesAllowed();
    if (desired <= cap) return desired;
    return VALID_COUNTS.filter(c => c <= cap).pop() || 2;
  }
  function saveCount(n) { localStorage.setItem(COUNT_KEY, String(n)); }

  function ensureSchema() {
    const stored = parseInt(localStorage.getItem(SCHEMA_KEY) || "0", 10);
    if (stored !== SCHEMA_VERSION) {
      for (let i = 0; i < 16; i++) localStorage.removeItem(PANE_KEY(i));
      localStorage.setItem(SCHEMA_KEY, String(SCHEMA_VERSION));
    }
  }

  function loadPaneState(i) {
    try {
      const raw = localStorage.getItem(PANE_KEY(i));
      if (!raw) return null;
      const parsed = JSON.parse(raw);
      if (!parsed || typeof parsed !== "object") return null;
      const { source, symbol, interval } = parsed;
      if (!source || !symbol || !interval) return null;
      return parsed;
    } catch (_) {
      return null;
    }
  }
  function savePaneState(i, state) {
    localStorage.setItem(PANE_KEY(i), JSON.stringify(state));
    scheduleCloudLayoutSave();
  }

  function scheduleCloudLayoutSave() {
    if (!_user) return;
    if (_cloudSaveTimer) clearTimeout(_cloudSaveTimer);
    _cloudSaveTimer = setTimeout(async () => {
      try {
        const count = parseInt(grid.dataset.count || "2", 10);
        const payload = {
          pane_count: count,
          panes: panes.map(p => ({
            source: p.state.source,
            symbol: p.state.symbol,
            interval: p.state.interval,
            indicators: p.state.indicators || [],
          })),
        };
        await fetch("/api/layout", {
          method: "POST",
          headers: { "Content-Type": "application/json", "X-CSRF-Token": _csrf },
          body: JSON.stringify(payload),
        });
      } catch (_) {}
    }, 800);
  }

  /* --------------------------------------------------------- pane lifecycle */

  function createPane(i) {
    const persisted = loadPaneState(i);
    const state = persisted || DEFAULT_LAYOUT[i % DEFAULT_LAYOUT.length];
    const pane = new window.Pane(grid, {
      state,
      onStateChange: (s) => savePaneState(i, s),
    });
    panes.push(pane);
    localStorage.setItem(PANE_KEY(i), JSON.stringify(pane.state));
  }

  function setPaneCount(n, skipCloudSave) {
    const cap = maxPanesAllowed();
    if (n > cap) {
      showUpgrade(
        _user
          ? `Your ${(_user.plan || "free").toUpperCase()} plan supports up to ${cap} charts. Upgrade to Pro or join a Cohort for 4–8 charts.`
          : `Guest & Free tier supports up to 2 charts. Sign in and upgrade to Pro (₹299/mo) for 8 charts + Market Replay.`
      );
      return;
    }
    if (!VALID_COUNTS.includes(n)) n = 2;
    grid.dataset.count = String(n);

    while (panes.length > n) {
      const p = panes.pop();
      p.destroy();
    }
    while (panes.length < n) {
      createPane(panes.length);
    }

    saveCount(n);
    syncSegmented(n);
    if (!skipCloudSave) scheduleCloudLayoutSave();

    requestAnimationFrame(() => panes.forEach((p) => p.resize()));
  }

  function syncSegmented(n) {
    for (const btn of segRoot.querySelectorAll(".seg__btn")) {
      const c = parseInt(btn.dataset.count, 10);
      btn.setAttribute("aria-checked", c === n ? "true" : "false");
    }
  }

  /* ---------------------------------------------------- toolbar interactions */

  segRoot.addEventListener("click", (ev) => {
    const btn = ev.target.closest(".seg__btn");
    if (!btn) return;
    const c = parseInt(btn.dataset.count, 10);
    if (VALID_COUNTS.includes(c)) setPaneCount(c, false);
  });

  /* --------------------------------------------------- connection indicator */

  function setConnPill(state) {
    connEl.dataset.status = state;
    const map = {
      idle:       "Hyperliquid: idle",
      connecting: "Hyperliquid: connecting…",
      open:       "Hyperliquid: live",
      closed:     "Hyperliquid: reconnecting…",
    };
    connLbl.textContent = map[state] || `Hyperliquid: ${state}`;
  }
  if (window.HyperliquidClient && window.HyperliquidClient.onConnectionStatus) {
    window.HyperliquidClient.onConnectionStatus(setConnPill);
  }

  /* ------------------------------------------------------ resize observation */

  const ro = new ResizeObserver(() => {
    for (const p of panes) p.resize();
  });
  ro.observe(grid);
  window.addEventListener("resize", () => panes.forEach((p) => p.resize()));

  /* --------------------------------------------------------------- bootstrap */

  function whenLwcReady(cb) {
    if (window.LightweightCharts && window.LightweightCharts.createChart) {
      cb();
      return;
    }
    let waited = 0;
    const t = setInterval(() => {
      waited += 50;
      if (window.LightweightCharts && window.LightweightCharts.createChart) {
        clearInterval(t);
        cb();
      } else if (waited > 15_000) {
        clearInterval(t);
        console.error("Lightweight Charts failed to load (local + CDN).");
      }
    }, 50);
  }

  async function handleInviteParamIfPresent() {
    const params = new URLSearchParams(window.location.search);
    const joinCode = (params.get("join") || "").trim().toUpperCase();
    if (!joinCode || !_user) return false;
    try {
      const r = await fetch("/api/batches/join", {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-CSRF-Token": _csrf },
        body: JSON.stringify({ invite_code: joinCode }),
      });
      if (r.ok) {
        window.location.replace("/");
        return true;
      }
    } catch (_) {}
    return false;
  }

  async function bootstrap() {
    ensureSchema();
    try {
      const r = await fetch("/api/auth/me");
      if (r.ok) {
        const d = await r.json();
        _user = d.user;
        if (d.csrf_token) _csrf = d.csrf_token;
      }
    } catch (_) {}

    if (await handleInviteParamIfPresent()) return;

    syncToolbarLocks();
    refreshWalletPill();

    let startCount = loadCount();
    if (_user) {
      try {
        const lr = await fetch("/api/layout");
        if (lr.ok) {
          const ld = await lr.json();
          if (ld.panes && ld.panes.length) {
            ld.panes.forEach((p, idx) => {
              const existing = loadPaneState(idx) || {};
              localStorage.setItem(PANE_KEY(idx), JSON.stringify(Object.assign(existing, p)));
            });
          }
          if (VALID_COUNTS.includes(ld.pane_count) && ld.pane_count <= maxPanesAllowed()) {
            startCount = ld.pane_count;
          }
        }
      } catch (_) {}
    }

    whenLwcReady(() => setPaneCount(startCount, true));
  }

  bootstrap();
})();
