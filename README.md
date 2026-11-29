# svitlolviv.org

Unofficial map of Lviv (6 km around Rynok square): every building in black and white — white = has electricity,
black = no electricity, grey = unknown — from Lvivoblenergo's public hourly-outage schedule and emergency outages.

- `src/worker.js` — Cloudflare Worker: serves `/map.bin` (gzip), `/addr.txt`, `/map.ver`, `/sched.txt`, `/status` and
  the page; a cron every 5 min fetches today's/tomorrow's schedule + Lviv emergency outages from Lvivoblenergo
  (2–3 small requests) and writes `sched.txt` to KV only when it changed (free tier: 1000 writes/day).
- `public/index.html` — the web map (canvas; drag/pinch/wheel, tap a house, time slider in Kyiv time).
- The map itself (building outlines from OpenStreetMap + outage group per address) is built on the laptop by
  `~/android/linux/lviv/server.py` (slow, polite crawl of Lvivoblenergo's address table) and uploaded to KV with
  `~/android/linux/lviv/upload_cf.sh` (the server does it by itself at most every 30 min).
- The e15 phone reads the same files (`/data/etc/lviv_map_url`).

Deploy: `npx wrangler deploy`. Fallback address: https://svitlolviv.gandrij549.workers.dev

Data: building outlines © OpenStreetMap contributors (ODbL); schedules and groups from poweron.loe.lviv.ua.
