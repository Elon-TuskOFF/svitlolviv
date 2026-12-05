#!/usr/bin/env python3
"""Download the buildings (ways + multipolygon relations, with geometry), address points and associatedStreet
relations of each city in cities.json from OpenStreetMap via Overpass -> data/<city>/osm-buildings.json,
osm-addr.json, osm-streetrel.json.

  fetch_osm.py [--force] [--max-age-days N] [city ...]
      no city: all of them; existing files are kept unless --force, or older than N days

A city is either an Overpass area expression ("osm") or an OSM boundary relation id ("osm_rel"). A big city can
set "tiles": [rows, cols] and "bbox": [south, west, north, east]: its buildings are then fetched tile by tile
(each tile cached on its own, so a failure only repeats that tile) and merged."""
import json, os, sys, time, urllib.parse, urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
CITIES = json.load(open(os.path.join(HERE, "cities.json")))
# the main Overpass server (public mirrors were down or serving errors when tried on 2026-12-04)
URLS = ["https://overpass-api.de/api/interpreter"]

def area(city):
    return city["osm"] if "osm" in city else "rel(%d);map_to_area->.a;" % city["osm_rel"]

def queries(city):
    a = area(city)
    return {
        "osm-buildings.json": "[out:json][timeout:600];" + a + '(way["building"](area.a);relation["building"](area.a););out body geom;',
        "osm-addr.json": "[out:json][timeout:300];" + a + 'node["addr:housenumber"](area.a);out body;',
        # many Ukrainian buildings carry only addr:housenumber; their street is an associatedStreet relation
        "osm-streetrel.json": "[out:json][timeout:300];" + a + 'relation["type"~"^(associatedStreet|street)$"](area.a);out body;',
    }

def overpass(q, label):
    """run one query; the parsed answer, or None after all retries failed"""
    for attempt in range(8):
        try:
            t = time.time()
            req = urllib.request.Request(URLS[attempt % len(URLS)], data=urllib.parse.urlencode({"data": q}).encode(),
                                         headers={"User-Agent": "svitlolviv-map/0.2"})
            raw = urllib.request.urlopen(req, timeout=900).read()
            d = json.loads(raw)
            if d.get("remark") and "error" in d["remark"].lower(): raise RuntimeError(d["remark"][:200])
            print(label, len(raw), "bytes in %.0f s" % (time.time() - t), flush=True)
            return raw, d
        except Exception as e:
            print(label, "attempt", attempt, "failed:", e, flush=True); time.sleep(30 + 15 * attempt)
    return None

def save(path, raw):
    open(path + ".tmp", "wb").write(raw); os.replace(path + ".tmp", path)

def fetch_tiled(city, d, out):
    """buildings of a big city in rows x cols bbox tiles, each cached in data/<city>/tiles/, merged by OSM id"""
    rows, cols = city["tiles"]; s, w, n, e = city["bbox"]
    td = os.path.join(d, "tiles"); os.makedirs(td, exist_ok=True)
    seen, elements = set(), []
    for r in range(rows):
        for c in range(cols):
            tp = os.path.join(td, f"b{r}{c}.json")
            if not os.path.exists(tp):
                ts, tn = s + (n - s) * r / rows, s + (n - s) * (r + 1) / rows
                tw, te = w + (e - w) * c / cols, w + (e - w) * (c + 1) / cols
                bb = f"({ts:.5f},{tw:.5f},{tn:.5f},{te:.5f})"
                got = overpass("[out:json][timeout:600];" + area(city) +
                               f'(way["building"](area.a){bb};relation["building"](area.a){bb};);out body geom;',
                               f"{city['id']} buildings tile {r},{c}")
                if not got: print(city["id"], "tile", r, c, "not fetched; run again later", flush=True); return False
                save(tp, got[0]); time.sleep(5)
            for el in json.load(open(tp))["elements"]:
                if (el["type"], el["id"]) not in seen: seen.add((el["type"], el["id"])); elements.append(el)
    save(out, json.dumps({"elements": elements}).encode())
    print(city["id"], "osm-buildings.json merged from tiles:", len(elements), "elements", flush=True)
    return True

def fetch(city, force=False, max_age_days=None):
    d = os.path.join(HERE, "data", city["id"]); os.makedirs(d, exist_ok=True)
    for name, q in queries(city).items():
        out = os.path.join(d, name)
        fresh = max_age_days is None or time.time() - os.path.getmtime(out) < max_age_days * 86400 if os.path.exists(out) else False
        if fresh and not force: print(city["id"], "have", name); continue
        # (a failed download leaves the old file in place)
        if name == "osm-buildings.json" and city.get("tiles"):
            if force:
                for f in os.listdir(os.path.join(d, "tiles")) if os.path.isdir(os.path.join(d, "tiles")) else []:
                    os.remove(os.path.join(d, "tiles", f))
            fetch_tiled(city, d, out)
        else:
            got = overpass(q, f"{city['id']} {name}")
            if got: save(out, got[0])
        time.sleep(5)                    # be gentle with the public Overpass server

if __name__ == "__main__":
    force = "--force" in sys.argv
    age = float(sys.argv[sys.argv.index("--max-age-days") + 1]) if "--max-age-days" in sys.argv else None
    want = [a for a in sys.argv[1:] if not a.startswith("--") and a != str(age) and not a.replace(".", "").isdigit()]
    for c in CITIES:
        if not want or c["id"] in want: fetch(c, force, age)
