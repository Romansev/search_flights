#!/usr/bin/env python3
"""Render markdown flight analysis report from clean search JSON."""

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_INPUT = PROJECT_ROOT / "data" / "clean" / "latest_bulk_search.json"
DEFAULT_OUTPUT = PROJECT_ROOT / "data" / "clean" / "latest_bulk_report.md"

DESTINATION_LABELS = {
    "MOW": "Москва",
    "ZNZ": "Занзибар",
    "SEZ": "Сейшелы (Маэ)",
    "PRI": "Праслин",
    "LED": "Санкт-Петербург",
}

RISK_FLAG_LABELS = {
    "very_long_duration": "долгий маршрут",
    "no_baggage": "без багажа",
    "unknown_baggage": "багаж неизвестен",
    "self_transfer_risk": "риск самостыковки",
    "airport_change_risk": "смена аэропорта",
    "too_many_transfers": "много пересадок",
    "incomplete_data": "неполные данные",
}


class ReportError(Exception):
    pass


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Build markdown report from clean flight search JSON."
    )
    parser.add_argument(
        "--input",
        default=str(DEFAULT_INPUT),
        help="Path to clean JSON (bulk or single)",
    )
    parser.add_argument(
        "--output",
        default=str(DEFAULT_OUTPUT),
        help="Path for markdown report",
    )
    parser.add_argument(
        "--mention-praslin",
        action="store_true",
        help="Add Praslin note (SEZ + transfer) in destination comparison",
    )
    return parser.parse_args()


