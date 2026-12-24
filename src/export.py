"""Экспорт: дозаполнение исходного файла ЗАДАНИЕ + раскраска колонок."""

from __future__ import annotations

import logging
import math
import os
import re
from copy import copy
from io import BytesIO
from pathlib import Path
from typing import Any, Mapping, Sequence

import pandas as pd
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Border, Color, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from src.config_utils import load_column_mapping
from src.enrich import _to_percent
from src.normalize import normalize_header_cell
from src.result_page import (
    CONTRACT_EXTENSION_COLUMNS,
    RESULT_SHEET_NAME,
    TASK_EXTENSION_COLUMNS,
)

logger = logging.getLogger(__name__)

_MIN_COL_WIDTH = 8.0
_MAX_COL_WIDTH = 120.0
_MIN_ROW_HEIGHT = 15.0
_MAX_ROW_HEIGHT = 409.0
_LINE_HEIGHT = 15.0
_CELL_PADDING = 2.0
_CHAR_WIDTH = 1.1


def _ensure_black_font(cell) -> None:
    color = cell.font.color
    if color is None:
        return
    if color.type == "rgb" and str(color.rgb).upper() in {"FF000000", "00000000"}:
        return
    font = copy(cell.font)
    font.color = Color(rgb="FF000000")
    cell.font = font


def force_black_fonts(ws) -> None:
    for row in ws.iter_rows():
        for cell in row:
            _ensure_black_font(cell)


def _center_cells(ws) -> None:
    for row in ws.iter_rows():
        for cell in row:
            alignment = copy(cell.alignment)
            alignment.horizontal = "center"
            alignment.vertical = "center"
            alignment.wrap_text = True
            alignment.shrink_to_fit = False
            alignment.text_rotation = 0
            alignment.indent = 0
            cell.alignment = alignment


def _merged_info(ws) -> tuple[dict[tuple[int, int], int], set[tuple[int, int]]]:
    """Ширина объединения и координаты ячеек, закрытых объединением."""
    spans: dict[tuple[int, int], int] = {}
    covered: set[tuple[int, int]] = set()
    for rng in ws.merged_cells.ranges:
        anchor = (rng.min_row, rng.min_col)
        spans[anchor] = rng.max_col - rng.min_col + 1
        for row in range(rng.min_row, rng.max_row + 1):
            for col in range(rng.min_col, rng.max_col + 1):
                if (row, col) != anchor:
                    covered.add((row, col))
    return spans, covered


def _wrapped_line_count(text: str, chars_per_line: int) -> int:
    total = 0
    for line in text.splitlines() or [""]:
        total += max(1, math.ceil(len(line) / chars_per_line))
    return max(1, total)


def _autofit_sheet(ws) -> None:
    """Ширина колонок и высота строк под содержимое с учётом объединений."""
    spans, covered = _merged_info(ws)
    max_row = ws.max_row or 1
    max_col = ws.max_column or 1
    needed = [0.0] * (max_col + 1)
    last_used_row = 0

    for row in ws.iter_rows(min_row=1, max_row=max_row, max_col=max_col):
        for cell in row:
            if (cell.row, cell.column) in covered:
                continue
            value = cell.value
            if value is None or str(value).strip() == "":
                continue
            last_used_row = max(last_used_row, cell.row)
            span = min(
                spans.get((cell.row, cell.column), 1),
                max_col - cell.column + 1,
            )
            longest = max(
                (len(line) for line in str(value).splitlines()), default=0
            )
            per_col = math.ceil(longest * _CHAR_WIDTH / span)
            for col in range(cell.column, cell.column + span):
                needed[col] = max(needed[col], per_col)

    widths: dict[int, float] = {}
    for col in range(1, max_col + 1):
        width = min(
            max(_MIN_COL_WIDTH, needed[col] + _CELL_PADDING), _MAX_COL_WIDTH
        )
        widths[col] = width
        ws.column_dimensions[get_column_letter(col)].width = width

    if last_used_row == 0:
        return

    for row_idx in range(1, last_used_row + 1):
        lines = 1
        for col in range(1, max_col + 1):
            if (row_idx, col) in covered:
                continue
            value = ws.cell(row_idx, col).value
            if value is None or str(value).strip() == "":
                continue
            span = min(spans.get((row_idx, col), 1), max_col - col + 1)
            available = sum(
                widths.get(c, _MIN_COL_WIDTH) for c in range(col, col + span)
            )
            chars_per_line = max(4, int((available - 1) / _CHAR_WIDTH))
            lines = max(lines, _wrapped_line_count(str(value), chars_per_line))
        required = min(_MAX_ROW_HEIGHT, lines * _LINE_HEIGHT + 4.0)
        current = ws.row_dimensions[row_idx].height or 0.0
        ws.row_dimensions[row_idx].height = max(
            _MIN_ROW_HEIGHT, required, current
        )


