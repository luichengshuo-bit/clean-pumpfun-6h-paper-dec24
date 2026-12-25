import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot

MAX_OPEN = 5
MAX_ORDERS = 16
MIN_EXPLICIT = 10_000_000
INITIAL_CASH = 10_000_000_000

_stats = {}
_attempted = set()
_open_meta = {}
_completed = set()
_probe_attempts = set()


def _reset():
    global _stats, _attempted, _open_meta, _completed, _probe_attempts
    _stats = {}
    _attempted = set()
    _open_meta = {}
    _completed = set()
    _probe_attempts = set()


def on_hello(state):
    _reset()


def _new_stat():
    return {
        "creator": None,
        "created_slot": None,
        "creator_sold": False,
        "buyers": set(),
        "buy_sol": 0,
        "sell_sol": 0,
        "trades": [],
        "real_quote": 0,
        "price": 0.0,
        "vq": 0,
        "vt": 0,
        "initial_vt": 0,
        "last_slot": 0,
        "complete": False,
    }


def _price(st):
    if not st:
        return 0.0
    p = st.get("price", 0.0)
    if p and p > 0:
        return float(p)
    vq = int(st.get("vq", 0) or 0)
    vt = int(st.get("vt", 0) or 0)
    return (vq / vt) if vt > 0 else 0.0


def _progress(st):
    iv = int(st.get("initial_vt", 0) or 0)
    vt = int(st.get("vt", 0) or 0)
    if iv > 0 and vt > 0:
        return max(0.0, min(1.0, 1.0 - (vt / iv)))
    return 0.0


def _recent(st):
    tr = st.get("trades", [])[-24:]
    b = sum(int(sol) for _, isb, sol in tr if isb)
    s = sum(int(sol) for _, isb, sol in tr if not isb)
    return b, s


def _pending_sets(state):
    sells = set()
    buys = set()
    for p in state.pending.values():
        o = getattr(p, "order", None)
        if o is None and isinstance(p, dict):
            o = p.get("order", p)
        if isinstance(o, dict):
            side = o.get("side")
            mint = o.get("mint")
            if side == "sell":
                sells.add(mint)
            elif side == "buy":
                buys.add(mint)
    return sells, buys


