# Poly Money Maker: technical design of the live 5m sniper

This document describes `mintbot.py` on `main` at **`c3987b8`** (PR **#305**, 29 December 2026): the process that trades Polymarket **BTC 5-minute Up/Down** with the sniper in `buy/fivemin.py`. Hypothetical numbers illustrate arithmetic. They are not performance claims.

Where a knob matters, the text gives the **code default** (`DEFAULTS` in `mintbot.py`, mirrored in `buy/fivemin.py`). **Live** numbers are the operator-supplied gitignored `strategy_mint.json` read on **29 December 2026**. Live JSON wins for every key it sets. A key absent from that file stays at the code default. This repo never commits live JSON.

Three documents have different jobs:

| Document | Question it answers |
|---|---|
| `CURRENT.md` | What is running today, with which settings? |
| `AGENTS.md` | What must a coding agent know before changing anything? (`AGENTS.md` still describes the old 15m desk; treat this file and `CURRENT.md` as the live picture.) |
| `TECHNICAL_DESIGN.md` | How is the system built, and why do its money paths work this way? |

The 15-minute mint / scrap / dump / reclaim desk is still in the tree. It is **not live**: `entry_enabled` is false. That path is summarized at the end and is not the subject of this revision.

Read Parts I–III straight through for the live money path. Part IV is the feed and latency machinery. Part V is operations and sharp edges.

## Contents

- [Part I — Picture](#part-i)
  - [What trades](#section-1)
  - [Host, process, wallet, files](#section-2)
  - [Repository map](#section-3)
- [Part II — Ideas the code assumes](#part-ii)
  - [5-minute windows and settlement](#section-4)
  - [Books, FAK, and the three prices](#section-5)
  - [Reference price after RTDS retirement](#section-6)
- [Part III — The sniper, end to end](#part-iii)
  - [Startup and threads](#section-7)
  - [Discovery, startup skip, strike](#section-8)
  - [Trigger detection](#section-9)
  - [Estimate and signed gap](#section-10)
  - [Gates, in order](#section-11)
  - [Order placement and the latency path](#section-12)
  - [After the fill: low-fill exit, settle, redeem](#section-13)
- [Part IV — Feeds, rings, and hot-path knobs](#part-iv)
  - [In-process feeds (live)](#section-14)
  - [Optional feed child and shared ring](#section-15)
  - [Rust `polyhot`, GC freeze, tick lock](#section-16)
- [Part V — Knobs, operations, landmines](#part-v)
  - [Knobs that matter](#section-17)
  - [Deploy, restart, logs, journald](#section-18)
  - [Dublin recorder](#section-19)
  - [Still in the tree, not live](#section-20)
  - [Landmines](#section-21)
  - [Glossary](#section-22)
- [Changelog](#changelog)

<a id="part-i"></a>
# Part I — Picture

<a id="section-1"></a>
## What trades

The live money path is the **5-minute sniper** (`sniper_5m_enabled` true). On a qualifying BTC jump it FAK-buys the side the jump implies, if the Binance-anchored estimate is far enough from the Gamma strike and the ask sits inside the configured band. One attempt per market. Shares ride to resolution unless a low-fill exit sells them. Winners are redeemed by mintbot’s redeem thread.

The older 5-minute loser / eval path (`fivemin_enabled`) is off. 15-minute minting (`entry_enabled`) is off.

Live as of 29 Dec 2026: `sniper_shares` **5.15**, `sniper_max_ask` **0.97**. The market-buy notional is `floor(shares × limit)` to cents, so the presigned order is **$4.99**. Before 29 Dec 14:35 UTC the live size was 7.5 shares ($7.27 at the same cap).

<a id="section-2"></a>
## Host, process, wallet, files

Operator-verified 29 Dec 2026 (not readable from this checkout):

- Host: AWS **eu-central-2** (Zurich), `t3.small`, Ubuntu 24.04, hostname `poly-vm-zrh`.
- Unit: `polymintbot`, enabled on boot, `Restart=always`, `RestartSec=5`.
- Repo on the box: `/home/ubuntu/poly-money-maker`, running `main` at `c3987b8`.
- User: `ubuntu`. EnvironmentFile: `/home/ubuntu/poly-money-maker/.env`.
- Polymarket geoblocks Dublin and the Netherlands. Zurich is not geoblocked. The old Google VMs (`poly-vm`, `poly-vm-ch`) are gone.

The repo’s `deploy/polymintbot.service` still names the old Google user and path (`ntemusejoel`). The live unit is the operator’s Zurich copy, not that file.

One process, `mintbot.py`, owns:

| Thread / child | Role when live |
|---|---|
| `mintbot-sell` / `mintbot-mint` | 15m sell and mint loops. With `entry_enabled` false the mint loop logs `disabled` and does not mint. |
| `mintbot-oracle` | 15m Chainlink TWAP tape. Live JSON has `oracle_log_enabled` true, so this thread still starts. The sniper does not read it. |
| `mintbot-redeem` | Auto-redeem of settled 5m (and any leftover 15m) positions. |
| `mintbot-fivemin` | 5m runner: discovery, books, sniper, settlement. |
| `mintbot-fivemin-io` | Gamma discovery, pUSD balance, Gamma `priceToBeat` poll. |
| Feed websockets | In-process `BinanceTrades` (primary aggTrade plus extra URLs). |
| CLOB book websocket | Live: `fivemin_book_ws` true, with REST fallback. |
| Order HTTP/2 warmer | Dedicated CLOB `/order` connection, `/time` ping about every 2s. |
| Presign L2 warmer | HMAC headers for the current and next seconds. |

Durable 5m state is `logs/fivemin_state.json`. 15m intents stay in `positions_mint.json`. Redeem jobs live under `positions_mint.json` → `redeems`. Heartbeat is `.heartbeat_mint`. Stop file is `STOP_MINT`. Logs: `mintbot.log` (rolls at 2 MB into `logs/archive/`) and journald via systemd stdout.

<a id="section-3"></a>
## Repository map

| Path | Job |
|---|---|
| `mintbot.py` | Entry point, strategy load, CLOB client, FAK buy, 5m callbacks, redeem desk wiring. |
| `buy/fivemin.py` | 5m strategy, sniper scan, Gamma/Binance reference, settlement. No mintbot import. |
| `buy/binance_trades.py` | Multi-venue BTC websockets and `PriceGrid`. |
| `buy/feed_process.py`, `buy/feed_worker.py` | Optional child process and shared-memory ring. Off unless `feed_process` is true. |
| `buy/hotpath.py` | GC freeze, switch interval, short tick lock. |
| `rust/polyhot` | Optional Rust `TickRing` for window scans. |
| `buy/presign.py` | Presigned FAK cache, L2 headers, warm HTTP/2 order client. |
| `buy/clob_book_ws.py`, `buy/fivemin_books.py` | 5m CLOB books. |
| `buy/fivemin_tape.py` | Logging-only 5m book tape under `logs/fivemin_books`. |
| `buy/mint_redeem.py` | Redeem jobs. |
| `buy/protocol.py` | Protocol V2 token / exchange routing (#304). |
| `buy/oracle_log.py` | 15m RTDS tape. Not a sniper input in `gamma_binance` mode. |
| `recorder.py` | Separate 15m full-depth tape process. Not started by mintbot. |

Do not import `mintbot.py` in tests. Module import loads credentials, takes a process lock, and builds clients.

<a id="part-ii"></a>
# Part II — Ideas the code assumes

<a id="section-4"></a>
## 5-minute windows and settlement

Gamma series slug `btc-up-or-down-5m`. Event slug used for the strike is `btc-updown-5m-<start_unix>`. Each window is 300 seconds. Discovery runs on the IO thread about every 20 seconds.

A market whose `start` is before process start is marked `skip_reason=startup` and is not sniped. That avoids trading a window whose open print and strike the process did not see from the beginning.

After `end`, the strategy asks `_winner`:

1. If the row has a strike **and** `boundaries[end]` exists, Up wins when that boundary price is ≥ strike. Those boundaries are filled only from RTDS samples.
2. Otherwise, from **end + 120s** to **end + 3600s**, it asks Gamma for `outcomePrices` about every 30s (`gamma_outcomePrices`).

In live `gamma_binance` mode the 5m runner **does not start RTDS**, so step 1 does not fire. Settlement waits for Gamma. PnL is `settlement_pnl`: winning shares pay $1, losing shares pay $0, minus cost, plus any earlier dump/low-fill proceeds. The daily stop uses the Europe/Dublin calendar date. Live `fivemin_daily_stop_usd` is **-50**. Code default is -150.

<a id="section-5"></a>
## Books, FAK, and the three prices

The sniper reads the favoured side’s book from the websocket when it is fresh (`fivemin_book_ws_stale_s` live **1.0s**), else REST. `sniper_max_book_age_ms` live **1500**. A missing ask, or an ask outside `[sniper_min_ask, sniper_max_ask]`, rejects.

The order is a **market FAK buy**. Size is `sniper_shares`. The posted USDC amount is `reclaim_buy_usdc(shares, sniper_max_ask)`: `floor(shares × limit)` to cents. The limit price is **`sniper_max_ask` itself** (0.97 live). There is no added slippage on this path.

Three prices show up in logs:

- **best ask** at decision time (`best_ask` on every sided `sniper_gate_reject`).
- **limit** (`sniper_max_ask`).
- **average fill** (`price` on `fivemin_sniper_fill`).

A fill whose average is under `sniper_min_ask` (live 0.50) is sold immediately when `fivemin_low_fill_exit` is true (code default true; live JSON does not override it).

<a id="section-6"></a>
## Reference price after RTDS retirement

Polymarket retired the public RTDS Chainlink price topics. The replacement is PolyBolt and needs a paid Chainlink Data Streams key. This process does not use that key.

PR #305 made `sniper_ref_source` default **`gamma_binance`**. Live JSON does not set the key, so live uses the default. `uses_gamma_binance` is true for every value other than the string `rtds`.

In that mode:

- **Strike** = Gamma `eventMetadata.priceToBeat` for `btc-updown-5m-<start>`.
- **Estimate** = `Binance_now + (priceToBeat − Binance_open)`.
- Both Binance legs come from **one** source: `binance_spot` if that source can supply both a usable open and a fresh live tick, else `primary` (Binance aggTrade).
- RTDS is not started on the 5m runner.
- E3 (`sniper_gap_estimator`) and the RTDS Chainlink guard modes (`raw` / `projected` / last-minute TWAP) are not used for the decision.

`sniper_ref_source=rtds` restores the previous strike, E3/legacy gap, and live Chainlink guard. That is not live.

<a id="part-iii"></a>
# Part III — The sniper, end to end

<a id="section-7"></a>
## Startup and threads

`main()` loads `strategy_mint.json`, overlays keys that exist in `mintbot.DEFAULTS`, and validates. Unknown keys are dropped. That is why every sniper key must exist in `DEFAULTS`.

If `fivemin_enabled` or `sniper_5m_enabled` is true at **startup**, mintbot starts `mintbot-fivemin`. Turning the sniper on later in JSON is not enough until restart: the thread is created only in `main()`. Once the thread is running, `Runner` reads `current_cfg()` every tick, and sell/mint ticks reload JSON when mtime or size changes, so most sniper knobs hot-reload. Flags that only apply at start (`feed_process`, `rust_hotpath`, `gc_freeze_hotpath`, `thread_switch_interval_s`) need a restart.

`dry_run` for 5m is `fivemin_dry_run` if set, else the top-level `dry_run`. Live: both false.

<a id="section-8"></a>
## Discovery, startup skip, strike

The IO thread discovers 5m markets and writes new rows into `logs/fivemin_state.json`. For each open window that still lacks a strike, `_poll_gamma_strikes` GETs Gamma `/events?slug=btc-updown-5m-<start>` at most once per second, with a cache-busting `_=<epoch_ms>` query and `Cache-Control: no-cache`. A null `eventMetadata` or missing `priceToBeat` leaves the strike empty and the sniper idle (`row.strike is None` returns before any jump work).

The strategy tick copies a fetched strike onto the row as `strike_source=gamma_price_to_beat`.

The brief’s “~22s after open” is an operator observation of Gamma’s publish delay. The code does not wait 22 seconds. It polls until the field is present, then the sniper may fire, subject to `sniper_ttm_max_s`.

While the window is open the tick also caches the Binance open print per source on the row (`binance_open_by_source`). The open is the last print of that source at or before window start, looked up over `BINANCE_OPEN_WINDOW_MS` (900s), because a quiet bookTicker may not print inside a 5s window. After the cache is filled, a later scan reads the cache and only the latest tick.

<a id="section-9"></a>
## Trigger detection

Live `sniper_event_driven` is true. Each accepted price change on a feed calls `Runner.on_binance_tick`, which runs `best_jump_in_window` and, if either side’s jump clears `sniper_jump_usd`, `_sniper_on_jump`. The poll tick also calls `_sniper_check` unless the grid is `trigger_only` (that flag is set only on the shared-ring parent grid).

Jump window: live `sniper_window_ms` **500**. For each allowed source the grid takes the min and max of that source’s own ticks in the window (Rust `TickRing.window_minmax` when `rust_hotpath` loaded `polyhot`, else a Python scan). 

- `up_jump` = current − min  
- `down_jump` = max − current  

Sources are never mixed: a Coinbase print is not compared with a Binance min. Live `sniper_trigger_sources` is **`["coinbase"]`**, so only Coinbase can trigger. Code default is `null` (every source). Extra sockets still connect because `sniper_extra_ws_enabled` defaults true; they feed the grid, and in `gamma_binance` mode the estimate still comes from Binance, not from Coinbase.

`best_jump_in_window` keeps the source with the largest jump magnitude. The window is anchored on `time.monotonic()` receive time so a poll cannot revive a stale jump.

If the newest trigger’s exchange stamp is older than `fivemin_btc_max_age_s` (live **3.0s**), the scan returns with no reject line.

Primary feed URL is `fivemin_binance_url` (Binance aggTrade). Extra URLs (defaults): Binance spot bookTicker, Binance USD-M bookTicker, Bybit, Coinbase, Deribit, Kraken, Bitstamp. Live `sniper_futures_ws_enabled` is false, so the combined futures aggTrade+bookTicker URL is not added; the futures **bookTicker** extra URL is still in the default extra list.

Reconnect backoff is 1s, 2s, 5s, then 10s. A connection that had been receiving messages drops back to 1s.

<a id="section-10"></a>
## Estimate and signed gap

Once a jump exists and `uses_gamma_binance` is true:

1. Read cached open and live Binance from one source (`binance_anchor_legs`). Live tick age must be ≤ `fivemin_btc_max_age_s`.
2. `est = binance_now + (strike − binance_open)`. Any missing leg rejects gate `est`.
3. For side `up`, `gap = est − strike`. For `down`, `gap = strike − est`.

The first successful estimate in a window logs one `sniper_gate_reject` with `gate=est` and the fields `strike`, `strike_source`, `binance_open`, `binance_spot`, `est`. That line is diagnostic; it is not a block.

`sniper_gap_estimator: "e3"` and `sniper_use_offset: true` remain in live JSON. In `gamma_binance` mode the scan sets `use_e3 = false` and `offset = 0` and never calls `SniperGapEstimator.estimate`. Decision logs carry `gap_estimator: "gamma_binance"`.

<a id="section-11"></a>
## Gates, in order

A scan that returns early without a side (sniper off, already attempted, no strike, startup skip, ttm out of band, no jump, stale trigger, missing estimate) does not reach the side loop. TTM out of band logs gate `ttm` once per slug.

Live TTM band: **15s ≤ ttm ≤ 180s**. Code default max is 240s.

For each side whose jump is ≥ `sniper_jump_usd` (live **25**), in this order:

| Order | Gate | Live / default | What happens |
|---|---|---|---|
| 1 | jump size | 25 USD / 25 | Side skipped with no reject line if the jump is short. |
| 2 | `direction` | on / on (`sniper_jump_direction_check`) | `reject_both` if both jumps clear 25. `reject_net` if the net move from the window’s opening print disagrees with the side. Missing window bounds fail open as `unavailable`. |
| 3 | `trigger_lag` | 0 / 0 | Off. A positive `sniper_max_trigger_lag_ms` would reject a late receive. |
| 4 | `min_gap` | 20 USD / 20 | Signed estimate gap must be ≥ 20. |
| 5 | `cl_wrong_side` | guard on / off | See below. |
| 6 | `book_age` | 1500 ms / 1500 | Only if the quote carries `age_ms`. |
| 7 | `ask_range` | [0.50, 0.97] / [0.50, 0.97] | Missing ask or ask outside the band. |
| 8 | `min_fill` | floor = `sniper_min_ask` 0.50 | Blocks if best ask is under the floor. |
| 9 | prepare | — | Sets `row.sniper_5m.attempted` **before** the cash check. Then `expired`, `disabled`, `daily_stop`, `cash`. |

**Chainlink guard in `gamma_binance` mode.** Live `sniper_cl_guard` is true. The scan does **not** call `chainlink_guard_reading`. It sets `cl_gap = gap_usd` (the same signed estimate gap) and logs `cl_guard_mode: "gamma_binance"`. The reject fires when `cl_gap < sniper_cl_min_gap_usd`. That minimum defaults to **0** and is absent from live JSON, so the guard only blocks a **wrong-side** estimate (gap < 0). After `min_gap` already required gap ≥ 20, a wrong-side estimate cannot also pass `min_gap`. In live config the guard is therefore redundant with `min_gap`, and `sniper_cl_guard_mode: "raw"` is ignored.

**Cash.** Free cash is the last pUSD sample (must be ≤ 60s old) minus reserves minus spends since the sample. Reserves are pending mint reserve plus reclaim-hedge reserve; with `entry_enabled` false the 15m share reserve is not added. The sniper also subtracts `fivemin_cash_buffer_usd` (default 5). Required free cash is `sniper_shares × sniper_max_ask` (5.15 × 0.97 = 4.9955), not the truncated $4.99.

**One shot.** `attempted` is set in prepare, including when cash later blocks. That market will not snipe again.

Gate reject lines are written **after** any order POST. Each gate logs at most once per slug/side.

<a id="section-12"></a>
## Order placement and the latency path

On the event-driven path, `_sniper_on_jump` takes `_tick_lock` (50 ms timeout; a miss logs `fivemin_sniper_lock_miss`), builds quotes from the live book, runs the scan with `defer_buy=True`, releases the lock, **then** POSTs. Journal lines flush after the POST.

`_fivemin_buy` → `_fak_buy`:

1. Convert shares × limit to whole-cent USDC.
2. Dry-run returns before any client call.
3. Reuse the process CLOB client (HTTP/2).
4. Tick size / neg-risk / version come from the warmup cache when present. Protocol V2 tokens sign as exchange version 3.
5. If `presign_enabled` (default and live true) and the cache has a matching BUY for this token, USDC, limit, and FAK, pop that signature. Otherwise sign now.
6. `fast_post_order` posts on the dedicated warm HTTP/2 client.

Warmup runs when the current and next window tokens change: metadata plus, when the sniper is on, a presign of `reclaim_buy_usdc(sniper_shares, sniper_max_ask)` at `sniper_max_ask`. Live that is $4.99 at 0.97. Changing `sniper_shares` without a restart leaves the old presign until the next warmup; a cache miss signs on the hot path.

`clob_keepalive_always_on` is true live (and the sniper flag also forces keepalive). A separate `/time` ping keeps the helper client warm. The order connection warmer pings `/time` about every 2s (`ORDER_WARM_INTERVAL_S`).

Fill, nofill, and error each write `sniper_order_latency` after the POST, with trigger receive stamps, decision time, sign time, and TTFB fields. Console alerts go through the 5m alert callback.

<a id="section-13"></a>
## After the fill: low-fill exit, settle, redeem

The sniper position lives on `row["sniper_5m"]["position"]`. The older `_manage` dump only looks at `row["position"]` (the `fivemin_enabled` main entry). A sniper fill is **not** dumped by `fivemin_dump_*`.

If the average fill is under `sniper_min_ask`, `_low_fill_exit` FAK-sells at the live bid (dump helper path). A partial sell leaves the rest.

At window end, settlement uses Gamma as described above. Then `_redeem_remainder`: if `redeem_enabled` and shares remain, mintbot writes a redeem job with `source=fivemin` immediately (it does not wait `redeem_min_after_end_s`). The redeem thread still waits until the market is resolved and the held legs pay at least `redeem_min_payout_usd`. Live `redeem_enabled` true, `redeem_startup_sweep` false, so only jobs this process creates are redeemed. Protocol V2 jobs redeem through PositionManager / Router; V1 jobs use the CTF adapter. Mint and redeem share `RELAY_SUBMIT_LOCK`.

<a id="part-iv"></a>
# Part IV — Feeds, rings, and hot-path knobs

<a id="section-14"></a>
## In-process feeds (live)

Live JSON does **not** set `feed_process`. Code default is **false**. Example JSON is false. On this snapshot the sniper uses in-process `BinanceTrades` and `on_binance_tick`. The brief’s “feed child process is live” is not supported by the supplied JSON; see landmines.

Each feed writes a tick only when the price **changes**. A repeated price still calls `PriceGrid.refresh_recv_wall` so the live-age check sees a fresh receive stamp. Without that, a quiet bookTicker could fail the 3s age check while messages were still arriving.

`latest_source_tick` returns `(exchange_ms, recv_wall_ms, price)`. Live-age uses the receive wall stamp.

<a id="section-15"></a>
## Optional feed child and shared ring

When `feed_process` is true, `Runner` starts `python -m buy.feed_worker` as a subprocess (not `fork`, so the child does not inherit mintbot’s threads). The child owns the sockets, the grid, and jump detection. It writes ticks into a shared-memory ring (capacity 4096, up to 9 sources) and a trigger slot, then wakes the parent with `eventfd`.

The parent’s `SharedPriceGrid` has `trigger_only = True`, so the poll path does not rescan. `on_feed_trigger` trusts the child’s jump verdict and still runs the rest of the gates in the parent. Order sending stays in the parent.

**Header fix (#305).** Per-source tick counters used to start at `H_TICKS` (slot 3). Slot 4 is `H_TRIG_W`. The first published trigger overwrote `binance_spot`’s exchange-ring count, and `latest_source_tick("binance_spot")` read an unwritten slot with price 0. Counters now start at `H_TICK_COUNT` (slot 8). Parent liveness uses `H_PARENT_NS` at the end of the 32-slot header.

If the child dies or misses heartbeats, the parent logs `feed_process_fallback` and starts in-process feeds.

`benchmarks/latency_isolation.md` measured the child path slower than in-process on that bench and recommended leaving the flag off. That is consistent with the code default.

<a id="section-16"></a>
## Rust `polyhot`, GC freeze, tick lock

Live `rust_hotpath` true. `PriceGrid` loads `polyhot.TickRing` when the extension imports; otherwise it logs and uses Python deques. `requirements.txt` does not install `polyhot`. The Zurich venv must already have the built extension, or `fivemin_price_grid` will show `rust_enabled` false.

Live `gc_freeze_hotpath` true: after 5m warmup objects exist, the process collects and `gc.freeze()`s, and records pause times.

Live `thread_switch_interval_s` **0.001** (default 0 leaves the interpreter alone).

Live `tick_lock_short` true: log and alert calls during a tick are buffered and flushed after `_tick_lock` is released. `save` is never buffered.

<a id="part-v"></a>
# Part V — Knobs, operations, landmines

<a id="section-17"></a>
## Knobs that matter

| Key | Code default | Live as of 29 Dec 2026 |
|---|---|---|
| `sniper_5m_enabled` | false | **true** |
| `fivemin_enabled` | false | false |
| `entry_enabled` | false | false |
| `dry_run` / `fivemin_dry_run` | true / null | false / false |
| `sniper_ref_source` | `gamma_binance` | absent → **gamma_binance** |
| `sniper_shares` | 10 | **5.15** ($4.99 at 0.97) |
| `sniper_jump_usd` | 25 | 25 |
| `sniper_window_ms` | 500 | 500 |
| `sniper_min_gap_usd` | 20 | 20 |
| `sniper_min_ask` / `sniper_max_ask` | 0.50 / 0.97 | 0.50 / 0.97 |
| `sniper_ttm_min_s` / `sniper_ttm_max_s` | 15 / 240 | 15 / **180** |
| `sniper_trigger_sources` | null (all) | **`["coinbase"]`** |
| `sniper_event_driven` | true | true |
| `sniper_use_offset` | true | true (unused in gamma_binance) |
| `sniper_gap_estimator` | e3 | e3 (unused in gamma_binance) |
| `sniper_cl_guard` | false | **true** (gap-based; min gap 0) |
| `sniper_cl_guard_mode` | raw | raw (unused in gamma_binance) |
| `sniper_jump_direction_check` | true | absent → true |
| `sniper_max_trigger_lag_ms` | 0 | absent → 0 |
| `sniper_max_book_age_ms` | 1500 | 1500 |
| `fivemin_book_ws` | false | **true** |
| `fivemin_book_ws_stale_s` | 1.0 | 1.0 |
| `fivemin_btc_max_age_s` | 3.0 | 3.0 |
| `fivemin_daily_stop_usd` | -150 | **-50** |
| `fivemin_book_record_window_s` | 150 | 250 |
| `presign_enabled` | true | true |
| `clob_keepalive_always_on` | true | true |
| `rust_hotpath` | false | **true** |
| `gc_freeze_hotpath` | false | **true** |
| `thread_switch_interval_s` | 0 | **0.001** |
| `tick_lock_short` | false | **true** |
| `feed_process` | false | absent → **false** |
| `redeem_enabled` | false | **true** |
| `redeem_startup_sweep` | true | **false** |
| `oracle_log_enabled` | true | true (15m tape thread; unused by sniper) |

15m sell knobs in the same JSON (`sell_enabled` true, scrap 3¢, dump 0.25, and the rest) apply only if a 15m bag exists. With entry off, they do not open new risk.

<a id="section-18"></a>
## Deploy, restart, logs, journald

`.github/workflows/deploy.yml` still SSHs to **GCP** secrets, `git pull`s, pip-installs, and **does not restart**. It does not describe the Zurich host. Treat a merge as “code may land somewhere”; confirm the live box separately. Creating a PR is not a merge and not a restart.

Operator restart, when asked: `sudo systemctl restart polymintbot`. Do not start `polypathlog`, scrapbidder, lockbot, or buybots.

Useful reads (no secrets):

```text
systemctl status polymintbot
journalctl -u polymintbot -f
tail -f /home/ubuntu/poly-money-maker/mintbot.log
```

Sniper events to grep: `fivemin_price_grid`, `sniper_gate_reject`, `fivemin_sniper_fill`, `fivemin_sniper_nofill`, `sniper_order_latency`, `presign_warmed`, `fivemin_sniper_settle`, `redeem_*`, `feed_process_*` (should be absent while the flag is false).

`deploy/journald-size.conf` is the repo’s journal cap (`SystemMaxUse=400M`, `SystemKeepFree=2G`, no `MaxRetentionSec`). Whether Zurich has that drop-in installed is an operator fact; this checkout cannot see the live journald config. `polyarchive.timer` copies logs and does not trade.

Hot reload: editing live JSON is picked up on the next sell/mint tick for keys `load_strategy` keeps. Restart for start-only flags and for a new `sniper_shares` presign.

<a id="section-19"></a>
## Dublin recorder

Operator-verified 29 Dec 2026: a Dublin AWS box runs only the market-data recorder (`mdrecorder`). That unit name is **not** in this repository. This tree’s recorder is `recorder.py` / `deploy/polyrecorder.service`, a 15m full-depth tape plus RTDS oracle file. Leave mintbot’s copy stopped unless asked. Dublin is geoblocked for trading; recording public books is a separate process.

<a id="section-20"></a>
## Still in the tree, not live

**15m mint / scrap / dump / reclaim.** Code remains in `mintbot.py` and `buy/mint_*.py`. Live `entry_enabled` false. `sell_enabled` true does nothing without a bag. Reclaim is off. Do not treat `CURRENT.md` history or the previous revision of this file as live 15m instructions.

**Older 5m loser path.** `fivemin_enabled` false. Persist, loser band, side98, and momentum gates do not buy. Daily stop and cash sampling are shared with the sniper.

**`sniper_ref_source=rtds`.** Restores RTDS strike, E3, and the live Chainlink guard. Not live. RTDS topics are retired.

**`feed_process`.** Implemented, default off, not in the 29 Dec live JSON.

**Recorder, pathlog, scrapbidder, lockbot.** Pathlog retired. Lockbot deleted. Scrapbidder opt-in and off. Recorder opt-in.

<a id="section-21"></a>
## Landmines

1. **Code wins over a brief.** `feed_process` is off unless JSON sets it. The 29 Dec JSON does not.
2. **`gamma_binance` ignores E3 and `sniper_cl_guard_mode`.** Leaving those keys in JSON does not restore RTDS behaviour.
3. **5m RTDS is not started** in the default source mode, so `_winner` cannot use `boundaries[end]`. Settlement waits for Gamma (~2 minutes after the end, then every 30s).
4. **`oracle_log_enabled` true** still starts the 15m RTDS tape thread. That feed is retired. Failures log `oracle_log_fail` and do not drive the sniper.
5. **Strike slug vs series slug.** Discovery uses `btc-up-or-down-5m`. Gamma strike fetch uses `btc-updown-5m-<start>`.
6. **Attempt latch.** A cash or daily-stop block still sets `sniper_5m.attempted`.
7. **Presign size.** Live $4.99 is `floor(5.15 × 0.97)`. Changing shares or the cap without warmup posts a cache miss and signs on the hot path.
8. **`polyhot` is optional at import.** `rust_hotpath` true with a missing extension silently uses Python rings.
9. **Repo systemd unit and deploy workflow are stale** (Google/GCP paths). The live unit is Zurich/`ubuntu`.
10. **Startup skip.** A restart mid-window will not snipe that window.
11. **Cash sample older than 60s** makes `cash_free` return None and blocks the snipe.
12. **One Coinbase trigger source.** Other venues can move without firing. The estimate is still Binance-anchored.
13. **Do not import `mintbot.py` in tests.**
14. **Never commit `.env` or live `strategy_mint.json`.**
15. **`AGENTS.md` is stale** relative to this live desk. Do not follow its 15m “live knobs” as current.

<a id="section-22"></a>
## Glossary

| Term | Meaning |
|---|---|
| Strike | Gamma `priceToBeat` for the 5m window. |
| Estimate | Binance now, shifted by `priceToBeat − Binance` at the open. |
| Gap | Signed estimate minus strike, in the direction of the side. |
| Jump | Current source price versus that source’s min or max in `sniper_window_ms`. |
| FAK | Fill-and-kill. Unfilled size cancels. |
| Presign | A signed order cached before the trigger, popped once. |
| `gamma_binance` | Default sniper reference: Gamma strike + Binance anchor. |

# Changelog

- **2026-12-29** — Rewrote this document for the live desk: Zurich `polymintbot` at `c3987b8` (#305), 5m sniper on, 15m entry off, older 5m path off. Documented Gamma `priceToBeat`, the Binance-anchored estimate, gate order, presigned $4.99 orders at 5.15 shares, in-process feeds (`feed_process` default off), the shared-ring header fix, receive-stamp refresh, settlement via Gamma when RTDS is not started, and redeem. Previous revisions described the 15m mint/scrap/dump/reclaim system through #258 (13 Oct 2026).

- **2026-10-15** — 15m book websocket, dump-kept cap, price tape, shadow early scrap (historical; 15m entry is now off).

- **2026-10-13** — Aligned the previous revision to `main` through #258 and the 13 Oct 15m live reference.

- **2026-10-03** — 15m 200-share sequential desk notes (historical).

- **2026-09-19** — Sequences and redeem chapter; buybot tour retired.

*End of technical design.*
