"""Нормализация названий ЛПУ и вспомогательные текстовые функции."""

from __future__ import annotations

import re
import unicodedata
from functools import lru_cache
from typing import Iterable

from src.config_utils import load_matching_config

_PUNCT_RE = re.compile(r"[\"'«»„“”\(\)\[\]\{\}]+")
_DASH_RE = re.compile(r"[–—−‐‑]+")
_MULTI_SPACE = re.compile(r"\s+")
_MULTI_PUNCT = re.compile(r"([.,;:/\\])\1+")
_NUMBER_RE = re.compile(
    r"(?:№|n|N|no|NO)\s*[.:]?\s*(\d+)",
    re.IGNORECASE,
)
_TOKEN_RE = re.compile(r"[a-zа-яё0-9]+", re.IGNORECASE)


def _cfg_lists() -> set[str]:
    cfg = load_matching_config()
    return {w.lower() for w in cfg.get("stop_words", [])}


@lru_cache(maxsize=1)
def get_stop_words() -> frozenset[str]:
    return frozenset(_cfg_lists())


def basic_clean(text: str | None) -> str:
    if text is None:
        return ""
    s = str(text).strip()
    if not s or s.lower() in {"nan", "none"}:
        return ""
    s = unicodedata.normalize("NFKC", s)
    s = s.lower().replace("ё", "е")
    s = _PUNCT_RE.sub(" ", s)
    s = _DASH_RE.sub("-", s)
    s = _MULTI_PUNCT.sub(r"\1", s)
    s = _MULTI_SPACE.sub(" ", s).strip(" .,;:-")
    return s


def normalize_facility_number(text: str) -> str:
    """Приводит №1 / N 1 / № 1 к виду num1."""

    def repl(m: re.Match[str]) -> str:
        return f"num{m.group(1)}"

    return _NUMBER_RE.sub(repl, text)


def tokenize(text: str) -> list[str]:
    return _TOKEN_RE.findall(text.lower().replace("ё", "е"))


def normalize_name(text: str | None, remove_stop_words: bool = True) -> str:
    """Нормализованное название ЛПУ для сравнения."""
    s = basic_clean(text)
    if not s:
        return ""
    # «К+31» / «X+12» → «к31»: «+» иначе режет токен на части
    s = re.sub(r"\b([a-zа-я])\s*\+\s*(\d+)\b", r"\1\2", s, flags=re.IGNORECASE)
    s = normalize_facility_number(s)
    tokens = tokenize(s)
    if remove_stop_words:
        stop = get_stop_words()
        tokens = [t for t in tokens if t not in stop]
    return " ".join(tokens)


def significant_tokens(text: str | None, min_len: int = 3) -> list[str]:
    """Токены для построения инвертированного индекса."""
    norm = normalize_name(text)
    stop = get_stop_words()
    return [t for t in norm.split() if len(t) >= min_len and t not in stop]


