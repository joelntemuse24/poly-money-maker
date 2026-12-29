# Operational snapshot — live as of 29 December 2026

Source of truth for live knobs: gitignored `strategy_mint.json` on the Zurich
box, as supplied by the operator on 29 Dec 2026. Source of truth for
behaviour: `main` at `c3987b8` (PR #305). This repo does not contain the live
JSON and must not commit it.

Host facts below were verified by the operator on 29 Dec 2026. They are not
readable from this checkout.

## What is running

- **Host:** AWS `eu-central-2` (Zurich), `t3.small`, Ubuntu 24.04, `poly-vm-zrh`.
- **Unit:** `polymintbot`, enabled on boot, `Restart=always`, `RestartSec=5`.
- **Tree:** `/home/ubuntu/poly-money-maker`, user `ubuntu`, `main` `c3987b8`.
- **Process:** `mintbot.py`. The live money path is the **5m BTC sniper**
  (`sniper_5m_enabled` true) in `buy/fivemin.py`.
- **15m entry/minting is off** (`entry_enabled` false).
- **Older 5m loser/eval path is off** (`fivemin_enabled` false).
- **`dry_run` false**, **`fivemin_dry_run` false**.

Old Google VMs (`poly-vm`, `poly-vm-ch`) are gone. Polymarket geoblocks Dublin
and the Netherlands. Zurich is not geoblocked. The Dublin AWS box runs only
the market-data recorder (`mdrecorder`). That unit name is not in this repo.
This tree’s recorder is still `recorder.py` / `polyrecorder.service`.

`deploy/polymintbot.service` in git still names the old Google user and path.
The live unit is the Zurich copy (`User=ubuntu`,
`WorkingDirectory=/home/ubuntu/poly-money-maker`).

Do not start `polypathlog`, scrapbidder, lockbot, buybots, or the 15m
recorder unless the operator asks. Lockbot stays deleted.

## Live sniper knobs (29 Dec 2026)

Keys absent from the supplied JSON take the code default.

| Knob | Live |
|---|---|
| `sniper_5m_enabled` | true |
| `sniper_shares` | **5.15** (presigned **$4.99** at the 0.97 cap, since 29 Dec 14:35 UTC; before that 7.5) |
| `sniper_max_ask` / `sniper_min_ask` | 0.97 / 0.50 |
| `sniper_jump_usd` / `sniper_window_ms` | 25 / 500 |
| `sniper_min_gap_usd` | 20 |
| `sniper_ttm_min_s` / `sniper_ttm_max_s` | 15 / **180** (code default max is 240) |
| `sniper_trigger_sources` | `["coinbase"]` |
| `sniper_event_driven` | true |
| `sniper_cl_guard` | true |
| `sniper_ref_source` | absent → default **`gamma_binance`** |
| `sniper_gap_estimator` | `e3` in JSON; **ignored** in `gamma_binance` mode |
| `sniper_cl_guard_mode` | `raw` in JSON; **ignored** in `gamma_binance` mode |
| `sniper_use_offset` | true; unused in `gamma_binance` mode |
| `sniper_max_book_age_ms` | 1500 |
| `fivemin_book_ws` / stale | true / 1.0s |
| `fivemin_btc_max_age_s` | 3.0 |
| `fivemin_daily_stop_usd` | **-50** |
| `presign_enabled` | true |
| `clob_keepalive_always_on` | true |
| `rust_hotpath` | true |
| `gc_freeze_hotpath` | true |
| `thread_switch_interval_s` | 0.001 |
| `tick_lock_short` | true |
| `feed_process` | absent → default **false** (in-process feeds) |
| `redeem_enabled` / `redeem_startup_sweep` | true / false |
| `oracle_log_enabled` | true (15m tape thread; sniper does not read it) |

WhatsApp scrap/dump/danger alerts are all false in the live JSON.

## Reference, gates, order

Polymarket retired the public RTDS Chainlink price topics. Default
`sniper_ref_source=gamma_binance` (#305):

- Strike = Gamma `eventMetadata.priceToBeat`, polled on the 5m IO thread with
  a cache-busting query until the field is present. The sniper does not fire
  without a strike.
- Estimate = Binance now + (`priceToBeat` − Binance at the window open). Both
  legs come from one source: `binance_spot` if it can supply both, else
  `primary`.
- Gap and the Chainlink guard both use that estimate. With
  `sniper_cl_min_gap_usd` at the default 0, the guard only blocks a wrong-side
  estimate, which `min_gap` 20 already refuses.
- RTDS is not started on the 5m runner.

Trigger: Coinbase jump of at least $25 inside 500 ms, direction check on,
TTM in [15, 180], ask in [0.50, 0.97], book age ≤ 1500 ms. One attempt per
market. FAK buy at limit 0.97 for `floor(5.15 × 0.97)` = $4.99 USDC.
Presign, warm HTTP/2 order connection, and CLOB keepalive are on.

A fill under 0.50 is sold (`fivemin_low_fill_exit` default true). Otherwise
the position rides to resolution. With RTDS off, the winner comes from Gamma
`outcomePrices` starting 120s after the end. Redeem jobs are created when
settled shares remain.

`feed_process` is implemented (child + shared ring, header-slot fix in #305)
and is **off** on this snapshot. Repeated identical prices refresh the
receive stamp so a quiet book does not look stale.

## 15m knobs still in the live JSON (not opening new risk)

`entry_enabled` false, `sell_enabled` true, `shares` 15, sequential mint on,
scrap/dump keys populated. With no 15m mint, those sell knobs do not create
bags. Reclaim is off. Full 15m behaviour is historical; see the previous
`CURRENT.md` revision in git if needed.

## Operations

- Merge does not restart. `.github/workflows/deploy.yml` still targets GCP
  secrets and does not describe Zurich. Confirm the live box after a pull.
- Restart only when the operator asks: `sudo systemctl restart polymintbot`.
- Logs: `journalctl -u polymintbot`, `mintbot.log` in the repo root,
  `logs/fivemin_state.json`, `logs/fivemin_books/`.
- Creating a PR is not authorization to merge, deploy, or restart.

See `TECHNICAL_DESIGN.md` for the sniper path, gates, and landmines.

## Changelog

- **2026-12-29** — Snapshot moved to Zurich `poly-vm-zrh`, `c3987b8`, 5m
  sniper live, 15m entry off, Gamma/Binance reference, 5.15 shares / $4.99.
  Replaced the 5 Oct 2026 Google-VM 15m scrap snapshot.

- **2026-10-15** — Recorder / archive notes (historical).

- **2026-10-05** — Lockbot deleted. Mintbot was live for 15m scrap.

- **2026-10-03** — 200-share 15m sequential desk (historical).
