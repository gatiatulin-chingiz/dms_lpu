"""Поиск совпадений ЛПУ: shortlist + rapidfuzz."""

from __future__ import annotations

import json
import logging
import re as _re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import Any

import pandas as pd
from rapidfuzz import fuzz

from src.ahunter_client import AddressNormalizer, AddressNormCounters, AddressParts, get_address_normalizer
from src.config_utils import load_matching_config
from src.normalize import normalize_name, significant_tokens

logger = logging.getLogger(__name__)

STATUS_FOUND = "Найдено"
STATUS_NOT_FOUND = "Не найдено"
STATUS_REVIEW = "Низкая уверенность"
STATUS_MULTI = "Много вариантов"
STATUS_NO_DATA = "Нет данных в строке"

_LOCATION_WORD_TOKENS = frozenset(
    {
        "рабочий",
        "поселок",
        "поселке",
        "деревня",
        "деревне",
        "село",
        "селе",
        "станица",
        "станице",
        "хутор",
        "хуторе",
        "город",
        "городе",
        "городок",
        "район",
        "районе",
        "микрорайон",
        "микрорайоне",
        "область",
        "области",
        "республика",
        "республике",
        "край",
        "крае",
        "улица",
        "улице",
        "проспект",
        "проспекте",
        "переулок",
        "переулке",
        "шоссе",
        "бульвар",
        "бульваре",
        "проезд",
        "проезде",
        "аллея",
        "аллее",
        "набережная",
        "набережной",
        "площадь",
        "площади",
    }
)

_ORG_FORM_TOKENS = frozenset(
    {
        "ооо",
        "ао",
        "оао",
        "зао",
        "пао",
        "ип",
        "ано",
        "анмо",
        "гбу",
        "гбуз",
        "гауз",
        "мбуз",
        "гобуз",
        "кгбу",
        "кгауз",
        "кгбуз",
        "фгуп",
        "фгбу",
        "фгбуз",
        "фгбоу",
        "фгау",
        "фбуз",
        "гбоу",
        "гбоуз",
        "гку",
        "гуп",
        "муп",
        "чзу",
        "нуз",
        "гкуз",
        "гбпоу",
        "гбук",
    }
)


@dataclass
class MatchResult:
    status: str
    confidence: float
    matched_name: str = ""
    matched_address: str = ""
    comment: str = ""
    alternatives: str = ""
    lpu_index: int | None = None
    enrich: dict[str, str] = field(default_factory=dict)


def _build_reorg_aliases(df: pd.DataFrame, cfg: dict[str, Any] | None = None) -> dict[str, str]:
    """Семейные алиасы из явных пометок справочника («реорганизовано в CODE»)."""
    import re as _re

    aliases: dict[str, str] = {}
    for _, row in df.iterrows():
        code = str(row.get("_lpu_code") or "").strip().upper().replace("–", "-")
        if not code:
            continue
        m = _re.search(
            r"реорганизовано\s+в\s+(\d{2}[А-ЯA-Za-z]{2}\d{3,}(?:[-–][А-ЯA-Za-z0-9]+)?)",
            str(row.get("_lpu_name") or ""),
            _re.IGNORECASE,
        )
        if m:
            target = m.group(1).upper().replace("–", "-")
            aliases[_code_family(code, cfg)] = _code_family(target, cfg)
    return aliases


def _valid_location_key(city: str, street: str, house: str) -> bool:
    city = (city or "").strip().lower()
    street = (street or "").strip().lower()
    house = (house or "").strip().lower()
    if not city or not street or not house:
        return False
    # 6-значный «дом» — это почтовый индекс, попавший в поле дома
    if len(house) == 6 and house.isdigit():
        return False
    return True


def _building_from_json(raw: Any) -> str:
    try:
        parts = json.loads(raw) if isinstance(raw, str) and raw else {}
    except (TypeError, ValueError):
        parts = {}
    return str(parts.get("building") or "").strip().lower()


class LpuIndex:
    """Инвертированный индекс: сначала улица/дом, затем название."""

    def __init__(
        self,
        lpu_df: pd.DataFrame,
        min_token_len: int = 3,
        cfg: dict[str, Any] | None = None,
    ) -> None:
        self.df = lpu_df.reset_index(drop=True)
        # конфиг-снимок на время жизни индекса: без него _code_family()
        # перечитывал matching.yaml на каждую запись/кандидата
        self.cfg = cfg or load_matching_config()
        # Скалярный df.iloc[idx] на каждого кандидата собирает Series и
        # доминирует в профиле матчинга; dict-записи читаются на порядки быстрее.
        self.records: list[dict[str, Any]] = self.df.to_dict("records")
        self.min_token_len = min_token_len
        self.name_index: dict[str, set[int]] = defaultdict(set)
        self.street_index: dict[str, set[int]] = defaultdict(set)
        self.house_index: dict[str, set[int]] = defaultdict(set)
        self.family_index: dict[str, list[int]] = defaultdict(list)
        self.ngram_index: dict[str, set[int]] = defaultdict(set)
        # код записи → адреса филиала (для эквивалентности дублей справочника)
        self.code_locations: dict[str, set[tuple[str, str, str, str]]] = defaultdict(set)
        self.family_locations: dict[str, set[tuple[str, str, str, str]]] = defaultdict(set)
        # код → индекс записи: для поимённого вывода нескольких кодов
        self.code_rows: dict[str, int] = {}
        # адрес (город, улица, дом) → коды на этой точке (для дублей справочника)
        self.loc_codes: dict[tuple[str, str, str], list[tuple[str, str]]] = defaultdict(list)
        self.code_names: dict[str, str] = {}
        self.code_status: dict[str, str] = {}
        self.family_names: dict[str, str] = {}
        self.name_df: Counter = Counter()
        self.city_index: dict[str, set[int]] = defaultdict(set)
        self._city_names: set[str] = set()
        self._city_prefixes: dict[str, Counter] = defaultdict(Counter)
        # data-derived словарь вместо keep_words / brand_markers / region_prefixes
        self.token_docs: Counter = Counter()
        self.generic_tokens: set[str] = set()
        self.distinctive_tokens: set[str] = set()
        self.short_tokens: set[str] = set()
        self.near_prefix_pairs: set[frozenset[str]] = set()
        self._compute_token_stats()
        self._build()
        self._compute_regions()

    def _compute_token_stats(self) -> None:
        """Частоты/разнообразие токенов справочника — вместо ручных списков.

        distinctive — редкий или устойчивый токен организации (бренд/филиал);
        generic — частый токен с высокой дисперсией по семьям кодов
        («клиника», «центр»): он не различает организации.
        """
        n = max(1, len(self.df))
        names = (
            self.df["_lpu_name"].astype(str).tolist()
            if "_lpu_name" in self.df.columns
            else [""] * n
        )
        codes = (
            self.df["_lpu_code"].astype(str).tolist()
            if "_lpu_code" in self.df.columns
            else [""] * n
        )
        stems: dict[str, set[str]] = defaultdict(set)
        for nm, code in zip(names, codes):
            if not nm or nm.lower() == "nan":
                continue
            fam = _code_family(code, self.cfg) if code and code.lower() != "nan" else ""
            for tok in set(normalize_name(nm).split()):
                self.token_docs[tok] += 1
                if fam:
                    stems[tok].add(fam)
        common_min = max(8, int(0.01 * n))
        for tok, docs in self.token_docs.items():
            if len(tok) >= self.min_token_len:
                self.distinctive_tokens.add(tok)
            elif len(tok) == 2 and docs <= common_min:
                self.short_tokens.add(tok)
                self.distinctive_tokens.add(tok)
            if docs >= common_min:
                st = stems.get(tok) or ()
                if st and len(st) / docs >= 0.45:
                    self.generic_tokens.add(tok)
        self.distinctive_tokens -= self.generic_tokens
        self.common_min = common_min

    def _compute_regions(self) -> None:
        """Соседние регионы — по совпадению названий регионов у префиксов кодов."""
        import itertools

        regions: dict[str, set[str]] = defaultdict(set)
        for rec in self.records:
            pref = str(rec.get("_lpu_code") or "").strip()[:2]
            if not pref.isdigit():
                continue
            reg = normalize_name(str(rec.get("_lpu_region") or ""), remove_stop_words=False)
            regions[pref].update(t for t in reg.split() if len(t) >= 4)
            city = str(rec.get("_city_norm") or "").strip()
            if city:
                self._city_names.add(city)
                self._city_prefixes[city][pref] += 1
        for a, b in itertools.combinations(sorted(regions), 2):
            if any(
                x[:4] == y[:4]
                for x in regions[a]
                for y in regions[b]
            ):
                self.near_prefix_pairs.add(frozenset((a, b)))

    def _token_ok(self, tok: str) -> bool:
        return len(tok) >= self.min_token_len or tok in self.short_tokens

    def _build(self) -> None:
        import re as _re

        name_toks = self.df["_name_tokens"].astype(str).tolist() if "_name_tokens" in self.df.columns else [""] * len(self.df)
        name_norms = self.df["_name_norm"].astype(str).tolist() if "_name_norm" in self.df.columns else [""] * len(self.df)
        streets = self.df["_street_norm"].astype(str).tolist() if "_street_norm" in self.df.columns else [""] * len(self.df)
        houses = self.df["_house_norm"].astype(str).tolist() if "_house_norm" in self.df.columns else [""] * len(self.df)
        cities = self.df["_city_norm"].astype(str).tolist() if "_city_norm" in self.df.columns else [""] * len(self.df)
        codes = self.df["_lpu_code"].astype(str).tolist() if "_lpu_code" in self.df.columns else [""] * len(self.df)
        statuses = (
            self.df["_lpu_status"].astype(str).tolist()
            if "_lpu_status" in self.df.columns
            else [""] * len(self.df)
        )
        buildings = [
            _building_from_json(v)
            for v in (
                self.df["_addr_parts_json"].tolist()
                if "_addr_parts_json" in self.df.columns
                else [""] * len(self.df)
            )
        ]

        for nm in name_norms:
            for tok in set(str(nm).split()):
                if len(tok) >= self.min_token_len:
                    self.name_df[tok] += 1

        self.ngram_index: dict[str, set[int]] = defaultdict(set)

        for idx in range(len(self.df)):
            for tok in name_toks[idx].split():
                if self._token_ok(tok):
                    self.name_index[tok].add(idx)
            for tok in name_norms[idx].split():
                if self._token_ok(tok):
                    self.name_index[tok].add(idx)
            for tok in streets[idx].split():
                if len(tok) >= self.min_token_len:
                    self.street_index[tok].add(idx)
            house = (houses[idx] or "").strip().lower()
            if house and house != "nan":
                self.house_index[house].add(idx)
                m = _re.match(r"^(\d+)", house)
                if m and m.group(1) != house:
                    self.house_index[m.group(1)].add(idx)
            city = (cities[idx] or "").strip().lower()
            if city and city != "nan":
                self.city_index[city].add(idx)
            code_raw = (codes[idx] or "").strip()
            if code_raw and code_raw.lower() != "nan":
                self.code_rows.setdefault(code_raw.upper().replace("–", "-"), idx)
                fam = _code_family(code_raw, self.cfg)
                if fam:
                    self.family_index[fam].append(idx)
                loc = (
                    str(cities[idx] or "").strip().lower(),
                    str(streets[idx] or "").strip().lower(),
                    str(houses[idx] or "").strip().lower(),
                    buildings[idx],
                )
                if _valid_location_key(*loc[:3]):
                    key = code_raw.upper().replace("–", "-")
                    self.code_locations[key].add(loc)
                    self.code_names.setdefault(key, str(name_norms[idx] or ""))
                    self.code_status.setdefault(key, str(statuses[idx] or "").strip().upper())
                    self.loc_codes[loc[:3]].append((key, loc[3]))
                    if fam:
                        self.family_locations[fam].add(loc)
                        self.family_names.setdefault(fam, str(name_norms[idx] or ""))

        # inverted char-4grams for fallback (вместо O(|vocab|) скана)
        for tok, idxs in self.name_index.items():
            if len(tok) < 4:
                continue
            for i in range(len(tok) - 3):
                self.ngram_index[tok[i : i + 4]].update(idxs)

        self.code_aliases = _build_reorg_aliases(self.df, self.cfg)
        logger.info(
            "Индекс ЛПУ: %s записей, %s street-токенов, %s name-токенов, %s ngrams, %s alias семей",
            len(self.df),
            len(self.street_index),
            len(self.name_index),
            len(self.ngram_index),
            len(self.code_aliases),
        )

    def _names_related(self, a: str, b: str) -> bool:
        """Названия похожи настолько, чтобы считать записи дублями одной клиники."""
        if not a or not b:
            return False
        if fuzz.token_set_ratio(a, b) >= 92:
            return True
        ta = {t for t in a.split() if len(t) >= self.min_token_len}
        tb = {t for t in b.split() if len(t) >= self.min_token_len}
        # общий редкий токен (бренд/филиал), а не «клиника/центр» с тысячами вхождений
        limit = max(5, int(0.01 * len(self.df)))
        return any(self.name_df.get(t, 0) <= limit for t in ta & tb)

    def codes_same_location(self, a: str, b: str) -> bool:
        """Коды двух записей — дубли одной клиники: один адрес и родственные названия."""

        def loc_info(code: str) -> tuple[set[tuple[str, str, str, str]], str]:
            c = (code or "").strip().upper().replace("–", "-")
            if not c:
                return set(), ""
            keys = set(self.code_locations.get(c) or ())
            if keys:
                return keys, self.code_names.get(c, "")
            fam = _code_family(c, self.cfg)
            # семейный код без филиала однозначен, только если запись в семье одна
            if fam and len(self.family_index.get(fam) or ()) == 1:
                return set(self.family_locations.get(fam) or ()), self.family_names.get(fam, "")
            return set(), ""

        ka, na = loc_info(a)
        kb, nb = loc_info(b)
        if not (ka and kb) or not self._names_related(na, nb):
            return False
        for k1 in ka:
            for k2 in kb:
                if k1[:3] != k2[:3]:
                    continue
                # корпус учитываем, когда он указан с обеих сторон
                if k1[3] and k2[3] and k1[3] != k2[3]:
                    continue
                return True
        return False

    def city_region_prefixes(self, city_norm: str) -> set[str]:
        """Коды регионов, в которых встречается город (по справочнику)."""
        return set((self._city_prefixes.get((city_norm or "").strip()) or Counter()).keys())

    def city_names(self) -> set[str]:
        return self._city_names

    def candidates_for(
        self,
        name_norm: str,
        address_parts: AddressParts | None = None,
        top_k: int = 40,
    ) -> list[int]:
        """Shortlist: как Mainslab — сначала организация (имя), адрес усиливает."""
        scores: dict[int, float] = defaultdict(float)

        tokens = [t for t in name_norm.split() if self._token_ok(t)]
        if not tokens:
            tokens = significant_tokens(name_norm, min_len=self.min_token_len)
        for tok in tokens:
            for idx in self.name_index.get(tok, ()):
                scores[idx] += 3.0

        # короткое имя («медицина») — поднять точные/почти точные совпадения
        compact = (name_norm or "").strip()
        if compact and len(compact.split()) <= 2:
            for tok in tokens or [compact]:
                for idx in self.name_index.get(tok, ()):
                    nb = str(self.records[idx].get("_name_norm") or "").strip()
                    if nb == compact or nb.startswith(compact + " "):
                        scores[idx] += 12.0
                    elif compact in nb.split()[:3]:
                        scores[idx] += 4.0

        if address_parts and address_parts.street:
            st = normalize_name(address_parts.street, remove_stop_words=False)
            for tok in st.split():
                if len(tok) >= self.min_token_len:
                    for idx in self.street_index.get(tok, ()):
                        scores[idx] += 2.0

        if address_parts and address_parts.house:
            house = str(address_parts.house).strip().lower()
            if house:
                for idx in self.house_index.get(house, ()):
                    scores[idx] += 2.5

        if address_parts and address_parts.city:
            city = normalize_name(address_parts.city, remove_stop_words=False)
            for tok in city.split():
                if len(tok) >= self.min_token_len:
                    # город через street_index не лежит — лёгкий буст через name tokens уже есть
                    pass

        if not scores:
            street_text = ""
            if address_parts and address_parts.street:
                street_text = normalize_name(address_parts.street, remove_stop_words=False)
            grams = _char_ngrams(name_norm or street_text, 4)
            for g in grams:
                for idx in self.ngram_index.get(g, ()):
                    scores[idx] += 0.5
                    if len(scores) >= top_k * 5:
                        break
                if len(scores) >= top_k * 5:
                    break

        ranked = sorted(scores.keys(), key=lambda i: scores[i], reverse=True)
        return ranked[:top_k]

    def candidates_in_city(
        self,
        name_norm: str,
        city_norm: str,
        top_k: int = 40,
    ) -> list[int]:
        """Shortlist только по городу запроса: локальные ЛПУ не проигрывают
        крупным сетям чужих городов из общего top_k."""
        city_norm = (city_norm or "").strip()
        if not city_norm or not name_norm:
            return []
        allowed = self.city_index.get(city_norm)
        if not allowed:
            allowed = set()
            for c, idxs in self.city_index.items():
                if c == city_norm or c in city_norm or city_norm in c:
                    allowed |= idxs
        if not allowed:
            return []
        scores: dict[int, float] = defaultdict(float)
        for tok in (t for t in name_norm.split() if self._token_ok(t)):
            for idx in self.name_index.get(tok, ()):
                if idx in allowed:
                    scores[idx] += 3.0
        if not scores:
            return []
        ranked = sorted(scores.keys(), key=lambda i: scores[i], reverse=True)
        return ranked[:top_k]


