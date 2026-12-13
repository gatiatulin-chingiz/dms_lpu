"""Экспорт: дозаполнение исходного файла ЗАДАНИЕ + раскраска колонок."""

from __future__ import annotations

import logging
import re
from copy import copy
from io import BytesIO
from pathlib import Path
from typing import Any, Mapping

import pandas as pd
from openpyxl import load_workbook
from openpyxl.styles import Alignment, PatternFill
from openpyxl.utils import get_column_letter

from src.config_utils import load_column_mapping
from src.enrich import _to_percent
from src.normalize import normalize_header_cell
from src.result_page import EXTENSION_COLUMNS, RESULT_SHEET_NAME

logger = logging.getLogger(__name__)


def mark_multiline_cell(cell, ws) -> None:
    """Несколько значений через перевод строки — сразу видны, без ручного autofit."""
    val = cell.value
    if not isinstance(val, str) or "\n" not in val:
        return
    cell.alignment = Alignment(wrap_text=True, vertical="top")
    lines = val.count("\n") + 1
    need = min(15.0 * lines + 2, 180)
    current = ws.row_dimensions[cell.row].height
    if current is None or need > current:
        ws.row_dimensions[cell.row].height = need


def _wrap_multiline_bytes(data: bytes) -> bytes:
    bio = BytesIO(data)
    try:
        wb = load_workbook(bio)
    except Exception:  # noqa: BLE001
        return data
    for ws in wb.worksheets:
        for row in ws.iter_rows():
            for cell in row:
                mark_multiline_cell(cell, ws)
    out = BytesIO()
    wb.save(out)
    return out.getvalue()


