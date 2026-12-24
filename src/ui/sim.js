/**
 * PJSK AUTO - Real-Time & Offline Chart Simulator (3D Perspective + 2D Scroll)
 *
 * Uses official Project Sekai / sonolus-pjsekai-engine 3D highway projection:
 *   approach(u) = 1.06^(45 * u),  u = -(scaledTime(note) - scaledTime(now)) / noteDuration
 * Supports #TIL timeScale, Ch1/Ch3/Ch5 notes/flicks/traces/slides, Ch9 visual guides,
 * simultaneous note lines, hit bursts, combo pop HUD, optional 10-finger AI touch overlay,
 * optional Web Audio hit SFX, and sub-10ms live sync during gameplay / Auto-AP.
 */
(function () {
  "use strict";

  const FINGER_COLORS = [
    "#39c5bb", "#60a5fa", "#f472b6", "#fbbf24", "#a78bfa",
    "#34d399", "#fb7185", "#38bdf8", "#f97316", "#c084fc",
  ];

  // Note kind codes from backend chart_sim.py
  const KIND_START = 0;
  const KIND_END = 1;
  const KIND_TICK = 2;
  const KIND_STEP = 3;
  const KIND_ATTACH = 4;
  const KIND_IGNORE = 5;

  const EASE_LINEAR = 0;
  const EASE_IN = 1;
  const EASE_OUT = 2;

  function applyEase(r, easeCode) {
    const c = r < 0 ? 0 : r > 1 ? 1 : r;
    if (easeCode === EASE_IN) return c * c;
    if (easeCode === EASE_OUT) return 1 - (1 - c) * (1 - c);
    return c;
  }

  function formatTime(sec) {
    const s = Math.max(0, sec || 0);
    const m = Math.floor(s / 60);
    const rem = s - m * 60;
    return `${m}:${rem < 10 ? "0" : ""}${rem.toFixed(1)}`;
  }

  function lowerBound(arr, target) {
    let lo = 0;
    let hi = arr.length;
    while (lo < hi) {
      const mid = (lo + hi) >> 1;
      if (arr[mid] < target) lo = mid + 1;
      else hi = mid;
    }
    return lo;
  }

  function upperBound(arr, target) {
    let lo = 0;
    let hi = arr.length;
    while (lo < hi) {
      const mid = (lo + hi) >> 1;
      if (arr[mid] <= target) lo = mid + 1;
      else hi = mid;
    }
    return lo;
  }

  class WebAudioSFX {
    constructor() {
      this.ctx = null;
      this.enabled = false;
      this.lastTapMs = 0;
      this.lastFlickMs = 0;
    }

    ensure() {
      if (!this.ctx) {
        const AC = window.AudioContext || window.webkitAudioContext;
        if (AC) this.ctx = new AC();
      }
      if (this.ctx && this.ctx.state === "suspended") {
        this.ctx.resume().catch(() => {});
      }
    }

    play(type) {
      if (!this.enabled) return;
      this.ensure();
      if (!this.ctx) return;
      const nowMs = performance.now();
      if (type === "flick") {
        if (nowMs - this.lastFlickMs < 18) return;
        this.lastFlickMs = nowMs;
      } else {
        if (nowMs - this.lastTapMs < 14) return;
        this.lastTapMs = nowMs;
      }

      const t = this.ctx.currentTime;
      const osc = this.ctx.createOscillator();
      const gain = this.ctx.createGain();
      osc.connect(gain);
      gain.connect(this.ctx.destination);

      if (type === "flick") {
        osc.type = "triangle";
        osc.frequency.setValueAtTime(680, t);
        osc.frequency.exponentialRampToValueAtTime(1650, t + 0.055);
        gain.gain.setValueAtTime(0.11, t);
        gain.gain.exponentialRampToValueAtTime(0.001, t + 0.065);
        osc.start(t);
        osc.stop(t + 0.07);
      } else if (type === "crit") {
        osc.type = "sine";
        osc.frequency.setValueAtTime(1320, t);
        osc.frequency.exponentialRampToValueAtTime(980, t + 0.05);
        gain.gain.setValueAtTime(0.11, t);
        gain.gain.exponentialRampToValueAtTime(0.001, t + 0.06);
        osc.start(t);
        osc.stop(t + 0.065);
      } else if (type === "tick") {
        osc.type = "sine";
        osc.frequency.setValueAtTime(880, t);
        gain.gain.setValueAtTime(0.045, t);
        gain.gain.exponentialRampToValueAtTime(0.001, t + 0.028);
        osc.start(t);
        osc.stop(t + 0.032);
      } else {
        osc.type = "triangle";
        osc.frequency.setValueAtTime(1040, t);
        osc.frequency.exponentialRampToValueAtTime(420, t + 0.032);
        gain.gain.setValueAtTime(0.09, t);
        gain.gain.exponentialRampToValueAtTime(0.001, t + 0.038);
        osc.start(t);
        osc.stop(t + 0.042);
      }
    }
  }

  class ChartSimulator {
    constructor() {
      this.canvas = document.getElementById("simCanvas");
      this.ctx = this.canvas ? this.canvas.getContext("2d") : null;
      this.scrubCanvas = document.getElementById("simScrubCanvas");
      this.scrubCtx = this.scrubCanvas ? this.scrubCanvas.getContext("2d") : null;

      this.chart = null;
      this.simLines = []; // [{ t, st, l, r }]
      this.loadedKey = "";
      this.loadingKey = "";
      this.loadSeq = 0;

      // View / playback settings
      this.viewMode = "3d"; // "3d" | "2d"
      this.noteSpeed = 10.5;
      this.playbackRate = 1.0;
      this.mirror = false;
      this.showTouches = false;
      this.autoFollow = true;
      this.theaterMode = false;

      // Offline playback state
      this.offlinePlaying = false;
      this.currentTime = 0.0;
      this.prevFrameTime = 0.0;
      this.lastRafMs = 0;

      // Live sync state from backend
      this.liveActive = false;
      this.liveWaiting = false;
      this.liveMusicId = 0;
      this.liveDifficulty = "master";
      this.liveAnchorPerfMs = 0;
      this.liveAnchorChartS = 0;
      this.livePollTimer = null;
      this.livePollInFlight = false;
      this.prevLiveActive = false;

      // Visual effects
      this.laneFlash = new Float32Array(12);
      this.laneFlashColor = new Array(12).fill("#39c5bb");
      this.hitBursts = []; // { lane, width, color, bornMs, flick }
      this.lastCombo = 0;
      this.comboPopMs = 0;
      this.sfx = new WebAudioSFX();

      // Scrubbing state
      this.isScrubbing = false;

      // Visible tab state
      this.isVisible = false;

      this._bindUI();
      this._setupResize();
      this._startLoop();
    }

    _bindUI() {
      const el = (id) => document.getElementById(id);

      const playBtn = el("simPlayBtn");
      if (playBtn) {
        playBtn.onclick = () => this.toggleOfflinePlay();
      }
      const resetBtn = el("simResetBtn");
      if (resetBtn) {
        resetBtn.onclick = () => {
          if (this.liveActive) return;
          this.offlinePlaying = false;
          this.currentTime = 0;
          this.prevFrameTime = 0;
          this._updatePlayBtn();
        };
      }
      const modeBtn = el("simViewModeBtn");
      if (modeBtn) {
        modeBtn.onclick = () => {
          this.viewMode = this.viewMode === "3d" ? "2d" : "3d";
          modeBtn.textContent = this.viewMode === "3d" ? "📐 3D 实景" : "📋 2D 平面";
          modeBtn.classList.toggle("active", this.viewMode === "2d");
        };
      }
      const speedSel = el("simSpeed");
      if (speedSel) {
        speedSel.onchange = (e) => {
          const v = parseFloat(e.target.value);
          if (!isNaN(v)) this.noteSpeed = v;
        };
      }
      const rateSel = el("simRate");
      if (rateSel) {
        rateSel.onchange = (e) => {
          const v = parseFloat(e.target.value);
          if (!isNaN(v)) this.playbackRate = v;
        };
      }
      const mirrorBtn = el("simMirrorBtn");
      if (mirrorBtn) {
        mirrorBtn.onclick = () => {
          this.mirror = !this.mirror;
          mirrorBtn.classList.toggle("active", this.mirror);
        };
      }
      const touchBtn = el("simTouchBtn");
      if (touchBtn) {
        touchBtn.onclick = () => {
          this.showTouches = !this.showTouches;
          touchBtn.classList.toggle("active", this.showTouches);
          if (this.showTouches && this.chart && !this.chart.touch_segments) {
            this.loadChart(this.chart.music_id, this.chart.difficulty, true);
          }
        };
      }
      const sfxBtn = el("simSfxBtn");
      if (sfxBtn) {
        sfxBtn.onclick = () => {
          this.sfx.enabled = !this.sfx.enabled;
          if (this.sfx.enabled) this.sfx.ensure();
          sfxBtn.classList.toggle("active", this.sfx.enabled);
          sfxBtn.textContent = this.sfx.enabled ? "🔊 音效" : "🔇 静音";
        };
      }
      const followBtn = el("simAutoFollowBtn");
      if (followBtn) {
        followBtn.classList.toggle("active", this.autoFollow);
        followBtn.onclick = () => {
          this.autoFollow = !this.autoFollow;
          followBtn.classList.toggle("active", this.autoFollow);
        };
      }
      const theaterBtn = el("simTheaterBtn");
      if (theaterBtn) {
        theaterBtn.onclick = () => {
          this.setTheaterMode(!this.theaterMode);
        };
      }
      const miniStopBtn = el("simMiniStopBtn");
      if (miniStopBtn) {
        miniStopBtn.onclick = () => {
          const stopBtn = el("stopBtn");
          if (stopBtn) stopBtn.click();
        };
      }

      // Mouse wheel scrub on main canvas (offline mode)
      if (this.canvas) {
        this.canvas.addEventListener(
          "wheel",
          (e) => {
            if (!this.chart || this.liveActive) return;
            e.preventDefault();
            const delta = (e.deltaY > 0 ? -1 : 1) * (e.shiftKey ? 0.04 : 0.16);
            this.seekTo(this.currentTime + delta);
          },
          { passive: false }
        );
        this.canvas.addEventListener("dblclick", () => {
          if (!this.liveActive) this.toggleOfflinePlay();
        });
      }

      // Timeline scrubber drag
      if (this.scrubCanvas) {
        const scrubFromEvent = (ev) => {
          if (!this.chart || this.liveActive) return;
          const rect = this.scrubCanvas.getBoundingClientRect();
          const ratio = Math.max(0, Math.min(1, (ev.clientX - rect.left) / Math.max(1, rect.width)));
          this.seekTo(ratio * this.chart.duration_s);
        };
        this.scrubCanvas.addEventListener("mousedown", (ev) => {
          if (this.liveActive) return;
          this.isScrubbing = true;
          scrubFromEvent(ev);
        });
        window.addEventListener("mousemove", (ev) => {
          if (this.isScrubbing) scrubFromEvent(ev);
        });
        window.addEventListener("mouseup", () => {
          this.isScrubbing = false;
        });
      }

      // Spacebar play/pause when simulator tab is active & not typing in an input
      window.addEventListener("keydown", (ev) => {
        if (!this.isVisible || this.liveActive) return;
        const tag = (ev.target && ev.target.tagName) || "";
        if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return;
        if (ev.code === "Space") {
          ev.preventDefault();
          this.toggleOfflinePlay();
        } else if (ev.code === "ArrowLeft") {
          ev.preventDefault();
          this.seekTo(this.currentTime - (ev.shiftKey ? 0.05 : 1.0));
        } else if (ev.code === "ArrowRight") {
          ev.preventDefault();
          this.seekTo(this.currentTime + (ev.shiftKey ? 0.05 : 1.0));
        }
      });
    }

    setTheaterMode(on) {
      this.theaterMode = !!on;
      const app = document.querySelector(".app");
      if (app) app.classList.toggle("sim-theater", this.theaterMode);
      const btn = document.getElementById("simTheaterBtn");
      if (btn) {
        btn.classList.toggle("active", this.theaterMode);
        btn.textContent = this.theaterMode ? "🗗 还原" : "⛶ 大屏";
      }
      setTimeout(() => this._resizeCanvases(), 30);
    }

    setVisible(visible) {
      this.isVisible = !!visible;
      if (!this.isVisible && this.theaterMode) {
        this.setTheaterMode(false);
      }
      if (this.isVisible) {
        this._resizeCanvases();
      }
    }

    _setupResize() {
      if (typeof ResizeObserver !== "undefined" && this.canvas && this.canvas.parentElement) {
        const ro = new ResizeObserver(() => this._resizeCanvases());
        ro.observe(this.canvas.parentElement);
      }
      window.addEventListener("resize", () => this._resizeCanvases());
    }

    _resizeCanvases() {
      const dpr = Math.min(2, window.devicePixelRatio || 1);
      if (this.canvas && this.canvas.parentElement) {
        const rect = this.canvas.parentElement.getBoundingClientRect();
        if (rect.width > 10 && rect.height > 10) {
          const w = Math.round(rect.width * dpr);
          const h = Math.round(rect.height * dpr);
          if (this.canvas.width !== w || this.canvas.height !== h) {
            this.canvas.width = w;
            this.canvas.height = h;
          }
        }
      }
      if (this.scrubCanvas && this.scrubCanvas.parentElement) {
        const rect = this.scrubCanvas.parentElement.getBoundingClientRect();
        if (rect.width > 10 && rect.height > 8) {
          const w = Math.round(rect.width * dpr);
          const h = Math.round(rect.height * dpr);
          if (this.scrubCanvas.width !== w || this.scrubCanvas.height !== h) {
            this.scrubCanvas.width = w;
            this.scrubCanvas.height = h;
          }
        }
      }
    }

    toggleOfflinePlay() {
      if (this.liveActive || !this.chart) return;
      if (!this.offlinePlaying && this.currentTime >= this.chart.duration_s - 0.05) {
        this.currentTime = 0;
        this.prevFrameTime = 0;
      }
      this.offlinePlaying = !this.offlinePlaying;
      this.lastRafMs = performance.now();
      this._updatePlayBtn();
    }

    seekTo(sec) {
      if (!this.chart) return;
      const clamped = Math.max(0, Math.min(this.chart.duration_s, sec));
      this.currentTime = clamped;
      this.prevFrameTime = clamped;
      this.hitBursts.length = 0;
      this.laneFlash.fill(0);
    }

    _updatePlayBtn() {
      const btn = document.getElementById("simPlayBtn");
      if (!btn) return;
      if (this.liveActive) {
        btn.disabled = true;
        btn.textContent = "● 同步中";
      } else {
        btn.disabled = false;
        btn.textContent = this.offlinePlaying ? "⏸ 暂停" : "▶ 模拟";
      }
    }

    async loadChart(musicId, difficulty, forceReload = false) {
      if (!musicId) return;
      const diff = (difficulty || "master").toLowerCase();
      const key = `${musicId}:${diff}:${this.showTouches ? 1 : 0}`;
      if (!forceReload && (this.loadedKey === key || this.loadingKey === key)) {
        return;
      }
      this.loadingKey = key;
      const seq = ++this.loadSeq;
      const statusEl = document.getElementById("simLoadHint");
      if (statusEl) {
        statusEl.textContent = `正在加载谱面 #${musicId} (${diff.toUpperCase()})...`;
        statusEl.style.display = "flex";
      }

      try {
        const url = `/api/chart?music_id=${encodeURIComponent(musicId)}&difficulty=${encodeURIComponent(diff)}&touches=${this.showTouches ? 1 : 0}`;
        const r = await fetch(url);
        const data = await r.json();
        if (seq !== this.loadSeq) return;
        if (!data || !data.ok) {
          if (statusEl) statusEl.textContent = `加载失败: ${(data && data.error) || "未知错误"}`;
          this.loadingKey = "";
          return;
        }
        const sameSong = this.chart && this.chart.music_id === data.music_id && this.chart.difficulty === data.difficulty;
        this.chart = data;
        this.loadedKey = key;
        this.loadingKey = "";
        this._buildSimLines();

        if (!sameSong && !this.liveActive) {
          this.offlinePlaying = false;
          this.currentTime = this.liveWaiting ? Math.max(0, (data.first_note_s || 0) - 0.8) : 0.0;
          this.prevFrameTime = this.currentTime;
          this.hitBursts.length = 0;
          this.laneFlash.fill(0);
          this._updatePlayBtn();
        }
        if (statusEl) statusEl.style.display = "none";
        this._updateHeaderMeta();
      } catch (err) {
        if (seq === this.loadSeq) {
          this.loadingKey = "";
          if (statusEl) statusEl.textContent = `加载异常: ${err}`;
        }
      }
    }

    _buildSimLines() {
      // Precompute simultaneous-note horizontal connectors (authentic PJSK sim lines)
      const c = this.chart;
      if (!c) {
        this.simLines = [];
        return;
      }
      const events = [];
      for (const n of c.taps) {
        events.push([n[0], n[1], n[2] + n[3] * 0.5]);
      }
      for (const s of c.slides) {
        const p0 = s.pts[0];
        if (p0 && p0[4] === KIND_START) {
          events.push([p0[0], p0[1], p0[2] + p0[3] * 0.5]);
        }
        const p1 = s.pts[s.pts.length - 1];
        if (p1 && p1[4] === KIND_END && p1[7] > 0) {
          events.push([p1[0], p1[1], p1[2] + p1[3] * 0.5]);
        }
      }
      events.sort((a, b) => a[0] - b[0]);

      const lines = [];
      let i = 0;
      while (i < events.length) {
        let j = i + 1;
        let minC = events[i][2];
        let maxC = events[i][2];
        while (j < events.length && events[j][0] - events[i][0] <= 0.0025) {
          if (events[j][2] < minC) minC = events[j][2];
          if (events[j][2] > maxC) maxC = events[j][2];
          j++;
        }
        if (j - i >= 2 && maxC - minC >= 0.4) {
          lines.push({ t: events[i][0], st: events[i][1], l: minC, r: maxC });
        }
        i = j;
      }
      this.simLines = lines;
    }

    _updateHeaderMeta() {
      const c = this.chart;
      const miniTitle = document.getElementById("simMiniTitle");
      if (miniTitle && c) {
        const lvText = c.level_label || (c.level ? `${c.level}${c.is_plus ? "+" : ""}` : "");
        const lv = lvText ? ` Lv.${lvText}` : "";
        miniTitle.textContent = `[${c.music_id}] ${c.title} · ${c.difficulty.toUpperCase()}${lv}`;
      }
    }

    onAppState(s) {
      if (!s) return;
      const clk = s.sim_clock;
      const isPlaying = !!(clk && clk.active);
      const isWaiting = !isPlaying && s.status === "waiting";
      const prevActive = this.liveActive;

      this.liveWaiting = isWaiting;

      if (isPlaying) {
        this.liveActive = true;
        this.offlinePlaying = false;
        this.liveMusicId = clk.music_id;
        this.liveDifficulty = clk.difficulty;
        this._applyClockSample(clk, performance.now(), 2.0);
        this.loadChart(clk.music_id, clk.difficulty);
        this._ensureFastClockPoll(true);

        if (!prevActive && this.autoFollow && typeof window.switchAppTab === "function") {
          window.switchAppTab("sim");
        }
      } else {
        if (prevActive) {
          this.liveActive = false;
          this._ensureFastClockPoll(false);
        }
        if (isWaiting && s.selected_music) {
          const targetMid = s.selected_music.id;
          const targetDiff = s.active_difficulty || "master";
          this.loadChart(targetMid, targetDiff);
          if (this.chart && this.chart.music_id === targetMid && !this.offlinePlaying) {
            this.currentTime = Math.max(0, (this.chart.first_note_s || 0) - 0.8);
            this.prevFrameTime = this.currentTime;
          }
          this._ensureFastClockPoll(true);
        } else {
          this._ensureFastClockPoll(false);
          if (this.isVisible && s.selected_music && !this.chart) {
            this.loadChart(s.selected_music.id, s.active_difficulty || "master");
          }
        }
      }

      this._updatePlayBtn();
      this._updateSyncBadge(s.status_label);
    }

    onSongSelectionChanged(musicId, difficulty) {
      if (this.liveActive) return;
      if (this.isVisible || this.chart) {
        this.loadChart(musicId, difficulty);
      }
    }

    _updateSyncBadge(statusLabel) {
      const badge = document.getElementById("simSyncBadge");
      if (!badge) return;
      if (this.liveActive) {
        badge.className = "sim-badge live";
        badge.textContent = "● 实机同步中";
      } else if (this.liveWaiting) {
        badge.className = "sim-badge waiting";
        badge.textContent = `⏳ ${statusLabel || "等待首音触发"}`;
      } else if (this.offlinePlaying) {
        badge.className = "sim-badge offline-play";
        badge.textContent = `▶ 离线模拟 ${this.playbackRate}×`;
      } else {
        badge.className = "sim-badge idle";
        badge.textContent = "◉ 离线预览";
      }
    }

    _ensureFastClockPoll(enable) {
      if (enable) {
        if (this.livePollTimer) return;
        this.livePollTimer = setInterval(() => this._pollFastClock(), 260);
      } else {
        if (this.livePollTimer) {
          clearInterval(this.livePollTimer);
          this.livePollTimer = null;
        }
      }
    }

    async _pollFastClock() {
      if (this.livePollInFlight) return;
      this.livePollInFlight = true;
      const t0 = performance.now();
      try {
        const r = await fetch("/api/sim_clock");
        const clk = await r.json();
        const t1 = performance.now();
        const rtt = Math.max(0, t1 - t0);
        if (clk && clk.active) {
          const wasActive = this.liveActive;
          this.liveActive = true;
          this.liveWaiting = false;
          this.offlinePlaying = false;
          const switchedSong =
            this.liveMusicId !== clk.music_id || this.liveDifficulty !== clk.difficulty;
          this.liveMusicId = clk.music_id;
          this.liveDifficulty = clk.difficulty;
          this._applyClockSample(clk, t1, rtt, !wasActive || switchedSong);
          if (switchedSong || !this.chart || this.chart.music_id !== clk.music_id || this.chart.difficulty !== clk.difficulty) {
            this.loadChart(clk.music_id, clk.difficulty);
          }
          if (!wasActive && this.autoFollow && typeof window.switchAppTab === "function") {
            window.switchAppTab("sim");
          }
          this._updatePlayBtn();
          this._updateSyncBadge();
        } else if (this.liveActive) {
          this.liveActive = false;
          this._updatePlayBtn();
          this._updateSyncBadge();
        }
      } catch (e) {
      } finally {
        this.livePollInFlight = false;
      }
    }

    _applyClockSample(clk, recvPerfMs, rttMs, forceSnap = false) {
      const samplePerf = recvPerfMs - rttMs * 0.5;
      const sampleChartS = clk.chart_s || 0;
      if (forceSnap || this.liveAnchorPerfMs === 0) {
        this.liveAnchorPerfMs = samplePerf;
        this.liveAnchorChartS = sampleChartS;
        this.currentTime = sampleChartS;
        this.prevFrameTime = sampleChartS;
        return;
      }
      const predicted = this.liveAnchorChartS + (samplePerf - this.liveAnchorPerfMs) / 1000.0;
      const err = sampleChartS - predicted;
      if (Math.abs(err) > 0.045) {
        this.liveAnchorPerfMs = samplePerf;
        this.liveAnchorChartS = sampleChartS;
      } else {
        // Gentle phase-locked nudge to prevent any visible stutter
        this.liveAnchorChartS += err * 0.35;
      }
    }

    scaledTimeAt(t) {
      const c = this.chart;
      if (!c || !c.time_scales || !c.time_scales.length) return t;
      const segs = c.time_scales;
      if (segs.length === 1 || t <= segs[0][0]) {
        return segs[0][2] + (t - segs[0][0]) * segs[0][1];
      }
      let lo = 0;
      let hi = segs.length - 1;
      while (lo < hi) {
        const mid = (lo + hi + 1) >> 1;
        if (segs[mid][0] <= t) lo = mid;
        else hi = mid - 1;
      }
      return segs[lo][2] + (t - segs[lo][0]) * segs[lo][1];
    }

    timeScaleAt(t) {
      const c = this.chart;
      if (!c || !c.time_scales || !c.time_scales.length) return 1.0;
      const segs = c.time_scales;
      if (segs.length === 1 || t <= segs[0][0]) return segs[0][1];
      let lo = 0;
      let hi = segs.length - 1;
      while (lo < hi) {
        const mid = (lo + hi + 1) >> 1;
        if (segs[mid][0] <= t) lo = mid;
        else hi = mid - 1;
      }
      return segs[lo][1];
    }

    bpmAt(t) {
      const c = this.chart;
      if (!c || !c.bpm_changes || !c.bpm_changes.length) return 120;
      const arr = c.bpm_changes;
      let lo = 0;
      let hi = arr.length - 1;
      while (lo < hi) {
        const mid = (lo + hi + 1) >> 1;
        if (arr[mid][0] <= t) lo = mid;
        else hi = mid - 1;
      }
      return arr[lo][1];
    }

    measureAt(t) {
      const c = this.chart;
      if (!c || !c.measures || !c.measures.length) return 0;
      const arr = c.measures;
      let lo = 0;
      let hi = arr.length - 1;
      while (lo < hi) {
        const mid = (lo + hi + 1) >> 1;
        if (arr[mid][0] <= t) lo = mid;
        else hi = mid - 1;
      }
      return arr[lo][2];
    }

    comboAt(t) {
      const c = this.chart;
      if (!c || !c.combo_times || !c.combo_times.length) return 0;
      return upperBound(c.combo_times, t);
    }

    _mapLane(lane, width) {
      if (!this.mirror) return [lane, lane + width];
      return [12 - (lane + width), 12 - lane];
    }

    _triggerEffectsBetween(tPrev, tNow, nowMs) {
      const c = this.chart;
      if (!c || tNow <= tPrev || tNow - tPrev > 0.25) return;

      const isOffline = !this.liveActive && this.offlinePlaying;

      // Scan taps crossed in (tPrev, tNow]
      const taps = c.taps;
      // Binary search first tap > tPrev
      let lo = 0;
      let hi = taps.length;
      while (lo < hi) {
        const mid = (lo + hi) >> 1;
        if (taps[mid][0] <= tPrev) lo = mid + 1;
        else hi = mid;
      }
      for (let i = lo; i < taps.length; i++) {
        const n = taps[i];
        if (n[0] > tNow) break;
        const isCrit = (n[4] & 1) !== 0;
        const flick = n[5];
        const color = isCrit ? "#fbbf24" : flick > 0 ? "#f472b6" : "#38bdf8";
        const [l, r] = this._mapLane(n[2], n[3]);
        this._spawnHit(l, r, color, flick, nowMs);
        if (isOffline) {
          this.sfx.play(flick > 0 ? "flick" : isCrit ? "crit" : "tap");
        }
      }

      // Scan slide points crossed in (tPrev, tNow]
      for (let i = 0; i < c.slides.length; i++) {
        const s = c.slides[i];
        if (s.t1 < tPrev) continue;
        if (s.t0 > tNow) break;
        const pts = s.pts;
        for (let k = 0; k < pts.length; k++) {
          const p = pts[k];
          if (p[0] <= tPrev || p[0] > tNow) continue;
          const kind = p[4];
          if (kind === KIND_STEP || kind === KIND_IGNORE) continue;
          const isCrit = s.c === 1 || (p[6] & 1) !== 0;
          const flick = p[7];
          const color = isCrit ? "#fbbf24" : flick > 0 ? "#f472b6" : "#34d399";
          const [l, r] = this._mapLane(p[2], p[3]);
          this._spawnHit(l, r, color, flick, nowMs);
          if (isOffline) {
            if (kind === KIND_TICK || kind === KIND_ATTACH) this.sfx.play("tick");
            else if (flick > 0) this.sfx.play("flick");
            else if (isCrit) this.sfx.play("crit");
            else this.sfx.play("tap");
          }
        }
      }
    }

    _spawnHit(l, r, color, flick, nowMs) {
      const i0 = Math.max(0, Math.floor(l));
      const i1 = Math.min(11, Math.ceil(r) - 1);
      for (let lane = i0; lane <= i1; lane++) {
        this.laneFlash[lane] = 1.0;
        this.laneFlashColor[lane] = color;
      }
      this.hitBursts.push({
        l,
        r,
        color,
        flick,
        bornMs: nowMs,
      });
      if (this.hitBursts.length > 48) {
        this.hitBursts.splice(0, this.hitBursts.length - 48);
      }
    }

    _startLoop() {
      const tick = (nowMs) => {
        requestAnimationFrame(tick);
        const dtMs = this.lastRafMs ? Math.min(60, nowMs - this.lastRafMs) : 16.67;
        this.lastRafMs = nowMs;

        // Advance simulation clock
        if (this.liveActive) {
          const liveT = this.liveAnchorChartS + (nowMs - this.liveAnchorPerfMs) / 1000.0;
          this.currentTime = Math.max(0, liveT);
          if (this.chart && this.currentTime > this.chart.duration_s + 2.0) {
            this.currentTime = this.chart.duration_s + 2.0;
          }
        } else if (this.offlinePlaying && this.chart) {
          this.currentTime += (dtMs / 1000.0) * this.playbackRate;
          if (this.currentTime >= this.chart.duration_s) {
            this.currentTime = this.chart.duration_s;
            this.offlinePlaying = false;
            this._updatePlayBtn();
            this._updateSyncBadge();
          }
        }

        // Decay lane flashes
        const decay = dtMs / 150.0;
        for (let i = 0; i < 12; i++) {
          if (this.laneFlash[i] > 0) {
            this.laneFlash[i] = Math.max(0, this.laneFlash[i] - decay);
          }
        }

        if (this.isVisible) {
          if (this.liveActive || this.offlinePlaying) {
            this._triggerEffectsBetween(this.prevFrameTime, this.currentTime, nowMs);
          }
          this.prevFrameTime = this.currentTime;
          this._render(nowMs);
          this._renderScrubber();
          this._updateReadouts();
        } else {
          this.prevFrameTime = this.currentTime;
        }
      };
      requestAnimationFrame(tick);
    }

    _updateReadouts() {
      const c = this.chart;
      const cur = this.currentTime;
      const total = c ? c.last_note_s : 0;
      const pct = total > 0 ? Math.min(100, Math.round((cur / total) * 100)) : 0;
      const timeEl = document.getElementById("simTimeText");
      if (timeEl) {
        timeEl.textContent = `${formatTime(cur)} / ${formatTime(total)} (${pct}%)`;
      }
      const miniProg = document.getElementById("simMiniProg");
      if (miniProg) {
        miniProg.textContent = `${formatTime(cur)} / ${formatTime(total)} · ${pct}%`;
      }
    }

    // =========================================================================
    // Projection Helpers
    // =========================================================================

    _makeProjection(W, H, curTime, stNow) {
      const noteDuration = 5.56 / Math.max(4.0, this.noteSpeed);
      if (this.viewMode === "3d") {
        const yJudge = H * 0.855;
        const yTop = H * 0.085;
        const yVanish = H * -0.048;
        const halfW = Math.min(W * 0.435, H * 0.68);
        const cx = W * 0.5;
        const minA = (yTop - yVanish) / (yJudge - yVanish);
        const maxA = 1.15;

        const approachFromST = (st) => {
          const u = -(st - stNow) / noteDuration;
          if (u < -1.35) return -1;
          if (u > 0.12) return 99;
          return Math.pow(1.06, 45.0 * u);
        };
        const yOfA = (a) => yVanish + (yJudge - yVanish) * a;
        const xOfLaneA = (lane, a) => cx + ((lane - 6.0) / 6.0) * halfW * a;

        return {
          mode: "3d",
          W, H, cx, halfW, yJudge, yTop, yVanish, minA, maxA, noteDuration,
          project: (t, st) => {
            const a = approachFromST(st);
            return { a, y: yOfA(a), vis: a >= minA * 0.88 && a <= maxA };
          },
          xAt: xOfLaneA,
          yOfA,
        };
      } else {
        const yJudge = H * 0.86;
        const yTop = H * 0.05;
        const spanSec = 11.8 / Math.max(4.0, this.noteSpeed);
        const laneW = Math.min(W * 0.64, H * 0.82, 460);
        const halfW = laneW * 0.5;
        const cx = W * 0.5;

        return {
          mode: "2d",
          W, H, cx, halfW, yJudge, yTop, minA: 1.0, maxA: 1.0, spanSec, noteDuration,
          project: (t /*, st */) => {
            const dt = t - curTime;
            const y = yJudge - (dt / spanSec) * (yJudge - yTop);
            return { a: 1.0, y, vis: y >= yTop - 16 && y <= H + 20 };
          },
          xAt: (lane /*, a */) => cx + ((lane - 6.0) / 6.0) * halfW,
          yOfA: () => yJudge,
        };
      }
    }

    // =========================================================================
    // Main Canvas Renderer
    // =========================================================================

    _render(nowMs) {
      const ctx = this.ctx;
      const cv = this.canvas;
      if (!ctx || !cv || cv.width < 10 || cv.height < 10) return;

      const W = cv.width;
      const H = cv.height;
      const dpr = Math.min(2, window.devicePixelRatio || 1);

      ctx.clearRect(0, 0, W, H);

      // Deep stage backdrop
      const bg = ctx.createLinearGradient(0, 0, 0, H);
      bg.addColorStop(0, "#080b14");
      bg.addColorStop(0.55, "#0d1222");
      bg.addColorStop(1, "#13172b");
      ctx.fillStyle = bg;
      ctx.fillRect(0, 0, W, H);

      // Subtle atmospheric aurora glow
      const glow = ctx.createRadialGradient(W * 0.5, H * 0.25, 10, W * 0.5, H * 0.35, W * 0.55);
      glow.addColorStop(0, "rgba(57, 197, 187, 0.11)");
      glow.addColorStop(0.5, "rgba(129, 140, 248, 0.06)");
      glow.addColorStop(1, "rgba(0, 0, 0, 0)");
      ctx.fillStyle = glow;
      ctx.fillRect(0, 0, W, H);

      const c = this.chart;
      const curTime = this.currentTime;
      const stNow = c ? this.scaledTimeAt(curTime) : curTime;
      const proj = this._makeProjection(W, H, curTime, stNow);

      this._drawHighway(ctx, proj, dpr);

      if (!c) {
        ctx.fillStyle = "rgba(142, 150, 181, 0.85)";
        ctx.font = `600 ${13 * dpr}px -apple-system, "PingFang SC", sans-serif`;
        ctx.textAlign = "center";
        ctx.fillText("选择任意曲目或开始打歌即可同步查看谱面", W * 0.5, H * 0.48);
        return;
      }

      // 1. Measure barlines & labels
      this._drawMeasures(ctx, proj, c, dpr);

      // 2. Ch9 decorative guide ribbons
      if (c.guides && c.guides.length) {
        this._drawGuides(ctx, proj, c, curTime, stNow, dpr);
      }

      // 3. Ch3 playable slide ribbons
      this._drawSlides(ctx, proj, c, curTime, stNow, dpr);

      // 4. Simultaneous note horizontal connectors
      this._drawSimLines(ctx, proj, dpr);

      // 5. Slide endpoints & visible ticks
      this._drawSlideCapsAndTicks(ctx, proj, c, curTime, dpr);

      // 6. Tap / Critical / Trace / Flick notes
      this._drawTaps(ctx, proj, c, curTime, dpr);

      // 7. Active slide hold capsules on judgment line
      this._drawActiveSlideHolds(ctx, proj, c, curTime, nowMs, dpr);

      // 8. Hit burst rings on judgment line
      this._drawHitBursts(ctx, proj, nowMs, dpr);

      // 9. Optional AI 10-finger touch overlay
      if (this.showTouches && c.touch_segments) {
        this._drawAITouches(ctx, proj, c.touch_segments, curTime, dpr);
      }

      // 10. HUD Overlay (Combo, BPM, TimeScale, Measure)
      this._drawHUD(ctx, W, H, c, curTime, nowMs, dpr);
    }

    _drawHighway(ctx, proj, dpr) {
      const { yJudge, yTop, minA, xAt } = proj;
      const aTop = proj.mode === "3d" ? minA : 1.0;
      const aBot = proj.mode === "3d" ? 1.14 : 1.0;
      const yBot = proj.mode === "3d" ? proj.yOfA(aBot) : proj.H;

      const tl = xAt(0, aTop);
      const tr = xAt(12, aTop);
      const bl = xAt(0, aBot);
      const br = xAt(12, aBot);

      // Highway surface fill
      ctx.save();
      ctx.beginPath();
      ctx.moveTo(tl, yTop);
      ctx.lineTo(tr, yTop);
      ctx.lineTo(br, yBot);
      ctx.lineTo(bl, yBot);
      ctx.closePath();
      const surfGrad = ctx.createLinearGradient(0, yTop, 0, yBot);
      surfGrad.addColorStop(0, "rgba(10, 14, 28, 0.72)");
      surfGrad.addColorStop(0.75, "rgba(15, 20, 38, 0.92)");
      surfGrad.addColorStop(1, "rgba(18, 22, 42, 0.96)");
      ctx.fillStyle = surfGrad;
      ctx.fill();

      // Subtle alternating 2-lane tint (PJSK 6-column visual cadence)
      for (let i = 0; i < 12; i += 2) {
        if ((i / 2) % 2 === 1) {
          ctx.beginPath();
          ctx.moveTo(xAt(i, aTop), yTop);
          ctx.lineTo(xAt(i + 2, aTop), yTop);
          ctx.lineTo(xAt(i + 2, aBot), yBot);
          ctx.lineTo(xAt(i, aBot), yBot);
          ctx.closePath();
          ctx.fillStyle = "rgba(255, 255, 255, 0.018)";
          ctx.fill();
        }
      }

      // Per-lane hit flash beams
      for (let lane = 0; lane < 12; lane++) {
        const f = this.laneFlash[lane];
        if (f <= 0.01) continue;
        const grad = ctx.createLinearGradient(0, yJudge, 0, yTop + (yJudge - yTop) * 0.28);
        grad.addColorStop(0, this._withAlpha(this.laneFlashColor[lane], 0.34 * f));
        grad.addColorStop(1, "rgba(0,0,0,0)");
        ctx.beginPath();
        ctx.moveTo(xAt(lane, aTop), yTop);
        ctx.lineTo(xAt(lane + 1, aTop), yTop);
        ctx.lineTo(xAt(lane + 1, 1.0), yJudge);
        ctx.lineTo(xAt(lane, 1.0), yJudge);
        ctx.closePath();
        ctx.fillStyle = grad;
        ctx.fill();
      }

      // 12 lane dividers
      for (let i = 0; i <= 12; i++) {
        const isEdge = i === 0 || i === 12;
        const isMajor = i % 2 === 0;
        ctx.beginPath();
        ctx.moveTo(xAt(i, aTop), yTop);
        ctx.lineTo(xAt(i, aBot), yBot);
        if (isEdge) {
          ctx.strokeStyle = "rgba(57, 197, 187, 0.62)";
          ctx.lineWidth = 2.0 * dpr;
        } else if (isMajor) {
          ctx.strokeStyle = "rgba(148, 163, 214, 0.22)";
          ctx.lineWidth = 1.0 * dpr;
        } else {
          ctx.strokeStyle = "rgba(148, 163, 214, 0.09)";
          ctx.lineWidth = 0.8 * dpr;
        }
        ctx.stroke();
      }

      // Judgment bar (iconic PJSK luminous cyan-purple line)
      const jl = xAt(0, 1.0);
      const jr = xAt(12, 1.0);
      const jGrad = ctx.createLinearGradient(jl, 0, jr, 0);
      jGrad.addColorStop(0, "rgba(57, 197, 187, 0.85)");
      jGrad.addColorStop(0.25, "rgba(167, 139, 250, 0.95)");
      jGrad.addColorStop(0.5, "rgba(244, 114, 182, 0.98)");
      jGrad.addColorStop(0.75, "rgba(167, 139, 250, 0.95)");
      jGrad.addColorStop(1, "rgba(57, 197, 187, 0.85)");

      // Outer glow bar
      ctx.fillStyle = "rgba(192, 132, 252, 0.16)";
      ctx.fillRect(jl, yJudge - 5.5 * dpr, jr - jl, 11 * dpr);

      // Core line
      ctx.strokeStyle = jGrad;
      ctx.lineWidth = 2.8 * dpr;
      ctx.beginPath();
      ctx.moveTo(jl, yJudge);
      ctx.lineTo(jr, yJudge);
      ctx.stroke();

      // Subtle lane index ticks below judgment line
      ctx.fillStyle = "rgba(142, 150, 181, 0.38)";
      ctx.font = `600 ${8.5 * dpr}px "SF Mono", Menlo, monospace`;
      ctx.textAlign = "center";
      for (let i = 0; i < 12; i++) {
        const cx = xAt(i + 0.5, 1.05);
        const yLbl = proj.mode === "3d" ? proj.yOfA(1.065) : yJudge + 14 * dpr;
        ctx.fillText(String(i + 1), cx, yLbl);
      }

      ctx.restore();
    }

    _drawMeasures(ctx, proj, chart, dpr) {
      const measures = chart.measures;
      if (!measures || !measures.length) return;

      ctx.save();
      ctx.font = `600 ${9.5 * dpr}px "SF Mono", Menlo, monospace`;
      ctx.textAlign = "right";
      ctx.textBaseline = "middle";

      for (let i = 0; i < measures.length; i++) {
        const m = measures[i];
        const p = proj.project(m[0], m[1]);
        if (!p.vis || p.y > proj.yJudge + 4) continue;
        const xl = proj.xAt(0, p.a);
        const xr = proj.xAt(12, p.a);
        const alpha = proj.mode === "3d" ? Math.min(0.45, Math.max(0.08, p.a * 0.42)) : 0.25;
        ctx.strokeStyle = `rgba(148, 163, 214, ${alpha.toFixed(3)})`;
        ctx.lineWidth = Math.max(0.7, (proj.mode === "3d" ? p.a : 1) * 1.1) * dpr;
        ctx.beginPath();
        ctx.moveTo(xl, p.y);
        ctx.lineTo(xr, p.y);
        ctx.stroke();

        if (p.a > 0.24) {
          ctx.fillStyle = `rgba(148, 163, 214, ${(alpha * 1.45).toFixed(3)})`;
          ctx.fillText(`M${m[2]}`, xl - 6 * dpr, p.y);
        }
      }
      ctx.restore();
    }

    _drawRibbonSegment(ctx, proj, t0, st0, l0, w0, t1, st1, l1, w1, ease, curTime, fillStyle, strokeStyle, dpr) {
      if (t1 < curTime - 0.04) return;
      const dtTotal = t1 - t0;
      if (dtTotal <= 1e-6) return;

      // Clip the start of an active segment to curTime so the slide stops cleanly at the judgment line
      const clipStart = t0 < curTime ? curTime : t0;
      if (clipStart >= t1) return;

      const steps = ease === EASE_LINEAR && proj.mode === "2d"
        ? 1
        : Math.max(3, Math.min(22, Math.ceil((t1 - clipStart) * (ease === EASE_LINEAR ? 24 : 42))));

      const leftPts = [];
      const rightPts = [];

      for (let s = 0; s <= steps; s++) {
        const frac = s / steps;
        const ts = clipStart + (t1 - clipStart) * frac;
        const ratio = (ts - t0) / dtTotal;
        const uEase = applyEase(ratio, ease);
        const rawL = l0 + (l1 - l0) * uEase;
        const rawR = (l0 + w0) + ((l1 + w1) - (l0 + w0)) * uEase;
        const [ml, mr] = this._mapLane(rawL, rawR - rawL);

        const stS = this.scaledTimeAt(ts);
        const p = proj.project(ts, stS);
        if (proj.mode === "3d") {
          if (p.a < proj.minA * 0.72) continue;
          const clampedA = Math.min(1.0, Math.max(proj.minA, p.a));
          const y = proj.yOfA(clampedA);
          leftPts.push([proj.xAt(ml, clampedA), y]);
          rightPts.push([proj.xAt(mr, clampedA), y]);
        } else {
          if (p.y < proj.yTop - 8) continue;
          const y = Math.min(proj.yJudge, Math.max(proj.yTop, p.y));
          leftPts.push([proj.xAt(ml, 1.0), y]);
          rightPts.push([proj.xAt(mr, 1.0), y]);
        }
      }

      if (leftPts.length < 2) return;

      ctx.beginPath();
      ctx.moveTo(leftPts[0][0], leftPts[0][1]);
      for (let i = 1; i < leftPts.length; i++) ctx.lineTo(leftPts[i][0], leftPts[i][1]);
      for (let i = rightPts.length - 1; i >= 0; i--) ctx.lineTo(rightPts[i][0], rightPts[i][1]);
      ctx.closePath();

      ctx.fillStyle = fillStyle;
      ctx.fill();

      if (strokeStyle) {
        ctx.strokeStyle = strokeStyle;
        ctx.lineWidth = 1.2 * dpr;
        ctx.beginPath();
        ctx.moveTo(leftPts[0][0], leftPts[0][1]);
        for (let i = 1; i < leftPts.length; i++) ctx.lineTo(leftPts[i][0], leftPts[i][1]);
        ctx.moveTo(rightPts[0][0], rightPts[0][1]);
        for (let i = 1; i < rightPts.length; i++) ctx.lineTo(rightPts[i][0], rightPts[i][1]);
        ctx.stroke();
      }
    }

    _drawGuides(ctx, proj, chart, curTime, stNow, dpr) {
      const guides = chart.guides;
      const horizonT = curTime + Math.max(2.5, proj.noteDuration * 3.5);
      ctx.save();
      for (let i = 0; i < guides.length; i++) {
        const g = guides[i];
        if (g.t1 < curTime - 0.05) continue;
        if (g.t0 > horizonT) break;
        const fill = g.c ? "rgba(251, 191, 36, 0.16)" : "rgba(52, 211, 153, 0.15)";
        const edge = g.c ? "rgba(254, 240, 138, 0.24)" : "rgba(110, 231, 183, 0.22)";
        const pts = g.pts;
        for (let k = 0; k < pts.length - 1; k++) {
          const a = pts[k];
          const b = pts[k + 1];
          this._drawRibbonSegment(
            ctx, proj,
            a[0], a[1], a[2], a[3],
            b[0], b[1], b[2], b[3],
            a[4], curTime, fill, edge, dpr
          );
        }
      }
      ctx.restore();
    }

    _drawSlides(ctx, proj, chart, curTime, stNow, dpr) {
      const slides = chart.slides;
      const horizonT = curTime + Math.max(2.8, proj.noteDuration * 4.0);
      ctx.save();
      for (let i = 0; i < slides.length; i++) {
        const s = slides[i];
        if (s.t1 < curTime - 0.05) continue;
        if (s.t0 > horizonT) break;

        // Extract geometric control points (exclude KIND_ATTACH)
        const geom = [];
        for (let k = 0; k < s.pts.length; k++) {
          if (s.pts[k][4] !== KIND_ATTACH) geom.push(s.pts[k]);
        }
        if (geom.length < 2) continue;

        const isCrit = s.c === 1;
        const fill = isCrit ? "rgba(251, 191, 36, 0.44)" : "rgba(52, 211, 153, 0.42)";
        const edge = isCrit ? "rgba(254, 240, 138, 0.85)" : "rgba(110, 231, 183, 0.82)";

        for (let k = 0; k < geom.length - 1; k++) {
          const a = geom[k];
          const b = geom[k + 1];
          this._drawRibbonSegment(
            ctx, proj,
            a[0], a[1], a[2], a[3],
            b[0], b[1], b[2], b[3],
            a[5], curTime, fill, edge, dpr
          );
        }
      }
      ctx.restore();
    }

    _drawSimLines(ctx, proj, dpr) {
      const lines = this.simLines;
      if (!lines || !lines.length) return;
      ctx.save();
      for (let i = 0; i < lines.length; i++) {
        const ln = lines[i];
        const p = proj.project(ln.t, ln.st);
        if (!p.vis || p.y > proj.yJudge + 2) continue;
        const [ml, mr] = this._mapLane(ln.l, ln.r - ln.l);
        const x1 = proj.xAt(ml, p.a);
        const x2 = proj.xAt(mr, p.a);
        ctx.strokeStyle = `rgba(255, 255, 255, ${(0.58 * Math.min(1, p.a + 0.15)).toFixed(2)})`;
        ctx.lineWidth = Math.max(1.2, 2.0 * p.a) * dpr;
        ctx.beginPath();
        ctx.moveTo(x1, p.y);
        ctx.lineTo(x2, p.y);
        ctx.stroke();
      }
      ctx.restore();
    }

    _drawNoteBar(ctx, proj, lane, width, p, isCrit, isTrace, flick, isSlideCap, dpr) {
      if (!p.vis) return;
      const [ml, mr] = this._mapLane(lane, width);
      const x1 = proj.xAt(ml, p.a) + 1.2 * p.a * dpr;
      const x2 = proj.xAt(mr, p.a) - 1.2 * p.a * dpr;
      const nw = Math.max(4 * dpr, x2 - x1);

      const baseH = proj.mode === "3d" ? 13.5 * p.a * dpr : 11.5 * dpr;
      const nh = isTrace ? Math.max(2.5 * dpr, baseH * 0.42) : Math.max(3.2 * dpr, baseH);
      const y = p.y;

      // Fade out slightly past judgment line
      let alpha = 1.0;
      if (y > proj.yJudge) {
        alpha = Math.max(0, 1 - (y - proj.yJudge) / (26 * dpr));
      }
      if (alpha <= 0.02) return;

      ctx.save();
      ctx.globalAlpha = alpha;

      // Pick authentic PJSK note palette
      let cTop, cBot, cStroke, cGlow;
      if (isCrit) {
        cTop = "#fef08a";
        cBot = "#f59e0b";
        cStroke = "#fffbeb";
        cGlow = "rgba(251, 191, 36, 0.65)";
      } else if (flick > 0) {
        cTop = "#fbcfe8";
        cBot = "#ec4899";
        cStroke = "#fdf2f8";
        cGlow = "rgba(244, 114, 182, 0.65)";
      } else if (isSlideCap || isTrace) {
        cTop = "#a7f3d0";
        cBot = "#10b981";
        cStroke = "#ecfdf5";
        cGlow = "rgba(52, 211, 153, 0.55)";
      } else {
        cTop = "#bae6fd";
        cBot = "#0ea5e9";
        cStroke = "#f0f9ff";
        cGlow = "rgba(56, 189, 248, 0.55)";
      }

      const r = Math.min(nh * 0.45, 5 * dpr);
      const grad = ctx.createLinearGradient(0, y - nh * 0.5, 0, y + nh * 0.5);
      grad.addColorStop(0, cTop);
      grad.addColorStop(1, cBot);

      ctx.shadowColor = cGlow;
      ctx.shadowBlur = (isTrace ? 5 : 9) * p.a * dpr;

      this._roundRect(ctx, x1, y - nh * 0.5, nw, nh, r);
      ctx.fillStyle = grad;
      ctx.fill();

      ctx.shadowBlur = 0;
      ctx.strokeStyle = cStroke;
      ctx.lineWidth = Math.max(0.8, 1.3 * p.a) * dpr;
      ctx.stroke();

      // Inner white specular highlight strip
      if (!isTrace && nh > 5 * dpr) {
        ctx.fillStyle = "rgba(255, 255, 255, 0.52)";
        ctx.fillRect(x1 + 3 * p.a * dpr, y - nh * 0.14, Math.max(1, nw - 6 * p.a * dpr), nh * 0.24);
      }

      // Trace center prism diamond
      if (isTrace) {
        const cx = (x1 + x2) * 0.5;
        const ds = Math.max(3.5, 6.2 * p.a) * dpr;
        ctx.beginPath();
        ctx.moveTo(cx, y - ds);
        ctx.lineTo(cx + ds * 1.15, y);
        ctx.lineTo(cx, y + ds);
        ctx.lineTo(cx - ds * 1.15, y);
        ctx.closePath();
        ctx.fillStyle = isCrit ? "#fef08a" : "#6ee7b7";
        ctx.fill();
        ctx.strokeStyle = "#ffffff";
        ctx.lineWidth = Math.max(0.9, 1.3 * p.a) * dpr;
        ctx.stroke();
      }

      // Flick directional 3D chevron arrow above the note
      if (flick > 0) {
        const cx = (x1 + x2) * 0.5;
        const aw = Math.min(nw * 0.52, 20 * p.a * dpr);
        const ah = Math.max(6 * dpr, 15 * p.a * dpr);
        const lift = nh * 0.6 + 2 * p.a * dpr;
        // Mirror flips left <-> right flick visually too!
        let dir = flick;
        if (this.mirror) {
          if (dir === 2) dir = 3;
          else if (dir === 3) dir = 2;
        }
        const tilt = dir === 2 ? -aw * 0.62 : dir === 3 ? aw * 0.62 : 0;

        ctx.beginPath();
        ctx.moveTo(cx + tilt, y - lift - ah);
        ctx.lineTo(cx + aw * 0.72 + tilt * 0.35, y - lift - ah * 0.15);
        ctx.lineTo(cx + tilt * 0.2, y - lift - ah * 0.42);
        ctx.lineTo(cx - aw * 0.72 + tilt * 0.35, y - lift - ah * 0.15);
        ctx.closePath();

        ctx.fillStyle = isCrit ? "#fde047" : "#f472b6";
        ctx.fill();
        ctx.strokeStyle = "#ffffff";
        ctx.lineWidth = Math.max(1.0, 1.4 * p.a) * dpr;
        ctx.stroke();
      }

      ctx.restore();
    }

    _drawTickDiamond(ctx, proj, lane, width, p, isCrit, dpr) {
      if (!p.vis || p.y > proj.yJudge + 2) return;
      const [ml, mr] = this._mapLane(lane, width);
      const cx = proj.xAt((ml + mr) * 0.5, p.a);
      const ds = Math.max(3.5, 7.2 * p.a) * dpr;

      ctx.save();
      ctx.beginPath();
      ctx.moveTo(cx, p.y - ds * 0.85);
      ctx.lineTo(cx + ds * 1.25, p.y);
      ctx.lineTo(cx, p.y + ds * 0.85);
      ctx.lineTo(cx - ds * 1.25, p.y);
      ctx.closePath();
      ctx.fillStyle = isCrit ? "#fde047" : "#34d399";
      ctx.fill();
      ctx.strokeStyle = "#ffffff";
      ctx.lineWidth = Math.max(1.0, 1.4 * p.a) * dpr;
      ctx.stroke();
      ctx.restore();
    }

    _drawSlideCapsAndTicks(ctx, proj, chart, curTime, dpr) {
      const slides = chart.slides;
      const horizonT = curTime + Math.max(2.8, proj.noteDuration * 4.0);
      for (let i = 0; i < slides.length; i++) {
        const s = slides[i];
        if (s.t1 < curTime - 0.1) continue;
        if (s.t0 > horizonT) break;
        const pts = s.pts;
        for (let k = 0; k < pts.length; k++) {
          const pt = pts[k];
          const kind = pt[4];
          if (kind === KIND_STEP || kind === KIND_IGNORE) continue;
          if (pt[0] < curTime - 0.08) continue;
          const p = proj.project(pt[0], pt[1]);
          if (!p.vis) continue;
          const isCrit = s.c === 1 || (pt[6] & 1) !== 0;
          const isTrace = (pt[6] & 2) !== 0;
          const flick = pt[7];

          if (kind === KIND_TICK || kind === KIND_ATTACH) {
            this._drawTickDiamond(ctx, proj, pt[2], pt[3], p, isCrit, dpr);
          } else {
            this._drawNoteBar(ctx, proj, pt[2], pt[3], p, isCrit, isTrace, flick, true, dpr);
          }
        }
      }
    }

    _drawTaps(ctx, proj, chart, curTime, dpr) {
      const taps = chart.taps;
      if (!taps || !taps.length) return;
      const minT = curTime - 0.08;
      const maxT = curTime + Math.max(2.6, proj.noteDuration * 3.8);

      // Binary search first tap >= minT
      let lo = 0;
      let hi = taps.length;
      while (lo < hi) {
        const mid = (lo + hi) >> 1;
        if (taps[mid][0] < minT) lo = mid + 1;
        else hi = mid;
      }

      // Draw far-to-near so closer notes sit cleanly on top
      const visible = [];
      for (let i = lo; i < taps.length; i++) {
        const n = taps[i];
        if (n[0] > maxT) break;
        const p = proj.project(n[0], n[1]);
        if (p.vis) visible.push([n, p]);
      }

      for (let i = visible.length - 1; i >= 0; i--) {
        const [n, p] = visible[i];
        const isCrit = (n[4] & 1) !== 0;
        const isTrace = (n[4] & 2) !== 0;
        const flick = n[5];
        this._drawNoteBar(ctx, proj, n[2], n[3], p, isCrit, isTrace, flick, false, dpr);
      }
    }

    _drawActiveSlideHolds(ctx, proj, chart, curTime, nowMs, dpr) {
      const slides = chart.slides;
      const pulse = 0.82 + 0.18 * Math.sin(nowMs * 0.025);
      ctx.save();
      for (let i = 0; i < slides.length; i++) {
        const s = slides[i];
        if (s.t1 < curTime) continue;
        if (s.t0 > curTime) break;

        // Interpolate slide bounds at curTime
        let lNow = s.pts[0][2];
        let rNow = lNow + s.pts[0][3];
        const geom = s.pts.filter((pt) => pt[4] !== KIND_ATTACH);
        for (let k = 0; k < geom.length - 1; k++) {
          const a = geom[k];
          const b = geom[k + 1];
          if (curTime >= a[0] && curTime <= b[0]) {
            const dt = b[0] - a[0];
            const ratio = dt > 1e-6 ? (curTime - a[0]) / dt : 1;
            const u = applyEase(ratio, a[5]);
            lNow = a[2] + (b[2] - a[2]) * u;
            rNow = (a[2] + a[3]) + ((b[2] + b[3]) - (a[2] + a[3])) * u;
            break;
          }
        }

        const [ml, mr] = this._mapLane(lNow, rNow - lNow);
        const x1 = proj.xAt(ml, 1.0);
        const x2 = proj.xAt(mr, 1.0);
        const cx = (x1 + x2) * 0.5;
        const y = proj.yJudge;
        const isCrit = s.c === 1;

        // Glowing active hold capsule
        ctx.shadowColor = isCrit ? "#fbbf24" : "#34d399";
        ctx.shadowBlur = 14 * dpr;
        ctx.fillStyle = isCrit ? "rgba(254, 240, 138, 0.92)" : "rgba(110, 231, 183, 0.92)";
        this._roundRect(ctx, x1, y - 5 * dpr, Math.max(6 * dpr, x2 - x1), 10 * dpr, 4 * dpr);
        ctx.fill();

        // Pulsing center ring
        ctx.shadowBlur = 0;
        ctx.strokeStyle = isCrit ? "rgba(254, 240, 138, 0.85)" : "rgba(167, 243, 208, 0.85)";
        ctx.lineWidth = 2.0 * dpr;
        ctx.beginPath();
        ctx.arc(cx, y, (10 + 5 * pulse) * dpr, 0, Math.PI * 2);
        ctx.stroke();
      }
      ctx.restore();
    }

    _drawHitBursts(ctx, proj, nowMs, dpr) {
      const lifeMs = 210;
      ctx.save();
      let writeIdx = 0;
      for (let i = 0; i < this.hitBursts.length; i++) {
        const b = this.hitBursts[i];
        const age = nowMs - b.bornMs;
        if (age > lifeMs) continue;
        this.hitBursts[writeIdx++] = b;

        const prog = age / lifeMs;
        const alpha = 1 - prog;
        const cx = proj.xAt((b.l + b.r) * 0.5, 1.0);
        const y = proj.yJudge;
        const rad = (10 + prog * 28) * dpr;

        ctx.strokeStyle = this._withAlpha(b.color, alpha * 0.9);
        ctx.lineWidth = (2.8 * (1 - prog * 0.6)) * dpr;
        ctx.beginPath();
        ctx.ellipse(cx, y, rad * 1.15, rad * 0.55, 0, 0, Math.PI * 2);
        ctx.stroke();

        if (b.flick > 0) {
          ctx.strokeStyle = this._withAlpha("#ffffff", alpha * 0.75);
          ctx.beginPath();
          ctx.moveTo(cx, y - prog * 26 * dpr);
          ctx.lineTo(cx, y - (8 + prog * 38) * dpr);
          ctx.stroke();
        }
      }
      this.hitBursts.length = writeIdx;
      ctx.restore();
    }

    _drawAITouches(ctx, proj, segments, curTime, dpr) {
      ctx.save();
      ctx.font = `700 ${9.5 * dpr}px "SF Mono", Menlo, monospace`;
      ctx.textAlign = "center";
      ctx.textBaseline = "middle";

      for (let i = 0; i < segments.length; i++) {
        const seg = segments[i];
        if (seg.t1 < curTime - 0.01) continue;
        if (seg.t0 > curTime + 0.01) break;

        const pts = seg.pts;
        let lane = pts[0][1];
        let ny = pts[0][2];
        for (let k = 0; k < pts.length - 1; k++) {
          if (curTime >= pts[k][0] && curTime <= pts[k + 1][0]) {
            const dt = pts[k + 1][0] - pts[k][0];
            const r = dt > 1e-6 ? (curTime - pts[k][0]) / dt : 1;
            lane = pts[k][1] + (pts[k + 1][1] - pts[k][1]) * r;
            ny = pts[k][2] + (pts[k + 1][2] - pts[k][2]) * r;
            break;
          }
        }
        if (curTime >= pts[pts.length - 1][0]) {
          lane = pts[pts.length - 1][1];
          ny = pts[pts.length - 1][2];
        }

        const mappedLane = this.mirror ? 12 - lane : lane;
        const x = proj.xAt(mappedLane, 1.0);
        // Offset Y subtly to show upward flick motion relative to judge_y ~ 0.80
        const yOff = (ny - 0.80) * 190 * dpr;
        const y = proj.yJudge + yOff;
        const color = FINGER_COLORS[seg.f % FINGER_COLORS.length];

        // Trail of last 120ms for flick/slide motion visibility
        if (pts.length >= 2) {
          ctx.strokeStyle = this._withAlpha(color, 0.55);
          ctx.lineWidth = 2.2 * dpr;
          ctx.beginPath();
          let started = false;
          for (let k = 0; k < pts.length; k++) {
            if (pts[k][0] < curTime - 0.14 || pts[k][0] > curTime) continue;
            const ml = this.mirror ? 12 - pts[k][1] : pts[k][1];
            const tx = proj.xAt(ml, 1.0);
            const ty = proj.yJudge + (pts[k][2] - 0.80) * 190 * dpr;
            if (!started) {
              ctx.moveTo(tx, ty);
              started = true;
            } else {
              ctx.lineTo(tx, ty);
            }
          }
          if (started) {
            ctx.lineTo(x, y);
            ctx.stroke();
          }
        }

        // Finger ring
        ctx.fillStyle = this._withAlpha(color, 0.28);
        ctx.beginPath();
        ctx.arc(x, y, 11.5 * dpr, 0, Math.PI * 2);
        ctx.fill();
        ctx.strokeStyle = color;
        ctx.lineWidth = 2.0 * dpr;
        ctx.stroke();

        ctx.fillStyle = "#ffffff";
        ctx.fillText(`F${seg.f}`, x, y + 0.5 * dpr);
      }
      ctx.restore();
    }

    _drawHUD(ctx, W, H, chart, curTime, nowMs, dpr) {
      const combo = this.comboAt(curTime);
      if (combo !== this.lastCombo) {
        if (combo > this.lastCombo) this.comboPopMs = nowMs;
        this.lastCombo = combo;
      }
      const popAge = nowMs - this.comboPopMs;
      const popScale = popAge < 110 ? 1 + 0.14 * (1 - popAge / 110) : 1.0;

      const bpm = this.bpmAt(curTime);
      const ts = this.timeScaleAt(curTime);
      const measure = this.measureAt(curTime);
      const pct = chart.last_note_s > 0 ? Math.min(100, (curTime / chart.last_note_s) * 100) : 0;

      ctx.save();

      // Top-left metadata pill (BPM / Measure / TimeScale)
      const pad = 12 * dpr;
      ctx.font = `700 ${11 * dpr}px "SF Mono", Menlo, monospace`;
      ctx.textAlign = "left";
      ctx.textBaseline = "top";

      ctx.fillStyle = "rgba(238, 241, 255, 0.86)";
      ctx.fillText(`BPM ${bpm}`, pad, pad);

      ctx.fillStyle = "rgba(148, 163, 214, 0.82)";
      ctx.fillText(`M${measure} · ${pct.toFixed(1)}%`, pad, pad + 16 * dpr);

      if (Math.abs(ts - 1.0) > 0.005) {
        ctx.fillStyle = ts < 1.0 ? "#fbbf24" : "#f472b6";
        ctx.fillText(`#TIL ×${ts.toFixed(2)}`, pad, pad + 32 * dpr);
      }

      // Top-right COMBO counter (classic PJSK AP rainbow-gold style)
      if (combo > 0) {
        ctx.save();
        ctx.translate(W - 18 * dpr, pad + 26 * dpr);
        ctx.scale(popScale, popScale);
        ctx.textAlign = "right";
        ctx.textBaseline = "middle";

        ctx.font = `800 ${9.5 * dpr}px -apple-system, sans-serif`;
        ctx.fillStyle = "rgba(186, 230, 253, 0.78)";
        ctx.fillText("COMBO", 0, -18 * dpr);

        const cGrad = ctx.createLinearGradient(0, -12 * dpr, 0, 14 * dpr);
        cGrad.addColorStop(0, "#ffffff");
        cGrad.addColorStop(0.55, "#67e8f9");
        cGrad.addColorStop(1, "#f472b6");
        ctx.font = `900 ${28 * dpr}px "SF Pro Display", -apple-system, sans-serif`;
        ctx.shadowColor = "rgba(57, 197, 187, 0.45)";
        ctx.shadowBlur = 10 * dpr;
        ctx.fillStyle = cGrad;
        ctx.fillText(String(combo), 0, 2 * dpr);

        ctx.shadowBlur = 0;
        ctx.font = `600 ${9.5 * dpr}px "SF Mono", Menlo, monospace`;
        ctx.fillStyle = "rgba(142, 150, 181, 0.72)";
        ctx.fillText(`/ ${chart.max_combo}`, 0, 21 * dpr);
        ctx.restore();
      } else {
        ctx.textAlign = "right";
        ctx.textBaseline = "top";
        ctx.font = `600 ${10.5 * dpr}px "SF Mono", Menlo, monospace`;
        ctx.fillStyle = "rgba(142, 150, 181, 0.65)";
        ctx.fillText(`TOTAL ${chart.max_combo} NOTES`, W - 14 * dpr, pad);
      }

      // Subtle waiting prompt banner
      if (this.liveWaiting) {
        const bw = 210 * dpr;
        const bh = 28 * dpr;
        const bx = (W - bw) * 0.5;
        const by = H * 0.42;
        ctx.fillStyle = "rgba(13, 18, 34, 0.84)";
        this._roundRect(ctx, bx, by, bw, bh, 999);
        ctx.fill();
        ctx.strokeStyle = "rgba(57, 197, 187, 0.65)";
        ctx.lineWidth = 1.3 * dpr;
        ctx.stroke();

        ctx.fillStyle = "#5eead4";
        ctx.font = `700 ${11.5 * dpr}px -apple-system, "PingFang SC", sans-serif`;
        ctx.textAlign = "center";
        ctx.textBaseline = "middle";
        ctx.fillText("⏳ 等待首音触发 · 锁定后自动同步", W * 0.5, by + bh * 0.5);
      }

      ctx.restore();
    }

    // =========================================================================
    // Bottom Density Timeline Scrubber
    // =========================================================================

    _renderScrubber() {
      const ctx = this.scrubCtx;
      const cv = this.scrubCanvas;
      if (!ctx || !cv || cv.width < 10 || cv.height < 6) return;

      const W = cv.width;
      const H = cv.height;
      const dpr = Math.min(2, window.devicePixelRatio || 1);

      ctx.clearRect(0, 0, W, H);

      const c = this.chart;
      if (!c || !c.density_bins || !c.density_bins.length) return;

      const bins = c.density_bins;
      const maxV = Math.max(1, ...bins);
      const bw = W / bins.length;
      const ratio = c.duration_s > 0 ? Math.max(0, Math.min(1, this.currentTime / c.duration_s)) : 0;

      for (let i = 0; i < bins.length; i++) {
        const h = Math.max(2 * dpr, (bins[i] / maxV) * (H - 6 * dpr));
        const x = i * bw;
        const passed = i / bins.length <= ratio;
        ctx.fillStyle = passed ? "rgba(57, 197, 187, 0.88)" : "rgba(129, 140, 248, 0.36)";
        ctx.fillRect(x + 0.5, H - h, Math.max(1, bw - 1.2), h);
      }

      // Playhead needle
      const px = ratio * W;
      ctx.fillStyle = "#f472b6";
      ctx.fillRect(px - 1.2 * dpr, 0, 2.4 * dpr, H);
    }

    _roundRect(ctx, x, y, w, h, r) {
      const rr = Math.min(r, w * 0.5, h * 0.5);
      ctx.beginPath();
      ctx.moveTo(x + rr, y);
      ctx.arcTo(x + w, y, x + w, y + h, rr);
      ctx.arcTo(x + w, y + h, x, y + h, rr);
      ctx.arcTo(x, y + h, x, y, rr);
      ctx.arcTo(x, y, x + w, y, rr);
      ctx.closePath();
    }

    _withAlpha(hex, alpha) {
      const a = Math.max(0, Math.min(1, alpha));
      if (!hex || hex[0] !== "#") return hex;
      const r = parseInt(hex.slice(1, 3), 16);
      const g = parseInt(hex.slice(3, 5), 16);
      const b = parseInt(hex.slice(5, 7), 16);
      return `rgba(${r}, ${g}, ${b}, ${a.toFixed(3)})`;
    }
  }

  window.PjskChartSimulator = ChartSimulator;
})();