def on_batch(state, batch):
    if int(batch.get("seq", 0)) == 0:
        _reset()

    # 1) Process fills.
    fills = sorted(
        batch.get("fills", []),
        key=lambda f: (int(f.get("slot", 0)), str(f.get("client_id", "")), str(f.get("mint", "")), str(f.get("side", ""))),
    )
    for f in fills:
        mint = f.get("mint")
        side = f.get("side")
        status = str(f.get("status", "")).lower()
        ok = status in ("filled", "ok", "success")
        if side == "buy":
            if ok:
                m = _open_meta.get(mint)
                if m is None:
                    m = {"probe": False, "buy_quote": 0}
                    _open_meta[mint] = m
                pr = _price(_stats.get(mint, {}))
                if pr <= 0:
                    q = int(f.get("quote_lamports", 0) or 0)
                    t = int(f.get("token_amount", 0) or 0)
                    if t > 0:
                        pr = q / t
                m["entry_price"] = pr
                m["peak"] = pr
                m["entry_slot"] = int(f.get("slot", state.slot))
                m["pending"] = False
            else:
                m = _open_meta.get(mint)
                if m and m.get("pending"):
                    _open_meta.pop(mint, None)
        elif side == "sell" and ok:
            m = _open_meta.get(mint, {})
            if int(m.get("buy_quote", 0) or 0) >= MIN_EXPLICIT:
                _completed.add(mint)
            if mint not in state.positions:
                _open_meta.pop(mint, None)

    # 2) Process events in replay order.
    events = sorted(
        batch.get("events", []),
        key=lambda e: (int(e.get("slot", 0)), str(e.get("event", "")), str(e.get("mint", ""))),
    )
    for ev in events:
        typ = ev.get("event")
        mint = ev.get("mint")
        if typ == "CreateEvent":
            st = _stats.get(mint) or _new_stat()
            st["creator"] = ev.get("creator")
            st["created_slot"] = int(ev.get("slot", state.slot))
            st["vq"] = int(ev.get("virtual_quote_reserves", 0) or 0)
            st["vt"] = int(ev.get("virtual_token_reserves", 0) or 0)
            st["initial_vt"] = st["vt"]
            st["price"] = (st["vq"] / st["vt"]) if st["vt"] > 0 else 0.0
            st["last_slot"] = st["created_slot"]
            _stats[mint] = st
        elif typ == "TradeEvent":
            st = _stats.get(mint)
            if st is None:
                st = _new_stat()
                _stats[mint] = st
            if not st.get("creator") and ev.get("creator"):
                st["creator"] = ev.get("creator")
            creator = st.get("creator")
            user = ev.get("user")
            is_buy = bool(ev.get("is_buy"))
            sol = int(ev.get("sol_amount", ev.get("quote_amount", 0)) or 0)
            if (not is_buy) and user == creator:
                st["creator_sold"] = True
            if is_buy and user and user != creator:
                st["buyers"].add(user)
            if is_buy:
                st["buy_sol"] = int(st.get("buy_sol", 0)) + sol
            else:
                st["sell_sol"] = int(st.get("sell_sol", 0)) + sol
            tr = st.get("trades", [])
            tr.append((int(ev.get("slot", state.slot)), is_buy, sol))
            if len(tr) > 32:
                tr = tr[-32:]
            st["trades"] = tr
            vq = int(ev.get("virtual_quote_reserves", 0) or 0)
            vt = int(ev.get("virtual_token_reserves", 0) or 0)
            if vq > 0 and vt > 0:
                st["vq"] = vq
                st["vt"] = vt
                st["price"] = vq / vt
            rq = int(ev.get("real_quote_reserves", 0) or 0)
            if rq > 0:
                st["real_quote"] = rq
            st["last_slot"] = int(ev.get("slot", state.slot))
        elif typ == "CompleteEvent":
            st = _stats.get(mint)
            if st is not None:
                st["complete"] = True

    pending_sell, pending_buy = _pending_sets(state)
    orders = []
    seen = set()

    # 3) Exits first.
    for mint in sorted(state.positions.keys()):
        if len(orders) >= MAX_ORDERS:
            break
        if mint in pending_sell:
            continue
        held = state.positions[mint]
        token_amount = int(getattr(held, "token_amount", 0) or 0)
        if token_amount <= 0:
            continue
        st = _stats.get(mint)
        if st is None:
            c = state.curves.get(mint)
            if c is not None:
                st = _new_stat()
                vt = int(getattr(c, "virtual_token_reserves", 0) or 0)
                vq = int(getattr(c, "virtual_quote_reserves", 0) or 0)
                st["vq"] = vq
                st["vt"] = vt
                st["price"] = (vq / vt) if vt > 0 else 0.0
                st["real_quote"] = int(getattr(c, "real_quote_reserves", 0) or 0)
                _stats[mint] = st
        if st is None:
            continue
        pr = _price(st)
        if pr <= 0:
            continue
        m = _open_meta.get(mint)
        if m is None:
            m = {
                "entry_price": pr,
                "peak": pr,
                "entry_slot": state.slot,
                "probe": False,
                "buy_quote": int(getattr(held, "cost_lamports", 0) or 0),
            }
            _open_meta[mint] = m
        ep = float(m.get("entry_price", 0.0) or 0.0)
        if ep <= 0:
            ep = pr
            m["entry_price"] = ep
        peak = max(float(m.get("peak", pr) or pr), pr)
        m["peak"] = peak
        probe = bool(m.get("probe"))
        hold = int(state.slot) - int(m.get("entry_slot", state.slot) or state.slot)
        tp = 1.08 if probe else 1.28
        sl = 0.94 if probe else 0.86
        time_max = 90 if probe else 600
        exit_now = False
        if st.get("creator_sold"):
            exit_now = True
        elif pr >= ep * tp:
            exit_now = True
        elif pr <= ep * sl:
            exit_now = True
        elif hold >= time_max:
            exit_now = True
        elif (not probe) and peak >= ep * 1.12 and pr <= peak * 0.89:
            exit_now = True
        if exit_now:
            orders.append({
                "side": "sell",
                "mint": mint,
                "token_amount": token_amount,
                "max_slippage_bps": 8500,
            })
            seen.add(mint)

    # 4) Entries.
    equity = int(state.cash) + sum(int(getattr(h, "cost_lamports", 0) or 0) for h in state.positions.values())
    halt = equity < 6_000_000_000
    open_cnt = int(state.committed_position_count())
    fee = int(state.tx_fee_lamports())
    cash_left = int(state.free_cash_lamports()) - fee
    if not halt and open_cnt < MAX_OPEN and len(orders) < MAX_ORDERS and cash_left > MIN_EXPLICIT:
        primary = []
        probes = []
        for mint in sorted(_stats.keys()):
            if mint in _attempted or mint in state.positions or mint in pending_buy or mint in pending_sell or mint in seen:
                continue
            st = _stats[mint]
            if st.get("creator_sold") or st.get("complete"):
                continue
            if state.curves.get(mint) is None:
                continue
            rq = int(st.get("real_quote", 0) or 0)
            nbuy = len(st.get("buyers", ()))
            if nbuy < 2 or rq < 2_000_000_000:
                continue
            rb, rs = _recent(st)
            prog = _progress(st)
            if rq >= 3_500_000_000 and nbuy >= 4 and rb > 2.2 * max(rs, 1) and 0.05 <= prog <= 0.65:
                primary.append(mint)
            else:
                probes.append(mint)

        for mint in primary:
            if open_cnt >= MAX_OPEN or len(orders) >= MAX_ORDERS or cash_left <= MIN_EXPLICIT:
                break
            st = _stats[mint]
            cap = int(state.max_buy_lamports(mint) * 0.82)
            amt = min(80_000_000, cap, cash_left - fee)
            if amt < MIN_EXPLICIT:
                continue
            orders.append({
                "side": "buy",
                "mint": mint,
                "quote_lamports": int(amt),
                "max_slippage_bps": 1500,
            })
            _attempted.add(mint)
            pr = _price(st)
            _open_meta[mint] = {
                "entry_price": pr,
                "peak": pr,
                "entry_slot": int(state.slot),
                "probe": False,
                "buy_quote": int(amt),
                "pending": True,
            }
            cash_left -= int(amt) + fee
            open_cnt += 1

        for mint in probes:
            if open_cnt >= MAX_OPEN or len(orders) >= MAX_ORDERS or cash_left <= MIN_EXPLICIT:
                break
            active_probe = len(_probe_attempts - _completed)
            if len(_completed) + active_probe >= 24:
                break
            st = _stats[mint]
            rq = int(st.get("real_quote", 0) or 0)
            nbuy = len(st.get("buyers", ()))
            if rq < 2_000_000_000 or nbuy < 2:
                continue
            mb = int(state.max_buy_lamports(mint))
            if int(mb * 0.85) < 11_000_000:
                continue
            cap = int(mb * 0.82)
            amt = min(11_000_000, cap, cash_left - fee)
            if amt < MIN_EXPLICIT:
                continue
            orders.append({
                "side": "buy",
                "mint": mint,
                "quote_lamports": int(amt),
                "max_slippage_bps": 1500,
            })
            _attempted.add(mint)
            _probe_attempts.add(mint)
            pr = _price(st)
            _open_meta[mint] = {
                "entry_price": pr,
                "peak": pr,
                "entry_slot": int(state.slot),
                "probe": True,
                "buy_quote": int(amt),
                "pending": True,
            }
            cash_left -= int(amt) + fee
            open_cnt += 1

    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch, on_hello=on_hello)