def _char_ngrams(text: str, n: int) -> set[str]:
    t = text.replace(" ", "")
    if len(t) < n:
        return {t} if t else set()
    return {t[i : i + n] for i in range(len(t) - n + 1)}


def _parse_parts(raw_json: str) -> AddressParts:
    try:
        return AddressParts.from_dict(json.loads(raw_json or "{}"))
    except Exception:  # noqa: BLE001
        return AddressParts()


def _known_vmp_codes(cfg: dict[str, Any]) -> set[str]:
    gloss = (cfg.get("glossary") or {}).get("vmp") or {}
    if gloss:
        return {str(k).strip().upper() for k in gloss}
    return {
        "АПП", "С", "СМП", "ВВ", "ДО", "Г", "РВЛ", "ВО", "ВП", "ЛО", "УР", "НМ",
    }


def _parse_vmp_codes(text: str, known: set[str]) -> set[str]:
    """Коды ВМП из строки справочника/ТЗ (АПП/С/Г …)."""
    import re as _re

    raw = (text or "").upper().replace("Ё", "Е")
    if not raw or raw in {"NAN", "NONE", "-"}:
        return set()
    parts = [_re.sub(r"\s+", "", p) for p in _re.split(r"[/,;|+]+", raw) if p.strip()]
    found: set[str] = set()
    for p in parts:
        if p in known:
            found.add(p)
    # непрерывная строка без разделителей: АППСГ.
    # Требуем полную разбивку на известные коды, иначе «ДОМ» даст ДО, а «СТОМАТОЛОГИЯ» — ЛО.
    compact = _re.sub(r"[\s/,;|+]+", "", raw)
    if compact and not found:
        codes_desc = sorted(known, key=len, reverse=True)

        def _segment(pos: int) -> set[str] | None:
            if pos == len(compact):
                return set()
            for code in codes_desc:
                if compact.startswith(code, pos):
                    rest = _segment(pos + len(code))
                    if rest is not None:
                        return rest | {code}
            return None

        found = _segment(0) or set()
    return found


def _infer_vmp_from_name(name: str, cfg: dict[str, Any]) -> set[str]:
    """Эвристика ВМП по словам в названии (стомат → С и т.п.)."""
    cache = _cfg_cache(cfg, "_vmp_name_cache")
    cached = cache.get(name)
    if cached is not None:
        return cached
    hints = cfg.get("vmp_name_hints") or {}
    low = (name or "").lower().replace("ё", "е")
    if not low:
        cache[name] = set()
        return set()
    out: set[str] = set()
    for code, words in hints.items():
        for w in words or []:
            tip = str(w).strip().lower().replace("ё", "е")
            if tip and tip in low:
                out.add(str(code).strip().upper())
                break
    cache[name] = out
    return out


def _streets_typo_match(street_a: str, street_b: str) -> bool:
    """Опечатка в названии улицы: «аллейная» vs «аллейская»."""
    if not street_a or not street_b:
        return False
    a = street_a.replace(" ", "")
    b = street_b.replace(" ", "")
    return (
        len(a) >= 6
        and len(b) >= 6
        and a[:4] == b[:4]
        and abs(len(a) - len(b)) <= 2
        and float(fuzz.ratio(a, b)) >= 82
    )


