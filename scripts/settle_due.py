#!/usr/bin/env python3
"""What the daily settle job has to do next, and whether anything needs a
person (daily-settle spec §9C).

Read-only: nothing is signed or sent and no key is loaded. Every chain read
is pinned to one block, and every answer comes from that block plus the
committed files - never from what an earlier run did - so it is always safe
to run again.

It looks at the committed daily metric files and the GridOracle readings for
the last LOOKBACK_DAYS, plus any YES/NO markets in data/market-ledger.json
from that window (settled history since 29 Nov 2026: the job never creates or
resolves a market, but still reports one that is open), and reports:

  fetchNeeded           no metric file yet for today's UTC date, or for a
                        closed, unsettled market day
  publish               daily-price days that have ended (Central midnight),
                        whose metric file is committed, whose reading is not
                        on chain yet and that come after the latest day
                        already on chain: at most MAX_DAILY_PUBLISH a run,
                        oldest first. An open YES/NO market never adds a
                        day: one the daily rule skips is left for a person
  unpublishedBefore     ended days with a file but no reading, older than
                        the latest day on chain (or every one, when no daily
                        reading is on chain in the window): never published
                        by the job, reported for a person
  publishStart/End      the first and last of those (YYYYMMDD, as publish.py
                        takes them)
  finalize              readings published, not final, dispute window over
  finalizeStart         the earliest of those (YYYYMMDD, for finalize.py)
  secondsToFinalizable  seconds until the next published reading can be
                        finalized: 0 when one already can, null when none waits
  resolve               markets resolve() would accept now (for a person:
                        the job never resolves)
  overdue               closed more than OVERDUE_HOURS ago and not settled
  cancelRisk            unsettled, no reading on chain, and cancel() opens
                        within CANCEL_RISK_HOURS (or is already open)
  unsettleable          closed markets on a daylight-saving changeover day,
                        which never get a metric file (shared/metrics.md)
  fileDrift             a committed file whose value or sourceHash differs
                        from the chain (the 9 Oct symptom)
  outOfRange            a reading outside RANGE_MIN_CENTS..RANGE_MAX_CENTS;
                        the job holds finalizing for a person
  lastMarketDay         the latest market day in the ledger
  balances, lowGas      OKB of the reporter, and of the settler when
                        shared/addresses.json names one
  oracleVerified        the oracle passed chain_guard.oracle_identity(): it
                        is the pinned GridOracleV2 (bytecode hash, reporter,
                        guardian, owner); daily_settle.sh --chain sends
                        nothing otherwise (daily-settle spec §13.2, §14)
  oracleIdentity        why it did not pass, when it did not
  unverifiedMarkets     ledger rows left out of every plan: not in
                        shared/addresses.json with the same terms, not listed
                        by a pinned factory, or the contract's own oracle,
                        metric, day, strike or close disagree (an alert)

Inputs are the committed files only (git show HEAD:...), never the working
tree, and a run refuses when a tracked data path it reads is dirty.

Usage:
  python scripts/settle_due.py              # readable report
  python scripts/settle_due.py --check      # exit 3 if any alert holds
  python scripts/settle_due.py --get secondsToFinalizable
  python scripts/settle_due.py --json logs/plan.json

Exit codes: 0 fine, 2 the chain or files couldn't be read, 3 (--check only)
an alert condition holds.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from hexbytes import HexBytes  # noqa: E402
from web3 import Web3  # noqa: E402

import resolve_markets as rm  # noqa: E402
from chain_guard import OracleIdentityError, load_pins, oracle_identity  # noqa: E402
from create_markets import RPC_COURTESY_SLEEP, load_abi, load_addresses  # noqa: E402
from publish import (  # noqa: E402
    DEFAULT_RPC_URL,
    PublisherError,
    load_json,
    make_web3,
    normalize_hash,
)

METRICS_DIR = ROOT / "data" / "metrics"
MARKET_LEDGER = ROOT / "data" / "market-ledger.json"
ADDRESSES_PATH = ROOT / "shared" / "addresses.json"

# The metric the daily refresh fetches and every live market settles on.
DAILY_METRIC = "ERCOT_HBNORTH_DA_AVG"

LOOKBACK_DAYS = 30
# Daily readings published per run at most, oldest first (publish.py --limit 7).
MAX_DAILY_PUBLISH = 7
OVERDUE_HOURS = 12
CANCEL_RISK_HOURS = 48
# A published value outside this band is held before finalizing: once final
# it can never be corrected, and a market pays out on it.
RANGE_MIN_CENTS = -5_000      # -$50/MWh
RANGE_MAX_CENTS = 100_000     # $1,000/MWh
LOW_GAS_WEI = 5 * 10**15      # 0.005 OKB

ALERT_FIELDS = ("overdue", "cancelRisk", "unsettleable", "fileDrift",
                "outOfRange", "lowGas", "unverifiedMarkets")

# The tracked inputs this script reads; a run refuses when any is dirty.
INPUT_PATHS = ("data/metrics", "data/market-ledger.json", "shared/addresses.json")

CENTRAL = ZoneInfo("America/Chicago")


@dataclass
class Market:
    """One market-ledger row plus its settlement state at the pinned block."""
    address: str
    metric_id: str
    day_key: int
    threshold: int
    resolve_after: int
    dispute_window: int     # the market's own: cancel() opens at resolveAfter + this
    resolved: bool
    cancelled: bool


@dataclass
class Reading:
    """A GridOracle reading at the pinned block. `final` is isFinal(), the
    flag resolve() checks."""
    value: int
    source_hash: str
    published_at: int
    final: bool


def day_key(day: date) -> int:
    return int(day.strftime("%Y%m%d"))


def day_of(key: int) -> date:
    return datetime.strptime(str(key), "%Y%m%d").date()


def day_end_utc(day: date) -> int:
    """The UTC instant a Central market day ends (its next local midnight)."""
    nxt = day + timedelta(days=1)
    return int(datetime(nxt.year, nxt.month, nxt.day, tzinfo=CENTRAL).timestamp())


def is_dst_changeover(day: date) -> bool:
    """A Central market day that is 23 or 25 hours long. Its hourly data fails
    the completeness check, so no metric file is ever written for it."""
    start = datetime(day.year, day.month, day.day, tzinfo=CENTRAL)
    nxt = day + timedelta(days=1)
    end = datetime(nxt.year, nxt.month, nxt.day, tzinfo=CENTRAL)
    return end.astimezone(timezone.utc) - start.astimezone(timezone.utc) != timedelta(hours=24)


def plan(markets: list[Market], readings: dict[tuple[str, int], Reading],
         files: dict[tuple[str, int], dict[str, Any]], now: int, oracle_window: int,
         last_market_day: int | None, balances: dict[str, int] | None = None,
         unverified: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Everything the job and the alerts need, from one consistent snapshot.
    Pure: no chain or file access, so every rule here is unit-tested."""
    today = datetime.fromtimestamp(now, timezone.utc).date()
    unsettled = [m for m in markets if not m.resolved and not m.cancelled]
    closed = [m for m in unsettled if now >= m.resolve_after]
    unsettleable = [m for m in closed if is_dst_changeover(day_of(m.day_key))]
    settleable = [m for m in closed if m not in unsettleable]

    def key(m: Market) -> tuple[str, int]:
        return (m.metric_id, m.day_key)

    missing_today = (not is_dst_changeover(today)
                     and (DAILY_METRIC, day_key(today)) not in files)
    missing_closed = [m for m in settleable if key(m) not in files]

    # The daily reading is published for its own sake, market or not, once the
    # day is over: every day after the latest one on chain, never a backfill.
    # An open YES/NO market never adds a day to this (spec section 15): its
    # day is published only when the daily rule picks it, otherwise it shows
    # in unpublishedBefore and the market alerts, for a person.
    on_chain = [k[1] for k in readings if k[0] == DAILY_METRIC]
    latest = max(on_chain) if on_chain else None
    ended = sorted(k for k in files
                   if k[0] == DAILY_METRIC and k not in readings
                   and not is_dst_changeover(day_of(k[1]))
                   and now >= day_end_utc(day_of(k[1])))
    # With no daily reading on chain in the window there is no safe starting
    # point: nothing is published and every ended day is left for a person.
    daily = [k for k in ended if latest is not None and k[1] > latest][:MAX_DAILY_PUBLISH]
    unpublished_before = [k for k in ended if latest is None or k[1] < latest]
    publish = daily

    waiting = {k: r for k, r in readings.items() if r.published_at and not r.final}
    finalize = sorted(k for k, r in waiting.items() if now >= r.published_at + oracle_window)
    seconds = (min(max(0, r.published_at + oracle_window - now) for r in waiting.values())
               if waiting else None)

    resolve = [m.address for m in settleable
               if key(m) in readings and readings[key(m)].final]
    overdue = [m for m in closed if now - m.resolve_after > OVERDUE_HOURS * 3600]
    cancel_risk = [m for m in unsettled
                   if m.dispute_window > 0 and key(m) not in readings
                   and now >= m.resolve_after + m.dispute_window - CANCEL_RISK_HOURS * 3600]

    drift = []
    for k in sorted(set(files) & set(readings)):
        f, r = files[k], readings[k]
        if int(f.get("value", r.value)) != r.value or normalize_hash(f.get("sourceHash")) != r.source_hash:
            drift.append({"metricId": k[0], "dayKey": k[1], "fileValue": f.get("value"),
                          "chainValue": r.value, "fileHash": normalize_hash(f.get("sourceHash")),
                          "chainHash": r.source_hash})
    out_of_range = [{"metricId": k[0], "dayKey": k[1], "value": r.value}
                    for k, r in sorted(readings.items())
                    if not RANGE_MIN_CENTS <= r.value <= RANGE_MAX_CENTS]

    balances = balances or {}
    low_gas = sorted(label for label, wei in balances.items() if wei < LOW_GAS_WEI)

    def daykeys(keys):
        return sorted({k[1] for k in keys})

    def market_rows(ms):
        return [{"address": m.address, "metricId": m.metric_id, "dayKey": m.day_key,
                 "threshold": m.threshold, "resolveAfter": m.resolve_after,
                 "cancellableAt": m.resolve_after + m.dispute_window} for m in ms]

    result: dict[str, Any] = {
        "chainTime": now,
        "today": day_key(today),
        "fetchNeeded": bool(missing_today or missing_closed),
        "publish": [{"metricId": k[0], "dayKey": k[1]} for k in publish],
        "publishStart": daykeys(publish)[0] if publish else None,
        "publishEnd": daykeys(publish)[-1] if publish else None,
        "unpublishedBefore": [{"metricId": k[0], "dayKey": k[1]} for k in unpublished_before],
        "finalize": [{"metricId": k[0], "dayKey": k[1]} for k in finalize],
        "finalizeStart": daykeys(finalize)[0] if finalize else None,
        "secondsToFinalizable": seconds,
        "resolve": resolve,
        "overdue": market_rows(overdue),
        "cancelRisk": market_rows(cancel_risk),
        "unsettleable": market_rows(unsettleable),
        "fileDrift": drift,
        "outOfRange": out_of_range,
        "lastMarketDay": last_market_day,
        "balances": {label: str(wei) for label, wei in balances.items()},
        "lowGas": low_gas,
        "unverifiedMarkets": list(unverified or []),
    }
    result["alerts"] = [name for name in ALERT_FIELDS if result[name]]
    return result


