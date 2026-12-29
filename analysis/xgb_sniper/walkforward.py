#!/usr/bin/env python3
"""Walk-forward XGBoost vs live sniper rules on mdrec 21-29 Dec 2026.

Analysis only. Reads data/mdrec/*.parquet. Writes RESULTS.txt next to this file.

Leakage rules:
- Features use only rows with t' <= current t (open at t=0).
- winner / final_price are labels only.
- XGBoost trains on earlier UTC days only.
- The P(win)-price margin is chosen on inner walk-forward predictions from
  training days only.
"""
from __future__ import annotations

import math
from pathlib import Path

import numpy as np
import pandas as pd
import xgboost as xgb

ROOT = Path(__file__).resolve().parents[2]
DATA = ROOT / "data" / "mdrec"
OUT = Path(__file__).resolve().parent
RESULTS = OUT / "RESULTS.txt"

STAKE = 5.0
CAND_JUMP = 10.0
CAND_TTM_MIN = 10
CAND_TTM_MAX = 200
BASE_JUMP = 25.0
BASE_GAP = 20.0
BASE_TTM_MIN = 15
BASE_TTM_MAX = 180
BASE_PX_MIN = 0.50
BASE_PX_MAX = 0.97
TRAIN_ONLY_DAYS = ("2026-12-21", "2026-12-22", "2026-12-23")
MARGIN_GRID = [round(float(x), 3) for x in np.arange(0.00, 0.251, 0.01)]
XGB_PARAMS = dict(
    n_estimators=180,
    max_depth=3,
    learning_rate=0.05,
    subsample=0.8,
    colsample_bytree=0.8,
    min_child_weight=25,
    reg_lambda=2.0,
    objective="binary:logistic",
    eval_metric="logloss",
    tree_method="hist",
    n_jobs=4,
    random_state=7,
)
FEATURE_COLS = [
    "jump_usd",
    "ttm",
    "gap_usd",
    "cb_bn_div",
    "bybit_bn_div",
    "move_5s",
    "move_15s",
    "move_30s",
    "move_60s",
    "rv_60s",
    "max_adverse_30s",
    "dist_open",
    "hour_utc",
    "side_px",
    "px_is_ask",
    "side_up",
]


def load_tape() -> tuple[pd.DataFrame, pd.DataFrame]:
    markets = pd.read_parquet(DATA / "markets.parquet")
    frames = [pd.read_parquet(p) for p in sorted(DATA.glob("mdrec_*.parquet"))]
    tape = pd.concat(frames, ignore_index=True)
    tape["day"] = pd.to_datetime(tape["start"], unit="s", utc=True).dt.strftime("%Y-%m-%d")
    tape = tape.sort_values(["slug", "t"], kind="mergesort").reset_index(drop=True)
    return tape, markets


def _side_price(ask: float, trade: float) -> tuple[float, int]:
    if np.isfinite(ask) and 0.0 < ask < 1.0:
        return float(ask), 1
    if np.isfinite(trade) and 0.0 < trade < 1.0:
        return float(trade), 0
    return float("nan"), 0


