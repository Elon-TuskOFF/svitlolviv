#!/usr/bin/env python3
"""Download every building of Lviv (ways + multipolygon relations, with geometry) and all
address points from OpenStreetMap via Overpass. Output: data/osm-buildings.json, data/osm-addr.json"""
import json, sys, time, urllib.parse, urllib.request, os
D = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
os.makedirs(D, exist_ok=True)
URL = "https://overpass-api.de/api/interpreter"
AREA = 'area["name"="Львів"]["boundary"="administrative"]["admin_level"="9"]->.a;'
Q = {
    "osm-buildings.json": '[out:json][timeout:600];' + AREA + '(way["building"](area.a);relation["building"](area.a););out body geom;',
    "osm-addr.json": '[out:json][timeout:300];' + AREA + 'node["addr:housenumber"](area.a);out body;',
}
for name, q in Q.items():
    out = os.path.join(D, name)
    if os.path.exists(out) and "--force" not in sys.argv: print("have", name); continue
    for attempt in range(4):
        try:
            t = time.time()
            req = urllib.request.Request(URL, data=urllib.parse.urlencode({"data": q}).encode(),
                                         headers={"User-Agent": "e15-lviv-map/0.1"})
            raw = urllib.request.urlopen(req, timeout=900).read()
            json.loads(raw)
            open(out + ".tmp", "wb").write(raw); os.replace(out + ".tmp", out)
            print(name, len(raw), "bytes in %.0f s" % (time.time() - t)); break
        except Exception as e:
            print(name, "attempt", attempt, "failed:", e); time.sleep(30)
