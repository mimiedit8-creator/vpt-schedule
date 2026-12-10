"""Reliable schedule ingestion.

The bot only caches a day when the source explicitly associates rows with that
weekday/date. It never copies one timetable to seven days.
"""
from __future__ import annotations

import asyncio
import csv
import hashlib
import io
import logging
import re
from datetime import date, datetime, timedelta
from pathlib import PurePosixPath
from urllib.parse import urljoin, urlparse, parse_qs

import aiohttp
from bs4 import BeautifulSoup
from app.config import settings
from app.db import db

log = logging.getLogger(__name__)
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; VPTScheduleBot/2.0)"}
WEEKDAYS = {
    "понедельник": 0, "пн": 0,
    "вторник": 1, "вт": 1,
    "среда": 2, "ср": 2,
    "четверг": 3, "чт": 3,
    "пятница": 4, "пт": 4,
    "суббота": 5, "сб": 5,
    "воскресенье": 6, "вс": 6,
}
GROUP_RE = re.compile(r"(?<![А-ЯЁA-Z0-9])РКЛ\s*[-–—]?\s*3(?![А-ЯЁA-Z0-9])", re.I)


def _clean(value: object) -> str:
    return " ".join(str(value or "").replace("\xa0", " ").split())


def _target_date(day_name: str, today: date) -> date:
    offset = WEEKDAYS[day_name.lower().strip()]
    return today + timedelta(days=(offset - today.weekday()) % 7)


def _date_from_text(text: str, today: date) -> date | None:
    value = _clean(text).lower()
    m = re.search(r"(?<!\d)(\d{1,2})[./](\d{1,2})(?:[./](\d{2,4}))?", value)
    if m:
        year = int(m.group(3)) if m.group(3) else today.year
        if year < 100:
            year += 2000
        try:
            return date(year, int(m.group(2)), int(m.group(1)))
        except ValueError:
            return None
    for name in sorted(WEEKDAYS, key=len, reverse=True):
        if re.search(rf"(?<![а-яё]){re.escape(name)}(?![а-яё])", value):
            return _target_date(name, today)
    return None


def _rows_to_days(rows: list[list[str]], group: str, today: date) -> dict[date, list[str]]:
    """Read table-like rows; a group row is assigned only under an explicit day/date."""
    result: dict[date, list[str]] = {}
    current_day: date | None = None
    for cells in rows:
        cells = [_clean(c) for c in cells]
        cells = [c for c in cells if c]
        if not cells:
            continue
        joined = " | ".join(cells)
        detected = _date_from_text(joined, today)
        # Date/day headings commonly occupy their own row.
        if detected:
            current_day = detected
        if GROUP_RE.search(joined) and current_day:
            # Remove unrelated groups from the row, but retain the full lesson cells.
            if GROUP_RE.search(joined) and (not group or group.lower() in joined.lower() or GROUP_RE.search(group)):
                result.setdefault(current_day, []).append(joined)
    return result


def _html_rows(content: str) -> list[list[str]]:
    soup = BeautifulSoup(content, "html.parser")
    result = []
    for table in soup.find_all("table"):
        for tr in table.find_all("tr"):
            cells = [_clean(c.get_text(" ", strip=True)) for c in tr.find_all(["th", "td"])]
            if cells:
                result.append(cells)
    if not result:
        for line in soup.get_text("\n").splitlines():
            line = _clean(line)
            if line:
                result.append([line])
    return result


def _xlsx_rows(content: bytes) -> list[list[str]]:
    from openpyxl import load_workbook
    book = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
    rows: list[list[str]] = []
    for sheet in book.worksheets:
        for row in sheet.iter_rows(values_only=True):
            cells = [_clean(v) for v in row if v is not None and _clean(v)]
            if cells:
                rows.append(cells)
    book.close()
    return rows


def _pdf_rows(content: bytes) -> list[list[str]]:
    from pypdf import PdfReader
    reader = PdfReader(io.BytesIO(content))
    rows: list[list[str]] = []
    for page in reader.pages:
        for line in (page.extract_text() or "").splitlines():
            line = _clean(line)
            if line:
                rows.append([line])
    return rows


def _csv_rows(content: bytes) -> list[list[str]]:
    text = content.decode("utf-8-sig", errors="replace")
    sample = text[:2048]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=";,\t")
    except csv.Error:
        dialect = csv.excel
    return [[_clean(c) for c in row] for row in csv.reader(io.StringIO(text), dialect) if row]


async def _download(session: aiohttp.ClientSession, url: str) -> tuple[bytes, str, str]:
    async with session.get(url, headers=HEADERS, timeout=aiohttp.ClientTimeout(total=35)) as response:
        response.raise_for_status()
        data = await response.read()
        if len(data) > 15 * 1024 * 1024:
            raise RuntimeError("Файл расписания больше 15 МБ — загрузка остановлена.")
        return data, response.headers.get("Content-Type", "").lower(), response.url.path.lower()


async def discover_schedule_url(session: aiohttp.ClientSession) -> str | None:
    if settings.schedule_url:
        return settings.schedule_url
    async with session.get(settings.vpt_students_url, headers=HEADERS,
                           timeout=aiohttp.ClientTimeout(total=20)) as response:
        response.raise_for_status()
        html = await response.text()
    soup = BeautifulSoup(html, "html.parser")
    for link in soup.find_all("a", href=True):
        label = _clean(link.get_text(" ", strip=True)).lower()
        if "расписание занятий" in label:
            return urljoin(settings.vpt_students_url, link["href"])
    return None


