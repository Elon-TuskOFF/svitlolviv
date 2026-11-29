# svitlolviv.org

Unofficial map of Lviv (6 km around Rynok square): every building in black and white — white = has electricity,
black = no electricity, grey = unknown — from Lvivoblenergo's public hourly-outage schedule and emergency outages.

- `src/worker.js` — Cloudflare Worker: serves `/map.bin` (gzip), `/addr.txt`, `/map.ver`, `/sched.txt`, `/status` and
  the page; a cron every 5 min fetches today's/tomorrow's schedule + Lviv emergency outages from Lvivoblenergo
  (2–3 small requests) and writes `sched.txt` to KV only when it changed (free tier: 1000 writes/day).
- `public/index.html` — the web map (canvas; drag/pinch/wheel, tap a house, time slider in Kyiv time).
- `crawler/` + `.github/workflows/crawl.yml` — the map (OpenStreetMap outlines + outage group per address) is built
  by GitHub Actions: 4 runs a day crawl Lvivoblenergo's address table politely (one street every ~7 s, back off on
  429) until every street on the map was fetched once, then one 20-minute run a day re-checks streets older than a
  week. State lives in KV (`state/loe-groups.json.gz`); uploads go through `PUT /admin/kv/<key>` with the Worker
  secret `ADMIN_TOKEN` (GitHub secret `SVITLO_TOKEN`; local copy `~/.config/svitlolviv/admin_token`).
- The e15 phone reads the same files (`/data/etc/lviv_map_url`).

Deploy: `npx wrangler deploy`. Fallback address: https://svitlolviv.gandrij549.workers.dev

Data: building outlines © OpenStreetMap contributors (ODbL); schedules and groups from poweron.loe.lviv.ua.