def score_pair(
    name_a: str,
    addr_a: AddressParts,
    city_a: str,
    row: pd.Series,
    cfg: dict[str, Any],
    use_old_address: bool = False,
) -> tuple[float, str]:
    """Возвращает (score 0..100, comment fragment)."""
    weights = cfg.get("weights", {})
    bonuses = cfg.get("bonuses", {})

    name_b = str(row.get("_name_norm") or "")
    if not name_a and not name_b:
        name_score = 0.0
    elif not name_a or not name_b:
        name_score = 0.0
    else:
        name_score = max(
            float(fuzz.token_set_ratio(name_a, name_b)),
            float(fuzz.partial_ratio(name_a, name_b)) * 0.95,
        )

    # точность имени (token_set слишком щедрый на общих токенах «сити/клиника»)
    name_precision = float(fuzz.ratio(name_a, name_b)) if name_a and name_b else 0.0
    name_sort = float(fuzz.token_sort_ratio(name_a, name_b)) if name_a and name_b else 0.0

    parts_b = _parse_parts(
        str(row.get("_addr_old_parts_json") if use_old_address else row.get("_addr_parts_json"))
    )
    addr_a_str = addr_a.normalized or addr_a.raw
    addr_b_str = parts_b.normalized or parts_b.raw
    if addr_a_str and addr_b_str:
        addr_score = float(fuzz.token_sort_ratio(addr_a_str.lower(), addr_b_str.lower()))
    elif not addr_a_str and not addr_b_str:
        addr_score = 0.0
    else:
        addr_score = 0.0

    # как Mainslab: организация (имя) важнее, адрес уточняет филиал
    w_name = float(weights.get("name", 0.55))
    w_addr = float(weights.get("address", 0.45))
    org_name_min = float(cfg.get("thresholds", {}).get("org_name_min", 88))

    # «г Москва» без организации — режим только адрес
    from src.normalize import _is_city_only_name

    refs: LpuIndex | None = cfg.get("_lpu_index")
    if name_a and _is_city_only_name(
        name_a, refs.city_names() if refs is not None else None
    ):
        name_a = ""
        name_score = 0.0
        name_precision = 0.0
        name_sort = 0.0

    if not addr_a_str or not addr_b_str:
        total = name_score
        comment_extra = "Нет адреса для сравнения; "
    elif not name_a:
        # только адрес (часто лист «дети») — адрес первичен
        total = addr_score
        comment_extra = "Сопоставление по адресу; "
    else:
        total = w_addr * addr_score + w_name * name_score
        w_sum = w_name + w_addr
        total = total / w_sum if w_sum else total
        comment_extra = ""
        # сильное имя организации (сеть/головное) — не режем из‑за другого филиала
        if name_score >= org_name_min:
            # режим «организация»: имя тянет сильнее
            total = max(total, 0.75 * name_score + 0.25 * addr_score)
            if addr_score < 55:
                comment_extra += "Организация совпала, адрес филиала другой; "
        elif addr_score < 50 and name_score >= 80:
            total = min(total, 72.0)
            comment_extra += "Адрес слабый; "
        elif addr_score >= 70 and name_score < 50:
            # адрес сильный, имя слабое — не режем так жёстко (переименования / чужое имя в ТЗ)
            total = max(total, 0.85 * addr_score + 0.15 * name_score)
            total = min(total, 90.0)
            comment_extra += "Адрес сильный, название слабое; "

    # бонусы
    city_b = str(row.get("_city_norm") or "")
    city_a_n = normalize_name(city_a or addr_a.city, remove_stop_words=False)
    # город из сырого адреса, если колонка пуста
    if not city_a_n and addr_a.raw:
        city_a_n = normalize_name(addr_a.city, remove_stop_words=False)
    city_matched = bool(
        city_a_n
        and city_b
        and (
            city_a_n == city_b
            or city_a_n in city_b
            or city_b in city_a_n
            or fuzz.ratio(city_a_n, city_b) >= 90
        )
    )
    if city_matched:
        total += float(bonuses.get("city_match", 5))
        # одно имя в разных городах — город решает
        if name_score >= 90:
            total += 10
            comment_extra += "Город+имя; "
    city_conflict = bool(city_a_n and city_b and not city_matched)

    street_a = normalize_name(addr_a.street, remove_stop_words=False)
    street_b = str(row.get("_street_norm") or "")
    if use_old_address:
        street_b = normalize_name(parts_b.street, remove_stop_words=False)

    house_a = (addr_a.house or "").lower()
    house_b = str(row.get("_house_norm") or "")
    if use_old_address:
        house_b = (parts_b.house or "").lower()
    house_matched = bool(house_a and house_b and _houses_equal(house_a, house_b))

    if street_a and street_b and (
        fuzz.token_set_ratio(street_a, street_b) >= 85
        or _streets_typo_match(street_a, street_b)
    ):
        total += float(bonuses.get("street_match", 4))
    elif street_a and street_b and fuzz.partial_ratio(street_a, street_b) >= 90:
        # «севастопо» vs «севастопольский»
        total += float(bonuses.get("street_match", 4)) * 0.75
    elif street_a and street_b and (
        street_a.split()[-1] == street_b.split()[-1]
        and len(street_a.split()[-1]) >= 5
    ):
        # «ш. алиева» vs «шамсулы алиева» / «верхняя первомайская» vs «нижняя первомайская»
        total += float(bonuses.get("street_match", 4)) * 0.85
        comment_extra += "Улица по хвосту; "
    elif street_a and street_b and fuzz.token_set_ratio(street_a, street_b) < 55:
        # чужая улица — даже при сильном имени (ФМБА / сети)
        if house_matched:
            total -= 42
            comment_extra += "Тот же дом, другая улица; "
        elif not name_a or name_score < 55:
            total -= 35
            comment_extra += "Другая улица; "
        elif name_score >= org_name_min:
            total = min(total, 80.0)
            total -= 12
            comment_extra += "Организация есть, улица другая; "
        else:
            total -= 12
            comment_extra += "Улица слабо совпала; "

    # точный street+house — главный якорь филиала (не по мусорной улице и осторожнее по старому адресу)
    street_hit = bool(
        street_a
        and street_b
        and len(street_a) >= 4
        and (
            fuzz.token_set_ratio(street_a, street_b) >= 85
            or _streets_typo_match(street_a, street_b)
            or fuzz.partial_ratio(street_a, street_b) >= 90
            or (
                street_a.split()[-1] == street_b.split()[-1]
                and len(street_a.split()[-1]) >= 5
            )
        )
    )
    if street_hit and house_matched:
        if city_conflict:
            # город не совпал — это низкая уверенность независимо от имени
            total = min(total, 70.0)
            comment_extra += "Другой город; "
        elif use_old_address:
            total = max(total, 88.0)
            comment_extra += "Точный старый адрес; "
        else:
            total = max(total, 94.0)
            comment_extra += "Точный адрес; "

    if house_matched:
        total += float(bonuses.get("house_match", 6)) + 12
        if not name_a:
            total += 15  # адрес-only: дом — главный сигнал
    elif house_a and house_b and not _houses_equal(house_a, house_b):
        if name_score >= org_name_min:
            # филиал той же сети, но не тот дом — не даём 100% (иначе рейтинг перебивает)
            total = min(total, 88.0)
            comment_extra += "Другой дом той же организации; "
        else:
            total -= 18
            comment_extra += "Другой дом; "

    # бонус за токен филиала в скобках (ММЦП / КДЦП и т.п.)
    branch_bonus = _branch_token_bonus(
        name_a, str(row.get("_lpu_name") or ""), bonuses, cfg
    )
    total += branch_bonus

    # суффикс кода (77БК00074-КДЦГ) vs токены запроса
    total += _code_suffix_bonus(name_a, str(row.get("_lpu_code") or ""), bonuses, cfg)

    # штраф, если token_set высокий, а строгая похожесть имени низкая (обёртки ССМЦ/сеть)
    if name_score >= 92 and name_precision < 70:
        total -= min(22.0, (70.0 - name_precision) * 0.45)
        comment_extra += "Имя совпало по токенам, но формулировка другая; "
    elif name_precision >= 92:
        total += 8
    elif name_sort >= 90 and name_precision >= 75:
        total += 4

    # реорганизованные / исторические записи справочника
    name_b_raw = str(row.get("_lpu_name") or "").lower()
    if "реорганизовано" in name_b_raw or "реорганиз" in name_b_raw:
        total -= 45
        comment_extra += "Реорганизованная запись; "
    # «… с 01.05.2025» / дата в имени — устаревшая карточка
    import re as _re_hist

    if _re_hist.search(r"\bс\s+\d{2}\.\d{2}\.\d{4}", name_b_raw):
        total -= 35
        comment_extra += "Устаревшая карточка с датой; "

    # покрытие значимых токенов запроса (порог общности — из справочника)
    q_toks = {
        t for t in name_a.split() if (refs._token_ok(t) if refs is not None else len(t) >= 3)
    }
    b_toks = {t for t in name_b.split() if len(t) >= 2}
    generic = refs.generic_tokens if refs is not None else set()
    q_sig = q_toks - generic
    if q_sig:
        covered = len(q_sig & b_toks) / len(q_sig)
        if covered >= 0.7:
            total += 12
            comment_extra += "Ключевые токены имени покрыты; "
        elif covered <= 0.25 and name_score >= 85:
            total -= 18
            comment_extra += "Ключевые токены имени не покрыты; "

    # бренд = различимые (не общеотраслевые) токены имени
    q_brands = q_toks - generic
    b_brands = b_toks - generic
    if q_brands:
        if q_brands & b_brands:
            total += 12
            comment_extra += "Бренд совпал; "
        elif b_brands:
            # короткие/аббревиатурные токены слишком неоднозначны для штрафа
            hard = {t for t in q_brands if len(t) > 2}
            hard_b = {t for t in b_brands if len(t) > 2}
            if hard and hard_b:
                total -= 22
                comment_extra += "Другой бренд; "
            elif hard and not hard_b:
                total -= 12
                comment_extra += "Бренд запроса не найден в справочнике; "
        elif name_a:
            hard = {t for t in q_brands if len(t) > 2}
            if hard:
                total -= 10
                comment_extra += "Бренд запроса не найден в справочнике; "

    # Поликлиника №N УДП — номер в имени важнее общего «поликлиника»
    import re as _re_num

    q_pol = _re_num.search(r"поликлиник\w*\s*(?:№|#)?\s*(?:num)?(\d+)", name_a)
    b_pol = _re_num.search(r"поликлиник\w*\s*(?:№|#)?\s*(?:num)?(\d+)", name_b)
    if q_pol and b_pol:
        if q_pol.group(1) == b_pol.group(1):
            total += 20
            comment_extra += "№ поликлиники; "
            if "удп" in name_a and "удп" in name_b:
                total += 15
        else:
            total -= 25
            comment_extra += "Другой № поликлиники; "
    if "удп" in name_a and "удп" not in name_b and name_score >= 70:
        total -= 15

    # регион по коду: префиксы берём из справочника по городу запроса
    code_row = str(row.get("_lpu_code") or "").strip().upper()
    if refs is not None and code_row and len(code_row) >= 2:
        code_pref = code_row[:2]
        if code_pref.isdigit():
            city_prefs = refs.city_region_prefixes(city_a) if city_a else set()
            if not city_prefs:
                blob_name = f"{name_a} {addr_a.raw or ''}"
                for c in cities_mentioned_in_text(blob_name, refs):
                    city_prefs |= refs.city_region_prefixes(c)
            if city_prefs and code_pref not in city_prefs:
                if frozenset((code_pref, next(iter(city_prefs)))) in refs.near_prefix_pairs:
                    total -= 8
                else:
                    total -= 30
                    comment_extra += "Другой регион по коду; "

    # числовые/буквенные суффиксы в имени: никор-2 vs никор-н
    import re as _re

    q_nums = set(_re.findall(r"(?:^|\s|-)(\d+)(?:\s|$|-)", name_a))
    b_nums = set(_re.findall(r"(?:^|\s|-)(\d+)(?:\s|$|-)", name_b))
    q_let = set(_re.findall(r"(?:^|\s|-)([a-zа-я])(?:\s|$|-)", name_a))
    b_let = set(_re.findall(r"(?:^|\s|-)([a-zа-я])(?:\s|$|-)", name_b))
    if q_nums and b_nums and q_nums & b_nums:
        total += 6
    if q_nums and b_nums and not (q_nums & b_nums) and name_score >= 90:
        total -= 10
    if q_let and b_let and q_let & b_let and len(max(q_let | b_let, key=len)) == 1:
        total += 3

    # рейтинг ЛПУ из справочника
    rating = str(row.get("_lpu_rating") or "").strip().upper()
    if "СУПЕР" in rating:
        total += 6
        comment_extra += "Рейтинг СУПЕР; "
    elif "ВИП" in rating or "VIP" in rating:
        total += 4
    elif "БИЗНЕС" in rating:
        total += 2

    # ВМП: пересечение кодов запроса (колонка ТЗ / эвристика по имени) и СПИСКА
    known_vmp = _known_vmp_codes(cfg)
    q_vmp = _parse_vmp_codes(str(cfg.get("_query_vmp") or ""), known_vmp)
    q_vmp |= _infer_vmp_from_name(name_a, cfg)
    b_vmp = _parse_vmp_codes(str(row.get("_lpu_vmp") or ""), known_vmp)
    if q_vmp and b_vmp:
        if q_vmp & b_vmp:
            total += float(bonuses.get("vmp_match", 12))
            comment_extra += f"ВМП: {','.join(sorted(q_vmp & b_vmp))}; "
        else:
            total -= float(bonuses.get("vmp_mismatch", 8))
            comment_extra += "ВМП не совпал; "
    elif b_vmp and not q_vmp:
        total += 1  # справочник заполнен — слабый плюс

    # ГО/ТО: при сильном имени без явного филиала чуть предпочитаем головное
    go_to = str(row.get("_lpu_go_to") or "").strip().upper()
    if go_to and name_score >= 88:
        if "ГО" in go_to.replace(" ", "") and "ТО" not in go_to.replace(" ", ""):
            total += 2

    # возрастная категория (лист «дети» → предпочитаем детские)
    if cfg.get("_prefer_kids"):
        age_b = _age_bucket(str(row.get("_lpu_age") or ""))
        if age_b == "kids":
            total += 16
            comment_extra += "Возр: дети; "
        elif age_b == "both":
            total += 10
            comment_extra += "Возр: дети/взр; "
        elif age_b == "adult":
            total -= 28
            comment_extra += "Возр: только взр; "
        # empty — не трогаем, ищем по другим критериям

    # город не совпал — низкая уверенность независимо от имени и бонусов
    if city_conflict:
        total = min(total, 70.0)
    total = max(0.0, min(100.0, total))
    if use_old_address:
        comment_extra += "Совпадение по старому адресу; "
    return total, comment_extra


def _age_bucket(age: str) -> str:
    """дети / adult / both / empty."""
    a = (age or "").lower().replace("ё", "е").strip()
    if not a or a in {"nan", "none", "-"}:
        return "empty"
    has_kids = "дет" in a
    has_adult = "взр" in a or "взрос" in a
    if has_kids and has_adult:
        return "both"
    if has_kids:
        return "kids"
    if has_adult:
        return "adult"
    return "empty"


def is_kids_sheet(sheet_name: str) -> bool:
    """Эвристика: лист ТЗ про детей."""
    low = (sheet_name or "").lower().replace("ё", "е")
    return any(
        x in low
        for x in ("дете", "детск", "дети", "ребён", "ребен", "child", "kids")
    )


def _houses_equal(a: str, b: str) -> bool:
    """Сравнение домов с учётом корпуса/буквы."""
    a = (a or "").lower().replace(" ", "")
    b = (b or "").lower().replace(" ", "")
    if a == b:
        return True
    # 26б == 26Б, 101в == 101
    strip_letters = "абвгдежзиклмнопрстуфхцчшщъыьэюя"
    if a.rstrip(strip_letters) == b.rstrip(strip_letters) and bool(a and b):
        return True
    # 12к1 ≈ 12 (корпус отдельно в справочнике)
    import re as _re

    def core(h: str) -> str:
        m = _re.match(r"^(\d+)", h)
        return m.group(1) if m else h

    return bool(core(a) and core(a) == core(b))


def _name_pools(name: str, cfg: dict[str, Any]) -> tuple[frozenset[str], frozenset[str]]:
    """Токены имени и токены из скобок — кэш на имя (кандидаты повторяются)."""
    cache = _cfg_cache(cfg, "_name_pool_cache")
    hit = cache.get(name)
    if hit is not None:
        return hit

    def tokens(s: str) -> frozenset[str]:
        import re

        parts = re.findall(r"[a-zа-яё0-9]{3,8}", (s or "").lower().replace("ё", "е"))
        return frozenset(
            p for p in parts if any(ch.isdigit() for ch in p) or p.isalpha() and len(p) <= 6
        )

    import re

    bracket = re.findall(r"\(([^)]+)\)", name or "")
    out = (tokens(name), tokens(" ".join(bracket)))
    cache[name] = out
    return out


def _branch_token_bonus(
    name_a: str,
    name_b_raw: str,
    bonuses: dict[str, Any],
    cfg: dict[str, Any],
) -> float:
    """Если в запросе и в справочнике общий короткий код филиала (ммцп, кдцп…)."""
    pool_a = _name_pools(name_a, cfg)[0]
    base_b, bracket_b = _name_pools(name_b_raw, cfg)
    pool_b = base_b | bracket_b
    # короткие «кодовые» токены: ммцп, кдцг, кдцм
    codeish = {t for t in (pool_a & pool_b) if 3 <= len(t) <= 6}
    if codeish:
        return float(bonuses.get("branch_token", 8))
    return 0.0


def _code_suffix_bonus(
    name_a: str,
    code: str,
    bonuses: dict[str, Any],
    cfg: dict[str, Any],
) -> float:
    """Бонус, если суффикс кода (КДЦГ) встречается в запросе."""
    import re

    c = (code or "").strip().upper()
    suffix_cache = _cfg_cache(cfg, "_code_suffix_cache")
    suf = suffix_cache.get(c)
    if suf is None:
        m = re.match(r"^\d{2}[А-ЯA-Z]{2}\d{3,}[-–]([А-ЯA-Z0-9]+)$", c, re.IGNORECASE)
        suf = m.group(1).lower().replace("ё", "е") if m and len(m.group(1)) >= 3 else ""
        suffix_cache[c] = suf
    if not suf:
        return 0.0
    pool_cache = _cfg_cache(cfg, "_suffix_pool_cache")
    pool = pool_cache.get(name_a)
    if pool is None:
        pool = set(
            re.findall(r"[a-zа-яё0-9]{3,10}", (name_a or "").lower().replace("ё", "е"))
        )
        pool_cache[name_a] = pool
    if suf in pool or any(suf in t or t in suf for t in pool if len(t) >= 3):
        return float(bonuses.get("code_suffix", 10))
    return 0.0



def _cfg_cache(cfg: dict[str, Any], key: str) -> dict[str, Any]:
    cache = cfg.get(key)
    if cache is None:
        cache = {}
        cfg[key] = cache
    return cache


def _region_near_set(cfg: dict[str, Any]) -> set[frozenset[str]]:
    refs: LpuIndex | None = cfg.get("_lpu_index")
    return set(refs.near_prefix_pairs) if refs is not None else set()


def _code_family(code: str, cfg: dict[str, Any] | None = None) -> str:
    """77БК00074-1 / 77БК00074-КДЦГ → 77БК00074 (ствол кода из справочника)."""
    import re

    c = (code or "").strip().upper()
    m = re.match(r"^(\d{2}[А-ЯA-Z]{2}\d{3,})(?:[-–].+)?$", c, re.IGNORECASE)
    if m:
        return m.group(1).upper()
    m2 = re.match(r"^(.+)-(\d+)$", c)
    if m2:
        return m2.group(1)
    return c


