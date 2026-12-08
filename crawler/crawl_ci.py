#!/usr/bin/env python3
"""One crawler run (GitHub Actions, .github/workflows/crawl.yml), for every city in cities.json:

  1. load each city's crawl state (address -> outage group, per street) from the Worker's KV
  2. crawl for up to --minutes (and no later than --until), one thread per data source, each at its own polite pace:
     - Lvivoblenergo (Lviv oblast): one queue of streets over its cities, never-fetched ones first, the streets with
       the most OSM buildings first; ~7 s apart, 120 s pause on HTTP 429
     - YASNO (Kyiv, DTEK): per OSM street, the YASNO street id (once), then each numbered building's house id and
       group; ~1 request a second, pauses on 429
     Then streets older than REFRESH_DAYS are re-checked. Progress is saved every 25 streets.
  3. rebuild the maps of the cities that changed (build_map.py) and upload them, plus cities.json for the site

Env: SVITLO_URL (default https://svitlolviv.org), SVITLO_TOKEN (the Worker secret ADMIN_TOKEN).
Building outlines: data/<city>/osm-*.json (fetch_osm.py; the workflow caches them for a week)."""
import gzip, json, os, re, sys, threading, time, traceback, urllib.error, urllib.parse, urllib.request
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import build_map

URL = os.environ.get("SVITLO_URL", "https://svitlolviv.org").rstrip("/")
TOKEN = os.environ["SVITLO_TOKEN"]
POWER = "https://power-api.loe.lviv.ua/api"
YASNO = "https://app.yasno.ua/api/blackout-service/public/shutdowns/addresses/v2"
UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64)", "Accept": "application/ld+json"}
YUA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) svitlolviv.org-map", "Accept": "application/json"}
MINUTES = float(sys.argv[sys.argv.index("--minutes") + 1]) if "--minutes" in sys.argv else 20
UNTIL = float(sys.argv[sys.argv.index("--until") + 1]) if "--until" in sys.argv else 0   # unix time: hard end
ONLY = set(sys.argv[sys.argv.index("--only") + 1].split(",")) if "--only" in sys.argv else None   # e.g. a local run for one city
REFRESH_DAYS = 30                     # after the first pass, re-check streets older than this
SAVE_EVERY = 100                      # streets between progress saves (each save = 1-2 KV writes; free tier 1000/day)
UPLOAD_EVERY = 3 * 3600               # during a first pass, re-upload a city's map at most this often
lock = threading.Lock()               # build_map's module globals are shared: one configure() at a time

def log(*a):
    with lock: print(time.strftime("%H:%M:%S"), *a, flush=True)
def members(r): return r.get("hydra:member", []) if isinstance(r, dict) else r
def state_key(c): return c.get("state_key") or "state/%s.json.gz" % c["id"]
def map_keys(c):
    """KV keys of a city's map files: Lviv keeps the original names (the e15 phone reads them)"""
    if c.get("legacy_keys"): return {"bin": "map.bin.gz", "addr": "addr.txt", "ver": "map.ver"}
    return {"bin": "m/%s.bin.gz" % c["id"], "addr": "m/%s.addr.txt" % c["id"], "ver": "m/%s.ver" % c["id"]}

def admin(method, key, data=None):
    req = urllib.request.Request(f"{URL}/admin/kv/{key}", data=data, method=method,
                                 headers={"Authorization": f"Bearer {TOKEN}", "User-Agent": "svitlolviv-crawler"})
    try:
        with urllib.request.urlopen(req, timeout=120) as r: return r.read()
    except urllib.error.HTTPError as e:
        if method == "GET" and e.code == 404: return None
        raise

def get_json(url, headers=UA):
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=90) as r:
        return json.loads(r.read())

def load_kv(key):
    raw = admin("GET", key)
    return json.loads(gzip.decompress(raw)) if raw else {}

def save_merged(key, res, stamp=lambda v: v.get("t", 0)):
    """merge with what is stored now (newest entry wins: another run may have saved meanwhile), then store"""
    cur = load_kv(key)
    for k, v in cur.items():
        if k not in res or stamp(v) > stamp(res[k]): res[k] = v
    admin("PUT", key, gzip.compress(json.dumps(res, ensure_ascii=False).encode(), 9))

