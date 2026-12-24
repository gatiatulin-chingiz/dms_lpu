"""Умный поиск строки шапки и маппинг колонок."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

import pandas as pd
from rapidfuzz import fuzz

from src.config_utils import load_column_mapping
from src.mainslab_firewall import (
    filter_input_columns,
    is_mainslab_answer_column,
)
from src.normalize import normalize_header_cell

logger = logging.getLogger(__name__)


def _semantic_anchors() -> dict[str, list[str]]:
    cfg = load_column_mapping()
    raw = cfg.get("semantic_anchors") or {}
    out: dict[str, list[str]] = {}
    for key, vals in raw.items():
        if isinstance(vals, list):
            out[str(key)] = [str(a) for a in vals]
    return out


def _section_aliases(section: str) -> dict[str, list[str]]:
    """logical_field -> смысловые якоря для полей секции."""
    cfg = load_column_mapping()
    fields = cfg.get("section_fields", {}).get(section) or []
    anchors = _semantic_anchors()
    if not fields:
        return anchors
    return {str(f): anchors.get(str(f), []) for f in fields if f in anchors}


@dataclass
class HeaderCandidate:
    row_index: int
    score: float
    cells: list[str]


@dataclass
class ColumnMappingResult:
    header_row: int
    mapping: dict[str, str | None]  # logical -> actual column name
    confidence: float
    needs_confirmation: bool
    candidates: list[HeaderCandidate] = field(default_factory=list)
    columns: list[str] = field(default_factory=list)


def _anchors_for_field(logical: str) -> list[str]:
    """Якоря поля из единого словаря semantic_anchors."""
    return list(_semantic_anchors().get(logical, []))


def _alias_matches_partial(key: str, alias: str) -> bool:
    """Частичное совпадение заголовка с якорем по границе слова.

    «программа» не должна матчить комбинированную колонку
    «программа/вид медпомощи/наименование лпу».
    """
    if len(key) < 4 or len(alias) < 4:
        return False
    if key.startswith(alias):
        rest = key[len(alias) :]
        return rest == "" or rest[0].isspace()
    if alias.startswith(key):
        rest = alias[len(key) :]
        return rest == "" or rest[0].isspace()
    return False


def find_header_column_by_anchors(
    columns: list[str], logical: str
) -> str | None:
    """Колонка по точному/начальному совпадению нормализованного заголовка."""
    norm_aliases = [
        normalize_header_cell(a) for a in _anchors_for_field(logical)
    ]
    norm_aliases = [a for a in norm_aliases if a]
    for col in columns:
        if normalize_header_cell(col) in norm_aliases:
            return col
    partial = [
        col
        for col in columns
        if (key := normalize_header_cell(col))
        and any(_alias_matches_partial(key, alias) for alias in norm_aliases)
    ]
    return partial[0] if len(partial) == 1 else None


_CORE_FIELDS = ("name", "name_full", "name_short", "name_and_address", "address")


def _best_alias_score(text: str, aliases: list[str]) -> float:
    best = 0.0
    for alias in aliases:
        alias_n = normalize_header_cell(alias)
        if not alias_n:
            continue
        if text == alias_n:
            return 100.0
        if alias_n in text or text in alias_n:
            if len(text) > 40 and len(alias_n) < 12:
                best = max(best, float(fuzz.ratio(text[:40], alias_n)))
            else:
                best = max(best, 92.0)
        else:
            best = max(best, float(fuzz.token_set_ratio(text, alias_n)))
            if len(alias_n) > 3 and len(text) <= 48:
                best = max(best, float(fuzz.partial_ratio(text, alias_n)) * 0.9)
    return best


def score_header_row(
    cells: list[object],
    aliases_flat: list[str],
    core_aliases: list[str] | None = None,
) -> float:
    score = 0.0
    core_best = 0.0
    seen: set[str] = set()
    non_empty = 0
    long_cells = 0
    composite_bonus = 0.0
    data_like = 0
    for cell in cells:
        text = normalize_header_cell(cell)
        if not text:
            continue
        non_empty += 1
        if len(text) > 60:
            long_cells += 1
        if is_mainslab_answer_column(text):
            continue
        if _composite_name_address(text):
            composite_bonus += 2.5
        # типичные строки данных, не шапка
        low = text.lower()
        if (
            low.startswith(
                ("ооо", "ао ", "пао", "гбуз", "гауз", "фгбу", "мбуз", "ип ", "зао", "ано")
            )
            or (len(text) > 25 and any(x in low for x in (" ул.", " ул ", " пр.", " д.", " дом ")))
            or (text[:1].isdigit() and "," in text)
        ):
            data_like += 1
            score -= 0.5
            continue
        if text in seen:
            continue
        seen.add(text)
        best = _best_alias_score(text, aliases_flat)
        if core_aliases:
            core_best = max(core_best, _best_alias_score(text, core_aliases))
        if best >= 72:
            weight = 1.0 if len(text) <= 48 else 0.4
            score += (best / 100.0) * weight
    if non_empty < 2:
        return 0.0
    score += composite_bonus
    if long_cells >= 2:
        score *= 0.5
    if data_like >= 2:
        score *= 0.35
    # шапка без якоря названия/адреса — скорее строка данных
    if core_aliases and core_best < 72:
        score *= 0.5
    return score


def find_header_candidates(
    raw: pd.DataFrame,
    section: str = "zadanie",
    scan_rows: int | None = None,
) -> list[HeaderCandidate]:
    mapping_cfg = load_column_mapping()
    hd = mapping_cfg.get("header_detection", {})
    n_scan = scan_rows or int(hd.get("scan_rows", 40))
    min_score = float(hd.get("min_score", 2.0))
    aliases_map = _section_aliases(section)
    aliases_flat: list[str] = []
    for logical in aliases_map:
        aliases_flat.extend(_anchors_for_field(logical))
    core_aliases: list[str] = []
    for logical in _CORE_FIELDS:
        core_aliases.extend(_anchors_for_field(logical))

    candidates: list[HeaderCandidate] = []
    limit = min(n_scan, len(raw))
    for i in range(limit):
        row = raw.iloc[i].tolist()
        cells = [normalize_header_cell(c) for c in row if normalize_header_cell(c)]
        if len(cells) < 2:
            continue
        sc = score_header_row(row, aliases_flat, core_aliases)
        if sc >= min_score * 0.4:
            candidates.append(HeaderCandidate(row_index=i, score=sc, cells=cells[:20]))

    candidates.sort(key=lambda c: c.score, reverse=True)
    return candidates


def _header_similarity(col: str, alias: str) -> float:
    """Похожесть заголовка колонки и алиаса (0..100)."""
    alias_n = normalize_header_cell(alias)
    if not col or not alias_n:
        return 0.0
    if col == alias_n:
        return 100.0
    # короткий якорь («лпу», «мо») — только как целое слово, без partial
    if len(alias_n) <= 3:
        col_tokens = set(col.replace("/", " ").replace("-", " ").split())
        if alias_n in col_tokens:
            return 90.0
        return float(fuzz.ratio(col, alias_n))
    col_tokens = set(col.split())
    alias_tokens = set(alias_n.split())
    if len(alias_tokens) >= 3 and len(col_tokens) <= 2:
        if not col_tokens.issubset(alias_tokens):
            return max(
                float(fuzz.ratio(col, alias_n)),
                float(fuzz.partial_ratio(col, alias_n)) * 0.85,
            )
        if len(col_tokens) < len(alias_tokens) - 1:
            return float(fuzz.ratio(col, alias_n))
    if alias_n in col or col in alias_n:
        shorter, longer = (col, alias_n) if len(col) <= len(alias_n) else (alias_n, col)
        if len(shorter) / max(len(longer), 1) < 0.55:
            return max(
                float(fuzz.ratio(col, alias_n)),
                float(fuzz.partial_ratio(col, alias_n)) * 0.85,
            )
        return 93.0
    return max(
        float(fuzz.token_set_ratio(col, alias_n)),
        float(fuzz.token_sort_ratio(col, alias_n)) * 0.95,
        float(fuzz.partial_ratio(col, alias_n)) * 0.8,
    )


def _composite_name_address(col: str) -> bool:
    has_addr = "адрес" in col or "address" in col
    has_name = any(
        x in col for x in ("назван", "name", "clinic", "лпу и", "наименован")
    )
    if not has_name:
        # опечатки в «наименование» — только fuzzy, без литерального списка
        has_name = float(fuzz.partial_ratio(col, "наименование")) >= 80
    return has_addr and has_name


def _build_columns(header_cells: list[object]) -> list[str]:
    columns: list[str] = []
    for idx, cell in enumerate(header_cells):
        text = normalize_header_cell(cell)
        if not text:
            text = f"col_{idx}"
        base = text
        n = 2
        while text in columns:
            text = f"{base}_{n}"
            n += 1
        columns.append(text)
    return columns


def map_columns_from_header(
    header_cells: list[object],
    section: str = "zadanie",
    data: pd.DataFrame | None = None,
) -> tuple[dict[str, str | None], float]:
    """Возвращает logical->column_name и уверенность 0..1.

    Для листов задания роли колонок определяются по значениям под шапкой
    (src.column_roles), а не по названиям заголовков.
    """
    columns = _build_columns(header_cells)

    if section == "zadanie" and data is not None and len(data) > 0:
        from src.column_roles import infer_roles

        aliases_map = _section_aliases(section)
        logical_keys = list(
            dict.fromkeys([*aliases_map.keys(), *_semantic_anchors().keys()])
        )
        mapping: dict[str, str | None] = {k: None for k in logical_keys}
        usable = filter_input_columns(columns)
        roles, role_scores = infer_roles(data, usable)
        for key, col in roles.items():
            if key in mapping:
                mapping[key] = col
        if not mapping.get("variant"):
            used = {c for c in mapping.values() if c}
            free = [c for c in usable if c not in used]
            mapping["variant"] = find_header_column_by_anchors(free, "variant")
        conf = (
            sum(role_scores.values()) / len(role_scores) if role_scores else 0.0
        )
        if not (mapping.get("name") or mapping.get("name_and_address")):
            conf = min(conf, 0.4)
        return mapping, conf

    mapping_cfg = load_column_mapping()
    aliases_map = _section_aliases(section)
    fuzzy_thr = float(mapping_cfg.get("header_detection", {}).get("fuzzy_threshold", 72))

    usable = (
        filter_input_columns(columns) if section == "zadanie" else list(columns)
    )

    logical_keys = list(dict.fromkeys([*aliases_map.keys(), *_semantic_anchors().keys()]))
    if section != "zadanie":
        logical_keys = list(aliases_map.keys())

    mapping: dict[str, str | None] = {k: None for k in logical_keys}
    used: set[str] = set()
    scores: list[float] = []

    def specificity(key: str) -> int:
        anchors = _anchors_for_field(key)
        return max((len(a.split()) for a in anchors), default=0)

    ordered = sorted(logical_keys, key=specificity, reverse=True)

    for logical in ordered:
        if logical not in aliases_map:
            continue
        anchors = _anchors_for_field(logical)
        best_col: str | None = None
        best_score = 0.0
        for col in usable:
            if col in used:
                continue
            for alias in anchors:
                sc = _header_similarity(col, alias)
                # при равном score предпочитаем более длинный/конкретный заголовок
                if sc > best_score or (
                    sc == best_score
                    and best_col is not None
                    and len(col) > len(best_col)
                ):
                    best_score = sc
                    best_col = col
        thr = fuzzy_thr
        if logical == "code":
            thr = max(thr, 88)
        if best_col and best_score >= thr:
            mapping[logical] = best_col
            used.add(best_col)
            scores.append(best_score)
        else:
            mapping[logical] = None

    critical = ["name_short", "name_full", "address"]

    hit = sum(1 for k in critical if mapping.get(k))
    conf = (sum(scores) / len(scores) / 100.0) if scores else 0.0
    if hit == 0:
        conf = min(conf, 0.4)
    return mapping, conf


def detect_header_and_map(
    raw: pd.DataFrame,
    section: str = "zadanie",
    forced_header_row: int | None = None,
) -> ColumnMappingResult:
    mapping_cfg = load_column_mapping()
    min_score = float(mapping_cfg.get("header_detection", {}).get("min_score", 2.0))

    candidates = find_header_candidates(raw, section=section)
    if forced_header_row is not None:
        header_row = forced_header_row
        header_score = next(
            (c.score for c in candidates if c.row_index == forced_header_row),
            min_score,
        )
    elif candidates:
        header_row = candidates[0].row_index
        header_score = candidates[0].score
    else:
        header_row = 0
        header_score = 0.0

    header_cells = raw.iloc[header_row].tolist() if len(raw) > header_row else []
    columns = _build_columns(header_cells)
    data_rows: pd.DataFrame | None = None
    if len(raw) > header_row + 1:
        data_rows = raw.iloc[header_row + 1 :].copy()
        ncols = min(data_rows.shape[1], len(columns))
        data_rows = data_rows.iloc[:, :ncols]
        data_rows.columns = columns[:ncols]
    mapping, col_conf = map_columns_from_header(
        header_cells, section=section, data=data_rows
    )

    if section == "zadanie":
        # роли определяются по значениям: если шапка найдена уверенно и
        # название/адрес распознаны, низкое среднее из-за отсутствия
        # второстепенных ролей (код, ВМП, город) — не повод для предупреждения
        has_name = bool(mapping.get("name") or mapping.get("name_and_address"))
        has_addr = bool(mapping.get("address") or mapping.get("name_and_address"))
        # без явной шапки роли могут быть уверенно распознаны по значениям
        confident_content = has_name and has_addr and col_conf >= 0.75
        needs = (header_score < min_score and not confident_content) or not has_name
    else:
        needs = header_score < min_score or col_conf < 0.65
        if not (mapping.get("name_short") or mapping.get("name_full")):
            needs = True

    logger.info(
        "Шапка строка %s, score=%.2f, conf=%.2f, needs_confirm=%s",
        header_row,
        header_score,
        col_conf,
        needs,
    )
    return ColumnMappingResult(
        header_row=header_row,
        mapping=mapping,
        confidence=col_conf,
        needs_confirmation=needs,
        candidates=candidates[:5],
        columns=columns,
    )


def apply_header(
    raw: pd.DataFrame,
    header_row: int,
    columns: list[str] | None = None,
) -> pd.DataFrame:
    """Строит DataFrame с именованными колонками, сохраняя все строки данных."""
    if header_row >= len(raw):
        raise ValueError("Номер строки шапки вне диапазона")

    if columns is None:
        header_cells = raw.iloc[header_row].tolist()
        columns = []
        for idx, cell in enumerate(header_cells):
            text = normalize_header_cell(cell) or f"col_{idx}"
            base = text
            n = 2
            while text in columns:
                text = f"{base}_{n}"
                n += 1
            columns.append(text)

    data = raw.iloc[header_row + 1 :].copy()
    ncols = len(columns)
    if data.shape[1] < ncols:
        for i in range(data.shape[1], ncols):
            data[i] = None
    data = data.iloc[:, :ncols]
    data.columns = columns
    data = data.reset_index(drop=True)
    data.insert(0, "_source_row", range(header_row + 2, header_row + 2 + len(data)))
    return data
