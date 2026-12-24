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
from itertools import zip_longest
from typing import Any, Iterable

import pandas as pd
from rapidfuzz import fuzz

from src.config_utils import load_column_mapping
from src.header_detect import apply_header, detect_header_and_map
from src.lpu_cache import get_or_build_lpu_cache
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
_ADDRESS_STRICT_MIN = 90.0

_LEGAL_FORM_PATTERNS = (
    r"общество\s+с\s+ограниченной\s+ответственностью",
    r"акционерное\s+общество",
    r"закрытое\s+акционерное\s+общество",
    r"публичное\s+акционерное\s+общество",
    r"открытое\s+акционерное\s+общество",
    r"федеральное\s+государственное\s+бюджетное\s+учреждение",
    r"государственное\s+бюджетное\s+учреждение",
    r"государственное\s+автономное\s+учреждение",
    r"автономная\s+некоммерческая\s+организация",
    r"некоммерческая\s+организация",
)
_TRAILING_PAREN_RE = re.compile(r"\s*\(([^()]*)\)\s*$")
_VARIANT_PERSON_TAIL_RE = re.compile(r"\s+для\s+.*$", re.IGNORECASE)


def normalize_org_name(name: str) -> str:
    """Название организации без развёрнутых юрформ (для договорного барьера)."""
    text = str(name or "").lower().replace("ё", "е")
    for pattern in _LEGAL_FORM_PATTERNS:
        text = re.sub(pattern, " ", text)
    return normalize_name(text)


def _strip_note_parens(raw: str) -> str:
    """Снимает хвостовые скобки с текстом-примечанием, но не числовые (0-1)."""
    text = str(raw or "")
    while True:
        match = _TRAILING_PAREN_RE.search(text)
        if not match or not re.search(r"[A-Za-zА-Яа-яЁё]", match.group(1)):
            break
        text = text[: match.start()]
    return text


def variant_key(raw: str) -> str:
    """Ключ варианта программы: без персонального хвоста и буквенных скобок."""
    text = _strip_note_parens(raw)
    text = " ".join(basic_clean(text).split())
    return _VARIANT_PERSON_TAIL_RE.sub("", text).strip()


def _split_variant_parts(raw: str) -> list[str]:
    """Режет ячейку с несколькими программами по запятым/точкам с запятой."""
    text = str(raw or "")
    parts: list[str] = []
    buf: list[str] = []
    depth = 0
    for ch in text:
        if ch == "(":
            depth += 1
            buf.append(ch)
        elif ch == ")":
            depth = max(0, depth - 1)
            buf.append(ch)
        elif ch in ",;\n\r" and depth == 0:
            parts.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
    parts.append("".join(buf))
    return parts


def variant_keys(raw: str) -> list[str]:
    """Ключи вариантов из ячейки ЗАДАНИЯ; может содержать несколько программ."""
    out: list[str] = []
    for part in _split_variant_parts(raw):
        key = variant_key(part)
        if key and key not in out:
            out.append(key)
    return out


def _norm_code(code: object) -> str:
    return str(code or "").strip().upper().replace("–", "-")


def _split_candidates(value: object) -> list[str]:
    """Альтернативы первого барьера (MULTI/REVIEW) лежат в ячейке построчно."""
    return [part.strip() for part in re.split(r"[\n\r]+", str(value or "")) if part.strip()]


def _code_prefix(code: str) -> str:
    return re.sub(r"-\d+$", "", _norm_code(code))


def _house_of(place: str) -> str:
    """Дом из ключа точки «улица|дом» (пусто, если адрес не свернулся в точку)."""
    return place.partition("|")[2].strip() if place else ""