def format_worksheet(ws) -> None:
    """Центрирование, вертикальное выравнивание, чёрный текст и автоподбор."""
    _center_cells(ws)
    _autofit_sheet(ws)
    force_black_fonts(ws)


def ensure_visible_sheet(wb) -> None:
    """openpyxl не сохраняет книгу без единого видимого листа."""
    if any(ws.sheet_state == "visible" for ws in wb.worksheets):
        return
    if wb.worksheets:
        wb.worksheets[0].sheet_state = "visible"
    else:
        wb.create_sheet("Результат")


def _wrap_multiline_bytes(data: bytes) -> bytes:
    bio = BytesIO(data)
    try:
        wb = load_workbook(bio)
    except Exception:  # noqa: BLE001
        return data
    ensure_visible_sheet(wb)
    for ws in wb.worksheets:
        format_worksheet(ws)
    out = BytesIO()
    wb.save(out)
    return out.getvalue()


def _write_summary_sheet(
    wb,
    summary_rows: Sequence[Any] | None,
    summary_warnings: Sequence[str] | None = None,
) -> None:
    title = "Сводка"
    if title in wb.sheetnames:
        wb.remove(wb[title])
    ws = wb.create_sheet(title, 0)
    ws.append(["Параметр", "Значение"])
    for row in summary_rows or []:
        if isinstance(row, (list, tuple)) and len(row) >= 2:
            ws.append([str(row[0]), "" if row[1] is None else str(row[1])])
        else:
            ws.append(["", str(row)])
    for warning in summary_warnings or []:
        ws.append(["Предупреждение", str(warning)])


def _write_df_to_ws(ws, df: pd.DataFrame) -> None:
    ws.append([str(c) for c in df.columns])
    for values in df.itertuples(index=False, name=None):
        cells: list[Any] = []
        for value in values:
            if value is None:
                cells.append(None)
                continue
            if isinstance(value, float) and math.isnan(value):
                cells.append(None)
                continue
            if hasattr(value, "item"):
                try:
                    value = value.item()
                except Exception:  # noqa: BLE001
                    pass
            if isinstance(value, float) and math.isnan(value):
                cells.append(None)
                continue
            cells.append(value)
        ws.append(cells)