# ---------------------------------------------------------------- reading state

def git(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True, text=True)


def refuse_dirty_inputs() -> None:
    """The plan must describe what is committed: a fetch that failed half-way,
    or any hand edit, must not steer a chain step."""
    status = git("status", "--porcelain", "--untracked-files=all", "--", *INPUT_PATHS)
    if status.returncode != 0:
        raise PublisherError(f"git status failed: {status.stderr.strip()}")
    if status.stdout.strip():
        raise PublisherError("uncommitted changes in the plan's inputs, refusing to plan from them:\n"
                             + status.stdout.rstrip())


def committed_json(relative: str) -> Any | None:
    """A file's JSON at HEAD, or None when HEAD has no such file."""
    shown = git("show", f"HEAD:{relative}")
    if shown.returncode != 0:
        if "does not exist" in shown.stderr or "exists on disk, but not in" in shown.stderr:
            return None
        raise PublisherError(f"git show HEAD:{relative} failed: {shown.stderr.strip()}")
    try:
        return json.loads(shown.stdout)
    except json.JSONDecodeError as exc:
        raise PublisherError(f"Invalid JSON in HEAD:{relative}: {exc}") from exc


def load_files(keys: set[tuple[str, int]]) -> dict[tuple[str, int], dict[str, Any]]:
    """The committed metric file for each (metricId, dayKey), when it exists."""
    found = {}
    for metric_id, key in keys:
        record = committed_json(f"data/metrics/{metric_id}__{day_of(key).isoformat()}.json")
        if record is not None:
            found[(metric_id, key)] = {"value": record.get("value"),
                                       "sourceHash": record.get("sourceHash")}
    return found


