#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Upside Arena (arena-s1) — conservative market-making runner prototype (TallyLark, account 2473).

Design notes
------------
* Reads: public POST https://api-dev.upsidemax.xyz/info (no credentials).
* Writes: ONLY through the official Upside Arena launcher (arena.py):
      preview (no --execute)  ->  returned executeCommand  ->  subprocess (argv list, no shell)
  The agent key never leaves the launcher's local vault; this script only passes the
  0600 passphrase FILE path. Nothing here reads or prints key material.
* Strategy: two-sided post-only (ALO) quotes inside the best bid/ask, minimum-size clip,
  inventory-skew shift of both quotes + size reduction on the adding side, hard risk gates
  (max position, daily loss stop, HP floor, equity floor, spread/basis sanity, checkpoint blackout).
* All arithmetic uses Decimal; wire prices/sizes are exact raw integers (tick/step aligned).

Commands
--------
  status                 read-only snapshot of phase / receipt / HP / score / account / book
  dry-run                compute this cycle's quote plan from live data (writes nothing)
  simulate               offline scenario validation of quote + risk logic (no network)
  step [--execute]       one quoting cycle (default: dry-run; --execute = live via launcher)
  loop --minutes M ...   repeat step every --interval seconds (default dry-run)
  smoke                  tiny live smoke: ALO pair -> cancel, then a min-size IOC roundtrip
  cancel-all             cancel all resting orders on the strategy contract (live)
  flatten                reduce-only IOC to flatten the position (live)
  arm / disarm           set/clear a manual stop flag in state.json
