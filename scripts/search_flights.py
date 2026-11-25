#!/usr/bin/env python3
"""Search flights via Sberbank Travel API and save normalized JSON."""

from __future__ import annotations

import argparse
import json
import os
import re
import socket
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, timedelta
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from dotenv import load_dotenv

from flight_postprocess import post_process_options, post_process_single
DEFAULT_RAW_PATH = PROJECT_ROOT / "data" / "raw" / "latest_raw.json"
DEFAULT_CLEAN_PATH = PROJECT_ROOT / "data" / "clean" / "latest_search.json"
DEFAULT_BULK_CLEAN_PATH = PROJECT_ROOT / "data" / "clean" / "latest_bulk_search.json"
DEFAULT_BULK_FULL_PATH = PROJECT_ROOT / "data" / "clean" / "latest_bulk_options_full.json"
DEFAULT_RAW_DIR = PROJECT_ROOT / "data" / "raw"
HTTP_RETRY_STATUS_CODES = {429}
HTTP_MAX_RETRIES = 3

MISSING_FIELD_WARNINGS = {
    "self_transfer": "API does not expose self-transfer flag; field set to null.",
}


class SearchFlightsError(Exception):
    """Base error for flight search script."""


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Search flights and save raw + normalized JSON."
    )
    parser.add_argument("--origin", required=True, help="IATA origin city code, e.g. MOW")
    parser.add_argument(
        "--destination",
        help="IATA destination city code for single search, e.g. ZNZ",
    )
    parser.add_argument(
        "--destinations",
        help="Comma-separated destination codes for bulk search, e.g. ZNZ,SEZ",
    )
    parser.add_argument(
        "--departure-date",
        help="Departure date YYYY-MM-DD (single search)",
    )
    parser.add_argument(
        "--return-date",
        default="",
        help="Return date YYYY-MM-DD (single search, empty for one-way)",
    )
    parser.add_argument(
        "--windows",
        help="Comma-separated date windows for bulk search, e.g. 2026-08-01:2026-08-12",
    )
    parser.add_argument(
        "--nights",
        help="Comma-separated trip lengths in nights for bulk search, e.g. 12,13,14",
    )
    parser.add_argument(
        "--output",
        default=None,
        help="Path for normalized JSON output",
    )
    parser.add_argument(
        "--raw-output",
        default=None,
        help="Path for raw API response JSON (single search only)",
    )
    parser.add_argument("--adults", type=int, default=1)
    parser.add_argument("--children", type=int, default=0)
    parser.add_argument("--infants", type=int, default=0)
    parser.add_argument("--cabin-class", default="Economy")
    parser.add_argument("--max-stop", type=int, default=2)
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print bulk search plan without calling API",
    )
    parser.add_argument(
        "--request-delay",
        type=float,
        default=0.3,
        help="Delay in seconds between starting bulk API requests (default: 0.3)",
    )
    parser.add_argument(
        "--concurrency",
        type=int,
        default=10,
        help="Number of parallel bulk API requests (default: 10)",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Limit number of bulk search combinations to execute",
    )
    parser.add_argument(
        "--max-transfers",
        type=int,
        default=2,
        help="Discard options with more transfers than this (default: 2)",
    )
    parser.add_argument(
        "--max-duration-hours",
        type=int,
        default=36,
        help="Discard options longer than this in hours (default: 36)",
    )
    parser.add_argument(
        "--require-price",
        type=lambda value: value.lower() in {"true", "1", "yes"},
        default=True,
        help="Discard options without price (default: true)",
    )
    parser.add_argument(
        "--top-limit",
        type=int,
        default=10,
        help="Number of options in top_by_price and top_by_score (default: 10)",
    )
    parser.add_argument(
        "--full-output",
        default=None,
        help="Path for full deduplicated bulk options JSON",
    )
    return parser.parse_args()


def validate_date(value: str, name: str) -> date:
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        raise SearchFlightsError(f"Invalid {name}: expected YYYY-MM-DD, got {value!r}")
    year, month, day = (int(part) for part in value.split("-"))
    try:
        return date(year, month, day)
    except ValueError as exc:
        raise SearchFlightsError(f"Invalid {name}: {value!r}") from exc


def parse_csv_codes(value: str, label: str) -> list[str]:
    codes = [item.strip().upper() for item in value.split(",") if item.strip()]
    if not codes:
        raise SearchFlightsError(f"No {label} provided")
    return codes


