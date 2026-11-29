// svitlolviv.org - unofficial map of which Lviv houses have electricity.
// Data: building outlines (c) OpenStreetMap contributors (ODbL), outage groups and schedules from Lvivoblenergo's
// public site (poweron.loe.lviv.ua). The laptop crawler (~/android/linux/lviv) uploads the map to KV; this Worker
// fetches the schedule + emergency outages every 5 minutes and serves everything to the e15 phone and the web page.
//
//   GET /map.bin   buildings (LVM2 format, see build_map.py), gzip   GET /addr.txt  address -> building index
//   GET /map.ver   map version                                        GET /sched.txt schedule + emergencies
//   GET /status    JSON health                                        everything else: the web page (public/)

const LOE = "https://api.loe.lviv.ua/api";
const PWR = "https://power-api.loe.lviv.ua/api";
const HDR = { "User-Agent": "svitlolviv.org (unofficial power map; 2 requests per 5 min)", Accept: "application/ld+json" };
const GROUPS = ["1.1", "1.2", "2.1", "2.2", "3.1", "3.2", "4.1", "4.2", "5.1", "5.2", "6.1", "6.2"];

async function getJSON(url) {
  const r = await fetch(url, { headers: HDR });
  if (!r.ok) throw new Error(`${url.replace(/https:\/\/[^/]+/, "")}: HTTP ${r.status}`);
  return r.json();
}
const members = (d) => (Array.isArray(d) ? d : d["hydra:member"] || []);
const mins = (s) => { const [h, m] = s.split(":").map(Number); return h * 60 + m; };

// Lvivoblenergo's menu items -> [{day: "YYYY-MM-DD", info, groups: {"1.1": [[a, b], ...]}}]
function parseSchedule(items) {
  const days = new Map();
  for (const it of items) {
    const txt = (it.rawHtml || "").replace(/<[^>]*>/g, "\n").replace(/&nbsp;/g, " ");
    const md = txt.match(/Графік погодинних відключень на (\d\d)\.(\d\d)\.(\d{4})/);
    if (!md) continue;
    const day = `${md[3]}-${md[2]}-${md[1]}`;
    const mi = txt.match(/станом на (\d\d:\d\d \d\d\.\d\d\.\d{4})/);
    const groups = {};
    for (const gm of txt.matchAll(/Група (\d\.\d)\.([^\n]*)/g)) {
      groups[gm[1]] = [...gm[2].matchAll(/з (\d{1,2}:\d\d) до (\d{1,2}:\d\d)/g)].map(([, a, b]) => {
        const s = mins(a), e = mins(b);
        return [s, e <= s ? 1440 : e];
      });
    }
    if (Object.keys(groups).length) days.set(day, { day, info: mi ? mi[1] : "", groups });
  }
  return [...days.values()].sort((a, b) => a.day.localeCompare(b.day));
}

async function refresh(env) {
  let items = [];
  try { items = [await getJSON(`${LOE}/menu_items/238`), await getJSON(`${LOE}/menu_items/256`)]; } catch (e) { /* fall back */ }
  let days = parseSchedule(items);
  if (!days.length) days = parseSchedule(members(await getJSON(`${LOE}/menus?page=1&type=photo-grafic`)).flatMap((m) => m.menuItems || [m]));
  if (!days.length) throw new Error("no schedule in Lvivoblenergo's answer");

  const old = (await env.SVITLO.get("sched.txt")) || "";
  let acc = old.split("\n").filter((l) => l.startsWith("acc "));          // keep the last ones if this fails
  try {
    const list = members(await getJSON(`${PWR}/pw_accidents?page=1&otg.id=28&city.id=693`));
    acc = [];
    if (list.length) {
      const index = new Map();
      for (const l of ((await env.SVITLO.get("addr.txt")) || "").split("\n")) {
        const t = l.indexOf("\t");
        if (t > 0) index.set(l.slice(0, t), l.slice(t + 1));
      }
      const byUntil = new Map();
      for (const a of list) {
        const until = Math.floor((Date.parse(a.datePlanIn) || Date.now() + 4 * 3600e3) / 1000);
        const sid = String(a.street?.id ?? (a.street?.["@id"] || "").split("/").pop());
        for (const num of (a.buildingNames || "").split(",").map((s) => s.trim()).filter(Boolean)) {
          const idx = index.get(`${sid}|${num}`);
          if (idx) byUntil.set(until, (byUntil.get(until) || "") + " " + idx);
        }
      }
      for (const [u, idx] of byUntil) if (u * 1000 > Date.now()) acc.push(`acc ${u}${idx}`);
    }
  } catch (e) { /* emergency list unavailable: keep the previous lines */ }

  const ver = ((await env.SVITLO.get("map.ver")) || "0").trim();
  const lines = [`map ${ver}`, `info ${days[days.length - 1].info}`];
  for (const d of days) {
    lines.push(`day ${d.day}`);
    for (const g of GROUPS) lines.push(`g ${g}` + (d.groups[g] || []).map(([a, b]) => ` ${a}-${b}`).join(""));
  }
  const text = [...lines, ...acc].join("\n") + "\n";
  if (text !== old) await env.SVITLO.put("sched.txt", text);   // KV writes only on change (free tier: 1000/day)
  return { changed: text !== old, days: days.map((d) => d.day), info: days[days.length - 1].info, emergency_lines: acc.length };
}

