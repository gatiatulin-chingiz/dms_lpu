"""Второй барьер сверки: ЛПУ из ЗАДАНИЯ ↔ лист «ЛПУ из договора».

Лист договора («ЛПУ из договора», «ЛПУ текущий договор», «Перечень ЛПУ по
договору»…) или отдельно загруженный Excel с таким листом — справочник
действующего договора. Строка ЗАДАНИЯ проверяется по нему уже после сверки
со СПИСКОМ ЛПУ: совпал ли найденный ЛПУ (а если кода нет — имя/адрес из
строки ТЗ) с записью договора.

Если источник договора не найден — колонка статуса заполняется
«Договор не подгружен», чтобы менеджер видел, что барьер не пройден.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Any, Iterable

import pandas as pd
from rapidfuzz import fuzz

from src.config_utils import load_column_mapping
from src.header_detect import apply_header, detect_header_and_map
from src.lpu_cache import get_or_build_lpu_cache
from src.match import _code_family
from src.normalize import basic_clean, normalize_header_cell, normalize_name

logger = logging.getLogger(__name__)

# --- коды и статусы ---

_CODE_RE = re.compile(r"^(\d{2}[А-ЯA-Z]{2}\d{3,})(?:[-–].+)?$", re.IGNORECASE)

# Логические поля листа договора, которые НЕ переносим как «прочие колонки»
_RESERVED_FIELDS = (
    "code",
    "name",
    "name_short",
    "name_full",
    "address",
    "address_old",
)

_NAME_MATCH_MIN = 90.0
_ADDRESS_MATCH_MIN = 80.0


def _cfg() -> dict[str, Any]:
    return load_column_mapping()


def contract_name_patterns() -> list[str]:
    raw = _cfg().get("contract_sheet_name_patterns") or []
    return [str(p) for p in raw if str(p).strip()]


def is_contract_lpu_sheet(sheet_name: str) -> bool:
    """True, если имя листа — список ЛПУ действующего договора."""
    low = (sheet_name or "").strip().lower().replace("ё", "е")
    if not low or "договор" not in low:
        return False
    for raw in contract_name_patterns():
        pattern = raw.lower().replace("ё", "е")
        try:
            if re.search(pattern, low):
                return True
        except re.error:  # noqa: PERF203 — конфиг правится вручную
            logger.warning("Некорректный regex contract_sheet_name_patterns: %r", raw)
    return False


def result_column_spec() -> dict[str, Any]:
    """Спека колонок договора в результате из column_mapping.yaml."""
    cfg = _cfg().get("contract_result_columns") or {}
    statuses = cfg.get("statuses") or {}
    return {
        "suffix": str(cfg.get("suffix") or " (договор)"),
        "status": str(cfg.get("status") or "ЛПУ в текущем договоре"),
        "matched_code": str(cfg.get("matched_code") or "Код ЛПУ из договора"),
        "matched_name": str(cfg.get("matched_name") or "Найденное ЛПУ в договоре"),
        "matched_address": str(
            cfg.get("matched_address") or "Найденный адрес в договоре"
        ),
        "found": str(statuses.get("found") or "Найдено"),
        "not_found": str(statuses.get("not_found") or "Нет в договоре"),
        "no_source": str(statuses.get("no_source") or "Договор не подгружен"),
        "no_data": str(statuses.get("no_data") or "Нет данных в строке"),
    }


def contract_column_names(carried: Iterable[str]) -> list[str]:
    """Колонки договора в итоговом Excel: служебные + перенесённые из листа."""
    spec = result_column_spec()
    suffix = spec["suffix"]
    return [
        spec["status"],
        spec["matched_code"],
        spec["matched_name"],
        spec["matched_address"],
        *[f"{c}{suffix}" for c in carried],
    ]


# --- разбор листа договора ---


def _aliases(field_name: str) -> list[str]:
    """Алиасы колонок листа договора — из единого словаря смысловых якорей."""
    raw = (_cfg().get("semantic_anchors") or {}).get(field_name) or []
    if not isinstance(raw, list):
        return []
    return [str(a) for a in raw]


@dataclass
class ContractLpuFrame:
    """Разобранный лист договора: служебные поля + все прочие колонки."""

    df: pd.DataFrame
    code_col: str | None = None
    name_col: str | None = None
    address_col: str | None = None
    carried_columns: list[str] = field(default_factory=list)
    source_sheets: list[str] = field(default_factory=list)


def contract_columns_from_header(
    header_cells: Iterable[object],
) -> tuple[list[str], dict[str, str | None]]:
    """Заголовки листа договора + логические поля (код/имя/адрес/№)."""
    columns: list[str] = []
    for idx, cell in enumerate(header_cells):
        text = normalize_header_cell(cell) or f"col_{idx}"
        base = text
        n = 2
        while text in columns:
            text = f"{base}_{n}"
            n += 1
        columns.append(text)
    mapping = {
        field_name: _find_source_column(columns, _aliases(field_name))
        for field_name in ("code", "name", "name_full", "name_short", "address")
    }
    return columns, mapping


def _find_source_column(columns: list[str], aliases: list[str]) -> str | None:
    """Точное совпадение нормализованных заголовков, затем осторожный fallback."""
    norm_aliases = [normalize_header_cell(a) for a in aliases]
    norm_aliases = [a for a in norm_aliases if a]
    for col in columns:
        if normalize_header_cell(col) in norm_aliases:
            return col
    partial: list[str] = []
    for col in columns:
        key = normalize_header_cell(col)
        if len(key) < 4:
            continue
        for alias_key in norm_aliases:
            if len(alias_key) < 4:
                continue
            if key.startswith(alias_key) or alias_key.startswith(key):
                partial.append(col)
                break
    if len(partial) == 1:
        return partial[0]
    if len(partial) > 1:
        logger.warning(
            "Договор: неоднозначные колонки для %s: %s — беру первую",
            aliases,
            partial,
        )
        return partial[0]
    return None


def materialize_contract_sheet(
    raw: pd.DataFrame,
    *,
    sheet_name: str = "",
    header_row: int | None = None,
) -> ContractLpuFrame:
    """Применяет шапку договора и раскладывает логические поля."""
    det = detect_header_and_map(raw, section="lpu_list", forced_header_row=header_row)
    row = det.header_row
    header_cells = raw.iloc[row].tolist() if len(raw) > row else []
    columns, mapping = contract_columns_from_header(header_cells)

    df = apply_header(raw, row, columns=columns)
    code_col = mapping.get("code")
    name_col = mapping.get("name") or mapping.get("name_short") or mapping.get("name_full")
    address_col = mapping.get("address")

    out = df.copy()
    out["_contract_code"] = [_cell(r, code_col) for _, r in df.iterrows()]
    out["_contract_name"] = [_cell(r, name_col) for _, r in df.iterrows()]
    out["_contract_address"] = [_cell(r, address_col) for _, r in df.iterrows()]
    out["_contract_sheet"] = sheet_name

    skip = {code_col, name_col, address_col, "_source_row"}
    carried = [c for c in columns if c not in skip]

    logger.info(
        "Договор лист «%s»: шапка=%s, код=%r, имя=%r, адрес=%r, прочих колонок=%s",
        sheet_name,
        row,
        code_col,
        name_col,
        address_col,
        len(carried),
    )
    return ContractLpuFrame(
        df=out,
        code_col=code_col,
        name_col=name_col,
        address_col=address_col,
        carried_columns=carried,
        source_sheets=[sheet_name] if sheet_name else [],
    )


def combine_contract_frames(
    frames: Iterable[ContractLpuFrame],
) -> ContractLpuFrame | None:
    """Склеивает разобранные листы договора; колонки — из первого листа.

    Лишние колонки других листов отбрасываются (с предупреждением в логе),
    недостающие заполняются пустыми значениями.
    """
    usable = [f for f in frames if f is not None and len(f.df)]
    if not usable:
        return None
    first = usable[0]
    carried = list(dict.fromkeys(c for f in usable for c in f.carried_columns))
    dropped: dict[str, list[str]] = {}
    parts: list[pd.DataFrame] = []
    base_cols = [
        "_source_row",
        "_contract_code",
        "_contract_name",
        "_contract_address",
        "_contract_sheet",
        *[c for c in carried if c in first.df.columns],
    ]
    for frame in usable:
        extra = [c for c in frame.carried_columns if c not in base_cols]
        if extra:
            dropped[str(frame.source_sheets[0] if frame.source_sheets else "?")] = extra
        part = frame.df.copy()
        for missing in base_cols:
            if missing not in part.columns:
                part[missing] = ""
        parts.append(part.loc[:, base_cols])
    if dropped:
        logger.warning(
            "Договор: в других листах есть неперенесённые колонки %s "
            "(результат строится по колонкам первого листа)",
            dropped,
        )
    merged = pd.concat(parts, ignore_index=True) if len(parts) > 1 else parts[0]
    return ContractLpuFrame(
        df=merged.reset_index(drop=True),
        code_col=first.code_col,
        name_col=first.name_col,
        address_col=first.address_col,
        carried_columns=[c for c in carried if c in base_cols],
        source_sheets=[s for f in usable for s in f.source_sheets],
    )


def _cell(row: pd.Series, col: str | None) -> str:
    if not col or col not in row.index:
        return ""
    val = row[col]
    if val is None or (isinstance(val, float) and pd.isna(val)):
        return ""
    s = str(val).strip()
    if s.lower() in {"nan", "none", "nat"}:
        return ""
    return s


def _dedupe_carried(
    prepared: pd.DataFrame, carried: Iterable[str]
) -> list[str]:
    """Убирает повторы и колонки, чьи заголовки совпали с уже занятыми."""
    seen: set[str] = set()
    out: list[str] = []
    for col in carried:
        key = normalize_header_cell(col)
        if not key or key in seen or key.startswith("_"):
            continue
        seen.add(key)
        out.append(col)
    return out


# --- сравнение ---


@dataclass
class ContractCheck:
    status: str
    code: str = ""
    name: str = ""
    address: str = ""
    enrich: dict[str, str] = field(default_factory=dict)
    matched: bool = False


class ContractIndex:
    """Поиск записи договора по коду (семье кода) и по имени."""

    def __init__(
        self,
        prepared: pd.DataFrame,
        carried: Iterable[str],
        *,
        normalizer: Any = None,
    ) -> None:
        self.df = prepared.reset_index(drop=True)
        self.carried = [c for c in carried if c in self.df.columns]
        self._normalizer = normalizer
        self.source_sheets = [
            str(s)
            for s in (
                prepared["_contract_sheet"].dropna().unique().tolist()
                if "_contract_sheet" in prepared.columns
                else []
            )
        ]
        self.by_code: dict[str, list[int]] = {}
        self.by_family: dict[str, list[int]] = {}
        self.name_tokens: dict[str, set[int]] = {}
        self.by_name: dict[str, list[int]] = {}
        self.by_street_house: dict[str, list[int]] = {}

        for idx in range(len(self.df)):
            row = self.df.iloc[idx]
            code = str(row.get("_contract_code") or "").strip().upper().replace("–", "-")
            if code:
                self.by_code.setdefault(code, []).append(idx)
                family = _code_family(code)
                if family:
                    self.by_family.setdefault(family, []).append(idx)
            name = str(row.get("_name_norm") or "")
            if name:
                self.by_name.setdefault(name, []).append(idx)
                for tok in name.split():
                    if len(tok) >= 4:
                        self.name_tokens.setdefault(tok, set()).add(idx)
            key = self._place_key(row)
            if key:
                self.by_street_house.setdefault(key, []).append(idx)

        self.place_tokens: dict[str, set[int]] = {}
        for key, idxs in self.by_street_house.items():
            for tok in key.split():
                if len(tok) >= 4:
                    self.place_tokens.setdefault(tok, set()).update(idxs)

        logger.info(
            "Индекс договора: %s записей, %s кодов, %s семей, %s имён, %s адресов",
            len(self.df),
            len(self.by_code),
            len(self.by_family),
            len(self.by_name),
            len(self.by_street_house),
        )

    @staticmethod
    def _place_key(row: pd.Series) -> str:
        street = str(row.get("_street_norm") or "").strip()
        house = str(row.get("_house_norm") or "").strip().lower()
        if street and house:
            return f"{street}|{house}"
        return ""

    def candidates(
        self,
        name_norm: str,
        place_key: str,
        *,
        limit: int = 200,
    ) -> list[int]:
        out: list[int] = []
        seen: set[int] = set()

        def _add(idxs: Iterable[int]) -> None:
            for i in idxs:
                if i not in seen:
                    seen.add(i)
                    out.append(i)

        if place_key:
            _add(self.by_street_house.get(place_key, ()))
            for tok in place_key.split("|"):
                if len(tok) >= 4:
                    _add(self.place_tokens.get(tok, ()))
        for tok in (name_norm or "").split():
            if len(tok) >= 4:
                _add(self.name_tokens.get(tok, ()))
        return out[:limit]

    def find(
        self,
        *,
        code: str = "",
        name: str = "",
        address: str = "",
        task_name: str = "",
        task_address: str = "",
        source_available: bool = True,
    ) -> ContractCheck:
        spec = result_column_spec()
        if not source_available or len(self.df) == 0:
            return ContractCheck(status=spec["no_source"])
        # ищем по найденному ЛПУ из СПИСКА; без него — по строке ТЗ
        query_name = name or task_name
        query_address = address or task_address
        if not (code or query_name or query_address):
            return ContractCheck(status=spec["no_data"])

        idxs = self._lookup(code=code, name=query_name, address=query_address)
        if not idxs:
            return ContractCheck(status=spec["not_found"])
        return self._build_check(idxs, spec)

    def _lookup(self, *, code: str, name: str, address: str) -> list[int]:
        """Все строки договора, относящиеся к запросу (варианты одного ЛПУ)."""
        code_u = (code or "").strip().upper().replace("–", "-")
        if code_u:
            if code_u in self.by_code:
                return self.by_code[code_u]
            family = _code_family(code_u)
            if family and family in self.by_family:
                return self.by_family[family]

        name_norm = normalize_name(name)
        if not name_norm:
            return []
        if name_norm in self.by_name:
            return self.by_name[name_norm]

        place_key = self._place_key_for(address)
        cands = self.candidates(name_norm, place_key)
        if not cands:
            return []
        scored = [
            (
                fuzz.token_set_ratio(
                    name_norm, str(self.df.iloc[i].get("_name_norm") or "")
                ),
                i,
            )
            for i in cands
        ]
        hits = [i for sc, i in scored if sc >= _NAME_MATCH_MIN]
        if not hits:
            return []
        # сужаем до строк лучшего адресного совпадения, если оно есть
        return self._narrow_by_address(hits, address)

    def _narrow_by_address(self, idxs: list[int], address: str) -> list[int]:
        addr_norm = basic_clean(address)
        if not addr_norm:
            return idxs
        scored = [
            (
                fuzz.token_set_ratio(
                    addr_norm, basic_clean(str(self.df.iloc[i].get("_contract_address") or ""))
                ),
                i,
            )
            for i in idxs
        ]
        best = max(sc for sc, _ in scored)
        if best >= _ADDRESS_MATCH_MIN:
            return [i for sc, i in scored if sc >= _ADDRESS_MATCH_MIN]
        return idxs

    def _place_key_for(self, address: str) -> str:
        if not address:
            return ""
        normalizer = self._normalizer
        try:
            if normalizer is None:
                from src.ahunter_client import get_address_normalizer

                normalizer = get_address_normalizer()
            parts = normalizer.normalize_address(address)
        except Exception:  # noqa: BLE001
            return ""
        street = normalize_name(parts.street or "", remove_stop_words=False)
        house = (parts.house or "").strip().lower()
        if street and house:
            return f"{street}|{house}"
        return ""

    def _build_check(self, idxs: list[int], spec: dict[str, str]) -> ContractCheck:
        """Собирает один ответ по всем вариантам ЛПУ в договоре."""
        rows = [self.df.iloc[i] for i in idxs]
        code = _join_values("; ".join(str(r.get("_contract_code") or "") for r in rows))
        name = _join_values("; ".join(str(r.get("_contract_name") or "") for r in rows))
        address = _join_values(
            "; ".join(str(r.get("_contract_address") or "") for r in rows)
        )
        enrich = {
            c: _join_values("; ".join(str(r.get(c) or "") for r in rows))
            for c in self.carried
        }
        return ContractCheck(
            status=spec["found"],
            code=code,
            name=name,
            address=address,
            enrich=enrich,
            matched=True,
        )


def _join_values(value: str, *, limit: int = 4) -> str:
    """Склеивает значения договора через '; ' (без повторов, пустых и nan)."""
    parts = [p.strip() for p in re.split(r"[\n\r;]+", str(value or "")) if p.strip()]
    parts = [p for p in parts if p.lower() not in {"nan", "none", "nat", "-"}]
    uniq = list(dict.fromkeys(parts))
    return "; ".join(uniq[:limit])


def build_contract_index(
    contract_df: pd.DataFrame | None,
    *,
    normalizer: Any = None,
    file_hash: str = "",
    force_rebuild: bool = False,
) -> ContractIndex | None:
    """Готовит (с кэшем нормализации) индекс договора."""
    if contract_df is None or len(contract_df) == 0:
        return None
    carried = _dedupe_carried(
        contract_df, [c for c in contract_df.columns if not str(c).startswith("_")]
    )
    prepared, _key, _hit = get_or_build_lpu_cache(
        contract_df,
        file_hash=file_hash or "contract",
        force_rebuild=force_rebuild,
        normalizer=normalizer,
        cache_prefix="contract",
        skip_dedup=True,
        fallback_columns={
            "_lpu_name": "_contract_name",
            "_lpu_address": "_contract_address",
            "_lpu_code": "_contract_code",
        },
    )
    return ContractIndex(prepared, carried, normalizer=normalizer)


@dataclass
class ContractStats:
    """Сводка по второму барьеру."""

    source_found: bool = False
    source_names: list[str] = field(default_factory=list)
    rows: int = 0
    checked: int = 0
    found: int = 0
    not_found: int = 0
    no_data: int = 0

    def merge(self, other: "ContractStats") -> None:
        self.source_found = self.source_found or other.source_found
        for n in other.source_names:
            if n not in self.source_names:
                self.source_names.append(n)
        self.rows += other.rows
        self.checked += other.checked
        self.found += other.found
        self.not_found += other.not_found
        self.no_data += other.no_data

    def as_dict(self) -> dict[str, Any]:
        return {
            "source_found": self.source_found,
            "sources": ", ".join(self.source_names),
            "rows": self.rows,
            "checked": self.checked,
            "found": self.found,
            "not_found": self.not_found,
            "no_data": self.no_data,
        }

    def summary_line(self) -> str:
        if not self.source_found:
            return "Договор: не подгружен — второй барьер не пройден"
        return (
            f"Договор («{', '.join(self.source_names)}», {self.rows} строк): "
            f"найдено {self.found}, нет в договоре {self.not_found}, "
            f"нет данных {self.no_data}"
        )


def check_rows(
    contract_index: ContractIndex | None,
    rows: Iterable[dict[str, str]],
    *,
    should_stop: Any = None,
) -> tuple[list[ContractCheck], ContractStats]:
    """
    Проверка строк ЗАДАНИЯ по договору.

    rows: итератор словарей с ключами code/name/address (найденный ЛПУ из
    СПИСКА); если code пуст — по имени/адресу строки ТЗ.
    """
    spec = result_column_spec()
    stats = ContractStats(
        source_found=contract_index is not None,
        source_names=list(getattr(contract_index, "source_sheets", []) or []),
        rows=0 if contract_index is None else len(contract_index.df),
    )
    if contract_index is not None and not stats.source_names:
        stats.source_names = ["договор"]

    out: list[ContractCheck] = []
    for row in rows:
        if should_stop is not None and should_stop():
            out.append(ContractCheck(status=spec["no_data"]))
            continue
        check = contract_index.find(
            code=row.get("code") or "",
            name=row.get("name") or "",
            address=row.get("address") or "",
            task_name=row.get("task_name") or "",
            task_address=row.get("task_address") or "",
        ) if contract_index is not None else ContractCheck(status=spec["no_source"])
        out.append(check)
        if check.status == spec["found"]:
            stats.checked += 1
            stats.found += 1
        elif check.status == spec["not_found"]:
            stats.checked += 1
            stats.not_found += 1
        elif check.status == spec["no_data"]:
            stats.no_data += 1
    return out, stats