def osm_streets(c):
    """OSM street name -> {house numbers} of the city's numbered buildings (same rules as the map)"""
    with lock:
        build_map.configure(c)
        blds, _ = build_map.collect()
    out = {}
    for b in blds:
        if b[1] and b[2]: out.setdefault(b[1], set()).update(x.strip() for x in b[2].replace(";", ",").split(",") if x.strip())
    return out

# ---------------- Lvivoblenergo ----------------
def crawl_loe(cities, state, t_end, rep):
    queue, todo_n = [], 0
    for c in cities:
        streets = members(get_json(f"{POWER}/pw_streets?pagination=false&city.id={c['loe_city']}"))
        names = osm_streets(c)
        m = build_map.street_match({str(s["id"]): s["name"] for s in streets}, set(names))
        w = Counter()
        for name, sid in m.items(): w[sid] += len(names[name])
        res = state[c["id"]]
        on_map = [s for s in streets if w[str(s["id"])] > 0]
        todo = [(w[str(s["id"])], c, s) for s in on_map if str(s["id"]) not in res]
        old = [(res[str(s["id"])].get("t", 0), c, s) for s in on_map
               if str(s["id"]) in res and time.time() - res[str(s["id"])].get("t", 0) > REFRESH_DAYS * 86400]
        queue += [("new",) + t for t in todo] + [("old",) + t for t in old]
        todo_n += len(todo)
        log(f"{c['id']}: {len(on_map)} streets with buildings on the map, {len(todo)} never fetched, {len(old)} to refresh")
        time.sleep(3)
    queue.sort(key=lambda q: (0, -q[1]) if q[0] == "new" else (1, q[1]))
    pause, blocked, dirty = 7.0, 0, set()
    while queue and time.time() < t_end - 60:
        kind, _, c, s = queue[0]
        try:
            m = members(get_json(f"{POWER}/pw_accounts?pagination=false&city.id={c['loe_city']}&street.id={s['id']}"))
        except urllib.error.HTTPError as e:
            e.close()
            if e.code == 429:
                blocked += 1; pause = min(30.0, pause + 1.5)
                log(f"LOE 429 (#{blocked}), waiting 120 s, pace {pause:.1f} s")
                if blocked >= 6 and rep["fetched"] == 0: log("only 429s - Lvivoblenergo may block this network"); break
                time.sleep(120); continue
            if e.code == 403: log("LOE HTTP 403 - Lvivoblenergo blocks this network"); break
            log(f"{c['id']} {s['name']}: HTTP {e.code}"); queue.append(queue.pop(0)); time.sleep(15); continue
        except Exception as e:
            log(f"{c['id']} {s['name']}: {e}"); queue.append(queue.pop(0)); time.sleep(15); continue
        b = {}
        for a in m:
            g = (a.get("chergGpv") or "").strip(); bn = (a.get("buildingName") or "").strip()
            if bn: b.setdefault(bn, {}); b[bn][g] = b[bn].get(g, 0) + 1
        res = state[c["id"]]
        if res.get(str(s["id"]), {}).get("b") != b: rep["changed"][c["id"]] += 1
        res[str(s["id"])] = {"name": s["name"], "b": b, "t": int(time.time())}
        dirty.add(c["id"]); queue.pop(0); rep["fetched"] += 1
        if rep["fetched"] % SAVE_EVERY == 0:
            for cid in sorted(dirty): save_merged(state_key(build_map.city_cfg(cid)), state[cid])
            dirty.clear(); log(f"LOE: {rep['fetched']} streets fetched, {len(queue)} left, state saved")
        pause = max(5.0, pause * 0.98)
        time.sleep(pause)
    for cid in sorted(dirty): save_merged(state_key(build_map.city_cfg(cid)), state[cid])
    rep["left"] = sum(1 for q in queue if q[0] == "new"); rep["blocked"] = blocked
    log(f"LOE done: {rep['fetched']} streets fetched, never-fetched left {rep['left']}")

