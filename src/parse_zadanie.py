"""Чтение и подготовка файла ЗАДАНИЕ."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO

import pandas as pd

from src.file_reader import SheetTable, read_tables
from src.header_detect import ColumnMappingResult, apply_header, detect_header_and_map
from src.mainslab_firewall import (
    is_mainslab_answer_column,
    is_mainslab_result_sheet,
    is_service_result_sheet,
)
from src.contract_lpu import is_contract_lpu_sheet
from src.normalize import (
    coalesce_name_address,
    normalize_header_cell,
    split_name_and_address,
    _looks_like_address,
)

logger = logging.getLogger(__name__)


def sheet_eligible_for_matching(
    df: pd.DataFrame,
    mapping: dict | None,
) -> bool:
    """Лист годится для сверки: есть источник имени+адреса и достаточно адресных строк.

    Общий гейт для pipeline и parity (1:1).
    """
    mapping = mapping or {}
    has_name = bool(mapping.get("name") or mapping.get("name_and_address"))
    has_addr = bool(mapping.get("address") or mapping.get("name_and_address"))
    if not has_name or not has_addr:
        return False
    cols = set(df.columns)
    if "_lpu_name" not in cols or "_lpu_address" not in cols:
        return False

    def _ok(v: object) -> str:
        s = str(v or "").strip()
        if not s or s.lower() in {"nan", "none"}:
            return ""
        return s

    names = [_ok(v) for v in df["_lpu_name"].tolist()]
    addrs = [_ok(v) for v in df["_lpu_address"].tolist()]
    named = [(n, a) for n, a in zip(names, addrs) if n]
    if not named:
        return False
    n_good_addr = sum(
        1
        for _, a in named
        if a and len(a) >= 8 and _looks_like_address(a)
    )
    # абсолютный порог: программные листы дают 0, перечни ЛПУ — десятки+
    # доля не подходит (в перечне много шапок разделов без адреса)
    return n_good_addr >= 8


@dataclass
class ZadanieSheet:
    name: str
    raw: pd.DataFrame
    detection: ColumnMappingResult
    data: pd.DataFrame | None = None
    mapping: dict[str, str | None] = field(default_factory=dict)
    source_format: str = ""
    warnings: list[str] = field(default_factory=list)
    merged_ranges: list[tuple[int, int, int, int]] = field(default_factory=list)
    merged_filled: list[tuple[int, int]] = field(default_factory=list)


@dataclass
class ZadanieDocument:
    sheets: list[ZadanieSheet]
    source_name: str = ""
    # листы «ЛПУ из договора» / «ЛПУ текущий договор» — второй барьер, не задание
    contract_sheets: list[SheetTable] = field(default_factory=list)


def load_zadanie(
    path: str | Path | None = None,
    file_obj: BinaryIO | None = None,
    filename: str | None = None,
    *,
    include_result_sheets: bool = False,
) -> ZadanieDocument:
    """
    Читает ЗАДАНИЕ.

    По умолчанию листы-ответы Mainslab (result_*, «Результирующий список»)
    пропускаются — они только эталон для метрик, не вход сверки.
    include_result_sheets=True — загрузить и их (служебные сценарии).

    Листы «ЛПУ из договора» / «ЛПУ текущий договор» в сверку со СПИСКОМ не
    идут: они попадают в contract_sheets и используются как второй барьер.
    """
    tables = read_tables(path=path, file_obj=file_obj, filename=filename)
    return zadanie_from_tables(
        tables,
        source_name=filename or str(path or ""),
        include_result_sheets=include_result_sheets,
    )


def zadanie_from_tables(
    tables: list[SheetTable],
    *,
    source_name: str = "",
    include_result_sheets: bool = False,
) -> ZadanieDocument:
    """Собирает ЗАДАНИЕ из уже прочитанных листов (без повторного чтения)."""
    sheets: list[ZadanieSheet] = []
    contract_sheets: list[SheetTable] = []
    for table in tables:
        if is_service_result_sheet(table.name):
            logger.info(
                "Пропуск листа «%s»: наша страница результата, не задание",
                table.name,
            )
            continue
        if not include_result_sheets and is_mainslab_result_sheet(table.name):
            logger.info(
                "Пропуск листа «%s»: ответ Mainslab, не задание",
                table.name,
            )
            continue
        if is_contract_lpu_sheet(table.name):
            logger.info(
                "Лист «%s»: список ЛПУ из договора — в сверку не идёт (второй барьер)",
                table.name,
            )
            contract_sheets.append(table)
            continue
        # пустые / почти пустые листы
        if table.raw is None or len(table.raw) < 2 or table.raw.shape[1] < 1:
            logger.info("Пропуск пустого листа «%s»", table.name)
            continue
        det = detect_header_and_map(table.raw, section="zadanie")
        sheets.append(
            ZadanieSheet(
                name=table.name,
                raw=table.raw,
                detection=det,
                mapping=dict(det.mapping),
                source_format=table.source_format,
                warnings=list(table.warnings or []),
                merged_ranges=list(table.merged_ranges),
                merged_filled=list(table.merged_filled),
            )
        )
        logger.info(
            "ЗАДАНИЕ лист «%s»: кандидат шапки=%s, conf=%.2f",
            table.name,
            det.header_row,
            det.confidence,
        )
    if not sheets and tables:
        # файл только из result_* (как Mainslab после PDF) — предупредим
        only_result = all(
            is_mainslab_result_sheet(t.name) or is_service_result_sheet(t.name)
            for t in tables
        )
        if only_result:
            logger.warning(
                "В файле только листы-ответы Mainslab — нет листов задания для сверки"
            )
    return ZadanieDocument(
        sheets=sheets,
        source_name=source_name,
        contract_sheets=contract_sheets,
    )


def load_mainslab_gold_sheets(
    path: str | Path | None = None,
    file_obj: BinaryIO | None = None,
    filename: str | None = None,
) -> ZadanieDocument:
    """Только листы-эталоны Mainslab (для паритета)."""
    tables = read_tables(path=path, file_obj=file_obj, filename=filename)
    sheets: list[ZadanieSheet] = []
    for table in tables:
        if not is_mainslab_result_sheet(table.name):
            continue
        if table.raw is None or len(table.raw) < 2:
            continue
        det = detect_header_and_map(table.raw, section="zadanie")
        sheets.append(
            ZadanieSheet(
                name=table.name,
                raw=table.raw,
                detection=det,
                mapping=dict(det.mapping),
                source_format=table.source_format,
                warnings=list(table.warnings or []),
                merged_ranges=list(table.merged_ranges),
                merged_filled=list(table.merged_filled),
            )
        )
    return ZadanieDocument(sheets=sheets, source_name=filename or str(path or ""))




def _detect_repeated_header_blocks(
    raw: pd.DataFrame,
    header_row: int,
    columns: list[str],
) -> tuple[list[tuple[int, int, int, int, int]], set[int]]:
    """Находит повторные шапки со сдвигом колонок и диапазоны строк под ними.

    Возвращает блоки (df_start, df_end, shift_d, covered_min, covered_max):
    в строке повторной шапки ячейка c соответствует колонке основной шапки c+d,
    поэтому значение основной колонки j в строках блока лежит в исходной c=j-d.
    """
    if header_row >= len(raw) or len(raw) <= header_row + 1:
        return [], set()
    n_cols = min(len(columns), raw.shape[1])
    main_norm = [
        normalize_header_cell(v)
        for v in raw.iloc[header_row].tolist()[:n_cols]
    ]
    if sum(1 for t in main_norm if t) < 3:
        return [], set()

    candidates: list[tuple[int, int, set[int]]] = []
    for r in range(header_row + 1, len(raw)):
        vals = raw.iloc[r].tolist()[:n_cols]
        row_norm = [normalize_header_cell(v) for v in vals]
        nonempty = [c for c, t in enumerate(row_norm) if t]
        if len(nonempty) < 3:
            continue
        best: tuple[int, set[int]] | None = None
        for d in range(-6, 7):
            if d == 0:
                continue
            matched: set[int] = set()
            for c in nonempty:
                j = c + d
                if (
                    0 <= j < len(main_norm)
                    and main_norm[j]
                    and row_norm[c] == main_norm[j]
                ):
                    matched.add(j)
            if len(matched) < 3:
                continue
            if best is None or len(matched) > len(best[1]):
                best = (d, matched)
        if best is None:
            continue
        d, matched = best
        if len(matched) / max(len(nonempty), 1) < 0.5:
            continue
        candidates.append((r, d, matched))

    blocks: list[tuple[int, int, int, int, int]] = []
    skip_rows: set[int] = set()
    for idx, (r, d, matched) in enumerate(candidates):
        skip_rows.add(r - (header_row + 1))
        next_r = candidates[idx + 1][0] if idx + 1 < len(candidates) else len(raw)
        start = r + 1 - (header_row + 1)
        end = next_r - (header_row + 1)
        if start < end:
            blocks.append((start, end, d, min(matched), max(matched)))
    return blocks, skip_rows


def materialize_sheet(
    sheet: ZadanieSheet,
    header_row: int | None = None,
    mapping: dict[str, str | None] | None = None,
) -> pd.DataFrame:
    """Применяет шапку и маппинг, добавляет служебные поля name/address."""
    row = header_row if header_row is not None else sheet.detection.header_row
    det = detect_header_and_map(
        sheet.raw, section="zadanie", forced_header_row=row
    )
    cols = det.columns
    df = apply_header(sheet.raw, row, columns=cols)
    use_map = mapping if mapping is not None else det.mapping
    sheet.mapping = dict(use_map)
    sheet.detection = det

    name_col = use_map.get("name")
    addr_col = use_map.get("address")
    combined_col = use_map.get("name_and_address")
    city_col = use_map.get("city")
    inn_col = use_map.get("inn")
    ogrn_col = use_map.get("ogrn")
    code_col = use_map.get("code")
    vmp_col = use_map.get("vmp")
    variant_col = use_map.get("variant") or det.mapping.get("variant")
    # стена Mainslab: ответные колонки не кладём во входные служебные поля
    if variant_col and is_mainslab_answer_column(variant_col):
        variant_col = None
    if code_col and is_mainslab_answer_column(code_col):
        code_col = None
    if vmp_col and is_mainslab_answer_column(vmp_col):
        # ВМП из блока ответа Mainslab не используем; входной ВМП ТЗ обычно без маркеров
        pass
    if name_col and is_mainslab_answer_column(name_col):
        name_col = None
    if addr_col and is_mainslab_answer_column(addr_col):
        addr_col = None
    if combined_col and is_mainslab_answer_column(combined_col):
        combined_col = None

    blocks, skip_rows = _detect_repeated_header_blocks(
        sheet.raw, row, cols
    )
    col_index = {name: i for i, name in enumerate(cols)}

    def src_col(row_idx: int, col: str | None) -> str | None:
        if not col or col not in col_index:
            return col
        j = col_index[col]
        for start, end, d, lo, hi in blocks:
            if start <= row_idx < end and lo <= j <= hi:
                shifted = j - d
                if 0 <= shifted < len(cols):
                    return cols[shifted]
        return col

    names: list[str] = []
    addrs: list[str] = []
    cities: list[str] = []
    inns: list[str] = []
    ogrns: list[str] = []
    codes: list[str] = []
    vmps: list[str] = []
    variants: list[str] = []
    for idx, r in df.iterrows():
        if idx in skip_rows:
            names.append("")
            addrs.append("")
            cities.append("")
            inns.append("")
            ogrns.append("")
            codes.append("")
            vmps.append("")
            variants.append("")
            continue
        name_src = src_col(idx, name_col)
        addr_src = src_col(idx, addr_col)
        name = _cell(r, name_src)
        addr = _cell(r, addr_src)
        if name_src and addr_src and name_src == addr_src and (name or addr):
            combined_same = name or addr
            n2, a2 = split_name_and_address(combined_same)
            if a2:
                name = n2 or name
                addr = a2
        if combined_col:
            combined = _cell(r, src_col(idx, combined_col))
            if combined:
                n2, a2 = split_name_and_address(combined)
                # combined часто единственный источник (лист 2.11)
                if not name:
                    name = n2 or combined
                # адрес из combo приоритетнее (не затирать ВМП/услугой)
                if a2:
                    addr = a2
                elif not addr or not _looks_like_address(addr):
                    addr = a2 or ""
                # если «имя» целиком адрес — разложим
                if name and not addr and a2:
                    name, addr = n2, a2
                elif name and not addr:
                    n3, a3 = split_name_and_address(name)
                    if a3:
                        name, addr = n3 or name, a3
        # улица в «названии», в адресе только метро (дети / доплата)
        name, addr = coalesce_name_address(name, addr)
        names.append(name)
        addrs.append(addr)
        cities.append(_cell(r, src_col(idx, city_col)))
        inns.append(_cell(r, src_col(idx, inn_col)))
        ogrns.append(_cell(r, src_col(idx, ogrn_col)))
        codes.append(_cell(r, src_col(idx, code_col)))
        vmps.append(_cell(r, src_col(idx, vmp_col)))
        variants.append(_cell(r, src_col(idx, variant_col)))

    df = df.copy()
    df["_lpu_name"] = names
    df["_lpu_address"] = addrs
    df["_lpu_city"] = cities
    df["_lpu_inn"] = inns
    df["_lpu_ogrn"] = ogrns
    df["_lpu_code"] = codes
    df["_lpu_vmp"] = vmps
    df["_lpu_variant"] = variants
    df["_sheet_name"] = sheet.name
    df["_merged_continuation"] = _merged_continuation_flags(
        df=df,
        header_row=row,
        n_rows=len(df),
        merged_ranges=sheet.merged_ranges,
        filled_cells=set(sheet.merged_filled or []),
        col_index=col_index,
        name_col=name_col,
        addr_col=addr_col,
        combined_col=combined_col,
        names=names,
        addrs=addrs,
    )

    # убрать полностью пустые строки (все исходные колонки пустые)
    original_cols = [c for c in df.columns if not c.startswith("_")]
    if original_cols:
        mask = df[original_cols].apply(
            lambda row: any(str(v).strip() not in {"", "None", "nan"} for v in row if v is not None),
            axis=1,
        )
        # не удаляем строки по ТЗ — оставляем все, включая пустые
        # но пометим пустые
        df["_row_empty"] = ~mask
    else:
        df["_row_empty"] = True

    sheet.data = df
    logger.info("ЗАДАНИЕ «%s»: %s строк данных", sheet.name, len(df))
    return df


def _merged_continuation_flags(
    *,
    df: pd.DataFrame,
    header_row: int,
    n_rows: int,
    merged_ranges: list[tuple[int, int, int, int]],
    filled_cells: set[tuple[int, int]],
    col_index: dict[str, int],
    name_col: str | None,
    addr_col: str | None,
    combined_col: str | None,
    names: list[str],
    addrs: list[str],
) -> list[bool]:
    """Строки-продолжения вертикально объединённых ячеек ЛПУ.

    Если наименование (или «имя+адрес») объединено по вертикали, значение
    разворачивается на нижние строки. Такие строки не являются отдельным
    ЛПУ: маппинги пишутся только в первую строку блока, а в Result_Service_Lab
    строка попадает один раз на адрес. Если у строки-продолжения есть
    собственный адрес, отличный от адреса первой строки, — это отдельный
    адрес того же ЛПУ, его сверяем как обычно.
    """
    flags = [False] * n_rows
    if not filled_cells or not merged_ranges:
        return flags
    by_col: dict[int, list[tuple[int, int]]] = {}
    for r0, r1, c0, c1 in merged_ranges:
        if r1 > r0 and c0 == c1:
            by_col.setdefault(c0, []).append((min(r0, r1), max(r0, r1)))

    def _pos(col: str | None) -> int | None:
        if not col:
            return None
        pos = col_index.get(col)
        return pos if isinstance(pos, int) else None

    def _anchor(raw_row: int, pos: int | None) -> int | None:
        if pos is None:
            return None
        best: int | None = None
        for r0, r1 in by_col.get(pos, ()):
            if r0 < raw_row <= r1 and (best is None or r0 > best):
                best = r0
        return best

    def _norm(v: str) -> str:
        text = (v or "").strip().lower().replace("ё", "е")
        return re.sub(r"[^0-9a-zа-я]+", " ", text).strip()

    name_pos = _pos(name_col)
    addr_pos = _pos(addr_col)
    comb_pos = _pos(combined_col)

    for i in range(n_rows):
        raw_row = header_row + 1 + i
        rec = df.iloc[i]
        name_cell = _cell(rec, name_col)
        addr_cell = _cell(rec, addr_col)
        comb_cell = _cell(rec, combined_col)
        comb_a2 = ""
        if comb_cell:
            _, comb_a2 = split_name_and_address(comb_cell)

        name_merged = False
        anchor_raw: int | None = None
        if name_pos is not None and name_cell and (raw_row, name_pos) in filled_cells:
            name_merged = True
            anchor_raw = _anchor(raw_row, name_pos)
        elif comb_pos is not None and comb_cell and not name_cell:
            if (raw_row, comb_pos) in filled_cells:
                name_merged = True
                anchor_raw = _anchor(raw_row, comb_pos)

        addr_merged = False
        addr_own = False
        if comb_pos is not None and comb_a2 and comb_cell:
            if (raw_row, comb_pos) in filled_cells:
                addr_merged = True
            else:
                addr_own = True
        elif addr_pos is not None and addr_cell:
            if (raw_row, addr_pos) in filled_cells:
                addr_merged = True
            else:
                addr_own = True

        if name_merged:
            if addr_own and not addr_merged and addrs[i]:
                anchor_idx = (
                    anchor_raw - (header_row + 1)
                    if anchor_raw is not None
                    else None
                )
                anchor_addr = (
                    addrs[anchor_idx]
                    if anchor_idx is not None and 0 <= anchor_idx < n_rows
                    else ""
                )
                if _norm(addrs[i]) != _norm(anchor_addr):
                    continue
            flags[i] = True
        elif addr_merged and not names[i]:
            flags[i] = True
    return flags


def _cell(row: pd.Series, col: str | None) -> str:
    if not col or col not in row.index:
        return ""
    val = row[col]
    if val is None or (isinstance(val, float) and pd.isna(val)):
        return ""
    s = str(val).strip()
    return "" if s.lower() in {"nan", "none"} else s