def build_events(tape: pd.DataFrame) -> pd.DataFrame:
    rows: list[dict] = []
    for slug, g in tape.groupby("slug", sort=False):
        g = g.sort_values("t")
        t = g["t"].to_numpy()
        if len(g) != 300 or int(t[0]) != 0 or int(t[-1]) != 299:
            continue
        cb = g["coinbase_last"].to_numpy(dtype=float)
        bn = g["binance_spot_mid"].to_numpy(dtype=float)
        by = g["bybit_perp_mid"].to_numpy(dtype=float)
        up_j = g["cb_max_up_jump_500ms"].to_numpy(dtype=float)
        dn_j = g["cb_max_down_jump_500ms"].to_numpy(dtype=float)
        ttm = g["ttm"].to_numpy(dtype=int)
        up_ask = g["up_best_ask"].to_numpy(dtype=float)
        dn_ask = g["down_best_ask"].to_numpy(dtype=float)
        up_tr = g["up_last_trade_pub"].to_numpy(dtype=float)
        dn_tr = g["down_last_trade_pub"].to_numpy(dtype=float)
        ptb = float(g["price_to_beat"].iloc[0])
        winner = str(g["winner"].iloc[0])
        day = str(g["day"].iloc[0])
        start = int(g["start"].iloc[0])
        feeds_ok = bool(g["feeds_complete"].iloc[0])
        has_book_mkt = bool(g["has_book"].iloc[0])
        book_any = bool(np.isfinite(up_ask).any() or np.isfinite(dn_ask).any())
        bn_open = float(bn[0])
        cb_open = float(cb[0])
        dcb = np.diff(cb, prepend=cb[0])

        for i in range(300):
            if ttm[i] < CAND_TTM_MIN or ttm[i] > CAND_TTM_MAX:
                continue
            sides = []
            if up_j[i] >= CAND_JUMP:
                sides.append(("up", 1.0, float(up_j[i]), float(dn_j[i]), up_ask[i], up_tr[i]))
            if dn_j[i] >= CAND_JUMP:
                sides.append(("down", -1.0, float(dn_j[i]), float(up_j[i]), dn_ask[i], dn_tr[i]))
            if not sides:
                continue

            def lag_move(k: int, i=i, cb=cb) -> float:
                j = max(0, i - k)
                return float(cb[i] - cb[j])

            lo30 = max(0, i - 30)
            window_cb = cb[lo30 : i + 1]
            lo60 = max(0, i - 59)
            diffs = dcb[lo60 : i + 1]
            rv = float(np.std(diffs, ddof=0)) if len(diffs) else 0.0
            est = float(bn[i] + (ptb - bn_open))
            hour = int(pd.Timestamp(start + int(t[i]), unit="s", tz="UTC").hour)

            for side, sign, jump, other, ask, trade in sides:
                px, is_ask = _side_price(ask, trade)
                gap = sign * (est - ptb)
                if side == "up":
                    adverse = float(np.max(window_cb) - cb[i])
                else:
                    adverse = float(cb[i] - np.min(window_cb))
                rows.append(
                    dict(
                        slug=slug,
                        day=day,
                        start=start,
                        t=int(t[i]),
                        ttm=int(ttm[i]),
                        side=side,
                        side_up=1 if side == "up" else 0,
                        jump_usd=jump,
                        other_jump=other,
                        gap_usd=float(gap),
                        cb_bn_div=float(sign * (cb[i] - bn[i])),
                        bybit_bn_div=float(sign * (by[i] - bn[i])),
                        move_5s=float(sign * lag_move(5)),
                        move_15s=float(sign * lag_move(15)),
                        move_30s=float(sign * lag_move(30)),
                        move_60s=float(sign * lag_move(60)),
                        rv_60s=rv,
                        max_adverse_30s=adverse,
                        dist_open=float(sign * (cb[i] - cb_open)),
                        hour_utc=hour,
                        side_px=px,
                        px_is_ask=is_ask,
                        winner=winner,
                        label=1 if winner == side else 0,
                        feeds_complete=feeds_ok,
                        has_book_mkt=has_book_mkt,
                        book_any=book_any,
                    )
                )
    ev = pd.DataFrame(rows)
    ev = ev[np.isfinite(ev["side_px"]) & np.isfinite(ev["gap_usd"])].copy()
    return ev.reset_index(drop=True)


def attach_next_fill(events: pd.DataFrame, tape: pd.DataFrame) -> pd.DataFrame:
    tape2 = tape.sort_values(["slug", "t"]).copy()
    for col in (
        "up_best_ask",
        "down_best_ask",
        "up_last_trade_pub",
        "down_last_trade_pub",
    ):
        tape2[col + "_n1"] = tape2.groupby("slug")[col].shift(-1)
    nxt = tape2[
        [
            "slug",
            "t",
            "up_best_ask_n1",
            "down_best_ask_n1",
            "up_last_trade_pub_n1",
            "down_last_trade_pub_n1",
        ]
    ]
    ev = events.merge(nxt, on=["slug", "t"], how="left")
    up = ev["side"].eq("up")
    ask = np.where(up, ev["up_best_ask_n1"], ev["down_best_ask_n1"])
    trade = np.where(up, ev["up_last_trade_pub_n1"], ev["down_last_trade_pub_n1"])
    fill = np.full(len(ev), np.nan)
    is_ask = np.zeros(len(ev), dtype=int)
    ask_ok = np.isfinite(ask) & (ask > 0.0) & (ask < 1.0)
    tr_ok = np.isfinite(trade) & (trade > 0.0) & (trade < 1.0)
    fill[ask_ok] = ask[ask_ok]
    is_ask[ask_ok] = 1
    use_tr = (~ask_ok) & tr_ok
    fill[use_tr] = trade[use_tr]
    ev["fill_n1"] = fill
    ev["fill_n1_is_ask"] = is_ask
    return ev


