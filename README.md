# Deck — unified fleet dashboard

> **v0.1 PRE-REVIEW** (2026-11-29) — first working baseline, pushed as a starting
> point. Known rough edges listed at the bottom; expect refactors before cutover.

One web app replacing ai-status (redsv:8767) + RedRevival Control (:8777/status).
Same codebase deployed on BOTH hosts with HA semantics: each instance polls both
hosts; if one instance dies, the frontend auto-fails-over to the other origin.

## Access (canonical, bare path — no trailing slash needed)

- `https://redsv.tailb6b666.ts.net/deck` (ai-nginx → :8768)
- `https://redrevival.tailb6b666.ts.net/deck` (tailscale serve → :8778)
- Raw ports also work: `redsv:8768` / `redrevival:8778` (deck strips any `/deck` prefix)

## Layout

- `server.py` — stdlib-only Python server (pyjwt only for Z.AI quota)
- `index.html` — single-file frontend (vanilla JS, no build tooling)
- `config.json` — per-host config, gitignored (role + port + peer + token)
- `pm2.json` — PM2 spec per host

## Deploy

```json
redsv:      {"role": "redsv",      "port": 8768, "peer_url": "http://redrevival.tailb6b666.ts.net:8778"}
redrevival: {"role": "redrevival", "port": 8778, "peer_url": "http://redsv.tailb6b666.ts.net:8768"}
```

PM2: `pm2 start pm2.json` (WSL Ubuntu on redrevival, native on redsv).
`DECK_ROLE` / `DECK_PORT` / `DECK_PEER_URL` / `DECK_TOKEN` env vars override config.json.

## API

- `GET /api/state` — aggregated both hosts (`self` + `peer`, per-host `stale` + `age_s`)
- `GET /api/local` — this host only (what the peer fetches)
- `GET /api/comfy-log` — ComfyUI tail (local file on redrevival, 3s SSH poll on redsv)
- `POST /api/toggle` — `{kind, id, action}` + `X-Token`. Kinds: `svpm2` `svdocker`
  `svcomfy` (redsv) / `rvapp` `rvsvc` `rvpm2` `rvcomfy` `rvllm` `rvfree` `rvredmini`
  (redrevival). Cross-host toggles forward to the peer (SSH loopback fallback).
- `POST /api/comfy-free` — VRAM flush (refuses mid-job)
- `POST /api/refresh` — force collector refresh

Toggle executors run only on their native host; the other instance forwards.
Windows start-actions (`rvapp`/`rvcomfy`/`rvllm` on) additionally require the
redrevival instance to run Windows-native (pythonw) — stops/probes work over
interop/SSH regardless.

## UI

Dark card grid, host tabs (All | redsv | redrevival), health strip, 🔄 refresh.
Customize via ⚙ drawer: accent color, compact density, single column, poll
interval, per-card visibility + order — per-browser localStorage.

## Quotas

Active: Z.AI, OpenRouter, OpenAI, Tavily. Keys from `~/.hermes/.env` on redsv.
Retired (greyed tabs, re-enable when needed): **xAI** (API product removed by
provider), **Ollama / Kilo / OpenCode** (pollers not ported — reference
`ai-status/server.py` history).

## Known rough edges (pre-review)

- No GET auth — tailscale-only by design; X-Token protects all POST endpoints.
- Start-actions for Windows apps/ComfyUI/LLM blocked until deck runs pythonw-native
  on redrevival (currently WSL; message explains, nothing crashes).
- redmini probe 502 — pre-existing redmini-exit service issue, not deck.
- Peer fetch targets raw ports (:8768/:8778); switch `peer_url` to https `/deck`
  endpoints if raw ports ever close.
- Cutover NOT done: ai-status (:8767) + Control (:8777/status) still running
  beside deck until user review passes.
- Quota keys still read from `~/.hermes/.env` — Vaultwarden-as-source migration
  is a separate follow-up.
- Single-file frontend is getting long (~700 lines); split + refactor at v0.2.
