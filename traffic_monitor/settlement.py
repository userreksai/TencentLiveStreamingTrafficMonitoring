"""Align package balances to Tencent's daily settlement automatically.

Tencent settles live traffic packages once per Beijing calendar day: each
settlement deducts the complete previous day (00:00-24:00, UTC+08:00) and the
current day is never included. The settlement clock time itself is not
published and is not needed here.

A settlement is detected when the official ``Used`` total of all packages
changes. The first increase is checked against local usage before leaving
the manual anchor ledger. After that every increase is accepted without a
tolerance: the watermark moves to 00:00 of the current Beijing day and the
official balance becomes the new base. A later partial/late update of the same day is applied
as a revision, so the estimate always follows Tencent's settled figures.

    package estimate = official Left at the watermark
                       - folded local usage after the watermark

Usage after the watermark is allocated chronologically: the package in use
first, then by expiry. A package may cover usage from 00:00 of its Beijing
purchase day, because packages bought before the next settlement take part in
it. Usage no eligible package can cover is reported as overflow, which Tencent
bills by volume unless a package is bought the same day.
"""

from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR

from .ledger import DEFAULT_RATIOS, calculate


BUCKET_SECONDS = 300
DAY = 86400
BEIJING_OFFSET = 8 * 3600
RETENTION_DAYS = 3
CANDIDATE_DAYS = (1, 2, 3)
INACTIVE_STATUSES = (2, 3, 5)  # expired, frozen, refunded


def day_start(timestamp):
    """Start of the Beijing calendar day containing ``timestamp``."""
    return (timestamp + BEIJING_OFFSET) // DAY * DAY - BEIJING_OFFSET


def new_state():
    return {"version": 1, "watermark": None, "base": None, "base_seen": None,
            "pending": None, "history": [], "buckets": {}}


def _used(item):
    return Decimal(item["total"]) - Decimal(item["left"])


def _used_total(packages):
    return sum((_used(item) for item in packages.values()), Decimal(0))


def _floor(value):
    return int(value.to_integral_value(rounding=ROUND_FLOOR))


def _ceil(value):
    return int(value.to_integral_value(rounding=ROUND_CEILING))


def _text(value):
    return format(value, "f")


def retention_start(state, now):
    start = day_start(now) - RETENTION_DAYS * DAY
    if state.get("watermark") is not None:
        start = min(start, state["watermark"])
    return start


def upsert(state, buckets, now):
    """Replace closed five-minute records by key, like the anchor ledger."""
    store = state["buckets"]
    for bucket in buckets:
        timestamp = int(bucket["time"])
        if timestamp + BUCKET_SECONDS > now:
            continue
        key = "%s|%s|%s" % (timestamp, bucket["service"], bucket["region"])
        store[key] = {"time": timestamp, "service": bucket["service"],
                      "region": bucket["region"], "bytes": str(int(bucket["bytes"]))}


def prune(state, now):
    keep = retention_start(state, now)
    state["buckets"] = {key: item for key, item in state["buckets"].items() if item["time"] >= keep}


def _dims(dimensions):
    return {(item["service"], item["region"]) for item in dimensions}


def covered(state, start, end, dimensions):
    """True when every expected dimension has a record for every interval."""
    if end <= start:
        return True
    present = {}
    for item in state["buckets"].values():
        if start <= item["time"] < end:
            present.setdefault((item["service"], item["region"]), set()).add(item["time"])
    expected = (end - start) // BUCKET_SECONDS
    return all(len(present.get(dimension, ())) == expected for dimension in _dims(dimensions))


def collection_start(state, now, end, lookback_seconds, dimensions):
    """Backfill the retention window once; afterwards use the normal lookback."""
    recent = end - lookback_seconds
    start = retention_start(state, now)
    if start < recent and not covered(state, start, recent, dimensions):
        return start
    return recent


def interval_usage(state, start, end, dimensions, ratios=DEFAULT_RATIOS):
    """Folded package deduction per five-minute interval in [start, end)."""
    wanted = _dims(dimensions)
    totals = {}
    for item in state["buckets"].values():
        timestamp = item["time"]
        dimension = (item["service"], item["region"])
        if start <= timestamp < end and dimension in wanted:
            amount = Decimal(item["bytes"]) * Decimal(ratios[item["service"]][item["region"]])
            totals[timestamp] = totals.get(timestamp, Decimal(0)) + amount
    return totals