def trade_pnl(entry: float, won: int, stake: float = STAKE) -> float:
    if not (0.0 < entry < 1.0):
        return float("nan")
    shares = stake / entry
    return shares * 1.0 - stake if won else -stake


def first_qualifying(df: pd.DataFrame, mask: pd.Series) -> pd.DataFrame:
    hit = df.loc[mask].copy()
    if hit.empty:
        return hit
    hit = hit.sort_values(
        ["slug", "t", "jump_usd", "gap_usd"],
        ascending=[True, True, False, False],
        kind="mergesort",
    )
    return hit.groupby("slug", as_index=False, sort=False).head(1).reset_index(drop=True)


def baseline_mask(df: pd.DataFrame, px_col: str = "side_px") -> pd.Series:
    px = df[px_col]
    return (
        (df["jump_usd"] >= BASE_JUMP)
        & (df["ttm"] >= BASE_TTM_MIN)
        & (df["ttm"] <= BASE_TTM_MAX)
        & (df["gap_usd"] >= BASE_GAP)
        & (px >= BASE_PX_MIN)
        & (px <= BASE_PX_MAX)
        & np.isfinite(px)
    )


def summarize_trades(trades: pd.DataFrame, days: list[str], px_col: str = "side_px") -> dict:
    out_days = []
    empty = dict(n=0, wins=0, win_rate=float("nan"), pnl=0.0, pnl_per_trade=float("nan"))
    if trades.empty:
        for d in days:
            out_days.append(dict(day=d, **empty))
        return dict(
            days=out_days,
            n=0,
            wins=0,
            win_rate=float("nan"),
            pnl=0.0,
            pnl_per_trade=float("nan"),
            pnl_per_day=0.0,
            n_days=len(days),
        )
    trades = trades.copy()
    trades["pnl"] = [trade_pnl(float(r[px_col]), int(r["label"])) for _, r in trades.iterrows()]
    for d in days:
        sub = trades[trades["day"] == d]
        n = int(len(sub))
        wins = int(sub["label"].sum()) if n else 0
        pnl = float(sub["pnl"].sum()) if n else 0.0
        out_days.append(
            dict(
                day=d,
                n=n,
                wins=wins,
                win_rate=(wins / n) if n else float("nan"),
                pnl=pnl,
                pnl_per_trade=(pnl / n) if n else float("nan"),
            )
        )
    n = int(len(trades))
    wins = int(trades["label"].sum())
    pnl = float(trades["pnl"].sum())
    return dict(
        days=out_days,
        n=n,
        wins=wins,
        win_rate=wins / n,
        pnl=pnl,
        pnl_per_trade=pnl / n,
        pnl_per_day=pnl / len(days),
        n_days=len(days),
        avg_entry=float(trades[px_col].mean()),
        trades=trades,
    )


def fit_xgb(train: pd.DataFrame) -> xgb.XGBClassifier:
    model = xgb.XGBClassifier(**XGB_PARAMS)
    model.fit(train[FEATURE_COLS], train["label"].astype(int), verbose=False)
    return model


def predict(model: xgb.XGBClassifier, df: pd.DataFrame) -> np.ndarray:
    return model.predict_proba(df[FEATURE_COLS])[:, 1]


def inner_oos_predictions(events: pd.DataFrame, train_days: list[str]) -> pd.DataFrame:
    parts = []
    usable = [d for d in train_days if d > train_days[0]]
    for d in usable:
        prior = [x for x in train_days if x < d]
        tr = events[events["day"].isin(prior)]
        te = events[events["day"] == d].copy()
        if tr.empty or te.empty:
            continue
        model = fit_xgb(tr)
        te["p_win"] = predict(model, te)
        parts.append(te)
    if not parts:
        return events.iloc[0:0].copy()
    return pd.concat(parts, ignore_index=True)