def parse_csv_ints(value: str, label: str) -> list[int]:
    items = [item.strip() for item in value.split(",") if item.strip()]
    if not items:
        raise SearchFlightsError(f"No {label} provided")
    result: list[int] = []
    for item in items:
        try:
            number = int(item)
        except ValueError as exc:
            raise SearchFlightsError(f"Invalid {label} value: {item!r}") from exc
        if number < 1:
            raise SearchFlightsError(f"{label} must be >= 1, got {number}")
        result.append(number)
    return result


def parse_windows(value: str) -> list[tuple[date, date, str]]:
    windows: list[tuple[date, date, str]] = []
    for raw_window in value.split(","):
        window = raw_window.strip()
        if not window:
            continue
        if ":" not in window:
            raise SearchFlightsError(
                f"Invalid window {window!r}: expected YYYY-MM-DD:YYYY-MM-DD"
            )
        start_raw, end_raw = window.split(":", 1)
        start = validate_date(start_raw.strip(), "window start")
        end = validate_date(end_raw.strip(), "window end")
        if end < start:
            raise SearchFlightsError(
                f"Invalid window {window!r}: end date is before start date"
            )
        windows.append((start, end, window))
    if not windows:
        raise SearchFlightsError("No windows provided")
    return windows


def iter_dates_in_window(start: date, end: date):
    current = start
    while current <= end:
        yield current
        current += timedelta(days=1)


def generate_search_combinations(
    origin: str,
    destinations: list[str],
    windows: list[tuple[date, date, str]],
    nights_list: list[int],
) -> list[dict[str, Any]]:
    combinations: list[dict[str, Any]] = []
    origin_code = origin.upper()

    for window_start, window_end, window_label in windows:
        for departure in iter_dates_in_window(window_start, window_end):
            for nights in nights_list:
                for destination in destinations:
                    return_day = departure + timedelta(days=nights)
                    combinations.append(
                        {
                            "origin": origin_code,
                            "destination": destination,
                            "departure_date": departure.isoformat(),
                            "return_date": return_day.isoformat(),
                            "nights": nights,
                            "window": window_label,
                        }
                    )
    return combinations


def count_departure_dates(windows: list[tuple[date, date, str]]) -> int:
    return sum(
        (window_end - window_start).days + 1
        for window_start, window_end, _ in windows
    )


def resolve_mode(args: argparse.Namespace) -> str:
    has_single = bool(args.destination)
    has_bulk = bool(args.destinations)

    if has_single and has_bulk:
        raise SearchFlightsError("Use either --destination or --destinations, not both")
    if not has_single and not has_bulk:
        raise SearchFlightsError("Provide --destination (single) or --destinations (bulk)")

    if has_single:
        if not args.departure_date:
            raise SearchFlightsError("--departure-date is required in single search mode")
        if args.windows or args.nights:
            raise SearchFlightsError("--windows and --nights are only for bulk search mode")
        if args.dry_run:
            raise SearchFlightsError("--dry-run is only supported in bulk search mode")
        return "single"

    if not args.windows or not args.nights:
        raise SearchFlightsError("--windows and --nights are required in bulk search mode")
    if args.departure_date or args.return_date:
        raise SearchFlightsError(
            "--departure-date and --return-date are only for single search mode"
        )
    return "bulk"


def load_config() -> tuple[str, str]:
    env_path = PROJECT_ROOT / ".env"
    if not env_path.exists():
        raise SearchFlightsError(
            f".env file not found at {env_path}. Copy .env.example to .env and set FLIGHT_API_TOKEN."
        )

    load_dotenv(env_path)

    base_url = os.getenv("FLIGHT_API_BASE_URL", "").strip()
    token = os.getenv("FLIGHT_API_TOKEN", "").strip()

    if not base_url:
        raise SearchFlightsError("FLIGHT_API_BASE_URL is not set in .env")
    if not token:
        raise SearchFlightsError("FLIGHT_API_TOKEN is not set in .env")

    return base_url, token


def build_request_body(
    origin: str,
    destination: str,
    departure_date: str,
    return_date: str = "",
    *,
    adults: int = 1,
    children: int = 0,
    infants: int = 0,
    cabin_class: str = "Economy",
    max_stop: int = 2,
) -> dict[str, Any]:
    if return_date:
        validate_date(return_date, "return date")
    validate_date(departure_date, "departure date")

    return {
        "from": origin.upper(),
        "to": destination.upper(),
        "departureDate": departure_date,
        "returnDate": return_date,
        "passengers": {
            "adult": adults,
            "child": children,
            "infant": infants,
        },
        "cabinClass": cabin_class,
        "maxStop": max_stop,
    }


