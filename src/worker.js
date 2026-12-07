// svitlolviv.org - unofficial map of which houses in Lviv and other towns of Lviv oblast have electricity.
// Data: building outlines (c) OpenStreetMap contributors (ODbL), outage groups and schedules from Lvivoblenergo's
// public site (poweron.loe.lviv.ua). The GitHub crawler (crawler/, .github/workflows/crawl.yml) uploads the maps
// to KV; this Worker fetches the schedule + emergency outages every 5 minutes and serves everything to the web
// page and the e15 phone.
//
//   GET /cities.json         the cities on the map (id, name, map version, centre, building counts)
//   GET /m/<city>.bin        a city's buildings (LVM2 format, see build_map.py), gzip
//   GET /m/<city>.ver        its version          GET /m/<city>.addr.txt  address -> building index
//   GET /map.bin /map.ver /addr.txt   Lviv's map under its original names (the e15 phone reads these)
//   GET /sched.txt           Lviv oblast schedule + emergency outages ("acc" Lviv, "acc@<city>"), and "@kyiv ..."
//                            (YASNO) and "@ivano-frankivsk ..." (Prykarpattyaoblenergo) schedule lines
//   GET /status              JSON health                 everything else: the web page (public/)

const LOE = "https://api.loe.lviv.ua/api";
const PWR = "https://power-api.loe.lviv.ua/api";
const HDR = { "User-Agent": "svitlolviv.org (unofficial power map; 3 requests per 5 min)", Accept: "application/ld+json" };
const GROUPS = ["1.1", "1.2", "2.1", "2.2", "3.1", "3.2", "4.1", "4.2", "5.1", "5.2", "6.1", "6.2"];
const CITY_ID = /^[a-z0-9-]{1,40}$/;

async function getJSON(url) {
  const r = await fetch(url, { headers: HDR });
  if (!r.ok) throw new Error(`${url.replace(/https:\/\/[^/]+/, "")}: HTTP ${r.status}`);
  return r.json();
}
const members = (d) => (Array.isArray(d) ? d : d["hydra:member"] || []);
const mins = (s) => { const [h, m] = s.split(":").map(Number); return h * 60 + m; };

// KV keys of a city's map files: Lviv keeps the original names
function mapKey(id, kind) {
  if (id === "lviv") return { bin: "map.bin.gz", addr: "addr.txt", ver: "map.ver" }[kind];
  return { bin: `m/${id}.bin.gz`, addr: `m/${id}.addr.txt`, ver: `m/${id}.ver` }[kind];
}
async function cityList(env) {
  try { const t = await env.SVITLO.get("cities.json", { cacheTtl: 300 }); if (t) return JSON.parse(t); } catch (e) { /* fall back */ }
  return [{ id: "lviv", name: "Львів", loe_city: 693 }];
}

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

// Kyiv (DTEK Kyiv Electric Networks) through YASNO's public API: groups 1.1 .. 60.2, slots in minutes of the day
const YASNO_CITIES = [{ id: "kyiv", region: 25, dso: 902 }];
const kyivTime = new Intl.DateTimeFormat("uk-UA", { timeZone: "Europe/Kyiv", hour: "2-digit", minute: "2-digit",
  day: "2-digit", month: "2-digit", year: "numeric", hour12: false });
async function yasnoLines() {
  const out = [];
  for (const c of YASNO_CITIES) {
    const d = await getJSON(`https://app.yasno.ua/api/blackout-service/public/shutdowns/regions/${c.region}/dsos/${c.dso}/planned-outages`);
    const days = new Map();               // "YYYY-MM-DD" -> ["g 19.1 300-570 ...", ...]
    let updated = 0;
    for (const [g, v] of Object.entries(d)) {
      if (!/^\d+\.\d$/.test(g)) continue;
      updated = Math.max(updated, Date.parse(v.updatedOn) || 0);
      for (const which of ["today", "tomorrow"]) {
        const day = v[which];
        if (!day || day.status !== "ScheduleApplies" || !day.date) continue;
        const key = day.date.slice(0, 10);
        const iv = (day.slots || []).filter((s) => s.type === "Definite").map((s) => ` ${s.start}-${s.end}`).join("");
        if (!days.has(key)) days.set(key, []);
        days.get(key).push(`g ${g}${iv}`);
      }
    }
    if (updated) {
      const p = Object.fromEntries(kyivTime.formatToParts(new Date(updated)).map((x) => [x.type, x.value]));
      out.push(`@${c.id} info ${p.hour}:${p.minute} ${p.day}.${p.month}.${p.year}`);
    }
    for (const [day, lines] of [...days].sort()) { out.push(`@${c.id} day ${day}`); for (const l of lines) out.push(`@${c.id} ${l}`); }
  }
  return out;
}