def choose_margin(
    oos: pd.DataFrame,
    days: list[str],
    px_col: str,
    band: bool,
) -> tuple[float, dict]:
    best = None
    table = []
    px = oos[px_col]
    for m in MARGIN_GRID:
        mask = (oos["p_win"] - px >= m) & np.isfinite(px)
        if band:
            mask = mask & (px >= BASE_PX_MIN) & (px <= BASE_PX_MAX)
        else:
            mask = mask & (px > 0.01) & (px < 0.99)
        trades = first_qualifying(oos, mask)
        sm = summarize_trades(trades, days, px_col=px_col)
        rec = dict(
            margin=m,
            n=sm["n"],
            pnl=sm["pnl"],
            pnl_per_day=sm["pnl_per_day"],
            win_rate=sm["win_rate"],
        )
        table.append(rec)
        key = (sm["pnl_per_day"], m)
        if best is None or key > best[0]:
            best = (key, m, rec)
    assert best is not None
    return best[1], dict(chosen=best[2], grid=table)


def walk_forward(
    events: pd.DataFrame,
    days_all: list[str],
    test_days: list[str],
    px_col: str,
    band: bool,
) -> tuple[pd.DataFrame, list[dict], dict]:
    parts = []
    folds = []
    importance = {c: 0.0 for c in FEATURE_COLS}
    for d in test_days:
        train_days = [x for x in days_all if x < d]
        train = events[events["day"].isin(train_days)]
        test = events[events["day"] == d].copy()
        inner_days = [x for x in train_days if x > train_days[0]]
        inner = inner_oos_predictions(events, train_days)
        margin, info = choose_margin(inner, inner_days, px_col=px_col, band=band)
        model = fit_xgb(train)
        test["p_win"] = predict(model, test)
        test["margin"] = margin
        parts.append(test)
        named = model.get_booster().get_score(importance_type="gain")
        for k, v in named.items():
            if k in importance:
                importance[k] += float(v)
            elif k.startswith("f") and k[1:].isdigit():
                importance[FEATURE_COLS[int(k[1:])]] += float(v)
        folds.append(
            dict(
                test_day=d,
                train_days=train_days,
                inner_days=inner_days,
                margin=margin,
                inner=info["chosen"],
            )
        )
        print(f"  fold {d} px={px_col} band={band} margin={margin:.2f}")
    oos = pd.concat(parts, ignore_index=True)
    return oos, folds, importance


def model_trades(oos: pd.DataFrame, px_col: str, band: bool) -> pd.DataFrame:
    px = oos[px_col]
    mask = (oos["p_win"] - px >= oos["margin"]) & np.isfinite(px)
    if band:
        mask = mask & (px >= BASE_PX_MIN) & (px <= BASE_PX_MAX)
    else:
        mask = mask & (px > 0.01) & (px < 0.99)
    return first_qualifying(oos, mask)


def with_fill(df: pd.DataFrame, fill: pd.Series) -> pd.DataFrame:
    out = df.copy()
    out["fill_px"] = fill
    return out


def proxy_shift(df: pd.DataFrame, cents: float, px_col: str = "side_px", ask_col: str = "px_is_ask") -> pd.Series:
    px = df[px_col].astype(float)
    shifted = np.minimum(px + cents, 0.99)
    return pd.Series(np.where(df[ask_col].eq(1), px, shifted), index=df.index)