def split_name_and_address(combined: str | None) -> tuple[str, str]:
    """Эвристика для колонки «Наименование и адрес ЛПУ»."""
    raw = str(combined or "").strip()
    if not raw:
        return "", ""

    # Многострочные ячейки: организация до первой адресной строки,
    # адрес — эта и все последующие строки (филиалы/несколько адресов).
    if "\n" in raw or "\r" in raw:
        lines = [ln.strip() for ln in re.split(r"[\r\n]+", raw)]
        nonempty = [ln for ln in lines if ln]
        if len(nonempty) >= 2:
            first_addr = None
            for idx, line in enumerate(lines):
                if not line:
                    continue
                candidate = line.strip(" ,;-")
                if _looks_like_address(candidate) and not _looks_like_metro_only(
                    candidate
                ):
                    first_addr = idx
                    break
            if first_addr is not None and first_addr > 0:
                name_lines = [ln for ln in lines[:first_addr] if ln]
                addr_lines = [ln for ln in lines[first_addr:] if ln]
                if name_lines and addr_lines:
                    return (
                        " ".join(name_lines).strip(" ,;-"),
                        "\n".join(addr_lines).strip(" ,;-"),
                    )

    # Несколько хвостов в скобках: берём последний адресный
    # «… (филиал) (г. Москва, ул. …)» / «… (МО, Дубна г, …) (141986, …)»
    paren_parts = re.findall(r"\(([^()]{6,})\)", raw)
    if paren_parts:
        for addr in reversed(paren_parts):
            addr = addr.strip()
            if _looks_like_address(addr) and not _looks_like_metro_only(addr):
                # имя — всё до этой скобки (с учётом возможного хвоста после)
                idx = raw.rfind(f"({addr})")
                if idx < 0:
                    idx = raw.rfind("(" + addr[:20])
                name = raw[:idx].strip(" ,;-") if idx > 0 else raw
                # если имя само заканчивается неадресной скобкой — ок
                return name, addr

    # Адрес в скобках в конце (+ хвост вроде «, КДЦГ»)
    m = re.search(r"^(.+?)\s*\(([^()]{8,})\)\s*(?:,\s*\S+)?\s*$", raw)
    if m:
        name, addr = m.group(1).strip(), m.group(2).strip()
        if _looks_like_address(addr):
            return name, addr

    # «г Москва, ул …» без точки после г — частый формат листа 2.11
    m = re.search(
        r"(.+?)\s+(г\.?\s*москва|г\.?\s*санкт[^,]*)(,|\s+ул|\s+пер|\s+ш\.|\s+пр).+$",
        raw,
        re.IGNORECASE,
    )
    if m:
        rest = raw[len(m.group(1)) :].strip(" ,;-")
        if _looks_like_address(rest):
            return m.group(1).strip(" ,;-"), rest

    # Индекс 6 цифр — часто начало адреса
    m = re.search(r"(.+?)(\d{6}\s*,?\s*.+)$", raw)
    if m and _looks_like_address(m.group(2)):
        return m.group(1).strip(" ,;-"), m.group(2).strip()

    # Маркеры улицы / метро
    m = re.search(
        r"(.+?)((?:г\.|город|ул\.|улица|пр-кт|проспект|пер\.|переулок|ш\.|шоссе|"
        r"д\.|дом|корп\.|стр\.|ст\s*м\.?).+)$",
        raw,
        re.IGNORECASE,
    )
    if m:
        return m.group(1).strip(" ,;-"), m.group(2).strip()

    return raw, ""


def _looks_like_address(text: str) -> bool:
    """Эвристика «похоже на адрес».

    Короткие маркеры только с границами слова: иначе «ул» ловит
    «амбУЛаторно», «пер» — мусор в названиях услуг.
    """
    t = (text or "").lower().replace("ё", "е").strip()
    if not t or len(t) < 5:
        return False
    # услуги / ВМП / франшиза — не адрес
    if re.search(
        r"(?:амбулаторн|стационарн|стоматолог|франшиз|виды?\s+помощ|"
        r"помощь\s+на\s+дому|поликлиническ(?:ая|ой)\s+помощь)",
        t,
    ):
        return False
    if re.search(
        r"(?:\bул\.?\b|\bулица\b|\bпр-?кт\.?\b|\bпроспект\b|\bпер\.?\b|"
        r"\bпереулок\b|\bпереулк|\bш\.?\b|\bшоссе\b|\bдом\b|\bг\.\s*|"
        r"\bгород\b|\bобл\.?\b|\bобласть\b|\bкрай\b|\bмосква\b|\bсанкт|"
        r"\bб-?р\.?\b|\bбульвар\b|\bнаб\.?\b|\bпроезд\b|\bпл\.?\b|"
        r"\bмкр\.?\b|\bстр\.?\b)",
        t,
    ):
        return True
    # «Дубна г,» / «Пермь г,» без точки после г
    if re.search(r"\b[а-яa-z]{3,}\s+г\s*[,.]", t):
        return True
    if re.search(r"\d{6}", t):
        return True
    if re.search(r"\bд\.?\s*\d+", t, re.I):
        return True
    return False


def _looks_like_metro_only(text: str) -> bool:
    """«ст м Бауманская» / «м. Тургеневская» без улицы и дома — не полный адрес."""
    t = (text or "").lower().strip()
    if not t:
        return False
    # «м. Улица 1905 года» / «м. Проспект Мира»: слово «улица» — часть
    # названия станции, а не адрес.
    if (
        re.match(r"^(?:ст\.?\s*)?(?:м\.?|метро)\s+", t)
        and "," not in t
        and not re.search(
            r"\bд\.?\s*\d|\bдом\b|\bстр\.?\s*\d|\bкорп\.", t
        )
    ):
        return True
    if _has_street_or_house(t):
        return False
    return bool(
        re.search(r"(?:^|,\s*)(?:ст\.?\s*)?м\.?\s+", t)
        or re.search(r"(?:^|,\s*)метро\b", t)
    )


def _has_street_or_house(text: str) -> bool:
    t = (text or "").lower()
    if re.search(
        r"\b(?:ул\.?|улица|пр-?кт|проспект|пер\.?|переулок|ш\.?|шоссе|"
        r"б-?р\.?|бульвар|наб\.?|проезд|пл\.?)\b",
        t,
    ):
        return True
    if re.search(r"\bд\.?\s*\d+", t):
        return True
    return False