# ---------------- YASNO (Kyiv, DTEK) ----------------
class Yasno:
    def __init__(self, c):
        self.q = f"regionId={c['yasno_region']}&dsoId={c['yasno_dso']}"
        self.pause, self.blocked, self.n = 1.0, 0, 0
    def get(self, path, **params):
        """one request; None on 404 (no such street/house); waits and retries on 429/5xx"""
        url = f"{YASNO}/{path}?{self.q}&" + urllib.parse.urlencode(params)
        for attempt in range(6):
            time.sleep(self.pause)
            try:
                self.n += 1
                r = get_json(url, YUA)
                self.pause = max(1.0, self.pause * 0.97)
                return r
            except urllib.error.HTTPError as e:
                e.close()
                if e.code == 404: return None
                if e.code in (429, 503, 502):
                    self.blocked += 1; self.pause = min(20.0, self.pause + 1.0)
                    log(f"YASNO HTTP {e.code} (#{self.blocked}), waiting {60 * (attempt + 1)} s, pace {self.pause:.1f} s")
                    time.sleep(60 * (attempt + 1)); continue
                if e.code == 403: raise RuntimeError("YASNO HTTP 403 - blocked")
                log(f"YASNO HTTP {e.code} on {path}"); return None
            except Exception as e:
                log(f"YASNO {path}: {e}"); time.sleep(10)
        raise RuntimeError("YASNO keeps refusing")

def crawl_yasno(c, state, t_end, rep):
    """per OSM street: its YASNO street id (cached in the meta state), then each numbered building's group"""
    res, meta_key = state[c["id"]], "state/%s-meta.json.gz" % c["id"]
    meta = load_kv(meta_key)
    resolved = meta.setdefault("resolved", {})     # OSM street name -> [yasno street id or None, time]
    nohouse = meta.setdefault("nohouse", {})       # "<street id>|<house>" -> time: YASNO doesn't know it
    names = osm_streets(c)
    known = lambda yid: {build_map.norm_num(h) for h in res.get(str(yid), {}).get("b", {})}
    missing = {}                                   # street id -> house numbers YASNO doesn't know
    for k in nohouse:
        sid, num = k.split("|", 1); missing.setdefault(sid, set()).add(num)
    todo, old = [], []
    for n, houses in names.items():
        r = resolved.get(n)
        if r is None: todo.append((len(houses), n))
        elif r[0] is not None:
            st = res.get(str(r[0]))
            if not st or time.time() - st.get("t", 0) > REFRESH_DAYS * 86400: old.append((st.get("t", 0) if st else 0, n))
            elif {build_map.norm_num(h) for h in houses} - known(r[0]) - missing.get(str(r[0]), set()):
                todo.append((len(houses), n))         # new numbered buildings in OSM since the street was crawled
    todo.sort(reverse=True); old.sort()
    queue = [("new", n) for _, n in todo] + [("old", n) for _, n in old]
    log(f"{c['id']}: {len(names)} OSM streets with numbered buildings, {len(todo)} to fetch, {len(old)} to refresh")
    y, done, dirty = Yasno(c), 0, False
    def save():
        save_merged(state_key(c), res)
        save_merged(meta_key, meta, stamp=lambda v: v[1] if isinstance(v, list) else (v if isinstance(v, (int, float)) else 0))
    try:
        while queue and time.time() < t_end - 60:
            kind, n = queue.pop(0)
            r = resolved.get(n)
            if r is None or kind == "old" and r[0] is None:
                main = sorted(build_map.parse(n)[1], key=len, reverse=True)
                cands = y.get("streets", query=main[0]) if main else []
                cand = {str(s["id"]): s["value"] for s in (cands or [])}
                m = build_map.street_match(cand, {n})
                r = resolved[n] = [int(m[n]) if n in m else None, int(time.time())]
                if r[0] is not None: res.setdefault(str(r[0]), {"name": cand[str(r[0])], "b": {}, "t": 0})
            if r[0] is None: continue
            yid, st = r[0], res[str(r[0])]
            have = {build_map.norm_num(h): h for h in st["b"]}
            listed = {}                                  # norm number -> (house id, value) from house searches
            searched = set()                             # query strings already sent for this street
            changed = False
            for h in sorted(names[n]):
                nh = build_map.norm_num(h)
                if time.time() > t_end - 60: break
                if kind == "new" and (nh in have or f"{yid}|{nh}" in nohouse): continue
                digits = re.match(r"\d+", h)
                qs = digits.group(0) if digits else h
                if nh not in listed and qs not in searched:   # search by the leading digits: "15А" -> "15" (shared)
                    searched.add(qs)
                    for x in y.get("houses", streetId=yid, query=qs) or []:
                        listed.setdefault(build_map.norm_num(x["value"]), (x["id"], x["value"]))
                if nh not in listed: nohouse[f"{yid}|{nh}"] = int(time.time()); continue
                hid, value = listed[nh]
                g = y.get("group", streetId=yid, houseId=hid)
                if not g or "group" not in g: nohouse[f"{yid}|{nh}"] = int(time.time()); continue
                new = {f"{g['group']}.{g.get('subgroup') or 1}": 1}
                if st["b"].get(value) != new: changed = True
                st["b"][value] = new
            st["t"] = int(time.time()); dirty = True; done += 1
            if changed: rep["changed"][c["id"]] += 1
            if done % SAVE_EVERY == 0:
                save(); dirty = False
                log(f"{c['id']}: {done} streets, {y.n} YASNO requests, {len(queue)} left, state saved")
    except RuntimeError as e:
        log(f"{c['id']}: stopped: {e}")
    if dirty: save()
    rep["fetched"] += done
    rep["left"] += sum(1 for q in queue if q[0] == "new"); rep["blocked"] += y.blocked
    log(f"{c['id']} done: {done} streets, {y.n} YASNO requests, never-fetched left {sum(1 for q in queue if q[0] == 'new')}")