def verify_market(row: dict[str, Any], listed: dict[str, dict[str, Any]], on_factory: set[str],
                  chain: dict[str, Any] | None, oracle: str, metric_hashes: dict[str, str]) -> str | None:
    """Why a market-ledger row is not a market the job may act on, or None.
    `chain` is the contract's own view (None when it was not read: settled).
    Pure, so every rule is unit-tested."""
    try:
        address = Web3.to_checksum_address(row["market"])
    except (KeyError, TypeError, ValueError):
        return "not an address"
    entry = listed.get(address)
    if entry is None:
        return "not in shared/addresses.json"
    for field in ("metricId", "dayKey", "threshold", "resolveAfter"):
        if str(entry.get(field)) != str(row.get(field)):
            return f"{field} differs from shared/addresses.json"
    if address not in on_factory:
        return "not listed by a pinned MarketFactory"
    if row.get("metricId") not in metric_hashes.values():
        return "metricId is not pinned"
    if chain is None:
        return None
    if Web3.to_checksum_address(chain["oracle"]) != oracle:
        return f"its oracle() is {chain['oracle']}, not the pinned {oracle}"
    if metric_hashes.get(chain["metricId"]) != row.get("metricId"):
        return "its metricId() differs from the ledger"
    for field in ("dayKey", "threshold", "resolveAfter", "disputeWindow"):
        if int(chain[field]) != int(row[field]):
            return f"its {field}() differs from the ledger"
    return None


