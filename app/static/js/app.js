/* 대시보드 본체.

흐름
  1) 토큰 확인(/auth/me) → 없거나 401 이면 로그인 화면
  2) /stats(prefix) · /devices 로 방 · 탭 · 트리 · 타일을 만든다 (방 이름은 받은 값으로만 만든다)
  3) SSE 를 먼저 연결해 두고, 그동안 온 reading 은 줄(queue)에 모은다
  4) 기기마다 /readings 로 최근 10분을 읽어 그래프를 채운 뒤, 모아 둔 reading 을 이어 붙인다
     → 기록과 실시간이 겹치는 부분은 seq 로 걸러 같은 점을 두 번 찍지 않는다
  5) 이후는 SSE: reading → 값 · 그래프, status → 상태 점. 끊겼다 다시 붙으면 기록을 다시 읽어 빈 곳을 메운다
*/
import * as api from "./api.js?v=2";
import { Chart } from "./chart.js?v=2";
import { ALERT_NAME, TILES, TYPE_NAME, TYPE_ORDER } from "./metrics.js?v=2";

const WINDOW_MS = 10 * 60 * 1000;      // 그래프에 보이는 시간
const IMU_HISTORY_MS = 2 * 60 * 1000;  // imu 는 초당 5건이라 처음 읽는 기록을 줄인다
const KEEP_MS = WINDOW_MS + 60 * 1000; // 메모리에 남겨 두는 시간
const LOG_MAX = 200;                   // 터미널: 기기 하나당 기억하는 로그 줄 수
const LOG_SEED = 20;                   // 터미널: 처음 열 때 기록에서 미리 채우는 줄 수
const SEQ_RESET_GAP = 20;              // 서버(devices.py)와 같은 기준: seq 가 이만큼 뒤로 가면 기기 재시작

const $ = (sel) => document.querySelector(sel);
const $$ = (sel) => document.querySelectorAll(sel);

/** 작은 DOM 도우미. 글자는 항상 텍스트 노드로 넣는다 (받은 값을 innerHTML 로 넣지 않는다). */
function h(tag, attrs = {}, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v == null) continue;
    if (k === "class") el.className = v;
    else if (k === "dataset") Object.assign(el.dataset, v);
    else if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else el.setAttribute(k, v);
  }
  for (const c of kids.flat()) if (c != null) el.append(c instanceof Node ? c : String(c));
  return el;
}

const pad2 = (n) => String(n).padStart(2, "0");
const hhmmss = (t) => new Date(t).toTimeString().slice(0, 8);
const hhmmssms = (t) => `${hhmmss(t)}.${String(new Date(t).getMilliseconds()).padStart(3, "0")}`;
function ago(ms) {
  if (ms < 1500) return "방금";
  const s = Math.round(ms / 1000);
  if (s < 60) return `${s}초 전`;
  if (s < 3600) return `${Math.floor(s / 60)}분 ${pad2(s % 60)}초 전`;
  return `${Math.floor(s / 3600)}시간 전`;
}
function dur(ms) {
  const s = Math.floor(ms / 1000);
  return s < 60 ? `${s}초` : `${Math.floor(s / 60)}분 ${pad2(s % 60)}초`;
}

// ---------------------------------------------------------------- 상태
const S = {
  me: null,
  prefix: "",
  devices: new Map(),   // device_id → { device_id, type, room, status, last_seen, data, lastSeq, els }
  series: new Map(),    // "device_id|key" → [{t, v}]  (화면을 다시 만들어도 유지)
  tiles: new Map(),     // "device_id|key" → { el, chart, spec, dev }
  rooms: new Map(),     // 방 이름 → { tabDot, tabAlert }
  alerts: new Map(),    // alert_id → 경보 (오늘 것)
  alertKey: "",         // 지금 경보 중인 기기 목록 (바뀌었을 때만 목록을 다시 그린다)
  activeRoom: null,
  layoutDirty: false,
  ready: false,         // 기록을 다 읽었는가 (그 전의 reading 은 queue 로)
  queue: [],
  connected: false,
  everConnected: false,
  skew: 0,              // 서버 시계 - 브라우저 시계 (ms). 그래프 오른쪽 끝을 서버 시각에 맞춘다
  skewInit: false,
  commands: [],         // /commands 로 읽은 최근 명령 (최신순)
  cmdLocal: [],         // 서버에 기록되지 않은 실패 (HTTP 오류 · 연결 실패) — 화면에만 남긴다
  pending: new Map(),   // device_id → { action, t0 }  응답을 기다리는 명령
};
const isManager = () => S.me?.role === "manager";
const serverNow = () => Date.now() + S.skew;
const tileKey = (dev, spec) => `${dev.device_id}|${spec.key}`;

// ---------------------------------------------------------------- 로그인
// 로그인 창이 뜨면 실시간 갱신(1초 시계 · 5초 통계 · SSE)을 모두 멈춘다. 로그인에 성공하면 새로고침으로 다시 시작한다.
// 멈추지 않으면 5초마다 /stats 가 401 을 받아 showLogin 을 또 부르고, 입력 중인 칸의 포커스를 빼앗는다.
let timers = [];
let es = null;

function stopLive() {
  timers.forEach(clearInterval);
  timers = [];
  es?.close();
  es = null;
}

function showLogin(msg = "") {
  stopLive();
  if (!$("#login").hidden) return;                       // 이미 떠 있으면 문구 · 포커스를 건드리지 않는다
  $("#login").hidden = false;
  $("#login-error").textContent = msg;
  $("#login-user").focus();
}

// 입력칸 바로 아래 빨간 문구 (msg 가 비면 지운다)
function fieldError(input, msg) {
  $(`#${input.id}-err`).textContent = msg;
  input.classList.toggle("invalid", !!msg);
  input.setAttribute("aria-invalid", msg ? "true" : "false");
}
for (const id of ["#login-user", "#login-pass"]) {
  $(id).addEventListener("input", (e) => { if (e.target.value) fieldError(e.target, ""); });
}

$("#login-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const user = $("#login-user"), pass = $("#login-pass");
  fieldError(user, user.value.trim() ? "" : "사용자 이름을 입력하세요.");
  fieldError(pass, pass.value ? "" : "비밀번호를 입력하세요.");
  $("#login-error").textContent = "";
  const empty = [user, pass].find((el) => el.classList.contains("invalid"));
  if (empty) { empty.focus(); return; }
  const btn = $("#login-btn");
  btn.disabled = true;
  try {
    const ok = await api.login($("#login-user").value.trim(), $("#login-pass").value);
    if (!ok) { $("#login-error").textContent = "사용자 이름 또는 비밀번호가 맞지 않습니다."; return; }
    location.reload();                                   // 깨끗한 상태로 다시 시작
  } catch {
    $("#login-error").textContent = "서버에 연결할 수 없습니다.";
  } finally {
    btn.disabled = false;
  }
});

