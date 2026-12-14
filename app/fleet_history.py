"""Load scan sessions from every tablet backup in Firebase.

Admin History uses this so a signed-in admin can search sessions that live
on other devices, not only this PC's scanner.db.
"""

from __future__ import annotations

import io
import json
import re
import sqlite3
import tempfile
import zipfile
from datetime import date
from pathlib import Path
from typing import Any

from app.database import _parse_display_date
from app.paths import get_data_dir
from app.pdf_parser import ticket_from_dict, ticket_to_dict

_memory: dict[str, dict[str, Any]] = {}
# Bump when PDF parsing changes so old header-only caches are rebuilt.
_PARSER_VERSION = 2

_CHECKING_RE = re.compile(
    r"Checking\s+#(\d+)\s*-\s*Sales Order No:\s*([^\r\n]+)",
    re.IGNORECASE,
)
_ORDER_RE = re.compile(
    r"Order Date:\s*(.*?)\s{2,}Ship Date:\s*(.+)",
    re.IGNORECASE,
)
_PEOPLE_RE = re.compile(
    r"Picker:\s*(.*?)\s{2,}User:\s*(.*?)\s{2,}Checked:\s*"
    r"(\d{1,2}/\d{1,2}/\d{4})(?:\s+(\d{1,2}:\d{2}\s*[AP]M))?\s{2,}Boxes:\s*(.+)",
    re.IGNORECASE,
)
_STATUS_RE = re.compile(
    r"Status:\s*(\w+)\s{2,}Picking Correct:\s*(Yes|No)\s{2,}Item Correct:\s*(Yes|No)",
    re.IGNORECASE,
)


def get_cached_session(history_key: str) -> dict[str, Any] | None:
    """Return a session loaded earlier, or a local session for ``local:{id}``."""
    key = (history_key or "").strip()
    if not key:
        return None
    cached = _memory.get(key)
    if cached is not None:
        return cached
    if key.startswith("local:"):
        from app import database

        try:
            session_id = int(key.split(":", 1)[1])
        except ValueError:
            return None
        session = database.get_session(session_id)
        if not session:
            return None
        session["history_key"] = key
        session["remote"] = False
        session["source_label"] = "This PC"
        _memory[key] = session
        return session
    device_id, _, raw_id = key.partition(":")
    if not device_id or not raw_id:
        return None
    for row in _read_cache_sessions(device_id):
        if str(row.get("history_key") or "") == key:
            session = _rehydrate(row)
            _memory[key] = session
            return session
    return None


def load_fleet_sessions() -> tuple[list[dict[str, Any]], str]:
    """Download (or reuse) every device backup and return its sessions.

    The second value is a short warning when a backup could not be read.
    """
    from app import firebase_presence

    if not firebase_presence.is_configured():
        return [], "Firebase is not set up, so tablet sessions are unavailable."

    notes: list[str] = []
    sessions: list[dict[str, Any]] = []
    try:
        metas = firebase_presence.list_device_backup_metas()
    except Exception as exc:
        return [], f"Could not list tablet backups: {exc}"

    for meta in metas:
        device_id = str(meta.get("device_id") or "").strip()
        if not device_id:
            continue
        label = _source_label(meta)
        updated_at = str(meta.get("updated_at") or "")
        cached = _read_cache(device_id, updated_at) if updated_at else None
        if cached is not None:
            parsed = cached
        else:
            try:
                raw, detail = firebase_presence.download_device_scanner_backup(device_id)
                detail = {**meta, **(detail or {})}
                label = _source_label(detail)
                parsed = _sessions_from_backup(raw, detail)
                if updated_at:
                    _write_cache(device_id, updated_at, parsed)
            except Exception as exc:
                notes.append(f"{label}: {exc}")
                continue
        for row in parsed:
            session = _rehydrate(row)
            session["source_device_id"] = device_id
            session["source_label"] = label
            session["history_key"] = f"{device_id}:{session.get('id')}"
            session["remote"] = True
            sessions.append(session)
            _memory[session["history_key"]] = session
    return sessions, " ".join(notes)