def _save_workbook(
    wb,
    *,
    path: str | Path | None = None,
    result_path: str | Path | None = None,
) -> bytes:
    if result_path is not None:
        target = Path(result_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(f".{target.name}.tmp")
        try:
            wb.save(tmp)
            os.replace(tmp, target)
        finally:
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:
                pass
        logger.info("Файл результата сохранён: %s", target)
        if path is not None and Path(path) != target:
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            Path(path).write_bytes(target.read_bytes())
        return b""
    out = BytesIO()
    wb.save(out)
    data = out.getvalue()
    if path is not None:
        Path(path).write_bytes(data)
        logger.info("Файл сохранён: %s", path)
    return data


def _finalize_workbook(
    wb,
    *,
    path: str | Path | None,
    result_path: str | Path | None,
) -> bytes:
    ensure_visible_sheet(wb)
    for ws in wb.worksheets:
        format_worksheet(ws)
    return _save_workbook(wb, path=path, result_path=result_path)


def export_result_workbook(
    enriched_sheets: Mapping[str, pd.DataFrame],
    path: str | Path | None = None,
    *,
    result_sheet_name: str = "result_MI",
    result_page: pd.DataFrame | None = None,
    contract_columns: list[str] | None = None,
    result_path: str | Path | None = None,
    summary_rows: Sequence[Any] | None = None,
    summary_warnings: Sequence[str] | None = None,
) -> bytes:
    """
    Выгрузка как у Mainslab после PDF: один (или несколько) лист(ов) результата,
    без исходного PDF/шаблона. Плюс наша страница Result_Service_Lab, если передана.
    Вся книга собирается и оформляется в один проход.
    """
    mapping_cfg = load_column_mapping()
    wb = Workbook()
    default_ws = wb.active
    if not enriched_sheets:
        default_ws.title = _safe_sheet_name(result_sheet_name)
        logger.warning(
            "Нет листов с результатом — создан пустой лист «%s»", result_sheet_name
        )
    else:
        first = True
        for name, df in enriched_sheets.items():
            export_df = _prepare_result_export_df(df)
            safe = _safe_sheet_name(
                result_sheet_name if len(enriched_sheets) == 1 else f"result_MI_{name}"
            )
            ws = default_ws if first else wb.create_sheet(safe)
            if first:
                ws.title = safe
                first = False
            _write_df_to_ws(ws, export_df)
            _style_result_table_sheet(ws, mapping_cfg, contract_columns)
            logger.info("Result-лист «%s»: %s строк", safe, len(export_df))
    if result_page is not None:
        write_result_page_sheet(wb, result_page, mapping_cfg)
    if summary_rows is not None or summary_warnings:
        _write_summary_sheet(wb, summary_rows, summary_warnings)
    data = _finalize_workbook(wb, path=path, result_path=result_path)
    return data


def _prepare_result_export_df(df: pd.DataFrame) -> pd.DataFrame:
    export_df = df.copy()
    # служебные технические колонки с "_" можно оставить нужные или убрать шум
    drop = [c for c in export_df.columns if str(c).startswith("_row")]
    export_df = export_df.drop(columns=drop, errors="ignore")
    for col in export_df.columns:
        if export_df[col].dtype == object:
            export_df[col] = export_df[col].map(_cell_str)
    return export_df


def export_result_excel(
    sheets: Mapping[str, pd.DataFrame],
    path: str | Path | None = None,
    *,
    result_page: pd.DataFrame | None = None,
    contract_columns: list[str] | None = None,
    result_path: str | Path | None = None,
    summary_rows: Sequence[Any] | None = None,
    summary_warnings: Sequence[str] | None = None,
) -> bytes:
    """Fallback: чистый Excel (если нет исходного файла)."""
    return export_result_workbook(
        sheets,
        path=path,
        result_sheet_name="result_MI",
        result_page=result_page,
        contract_columns=contract_columns,
        result_path=result_path,
        summary_rows=summary_rows,
        summary_warnings=summary_warnings,
    )


def _merged_cols_at(ws, row: int) -> set[int]:
    """Номера колонок, занятых объединёнными ячейками в этой строке."""
    cols: set[int] = set()
    for rng in ws.merged_cells.ranges:
        if rng.min_row <= row <= rng.max_row:
            cols.update(range(rng.min_col, rng.max_col + 1))
    return cols


def _next_free_col(ws, start: int, row: int = 1) -> int:
    """Первая свободная колонка справа от start в пределах строки row."""
    col = start
    while col in _merged_cols_at(ws, row):
        col += 1
    return col


def _safe_cell(ws, row: int, col: int, value: object = None):
    """ws.cell, который не падает на MergedCell (пропускает закрытые диапазоны)."""
    cell = ws.cell(row, col)
    if value is not None:
        try:
            cell.value = value
        except AttributeError:  # MergedCell — диапазон «закрыт», писать некуда
            logger.debug("Пропуск записи в объединённую ячейку %s:%s", row, col)
            return cell
    return cell


def export_filled_zadanie(
    source: str | Path | bytes,
    sheet_payloads: Mapping[str, dict[str, Any]],
    path: str | Path | None = None,
    *,
    result_page: pd.DataFrame | None = None,
    result_path: str | Path | None = None,
    summary_rows: Sequence[Any] | None = None,
    summary_warnings: Sequence[str] | None = None,
) -> bytes:
    """
    Копирует исходный ЗАДАНИЕ и дописывает/заполняет колонки сверки.

    sheet_payloads[sheet_name] = {
        "header_row": int,          # 0-based
        "enriched": pd.DataFrame,
        "enrich_columns": list[str],
        "technical_columns": list[str],
        "fill_columns": list[str],  # существующие колонки ТЗ, которые заполнили
    }
    result_page — готовый лист Result_Service_Lab (добавляется в конец).
    """
    mapping_cfg = load_column_mapping()
    colors = mapping_cfg.get("colors", {})
    fill_enrich = PatternFill(
        start_color=_color(colors.get("enrich", "FFF2CC")),
        end_color=_color(colors.get("enrich", "FFF2CC")),
        fill_type="solid",
    )
    fill_tech = PatternFill(
        start_color=_color(colors.get("technical", "DDEBF7")),
        end_color=_color(colors.get("technical", "DDEBF7")),
        fill_type="solid",
    )
    fill_contract = PatternFill(
        start_color=_color(colors.get("contract", "E4DFEC")),
        end_color=_color(colors.get("contract", "E4DFEC")),
        fill_type="solid",
    )
    fill_task = PatternFill(
        start_color=_color(colors.get("result_extension", "F8CBAD")),
        end_color=_color(colors.get("result_extension", "F8CBAD")),
        fill_type="solid",
    )
    if isinstance(source, (bytes, bytearray)):
        wb = load_workbook(BytesIO(source))
    else:
        wb = load_workbook(source)

    used_enrich = used_tech = False
    used_task = used_contract = False
    legend_slots: list[tuple[Any, int, int]] = []

    for sheet_name, payload in sheet_payloads.items():
        ws = _resolve_sheet(wb, sheet_name)
        if ws is None:
            logger.warning("Лист «%s» не найден в исходном файле", sheet_name)
            continue

        header_row_0 = int(payload["header_row"])
        header_row_1 = header_row_0 + 1
        enriched: pd.DataFrame = payload["enriched"]
        enrich_cols = list(payload.get("enrich_columns") or [])
        tech_cols = list(payload.get("technical_columns") or [])
        contract_cols = list(payload.get("contract_columns") or [])
        fill_cols = list(payload.get("fill_columns") or [])
        result_base_cols = set(payload.get("result_base_columns") or [])
        result_task_ext_cols = set(
            payload.get("result_task_extension_columns") or []
        )
        result_contract_ext_cols = set(
            payload.get("result_contract_extension_columns") or []
        )
        result_cols = (
            result_base_cols | result_task_ext_cols | result_contract_ext_cols
        )
        contract_keys = {
            normalize_header_cell(t)
            for t in [
                *contract_cols,
                *result_contract_ext_cols,
                *CONTRACT_EXTENSION_COLUMNS,
            ]
        }

        def fill_for_key(key: str) -> PatternFill:
            category = _column_category(key, contract_keys)
            if category == "contract":
                return fill_contract
            if category == "matching":
                return fill_tech
            if category == "directory":
                return fill_enrich
            return fill_task

        def fill_for_new(title: str) -> PatternFill:
            if title in contract_cols or title in result_contract_ext_cols:
                return fill_contract
            if title in result_task_ext_cols:
                return fill_task
            key = normalize_header_cell(title)
            if key in _DIRECTORY_TITLES or key in _MATCHING_TITLES:
                return fill_for_key(key)
            if key in _TASK_EXTENSION_TITLES:
                return fill_task
            if title in tech_cols:
                return fill_tech
            if title in enrich_cols:
                return fill_enrich
            if title in result_cols:
                return fill_for_key(key)
            return fill_task

        header_map = _read_header_map(ws, header_row_1)
        original_header_map = dict(header_map)
        max_col = max(header_map.values()) if header_map else (ws.max_column or 1)

        # какие заголовки из enriched нужно писать
        write_titles: list[str] = []
        for title in list(enriched.columns):
            key = normalize_header_cell(title)
            is_new = (
                title in enrich_cols
                or title in tech_cols
                or title in contract_cols
                or title in result_cols
            )
            is_fill = title in fill_cols or _is_fill_target(key, mapping_cfg)
            if is_new or is_fill:
                write_titles.append(title)

        col_index_by_title: dict[str, int] = {}
        newly_created: set[str] = set()
        next_col = max_col + 1

        for title in write_titles:
            key = normalize_header_cell(title)
            # enrich всегда новые колонки справа, исходные Код ЛПУ/ФОЗЛ/ВМП не трогаем
            if title in enrich_cols:
                col_idx = None
            else:
                col_idx = _find_header_col(header_map, key, title, mapping_cfg)
            if col_idx is None:
                # новая колонка справа; объединённые ячейки шапки обходим
                next_col = _next_free_col(ws, next_col, row=header_row_1)
                cell = _safe_cell(ws, header_row_1, next_col, title)
                ref = ws.cell(header_row_1, max_col)
                if ref.has_style:
                    cell.font = copy(ref.font)
                    cell.alignment = copy(ref.alignment)
                    cell.border = copy(ref.border)
                fill = fill_for_new(title)
                if fill is not None:
                    cell.fill = fill
                col_idx = next_col
                header_map[key] = next_col
                newly_created.add(title)
                next_col += 1
            col_index_by_title[title] = col_idx

        _convert_franchise_in_sheet(ws, header_row_1, header_map, mapping_cfg)

        n_rows = len(enriched)
        for i in range(n_rows):
            excel_row = header_row_1 + 1 + i
            row_data = enriched.iloc[i]
            for title, col_idx in col_index_by_title.items():
                val = row_data[title] if title in enriched.columns else None
                if _is_empty_val(val):
                    continue
                existing = ws.cell(excel_row, col_idx).value
                # для fill-колонок пишем только в пустые; для новых — всегда
                is_new = title in newly_created
                if not is_new and not _is_empty_val(existing):
                    continue
                if is_new and title in enrich_cols and not _is_empty_val(existing):
                    # не затираем вручную заполненное в исходнике
                    if normalize_header_cell(title) not in {"код", "код лпу", "id"}:
                        pass
                cell = _safe_cell(ws, excel_row, col_idx, _cell_str(val))
                # исходные колонки ТЗ/Mainslab не красим
                if not is_new:
                    continue
                fill = fill_for_new(title)
                if fill is not None:
                    cell.fill = fill

        # закрасить только новые колонки (не «Код ЛПУ» / ФОЗЛ / ВМП Mainslab)
        for title, col_idx in col_index_by_title.items():
            if title not in newly_created:
                continue
            fill = fill_for_new(title)
            if fill is None:
                continue
            _safe_cell(ws, header_row_1, col_idx).fill = fill
            for i in range(n_rows):
                excel_row = header_row_1 + 1 + i
                _safe_cell(ws, excel_row, col_idx).fill = fill

        # исходные колонки задания тоже закрашиваются по источнику данных
        for key, col_idx in original_header_map.items():
            fill = fill_for_key(key)
            for r in range(header_row_1, header_row_1 + n_rows + 1):
                cell = ws.cell(r, col_idx)
                try:
                    cell.fill = fill
                except AttributeError:
                    pass

        all_fills = [
            *(fill_for_key(k) for k in original_header_map),
            *(fill_for_new(t) for t in col_index_by_title if t in newly_created),
        ]
        used_task = used_task or any(f is fill_task for f in all_fills)
        used_enrich = used_enrich or any(f is fill_enrich for f in all_fills)
        used_tech = used_tech or any(f is fill_tech for f in all_fills)
        used_contract = used_contract or any(f is fill_contract for f in all_fills)

        last_col = max(header_map.values()) if header_map else max_col
        legend_start = _next_free_col(ws, last_col + 2, row=header_row_1)
        legend_slots.append((ws, header_row_1, legend_start))

        logger.info(
            "Дозаполнен лист «%s»: %s строк данных",
            ws.title,
            n_rows,
        )

    if result_page is not None:
        page_contract_keys = {
            normalize_header_cell(t) for t in CONTRACT_EXTENSION_COLUMNS
        }
        page_categories = {
            _column_category(normalize_header_cell(str(c)), page_contract_keys)
            for c in result_page.columns
        }
        used_task = used_task or "task" in page_categories
        used_enrich = used_enrich or "directory" in page_categories
        used_tech = used_tech or "matching" in page_categories
        used_contract = used_contract or "contract" in page_categories

    legend_entries = _build_legend_entries(
        fill_enrich=fill_enrich,
        fill_tech=fill_tech,
        fill_task=fill_task,
        fill_contract=fill_contract,
        used_enrich=used_enrich,
        used_tech=used_tech,
        used_task=used_task,
        used_contract=used_contract,
    )
    for ws, row, col in legend_slots:
        _write_legend(ws, row, col, legend_entries)

    if result_page is not None:
        write_result_page_sheet(
            wb, result_page, mapping_cfg, legend_entries=legend_entries
        )
    if summary_rows is not None or summary_warnings:
        _write_summary_sheet(wb, summary_rows, summary_warnings)
    data = _finalize_workbook(wb, path=path, result_path=result_path)
    return data


_RESULT_COL_WIDTHS = {
    "ID исх": 10,
    "ID": 8,
    "Вкладка": 24,
    "Программа": 30,
    "Возраст": 18,
    "Риск": 36,
    "Город": 18,
    "Наименование ЛПУ": 60,
    "Адрес ЛПУ": 50,
    "predicted_code": 18,
    "Уверенность модели": 14,
    "Наименование ЛПУ СК": 60,
    "Краткое наименование СК": 45,
    "Адрес ЛПУ СК": 55,
    "Риски из запроса": 18,
    "Возраст из запроса": 14,
    "Риски из базы": 18,
    "Возраст из базы": 14,
    "ГО/ТО": 8,
    "ФОЗЛ": 10,
    "Статус": 16,
    "Рейтинг": 12,
    "Комментарий": 40,
    "Предупреждение: возраст": 22,
    "Предупреждение: риски": 36,
    "Комментарий: адрес ЛПУ": 42,
    "Комментарий: наименование ЛПУ": 55,
    "Проработать": 40,
    "Регион": 18,
    "ФОЗЛ по ТЗ": 14,
    "Предупреждение: ФОЗЛ": 24,
    "Франшиза": 45,
    "Наличие ЛПУ в текущем договоре": 22,
}


def _solid_fill(hex_color: str) -> PatternFill:
    return PatternFill(
        start_color=_color(hex_color),
        end_color=_color(hex_color),
        fill_type="solid",
    )


_DIRECTORY_TITLES = {
    "id",
    "код лпу",
    "рейтинг",
    "статус",
    "го/то",
    "фозл",
    "регион",
    "вмп",
    "возр категория",
    "predicted_code",
    "наименование лпу ск",
    "краткое наименование ск",
    "адрес лпу ск",
    "риски из базы",
    "возраст из базы",
}

_MATCHING_TITLES = {
    "статус сверки",
    "уверенность, %",
    "уверенность модели",
    "найденное лпу",
    "найденный адрес",
    "альтернативы",
    "комментарий",
    "предупреждение: возраст",
    "предупреждение: риски",
    "комментарий: адрес лпу",
    "комментарий: наименование лпу",
    "проработать",
}

_TASK_EXTENSION_TITLES = {normalize_header_cell(t) for t in TASK_EXTENSION_COLUMNS}


def _column_category(key: str, contract_keys: set[str]) -> str:
    if key in contract_keys or "договор" in key:
        return "contract"
    if key in _TASK_EXTENSION_TITLES:
        return "task"
    if key in _MATCHING_TITLES:
        return "matching"
    if key in _DIRECTORY_TITLES:
        return "directory"
    return "task"


def _build_legend_entries(
    *,
    fill_enrich: PatternFill,
    fill_tech: PatternFill,
    fill_task: PatternFill,
    fill_contract: PatternFill,
    used_enrich: bool,
    used_tech: bool,
    used_task: bool,
    used_contract: bool,
) -> list[tuple[str, PatternFill | None]]:
    entries: list[tuple[str, PatternFill | None]] = []
    if used_task:
        entries.append(("Данные из задания", fill_task))
    if used_enrich:
        entries.append(("Данные из справочника ЛПУ", fill_enrich))
    if used_tech:
        entries.append(("Служебные колонки сверки", fill_tech))
    if used_contract:
        entries.append(("Данные из листа «ЛПУ из договора»", fill_contract))
    return entries


def _result_column_palette(mapping_cfg: dict) -> dict[str, PatternFill]:
    colors = mapping_cfg.get("colors") or {}
    return {
        "directory": _solid_fill(str(colors.get("enrich", "FFF2CC"))),
        "matching": _solid_fill(str(colors.get("technical", "DDEBF7"))),
        "task": _solid_fill(str(colors.get("result_extension", "F8CBAD"))),
        "contract": _solid_fill(str(colors.get("contract", "E4DFEC"))),
    }


def _result_column_fills(
    columns,
    mapping_cfg: dict,
    extra_contract: list[str] | None = None,
) -> tuple[dict[str, PatternFill], dict[str, PatternFill], set[str]]:
    palette = _result_column_palette(mapping_cfg)
    contract_keys = {
        normalize_header_cell(t)
        for t in [*CONTRACT_EXTENSION_COLUMNS, *(extra_contract or [])]
    }
    fills: dict[str, PatternFill] = {}
    categories: set[str] = set()
    for column in columns:
        title = str(column)
        if not title.strip():
            continue
        category = _column_category(normalize_header_cell(title), contract_keys)
        fills[title] = palette[category]
        categories.add(category)
    return fills, palette, categories


def _style_result_table_sheet(
    ws,
    mapping_cfg: dict,
    contract_columns: list[str] | None = None,
) -> None:
    """Заливка таблицы результата по источнику данных и легенда справа."""
    n_cols = ws.max_column or 0
    if n_cols < 1 or (ws.max_row or 0) < 1:
        return
    columns = [
        str(ws.cell(1, c).value) if ws.cell(1, c).value is not None else ""
        for c in range(1, n_cols + 1)
    ]
    if not any(t.strip() for t in columns):
        return
    fills, palette, categories = _result_column_fills(
        columns, mapping_cfg, extra_contract=contract_columns
    )
    n_rows = ws.max_row or 1
    for idx, title in enumerate(columns, 1):
        if title not in fills:
            continue
        fill = fills[title]
        width = _RESULT_COL_WIDTHS.get(title)
        if width:
            ws.column_dimensions[get_column_letter(idx)].width = width
        for r in range(1, n_rows + 1):
            ws.cell(r, idx).fill = fill
    entries = _build_legend_entries(
        fill_enrich=palette["directory"],
        fill_tech=palette["matching"],
        fill_task=palette["task"],
        fill_contract=palette["contract"],
        used_enrich="directory" in categories,
        used_tech="matching" in categories,
        used_task="task" in categories,
        used_contract="contract" in categories,
    )
    _write_legend(ws, 1, n_cols + 2, entries)


def _style_result_workbook(
    data: bytes,
    contract_columns: list[str] | None = None,
) -> bytes:
    bio = BytesIO(data)
    try:
        wb = load_workbook(bio)
    except Exception:  # noqa: BLE001
        logger.exception("Не удалось открыть workbook для оформления result-листов")
        return data
    mapping_cfg = load_column_mapping()
    for ws in wb.worksheets:
        _style_result_table_sheet(ws, mapping_cfg, contract_columns)
    ensure_visible_sheet(wb)
    out = BytesIO()
    wb.save(out)
    return out.getvalue()


def _write_legend(
    ws,
    start_row: int,
    start_col: int,
    entries: list[tuple[str, PatternFill | None]],
) -> None:
    """Легенда справа от таблицы: образец заливки + источник данных."""
    thin = Side(style="thin", color="B7B7B7")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)

    title = ws.cell(start_row, start_col, "Легенда")
    title.font = Font(bold=True, color=Color(rgb="FF000000"))
    ws.merge_cells(
        start_row=start_row,
        start_column=start_col,
        end_row=start_row,
        end_column=start_col + 4,
    )

    for offset, (text, fill) in enumerate(entries, start=start_row + 1):
        swatch = ws.cell(offset, start_col)
        swatch.border = border
        if fill is not None:
            swatch.fill = fill
        label = ws.cell(offset, start_col + 1, text)
        label.alignment = Alignment(wrap_text=True, vertical="center")
        ws.merge_cells(
            start_row=offset,
            start_column=start_col + 1,
            end_row=offset,
            end_column=start_col + 4,
        )
        ws.row_dimensions[offset].height = 32

    ws.column_dimensions[get_column_letter(start_col)].width = 4
    for col in range(start_col + 1, start_col + 5):
        ws.column_dimensions[get_column_letter(col)].width = 14