$("#logout").addEventListener("click", () => { api.setToken(null); location.reload(); });

// ---------------------------------------------------------------- 기기 · 측정값
function upsertDevice(d) {
  let dev = S.devices.get(d.device_id);
  if (!dev) {
    dev = { device_id: d.device_id, type: d.type, room: d.room, status: d.status || "online",
            last_seen: d.last_seen ?? null, data: null, lastSeq: null, els: {},
            alert: null,      // 이 기기의 가장 최근 경보
            over: false };    // 지금 값이 경보 조건을 만족하는가
    S.devices.set(d.device_id, dev);
    S.layoutDirty = true;
    return dev;
  }
  if (d.room && d.room !== dev.room) { dev.room = d.room; S.layoutDirty = true; }
  if (d.status) dev.status = d.status;
  if (d.last_seen != null) dev.last_seen = Math.max(dev.last_seen || 0, d.last_seen);
  return dev;
}

/** 측정값 1건을 그래프 데이터에 넣는다. 이미 넣은 seq 면 false. */
function addReading(dev, r) {
  if (dev.lastSeq != null) {
    const reset = dev.lastSeq - r.seq > SEQ_RESET_GAP || (r.seq === 1 && dev.lastSeq > 1);
    if (r.seq <= dev.lastSeq && !reset) return false;
  }
  dev.lastSeq = r.seq;
  dev.data = r.data;
  dev.last_seen = Math.max(dev.last_seen || 0, r.received_at);
  for (const spec of TILES[dev.type] || []) {
    const v = spec.value(r.data);
    if (typeof v !== "number" || !Number.isFinite(v)) continue;
    if (spec.alert) {
      if (spec.over) dev.over = spec.over(v, r.data);
      else if (v !== 1) dev.over = false;   // door: 조건이 "열린 시간"이라 올리는 건 refreshClocks, 닫히면 여기서 바로 내린다
    }
    const key = tileKey(dev, spec);
    if (!S.series.has(key)) S.series.set(key, []);
    const pts = S.series.get(key);
    pts.push({ t: r.received_at, v });
    if (pts.length > 1 && pts[pts.length - 2].t > r.received_at) pts.sort((a, b) => a.t - b.t);
    const cut = r.received_at - KEEP_MS;
    let k = 0;
    while (k < pts.length && pts[k].t < cut) k++;
    if (k) pts.splice(0, k);
  }
  return true;
}

async function loadHistory() {
  const now = serverNow();
  await Promise.all([...S.devices.values()].map(async (dev) => {
    const from = now - (dev.type === "imu" ? IMU_HISTORY_MS : WINDOW_MS);
    try {
      const items = await api.readings(dev.device_id, from);
      for (const r of items) addReading(dev, r);
      // 터미널 칸이 처음부터 비어 있지 않게, 아직 로그가 없는 기기는 기록의 마지막 몇 줄로 채운다
      if (!logs.get(dev.device_id)?.length) {
        logs.set(dev.device_id, items.slice(-LOG_SEED).map((r) => (
          { kind: "reading", t: r.received_at, text: brief({ ...r, type: dev.type }) })));
      }
    } catch (e) {
      if (e instanceof api.AuthError) throw e;
      console.warn("기록 읽기 실패", dev.device_id, e);
    }
  }));
  S.devices.forEach(refreshDevice);
  renderTerminal();
}

// ---------------------------------------------------------------- 화면 만들기
function devicesIn(room) {
  return [...S.devices.values()]
    .filter((d) => d.room === room)
    .sort((a, b) => (TYPE_ORDER.indexOf(a.type) - TYPE_ORDER.indexOf(b.type)) || a.device_id.localeCompare(b.device_id));
}

function makeTile(dev, spec) {
  const key = tileKey(dev, spec);
  const canvas = h("canvas", { class: "chart" });
  const el = h("div", { class: "tile", dataset: { device: dev.device_id } },
    h("div", { class: "t-head" },
      h("span", { class: "lbl" }, spec.label),
      h("span", { class: "t-status" }),
      h("span", { class: "grow" }),
      h("i", { class: "dot" }),
      h("code", {}, dev.device_id)),
    h("div", { class: "t-alert" }),
    h("div", { class: "value" }, h("span", { class: "v" }, "—"), h("span", { class: "u" }, spec.unit || "")),
    h("div", { class: "sub" }),
    canvas,
    h("div", { class: "t-foot" },
      h("span", { class: "seen" }, "수신 기록 없음"),
      h("span", { class: "grow" }),
      spec.limitText ? h("span", { class: "lim" }, `- - 경보 기준 ${spec.limitText}`) : null));
  if (!S.series.has(key)) S.series.set(key, []);
  const chart = new Chart(canvas, spec);
  chart.points = S.series.get(key);
  S.tiles.set(key, { el, chart, spec, dev });
  return el;
}

// 탐색기 · 경보 목록의 방 묶음 접기. 꺾쇠를 누르면 접고 펴고, 방 이름 줄을 누르면 그 방을 연다.
// 접은 방은 localStorage 에 기억한다 (새로고침해도 유지).
const fold = {
  tree: new Set(JSON.parse(localStorage.getItem("sc.fold.tree") || "[]")),
  alerts: new Set(JSON.parse(localStorage.getItem("sc.fold.alerts") || "[]")),
};
function toggleFold(kind, room) {
  const set = fold[kind];
  set.has(room) ? set.delete(room) : set.add(room);
  localStorage.setItem(`sc.fold.${kind}`, JSON.stringify([...set]));
  if (kind === "tree") applyTreeFold(); else renderAlertList();
}
/** 접고 펴는 꺾쇠 단추 (펼침 ⌄ / 접힘 ›). 눌러도 방은 열리지 않는다 */
const foldChev = (kind, room) => h("span", {
  class: `fold${fold[kind].has(room) ? " shut" : ""}`, title: "접기 / 펴기",
  onclick: (e) => { e.stopPropagation(); toggleFold(kind, room); },
});

function applyTreeFold() {
  for (const li of $$("#tree li")) {
    const shut = fold.tree.has(li.dataset.room);
    if (li.classList.contains("room-node")) li.querySelector(".fold").classList.toggle("shut", shut);
    else li.hidden = shut;
  }
}