def filter_sessions(
    sessions: list[dict[str, Any]],
    *,
    sales_order: str = "",
    date_from: str = "",
    date_to: str = "",
    status: str | None = None,
) -> list[dict[str, Any]]:
    sales_query = (sales_order or "").strip().upper()
    start = _parse_display_date(date_from)
    end = _parse_display_date(date_to)
    wanted = (status or "").strip()
    filtered: list[dict[str, Any]] = []
    for session in sessions:
        if wanted and wanted != "all" and (session.get("status") or "completed") != wanted:
            continue
        if sales_query and sales_query not in str(session.get("sales_order_no") or "").upper():
            continue
        if start or end:
            session_date = _parse_display_date(str(session.get("check_date") or ""))
            if session_date is None:
                continue
            if start and session_date < start:
                continue
            if end and session_date > end:
                continue
        filtered.append(session)
    filtered.sort(key=_sort_key, reverse=True)
    return filtered


def date_span(sessions: list[dict[str, Any]]) -> str:
    dates: list[date] = []
    for session in sessions:
        parsed = _parse_display_date(str(session.get("check_date") or ""))
        if parsed:
            dates.append(parsed)
    if not dates:
        return ""
    start, end = min(dates), max(dates)
    if start == end:
        return start.strftime("%d/%m/%Y")
    return f"{start.strftime('%d/%m/%Y')} to {end.strftime('%d/%m/%Y')}"


def _sort_key(session: dict[str, Any]) -> tuple[date, int]:
    parsed = _parse_display_date(str(session.get("check_date") or "")) or date.min
    try:
        session_id = int(session.get("id") or 0)
    except (TypeError, ValueError):
        session_id = 0
    return parsed, session_id


def _source_label(meta: dict[str, Any]) -> str:
    device = str(meta.get("device_label") or "").strip()
    user = str(meta.get("username") or "").strip()
    if device and user and user.casefold() not in device.casefold():
        return f"{device} ({user})"
    return device or user or str(meta.get("device_id") or "Tablet")


def _cache_path(device_id: str) -> Path:
    safe = re.sub(r"[^\w\-]+", "_", device_id)[:80] or "device"
    folder = get_data_dir() / "fleet_session_cache"
    folder.mkdir(parents=True, exist_ok=True)
    return folder / f"{safe}.json"


def _read_cache(device_id: str, updated_at: str) -> list[dict[str, Any]] | None:
    path = _cache_path(device_id)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    if int(data.get("parser_version") or 0) != _PARSER_VERSION:
        return None
    if str(data.get("updated_at") or "") != str(updated_at):
        return None
    rows = data.get("sessions")
    if not isinstance(rows, list):
        return None
    return [row for row in rows if isinstance(row, dict)]


def _read_cache_sessions(device_id: str) -> list[dict[str, Any]]:
    path = _cache_path(device_id)
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return []
    if int(data.get("parser_version") or 0) != _PARSER_VERSION:
        return []
    rows = data.get("sessions") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        return []
    return [row for row in rows if isinstance(row, dict)]


def _write_cache(device_id: str, updated_at: str, sessions: list[dict[str, Any]]) -> None:
    payload = {
        "parser_version": _PARSER_VERSION,
        "updated_at": updated_at,
        "sessions": [_to_cache_row(session) for session in sessions],
    }
    _cache_path(device_id).write_text(
        json.dumps(payload, default=str),
        encoding="utf-8",
    )


def _to_cache_row(session: dict[str, Any]) -> dict[str, Any]:
    row = {key: value for key, value in session.items() if key != "picking_ticket"}
    ticket = session.get("picking_ticket")
    if ticket is not None and hasattr(ticket, "order_number"):
        row["picking_ticket"] = ticket_to_dict(ticket)
    elif isinstance(ticket, dict):
        row["picking_ticket"] = ticket
    return row