async def _resolve_drive_folder(session: aiohttp.ClientSession, url: str) -> str:
    """Resolve a public Google Drive folder to one unambiguous schedule file."""
    parsed = urlparse(url)
    match = re.search(r"/folders/([A-Za-z0-9_-]+)", parsed.path)
    if parsed.netloc.endswith("drive.google.com") and match:
        folder_id = match.group(1)
        resource_key = parse_qs(parsed.query).get("resourcekey", [""])[0]
        embedded = f"https://drive.google.com/embeddedfolderview?id={folder_id}"
        if resource_key:
            embedded += f"&resourcekey={resource_key}"
        embedded += "#list"
        async with session.get(embedded, headers=HEADERS,
                               timeout=aiohttp.ClientTimeout(total=25)) as response:
            response.raise_for_status()
            html = await response.text()
        soup = BeautifulSoup(html, "html.parser")
        entries = []
        for entry in soup.select(".flip-entry[data-id]"):
            title_node = entry.select_one(".flip-entry-title")
            title = _clean(title_node.get_text(" ", strip=True) if title_node else "")
            file_id = entry.get("data-id")
            if file_id and title and not title.startswith("."):
                entries.append((title, file_id))
        group_entries = [item for item in entries if GROUP_RE.search(item[0])]
        candidates = group_entries or [item for item in entries if not item[0].startswith("Папка:")]
        if len(candidates) != 1:
            names = ", ".join(name for name, _ in candidates[:8]) or "файлы не обнаружены"
            raise RuntimeError(
                "В папке Google Drive нет однозначного файла расписания для РКЛ-3. "
                f"Найдено: {names}. Укажи прямую ссылку на нужный файл в SCHEDULE_URL."
            )
        title, file_id = candidates[0]
        if "spreadsheet" in title.lower() or title.lower().endswith((".xlsx", ".xlsm")):
            return f"https://docs.google.com/spreadsheets/d/{file_id}/export?format=xlsx"
        return f"https://drive.google.com/uc?export=download&id={file_id}"
    return url


async def _read_schedule(session: aiohttp.ClientSession, url: str, today: date) -> tuple[dict[date, list[str]], str]:
    url = await _resolve_drive_folder(session, url)
    data, content_type, path = await _download(session, url)
    fingerprint = hashlib.sha256(data).hexdigest()
    suffix = PurePosixPath(path).suffix
    if "html" in content_type or suffix in ("", ".html", ".htm"):
        text = data.decode("utf-8", errors="replace")
        rows = _html_rows(text)
    elif "spreadsheet" in content_type or suffix in (".xlsx", ".xlsm"):
        rows = await asyncio.to_thread(_xlsx_rows, data)
    elif "pdf" in content_type or suffix == ".pdf":
        rows = await asyncio.to_thread(_pdf_rows, data)
    elif "csv" in content_type or suffix == ".csv":
        rows = _csv_rows(data)
    else:
        raise RuntimeError(f"Формат расписания не поддерживается ({content_type or suffix or 'неизвестен'}).")
    return _rows_to_days(rows, settings.schedule_group, today), fingerprint


async def refresh_schedule(bot=None) -> tuple[bool, str]:
    try:
        today = date.today()
        async with aiohttp.ClientSession() as session:
            url = await discover_schedule_url(session)
            if not url:
                return False, "На официальной странице ВПТ не найдена ссылка на расписание."
            days, fingerprint = await _read_schedule(session, url, today)
        if not days:
            return False, (
                "Файл расписания получен, но не удалось надёжно связать строки РКЛ-3 "
                "с конкретными днями. Старый кэш оставлен без изменений."
            )
        # Compare the source file itself, not just the current weekday.
        cur = await db().execute("SELECT value FROM schedule_state WHERE key='source_sha256'")
        previous = await cur.fetchone()
        changed = bool(previous and previous["value"] != fingerprint)

        # Replace only dates explicitly present in the source; never clone one day to another.
        for day, entries in days.items():
            body = "\n".join(entries)
            await db().execute(
                "INSERT INTO schedule_cache(day, body, updated_at) VALUES(?,?,CURRENT_TIMESTAMP) "
                "ON CONFLICT(day) DO UPDATE SET body=excluded.body, updated_at=CURRENT_TIMESTAMP",
                (day.isoformat(), body),
            )
        await db().execute(
            "INSERT INTO schedule_state(key, value, updated_at) VALUES('source_sha256', ?, CURRENT_TIMESTAMP) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=CURRENT_TIMESTAMP",
            (fingerprint,),
        )
        await db().commit()

        if changed and bot is not None:
            cur = await db().execute("SELECT user_id FROM users")
            users = await cur.fetchall()
            notice = "🔔 Расписание ВПТ обновилось! Открой раздел «Расписание», чтобы увидеть актуальные пары РКЛ-3."
            for user in users:
                try:
                    await bot.send_message(user["user_id"], notice)
                except Exception:
                    log.info("Could not notify user %s about schedule update", user["user_id"])
        return True, f"Обновлено дней: {len(days)}. Изменений в файле: {'да' if changed else 'нет'}. Источник: {url}"
    except Exception as exc:
        log.exception("Schedule refresh failed")
        return False, f"Не удалось обновить расписание: {type(exc).__name__}: {exc}"


async def get_cached_schedule(day: date):
    cur = await db().execute(
        "SELECT body, updated_at FROM schedule_cache WHERE day=?", (day.isoformat(),)
    )
    return await cur.fetchone()


async def format_schedule(day: date) -> str:
    row = await get_cached_schedule(day)
    if not row:
        return (
            f"📅 РКЛ-3 · {day.strftime('%d.%m.%Y')}\n\n"
            "Подтверждённого расписания на эту дату пока нет. "
            "Нажми «Обновить» — я проверю официальный источник."
        )
    return (
        f"📅 <b>РКЛ-3 · {day.strftime('%d.%m.%Y')}</b>\n\n"
        f"{row['body']}\n\n<i>Обновлено: {row['updated_at']}</i>"
    )