// ---- uploads from the crawler (GitHub Actions: .github/workflows/crawl.yml) ----
// PUT/GET /admin/kv/<key> with "Authorization: Bearer <ADMIN_TOKEN>" (a Worker secret); only these keys.
const ADMIN_KEYS = new Set(["map.bin.gz", "addr.txt", "map.ver", "state/loe-groups.json.gz"]);
async function admin(request, env, key) {
  const auth = request.headers.get("Authorization") || "";
  const want = `Bearer ${env.ADMIN_TOKEN || ""}`;
  const a = new TextEncoder().encode(auth), b = new TextEncoder().encode(want);
  let diff = a.length ^ b.length;                                   // constant-time compare
  for (let i = 0; i < b.length; i++) diff |= (a[i] ?? 0) ^ b[i];
  if (!env.ADMIN_TOKEN || diff) return new Response("forbidden\n", { status: 403 });
  if (!ADMIN_KEYS.has(key)) return new Response("unknown key\n", { status: 404 });
  if (request.method === "PUT") {
    const body = await request.arrayBuffer();
    if (!body.byteLength) return new Response("empty\n", { status: 400 });
    await env.SVITLO.put(key, body);
    return new Response(`stored ${key} (${body.byteLength} bytes)\n`);
  }
  if (request.method === "GET") {
    const v = await env.SVITLO.get(key, { type: "arrayBuffer" });
    return v ? new Response(v, { headers: { "Content-Type": "application/octet-stream" } }) : new Response("none\n", { status: 404 });
  }
  return new Response("method\n", { status: 405 });
}

const TXT = "text/plain; charset=utf-8";
const cors = { "Access-Control-Allow-Origin": "*" };

export default {
  async scheduled(event, env, ctx) {
    ctx.waitUntil(refresh(env).catch((e) => console.log("refresh failed:", e.message)));
  },

  async fetch(request, env, ctx) {
    const url = new URL(request.url);
    if (url.hostname.startsWith("www.")) return Response.redirect(`https://${url.hostname.slice(4)}${url.pathname}`, 301);
    const p = url.pathname;
    if (p === "/sched.txt") {
      let t = await env.SVITLO.get("sched.txt", { cacheTtl: 60 });
      if (!t) { await refresh(env); t = await env.SVITLO.get("sched.txt"); }
      return new Response(t, { headers: { "Content-Type": TXT, "Cache-Control": "public, max-age=60", ...cors } });
    }
    if (p === "/map.ver" || p === "/addr.txt") {
      const t = await env.SVITLO.get(p.slice(1), { cacheTtl: 300 });
      if (t === null) return new Response("not uploaded yet\n", { status: 503, headers: { "Content-Type": TXT } });
      return new Response(t, { headers: { "Content-Type": TXT, "Cache-Control": "public, max-age=300", ...cors } });
    }
    if (p === "/map.bin") {
      const gz = await env.SVITLO.get("map.bin.gz", { type: "arrayBuffer", cacheTtl: 300 });
      if (!gz) return new Response("not uploaded yet\n", { status: 503, headers: { "Content-Type": TXT } });
      const h = { "Content-Type": "application/octet-stream", "Cache-Control": "public, max-age=300", ...cors };
      if ((request.headers.get("Accept-Encoding") || "").includes("gzip"))
        return new Response(gz, { headers: { ...h, "Content-Encoding": "gzip" }, encodeBody: "manual" });
      return new Response(new Response(gz).body.pipeThrough(new DecompressionStream("gzip")), { headers: h });
    }
    if (p.startsWith("/admin/kv/")) return admin(request, env, decodeURIComponent(p.slice(10)));
    if (p === "/status") {
      const [ver, sched] = await Promise.all([env.SVITLO.get("map.ver"), env.SVITLO.get("sched.txt")]);
      const s = { map_version: ver && Number(ver), schedule: (sched || "").split("\n").filter((l) => /^(info|day) /.test(l)),
                  emergency_lines: (sched || "").split("\n").filter((l) => l.startsWith("acc ")).length };
      return new Response(JSON.stringify(s, null, 1), { headers: { "Content-Type": "application/json", ...cors } });
    }
    return env.ASSETS.fetch(request);
  },
};