def _enrich_from_row(
    row: pd.Series,
    code_override: str | None = None,
    variant_rows: list[Any] | None = None,
) -> dict[str, str]:
    """Данные записи справочника; при нескольких кодах — построчно по вариантам."""
    rows = variant_rows or [row]
    multi = len(rows) > 1

    def joined(attr: str, default: str = "") -> str:
        vals = [str(r.get(attr) or default) for r in rows]
        return "\n".join(vals) if multi else vals[0]

    list_no = joined("_lpu_list_no")
    if code_override:
        out_code = code_override
    else:
        codes = [
            str(r.get("_lpu_code") or "").strip() or str(r.get("_lpu_list_no") or "")
            for r in rows
        ]
        out_code = "\n".join(codes) if multi else codes[0]
    name_full = [
        str(r.get("_lpu_name_full") or r.get("_lpu_name") or "") for r in rows
    ]
    name_short = [str(r.get("_lpu_name") or "") for r in rows]
    address = [str(r.get("_lpu_address") or "") for r in rows]
    return {
        "list_no": list_no,
        "code": out_code,
        "rating": joined("_lpu_rating"),
        "status": joined("_lpu_status"),
        "go_to": joined("_lpu_go_to"),
        "fozl": joined("_lpu_fozl"),
        "region": joined("_lpu_region"),
        "vmp": joined("_lpu_vmp"),
        "age_category": joined("_lpu_age"),
        "name_full": "\n".join(name_full) if multi else name_full[0],
        "name_short": "\n".join(name_short) if multi else name_short[0],
        "address_list": "\n".join(address) if multi else address[0],
    }


def infer_cities_from_sheet_name(
    sheet_name: str,
    index: "LpuIndex",
    cfg: dict[str, Any] | None = None,
) -> list[str]:
    """Города из названия листа («1 Москва», «4 Владив», «ЛПУ Москва_СПБ»).

    Универсально: токен листа должен быть точным городом, его однозначным
    началом (>=3 букв), отдельным словом составного названия («санкт петербург»
    ← «петербург»), инициалами слов города («нн» → нижний новгород) или
    однозначной аббревиатурой-подпоследовательностью («мск» → москва).
    Неоднозначные обрезки («Кра» → Краснодар/Красноярск) не угадываем.
    """
    import re as _re

    raw = (sheet_name or "").lower().replace("ё", "е")
    tokens = [t for t in _re.split(r"[^0-9a-zа-я]+", raw) if len(t) >= 2]
    if not tokens:
        return []
    cities = index.city_names()
    found: list[str] = []

    def add(value: str) -> None:
        norm = normalize_name(value, remove_stop_words=False)
        if norm and norm not in found:
            found.append(norm)

    def abbreviation_matches(tok: str) -> set[str]:
        out: set[str] = set()
        for c in cities:
            words = [w for w in c.split() if w]
            if not words:
                continue
            if tok == "".join(w[0] for w in words):
                out.add(c)
                continue
            joined = c.replace(" ", "")
            pos = 0
            for ch in tok:
                pos = joined.find(ch, pos)
                if pos < 0:
                    break
                pos += 1
            else:
                out.add(c)
        return out

    for tok in tokens:
        if len(tok) >= 3:
            matches = {c for c in cities if c == tok or c.startswith(tok)}
            if not matches and len(tok) >= 4:
                matches = {c for c in cities if tok in c.split()}
            if len(matches) == 1:
                add(next(iter(matches)))
                continue
        if len(tok) <= 3:
            matches = abbreviation_matches(tok)
            if len(matches) == 1:
                add(next(iter(matches)))
    return found


def cities_mentioned_in_text(
    text: str,
    index: "LpuIndex",
) -> list[str]:
    """Города справочника, явно упомянутые в тексте адреса.

    Ловит «Новгород Великий» при справочном «великий новгород» (порядок слов
    не важен) и отсекает обрезанные варианты вроде «Новгородская» (нужно
    отдельное слово). Составные названия идут раньше одиночных.
    """
    words = {
        w
        for w in _re.split(r"[^0-9a-zа-я]+", (text or "").lower().replace("ё", "е"))
        if w
    }
    if not words:
        return []
    found: list[str] = []
    for city in index.city_names():
        parts = city.split()
        if not parts or len(parts) > 3:
            continue
        if all(p in words for p in parts):
            found.append(city)
    found.sort(key=lambda c: (-len(c.split()), -len(c)))
    return found


def _canonical_city(value: str, index: "LpuIndex") -> str:
    """Справочное имя города, если значение похоже на город справочника."""
    norm = normalize_name(value, remove_stop_words=False)
    if not norm:
        return ""
    cities = index.city_names()
    if norm in cities:
        return norm
    parts = set(norm.split())
    for c in cities:
        if len(norm) >= 3 and c.startswith(norm):
            return c
        if set(c.split()) == parts:
            return c
    return ""


def _streets_similar(street_a: str, street_b: str) -> bool:
    if not street_a or not street_b:
        return False
    return bool(
        fuzz.token_set_ratio(street_a, street_b) >= 85
        or _streets_typo_match(street_a, street_b)
        or fuzz.partial_ratio(street_a, street_b) >= 90
        or (
            street_a.split()[-1] == street_b.split()[-1]
            and len(street_a.split()[-1]) >= 5
        )
    )


def _unknown_city_rescue_ok(
    row: pd.Series,
    query_cities: list[str],
    addr_parts: AddressParts | None,
) -> bool:
    """Запись без города в справочнике всё же относится к городу запроса.

    Либо город запроса виден в имени/адресе записи, либо совпали улица+дом
    (новый или старый адрес записи).
    """
    blob = (
        str(row.get("_name_norm") or "")
        + " "
        + str(row.get("_lpu_address") or "").lower().replace("ё", "е")
    )
    for c in query_cities:
        toks = [t for t in (c or "").split() if len(t) >= 3]
        if toks and all(t in blob for t in toks):
            return True
    if addr_parts is None:
        return False
    street_a = normalize_name(addr_parts.street or "", remove_stop_words=False)
    house_a = (addr_parts.house or "").lower()
    if not (street_a and house_a):
        return False

    def _parts_fit(parts: AddressParts, house_b: str) -> bool:
        street_b = normalize_name(parts.street or "", remove_stop_words=False)
        return bool(
            street_b
            and house_b
            and _houses_equal(house_a, house_b.lower())
            and _streets_similar(street_a, street_b)
        )

    parts_new = _parse_parts(str(row.get("_addr_parts_json") or ""))
    if _parts_fit(parts_new, str(row.get("_house_norm") or "")):
        return True
    parts_old = _parse_parts(str(row.get("_addr_old_parts_json") or ""))
    return _parts_fit(parts_old, parts_old.house or "")


def _filter_ranked_by_city(
    ranked: list[tuple[float, int, str, bool]],
    index: "LpuIndex",
    query_cities: list[str],
    cfg: dict[str, Any],
    name_norm: str = "",
    addr_parts: AddressParts | None = None,
) -> list[tuple[float, int, str, bool]]:
    """Другой город не подходит: оставляем только города листа или соседний регион.

    Записи с неизвестным городом остаются, только если нет ни одного кандидата
    с подтверждённым городом, либо название почти дословно совпало с заданием
    (у записи в справочнике просто не заполнен город).
    """
    if not query_cities:
        return ranked
    near = _region_near_set(cfg)
    q_prefixes: set[str] = set()
    for c in query_cities:
        q_prefixes |= index.city_region_prefixes(c)
    rescue_min = float((cfg.get("thresholds") or {}).get("city_unknown_name_rescue", 97))
    known: list[tuple[float, int, str, bool]] = []
    unknown: list[tuple[float, int, str, bool]] = []
    rescued: set[int] = set()
    for item in ranked:
        row = index.records[item[1]]
        city_b = str(row.get("_city_norm") or "").strip()
        if not city_b:
            unknown.append(item)
            nb = str(row.get("_name_norm") or "")
            if (
                name_norm
                and nb
                and float(fuzz.token_set_ratio(name_norm, nb)) >= rescue_min
                and _unknown_city_rescue_ok(row, query_cities, addr_parts)
            ):
                rescued.add(item[1])
            continue
        if any(city_b == c or c in city_b or city_b in c for c in query_cities):
            known.append(item)
            continue
        # город запроса в названии записи («Клиника Медиум г Терек» при адресе
        # в соседнем Нижнем Череке) подтверждает филиал, как и в _collapse_org_families
        nb_toks = set(str(row.get("_name_norm") or "").split())
        if nb_toks and any(
            all(
                t in nb_toks
                for t in normalize_name(c or "", remove_stop_words=False).split()
            )
            for c in query_cities
        ):
            known.append(item)
            continue
        pref = str(row.get("_lpu_code") or "").strip()[:2]
        if pref and any(frozenset((pref, qp)) in near for qp in q_prefixes):
            known.append(item)
    if not known:
        return unknown
    keep = {item[1] for item in known} | rescued
    return [item for item in ranked if item[1] in keep]


def _promote_strong_name(
    ranked: list[tuple[float, int, str, bool]],
    rows: list[dict[str, Any]],
    name_norm: str,
    addr_parts: AddressParts,
    cfg: dict[str, Any],
) -> list[tuple[float, int, str, bool]]:
    """Имя организации важнее адреса, как у Mainslab.

    Если лидер набрал score точным адресом при чужом имени (сосед в том же
    здании), а рядом есть кандидат с почти дословным именем на той же
    улице/доме — поднимаем его. Не двигаем АКТИВ ради ликвидированной записи.
    """
    if len(ranked) < 2 or not name_norm:
        return ranked
    thr = cfg.get("thresholds") or {}
    org_min = float(thr.get("org_name_min", 88))
    margin = float(thr.get("name_promotion_margin", 15))

    def _name_sc(idx: int) -> float:
        nb = str(rows[idx].get("_name_norm") or "")
        if not nb:
            return 0.0
        return float(
            max(
                fuzz.token_set_ratio(name_norm, nb),
                fuzz.partial_ratio(name_norm, nb) * 0.95,
            )
        )

    sc0, idx0 = ranked[0][0], ranked[0][1]
    if _name_sc(idx0) >= org_min:
        return ranked
    comment0 = ranked[0][2] or ""
    if "Точный адрес" in comment0 and (
        "Бренд совпал" in comment0 or "Ключевые токены имени покрыты" in comment0
    ):
        return ranked
    top_active = str(rows[idx0].get("_lpu_status") or "").strip().upper() == "АКТИВ"
    street_a = normalize_name(addr_parts.street or "", remove_stop_words=False)
    house_a = (addr_parts.house or "").lower()
    best: tuple[float, int, str, bool] | None = None
    for item in ranked[1:12]:
        sc, idx = item[0], item[1]
        if sc < sc0 - margin:
            continue
        if top_active and str(rows[idx].get("_lpu_status") or "").strip().upper() != "АКТИВ":
            continue
        if _name_sc(idx) < org_min:
            continue
        parts_b = _parse_parts(str(rows[idx].get("_addr_parts_json") or ""))
        street_b = normalize_name(parts_b.street or "", remove_stop_words=False)
        house_b = str(rows[idx].get("_house_norm") or "")
        same_street = bool(
            street_a
            and street_b
            and (
                fuzz.token_set_ratio(street_a, street_b) >= 85
                or _streets_typo_match(street_a, street_b)
                or fuzz.partial_ratio(street_a, street_b) >= 90
            )
        )
        same_house = bool(house_a and house_b and _houses_equal(house_a, house_b))
        if not (same_street or same_house):
            continue
        if best is None or sc > best[0]:
            best = item
    if best is None:
        # дословное имя организации — сильнее адреса: в задании часто указан
        # фактический адрес филиала, которого нет в справочнике.
        # «Дословное» — без собственных значимых слов сверх имени и адреса
        # задания: «…клиническая больница» ≠ «…клиническая офтальмологическая
        # больница» (token_set видит подмножество токенов и даёт 100).
        exact_min = float(thr.get("name_promotion_exact", 97))
        exact_margin = float(thr.get("name_promotion_exact_margin", 35))
        q_anchors = _name_anchors(name_norm)
        addr_blob = normalize_name(
            " ".join(
                x
                for x in (
                    str(addr_parts.city or ""),
                    str(addr_parts.street or ""),
                    str(addr_parts.house or ""),
                )
                if x
            ),
            remove_stop_words=False,
        )
        addr_toks = set(addr_blob.split())
        for item in ranked[1:12]:
            sc, idx = item[0], item[1]
            if sc < sc0 - exact_margin:
                continue
            if top_active and str(rows[idx].get("_lpu_status") or "").strip().upper() != "АКТИВ":
                continue
            if _name_sc(idx) < exact_min:
                continue
            nb = str(rows[idx].get("_name_norm") or "")
            # сверяем короткое имя записи: полное раскрывает аббревиатуру
            nb_short = normalize_name(
                str(rows[idx].get("_lpu_name") or ""), remove_stop_words=False
            )
            guard_name = nb_short or nb
            if q_anchors and _name_anchors(guard_name) - q_anchors - addr_toks:
                continue
            if best is None or sc > best[0]:
                best = item
    if best is None:
        return ranked
    return [best] + [it for it in ranked if it is not best]


