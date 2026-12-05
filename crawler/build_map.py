#!/usr/bin/env python3
"""Join OpenStreetMap buildings of Lviv with Lvivoblenergo's address -> outage group table.

inputs : data/osm-buildings.json, data/osm-addr.json (fetch_osm.py), data/loe-groups.json (fetch_loe.py)
outputs: out/map.bin        geometry + group + label per building, read by the phone (ui/lviv.c)
         out/addr-index.json {"<loe street id>|<LOE house name>": [building index, ...]} for emergency outages
         out/addr.txt    the same as text lines "<sid>|<house>\t<idx> <idx>..." (the phone maps outages itself)
         out/map.ver     version number (unix time of the build)
         out/match-report.txt

map.bin (little endian):
  header  "LVM2" u32 version  i32 lat0*1e7  i32 lon0*1e7  u32 unit_mm  u32 nb  u32 nv  u32 nlabel_bytes  u32 radius_m
  nb x building  { u32 v0; u16 nv; u8 group; u8 flags; i16 minx, miny, maxx, maxy; u32 label }  (24 B)
  nv x vertex    { i16 x, y }    x east, y north, in units of unit_mm millimetres from (lat0, lon0)
  labels         UTF-8, NUL-terminated ("Стрийська, 94")
group: 0 = unknown, 1..12 = 1.1 1.2 2.1 ... 6.2, 13 = not in the hourly schedule (power stays on)
flags: 1 = address from an OSM address point inside the outline, 2 = no LOE data for its street (not matched or
       not crawled yet), 4 = several LOE groups in one building (the most common one is used),
       8 = LOE has the street but not this house number
"""
import json, math, os, re, struct, sys, time
from collections import Counter, defaultdict

HERE = os.path.dirname(os.path.abspath(__file__))
CITIES = json.load(open(os.path.join(HERE, "cities.json")))
D, OUT = os.path.join(HERE, "data"), os.path.join(HERE, "out")
LAT0, LON0 = 49.8397, 24.0297          # map origin (Lviv: Rynok Square); set per city by configure()
UNIT_MM = 500                           # 0.5 m per unit -> +-16 km fits in int16
RADIUS_M = int(os.environ.get("LVIV_RADIUS_M", "6000"))   # only buildings this close to the origin; 0 = all
GROUPS = ["%d.%d" % (a, b) for a in range(1, 7) for b in (1, 2)]
NOT_IN = 13

def city_cfg(cid):
    return next(c for c in CITIES if c["id"] == cid)