// Ivano-Frankivsk (Prykarpattyaoblenergo): queues 1.1 .. 6.2, one request per queue, so every 15 minutes
async function oeifLines() {
  const id = "ivano-frankivsk", days = new Map();
  let info = "";
  for (const q of GROUPS) {
    const r = await fetch(`https://be-svitlo.oe.if.ua/schedule-by-queue?queue=${q}`,
      { headers: { "User-Agent": HDR["User-Agent"], Accept: "application/json", Origin: "https://svitlo.oe.if.ua" } });
    if (!r.ok) throw new Error(`OE IF queue ${q}: HTTP ${r.status}`);
    for (const d of await r.json()) {
      const [dd, mm, yy] = (d.eventDate || "").split(".");
      if (!yy) continue;
      const key = `${yy}-${mm}-${dd}`;
      if (!days.has(key)) days.set(key, new Map());
      days.get(key).set(q, (d.queues?.[q] || []).filter((s) => s.status === 1 && s.from && s.to)
        .map((s) => { const a = mins(s.from), b = mins(s.to); return ` ${a}-${b <= a ? 1440 : b}`; }).join(""));
      const ap = (d.scheduleApprovedSince || "").match(/(\d\d\.\d\d\.\d{4}) (\d\d:\d\d)/);
      if (ap && key >= (info.k || "")) info = { k: key, t: `${ap[2]} ${ap[1]}` };
    }
  }
  const out = info.t ? [`@${id} info ${info.t}`] : [];
  for (const [day, qs] of [...days].sort()) {
    out.push(`@${id} day ${day}`);
    for (const q of GROUPS) out.push(`@${id} g ${q}${qs.get(q) || ""}`);
  }
  return out;
}

// emergency outages in every Lvivoblenergo city on the map -> sched.txt lines ("acc <until> <idx...>" for Lviv,
// "acc@<id> ..." the other towns)
async function accidents(env) {
  const cities = (await cityList(env)).filter((c) => c.loe_city);
  const byLoe = new Map(cities.map((c) => [String(c.loe_city), c.id]));
  const q = cities.map((c) => `city.id[]=${c.loe_city}`).join("&");
  const list = [];
  for (let page = 1; page <= 10; page++) {
    const d = await getJSON(`${PWR}/pw_accidents?page=${page}&${q}`);
    list.push(...members(d));
    if (Array.isArray(d) || !d["hydra:view"]?.["hydra:next"]) break;
  }
  const indexes = new Map();               // city id -> Map("sid|house" -> "idx idx")
  async function index(id) {
    if (!indexes.has(id)) {
      const m = new Map();
      for (const l of ((await env.SVITLO.get(mapKey(id, "addr"))) || "").split("\n")) {
        const t = l.indexOf("\t");
        if (t > 0) m.set(l.slice(0, t), l.slice(t + 1));
      }
      indexes.set(id, m);
    }
    return indexes.get(id);
  }
  const out = new Map();                   // "<prefix> <until>" -> " idx idx ..."
  for (const a of list) {
    const loeCity = String(a.city?.id ?? (a.city?.["@id"] || "").split("/").pop());
    const id = byLoe.get(loeCity);
    if (!id) continue;
    const until = Math.floor((Date.parse(a.datePlanIn) || Date.now() + 4 * 3600e3) / 1000);
    if (until * 1000 <= Date.now()) continue;
    const sid = String(a.street?.id ?? (a.street?.["@id"] || "").split("/").pop());
    const ix = await index(id);
    for (const num of (a.buildingNames || "").split(",").map((s) => s.trim()).filter(Boolean)) {
      const idx = ix.get(`${sid}|${num}`);
      if (!idx) continue;
      const k = `${id === "lviv" ? "acc" : "acc@" + id} ${until}`;
      out.set(k, (out.get(k) || "") + " " + idx);
    }
  }
  return [...out].map(([k, v]) => k + v);
}

