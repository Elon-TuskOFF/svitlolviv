#!/usr/bin/env python3
"""One crawler run (GitHub Actions, .github/workflows/crawl.yml):

  1. load the crawl state (Lvivoblenergo address -> outage group, per street) from the Worker's KV
  2. fetch streets for up to --minutes: first the ones never fetched (most buildings first), then ones older than
     a week (sequential, ~7 s apart, 120 s pause on HTTP 429 - the same polite pace as the old laptop crawler)
  3. save the state back, rebuild map.bin (build_map.py) and upload map.bin.gz + addr.txt + map.ver

Env: SVITLO_URL (default https://svitlolviv.org), SVITLO_TOKEN (the Worker secret ADMIN_TOKEN).
Building outlines: data/osm-*.json (fetch_osm.py; the workflow caches them for a week)."""
import gzip, json, math, os, sys, time, urllib.error, urllib.request
from collections import Counter

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import build_map

URL = os.environ.get("SVITLO_URL", "https://svitlolviv.org").rstrip("/")
TOKEN = os.environ["SVITLO_TOKEN"]
POWER = "https://power-api.loe.lviv.ua/api"
CITY = 693
UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64)", "Accept": "application/ld+json"}
D, OUT = build_map.D, build_map.OUT
MINUTES = float(sys.argv[sys.argv.index("--minutes") + 1]) if "--minutes" in sys.argv else 20
REFRESH_DAYS = 7                      # after the first pass, re-check streets older than this

def log(*a): print(time.strftime("%H:%M:%S"), *a, flush=True)
def members(r): return r.get("hydra:member", []) if isinstance(r, dict) else r

def admin(method, key, data=None):
    req = urllib.request.Request(f"{URL}/admin/kv/{key}", data=data, method=method,
                                 headers={"Authorization": f"Bearer {TOKEN}", "User-Agent": "svitlolviv-crawler"})
    try:
        with urllib.request.urlopen(req, timeout=120) as r: return r.read()
    except urllib.error.HTTPError as e:
        if method == "GET" and e.code == 404: return None
        raise

def save_state(res):
    """merge with what is stored now (newest street wins: another run may have saved meanwhile), then store"""
    raw = admin("GET", "state/loe-groups.json.gz")
    cur = json.loads(gzip.decompress(raw)) if raw else {}
    for sid, v in cur.items():
        if sid not in res or v.get("t", 0) > res[sid].get("t", 0): res[sid] = v
    admin("PUT", "state/loe-groups.json.gz", gzip.compress(json.dumps(res, ensure_ascii=False).encode(), 9))

def get_json(url):
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=90) as r:
        return json.loads(r.read())