def _rehydrate(row: dict[str, Any]) -> dict[str, Any]:
    session = dict(row)
    ticket = session.get("picking_ticket")
    if isinstance(ticket, dict):
        try:
            session["picking_ticket"] = ticket_from_dict(ticket)
        except Exception:
            session.pop("picking_ticket", None)
    elif isinstance(session.get("ticket_json"), str) and session.get("ticket_json"):
        try:
            session["picking_ticket"] = ticket_from_dict(json.loads(session["ticket_json"]))
        except Exception:
            pass
    session["remote"] = True
    return session


def _sessions_from_backup(raw: bytes, meta: dict[str, Any]) -> list[dict[str, Any]]:
    filename = str(meta.get("filename") or "").lower()
    mode = str(meta.get("output_mode") or "").lower()
    device_id = str(meta.get("device_id") or "").strip()
    label = _source_label(meta)
    if filename.endswith(".pdf") or mode == "pdf":
        return _sessions_from_pdf(raw, device_id=device_id, label=label)
    if filename.endswith(".json") or mode == "sessions_json":
        return _sessions_from_json(raw, device_id=device_id, label=label)
    if filename.endswith(".zip") or mode == "db_and_pdf":
        db_bytes = _sqlite_bytes_from_zip(raw)
        return _sessions_from_sqlite(db_bytes, device_id=device_id, label=label)
    return _sessions_from_sqlite(raw, device_id=device_id, label=label)


def _sessions_from_json(raw: bytes, *, device_id: str, label: str) -> list[dict[str, Any]]:
    payload = json.loads(raw.decode("utf-8"))
    rows = payload.get("sessions") if isinstance(payload, dict) else payload
    if not isinstance(rows, list):
        return []
    return [
        _normalize(row, device_id=device_id, label=label)
        for row in rows
        if isinstance(row, dict)
    ]


def _sqlite_bytes_from_zip(raw: bytes) -> bytes:
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        name = next((item for item in archive.namelist() if item.endswith("scanner.db")), "")
        if not name:
            raise FileNotFoundError("Backup ZIP has no scanner.db.")
        return archive.read(name)


def _sessions_from_sqlite(raw: bytes, *, device_id: str, label: str) -> list[dict[str, Any]]:
    if not raw.startswith(b"SQLite format 3"):
        raise ValueError("Backup is not a scanner database.")
    temp_path = ""
    try:
        with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as handle:
            handle.write(raw)
            temp_path = handle.name
        conn = sqlite3.connect(f"file:{temp_path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute(
                """
                SELECT s.*,
                    COUNT(i.id) AS scan_count,
                    COUNT(DISTINCT COALESCE(NULLIF(i.part_no, ''), i.item_scanned)) AS item_count
                FROM scan_sessions s
                LEFT JOIN scan_items i ON i.session_id = s.id
                GROUP BY s.id
                """
            ).fetchall()
            sessions: list[dict[str, Any]] = []
            for row in rows:
                session = dict(row)
                items = conn.execute(
                    "SELECT * FROM scan_items WHERE session_id = ? ORDER BY id",
                    (session["id"],),
                ).fetchall()
                session["items"] = [dict(item) for item in items]
                sessions.append(_normalize(session, device_id=device_id, label=label))
            return sessions
        finally:
            conn.close()
    finally:
        if temp_path:
            Path(temp_path).unlink(missing_ok=True)


def _sessions_from_pdf(raw: bytes, *, device_id: str, label: str) -> list[dict[str, Any]]:
    laid_out = _sessions_from_pdf_layout(raw, device_id=device_id, label=label)
    if laid_out:
        return laid_out
    return _sessions_from_pdf_text(raw, device_id=device_id, label=label)


