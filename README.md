# svitlolviv.org

Unofficial map of which houses have electricity: Lviv, Drohobych, Kyiv and Ivano-Frankivsk. Every building is
drawn in black and white — white = power, black = no power, grey = unknown (no address in OpenStreetMap). Zoomed
out, the map shows the areas of each outage group (черга / група), coloured per group and dark while it is off.

| City | Source |
| --- | --- |
| Lviv, Drohobych | Lvivoblenergo: hourly schedule, emergency outages, address table (`power-api.loe.lviv.ua`) |
| Kyiv | YASNO (DTEK Kyiv Electric Networks): planned outages, address → group (`app.yasno.ua`) |
| Ivano-Frankivsk | Prykarpattyaoblenergo: schedule per queue, address search (`be-svitlo.oe.if.ua`) |

- `src/worker.js` — Cloudflare Worker: serves `/cities.json`, each city's `/m/<city>.bin` (gzip), `.ver`,
  `.addr.txt`, `/sched.txt`, `/status` and the page. Lviv's map is also at `/map.bin`, `/map.ver`, `/addr.txt`
  for the e15 phone. A cron every 5 min fetches the schedules (Lvivoblenergo + emergencies, YASNO; Ivano-Frankivsk
  every 15 min) and writes `sched.txt` to KV only when it changed (free tier: 1000 writes/day).
- `public/index.html` — the web map: a city picker (`#<city>` in the URL), drag/pinch/wheel, tap a house or a
  group area, a ruler time slider in Kyiv time. Zoomed out it draws one pre-rendered picture of the city plus the
  group areas (200 m cells, each taking its houses' most common group); zoomed in, only the cells on screen.
- `crawler/` + `.github/workflows/crawl.yml` — the maps are built by GitHub Actions:
  - `cities.json` lists the cities: data source and its ids, OSM boundary (relation or area query).
  - `fetch_osm.py` downloads each city's buildings, address points and associatedStreet relations (many
    Ukrainian buildings have only a house number; their street is the relation). Seeded from the `osm-data`
    release, refreshed weekly.
  - `crawl_ci.py` crawls each source politely in its own thread, only streets with numbered buildings in OSM.
    While a first pass is unfinished, each run starts the next one; afterwards one run a day re-checks streets
    older than 30 days. `--only <city>` limits a (local) run to some cities.
  - `build_map.py` joins OSM buildings with the outage groups and writes each city's map.
  - State lives in KV (`state/<city>.json.gz`; Lviv: `state/loe-groups.json.gz`); uploads go through
    `PUT /admin/kv/<key>` with the Worker secret `ADMIN_TOKEN` (GitHub secret `SVITLO_TOKEN`).

Deploy: `npx wrangler deploy`. Fallback address: https://svitlolviv.gandrij549.workers.dev

Data: building outlines © OpenStreetMap contributors (ODbL); schedules and groups from poweron.loe.lviv.ua,
yasno.ua and svitlo.oe.if.ua.

Made by Elon Tusk, a student at Lviv Polytechnic.