function buildLayout() {
  S.layoutDirty = false;
  S.tiles.clear();
  S.rooms = new Map();
  const rooms = [...new Set([...S.devices.values()].map((d) => d.room))].sort();
  if (!rooms.includes(S.activeRoom)) S.activeRoom = rooms[0] ?? null;

  const tree = $("#tree"), tabs = $("#editor-tabs"), body = $("#editor-body");
  tree.replaceChildren(); tabs.replaceChildren(); body.replaceChildren();
  $("#tree-count").textContent = `방 ${rooms.length} · 기기 ${S.devices.size}`;
  if (!rooms.length) body.append(h("div", { class: "empty" }, "아직 받은 기기가 없습니다. 센서 데이터를 기다리는 중…"));

  for (const room of rooms) {
    const devs = devicesIn(room);
    const tabDot = h("span", { class: "tab-dot" });
    const tabAlert = h("span", { class: "tab-alert", title: "경보 진행 중", hidden: "" }, "⚠");
    const headDots = h("span", { class: "dots" });

    // 탐색기 트리
    tree.append(h("li", { class: "room-node", dataset: { room }, onclick: () => openRoom(room) },
      foldChev("tree", room), h("span", { class: "ficon" }, "#"), room,
      h("span", { class: "note count" }, `${devs.length}`)));
    for (const dev of devs) {
      dev.els.treeDot = h("i", { class: "dot" });
      dev.els.treeLi = h("li", { class: "dev", dataset: { room } },              // 기기 줄은 표시만 한다 (누를 수 없음)
        dev.els.treeDot, h("code", {}, dev.device_id), h("span", { class: "note" }, TYPE_NAME[dev.type] || dev.type));
      tree.append(dev.els.treeLi);
      dev.els.headDot = h("i", { class: "dot", title: dev.device_id });
      headDots.append(dev.els.headDot);
    }

    // 편집기 탭
    tabs.append(h("button", { class: "tab", dataset: { room }, onclick: () => openRoom(room) },
      h("span", { class: "ficon" }, "#"), room, tabAlert, tabDot));

    // 방 본문: 머리 + 타일
    const tiles = h("div", { class: "tiles" });
    for (const dev of devs) for (const spec of TILES[dev.type] || []) tiles.append(makeTile(dev, spec));
    body.append(h("article", { class: "room", dataset: { room } },
      h("div", { class: "room-head" },
        h("h1", {}, room), h("span", { class: "note" }, `기기 ${devs.length}대`), headDots,
        h("span", { class: "grow" }), h("span", { class: "note room-summary" })),
      tiles));
    S.rooms.set(room, { tabDot, tabAlert });
  }
  applyTreeFold();
  buildControl();
  openRoom(S.activeRoom);
  S.devices.forEach(refreshDevice);
}

function openRoom(room) {
  if (room == null) return;
  S.activeRoom = room;
  $$(".tab").forEach((el) => el.classList.toggle("on", el.dataset.room === room));
  $$(".room").forEach((el) => el.classList.toggle("on", el.dataset.room === room));
  $$(".room-node").forEach((el) => el.classList.toggle("on", el.dataset.room === room));
  $("#crumbs").replaceChildren("smart-campus", h("span", {}, "›"), room);
  renderTerminal();
  requestAnimationFrame(redrawVisible);               // 막 보이게 된 그래프는 크기가 생긴 뒤 그린다
}

// ---------------------------------------------------------------- 화면 갱신
const STATUS_DOT = { online: "g", stale: "y", offline: "r" };

function setDot(el, status) {
  if (!el) return;
  el.className = `dot ${STATUS_DOT[status] || ""}`;
}

/** 기기 하나의 값 · 상태를 그 기기의 모든 타일과 상태 점에 반영한다. */
function refreshDevice(dev) {
  setDot(dev.els.treeDot, dev.status);
  setDot(dev.els.headDot, dev.status);
  setDot(dev.els.termDot, dev.status);
  if (dev.type === "vent") updateVentCard(dev);
  if (dev.els.treeLi) dev.els.treeLi.title = dev.last_seen ? `마지막 수신 ${hhmmss(dev.last_seen)}` : "수신 기록 없음";
  for (const spec of TILES[dev.type] || []) {
    const tile = S.tiles.get(tileKey(dev, spec));
    if (!tile) continue;
    const { el, chart } = tile;
    el.classList.toggle("stale", dev.status === "stale");
    el.classList.toggle("offline", dev.status === "offline");
    setDot(el.querySelector(".dot"), dev.status);
    el.querySelector(".t-status").textContent = dev.status === "online" ? "" : dev.status;
    chart.dim = dev.status !== "online";
    const d = dev.data;
    if (d) {
      el.querySelector(".v").textContent = spec.text(d);
      el.querySelector(".sub").textContent = spec.sub ? spec.sub(d) : "";
      const lim = spec.limit ? spec.limit(d) : null;
      chart.limit = Number.isFinite(lim) ? lim : null;
      el.classList.toggle("over", !!spec.alert && dev.over);
    }
    markDirty(tile);
  }
}

/** 시간이 흐르기만 해도 바뀌는 글자: 마지막 수신 n초 전 · 문 열린 지 n초 */
function refreshClocks(now) {
  for (const { el, dev, spec, chart } of S.tiles.values()) {
    const seen = el.querySelector(".seen");
    seen.textContent = dev.last_seen ? `마지막 수신 ${ago(now - dev.last_seen)}` : "수신 기록 없음";
    if (dev.type === "door" && spec.kind === "state") {
      const pts = chart.points;
      let i = pts.length - 1;
      if (i >= 0 && pts[i].v === 1) {
        while (i > 0 && pts[i - 1].v === 1) i--;
        const open = now - pts[i].t;
        el.querySelector(".sub").textContent = `${dur(open)}째 열림`;
        dev.over = open >= 120 * 1000;                     // 계약: 열린 채 120초면 경보 조건
      } else {
        el.querySelector(".sub").textContent = "";
        dev.over = false;
      }
      el.classList.toggle("over", dev.over);
    }
  }
}

function renderCounts() {
  const n = { online: 0, stale: 0, offline: 0 };
  for (const d of S.devices.values()) n[d.status] = (n[d.status] || 0) + 1;
  $("#sb-devices").textContent = `기기 ${S.devices.size}`;
  $("#n-online").textContent = n.online;
  $("#n-stale").textContent = n.stale;
  $("#n-offline").textContent = n.offline;
  // 방 탭 · 방 머리: 가장 나쁜 기기 상태를 점으로
  for (const [room, r] of S.rooms) {
    const devs = devicesIn(room);
    const worst = devs.some((d) => d.status === "offline") ? "offline" : devs.some((d) => d.status === "stale") ? "stale" : null;
    r.tabDot.className = `tab-dot ${worst ? STATUS_DOT[worst] : ""}`;
    const ok = devs.filter((d) => d.status === "online").length;
    const art = $(`.room[data-room="${CSS.escape(room)}"] .room-summary`);
    if (art) art.textContent = `online ${ok}/${devs.length}`;
  }
}

function renderConn() {
  const el = $("#sb-conn");
  el.replaceChildren(h("i", { class: `dot ${S.connected ? "g" : "r"}` }),
    S.connected ? "실시간 연결됨" : "연결 끊김 — 다시 연결 중…");
  el.classList.toggle("bad", !S.connected);
}