def _sessions_from_pdf_layout(raw: bytes, *, device_id: str, label: str) -> list[dict[str, Any]]:
    """Read Part / Description / Barcode / Qty from the report's column positions."""
    try:
        import fitz
    except Exception:
        return []

    try:
        document = fitz.open(stream=raw, filetype="pdf")
    except Exception:
        return []

    people_re = re.compile(
        r"Picker:\s*(.*?)\s+User:\s*(.*?)\s+Checked:\s*(\d{1,2}/\d{1,2}/\d{4})"
        r"(?:\s+(\d{1,2}:\d{2}\s*[AP]M))?\s+Boxes:\s*(.*)",
        re.IGNORECASE,
    )
    status_re = re.compile(
        r"Status:\s*(\w+)\s+Picking Correct:\s*(Yes|No)\s+Item Correct:\s*(Yes|No)",
        re.IGNORECASE,
    )
    order_re = re.compile(r"Order Date:\s*(.*?)\s+Ship Date:\s*(.+)", re.IGNORECASE)
    checking_re = re.compile(
        r"Checking\s+#(\d+)\s*-\s*Sales Order No:\s*(\S+)",
        re.IGNORECASE,
    )

    drafts: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    columns: list[tuple[str, float]] = []
    bill_x = 280.0
    mode = ""

    def start_session(match: re.Match[str]) -> None:
        nonlocal current, columns, mode
        current = {
            "id": int(match.group(1)),
            "sales_order_no": match.group(2).strip(),
            "items": [],
            "ship_lines": [],
            "bill_lines": [],
        }
        drafts.append(current)
        columns = []
        mode = "header"

    try:
        for page in document:
            for words in _pdf_lines(page):
                text = _join_words(words)
                if not text or _is_page_number(text):
                    continue
                checking = checking_re.search(text)
                if checking and text.lower().startswith("checking"):
                    start_session(checking)
                    continue
                if current is None:
                    continue
                if text.lower().startswith("order date:"):
                    order = order_re.search(text)
                    if order:
                        current["order_date"] = order.group(1).strip(" -")
                        current["ship_date"] = order.group(2).strip(" -")
                    continue
                if text.lower().startswith("picker:"):
                    people = people_re.search(text)
                    if people:
                        current["picker_name"] = people.group(1).strip()
                        current["checker_name"] = people.group(2).strip()
                        current["check_date"] = people.group(3).strip()
                        current["check_time"] = (people.group(4) or "").strip()
                        current["no_of_boxes"] = people.group(5).strip()
                    continue
                if text.lower().startswith("status:"):
                    status = status_re.search(text)
                    if status:
                        current["status"] = status.group(1).strip().lower()
                        current["picking_correct"] = 1 if status.group(2).lower() == "yes" else 0
                        current["item_correct"] = 1 if status.group(3).lower() == "yes" else 0
                    continue
                if _is_address_header(words):
                    mode = "address"
                    bill_x = next((x for x, token in words if token.lower() == "bill"), 280.0)
                    continue
                if _is_item_header(words):
                    mode = "items"
                    columns = _item_columns(words)
                    continue
                if mode == "address":
                    ship = _join_words(words, end=bill_x - 8)
                    bill = _join_words(words, start=bill_x - 8)
                    if ship:
                        current["ship_lines"].append(ship)
                    if bill:
                        current["bill_lines"].append(bill)
                    continue
                if mode == "items":
                    _append_item(current, words, columns)
    finally:
        document.close()

    sessions: list[dict[str, Any]] = []
    for draft in drafts:
        items = draft.get("items") or []
        sessions.append(
            _normalize(
                {
                    "id": draft.get("id"),
                    "sales_order_no": draft.get("sales_order_no") or "",
                    "picker_name": draft.get("picker_name") or "",
                    "checker_name": draft.get("checker_name") or "",
                    "check_date": draft.get("check_date") or "",
                    "check_time": draft.get("check_time") or "",
                    "no_of_boxes": draft.get("no_of_boxes") or "",
                    "status": draft.get("status") or "completed",
                    "picking_correct": draft.get("picking_correct") or 0,
                    "item_correct": draft.get("item_correct") or 0,
                    "order_date": draft.get("order_date") or "",
                    "ship_date": draft.get("ship_date") or "",
                    "ship_to": "\n".join(draft.get("ship_lines") or []),
                    "bill_to": "\n".join(draft.get("bill_lines") or []),
                    "items": items,
                    "item_count": len(items),
                    "items_unavailable": False,
                },
                device_id=device_id,
                label=label,
            )
        )
    return sessions