def _same_house(house_a: str, house_b: str) -> bool:
    """Тот же дом, в т.ч. с другой буквой/дробью при тех же цифрах."""
    if house_a == house_b:
        return True
    num_a = re.match(r"\d+", house_a)
    num_b = re.match(r"\d+", house_b)
    return bool(num_a and num_b and num_a.group() == num_b.group())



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
        for field_name in ("code", "name", "name_full", "name_short", "address", "variant")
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
    variant_col = mapping.get("variant")

    out = df.copy()
    out["_contract_code"] = [_cell(r, code_col) for _, r in df.iterrows()]
    out["_contract_name"] = [_cell(r, name_col) for _, r in df.iterrows()]
    out["_contract_address"] = [_cell(r, address_col) for _, r in df.iterrows()]
    out["_contract_variant"] = [_cell(r, variant_col) for _, r in df.iterrows()]
    out["_contract_sheet"] = sheet_name

    skip = {code_col, name_col, address_col, "_source_row"}
    carried = [c for c in columns if c not in skip]

    logger.info(
        "Договор лист «%s»: шапка=%s, код=%r, имя=%r, адрес=%r, вариант=%r, "
        "прочих колонок=%s",
        sheet_name,
        row,
        code_col,
        name_col,
        address_col,
        variant_col,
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
        "_contract_variant",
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
    """Поиск записи договора по коду, варианту и имени/адресу."""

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
        self._records = self.df.to_dict("records")
        self.source_sheets = [
            str(s)
            for s in (
                prepared["_contract_sheet"].dropna().unique().tolist()
                if "_contract_sheet" in prepared.columns
                else []
            )
        ]
        self.by_code: dict[str, list[int]] = {}
        self.code_variants: dict[str, set[str]] = {}
        self._codes: list[str] = []
        self._variants: list[str] = []
        self._org_norms: list[str] = []
        self._addr_norms: list[str] = []
        self._places: list[str] = []
        self.by_name: dict[str, list[int]] = {}
        self.name_tokens: dict[str, set[int]] = {}
        self.by_street_house: dict[str, list[int]] = {}
        self.place_tokens: dict[str, set[int]] = {}
        self.by_variant: dict[str, list[int]] = {}
        self.by_variant_place: dict[tuple[str, str], list[int]] = {}
        self.by_variant_name: dict[tuple[str, str], list[int]] = {}
        self.by_variant_name_tokens: dict[tuple[str, str], set[int]] = {}
        self.by_variant_place_tokens: dict[tuple[str, str], set[int]] = {}

        for idx, rec in enumerate(self._records):
            code = _norm_code(
                rec.get("_contract_code") or rec.get("_lpu_code") or ""
            )
            variant = variant_key(
                rec.get("_contract_variant") or ""
            )
            name = normalize_org_name(
                rec.get("_contract_name") or rec.get("_lpu_name") or ""
            )
            addr = basic_clean(
                rec.get("_contract_address") or rec.get("_lpu_address") or ""
            )
            place = self._place_key(rec)
            self._codes.append(code)
            self._variants.append(variant)
            self._org_norms.append(name)
            self._addr_norms.append(addr)
            self._places.append(place)

            if code:
                self.by_code.setdefault(code, []).append(idx)
                self.code_variants.setdefault(code, set())
                if variant:
                    self.code_variants[code].add(variant)
            if name:
                self.by_name.setdefault(name, []).append(idx)
                for tok in name.split():
                    if len(tok) >= 4:
                        self.name_tokens.setdefault(tok, set()).add(idx)
            if place:
                self.by_street_house.setdefault(place, []).append(idx)
                for tok in place.split("|"):
                    if len(tok) >= 4:
                        self.place_tokens.setdefault(tok, set()).add(idx)
            if variant:
                self.by_variant.setdefault(variant, []).append(idx)
                if name:
                    self.by_variant_name.setdefault((variant, name), []).append(idx)
                    for tok in name.split():
                        if len(tok) >= 4:
                            self.by_variant_name_tokens.setdefault(
                                (variant, tok), set()
                            ).add(idx)
                if place:
                    self.by_variant_place.setdefault((variant, place), []).append(idx)
                    for tok in place.split("|"):
                        if len(tok) >= 4:
                            self.by_variant_place_tokens.setdefault(
                                (variant, tok), set()
                            ).add(idx)

        self._code_prefixes = {_code_prefix(c) for c in self.by_code if c}
        self._variant_token_map = {
            v: [t for t in v.split() if t] for v in self.by_variant
        }
        self._common_variant_prefix = self._compute_common_variant_prefix()

        logger.info(
            "Индекс договора: %s записей, %s кодов, %s вариантов, %s имён, %s адресов",
            len(self.df),
            len(self.by_code),
            len(self.by_variant),
            len(self.by_name),
            len(self.by_street_house),
        )

    @staticmethod
    def _place_key(row: Any) -> str:
        street = str(row.get("_street_norm") or "").strip()
        house = str(row.get("_house_norm") or "").strip().lower()
        if street and house:
            return f"{street}|{house}"
        return ""

    def _compute_common_variant_prefix(self) -> tuple[str, ...]:
        if len(self._variant_token_map) < 2:
            return ()
        seqs = list(self._variant_token_map.values())
        prefix: list[str] = []
        for idx in range(min(len(s) for s in seqs)):
            tok = seqs[0][idx]
            if all(len(s) > idx and s[idx] == tok for s in seqs):
                prefix.append(tok)
            else:
                break
        while prefix and any(len(s) <= len(prefix) for s in seqs):
            prefix.pop()
        return tuple(prefix)

    def _distinctive_tokens(self, tokens: list[str]) -> list[str]:
        prefix = self._common_variant_prefix
        if prefix and tuple(tokens[: len(prefix)]) == prefix:
            return tokens[len(prefix) :]
        return tokens

    @staticmethod
    def _alpha_tokens(tokens: list[str]) -> list[str]:
        return [t for t in tokens if not t.isdigit()]

    @staticmethod
    def _alpha_matches(q_alpha: list[str], v_alpha: list[str]) -> bool:
        if not q_alpha:
            return True
        if not v_alpha:
            return False
        remaining = list(v_alpha)
        for qt in q_alpha:
            found = False
            for idx, vt in enumerate(remaining):
                if vt == qt or vt.startswith(qt) or (
                    len(vt) >= 3 and qt.startswith(vt)
                ):
                    remaining.pop(idx)
                    found = True
                    break
            if not found:
                return False
        return True

    def _resolve_variant_keys(self, q_key: str) -> list[str]:
        """Сопоставляет ключ программы ЗАДАНИЯ с вариантами договора.

        Точное совпадение — приоритет; иначе допускаем сокращения
        («Р» ↔ «Руководство», «1(1)» ↔ «Программа ДМС 1(1)») по токенам
        без общих префиксов вроде «программа дмс».
        """
        if not q_key:
            return []
        if q_key in self.by_variant:
            return [q_key]
        q_tokens = [t for t in q_key.split() if t]
        if not q_tokens:
            return []
        q_dist = self._distinctive_tokens(q_tokens)
        q_digits = [t for t in q_dist if t.isdigit()]
        q_alpha = self._alpha_tokens(q_dist)
        matched: list[str] = []
        for vkey in self.by_variant:
            v_dist = self._distinctive_tokens(self._variant_token_map[vkey])
            v_digits = [t for t in v_dist if t.isdigit()]
            v_alpha = self._alpha_tokens(v_dist)
            if q_digits:
                if q_digits != v_digits:
                    continue
                if q_alpha and not self._alpha_matches(q_alpha, v_alpha):
                    continue
                matched.append(vkey)
            elif q_alpha and self._alpha_matches(q_alpha, v_alpha):
                matched.append(vkey)
        return matched

    def _name_candidates(self, name_norm: str, place_key: str) -> list[int]:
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
        return out

    def _variant_candidates(
        self,
        q_variants: str | Iterable[str],
        q_name: str,
        q_place: str,
    ) -> list[int]:
        variants = (
            [q_variants] if isinstance(q_variants, str) else list(q_variants)
        )
        out: list[int] = []
        seen: set[int] = set()

        def _add(idxs: Iterable[int]) -> None:
            nonlocal out
            for i in idxs:
                if i not in seen:
                    seen.add(i)
                    out.append(i)
                    if len(out) >= 2000:
                        return

        for q_variant in variants:
            if len(out) >= 2000:
                break
            if q_name:
                _add(self.by_variant_name.get((q_variant, q_name), ()))
            if q_place:
                _add(self.by_variant_place.get((q_variant, q_place), ()))
            for tok in q_name.split():
                if len(tok) >= 4:
                    _add(self.by_variant_name_tokens.get((q_variant, tok), ()))
            if q_place:
                for tok in q_place.split("|"):
                    if len(tok) >= 4:
                        _add(self.by_variant_place_tokens.get((q_variant, tok), ()))
            if not out:
                _add(list(self.by_variant.get(q_variant, ()))[:2000])
        return out[:2000]

    def find(
        self,
        *,
        code: str = "",
        name: str = "",
        address: str = "",
        task_name: str = "",
        task_address: str = "",
        variant: str = "",
        source_available: bool = True,
    ) -> ContractCheck:
        spec = result_column_spec()
        if not source_available or len(self.df) == 0:
            return ContractCheck(status=spec["no_source"])
        # ищем по найденному ЛПУ из СПИСКА; без него — по строке ТЗ
        queries = self._candidate_queries(
            code=code,
            name=name,
            address=address,
            task_name=task_name,
            task_address=task_address,
        )
        if not any(q[0] or q[1] or q[2] for q in queries):
            return ContractCheck(status=spec["no_data"])
        # Первый барьер дал один ЛПУ — доверяем его коду. Вариантов несколько:
        # непонятно, какой из них «тот самый», поэтому требуем совпадения с самой
        # строкой ТЗ (имя+адрес), иначе чужая точка той же сети даёт ложное «да».
        ambiguous = len(queries) > 1
        for q_code, q_name, q_address in queries:
            idxs = self._lookup(
                code=q_code,
                name=q_name,
                address=q_address,
                variant=variant,
            )
            if not idxs:
                continue
            if not ambiguous or self._agrees_with_task(idxs, task_name, task_address):
                return self._build_check(idxs, spec)
        return ContractCheck(status=spec["not_found"])

    def _agrees_with_task(
        self, idxs: list[int], task_name: str, task_address: str
    ) -> bool:
        """Найденная строка договора — это та же точка, что в задании.

        Код ЛПУ описывает сеть, а не адрес, поэтому в договоре может лежать
        другая точка той же сети (у «БестСмайл» в договоре Торжковская, 5, а в
        задании — Киевская, 6). Решает номер дома: улицу источники пишут по-
        разному («ул. Леонова» и «ул. Имени П.А. Леонова»), дом — одинаково.
        Дом извлекается только из адреса с улицей; в строках вида «Пенза г,
        Сеть» адреса нет, и против строки договора он уже ничего не говорит —
        тогда верим коду и названию.
        """
        q_name = normalize_org_name(task_name)
        q_addr = basic_clean(task_address)
        if not (q_name or q_addr):
            return True
        q_house = _house_of(self._place_key_for(task_address))
        for i in idxs:
            c_house = _house_of(self._places[i])
            if q_house and c_house:
                if _same_house(q_house, c_house):
                    return True
                continue
            c_addr = self._addr_norms[i]
            if q_addr and c_addr and fuzz.token_set_ratio(q_addr, c_addr) >= _ADDRESS_STRICT_MIN:
                return True
            if q_name and self._org_norms[i] and (
                fuzz.token_set_ratio(q_name, self._org_norms[i]) >= _NAME_MATCH_MIN
            ):
                return True
        return False

    @staticmethod
    def _candidate_queries(
        *,
        code: str,
        name: str,
        address: str,
        task_name: str,
        task_address: str,
    ) -> list[tuple[str, str, str]]:
        """Запросы к договору: одна строка — как раньше, несколько вариантов — по одному коду.

        MULTI/REVIEW кладут альтернативы в одну ячейку через перевод строки; склеенным
        запросом в договоре ничего не найти, поэтому каждый вариант проверяем отдельно,
        а уже потом строку ТЗ (имя+адрес) — код первого барьера может и не совпасть.
        """
        codes = _split_candidates(code)
        names = _split_candidates(name)
        addrs = _split_candidates(address)
        if len(codes) <= 1 and len(names) <= 1 and len(addrs) <= 1:
            return [
                (
                    codes[0] if codes else "",
                    (names[0] if names else "") or task_name,
                    (addrs[0] if addrs else "") or task_address,
                )
            ]
        queries = [
            (c, n, a)
            for c, n, a in zip_longest(codes, names, addrs, fillvalue="")
            if c
        ]
        if task_name or task_address:
            queries.append(("", task_name, task_address))
        return queries

    def _lookup(
        self, *, code: str, name: str, address: str, variant: str = ""
    ) -> list[int]:
        """Строки договора по запросу (код + вариант программы)."""
        code_u = _norm_code(code)
        q_variant_keys = variant_keys(variant) if variant else []
        resolved: set[str] = set()
        for q_key in q_variant_keys:
            resolved.update(self._resolve_variant_keys(q_key))
        if q_variant_keys and not resolved:
            # пробельный список вариантов: «1(1) 2(1) 3(1)»
            ws_tokens = [t for t in variant.split() if t]
            if len(ws_tokens) > 1:
                for token in ws_tokens:
                    for q_key in variant_keys(token):
                        resolved.update(self._resolve_variant_keys(q_key))
        variant_requested = bool(q_variant_keys)

        if code_u and code_u in self.by_code:
            variants = self.code_variants.get(code_u) or set()
            if variant_requested and variants:
                if not resolved:
                    return []
                matched = [
                    i
                    for i in self.by_code[code_u]
                    if self._variants[i] in resolved
                ]
                if not matched:
                    return []
                return matched
            return self.by_code[code_u]

        q_name = normalize_org_name(name)
        if not q_name:
            return []
        q_place = self._place_key_for(address)
        addr_norm = basic_clean(address)

        if not variant_requested:
            if q_name in self.by_name:
                return self.by_name[q_name]
            return self._legacy_name_lookup(q_name, addr_norm, q_place)

        if not resolved:
            return []

        cands = self._variant_candidates(sorted(resolved), q_name, q_place)
        if not cands:
            return []
        q_prefix = _code_prefix(code_u)
        fam_present = bool(q_prefix) and q_prefix in self._code_prefixes
        accepted_codes: list[str] = []
        for i in cands:
            cand_code = self._codes[i]
            if q_prefix and _code_prefix(cand_code) == q_prefix:
                continue
            cand_name = self._org_norms[i]
            cand_addr = self._addr_norms[i]
            name_sim = (
                fuzz.token_set_ratio(q_name, cand_name)
                if cand_name
                else 0.0
            )
            addr_sim = (
                fuzz.token_set_ratio(addr_norm, cand_addr)
                if addr_norm and cand_addr
                else 0.0
            )
            place_exact = bool(q_place) and self._places[i] == q_place
            ok = (
                (name_sim >= _NAME_MATCH_MIN and addr_sim >= _ADDRESS_MATCH_MIN)
                or (
                    place_exact
                    and addr_sim >= _ADDRESS_STRICT_MIN
                    and name_sim >= 60.0
                )
                or (
                    not fam_present
                    and place_exact
                    and addr_sim >= _ADDRESS_STRICT_MIN
                )
            )
            if ok and cand_code:
                accepted_codes.append(cand_code)
        if not accepted_codes:
            return []
        out: list[int] = []
        for cand_code in dict.fromkeys(accepted_codes):
            rows = [
                i
                for i in self.by_code.get(cand_code, [])
                if self._variants[i] in resolved
            ]
            out.extend(rows or self.by_code.get(cand_code, []))
        return out

    def _legacy_name_lookup(
        self, q_name: str, addr_norm: str, place_key: str
    ) -> list[int]:
        cands = self._name_candidates(q_name, place_key)
        if not cands:
            return []
        hits = [
            i
            for i in cands
            if self._org_norms[i]
            and fuzz.token_set_ratio(q_name, self._org_norms[i]) >= _NAME_MATCH_MIN
        ]
        if not hits:
            return []
        if not addr_norm:
            return hits
        return [
            i
            for i in hits
            if self._addr_norms[i]
            and fuzz.token_set_ratio(addr_norm, self._addr_norms[i])
            >= _ADDRESS_MATCH_MIN
        ]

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
        rows = [self._records[i] for i in idxs]
        code = _join_values(
            "; ".join(
                str(r.get("_contract_code") or r.get("_lpu_code") or "") for r in rows
            )
        )
        name = _join_values(
            "; ".join(
                str(r.get("_contract_name") or r.get("_lpu_name") or "") for r in rows
            )
        )
        address = _join_values(
            "; ".join(
                str(r.get("_contract_address") or r.get("_lpu_address") or "")
                for r in rows
            )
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
    persist_cache: bool = True,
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
        persist_cache=persist_cache,
    )
    if "_contract_variant" not in prepared.columns:
        if "_contract_variant" in contract_df.columns and len(contract_df) == len(prepared):
            prepared = prepared.copy()
            prepared["_contract_variant"] = (
                contract_df["_contract_variant"]
                .reset_index(drop=True)
                .fillna("")
                .astype(str)
            )
        else:
            prepared = prepared.assign(_contract_variant="")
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
        # rows — размер источника, а не счётчик по листам
        self.rows = max(self.rows, other.rows)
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
            variant=row.get("variant") or row.get("task_variant") or "",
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
