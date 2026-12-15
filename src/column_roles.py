"""Роли колонок по содержимому, без опоры на названия заголовков.

Идея: смотрим на значения под шапкой и решаем, что это — название
организации, адрес, комбинированная строка, город, код, ИНН/ОГРН, ВМП.
Название колонки не участвует в решении.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

import pandas as pd

from src.config_utils import load_column_mapping, load_matching_config
from src.normalize import get_stop_words, normalize_header_cell, split_name_and_address

_SAMPLE_VALUES = 300
_SCAN_ROWS = 3000

_LPU_CODE_RE = re.compile(r"^\d{2}[А-ЯA-Z]{2}\d{3,}(?:[-–].*)?$", re.IGNORECASE)
# код ЛПУ внутри «программа + код» — не название организации
_LPU_CODE_ANY_RE = re.compile(r"\d{2}[А-ЯA-Z]{2}\d{3,}", re.IGNORECASE)
_INN_RE = re.compile(r"^(?:\d{10}|\d{12})$")
_OGRN_RE = re.compile(r"^(?:\d{13}|\d{15})$")
_NUMBER_RE = re.compile(r"^\d+(?:[.,]\d+)?$")
_DATE_RE = re.compile(r"^\d{1,2}[./-]\d{1,2}[./-]\d{2,4}$")
_SENTENCE_RE = re.compile(r"[!?;]")
_YES_NO = {"да", "нет", "yes", "no", "+", "-", "есть", "отсутствует"}

# Улица/дом/индекс/регион — структурные признаки адреса (не названия колонок)
_ADDR_MARK_RE = re.compile(
    r"(?:\bул\.?\b|\bулица\b|\bпр-?кт\.?\b|\bпроспект\b|\bпер\.?\b|"
    r"\bпереулок\b|\bш\.?\b|\bшоссе\b|\bб-?р\.?\b|\bбульвар\b|\bнаб\.?\b|"
    r"\bнабережная\b|\bпроезд\b|\bпл\.?\b|\bплощадь\b|\bмкр\.?\b|"
    r"\bмикрорайон\b|\bстр\.?\b|\bстроение\b|\bкорп\.?\b|\bкорпус\b|"
    r"\bд\.?\s*\d|\bдом\b|\bкв\.?\b|\bофис\b|"
    r"\bгород\b|\bобл\.?\b|\bобласть\b|\bкрай\b|\bресп\.?\b|\bреспублика\b)",
    re.IGNORECASE,
)
_INDEX_RE = re.compile(r"\b\d{6}\b")
_DETAIL_ADDR_RE = re.compile(
    r"(?:\bул\.?\b|\bулица\b|\bпр-?кт\.?\b|\bпроспект\b|\bпер\.?\b|"
    r"\bпереулок\b|\bш\.?\b|\bшоссе\b|\bб-?р\.?\b|\bбульвар\b|\bнаб\.?\b|"
    r"\bнабережная\b|\bпроезд\b|\bпл\.?\b|\bплощадь\b|\bмкр\.?\b|"
    r"\bмикрорайон\b|\bстр\.?\b|\bстроение\b|\bкорп\.?\b|\bкорпус\b|"
    r"\bд\.?\s*\d|\bдом\b|\bкв\.?\b|\bофис\b)",
    re.IGNORECASE,
)

# Услуги/условия обслуживания, а не название организации:
# «Амбулаторно-поликлиническая помощь», «Франшиза 50%», «Сдача анализов»,
# «Стационарное обслуживание», «Консультации врачей-специалистов».
_SERVICE_RE = re.compile(
    r"(?:\bфраншиз\w*|\bобслуживан\w*|\bпомощь\b|\bанализ\w*|"
    r"\bконсультац\w*|\bприкреплен\w*|\bдиспансеризац\w*|\bпрофосмотр\w*)",
    re.IGNORECASE,
)

# Организационные маркеры: кавычки, юрформа, «№».
_ORG_MARK_RE = re.compile(
    r"[\"«»„“”]|\b(?:ооо|ао|зао|пао|оао|ип|гбуз|гауз|мбуз|фгбу|фгбоу|"
    r"фгбну|фгуп|нмиц|ано|нко|чз|чуз|клиника|больница|госпиталь|центр|"
    r"поликлиника|лаборатория|санаторий|диспансер|стоматология|"
    r"роддом|госпиталь|медцентр)\b|№",
    re.IGNORECASE,
)


def _cell_text(value: object) -> str:
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return ""
    text = str(value).strip()
    return "" if text.lower() in {"nan", "none", "nat"} else text


def _column_values(df: pd.DataFrame, column: str) -> list[str]:
    values: list[str] = []
    for value in df[column].head(_SCAN_ROWS):
        text = _cell_text(value)
        if text:
            values.append(text)
            if len(values) >= _SAMPLE_VALUES:
                break
    return values


def _scan_column(df: pd.DataFrame, column: str) -> tuple[list[str], float]:
    """Сэмпл значений (до _SAMPLE_VALUES) и заполненность по окну сканирования.

    Заполненность считается до обрезки сэмпла: иначе на больших листах
    (300 значений на 15 000 строк) любая колонка выглядит почти пустой.
    """
    values: list[str] = []
    nonempty = 0
    scanned = 0
    for value in df[column].head(_SCAN_ROWS):
        scanned += 1
        text = _cell_text(value)
        if text:
            nonempty += 1
            if len(values) < _SAMPLE_VALUES:
                values.append(text)
    return values, (nonempty / scanned if scanned else 0.0)


def _letters_and_digits(text: str) -> tuple[int, int]:
    letters = sum(1 for ch in text if ch.isalpha())
    digits = sum(1 for ch in text if ch.isdigit())
    return letters, digits


def _is_address_value(text: str) -> bool:
    """Адрес по структуре: улица/дом/индекс/город с уточнением.

    Голое название города («Москва») адресом не считается.
    """
    if not text or len(text) < 6:
        return False
    if _ADDR_MARK_RE.search(text) or _INDEX_RE.search(text):
        return True
    # «Пермь г, ...» без точки после г
    return bool(re.search(r"\b[а-яa-z]{3,}\s+г\s*[,.]", text, re.IGNORECASE))


def _is_detailed_address_value(text: str) -> bool:
    """Адрес с улицей/домом/строением, а не только регион/область."""
    return _is_address_value(text) and bool(_DETAIL_ADDR_RE.search(text or ""))


def _is_service_value(text: str) -> bool:
    """Услуга/условие программы, а не название организации.

    «Помощь», «франшиза», «анализы» — признаки услуг; организации с такими
    словами обычно несут кавычки, юрформу, «№» или тип учреждения.
    """
    if not text or len(text) < 4:
        return False
    if not _SERVICE_RE.search(text):
        return False
    return not _ORG_MARK_RE.search(text)


def _is_org_like(text: str) -> bool:
    """Похоже на название организации (не адрес, не число, не короткий флаг)."""
    if not text or len(text) < 3 or len(text) > 200:
        return False
    low = text.lower()
    if low in _YES_NO:
        return False
    # «г. Москва» / «город Казань» — топоним, не организация
    if re.fullmatch(r"(?:г\.?|город)\s+[а-яёa-z][а-яёa-z-]+", low):
        return False
    if _SENTENCE_RE.search(text):
        return False
    if _is_address_value(text):
        return False
    upper = text.upper()
    if (
        _LPU_CODE_RE.match(upper)
        or _INN_RE.match(text)
        or _OGRN_RE.match(text)
        or _NUMBER_RE.match(text)
        or _DATE_RE.match(text)
    ):
        return False
    letters, digits = _letters_and_digits(text)
    if letters < 3 or digits > letters:
        return False
    words = [w for w in re.split(r"\s+", text) if w]
    if len(words) >= 2:
        return True
    return len(text) >= 4 and text[0].isalpha()


def _is_combo(text: str) -> bool:
    """В одной ячейке и организация, и адрес."""
    name, addr = split_name_and_address(text)
    if not (name and addr and _is_address_value(addr)):
        return False
    if not _is_org_like(name):
        return False
    # «Щелково, ул. …» — это адрес, а не комбо: в имени нужен
    # организационный маркер (кавычки, юр.форма, бренд из keep_words)
    quote = bool(re.search(r"[\"«»„“”]", name))
    tokens = set(re.findall(r"[a-zа-яё0-9]+", name.lower().replace("ё", "е")))
    return quote or bool(tokens & get_stop_words())


def _norm_tokens(text: str) -> set[str]:
    from src.normalize import normalize_name

    norm = normalize_name(text, remove_stop_words=False)
    return {t for t in norm.split() if len(t) >= 3}


@dataclass
class ColumnProfile:
    name: str
    total: int
    addr_count: int = 0
    detailed_addr_count: int = 0
    org_count: int = 0
    combo_count: int = 0
    code_count: int = 0
    embedded_code_count: int = 0
    inn_count: int = 0
    ogrn_count: int = 0
    distinct: int = 0
    avg_len: float = 0.0
    digit_ratio: float = 0.0
    multiword_count: int = 0
    service_count: int = 0
    fill_ratio: float = 0.0

    @property
    def addr_ratio(self) -> float:
        return self.addr_count / self.total if self.total else 0.0

    @property
    def detailed_addr_ratio(self) -> float:
        return self.detailed_addr_count / self.total if self.total else 0.0

    @property
    def org_ratio(self) -> float:
        return self.org_count / self.total if self.total else 0.0

    @property
    def combo_ratio(self) -> float:
        return self.combo_count / self.total if self.total else 0.0

    @property
    def code_ratio(self) -> float:
        return self.code_count / self.total if self.total else 0.0

    @property
    def embedded_code_ratio(self) -> float:
        return self.embedded_code_count / self.total if self.total else 0.0

    @property
    def inn_ratio(self) -> float:
        return self.inn_count / self.total if self.total else 0.0

    @property
    def ogrn_ratio(self) -> float:
        return self.ogrn_count / self.total if self.total else 0.0

    @property
    def distinct_ratio(self) -> float:
        return self.distinct / self.total if self.total else 0.0

    @property
    def multiword_ratio(self) -> float:
        return self.multiword_count / self.total if self.total else 0.0

    @property
    def service_ratio(self) -> float:
        return self.service_count / self.total if self.total else 0.0

    @property
    def is_categorical(self) -> bool:
        return self.total > 0 and (
            (self.distinct_ratio <= 0.35 and self.distinct <= 30)
            or (self.avg_len <= 24 and self.distinct <= 10)
        )


def _profile(df: pd.DataFrame, column: str) -> ColumnProfile:
    values, fill = _scan_column(df, column)
    profile = ColumnProfile(name=column, total=len(values), fill_ratio=fill)
    if not values:
        return profile
    profile.distinct = len(set(values))
    profile.avg_len = sum(len(v) for v in values) / len(values)
    total_digits = 0
    total_chars = 0
    for value in values:
        letters, digits = _letters_and_digits(value)
        total_digits += digits
        total_chars += max(len(value), 1)
        if len([w for w in re.split(r"\s+", value) if w]) >= 2:
            profile.multiword_count += 1
        if _is_service_value(value):
            profile.service_count += 1
        if _is_address_value(value):
            profile.addr_count += 1
        if _is_detailed_address_value(value):
            profile.detailed_addr_count += 1
        if _is_combo(value):
            profile.combo_count += 1
        if _is_org_like(value):
            profile.org_count += 1
        upper = value.upper()
        if _LPU_CODE_RE.match(upper):
            profile.code_count += 1
        elif _LPU_CODE_ANY_RE.search(value):
            profile.embedded_code_count += 1
        if _INN_RE.match(value):
            profile.inn_count += 1
        if _OGRN_RE.match(value):
            profile.ogrn_count += 1
    profile.digit_ratio = total_digits / max(total_chars, 1)
    return profile


def _vmp_tokens() -> set[str]:
    cfg = load_matching_config().get("glossary") or {}
    vmp = cfg.get("vmp") or {}
    return {str(k).strip().upper() for k in vmp}


def _is_vmp_value(text: str, tokens: set[str]) -> bool:
    parts = re.split(r"[,;/|]+", text)
    got = [p.strip().upper() for p in parts if p.strip()]
    return bool(got) and all(p in tokens for p in got)


def infer_roles(
    df: pd.DataFrame,
    columns: list[str],
    *,
    min_rows: int = 5,
) -> tuple[dict[str, str], dict[str, float]]:
    """Роли колонок и их уверенность (0..1) по содержимому.

    Возвращает только найденные роли; отсутствующие ключи не заданы.
    """
    profiles = {c: _profile(df, c) for c in columns}
    roles: dict[str, str] = {}
    scores: dict[str, float] = {}
    used: set[str] = set()

    anchor_cfg = load_column_mapping().get("semantic_anchors") or {}

    def anchor_bonus(col: str, key: str) -> float:
        aliases = {
            normalize_header_cell(a)
            for a in (anchor_cfg.get(key) or [])
            if normalize_header_cell(a)
        }
        norm = normalize_header_cell(col)
        if not aliases or not norm:
            return 0.0
        if norm in aliases:
            return 2.0
        if any(norm.startswith(a + " ") or a in norm for a in aliases):
            return 1.0
        return 0.0

    def pick(
        key: str,
        predicate,
        score_fn,
        *,
        threshold: float,
        candidates: list[str] | None = None,
    ) -> None:
        best_col = None
        best_score = 0.0
        best_bonus = -1.0
        for col, prof in profiles.items():
            if col in used or prof.total < min_rows:
                continue
            if candidates is not None and col not in candidates:
                continue
            if not predicate(prof):
                continue
            sc = score_fn(prof)
            bonus = anchor_bonus(col, key)
            if sc > best_score + 1e-9 or (
                abs(sc - best_score) <= 1e-9 and bonus > best_bonus
            ):
                best_col, best_score, best_bonus = col, sc, bonus
        if best_col and best_score >= threshold:
            roles[key] = best_col
            scores[key] = min(best_score, 1.0)
            used.add(best_col)

    # 1) чистый адрес: предпочитаем колонку с улицей/домом, а не регион/область
    def address_score(p: ColumnProfile) -> float:
        detail = p.detailed_addr_ratio
        diversity = min(p.distinct_ratio / 0.5, 1.0)
        length = min(p.avg_len / 60.0, 1.0)
        cat_penalty = 0.7 if p.is_categorical else 1.0
        return (
            p.addr_ratio
            * (0.55 + 0.45 * detail)
            * (0.65 + 0.35 * diversity)
            * (0.75 + 0.25 * length)
            * cat_penalty
        )

    pick(
        "address",
        lambda p: p.addr_ratio >= 0.35 and p.combo_ratio < 0.5,
        address_score,
        threshold=0.35,
    )

    # 2) код ЛПУ
    pick(
        "code",
        lambda p: p.code_ratio >= 0.5,
        lambda p: p.code_ratio,
        threshold=0.5,
    )

    # 3) ИНН / ОГРН
    pick(
        "inn",
        lambda p: p.inn_ratio >= 0.8,
        lambda p: p.inn_ratio,
        threshold=0.8,
    )
    pick(
        "ogrn",
        lambda p: p.ogrn_ratio >= 0.8,
        lambda p: p.ogrn_ratio,
        threshold=0.8,
    )

    # 4) гео-колонка: короткое значение целиком входит в адрес этой же строки
    #    (город/поселение). Такие колонки не могут быть названием организации.
    geo_scores: dict[str, float] = {}
    addr_col = roles.get("address") or roles.get("name_and_address")
    if addr_col:
        addr_tokens = [
            _norm_tokens(_cell_text(v)) for v in df[addr_col].head(_SCAN_ROWS)
        ]
        for col, prof in profiles.items():
            if col in used or prof.total < min_rows:
                continue
            if prof.digit_ratio > 0.2 or prof.avg_len > 40:
                continue
            values = _column_values(df, col)
            hits = 0
            clean = 0
            seen = 0
            for value, addr_set in zip(values, addr_tokens[: len(values)]):
                seen += 1
                if re.search(r"[!?;]", value):
                    continue
                clean += 1
                tokens = _norm_tokens(value)
                if tokens and tokens <= addr_set:
                    hits += 1
            if seen and clean / seen >= 0.6:
                geo_scores[col] = hits / seen
    if geo_scores:
        best_geo = max(geo_scores, key=geo_scores.get)
        if geo_scores[best_geo] >= 0.5:
            roles["city"] = best_geo
            scores["city"] = min(geo_scores[best_geo], 1.0)
            used.add(best_geo)

    # 5) имя+адрес в одной ячейке — полноценный источник (приоритетнее
    #    «чистого» имени: даёт и организацию, и адрес)
    pick(
        "name_and_address",
        lambda p: p.combo_ratio >= 0.5 and p.fill_ratio >= 0.15,
        lambda p: p.combo_ratio,
        threshold=0.5,
    )

    # 6) название организации — не адрес, не гео-колонка, не константа/услуга
    geo_cols = {c for c, sc in geo_scores.items() if sc >= 0.5}
    if roles.get("city"):
        geo_cols.add(roles["city"])

    def name_score(p: ColumnProfile) -> float:
        # разнообразие отсекает константы («виды помощи», «нет договора»)
        diversity = min(p.distinct_ratio / 0.3, 1.0)
        # «вариант + код» — не название организации
        purity = 1.0 - min(p.embedded_code_ratio, 1.0)
        # услуги программы («помощь», «франшиза») — не организация
        service = 1.0 - 0.7 * min(p.service_ratio, 1.0)
        return (
            p.org_ratio
            * (0.55 + 0.45 * diversity)
            * (0.6 + 0.4 * p.multiword_ratio)
            * purity
            * service
        )

    if roles.get("name_and_address") is None:
        pick(
            "name",
            lambda p: (
                p.org_ratio >= 0.5
                and p.addr_ratio < 0.35
                and p.combo_ratio < 0.35
                and p.avg_len >= 12
                and p.distinct >= 2
                and p.fill_ratio >= 0.15
                and p.service_ratio < 0.5
                and p.name not in geo_cols
            ),
            name_score,
            threshold=0.55,
        )

    # 7) ВМП — значения из словаря видов помощи
    vmp_tokens = _vmp_tokens()
    if vmp_tokens:
        vmp_scores: dict[str, float] = {}
        for col, prof in profiles.items():
            if col in used or prof.total < min_rows or not prof.is_categorical:
                continue
            if prof.avg_len < 2:
                continue
            if col in geo_cols:
                continue
            values = _column_values(df, col)
            hits = sum(1 for v in values if _is_vmp_value(v, vmp_tokens))
            if values:
                vmp_scores[col] = hits / len(values)
        if vmp_scores:
            best = max(vmp_scores, key=vmp_scores.get)
            if vmp_scores[best] >= 0.6:
                roles["vmp"] = best
                scores["vmp"] = min(vmp_scores[best], 1.0)
                used.add(best)

    return roles, scores
