/* PaperDrawer — In-pane simulated order ticket & open positions manager. */
(function () {
  "use strict";

  class PaperDrawer {
    constructor(paneRoot, opts) {
      this.paneRoot = paneRoot;
      this.getMeta = opts.getMeta;
      this.getPrice = opts.getPrice;
      this.isReplaying = opts.isReplaying || (() => false);
      this.onRequireAuth = opts.onRequireAuth || (() => {});
      this.onRequireUpgrade = opts.onRequireUpgrade || (() => {});
      this._side = "long";
      this._open = false;

      this._buildDom();
      this._wire();
    }

    _buildDom() {
      const el = document.createElement("aside");
      el.className = "paper-drawer";
      el.innerHTML = `
        <header class="bt-drawer__head">
          <h3>Paper Trade Ticket</h3>
          <button type="button" class="bt-close pp-close" aria-label="close">&times;</button>
        </header>
        <div class="bt-drawer__body">
          <div class="pp-mode-pill" data-mode="personal">Personal Wallet</div>
          <div class="pp-quote-row">
            <span class="pp-sym">—</span>
            <b class="pp-px">—</b>
          </div>
          <div class="pp-sides">
            <button type="button" class="pp-side is-active" data-side="long">BUY / LONG</button>
            <button type="button" class="pp-side" data-side="short">SELL / SHORT</button>
          </div>
          <div class="bt-row">
            <label>Quantity (Units)</label>
            <input type="number" class="pp-qty" min="0.001" step="any" value="1" />
          </div>
          <div class="bt-row bt-row--inline">
            <label>Stop Loss</label>
            <input type="number" class="pp-sl" step="any" placeholder="Optional" />
            <label>Take Profit</label>
            <input type="number" class="pp-tp" step="any" placeholder="Optional" />
          </div>
          <div class="bt-row">
            <label>Strategy Tag</label>
            <input type="text" class="pp-tag" maxlength="50" value="manual" />
          </div>
          <div class="pp-est">Est. Notional: —</div>
          <button type="button" class="bt-run pp-submit">Place Paper Order</button>
          <div class="pp-feedback" hidden></div>

          <div class="pp-pos-wrap">
            <h4>Open Positions (This Symbol)</h4>
            <div class="pp-pos-list"></div>
          </div>
        </div>
      `;
      this.paneRoot.appendChild(el);
      this.el = el;
      this.elClose = el.querySelector(".pp-close");
      this.elMode = el.querySelector(".pp-mode-pill");
      this.elSym = el.querySelector(".pp-sym");
      this.elPx = el.querySelector(".pp-px");
      this.elSideBtns = el.querySelectorAll(".pp-side");
      this.elQty = el.querySelector(".pp-qty");
      this.elSl = el.querySelector(".pp-sl");
      this.elTp = el.querySelector(".pp-tp");
      this.elTag = el.querySelector(".pp-tag");
      this.elEst = el.querySelector(".pp-est");
      this.elSubmit = el.querySelector(".pp-submit");
      this.elFeedback = el.querySelector(".pp-feedback");
      this.elPosList = el.querySelector(".pp-pos-list");
    }

    _wire() {
      this.elClose.addEventListener("click", () => this.close());
      this.elSideBtns.forEach(btn => {
        btn.addEventListener("click", () => {
          this._side = btn.dataset.side;
          this.elSideBtns.forEach(b => b.classList.toggle("is-active", b === btn));
        });
      });
      this.elQty.addEventListener("input", () => this.refreshQuote());
      this.elSubmit.addEventListener("click", () => this._submitOrder());
    }

    toggle() { this._open ? this.close() : this.open(); }
    open() {
      this._open = true;
      this.el.classList.add("is-open");
      this.refreshQuote();
      this.loadOpenPositions();
    }
    close() {
      this._open = false;
      this.el.classList.remove("is-open");
    }

    _showMsg(txt, ok) {
      this.elFeedback.textContent = txt;
      this.elFeedback.className = "pp-feedback " + (ok ? "is-ok" : "is-err");
      this.elFeedback.hidden = false;
    }

    refreshQuote() {
      if (!this._open) return;
      const meta = this.getMeta();
      const px = this.getPrice();
      const replayOn = this.isReplaying();
      const sess = window.AppSession;
      const user = sess && sess.user();

      if (replayOn) {
        this.elMode.textContent = "Replay Practice Mode";
        this.elMode.dataset.mode = "replay";
      } else if (user && user.active_batch) {
        this.elMode.textContent = `Cohort: ${user.active_batch.name}`;
        this.elMode.dataset.mode = "batch";
      } else {
        this.elMode.textContent = "Personal Paper Wallet";
        this.elMode.dataset.mode = "personal";
      }

      this.elSym.textContent = `${meta.symbol || "—"} (${meta.source || ""})`;
      this.elPx.textContent = px != null ? Number(px).toLocaleString(undefined, { maximumFractionDigits: 4 }) : "—";
      const qty = parseFloat(this.elQty.value) || 0;
      if (px && qty > 0) {
        const notional = px * qty;
        const fee = notional * 0.0005;
        this.elEst.textContent = `Est. Notional: ₹${notional.toLocaleString(undefined, { maximumFractionDigits: 2 })} · Fee ~₹${fee.toFixed(2)}`;
      } else {
        this.elEst.textContent = "Est. Notional: —";
      }
    }

    async _submitOrder() {
      const sess = window.AppSession;
      if (!sess || !sess.user()) {
        this.onRequireAuth();
        return;
      }
      const meta = this.getMeta();
      const px = this.getPrice();
      const replayOn = this.isReplaying();
      if (replayOn && (px == null || !isFinite(px) || px <= 0)) {
        this._showMsg("Wait for replay candle price to load first.", false);
        return;
      }
      const user = sess.user();

      const body = {
        source: meta.source,
        symbol: meta.symbol,
        interval: meta.interval,
        side: this._side,
        qty: parseFloat(this.elQty.value),
        stop_loss: this.elSl.value ? parseFloat(this.elSl.value) : null,
        take_profit: this.elTp.value ? parseFloat(this.elTp.value) : null,
        strategy_tag: this.elTag.value.trim() || "manual",
        is_replay: replayOn,
        replay_price: replayOn ? px : undefined,
        mode: user.active_batch ? "batch" : "personal",
      };

      this.elSubmit.disabled = true;
      try {
        const r = await fetch("/api/paper/orders", {
          method: "POST",
          headers: { "Content-Type": "application/json", "X-CSRF-Token": sess.csrfToken() },
          body: JSON.stringify(body),
        });
        const d = await r.json();
        if (r.status === 401) { this.onRequireAuth(); return; }
        if (r.status === 403 && d.code === "upgrade_required") { this.onRequireUpgrade(d.error); return; }
        if (!r.ok) { this._showMsg(d.error || "Order rejected.", false); return; }

        this._showMsg(`${d.position.side.toUpperCase()} ${d.position.qty} ${d.position.symbol} @ ${d.position.avg_entry_price}`, true);
        window.dispatchEvent(new CustomEvent("mm:portfolio-updated"));
        this.loadOpenPositions();
      } catch (_) {
        this._showMsg("Network error submitting paper order.", false);
      } finally {
        this.elSubmit.disabled = false;
      }
    }

    async loadOpenPositions() {
      const sess = window.AppSession;
      if (!sess || !sess.user()) {
        this.elPosList.innerHTML = `<div class="pp-empty">Sign in to trade &amp; track open positions.</div>`;
        return;
      }
      const meta = this.getMeta();
      const replayOn = this.isReplaying();
      const user = sess.user();
      const mode = user.active_batch ? "batch" : "personal";
      try {
        const r = await fetch(`/api/paper/portfolio?mode=${mode}&replay=${replayOn ? "1" : "0"}`);
        const d = await r.json();
        const mine = (d.positions || []).filter(p => p.symbol === meta.symbol);
        this.elPosList.innerHTML = "";
        if (!mine.length) {
          const empty = document.createElement("div");
          empty.className = "pp-empty";
          empty.textContent = `No open positions on ${meta.symbol}.`;
          this.elPosList.appendChild(empty);
          return;
        }
        const curPx = this.getPrice();
        mine.forEach(p => {
          const item = document.createElement("div");
          item.className = "pp-pos-item";
          const top = document.createElement("div");
          top.className = "pp-pos-top";
          let upnlStr = "";
          if (curPx != null) {
            const upnl = p.side === "long"
              ? (curPx - p.avg_entry_price) * p.qty
              : (p.avg_entry_price - curPx) * p.qty;
            upnlStr = ` · uPnL ${upnl >= 0 ? "+" : ""}₹${upnl.toFixed(2)}`;
          }
          const info = document.createElement("span");
          info.textContent = `${p.side.toUpperCase()} ${p.qty} @ ${p.avg_entry_price}${upnlStr}`;

          const closeBtn = document.createElement("button");
          closeBtn.type = "button";
          closeBtn.className = "pp-close-pos";
          closeBtn.textContent = "Close";
          closeBtn.addEventListener("click", async () => {
            closeBtn.disabled = true;
            const res = await fetch(`/api/paper/positions/${p.id}/close`, {
              method: "POST",
              headers: { "Content-Type": "application/json", "X-CSRF-Token": sess.csrfToken() },
              body: JSON.stringify({
                interval: meta.interval,
                replay_price: replayOn ? this.getPrice() : undefined,
              }),
            });
            const out = await res.json();
            if (res.ok) {
              this._showMsg(`Closed ${p.symbol} · Net PnL ₹${out.trade.net_pnl}`, out.trade.net_pnl >= 0);
              window.dispatchEvent(new CustomEvent("mm:portfolio-updated"));
              this.loadOpenPositions();
            } else {
              this._showMsg(out.error || "Close failed", false);
              closeBtn.disabled = false;
            }
          });
          top.append(info, closeBtn);
          item.appendChild(top);
          this.elPosList.appendChild(item);
        });
      } catch (_) {}
    }

    destroy() {
      if (this.el && this.el.parentNode) this.el.parentNode.removeChild(this.el);
    }
  }

  window.PaperDrawer = PaperDrawer;
})();