def _row_addr_hit(row: pd.Series, addr_parts: AddressParts | None) -> int:
    """Улица и дом записи совпадают с запросом (тайбрейк при равном score)."""
    if addr_parts is None:
        return 0
    street_a = normalize_name(addr_parts.street or "", remove_stop_words=False)
    if not street_a:
        return 0
    street_b = str(row.get("_street_norm") or "")
    house_b = str(row.get("_house_norm") or "")
    if not street_b:
        old = _parse_parts(str(row.get("_addr_old_parts_json") or ""))
        street_b = normalize_name(old.street or "", remove_stop_words=False)
        if not house_b:
            house_b = (old.house or "").lower()
    if not street_b:
        return 0
    if not (
        fuzz.token_set_ratio(street_a, street_b) >= 85
        or _streets_typo_match(street_a, street_b)
        or fuzz.partial_ratio(street_a, street_b) >= 90
    ):
        return 0
    if addr_parts.house and house_b:
        return 1 if _houses_equal(addr_parts.house, house_b) else 0
    return 1


def _rank_key(
    item: tuple[float, int, str, bool],
    rows: list[dict[str, Any]],
    name_norm: str = "",
    addr_parts: AddressParts | None = None,
) -> tuple:
    """Выше score; АКТИВ раньше резерва; адрес запроса; точнее имя; без обёртки; рейтинг."""
    sc, idx, _, _ = item
    row = rows[idx]
    nb = str(row.get("_name_norm") or "")
    # nb склеен из name+full+short: сырой ratio наказывает запись с полным
    # названием за «лишние» слова. При равном score имя должно выигрывать
    # по покрытию токенов запроса (ВМКЦ ФМБА vs сосед по дому).
    prec = (
        float(
            max(
                fuzz.ratio(name_norm, nb),
                fuzz.token_set_ratio(name_norm, nb),
                fuzz.token_sort_ratio(name_norm, nb),
            )
        )
        if name_norm and nb
        else 0.0
    )
    raw = str(row.get("_lpu_name") or "").lower()
    not_wrap = (
        0
        if any(x in raw for x in ("сеть ", "ссмц", "пет-технолоджи", "пэт-технолоджи"))
        else 1
    )
    # короче имя при той же точности — ближе к запросу
    brevity = -len(raw)
    status = str(row.get("_lpu_status") or "").strip().upper()
    if status == "АКТИВ":
        status_pri = 5
    elif status == "ДОП.БАЗА":
        status_pri = 4
    elif status == "РЕЗЕРВ":
        status_pri = 3
    elif status == "РЕЗЕРВ ПЕРЕЗАКЛЮЧЕНИЕ":
        status_pri = 2
    elif status == "РЕЗЕРВ НЕ РАБОТАЕМ":
        status_pri = 1
    else:
        status_pri = 0
    rating = str(row.get("_lpu_rating") or "").strip().upper()
    if "СУПЕР" in rating:
        rating_pri = 3
    elif "ВИП" in rating or "VIP" in rating:
        rating_pri = 2
    else:
        rating_pri = 1
    code = str(row.get("_lpu_code") or "").strip().upper()
    is_base = 1 if code and not __import__("re").search(r"-.+$", code) else 0
    # лишние значимые слова имени сверх запроса и адреса: при равенстве score
    # запись без «своего» лишнего слова ближе к запросу (Тонус+ vs Тонус КРОХА)
    extra_pen = 0
    if name_norm:
        q_toks = set(name_norm.split())
        addr_toks: set[str] = set()
        if addr_parts is not None:
            addr_blob = normalize_name(
                " ".join(x for x in (addr_parts.city, addr_parts.street) if x),
                remove_stop_words=False,
            )
            addr_toks = set(addr_blob.split())
        # топонимы и служебные слова адреса в имени филиала — не «лишние» слова
        own_addr = " ".join(
            x
            for x in (
                str(row.get("_lpu_address") or ""),
                str(row.get("_lpu_address_old") or ""),
            )
            if x
        )
        if own_addr:
            addr_toks |= set(
                normalize_name(own_addr, remove_stop_words=False).split()
            )
        addr_toks |= _LOCATION_WORD_TOKENS
        row_name = normalize_name(str(row.get("_lpu_name") or ""))
        row_toks = set(row_name.split())
        extra_toks = {
            t for t in row_toks if len(t) >= 4 and t not in q_toks and t not in addr_toks
        }
        extra_pen = -len(extra_toks)
        # запрос с номером ЛПУ: запись с другим номером — не та точка
        q_nums = set(_re.findall(r"\d+", name_norm))
        if q_nums:
            row_nums = set(_re.findall(r"\d+", row_name))
            if not (q_nums & row_nums):
                extra_pen -= 3
    name_l = str(row.get("_lpu_name") or "").lower()
    not_premium = 0 if "премиум" in name_l or "premium" in name_l else 1
    has_code = 1 if code else 0
    has_id = 1 if str(row.get("_lpu_list_no") or "").strip() else 0
    try:
        list_no = -int(str(row.get("_lpu_list_no") or "0").strip() or "0")
    except ValueError:
        list_no = 0
    addr_hit = _row_addr_hit(row, addr_parts)
    return (
        sc,
        status_pri,
        addr_hit,
        extra_pen,
        prec,
        not_wrap,
        rating_pri,
        not_premium,
        is_base,
        has_code,
        has_id,
        brevity,
        list_no,
    )


def _collapse_org_families(
    ranked: list[tuple[float, int, str, bool]],
    rows: list[dict[str, Any]],
    addr_parts: AddressParts,
    name_norm: str,
    cfg: dict[str, Any],
) -> list[tuple[float, int, str, bool]]:
    """
    Как Mainslab: филиалы одной организации (19ПК00043 / 19ПК00043-1) —
    оставляем лучший по адресу; если адрес нигде не сел — головной код без -N.

    Важно: не подменять явного лидера по score слабым филиалом с чуть
    лучшим «адресным» эвристическим баллом (баг Целитель 05ПК00009).
    """
    from collections import OrderedDict

    families: OrderedDict[str, list[tuple[float, int, str, bool]]] = OrderedDict()
    for item in ranked:
        sc, idx, c, old = item
        code = str(rows[idx].get("_lpu_code") or "").strip().upper()
        fam = _code_family(code, cfg) if code else f"__idx_{idx}"
        families.setdefault(fam, []).append(item)

    def _addr_fit(idx: int) -> float:
        row = rows[idx]
        city_b = str(row.get("_city_norm") or "").strip()
        city_a = normalize_name(addr_parts.city or "", remove_stop_words=False)
        # филиал в другом городе — не «точный адрес» этой семьи (Фокино vs Арсеньев)
        if city_a and city_b and not (
            city_a == city_b or city_a in city_b or city_b in city_a
        ):
            return -1.0
        # город запроса подтверждён именем/адресом филиала (ЗАТО Фокино)
        if city_a:
            city_toks = city_a.split()
            nb_toks = set(str(row.get("_name_norm") or "").split())
            if all(t in nb_toks for t in city_toks):
                asc_city = 40.0
            else:
                addr_b_raw = str(row.get("_lpu_address") or "").lower().replace("ё", "е")
                asc_city = 20.0 if all(t in addr_b_raw for t in city_toks) else 0.0
        else:
            asc_city = 0.0
        parts = _parse_parts(str(row.get("_addr_parts_json") or ""))
        addr_a = (addr_parts.normalized or addr_parts.raw or "").lower()
        addr_b = (parts.normalized or parts.raw or "").lower()
        if addr_a and addr_b:
            asc = float(fuzz.token_sort_ratio(addr_a, addr_b))
        else:
            asc = 0.0
        asc += asc_city
        house_a = (addr_parts.house or "").lower()
        house_b = str(row.get("_house_norm") or "").lower()
        street_a = normalize_name(addr_parts.street or "", remove_stop_words=False)
        street_b = str(row.get("_street_norm") or "")
        if not street_b:
            # у филиала улица бывает только в старом адресе (новый — «город, индекс»)
            old_parts = _parse_parts(str(row.get("_addr_old_parts_json") or ""))
            if old_parts.street:
                street_b = normalize_name(
                    old_parts.street, remove_stop_words=False
                )
                if not house_b:
                    house_b = (old_parts.house or "").lower()
        if street_a and street_b:
            if (
                fuzz.token_set_ratio(street_a, street_b) >= 85
                or _streets_typo_match(street_a, street_b)
                or fuzz.partial_ratio(street_a, street_b) >= 90
            ):
                asc += 30
            elif fuzz.partial_ratio(street_a, street_b) >= 70:
                asc += 12
        if house_a and house_b and _houses_equal(house_a, house_b):
            asc += 25
        # суффикс кода vs имя запроса
        asc += (
            _code_suffix_bonus(name_norm, str(row.get("_lpu_code") or ""), {}, cfg) * 1.5
        )
        # точность имени внутри семьи
        nb = str(row.get("_name_norm") or "")
        if name_norm and nb:
            asc += float(fuzz.ratio(name_norm, nb)) * 0.15
            # двустороннее покрытие токенов: филиал, чьё имя целиком
            # повторяет запрос («на Достоевского»), важнее головной записи,
            # чьё имя — только подмножество запроса
            q_toks = set(name_norm.split())
            c_toks = set(nb.split())
            if q_toks and c_toks:
                asc += 20.0 * len(q_toks & c_toks) / len(q_toks | c_toks)
            # город из адреса в имени филиала («ЗАТО Фокино») — та самая точка
            if city_a and all(t in c_toks for t in city_a.split()):
                asc += 25
        # VIP/премиум-подразделение той же точки не вместо основной записи,
        # если запрос это отделение не запрашивает
        raw_name = str(row.get("_lpu_name") or "").lower()
        marks = ("vip", "вип", "премиум", "premium")
        q_low = (name_norm or "").lower()
        if any(x in raw_name for x in marks) and not any(x in q_low for x in marks):
            asc -= 25
        return asc

    def _is_base_code(idx: int) -> int:
        code = str(rows[idx].get("_lpu_code") or "").strip()
        return 1 if code and "-" not in code else 0

    out: list[tuple[float, int, str, bool]] = []
    near_pairs: list[tuple[tuple[float, int, str, bool], tuple[float, int, str, bool] | None]] = []
    for fam, items in families.items():
        if len(items) == 1:
            out.append(items[0])
            continue
        fam_max = max(it[0] for it in items)
        # кандидаты не ниже лидера семьи на 10 пунктов
        pool = [it for it in items if it[0] >= fam_max - 10.0]
        if not pool:
            pool = items
        def _pick_key(item: tuple[float, int, str, bool]) -> tuple:
            street_q = normalize_name(
                addr_parts.street or "", remove_stop_words=False
            )
            rk = _rank_key(item, rows, name_norm, addr_parts)
            if street_q:
                return (
                    item[0],
                    _addr_fit(item[1]),
                    _is_base_code(item[1]),
                    rk,
                )
            return (
                item[0],
                rk,
                _addr_fit(item[1]),
                _is_base_code(item[1]),
            )

        best = max(pool, key=_pick_key)
        # точный street+house у филиала с чуть меньшим score — можно взять его
        leader = max(items, key=lambda it: it[0])
        best_fit = _addr_fit(best[1])
        leader_fit = _addr_fit(leader[1])
        street_a = normalize_name(addr_parts.street or "", remove_stop_words=False)
        if (
            best[0] < fam_max - 3
            and street_a
            and best_fit >= 80
            and best_fit >= leader_fit + 25
        ):
            chosen = best
        else:
            # иначе — лучший score в пуле с учётом адреса
            chosen = max(pool, key=_pick_key)
        out.append(chosen)
        # Ветка той же семьи с почти равным score — взаимозаменяемый код:
        # голова и филиал неразличимы, оба должны попасть в «Много вариантов».
        gap_lim = float((cfg.get("thresholds") or {}).get("top_gap", 5))
        chosen_code = str(rows[chosen[1]].get("_lpu_code") or "").strip().upper()
        near = [
            it
            for it in items
            if it is not chosen
            and 0 <= chosen[0] - it[0] < gap_lim
            and str(rows[it[1]].get("_lpu_code") or "").strip().upper() != chosen_code
        ]
        near_item = max(near, key=lambda it: (it[0], _addr_fit(it[1]))) if near else None
        if near_item is not None:
            out.append(near_item)
        near_pairs.append((chosen, near_item))
    out.sort(
        key=lambda item: _rank_key(item, rows, name_norm, addr_parts), reverse=True
    )
    # near-ветка остаётся после выбранной записи (первый код не подменяется)
    for chosen, near_item in near_pairs:
        if near_item is None:
            continue
        try:
            out.remove(near_item)
            out.insert(out.index(chosen) + 1, near_item)
        except ValueError:
            pass
    return out


def _name_anchors(
    name_norm: str, generic: set[str] | frozenset[str] = frozenset()
) -> set[str]:
    """Значимые токены имени: общеотраслевые слова приходят из справочника."""
    return {
        t
        for t in (name_norm or "").split()
        if len(t) >= 4 and t not in generic
    }


def _exact_name_and_place(
    comment: str,
    name_norm: str,
    row: pd.Series,
    addr_parts: AddressParts | None = None,
    generic: set[str] | frozenset[str] = frozenset(),
) -> bool:
    """Имя и улица+дом совпали — чужие ЛПУ не должны давать MULTI."""
    text = comment or ""
    if "Точный адрес" not in text and "Точный старый адрес" not in text:
        return False
    anchors = _name_anchors(name_norm)
    if not anchors:
        return False
    nb = str(row.get("_name_norm") or "")
    nb_tokens = set(nb.split())
    hit = anchors & nb_tokens
    if not (hit and len(hit) / len(anchors) >= 0.5):
        return False
    # «свои» слова сверх запроса: адрес из задания (в т.ч. склеенный в имя) — не
    # различие; «стоматологическая»/«офтальмологическая» — различие организации
    extra = _name_anchors(nb, generic) - anchors
    if addr_parts is not None:
        addr_blob = normalize_name(
            " ".join(
                x
                for x in (
                    str(addr_parts.city or ""),
                    str(addr_parts.street or ""),
                    str(addr_parts.house or ""),
                )
                if x
            ),
            remove_stop_words=False,
        )
        extra -= set(addr_blob.split())
    return not extra


