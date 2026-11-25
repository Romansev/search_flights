"""Post-processing for normalized flight options: dedup, score, filter, tops."""

from __future__ import annotations

import copy
from datetime import date
from typing import Any


def find_window_for_departure(
    departure_date: str, windows: list[str]
) -> str | None:
    for window in windows:
        if ":" not in window:
            continue
        start_raw, end_raw = window.split(":", 1)
        try:
            start = date.fromisoformat(start_raw)
            end = date.fromisoformat(end_raw)
            departure = date.fromisoformat(departure_date)
        except ValueError:
            continue
        if start <= departure <= end:
            return window
    return None


def enrich_options_with_window(
    options: list[dict[str, Any]], windows: list[str]
) -> None:
    for option in options:
        if option.get("window"):
            continue
        window = find_window_for_departure(option.get("departure_date", ""), windows)
        if window:
            option["window"] = window


def dedup_signature(option: dict[str, Any]) -> tuple[Any, ...]:
    return (
        option.get("destination"),
        option.get("departure_date"),
        option.get("return_date"),
        option.get("price"),
        tuple(option.get("airlines") or []),
        tuple(option.get("outbound_transfers") or []),
        tuple(option.get("inbound_transfers") or []),
        option.get("segments_count"),
        option.get("duration_minutes"),
        option.get("baggage_included"),
        option.get("airport_change"),
        option.get("self_transfer"),
    )


