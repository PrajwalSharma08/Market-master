/* ReplayBar — Bar-by-Bar Historical Market Replay engine hosted inside a Pane. */
(function () {
  "use strict";

  class ReplayBar {
    constructor(paneRoot, opts) {
      this.paneRoot = paneRoot;
      this.getBars = opts.getBars;
      this.onRenderSlice = opts.onRenderSlice;
      this.onExit = opts.onExit;
      this.onTick = opts.onTick || (() => {});
      this.onRequirePro = opts.onRequirePro || (() => {});

      this._active = false;
      this._playing = false;
      this._speedMs = 1000;
      this._timer = null;
      this._fullBars = [];
      this._cursor = 0;

      this._buildDom();
      this._wire();
    }

    _buildDom() {
      const el = document.createElement("div");
      el.className = "replay-bar";
      el.hidden = true;
      el.innerHTML = `
        <span class="replay-badge">REPLAY</span>
        <button type="button" class="rp-btn rp-play" title="Play / Pause">&#9654; Play</button>
        <button type="button" class="rp-btn rp-step" title="Next Candle">+1 Bar</button>
        <select class="rp-speed" aria-label="Replay Speed">
          <option value="1000">1x</option>
          <option value="350">3x</option>
          <option value="120">8x</option>
        </select>
        <span class="rp-progress">0 / 0</span>
        <button type="button" class="rp-btn rp-exit" title="Return to Live Chart">Exit Replay</button>
      `;
      this.paneRoot.appendChild(el);
      this.el = el;
      this.elPlay = el.querySelector(".rp-play");
      this.elStep = el.querySelector(".rp-step");
      this.elSpeed = el.querySelector(".rp-speed");
      this.elProg = el.querySelector(".rp-progress");
      this.elExit = el.querySelector(".rp-exit");
    }

    _wire() {
      this.elPlay.addEventListener("click", () => this.togglePlay());
      this.elStep.addEventListener("click", () => this.step());
      this.elSpeed.addEventListener("change", () => {
        this._speedMs = parseInt(this.elSpeed.value, 10) || 1000;
        if (this._playing) {
          this.pause();
          this.play();
        }
      });
      this.elExit.addEventListener("click", () => this.exit());
    }

    isActive() { return this._active; }

    currentPrice() {
      if (!this._active || !this._fullBars.length) return null;
      const idx = Math.max(0, Math.min(this._cursor - 1, this._fullBars.length - 1));
      return this._fullBars[idx].close;
    }

    toggle() {
      if (this._active) this.exit();
      else this.enter();
    }

    enter() {
      const sess = window.AppSession;
      if (sess && !sess.canUseReplay()) {
        this.onRequirePro("Bar-by-Bar Market Replay requires a Pro plan or active Educator Cohort.");
        return;
      }
      const bars = this.getBars() || [];
      if (bars.length < 25) {
        this.onRequirePro("Need at least 25 historical bars loaded to start Market Replay.");
        return;
      }
      this._fullBars = bars.slice();
      const rewind = Math.min(100, Math.floor(bars.length * 0.45));
      this._cursor = Math.max(20, bars.length - rewind);
      this._active = true;
      this._playing = false;
      this.el.hidden = false;
      this._renderCurrent();
    }

    _renderCurrent() {
      const slice = this._fullBars.slice(0, this._cursor);
      const last = slice[slice.length - 1];
      this.elProg.textContent = `${this._cursor} / ${this._fullBars.length}`;
      this.onRenderSlice(slice, last);
      if (last) this.onTick(last.close);
    }

    step() {
      if (!this._active) return;
      if (this._cursor >= this._fullBars.length) {
        this.pause();
        return;
      }
      this._cursor += 1;
      this._renderCurrent();
    }

    play() {
      if (!this._active || this._playing) return;
      if (this._cursor >= this._fullBars.length) return;
      this._playing = true;
      this.elPlay.textContent = "Pause";
      this._timer = setInterval(() => this.step(), this._speedMs);
    }

    pause() {
      this._playing = false;
      this.elPlay.textContent = "▶ Play";
      if (this._timer) {
        clearInterval(this._timer);
        this._timer = null;
      }
    }

    togglePlay() {
      if (this._playing) this.pause();
      else this.play();
    }

    exit(silent) {
      this.pause();
      const wasActive = this._active;
      this._active = false;
      this._fullBars = [];
      this._cursor = 0;
      this.el.hidden = true;
      if (wasActive && !silent && this.onExit) {
        this.onExit();
      }
    }

    destroy() {
      this.exit(true);
      if (this.el && this.el.parentNode) this.el.parentNode.removeChild(this.el);
    }
  }

  window.ReplayBar = ReplayBar;
})();