def write_result_page_sheet(
    wb,
    df: pd.DataFrame,
    mapping_cfg: dict,
    *,
    legend_entries: list[tuple[str, PatternFill | None]] | None = None,
) -> None:
    """Лист Result_Service_Lab: все колонки закрашены по источнику данных."""
    if RESULT_SHEET_NAME in wb.sheetnames:
        wb.remove(wb[RESULT_SHEET_NAME])
    ws = wb.create_sheet(RESULT_SHEET_NAME)

    fills, palette, categories = _result_column_fills(df.columns, mapping_cfg)

    n_rows = len(df)
    for idx, title in enumerate(df.columns, 1):
        cell = ws.cell(1, idx, title)
        cell.fill = fills[str(title)]
        width = _RESULT_COL_WIDTHS.get(str(title))
        if width:
            ws.column_dimensions[get_column_letter(idx)].width = width

    for i in range(n_rows):
        rec = df.iloc[i]
        for idx, title in enumerate(df.columns, 1):
            val = rec[title]
            if _is_empty_val(val):
                continue
            cell = ws.cell(i + 2, idx, _cell_str(val))
            if "\n" in str(cell.value):
                cell.alignment = Alignment(wrap_text=True, vertical="top")

    for idx, title in enumerate(df.columns, 1):
        fill = fills[str(title)]
        for r in range(1, n_rows + 2):
            ws.cell(r, idx).fill = fill

    if legend_entries is None:
        legend_entries = _build_legend_entries(
            fill_enrich=palette["directory"],
            fill_tech=palette["matching"],
            fill_task=palette["task"],
            fill_contract=palette["contract"],
            used_enrich="directory" in categories,
            used_tech="matching" in categories,
            used_task="task" in categories,
            used_contract="contract" in categories,
        )
    _write_legend(ws, 1, len(df.columns) + 2, legend_entries)

    logger.info("Лист «%s»: %s строк", RESULT_SHEET_NAME, n_rows)