# ---------------- Prykarpattyaoblenergo (Ivano-Frankivsk) ----------------
OEIF = "https://be-svitlo.oe.if.ua"
OUA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) svitlolviv.org-map", "Accept": "application/json",
       "Content-Type": "application/json", "Origin": "https://svitlo.oe.if.ua"}

OEIF_WORKERS, OEIF_PAUSE = 2, 0.5      # two lookups in flight, 0.5 s apart each: ~1.7 requests/s (they answer in ~0.8 s)

class OeIf:
    """their outage site's address search: "<city>,<street>,<house>" -> queues (1.1 .. 6.2)"""
    def __init__(self, c):
        self.city, self.pause, self.blocked, self.n = c["oe_city"], OEIF_PAUSE, 0, 0
    def search(self, street, house):
        """{queue: 1, ..} (several when the address spans queues: HTTP 300), {"none": 1} (address known, not in the
        hourly schedule), or None (address not found)"""
        body = json.dumps({"accountNumber": "", "userSearchChoice": "pob", "address": f"{self.city},{street},{house}"}).encode()
        for attempt in range(6):
            time.sleep(self.pause)
            try:
                self.n += 1
                req = urllib.request.Request(f"{OEIF}/schedule-by-search", data=body, headers=OUA, method="POST")
                with urllib.request.urlopen(req, timeout=60) as r: d = json.loads(r.read())
                self.pause = max(OEIF_PAUSE, self.pause * 0.97)
                cur = d.get("current") or {}
                if cur.get("hasQueue") == "yes" and cur.get("queue"): return {f"{cur['queue']}.{cur.get('subQueue') or 1}": 1}
                return {"none": 1}
            except urllib.error.HTTPError as e:
                try: d = json.loads(e.read())
                except Exception: d = {}
                e.close()
                if e.code == 404: return None
                if e.code == 300:                      # "may fall under several queues"
                    qs = (d.get("current") or {}).get("possibleQueues") or []
                    return {q: 1 for q in qs} or None
                if e.code in (429, 502, 503):
                    self.blocked += 1; self.pause = min(20.0, self.pause + 1.0)
                    log(f"OE IF HTTP {e.code} (#{self.blocked}), waiting {60 * (attempt + 1)} s, pace {self.pause:.1f} s")
                    time.sleep(60 * (attempt + 1)); continue
                if e.code == 403: raise RuntimeError("OE IF HTTP 403 - blocked")
                log(f"OE IF HTTP {e.code} for {street}, {house}"); return None
            except Exception as e:
                log(f"OE IF {street}, {house}: {e}"); time.sleep(10)
        raise RuntimeError("OE IF keeps refusing")

def street_variants(osm_name):
    """how their address search may spell an OSM street: "вулиця Тараса Шевченка" -> "Тараса Шевченка",
    "Шевченка" (their usual style: "Коновальця", "Бандери"), "Тараса Шевченка", "Шевченка Тараса"; type words dropped"""
    w = [x for x in osm_name.split() if x.lower().rstrip(".") not in build_map.TYPES]
    out = [w[-1], " ".join(w), " ".join([w[-1]] + w[:-1])] if w else []   # their own style: surname only
    return [v for i, v in enumerate(out) if v and v not in out[:i]]