def gather(w3: Web3, block: int, now: int) -> dict[str, Any]:
    """Read every input plan() needs, pinned to `block`."""
    refuse_dirty_inputs()
    addresses = load_addresses()   # also checks the core addresses against shared/pins.json
    pins = load_pins()
    config = committed_json("shared/addresses.json") or {}
    ledger = committed_json("data/market-ledger.json") or {}
    rows = [row for row in ledger.values() if isinstance(row, dict) and "market" in row]
    today = datetime.fromtimestamp(now, timezone.utc).date()
    cutoff = day_key(today - timedelta(days=LOOKBACK_DAYS))

    oracle = w3.eth.contract(address=addresses["oracle"], abi=load_abi("GridOracle"))
    market_abi = load_abi("BinaryMarket")
    factory_abi = load_abi("MarketFactory")
    oracle_window = int(rm.pinned_call(oracle.functions.disputeWindow(), block))

    listed = {}
    for entry in config.get("markets", []) or []:
        try:
            listed[Web3.to_checksum_address(entry["market"])] = entry
        except (KeyError, TypeError, ValueError):
            continue
    on_factory: set[str] = set()
    for factory_address in (pins.factory, *pins.legacy_factories):
        factory = w3.eth.contract(address=factory_address, abi=factory_abi)
        on_factory |= {Web3.to_checksum_address(a)
                       for a in rm.pinned_call(factory.functions.getMarkets(), block)}
    metric_hashes = pins.metric_hashes()

    markets, unverified = [], []
    for row in rows:
        if int(row["dayKey"]) < cutoff:
            continue
        reason = verify_market(row, listed, on_factory, None, addresses["oracle"], metric_hashes)
        if reason:
            unverified.append({"market": str(row.get("market")), "dayKey": row.get("dayKey"), "reason": reason})
            continue
        address = Web3.to_checksum_address(row["market"])
        contract = w3.eth.contract(address=address, abi=market_abi)
        resolved = bool(rm.pinned_call(contract.functions.resolved(), block))
        cancelled = bool(rm.pinned_call(contract.functions.cancelled(), block))
        if not resolved and not cancelled:
            # Only a market a chain step could act on is read in full.
            chain = {"oracle": rm.pinned_call(contract.functions.oracle(), block),
                     "metricId": HexBytes(rm.pinned_call(contract.functions.metricId(), block)).hex().removeprefix("0x"),
                     **{f: rm.pinned_call(getattr(contract.functions, f)(), block)
                        for f in ("dayKey", "threshold", "resolveAfter", "disputeWindow")}}
            reason = verify_market(row, listed, on_factory, chain, addresses["oracle"], metric_hashes)
            if reason:
                unverified.append({"market": address, "dayKey": row.get("dayKey"), "reason": reason})
                continue
        markets.append(Market(
            address=address,
            metric_id=row["metricId"],
            day_key=int(row["dayKey"]),
            threshold=int(row["threshold"]),
            resolve_after=int(row["resolveAfter"]),
            dispute_window=int(row["disputeWindow"]),
            resolved=resolved,
            cancelled=cancelled,
        ))
        time.sleep(RPC_COURTESY_SLEEP)

    # Every market day, plus every daily-metric day in the window, so a
    # reading published for a day without markets still gets finalized.
    keys = {(m.metric_id, m.day_key) for m in markets}
    keys |= {(DAILY_METRIC, day_key(today - timedelta(days=i))) for i in range(LOOKBACK_DAYS + 1)}
    files = load_files(keys)
    readings = {}
    for metric_id, key in sorted(keys):
        if (metric_id, key) not in files and not any(
                (m.metric_id, m.day_key) == (metric_id, key) for m in markets):
            continue
        metric_hash = Web3.keccak(text=metric_id)
        raw = rm.pinned_call(oracle.functions.getReading(metric_hash, key), block)
        time.sleep(RPC_COURTESY_SLEEP)
        if int(raw[6]) == 0:
            continue
        readings[(metric_id, key)] = Reading(
            value=int(raw[4]),
            source_hash=normalize_hash(HexBytes(raw[5]).hex()),
            published_at=int(raw[6]),
            final=bool(rm.pinned_call(oracle.functions.isFinal(metric_hash, key), block)),
        )
        time.sleep(RPC_COURTESY_SLEEP)

    # Only the pinned GridOracleV2, proven by bytecode hash and its role
    # addresses, may be sent to (chain_guard.oracle_identity). Any failure is no.
    try:
        oracle_identity(w3, addresses["oracle"], pins, block)
        verified, identity_error = True, None
    except OracleIdentityError as exc:
        verified, identity_error = False, str(exc)

    balances = {}
    for label in ("reporter", "settler"):
        if config.get(label):
            balances[label] = int(w3.eth.get_balance(
                Web3.to_checksum_address(config[label]), block_identifier=block))

    daily = [int(r["dayKey"]) for r in rows if r.get("metricId") == DAILY_METRIC]
    return {"markets": markets, "readings": readings, "files": files,
            "oracle_window": oracle_window, "last_market_day": max(daily) if daily else None,
            "balances": balances, "oracle_verified": verified, "oracle_identity_error": identity_error,
            "unverified": unverified}