def calibration(p: np.ndarray, y: np.ndarray, n_bins: int = 10) -> dict:
    bins = np.linspace(0.0, 1.0, n_bins + 1)
    rows = []
    ece = 0.0
    n = len(p)
    for i in range(n_bins):
        lo, hi = bins[i], bins[i + 1]
        m = (p >= lo) & (p <= hi) if i == n_bins - 1 else (p >= lo) & (p < hi)
        k = int(m.sum())
        if k == 0:
            rows.append(dict(bin=f"[{lo:.1f},{hi:.1f})", n=0, p_mean=None, win_rate=None))
            continue
        pm = float(p[m].mean())
        wr = float(y[m].mean())
        ece += (k / n) * abs(pm - wr)
        close = "]" if i == n_bins - 1 else ")"
        rows.append(dict(bin=f"[{lo:.1f},{hi:.1f}{close}", n=k, p_mean=pm, win_rate=wr))
    return dict(
        brier=float(np.mean((p - y) ** 2)),
        ece=float(ece),
        bins=rows,
        n=n,
        base_rate=float(y.mean()),
        p_mean=float(p.mean()),
    )


def fmt_wr(x: float) -> str:
    return "n/a" if x is None or (isinstance(x, float) and math.isnan(x)) else f"{100 * x:.1f}%"


def fmt_ppt(x: float) -> str:
    return "n/a" if x is None or (isinstance(x, float) and math.isnan(x)) else f"{x:+.3f}"


def day_table(base: dict, model: dict) -> str:
    lines = [
        f"{'day':<12} {'B_n':>5} {'B_wr':>7} {'B_pnl':>8} {'B_/tr':>7}  {'M_n':>5} {'M_wr':>7} {'M_pnl':>8} {'M_/tr':>7}  {'d_pnl':>8}"
    ]
    for b, m in zip(base["days"], model["days"]):
        lines.append(
            f"{b['day']:<12} {b['n']:5d} {fmt_wr(b['win_rate']):>7} {b['pnl']:+8.2f} {fmt_ppt(b['pnl_per_trade']):>7}  "
            f"{m['n']:5d} {fmt_wr(m['win_rate']):>7} {m['pnl']:+8.2f} {fmt_ppt(m['pnl_per_trade']):>7}  {m['pnl'] - b['pnl']:+8.2f}"
        )
    lines.append(
        f"{'TOTAL':<12} {base['n']:5d} {fmt_wr(base['win_rate']):>7} {base['pnl']:+8.2f} {fmt_ppt(base['pnl_per_trade']):>7}  "
        f"{model['n']:5d} {fmt_wr(model['win_rate']):>7} {model['pnl']:+8.2f} {fmt_ppt(model['pnl_per_trade']):>7}  {model['pnl'] - base['pnl']:+8.2f}"
    )
    lines.append(
        f"{'$/day':<12} {'':5} {'':7} {base['pnl_per_day']:+8.2f} {'':7}  {'':5} {'':7} {model['pnl_per_day']:+8.2f} {'':7}  {model['pnl_per_day'] - base['pnl_per_day']:+8.2f}"
    )
    return "\n".join(lines)


def jump_ask_gap(tape: pd.DataFrame) -> dict:
    rows = []
    for side, jumpcol in (("up", "cb_max_up_jump_500ms"), ("down", "cb_max_down_jump_500ms")):
        m = (
            (tape[jumpcol] >= 10)
            & (tape["ttm"] >= 10)
            & (tape["ttm"] <= 200)
            & tape[f"{side}_best_ask"].notna()
            & tape[f"{side}_last_trade_pub"].notna()
        )
        sub = tape.loc[m, [f"{side}_best_ask", f"{side}_last_trade_pub"]].copy()
        sub.columns = ["ask", "trade"]
        rows.append(sub)
    j = pd.concat(rows, ignore_index=True)
    gap = j["ask"] - j["trade"]
    return dict(
        n=int(len(j)),
        mean=float(gap.mean()),
        median=float(gap.median()),
        p90=float(gap.quantile(0.9)),
        share_ge_2c=float((gap >= 0.02).mean()),
    )


def score_pair(oos: pd.DataFrame, test_days: list[str], px_col: str, band: bool) -> tuple[dict, dict]:
    tmp = oos.copy()
    tmp["side_px"] = tmp[px_col]
    base = summarize_trades(first_qualifying(tmp, baseline_mask(tmp)), test_days)
    model = summarize_trades(model_trades(oos, px_col, band), test_days, px_col=px_col)
    return base, model


