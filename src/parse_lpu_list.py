"""Чтение файла СПИСОК ЛПУ."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, BinaryIO, Mapping

import pandas as pd

from src.file_reader import read_tables
from src.header_detect import ColumnMappingResult, apply_header, detect_header_and_map

logger = logging.getLogger(__name__)


@dataclass
class LpuListDocument:
    raw: pd.DataFrame
    detection: ColumnMappingResult
    data: pd.DataFrame | None = None
    mapping: dict[str, str | None] = field(default_factory=dict)
    source_name: str = ""
    sheet_name: str = ""


def load_lpu_list(
    path: str | Path | None = None,
    file_obj: BinaryIO | None = None,
    filename: str | None = None,
) -> LpuListDocument:
    tables = read_tables(path=path, file_obj=file_obj, filename=filename)
    if not tables:
        raise ValueError("СПИСОК ЛПУ пуст")
    # Берём лист с наибольшим числом строк
    table = max(tables, key=lambda t: len(t.raw))
    det = detect_header_and_map(table.raw, section="lpu_list")
    logger.info(
        "СПИСОК ЛПУ лист «%s»: шапка=%s, conf=%.2f, строк сырых=%s",
        table.name,
        det.header_row,
        det.confidence,
        len(table.raw),
    )
    return LpuListDocument(
        raw=table.raw,
        detection=det,
        mapping=dict(det.mapping),
        source_name=filename or str(path or ""),
        sheet_name=table.name,
    )


def materialize_lpu_list(
    doc: LpuListDocument,
    header_row: int | None = None,
    mapping: dict[str, str | None] | None = None,
) -> pd.DataFrame:
    row = header_row if header_row is not None else doc.detection.header_row
    det = detect_header_and_map(doc.raw, section="lpu_list", forced_header_row=row)
    df = apply_header(doc.raw, row, columns=det.columns)
    use_map = mapping if mapping is not None else det.mapping
    doc.mapping = dict(use_map)
    doc.detection = det

    def col(logical: str) -> str | None:
        return use_map.get(logical)

    # один проход по записям вместо iterrows() на каждую колонку
    recs = df.to_dict("records")
    name_short = [_cell(r, col("name_short")) for r in recs]
    name_full = [_cell(r, col("name_full")) for r in recs]
    # предпочтительно краткое, иначе полное
    display_names = [
        s if s else f for s, f in zip(name_short, name_full, strict=True)
    ]

    out = df.copy()
    out["_lpu_name"] = display_names
    out["_lpu_name_full"] = name_full
    out["_lpu_name_short"] = name_short
    out["_lpu_address"] = [_cell(r, col("address")) for r in recs]
    out["_lpu_address_old"] = [_cell(r, col("address_old")) for r in recs]
    out["_lpu_address_legal"] = [_cell(r, col("address_legal")) for r in recs]
    out["_lpu_inn"] = [_cell(r, col("inn")) for r in recs]
    out["_lpu_ogrn"] = [_cell(r, col("ogrn")) for r in recs]
    out["_lpu_code"] = [_cell(r, col("code")) for r in recs]
    out["_lpu_rating"] = [_cell(r, col("rating")) for r in recs]
    out["_lpu_status"] = [_cell(r, col("status")) for r in recs]
    out["_lpu_go_to"] = [_cell(r, col("go_to")) for r in recs]
    out["_lpu_fozl"] = [_cell(r, col("fozl")) for r in recs]
    out["_lpu_region"] = [_cell(r, col("region")) for r in recs]
    out["_lpu_vmp"] = [_cell(r, col("vmp")) for r in recs]
    out["_lpu_age"] = [_cell(r, col("age_category")) for r in recs]
    # № / ID из списка (колонка может нормализоваться в «№» или «no»)
    list_no_col = col("list_no")
    if not list_no_col:
        for candidate in ("№", "no", "n", "id"):
            if candidate in out.columns:
                list_no_col = candidate
                break
    out["_lpu_list_no"] = [_cell(r, list_no_col) for r in recs]

    # убрать строки без имени и кода
    mask_keep = [
        bool(n or c)
        for n, c in zip(out["_lpu_name"], out["_lpu_code"], strict=True)
    ]
    out = out.loc[mask_keep].reset_index(drop=True)
    doc.data = out
    logger.info("СПИСОК ЛПУ: %s строк после разбора", len(out))
    return out


def _cell(row: Mapping[str, Any], colname: str | None) -> str:
    if not colname or colname not in row:
        return ""
    val = row[colname]
    if val is None or (isinstance(val, float) and pd.isna(val)):
        return ""
    s = str(val).strip()
    if s.endswith(".0") and s.replace(".", "", 1).isdigit():
        s = s[:-2]
    return "" if s.lower() in {"nan", "none"} else s