def _append_result_page_bytes(data: bytes, df: pd.DataFrame) -> bytes:
    bio = BytesIO(data)
    try:
        wb = load_workbook(bio)
    except Exception:  # noqa: BLE001
        logger.exception("Не удалось открыть workbook для Result_Service_Lab")
        return data
    write_result_page_sheet(wb, df, load_column_mapping())
    ensure_visible_sheet(wb)
    out = BytesIO()
    wb.save(out)
    return out.getvalue()


def build_column_groups() -> tuple[list[str], list[str], list[str]]:
    """(enrich_titles, technical_titles, fill_alias_titles)."""
    cfg = load_column_mapping()
    enrich = list((cfg.get("enrich_columns") or {}).values())
    tech = list((cfg.get("result_columns") or {}).values())
    fill_titles: list[str] = []
    for spec in (cfg.get("fill_existing_columns") or {}).values():
        if isinstance(spec, dict):
            fill_titles.extend(str(a) for a in (spec.get("aliases") or []))
        elif isinstance(spec, list):
            fill_titles.extend(str(a) for a in spec)
    return enrich, tech, fill_titles


def detect_filled_columns(df: pd.DataFrame) -> list[str]:
    """Какие колонки df соответствуют fill_existing aliases."""
    cfg = load_column_mapping()
    found: list[str] = []
    for spec in (cfg.get("fill_existing_columns") or {}).values():
        aliases = []
        if isinstance(spec, dict):
            aliases = list(spec.get("aliases") or [])
        elif isinstance(spec, list):
            aliases = list(spec)
        col = _find_df_column(df, aliases)
        if col is not None:
            found.append(col)
    return found


