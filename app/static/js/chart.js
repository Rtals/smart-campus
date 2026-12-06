/* 시계열 그래프 (canvas 직접 그리기, 외부 라이브러리 없음).
   x 축 = 서버 수신 시각(received_at), 오른쪽 끝 = 지금. 오른쪽으로 흘러가는 창(window)만 그린다.
   - line : 숫자 선 그래프 + 기준선(점선). 데이터가 gapMs 넘게 비면 선을 끊는다.
   - state: on/off 처럼 두 상태를 띠로 칠한다. 마지막 상태는 지금까지 이어진다.
   마우스를 올리면 가장 가까운 점의 값 · 시각을 보여 준다. */

const PAD = { l: 40, r: 8, t: 8, b: 20 };
const AXIS = "#6e7681";
const GRID = "#2b2b2b";
const LIMIT = "#f14c4c";

const hhmm = (t) => new Date(t).toTimeString().slice(0, 5);
const hhmmss = (t) => new Date(t).toTimeString().slice(0, 8);

function niceLabel(v) {
  const a = Math.abs(v);
  return a >= 1000 ? v.toFixed(0) : a >= 100 ? v.toFixed(0) : a >= 10 ? v.toFixed(1) : v.toFixed(2);
}

export class Chart {
  constructor(canvas, spec) {
    this.canvas = canvas;
    this.spec = spec;
    this.ctx = canvas.getContext("2d");
    this.points = [];          // [{t, v}] 시간 오름차순 (app.js 가 채운다)
    this.limit = null;         // 기준선 값
    this.hoverX = null;
    this.dim = false;          // 기기가 stale/offline 이면 흐리게
    canvas.addEventListener("mousemove", (e) => { this.hoverX = e.offsetX; this.draw(); });
    canvas.addEventListener("mouseleave", () => { this.hoverX = null; this.draw(); });
  }

  /** 크기를 맞추고 다시 그린다. now · windowMs 는 마지막 호출 값을 기억해 둔다. */
  draw(now = this.now, windowMs = this.windowMs) {
    this.now = now; this.windowMs = windowMs;
    const c = this.canvas;
    const w = c.clientWidth, h = c.clientHeight;
    if (!w || !h || !now) return;                       // 숨겨진 탭이면 그리지 않는다
    const dpr = window.devicePixelRatio || 1;
    if (c.width !== Math.round(w * dpr) || c.height !== Math.round(h * dpr)) {
      c.width = Math.round(w * dpr); c.height = Math.round(h * dpr);
    }
    const ctx = this.ctx;
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, w, h);
    ctx.globalAlpha = this.dim ? 0.45 : 1;

    const t0 = now - windowMs, t1 = now;
    const x = (t) => PAD.l + ((t - t0) / (t1 - t0)) * (w - PAD.l - PAD.r);
    // 창 안의 점 + 창 바로 앞의 점 하나 (선이 왼쪽 끝에서 끊기지 않게)
    let i0 = this.points.findIndex((p) => p.t >= t0);
    if (i0 === -1) i0 = this.points.length;
    const pts = this.points.slice(Math.max(0, i0 - 1));