def street_weights(streets):
    """OSM buildings inside the map radius per LOE street id"""
    osm = json.load(open(os.path.join(D, "osm-buildings.json")))["elements"]
    cnt = Counter()
    for e in osm:
        t = e.get("tags", {})
        if "addr:housenumber" not in t or "addr:street" not in t: continue
        rs = build_map.rings_of(e)
        if not rs: continue
        xs = [p[0] for p in rs[0]]; ys = [p[1] for p in rs[0]]
        if math.hypot((min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2) * build_map.UNIT_MM / 1000 <= build_map.RADIUS_M:
            cnt[t["addr:street"]] += 1
    m = build_map.street_match({str(s["id"]): s["name"] for s in streets}, set(cnt))
    w = Counter()
    for name, sid in m.items(): w[sid] += cnt[name]
    return w

def main():
    t_end = time.time() + MINUTES * 60
    os.makedirs(D, exist_ok=True); os.makedirs(OUT, exist_ok=True)
    raw = admin("GET", "state/loe-groups.json.gz")
    res = json.loads(gzip.decompress(raw)) if raw else {}
    log(f"state: {len(res)} streets")

    streets = members(get_json(f"{POWER}/pw_streets?pagination=false&city.id={CITY}"))
    json.dump(streets, open(os.path.join(D, "loe-streets.json"), "w"), ensure_ascii=False)
    w = street_weights(streets)
    order = sorted((s for s in streets if w[str(s["id"])] > 0), key=lambda s: -w[str(s["id"])])
    todo = [s for s in order if str(s["id"]) not in res]
    old = sorted((s for s in order if str(s["id"]) in res and time.time() - res[str(s["id"])].get("t", 0) > REFRESH_DAYS * 86400),
                 key=lambda s: res[str(s["id"])].get("t", 0))
    log(f"{len(order)} streets on the map, {len(todo)} never fetched, {len(old)} older than {REFRESH_DAYS} days")
    if not todo and os.environ.get("GITHUB_EVENT_NAME") == "schedule" and time.gmtime().tm_hour != 0:
        log("first pass complete; scheduled refreshes run only in the 00 UTC slot"); return 0
    if not todo: t_end = min(t_end, time.time() + 20 * 60)          # refresh runs: 20 min (Actions minutes)
    queue = todo + old
    pause, fetched, changed, blocked = 7.0, 0, 0, 0
    while queue and time.time() < t_end - 60:
        s = queue[0]
        try:
            m = members(get_json(f"{POWER}/pw_accounts?pagination=false&city.id={CITY}&street.id={s['id']}"))
        except urllib.error.HTTPError as e:
            e.close()
            if e.code == 429:
                blocked += 1; pause = min(30.0, pause + 1.5)
                log(f"429 (#{blocked}), waiting 120 s, pace {pause:.1f} s")
                if blocked >= 6 and fetched == 0: log("only 429s - Lvivoblenergo may block this network"); break
                time.sleep(120); continue
            if e.code == 403: log("HTTP 403 - Lvivoblenergo blocks this network"); break
            log(f"{s['name']}: HTTP {e.code}"); queue.append(queue.pop(0)); time.sleep(15); continue
        except Exception as e:
            log(f"{s['name']}: {e}"); queue.append(queue.pop(0)); time.sleep(15); continue
        b = {}
        for a in m:
            g = (a.get("chergGpv") or "").strip(); bn = (a.get("buildingName") or "").strip()
            if bn: b.setdefault(bn, {}); b[bn][g] = b[bn].get(g, 0) + 1
        if res.get(str(s["id"]), {}).get("b") != b: changed += 1
        res[str(s["id"])] = {"name": s["name"], "b": b, "t": int(time.time())}
        queue.pop(0); fetched += 1
        if fetched % 25 == 0:                      # progress is safe even if the run is cut off
            save_state(res); log(f"{fetched} fetched ({changed} new/changed), {len(queue)} left, state saved")
        pause = max(5.0, pause * 0.98)
        time.sleep(pause)
    left = sum(1 for s in order if str(s["id"]) not in res)
    log(f"run done: {fetched} streets fetched, {changed} new/changed, never-fetched left: {left}")
    print(f"::notice::fetched {fetched} streets ({changed} new/changed); never-fetched left {left}; 429s {blocked}")
    if os.environ.get("GITHUB_OUTPUT"):            # chain the next run only while it makes progress
        with open(os.environ["GITHUB_OUTPUT"], "a") as f: f.write(f"more={'true' if left and fetched else 'false'}\n")
    if not fetched: return 2 if blocked else 0

    save_state(res)
    if not changed: log("nothing changed, map stays"); return 0
    json.dump(res, open(os.path.join(D, "loe-groups.json"), "w"), ensure_ascii=False)
    build_map.main()
    admin("PUT", "map.bin.gz", gzip.compress(open(os.path.join(OUT, "map.bin"), "rb").read(), 9))
    admin("PUT", "addr.txt", open(os.path.join(OUT, "addr.txt"), "rb").read())
    admin("PUT", "map.ver", open(os.path.join(OUT, "map.ver"), "rb").read())     # last: clients see it only now
    log("uploaded map", open(os.path.join(OUT, "map.ver")).read().strip())
    return 0

if __name__ == "__main__":
    sys.exit(main())