def _is_city_only_name(text: str, cities: Iterable[str] | None = None) -> bool:
    """«г Москва» / «Москва» без организации — не название ЛПУ.

    cities — города из справочника: тогда достаточно совпадения с любым из них.
    Без справочника распознаём только явный маркер «г./город».
    """
    t = (text or "").lower().replace("ё", "е").strip()
    explicit = bool(re.match(r"^(?:г\.?\s+|город\s+)", t))
    t = re.sub(r"^\s*г\.?\s*", "", t)
    t = re.sub(r"^\s*город\s+", "", t)
    t = re.sub(r"\s+", " ", t).strip(" .,")
    if not t:
        return False
    if cities is not None and t in cities:
        return True
    return explicit


def _glue_broken_street(name: str, address: str) -> tuple[str, str]:
    """
    «… Москва, Севастопо» + «проспект, д. 24» → адрес «Севастопо проспект, д. 24».
    """
    name = (name or "").strip()
    address = (address or "").strip()
    if not name or not address:
        return name, address
    if not re.match(
        r"^(?:пр-?кт\.?|проспект|ул\.?|улица|пер\.?|переулок|ш\.?|шоссе|б-?р\.?|бульвар)\b",
        address,
        re.IGNORECASE,
    ):
        return name, address
    m = re.search(
        r"^(.*?)(?:,\s+|\s+)([A-Za-zА-Яа-яЁё]{4,})$",
        name,
    )
    if not m:
        return name, address
    head, street_head = m.group(1).strip(" ,"), m.group(2).strip()
    # не откусывать обычные слова организаций и аббревиатуры (КДЦГ)
    if street_head.lower() in {
        "клиника",
        "госпиталь",
        "центр",
        "больница",
        "поликлиника",
        "москва",
        "группа",
        "group",
    }:
        return name, address
    letters = re.sub(r"[^A-Za-zА-Яа-яЁё]", "", street_head)
    if letters and letters.upper() == letters and len(letters) <= 6:
        return name, address
    return head, f"{street_head} {address}"


def coalesce_name_address(
    name: str, address: str, cities: Iterable[str] | None = None
) -> tuple[str, str]:
    """
    Лист 2.11 часто кладёт улицу/дом в «название», а в адрес — только метро.
    Тогда улицу переносим в адрес (имя может стать пустым).
    """
    name = (name or "").strip()
    address = (address or "").strip()
    if not name:
        return name, address

    name, address = _glue_broken_street(name, address)

    # «г Москва» + нормальный адрес → только адрес
    if _is_city_only_name(name, cities) and _has_street_or_house(address):
        return "", address

    # индекс+регион+улица в имени, дом в адресе (Уфа и др.)
    if (
        _has_street_or_house(name)
        and address
        and re.search(r"(?:^|,\s*)(?:д\.?\s*|дом\s*(?:№\s*)?)\d+", address, re.I)
        and not _has_street_or_house(address)
    ):
        return "", f"{name}, {address}"

    addr_weak = (not address) or _looks_like_metro_only(address)
    if _looks_like_address(name) and addr_weak:
        n2, a2 = split_name_and_address(name)
        if a2 and _has_street_or_house(a2):
            # «Клиника X г Москва, ул …» → имя + адрес
            return (n2 or "").strip(), a2
        if _has_street_or_house(name) or name.lower().startswith("г "):
            # вся строка — адрес
            return "", name
    # имя — организация, адрес слабый, но в имени есть хвост-адрес
    if name and address and _looks_like_metro_only(address):
        n2, a2 = split_name_and_address(name)
        if a2 and _has_street_or_house(a2) and n2:
            return n2, a2

    # «клиника» + «Классика ул., 78» → имя=Классика
    generic = {"клиника", "медицинский центр", "мц", "стоматология", "центр"}
    if name.lower().strip(' ."«»') in generic or normalize_name(name) in generic:
        m = re.match(
            r"^[\"«]?([A-Za-zА-Яа-яЁё0-9][^,]{1,40}?)[\"»]?\s+"
            r"(?:ул\.?|улица|пр-?кт\.?|проспект)\b",
            address,
            re.I,
        )
        if m:
            brand = m.group(1).strip(" \"«»")
            rest = address[m.end() :].lstrip(" ,")
            if brand and len(brand) >= 3:
                return brand, rest or address

    return name, address


def normalize_header_cell(value: object) -> str:
    s = basic_clean(str(value) if value is not None else "")
    s = s.replace("\n", " ")
    return _MULTI_SPACE.sub(" ", s).strip()
