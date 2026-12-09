/* 서버 API 호출. 모든 REST 요청에 JWT 를 Authorization 헤더로 붙이고, 401 이면 토큰을 지운다.
   SSE(EventSource)는 헤더를 못 붙이므로 ?token= 으로 보낸다 (계약 1절). */
const KEY = "sc.token";
const BASE = "/api/v1";

export class AuthError extends Error {}

export const token = () => localStorage.getItem(KEY);

export function setToken(t) {
  if (t) localStorage.setItem(KEY, t);
  else localStorage.removeItem(KEY);
}

export async function get(path) {
  const res = await fetch(BASE + path, { headers: { Authorization: `Bearer ${token()}` } });
  if (res.status === 401) {          // 토큰 없음 · 만료 · 앱 재시작으로 서명 키가 바뀜 → 다시 로그인
    setToken(null);
    throw new AuthError("unauthorized");
  }
  if (!res.ok) throw new Error(`${res.status} ${path}`);
  return res.json();
}

/** 서버가 2xx 가 아닌 응답을 줬을 때. status 로 403 · 404 · 422 를 구분한다. */
export class HttpError extends Error {
  constructor(status, path) { super(`${status} ${path}`); this.status = status; }
}

/** JSON 본문 POST. headers 로 Idempotency-Key 같은 헤더를 더 붙인다. */
export async function post(path, body, headers = {}) {
  const res = await fetch(BASE + path, {
    method: "POST",
    headers: { Authorization: `Bearer ${token()}`, "Content-Type": "application/json", ...headers },
    body: JSON.stringify(body),
  });
  if (res.status === 401) {
    setToken(null);
    throw new AuthError("unauthorized");
  }
  if (!res.ok) throw new HttpError(res.status, path);
  return res.json();
}

/** 성공하면 {access_token, role}, 비밀번호가 틀리면 null. */
export async function login(username, password) {
  const res = await fetch(BASE + "/auth/login", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ username, password }),
  });
  if (res.status === 401) return null;
  if (!res.ok) throw new Error(`${res.status} login`);
  const body = await res.json();
  setToken(body.access_token);
  return body;
}

/** 한 기기의 측정값을 from 이후로 모두 읽는다 (커서 페이지를 따라간다). */
export async function readings(deviceId, from, maxPages = 5) {
  const items = [];
  let cursor = null;
  for (let i = 0; i < maxPages; i++) {
    const q = new URLSearchParams({ device_id: deviceId, from: String(from), limit: "10000" });
    if (cursor) q.set("cursor", cursor);
    const page = await get(`/readings?${q}`);
    items.push(...page.items);
    if (!page.next) break;
    cursor = page.next;
  }
  return items;
}

export function events() {
  return new EventSource(`${BASE}/events?token=${encodeURIComponent(token())}`);
}