// 그래프는 requestAnimationFrame 으로 모아서 한 번에 그린다 (값이 몰려와도 프레임당 한 번)
const dirty = new Set();
let rafPending = false;
function markDirty(tile) {
  dirty.add(tile);
  if (rafPending) return;
  rafPending = true;
  requestAnimationFrame(() => {
    rafPending = false;
    const now = serverNow();
    for (const t of dirty) t.chart.draw(now, WINDOW_MS);
    dirty.clear();
  });
}
function redrawVisible() {
  const now = serverNow();
  for (const t of S.tiles.values()) if (t.el.offsetParent) t.chart.draw(now, WINDOW_MS);
}

// ---------------------------------------------------------------- 터미널 (센서별 실시간 로그)
// 기기마다 최근 LOG_MAX 줄을 기억해 두고, 지금 열린 방의 기기만 칸으로 나눠 보여 준다.
// 방 탭을 바꾸면 칸을 다시 만들고 기억해 둔 줄을 채운다.
const logs = new Map();       // device_id → [{ kind, t, text }]
const termBodies = new Map(); // 지금 화면에 있는 칸: device_id → 로그 목록 element
let logPaused = false;

// 칸 높이가 바뀌어도(아래 패널을 끌어 줄이거나 늘릴 때) 맨 아래를 보고 있던 칸은 맨 아래에 붙어 있게 한다.
// 위로 스크롤해 지난 줄을 보던 칸은 그 위치를 그대로 둔다 (VS Code 터미널과 같은 동작).
// 판단 기준: 코드가 맨 아래로 붙인 위치(pinTop)에 그대로 있으면 "맨 아래를 보는 중"이다.
// 스크롤 이벤트는 한 프레임 늦게 처리되는데, 패널을 빠르게 끌면 그 사이 칸이 또 줄어 있어서
// 화면 크기로만 판단하면 맨 아래에 붙어 있었는데도 "위로 스크롤했다"로 잘못 보고 따라가기를 멈췄다.
const stuck = new WeakMap();  // 로그 칸 element → 맨 아래를 보고 있는지 (없으면 true 로 본다)
const pinTop = new WeakMap(); // 로그 칸 element → 코드가 마지막으로 맨 아래에 붙인 scrollTop
const atBottom = (b) => b.scrollTop + b.clientHeight >= b.scrollHeight - 8;
const isStuck = (b) => stuck.get(b) !== false;
function pin(b) {
  b.scrollTop = b.scrollHeight;
  pinTop.set(b, b.scrollTop);
  stuck.set(b, true);
}
function onPaneScroll(b) {
  if (b.scrollTop === pinTop.get(b)) return;           // 코드가 붙인 위치 그대로 → 판단 유지
  stuck.set(b, atBottom(b));                           // 사용자가 움직였을 때만 다시 판단
}
const paneResize = new ResizeObserver((entries) => {
  for (const { target: b } of entries) if (isStuck(b)) pin(b);
});

function logLine(e) {
  return h("div", { class: `line ${e.kind}`, title: `${hhmmssms(e.t)}  ${e.text}` },
    h("span", { class: "time" }, hhmmss(e.t)),
    h("span", { class: "s" }, e.text));
}

function log(kind, deviceId, text) {
  if (!logs.has(deviceId)) logs.set(deviceId, []);
  const buf = logs.get(deviceId);
  const e = { kind, t: serverNow(), text };
  buf.push(e);
  if (buf.length > LOG_MAX) buf.shift();
  const box = termBodies.get(deviceId);
  if (!box || logPaused) return;
  const stick = isStuck(box);                          // 맨 아래를 보고 있을 때만 따라 내려간다
  box.append(logLine(e));
  while (box.childElementCount > LOG_MAX) box.firstElementChild.remove();
  if (stick) pin(box);
}

/** 지금 열린 방의 기기 수만큼 터미널 칸을 만든다. */
function renderTerminal() {
  const term = $("#term");
  paneResize.disconnect();
  termBodies.clear();
  term.replaceChildren();
  $("#term-room").textContent = S.activeRoom ?? "—";
  for (const dev of devicesIn(S.activeRoom)) {
    dev.els.termDot = h("i", { class: "dot" });
    setDot(dev.els.termDot, dev.status);
    const body = h("div", { class: "pane-log" }, ...(logs.get(dev.device_id) || []).map(logLine));
    body.addEventListener("scroll", () => onPaneScroll(body), { passive: true });
    paneResize.observe(body);
    term.append(h("div", { class: "pane" },
      h("div", { class: "pane-head" }, dev.els.termDot, h("code", {}, dev.device_id),
        h("span", { class: "note" }, TYPE_NAME[dev.type] || dev.type)),
      body));
    termBodies.set(dev.device_id, body);
  }
  requestAnimationFrame(() => termBodies.forEach(pin));
}

$("#log-pause").addEventListener("click", (e) => {
  logPaused = !logPaused;
  e.currentTarget.textContent = logPaused ? "▶" : "❙❙";
  e.currentTarget.title = logPaused ? "다시 보기" : "일시정지";
  if (!logPaused) renderTerminal();                     // 멈춘 동안 쌓인 줄을 한 번에 채운다
});
$("#log-clear").addEventListener("click", () => {
  for (const id of termBodies.keys()) logs.delete(id);
  renderTerminal();
});
// 터미널 높이 · 접기. 위쪽 경계(sash)를 끌어 높이를 바꾸고, PANEL_MIN 보다 낮게 끌면 접는다 (VS Code 와 같은 동작).
// 높이와 접힘 상태는 localStorage 에 기억한다.
const PANEL_HEAD = 28;        // 접혔을 때 남는 제목줄 높이
const PANEL_MIN = 80;         // 이보다 낮게 끌면 접힘
const EDITOR_MIN = 160;       // 편집기는 최소 이만큼 남긴다
const panel = $("#panel");
const panelState = JSON.parse(localStorage.getItem("sc.panel") || "null") || { h: 168, collapsed: false };

// 패널이 차지할 수 있는 최대 높이. 창이 작아지면(또는 큰 창에서 저장한 높이를 작은 창에서 열면) 패널이 아래로 밀려나
// 최신 줄이 상태 표시줄 밑에 가려지므로, 실제 높이는 늘 이 값 안으로 줄인다 (저장한 높이는 그대로 두어 창이 커지면 돌아간다).
const panelMaxH = () => Math.max(PANEL_MIN, $(".main").clientHeight - EDITOR_MIN);

function applyPanel() {
  panel.style.height = `${Math.min(panelState.h, panelMaxH())}px`;
  panel.classList.toggle("collapsed", panelState.collapsed);
  const btn = $("#panel-toggle");
  btn.textContent = panelState.collapsed ? "⌃" : "⌄";
  btn.title = panelState.collapsed ? "펴기" : "접기";
  localStorage.setItem("sc.panel", JSON.stringify(panelState));
  requestAnimationFrame(redrawVisible);                 // 편집기 높이가 바뀌었으니 그래프를 다시 그린다
}