async function refresh(env) {
  let items = [];
  try { items = [await getJSON(`${LOE}/menu_items/238`), await getJSON(`${LOE}/menu_items/256`)]; } catch (e) { /* fall back */ }
  let days = parseSchedule(items);
  if (!days.length) days = parseSchedule(members(await getJSON(`${LOE}/menus?page=1&type=photo-grafic`)).flatMap((m) => m.menuItems || [m]));
  if (!days.length) throw new Error("no schedule in Lvivoblenergo's answer");

  const old = (await env.SVITLO.get("sched.txt")) || "";
  let acc = old.split("\n").filter((l) => /^acc[ @]/.test(l));   // keep the last ones if the request fails
  try { acc = await accidents(env); } catch (e) { /* emergency list unavailable */ }
  // other regions' schedules; each keeps its previous lines if its source fails
  const prev = (id) => old.split("\n").filter((l) => l.startsWith(`@${id} `));
  let kyiv = prev("kyiv"), ifr = prev("ivano-frankivsk");
  try { kyiv = await yasnoLines(); } catch (e) { /* YASNO unavailable */ }
  if (Math.floor(Date.now() / 60000) % 15 < 5 || !ifr.length) {      // the cron runs every 5 min: IF every 15
    try { ifr = await oeifLines(); } catch (e) { /* Prykarpattyaoblenergo unavailable */ }
  }
  const other = [...kyiv, ...ifr];

  const ver = ((await env.SVITLO.get("map.ver")) || "0").trim();
  const lines = [`map ${ver}`, `info ${days[days.length - 1].info}`];
  for (const d of days) {
    lines.push(`day ${d.day}`);
    for (const g of GROUPS) lines.push(`g ${g}` + (d.groups[g] || []).map(([a, b]) => ` ${a}-${b}`).join(""));
  }
  const text = [...lines, ...acc, ...other].join("\n") + "\n";
  if (text !== old) await env.SVITLO.put("sched.txt", text);   // KV writes only on change (free tier: 1000/day)
  return { changed: text !== old, days: days.map((d) => d.day), info: days[days.length - 1].info, emergency_lines: acc.length };
}

// ---- uploads from the crawler (GitHub Actions) ----
// PUT/GET /admin/kv/<key> with "Authorization: Bearer <ADMIN_TOKEN>" (a Worker secret); only these keys.
const ADMIN_KEY = /^(map\.bin\.gz|addr\.txt|map\.ver|cities\.json|state\/[a-z0-9-]{1,40}\.json\.gz|m\/[a-z0-9-]{1,40}\.(bin\.gz|addr\.txt|ver))$/;
async function admin(request, env, key) {
  const auth = request.headers.get("Authorization") || "";
  const want = `Bearer ${env.ADMIN_TOKEN || ""}`;
  const a = new TextEncoder().encode(auth), b = new TextEncoder().encode(want);
  let diff = a.length ^ b.length;                                   // constant-time compare
  for (let i = 0; i < b.length; i++) diff |= (a[i] ?? 0) ^ b[i];
  if (!env.ADMIN_TOKEN || diff) return new Response("forbidden\n", { status: 403 });
  if (!ADMIN_KEY.test(key)) return new Response("unknown key\n", { status: 404 });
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
const notYet = () => new Response("not uploaded yet\n", { status: 503, headers: { "Content-Type": TXT } });

async function serveText(env, key) {
  const t = await env.SVITLO.get(key, { cacheTtl: 300 });
  if (t === null) return notYet();
  return new Response(t, { headers: { "Content-Type": TXT, "Cache-Control": "public, max-age=300", ...cors } });
}
async function serveGz(request, env, key) {
  const gz = await env.SVITLO.get(key, { type: "arrayBuffer", cacheTtl: 300 });
  if (!gz) return notYet();
  const h = { "Content-Type": "application/octet-stream", "Cache-Control": "public, max-age=300", ...cors };
  if ((request.headers.get("Accept-Encoding") || "").includes("gzip"))
    return new Response(gz, { headers: { ...h, "Content-Encoding": "gzip" }, encodeBody: "manual" });
  return new Response(new Response(gz).body.pipeThrough(new DecompressionStream("gzip")), { headers: h });
}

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
    if (p === "/cities.json") {
      return new Response(JSON.stringify(await cityList(env)), {
        headers: { "Content-Type": "application/json", "Cache-Control": "public, max-age=300", ...cors } });
    }
    if (p === "/map.bin") return serveGz(request, env, mapKey("lviv", "bin"));
    if (p === "/map.ver") return serveText(env, mapKey("lviv", "ver"));
    if (p === "/addr.txt") return serveText(env, mapKey("lviv", "addr"));
    const m = p.match(/^\/m\/([a-z0-9-]{1,40})\.(bin|ver|addr\.txt)$/);
    if (m && CITY_ID.test(m[1])) {
      if (m[2] === "bin") return serveGz(request, env, mapKey(m[1], "bin"));
      return serveText(env, mapKey(m[1], m[2] === "ver" ? "ver" : "addr"));
    }
    if (p.startsWith("/admin/kv/")) return admin(request, env, decodeURIComponent(p.slice(10)));
    if (p === "/status") {
      const [ver, sched, cities] = await Promise.all([env.SVITLO.get("map.ver"), env.SVITLO.get("sched.txt"), cityList(env)]);
      const s = { map_version: ver && Number(ver), cities: cities.map((c) => c.id),
                  schedule: (sched || "").split("\n").filter((l) => /^(info|day) /.test(l)),
                  emergency_lines: (sched || "").split("\n").filter((l) => /^acc[ @]/.test(l)).length };
      return new Response(JSON.stringify(s, null, 1), { headers: { "Content-Type": "application/json", ...cors } });
    }
    return env.ASSETS.fetch(request);
  },
};