def call_api(base_url: str, token: str, body: dict[str, Any]) -> dict[str, Any]:
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json, text/plain, */*",
        "Content-Type": "application/json",
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/149.0.0.0 Safari/537.36"
        ),
    }
    encoded_body = json.dumps(body).encode("utf-8")
    request = urllib.request.Request(
        base_url, data=encoded_body, headers=headers, method="POST"
    )

    for attempt in range(HTTP_MAX_RETRIES + 1):
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                status_code = response.getcode()
                raw_text = response.read().decode("utf-8")
            break
        except urllib.error.HTTPError as exc:
            snippet = exc.read().decode("utf-8", errors="replace")[:500]
            if exc.code in HTTP_RETRY_STATUS_CODES and attempt < HTTP_MAX_RETRIES:
                retry_after = exc.headers.get("Retry-After")
                try:
                    delay = float(retry_after) if retry_after else 2 * (attempt + 1)
                except ValueError:
                    delay = 2 * (attempt + 1)
                time.sleep(delay)
                continue
            if exc.code == 429:
                raise SearchFlightsError(
                    "API returned HTTP 429 Too Many Requests after retries. "
                    "Try lower --concurrency or higher --request-delay."
                ) from exc
            raise SearchFlightsError(f"API returned HTTP {exc.code}: {snippet}") from exc
        except (TimeoutError, socket.timeout) as exc:
            if attempt < HTTP_MAX_RETRIES:
                time.sleep(2 * (attempt + 1))
                continue
            raise SearchFlightsError("API request timed out after retries") from exc
        except urllib.error.URLError as exc:
            raise SearchFlightsError(f"API request failed: {exc.reason}") from exc
    else:
        raise SearchFlightsError("API request failed after retries")

    if status_code != 200:
        raise SearchFlightsError(f"API returned HTTP {status_code}: {raw_text[:500]}")

    try:
        payload = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise SearchFlightsError("API returned non-JSON response") from exc

    return payload


def validate_api_payload(payload: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise SearchFlightsError("Unexpected API JSON: root is not an object")

    http_status = payload.get("httpStatus")
    if http_status is not None and http_status != 200:
        messages = payload.get("messages", [])
        raise SearchFlightsError(f"API httpStatus={http_status}, messages={messages!r}")

    data = payload.get("data")
    if not isinstance(data, dict):
        raise SearchFlightsError("Unexpected API JSON: missing data object")

    prices = data.get("prices")
    if prices is None:
        raise SearchFlightsError("Unexpected API JSON: data.prices is missing")
    if not isinstance(prices, list):
        raise SearchFlightsError("Unexpected API JSON: data.prices is not a list")

    return data


def parse_flight_time_minutes(flight_time: str | None) -> int | None:
    if not flight_time:
        return None
    match = re.fullmatch(r"(\d{2}):(\d{2})", flight_time.strip())
    if not match:
        return None
    hours, minutes = int(match.group(1)), int(match.group(2))
    return hours * 60 + minutes


def collect_leg_transfers(segments: list[dict[str, Any]]) -> list[str]:
    if len(segments) <= 1:
        return []
    transfers: list[str] = []
    for index in range(len(segments) - 1):
        airport = segments[index].get("destination")
        if isinstance(airport, str) and airport:
            transfers.append(airport)
    return transfers


def detect_airport_change_in_leg(segments: list[dict[str, Any]]) -> bool:
    if len(segments) <= 1:
        return False
    for index in range(len(segments) - 1):
        arrival = segments[index].get("destination")
        departure = segments[index + 1].get("origin")
        if arrival != departure:
            return True
    return False


def extract_route_parts(
    legs: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    outbound_segments: list[dict[str, Any]] = []
    inbound_segments: list[dict[str, Any]] = []

    if legs:
        first_segments = legs[0].get("segments") or []
        if isinstance(first_segments, list):
            outbound_segments = first_segments
    if len(legs) > 1:
        second_segments = legs[1].get("segments") or []
        if isinstance(second_segments, list):
            inbound_segments = second_segments

    all_segments = outbound_segments + inbound_segments
    return outbound_segments, inbound_segments, all_segments


def collect_airlines(segments: list[dict[str, Any]]) -> list[str]:
    airlines: list[str] = []
    seen: set[str] = set()
    for segment in segments:
        for field in ("carrier", "operatingCarrier"):
            code = segment.get(field)
            if isinstance(code, str) and code and code not in seen:
                seen.add(code)
                airlines.append(code)
    return airlines


def baggage_included_from_value(value: Any) -> bool | None:
    if value is None:
        return None
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized == "yes":
            return True
        if normalized == "no":
            return False
    return None


def booking_url_from_key(key: Any) -> str | None:
    if isinstance(key, str) and key.startswith("http"):
        return key
    return None


def normalize_option(
    price_item: dict[str, Any],
    search_meta: dict[str, Any],
    index: int,
) -> dict[str, Any]:
    route = price_item.get("route") or {}
    legs = route.get("legs") or []
    if not isinstance(legs, list):
        legs = []

    outbound_segments, inbound_segments, all_segments = extract_route_parts(legs)
    outbound_transfers = collect_leg_transfers(outbound_segments)
    inbound_transfers = collect_leg_transfers(inbound_segments)
    total_transfers_count = len(outbound_transfers) + len(inbound_transfers)
    travel_time_legs = price_item.get("travelTimeLegs") or []
    duration_minutes: int | None = None
    if isinstance(travel_time_legs, list) and travel_time_legs:
        try:
            duration_minutes = sum(int(value) for value in travel_time_legs) // 60
        except (TypeError, ValueError):
            duration_minutes = None
    elif all_segments:
        segment_durations = [
            parse_flight_time_minutes(segment.get("flightTime"))
            for segment in all_segments
        ]
        if all(value is not None for value in segment_durations):
            duration_minutes = sum(
                value for value in segment_durations if value is not None
            )

    price_value = price_item.get("priceWithDiscount", price_item.get("price"))
    try:
        price_number = float(price_value) if price_value is not None else None
        if price_number is not None and price_number.is_integer():
            price_number = int(price_number)
    except (TypeError, ValueError):
        price_number = None

    option: dict[str, Any] = {
        "origin": search_meta["origin"],
        "destination": search_meta["destination"],
        "departure_date": search_meta["departure_date"],
        "return_date": search_meta["return_date"] or None,
        "price": price_number,
        "airlines": collect_airlines(all_segments),
        "segments_count": len(all_segments),
        "outbound_transfers": outbound_transfers,
        "inbound_transfers": inbound_transfers,
        "total_transfers_count": total_transfers_count,
        "transfers": outbound_transfers + inbound_transfers,
        "duration_minutes": duration_minutes,
        "baggage_included": baggage_included_from_value(price_item.get("baggage")),
        "self_transfer": None,
        "airport_change": (
            detect_airport_change_in_leg(outbound_segments)
            or detect_airport_change_in_leg(inbound_segments)
        ),
        "booking_url": booking_url_from_key(price_item.get("key")),
        "raw_ref": price_item.get("uuid") or f"price_index:{index}",
    }
    if "nights" in search_meta:
        option["nights"] = search_meta["nights"]
    if search_meta.get("window"):
        option["window"] = search_meta["window"]
    return option


def normalize_response(
    payload: dict[str, Any],
    request_body: dict[str, Any],
    *,
    include_warnings: bool = True,
    extra_meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    data = validate_api_payload(payload)
    prices = data.get("prices", [])

    search_meta: dict[str, Any] = {
        "origin": request_body["from"],
        "destination": request_body["to"],
        "departure_date": request_body["departureDate"],
        "return_date": request_body["returnDate"] or None,
        "results_count": len(prices),
    }
    if extra_meta:
        search_meta.update(extra_meta)

    options = [
        normalize_option(item, search_meta, index)
        for index, item in enumerate(prices)
        if isinstance(item, dict)
    ]

    result: dict[str, Any] = {
        "search_meta": search_meta,
        "options": options,
    }

    if include_warnings:
        warnings: list[str] = [
            MISSING_FIELD_WARNINGS["self_transfer"],
        ]
        if not options:
            warnings.append(
                "No flight options found in API response (data.prices is empty)."
            )
        result["warnings"] = warnings

    return result


def bulk_raw_path(combination: dict[str, Any]) -> Path:
    filename = (
        f"{combination['origin']}_{combination['destination']}_"
        f"{combination['departure_date']}_{combination['return_date']}.json"
    )
    return DEFAULT_RAW_DIR / filename


def write_json(path: Path, data: dict[str, Any]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(data, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    except OSError as exc:
        raise SearchFlightsError(f"Failed to write file {path}: {exc}") from exc


def run_single_search(
    base_url: str,
    token: str,
    args: argparse.Namespace,
) -> int:
    return_date = args.return_date.strip() if args.return_date else ""
    request_body = build_request_body(
        args.origin,
        args.destination,
        args.departure_date,
        return_date,
        adults=args.adults,
        children=args.children,
        infants=args.infants,
        cabin_class=args.cabin_class,
        max_stop=args.max_stop,
    )

    raw_payload = call_api(base_url, token, request_body)

    raw_path = Path(args.raw_output or DEFAULT_RAW_PATH)
    clean_path = Path(args.output or DEFAULT_CLEAN_PATH)

    write_json(raw_path, raw_payload)
    normalized = normalize_response(raw_payload, request_body)
    processed = post_process_single(normalized["options"], args)

    output = {
        "search_meta": {
            **normalized["search_meta"],
            "mode": "single",
            "raw_options_count": processed["raw_options_count"],
            "deduplicated_options_count": processed["deduplicated_options_count"],
            "ranked_options_count": processed["ranked_options_count"],
        },
        "deduplication": processed["deduplication"],
        "options": processed["options"],
        "top_by_price": processed["top_by_price"],
        "top_by_score": processed["top_by_score"],
        "discarded_options_summary": processed["discarded_options_summary"],
        "warnings": normalized.get("warnings", []) + processed["warnings"],
    }
    write_json(clean_path, output)

    count = normalized["search_meta"]["results_count"]
    print(f"Saved raw response to {raw_path}")
    print(f"Saved normalized response to {clean_path}")
    print(f"Found {count} raw option(s), {processed['deduplicated_options_count']} after dedup.")

    if count == 0:
        print("Warning: no flight options found.", file=sys.stderr)
        return 2

    return 0


def build_dry_run_plan(args: argparse.Namespace) -> dict[str, Any]:
    destinations = parse_csv_codes(args.destinations, "destinations")
    windows = parse_windows(args.windows)
    nights_list = parse_csv_ints(args.nights, "nights")
    combinations = generate_search_combinations(
        args.origin, destinations, windows, nights_list
    )

    return {
        "origin": args.origin.upper(),
        "destinations": destinations,
        "windows": [window_label for _, _, window_label in windows],
        "nights": nights_list,
        "departure_dates_count": count_departure_dates(windows),
        "combinations_count": len(combinations),
        "sample_combinations": [
            {
                "origin": combo["origin"],
                "destination": combo["destination"],
                "departure_date": combo["departure_date"],
                "return_date": combo["return_date"],
                "nights": combo["nights"],
            }
            for combo in combinations[:3]
        ],
    }


def execute_bulk_combination(
    base_url: str,
    token: str,
    combination: dict[str, Any],
    args: argparse.Namespace,
) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    request_body = build_request_body(
        combination["origin"],
        combination["destination"],
        combination["departure_date"],
        combination["return_date"],
        adults=args.adults,
        children=args.children,
        infants=args.infants,
        cabin_class=args.cabin_class,
        max_stop=args.max_stop,
    )

    try:
        raw_payload = call_api(base_url, token, request_body)
        write_json(bulk_raw_path(combination), raw_payload)
        normalized = normalize_response(
            raw_payload,
            request_body,
            include_warnings=False,
            extra_meta={
                "nights": combination["nights"],
                "window": combination["window"],
            },
        )
        return normalized["options"], None
    except SearchFlightsError as exc:
        return [], {
            "origin": combination["origin"],
            "destination": combination["destination"],
            "departure_date": combination["departure_date"],
            "return_date": combination["return_date"],
            "nights": combination["nights"],
            "error": str(exc),
        }


def run_bulk_search(
    base_url: str,
    token: str,
    args: argparse.Namespace,
) -> int:
    destinations = parse_csv_codes(args.destinations, "destinations")
    windows = parse_windows(args.windows)
    nights_list = parse_csv_ints(args.nights, "nights")
    window_labels = [window_label for _, _, window_label in windows]

    all_combinations = generate_search_combinations(
        args.origin, destinations, windows, nights_list
    )
    planned_count = len(all_combinations)

    combinations = all_combinations
    if args.limit is not None:
        if args.limit < 1:
            raise SearchFlightsError("--limit must be >= 1")
        combinations = all_combinations[: args.limit]

    if args.concurrency < 1:
        raise SearchFlightsError("--concurrency must be >= 1")

    all_options: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    warnings: list[str] = [
        MISSING_FIELD_WARNINGS["self_transfer"],
    ]

    if args.concurrency == 1:
        for index, combination in enumerate(combinations):
            options, error = execute_bulk_combination(
                base_url, token, combination, args
            )
            all_options.extend(options)
            if error:
                errors.append(error)
            if index < len(combinations) - 1 and args.request_delay > 0:
                time.sleep(args.request_delay)
    else:
        completed = 0
        with ThreadPoolExecutor(max_workers=args.concurrency) as executor:
            futures = {}
            for index, combination in enumerate(combinations):
                future = executor.submit(
                    execute_bulk_combination, base_url, token, combination, args
                )
                futures[future] = combination
                if index < len(combinations) - 1 and args.request_delay > 0:
                    time.sleep(args.request_delay)
            for future in as_completed(futures):
                combination = futures[future]
                try:
                    options, error = future.result()
                except Exception as exc:  # pragma: no cover - defensive for worker failures.
                    options = []
                    error = {
                        "origin": combination["origin"],
                        "destination": combination["destination"],
                        "departure_date": combination["departure_date"],
                        "return_date": combination["return_date"],
                        "nights": combination["nights"],
                        "error": f"Unexpected worker error: {exc}",
                    }
                all_options.extend(options)
                if error:
                    errors.append(error)
                completed += 1
                if completed % 10 == 0 or completed == len(combinations):
                    print(
                        f"Progress: {completed}/{len(combinations)} combination(s) done.",
                        file=sys.stderr,
                    )

    processed = post_process_options(
        all_options,
        max_transfers=args.max_transfers,
        max_duration_hours=args.max_duration_hours,
        require_price=args.require_price,
        top_limit=args.top_limit,
        destinations=destinations,
        windows=window_labels,
    )

    bulk_result = {
        "search_meta": {
            "mode": "bulk",
            "origin": args.origin.upper(),
            "destinations": destinations,
            "windows": window_labels,
            "nights": nights_list,
            "combinations_planned": planned_count,
            "combinations_executed": len(combinations),
            "concurrency": args.concurrency,
            "request_delay": args.request_delay,
            "raw_options_count": processed["raw_options_count"],
            "deduplicated_options_count": processed["deduplication"]["after_count"],
            "ranked_options_count": processed["ranked_options_count"],
        },
        "deduplication": processed["deduplication"],
        "top_by_price": processed["top_by_price"],
        "top_by_score": processed["top_by_score"],
        "best_by_destination": processed["best_by_destination"],
        "cheapest_by_destination": processed["cheapest_by_destination"],
        "destination_stats": processed["destination_stats"],
        "best_by_window": processed["best_by_window"],
        "discarded_options_summary": processed["discarded_options_summary"],
        "errors": errors,
        "warnings": warnings + processed["warnings"],
    }

    clean_path = Path(args.output or DEFAULT_BULK_CLEAN_PATH)
    full_path = Path(args.full_output or DEFAULT_BULK_FULL_PATH)
    write_json(clean_path, bulk_result)
    write_json(
        full_path,
        {
            "search_meta": bulk_result["search_meta"],
            "deduplication": processed["deduplication"],
            "options": processed["deduplicated_options"],
            "warnings": bulk_result["warnings"],
            "errors": errors,
        },
    )

    print(f"Saved compact bulk response to {clean_path}")
    print(f"Saved full deduplicated options to {full_path}")
    print(
        f"Executed {len(combinations)}/{planned_count} combination(s), "
        f"raw={processed['raw_options_count']}, "
        f"dedup={processed['deduplication']['after_count']}, "
        f"ranked={processed['ranked_options_count']}, "
        f"errors={len(errors)}."
    )

    if errors and not all_options:
        return 1
    if not all_options:
        print("Warning: no flight options found.", file=sys.stderr)
        return 2
    return 0


def main() -> int:
    args = parse_args()

    try:
        mode = resolve_mode(args)

        if mode == "bulk" and args.dry_run:
            plan = build_dry_run_plan(args)
            print(json.dumps(plan, ensure_ascii=False, indent=2))
            return 0

        base_url, token = load_config()

        if mode == "single":
            return run_single_search(base_url, token, args)
        return run_bulk_search(base_url, token, args)

    except SearchFlightsError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