function togglePanel() {
  panelState.collapsed = !panelState.collapsed;
  applyPanel();
  if (!panelState.collapsed) requestAnimationFrame(() => termBodies.forEach(pin));
}

$("#panel-sash").addEventListener("pointerdown", (e) => {
  e.preventDefault();
  const sash = e.currentTarget;
  sash.setPointerCapture(e.pointerId);
  sash.classList.add("drag");
  document.body.classList.add("resizing");
  const startY = e.clientY;
  const startH = panelState.collapsed ? PANEL_HEAD : panel.offsetHeight;
  const maxH = panelMaxH();
  const prevH = panelState.h;                            // 끌어서 접으면, 다시 펼 때 이 높이로 돌아간다
  const move = (ev) => {
    const want = startH + (startY - ev.clientY);         // 위로 끌수록 커진다
    if (want < PANEL_MIN) { panelState.collapsed = true; panelState.h = prevH; }
    else { panelState.collapsed = false; panelState.h = Math.round(Math.min(want, maxH)); }
    applyPanel();
  };
  const up = () => {
    sash.classList.remove("drag");
    document.body.classList.remove("resizing");
    sash.removeEventListener("pointermove", move);
    sash.removeEventListener("pointerup", up);
  };
  sash.addEventListener("pointermove", move);
  sash.addEventListener("pointerup", up);
});
$("#panel-head").addEventListener("dblclick", (e) => { if (!e.target.closest("button")) togglePanel(); });
$("#panel-toggle").addEventListener("click", togglePanel);
$("#sb-term").addEventListener("click", togglePanel);
applyPanel();
new ResizeObserver(() => applyPanel()).observe($(".main"));   // 창 크기가 바뀌면 최대 높이를 다시 적용

/** 좁은 칸에 맞춘 한 줄 요약 (따옴표 · 괄호 없이, 단위 포함) */
function brief(r) {
  const d = r.data;
  switch (r.type) {
    case "env": return `${d.temperature}°C  ${d.humidity}%`;
    case "co2": return `${d.co2} ppm`;
    case "occupancy": return `${d.count} / ${d.capacity}명`;
    case "power": return `${d.power} W  · ${d.energy} Wh`;
    case "vent": return `${d.state}  ${d.power} W${d.last_cmd ? `  cmd ${d.last_cmd}` : ""}`;
    case "door": return d.state;
    case "imu": return `peak ${TILES.imu[0].text(d)}g  (${(d.samples || []).length}개)`;
    default: return Object.entries(d).map(([k, v]) => `${k} ${v}`).join(" · ");
  }
}

// ---------------------------------------------------------------- 경보
// 경보는 서버가 낸다 (계약 5절). 화면은 /alerts(오늘 것) + SSE alert 를 받아 목록 · 표시만 한다.
// 경보 표시(빨간 테두리 · ⚠ · "진행 중")는 그 기기에 경보가 있고 "지금 값"이 경보 조건을 만족할 때만 켠다.
// 값이 기준 아래로 돌아오면 바로 내린다 — 경보 기록은 목록에 그대로 남는다.
// (계약의 "60초 안에 다시 넘으면 같은 구간"은 서버가 경보를 몇 건 낼지 정하는 규칙이고, 화면 표시와는 상관없다.)
const LIST_REFRESH_MS = 30 * 1000;    // "n분 전" 글자를 이 간격으로 다시 그린다
let lastListRender = 0;

function todayStart() {
  const d = new Date(serverNow());
  d.setHours(0, 0, 0, 0);
  return d.getTime();
}

/** 경보 1건을 기억한다. 이미 있는 alert_id 면 false (목록 다시 읽기 · SSE 가 겹쳐도 한 번만) */
function addAlert(a) {
  if (S.alerts.has(a.alert_id)) return false;
  S.alerts.set(a.alert_id, a);
  const dev = S.devices.get(a.device_id);
  if (dev && (!dev.alert || a.started_at >= dev.alert.started_at)) dev.alert = a;
  return true;
}

async function loadAlerts() {
  const { items } = await api.get(`/alerts?from=${todayStart()}`);
  items.forEach(addAlert);
  renderAlertList();
  renderAlertMarks();
}

const isAlerting = (dev) => !!dev.alert && dev.over;

/** 타일 테두리 · 탭 ⚠ · 트리 기기 이름 · 활동 표시줄 개수를 지금 상태에 맞춘다 (1초마다 + 값이 올 때마다) */
function renderAlertMarks(now = serverNow()) {
  const rooms = new Set();
  const live = [];
  for (const dev of S.devices.values()) {
    const on = isAlerting(dev);
    if (on) { rooms.add(dev.room); live.push(dev.device_id); }
    dev.els.treeLi?.classList.toggle("alerting", on);
    for (const spec of TILES[dev.type] || []) {
      if (!spec.alert) continue;                           // 경보가 나는 값의 타일만 (env 는 온도만)
      const tile = S.tiles.get(tileKey(dev, spec));
      if (!tile) continue;
      tile.el.classList.toggle("alerting", on);
      tile.el.querySelector(".t-alert").textContent =
        on ? `⚠ ${ALERT_NAME[dev.alert.type] || dev.alert.type} ${hhmmss(dev.alert.started_at)}` : "";
    }
  }
  for (const [room, r] of S.rooms) r.tabAlert.hidden = !rooms.has(room);
  const badge = $("#alert-badge");
  badge.textContent = live.length;
  badge.hidden = !live.length;
  const key = live.join(",");
  if (key !== S.alertKey || now - lastListRender > LIST_REFRESH_MS) { S.alertKey = key; renderAlertList(now); }
}