def _pdf_lines(page: Any) -> list[list[tuple[float, str]]]:
    words = page.get_text("words") or []
    buckets: list[tuple[float, list[tuple[float, str]]]] = []
    for word in words:
        x = float(word[0])
        y = float(word[1])
        text = str(word[4] or "").strip()
        if not text:
            continue
        if buckets and abs(y - buckets[-1][0]) <= 2.2:
            buckets[-1][1].append((x, text))
        else:
            buckets.append((y, [(x, text)]))
    lines: list[list[tuple[float, str]]] = []
    for _, items in buckets:
        items.sort(key=lambda item: item[0])
        lines.append(items)
    return lines


def _join_words(
    words: list[tuple[float, str]],
    *,
    start: float | None = None,
    end: float | None = None,
) -> str:
    parts: list[str] = []
    for x, text in words:
        if start is not None and x < start:
            continue
        if end is not None and x >= end:
            continue
        parts.append(text)
    return " ".join(parts).strip()


def _is_page_number(text: str) -> bool:
    return bool(re.fullmatch(r"Page\s+\d+\s*/\s*\d+", text, flags=re.IGNORECASE))


def _is_address_header(words: list[tuple[float, str]]) -> bool:
    tokens = [text.lower() for _, text in words]
    return "ship" in tokens and "bill" in tokens and "to" in tokens


def _is_item_header(words: list[tuple[float, str]]) -> bool:
    tokens = [text.lower().rstrip(".") for _, text in words]
    return "part" in tokens and "description" in tokens and "qty" in tokens


def _item_columns(words: list[tuple[float, str]]) -> list[tuple[str, float]]:
    found: dict[str, float] = {}
    for x, text in words:
        key = text.lower().rstrip(".")
        if key in {"part", "description", "barcode", "qty"} and key not in found:
            found[key] = x
    return [(name, found[name]) for name in ("part", "description", "barcode", "qty") if name in found]


def _column_name(x: float, columns: list[tuple[str, float]]) -> str:
    chosen = columns[0][0] if columns else "part"
    for name, header_x in columns:
        if x + 3 >= header_x:
            chosen = name
        else:
            break
    return chosen


def _append_item(
    session: dict[str, Any],
    words: list[tuple[float, str]],
    columns: list[tuple[str, float]],
) -> None:
    if not columns:
        return
    buckets: dict[str, list[str]] = {name: [] for name, _ in columns}
    for x, text in words:
        buckets.setdefault(_column_name(x, columns), []).append(text)
    part = " ".join(buckets.get("part") or []).strip()
    description = " ".join(buckets.get("description") or []).strip()
    barcode = " ".join(buckets.get("barcode") or []).strip()
    qty_text = " ".join(buckets.get("qty") or []).strip()
    if barcode.lower() == "part total" or description.lower() == "part total":
        return
    items: list[dict[str, Any]] = session["items"]
    if not part and not barcode and description and items:
        previous = items[-1]
        previous["description"] = f"{previous.get('description', '')} {description}".strip()
        return
    if not part and not description and not barcode:
        return
    manual = barcode.lower() == "manual" or barcode.lower().startswith("manual ")
    items.append(
        {
            "part_no": part,
            "description": description,
            "item_scanned": "Manual" if manual else barcode,
            "qty": _qty_value(qty_text),
            "manual": manual,
        }
    )


