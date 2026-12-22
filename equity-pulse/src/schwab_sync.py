"""Read-only Charles Schwab portfolio & open-orders sync into Equity Pulse CSVs.

Strictly read-only (`GET` only): pulls linked account balances, positions, and active standing
orders from Schwab `/trader/v1/accounts` and writes standard `data/positions.csv` and
`data/orders.csv` files so every downstream Equity Pulse module (`analyze-portfolio`,
`check-covered-calls`, `portfolio-guard`, `tos_export`) automatically uses live account data.
"""

from __future__ import annotations

import csv
import datetime as dt
import io
import os
import re
from pathlib import Path
from typing import Any

from src.config import DATA_DIR

_OCC_OPTION_RE = re.compile(r"^([A-Z0-9./-]{1,6})\s*(\d{2})(\d{2})(\d{2})([CP])(\d{8})$")


def format_schwab_option_symbol(raw_symbol: str, instrument: dict[str, Any] | None = None) -> str:
    """Convert OCC option symbol (e.g. `NVDA  270115C00150000`) into `NVDA 01/15/2027 150.00 C`."""
    s = str(raw_symbol or "").strip().upper()
    m = _OCC_OPTION_RE.match(s)
    if m:
        und, yy, mm, dd, right, strike_raw = m.groups()
        strike = int(strike_raw) / 1000.0
        return f"{und} {mm}/{dd}/20{yy} {strike:.2f} {right}"
    inst = instrument or {}
    und = str(inst.get("underlyingSymbol") or "").strip().upper()
    exp = str(inst.get("maturityDate") or "")[:10]
    strike_v = inst.get("strikePrice")
    pc = str(inst.get("putCall") or "").upper()
    if und and len(exp) == 10 and strike_v is not None and pc in {"CALL", "PUT"}:
        y, mo, da = exp.split("-")
        return f"{und} {mo}/{da}/{y} {float(strike_v):.2f} {'C' if pc == 'CALL' else 'P'}"
    return s


def _schwab_asset_type(raw_type: str | None) -> str:
    t = str(raw_type or "").upper()
    if t == "OPTION":
        return "Option"
    if t in {"COLLECTIVE_INVESTMENT", "ETF"}:
        return "ETF"
    if t == "MUTUAL_FUND":
        return "Mutual Fund"
    if t == "FIXED_INCOME":
        return "Fixed Income"
    return "Equity"


def _fmt_usd(val: float | None) -> str:
    if val is None:
        return "--"
    return f"-${abs(val):,.2f}" if val < 0 else f"${val:,.2f}"


def _fmt_pct(val: float | None) -> str:
    if val is None:
        return "--"
    return f"{val:.2f}%"


def _format_order_price(order: dict[str, Any]) -> str:
    otype = str(order.get("orderType") or "").upper()
    price = order.get("price")
    stop_p = order.get("stopPrice")
    offset = order.get("stopPriceOffset")
    link_type = str(order.get("stopPriceLinkType") or "").upper()
    if otype == "MARKET":
        return "Market"
    if otype == "TRAILING_STOP":
        if link_type == "PERCENT" and offset is not None:
            trig = f" (trigger: ${float(stop_p):.2f})" if stop_p is not None else ""
            return f"Trailing Stop {float(offset):.2f}%{trig}"
        if offset is not None:
            return f"Trailing Stop ${float(offset):.2f}"
        return "Trailing Stop"
    if otype == "STOP_LIMIT" and stop_p is not None and price is not None:
        return f"Stop ${float(stop_p):.2f} / Limit ${float(price):.2f}"
    if otype == "STOP" and stop_p is not None:
        return f"Stop ${float(stop_p):.2f}"
    if otype == "LIMIT" and price is not None:
        return f"Limit ${float(price):.2f}"
    if price is not None:
        return f"${float(price):.2f}"
    return otype.title() or "Other"