/** 사이드바 경보 목록: 오늘 경보를 방별로 묶고, 최신순. 진행 중인 경보는 빨갛게. */
function renderAlertList(now = serverNow()) {
  lastListRender = now;
  const t0 = todayStart();
  const items = [...S.alerts.values()].filter((a) => a.created_at >= t0).sort((a, b) => b.started_at - a.started_at);
  $("#alert-count").textContent = `오늘 ${items.length}건`;
  const box = $("#alert-list");
  if (!items.length) { box.replaceChildren(h("div", { class: "placeholder" }, "오늘 발생한 경보가 없습니다.")); return; }
  const byRoom = new Map();
  for (const a of items) {
    if (!byRoom.has(a.room)) byRoom.set(a.room, []);
    byRoom.get(a.room).push(a);
  }
  const rows = [];
  for (const room of [...byRoom.keys()].sort()) {
    const list = byRoom.get(room);
    const liveN = list.filter((a) => {
      const dev = S.devices.get(a.device_id);
      return !!dev && dev.alert?.alert_id === a.alert_id && isAlerting(dev);
    }).length;
    rows.push(h("div", { class: "alert-group", onclick: () => openRoom(room) },
      foldChev("alerts", room), h("span", { class: "ficon" }, "#"), room,
      // 접혀 있어도 진행 중인 경보가 있으면 보이게
      liveN ? h("span", { class: "live-tag", title: "진행 중인 경보" }, `진행 중 ${liveN}`) : null,
      h("span", { class: "badge" }, list.length)));
    if (fold.alerts.has(room)) continue;
    for (const a of list) {
      const dev = S.devices.get(a.device_id);
      const on = !!dev && dev.alert?.alert_id === a.alert_id && isAlerting(dev);
      rows.push(h("div", {
        class: `alert-item${on ? " live" : ""}`, onclick: () => openRoom(room),
        title: `${a.alert_id} · 구간 시작 ${hhmmssms(a.started_at)} · 경보 생성 ${hhmmssms(a.created_at)}`,
      },
        h("div", { class: "a1" },
          h("span", { class: "ic" }, "⚠"), h("span", { class: "type" }, ALERT_NAME[a.type] || a.type),
          on ? h("span", { class: "live-tag" }, "진행 중") : null,
          h("span", { class: "grow" }), h("span", { class: "time" }, hhmmss(a.started_at))),
        h("div", { class: "a2" },
          h("code", {}, a.device_id), h("span", { class: "msg" }, a.message),
          h("span", { class: "grow" }), h("span", { class: "ago" }, ago(now - a.started_at)))));
    }
  }
  box.replaceChildren(...rows);
}

// ---------------------------------------------------------------- 제어 (환기장치)
// 명령은 POST /devices/{id}/commands 로 보내고, 서버가 결론(acked · state_confirmed · failed)을 낼 때까지
// 응답을 기다린다 (서버는 12초 안에 답한다). 그동안 스위치는 잠그고, 명령 기록 맨 위에 "대기 중" 줄을 둔다.
// 스위치 위치는 언제나 "환기장치가 보고한 상태"(dev.data.state)를 따른다 — 누른 쪽이 아니라 실제 상태다.
// 제어 탭은 manager 에게만 있다. viewer 는 활동 표시줄에서 탭 자체를 지운다 (서버도 viewer 명령은 403 으로 막는다).
const CMD_SHOW = 20;                   // 명령 기록에 보이는 줄 수
const RESULT_NAME = { pending: "대기 중", acked: "acked", state_confirmed: "state_confirmed", failed: "failed" };

/** 같은 클릭이 두 번 전송돼도 서버가 한 번만 실행하게 하는 키 (계약의 Idempotency-Key) */
const newKey = () => (crypto.randomUUID ? crypto.randomUUID()
  : `${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 12)}`);

/** 환기장치 카드 목록을 /devices 결과로 다시 만든다 (기기 구성이 바뀔 때마다 buildLayout 이 부른다). */
function buildControl() {
  if (!isManager()) return;
  const vents = [...S.devices.values()].filter((d) => d.type === "vent")
    .sort((a, b) => a.room.localeCompare(b.room) || a.device_id.localeCompare(b.device_id));
  $("#vent-count").textContent = vents.length ? `${vents.length}대` : "";
  const box = $("#vent-list");
  if (!vents.length) { box.replaceChildren(h("div", { class: "placeholder" }, "환기장치가 없습니다.")); return; }
  box.replaceChildren(...vents.map((dev) => {
    const e = dev.els;
    e.ventDot = h("i", { class: "dot" });
    e.ventState = h("span", { class: "vstate" }, "—");
    e.ventPower = h("span", { class: "vpower" });
    e.ventSeen = h("span", { class: "note" });
    e.ventSwitch = h("button", {
      class: "switch", role: "switch", "aria-checked": "false",
      onclick: () => sendCommand(dev),
    }, h("span", { class: "knob" }));
    e.ventNote = h("div", { class: "vnote" });
    e.ventCard = h("div", { class: "vent-card", dataset: { device: dev.device_id } },
      h("div", { class: "row" },
        e.ventDot, h("code", {}, dev.device_id),
        h("span", { class: "vroom", title: "이 방 열기", onclick: () => openRoom(dev.room) },
          h("span", { class: "ficon" }, "#"), dev.room),
        h("span", { class: "grow" }), e.ventSwitch),
      h("div", { class: "row" }, e.ventState, e.ventPower, h("span", { class: "grow" }), e.ventSeen),
      e.ventNote);
    return e.ventCard;
  }));
  S.devices.forEach((d) => { if (d.type === "vent") updateVentCard(d); });
}

/** 카드 하나를 지금 값 · 상태 · 진행 중인 명령에 맞춘다. */
function updateVentCard(dev) {
  const e = dev.els;
  if (!e.ventCard) return;
  setDot(e.ventDot, dev.status);
  const state = dev.data?.state;
  const on = state === "on";
  e.ventState.textContent = state ? state.toUpperCase() : "—";
  e.ventState.classList.toggle("on", on);
  e.ventPower.textContent = dev.data ? `${dev.data.power} W` : "";
  e.ventCard.classList.toggle("stale", dev.status === "stale");
  e.ventCard.classList.toggle("offline", dev.status === "offline");
  const p = S.pending.get(dev.device_id);
  const shown = p ? p.action === "on" : on;               // 처리 중에는 보내는 쪽으로 옮겨 두고 흐리게
  e.ventSwitch.classList.toggle("on", shown);
  e.ventSwitch.classList.toggle("busy", !!p);
  e.ventSwitch.disabled = !!p || !state;                  // 상태를 모르면 무엇을 보낼지 정할 수 없다
  e.ventSwitch.setAttribute("aria-checked", String(shown));
  e.ventSwitch.title = p ? "명령 처리 중…" : !state ? "상태 수신 대기 중" : on ? "끄기 (off 명령)" : "켜기 (on 명령)";
  e.ventNote.textContent = p ? `${p.action} 명령 처리 중…` : "";
  if (dev.status !== "online" && !p) e.ventNote.textContent = `${dev.status} — 명령이 실패할 수 있습니다`;
}

function refreshControlClocks(now) {
  for (const dev of S.devices.values()) {
    if (dev.type !== "vent" || !dev.els.ventSeen) continue;
    dev.els.ventSeen.textContent = dev.last_seen ? ago(now - dev.last_seen) : "수신 기록 없음";
  }
  if (S.pending.size) renderCommands(now);                // 대기 중 줄의 경과 시간
}