def _find_df_column(df: pd.DataFrame, aliases: list[str]) -> str | None:
    for col in df.columns:
        key = normalize_header_cell(col)
        key_flat = re.sub(r"\s+", " ", key)
        for alias in aliases:
            alias_key = normalize_header_cell(alias)
            alias_flat = re.sub(r"\s+", " ", alias_key)
            if key_flat == alias_flat:
                return col
            if "работаете" in alias_flat and "работаете" in key_flat:
                return col
            if (
                "вид доступа" in alias_flat
                and "вид доступа" in key_flat
                and "требуемый" not in key_flat
            ):
                return col
            if alias_flat == "код лпу" and key_flat == "код лпу":
                return col
            if alias_flat == "вид помощи лпу" and key_flat == "вид помощи лпу":
                return col
    return None


def _is_fill_target(key: str, mapping_cfg: dict) -> bool:
    key_flat = re.sub(r"\s+", " ", key)
    for spec in (mapping_cfg.get("fill_existing_columns") or {}).values():
        aliases = spec.get("aliases", []) if isinstance(spec, dict) else spec
        for alias in aliases or []:
            a = re.sub(r"\s+", " ", normalize_header_cell(alias))
            if key_flat == a:
                return True
            if "работаете" in a and "работаете" in key_flat:
                return True
            if "вид доступа" in a and "вид доступа" in key_flat and "требуемый" not in key_flat:
                return True
    return False