def _format_order_date(iso_ts: str | None) -> str:
    s = str(iso_ts or "").strip()
    if len(s) >= 10:
        try:
            d = dt.date.fromisoformat(s[:10])
            return f"{d.month:02d}/{d.day:02d}/{d.year:04d}"
        except ValueError:
            pass
    return ""


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def render_positions_csv_from_accounts(accounts: list[dict[str, Any]], as_of: dt.datetime | None = None) -> tuple[str, dict[str, Any]]:
    """Convert Schwab `/trader/v1/accounts?fields=positions` payloads into Schwab-compatible `positions.csv`."""
    now = as_of or dt.datetime.now()
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")

    acct_labels: list[str] = []
    rows_out: list[list[str]] = []
    total_cash = 0.0
    total_mv = 0.0
    total_cb = 0.0
    pos_count = 0

    for acc in accounts or []:
        sa = acc.get("securitiesAccount") if isinstance(acc.get("securitiesAccount"), dict) else acc
        if not isinstance(sa, dict):
            continue
        acct_num = str(sa.get("accountNumber") or "Schwab")
        masked = f"...{acct_num[-4:]}" if len(acct_num) >= 4 else acct_num
        acct_labels.append(masked)

        bal = sa.get("currentBalances") or sa.get("initialBalances") or {}
        cash = float(bal.get("cashBalance") or 0.0) + float(bal.get("moneyMarketFund") or 0.0)
        total_cash += cash

        for p in sa.get("positions") or []:
            inst = p.get("instrument") or {}
            raw_asset = str(inst.get("assetType") or "").upper()
            if raw_asset == "CASH_EQUIVALENT":
                total_cash += float(p.get("marketValue") or 0.0)
                continue
            asset_type = _schwab_asset_type(raw_asset)
            raw_sym = str(inst.get("symbol") or "").strip().upper()
            if not raw_sym:
                continue
            sym = format_schwab_option_symbol(raw_sym, inst) if asset_type == "Option" else raw_sym
            desc = str(inst.get("description") or raw_sym).strip()
            long_q = float(p.get("longQuantity") or 0.0)
            short_q = float(p.get("shortQuantity") or 0.0)
            qty = long_q - short_q
            if abs(qty) < 1e-9:
                continue

            mv = float(p.get("marketValue") or 0.0)
            avg_px = p.get("averagePrice")
            mult = 100.0 if asset_type == "Option" else 1.0
            cb = round(abs(qty) * float(avg_px) * mult, 2) if avg_px is not None else None
            if asset_type == "Option" and qty < 0 and cb is not None:
                # Short option cost basis credit convention
                gain_usd = round(cb + mv, 2)
            else:
                gain_usd = round(mv - cb, 2) if cb is not None else None
            gain_pct = round(gain_usd / abs(cb) * 100.0, 2) if (gain_usd is not None and cb and abs(cb) > 0) else None
            unit_px = round(abs(mv) / (abs(qty) * mult), 4) if abs(qty) > 0 else None

            total_mv += mv
            if cb is not None:
                total_cb += cb
            pos_count += 1
            rows_out.append(
                [
                    sym,
                    desc,
                    f"{qty:g}",
                    _fmt_usd(unit_px),
                    _fmt_usd(mv),
                    _fmt_usd(cb),
                    _fmt_usd(gain_usd),
                    _fmt_pct(gain_pct),
                    "",
                    asset_type,
                ]
            )

    total_acct = total_mv + total_cash
    for r in rows_out:
        mv_val = float(r[4].replace("$", "").replace(",", "")) if r[4] != "--" else 0.0
        r[8] = _fmt_pct(mv_val / total_acct * 100.0) if total_acct > 0 else "--"

    label = f"Positions for account Schwab ({', '.join(acct_labels) or 'API'}) as of {now.strftime('%m/%d/%Y %I:%M %p')}"
    buf.write(f'"{label}"\n\n')
    writer.writerow(
        [
            "Symbol",
            "Description",
            "Qty (Quantity)",
            "Price",
            "Mkt Val (Market Value)",
            "Cost Basis",
            "Gain $ (Gain/Loss $)",
            "Gain % (Gain/Loss %)",
            "% of Acct (% of Account)",
            "Asset Type",
        ]
    )
    for r in rows_out:
        writer.writerow(r)
    writer.writerow(["Cash & Cash Investments", "--", "--", "--", _fmt_usd(total_cash), "--", "--", "--", _fmt_pct(total_cash / total_acct * 100.0 if total_acct > 0 else 0.0), "Cash and Money Market"])
    tot_gain = round(total_mv - total_cb, 2)
    writer.writerow(["Account Total", "", "", "", _fmt_usd(total_acct), _fmt_usd(total_cb), _fmt_usd(tot_gain), _fmt_pct(tot_gain / total_cb * 100.0 if total_cb > 0 else None), "100.00%", ""])

    return buf.getvalue(), {
        "accounts_synced": len(acct_labels),
        "positions_count": pos_count,
        "cash_usd": round(total_cash, 2),
        "total_account_value": round(total_acct, 2),
    }