def deduplicate_options(
    options: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    seen: set[tuple[Any, ...]] = set()
    unique: list[dict[str, Any]] = []
    before_count = len(options)

    for option in options:
        signature = dedup_signature(option)
        if signature in seen:
            continue
        seen.add(signature)
        unique.append(option)

    after_count = len(unique)
    stats = {
        "before_count": before_count,
        "after_count": after_count,
        "removed_count": before_count - after_count,
    }
    return unique, stats


def compute_quality_flags(option: dict[str, Any]) -> dict[str, bool]:
    duration = option.get("duration_minutes")
    transfers = option.get("total_transfers_count")
    if transfers is None:
        transfers = len(option.get("outbound_transfers") or []) + len(
            option.get("inbound_transfers") or []
        )

    baggage = option.get("baggage_included")
    self_transfer = option.get("self_transfer")
    airport_change = option.get("airport_change")

    incomplete = (
        option.get("price") is None
        or duration is None
        or option.get("segments_count") in (None, 0)
    )

    return {
        "very_long_duration": duration is not None and duration > 24 * 60,
        "too_many_transfers": transfers > 2,
        "no_baggage": baggage is False,
        "unknown_baggage": baggage is None,
        "self_transfer_risk": self_transfer is True,
        "airport_change_risk": airport_change is True,
        "incomplete_data": incomplete,
    }


def compute_score(option: dict[str, Any]) -> tuple[int | None, list[str]]:
    price = option.get("price")
    if price is None:
        return None, ["missing price: cannot rank"]

    score = int(price)
    reasons: list[str] = []

    transfers = option.get("total_transfers_count")
    if transfers is None:
        transfers = len(option.get("outbound_transfers") or []) + len(
            option.get("inbound_transfers") or []
        )
    if transfers:
        penalty = transfers * 5000
        score += penalty
        reasons.append(f"{transfers} transfer(s): +{penalty}")

    baggage = option.get("baggage_included")
    if baggage is False:
        score += 10000
        reasons.append("no baggage: +10000")
    elif baggage is None:
        score += 3000
        reasons.append("baggage unknown: +3000")

    self_transfer = option.get("self_transfer")
    if self_transfer is True:
        score += 15000
        reasons.append("self_transfer: +15000")
    elif self_transfer is None:
        score += 3000
        reasons.append("self_transfer unknown: +3000")

    airport_change = option.get("airport_change")
    if airport_change is True:
        score += 20000
        reasons.append("airport_change: +20000")
    elif airport_change is None:
        score += 2000
        reasons.append("airport_change unknown: +2000")

    duration = option.get("duration_minutes")
    if duration is not None:
        if duration > 36 * 60:
            score += 20000
            reasons.append("duration > 36h: +20000")
        if duration > 24 * 60:
            score += 12000
            reasons.append("duration > 24h: +12000")
        if duration > 18 * 60:
            score += 7000
            reasons.append("duration > 18h: +7000")

    return score, reasons


def annotate_option(option: dict[str, Any]) -> dict[str, Any]:
    enriched = copy.deepcopy(option)
    score, score_reasons = compute_score(enriched)
    enriched["score"] = score
    enriched["score_reasons"] = score_reasons
    enriched["quality_flags"] = compute_quality_flags(enriched)
    return enriched


def has_airport_change_alternatives(options: list[dict[str, Any]]) -> bool:
    return any(option.get("airport_change") is False for option in options)


def discard_reason(
    option: dict[str, Any],
    *,
    max_duration_minutes: int,
    require_price: bool,
    airport_change_alternatives_exist: bool,
) -> str | None:
    if require_price and option.get("price") is None:
        return "no_price"

    duration = option.get("duration_minutes")
    if duration is not None and duration > max_duration_minutes:
        return "too_long_duration"

    if option.get("airport_change") is True and airport_change_alternatives_exist:
        return "airport_change_with_alternatives"

    return None


def filter_options(
    options: list[dict[str, Any]],
    *,
    max_duration_hours: int,
    require_price: bool,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    max_duration_minutes = max_duration_hours * 60
    airport_change_alternatives_exist = has_airport_change_alternatives(options)

    ranked: list[dict[str, Any]] = []
    discarded_samples: list[dict[str, Any]] = []
    by_reason: dict[str, int] = {}
    by_destination: dict[str, dict[str, Any]] = {}

    for option in options:
        reason = discard_reason(
            option,
            max_duration_minutes=max_duration_minutes,
            require_price=require_price,
            airport_change_alternatives_exist=airport_change_alternatives_exist,
        )
        if reason:
            by_reason[reason] = by_reason.get(reason, 0) + 1
            destination = str(option.get("destination") or "-")
            destination_summary = by_destination.setdefault(
                destination, {"total_discarded": 0, "by_reason": {}}
            )
            destination_summary["total_discarded"] += 1
            destination_reasons = destination_summary["by_reason"]
            destination_reasons[reason] = destination_reasons.get(reason, 0) + 1
            if len(discarded_samples) < 5:
                discarded_samples.append(
                    {
                        "origin": option.get("origin"),
                        "destination": option.get("destination"),
                        "departure_date": option.get("departure_date"),
                        "return_date": option.get("return_date"),
                        "price": option.get("price"),
                        "reason": reason,
                    }
                )
            continue

        if option.get("price") is None:
            continue

        ranked.append(annotate_option(option))

    summary = {
        "total_discarded": sum(by_reason.values()),
        "by_reason": by_reason,
        "by_destination": by_destination,
        "sample_reasons": discarded_samples,
    }
    return ranked, summary


def count_by_destination(options: list[dict[str, Any]]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for option in options:
        destination = str(option.get("destination") or "-")
        counts[destination] = counts.get(destination, 0) + 1
    return counts


def build_destination_stats(
    *,
    deduped: list[dict[str, Any]],
    ranked: list[dict[str, Any]],
    discarded_summary: dict[str, Any],
    destinations: list[str] | None,
) -> dict[str, Any]:
    deduped_counts = count_by_destination(deduped)
    ranked_counts = count_by_destination(ranked)
    discarded = discarded_summary.get("by_destination") or {}
    destination_order = destinations or sorted(
        set(deduped_counts) | set(ranked_counts) | set(discarded)
    )

    stats: dict[str, Any] = {}
    for destination in destination_order:
        stats[destination] = {
            "deduplicated_options_count": deduped_counts.get(destination, 0),
            "ranked_options_count": ranked_counts.get(destination, 0),
            "discarded": discarded.get(
                destination, {"total_discarded": 0, "by_reason": {}}
            ),
        }
    return stats


def top_n_by_key(
    options: list[dict[str, Any]],
    key: str,
    limit: int,
    *,
    reverse: bool = False,
) -> list[dict[str, Any]]:
    valid = [option for option in options if option.get(key) is not None]
    return sorted(valid, key=lambda item: item[key], reverse=reverse)[:limit]


def build_tops(
    ranked: list[dict[str, Any]],
    *,
    top_limit: int,
    destinations: list[str] | None = None,
    windows: list[str] | None = None,
) -> dict[str, Any]:
    tops: dict[str, Any] = {
        "top_by_price": top_n_by_key(ranked, "price", top_limit),
        "top_by_score": top_n_by_key(ranked, "score", top_limit),
        "best_by_destination": {},
        "cheapest_by_destination": {},
        "best_by_window": {},
    }

    if destinations:
        for destination in destinations:
            subset = [
                option
                for option in ranked
                if option.get("destination") == destination and option.get("score") is not None
            ]
            tops["best_by_destination"][destination] = top_n_by_key(
                subset, "score", 5
            )
            price_subset = [
                option
                for option in ranked
                if option.get("destination") == destination and option.get("price") is not None
            ]
            tops["cheapest_by_destination"][destination] = top_n_by_key(
                price_subset, "price", 5
            )

    if windows:
        for window in windows:
            subset = [
                option
                for option in ranked
                if option.get("window") == window and option.get("score") is not None
            ]
            tops["best_by_window"][window] = top_n_by_key(subset, "score", 5)

    return tops


def post_process_options(
    raw_options: list[dict[str, Any]],
    *,
    max_transfers: int,
    max_duration_hours: int,
    require_price: bool,
    top_limit: int,
    destinations: list[str] | None = None,
    windows: list[str] | None = None,
) -> dict[str, Any]:
    if windows:
        enrich_options_with_window(raw_options, windows)

    deduped, dedup_stats = deduplicate_options(raw_options)
    ranked, discarded_summary = filter_options(
        deduped,
        max_duration_hours=max_duration_hours,
        require_price=require_price,
    )
    tops = build_tops(
        ranked,
        top_limit=top_limit,
        destinations=destinations,
        windows=windows,
    )
    destination_stats = build_destination_stats(
        deduped=deduped,
        ranked=ranked,
        discarded_summary=discarded_summary,
        destinations=destinations,
    )

    missing_price_count = sum(1 for option in deduped if option.get("price") is None)
    warnings: list[str] = []
    if missing_price_count:
        warnings.append(
            f"{missing_price_count} deduplicated option(s) have no price and were excluded from ranking."
        )

    return {
        "raw_options_count": len(raw_options),
        "deduplication": dedup_stats,
        "deduplicated_options": deduped,
        "ranked_options_count": len(ranked),
        "destination_stats": destination_stats,
        "discarded_options_summary": discarded_summary,
        "warnings": warnings,
        **tops,
    }


def post_process_single(raw_options: list[dict[str, Any]], args: Any) -> dict[str, Any]:
    result = post_process_options(
        raw_options,
        max_transfers=args.max_transfers,
        max_duration_hours=args.max_duration_hours,
        require_price=args.require_price,
        top_limit=args.top_limit,
    )
    annotated = [
        annotate_option(option)
        for option in result["deduplicated_options"]
    ]
    return {
        "options": annotated,
        "deduplication": result["deduplication"],
        "top_by_price": result["top_by_price"],
        "top_by_score": result["top_by_score"],
        "discarded_options_summary": result["discarded_options_summary"],
        "warnings": result["warnings"],
        "ranked_options_count": result["ranked_options_count"],
        "raw_options_count": result["raw_options_count"],
        "deduplicated_options_count": result["deduplication"]["after_count"],
    }