# ---------------------------------------------------------------- output

def field_text(value: Any) -> str:
    """One field as plain text for the shell: no jq needed."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, list):
        return " ".join(str(item.get("dayKey", item)) if isinstance(item, dict) else str(item)
                        for item in value)
    return str(value)


def render(result: dict[str, Any]) -> str:
    def days(items):
        return ", ".join(str(i["dayKey"]) for i in items) or "none"

    when = datetime.fromtimestamp(result["chainTime"], timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    lines = [
        f"GRIDFLEX settle plan at chain time {when}",
        f"  fetch needed:      {field_text(result['fetchNeeded'])}",
        f"  to publish:        {days(result['publish'])}",
        f"  not backfilled:    {days(result['unpublishedBefore'])}",
        f"  to finalize now:   {days(result['finalize'])}",
        f"  next finalizable:  {result['secondsToFinalizable'] if result['secondsToFinalizable'] is not None else '-'} s",
        f"  to resolve:        {len(result['resolve'])} market(s), by hand",
        f"  last market day:   {result['lastMarketDay'] or 'none'}",
        "  oracle:            " + ("the pinned GridOracleV2, identity verified" if result.get("oracleVerified")
                                  else "not a verified GridOracleV2: the job sends it nothing"),
    ]
    for label, wei in result["balances"].items():
        lines.append(f"  {label} balance:  {Web3.from_wei(int(wei), 'ether'):.4f} OKB")
    if result["alerts"]:
        lines.append("ALERTS:")
        labels = {
            "overdue": f"{len(result['overdue'])} market(s) closed over {OVERDUE_HOURS}h ago and not settled: "
                       f"{days(result['overdue'])}",
            "cancelRisk": f"{len(result['cancelRisk'])} market(s) with no reading and cancel() open or "
                          f"within {CANCEL_RISK_HOURS}h: {days(result['cancelRisk'])}",
            "unsettleable": f"daylight-saving changeover day(s) can't settle: {days(result['unsettleable'])}",
            "fileDrift": f"committed file differs from the chain: {days(result['fileDrift'])}",
            "outOfRange": f"reading outside -$50..$1,000/MWh, finalizing held: {days(result['outOfRange'])}",
            "lowGas": f"below 0.005 OKB: {', '.join(result['lowGas'])}",
            "unverifiedMarkets": f"{len(result['unverifiedMarkets'])} ledger market(s) left out, not verified: "
                                 + "; ".join(f"{m['market']} ({m['reason']})" for m in result["unverifiedMarkets"]),
        }
        lines += [f"  - {labels[name]}" for name in result["alerts"]]
    else:
        lines.append("No alerts.")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--check", action="store_true", help="exit 3 if any alert condition holds")
    parser.add_argument("--get", metavar="FIELD", help="print one field and exit")
    parser.add_argument("--json", metavar="PATH", help="also write the whole plan as JSON")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        w3 = make_web3(os.environ.get("XLAYER_RPC_URL", DEFAULT_RPC_URL))
        rm.chain_guard(w3)
        block, now = rm.chain_snapshot(w3)
        state = gather(w3, block, now)
    except (PublisherError, OSError, ValueError, KeyError) as exc:
        print(f"settle_due: could not read the chain or files: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:  # RPC errors arrive as many types
        print(f"settle_due: could not read the chain ({type(exc).__name__}): {exc}", file=sys.stderr)
        return 2
    result = plan(state["markets"], state["readings"], state["files"], now,
                  state["oracle_window"], state["last_market_day"], state["balances"], state["unverified"])
    result["oracleVerified"] = state["oracle_verified"]
    result["oracleIdentity"] = state["oracle_identity_error"]
    if args.json:
        path = Path(args.json)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    if args.get:
        if args.get not in result:
            print(f"settle_due: no field {args.get!r}; fields: {', '.join(result)}", file=sys.stderr)
            return 2
        print(field_text(result[args.get]))
        return 0
    print(render(result))
    return 3 if args.check and result["alerts"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