    ctx.font = "10px Menlo, Consolas, monospace";
    this.drawTimeAxis(ctx, x, t0, t1, h);
    if (this.spec.kind === "state") this.drawState(ctx, pts, x, w, h, t1);
    else this.drawLine(ctx, pts, x, w, h);
    ctx.globalAlpha = 1;
    this.drawHover(ctx, pts, x, w, h);
  }

  drawTimeAxis(ctx, x, t0, t1, h) {
    ctx.fillStyle = AXIS;
    ctx.textBaseline = "alphabetic";
    const step = 2 * 60 * 1000;                          // 2분마다 눈금
    for (let t = Math.ceil(t0 / step) * step; t <= t1; t += step) {
      const px = x(t);
      ctx.fillRect(px, h - PAD.b, 1, 3);
      ctx.textAlign = "center";
      ctx.fillText(hhmm(t), px, h - 3);
    }
  }

  yRange(pts) {
    let lo = Infinity, hi = -Infinity;
    for (const p of pts) { if (p.v < lo) lo = p.v; if (p.v > hi) hi = p.v; }
    if (this.limit != null) { lo = Math.min(lo, this.limit); hi = Math.max(hi, this.limit); }
    if (!isFinite(lo)) return [0, 1];
    if (hi - lo < 1e-9) { lo -= 1; hi += 1; }
    const pad = (hi - lo) * 0.12;
    const floor = lo >= 0 ? 0 : -Infinity;               // 음수가 없는 값(인원 · 전력 등)은 축도 0 아래로 내리지 않는다
    return [Math.max(lo - pad, floor), hi + pad];
  }

  drawLine(ctx, pts, x, w, h) {
    const [lo, hi] = this.yRange(pts);
    const y = (v) => PAD.t + (1 - (v - lo) / (hi - lo)) * (h - PAD.t - PAD.b);

    // 가로 눈금 3줄 + 값
    ctx.textAlign = "right"; ctx.textBaseline = "middle";
    for (let k = 0; k <= 2; k++) {
      const v = lo + ((hi - lo) * k) / 2, py = Math.round(y(v)) + 0.5;
      ctx.fillStyle = GRID; ctx.fillRect(PAD.l, py, w - PAD.l - PAD.r, 1);
      ctx.fillStyle = AXIS; ctx.fillText(niceLabel(v), PAD.l - 4, py);
    }

    // 기준선 (경보 조건)
    if (this.limit != null) {
      const py = Math.round(y(this.limit)) + 0.5;
      ctx.strokeStyle = LIMIT; ctx.lineWidth = 1; ctx.setLineDash([4, 3]);
      ctx.beginPath(); ctx.moveTo(PAD.l, py); ctx.lineTo(w - PAD.r, py); ctx.stroke();
      ctx.setLineDash([]);
    }
    if (!pts.length) return;

    // 선을 구간(segment)으로 나눈다: 점 사이가 gapMs 보다 멀면 끊는다
    const segs = [[pts[0]]];
    for (let i = 1; i < pts.length; i++) {
      if (pts[i].t - pts[i - 1].t > this.spec.gapMs) segs.push([]);
      segs[segs.length - 1].push(pts[i]);
    }
    const base = h - PAD.b;
    for (const seg of segs) {
      ctx.beginPath();
      seg.forEach((p, i) => (i ? ctx.lineTo(x(p.t), y(p.v)) : ctx.moveTo(x(p.t), y(p.v))));
      ctx.strokeStyle = this.spec.color; ctx.lineWidth = 1.5; ctx.lineJoin = "round"; ctx.stroke();
      // 아래 옅은 채움
      ctx.lineTo(x(seg[seg.length - 1].t), base); ctx.lineTo(x(seg[0].t), base); ctx.closePath();
      const g = ctx.createLinearGradient(0, PAD.t, 0, base);
      g.addColorStop(0, this.spec.color + "33"); g.addColorStop(1, this.spec.color + "00");
      ctx.fillStyle = g; ctx.fill();
      if (seg.length === 1) {                            // 점 하나뿐인 구간은 점으로
        ctx.fillStyle = this.spec.color;
        ctx.beginPath(); ctx.arc(x(seg[0].t), y(seg[0].v), 2, 0, Math.PI * 2); ctx.fill();
      }
    }
    this.yOf = y;
  }

  drawState(ctx, pts, x, w, h, t1) {
    const top = PAD.t + 6, bot = h - PAD.b - 6, mid = (top + bot) / 2;
    const [off, on] = this.spec.states;
    ctx.textAlign = "right"; ctx.textBaseline = "middle"; ctx.fillStyle = AXIS;
    ctx.fillText(on, PAD.l - 4, top + (mid - top) / 2);
    ctx.fillText(off, PAD.l - 4, mid + (bot - mid) / 2);
    ctx.fillStyle = GRID; ctx.fillRect(PAD.l, Math.round(mid) + 0.5, w - PAD.l - PAD.r, 1);
    // 같은 상태가 이어지는 점들은 한 구간으로 합쳐 한 번에 칠한다 (픽셀 이음새 방지)
    for (let i = 0; i < pts.length;) {
      let j = i + 1;
      while (j < pts.length && pts[j].v === pts[i].v) j++;
      const a = Math.round(Math.max(PAD.l, x(pts[i].t)));
      const b = Math.round(j < pts.length ? x(pts[j].t) : x(t1));
      if (b > a) {
        if (pts[i].v) { ctx.fillStyle = this.spec.color + "cc"; ctx.fillRect(a, top, b - a, mid - top - 1); }
        else { ctx.fillStyle = "#3c3c3c"; ctx.fillRect(a, mid + 2, b - a, bot - mid - 2); }
      }
      i = j;
    }
    this.yOf = (v) => (v ? top + (mid - top) / 2 : mid + (bot - mid) / 2);
  }

  drawHover(ctx, pts, x, w, h) {
    if (this.hoverX == null || !pts.length || this.hoverX < PAD.l) return;
    // 마우스 x 에 가장 가까운 점
    let best = pts[0], dist = Infinity;
    for (const p of pts) {
      const d = Math.abs(x(p.t) - this.hoverX);
      if (d < dist) { dist = d; best = p; }
    }
    const px = x(best.t);
    if (px < PAD.l) return;
    ctx.strokeStyle = "#ffffff55"; ctx.lineWidth = 1;
    ctx.beginPath(); ctx.moveTo(px + 0.5, PAD.t); ctx.lineTo(px + 0.5, h - PAD.b); ctx.stroke();
    if (this.yOf) {
      ctx.fillStyle = this.spec.color;
      ctx.beginPath(); ctx.arc(px, this.yOf(best.v), 3, 0, Math.PI * 2); ctx.fill();
    }
    const val = this.spec.kind === "state" ? this.spec.states[best.v] : `${niceLabel(best.v)} ${this.spec.unit || ""}`;
    const label = `${hhmmss(best.t)}  ${val}`;
    ctx.font = "11px Menlo, Consolas, monospace";
    const tw = ctx.measureText(label).width + 10;
    const bx = Math.min(Math.max(px - tw / 2, PAD.l), w - PAD.r - tw);
    ctx.fillStyle = "#252526"; ctx.strokeStyle = "#454545";
    ctx.fillRect(bx, PAD.t, tw, 18); ctx.strokeRect(bx + 0.5, PAD.t + 0.5, tw - 1, 17);
    ctx.fillStyle = "#cccccc"; ctx.textAlign = "left"; ctx.textBaseline = "middle";
    ctx.fillText(label, bx + 5, PAD.t + 9);
  }
}