def load_json(path: Path) -> dict[str, Any]:
    if not path.exists():
        raise ReportError(f"Input file not found: {path}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ReportError(f"Invalid JSON in {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ReportError("JSON root must be an object")
    return data


def dest_label(code: str | None) -> str:
    if not code:
        return "—"
    name = DESTINATION_LABELS.get(code.upper())
    return f"{name} ({code.upper()})" if name else code.upper()


def format_price(value: Any) -> str:
    if value is None:
        return "—"
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "—"
    if number.is_integer():
        return f"{int(number):,} ₽".replace(",", " ")
    return f"{number:,.2f} ₽".replace(",", " ")


def format_duration(minutes: Any) -> str:
    if minutes is None:
        return "—"
    try:
        total = int(minutes)
    except (TypeError, ValueError):
        return "—"
    hours, mins = divmod(total, 60)
    return f"{hours}ч {mins:02d}м"


def format_dates(option: dict[str, Any]) -> str:
    dep = option.get("departure_date", "—")
    ret = option.get("return_date")
    if ret:
        return f"{dep} → {ret}"
    return str(dep)


def format_transfers(option: dict[str, Any]) -> str:
    outbound = option.get("outbound_transfers") or []
    inbound = option.get("inbound_transfers") or []
    if not outbound and not inbound:
        return "без пересадок"
    parts: list[str] = []
    if outbound:
        parts.append(f"туда: {', '.join(outbound)}")
    if inbound:
        parts.append(f"обратно: {', '.join(inbound)}")
    return "; ".join(parts)


def format_baggage(value: Any) -> str:
    if value is True:
        return "да"
    if value is False:
        return "нет"
    return "?"


def format_airlines(option: dict[str, Any]) -> str:
    airlines = option.get("airlines") or []
    return ", ".join(airlines) if airlines else "—"


def format_risks(option: dict[str, Any]) -> str:
    flags = option.get("quality_flags") or {}
    active = [RISK_FLAG_LABELS[key] for key, on in flags.items() if on]
    return ", ".join(active) if active else "—"


def clean_error_message(message: Any, limit: int = 200) -> str:
    text = "" if message is None else str(message)
    if "HTTP 429" in text or "Too Many Requests" in text:
        return (
            "API returned HTTP 429 Too Many Requests. "
            "Сервер ограничил частоту запросов; уменьшите параллельность "
            "или увеличьте паузу между запросами."
        )
    text = re.sub(r"<!--.*?-->", " ", text, flags=re.DOTALL)
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > limit:
        return text[: limit - 1].rstrip() + "…"
    return text


def balance_comment(option: dict[str, Any]) -> str:
    flags = option.get("quality_flags") or {}
    parts: list[str] = []
    if option.get("total_transfers_count", 0) == 0:
        parts.append("без пересадок")
    if option.get("baggage_included") is True:
        parts.append("багаж включён")
    elif option.get("baggage_included") is False:
        parts.append("без багажа")
    if flags.get("very_long_duration"):
        parts.append("долгий маршрут")
    if option.get("self_transfer") is None:
        parts.append("самостыковка неизвестна")
    return "; ".join(parts) if parts else "—"


def cheap_downside(option: dict[str, Any]) -> str:
    flags = option.get("quality_flags") or {}
    reasons = option.get("score_reasons") or []
    parts: list[str] = []
    if flags.get("very_long_duration"):
        parts.append("очень долго в пути")
    if flags.get("too_many_transfers") or (option.get("total_transfers_count") or 0) >= 2:
        parts.append("несколько пересадок")
    if flags.get("no_baggage"):
        parts.append("без багажа")
    if option.get("self_transfer") is None:
        parts.append("неизвестная самостыковка")
    if reasons:
        parts.append(reasons[0])
    return "; ".join(parts) if parts else "низкая цена, но проверьте детали маршрута"


def md_table(headers: list[str], rows: list[list[str]]) -> str:
    if not rows:
        return "_Нет данных._\n"
    lines = [
        "| " + " | ".join(headers) + " |",
        "| " + " | ".join("---" for _ in headers) + " |",
    ]
    for row in rows:
        lines.append("| " + " | ".join(row) + " |")
    return "\n".join(lines) + "\n"


def unique_by_raw_ref(options: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: set[str] = set()
    result: list[dict[str, Any]] = []
    for option in options:
        ref = str(option.get("raw_ref") or id(option))
        if ref in seen:
            continue
        seen.add(ref)
        result.append(option)
    return result


def cheapest_by_destination(
    options: list[dict[str, Any]], destinations: list[str]
) -> dict[str, dict[str, Any] | None]:
    result: dict[str, dict[str, Any] | None] = {}
    for dest in destinations:
        subset = [o for o in options if o.get("destination") == dest and o.get("price") is not None]
        result[dest] = min(subset, key=lambda item: item["price"]) if subset else None
    return result


def best_score_by_destination(
    best_by_destination: dict[str, Any],
) -> dict[str, dict[str, Any] | None]:
    return {
        dest: (items[0] if items else None)
        for dest, items in best_by_destination.items()
    }


def pick_recommendations(data: dict[str, Any], limit: int = 5) -> list[dict[str, Any]]:
    pool: list[dict[str, Any]] = []
    pool.extend(data.get("top_by_score") or [])
    for items in (data.get("best_by_destination") or {}).values():
        pool.extend(items or [])
    ranked = sorted(
        unique_by_raw_ref(pool),
        key=lambda item: (item.get("score") is None, item.get("score", 10**12)),
    )
    return ranked[:limit]


def render_search_summary(data: dict[str, Any]) -> str:
    meta = data.get("search_meta") or {}
    dedup = data.get("deduplication") or {}
    mode = meta.get("mode", "unknown")
    lines = [
        "## Сводка поиска",
        "",
        f"- **Режим:** {mode}",
        f"- **Откуда:** {dest_label(meta.get('origin'))}",
    ]

    if mode == "bulk":
        destinations = meta.get("destinations") or []
        lines.append(
            "- **Куда:** " + ", ".join(dest_label(code) for code in destinations)
        )
        windows = meta.get("windows") or []
        if windows:
            lines.append("- **Окна дат:** " + "; ".join(windows))
        nights = meta.get("nights") or []
        if nights:
            lines.append("- **Ночей:** " + ", ".join(str(n) for n in nights))
        lines.append(
            f"- **Комбинаций:** {meta.get('combinations_executed', '—')} "
            f"/ {meta.get('combinations_planned', '—')}"
        )
    else:
        lines.append(f"- **Куда:** {dest_label(meta.get('destination'))}")
        lines.append(f"- **Вылет:** {meta.get('departure_date', '—')}")
        lines.append(f"- **Возврат:** {meta.get('return_date') or '—'}")

    lines.extend(
        [
            f"- **Raw options:** {meta.get('raw_options_count', meta.get('results_count', '—'))}",
            f"- **После dedup:** {meta.get('deduplicated_options_count', dedup.get('after_count', '—'))}",
            f"- **Ranked options:** {meta.get('ranked_options_count', '—')}",
            f"- **Удалено дублей:** {dedup.get('removed_count', '—')}",
        ]
    )
    if meta.get("airline_filter"):
        lines.append(f"- **Авиакомпания:** {meta.get('airline_filter')}")
    lines.append("")
    return "\n".join(lines)


def render_brief_conclusion(data: dict[str, Any], mention_praslin: bool) -> str:
    meta = data.get("search_meta") or {}
    top_price = data.get("top_by_price") or []
    top_score = data.get("top_by_score") or []
    best_dest = data.get("best_by_destination") or {}
    cheapest_dest = data.get("cheapest_by_destination") or {}
    best_window = data.get("best_by_window") or {}

    bullets: list[str] = []

    destinations = meta.get("destinations") or []
    if destinations:
        for dest in destinations:
            best_option = (best_dest.get(dest) or [None])[0]
            cheapest_option = (cheapest_dest.get(dest) or [None])[0]
            parts = [f"**{dest_label(dest)}**"]
            if best_option:
                parts.append(
                    f"лучший по score: {format_price(best_option.get('price'))}, "
                    f"score {best_option.get('score')}, {format_dates(best_option)}"
                )
            else:
                parts.append("лучший по score: нет данных")
            if cheapest_option:
                parts.append(
                    f"самый дешёвый: {format_price(cheapest_option.get('price'))}, "
                    f"{format_dates(cheapest_option)}"
                )
            else:
                parts.append("самый дешёвый: нет данных")
            bullets.append("; ".join(parts) + ".")

    elif top_price:
        cheapest = top_price[0]
        bullets.append(
            f"Самый дешёвый вариант в топе: **{dest_label(cheapest.get('destination'))}**, "
            f"**{format_price(cheapest.get('price'))}**, {format_dates(cheapest)}."
        )

    if not destinations and top_score:
        best = top_score[0]
        bullets.append(
            f"Лучший по score: **{dest_label(best.get('destination'))}**, "
            f"score **{best.get('score')}**, цена **{format_price(best.get('price'))}**."
        )

    if len(best_window) >= 2:
        window_parts = []
        for window, items in best_window.items():
            if items:
                option = items[0]
                window_parts.append(
                    f"`{window}` — {dest_label(option.get('destination'))}, "
                    f"{format_price(option.get('price'))}"
                )
        if window_parts:
            bullets.append("По окнам дат: " + "; ".join(window_parts) + ".")

    errors = data.get("errors") or []
    if errors:
        bullets.append(f"Ошибок API: **{len(errors)}** (см. раздел ниже).")

    if mention_praslin:
        bullets.append(
            "**Праслин:** в поиске нет PRI — международный перелёт до SEZ, далее отдельный трансфер SEZ → PRI."
        )

    if not bullets:
        bullets.append("Недостаточно данных для краткого вывода.")

    return "## Краткий вывод\n\n" + "\n".join(f"- {item}" for item in bullets) + "\n"


def render_balance_table(data: dict[str, Any], limit: int = 10) -> str:
    options = unique_by_raw_ref(data.get("top_by_score") or [])[:limit]
    rows = [
        [
            dest_label(o.get("destination")),
            format_dates(o),
            str(o.get("nights") or "—"),
            format_price(o.get("price")),
            format_airlines(o),
            format_transfers(o),
            format_duration(o.get("duration_minutes")),
            format_baggage(o.get("baggage_included")),
            str(o.get("score") or "—"),
            balance_comment(o),
        ]
        for o in options
    ]
    body = md_table(
        [
            "Направление",
            "Даты",
            "Ночей",
            "Цена",
            "Авиакомпании",
            "Пересадки",
            "Длительность",
            "Багаж",
            "Score",
            "Комментарий",
        ],
        rows,
    )
    return "## Лучшие варианты по балансу цены и качества\n\n" + body


def render_cheap_table(data: dict[str, Any], limit: int = 10) -> str:
    options = unique_by_raw_ref(data.get("top_by_price") or [])[:limit]
    rows = [
        [
            dest_label(o.get("destination")),
            format_dates(o),
            str(o.get("nights") or "—"),
            format_price(o.get("price")),
            format_transfers(o),
            format_risks(o),
            cheap_downside(o),
        ]
        for o in options
    ]
    body = md_table(
        [
            "Направление",
            "Даты",
            "Ночей",
            "Цена",
            "Пересадки",
            "Риски",
            "Почему не обязательно лучший",
        ],
        rows,
    )
    return "## Самые дешёвые варианты\n\n" + body


def render_destination_comparison(
    data: dict[str, Any], mention_praslin: bool
) -> str:
    best = data.get("best_by_destination") or {}
    cheapest = data.get("cheapest_by_destination") or {}
    lines = ["## Сравнение направлений", ""]

    if not best and not cheapest:
        lines.append("_Нет данных по направлениям._\n")
        return "\n".join(lines)

    destinations = (data.get("search_meta") or {}).get("destinations") or list(best)
    for dest in destinations:
        items = best.get(dest) or []
        cheapest_items = cheapest.get(dest) or []
        lines.append(f"### {dest_label(dest)}")
        if not items:
            lines.append("- Нет вариантов в `best_by_destination`.")
        else:
            best_option = items[0]
            lines.append(
                f"- Лучший по score: **{format_price(best_option.get('price'))}**, "
                f"score **{best_option.get('score')}**, {format_dates(best_option)}, "
                f"{format_airlines(best_option)}, {format_transfers(best_option)}, "
                f"багаж {format_baggage(best_option.get('baggage_included'))}."
            )
        if cheapest_items:
            cheapest_option = cheapest_items[0]
            lines.append(
                f"- Самый дешёвый: **{format_price(cheapest_option.get('price'))}**, "
                f"{format_dates(cheapest_option)}, {format_airlines(cheapest_option)}, "
                f"{format_transfers(cheapest_option)}."
            )
        lines.append("")

    if mention_praslin:
        lines.extend(
            [
                "### Праслин",
                "- В поиске нет аэропорта PRI.",
                "- Международный перелёт: **MOW → SEZ (Маэ)**.",
                "- Далее отдельно: внутренний перелёт или паром **SEZ → PRI**.",
                "",
            ]
        )

    return "\n".join(lines)


def render_window_comparison(data: dict[str, Any]) -> str:
    best_window = data.get("best_by_window") or {}
    lines = ["## Сравнение окон дат", ""]

    if not best_window:
        lines.append("_Нет данных по окнам дат._\n")
        return "\n".join(lines)

    rows = []
    for window, items in best_window.items():
        if not items:
            rows.append([window, "—", "—", "—", "—"])
            continue
        option = items[0]
        rows.append(
            [
                window,
                dest_label(option.get("destination")),
                format_price(option.get("price")),
                str(option.get("score") or "—"),
                format_dates(option),
            ]
        )

    body = md_table(
        ["Окно", "Лучшее направление", "Цена", "Score", "Даты лучшего варианта"],
        rows,
    )
    return "\n".join(lines) + "\n" + body


def render_recommendations(data: dict[str, Any]) -> str:
    picks = pick_recommendations(data, limit=5)
    lines = ["## Рекомендация", "", "Открыть и проверить вручную:", ""]

    if not picks:
        lines.append("_Нет вариантов для рекомендации._\n")
        return "\n".join(lines)

    for index, option in enumerate(picks, 1):
        booking = option.get("booking_url")
        ref = option.get("raw_ref", "—")
        link = f"[booking]({booking})" if booking else f"`raw_ref: {ref}`"
        lines.append(
            f"{index}. **{dest_label(option.get('destination'))}**, {format_dates(option)}, "
            f"**{format_price(option.get('price'))}**, score **{option.get('score')}**, "
            f"{format_airlines(option)}, {format_transfers(option)}, багаж {format_baggage(option.get('baggage_included'))} — {link}"
        )
    lines.append("")
    return "\n".join(lines)


def render_checklist() -> str:
    return """## Что проверить перед покупкой

- Багаж и ручную кладь
- Единый билет или самостыковка
- Длительность пересадки (избегать < 4 часов)
- Смена аэропорта на пересадке
- Условия возврата и обмена
- Финальная цена на странице оплаты
- `booking_url` / провайдер
- Визовые и транзитные требования
"""


def render_errors_warnings(data: dict[str, Any]) -> str:
    errors = data.get("errors") or []
    warnings = data.get("warnings") or []
    discarded = data.get("discarded_options_summary") or {}

    if not errors and not warnings and not discarded:
        return ""

    lines = ["## Ошибки и предупреждения", ""]

    if errors:
        lines.append(f"### Ошибки API ({len(errors)})")
        for error in errors[:10]:
            lines.append(
                f"- {dest_label(error.get('destination'))}, "
                f"{error.get('departure_date')} → {error.get('return_date')}: "
                f"{clean_error_message(error.get('error', 'unknown error'))}"
            )
        if len(errors) > 10:
            lines.append(f"- … и ещё {len(errors) - 10}")
        lines.append("")

    if warnings:
        lines.append("### Предупреждения")
        for warning in warnings:
            lines.append(f"- {warning}")
        lines.append("")

    if discarded:
        lines.append("### Отфильтровано")
        lines.append(f"- Всего discarded: **{discarded.get('total_discarded', 0)}**")
        by_reason = discarded.get("by_reason") or {}
        for reason, count in by_reason.items():
            lines.append(f"- `{reason}`: {count}")
        lines.append("")

    return "\n".join(lines)


def build_report(data: dict[str, Any], mention_praslin: bool = False) -> str:
    meta = data.get("search_meta") or {}
    mode = meta.get("mode", "bulk")
    title_dest = ""
    if mode == "bulk":
        destinations = meta.get("destinations") or []
        title_dest = " → ".join(destinations) if destinations else "bulk"
    else:
        title_dest = str(meta.get("destination") or "")

    generated = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    airline_suffix = (
        f" · авиакомпания {meta.get('airline_filter')}"
        if meta.get("airline_filter")
        else ""
    )
    parts = [
        f"# Аналитика авиабилетов: {meta.get('origin', '—')} → {title_dest}{airline_suffix}",
        "",
        f"_Сгенерировано: {generated}. Источник: только данные из JSON._",
        "",
        render_search_summary(data),
        render_brief_conclusion(data, mention_praslin),
        render_balance_table(data),
        render_cheap_table(data),
        render_destination_comparison(data, mention_praslin),
    ]

    if mode == "bulk":
        parts.append(render_window_comparison(data))

    parts.extend(
        [
            render_recommendations(data),
            render_checklist(),
            render_errors_warnings(data),
        ]
    )

    return "\n".join(part for part in parts if part).rstrip() + "\n"


def main() -> int:
    args = parse_args()
    input_path = Path(args.input)
    output_path = Path(args.output)

    try:
        data = load_json(input_path)
        report = build_report(data, mention_praslin=args.mention_praslin)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(report, encoding="utf-8")
        print(f"Report saved to {output_path}")
        return 0
    except ReportError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
