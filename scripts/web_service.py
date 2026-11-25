#!/usr/bin/env python3
"""Tiny web UI for running flight searches and reading generated analytics."""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import subprocess
import sys
import threading
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from dotenv import load_dotenv
from flight_postprocess import post_process_options
from render_flight_report import build_report

PROJECT_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(PROJECT_ROOT / ".env")

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8080
DEFAULT_BULK_OUTPUT = os.getenv("FLIGHT_WEB_OUTPUT", "data/clean/latest_bulk_search.json")
DEFAULT_BULK_FULL_OUTPUT = os.getenv(
    "FLIGHT_WEB_FULL_OUTPUT", "data/clean/latest_bulk_options_full.json"
)
DEFAULT_REPORT_OUTPUT = os.getenv("FLIGHT_WEB_REPORT_OUTPUT", "data/clean/latest_bulk_report.md")
DEFAULT_AIRLINE_OUTPUT = os.getenv(
    "FLIGHT_WEB_AIRLINE_OUTPUT", "data/clean/latest_airline_analysis.json"
)
DEFAULT_AIRLINE_REPORT_OUTPUT = os.getenv(
    "FLIGHT_WEB_AIRLINE_REPORT_OUTPUT", "data/clean/latest_airline_report.md"
)


@dataclass
class Job:
    id: str
    command: list[str]
    output_path: Path | None
    report_path: Path | None
    dry_run: bool
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    status: str = "queued"
    returncode: int | None = None
    stdout: str = ""
    stderr: str = ""
    error: str | None = None
    finished_at: datetime | None = None


JOBS: dict[str, Job] = {}
JOBS_LOCK = threading.Lock()
GENERATED_DATA_PATTERNS = [
    PROJECT_ROOT / "data" / "raw" / "*.json",
    PROJECT_ROOT / "data" / "clean" / "*.json",
    PROJECT_ROOT / "data" / "clean" / "*.md",
    PROJECT_ROOT / "data" / "*.log",
]


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run flight search web UI.")
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    return parser.parse_args()


def esc(value: Any) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def rel_path(value: str) -> Path:
    path = Path(value.strip())
    if path.is_absolute():
        return path
    return PROJECT_ROOT / path


def read_json(path: Path) -> dict[str, Any] | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def read_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return None