def _exact_match_place(
    comment: str,
    name_norm: str,
    row: pd.Series,
    addr_parts: AddressParts | None = None,
    generic: set[str] | frozenset[str] = frozenset(),
) -> bool:
    """Точный адрес и узнаваемое имя/бренд — совпадение однозначно."""
    text = comment or ""
    if "Точный адрес" not in text and "Точный старый адрес" not in text:
        return False
    if "Другой бренд" in text or "Бренд запроса не найден" in text:
        return False
    if _exact_name_and_place(comment, name_norm, row, addr_parts, generic):
        return True
    anchors = {
        t for t in _name_anchors(name_norm, generic) if t not in _ORG_FORM_TOKENS
    }
    if not anchors:
        anchors = {t for t in _name_anchors(name_norm) if t not in _ORG_FORM_TOKENS}
    nb_tokens = set(str(row.get("_name_norm") or "").split())
    if "№ поликлиники" in text:
        return True
    if "Бренд совпал" in text and any(t in nb_tokens for t in anchors):
        return True
    if not anchors:
        return False
    hit = anchors & nb_tokens
    return bool(hit) and len(hit) / len(anchors) >= 0.5


def _same_place(row_a: pd.Series, row_b: pd.Series) -> bool:
    """Один и тот же город, улица и дом (пустые поля не считаются)."""
    city = str(row_a.get("_city_norm") or "").strip()
    street = str(row_a.get("_street_norm") or "").strip()
    house = str(row_a.get("_house_norm") or "").strip()
    if not city or not street or not house:
        return False
    return (
        str(row_b.get("_city_norm") or "").strip() == city
        and str(row_b.get("_street_norm") or "").strip() == street
        and str(row_b.get("_house_norm") or "").strip() == house
    )


def _alternatives_same_name(
    ranked_rest: list[tuple[float, int, str, bool]],
    index: LpuIndex,
    name_norm: str,
    generic: set[str] | frozenset[str] = frozenset(),
) -> list[str]:
    """Альтернативы только с тем же значимым именем (филиалы сети), не чужие клиники."""
    anchors = _name_anchors(name_norm, generic)
    if not anchors:
        return []
    out: list[str] = []
    for sc, idx, _, _ in ranked_rest:
        r = index.records[idx]
        nb = set(str(r.get("_name_norm") or "").split())
        if not (anchors & nb):
            continue
        code_a = str(r.get("_lpu_code") or "").strip()
        name_a = str(r.get("_lpu_name") or "").strip()
        out.append(f"{name_a} [{code_a}, {sc:.0f}%]" if code_a else f"{name_a} [{sc:.0f}%]")
    return out


def _same_address_sibling_codes(
    index: LpuIndex,
    best_idx: int,
    best_code: str,
    cfg: dict[str, Any] | None = None,
) -> list[str]:
    """Коды других активных записей той же семьи по тому же адресу."""
    fam = _code_family(best_code, cfg)
    if not fam or not best_code:
        return []
    best = index.records[best_idx]
    city_b = str(best.get("_city_norm") or "").strip()
    street_b = str(best.get("_street_norm") or "").strip()
    house_b = str(best.get("_house_norm") or "").strip()
    if not city_b or not street_b:
        return []
    out: list[str] = []
    best_u = best_code.strip().upper().replace("–", "-")
    for idx in index.family_index.get(fam, ()):
        if idx == best_idx:
            continue
        r = index.records[idx]
        if str(r.get("_lpu_status") or "").strip().upper() != "АКТИВ":
            continue
        if (
            str(r.get("_city_norm") or "").strip() != city_b
            or str(r.get("_street_norm") or "").strip() != street_b
            or str(r.get("_house_norm") or "").strip() != house_b
        ):
            continue
        c = str(r.get("_lpu_code") or "").strip()
        cu = c.upper().replace("–", "-")
        if not c or cu == best_u:
            continue
        if any(cu == x.upper().replace("–", "-") for x in out):
            continue
        out.append(c)

    # дубли справочника из других семей: тот же адрес и родственное название —
    # взаимозаменяемый код (та же логика, что codes_same_location в метриках)
    best_u = best_code.strip().upper().replace("–", "-")
    best_name = index.code_names.get(best_u, "")
    seen = {x.upper().replace("–", "-") for x in out} | {best_u}
    for loc in index.code_locations.get(best_u) or ():
        for c3, b3 in index.loc_codes.get(loc[:3], ()):
            if c3 in seen:
                continue
            if loc[3] and b3 and loc[3] != b3:
                continue
            if index.code_status.get(c3, "") != "АКТИВ":
                continue
            if not index._names_related(best_name, index.code_names.get(c3, "")):
                continue
            out.append(c3)
            seen.add(c3)
    return out