def render_orders_csv_from_schwab(orders: list[dict[str, Any]]) -> tuple[str, int]:
    """Convert Schwab `/trader/v1/accounts/{hash}/orders` payloads into Schwab-compatible `orders.csv`."""
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(
        [
            "Symbol",
            "Name of Security",
            "Status",
            "Action",
            "Quantity",
            "Price",
            "Timing",
            "Fill Price",
            "Time and Date",
            "Last Activity Date",
            "Strategy Name",
        ]
    )
    count = 0
    for ord_obj in orders or []:
        legs = ord_obj.get("orderLegCollection") or []
        if not legs:
            continue
        leg0 = legs[0]
        inst = leg0.get("instrument") or {}
        asset = _schwab_asset_type(inst.get("assetType"))
        raw_sym = str(inst.get("symbol") or "").strip().upper()
        if not raw_sym:
            continue
        sym = format_schwab_option_symbol(raw_sym, inst) if asset == "Option" else raw_sym
        raw_status = str(ord_obj.get("status") or "").upper()
        if raw_status in {
            "WORKING", "QUEUED", "ACCEPTED", "PENDING_ACTIVATION",
            "AWAITING_PARENT_ORDER", "AWAITING_CONDITION", "AWAITING_MANUAL_REVIEW", "OPEN",
        }:
            status = "Open"
        elif raw_status == "FILLED":
            status = "Filled"
        elif raw_status in {"CANCELED", "CANCELLED", "EXPIRED", "REJECTED", "REPLACED"}:
            status = "Canceled"
        else:
            status = raw_status.replace("_", " ").title()
        action = str(leg0.get("instruction") or "").replace("_", " ").title()
        qty_val = leg0.get("quantity") or ord_obj.get("quantity") or 0
        unit = "Contracts" if asset == "Option" else "Shares"
        qty_str = f"{float(qty_val):g} {unit}"
        price_str = _format_order_price(ord_obj)
        timing = str(ord_obj.get("duration") or "DAY").upper()
        entered = _format_order_date(ord_obj.get("enteredTime"))
        close_t = _format_order_date(ord_obj.get("closeTime")) or entered
        writer.writerow(
            [
                sym,
                str(inst.get("description") or raw_sym),
                status,
                action,
                qty_str,
                price_str,
                timing,
                "",
                entered,
                close_t,
                str(ord_obj.get("orderStrategyType") or ""),
            ]
        )
        count += 1
    return buf.getvalue(), count


def sync_schwab_portfolio(
    client: Any,
    *,
    positions_path: Path | None = None,
    orders_path: Path | None = None,
    account_hash: str | None = None,
    order_lookback_days: int = 30,
) -> dict[str, Any]:
    """Pull live read-only Schwab positions and active/recent orders and write standard CSVs."""
    pos_out = Path(positions_path) if positions_path else (DATA_DIR / "positions.csv")
    ord_out = Path(orders_path) if orders_path else (DATA_DIR / "orders.csv")

    if account_hash:
        accounts = [client.get_account(account_hash, include_positions=True)]
        hashes = [account_hash]
    else:
        accounts = client.get_accounts(include_positions=True)
        nums = client.get_account_numbers()
        hashes = [str(n["hashValue"]) for n in nums if n.get("hashValue")]

    pos_csv, pos_meta = render_positions_csv_from_accounts(accounts)
    _atomic_write_text(pos_out, pos_csv)

    now_utc = dt.datetime.now(dt.timezone.utc)
    from_iso = (now_utc - dt.timedelta(days=order_lookback_days)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    to_iso = now_utc.strftime("%Y-%m-%dT%H:%M:%S.000Z")
    all_orders: list[dict[str, Any]] = []
    for h in hashes:
        try:
            all_orders.extend(client.get_orders(h, from_entered_time=from_iso, to_entered_time=to_iso))
        except Exception:
            continue

    ord_csv, ord_count = render_orders_csv_from_schwab(all_orders)
    _atomic_write_text(ord_out, ord_csv)

    return {
        "ok": True,
        "positions_path": str(pos_out),
        "orders_path": str(ord_out),
        "orders_count": ord_count,
        **pos_meta,
    }
