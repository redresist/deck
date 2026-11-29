# Deck — unified fleet dashboard

One web app replacing ai-status (redsv:8767) + RedRevival Control (:8777/status).
Same codebase deployed on BOTH hosts with HA semantics: each instance polls both
hosts; if one instance dies, the frontend auto-fails-over to the other origin.

## Layout

- `server.py` — stdlib-only Python server (no deps except pyjwt for Z.AI quota)
- `index.html` — single-file frontend (vanilla JS, no build tooling)
- `config.json` — per-host config (gitignored: contains role + toggle token)

## Deploy

Each host runs its own copy with its own `config.json`:

```json
redsv:      {"role": "redsv",      "port": 8768, "peer_url": "http://redrevival.tailb6b666.ts.net:8778"}
redrevival: {"role": "redrevival", "port": 8778, "peer_url": "http://redsv.tailb6b666.ts.net:8768"}
```

Run under PM2: `pm2 start pm2.json` (WSL on redrevival, native on redsv).

`DECK_ROLE` / `DECK_PORT` / `DECK_PEER_URL` / `DECK_TOKEN` env vars override config.json.

## API

- `GET /api/state` — aggregated both hosts (`self` + `peer`, per-host `stale` flag)
- `GET /api/local` — this host's collectors only (what the peer fetches)
- `GET /api/comfy-log` — live ComfyUI log tail (local file on redrevival, SSH poll on redsv)
- `POST /api/toggle` — `{kind, id, action}` with `X-Token` header. Kinds: svpm2,
  svdocker, svcomfy (redsv) / rvapp, rvsvc, rvpm2, rvcomfy, rvllm, rvfree, rvredmini
  (redrevival). Cross-host toggles forward to the peer deck (SSH loopback fallback).
- `POST /api/comfy-free` — flush ComfyUI VRAM (refuses when queue busy)
- `POST /api/refresh` — force collector refresh

Toggle executors run only on their native host; the other instance forwards.
Start-actions for Windows apps / ComfyUI / LLM require the redrevival instance.

## UI

Dark card grid, host tabs (All | redsv | redrevival), health strip, refresh button.
Customizable: settings drawer (⚙) — accent color, compact density, single column,
poll interval, per-card visibility/order — persisted per-browser via localStorage.

## Keys

Provider quota keys (openrouter/tavily/openai-admin/xai-management/zai) are read
from `~/.hermes/.env` on redsv. Rotation source of truth: Vaultwarden (redpi vault).
No tokens are stored in this repo.
