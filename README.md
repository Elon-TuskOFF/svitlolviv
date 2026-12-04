# svitlolviv.org

Unofficial map of which houses have electricity in Lviv (6 km around Rynok square) and other towns of Lviv
oblast: every building in black and white — white = power, black = no power, grey = unknown (no address in
OpenStreetMap) — from Lvivoblenergo's public hourly-outage schedule and emergency outages.

- `src/worker.js` — Cloudflare Worker: serves `/cities.json`, each city's `/m/<city>.bin` (gzip), `.ver`,
  `.addr.txt`, `/sched.txt` (one schedule for the whole oblast + emergency outages per city), `/status` and the
  page. Lviv's map is also at `/map.bin`, `/map.ver`, `/addr.txt` for the e15 phone. A cron every 5 min fetches
  the schedule and the emergency outages of all cities on the map (3 small requests) and writes `sched.txt` to
  KV only when it changed (free tier: 1000 writes/day).
- `public/index.html` — the web map: a city picker (`#<city>` in the URL), drag/pinch/wheel, tap a house, time
  slider in Kyiv time. Zoomed out it draws one pre-rendered picture of the city; zoomed in, only the 200 m cells
  on screen.
- `crawler/` + `.github/workflows/crawl.yml` — the maps are built by GitHub Actions:
  - `cities.json` lists the cities: Lvivoblenergo city id, OSM boundary relation (Lviv: an area by name), and
    for Lviv a fixed centre and a 6 km radius.
  - `fetch_osm.py` downloads each city's buildings, address points and associatedStreet relations (many
    Ukrainian buildings have only a house number; their street is the relation). Cached a week in Actions.
  - `crawl_ci.py` crawls Lvivoblenergo's address table politely (one street every ~7 s, back off on 429), one
    queue over all cities, the streets with the most buildings first; only streets with numbered buildings in
    OSM are crawled. While a street was never fetched, each run starts the next one; afterwards one 20-minute
    run a day re-checks streets older than 30 days.
  - `build_map.py` joins OSM buildings with the outage groups and writes each city's map.
  - State lives in KV (`state/<city>.json.gz`; Lviv: `state/loe-groups.json.gz`); uploads go through
    `PUT /admin/kv/<key>` with the Worker secret `ADMIN_TOKEN` (GitHub secret `SVITLO_TOKEN`).

Deploy: `npx wrangler deploy`. Fallback address: https://svitlolviv.gandrij549.workers.dev

Data: building outlines © OpenStreetMap contributors (ODbL); schedules and groups from poweron.loe.lviv.ua.