def center_from_osm(path):
    """median of the buildings' first points: a stable origin for a town without a configured centre"""
    if not os.path.exists(path): return None
    lats, lons = [], []
    for e in json.load(open(path))["elements"]:
        g = e.get("geometry") or []
        if e["type"] == "way" and g: lats.append(g[0]["lat"]); lons.append(g[0]["lon"])
    if not lats: return None
    lats.sort(); lons.sort()
    return round(lats[len(lats) // 2], 5), round(lons[len(lons) // 2], 5)

LOE_GROUPS = GROUPS
YASNO_GROUPS = ["%d.%d" % (a, b) for a in range(1, 61) for b in (1, 2)]   # Kyiv (DTEK via YASNO): 1.1 .. 60.2

def city_groups(city):
    """the city's outage groups (map byte g = 1 + index) and the byte for "not in the schedule" (0 = none)"""
    if city.get("source") == "yasno": return YASNO_GROUPS, 0
    return LOE_GROUPS, 13

def configure(city):
    """point the builder at one city of cities.json: data/<id>/ in, out/<id>/ out, its origin, radius, coordinate
    unit (Lviv 0.5 m; Kyiv 1 m so that +-32 km fits in int16) and outage groups"""
    global D, OUT, LAT0, LON0, RADIUS_M, UNIT_MM, GROUPS, NOT_IN
    D = os.path.join(HERE, "data", city["id"]); OUT = os.path.join(HERE, "out", city["id"])
    os.makedirs(D, exist_ok=True); os.makedirs(OUT, exist_ok=True)
    RADIUS_M = int(city.get("radius_m", 0))
    UNIT_MM = int(city.get("unit_mm", 500))
    GROUPS, NOT_IN = city_groups(city)
    c = city.get("center") or center_from_osm(os.path.join(D, "osm-buildings.json"))
    if c: LAT0, LON0 = c

def proj(lat, lon):
    x = (lon - LON0) * math.cos(math.radians(LAT0)) * 111320.0
    y = (lat - LAT0) * 110574.0
    return round(x * 1000 / UNIT_MM), round(y * 1000 / UNIT_MM)

# ---------- street names ----------
TYPES = {"вулиця": "вул", "вул": "вул", "проспект": "просп", "просп": "просп", "площа": "пл", "пл": "пл",
         "провулок": "пров", "пров": "пров", "бульвар": "бул", "бульв": "бул", "бул": "бул", "тупик": "туп", "проїзд": "проїзд",
         "узвіз": "узвіз", "шосе": "шосе", "майдан": "майдан", "алея": "алея", "набережна": "наб", "сквер": "сквер",
         "мікрорайон": "мкр"}
TITLES = {"генерала", "ген", "академіка", "акад", "гетьмана", "гетьм", "митрополита", "митр", "полковника", "полк",
          "професора", "проф", "святого", "св", "патріарха", "кардинала", "князя", "княгині", "королеви", "короля",
          "отця", "о", "маршала", "адмірала", "сотника", "хорунжого", "поручника", "лейтенанта", "майора", "капітана",
          "полковн", "ген.-хор", "архітектора", "композитора"}
ORD = {"перша": "1", "друга": "2", "третя": "3", "четверта": "4", "пята": "5", "шоста": "6", "сьома": "7",
       "восьма": "8", "девята": "9", "десята": "10", "перший": "1", "другий": "2", "третій": "3"}
def clean(name):
    s = name.lower().replace("ё", "е").replace("ґ", "г")
    s = re.sub(r"['’ʼ`]", "", s)
    s = re.sub(r"[«»\"()]", " ", s)
    s = re.sub(r"\.(?=[^\W\d_])", ". ", s)       # "А.Шептицького" (Sokal's style) -> "а. шептицького"
    return s
def parse(name):
    """-> (type, main token set, initials list)   'Тарнавського М. ген.' -> ('вул', {'тарнавського'}, ['м'])"""
    typ, main, ini = "вул", set(), []
    for t in re.split(r"[\s,]+", clean(name)):
        if not t: continue
        b = t.rstrip(".")
        if not b: continue
        if b in TYPES: typ = TYPES[b]; continue
        if b in TITLES: continue
        m = re.fullmatch(r"(\d+)-?(?:а|я|ий|ій|та|ша|га|тя)?", b)
        if m: main.add(m.group(1)); continue
        if b in ORD: main.add(ORD[b]); continue
        if t.endswith(".") and len(b) <= 2: ini.append(b); continue
        if t.endswith(".") and len(b) <= 5: continue          # other abbreviated titles
        main.add(b)
    return typ, main, ini

def street_match(loe_streets, osm_names):
    """map OSM addr:street name -> best LOE street id (same tokens; LOE initials must fit OSM first names;
    the same street type wins: 'Шевченка Т.' = вулиця, 'Шевченка Т. (проспект)' = проспект)"""
    loe_p = {sid: parse(n) for sid, n in loe_streets.items()}
    by_tok = defaultdict(list)
    for sid, (_, m, _) in loe_p.items():
        for t in m: by_tok[t].append(sid)
    res = {}
    for n in osm_names:
        otyp, ts, _ = parse(n)
        best = None
        for sid in sorted({x for t in ts for x in by_tok.get(t, [])}, key=lambda s: (len(s), s)):   # stable ties
            ltyp, m, ini = loe_p[sid]
            if not m or not m <= ts: continue
            rest = ts - m
            if ini and rest and not all(any(r.startswith(i) for r in rest) for i in ini): continue
            score = (0 if ltyp == otyp else 10) + max(0, len(rest) - len(ini)) + (1 if ini and not rest else 0)
            if best is None or score < best[0]: best = (score, sid)
        if best and best[0] < 12: res[n] = best[1]
    return res

SHORT = {"вулиця": "вул.", "проспект": "просп.", "площа": "пл.", "провулок": "пров.", "бульвар": "бульв."}
def short_street(n):
    """'Зелена вулиця' / 'вулиця Зелена' -> 'вул. Зелена'"""
    for full, ab in SHORT.items():
        if n.startswith(full + " "): return ab + n[len(full):]
        if n.endswith(" " + full): return ab + " " + n[:-len(full) - 1]
    return n

def norm_num(h):
    h = h.upper().replace(" ", "").replace("–", "-").replace("—", "-")
    h = re.sub(r"(\d)([А-ЯІЇЄҐ])$", r"\1-\2", h)        # 49А -> 49-А (LOE style)
    return h

# ---------- geometry ----------
def ring_area(r):
    a = 0
    for i in range(len(r)):
        x0, y0 = r[i]; x1, y1 = r[(i + 1) % len(r)]
        a += x0 * y1 - x1 * y0
    return abs(a) / 2

def inside(pt, ring):
    x, y = pt; c = False
    for i in range(len(ring)):
        x0, y0 = ring[i]; x1, y1 = ring[i - 1]
        if (y0 > y) != (y1 > y) and x < (x1 - x0) * (y - y0) / (y1 - y0) + x0: c = not c
    return c

def rings_of(e):
    """outer rings of a way or a multipolygon relation, projected, deduplicated"""
    out = []
    if e["type"] == "way":
        geoms = [e.get("geometry") or []]
    else:
        geoms = [m.get("geometry") or [] for m in e.get("members", []) if m.get("role") == "outer" and m.get("type") == "way"]
        # join open member ways into rings
        segs = [[(p["lat"], p["lon"]) for p in g if p] for g in geoms]
        rings, open_ = [], [s for s in segs if s and s[0] != s[-1]]
        rings = [s for s in segs if s and s[0] == s[-1]]
        while open_:
            cur = open_.pop()
            changed = True
            while cur[0] != cur[-1] and changed:
                changed = False
                for i, s in enumerate(open_):
                    if s[0] == cur[-1]: cur += s[1:]
                    elif s[-1] == cur[-1]: cur += s[::-1][1:]
                    elif s[-1] == cur[0]: cur = s[:-1] + cur
                    elif s[0] == cur[0]: cur = s[::-1][:-1] + cur
                    else: continue
                    open_.pop(i); changed = True; break
            if cur[0] == cur[-1]: rings.append(cur)
        geoms = [[{"lat": a, "lon": b} for a, b in r] for r in rings]
    for g in geoms:
        pts = []
        for p in g:
            if not p: continue
            q = proj(p["lat"], p["lon"])
            if not pts or pts[-1] != q: pts.append(q)
        if len(pts) > 1 and pts[0] == pts[-1]: pts.pop()
        if len(pts) >= 3: out.append(pts)
    return out

def collect():
    """the city's buildings: [rings, street, house number, flags, bbox], the street from the building's tags, an
    associatedStreet relation, or an OSM address point inside the outline; plus how many came from address points"""
    osm = json.load(open(os.path.join(D, "osm-buildings.json")))["elements"]
    ap = os.path.join(D, "osm-addr.json")
    addr_nodes = json.load(open(ap))["elements"] if os.path.exists(ap) else []
    # associatedStreet relations: a building (or address point) with only a house number gets its street from them
    street_of = {}
    if os.path.exists(os.path.join(D, "osm-streetrel.json")):
        for r in json.load(open(os.path.join(D, "osm-streetrel.json")))["elements"]:
            name = r.get("tags", {}).get("name")
            if not name: continue
            for m in r.get("members", []):
                if m.get("role") in ("house", "address"): street_of[(m["type"], m["ref"])] = name

    # buildings -> polygons with an address (own tags, a street relation, or an address point inside)
    blds = []   # [rings, street, number, flags]
    for e in osm:
        tg = e.get("tags", {})
        rs = rings_of(e)
        if not rs: continue
        xs = [p[0] for p in rs[0]]; ys = [p[1] for p in rs[0]]
        if RADIUS_M > 0 and math.hypot((min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2) * UNIT_MM / 1000 > RADIUS_M: continue
        num = tg.get("addr:housenumber", "")
        street = tg.get("addr:street", "") or (street_of.get((e["type"], e["id"]), "") if num else "")
        blds.append([rs, street, num, 0])

    # address points: grid lookup of building bboxes
    G = 200   # units (100 m)
    grid = defaultdict(list)
    for i, b in enumerate(blds):
        xs = [p[0] for r in b[0] for p in r]; ys = [p[1] for r in b[0] for p in r]
        b.append((min(xs), min(ys), max(xs), max(ys)))
        for gx in range(min(xs) // G, max(xs) // G + 1):
            for gy in range(min(ys) // G, max(ys) // G + 1): grid[gx, gy].append(i)
    from_points = 0
    for n in addr_nodes:
        tg = dict(n.get("tags", {}))
        if "addr:street" not in tg and ("node", n["id"]) in street_of: tg["addr:street"] = street_of[("node", n["id"])]
        if "addr:housenumber" not in tg or "addr:street" not in tg: continue
        p = proj(n["lat"], n["lon"])
        for i in grid.get((p[0] // G, p[1] // G), []):
            b = blds[i]
            if b[1] and b[2]: continue
            x0, y0, x1, y1 = b[4]
            if x0 <= p[0] <= x1 and y0 <= p[1] <= y1 and any(inside(p, r) for r in b[0]):
                b[1], b[2], b[3] = tg["addr:street"], tg["addr:housenumber"], 1; from_points += 1; break
    for b in blds:                         # a house number without a street can't be looked up
        if b[2] and not b[1]: b[2] = ""
    return blds, from_points

def main(city=None):
    if city: configure(city)
    os.makedirs(OUT, exist_ok=True)
    t0 = time.time()
    loe = json.load(open(os.path.join(D, "loe-groups.json"))) if os.path.exists(os.path.join(D, "loe-groups.json")) else {}
    loe_names = {sid: v["name"] for sid, v in loe.items()}
    blds, from_points = collect()

    osm_streets = {b[1] for b in blds if b[1] and b[2]}
    smap = street_match(loe_names, osm_streets)           # osm name -> loe id
    osm2loe = {n: [sid] for n, sid in smap.items()}

    # (loe street id, number) -> group
    def group_of(sids, num):
        hits = Counter(); found = False
        for sid in sids:
            bmap = loe[sid]["b"]
            for cand in {num, norm_num(num)}:
                for k, cnt in bmap.items():
                    if norm_num(k) == norm_num(cand):
                        found = True
                        for g, c in cnt.items(): hits[g] += c
            if found: return sid, hits
        return None, hits

    # normalised per-street number index for speed
    for sid in loe:
        loe[sid]["n"] = defaultdict(Counter); loe[sid]["raw"] = defaultdict(list)
        for k, cnt in loe[sid]["b"].items():
            loe[sid]["raw"][norm_num(k)].append(k)
            for g, c in cnt.items(): loe[sid]["n"][norm_num(k)][g] += c

    out_b, verts, labels, lab_off = [], [], bytearray(), {}
    addr_index = defaultdict(list)
    st = Counter()
    for b in blds:
        rs, street, num, flags, _ = b
        group = 0; sid_hit = None; akeys = []
        if street and num:
            st["addressed"] += 1
            sids = osm2loe.get(street, [])
            if not sids: st["street not in LOE"] += 1; flags |= 2
            nums = [norm_num(x) for x in re.split(r"[;,]", num) if x.strip()]
            hits = Counter()
            for sid in sids:
                for nn in nums:
                    if nn in loe[sid]["n"]:
                        hits.update(loe[sid]["n"][nn]); sid_hit = sid
                        akeys += ["%s|%s" % (sid, raw) for raw in loe[sid]["raw"][nn]]
            if sids and not hits: st["number not in LOE"] += 1; flags |= 8
            if hits:
                real = Counter({g: c for g, c in hits.items() if g in GROUPS})
                if real:
                    if len(real) > 1: flags |= 4
                    group = GROUPS.index(real.most_common(1)[0][0]) + 1
                elif NOT_IN: group = NOT_IN
                st["matched"] += 1
        else: st["no address"] += 1
        label = ""
        if street and num:
            sname = loe_names.get(sid_hit) if sid_hit else None
            label = "%s, %s" % (short_street(street), num)
        if label not in lab_off:
            lab_off[label] = len(labels); labels += label.encode() + b"\0"
        for r in rs:
            xs = [p[0] for p in r]; ys = [p[1] for p in r]
            if max(abs(min(xs)), abs(max(xs)), abs(min(ys)), abs(max(ys))) > 32000: continue
            for k in akeys: addr_index[k].append(len(out_b))
            out_b.append((len(verts), len(r), group, flags, min(xs), min(ys), max(xs), max(ys), lab_off[label]))
            verts += r
    # draw order: big ones first is irrelevant; sort by position for cache locality of the culling loop
    ver = int(time.time())
    with open(os.path.join(OUT, "map.bin.tmp"), "wb") as f:
        f.write(b"LVM2" + struct.pack("<IiiIIIII", ver, round(LAT0 * 1e7), round(LON0 * 1e7), UNIT_MM,
                                      len(out_b), len(verts), len(labels), RADIUS_M))
        for t in out_b: f.write(struct.pack("<IHBBhhhhI", *t))
        f.write(b"".join(struct.pack("<hh", x, y) for x, y in verts))
        f.write(labels)
    os.replace(os.path.join(OUT, "map.bin.tmp"), os.path.join(OUT, "map.bin"))
    json.dump(addr_index, open(os.path.join(OUT, "addr-index.json"), "w"), ensure_ascii=False)
    with open(os.path.join(OUT, "addr.txt.tmp"), "w") as f:
        for k, v in sorted(addr_index.items()): f.write("%s\t%s\n" % (k, " ".join(map(str, sorted(set(v))))))
    os.replace(os.path.join(OUT, "addr.txt.tmp"), os.path.join(OUT, "addr.txt"))
    open(os.path.join(OUT, "map.ver"), "w").write("%d\n" % ver)
    json.dump({"version": ver}, open(os.path.join(OUT, "map.json"), "w"))
    gcount = Counter(t[2] for t in out_b)
    rep = ["built %s: %d polygons, %d vertices, %d label bytes, %.1f s" % (time.ctime(ver), len(out_b), len(verts), len(labels), time.time() - t0),
           "LOE streets crawled: %d, OSM street names matched: %d of %d" % (len(loe), len(smap), len(osm_streets)),
           "addresses from OSM address points inside outlines: %d" % from_points,
           "buildings: " + ", ".join("%s %d" % kv for kv in st.most_common()),
           "polygons by group: " + ", ".join("%s %d" % (("unknown" if g == 0 else "not-in-schedule" if g == NOT_IN else GROUPS[g - 1]), c) for g, c in sorted(gcount.items()))]
    unmatched = Counter(b[1] for b in blds if b[1] and b[2] and b[1] not in osm2loe)
    rep.append("most common OSM streets with no LOE match: " + "; ".join("%s (%d)" % kv for kv in unmatched.most_common(25)))
    open(os.path.join(OUT, "match-report.txt"), "w").write("\n".join(rep) + "\n")
    print("\n".join(rep))
    return {"version": ver, "polygons": len(out_b), "addressed": st["addressed"], "matched": st["matched"],
            "center": [LAT0, LON0], "radius_m": RADIUS_M, "unit_mm": UNIT_MM, "groups": GROUPS, "notin": NOT_IN}

if __name__ == "__main__":
    main()