def export_result_workbook(
    enriched_sheets: Mapping[str, pd.DataFrame],
    path: str | Path | None = None,
    *,
    result_sheet_name: str = "result_MI",
    result_page: pd.DataFrame | None = None,
) -> bytes:
    """
    Выгрузка как у Mainslab после PDF: один (или несколько) лист(ов) результата,
    без исходного PDF/шаблона. Плюс наша страница Result_Service_Lab, если передана.
    """
    buffer = BytesIO()
    with pd.ExcelWriter(buffer, engine="openpyxl") as writer:
        if len(enriched_sheets) == 1:
            name, df = next(iter(enriched_sheets.items()))
            export_df = _prepare_result_export_df(df)
            export_df.to_excel(
                writer, sheet_name=_safe_sheet_name(result_sheet_name), index=False
            )
            logger.info(
                "Result-лист «%s» (%s): %s строк",
                result_sheet_name,
                name,
                len(export_df),
            )
        else:
            for name, df in enriched_sheets.items():
                export_df = _prepare_result_export_df(df)
                safe = _safe_sheet_name(f"result_MI_{name}")
                export_df.to_excel(writer, sheet_name=safe, index=False)
                logger.info("Result-лист «%s»: %s строк", safe, len(export_df))
    data = buffer.getvalue()
    if result_page is not None:
        data = _append_result_page_bytes(data, result_page)
    data = _wrap_multiline_bytes(data)
    if path is not None:
        Path(path).write_bytes(data)
        logger.info("Файл сохранён: %s", path)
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
) -> bytes:
    """Fallback: чистый Excel (если нет исходного файла)."""
    return export_result_workbook(
        sheets, path=path, result_sheet_name="result_MI", result_page=result_page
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
    fill_similar = PatternFill(
        start_color=_color(colors.get("similar", "C6EFCE")),
        end_color=_color(colors.get("similar", "C6EFCE")),
        fill_type="solid",
    )
    fill_contract = PatternFill(
        start_color=_color(colors.get("contract", "E4DFEC")),
        end_color=_color(colors.get("contract", "E4DFEC")),
        fill_type="solid",
    )
    thr = {}
    try:
        from src.config_utils import load_matching_config

        thr = load_matching_config().get("thresholds", {})
    except Exception:  # noqa: BLE001
        thr = {}
    found_min = float(thr.get("found_min", 85))

    if isinstance(source, (bytes, bytearray)):
        wb = load_workbook(BytesIO(source))
    else:
        wb = load_workbook(source)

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

        header_map = _read_header_map(ws, header_row_1)
        max_col = max(header_map.values()) if header_map else (ws.max_column or 1)

        # какие заголовки из enriched нужно писать
        write_titles: list[str] = []
        for title in list(enriched.columns):
            key = normalize_header_cell(title)
            is_new = title in enrich_cols or title in tech_cols or title in contract_cols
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
                if title in tech_cols:
                    cell.fill = fill_tech
                elif title in contract_cols:
                    cell.fill = fill_contract
                else:
                    cell.fill = fill_enrich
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
                if title in tech_cols:
                    cell.fill = fill_tech
                elif title in contract_cols:
                    cell.fill = fill_contract
                else:
                    cell.fill = fill_enrich

        # закрасить только новые колонки (не «Код ЛПУ» / ФОЗЛ / ВМП Mainslab)
        for title, col_idx in col_index_by_title.items():
            if title not in newly_created:
                continue
            if title in tech_cols:
                fill = fill_tech
            elif title in contract_cols:
                fill = fill_contract
            else:
                fill = fill_enrich
            _safe_cell(ws, header_row_1, col_idx).fill = fill
            for i in range(n_rows):
                excel_row = header_row_1 + 1 + i
                _safe_cell(ws, excel_row, col_idx).fill = fill

        # подсветка высокой уверенности + похожих АКТИВ (только наши новые колонки)
        _highlight_similar_rows(
            ws,
            enriched,
            header_row_1,
            {t: c for t, c in col_index_by_title.items() if t in newly_created},
            fill_similar,
            found_min,
            mapping_cfg,
        )

        logger.info(
            "Дозаполнен лист «%s»: %s строк данных",
            ws.title,
            n_rows,
        )

    out = BytesIO()
    if result_page is not None:
        write_result_page_sheet(wb, result_page, mapping_cfg)
    wb.save(out)
    data = _wrap_multiline_bytes(out.getvalue())
    if path is not None:
        Path(path).write_bytes(data)
        logger.info("Файл сохранён: %s", path)
    return data


def _highlight_similar_rows(
    ws,
    enriched: pd.DataFrame,
    header_row_1: int,
    col_index_by_title: dict[str, int],
    fill_similar: PatternFill,
    found_min: float,
    mapping_cfg: dict,
) -> None:
    """Зелёным: код / альтернативы / уверенность при высокой уверенности."""
    result_cols = mapping_cfg.get("result_columns") or {}
    enrich_cols = mapping_cfg.get("enrich_columns") or {}
    conf_title = result_cols.get("confidence", "Уверенность, %")
    alt_title = result_cols.get("alternatives", "Альтернативы")
    status_title = result_cols.get("match_status", "Статус сверки")
    code_titles = [
        enrich_cols.get("code", "Код"),
    ]
    highlight_titles = {alt_title, conf_title, status_title, *code_titles}

    for i in range(len(enriched)):
        conf_raw = enriched.iloc[i][conf_title] if conf_title in enriched.columns else 0
        try:
            conf = float(conf_raw)
        except (TypeError, ValueError):
            conf = 0.0
        alts = ""
        if alt_title in enriched.columns:
            alts = str(enriched.iloc[i][alt_title] or "").strip()
        status = ""
        if status_title in enriched.columns:
            status = str(enriched.iloc[i][status_title] or "")
        if conf < found_min and not alts:
            continue
        if status in {"Не найдено", "Нет данных в строке"}:
            continue
        excel_row = header_row_1 + 1 + i
        for title, col_idx in col_index_by_title.items():
            key = normalize_header_cell(title)
            if title in highlight_titles or key in {
                "код",
                "альтернативы",
                "уверенность, %",
                "статус сверки",
            }:
                _safe_cell(ws, excel_row, col_idx).fill = fill_similar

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


def write_result_page_sheet(wb, df: pd.DataFrame, mapping_cfg: dict) -> None:
    """Добавляет лист Result_Service_Lab; расширения красит отдельным цветом."""
    if RESULT_SHEET_NAME in wb.sheetnames:
        wb.remove(wb[RESULT_SHEET_NAME])
    ws = wb.create_sheet(RESULT_SHEET_NAME)

    ext = set(EXTENSION_COLUMNS)
    color = str((mapping_cfg.get("colors") or {}).get("result_extension", "F8CBAD"))
    fill_ext = PatternFill(
        start_color=_color(color), end_color=_color(color), fill_type="solid"
    )

    n_rows = len(df)
    for idx, title in enumerate(df.columns, 1):
        cell = ws.cell(1, idx, title)
        if title in ext:
            cell.fill = fill_ext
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
        if title not in ext:
            continue
        for r in range(1, n_rows + 2):
            ws.cell(r, idx).fill = fill_ext

    logger.info("Лист «%s»: %s строк", RESULT_SHEET_NAME, n_rows)


def _append_result_page_bytes(data: bytes, df: pd.DataFrame) -> bytes:
    bio = BytesIO(data)
    try:
        wb = load_workbook(bio)
    except Exception:  # noqa: BLE001
        logger.exception("Не удалось открыть workbook для Result_Service_Lab")
        return data
    write_result_page_sheet(wb, df, load_column_mapping())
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