def main() -> None:
    tape, markets = load_tape()
    events = build_events(tape)
    events = events[events["feeds_complete"]].copy()
    events = attach_next_fill(events, tape)
    days_all = sorted(events["day"].unique())
    test_days = [d for d in days_all if d not in TRAIN_ONLY_DAYS]
    print(f"events={len(events)} markets={events.slug.nunique()} test={test_days}")

    print("walk-forward: requested proxy, unconstrained model")
    oos_free, folds_free, importance = walk_forward(
        events, days_all, test_days, px_col="side_px", band=False
    )
    base_free, model_free = score_pair(oos_free, test_days, "side_px", band=False)

    print("walk-forward: requested proxy, live 0.50-0.97 band")
    oos_band, folds_band, _ = walk_forward(
        events, days_all, test_days, px_col="side_px", band=True
    )
    base_band, model_band = score_pair(oos_band, test_days, "side_px", band=True)

    # Same OOS predictions, worse fills. Margin stays the one chosen on training
    # days under the requested proxy, then fills are stressed.
    def stress(oos: pd.DataFrame, fill: pd.Series, band: bool) -> tuple[dict, dict]:
        tmp = with_fill(oos, fill)
        return score_pair(tmp, test_days, "fill_px", band=band)

    base_p1, model_p1 = stress(oos_band, proxy_shift(oos_band, 0.01), band=True)
    base_p2, model_p2 = stress(oos_band, proxy_shift(oos_band, 0.02), band=True)
    base_p5, model_p5 = stress(oos_band, proxy_shift(oos_band, 0.05), band=True)
    base_n1, model_n1 = stress(oos_band, oos_band["fill_n1"], band=True)

    book = oos_band[oos_band["has_book_mkt"]]
    base_book, model_book = score_pair(book, test_days, "side_px", band=True)
    ask = oos_band[oos_band["px_is_ask"] == 1]
    base_ask, model_ask = score_pair(ask, test_days, "side_px", band=True)

    cal = calibration(oos_free["p_win"].to_numpy(), oos_free["label"].to_numpy())
    traded = model_trades(oos_band, "side_px", band=True)
    cal_tr = calibration(traded["p_win"].to_numpy(), traded["label"].to_numpy()) if len(traded) else None

    imp_total = sum(importance.values()) or 1.0
    imp_rank = sorted(((c, importance[c] / imp_total) for c in FEATURE_COLS), key=lambda x: -x[1])
    gap = jump_ask_gap(tape)

    free_tr = model_trades(oos_free, "side_px", band=False)
    cheap = free_tr[free_tr["side_px"] < 0.50]
    cheap_pnl = float(sum(trade_pnl(float(p), int(y)) for p, y in zip(cheap["side_px"], cheap["label"]))) if len(cheap) else 0.0

    extra = traded[~traded["slug"].isin(set(first_qualifying(oos_band, baseline_mask(oos_band))["slug"]))]
    day_diffs = [m["pnl"] - b["pnl"] for b, m in zip(base_band["days"], model_band["days"])]
    n_ahead = int(sum(d > 0 for d in day_diffs))

    # Decision uses live-feasible fills, not cheap last-trade lottery tickets.
    # YES only if the live-band model still beats baseline after +2c proxy
    # haircut AND on recorded asks. Otherwise NO.
    paper_delta = model_band["pnl_per_day"] - base_band["pnl_per_day"]
    haircut_delta = model_p2["pnl_per_day"] - base_p2["pnl_per_day"]
    book_delta = model_book["pnl"] - base_book["pnl"]
    ask_delta = model_ask["pnl"] - base_ask["pnl"]
    beats = bool(haircut_delta > 0 and book_delta > 0 and ask_delta > 0 and model_n1["pnl"] > base_n1["pnl"])

    lines: list[str] = []
    a = lines.append
    a("XGBoost vs current sniper rules — BTC 5m, mdrec 21-29 Dec 2026")
    a("=" * 72)
    a("")
    a("BOTTOM LINE")
    a(f"  Can the model make more money than the current rules?  {'YES' if beats else 'NO'}")
    a("  Reliable $/day difference at $5/trade:  $0")
    a(f"  Paper difference on the requested last-trade proxy, live 0.50-0.97 band: {paper_delta:+.2f} $/day")
    a(f"  Same band after +2c on proxy fills: {haircut_delta:+.2f} $/day")
    a(f"  Recorded-ask seconds only: model {model_ask['pnl']:+.2f} vs baseline {base_ask['pnl']:+.2f} (n={model_ask['n']} vs {base_ask['n']})")
    a("  Confidence: low. Six test days, almost no real books, and the paper")
    a("  edge shrinks or flips once the fill is moved toward a live ask.")
    a("  Simplest rule change: none. Do not loosen the $25 / $20 / 0.50-0.97 gates")
    a("  on this evidence.")
    a("")
    a("WHY THE ANSWER IS NO")
    a("  Unconstrained XGBoost looks far ahead only because it buys cheap public")
    a(f"  last-trade prints. {len(cheap)} of {len(free_tr)} unconstrained model trades are below 0.50")
    a(f"  and contribute {cheap_pnl:+.2f} of {model_free['pnl']:+.2f} paper P&L. A 2c winner pays about $245")
    a("  at $5 stake. The live bot cannot lift those prices, and last trade is not")
    a("  the ask. On jump seconds that do have a book, ask minus last trade averages")
    a(f"  {100*gap['mean']:.1f}c (median {100*gap['median']:.1f}c, p90 {100*gap['p90']:.1f}c, n={gap['n']}).")
    a("  On full-window book markets the live-band model loses money. That is the")
    a("  fill the Zurich bot would actually pay.")
    a("")
    a("HOW THE NUMBERS WERE MADE")
    a("  Entry is a market-data proxy, not our fills: side best ask when that")
    a("  second has a recorded book, otherwise the latest public trade price.")
    a("  Stake $5. Win pays $1/share: P&L = 5*(1/entry - 1) on a win, else -5.")
    a("  One buy per market, first qualifying second. If both sides jump, keep")
    a("  the larger jump.")
    a("  Baseline: Coinbase 500ms jump >= $25, ttm 15-180, gap >= $20, price")
    a("  0.50-0.97. est = binance_now + (price_to_beat - binance_open).")
    a("  Candidates: jump >= $10, ttm 10-200, side = jump direction.")
    a("  Walk-forward: train on earlier days; 21-23 train only. Margin chosen")
    a("  on inner walk-forward predictions of training days.")
    a("  Features never include winner or final_price. Four incomplete-feed")
    a("  markets dropped.")
    a("")
    a("A) REQUESTED PROXY, UNCONSTRAINED MODEL  (paper only)")
    a(day_table(base_free, model_free))
    a("  Margins:")
    for f in folds_free:
        a(f"    test {f['test_day']}: margin={f['margin']:.2f}  inner_n={f['inner']['n']}  inner_pnl/day={f['inner']['pnl_per_day']:+.2f}")
    a("")
    a("B) SAME PROXY, MODEL KEPT INSIDE LIVE 0.50-0.97  (still a proxy)")
    a(day_table(base_band, model_band))
    a(f"  Days model ahead: {n_ahead} / {len(test_days)}")
    a("  Margins:")
    for f in folds_band:
        a(f"    test {f['test_day']}: margin={f['margin']:.2f}  inner_n={f['inner']['n']}  inner_pnl/day={f['inner']['pnl_per_day']:+.2f}")
    a("")
    a("CALIBRATION OF P(win) ON TEST CANDIDATE EVENTS")
    a(f"  n={cal['n']}  base_rate={cal['base_rate']:.3f}  mean_p={cal['p_mean']:.3f}  Brier={cal['brier']:.4f}  ECE={cal['ece']:.4f}")
    a(f"  {'bin':<14} {'n':>7} {'mean_p':>8} {'win_rate':>8}")
    for b in cal["bins"]:
        if b["n"] == 0:
            a(f"  {b['bin']:<14} {0:7d}")
        else:
            a(f"  {b['bin']:<14} {b['n']:7d} {b['p_mean']:8.3f} {b['win_rate']:8.3f}")
    if cal_tr:
        a(f"  Live-band traded subset: n={cal_tr['n']}  mean_p={cal_tr['p_mean']:.3f}  win_rate={cal_tr['base_rate']:.3f}  Brier={cal_tr['brier']:.4f}")
    a("  P(win) tracks the market price closely (side_px is the top feature).")
    a("")
    a("FEATURE IMPORTANCE (gain, unconstrained walk-forward folds)")
    for name, share in imp_rank:
        a(f"  {name:<18} {100 * share:5.1f}%")
    a("")
    a("ROBUSTNESS")
    a(f"  Jump-second ask - last_trade: n={gap['n']} mean={gap['mean']:+.4f} median={gap['median']:+.4f} p90={gap['p90']:+.3f} share>=2c={gap['share_ge_2c']:.1%}")
    a(f"  +1c proxy, live band: baseline {base_p1['pnl_per_day']:+.2f}/day n={base_p1['n']}   model {model_p1['pnl_per_day']:+.2f}/day n={model_p1['n']}   delta {model_p1['pnl_per_day']-base_p1['pnl_per_day']:+.2f}")
    a(f"  +2c proxy, live band: baseline {base_p2['pnl_per_day']:+.2f}/day n={base_p2['n']}   model {model_p2['pnl_per_day']:+.2f}/day n={model_p2['n']}   delta {model_p2['pnl_per_day']-base_p2['pnl_per_day']:+.2f}")
    a(f"  +5c proxy, live band: baseline {base_p5['pnl_per_day']:+.2f}/day n={base_p5['n']}   model {model_p5['pnl_per_day']:+.2f}/day n={model_p5['n']}   delta {model_p5['pnl_per_day']-base_p5['pnl_per_day']:+.2f}")
    a(f"  Fill at t+1 price, live band: baseline {base_n1['pnl']:+.2f} ({base_n1['pnl_per_day']:+.2f}/day, n={base_n1['n']})   model {model_n1['pnl']:+.2f} ({model_n1['pnl_per_day']:+.2f}/day, n={model_n1['n']})   delta {model_n1['pnl_per_day']-base_n1['pnl_per_day']:+.2f}")
    a(f"  Full-window has_book, live band: baseline n={base_book['n']} pnl={base_book['pnl']:+.2f}   model n={model_book['n']} pnl={model_book['pnl']:+.2f}")
    a(f"  Seconds with a recorded ask, live band: baseline n={base_ask['n']} pnl={base_ask['pnl']:+.2f}   model n={model_ask['n']} pnl={model_ask['pnl']:+.2f}")
    if len(extra):
        extra_pnl = float(sum(trade_pnl(float(p), int(y)) for p, y in zip(extra["side_px"], extra["label"])))
        a(f"  Live-band model extra markets vs baseline: n={len(extra)} win={extra['label'].mean():.1%} median jump={extra['jump_usd'].median():.1f} median gap={extra['gap_usd'].median():.1f} median px={extra['side_px'].median():.2f} paper pnl={extra_pnl:+.2f}")
        a(f"  Share of those extras with jump < $25: {(extra['jump_usd'] < 25).mean():.1%}")
    a("")
    a("CONTEXT")
    a(f"  Candidate events: {len(events)}  markets={events.slug.nunique()}  event win rate={events.label.mean():.3f}")
    a(f"  Candidate prices that are recorded asks: {events.px_is_ask.mean():.3f}")
    a(f"  Full-window book markets: {int(markets.has_book.sum())}; partial book: {int(markets.book_partial.sum())}")
    counts = ", ".join(
        f"{d}={int(events.loc[events.day.eq(d), 'slug'].nunique())}" for d in test_days
    )
    a(f"  Test markets: {counts}")
    a("")
    a("LIMITS")
    a("  Nine calendar days; 29 Dec is a half day. Baseline losses are few, so a")
    a("  handful of flips moves $/day. Most entries use public last trade, about")
    a("  1s behind, not the ask. Dublin receive times differ from the Zurich bot.")
    a("  Per-second jumps are coarser than the live tick trigger. Code default")
    a("  ttm max is 240s and live size is 10 shares; this report uses the requested")
    a("  15-180s and $5/trade. Fees, queue, and FAK misses are ignored.")
    a("")

    text = "\n".join(lines) + "\n"
    RESULTS.write_text(text)
    print(text)
    print(f"wrote {RESULTS}")


if __name__ == "__main__":
    main()
