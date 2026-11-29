# Deck ROADMAP — agreed improvements (GLM-5.3 + Grok-4.7 consulted 2026-11-29)

Layout frozen (mockup a.html): col1 quotas+comfyui / col2 llm+hindsight+vault /
col3 hosts / col4 services+reachability / bottom log + port map.

## Phase 1 — visual polish (pure CSS/inline SVG, no deps)
1. Inline SVG icon sprite (Lucide paths): check / x / triangle / play / square / server /
   gear / refresh. `<use>` + `currentColor`. Kill all emoji in UI chrome.
2. Typography: labels 11px uppercase +.08em #8B93A7; values 13px/600; `tabular-nums`
   on ALL metrics (stops number jitter every poll).
3. Motion: bars `width .4s cubic-bezier(.2,.7,.2,1)`; pulse only on DOWN chips;
   gradient skeleton on first paint; all off under `prefers-reduced-motion`.
4. Status tokens: ok `#3fb950`, degraded `#d29922`, down `#f85149` (6% alpha chip bg +
   2px dot + icon, never color-only). Bars green→amber→blue, red only for DOWN.

## Phase 2 — usefulness core
5. 24h sparklines per host (cpu/ram/disk): `deque(maxlen=288)` @5min in server.py,
   inline SVG polyline 72×18, tooltip ts+value. SQLite or JSONL ring on disk.
6. Down alerts: probe/pm2/docker flip → ntfy.sh POST (topic in config.json) +
   browser `Notification`; 10-min cooldown; chip shows "down 14m" from last-ok ts.
7. Uptime strip: 24h × cells under each reachability row (JSONL {ts,ok}, 7-day
   rotate); click cell → jump log pane to that hour.
8. Quota reset countdowns: "resets in 14h" next to z.ai/openrouter rows (timestamps
   already in /api/state).

## Phase 3 — power features
9. Log search: filter box over comfy log (includes-match, n/N, dim non-matches,
   query persisted), live-follow toggle + "⏸ N new lines" pill, WARN/ERROR color
   coding with left border, top-fade mask.
10. Quick actions per host: pm2 restart-all / flush, docker prune, copy-ssh-cmd;
    confirm modal + 5s undo toast.
11. Degraded state: responding-but-slow (>2s) or restart-looping → amber "degraded"
    chip with reason; catches half-broken services.

## Notes
- Grok 4.7: consult-only (via OpenRouter), never implement/agent tasks (user rule).
- No frameworks, no build step — all vanilla CSS/JS/inline SVG.
- Real build: index.html on mockup-a.html skeleton + server.py gets redpi/vault
  collectors, E: disk via rv interop, host-grouped services payload.