async function sendCommand(dev) {
  if (S.pending.has(dev.device_id) || !dev.data?.state) return;
  const action = dev.data.state === "on" ? "off" : "on";
  S.pending.set(dev.device_id, { action, t0: serverNow() });
  updateVentCard(dev);
  renderCommands();
  try {
    const res = await api.post(`/devices/${encodeURIComponent(dev.device_id)}/commands`, { action },
      { "Idempotency-Key": newKey() });
    // 응답의 state 는 서버가 확인한 상태다. 다음 측정값이 오기 전에도 스위치가 바로 맞게 반영한다
    if (res.state && dev.data) dev.data = { ...dev.data, state: res.state };
  } catch (err) {
    if (err instanceof api.AuthError) { S.pending.delete(dev.device_id); onFatal(err); return; }
    const why = err instanceof api.HttpError ? `오류 ${err.status}` : "연결 실패";
    S.cmdLocal.unshift({ device_id: dev.device_id, action, result: "failed", note: why,
                         created_at: S.pending.get(dev.device_id).t0, finished_at: serverNow() });
    S.cmdLocal.length = Math.min(S.cmdLocal.length, CMD_SHOW);
  } finally {
    S.pending.delete(dev.device_id);
    refreshDevice(dev);                                   // 카드 스위치 + 방 화면의 환기 타일
  }
  await loadCommands();
}

async function loadCommands() {
  if (!isManager()) return;
  try {
    S.commands = (await api.get(`/commands?limit=${CMD_SHOW}`)).items;
  } catch (e) {
    if (e instanceof api.AuthError) { onFatal(e); return; }
    console.warn("명령 기록 읽기 실패", e);
  }
  renderCommands();
}

/** 최근 명령: 대기 중인 것 → 서버 기록 + 화면에서만 실패한 것 (최신순) */
function renderCommands(now = serverNow()) {
  if (!isManager()) return;
  $("#cmd-section").hidden = false;
  const waiting = [...S.pending].map(([device_id, p]) => (
    { device_id, action: p.action, result: "pending", created_at: p.t0, requested_by: S.me.username }));
  const done = [...S.commands, ...S.cmdLocal].sort((a, b) => b.created_at - a.created_at).slice(0, CMD_SHOW);
  const items = [...waiting, ...done];
  const box = $("#cmd-list");
  if (!items.length) { box.replaceChildren(h("div", { class: "placeholder" }, "아직 보낸 명령이 없습니다.")); return; }
  box.replaceChildren(...items.map((c) => {
    const took = c.result === "pending" ? now - c.created_at : c.finished_at - c.created_at;
    const tip = [c.cmd_id, c.requested_by && `요청 ${c.requested_by}`, c.retried ? "재전송 1회" : null,
                 c.late_ack_at ? `늦은 ack ${hhmmssms(c.late_ack_at)}` : null, c.note].filter(Boolean).join(" · ");
    return h("div", { class: `cmd-item ${c.result}`, title: tip || null },
      h("div", { class: "c1" },
        h("span", { class: "time" }, hhmmss(c.created_at)),
        h("code", {}, c.device_id),
        h("span", { class: "act-name" }, c.action),
        h("span", { class: "grow" }),
        h("span", { class: "took" }, `${(Math.max(0, took) / 1000).toFixed(1)}초`)),
      h("div", { class: "c2" },
        h("span", { class: "res" }, c.note ? `${RESULT_NAME[c.result]} (${c.note})` : RESULT_NAME[c.result] || c.result),
        c.state && c.result !== "pending" ? h("span", { class: "note" }, `→ ${c.state}`) : null,
        h("span", { class: "grow" }),
        c.requested_by ? h("span", { class: "note" }, c.requested_by) : null));
  }));
}

// ---------------------------------------------------------------- SSE
function onReading(r) {
  const dev = upsertDevice({ device_id: r.device_id, type: r.type, room: r.room });
  if (S.layoutDirty) buildLayout();
  if (!addReading(dev, r)) return;
  refreshDevice(dev);
  renderAlertMarks();
  log("reading", r.device_id, brief(r));
}

function onStatus(s) {
  const prev = S.devices.get(s.device_id)?.status;
  const dev = upsertDevice(s);
  if (S.layoutDirty) buildLayout();
  if (prev && prev !== s.status) log("status", s.device_id, `${prev} → ${s.status}`);
  refreshDevice(dev);
  renderCounts();
}

function openEvents() {
  es = api.events();
  es.addEventListener("open", () => {
    const again = S.everConnected && !S.connected;
    S.connected = true;
    S.everConnected = true;
    renderConn();
    // 끊긴 동안의 기록 · 경보를 다시 읽어 빈 곳을 메운다 (이미 있는 seq · alert_id 는 걸러진다)
    if (again && S.ready) loadHistory().then(loadAlerts).catch(onFatal);
  });
  es.addEventListener("error", async () => {
    S.connected = false;
    renderConn();
    try {
      await api.get("/auth/me");                         // 401 이면 토큰 문제 → 로그인으로
    } catch (e) {
      if (e instanceof api.AuthError) showLogin("세션이 만료되었습니다. 다시 로그인하세요.");
    }
  });
  es.addEventListener("reading", (e) => {
    const r = JSON.parse(e.data);
    const skew = r.received_at - Date.now();
    S.skew = S.skewInit ? S.skew * 0.9 + skew * 0.1 : skew;
    S.skewInit = true;
    if (!S.ready) S.queue.push(r);
    else onReading(r);
  });
  es.addEventListener("status", (e) => onStatus(JSON.parse(e.data)));
  es.addEventListener("alert", (e) => {
    const a = JSON.parse(e.data);
    if (!addAlert(a)) return;
    log("alert", a.device_id, `⚠ ${ALERT_NAME[a.type] || a.type} · ${a.message}`);
    renderAlertList();
    renderAlertMarks();
  });
}

// ---------------------------------------------------------------- 시스템 통계
function renderStats(st) {
  const c = st.counts || {};
  const fmt = (v) => (typeof v === "number" ? v.toLocaleString() : v ?? "—");
  const rows = [
    ["토픽 prefix", st.topic_prefix],
    ["브로커 연결", st.mqtt_connected ? "연결됨" : "끊김"],
    ["수신", c.received || 0],
    ["저장", c.stored || 0],
    ["중복 제거", c.duplicate || 0],
    ["버린 메시지", st.invalid_total || 0],
    ["seq 재시작 감지", c.seq_reset || 0],
    ["status 메시지", c.status || 0],
    ["SSE 연결 수", st.sse_clients],
    ["SSE 버린 이벤트", st.sse_dropped],
    ["경보 생성", st.alerts_created],
    ["명령 발행", st.commands_published],
  ];
  $("#stats").replaceChildren(...rows.flatMap(([k, v]) => [h("dt", {}, k), h("dd", {}, fmt(v))]));
  const inv = Object.entries(st.invalid || {});
  $("#invalid-head").hidden = !inv.length;
  $("#invalid").replaceChildren(...inv.flatMap(([k, v]) => [h("dt", {}, k), h("dd", {}, fmt(v))]));
}

async function refreshStats() {
  try { renderStats(await api.get("/stats")); } catch (e) { if (e instanceof api.AuthError) onFatal(e); }
}