def observe(state, known, now, dimensions, tolerance_percent=None):
    """Compare a complete official snapshot with the stored base.

    Returns an event dict whose ``status`` is bootstrap, unchanged, aligned,
    revised or pending. After the first alignment every official Used
    increase is accepted as is (Tencent is the source of truth), so pending
    only occurs before it; ``tolerance_percent`` applies to that first
    switch from the anchor ledger only.
    """
    current = {identifier: dict(item) for identifier, item in known.items()}
    if state.get("base") is None:
        state.update(base=current, base_seen=now, pending=None)
        return {"status": "bootstrap"}
    delta = _used_total(current) - _used_total(state["base"])
    if delta == 0:
        # Purchases, expiries and status changes without a settlement.
        state.update(base=current, base_seen=now, pending=None)
        return {"status": "unchanged"}
    boundary = day_start(now)
    watermark = state.get("watermark")
    if delta < 0 or (watermark is not None and boundary <= watermark):
        # A refund, correction or revision of an already settled day. The
        # official figure is authoritative and the covered range is unchanged.
        state.update(base=current, base_seen=now, pending=None)
        return {"status": "revised", "delta": delta}
    if watermark is None:
        return _first_alignment(state, current, delta, boundary, now, dimensions, tolerance_percent)
    # Once aligned, Tencent's daily settlement is authoritative: any increase
    # moves the watermark to 00:00 of the current Beijing day with no tolerance
    # check. The local figure is kept only for the log and history.
    local = None
    if covered(state, watermark, boundary, dimensions):
        local = sum(interval_usage(state, watermark, boundary, dimensions).values(), Decimal(0))
    overflow = not _funded(current, boundary)
    state["history"] = (state.get("history") or [])[-9:] + [{
        "watermark": boundary, "official": _text(delta),
        "local": None if local is None else _text(local),
        "overflow": overflow, "detected_at": now}]
    state.update(watermark=boundary, base=current, base_seen=now, pending=None)
    return {"status": "aligned", "watermark": boundary, "delta": delta, "local": local,
            "overflow": overflow}


def _funded(current, end):
    """Packages that could have paid for usage before ``end`` and still have quota."""
    return [item for item in current.values()
            if item["status"] not in INACTIVE_STATUSES and Decimal(item["left"]) > 0
            and (item.get("bought") is None or item["bought"] < end)]


def _first_alignment(state, current, delta, boundary, now, dimensions, tolerance_percent):
    """Switch from the manual anchor ledger only on a verified settlement.

    Until the first alignment an official Used change is not yet known to be
    a daily settlement, so it is still checked against the local usage of the
    last one to three Beijing days.
    """
    windows = [(boundary - days * DAY, boundary) for days in CANDIDATE_DAYS]
    tolerance = Decimal(str(tolerance_percent if tolerance_percent is not None else 3)) / 100
    checked = []
    for start, end in windows:
        if not covered(state, start, end, dimensions):
            checked.append({"start": start, "end": end, "local": None})
            continue
        local = sum(interval_usage(state, start, end, dimensions).values(), Decimal(0))
        checked.append({"start": start, "end": end, "local": _text(local)})
        matched = abs(delta - local) <= local * tolerance
        overflow = not _funded(current, end) and delta < local
        if matched or overflow:
            state["history"] = (state.get("history") or [])[-9:] + [{
                "watermark": end, "official": _text(delta), "local": _text(local),
                "overflow": overflow and not matched, "detected_at": now}]
            state.update(watermark=end, base=current, base_seen=now, pending=None)
            return {"status": "aligned", "watermark": end, "delta": delta, "local": local,
                    "overflow": overflow and not matched}
    pending = state.get("pending") or {"since": now}
    pending.update(delta=_text(delta), checked=checked, last_seen=now)
    state["pending"] = pending
    return {"status": "pending", "delta": delta, "checked": checked, "since": pending["since"]}