def _find_header_col(
    header_map: dict[str, int],
    key: str,
    title: str,
    mapping_cfg: dict,
) -> int | None:
    if key in header_map:
        return header_map[key]
    key_flat = re.sub(r"\s+", " ", key)
    for h_key, idx in header_map.items():
        h_flat = re.sub(r"\s+", " ", h_key)
        if h_flat == key_flat:
            return idx
        if "работаете" in key_flat and "работаете" in h_flat:
            return idx
        if (
            "вид доступа" in key_flat
            and "вид доступа" in h_flat
            and "требуемый" not in h_flat
        ):
            return idx
    # «Код» → «код лпу»
    if key in {"код", "код лпу"} and "код лпу" in header_map:
        return header_map["код лпу"]
    if key == "код" and "код" in header_map:
        return header_map["код"]
    return None


def _read_header_map(ws, header_row_1: int) -> dict[str, int]:
    header_map: dict[str, int] = {}
    max_col = ws.max_column or 1
    for col_idx in range(1, max_col + 1):
        val = ws.cell(header_row_1, col_idx).value
        if val is None or str(val).strip() == "":
            continue
        header_map[normalize_header_cell(val)] = col_idx
    return header_map


def _resolve_sheet(wb, sheet_name: str):
    if sheet_name in wb.sheetnames:
        return wb[sheet_name]
    for n in wb.sheetnames:
        if n.strip() == sheet_name.strip():
            return wb[n]
    target = _safe_sheet_name(sheet_name)
    for n in wb.sheetnames:
        if _safe_sheet_name(n) == target:
            return wb[n]
    return None