// ---------------------------------------------------------------- 고정 UI (활동 표시줄)
const pick = (sel, key, val) => $$(sel).forEach((el) => el.classList.toggle("on", el.dataset[key] === val));
const narrow = matchMedia("(max-width: 900px)");      // CSS 의 좁은 화면 기준과 같게
const setSide = (open) => document.body.classList.toggle("side-open", open);
$$(".act[data-view]").forEach((b) => b.addEventListener("click", () => {
  if (narrow.matches) {                                  // 좁은 화면: 겹쳐 뜬 사이드바 열기 · 닫기 (같은 아이콘을 다시 누르면 닫힘)
    const open = document.body.classList.contains("side-open");
    setSide(!(open && b.classList.contains("on")));
  }
  pick(".act[data-view]", "view", b.dataset.view);
  pick(".view", "view", b.dataset.view);
  if (b.dataset.view === "system") refreshStats();
  if (b.dataset.view === "control") loadCommands();      // 다른 manager 가 보낸 명령도 열 때마다 반영
}));
$(".main").addEventListener("pointerdown", () => setSide(false));      // 편집기를 누르면 겹친 사이드바를 닫는다

// 스크롤바: 사용자가 직접 스크롤하는 동안에만 보이게 한다 (끝나고 0.8초 뒤 숨김).
// 스크롤 이벤트 자체에 반응하면 로그 칸이 새 줄마다 맨 아래로 자동 스크롤할 때도 막대가 깜빡이므로,
// 사용자 동작(휠 · 스크롤바 누르고 끌기 · 키보드)이 일어난 스크롤 영역에만 표시를 붙인다.
const SCROLLERS = ".editor-body, .sidebar, .pane-log, .tabs";
const scrollHide = new WeakMap();   // 스크롤 영역 → 숨김 타이머
let barDrag = null;                 // 스크롤바를 누르고 끄는 중인 영역
function showBar(el, ms = 800) {
  if (!el) return;
  el.classList.add("scrolling");
  clearTimeout(scrollHide.get(el));
  scrollHide.set(el, setTimeout(() => { if (barDrag !== el) el.classList.remove("scrolling"); }, ms));
}
document.addEventListener("wheel", (e) => showBar(e.target.closest?.(SCROLLERS)), { passive: true, capture: true });
document.addEventListener("keydown", (e) => {
  if (["ArrowUp", "ArrowDown", "PageUp", "PageDown", "Home", "End", " "].includes(e.key)) showBar(document.activeElement?.closest?.(SCROLLERS));
}, true);
document.addEventListener("pointerdown", (e) => {
  const el = e.target.closest?.(SCROLLERS);
  // 스크롤바 위를 눌렀는지: 누른 곳이 내용 영역(clientWidth · clientHeight) 바깥이면 스크롤바다
  if (!el || e.target !== el || (e.offsetX < el.clientWidth && e.offsetY < el.clientHeight)) return;
  barDrag = el;
  showBar(el);
}, true);
window.addEventListener("pointerup", () => { if (barDrag) { const el = barDrag; barDrag = null; showBar(el); } }, true);
// (휠 관성 · 키 반복은 wheel · keydown 이 계속 들어와 표시가 이어진다. scroll 이벤트로는 연장하지 않는다 —
//  imu 처럼 초당 여러 줄이 오는 칸은 자동 스크롤이 끊이지 않아 막대가 계속 남기 때문)

// 사이드바 열고 닫는 탭 (« · »). 넓은 화면에서는 닫힌 상태를 기억해 두고, 좁은 화면에서는 겹쳐 뜬 사이드바를 열고 닫는다.
const sideToggle = $("#side-toggle");
const syncSideToggle = () => {
  const open = narrow.matches ? document.body.classList.contains("side-open") : !document.body.classList.contains("side-closed");
  $("#side-tab").textContent = open ? "«" : "»";
  sideToggle.title = open ? "사이드바 닫기" : "사이드바 열기";
};
const setSideClosed = (closed) => {
  document.body.classList.toggle("side-closed", closed);
  localStorage.setItem("sc.sideClosed", closed ? "1" : "0");
};
sideToggle.addEventListener("click", () => {
  if (narrow.matches) setSide(!document.body.classList.contains("side-open"));
  else setSideClosed(!document.body.classList.contains("side-closed"));
});
new MutationObserver(syncSideToggle).observe(document.body, { attributes: true, attributeFilter: ["class"] });
narrow.addEventListener("change", syncSideToggle);
setSideClosed(localStorage.getItem("sc.sideClosed") === "1");
syncSideToggle();
narrow.addEventListener("change", () => setSide(false));
new ResizeObserver(() => redrawVisible()).observe($("#editor-body"));

// ---------------------------------------------------------------- 시작
function tick() {
  const now = serverNow();
  $("#sb-clock").textContent = hhmmss(now);
  refreshClocks(now);
  refreshControlClocks(now);
  renderAlertMarks(now);                                 // 문 열림 120초처럼 시간만 흘러도 바뀌는 경보 표시
  redrawVisible();                                       // 시간이 흐르면 그래프도 왼쪽으로 흐른다
}

function onFatal(e) {
  if (e instanceof api.AuthError) { showLogin("다시 로그인하세요."); return; }
  console.error(e);
}

async function boot() {
  if (!api.token()) { showLogin(); return; }
  try {
    S.me = await api.get("/auth/me");
  } catch (e) {
    showLogin(e instanceof api.AuthError ? "" : "서버에 연결할 수 없습니다.");
    return;
  }
  $("#login").hidden = true;
  $("#user").textContent = S.me.username;                 // 이름 한 단어만, 역할은 마우스를 올리면
  $("#user").title = `역할: ${S.me.role}`;
  document.body.classList.add(`role-${S.me.role}`);
  if (!isManager()) $$('[data-view="control"]').forEach((el) => el.remove());   // 아이콘 · 사이드바 칸 모두

  const [stats, devices] = await Promise.all([api.get("/stats"), api.get("/devices")]);
  S.prefix = stats.topic_prefix || "";
  document.title = `Smart Campus — ${S.prefix}`;
  $("#cc-text").textContent = `smart-campus · ${S.prefix}`;
  $("#sb-prefix").textContent = `⇄ ${S.prefix}`;
  renderStats(stats);

  devices.forEach(upsertDevice);
  buildLayout();
  renderCounts();
  renderConn();

  openEvents();                                          // 기록을 읽는 동안 온 reading 은 queue 에 모인다
  await loadHistory();
  await loadAlerts();
  await loadCommands();
  S.ready = true;
  for (const r of S.queue.splice(0)) onReading(r);       // 겹치는 seq 는 addReading 이 걸러 낸다
  redrawVisible();

  tick();
  timers = [setInterval(tick, 1000), setInterval(refreshStats, 5000)];
}

boot().catch(onFatal);