def crawl_oeif(c, state, t_end, rep):
    """per OSM street: the spelling their search knows (found once, on the first houses), then every numbered
    building's queue. State is keyed by the OSM street name, so the map builder matches it directly."""
    res, meta_key = state[c["id"]], "state/%s-meta.json.gz" % c["id"]
    meta = load_kv(meta_key)
    resolved = meta.setdefault("resolved", {})     # OSM street name -> [their spelling or None, time]
    nohouse = meta.setdefault("nohouse", {})       # "<OSM street>|<house>" -> time: their search doesn't know it
    names = osm_streets(c)
    natural = lambda h: (int(re.match(r"\d*", h).group(0) or 0), h)
    todo, old = [], []
    for n, houses in names.items():
        r, st = resolved.get(n), res.get(n)
        if r is None: todo.append((len(houses), n))
        elif r[0] is not None:
            if not st or time.time() - st.get("t", 0) > REFRESH_DAYS * 86400: old.append((st.get("t", 0) if st else 0, n))
            elif set(houses) - set(st["b"]) - {k.split("|", 1)[1] for k in nohouse if k.startswith(n + "|")}:
                todo.append((len(houses), n))
    todo.sort(reverse=True); old.sort()
    queue = [("new", n) for _, n in todo] + [("old", n) for _, n in old]
    log(f"{c['id']}: {len(names)} OSM streets with numbered buildings, {len(todo)} to fetch, {len(old)} to refresh")
    o, done, dirty = OeIf(c), 0, False
    def lookup(spell, h):                          # the house as OSM writes it, then lower-case ("15А" -> "15а")
        g = o.search(spell, h)
        if g is None and h.lower() != h: g = o.search(spell, h.lower())
        return g
    def save():
        save_merged(state_key(c), res)
        save_merged(meta_key, meta, stamp=lambda v: 0)
    try:
        while queue and time.time() < t_end - 60:
            kind, n = queue.pop(0)
            houses = sorted(names[n], key=natural)
            r = resolved.get(n)
            changed = False
            if r is None or kind == "old" and r[0] is None:
                spell = None
                for v in street_variants(n):
                    for h in houses[:3]:
                        g = lookup(v, h)
                        if g is not None:
                            spell = v; changed = True
                            res.setdefault(n, {"name": n, "b": {}, "t": 0})["b"][h] = g; break
                    if spell: break
                r = resolved[n] = [spell, int(time.time())]
            if r[0] is not None:
                st = res.setdefault(n, {"name": n, "b": {}, "t": 0})
                want = [h for h in houses if not (kind == "new" and (h in st["b"] or f"{n}|{h}" in nohouse))]
                def one(h, spell=r[0]):
                    if time.time() > t_end - 60: return h, False, None
                    return h, True, lookup(spell, h)
                with ThreadPoolExecutor(OEIF_WORKERS) as ex:
                    for h, ran, g in ex.map(one, want):
                        if not ran: continue
                        if g is None: nohouse[f"{n}|{h}"] = int(time.time()); continue
                        if st["b"].get(h) != g: changed = True
                        st["b"][h] = g
                st["t"] = int(time.time())
            dirty = True; done += 1
            if changed: rep["changed"][c["id"]] += 1
            if done % SAVE_EVERY == 0:
                save(); dirty = False
                log(f"{c['id']}: {done} streets, {o.n} requests, {len(queue)} left, state saved")
    except RuntimeError as e:
        log(f"{c['id']}: stopped: {e}")
    if dirty: save()
    rep["fetched"] += done
    left = sum(1 for q in queue if q[0] == "new")
    rep["left"] += left; rep["blocked"] += o.blocked
    log(f"{c['id']} done: {done} streets, {o.n} requests, never-fetched left {left}")