def match_one(
    name: str,
    address: str,
    city: str,
    inn: str,
    ogrn: str,
    code: str,
    index: LpuIndex,
    normalizer: AddressNormalizer,
    cfg: dict[str, Any] | None = None,
    row_empty: bool = False,
    name_norm: str | None = None,
    addr_parts: AddressParts | None = None,
    query_vmp: str = "",
    city_list: list[str] | None = None,
) -> MatchResult:
    cfg = dict(cfg or load_matching_config())
    cfg["_lpu_index"] = index
    if query_vmp:
        cfg["_query_vmp"] = query_vmp
    thr = cfg.get("thresholds", {})
    found_min = float(thr.get("found_min", 85))
    review_min = float(thr.get("review_min", 65))
    top_gap = float(thr.get("top_gap", 5))
    top_k = int(cfg.get("candidate_top_k", 40))

    # ИНН / ОГРН / код / № списка в поиске не участвуют — только имя и адрес
    _ = (inn, ogrn, code)
    if row_empty or (not name.strip() and not address.strip()):
        return MatchResult(status=STATUS_NO_DATA, confidence=0.0, comment="Пустая строка")

    if name_norm is None:
        name_norm = normalize_name(name)
    if addr_parts is None:
        addr_parts = normalizer.normalize_address(address)

    # колонка «имя+адрес» / улица в имени + метро в адресе (дети 2.11)
    from src.normalize import coalesce_name_address

    name2, address2 = coalesce_name_address(name, address)
    if name2 != name or address2 != address:
        name, address = name2, address2
        name_norm = normalize_name(name) if name else ""
        addr_parts = normalizer.normalize_address(address)

    # город: приоритет — адрес задания, затем колонка, затем название листа.
    # Колонка бывает ошибочной («Владивосток» при адресе в Фокино), поэтому
    # адресный город вытесняет колонку, а нижние источники остаются вариантами.
    explicit_city = str(city or "").strip()
    parsed_city = str(addr_parts.city) if addr_parts is not None else ""
    addr_cities = cities_mentioned_in_text(address, index)
    if parsed_city.strip():
        canon = _canonical_city(parsed_city, index)
        pnorm = canon or normalize_name(parsed_city, remove_stop_words=False)
        addr_words = set(
            _re.split(r"[^0-9a-zа-я]+", address.lower().replace("ё", "е"))
        )
        # мусорный парс («убкина ул») не должен вытеснять колонку
        trusted = bool(canon) or (
            len(pnorm.split()) == 1 and pnorm in addr_words
        )
        if trusted and pnorm and pnorm not in addr_cities:
            addr_cities.insert(0, pnorm)
    col_norm = (
        _canonical_city(explicit_city, index)
        or normalize_name(explicit_city, remove_stop_words=False)
        if explicit_city
        else ""
    )
    sheet_norms: list[str] = []
    for c in city_list or []:
        cn = _canonical_city(str(c), index) or normalize_name(
            str(c), remove_stop_words=False
        )
        if cn and cn not in sheet_norms:
            sheet_norms.append(cn)

    city_options: list[tuple[str, str]] = []
    fallback_norms: list[str] = []

    def _add_city(value: str, target: list[tuple[str, str]]) -> None:
        canon = _canonical_city(value, index) if value.strip() else ""
        norm = canon or normalize_name(value, remove_stop_words=False)
        if norm and all(norm != n for _, n in target):
            target.append((canon or value.strip(), norm))

    for c in addr_cities:
        _add_city(c, city_options)
    if city_options:
        for c in ([col_norm] if col_norm else []) + sheet_norms:
            if c and all(not (c == q or c in q or q in c) for _, q in city_options):
                if c not in fallback_norms:
                    fallback_norms.append(c)
    elif col_norm:
        _add_city(explicit_city, city_options)
    elif sheet_norms:
        for c in city_list or []:
            _add_city(str(c), city_options)
    else:
        for c in cities_mentioned_in_text(name, index):
            _add_city(c, city_options)
        if not city_options and parsed_city.strip():
            norm = normalize_name(parsed_city, remove_stop_words=False)
            if norm:
                city_options = [("", norm)]
    query_cities = [norm for _, norm in city_options]
    # при нескольких городах не даём городской бонус/гард одному из них
    score_city = city_options[0][0] if len(city_options) == 1 else ""

    # shortlist: организация → адрес; имена добавляем всегда, адресные
    # совпадения не должны вытеснять дословную организацию из top_k
    cand = index.candidates_for(name_norm, addr_parts, top_k=top_k)
    if name_norm:
        extra = index.candidates_for(name_norm, None, top_k=top_k)
        cand = list(dict.fromkeys(cand + extra))
    # редкие различимые токены запроса — докинуть в shortlist все вхождения
    # (порог частоты и «общие» слова считаются по самому справочнику)
    name_toks = {t for t in (name_norm or "").split() if index._token_ok(t)}
    for kw in name_toks - index.generic_tokens:
        if not (2 <= index.token_docs.get(kw, 0) <= index.common_min):
            continue
        for idx in index.name_index.get(kw, ()):
            if idx not in cand:
                cand.append(idx)
        for tok, idxs in index.name_index.items():
            if tok.startswith(kw) and tok != kw:
                for idx in idxs:
                    if idx not in cand:
                        cand.append(idx)
            if len(cand) >= top_k + 120:
                break
    # токен запроса, которого нет в индексе (опечатка/склейка): 4-граммы
    for kw in list(name_toks):
        if len(kw) < 4 or kw in index.name_index:
            continue
        for g in _char_ngrams(kw, 4):
            for idx in index.ngram_index.get(g, ()):
                if idx not in cand:
                    cand.append(idx)
        if len(cand) >= top_k + 160:
            break
    # Поликлиника №N (+ УДП)
    import re as _re_inj

    m_pol = _re_inj.search(r"поликлиник\w*\s*(?:num)?(\d+)", name_norm or "")
    if m_pol:
        num = m_pol.group(1)
        for tok, idxs in index.name_index.items():
            if tok.startswith("поликлиник") or tok == f"num{num}" or tok == num:
                for idx in idxs:
                    nb = str(index.records[idx].get("_name_norm") or "")
                    if f"num{num}" in nb or (
                        "поликлиник" in nb and num in nb
                    ):
                        if idx not in cand:
                            cand.append(idx)
            if len(cand) >= top_k + 180:
                break
    if "удп" in (name_norm or ""):
        for idx in index.name_index.get("удп", ()):
            if idx not in cand:
                cand.append(idx)
    # дом из запроса — обязательно в shortlist (важно для строк «только адрес»)
    if addr_parts and addr_parts.house:
        house = str(addr_parts.house).strip().lower()
        street_toks: set[str] = set()
        if addr_parts.street:
            street_toks = {
                t
                for t in normalize_name(addr_parts.street, remove_stop_words=False).split()
                if len(t) >= 3
            }

        def _street_overlap(i: int) -> int:
            st = str(index.records[i].get("_street_norm") or "")
            st_toks = set(st.split())
            if not street_toks or not st_toks:
                return 0
            hit = len(street_toks & st_toks)
            if hit:
                return hit + 10
            # «севастопо» ⊂ «севастопольский»
            for a in street_toks:
                if len(a) < 4:
                    continue
                for b in st_toks:
                    if a in b or b in a:
                        return 5
            return 0

        house_hits = list(index.house_index.get(house, ()))
        # сначала дома на той же улице, иначе top_k забивают чужие «д.2»
        house_hits.sort(key=_street_overlap, reverse=True)
        priority = [i for i in house_hits if _street_overlap(i) > 0]
        rest = [i for i in house_hits if _street_overlap(i) == 0]
        for idx in priority:
            if idx not in cand:
                cand.append(idx)
        for idx in rest:
            if idx not in cand:
                cand.append(idx)
            if len(cand) >= top_k + 40:
                break

    # город из адресной части: локальные ЛПУ не должны проигрывать shortlist
    # крупным сетям чужих городов (Иркутск вместо Нижнеудинска)
    addr_city_norm = (
        normalize_name(addr_parts.city, remove_stop_words=False)
        if addr_parts is not None and addr_parts.city
        else ""
    )
    if addr_city_norm:
        for idx in index.candidates_in_city(name_norm, addr_city_norm, top_k=top_k):
            if idx not in cand:
                cand.append(idx)

    if not cand and (name_norm or (addr_parts and addr_parts.street)):
        return MatchResult(
            status=STATUS_NOT_FOUND,
            confidence=0.0,
            comment="Нет кандидатов для сравнения",
        )

    scored: list[tuple[float, int, str, bool]] = []
    for idx in cand:
        row = index.records[idx]
        sc, comment = score_pair(name_norm, addr_parts, score_city, row, cfg, use_old_address=False)
        scored.append((sc, idx, comment, False))
        # старый адрес — только если новый дал слабо
        if sc < found_min and str(row.get("_lpu_address_old") or ""):
            # старый адрес только при осмысленной улице в запросе (иначе ложные «пр-кт, д.6»)
            street_q = (addr_parts.street or "").strip()
            if len(street_q) >= 4:
                sc2, comment2 = score_pair(
                    name_norm, addr_parts, score_city, row, cfg, use_old_address=True
                )
                if sc2 > sc + 2:
                    scored.append((sc2, idx, comment2, True))

    if not scored:
        return MatchResult(status=STATUS_NOT_FOUND, confidence=0.0)

    scored.sort(key=lambda x: x[0], reverse=True)
    # уникальные по idx — лучший score
    best_by_idx: dict[int, tuple[float, str, bool]] = {}
    for sc, idx, comment, is_old in scored:
        if idx not in best_by_idx or sc > best_by_idx[idx][0]:
            best_by_idx[idx] = (sc, comment, is_old)
    ranked = sorted(
        ((sc, idx, c, old) for idx, (sc, c, old) in best_by_idx.items()),
        key=lambda item: _rank_key(item, index.records, name_norm, addr_parts),
        reverse=True,
    )

    # схлопнуть дубликаты с одним кодом (оставляем лучший)
    deduped: list[tuple[float, int, str, bool]] = []
    seen_codes: set[str] = set()
    for item in ranked:
        sc, idx, c, old = item
        code_val = str(index.records[idx].get("_lpu_code") or "").strip().lower()
        if code_val:
            if code_val in seen_codes:
                continue
            seen_codes.add(code_val)
        deduped.append(item)
    ranked = deduped
    ranked_all = list(ranked)
    ranked = _collapse_org_families(ranked, index.records, addr_parts, name_norm, cfg)

    # город известен (из строки, адреса или названия листа) — чужие города не конкуренты
    if query_cities:
        ranked = _filter_ranked_by_city(
            ranked,
            index,
            query_cities,
            cfg,
            name_norm=name_norm,
            addr_parts=addr_parts,
        )
        if not ranked:
            return MatchResult(
                status=STATUS_NOT_FOUND,
                confidence=0.0,
                comment="Другой город",
            )
    # имя организации сильнее точного адреса соседа по зданию
    ranked = _promote_strong_name(ranked, index.records, name_norm, addr_parts, cfg)
    if query_cities and ranked[0][0] < review_min:
        fallback = _city_name_fallback(ranked, index, name_norm, thr)
        if fallback is not None:
            return fallback

    best_sc, best_idx, best_comment, is_old = ranked[0]
    second_sc = ranked[1][0] if len(ranked) > 1 else 0.0
    row = index.records[best_idx]
    matched_addr = (
        str(row.get("_lpu_address_old") or "")
        if is_old
        else str(row.get("_lpu_address") or "")
    )

    alt_parts: list[str] = []
    for sc, idx, _, _ in ranked[1:8]:
        if sc < review_min:
            continue
        r = index.records[idx]
        code_a = str(r.get("_lpu_code") or "").strip()
        id_a = str(r.get("_lpu_list_no") or "").strip()
        name_a = str(r.get("_lpu_name") or "").strip()
        label = name_a
        meta = []
        if id_a:
            meta.append(f"ID {id_a}")
        if code_a:
            meta.append(code_a)
        meta.append(f"{sc:.0f}%")
        if meta:
            label = f"{name_a} [{', '.join(meta)}]"
        alt_parts.append(label)

    alternatives_str = "\n".join(alt_parts)
    comment = best_comment.strip()

    gap = best_sc - second_sc
    best_code = str(row.get("_lpu_code") or "").strip()
    second_code = ""
    if len(ranked) > 1:
        second_code = str(index.records[ranked[1][1]].get("_lpu_code") or "").strip()

    status: str
    confidence = round(best_sc, 2)

    if best_sc < review_min:
        status = STATUS_NOT_FOUND
        alternatives_str = ""
    elif (
        gap < top_gap
        and second_sc >= review_min
        and second_code
        and best_code
        and second_code.lower() != best_code.lower()
    ):
        status = STATUS_MULTI if second_sc >= found_min - 5 else STATUS_REVIEW
        uniqueness_penalty = max(top_gap - gap, 0.5) * 4.0
        confidence = round(max(review_min, best_sc - uniqueness_penalty), 2)
    elif best_sc >= found_min:
        if not address.strip() and best_sc < 95:
            status = STATUS_REVIEW
            comment = (comment + " Найдено частично (мало данных адреса).").strip()
        else:
            status = STATUS_FOUND
    else:
        status = STATUS_REVIEW

    # похожие с высокой уверенностью всегда в «Альтернативы» (не только MULTI/REVIEW)
    if status in {STATUS_FOUND, STATUS_MULTI, STATUS_REVIEW} and best_sc >= found_min:
        high_alts: list[str] = []
        for sc, idx, _, _ in ranked[1:8]:
            if sc < found_min - 5:
                continue
            r = index.records[idx]
            code_a = str(r.get("_lpu_code") or "").strip()
            name_a = str(r.get("_lpu_name") or "").strip()
            high_alts.append(f"{name_a} [{code_a}, {sc:.0f}%]" if code_a else f"{name_a} [{sc:.0f}%]")
        # ветки той же семьи кодов (КДЦП / ММЦП / …) — альтернативы точки
        family_alts = _family_branch_alternatives(index, row, best_code, cfg=cfg)
        for label in family_alts:
            if label not in high_alts and label not in alt_parts:
                high_alts.append(label)
        if high_alts:
            alternatives_str = "\n".join(high_alts[:12])
        elif status == STATUS_FOUND:
            alternatives_str = ""
    elif status == STATUS_FOUND:
        alternatives_str = ""

    # точный адрес + узнаваемое имя/бренд — однозначное совпадение: один код,
    # 100%, без размывания по веткам/сиблингам/чужим семьям; резервную запись
    # не фиксируем однозначной, если рядом есть активная точка той же сети
    if (
        best_sc >= found_min
        and str(row.get("_lpu_status") or "").strip().upper() == "АКТИВ"
        and _exact_match_place(
            best_comment, name_norm, row, addr_parts, index.generic_tokens
        )
    ):
        return MatchResult(
            status=STATUS_FOUND,
            confidence=100.0,
            matched_name=str(row.get("_lpu_name") or ""),
            matched_address=matched_addr,
            comment=comment,
            alternatives=alternatives_str,
            lpu_index=best_idx,
            enrich=_enrich_from_row(row),
        )

    # Несколько семей кодов при узком gap → MULTI (как Mainslab; иначе паритет падает)
    code_override = None
    multi_rows: list[tuple[str, str]] = []
    multi_exact: set[str] = set()
    for sc, idx, com, _ in ranked[:6]:
        if sc < max(55.0, best_sc - 22):
            continue
        r = index.records[idx]
        c = str(r.get("_lpu_code") or "").strip().upper().replace("–", "-")
        st = str(r.get("_lpu_status") or "").strip().upper()
        if c and all(c != existing for existing, _ in multi_rows):
            multi_rows.append((c, st))
            if sc >= found_min and _exact_name_and_place(com, name_norm, r, addr_parts, index.generic_tokens):
                multi_exact.add(c)
    # приоритет активным: «резерв не работаем» не предлагаем рядом с активным ЛПУ,
    # кроме записи-дубля с точным именем и адресом — это та же точка (переоформление)
    if any(st == "АКТИВ" for _, st in multi_rows):
        multi_rows = [
            (c, st)
            for c, st in multi_rows
            if st != "РЕЗЕРВ НЕ РАБОТАЕМ" or c in multi_exact
        ]
    # ветки лучшей семьи: адресные попадания + головной код, если адрес запроса
    # не совпал ни с одной веткой (Mainslab берёт головную запись организации)
    fam_variants_added = False
    best_fam = _code_family(best_code, cfg)
    if best_fam and multi_rows:
        st_a = normalize_name(addr_parts.street or "", remove_stop_words=False)
        h_a = (addr_parts.house or "").lower()
        fam_codes = {c for c, _ in multi_rows}
        hit_branches: list[tuple[str, str]] = []
        base_item: tuple[str, str] | None = None

        def _street_house(r2: pd.Series) -> tuple[str, str]:
            st_b = str(r2.get("_street_norm") or "")
            h_b = str(r2.get("_house_norm") or "")
            if not st_b:
                # у филиала улица бывает только в старом адресе
                old = _parse_parts(str(r2.get("_addr_old_parts_json") or ""))
                if old.street:
                    st_b = normalize_name(old.street, remove_stop_words=False)
                    if not h_b:
                        h_b = (old.house or "").lower()
            return st_b, h_b

        def _addr_hit(st_b: str, h_b: str) -> bool:
            street_hit = bool(
                len(st_a) >= 3
                and st_b
                and (
                    fuzz.token_set_ratio(st_a, st_b) >= 85
                    or _streets_typo_match(st_a, st_b)
                    or fuzz.partial_ratio(st_a, st_b) >= 90
                )
            )
            if street_hit:
                return True
            # один и тот же дом на другой улице — не подтверждение точки
            # (д. 2/3 есть почти везде); дом важен только при похожей улице
            loose_street = bool(
                len(st_a) >= 3
                and st_b
                and fuzz.partial_ratio(st_a, st_b) >= 70
            )
            house_hit = bool(h_a and h_b and _houses_equal(h_a, h_b))
            return bool(house_hit and (loose_street or not st_a or not st_b))

        chosen_hit = _addr_hit(*_street_house(row))
        base_hit = False
        for idx2 in index.family_index.get(best_fam, ()):
            r2 = index.records[idx2]
            c2 = str(r2.get("_lpu_code") or "").strip().upper().replace("–", "-")
            if not c2:
                continue
            st2 = str(r2.get("_lpu_status") or "").strip().upper()
            if c2 == best_fam:
                base_item = (c2, st2)
            if c2 in fam_codes:
                continue
            if _addr_hit(*_street_house(r2)):
                if c2 == best_fam:
                    base_hit = True
                else:
                    hit_branches.append((c2, st2))
        # головная запись на той же точке, что и подтверждённая адресом ветка —
        # равноправный код (member-сверка принимает любой из них)
        if base_hit and base_item is not None:
            hit_branches.append(base_item)
        for item2 in hit_branches[:3]:
            multi_rows.append(item2)
            fam_codes.add(item2[0])
            fam_variants_added = True
        if not hit_branches and not chosen_hit and base_item is not None:
            # головная запись ближе к выбранной ветке, чем чужие семьи в хвосте
            multi_rows.insert(1, base_item)
            fam_variants_added = True
        # одна семья, адрес точку не подтвердил: добрать ветки по близости
        # названия (в имени филиала часто есть топоним из задания)
        if len(multi_rows) < 5:
            fams_in_rows = {_code_family(c, cfg) for c, _ in multi_rows if c}
            if fams_in_rows == {best_fam}:
                seen_codes = {c for c, _ in multi_rows}
                has_active = any(st == "АКТИВ" for _, st in multi_rows)
                allowed_cities = set(query_cities)
                best_city = str(row.get("_city_norm") or "").strip()
                if best_city:
                    allowed_cities.add(best_city)
                candidates: list[tuple[float, str, str]] = []
                for idx2 in index.family_index.get(best_fam, ()):
                    r2 = index.records[idx2]
                    c2 = str(r2.get("_lpu_code") or "").strip().upper().replace("–", "-")
                    if not c2 or c2 in seen_codes:
                        continue
                    city2 = str(r2.get("_city_norm") or "").strip()
                    if city2 and allowed_cities and not any(
                        city2 == c or city2 in c or c in city2 for c in allowed_cities
                    ):
                        continue
                    st2 = str(r2.get("_lpu_status") or "").strip().upper()
                    if has_active and st2 == "РЕЗЕРВ НЕ РАБОТАЕМ":
                        continue
                    nm2 = str(r2.get("_name_norm") or "")
                    if not nm2:
                        continue
                    candidates.append(
                        (float(fuzz.token_set_ratio(name_norm, nm2)), c2, st2)
                    )
                candidates.sort(key=lambda item: -item[0])
                for _, c2, st2 in candidates[: 5 - len(multi_rows)]:
                    multi_rows.append((c2, st2))
    multi_codes = [c for c, _ in multi_rows]
    if len(multi_codes) >= 2 and best_sc >= 55:
        fams = {_code_family(c, cfg) for c in multi_codes if c}
        if len(fams) >= 2:
            code_override = "\n".join(multi_codes[:5])
            # FOUND и REVIEW: несколько семей при узком gap → MULTI (не штрафуем parity)
            if status in (STATUS_FOUND, STATUS_REVIEW) and gap < 18:
                status = STATUS_MULTI
                confidence = round(
                    max(review_min, best_sc - max(top_gap - gap, 0.5) * 2.5), 2
                )
        elif len(fams) == 1 and (gap < top_gap or fam_variants_added):
            # ветки одной семьи при почти равном score — оба кода равноправны;
            # адрес не подтвердил ни одну ветку — головная запись тоже вариант
            code_override = "\n".join(multi_codes[:5])
            if fam_variants_added and status in (STATUS_FOUND, STATUS_REVIEW):
                status = STATUS_MULTI
                confidence = round(max(review_min, best_sc - top_gap * 2.5), 2)
    if fam_variants_added and status == STATUS_FOUND:
        # одна семья, но несколько точек — код неоднозначен без адресного попадания
        status = STATUS_MULTI
        confidence = round(max(review_min, best_sc - top_gap * 2.5), 2)

    # Точное имя + улица/дом: чужие семьи (НЕБОЛИТ при «Атласе») не конкуренты
    if _exact_name_and_place(best_comment, name_norm, row, addr_parts, index.generic_tokens):
        if best_sc >= found_min:
            status = STATUS_FOUND
            confidence = round(best_sc, 2)
        # вторая карточка того же адреса с тем же значимым именем —
        # взаимозаменяемый код (переименование / два юрлица одной точки)
        same_place_codes: list[str] = []
        for sc2, idx2, comment2, _ in ranked[1:]:
            if sc2 < found_min - 5:
                continue
            r2 = index.records[idx2]
            if not _same_place(row, r2):
                continue
            if not _exact_name_and_place(comment2, name_norm, r2, addr_parts, index.generic_tokens):
                continue
            c2 = str(r2.get("_lpu_code") or "").strip()
            if c2 and all(
                c2.upper().replace("–", "-") != x.upper().replace("–", "-")
                for x in [best_code] + same_place_codes
            ):
                same_place_codes.append(c2)
        same = _alternatives_same_name(ranked[1:], index, name_norm, index.generic_tokens)
        alternatives_str = "\n".join(same[:8])
        if same_place_codes:
            status = STATUS_MULTI
            code_override = "\n".join(([best_code] + same_place_codes)[:5])
        else:
            code_override = None

    # записи-дубли одной семьи по тому же адресу — взаимозаменяемые коды
    siblings = _same_address_sibling_codes(index, best_idx, best_code, cfg)
    if siblings and status in {STATUS_FOUND, STATUS_MULTI}:
        merged: list[str] = [best_code]
        for c in str(code_override or "").splitlines() + siblings:
            c = c.strip()
            if not c:
                continue
            cu = c.upper().replace("–", "-")
            if all(cu != m.upper().replace("–", "-") for m in merged):
                merged.append(c)
        code_override = "\n".join(merged[:5])
        if status == STATUS_FOUND:
            status = STATUS_MULTI

    # город из адреса важнее колонки/листа: вариант из нижнего источника — в MULTI.
    # Но если найденная запись уже подтверждена в городе адреса, колонка — не
    # равноправный вариант (она просто ошибочна: «Иркутск» при Нижнеудинске).
    best_city = str(row.get("_city_norm") or "").strip()
    address_city_confirmed = bool(
        best_city
        and query_cities
        and any(
            best_city == c or c in best_city or best_city in c
            for c in query_cities[:1]
        )
    )
    if fallback_norms and best_sc >= review_min and not address_city_confirmed:
        fb_code = ""
        for sc2, idx2, _, _ in ranked_all:
            if sc2 < review_min:
                continue
            r2 = index.records[idx2]
            city2 = str(r2.get("_city_norm") or "").strip()
            if not city2 or not any(
                city2 == c or c in city2 or city2 in c for c in fallback_norms
            ):
                continue
            c2 = str(r2.get("_lpu_code") or "").strip()
            cu2 = c2.upper().replace("–", "-")
            if not c2 or any(
                cu2 == m.upper().replace("–", "-")
                for m in [best_code] + str(code_override or "").splitlines()
            ):
                continue
            fb_code = c2
            break
        if fb_code:
            merged = [best_code]
            for c in str(code_override or "").splitlines() + [fb_code]:
                c = c.strip()
                if not c:
                    continue
                cu = c.upper().replace("–", "-")
                if all(cu != m.upper().replace("–", "-") for m in merged):
                    merged.append(c)
            code_override = "\n".join(merged[:5])
            status = STATUS_MULTI

    if status == STATUS_NOT_FOUND:
        # слабый кандидат не является ответом: не отдаём его код и название
        return MatchResult(status=status, confidence=confidence, comment=comment)

    variant_rows: list[Any] | None = None
    if code_override and "\n" in code_override:
        best_key = best_code.upper().replace("–", "-")
        resolved: list[Any] = []
        for code in (c.strip() for c in code_override.splitlines()):
            if not code:
                continue
            key = code.upper().replace("–", "-")
            if key == best_key:
                resolved.append(row)
                continue
            idx2 = index.code_rows.get(key)
            if idx2 is None:
                resolved = []
                break
            resolved.append(index.records[idx2])
        if len(resolved) >= 2:
            variant_rows = resolved

    return MatchResult(
        status=status,
        confidence=confidence,
        matched_name=str(row.get("_lpu_name") or ""),
        matched_address=matched_addr,
        comment=comment,
        alternatives=alternatives_str,
        lpu_index=best_idx,
        enrich=_enrich_from_row(
            row, code_override=code_override, variant_rows=variant_rows
        ),
    )


