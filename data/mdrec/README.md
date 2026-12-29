# mdrecorder per-second dataset, BTC 5-minute up/down markets, 21-29 Dec 2026

Source: Dublin recorder (~/mdrecorder/out on the Dublin server). Receive times are Dublin receive wall-clock times, which differ slightly from the Zurich trading bot's receive times.

Files: mdrec_YYYY-MM-DD.parquet (one row per market per second, UTC day of market start), markets.parquet (one row per market).

Range: markets starting 2026-12-21 00:00 UTC through 2026-12-29 13:55 UTC. 2,472 markets x 300 s = 741,600 rows.
A market is included if its full 300 s window is inside the recording span. feeds_complete is false for 4 markets where an exchange feed had a gap > 20 s inside the window.

Row columns
- slug, start (epoch s), t (0..299, second offset), ttm = 299 - t (seconds left at the end of second t)
- coinbase_last: last Coinbase BTC-USD trade price (match/last_match) received before the end of second t
- coinbase_vol_1s: Coinbase trade size summed over second t
- cb_max_up_jump_500ms / cb_max_down_jump_500ms: for every Coinbase trade received during second t, look at trades in the 500 ms ending at that trade; take the largest rise (price minus earlier minimum) and largest fall (earlier maximum minus price); max over those trades. 0 if no trade in the second.
- binance_spot_mid, bybit_perp_mid: last mid before end of second t (Binance spot bookTicker; Bybit perp orderbook.1)
- up/down_best_bid, up/down_best_ask, up/down_ask_size: recorded Polymarket book, last state before end of second t. NaN when no book was recorded. An empty side is NaN. ask_size is the size at the best ask, from a rebuilt book (checked against the feed's best_bid/best_ask).
- up/down_last_trade_rec: last recorded Polymarket trade price per side (poly_trades, only during book bursts)
- up/down_px_hist: Polymarket price history, forward-filled. The old CLOB prices-history endpoint is retired; taken from https://data-api.polymarket.com/v2/prices-history with bucket_seconds=60 (finest allowed). Mostly one point per minute, plus exact points near the end.
- up/down_last_trade_pub: last public trade price per side from https://data-api.polymarket.com/v2/trades (whole-second timestamps; they line up best about 1 s behind the recorder's receive time)
- price_to_beat, final_price, winner (up if final_price >= price_to_beat; 2 markets lack finalPrice and use Gamma outcomePrices), has_book, feeds_complete

markets.parquet: per-market fields, token ids, condition id, winner and winner_source, gamma_winner, winner_matches_gamma, feed max gaps, has_book (book recorded for the whole window), book_partial, has_px_hist, px_hist_resolution_s, has_rec_trades, has_pub_trades, poly_price_source, in_recorder_poly_markets.

binance_fut was not included.