def _convert_franchise_in_sheet(
    ws, header_row_1: int, header_map: dict[str, int], mapping_cfg: dict
) -> None:
    aliases = [
        normalize_header_cell(a)
        for a in mapping_cfg.get("franchise_column_aliases", [])
    ]
    target_cols = []
    for key, col_idx in header_map.items():
        if key in aliases or "франшиз" in key:
            target_cols.append(col_idx)
    if not target_cols:
        return
    max_row = ws.max_row or header_row_1
    for col_idx in target_cols:
        for r in range(header_row_1 + 1, max_row + 1):
            cell = _safe_cell(ws, r, col_idx)
            try:
                new_val = _to_percent(cell.value)
                if new_val != cell.value:
                    cell.value = new_val
            except AttributeError:  # MergedCell
                continue


def _color(value: str) -> str:
    return str(value).replace("#", "")


def _is_empty_val(val: object) -> bool:
    if val is None:
        return True
    if isinstance(val, float) and pd.isna(val):
        return True
    return str(val).strip() in {"", "nan", "None"}


def _safe_sheet_name(name: str) -> str:
    bad = set(r"[]:*?/\\")
    cleaned = "".join("_" if c in bad else c for c in name).strip()
    return (cleaned or "Sheet")[:31]


def _cell_str(val: object) -> object:
    if val is None:
        return ""
    if isinstance(val, float) and pd.isna(val):
        return ""
    return val