def _city_name_fallback(
    ranked: list[tuple[float, int, str, bool]],
    index: LpuIndex,
    name_norm: str,
    thr: dict[str, Any],
) -> MatchResult | None:
    """Город совпал, адрес — нет, но организация в городе одна и та же.

    Возвращаем её как «Низкая уверенность»: в задании мог быть указан другой
    фактический адрес (или филиал переехал), а не чужой город.
    """
    min_ns = float(thr.get("city_name_fallback", 92))
    if not name_norm:
        return None
    best: tuple[tuple, int, bool] | None = None
    alts: list[tuple[float, int]] = []
    for item in ranked[:60]:
        sc, idx, _, is_old = item
        row = index.records[idx]
        nb = str(row.get("_name_norm") or "")
        if not nb:
            continue
        ns = float(fuzz.token_set_ratio(name_norm, nb))
        if ns < min_ns:
            continue
        alts.append((ns, idx))
        key = (ns, _rank_key(item, index.records, name_norm))
        if best is None or key > best[0]:
            best = (key, idx, is_old)
    if best is None:
        return None
    _, best_idx, is_old = best
    row = index.records[best_idx]
    matched_addr = str(
        row.get("_lpu_address_old" if is_old else "_lpu_address") or ""
    )
    labels: list[str] = []
    for ns, idx2 in sorted(alts, key=lambda x: -x[0]):
        if idx2 == best_idx:
            continue
        r2 = index.records[idx2]
        code2 = str(r2.get("_lpu_code") or "").strip()
        name2 = str(r2.get("_lpu_name") or "").strip()
        labels.append(f"{name2} [{code2}, {ns:.0f}%]")
    return MatchResult(
        status=STATUS_REVIEW,
        confidence=round(ranked[0][0], 2),
        matched_name=str(row.get("_lpu_name") or ""),
        matched_address=matched_addr,
        comment="Город+имя; Адрес не совпал;",
        alternatives="\n".join(labels[:8]),
        lpu_index=best_idx,
        enrich=_enrich_from_row(row),
    )


def _family_branch_alternatives(
    index: LpuIndex,
    best_row: pd.Series,
    best_code: str,
    cfg: dict[str, Any] | None = None,
) -> list[str]:
    """Другие коды той же семьи кодов (ветки сети), сначала та же точка."""
    fam = _code_family(best_code, cfg)
    if not fam:
        return []
    out: list[tuple[int, str]] = []
    best_u = (best_code or "").strip().upper().replace("–", "-")
    city_b = str(best_row.get("_city_norm") or "").strip()
    street_b = str(best_row.get("_street_norm") or "").strip()
    house_b = str(best_row.get("_house_norm") or "").strip()
    for idx in index.family_index.get(fam, ()):
        r = index.records[idx]
        c = str(r.get("_lpu_code") or "").strip().upper().replace("–", "-")
        if not c or c == best_u:
            continue
        nm = str(r.get("_lpu_name") or "").strip()
        same_addr = int(
            bool(street_b)
            and str(r.get("_city_norm") or "").strip() == city_b
            and str(r.get("_street_norm") or "").strip() == street_b
            and str(r.get("_house_norm") or "").strip() == house_b
        )
        out.append((same_addr, f"{nm} [{c}]"))
    out.sort(key=lambda item: -item[0])
    return [label for _, label in out[:15]]


def match_dataframe(
    zadanie_df: pd.DataFrame,
    lpu_prepared: pd.DataFrame,
    normalizer: AddressNormalizer | None = None,
    cfg: dict[str, Any] | None = None,
    progress_callback: Any | None = None,
    should_stop: Any | None = None,
    sheet_name: str = "",
    return_addr_stats: bool = False,
    index: LpuIndex | None = None,
) -> list[MatchResult] | tuple[list[MatchResult], AddressNormCounters]:
    """
    progress_callback(done: int, total: int) — опционально.
    should_stop() -> bool — если True, прерываем сверку.
    return_addr_stats: также вернуть счётчики Ahunter/stub по уникальным адресам ТЗ.
    """
    from concurrent.futures import ThreadPoolExecutor, as_completed

    cfg = dict(cfg or load_matching_config())
    # общие на прогон кэши: имена кандидатов повторяются в тысячах строк
    cfg.setdefault("_brands_cache", {})
    cfg.setdefault("_vmp_name_cache", {})
    if sheet_name and is_kids_sheet(sheet_name):
        cfg["_prefer_kids"] = True
    elif "_sheet_name" in zadanie_df.columns and len(zadanie_df):
        sn = str(zadanie_df.iloc[0].get("_sheet_name") or "")
        if is_kids_sheet(sn):
            cfg["_prefer_kids"] = True
    normalizer = normalizer or get_address_normalizer()
    min_tok = int(cfg.get("min_token_length", 3))
    if index is None:
        index = LpuIndex(lpu_prepared, min_token_len=min_tok, cfg=cfg)
    cfg["_lpu_index"] = index

    total = len(zadanie_df)
    if total == 0:
        empty_stats = AddressNormCounters()
        return ([], empty_stats) if return_addr_stats else []

    # предрасчёт нормализаций + кэш адресов
    addr_cache: dict[str, AddressParts] = {}
    sheet_cities = infer_cities_from_sheet_name(sheet_name, index, cfg) if sheet_name else []
    rows_payload: list[dict[str, Any]] = []
    records = zadanie_df.to_dict("records")
    for i, data in enumerate(records):
        if bool(data.get("_merged_continuation")):
            rows_payload.append({"i": i, "skip": True})
            continue
        name = str(data.get("_lpu_name") or "")
        address = str(data.get("_lpu_address") or "")
        if address not in addr_cache:
            addr_cache[address] = normalizer.normalize_address(address)
        rows_payload.append(
            {
                "i": i,
                "name": name,
                "address": address,
                "city": str(data.get("_lpu_city") or ""),
                "city_list": [] if str(data.get("_lpu_city") or "").strip() else sheet_cities,
                "inn": str(data.get("_lpu_inn") or ""),
                "ogrn": str(data.get("_lpu_ogrn") or ""),
                "code": str(data.get("_lpu_code") or ""),
                "query_vmp": str(data.get("_lpu_vmp") or ""),
                "row_empty": bool(data.get("_row_empty")),
                "name_norm": normalize_name(name),
                "addr_parts": addr_cache[address],
            }
        )

    results: list[MatchResult | None] = [None] * total
    done = 0
    workers = min(32, max(4, (os_cpu_count() or 4) * 2))

    def _work(payload: dict[str, Any]) -> tuple[int, MatchResult]:
        if payload.get("skip"):
            return payload["i"], MatchResult(
                status=STATUS_NO_DATA, confidence=0.0, comment=""
            )
        r = match_one(
            name=payload["name"],
            address=payload["address"],
            city=payload["city"],
            inn=payload["inn"],
            ogrn=payload["ogrn"],
            code=payload["code"],
            index=index,
            normalizer=normalizer,
            cfg=cfg,
            row_empty=payload["row_empty"],
            name_norm=payload["name_norm"],
            addr_parts=payload["addr_parts"],
            query_vmp=payload.get("query_vmp") or "",
            city_list=payload.get("city_list") or None,
        )
        return payload["i"], r

    # для небольших объёмов — без пула (меньше накладных)
    if total < 200:
        for payload in rows_payload:
            if should_stop and should_stop():
                break
            idx, res = _work(payload)
            results[idx] = res
            done += 1
            if progress_callback and (done % 20 == 0 or done == total):
                progress_callback(done, total)
    else:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(_work, p) for p in rows_payload]
            for fut in as_completed(futures):
                if should_stop and should_stop():
                    for f in futures:
                        f.cancel()
                    break
                idx, res = fut.result()
                results[idx] = res
                done += 1
                if progress_callback and (done % 50 == 0 or done == total):
                    progress_callback(done, total)

    # если остановили — заполняем пустые как «не найдено» с комментарием
    out: list[MatchResult] = []
    for r in results:
        if r is None:
            out.append(
                MatchResult(
                    status=STATUS_NOT_FOUND,
                    confidence=0.0,
                    comment="Остановлено пользователем",
                )
            )
        else:
            out.append(r)

    found = sum(1 for r in out if r.status == STATUS_FOUND)
    review = sum(1 for r in out if r.status in {STATUS_REVIEW, STATUS_MULTI})
    missing = sum(1 for r in out if r.status == STATUS_NOT_FOUND)
    nodata = sum(1 for r in out if r.status == STATUS_NO_DATA)
    logger.info(
        "Итог сверки листа: найдено=%s, проверка=%s, не найдено=%s, нет данных=%s",
        found,
        review,
        missing,
        nodata,
    )
    addr_stats = AddressNormCounters()
    addr_stats.record_parts(list(addr_cache.values()))
    if return_addr_stats:
        return out, addr_stats
    return out


def os_cpu_count() -> int | None:
    import os

    return os.cpu_count()