"""

from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import shlex
import subprocess
import sys
import time
import urllib.error
import urllib.request
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR, getcontext

getcontext().prec = 40

KST = _dt.timezone(_dt.timedelta(hours=9))
HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_CONFIG = os.path.join(HERE, "config.json")
D1E6 = Decimal(1000000)


# ----------------------------------------------------------------------------- io helpers
def now_ms() -> int:
    return int(time.time() * 1000)


def kst_date(ms: int | None = None) -> str:
    ms = now_ms() if ms is None else ms
    return _dt.datetime.fromtimestamp(ms / 1000.0, KST).strftime("%Y-%m-%d")


def kst_hhmm(ms: int | None = None) -> str:
    ms = now_ms() if ms is None else ms
    return _dt.datetime.fromtimestamp(ms / 1000.0, KST).strftime("%H:%M")


def kst_iso(ms: int | None = None) -> str:
    ms = now_ms() if ms is None else ms
    return _dt.datetime.fromtimestamp(ms / 1000.0, KST).strftime("%Y-%m-%d %H:%M:%S KST")


def load_config(path: str = DEFAULT_CONFIG) -> dict:
    with open(path, "r", encoding="utf-8") as f:
        cfg = json.load(f)
    # launcher / passphraseFile / stateDir may be given relative to this script's
    # directory (repository root) so the runner works from any working directory.
    for key in ("launcher", "passphraseFile", "stateDir"):
        value = cfg.get(key)
        if isinstance(value, str) and value and not os.path.isabs(value):
            cfg[key] = os.path.join(HERE, value)
    return cfg


def _post_info(cfg: dict, payload: dict, timeout: int = 20) -> dict:
    body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        cfg["apiBase"],
        data=body,
        headers={"Content-Type": "application/json", "User-Agent": "UpsideArenaMM/0.1"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raw = e.read()[:400].decode("utf-8", "replace")
        return {"__error__": f"HTTP {e.code}", "raw": raw}


def info(cfg: dict, **payload) -> dict:
    return _post_info(cfg, payload)


# ----------------------------------------------------------------------------- state
def state_path(cfg: dict) -> str:
    return os.path.join(cfg["stateDir"], "state.json")


def ledger_path(cfg: dict) -> str:
    return os.path.join(cfg["stateDir"], "ledger.jsonl")


def default_state() -> dict:
    return {
        "date_kst": None,
        "orders_sent_today": 0,
        "orders_sent_total": 0,
        "daily_baseline_equity": None,
        "stop": None,
        "open_cloids": [],
        "last_cycle": None,
        "consecutive_errors": 0,
        "created_at": now_ms(),
    }


def load_state(cfg: dict) -> dict:
    p = state_path(cfg)
    os.makedirs(cfg["stateDir"], exist_ok=True)
    if not os.path.exists(p):
        return default_state()
    try:
        with open(p, "r", encoding="utf-8") as f:
            s = json.load(f)
        base = default_state()
        base.update(s)
        return base
    except Exception:
        return default_state()


def save_state(cfg: dict, state: dict) -> None:
    os.makedirs(cfg["stateDir"], exist_ok=True)
    tmp = state_path(cfg) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2, sort_keys=True)
    os.replace(tmp, state_path(cfg))


def append_ledger(cfg: dict, record: dict) -> None:
    os.makedirs(cfg["stateDir"], exist_ok=True)
    with open(ledger_path(cfg), "a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")


def save_json(path: str, obj: dict) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2, sort_keys=True)


# ----------------------------------------------------------------------------- formatting
def scale_pow(scale: int) -> Decimal:
    return Decimal(10) ** int(scale)


def disp(raw, scale: int) -> str:
    """Raw integer string/number -> exact display string."""
    v = Decimal(int(raw)) / scale_pow(scale)
    s = format(v, "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return s or "0"


def to_raw_exact(text, scale: int) -> int:
    v = Decimal(str(text)) * scale_pow(scale)
    if v != v.to_integral_value():
        raise ValueError(f"not aligned to 10^-{scale}: {text}")
    return int(v)


# ----------------------------------------------------------------------------- snapshot
def find_contract(configs: dict, wanted: str) -> dict:
    live = [
        c for c in (configs.get("contracts") or [])
        if c.get("status") == "Active" and int(c.get("listingTime", 0) or 0) <= now_ms()
    ]
    for c in live:
        if str(c.get("contractId")) == str(wanted) or c.get("name") == wanted:
            return c
    for c in live:
        if str(c.get("name", "")).split("-")[0].lower() == str(wanted).lower():
            return c
    raise KeyError(f"contract not found/active: {wanted}")


def read_snapshot(cfg: dict, contract_name: str | None = None, light: bool = False) -> dict:
    st = cfg["strategy"]
    contract_name = contract_name or st["contract"]
    owner = cfg["owner"]
    out: dict = {"ts": now_ms()}

    out["phase"] = info(cfg, type="arenaPhase", campaignId=cfg["campaign"])
    data_phase = out["phase"].get("dataPhase") or "formal"
    out["receipt"] = info(cfg, type="arenaRegistration", campaignId=cfg["campaign"],
                          phase=data_phase, user=owner)
    out["status"] = info(cfg, type="arenaStatus", campaignId=cfg["campaign"],
                         phase=data_phase, user=owner)
    out["account"] = info(cfg, type="userAccount", accountId=cfg["accountId"],
                          marketDeployerId=cfg["marketDeployerId"])
    out["orders"] = info(cfg, type="userOrders", accountId=cfg["accountId"],
                         marketDeployerId=cfg["marketDeployerId"])
    out["configs"] = info(cfg, type="configs")
    contract = find_contract(out["configs"], contract_name)
    out["contract"] = contract
    out["book"] = info(cfg, type="l2Book", asset=str(contract["contractId"]))
    if light:
        out["score"] = {"stats": {}}
        out["fills"] = {"fills": []}
        out["ticker"] = {}
        out["rate_limit"] = None
    else:
        out["score"] = info(cfg, type="arenaScore", campaignId=cfg["campaign"],
                            phase=data_phase, user=owner)
        out["fills"] = info(cfg, type="userFills", accountId=cfg["accountId"], limit=50)
        out["ticker"] = info(cfg, type="ticker")
        out["rate_limit"] = info(cfg, type="rateLimitStatus", user=owner)
    return out


def snapshot_summary(snap: dict) -> dict:
    """Compact, secret-free view of the snapshot."""
    c = snap["contract"]
    ps, qs = int(c["priceScale"]), int(c["qtyScale"])
    acc = snap["account"]
    book = snap["book"]
    lv = book.get("levels") or [[], []]
    bb = int(lv[0][0]["px"]) if lv[0] else None
    ba = int(lv[1][0]["px"]) if lv[1] else None
    mid = (bb + ba) // 2 if bb and ba else None

    pos_raw = 0
    pos_info = []
    for p in acc.get("positions") or []:
        if int(p.get("contractId", -1)) == int(c["contractId"]):
            sz = int(p.get("size", "0"))
            pos_raw += sz if p.get("isLongPosition") else -sz
            pos_info.append({k: p.get(k) for k in
                             ("contractId", "size", "isLongPosition", "openValue",
                              "unrealizedPnl", "leverage", "liqPx")})

    equity = Decimal(int(acc.get("crossEquity", "0"))) / D1E6
    hp_data = (snap["status"].get("hp") or {})
    reg = snap["receipt"].get("registration") or {}
    sc = snap["score"].get("stats") or {}
    orders = [o for o in (snap["orders"].get("orders") or [])
              if int(o.get("contractId", -1)) == int(c["contractId"])]
    spread_raw = (ba - bb) if (bb and ba) else None
    spread_bps = (Decimal(spread_raw) / Decimal(mid) * Decimal(10000)) if (spread_raw is not None and mid) else None
    return {
        "ts": snap["ts"], "kst": kst_iso(snap["ts"]),
        "stage": snap["phase"].get("stage"), "dataPhase": snap["phase"].get("dataPhase"),
        "formalDay": snap["phase"].get("formalDay"),
        "stageVersion": snap["phase"].get("stageVersion"),
        "settlementPoints": snap["phase"].get("settlementPoints"),
        "registration": {k: reg.get(k) for k in ("state", "fundingState", "hpInitState", "name", "registrationId")},
        "participationState": snap["status"].get("participationState"),
        "hp": {"quota": hp_data.get("quota"), "level": hp_data.get("level"), "state": hp_data.get("state")},
        "downs": snap["status"].get("downs"), "revives": snap["status"].get("revives"),
        "equity": str(equity),
        "marginAvailable": str(Decimal(int(acc.get("marginAvailable", "0"))) / D1E6),
        "positions": pos_info,
        "positionRaw": pos_raw,
        "openOrders": len(orders),
        "orderCloids": [o.get("clientOrderId") for o in orders],
        "contract": c.get("name"), "contractId": c.get("contractId"),
        "priceScale": ps, "qtyScale": qs,
        "tickSize": c.get("tickSize"), "stepSize": c.get("stepSize"),
        "notionalScaleMultiplier": c.get("notionalScaleMultiplier"),
        "minNotionalValue": snap["configs"].get("minNotionalValue"),
        "bestBid": bb, "bestAsk": ba, "bestBidDisp": disp(bb, ps) if bb else None,
        "bestAskDisp": disp(ba, ps) if ba else None,
        "midRaw": mid, "midDisp": disp(mid, ps) if mid else None,
        "spreadRaw": spread_raw,
        "spreadBps": str(spread_bps.quantize(Decimal("0.01"))) if spread_bps is not None else None,
        "markPx": book.get("markPx"), "oraclePx": book.get("oraclePx"),
        "markDisp": disp(book.get("markPx"), ps) if book.get("markPx") else None,
        "oracleDisp": disp(book.get("oraclePx"), ps) if book.get("oraclePx") else None,
        "bookTimeMs": book.get("time"),
        "bookAgeMs": (snap["ts"] - int(book.get("time") or 0)) if book.get("time") else None,
        "scoreStats": {k: sc.get(k) for k in ("equity", "periodStartEquity", "pnl", "totalNotional",
                                              "makerNotional", "makerRatio", "hpConsumed", "activeDays")},
        "scoreSurvival": snap["score"].get("survival"),
        "rateLimit": snap.get("rate_limit"),
    }


# ----------------------------------------------------------------------------- strategy core
def _min_raw_size(price_raw: int, contract: dict, min_notional: int, step: int) -> int:
    mult = int(contract["notionalScaleMultiplier"])
    # int(p)*int(s)*mult >= minNotionalValue  (docs: exchange/order -> minimum notional)
    need = (min_notional + price_raw * mult - 1) // (price_raw * mult)
    if need % step:
        need += step - (need % step)
    return max(need, step)


def _size_for_notional(notional_usdc: Decimal, price_raw: int, contract: dict,
                       min_notional: int) -> int:
    mult = int(contract["notionalScaleMultiplier"])
    step = int(contract["stepSize"])
    raw = int((notional_usdc * D1E6 / (Decimal(price_raw) * Decimal(mult))).to_integral_value(rounding=ROUND_CEILING))
    if raw % step:
        raw += step - (raw % step)
    raw = max(raw, _min_raw_size(price_raw, contract, min_notional, step))
    max_order = contract.get("maxOrderSize")
    if max_order is not None:
        raw = min(raw, int(max_order))
    return raw


def evaluate(snap: dict, cfg: dict, state: dict, now: int | None = None,
             ignore_order_target: bool = False) -> dict:
    """Pure function: snapshot + config + state -> quote plan + gate reasons."""
    st = cfg["strategy"]
    now = now if now is not None else snap["ts"]
    c = snap["contract"]
    cid = int(c["contractId"])
    ps, qs = int(c["priceScale"]), int(c["qtyScale"])
    tick, step = int(c["tickSize"]), int(c["stepSize"])
    mult = int(c["notionalScaleMultiplier"])
    min_notional = int(snap["configs"].get("minNotionalValue") or 0)
    book = snap["book"]
    acc = snap["account"]
    lv = book.get("levels") or [[], []]

    gates: list[str] = []
    notes: list[str] = []

    # ---- phase / registration / HP gates
    phase = snap["phase"]
    if phase.get("stage") != "formal" or phase.get("dataPhase") != "formal":
        gates.append("phase_not_formal")
    if phase.get("rulesReady") is not True:
        gates.append("rules_not_ready")
    reg = (snap["receipt"] or {}).get("registration") or {}
    if reg.get("state") != "registered":
        gates.append("registration_not_registered")
    if reg.get("fundingState") != "confirmed":
        gates.append("funding_not_confirmed")
    if reg.get("hpInitState") != "applied":
        gates.append("hp_init_not_applied")
    status = snap["status"] or {}
    if status.get("participationState") != "active":
        gates.append("participation_not_active")
    hp = status.get("hp") or {}
    hp_level = hp.get("level")
    if hp_level != "normal":
        gates.append(f"hp_level_{hp_level}")
    try:
        hp_quota = Decimal(str(hp.get("quota") or "0"))
    except Exception:
        hp_quota = Decimal(0)
    if hp_quota <= Decimal(str(st["minHp"])):
        gates.append("hp_low")

    # ---- account / equity / daily loss
    equity = Decimal(int(acc.get("crossEquity", "0") or 0)) / D1E6
    day = kst_date(now)
    base_eq = state.get("daily_baseline_equity")
    if state.get("date_kst") != day or base_eq is None:
        # new KST day (or first run): baseline is today's starting equity
        base_eq = float(equity)
    daily_pnl = equity - Decimal(str(base_eq))
    if equity < Decimal(str(st["equityStopUsdc"])):
        gates.append("equity_stop")
    elif equity < Decimal(str(st["minEquityUsdc"])):
        gates.append("equity_low")
    if daily_pnl <= -Decimal(str(st["dailyLossStopUsdc"])):
        gates.append("daily_loss_stop")
    if state.get("stop"):
        gates.append("manual_stop")

    # ---- order pacing
    orders_today = int(state.get("orders_sent_today") or 0)
    if (not ignore_order_target) and orders_today >= int(st["dailyOrderTarget"]):
        gates.append("daily_target_reached")

    # ---- checkpoint blackout
    pts = phase.get("settlementPoints") or []
    blackout_ms = int(st["checkpointBlackoutMin"]) * 60000
    next_point = None
    for p in pts:
        at = int(p.get("at") or 0)
        if at > now:
            next_point = p
            break
    if next_point is not None and (int(next_point["at"]) - now) <= blackout_ms:
        gates.append("checkpoint_blackout")

    # ---- book sanity
    book_time = book.get("time")
    if not lv or not lv[0] or not lv[1]:
        gates.append("empty_book")
        return {"ts": now, "kst": kst_iso(now), "date_kst": day, "contract": c.get("name"),
                "contractId": cid, "gates": gates, "quotes": [], "flatten": None,
                "notes": notes, "snapshot": snapshot_summary(snap), "daily_baseline_equity": base_eq,
                "daily_pnl": str(daily_pnl)}
    if book_time and (now - int(book_time)) > int(st["maxBookAgeMs"]):
        gates.append("book_stale")

    bb = int(lv[0][0]["px"])
    ba = int(lv[1][0]["px"])
    if ba <= bb:
        gates.append("crossed_book")
    mid = (bb + ba) // 2
    spread_raw = ba - bb
    spread_bps = Decimal(spread_raw) / Decimal(mid) * Decimal(10000)
    if spread_bps < Decimal(str(st["minSpreadBps"])):
        gates.append("spread_too_tight")
    if spread_bps > Decimal(str(st["maxSpreadBps"])):
        gates.append("spread_too_wide")

    mark = int(book.get("markPx") or 0)
    oracle = int(book.get("oraclePx") or 0)
    basis_mark_bps = (Decimal(abs(mark - mid)) / Decimal(mid) * Decimal(10000)) if mark else None
    basis_oracle_bps = (Decimal(abs(oracle - mid)) / Decimal(mid) * Decimal(10000)) if oracle else None
    if basis_mark_bps is not None and basis_mark_bps > Decimal(str(st["maxBasisBps"])):
        gates.append("mark_basis_wide")
    if basis_oracle_bps is not None and basis_oracle_bps > Decimal(str(st["maxBasisBps"])):
        gates.append("oracle_divergence")

    # ---- position
    pos_raw = 0
    for p in acc.get("positions") or []:
        if int(p.get("contractId", -1)) == cid:
            sz = int(p.get("size", "0"))
            pos_raw += sz if p.get("isLongPosition") else -sz
    pos_qty = Decimal(pos_raw) / scale_pow(qs)
    pos_notional = pos_qty * Decimal(mid) / scale_pow(ps)

    max_pos = Decimal(str(st["maxPositionNotionalUsdc"]))
    soft_pos = Decimal(str(st["softPositionNotionalUsdc"]))
    skew_ratio = max(Decimal(-1), min(Decimal(1), pos_notional / max_pos))
    skew_bps = Decimal(str(st["maxSkewBps"])) * skew_ratio
    shift_ticks = int((skew_bps * Decimal(mid) / Decimal(10000) / Decimal(tick)).to_integral_value(rounding=ROUND_FLOOR))
    if skew_bps < 0:
        shift_ticks = -int((abs(skew_bps) * Decimal(mid) / Decimal(10000) / Decimal(tick)).to_integral_value(rounding=ROUND_FLOOR))

    # ---- base quotes: improve best by one tick when the spread allows, else join
    if spread_raw >= 2 * tick:
        bid0, ask0 = bb + tick, ba - tick
    else:
        bid0, ask0 = bb, ba

    # skew: long -> both quotes lower; short -> both higher
    bid1 = bid0 - shift_ticks * tick
    ask1 = ask0 - shift_ticks * tick
    # post-only clamps: never cross the book
    bid1 = min(bid1, ba - tick)
    ask1 = max(ask1, bb + tick)
    if bid1 < tick:
        bid1 = tick
    if ask1 <= bid1:
        ask1 = bid1 + tick

    # clip sizing
    clip_usdc = Decimal(str(st["clipNotionalUsdc"]))
    cap_clip = Decimal(str(st["maxClipNotionalUsdc"]))

    def _quote(side: str, price_raw: int) -> dict | None:
        # inventory-aware side factor
        if side == "buy":
            add_ratio = max(Decimal(0), pos_notional) / soft_pos if soft_pos > 0 else Decimal(0)
        else:
            add_ratio = max(Decimal(0), -pos_notional) / soft_pos if soft_pos > 0 else Decimal(0)
        factor = max(Decimal(0), Decimal(1) - add_ratio)
        if factor <= 0:
            return None
        want = clip_usdc * factor
        if add_ratio > 0 and factor < 1:
            want = max(want, clip_usdc / Decimal(2))  # keep a small token size while reducing
        want = min(want, cap_clip)
        # remaining room to the hard position cap on the adding side
        if side == "buy" and pos_notional > 0:
            room = max_pos - pos_notional
        elif side == "sell" and pos_notional < 0:
            room = max_pos + pos_notional  # pos_notional negative
        else:
            room = max_pos
        quote_notional = want
        if room < min_notional_usdc(min_notional, mult, price_raw):
            return None
        if quote_notional > room:
            quote_notional = room
        size_raw = _size_for_notional(quote_notional, price_raw, c, min_notional)
        ntl = Decimal(size_raw) * Decimal(price_raw) * Decimal(mult) / D1E6
        if ntl > room + Decimal("0.000001"):
            return None
        return {
            "side": side,
            "price_raw": int(price_raw),
            "size_raw": int(size_raw),
            "price": disp(price_raw, ps),
            "size": disp(size_raw, qs),
            "notional_usdc": str(ntl.quantize(Decimal("0.0001"))),
            "size_factor": str(factor.quantize(Decimal("0.0001"))),
            "post_only": True,
        }

    quotes = []
    if not gates:
        qb = _quote("buy", bid1)
        qa = _quote("sell", ask1)
        if qb:
            quotes.append(qb)
        if qa:
            quotes.append(qa)

    # ---- flatten (reduce-only IOC) condition
    flatten = None
    if abs(pos_notional) >= Decimal(str(st["flattenThresholdUsdc"])) and abs(pos_raw) > 0:
        slip = Decimal(str(st["flattenMaxSlippageBps"])) / Decimal(10000)
        if pos_raw > 0:
            bound = int((Decimal(bb) * (Decimal(1) - slip)).to_integral_value(rounding=ROUND_FLOOR))
            bound = max(bound, tick)
            flatten = {"side": "sell", "size_raw": abs(int(pos_raw)), "size": disp(abs(pos_raw), qs),
                       "bound_raw": bound, "bound": disp(bound, ps), "reduce_only": True, "tif": "Ioc"}
        else:
            bound = int((Decimal(ba) * (Decimal(1) + slip)).to_integral_value(rounding=ROUND_CEILING))
            flatten = {"side": "buy", "size_raw": abs(int(pos_raw)), "size": disp(abs(pos_raw), qs),
                       "bound_raw": bound, "bound": disp(bound, ps), "reduce_only": True, "tif": "Ioc"}

    # ---- projected risk after both quotes fill
    add_buy = Decimal(next((q["notional_usdc"] for q in quotes if q["side"] == "buy"), "0"))
    add_sell = Decimal(next((q["notional_usdc"] for q in quotes if q["side"] == "sell"), "0"))
    proj_long = pos_notional + add_buy
    proj_short = pos_notional - add_sell

    plan = {
        "ts": now,
        "kst": kst_iso(now),
        "date_kst": day,
        "contract": c.get("name"),
        "contractId": cid,
        "gates": gates,
        "notes": notes,
        "quotes": quotes,
        "flatten": flatten,
        "book": {"bestBid": disp(bb, ps), "bestAsk": disp(ba, ps), "mid": disp(mid, ps),
                 "spreadRaw": spread_raw, "spreadBps": str(spread_bps.quantize(Decimal("0.01"))),
                 "mark": disp(mark, ps) if mark else None, "oracle": disp(oracle, ps) if oracle else None},
        "skew": {"pos_notional_usdc": str(pos_notional.quantize(Decimal("0.01"))),
                 "skew_ratio": str(skew_ratio.quantize(Decimal("0.0001"))),
                 "skew_bps": str(skew_bps.quantize(Decimal("0.01"))),
                 "shift_ticks": shift_ticks},
        "risk": {
            "max_position_notional_usdc": str(max_pos),
            "projected_long_usdc": str(proj_long.quantize(Decimal("0.01"))),
            "projected_short_usdc": str(proj_short.quantize(Decimal("0.01"))),
            "max_clip_notional_usdc": str(cap_clip),
            "daily_pnl_usdc": str(daily_pnl.quantize(Decimal("0.01"))),
            "daily_orders_sent": orders_today,
            "daily_order_target": int(st["dailyOrderTarget"]),
            "hp_quota": str(hp_quota),
            "equity_usdc": str(equity.quantize(Decimal("0.01"))),
            "nextSettlementPoint": next_point,
        },
        "daily_baseline_equity": base_eq,
        "daily_pnl": str(daily_pnl.quantize(Decimal("0.01"))),
        "snapshot": snapshot_summary(snap),
    }
    return plan


def min_notional_usdc(min_notional: int, mult: int, price_raw: int) -> Decimal:
    return Decimal(min_notional) / D1E6


# ----------------------------------------------------------------------------- launcher bridge
def run_launcher(cfg: dict, args: list[str], timeout: int = 90) -> tuple[int, dict, str]:
    cmd = [sys.executable, cfg["launcher"], *args]
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    out = p.stdout.strip()
    try:
        data = json.loads(out) if out else {}
    except Exception:
        data = {"__raw__": out[:1000]}
    return p.returncode, data, p.stderr.strip()[:500]


def preview_then_execute(cfg: dict, args: list[str], execute: bool, timeout: int = 90) -> dict:
    """Official launcher two-step: preview (no --execute) then the returned executeCommand."""
    rc, prev, err = run_launcher(cfg, args, timeout=timeout)
    result = {"preview_rc": rc, "preview": prev, "stderr": err}
    if rc != 0 or not isinstance(prev, dict) or not prev.get("data"):
        result["ok"] = False
        result["error"] = "preview_failed"
        return result
    d = prev.get("data") or {}
    exe = d.get("executeCommand")
    result["action"] = d.get("action")
    result["prompt"] = d.get("prompt")
    if not execute:
        result["ok"] = True
        result["executed"] = False
        return result
    if not exe:
        result["ok"] = False
        result["error"] = "no_execute_command"
        return result
    q = subprocess.run(shlex.split(exe), capture_output=True, text=True, timeout=timeout)
    try:
        res = json.loads(q.stdout.strip()) if q.stdout.strip() else {}
    except Exception:
        res = {"__raw__": q.stdout[:1000]}
    result.update({"executed": True, "exec_rc": q.returncode, "exec": res,
                   "exec_stderr": q.stderr.strip()[:500],
                   "ok": q.returncode == 0 and bool(res.get("data"))})
    return result


def extract_statuses(exec_result: dict) -> dict:
    """Normalize the launcher execute output: state, accepted legs, rejected legs."""
    d = (exec_result.get("exec") or {}).get("data") or {}
    state = d.get("state")
    statuses = d.get("statuses") or ([d.get("status")] if d.get("status") is not None else [])
    accepted, rejected, fills = 0, [], []
    for i, item in enumerate(statuses):
        if isinstance(item, dict) and ("resting" in item or "filled" in item):
            accepted += 1
            if "filled" in item:
                fills.append({"index": i, "filled": item["filled"]})
        elif isinstance(item, dict) and (item.get("error") or item.get("errorCode") not in (None, 0, "0")):
            rejected.append({"index": i, "error": item.get("error"), "errorCode": item.get("errorCode")})
        elif item == "success":
            accepted += 1
    return {"state": state, "accepted": accepted, "rejected": rejected, "fills": fills,
            "statuses": statuses, "readback": d.get("readback"), "requestId": d.get("requestId"),
            "http": d.get("http")}


# ----------------------------------------------------------------------------- live actions
def get_pos_raw(snap: dict) -> int:
    cid = int(snap["contract"]["contractId"])
    pos_raw = 0
    for p in snap["account"].get("positions") or []:
        if int(p.get("contractId", -1)) == cid:
            sz = int(p.get("size", "0"))
            pos_raw += sz if p.get("isLongPosition") else -sz
    return pos_raw


def get_contract_orders(snap: dict) -> list[dict]:
    cid = int(snap["contract"]["contractId"])
    return [o for o in (snap["orders"].get("orders") or [])
            if int(o.get("contractId", -1)) == cid]


def cancel_open_orders(cfg: dict, snap: dict, execute: bool = True) -> dict:
    """Cancel all resting orders on the strategy contract via launcher action cancelByCloid (fallback cancelAll)."""
    orders = get_contract_orders(snap)
    cid = int(snap["contract"]["contractId"])
    if not orders:
        return {"ok": True, "cancelled": 0, "note": "no_open_orders"}
    cancels = []
    for o in orders:
        cloid = o.get("clientOrderId")
        if cloid is not None and str(cloid).strip() != "":
            cancels.append({"a": cid, "cloid": str(cloid)})
    if cancels:
        action = {"type": "cancelByCloid", "cancels": cancels}
    else:
        action = {"type": "cancelAll", "a": cid}
    args = ["action", "--name", cfg["profile"], "--passphrase-file", cfg["passphraseFile"],
            "--json", json.dumps(action, separators=(",", ":"))]
    res = preview_then_execute(cfg, args, execute=execute)
    return {"ok": res.get("ok"), "n": len(orders), "action": action,
            "state": (res.get("exec") or {}).get("data", {}).get("state") if res.get("exec") else None,
            "statuses": (res.get("exec") or {}).get("data", {}).get("statuses") if res.get("exec") else None,
            "error": res.get("error")}


def place_quotes(cfg: dict, quotes: list[dict], execute: bool = True) -> dict:
    """Place 1-2 post-only ALO legs as ONE signed batch via launcher action."""
    cid = None
    legs = []
    for q in quotes:
        cid = cid if cid is not None else None
        legs.append({
            "a": None,  # filled by caller via contractId below
            "b": q["side"] == "buy",
            "p": str(q["price_raw"]),
            "s": str(q["size_raw"]),
            "r": False,
            "t": {"limit": {"tif": "Alo"}},
        })
    raise RuntimeError("use place_quotes_for_contract")


def place_quotes_for_contract(cfg: dict, contract_id: int, quotes: list[dict], execute: bool = True) -> dict:
    legs = [{
        "a": int(contract_id),
        "b": q["side"] == "buy",
        "p": str(q["price_raw"]),
        "s": str(q["size_raw"]),
        "r": False,
        "t": {"limit": {"tif": "Alo"}},
    } for q in quotes]
    action = {"type": "order", "orders": legs, "grouping": "na"}
    args = ["action", "--name", cfg["profile"], "--passphrase-file", cfg["passphraseFile"],
            "--json", json.dumps(action, separators=(",", ":"))]
    res = preview_then_execute(cfg, args, execute=execute)
    assigned = []
    if isinstance(res.get("action"), dict):
        for leg in res["action"].get("orders") or []:
            assigned.append(leg.get("c"))
    res["cloids"] = assigned
    res["parsed"] = extract_statuses(res) if res.get("executed") else None
    return res


def flatten_position(cfg: dict, snap: dict, execute: bool = True) -> dict:
    pos_raw = get_pos_raw(snap)
    if pos_raw == 0:
        return {"ok": True, "note": "flat"}
    c = snap["contract"]
    ps, qs = int(c["priceScale"]), int(c["qtyScale"])
    lv = snap["book"].get("levels") or [[], []]
    st = cfg["strategy"]
    slip = Decimal(str(st["flattenMaxSlippageBps"])) / Decimal(10000)
    if pos_raw > 0:
        side, bound = "sell", int(Decimal(int(lv[0][0]["px"])) * (Decimal(1) - slip))
    else:
        side, bound = "buy", int(Decimal(int(lv[1][0]["px"])) * (Decimal(1) + slip))
    size_disp = disp(abs(pos_raw), qs)
    args = ["order", "--name", cfg["profile"], "--passphrase-file", cfg["passphraseFile"],
            "--contract", str(c["name"]), "--side", side, "--size", size_disp,
            "--market", "--price", disp(bound, ps), "--reduce-only"]
    res = preview_then_execute(cfg, args, execute=execute)
    if res.get("executed"):
        res["parsed"] = extract_statuses(res)
    return res


def cancel_all_live(cfg: dict) -> dict:
    snap = read_snapshot(cfg)
    res = cancel_open_orders(cfg, snap, execute=True)
    time.sleep(1.0)
    snap2 = read_snapshot(cfg)
    res["orders_after"] = len(get_contract_orders(snap2))
    return res


def flatten_live(cfg: dict) -> dict:
    snap = read_snapshot(cfg)
    res = flatten_position(cfg, snap, execute=True)
    time.sleep(1.0)
    snap2 = read_snapshot(cfg)
    res["position_raw_after"] = get_pos_raw(snap2)
    return res


# ----------------------------------------------------------------------------- daily state update
def update_daily_state(cfg: dict, state: dict, snap: dict) -> dict:
    day = kst_date(snap["ts"])
    equity = Decimal(int(snap["account"].get("crossEquity", "0") or 0)) / D1E6
    if state.get("date_kst") != day:
        state["date_kst"] = day
        state["orders_sent_today"] = 0
        state["daily_baseline_equity"] = float(equity)
        # a stop set on an earlier day expires at the new KST day
        if state.get("stop") and str(state["stop"]).startswith("daily_"):
            state["stop"] = None
    if state.get("daily_baseline_equity") is None:
        state["daily_baseline_equity"] = float(equity)
    return state


# ----------------------------------------------------------------------------- commands
def cmd_status(cfg: dict, args) -> int:
    snap = read_snapshot(cfg)
    state = load_state(cfg)
    s = snapshot_summary(snap)
    s["runner_state"] = {k: state.get(k) for k in
                         ("date_kst", "orders_sent_today", "orders_sent_total",
                          "daily_baseline_equity", "stop", "open_cloids", "consecutive_errors")}
    print(json.dumps(s, ensure_ascii=False, indent=2))
    return 0


def cmd_dry_run(cfg: dict, args) -> int:
    snap = read_snapshot(cfg)
    state = update_daily_state(cfg, load_state(cfg), snap)
    plan = evaluate(snap, cfg, state)
    plan["dry_run"] = True
    out_path = os.path.join(cfg["stateDir"], f"dryrun-{time.strftime('%Y%m%d-%H%M%S')}.json")
    save_json(out_path, plan)
    brief = {k: plan[k] for k in ("kst", "contract", "gates", "quotes", "flatten", "book", "skew",
                                  "risk", "daily_pnl", "daily_baseline_equity")}
    brief["saved"] = out_path
    print(json.dumps(brief, ensure_ascii=False, indent=2))
    return 0


def _apply_cycle_result(state: dict, cfg: dict, plan: dict, snap: dict, result: dict,
                        dry_run: bool, day: str) -> None:
    acc = result.get("accepted", 0)
    if not dry_run:
        state["orders_sent_today"] = int(state.get("orders_sent_today") or 0) + int(acc)
        state["orders_sent_total"] = int(state.get("orders_sent_total") or 0) + int(acc)
    state["last_cycle"] = {
        "ts": plan["ts"], "kst": plan["kst"], "dry_run": dry_run,
        "gates": plan["gates"], "quotes": len(plan["quotes"]),
        "accepted": acc if not dry_run else None,
        "state": result.get("state") if not dry_run else "dry-run",
        "cloids": result.get("cloids") or [],
    }
    state["open_cloids"] = result.get("cloids") or []


def cmd_step(cfg: dict, args) -> int:
    dry_run = not args.execute
    snap = read_snapshot(cfg)
    state = update_daily_state(cfg, load_state(cfg), snap)
    plan = evaluate(snap, cfg, state, ignore_order_target=args.force_quote)
    day = kst_date(snap["ts"])

    if dry_run:
        brief = {k: plan[k] for k in ("kst", "contract", "gates", "quotes", "flatten", "book", "skew",
                                      "risk", "daily_pnl")}
        brief["dry_run"] = True
        print(json.dumps(brief, ensure_ascii=False, indent=2))
        return 0

    # ---- live cycle
    out = {"kst": kst_iso(), "dry_run": False, "gates": plan["gates"],
           "quotes": plan["quotes"], "flatten": plan["flatten"],
           "steps": []}

    # 1) flatten first if needed (risk reduction)
    if plan["flatten"]:
        fr = flatten_position(cfg, snap, execute=True)
        out["steps"].append({"flatten": {"ok": fr.get("ok"), "parsed": fr.get("parsed")}})
        time.sleep(0.8)
        snap = read_snapshot(cfg)
        state = update_daily_state(cfg, state, snap)
        plan = evaluate(snap, cfg, state, ignore_order_target=args.force_quote)

    # 2) cancel existing resting quotes on this contract (re-quote)
    if get_contract_orders(snap):
        cr = cancel_open_orders(cfg, snap, execute=True)
        out["steps"].append({"cancel": cr})
        time.sleep(0.8)
        snap = read_snapshot(cfg)
        state = update_daily_state(cfg, state, snap)

    # 3) place new quotes (unless gated)
    placed = {"accepted": 0, "state": "gated", "cloids": [], "rejected": []}
    if plan["quotes"] and not plan["gates"]:
        cid = int(snap["contract"]["contractId"])
        pr = place_quotes_for_contract(cfg, cid, plan["quotes"], execute=True)
        parsed = pr.get("parsed") or {}
        placed = {"accepted": parsed.get("accepted", 0), "state": parsed.get("state"),
                  "rejected": parsed.get("rejected") or [], "statuses": parsed.get("statuses"),
                  "cloids": pr.get("cloids") or [], "ok": pr.get("ok"), "error": pr.get("error")}
        out["steps"].append({"place": placed})
        time.sleep(0.8)
        snap_after = read_snapshot(cfg)
        placed["readback_orders"] = len(get_contract_orders(snap_after))
        placed["readback_cloids"] = [o.get("clientOrderId") for o in get_contract_orders(snap_after)]
        if not placed["cloids"]:
            placed["cloids"] = placed["readback_cloids"]
    else:
        out["steps"].append({"place": {"skipped": True, "reason": plan["gates"] or "no_quotes"}})

    state = update_daily_state(cfg, state, snap_after if plan["quotes"] and not plan["gates"] else snap)
    _apply_cycle_result(state, cfg, plan, snap, placed, dry_run=False, day=day)
    out["accepted"] = placed.get("accepted", 0)
    out["state"] = placed.get("state")
    out["cloids"] = placed.get("cloids") or []
    out["hp_quota_after"] = ((snap_after if plan["quotes"] and not plan["gates"] else snap)["status"].get("hp") or {}).get("quota")
    save_state(cfg, state)
    append_ledger(cfg, {"kind": "cycle", **out})
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


def cmd_loop(cfg: dict, args) -> int:
    dry_run = not args.execute
    deadline = time.time() + float(args.minutes) * 60.0
    interval = float(args.interval or cfg["strategy"]["orderIntervalSec"])
    state = load_state(cfg)
    errors = 0
    cycles = 0
    summaries = []
    while time.time() < deadline:
        t0 = time.time()
        snap = read_snapshot(cfg, light=True)
        state = update_daily_state(cfg, state, snap)
        plan = evaluate(snap, cfg, state, ignore_order_target=args.force_quote)
        rec = {"kst": kst_iso(), "dry_run": dry_run, "gates": plan["gates"],
               "quotes": [{"side": q["side"], "price": q["price"], "size": q["size"]} for q in plan["quotes"]],
               "hp": plan["risk"]["hp_quota"], "equity": plan["risk"]["equity_usdc"],
               "orders_today": plan["risk"]["daily_orders_sent"]}
        if dry_run:
            summaries.append(rec)
            print(json.dumps(rec, ensure_ascii=False), flush=True)
        else:
            # live cycle (same steps as cmd_step)
            placed = {"accepted": 0, "state": "gated", "cloids": [], "rejected": []}
            try:
                if plan["flatten"]:
                    fr = flatten_position(cfg, snap, execute=True)
                    rec["flatten"] = bool(fr.get("ok"))
                    time.sleep(0.8)
                    snap = read_snapshot(cfg, light=True)
                    state = update_daily_state(cfg, state, snap)
                    plan = evaluate(snap, cfg, state, ignore_order_target=args.force_quote)
                if get_contract_orders(snap):
                    cr = cancel_open_orders(cfg, snap, execute=True)
                    rec["cancel"] = cr.get("state")
                    time.sleep(0.8)
                    snap = read_snapshot(cfg, light=True)
                    state = update_daily_state(cfg, state, snap)
                    plan = evaluate(snap, cfg, state, ignore_order_target=args.force_quote)
                    rec["gates"] = plan["gates"]
                    rec["quotes"] = [{"side": q["side"], "price": q["price"], "size": q["size"]} for q in plan["quotes"]]
                if plan["quotes"] and not plan["gates"]:
                    cid = int(snap["contract"]["contractId"])
                    pr = place_quotes_for_contract(cfg, cid, plan["quotes"], execute=True)
                    parsed = pr.get("parsed") or {}
                    placed = {"accepted": parsed.get("accepted", 0), "state": parsed.get("state"),
                              "rejected": parsed.get("rejected") or [], "cloids": pr.get("cloids") or [],
                              "ok": pr.get("ok"), "error": pr.get("error")}
                    rec["placed"] = placed
                    time.sleep(0.5)
                    snap = read_snapshot(cfg, light=True)
                    rec["orders_after"] = len(get_contract_orders(snap))
                    rec["hp_after"] = (snap["status"].get("hp") or {}).get("quota")
                    rec["position_raw"] = get_pos_raw(snap)
                state = update_daily_state(cfg, state, snap)
                _apply_cycle_result(state, cfg, plan, snap, placed, dry_run=False, day=kst_date(snap["ts"]))
                save_state(cfg, state)
                errors = 0
            except Exception as exc:  # network hiccup etc.
                errors += 1
                state["consecutive_errors"] = errors
                rec["error"] = f"{type(exc).__name__}: {exc}"
                if errors >= int(cfg["strategy"]["maxConsecutiveErrors"]):
                    state["stop"] = "consecutive_errors"
                save_state(cfg, state)
            append_ledger(cfg, {"kind": "loop_cycle", **rec})
            print(json.dumps(rec, ensure_ascii=False), flush=True)
        cycles += 1
        if state.get("stop"):
            print(json.dumps({"stopped": state["stop"], "kst": kst_iso()}, ensure_ascii=False), flush=True)
            break
        if (state.get("orders_sent_today") or 0) >= int(cfg["strategy"]["dailyOrderTarget"]):
            break
        # schedule next cycle at fixed cadence relative to cycle start
        wait = interval - (time.time() - t0)
        if wait < 0:
            wait = 0.0
        # if the next cycle would start at/after the deadline, stop instead of spinning in the tail
        # (falls through to --cancel-at-end and the final summary)
        if time.time() + wait >= deadline:
            break
        if wait > 0:
            time.sleep(wait)
    if args.cancel_at_end and not dry_run:
        try:
            cancel_open_orders(cfg, read_snapshot(cfg, light=True), execute=True)
        except Exception as exc:
            print(json.dumps({"cancel_at_end_error": str(exc)}), flush=True)
    out = {"cycles": cycles, "dry_run": dry_run, "minutes": float(args.minutes), "interval": interval,
           "state": {k: state.get(k) for k in ("orders_sent_today", "orders_sent_total", "stop")}}
    try:
        fin = read_snapshot(cfg, light=True)
        out["final"] = {"hp": (fin["status"].get("hp") or {}).get("quota"),
                        "equity": str(_equity_of(fin)), "open_orders": len(get_contract_orders(fin)),
                        "position_raw": get_pos_raw(fin)}
    except Exception as exc:
        out["final_error"] = str(exc)
    print(json.dumps(out, ensure_ascii=False), flush=True)
    return 0


def cmd_arm(cfg: dict, args) -> int:
    state = load_state(cfg)
    state["stop"] = args.reason or "manual_stop"
    save_state(cfg, state)
    print(json.dumps({"stop": state["stop"]}))
    return 0


def cmd_disarm(cfg: dict, args) -> int:
    state = load_state(cfg)
    state["stop"] = None
    state["consecutive_errors"] = 0
    save_state(cfg, state)
    print(json.dumps({"stop": None}))
    return 0


# ----------------------------------------------------------------------------- smoke
def _hp_of(snap: dict) -> Decimal:
    try:
        return Decimal(str((snap["status"].get("hp") or {}).get("quota") or "0"))
    except Exception:
        return Decimal(0)


def _equity_of(snap: dict) -> Decimal:
    return Decimal(int(snap["account"].get("crossEquity", "0") or 0)) / D1E6


def _wait_for(cfg: dict, predicate, timeout_s: float = 20.0, poll_s: float = 2.0):
    t0 = time.time()
    last = None
    while time.time() - t0 < timeout_s:
        last = read_snapshot(cfg)
        try:
            if predicate(last):
                return last, True
        except Exception:
            pass
        time.sleep(poll_s)
    return last, False


def cmd_smoke(cfg: dict, args) -> int:
    """Small live smoke: (A) two-sided ALO quote -> verify resting + HP -2 -> cancel -> HP flat
    (B) optional min-size IOC buy -> reduce-only sell to measure fee + HP recovery + PnL."""
    contract_name = args.contract or cfg["strategy"]["contract"]
    out: dict = {"kst": kst_iso(), "contract": contract_name, "steps": []}
    snap0 = read_snapshot(cfg, contract_name)
    st = cfg["strategy"]
    c = snap0["contract"]
    ps = int(c["priceScale"])
    hp0, eq0 = _hp_of(snap0), _equity_of(snap0)
    out["baseline"] = {"hp": str(hp0), "equity": str(eq0), "orders": len(get_contract_orders(snap0)),
                       "position_raw": get_pos_raw(snap0),
                       "fills_count": len(snap0["fills"].get("fills") or [])}
    if get_contract_orders(snap0):
        return {"ok": False, "reason": "existing_open_orders", "orders": len(get_contract_orders(snap0))}
    if get_pos_raw(snap0) != 0:
        return {"ok": False, "reason": "existing_position", "position_raw": get_pos_raw(snap0)}

    # (A) quote plan via the same evaluate() logic, gates relaxed only for the pacing gate
    state = update_daily_state(cfg, load_state(cfg), snap0)
    plan = evaluate(snap0, cfg, state, ignore_order_target=True)
    out["plan_gates"] = plan["gates"]
    if plan["gates"]:
        out["ok"] = False
        out["reason"] = "gates_block_quotes"
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 1
    quotes = plan["quotes"]
    if not quotes:
        out["ok"] = False
        out["reason"] = "no_quotes"
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 1
    out["planned_quotes"] = quotes

    # A1: place the 2-leg ALO batch
    pr = place_quotes_for_contract(cfg, int(c["contractId"]), quotes, execute=True)
    parsed = pr.get("parsed") or {}
    out["steps"].append({"phase": "place_alo", "state": parsed.get("state"),
                         "accepted": parsed.get("accepted"), "rejected": parsed.get("rejected"),
                         "statuses": parsed.get("statuses"), "cloids": pr.get("cloids")})
    placed_cloids = pr.get("cloids") or []
    time.sleep(2.0)
    snap1 = read_snapshot(cfg, contract_name)
    resting = get_contract_orders(snap1)
    out["steps"].append({"phase": "verify_resting", "open_orders": len(resting),
                         "cloids": [o.get("clientOrderId") for o in resting],
                         "orders": [{k: o.get(k) for k in ("id", "clientOrderId", "orderSide", "price",
                                                           "size", "status", "timeInForce")} for o in resting]})
    # HP after (may lag a few seconds)
    snap_hp, changed = _wait_for(cfg, lambda s: _hp_of(s) != hp0, timeout_s=15.0, poll_s=2.0)
    hp_after_place = _hp_of(snap_hp)
    out["steps"].append({"phase": "hp_after_place", "hp": str(hp_after_place),
                         "delta": str(hp_after_place - hp0), "changed": changed})

    # A2: cancel both by cloid (only what is still resting)
    if resting:
        cancels = [{"a": int(c["contractId"]), "cloid": str(o.get("clientOrderId"))} for o in resting]
        args_c = ["action", "--name", cfg["profile"], "--passphrase-file", cfg["passphraseFile"],
                  "--json", json.dumps({"type": "cancelByCloid", "cancels": cancels}, separators=(",", ":"))]
        cr = preview_then_execute(cfg, args_c, execute=True)
        cst = extract_statuses(cr)
        out["steps"].append({"phase": "cancel", "state": cst.get("state"), "statuses": cst.get("statuses"),
                             "ok": cr.get("ok"), "error": cr.get("error")})
        time.sleep(1.5)
        snap2 = read_snapshot(cfg, contract_name)
        out["steps"].append({"phase": "verify_cancelled",
                             "open_orders": len(get_contract_orders(snap2)),
                             "position_raw": get_pos_raw(snap2),
                             "hp": str(_hp_of(snap2)), "hp_delta_total": str(_hp_of(snap2) - hp0)})
        if get_pos_raw(snap2) != 0:
            # a quote filled before the cancel: flatten immediately (reduce-only IOC)
            fr = flatten_position(cfg, snap2, execute=True)
            out["steps"].append({"phase": "flatten_after_fill", "ok": fr.get("ok"),
                                 "parsed": fr.get("parsed")})
            time.sleep(1.0)
            snap2 = read_snapshot(cfg, contract_name)
            out["steps"].append({"phase": "verify_flat", "position_raw": get_pos_raw(snap2),
                                 "open_orders": len(get_contract_orders(snap2))})
    else:
        out["steps"].append({"phase": "cancel", "note": "nothing_resting"})
        snap2 = read_snapshot(cfg, contract_name)

    # (B) tiny IOC roundtrip (taker fee + HP recovery measurement) — optional
    if args.ioc:
        snapb = read_snapshot(cfg, contract_name)
        lv = snapb["book"].get("levels") or [[], []]
        if not lv[0] or not lv[1]:
            out["steps"].append({"phase": "ioc", "note": "empty_book"})
            print(json.dumps(out, ensure_ascii=False, indent=2))
            return 0
        bb = int(lv[0][0]["px"]); ba = int(lv[1][0]["px"])
        tick = int(c["tickSize"])
        mult = int(c["notionalScaleMultiplier"])
        min_notional = int(snapb["configs"].get("minNotionalValue") or 0)
        size_raw = _min_raw_size(ba, c, min_notional, int(c["stepSize"]))
        size_disp = disp(size_raw, int(c["qtyScale"]))
        out["ioc_size"] = size_disp
        hp_before_ioc, eq_before_ioc = _hp_of(snapb), _equity_of(snapb)
        fills_before = len(snapb["fills"].get("fills") or [])
        # buy IOC: ceiling = best ask + 3 ticks (allow a tiny move, bounded slippage)
        args_buy = ["order", "--name", cfg["profile"], "--passphrase-file", cfg["passphraseFile"],
                    "--contract", c["name"], "--side", "buy", "--size", size_disp,
                    "--market", "--price", disp(ba + 3 * tick, ps)]
        br = preview_then_execute(cfg, args_buy, execute=True)
        bst = extract_statuses(br)
        out["steps"].append({"phase": "ioc_buy", "state": bst.get("state"), "statuses": bst.get("statuses"),
                             "fills": bst.get("fills"), "readback": bst.get("readback")})
        time.sleep(1.5)
        snapb = read_snapshot(cfg, contract_name)
        pos_after_buy = get_pos_raw(snapb)
        out["steps"].append({"phase": "after_ioc_buy", "position_raw": pos_after_buy,
                             "hp": str(_hp_of(snapb)), "hp_delta": str(_hp_of(snapb) - hp_before_ioc),
                             "equity": str(_equity_of(snapb))})
        # reduce-only sell IOC to close
        if pos_after_buy > 0:
            snapb2 = read_snapshot(cfg, contract_name)
            lv2 = snapb2["book"].get("levels") or [[], []]
            bb2 = int(lv2[0][0]["px"]) if lv2[0] else bb
            args_sell = ["order", "--name", cfg["profile"], "--passphrase-file", cfg["passphraseFile"],
                         "--contract", c["name"], "--side", "sell", "--size", disp(pos_after_buy, int(c["qtyScale"])),
                         "--market", "--price", disp(max(bb2 - 3 * tick, tick), ps), "--reduce-only"]
            sr = preview_then_execute(cfg, args_sell, execute=True)
            sst = extract_statuses(sr)
            out["steps"].append({"phase": "ioc_sell_close", "state": sst.get("state"),
                                 "statuses": sst.get("statuses"), "fills": sst.get("fills")})
            time.sleep(1.5)
            snapb = read_snapshot(cfg, contract_name)
            out["steps"].append({"phase": "after_ioc_close", "position_raw": get_pos_raw(snapb),
                                 "hp": str(_hp_of(snapb)), "hp_delta_total": str(_hp_of(snapb) - hp_before_ioc),
                                 "equity": str(_equity_of(snapb))})
        fills = (snapb["fills"].get("fills") or [])
        out["fills_tail"] = fills[:6]
    # count every accepted order leg of the smoke in the daily counter (each costs 1 HP)
    legs_sent = int(parsed.get("accepted") or 0)
    for step in out["steps"]:
        if step.get("phase") in ("ioc_buy", "ioc_sell_close"):
            stt = step.get("statuses") or []
            for item in stt:
                if isinstance(item, dict) and ("filled" in item or "resting" in item):
                    legs_sent += 1
                elif item == "success":
                    legs_sent += 1
        if step.get("phase") == "flatten_after_fill" and (step.get("parsed") or {}).get("accepted"):
            legs_sent += int(step["parsed"]["accepted"])
    state = load_state(cfg)
    state = update_daily_state(cfg, state, snap0)
    state["orders_sent_today"] = int(state.get("orders_sent_today") or 0) + legs_sent
    state["orders_sent_total"] = int(state.get("orders_sent_total") or 0) + legs_sent
    save_state(cfg, state)
    out["legs_sent"] = legs_sent
    snap_end = read_snapshot(cfg, contract_name)
    out["final"] = {"hp": str(_hp_of(snap_end)), "hp_delta": str(_hp_of(snap_end) - hp0),
                    "equity": str(_equity_of(snap_end)), "equity_delta": str(_equity_of(snap_end) - eq0),
                    "open_orders": len(get_contract_orders(snap_end)),
                    "position_raw": get_pos_raw(snap_end),
                    "fills_count": len(snap_end["fills"].get("fills") or [])}
    out["ok"] = (out["final"]["open_orders"] == 0 and out["final"]["position_raw"] == 0)
    path = os.path.join(cfg["stateDir"], f"smoke-{time.strftime('%Y%m%d-%H%M%S')}.json")
    save_json(path, out)
    out["saved"] = path
    append_ledger(cfg, {"kind": "smoke", "kst": out["kst"], "contract": contract_name,
                        "final": out["final"], "ok": out["ok"]})
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0 if out["ok"] else 1


# ----------------------------------------------------------------------------- offline simulate / selftest
def _mk_contract(cid=8, name="SAMSUNG-USDC", ps=2, qs=2, mult=100, tick=1, step=1):
    return {"contractId": cid, "name": name, "priceScale": ps, "qtyScale": qs,
            "notionalScaleMultiplier": str(mult), "tickSize": str(tick), "stepSize": str(step),
            "maxOrderSize": "50000", "maxPositionSize": "200000", "status": "Active", "listingTime": 0}


def _mk_snap(bb=13291, ba=13297, mid=None, mark=None, oracle=None, positions=None,
             hp="10000", equity="100000000000", contract=None, book_age=1000,
             settlement_points=None, phase="formal", reg_state="registered",
             funding="confirmed", hpinit="applied", participation="active", hp_level="normal",
             now=None, score_pnl="0"):
    now = now or now_ms()
    c = contract or _mk_contract()
    bb, ba = int(bb), int(ba)
    mid = mid if mid is not None else (bb + ba) // 2
    mark = mark if mark is not None else mid
    oracle = oracle if oracle is not None else mid
    return {
        "ts": now,
        "phase": {"stage": phase, "dataPhase": phase, "rulesReady": True, "formalDay": 1,
                  "stageVersion": "2",
                  "settlementPoints": settlement_points or [{"at": now + 7 * 86400000, "point": 7}]},
        "receipt": {"registration": {"state": reg_state, "fundingState": funding,
                                     "hpInitState": hpinit, "name": "TallyLark"}},
        "status": {"participationState": participation, "hp": {"quota": hp, "level": hp_level},
                   "downs": "0", "revives": "0"},
        "score": {"stats": {"equity": "100000", "periodStartEquity": "100000", "pnl": score_pnl}},
        "account": {"crossEquity": equity, "marginAvailable": equity, "positions": positions or []},
        "orders": {"orders": []},
        "fills": {"fills": []},
        "configs": {"minNotionalValue": 5000000, "contracts": [c]},
        "contract": c,
        "book": {"levels": [[{"px": str(bb), "sz": "100"}], [{"px": str(ba), "sz": "100"}]],
                 "markPx": str(mark), "oraclePx": str(oracle), "time": now - book_age},
    }


def _mk_cfg_for(strategy_overrides=None):
    cfg = load_config()
    if strategy_overrides:
        cfg = json.loads(json.dumps(cfg))
        cfg["strategy"].update(strategy_overrides)
    return cfg


def _fresh_state(equity="100000000000", now=None):
    now = now or now_ms()
    return {"date_kst": kst_date(now), "orders_sent_today": 0, "orders_sent_total": 0,
            "daily_baseline_equity": float(Decimal(int(equity)) / D1E6), "stop": None,
            "open_cloids": [], "last_cycle": None, "consecutive_errors": 0,
            "created_at": now}


def cmd_simulate(cfg: dict, args) -> int:
    """Offline validation of quote + risk logic across scenarios (no network, no writes)."""
    results = []

    def run(name, snap, st_over=None, state_over=None):
        c = _mk_cfg_for(st_over)
        state = _fresh_state(now=snap["ts"])
        if state_over:
            state.update(state_over)
        plan = evaluate(snap, c, state, now=snap["ts"])
        results.append({"scenario": name, "gates": plan["gates"],
                        "quotes": [{k: q[k] for k in ("side", "price", "size", "notional_usdc", "size_factor")}
                                   for q in plan["quotes"]],
                        "skew": plan["skew"], "flatten": plan["flatten"],
                        "risk": plan["risk"]})
        return plan

    now = now_ms()
    # 1) flat, 6-tick spread -> symmetric inside quotes, buy < ask, >= min notional
    p1 = run("flat_6tick_spread", _mk_snap(bb=13291, ba=13297, now=now))
    q = {x["side"]: x for x in p1["quotes"]}
    assert not p1["gates"], p1["gates"]
    assert set(q) == {"buy", "sell"}, q
    assert int(q["buy"]["price_raw"]) == 13292 and int(q["sell"]["price_raw"]) == 13296, q
    assert int(q["buy"]["price_raw"]) < int(q["sell"]["price_raw"])
    cap_clip0 = Decimal(str(_mk_cfg_for()["strategy"]["maxClipNotionalUsdc"]))
    assert Decimal(q["buy"]["notional_usdc"]) >= Decimal("5") and Decimal(q["sell"]["notional_usdc"]) >= Decimal("5")
    assert Decimal(q["buy"]["notional_usdc"]) <= cap_clip0 + Decimal("0.01") and Decimal(q["sell"]["notional_usdc"]) <= cap_clip0 + Decimal("0.01")

    # 2) 1-tick spread -> join the book (post-only, never cross)
    p2 = run("flat_1tick_spread", _mk_snap(bb=13291, ba=13292, now=now),
             st_over={"minSpreadBps": 0.5})
    q2 = {x["side"]: x for x in p2["quotes"]}
    assert not p2["gates"], p2["gates"]
    assert int(q2["buy"]["price_raw"]) == 13291 and int(q2["sell"]["price_raw"]) == 13292, q2

    # 3) inventory skew: long ~30% of max (60% of soft) -> quotes shift down, buy size shrinks
    #    (config: max position 1,200 USDC / soft 600 USDC -> 2.71 shares @ ~132.9 = ~360 USDC)
    pos_long = [{"contractId": 8, "size": "271", "isLongPosition": True, "openValue": "360000000"}]
    p3 = run("long_60pct", _mk_snap(bb=13291, ba=13297, positions=pos_long, now=now))
    q3 = {x["side"]: x for x in p3["quotes"]}
    assert not p3["gates"], p3["gates"]
    assert int(q3["buy"]["price_raw"]) < 13292 and int(q3["sell"]["price_raw"]) < 13296, q3
    assert Decimal(q3["buy"]["size_factor"]) < Decimal(1) and Decimal(q3["sell"]["size_factor"]) == Decimal(1)
    assert Decimal(p3["skew"]["skew_bps"]) > 0

    # 4) long past soft cap -> buy side suppressed, sell remains
    #    (5.00 shares @ ~132.9 = ~664 USDC > soft 600 USDC, < hard 1,200 USDC)
    pos_long_big = [{"contractId": 8, "size": "500", "isLongPosition": True, "openValue": "664000000"}]
    p4 = run("long_past_soft", _mk_snap(bb=13291, ba=13297, positions=pos_long_big, now=now))
    q4 = [x["side"] for x in p4["quotes"]]
    assert q4 == ["sell"], q4

    # 5) short past soft cap -> sell suppressed, buy remains (symmetric)
    pos_short_big = [{"contractId": 8, "size": "500", "isLongPosition": False, "openValue": "664000000"}]
    p5 = run("short_past_soft", _mk_snap(bb=13291, ba=13297, positions=pos_short_big, now=now))
    q5 = [x["side"] for x in p5["quotes"]]
    assert q5 == ["buy"], q5

    # 6) position past flatten threshold -> flatten trigger appears (reduce-only IOC)
    #    (8.00 shares @ ~132.9 = ~1,063 USDC >= flatten 900 USDC, <= hard 1,200 USDC)
    pos_huge = [{"contractId": 8, "size": "800", "isLongPosition": True, "openValue": "1063000000"}]
    p6 = run("long_hard_max_flatten", _mk_snap(bb=13291, ba=13297, positions=pos_huge, now=now))
    assert p6["flatten"] is not None and p6["flatten"]["side"] == "sell" and p6["flatten"]["reduce_only"]
    assert [x["side"] for x in p6["quotes"]] == ["sell"] or p6["quotes"] == []

    # 7) gates: tight spread / wide spread / basis / hp low / daily loss / checkpoint blackout
    p7 = run("spread_too_tight", _mk_snap(bb=13291, ba=13292, now=now),
             st_over={"minSpreadBps": 3.0})
    assert "spread_too_tight" in p7["gates"] and p7["quotes"] == []
    p8 = run("spread_too_wide", _mk_snap(bb=13000, ba=13600, now=now))
    assert "spread_too_wide" in p8["gates"] and p8["quotes"] == []
    p9 = run("mark_basis_wide", _mk_snap(bb=13291, ba=13297, mark=13330, now=now))
    assert "mark_basis_wide" in p9["gates"] and p9["quotes"] == []
    p10 = run("hp_low", _mk_snap(hp="1500", now=now))
    assert "hp_low" in p10["gates"] and p10["quotes"] == []
    p11 = run("daily_loss_stop", _mk_snap(equity="99200000000", now=now),
              state_over={"daily_baseline_equity": 100000.0})
    assert "daily_loss_stop" in p11["gates"] and p11["quotes"] == []
    p12 = run("checkpoint_blackout", _mk_snap(now=now,
              settlement_points=[{"at": now + 10 * 60000, "point": 7}]), )
    assert "checkpoint_blackout" in p12["gates"] and p12["quotes"] == []
    p13 = run("equity_stop", _mk_snap(equity="89000000000", now=now),
              state_over={"daily_baseline_equity": 89000.0})
    assert "equity_stop" in p13["gates"] and p13["quotes"] == []
    p14 = run("daily_target_reached", _mk_snap(now=now),
              state_over={"orders_sent_today": int(_mk_cfg_for()["strategy"]["dailyOrderTarget"])})
    assert "daily_target_reached" in p14["gates"] and p14["quotes"] == []
    p15 = run("manual_stop", _mk_snap(now=now), state_over={"stop": "manual_stop"})
    assert "manual_stop" in p15["gates"] and p15["quotes"] == []

    # 8) risk-cap invariants on every scenario with quotes
    for r in results:
        for qq in r["quotes"]:
            assert Decimal(qq["notional_usdc"]) <= Decimal(str(_mk_cfg_for()["strategy"]["maxClipNotionalUsdc"])) + Decimal("0.01")
        rk = r["risk"]
        for k in ("projected_long_usdc", "projected_short_usdc"):
            assert Decimal(rk[k]) <= Decimal(rk["max_position_notional_usdc"]) + Decimal("0.01"), (r["scenario"], rk)

    summary = {"scenarios": len(results), "passed": True,
               "checks": [r["scenario"] for r in results]}
    print(json.dumps({"summary": summary, "results": results}, ensure_ascii=False, indent=2))
    out_path = os.path.join(cfg["stateDir"], "simulate.json")
    save_json(out_path, {"summary": summary, "results": results})
    return 0


# ----------------------------------------------------------------------------- CLI
def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="Upside Arena conservative MM runner prototype")
    p.add_argument("--config", default=DEFAULT_CONFIG)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status")
    sub.add_parser("dry-run")
    sub.add_parser("simulate")
    sp = sub.add_parser("step")
    sp.add_argument("--execute", action="store_true")
    sp.add_argument("--force-quote", action="store_true", help="ignore the daily order target gate")
    lp = sub.add_parser("loop")
    lp.add_argument("--minutes", type=float, default=5.0)
    lp.add_argument("--interval", type=float, default=None)
    lp.add_argument("--execute", action="store_true")
    lp.add_argument("--force-quote", action="store_true")
    lp.add_argument("--cancel-at-end", action="store_true")
    sm = sub.add_parser("smoke")
    sm.add_argument("--contract", default=None)
    sm.add_argument("--ioc", action="store_true", help="also run a min-size IOC roundtrip")
    sub.add_parser("cancel-all")
    sub.add_parser("flatten")
    ar = sub.add_parser("arm")
    ar.add_argument("--reason", default="manual_stop")
    sub.add_parser("disarm")

    args = p.parse_args(argv)
    cfg = load_config(args.config)
    if args.cmd == "status":
        return cmd_status(cfg, args)
    if args.cmd == "dry-run":
        return cmd_dry_run(cfg, args)
    if args.cmd == "simulate":
        return cmd_simulate(cfg, args)
    if args.cmd == "step":
        return cmd_step(cfg, args)
    if args.cmd == "loop":
        return cmd_loop(cfg, args)
    if args.cmd == "smoke":
        return cmd_smoke(cfg, args)
    if args.cmd == "cancel-all":
        print(json.dumps(cancel_all_live(cfg), ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "flatten":
        print(json.dumps(flatten_live(cfg), ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "arm":
        return cmd_arm(cfg, args)
    if args.cmd == "disarm":
        return cmd_disarm(cfg, args)
    return 2


if __name__ == "__main__":
    sys.exit(main())