def _lots(state, known):
    watermark = state["watermark"]
    packages = dict(state["base"])
    for identifier, item in known.items():
        # A purchase seen while a settlement is still being verified has not
        # been settled into yet, provided its official usage is still zero.
        if identifier not in packages and _used(item) == 0:
            packages[identifier] = dict(item)
    lots = []
    for identifier, item in packages.items():
        status = known.get(identifier, item)["status"]
        if status in INACTIVE_STATUSES:
            continue
        expires = item.get("expires")
        cutoff = None if expires is None else expires // BUCKET_SECONDS * BUCKET_SECONDS
        if cutoff is not None and cutoff <= watermark:
            continue
        bought = item.get("bought")
        eligible = watermark if bought is None else max(watermark, day_start(bought))
        lots.append({"id": identifier, "status": status, "total": Decimal(item["total"]),
                     "remaining": Decimal(item["left"]), "consumed": Decimal(0),
                     "expired": Decimal(0), "eligible_from": eligible, "cutoff": cutoff,
                     "bought": bought, "expires": expires})
    lots.sort(key=lambda lot: (lot["status"] != 1,
                               lot["expires"] if lot["expires"] is not None else float("inf"),
                               lot["bought"] or 0, lot["id"]))
    return lots


def estimate(state, known, now, dimensions, safety_seconds, safety_factor):
    """Return a result compatible with ``ledger.calculate`` plus per-package lots."""
    watermark = state["watermark"]
    end = now // BUCKET_SECONDS * BUCKET_SECONDS
    lots = _lots(state, known)
    usage = interval_usage(state, watermark, end, dimensions)
    uncovered = Decimal(0)
    for timestamp in sorted(usage):
        amount = usage[timestamp]
        for lot in lots:
            if lot["remaining"] <= 0 or timestamp < lot["eligible_from"]:
                continue
            if lot["cutoff"] is not None and timestamp >= lot["cutoff"]:
                continue
            deducted = min(amount, lot["remaining"])
            lot["remaining"] -= deducted
            lot["consumed"] += deducted
            amount -= deducted
            if amount == 0:
                break
        uncovered += amount
    for lot in lots:
        if lot["cutoff"] is not None and lot["cutoff"] <= now:
            lot["expired"] += lot["remaining"]
            lot["remaining"] = Decimal(0)

    # Coverage, data lag and the timing reserve use the proven ledger logic.
    total = sum((lot["total"] for lot in lots), Decimal(0))
    balance = sum((lot["remaining"] + lot["consumed"] for lot in lots), Decimal(0))
    shadow = {"version": 1, "anchor_time": watermark,
              "total_bytes": str(max(1, _ceil(total))),
              "balance_bytes": str(min(_floor(balance), max(1, _ceil(total)))),
              "buckets": {key: item for key, item in state["buckets"].items()
                          if watermark <= item["time"] and item["time"] + BUCKET_SECONDS <= now
                          and (item["service"], item["region"]) in _dims(dimensions)}}
    result = calculate(shadow, now, safety_seconds=safety_seconds, safety_factor=safety_factor,
                       expected_dimensions=dimensions)
    remaining = sum((lot["remaining"] for lot in lots), Decimal(0))
    active = [lot for lot in lots if lot["remaining"] > 0]
    capacity = sum((lot["total"] for lot in active), Decimal(0))
    reserve = int(result["reserve_bytes"])
    safe = max(Decimal(0), remaining - reserve)
    denominator = capacity or Decimal(1)
    burn = Decimal(result["burn_rate_bytes_per_second"])
    runway = lambda amount: (_floor(amount / burn) if burn else (0 if amount == 0 else None))
    result.update(
        mode="settlement", settlement_watermark=watermark,
        consumed_bytes=str(_ceil(sum(usage.values(), Decimal(0)))),
        estimated_remaining_bytes=str(_floor(remaining)), safe_remaining_bytes=str(_floor(safe)),
        remaining_percent=_text(remaining * 100 / denominator),
        safe_percent=_text(safe * 100 / denominator),
        reserve_bytes=str(reserve), timing_reserve_bytes=str(reserve), uncovered_reserve_bytes="0",
        overrun_bytes=str(_ceil(uncovered)), active_capacity_bytes=str(_floor(capacity)),
        expired_bytes=str(_ceil(sum((lot["expired"] for lot in lots), Decimal(0)))),
        runway_seconds=runway(remaining), safe_runway_seconds=runway(safe),
        funding_lots=[{"id": lot["id"], "baseline": False, "active": lot["remaining"] > 0,
                       "status": lot["status"], "total_bytes": str(_floor(lot["total"])),
                       "remaining_bytes": str(_floor(lot["remaining"])),
                       "consumed_bytes": str(_ceil(lot["consumed"])),
                       "eligible_from": lot["eligible_from"], "bought": lot["bought"]}
                      for lot in lots],
    )
    return result