# ---------------- main ----------------
def main():
    t_end = time.time() + MINUTES * 60
    if UNTIL: t_end = min(t_end, UNTIL)                # the job's own time limit (OSM downloads may eat some)
    cities = [c for c in build_map.CITIES
              if os.path.exists(os.path.join(HERE, "data", c["id"], "osm-buildings.json")) and (not ONLY or c["id"] in ONLY)]
    skipped = [c["id"] for c in build_map.CITIES if c not in cities]
    if skipped: log("no OpenStreetMap data, skipped this run:", ", ".join(skipped))
    state = {c["id"]: load_kv(state_key(c)) for c in cities}
    rep = {s: {"fetched": 0, "left": 0, "blocked": 0, "changed": Counter()} for s in ("loe", "yasno", "oeif")}

    loe = [c for c in cities if c.get("source", "loe") == "loe"]
    yas = [c for c in cities if c.get("source") == "yasno"]
    oe = [c for c in cities if c.get("source") == "oeif"]
    def guarded(fn, *a):                           # a crashing source must not hide: log it, keep the other going
        try: fn(*a)
        except Exception: log("crawler thread failed:\n" + traceback.format_exc())
    def yasno_all():
        for c in yas: crawl_yasno(c, state, t_end, rep["yasno"])
    threads = []
    if loe: threads.append(threading.Thread(target=guarded, args=(crawl_loe, loe, state, t_end, rep["loe"])))
    if yas: threads.append(threading.Thread(target=guarded, args=(yasno_all,)))
    def oeif_all():
        for c in oe: crawl_oeif(c, state, t_end, rep["oeif"])
    if oe: threads.append(threading.Thread(target=guarded, args=(oeif_all,)))
    for t in threads: t.start()
    for t in threads: t.join()

    changed = rep["loe"]["changed"] + rep["yasno"]["changed"] + rep["oeif"]["changed"]
    fetched = sum(r["fetched"] for r in rep.values())
    left = sum(r["left"] for r in rep.values())
    print(f"::notice::LOE {rep['loe']['fetched']} streets (left {rep['loe']['left']}, 429s {rep['loe']['blocked']}); "
          f"YASNO {rep['yasno']['fetched']} streets (left {rep['yasno']['left']}, refusals {rep['yasno']['blocked']}); "
          f"OE IF {rep['oeif']['fetched']} streets (left {rep['oeif']['left']}, refusals {rep['oeif']['blocked']}); "
          f"changed per city {dict(changed)}")
    if os.environ.get("GITHUB_OUTPUT"):            # chain the next run only while it makes progress
        with open(os.environ["GITHUB_OUTPUT"], "a") as f: f.write(f"more={'true' if left and fetched else 'false'}\n")

    # rebuild + upload the cities whose crawl data is newer than their map (or that have no map yet). While a first
    # pass is still running (more runs follow), a city's map is re-uploaded at most every UPLOAD_EVERY: each upload
    # costs 4 KV writes and the free tier allows 1000 a day. The run that finishes the pass uploads whatever is left.
    raw = admin("GET", "cities.json")
    index = {e["id"]: e for e in json.loads(raw)} if raw else {}
    for c in cities:
        k = map_keys(c)
        e = index.get(c["id"])
        newest = max((v.get("t", 0) for v in state[c["id"]].values() if isinstance(v, dict)), default=0)
        if e and newest <= e.get("version", 0): continue               # map already has all crawled data
        if e and left and time.time() - e.get("version", 0) < UPLOAD_EVERY: continue
        json.dump(state[c["id"]], open(os.path.join(HERE, "data", c["id"], "loe-groups.json"), "w"), ensure_ascii=False)
        info = build_map.main(c)
        out = build_map.OUT
        admin("PUT", k["bin"], gzip.compress(open(os.path.join(out, "map.bin"), "rb").read(), 9))
        admin("PUT", k["addr"], open(os.path.join(out, "addr.txt"), "rb").read() or b"\n")   # KV refuses empty values
        admin("PUT", k["ver"], open(os.path.join(out, "map.ver"), "rb").read())     # last: clients see it only now
        index[c["id"]] = {"id": c["id"], "name": c["name"], "source": c.get("source", "loe"),
                          "loe_city": c.get("loe_city"), **info}
        log(f"uploaded {c['id']} map {info['version']}: {info['polygons']} buildings, {info['matched']} with a group")
    order = [c["id"] for c in build_map.CITIES]
    lst = [index[i] for i in order if i in index]
    if raw is None or json.dumps(lst, sort_keys=True) != json.dumps(json.loads(raw), sort_keys=True):
        admin("PUT", "cities.json", json.dumps(lst, ensure_ascii=False).encode())
    return 0 if fetched or not any(r["blocked"] for r in rep.values()) else 2

if __name__ == "__main__":
    sys.exit(main())