def write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(data, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def parse_airline_code(value: str) -> str:
    code = value.strip().upper()
    if not re.fullmatch(r"[A-Z0-9]{2,3}", code):
        raise ValueError("Укажите IATA-код авиакомпании из 2-3 букв или цифр, например SU.")
    return code


def option_has_airline(option: dict[str, Any], airline_code: str) -> bool:
    return airline_code in {
        str(airline).strip().upper()
        for airline in option.get("airlines") or []
    }


def build_airline_analysis(airline_value: str) -> tuple[Path, Path, dict[str, Any]]:
    airline_code = parse_airline_code(airline_value)
    source_path = rel_path(DEFAULT_BULK_FULL_OUTPUT)
    source = read_json(source_path)
    if not source:
        raise ValueError(
            "Полный файл вариантов не найден. Сначала завершите стандартный поиск."
        )

    source_options = source.get("options") or []
    filtered_options = [
        option
        for option in source_options
        if option_has_airline(option, airline_code)
    ]
    source_meta = source.get("search_meta") or {}
    destinations = source_meta.get("destinations") or []
    windows = source_meta.get("windows") or []
    processed = post_process_options(
        filtered_options,
        max_transfers=999,
        max_duration_hours=36,
        require_price=True,
        top_limit=10,
        destinations=destinations,
        windows=windows,
    )

    search_meta = dict(source_meta)
    search_meta.update(
        {
            "analysis_mode": "airline_filter",
            "airline_filter": airline_code,
            "source_options_count": len(source_options),
            "raw_options_count": processed["raw_options_count"],
            "deduplicated_options_count": processed["deduplication"]["after_count"],
            "ranked_options_count": processed["ranked_options_count"],
        }
    )
    result = {
        "search_meta": search_meta,
        "deduplication": processed["deduplication"],
        "top_by_price": processed["top_by_price"],
        "top_by_score": processed["top_by_score"],
        "best_by_destination": processed["best_by_destination"],
        "cheapest_by_destination": processed["cheapest_by_destination"],
        "destination_stats": processed["destination_stats"],
        "best_by_window": processed["best_by_window"],
        "discarded_options_summary": processed["discarded_options_summary"],
        "errors": source.get("errors") or [],
        "warnings": (source.get("warnings") or []) + processed["warnings"],
    }

    output_path = rel_path(DEFAULT_AIRLINE_OUTPUT)
    report_path = rel_path(DEFAULT_AIRLINE_REPORT_OUTPUT)
    write_json(output_path, result)
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(
        build_report(result, mention_praslin="PRI" in destinations),
        encoding="utf-8",
    )
    return output_path, report_path, result


def clear_generated_data() -> dict[str, Any]:
    deleted: list[str] = []
    errors: list[str] = []

    for pattern in GENERATED_DATA_PATTERNS:
        for path in pattern.parent.glob(pattern.name):
            if not path.is_file() or path.name == ".gitkeep":
                continue
            try:
                path.unlink()
                deleted.append(str(path.relative_to(PROJECT_ROOT)))
            except OSError as exc:
                errors.append(f"{path}: {exc}")

    with JOBS_LOCK:
        jobs_count = len(JOBS)
        JOBS.clear()

    return {
        "deleted_count": len(deleted),
        "deleted": deleted,
        "errors": errors,
        "jobs_cleared": jobs_count,
    }


def fmt_price(value: Any) -> str:
    if value is None:
        return "-"
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "-"
    if number.is_integer():
        return f"{int(number):,} ₽".replace(",", " ")
    return f"{number:,.2f} ₽".replace(",", " ")


def fmt_duration(minutes: Any) -> str:
    if minutes is None:
        return "-"
    try:
        total = int(minutes)
    except (TypeError, ValueError):
        return "-"
    hours, mins = divmod(total, 60)
    return f"{hours}ч {mins:02d}м"


def fmt_transfers(option: dict[str, Any]) -> str:
    outbound = option.get("outbound_transfers") or []
    inbound = option.get("inbound_transfers") or []
    if not outbound and not inbound:
        return "без пересадок"
    parts = []
    if outbound:
        parts.append("туда: " + ", ".join(str(x) for x in outbound))
    if inbound:
        parts.append("обратно: " + ", ".join(str(x) for x in inbound))
    return "; ".join(parts)


def clean_error_message(message: Any, limit: int = 240) -> str:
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
        return text[: limit - 1].rstrip() + "..."
    return text


def option_row(option: dict[str, Any]) -> str:
    airlines = ", ".join(option.get("airlines") or []) or "-"
    dates = esc(option.get("departure_date"))
    if option.get("return_date"):
        dates += " -> " + esc(option.get("return_date"))
    risks = option.get("quality_flags") or {}
    active_risks = ", ".join(key for key, enabled in risks.items() if enabled) or "-"
    return (
        "<tr>"
        f"<td>{esc(option.get('destination'))}</td>"
        f"<td>{dates}</td>"
        f"<td>{esc(option.get('nights') or '-')}</td>"
        f"<td>{esc(fmt_price(option.get('price')))}</td>"
        f"<td>{esc(airlines)}</td>"
        f"<td>{esc(fmt_transfers(option))}</td>"
        f"<td>{esc(fmt_duration(option.get('duration_minutes')))}</td>"
        f"<td>{esc(option.get('baggage_included'))}</td>"
        f"<td>{esc(option.get('score'))}</td>"
        f"<td>{esc(active_risks)}</td>"
        "</tr>"
    )


def options_table(title: str, options: list[dict[str, Any]]) -> str:
    if not options:
        return f"<section><h2>{esc(title)}</h2><p class='muted'>Нет данных.</p></section>"
    rows = "\n".join(option_row(option) for option in options[:20])
    return f"""
    <section>
      <h2>{esc(title)}</h2>
      <div class="table-wrap">
        <table>
          <thead>
            <tr>
              <th>Куда</th><th>Даты</th><th>Ночей</th><th>Цена</th>
              <th>Авиакомпании</th><th>Пересадки</th><th>В пути</th>
              <th>Багаж</th><th>Score</th><th>Риски</th>
            </tr>
          </thead>
          <tbody>{rows}</tbody>
        </table>
      </div>
    </section>
    """


def compact_option(option: dict[str, Any] | None) -> str:
    if not option:
        return "-"
    return (
        f"{fmt_price(option.get('price'))}, "
        f"{esc(option.get('departure_date'))}"
        + (f" -> {esc(option.get('return_date'))}" if option.get("return_date") else "")
        + f", score {esc(option.get('score'))}"
    )


DISCARD_REASON_LABELS = {
    "no_price": "нет цены",
    "too_many_transfers": "слишком много пересадок",
    "too_long_duration": "слишком долго в пути",
    "airport_change_with_alternatives": "смена аэропорта при наличии альтернатив",
}


def destination_status(destination: str, data: dict[str, Any]) -> str:
    stats = (data.get("destination_stats") or {}).get(destination) or {}
    deduped_count = stats.get("deduplicated_options_count", 0)
    ranked_count = stats.get("ranked_options_count", 0)
    if ranked_count:
        return f"прошло фильтр: {ranked_count} из {deduped_count}"
    if not deduped_count:
        return "нет raw-вариантов"

    discarded = stats.get("discarded") or {}
    reasons = discarded.get("by_reason") or {}
    if reasons:
        reason, count = max(reasons.items(), key=lambda item: item[1])
        label = DISCARD_REASON_LABELS.get(reason, reason)
        return f"не прошло фильтр: {label} ({count} из {deduped_count})"
    return f"не прошло фильтр: 0 из {deduped_count}"


def destination_summary_table(data: dict[str, Any]) -> str:
    meta = data.get("search_meta") or {}
    destinations = meta.get("destinations") or []
    best = data.get("best_by_destination") or {}
    cheapest = data.get("cheapest_by_destination") or {}
    if not destinations:
        return ""

    rows = []
    for destination in destinations:
        best_option = (best.get(destination) or [None])[0]
        cheapest_option = (cheapest.get(destination) or [None])[0]
        rows.append(
            "<tr>"
            f"<td>{esc(destination)}</td>"
            f"<td>{compact_option(best_option)}</td>"
            f"<td>{compact_option(cheapest_option)}</td>"
            f"<td>{esc(destination_status(destination, data))}</td>"
            "</tr>"
        )

    return f"""
    <section>
      <h2>Сводка по направлениям</h2>
      <div class="table-wrap">
        <table>
          <thead>
            <tr><th>Направление</th><th>Лучший по score</th><th>Самый дешёвый</th><th>Статус</th></tr>
          </thead>
          <tbody>{''.join(rows)}</tbody>
        </table>
      </div>
    </section>
    """


def render_analytics(data: dict[str, Any] | None, source: Path | None) -> str:
    if not data:
        return "<p class='muted'>Аналитика пока не найдена. Запустите поиск или проверьте путь output.</p>"

    meta = data.get("search_meta") or {}
    dedup = data.get("deduplication") or {}
    errors = data.get("errors") or []
    warnings = data.get("warnings") or []
    source_line = f"<p class='muted'>Источник: {esc(source)}</p>" if source else ""

    chips = [
        ("Режим", meta.get("mode")),
        ("Откуда", meta.get("origin")),
        ("Куда", ", ".join(meta.get("destinations") or [meta.get("destination") or "-"])),
        ("Комбинаций", f"{meta.get('combinations_executed', '-')}/{meta.get('combinations_planned', '-')}"),
        ("Raw", meta.get("raw_options_count", meta.get("results_count"))),
        ("После dedup", meta.get("deduplicated_options_count", dedup.get("after_count"))),
        ("Ranked", meta.get("ranked_options_count")),
        ("Ошибок", len(errors)),
    ]
    if meta.get("airline_filter"):
        chips.insert(3, ("Авиакомпания", meta.get("airline_filter")))
    chips_html = "".join(
        f"<div class='metric'><span>{esc(label)}</span><strong>{esc(value)}</strong></div>"
        for label, value in chips
    )

    warnings_html = ""
    if warnings:
        warnings_html = "<section><h2>Предупреждения</h2><ul>" + "".join(
            f"<li>{esc(warning)}</li>" for warning in warnings
        ) + "</ul></section>"

    errors_html = ""
    if errors:
        errors_html = "<section><h2>Ошибки API</h2><ul>" + "".join(
            f"<li>{esc(error.get('destination'))}: {esc(error.get('departure_date'))} -> "
            f"{esc(error.get('return_date'))}: {esc(clean_error_message(error.get('error')))}</li>"
            for error in errors[:20]
        ) + "</ul></section>"

    return f"""
    <section>
      <h2>Сводка</h2>
      {source_line}
      <div class="metrics">{chips_html}</div>
    </section>
    {destination_summary_table(data)}
    {options_table("Лучшие по score", data.get("top_by_score") or [])}
    {options_table("Самые дешевые", data.get("top_by_price") or [])}
    {warnings_html}
    {errors_html}
    """


def render_inline_markdown(text: str) -> str:
    code_parts: list[str] = []
    link_parts: list[str] = []

    def stash_code(match: re.Match[str]) -> str:
        code_parts.append("<code>" + esc(match.group(1)) + "</code>")
        return f"@@CODE{len(code_parts) - 1}@@"

    value = re.sub(r"`([^`]+)`", stash_code, text)

    def stash_link(match: re.Match[str]) -> str:
        label = esc(match.group(1))
        href = esc(match.group(2))
        link_parts.append(f'<a href="{href}">{label}</a>')
        return f"@@LINK{len(link_parts) - 1}@@"

    value = re.sub(r"\[([^\]]+)\]\(([^)]+)\)", stash_link, value)
    value = esc(value)
    value = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", value)
    value = re.sub(r"(?<!_)_([^_]+)_(?!_)", r"<em>\1</em>", value)
    for index, code_html in enumerate(code_parts):
        value = value.replace(f"@@CODE{index}@@", code_html)
    for index, link_html in enumerate(link_parts):
        value = value.replace(f"@@LINK{index}@@", link_html)
    return value


def split_table_row(line: str) -> list[str]:
    return [cell.strip() for cell in line.strip().strip("|").split("|")]


def is_markdown_table_separator(line: str) -> bool:
    cells = split_table_row(line)
    return bool(cells) and all(re.fullmatch(r":?-{3,}:?", cell) for cell in cells)


def render_markdown_table(lines: list[str], start: int) -> tuple[str, int]:
    headers = split_table_row(lines[start])
    index = start + 2
    rows: list[list[str]] = []
    while index < len(lines) and lines[index].strip().startswith("|"):
        rows.append(split_table_row(lines[index]))
        index += 1

    head = "".join(f"<th>{render_inline_markdown(cell)}</th>" for cell in headers)
    body_rows = []
    for row in rows:
        padded = row + [""] * max(0, len(headers) - len(row))
        cells = "".join(
            f"<td>{render_inline_markdown(cell)}</td>" for cell in padded[: len(headers)]
        )
        body_rows.append(f"<tr>{cells}</tr>")

    table = (
        '<div class="table-wrap"><table class="md-table">'
        f"<thead><tr>{head}</tr></thead>"
        f"<tbody>{''.join(body_rows)}</tbody>"
        "</table></div>"
    )
    return table, index


def render_markdown(markdown: str) -> str:
    lines = markdown.splitlines()
    html_parts: list[str] = []
    paragraph: list[str] = []
    list_items: list[str] = []
    in_code = False
    code_lines: list[str] = []

    def flush_paragraph() -> None:
        if paragraph:
            html_parts.append(
                "<p>" + render_inline_markdown(" ".join(paragraph).strip()) + "</p>"
            )
            paragraph.clear()

    def flush_list() -> None:
        if list_items:
            html_parts.append("<ul>" + "".join(list_items) + "</ul>")
            list_items.clear()

    index = 0
    while index < len(lines):
        line = lines[index]
        stripped = line.strip()

        if stripped.startswith("```"):
            flush_paragraph()
            flush_list()
            if in_code:
                html_parts.append("<pre><code>" + esc("\n".join(code_lines)) + "</code></pre>")
                code_lines.clear()
                in_code = False
            else:
                in_code = True
            index += 1
            continue

        if in_code:
            code_lines.append(line)
            index += 1
            continue

        if not stripped:
            flush_paragraph()
            flush_list()
            index += 1
            continue

        if (
            stripped.startswith("|")
            and index + 1 < len(lines)
            and is_markdown_table_separator(lines[index + 1])
        ):
            flush_paragraph()
            flush_list()
            table_html, index = render_markdown_table(lines, index)
            html_parts.append(table_html)
            continue

        heading = re.fullmatch(r"(#{1,6})\s+(.+)", stripped)
        if heading:
            flush_paragraph()
            flush_list()
            level = len(heading.group(1))
            html_parts.append(
                f"<h{level}>{render_inline_markdown(heading.group(2))}</h{level}>"
            )
            index += 1
            continue

        bullet = re.fullmatch(r"[-*]\s+(.+)", stripped)
        if bullet:
            flush_paragraph()
            list_items.append(f"<li>{render_inline_markdown(bullet.group(1))}</li>")
            index += 1
            continue

        numbered = re.fullmatch(r"\d+\.\s+(.+)", stripped)
        if numbered:
            flush_paragraph()
            list_items.append(f"<li>{render_inline_markdown(numbered.group(1))}</li>")
            index += 1
            continue

        flush_list()
        paragraph.append(stripped)
        index += 1

    flush_paragraph()
    flush_list()
    if in_code:
        html_parts.append("<pre><code>" + esc("\n".join(code_lines)) + "</code></pre>")

    return '<article class="markdown-report">' + "\n".join(html_parts) + "</article>"


def render_help() -> str:
    fields = [
        ("Откуда", "IATA-код города вылета. Для Москвы используется `MOW`."),
        ("Куда", "Список IATA-кодов направлений через запятую, например `ZNZ,SEZ,PRI`."),
        ("Окна дат", "Окна дат вылета. Можно добавить сколько угодно окон кнопкой `Добавить окно`. Скрипт принимает любое число окон через `--windows`."),
        ("Ночей", "Длительности поездки в ночах через запятую. Возврат считается как дата вылета + nights."),
        ("Взрослые", "Количество взрослых пассажиров. Дети и младенцы в веб-интерфейсе всегда передаются как `0`."),
        ("Класс перелёта", "Класс обслуживания для API, сейчас по умолчанию `Economy`."),
        ("Пересадки", "Локально больше не отбрасываем варианты по числу пересадок: они учитываются только штрафом в `score`. В API всегда отправляется `maxStop=2`."),
        ("Макс. длительность, часов", "Локальный фильтр: варианты дольше указанного времени отбрасываются."),
        ("Размер топа", "Сколько вариантов показывать в топах `top_by_price` и `top_by_score`."),
        ("Параллельность", "Сколько API-запросов может выполняться одновременно."),
        ("Пауза между запросами", "Пауза между стартом API-запросов, работает и при параллельном режиме."),
        ("Лимит запросов", "Лимит bulk-комбинаций, которые реально будут выполнены через API. Пусто = все комбинации. При нескольких направлениях комбинации чередуются по направлениям."),
        ("Счётчик запросов", "Считает направления × дни вылета в окнах × варианты ночей и показывает, сколько API-запросов будет выполнено с учётом лимита."),
        ("Dry run", "Показывает план поиска без вызова API."),
        ("Анализ по авиакомпании", "Повторно анализирует сохранённый полный список вариантов по IATA-коду авиакомпании. Новые API-запросы не выполняются."),
    ]
    rows = "".join(
        f"<tr><th>{esc(name)}</th><td>{render_inline_markdown(description)}</td></tr>"
        for name, description in fields
    )
    return f"""
    <section>
      <h2>Что такое http://127.0.0.1:8080/</h2>
      <p>
        Это локальный адрес веб-интерфейса, который запущен на вашем компьютере.
        <code>127.0.0.1</code> означает этот же компьютер, а <code>8080</code> — порт, на котором слушает мини-сервис.
        Через эту страницу браузер отправляет параметры в локальный Python-сервис, а он запускает
        <code>scripts/search_flights.py</code>.
      </p>
    </section>
    <section>
      <h2>Поля формы</h2>
      <div class="table-wrap">
        <table class="help-table">
          <tbody>{rows}</tbody>
        </table>
      </div>
    </section>
    <section>
      <h2>Как считается количество запросов</h2>
      <p>
        Bulk-поиск строит комбинации: дни вылета в окнах × варианты nights × направления.
        Например, <code>2</code> направления × <code>26</code> дат × <code>3</code> длительности = <code>156</code> API-запросов.
        Поле <code>Limit</code> может ограничить это число для тестового запуска; при нескольких направлениях они идут по очереди.
      </p>
    </section>
    """


def form_value(fields: dict[str, list[str]], name: str, default: str = "") -> str:
    return (fields.get(name) or [default])[0].strip()


def form_checked(fields: dict[str, list[str]], name: str) -> bool:
    return form_value(fields, name) in {"on", "true", "1", "yes"}


def add_arg(command: list[str], name: str, value: str) -> None:
    if value:
        command.extend([name, value])


def collect_windows(fields: dict[str, list[str]]) -> str:
    windows: list[str] = []
    starts = fields.get("window_start") or []
    ends = fields.get("window_end") or []

    for start, end in zip(starts, ends):
        start = start.strip()
        end = end.strip()
        if start and end:
            windows.append(f"{start}:{end}")

    if not windows:
        for index in range(1, 4):
            start = form_value(fields, f"window{index}_start")
            end = form_value(fields, f"window{index}_end")
            if start and end:
                windows.append(f"{start}:{end}")

    return ",".join(windows)


def build_search_command(fields: dict[str, list[str]]) -> tuple[list[str], Path | None, bool]:
    dry_run = form_checked(fields, "dry_run")
    command = [sys.executable, str(PROJECT_ROOT / "scripts" / "search_flights.py")]

    add_arg(command, "--origin", form_value(fields, "origin", "MOW").upper())
    add_arg(command, "--adults", form_value(fields, "adults", "1"))
    add_arg(command, "--children", "0")
    add_arg(command, "--infants", "0")
    add_arg(command, "--cabin-class", form_value(fields, "cabin_class", "Economy"))
    add_arg(command, "--max-stop", "2")
    add_arg(command, "--max-duration-hours", form_value(fields, "max_duration_hours", "36"))
    add_arg(command, "--require-price", "true")
    add_arg(command, "--top-limit", form_value(fields, "top_limit", "10"))

    output_value = DEFAULT_BULK_OUTPUT
    output_path = rel_path(output_value) if output_value and not dry_run else None

    add_arg(command, "--destinations", form_value(fields, "destinations", "ZNZ,SEZ,PRI").upper())
    add_arg(command, "--windows", collect_windows(fields))
    add_arg(command, "--nights", form_value(fields, "nights", "12,13,14"))
    add_arg(command, "--request-delay", form_value(fields, "request_delay", "0.3"))
    add_arg(command, "--concurrency", form_value(fields, "concurrency", "10"))
    add_arg(command, "--limit", form_value(fields, "limit"))
    add_arg(command, "--full-output", DEFAULT_BULK_FULL_OUTPUT)
    if dry_run:
        command.append("--dry-run")

    if output_value and not dry_run:
        add_arg(command, "--output", output_value)

    return command, output_path, dry_run


def run_job(job_id: str) -> None:
    with JOBS_LOCK:
        job = JOBS[job_id]
        job.status = "running"

    try:
        env = os.environ.copy()
        env["PYTHONUNBUFFERED"] = "1"
        result = subprocess.run(
            job.command,
            cwd=PROJECT_ROOT,
            env=env,
            text=True,
            capture_output=True,
            timeout=None,
            check=False,
        )
        stdout = result.stdout
        stderr = result.stderr
        report_path = job.report_path

        if result.returncode == 0 and job.output_path and job.report_path and not job.dry_run:
            report_command = [
                sys.executable,
                str(PROJECT_ROOT / "scripts" / "render_flight_report.py"),
                "--input",
                str(job.output_path),
                "--output",
                str(report_path),
            ]
            report_command.append("--mention-praslin")
            report_result = subprocess.run(
                report_command,
                cwd=PROJECT_ROOT,
                env=env,
                text=True,
                capture_output=True,
                timeout=None,
                check=False,
            )
            stdout += report_result.stdout
            stderr += report_result.stderr

        with JOBS_LOCK:
            job.status = "done" if result.returncode == 0 else "failed"
            job.returncode = result.returncode
            job.stdout = stdout
            job.stderr = stderr
            job.finished_at = datetime.now(timezone.utc)
    except Exception as exc:  # pragma: no cover - defensive for the web worker.
        with JOBS_LOCK:
            job.status = "failed"
            job.error = str(exc)
            job.finished_at = datetime.now(timezone.utc)


def create_job(fields: dict[str, list[str]]) -> Job:
    command, output_path, dry_run = build_search_command(fields)
    report_value = DEFAULT_REPORT_OUTPUT
    report_path = rel_path(report_value) if report_value and not dry_run else None
    job = Job(
        id=uuid.uuid4().hex[:12],
        command=command,
        output_path=output_path,
        report_path=report_path,
        dry_run=dry_run,
    )
    with JOBS_LOCK:
        JOBS[job.id] = job
    thread = threading.Thread(target=run_job, args=(job.id,), daemon=True)
    thread.start()
    return job


def render_form() -> str:
    return """
    <section>
      <h2>Параметры поиска</h2>
      <form method="post" action="/run" class="search-form">
        <div class="grid">
          <label>Откуда <input name="origin" value="MOW" maxlength="8"></label>
          <label>Куда <input name="destinations" value="ZNZ,SEZ,PRI"></label>
          <label>Ночей <input name="nights" value="12,13,14"></label>
          <label>Взрослые <input type="number" name="adults" min="0" value="1"></label>
          <label>Класс перелёта <input name="cabin_class" value="Economy"></label>
          <label>Макс. длительность, часов <input type="number" name="max_duration_hours" min="1" value="36"></label>
          <label>Размер топа <input type="number" name="top_limit" min="1" value="10"></label>
          <label>Параллельность <input type="number" name="concurrency" min="1" value="10"></label>
          <label>Пауза между запросами, сек <input type="number" step="0.1" name="request_delay" min="0" value="0.3"></label>
          <label>Лимит запросов <input type="number" name="limit" min="1" placeholder="пусто = все"></label>
        </div>
        <div class="windows-block">
          <div class="block-title">Окна дат вылета</div>
          <div id="windows-list" class="windows-list">
            <div class="window-row">
              <label>Начало <input type="date" name="window_start" value="2026-08-01"></label>
              <label>Конец <input type="date" name="window_end" value="2026-08-12"></label>
              <button class="secondary-button remove-window" type="button">Удалить</button>
            </div>
            <div class="window-row">
              <label>Начало <input type="date" name="window_start" value="2026-08-28"></label>
              <label>Конец <input type="date" name="window_end" value="2026-09-10"></label>
              <button class="secondary-button remove-window" type="button">Удалить</button>
            </div>
          </div>
          <button class="secondary-button" id="add-window" type="button">Добавить окно</button>
        </div>
        <div class="request-counter" id="request-counter">
          Будет выполнено: 0 поисковых запросов.
        </div>
        <div class="request-indicator" aria-label="Оценка объёма запуска">
          <div class="request-progress">
            <div class="request-progress-fill" id="request-progress-fill"></div>
          </div>
          <div class="request-progress-label" id="request-progress-label">
            Заполните параметры поиска.
          </div>
        </div>
        <div class="checks">
          <label><input type="checkbox" name="dry_run"> Dry run без вызова API</label>
        </div>
        <button type="submit">Запустить поиск</button>
      </form>
    </section>
    """


def collect_airline_suggestions(data: dict[str, Any] | None) -> list[str]:
    if not data:
        return []

    options: list[dict[str, Any]] = []
    options.extend(data.get("top_by_price") or [])
    options.extend(data.get("top_by_score") or [])
    for key in ("best_by_destination", "cheapest_by_destination"):
        for destination_options in (data.get(key) or {}).values():
            options.extend(destination_options or [])

    return sorted(
        {
            str(airline).strip().upper()
            for option in options
            for airline in option.get("airlines") or []
            if airline
        }
    )


def render_airline_analysis_form() -> str:
    latest = read_json(rel_path(DEFAULT_BULK_OUTPUT))
    current = read_json(rel_path(DEFAULT_AIRLINE_OUTPUT))
    selected = ((current or {}).get("search_meta") or {}).get("airline_filter", "")
    suggestions = collect_airline_suggestions(latest)
    options = "".join(f"<option value='{esc(code)}'></option>" for code in suggestions)
    current_link = ""
    if current:
        current_link = (
            "<a class='secondary-link' href='/airline-analysis'>"
            f"Открыть последний анализ: {esc(selected)}</a>"
        )

    return f"""
    <section>
      <h2>Повторный анализ по авиакомпании</h2>
      <form method="post" action="/analyze-airline" class="airline-analysis-form">
        <label>
          Код авиакомпании
          <input name="airline" value="{esc(selected)}" list="airline-options"
                 maxlength="3" placeholder="Например, SU" required>
          <datalist id="airline-options">{options}</datalist>
        </label>
        <button type="submit">Построить анализ</button>
      </form>
      <p class="muted">
        Использует сохранённый полный файл вариантов и не выполняет новые API-запросы.
      </p>
      {current_link}
    </section>
    """


def render_airline_analysis() -> str:
    output_path = rel_path(DEFAULT_AIRLINE_OUTPUT)
    data = read_json(output_path)
    if not data:
        return (
            render_airline_analysis_form()
            + "<section><p class='muted'>Фильтрованный анализ ещё не построен.</p></section>"
        )

    airline = (data.get("search_meta") or {}).get("airline_filter", "-")
    report_path = rel_path(DEFAULT_AIRLINE_REPORT_OUTPUT)
    report_link = ""
    if report_path.exists():
        report_link = "<a href='/airline-report'>Открыть Markdown-отчёт</a>"
    header = f"""
    <section>
      <h2>Анализ по авиакомпании {esc(airline)}</h2>
      <p>{report_link}</p>
    </section>
    """
    return (
        render_airline_analysis_form()
        + header
        + render_analytics(data, output_path)
    )


def render_clear_section() -> str:
    return """
    <section class="danger-zone">
      <h2>Очистка результатов</h2>
      <p class="muted">
        Удаляет сгенерированные файлы из <code>data/raw</code>, <code>data/clean</code>,
        лог <code>data/bulk_run.log</code> и список запусков на этой странице.
      </p>
      <form method="post" action="/clear" onsubmit="return confirm('Удалить все результаты поиска, отчёты, raw JSON и список запусков?');">
        <button class="danger-button" type="submit">Очистить всё</button>
      </form>
    </section>
    """


def render_clear_notice(query: dict[str, list[str]]) -> str:
    if "cleared" not in query:
        return ""
    deleted = (query.get("deleted") or ["0"])[0]
    jobs = (query.get("jobs") or ["0"])[0]
    errors = (query.get("errors") or ["0"])[0]
    if errors != "0":
        return (
            "<section class='notice error'>"
            f"<h2>Очистка выполнена с ошибками</h2><p>Удалено файлов: {esc(deleted)}. "
            f"Очищено запусков: {esc(jobs)}. Ошибок: {esc(errors)}.</p>"
            "</section>"
        )
    return (
        "<section class='notice success'>"
        f"<h2>Очистка выполнена</h2><p>Удалено файлов: {esc(deleted)}. "
        f"Очищено запусков: {esc(jobs)}.</p>"
        "</section>"
    )


def render_jobs(current: Job | None = None) -> str:
    with JOBS_LOCK:
        jobs = list(JOBS.values())[-10:]
    if not jobs:
        return ""
    items = []
    for job in reversed(jobs):
        active = " active" if current and current.id == job.id else ""
        items.append(
            f"<li class='{active}'><a href='/job?id={esc(job.id)}'>{esc(job.id)}</a> "
            f"<span>{esc(job.status)}</span> <code>{esc(' '.join(job.command[:4]))} ...</code></li>"
        )
    return "<section><h2>Последние запуски</h2><ul class='jobs'>" + "".join(items) + "</ul></section>"


def render_job(job: Job | None) -> str:
    if not job:
        return ""
    refresh = ""
    if job.status in {"queued", "running"}:
        refresh = "<meta http-equiv='refresh' content='3'>"
    command = " ".join(job.command)
    output_data = read_json(job.output_path) if job.output_path and job.output_path.exists() else None
    analytics = render_analytics(output_data, job.output_path)
    report_link = ""
    if job.report_path and job.report_path.exists():
        report_link = f"<p><a href='/report?id={esc(job.id)}'>Открыть Markdown-отчет</a></p>"
    return f"""
    {refresh}
    <section>
      <h2>Запуск {esc(job.id)}</h2>
      <div class="metrics">
        <div class="metric"><span>Статус</span><strong>{esc(job.status)}</strong></div>
        <div class="metric"><span>Код</span><strong>{esc(job.returncode)}</strong></div>
      </div>
      <p><code>{esc(command)}</code></p>
      {report_link}
      {f"<p class='error'>{esc(job.error)}</p>" if job.error else ""}
      <details><summary>stdout</summary><pre>{esc(job.stdout)}</pre></details>
      <details><summary>stderr</summary><pre>{esc(job.stderr)}</pre></details>
    </section>
    {analytics}
    """


def page(title: str, body: str) -> bytes:
    document = f"""<!doctype html>
    <html lang="ru">
    <head>
      <meta charset="utf-8">
      <meta name="viewport" content="width=device-width, initial-scale=1">
      <title>{esc(title)}</title>
      <style>
        :root {{ color-scheme: light; --line:#d8dee8; --bg:#f7f8fb; --ink:#172033; --muted:#687385; --accent:#2459d6; }}
        * {{ box-sizing: border-box; }}
        body {{ margin: 0; font: 14px/1.45 -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; color: var(--ink); background: var(--bg); }}
        header {{ padding: 18px 28px; background: #fff; border-bottom: 1px solid var(--line); }}
        .header-inner {{ display: flex; align-items: center; justify-content: space-between; gap: 18px; }}
        nav {{ display: flex; gap: 12px; flex-wrap: wrap; }}
        nav a {{ text-decoration: none; font-weight: 700; }}
        main {{ width: min(1440px, 100%); margin: 0 auto; padding: 22px; }}
        h1 {{ margin: 0; font-size: 24px; }}
        h2 {{ margin: 0 0 14px; font-size: 18px; }}
        h3 {{ margin: 18px 0 10px; font-size: 16px; }}
        section {{ margin: 0 0 18px; padding: 18px; background: #fff; border: 1px solid var(--line); border-radius: 8px; }}
        .grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(210px, 1fr)); gap: 12px; }}
        .airline-analysis-form {{ display: grid; grid-template-columns: minmax(220px, 360px) auto; gap: 12px; align-items: end; }}
        .airline-analysis-form button {{ margin-top: 0; }}
        .secondary-link {{ display: inline-block; margin-top: 4px; font-weight: 700; }}
        label {{ display: grid; gap: 6px; font-weight: 600; }}
        input, select {{ width: 100%; padding: 9px 10px; border: 1px solid #bfc7d4; border-radius: 6px; font: inherit; background: #fff; }}
        button {{ margin-top: 14px; padding: 10px 16px; border: 0; border-radius: 6px; background: var(--accent); color: #fff; font-weight: 700; cursor: pointer; }}
        .title-link {{ color: var(--ink); text-decoration: none; }}
        .windows-block {{ margin-top: 14px; padding-top: 14px; border-top: 1px solid var(--line); }}
        .block-title {{ margin-bottom: 10px; font-weight: 800; }}
        .windows-list {{ display: grid; gap: 10px; }}
        .window-row {{ display: grid; grid-template-columns: minmax(170px, 1fr) minmax(170px, 1fr) auto; gap: 12px; align-items: end; }}
        .secondary-button {{ background: #eef2f8; color: var(--ink); border: 1px solid var(--line); }}
        .remove-window {{ margin-top: 0; }}
        .request-counter {{ margin-top: 14px; padding: 12px; border: 1px solid var(--line); border-radius: 8px; background: #f8fbff; font-weight: 800; }}
        .request-indicator {{ margin-top: 10px; display: grid; gap: 7px; }}
        .request-progress {{ height: 10px; overflow: hidden; border-radius: 999px; background: #e6ebf3; border: 1px solid var(--line); }}
        .request-progress-fill {{ width: 0%; height: 100%; border-radius: inherit; background: linear-gradient(90deg, #2459d6, #4b7cff); transition: width 160ms ease; }}
        .request-progress-label {{ color: var(--muted); font-size: 12px; }}
        .search-form.is-submitting .request-progress-fill {{ width: 100% !important; animation: loading-stripes 0.9s linear infinite; background: repeating-linear-gradient(45deg, #2459d6 0 12px, #4b7cff 12px 24px); }}
        @keyframes loading-stripes {{ from {{ background-position: 0 0; }} to {{ background-position: 34px 0; }} }}
        .danger-zone {{ border-color: #f0b8b8; background: #fffafa; }}
        .danger-button {{ background: #b42318; }}
        .notice.success {{ border-color: #a7d7b3; background: #f3fbf5; }}
        .checks {{ display: flex; flex-wrap: wrap; gap: 18px; margin-top: 14px; }}
        .checks label {{ display: flex; align-items: center; gap: 8px; }}
        .checks input {{ width: auto; }}
        .metrics {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(145px, 1fr)); gap: 10px; }}
        .metric {{ padding: 12px; border: 1px solid var(--line); border-radius: 8px; background: #fafbfe; }}
        .metric span {{ display: block; color: var(--muted); font-size: 12px; }}
        .metric strong {{ display: block; margin-top: 3px; font-size: 18px; }}
        .table-wrap {{ overflow: auto; border: 1px solid var(--line); border-radius: 8px; }}
        table {{ width: 100%; border-collapse: collapse; background: #fff; }}
        th, td {{ padding: 9px 10px; border-bottom: 1px solid var(--line); text-align: left; vertical-align: top; white-space: nowrap; }}
        th {{ background: #eef2f8; font-size: 12px; }}
        code, pre {{ font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; }}
        pre {{ overflow: auto; padding: 12px; background: #111827; color: #e5e7eb; border-radius: 8px; }}
        .muted {{ color: var(--muted); }}
        .error {{ color: #b42318; font-weight: 700; }}
        .jobs {{ list-style: none; padding: 0; margin: 0; }}
        .jobs li {{ display: flex; gap: 10px; padding: 8px 0; border-bottom: 1px solid var(--line); }}
        .jobs .active {{ font-weight: 700; }}
        .markdown-report {{ max-width: 1180px; margin: 0 auto; padding: 26px; background: #fff; border: 1px solid var(--line); border-radius: 8px; }}
        .markdown-report h1 {{ margin: 0 0 14px; font-size: 28px; }}
        .markdown-report h2 {{ margin: 26px 0 12px; padding-top: 12px; border-top: 1px solid var(--line); font-size: 20px; }}
        .markdown-report h3 {{ margin: 20px 0 10px; font-size: 17px; }}
        .markdown-report p {{ margin: 10px 0; }}
        .markdown-report ul {{ margin: 10px 0 14px 22px; padding: 0; }}
        .markdown-report li {{ margin: 5px 0; }}
        .markdown-report .table-wrap {{ margin: 12px 0 18px; }}
        .md-table th, .md-table td {{ white-space: normal; }}
        .help-table th {{ width: 230px; }}
        a {{ color: var(--accent); }}
        @media (max-width: 680px) {{
          .window-row {{ grid-template-columns: 1fr; }}
          .airline-analysis-form {{ grid-template-columns: 1fr; }}
          .airline-analysis-form button {{ width: 100%; }}
          .remove-window {{ width: 100%; }}
        }}
      </style>
      <script>
        function parseCsvCount(value) {{
          return value.split(",").map((item) => item.trim()).filter(Boolean).length;
        }}

        function inclusiveDays(startValue, endValue) {{
          if (!startValue || !endValue) return 0;
          const start = new Date(startValue + "T00:00:00");
          const end = new Date(endValue + "T00:00:00");
          if (Number.isNaN(start.getTime()) || Number.isNaN(end.getTime()) || end < start) return 0;
          return Math.floor((end - start) / 86400000) + 1;
        }}

        function formatDuration(seconds) {{
          const total = Math.max(0, Math.round(seconds));
          const hours = Math.floor(total / 3600);
          const minutes = Math.floor((total % 3600) / 60);
          const secs = total % 60;
          const parts = [];
          if (hours) parts.push(`${{hours}} ч`);
          if (minutes || hours) parts.push(`${{minutes}} мин`);
          if (!hours && secs) parts.push(`${{secs}} сек`);
          return parts.join(" ") || "0 сек";
        }}

        function updateRequestCounter() {{
          const form = document.querySelector(".search-form");
          const counter = document.getElementById("request-counter");
          const progressFill = document.getElementById("request-progress-fill");
          const progressLabel = document.getElementById("request-progress-label");
          if (!form || !counter) return;

          const destinations = parseCsvCount(form.elements.destinations?.value || "");
          const nights = parseCsvCount(form.elements.nights?.value || "");
          const windows = Array.from(document.querySelectorAll(".window-row"));
          const departureDays = windows.reduce((sum, row) => {{
            const start = row.querySelector('input[name="window_start"]')?.value || "";
            const end = row.querySelector('input[name="window_end"]')?.value || "";
            return sum + inclusiveDays(start, end);
          }}, 0);
          const planned = destinations * nights * departureDays;
          const limitRaw = form.elements.limit?.value || "";
          const limit = limitRaw ? Number.parseInt(limitRaw, 10) : 0;
          const executed = limit > 0 ? Math.min(limit, planned) : planned;
          const concurrencyRaw = form.elements.concurrency?.value || "1";
          const concurrency = Math.max(1, Number.parseInt(concurrencyRaw, 10) || 1);
          const delayRaw = form.elements.request_delay?.value || "0";
          const requestDelay = Math.max(0, Number.parseFloat(delayRaw) || 0);
          const sequentialSeconds = executed * 12;
          const parallelBatches = Math.ceil(executed / concurrency);
          const parallelSeconds = executed > 0
            ? Math.max(parallelBatches * 12, (executed - 1) * requestDelay + 12)
            : 0;
          const percent = planned > 0 ? Math.round((executed / planned) * 100) : 0;
          const limitText = limit > 0 ? ` с учётом лимита ${{limit}}` : "";
          counter.textContent = `Будет выполнено: ${{executed}} поисковых запросов из ${{planned}} возможных${{limitText}}. Среднее время: ~${{formatDuration(parallelSeconds)}} при параллельности ${{concurrency}}; по одному: ~${{formatDuration(sequentialSeconds)}}.`;
          if (progressFill) progressFill.style.width = `${{Math.min(100, percent)}}%`;
          if (progressLabel) {{
            progressLabel.textContent = planned > 0
              ? `Индикатор объёма запуска: ${{percent}}% выбранных комбинаций. 1 поиск ≈ 12 сек.`
              : "Заполните параметры поиска.";
          }}
        }}

        function updateWindowRemoveButtons() {{
          const rows = Array.from(document.querySelectorAll(".window-row"));
          rows.forEach((row) => {{
            const button = row.querySelector(".remove-window");
            if (button) button.disabled = rows.length <= 1;
          }});
        }}

        function addWindowRow(startValue = "", endValue = "") {{
          const list = document.getElementById("windows-list");
          if (!list) return;
          const row = document.createElement("div");
          row.className = "window-row";
          row.innerHTML = `
            <label>Начало <input type="date" name="window_start" value="${{startValue}}"></label>
            <label>Конец <input type="date" name="window_end" value="${{endValue}}"></label>
            <button class="secondary-button remove-window" type="button">Удалить</button>
          `;
          list.appendChild(row);
          updateWindowRemoveButtons();
          updateRequestCounter();
        }}

        document.addEventListener("DOMContentLoaded", () => {{
          document.getElementById("add-window")?.addEventListener("click", () => addWindowRow());
          document.addEventListener("click", (event) => {{
            const target = event.target;
            if (!(target instanceof HTMLElement) || !target.classList.contains("remove-window")) return;
            const rows = document.querySelectorAll(".window-row");
            if (rows.length <= 1) return;
            target.closest(".window-row")?.remove();
            updateWindowRemoveButtons();
            updateRequestCounter();
          }});
          document.addEventListener("input", (event) => {{
            const target = event.target;
            if (target instanceof HTMLInputElement && target.closest(".search-form")) {{
              updateRequestCounter();
            }}
          }});
          document.querySelector(".search-form")?.addEventListener("submit", (event) => {{
            const form = event.currentTarget;
            if (form instanceof HTMLFormElement) {{
              form.classList.add("is-submitting");
              const progressLabel = document.getElementById("request-progress-label");
              if (progressLabel) progressLabel.textContent = "Запускаю поиск...";
            }}
          }});
          updateWindowRemoveButtons();
          updateRequestCounter();
        }});
      </script>
    </head>
    <body>
      <header>
        <div class="header-inner">
          <h1><a class="title-link" href="/">Flight Search Web UI</a></h1>
          <nav>
            <a href="/">Поиск</a>
            <a href="/airline-analysis">Анализ по авиакомпании</a>
            <a href="/help">Справка по полям</a>
            <a href="/report">Последний отчёт</a>
          </nav>
        </div>
      </header>
      <main>{body}</main>
    </body>
    </html>"""
    return document.encode("utf-8")


class Handler(BaseHTTPRequestHandler):
    def send_html(self, body: bytes, status: int = 200) -> None:
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)
        if parsed.path == "/":
            latest = read_json(PROJECT_ROOT / DEFAULT_BULK_OUTPUT)
            body = (
                render_clear_notice(query)
                + render_form()
                + render_airline_analysis_form()
                + render_clear_section()
                + render_jobs()
                + render_analytics(latest, PROJECT_ROOT / DEFAULT_BULK_OUTPUT)
            )
            self.send_html(page("Flight Search Web UI", body))
            return

        if parsed.path == "/help":
            self.send_html(page("Справка по полям", render_help()))
            return

        if parsed.path == "/airline-analysis":
            self.send_html(
                page("Анализ по авиакомпании", render_airline_analysis())
            )
            return

        if parsed.path == "/airline-report":
            report_path = rel_path(DEFAULT_AIRLINE_REPORT_OUTPUT)
            if not report_path.exists():
                self.send_html(
                    page(
                        "Report not found",
                        "<section><h2>Отчёт по авиакомпании не найден</h2></section>",
                    ),
                    404,
                )
                return
            report = read_text(report_path)
            if report is None:
                self.send_html(
                    page(
                        "Report not found",
                        "<section><h2>Отчёт не прочитан</h2></section>",
                    ),
                    404,
                )
                return
            source = f"<p class='muted'>Источник: {esc(report_path)}</p>"
            self.send_html(
                page(
                    "Отчёт по авиакомпании",
                    source + render_markdown(report),
                )
            )
            return

        if parsed.path == "/job":
            job_id = (query.get("id") or [""])[0]
            with JOBS_LOCK:
                job = JOBS.get(job_id)
            body = render_form() + render_clear_section() + render_jobs(job) + render_job(job)
            self.send_html(page(f"Job {job_id}", body), 200 if job else 404)
            return

        if parsed.path == "/report":
            job_id = (query.get("id") or [""])[0]
            with JOBS_LOCK:
                job = JOBS.get(job_id)
            report_path = job.report_path if job and job.report_path else PROJECT_ROOT / DEFAULT_REPORT_OUTPUT
            if not report_path.exists():
                self.send_html(page("Report not found", "<section><h2>Отчет не найден</h2></section>"), 404)
                return
            report = read_text(report_path)
            if report is None:
                self.send_html(page("Report not found", "<section><h2>Отчет не прочитан</h2></section>"), 404)
                return
            source = f"<p class='muted'>Источник: {esc(report_path)}</p>"
            self.send_html(page("Markdown report", source + render_markdown(report)))
            return

        self.send_html(page("Not found", "<section><h2>Страница не найдена</h2></section>"), 404)

    def do_POST(self) -> None:
        parsed_path = urlparse(self.path).path
        if parsed_path == "/clear":
            result = clear_generated_data()
            self.send_response(303)
            self.send_header(
                "Location",
                "/?cleared=1"
                f"&deleted={result['deleted_count']}"
                f"&jobs={result['jobs_cleared']}"
                f"&errors={len(result['errors'])}",
            )
            self.end_headers()
            return

        if parsed_path == "/analyze-airline":
            length = int(self.headers.get("Content-Length", "0"))
            fields = parse_qs(self.rfile.read(length).decode("utf-8"))
            airline = form_value(fields, "airline")
            try:
                build_airline_analysis(airline)
            except (OSError, ValueError, json.JSONDecodeError) as exc:
                body = (
                    render_airline_analysis_form()
                    + f"<section class='notice error'><h2>Анализ не построен</h2>"
                    f"<p>{esc(exc)}</p></section>"
                )
                self.send_html(page("Ошибка анализа", body), 400)
                return
            self.send_response(303)
            self.send_header("Location", "/airline-analysis")
            self.end_headers()
            return

        if parsed_path != "/run":
            self.send_html(page("Not found", "<section><h2>Страница не найдена</h2></section>"), 404)
            return
        length = int(self.headers.get("Content-Length", "0"))
        fields = parse_qs(self.rfile.read(length).decode("utf-8"))
        job = create_job(fields)
        self.send_response(303)
        self.send_header("Location", f"/job?id={job.id}")
        self.end_headers()

    def log_message(self, format: str, *args: Any) -> None:
        print(f"[web] {self.address_string()} - {format % args}", file=sys.stderr)


def main() -> int:
    args = parse_args()
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    url = f"http://{args.host}:{args.port}"
    print(f"Flight Search Web UI: {url}")
    print("Press Ctrl+C to stop.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping.")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