def _qty_value(text: str) -> int:
    numbers = re.findall(r"\d+", text or "")
    if not numbers:
        return 0
    try:
        return int(numbers[-1])
    except ValueError:
        return 0


def _sessions_from_pdf_text(raw: bytes, *, device_id: str, label: str) -> list[dict[str, Any]]:
    from pdfminer.high_level import extract_text

    text = extract_text(io.BytesIO(raw)) or ""
    text = text.replace("\u2014", "-").replace("\u2013", "-").replace("\x0c", "\n")
    matches = list(_CHECKING_RE.finditer(text))
    sessions: list[dict[str, Any]] = []
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        chunk = text[match.start() : end]
        people = _PEOPLE_RE.search(chunk)
        status = _STATUS_RE.search(chunk)
        order = _ORDER_RE.search(chunk)
        check_date = people.group(3).strip() if people else ""
        check_time = (people.group(4) or "").strip() if people else ""
        sessions.append(
            _normalize(
                {
                    "id": int(match.group(1)),
                    "sales_order_no": match.group(2).strip(),
                    "picker_name": people.group(1).strip() if people else "",
                    "checker_name": people.group(2).strip() if people else "",
                    "check_date": check_date,
                    "check_time": check_time,
                    "no_of_boxes": people.group(5).strip() if people else "",
                    "status": (status.group(1).strip().lower() if status else "completed"),
                    "picking_correct": 1 if status and status.group(2).lower() == "yes" else 0,
                    "item_correct": 1 if status and status.group(3).lower() == "yes" else 0,
                    "order_date": order.group(1).strip() if order else "",
                    "ship_date": order.group(2).strip() if order else "",
                    "items": [],
                    "item_count": 0,
                    "items_unavailable": True,
                },
                device_id=device_id,
                label=label,
            )
        )
    return sessions


def _normalize(raw: dict[str, Any], *, device_id: str, label: str) -> dict[str, Any]:
    try:
        session_id = int(raw.get("id") or 0)
    except (TypeError, ValueError):
        session_id = 0
    items = raw.get("items") if isinstance(raw.get("items"), list) else []
    item_count = raw.get("item_count")
    try:
        item_count = int(item_count) if item_count is not None else len(items)
    except (TypeError, ValueError):
        item_count = len(items)
    session: dict[str, Any] = {
        "id": session_id,
        "picker_name": str(raw.get("picker_name") or ""),
        "checker_name": str(raw.get("checker_name") or ""),
        "check_date": str(raw.get("check_date") or ""),
        "check_time": str(raw.get("check_time") or ""),
        "sales_order_no": str(raw.get("sales_order_no") or ""),
        "no_of_boxes": raw.get("no_of_boxes") or "",
        "status": str(raw.get("status") or "completed"),
        "picking_correct": raw.get("picking_correct") or 0,
        "item_correct": raw.get("item_correct") or 0,
        "items": items,
        "item_count": item_count,
        "items_unavailable": bool(raw.get("items_unavailable")),
        "remote": True,
        "source_device_id": device_id,
        "source_label": label,
        "history_key": f"{device_id}:{session_id}",
    }
    if raw.get("order_date"):
        session["order_date"] = str(raw.get("order_date") or "")
    if raw.get("ship_date"):
        session["ship_date"] = str(raw.get("ship_date") or "")
    if raw.get("ship_to"):
        session["ship_to"] = str(raw.get("ship_to") or "")
    if raw.get("bill_to"):
        session["bill_to"] = str(raw.get("bill_to") or "")
    if raw.get("ticket_json"):
        session["ticket_json"] = raw.get("ticket_json")
    ticket = raw.get("picking_ticket")
    if isinstance(ticket, dict):
        session["picking_ticket"] = ticket
    elif ticket is not None and hasattr(ticket, "order_number"):
        session["picking_ticket"] = ticket
    return session
