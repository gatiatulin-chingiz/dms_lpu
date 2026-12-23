"""Чтение таблиц из xlsx / xls / csv / pdf."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO

import pandas as pd

logger = logging.getLogger(__name__)


class FileReadError(Exception):
    """Понятная ошибка чтения файла для UI."""


@dataclass
class SheetTable:
    name: str
    raw: pd.DataFrame  # без header, все ячейки как есть
    source_format: str = ""
    warnings: list[str] = field(default_factory=list)
    # 0-based (r0, r1, c0, c1) включительно из исходного xlsx/xls
    merged_ranges: list[tuple[int, int, int, int]] = field(default_factory=list)
    # ячейки (row, col), значение в которые перенесено из объединённой сверху
    merged_filled: list[tuple[int, int]] = field(default_factory=list)


def _ext(path: str | Path) -> str:
    return Path(path).suffix.lower().lstrip(".")


def read_tables(
    path: str | Path | None = None,
    file_obj: BinaryIO | None = None,
    filename: str | None = None,
) -> list[SheetTable]:
    """Читает файл в список «сырых» листов (header=None)."""
    name = filename or (Path(path).name if path else "upload")
    ext = _ext(name)

    if ext in {"xlsx", "xlsm"}:
        return _read_excel(path, file_obj, engine="openpyxl", fmt=ext)
    if ext == "xls":
        return _read_excel(path, file_obj, engine="xlrd", fmt=ext)
    if ext == "csv":
        return _read_csv(path, file_obj)
    if ext == "pdf":
        return _read_pdf(path, file_obj, name)

    raise FileReadError(
        f"Формат «.{ext}» не поддерживается. Загрузите xlsx, xls, csv или pdf."
    )


def _read_excel(
    path: str | Path | None,
    file_obj: BinaryIO | None,
    engine: str,
    fmt: str,
) -> list[SheetTable]:
    try:
        source = file_obj if file_obj is not None else path
        xl = pd.ExcelFile(source, engine=engine)
        merged = (
            _merge_ranges_xlsx(source)
            if fmt in {"xlsx", "xlsm"}
            else _merge_ranges_xls(source)
        )
        sheets: list[SheetTable] = []
        for sheet_name in xl.sheet_names:
            df = pd.read_excel(xl, sheet_name=sheet_name, header=None, dtype=object)
            df = df.where(pd.notnull(df), None)
            ranges = merged.get(str(sheet_name)) or []
            filled_cells: list[tuple[int, int]] = []
            if ranges:
                filled = _expand_vertical_merges(df, ranges)
                filled_cells = sorted(filled)
                logger.info(
                    "Лист «%s»: развёрнуто %s объединённых диапазонов (%s ячеек)",
                    sheet_name,
                    len(ranges),
                    len(filled_cells),
                )
            sheets.append(
                SheetTable(
                    name=str(sheet_name),
                    raw=df,
                    source_format=fmt,
                    merged_ranges=list(ranges),
                    merged_filled=filled_cells,
                )
            )
            logger.info("Лист «%s»: %s строк, %s колонок", sheet_name, len(df), df.shape[1])
        if not sheets:
            raise FileReadError("В файле нет листов с данными.")
        return sheets
    except FileReadError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise FileReadError(f"Не удалось прочитать Excel: {exc}") from exc


def _cell_ref_to_rc(ref: str) -> tuple[int, int]:
    """«B715» → (714, 1) — нули внизу."""
    letters = ""
    digits = ""
    for ch in ref:
        if ch.isdigit():
            digits += ch
        elif ch.isalpha():
            letters += ch
    col = 0
    for ch in letters.upper():
        col = col * 26 + (ord(ch) - 64)
    return int(digits) - 1, col - 1


def _parse_merge_ref(raw: str) -> tuple[int, int, int, int] | None:
    """«B715:C720» → (r0, r1, c0, c1) включительно."""
    try:
        start, end = raw.split(":")
        r0, c0 = _cell_ref_to_rc(start)
        r1, c1 = _cell_ref_to_rc(end)
    except (ValueError, IndexError):
        return None
    return min(r0, r1), max(r0, r1), min(c0, c1), max(c0, c1)


def _merge_ranges_xlsx(source) -> dict[str, list[tuple[int, int, int, int]]]:
    """Диапазоны объединённых ячеек из XML книги (без полной загрузки листов)."""
    import zipfile
    from xml.etree import ElementTree as ET

    out: dict[str, list[tuple[int, int, int, int]]] = {}
    try:
        if hasattr(source, "seek"):
            source.seek(0)
        zf = zipfile.ZipFile(source)
    except Exception:  # noqa: BLE001
        return out

    ns_main = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
    ns_rel = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
    with zf:
        names = set(zf.namelist())
        if "xl/workbook.xml" not in names:
            return out
        try:
            wb = ET.fromstring(zf.read("xl/workbook.xml"))
            rels_path = "xl/_rels/workbook.xml.rels"
            rid_targets: dict[str, str] = {}
            if rels_path in names:
                for rel in ET.fromstring(zf.read(rels_path)):
                    rid_targets[rel.get("Id", "")] = rel.get("Target", "")
            sheets = wb.find(f"{ns_main}sheets")
            if sheets is None:
                return out
            for sh in sheets:
                name = sh.get("name") or ""
                target = rid_targets.get(sh.get(f"{ns_rel}id", ""), "")
                if not target:
                    continue
                member = target.lstrip("/") if target.startswith("/") else f"xl/{target}"
                if member not in names:
                    continue
                ranges = _read_merge_cells_xml(zf, member)
                if ranges:
                    out[name] = ranges
        except Exception:  # noqa: BLE001
            return out
    return out


def _read_merge_cells_xml(zf, member: str) -> list[tuple[int, int, int, int]]:
    """Стриминг по XML листа: читаем только секцию <mergeCells>."""
    tail = b""
    started = False
    with zf.open(member) as fh:
        while True:
            chunk = fh.read(1 << 20)
            if not chunk:
                break
            if not started:
                idx = chunk.find(b"<mergeCells")
                if idx < 0:
                    continue
                started = True
                tail = chunk[idx:]
            else:
                tail += chunk
            if b"</mergeCells>" in tail:
                break
    if not started:
        return []
    end = tail.find(b"</mergeCells>")
    section = tail[: end if end >= 0 else len(tail)]
    ranges: list[tuple[int, int, int, int]] = []
    for m in re.finditer(rb'ref="([A-Za-z]+\d+:[A-Za-z]+\d+)"', section):
        parsed = _parse_merge_ref(m.group(1).decode("ascii", "ignore"))
        if parsed:
            ranges.append(parsed)
    return ranges


def _merge_ranges_xls(source) -> dict[str, list[tuple[int, int, int, int]]]:
    try:
        import xlrd
    except ImportError:  # noqa: BLE001
        return {}
    try:
        if hasattr(source, "seek"):
            source.seek(0)
            book = xlrd.open_workbook(file_contents=source.read())
        else:
            book = xlrd.open_workbook(filename=str(source))
    except Exception:  # noqa: BLE001
        return {}
    out: dict[str, list[tuple[int, int, int, int]]] = {}
    for sh in book.sheets():
        ranges = [
            (rlo, rhi - 1, clo, chi - 1) for rlo, rhi, clo, chi in sh.merged_cells
        ]
        if ranges:
            out[sh.name] = ranges
    return out


def _is_blank_cell(value: object) -> bool:
    if value is None:
        return True
    if isinstance(value, float) and pd.isna(value):
        return True
    return str(value).strip() == ""


def _expand_vertical_merges(
    df: pd.DataFrame,
    ranges: list[tuple[int, int, int, int]],
) -> set[tuple[int, int]]:
    """Размножает значение объединённой ячейки вниз по её диапазону.

    Значение хранится только в верхней левой ячейке; в таблице оно
    относится ко всем строкам объединения. Горизонтальные объединения
    и блоки (несколько колонок) не разворачиваются. Возвращает координаты
    ячеек, в которые значение было перенесено сверху.
    """
    n_rows, n_cols = df.shape
    filled: set[tuple[int, int]] = set()
    for r0, r1, c0, c1 in ranges:
        if r1 <= r0 or c0 != c1 or r0 >= n_rows or c0 >= n_cols:
            continue
        value = df.iat[r0, c0]
        if _is_blank_cell(value):
            continue
        for r in range(r0 + 1, min(r1, n_rows - 1) + 1):
            if _is_blank_cell(df.iat[r, c0]):
                df.iat[r, c0] = value
                filled.add((r, c0))
    return filled


def _read_csv(path: str | Path | None, file_obj: BinaryIO | None) -> list[SheetTable]:
    try:
        source = file_obj if file_obj is not None else path
        last_err: Exception | None = None
        for enc in ("utf-8-sig", "utf-8", "cp1251"):
            try:
                if hasattr(source, "seek"):
                    source.seek(0)
                df = pd.read_csv(source, header=None, dtype=object, encoding=enc)
                df = df.where(pd.notnull(df), None)
                return [SheetTable(name="CSV", raw=df, source_format="csv")]
            except Exception as exc:  # noqa: BLE001
                last_err = exc
        raise FileReadError(f"Не удалось прочитать CSV: {last_err}") from last_err
    except FileReadError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise FileReadError(f"Не удалось прочитать CSV: {exc}") from exc


def _read_pdf(
    path: str | Path | None,
    file_obj: BinaryIO | None,
    filename: str,
) -> list[SheetTable]:
    try:
        import pdfplumber
    except ImportError as exc:
        raise FileReadError(
            "Для PDF нужен пакет pdfplumber. Или загрузите Excel/CSV."
        ) from exc

    try:
        if file_obj is not None:
            if hasattr(file_obj, "seek"):
                file_obj.seek(0)
            pdf = pdfplumber.open(file_obj)
        else:
            pdf = pdfplumber.open(path)
    except Exception as exc:  # noqa: BLE001
        raise FileReadError(
            "Не удалось открыть PDF. Загрузите Excel или CSV."
        ) from exc

    frames: list[pd.DataFrame] = []
    warnings: list[str] = [
        "PDF: шапка таблицы может определиться неточно — проверьте маппинг колонок."
    ]
    text_chars = 0
    image_pages = 0
    page_count = 0
    try:
        with pdf:
            page_count = len(pdf.pages)
            for i, page in enumerate(pdf.pages):
                try:
                    t = page.extract_text() or ""
                    text_chars += len(t.strip())
                except Exception:  # noqa: BLE001
                    t = ""
                try:
                    if page.images:
                        image_pages += 1
                except Exception:  # noqa: BLE001
                    pass
                extracted = _extract_pdf_page_tables(page)
                for t_idx, table in enumerate(extracted):
                    df = _pdf_table_to_df(table)
                    if df is None or len(df) < 2:
                        continue
                    frames.append(df)
                    logger.info(
                        "PDF %s page %s table %s: %s строк × %s кол.",
                        filename,
                        i + 1,
                        t_idx + 1,
                        len(df),
                        df.shape[1],
                    )
    except FileReadError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise FileReadError(
            f"Ошибка чтения PDF: {exc}. Загрузите Excel или CSV."
        ) from exc

    # скан: нет текста и нет таблиц
    if not frames and text_chars < 40:
        raise FileReadError(
            "PDF выглядит как скан (картинки без текста). "
            "Сейчас OCR не поддерживается — загрузите Excel/CSV "
            "или текстовый PDF с таблицей."
        )

    if not frames:
        raise FileReadError(
            "Не удалось извлечь таблицу из PDF. Загрузите Excel или CSV."
        )

    if image_pages >= max(1, page_count // 2) and text_chars < 200:
        warnings.append(
            "PDF содержит много изображений и мало текста — "
            "проверьте качество извлечённой таблицы."
        )

    merged = _merge_pdf_frames(frames)
    # убрать повторяющиеся «шумные» шапки внутри уже склеенных кусков
    merged = [_dedupe_pdf_header_rows(df) for df in merged]

    if len(merged) == 1:
        return [
            SheetTable(
                name="PDF",
                raw=merged[0],
                source_format="pdf",
                warnings=warnings,
            )
        ]

    sheets = []
    for idx, df in enumerate(merged, start=1):
        sheets.append(
            SheetTable(
                name=f"PDF_таблица_{idx}",
                raw=df,
                source_format="pdf",
                warnings=list(warnings),
            )
        )
    return sheets


_PDF_HEADER_HINTS = (
    "наименование",
    "лпу",
    "адрес",
    "код",
    "инн",
    "огрн",
    "клиник",
    "организац",
    "город",
    "регион",
    "фозл",
    "рейтинг",
    "статус",
    "вмп",
    "программ",
    "услуг",
)


def _dedupe_pdf_header_rows(df: pd.DataFrame) -> pd.DataFrame:
    """Убрать повтор шапки на продолжениях страниц внутри одного фрейма."""
    if len(df) < 3:
        return df
    head = [str(v or "").lower().strip() for v in df.iloc[0].tolist()]
    keep = [0]
    for i in range(1, len(df)):
        row = [str(v or "").lower().strip() for v in df.iloc[i].tolist()]
        same = sum(1 for a, b in zip(head, row) if a and a == b)
        if same >= max(2, len(head) // 2):
            continue
        keep.append(i)
    return df.iloc[keep].reset_index(drop=True)


def _extract_pdf_page_tables(page) -> list[list[list]]:
    """Стратегии extract_tables по приоритету — берём первую непустую."""
    settings_list = [
        {
            "vertical_strategy": "lines",
            "horizontal_strategy": "lines",
            "intersection_tolerance": 5,
            "snap_tolerance": 3,
        },
        {
            "vertical_strategy": "text",
            "horizontal_strategy": "text",
            "min_words_vertical": 2,
            "min_words_horizontal": 1,
        },
        {
            "vertical_strategy": "lines_strict",
            "horizontal_strategy": "lines_strict",
        },
    ]
    for settings in settings_list:
        seen: set[tuple] = set()
        out: list[list[list]] = []
        try:
            tables = page.extract_tables(table_settings=settings) or []
        except Exception:  # noqa: BLE001
            continue
        for table in tables:
            if not table or len(table) < 2:
                continue
            key = (len(table), len(table[0]) if table[0] else 0, str(table[0])[:120])
            if key in seen:
                continue
            seen.add(key)
            out.append(table)
        if out:
            return out
    # fallback без настроек
    out = []
    try:
        for table in page.extract_tables() or []:
            if table and len(table) >= 2:
                out.append(table)
    except Exception:  # noqa: BLE001
        pass
    return out


def _pdf_table_to_df(table: list[list]) -> pd.DataFrame | None:
    """Чистит пустые строки/колонки, выравнивает ширину."""
    if not table:
        return None
    width = max((len(r) for r in table if r), default=0)
    if width < 2:
        return None
    rows: list[list] = []
    for raw in table:
        if not raw:
            continue
        row = list(raw) + [None] * (width - len(raw))
        row = row[:width]
        cells = [(_clean_pdf_cell(c)) for c in row]
        if not any(cells):
            continue
        rows.append(cells)
    if len(rows) < 2:
        return None
    df = pd.DataFrame(rows)
    # убрать пустые колонки
    keep = [c for c in df.columns if df[c].map(lambda v: bool(v)).any()]
    if len(keep) < 2:
        return None
    df = df[keep].reset_index(drop=True)
    # сдвинуть шапку вверх, если первая строка пустая/мусор
    df = _promote_pdf_header(df)
    return df


def _clean_pdf_cell(val: object) -> str | None:
    if val is None:
        return None
    s = str(val).replace("\n", " ").replace("\r", " ").strip()
    s = re.sub(r"\s+", " ", s)
    if not s or s.lower() in {"none", "nan"}:
        return None
    return s


def _promote_pdf_header(df: pd.DataFrame) -> pd.DataFrame:
    """Выбрать строку с наибольшим числом «шапочных» слов как header (row 0)."""
    best_i = 0
    best_score = -1.0
    scan = min(8, len(df))
    for i in range(scan):
        score = 0.0
        for v in df.iloc[i].tolist():
            t = str(v or "").lower()
            if any(h in t for h in _PDF_HEADER_HINTS):
                score += 2.0
            elif t:
                score += 0.2
        if score > best_score:
            best_score = score
            best_i = i
    if best_i <= 0:
        return df
    return pd.concat([df.iloc[[best_i]], df.iloc[best_i + 1 :]], ignore_index=True)


def _merge_pdf_frames(frames: list[pd.DataFrame]) -> list[pd.DataFrame]:
    """Склеивает продолжения таблицы; отбрасывает узкие «боковые» таблицы."""
    if not frames:
        return frames
    # доминирующая ширина = та, у которой больше всего строк суммарно
    by_w: dict[int, list[pd.DataFrame]] = {}
    for df in frames:
        by_w.setdefault(df.shape[1], []).append(df)
    best_w = max(by_w.keys(), key=lambda w: sum(len(d) for d in by_w[w]))
    # не брать совсем узкие, если есть шире с данными
    candidates = [
        w
        for w, dfs in by_w.items()
        if w >= max(3, best_w - 2) and sum(len(d) for d in dfs) >= 10
    ]
    if not candidates:
        candidates = [best_w]

    groups: list[pd.DataFrame] = []
    for w in sorted(candidates, reverse=True):
        cur = None
        for nxt in by_w[w]:
            if cur is None:
                cur = nxt
                continue
            head = [str(v or "").lower() for v in cur.iloc[0].tolist()]
            nxt_head = [str(v or "").lower() for v in nxt.iloc[0].tolist()]
            same_header = sum(1 for a, b in zip(head, nxt_head) if a and a == b) >= max(
                2, len(head) // 3
            )
            body = nxt.iloc[1:] if same_header else nxt
            cur = pd.concat([cur, body], ignore_index=True)
        if cur is not None and len(cur) >= 2:
            groups.append(_dedupe_pdf_header_rows(cur))
    # один основной лист — самый большой по строкам
    if not groups:
        return frames[:1]
    groups.sort(key=len, reverse=True)
    return [groups[0]]
