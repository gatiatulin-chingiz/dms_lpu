"""Клиент нормализации адресов: Ahunter или локальная заглушка."""

from __future__ import annotations

import logging
import os
import re
from dataclasses import asdict, dataclass
from typing import Protocol

import requests
from dotenv import load_dotenv

load_dotenv()

logger = logging.getLogger(__name__)


@dataclass
class AddressParts:
    raw: str = ""
    normalized: str = ""
    region: str = ""
    city: str = ""
    street: str = ""
    house: str = ""
    building: str = ""
    room: str = ""
    postal_code: str = ""
    source: str = "stub"

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict | None) -> "AddressParts":
        if not data:
            return cls()
        known = {f.name for f in cls.__dataclass_fields__.values()}  # type: ignore[attr-defined]
        return cls(**{k: v for k, v in data.items() if k in known})


@dataclass
class AddressNormCounters:
    """Сколько адресов нормализовано каким источником."""

    ahunter: int = 0
    stub: int = 0
    stub_fallback: int = 0

    def add_source(self, source: str, n: int = 1) -> None:
        src = (source or "stub").strip().lower()
        if src == "ahunter":
            self.ahunter += n
        elif src == "stub_fallback":
            self.stub_fallback += n
        else:
            self.stub += n

    def merge(self, other: "AddressNormCounters") -> None:
        self.ahunter += other.ahunter
        self.stub += other.stub
        self.stub_fallback += other.stub_fallback

    def record_parts(self, parts_iter) -> None:
        for p in parts_iter:
            self.add_source(getattr(p, "source", "stub") or "stub")

    @property
    def total(self) -> int:
        return self.ahunter + self.stub + self.stub_fallback

    def as_dict(self) -> dict[str, int]:
        return {
            "ahunter": self.ahunter,
            "stub": self.stub,
            "stub_fallback": self.stub_fallback,
            "total": self.total,
        }

    def format_line(self) -> str:
        d = self.as_dict()
        return (
            f"Ahunter {d['ahunter']} / Stub {d['stub']} / "
            f"Fallback {d['stub_fallback']} (из {d['total']})"
        )


class AddressNormalizer(Protocol):
    def normalize_address(self, raw: str | None) -> AddressParts: ...


_POSTAL_RE = re.compile(r"\b(\d{6})\b")
_CITY_RE = re.compile(
    r"(?:^|,\s*)(?:г\.\s*|г\s+|город\s+|пос\.\s*|пос\s+|пгт\.\s*|пгт\s+|село\s+|дер\.\s*|дер\s+|деревня\s+|п\.\s*|с\.\s*)"
    r"([a-zа-яё\-\s]+?)(?=,|$)",
    re.IGNORECASE,
)
# явный город важнее посёлка/села: «п. Белореченский, г. Иркутск»
_CITY_CORE_RE = re.compile(
    r"(?:^|,\s*)(?:г\.\s*|г\s+|город\s+)([a-zа-яё\-\s]+?)(?=,|$)",
    re.IGNORECASE,
)
_CITY_ALT_RE = re.compile(
    r"([a-zа-яё][a-zа-яё\-\s]*?)\s+г\.?(?=,|$)",
    re.IGNORECASE,
)
# «Курганская, Шадринск»: прилагательное-область перед настоящим городом
_AREA_ADJ_RE = re.compile(r"^[а-яё][а-яё\-]*(?:ская|ский|ской|ского)$", re.IGNORECASE)
# префиксы улиц — длинные формы раньше коротких (иначе «ул» съедает «улица» → street=«ица»)
# после «ул.»/«пр-кт.» пробел не обязателен: «ул.Мира», «д.10».
# \b после коротких типов: «Шадринск»/«Братск»/«Первомайская» — это названия,
# а не «ш»+«адринск», «бр»+«атск», «пер»+«вомайская».
_STREET_RE = re.compile(
    r"(?:^|,\s*|:\s*|(?<=\s))(?:улиц[аы]\s*|ул\b\.?\s*(?!иц)|проспект\s+|пр-?кт\b\.?\s*|"
    r"пр\.?\s*-\s*т\.?\b\s*|пр\.?\s*-\s*д\.?\b\s*|"
    r"переулок\s+|пер\b\.?\s*|шоссе\s+|ш\b\.?\s*|бульвар\s+|б-?р\b\.?\s*|"
    r"наб\b\.?\s*|проезд\b\.?\s+|пл\b\.?\s*|аллея\s*|аллеи\s*)"
    r"([a-zа-яё0-9\-\s\.]+?)(?=,|$|\s+д\.|\s+дом\b|\s+зд\b|\s+м\.|\s+ст\s*м)",
    re.IGNORECASE,
)
# «Гарибальди ул.» / «Сони Кривой улица» / «Литовский бульвар 1а» — тип после названия
_STREET_POSTFIX_RE = re.compile(
    r"(?:^|,\s*|:\s*)(\d*[-\s]?[a-zа-яё][a-zа-яё0-9\-\s]{1,}?)\s+"
    r"(?:улица|ул\b\.?|проспект|пр-?кт\b\.?|пр\.?\s*-\s*т\.?|пр\.?\s*-\s*д\.?|"
    r"переулок|пер\b\.?|шоссе|ш\b\.?|бульвар|б-?р\b\.?|"
    r"аллея|аллеи|спуск)"
    r"(?:\s+(\d+[а-яёa-z]?))?"
    r"(?=,|$|\s+д\.|\s+дом\b|\s+\d|\s+ул\.|\s+улица)",
    re.IGNORECASE,
)
# «Москва, Перерва, дом 53» — улица без префикса перед домом
_BARE_STREET_RE = re.compile(
    r"(?:^|,\s*)([a-zа-яё][a-zа-яё\-\s]{2,}?)\s*,\s*(?:д\.?\s*|дом\s*(?:№\s*)?)\d+",
    re.IGNORECASE,
)
# дом без «д.»: «ул. Миусская, 2, стр.3» / «Воронцовская, 19-А, стр.1»
# 1–4 цифры: 6-значный индекс («…, 400079, г. …») домом не считается
_HOUSE_BARE_RE = re.compile(
    r",\s*(\d{1,4}(?:[/\-]\d{1,4})?(?:[-\s]?[a-zа-яё])?)\s*"
    r"(?=,|$|\s+(?:стр|корп|к\.|строение|м\.|ст\s*м|помещ))",
    re.IGNORECASE,
)
# д.12 / д 12А / д 12к1 / д 10стр1 — «к/стр» перед цифрой = корпус, не буква дома
_HOUSE_RE = re.compile(
    r"\b(?:д\.?\s*|дом\s*(?:№\s*)?|соор\.?\s*|сооружен\w*\s*|зд\.?\s*|здание\s*)(\d+(?:[/\-]\d+)?)"
    r"(?:\s*(?:(?:стр\.?|корп\.?|корпус\b|к(?=\s*\d)|с(?=\s*\d)|c(?=\s*\d))\s*\.?\s*(\d+[a-zа-яё]?)|"
    r"([a-zа-яё])(?![a-zа-яё0-9.])))?",
    re.IGNORECASE,
)
_BUILDING_RE = re.compile(
    r"(?:корп\.?\s*|корпус\b\.?\s*|к\.?\s*|строение\s*|стр\.?\s*)(\d+[a-zа-яё]?)",
    re.IGNORECASE,
)
_ROOM_RE = re.compile(
    r"(?:кв\.?\s*|офис\s*|помещение\s*|пом\.?\s*)(\d+[a-zа-яё/\-]*)",
    re.IGNORECASE,
)
_REGION_RE = re.compile(
    r"((?:[a-zа-яё\-]+\s+)?(?:обл\.?|область|край|респ\.?|республика|округ))",
    re.IGNORECASE,
)

_ADMIN_SUFFIX_RE = re.compile(
    r"\b(?:обл\.?|область|край|респ\.?|республика|округ)\b", re.IGNORECASE
)
_STREET_WORD_RE = re.compile(
    r"(?:улиц|ул\.|проспект|пр-?кт|пр\.?\s*-\s*т|пр\.?\s*-\s*д|переулок|пер\.|"
    r"шоссе|бульвар|б-?р\.|наб\.|проезд|площад|аллея|аллеи|микрорайон|мкр)",
    re.IGNORECASE,
)
# метро/офис/квартира в адресной цепочке — не город
_METRO_ROOM_RE = re.compile(
    r"^(?:м\.|метро\b|ст\.?\s*м\.?|оф\.|офис\b|кв\.|квартира\b|пом\.|помещ\w*\b)",
    re.IGNORECASE,
)
# метка станции метро в адресной строке
_METRO_MARKER_RE = re.compile(r"(?<![а-яё])(?:м\.|метро)\s", re.IGNORECASE)


def _metro_station_spans(cleaned: str) -> list[tuple[int, int]]:
    """Спаны названий станций после метки метро (до следующей запятой)."""
    spans: list[tuple[int, int]] = []
    for m in _METRO_MARKER_RE.finditer(cleaned):
        start = m.end()
        comma = cleaned.find(",", start)
        spans.append((start, comma if comma >= 0 else len(cleaned)))
    return spans
# латиница-гомоглифы внутри кириллического слова («комсомольский пp-т»)
_HOMOGLYPH_MAP = str.maketrans("aceopxykmtbh", "асеорхукмтвн")
_LATIN_RE = re.compile(r"[a-z]")
_CYR_RE = re.compile(r"[а-я]")
_MIXED_WORD_RE = re.compile(r"[a-zа-я]+")
# сокращения типов улиц → полная форма (индекс эталона пишет полно)
_STREET_ABBREV_RE: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bпр\.?\s*-\s*кт\.?\b", re.IGNORECASE), "проспект"),
    (re.compile(r"\bпр\.?\s*-\s*т\.?\b", re.IGNORECASE), "проспект"),
    (re.compile(r"\bпр\.?\s*-\s*д\.?\b", re.IGNORECASE), "проезд"),
    (re.compile(r"\bб\.?\s*-\s*р\.?\b", re.IGNORECASE), "бульвар"),
    (re.compile(r"\bнаб\.?\b", re.IGNORECASE), "набережная"),
)


def _fix_homoglyphs(text: str) -> str:
    """Латинские двойники кириллицы внутри смешанного слова → кириллица."""

    def _fix(m: re.Match[str]) -> str:
        word = m.group(0)
        if _LATIN_RE.search(word) and _CYR_RE.search(word):
            return word.translate(_HOMOGLYPH_MAP)
        return word

    return _MIXED_WORD_RE.sub(_fix, text)


def _expand_street_abbrev(street: str) -> str:
    out = street
    for rx, full in _STREET_ABBREV_RE:
        out = rx.sub(full, out)
    # «Полянка М. ул» / «Серпуховская Б. ул» → «малая полянка» / «большая серпуховская»
    m = re.search(
        r"\b([а-яёa-z][а-яёa-z\-]*)\s+(м|б)\.?\s*(?:ул\.?|улица)?\s*$",
        out,
        re.IGNORECASE,
    )
    if m:
        full_adj = "малая" if m.group(2).lower() == "м" else "большая"
        out = f"{full_adj} {m.group(1)}"
    return re.sub(r"\s+", " ", out).strip()
_HOUSE_WORD_RE = re.compile(
    r"^(?:д\.?|дом|стр\.?|строение|корп\.?|к\.|соор\.?|кв\.?|офис|помещ|зд\.?|здание)",
    re.IGNORECASE,
)
_COUNTRY_RE = re.compile(r"^(?:россия|рф|российская федерация)$", re.IGNORECASE)
_DISTRICT_RE = re.compile(
    r"^(?:р-н|район|мкр|микрорайон|тер|территория|пос\.?|поселок|посёлок|"
    r"пгт|рп\.?|рабочий поселок|рабочий посёлок|п\.|с\.|село|дер\.?|деревня)",
    re.IGNORECASE,
)


def _is_admin_token(token: str) -> bool:
    """Служебный элемент адресной цепочки: индекс, страна, регион, «г. Город»."""
    low = token.strip(" .,").lower()
    if not low or re.fullmatch(r"\d{5,6}", low):
        return True
    if _COUNTRY_RE.match(low) or _ADMIN_SUFFIX_RE.search(low):
        return True
    return bool(_CITY_RE.match(token) or _CITY_ALT_RE.match(token))


def _leading_city_candidate(cleaned: str) -> tuple[int, str]:
    """Первый городской элемент цепочки «индекс, Россия, обл, Город, улица, дом»."""
    parts = cleaned.split(",")
    pos = 0
    for idx, raw in enumerate(parts):
        token = raw.strip(" .")
        start = pos
        pos += len(raw) + 1
        if not token:
            continue
        if _is_admin_token(token):
            continue
        if _DISTRICT_RE.match(token.strip(" .,").lower()):
            continue
        if _METRO_ROOM_RE.match(token):
            continue
        if _STREET_WORD_RE.search(token) or _HOUSE_WORD_RE.match(token):
            continue
        # «Курганская, Шадринск»: прилагательное-регион перед настоящим городом
        rest = [p.strip(" .") for p in parts[idx + 1 :]]
        if any(rest) and _AREA_ADJ_RE.match(token.lower()):
            continue
        # обрезанный хвост выгрузки («…, Вл») городом не считаем
        if len(token) < 3:
            continue
        return start, token
    return -1, ""


def _house_follows(cleaned: str, lead_pos: int, lead: str) -> bool:
    """Сразу за ведущим словом идёт дом → это улица без типа, не город."""
    pos = cleaned.find(lead, lead_pos)
    if pos < 0:
        return False
    tail = cleaned[pos + len(lead) :].lstrip(" .,")
    return bool(
        re.match(
            r"^(?:д\.?\s*\d|дом\b|стр\.?\s*\d|корп\.?\s*\d|к\s*\d|сооруж)",
            tail,
            re.IGNORECASE,
        )
    )


def _city_candidates(cleaned: str) -> list[tuple[int, str]]:
    """Один город по приоритету: явное «г. X» → «X г» → первый НП → посёлок."""
    for pattern in (_CITY_CORE_RE, _CITY_ALT_RE):
        for m in pattern.finditer(cleaned):
            g = (m.group(1) or "").strip(" .,")
            if g:
                return [(m.start(), g)]
    lead_pos, lead = _leading_city_candidate(cleaned)
    if lead and len(lead.split()) >= 2 and _house_follows(cleaned, lead_pos, lead):
        lead = ""
    if lead:
        return [(lead_pos, lead)]
    for m in _CITY_RE.finditer(cleaned):
        g = (m.group(1) or "").strip(" .,")
        if g:
            return [(m.start(), g)]
    return []


def _street_before_house(cleaned: str, house: str, city: str) -> str:
    """Улица без префикса и «д.»: «…, Томск, Сибирская, 104/4»."""
    house_low = (house or "").strip().lower()
    if not house_low:
        return ""
    tokens = [t.strip(" .,") for t in cleaned.split(",")]
    house_re = re.compile(rf"(?<![\d]){re.escape(house_low)}(?![\d])")
    idx = -1
    for i, t in enumerate(tokens):
        if house_re.search(t.lower()):
            idx = i
    if idx <= 0:
        return ""
    for t in reversed(tokens[:idx]):
        low = t.lower()
        if not low:
            continue
        if _is_admin_token(t) or low == (city or "").lower():
            continue
        if _DISTRICT_RE.match(low):
            continue
        if re.fullmatch(r"\d+(?:[/\-]\d+)?[a-zа-яё]?", low):
            continue
        return t
    return ""


class StubAddressNormalizer:
    """Локальный regex-парсер адресов РФ."""

    def normalize_address(self, raw: str | None) -> AddressParts:
        text = str(raw or "").strip()
        if not text or text.lower() in {"nan", "none"}:
            return AddressParts(source="stub")

        cleaned = (
            text.lower()
            .replace("ё", "е")
            .replace("\n", " ")
        )
        cleaned = _fix_homoglyphs(cleaned)
        cleaned = re.sub(r"\s+", " ", cleaned).strip()
        # «ГБУЗ ул. …» / «ГАУЗ пр-кт …» — убрать юр. префикс перед типом улицы
        cleaned = re.sub(
            r"\b(?:гбуз|гауз|мбуз|фгбу|фгбуз|гбу|ано|ооо|ао|зао|пао)\s+"
            r"(?=ул\.?|улица|пр-?кт|проспект|пер\.?|ш\.?|шоссе|б-?р)",
            "",
            cleaned,
            flags=re.IGNORECASE,
        )

        postal = _match_group(_POSTAL_RE, cleaned)
        region = _match_group(_REGION_RE, cleaned)
        # несколько городов («г. Москва, …, г. Зеленоград, …») — самый ранний по позиции
        city_hits = _city_candidates(cleaned)
        city = city_hits[0][1] if city_hits else ""
        # несколько улиц в одной строке («Литовский бульвар 1а, ул. Фотиевой, 10») —
        # берём первую по позиции; номер дома сразу после postfix-типа надёжнее хвоста
        street = ""
        postfix_house = ""
        street_hits: list[tuple[int, str, str]] = []
        for m in _STREET_RE.finditer(cleaned):
            g = (m.group(1) or "").strip(" .,")
            if g and not re.fullmatch(r"\d+[а-яёa-z]?", g, re.IGNORECASE):
                street_hits.append((m.start(), g, ""))
        for m in _STREET_POSTFIX_RE.finditer(cleaned):
            g = (m.group(1) or "").strip(" .,")
            h = ""
            if m.lastindex and m.lastindex >= 2 and m.group(2):
                h = m.group(2).strip()
            if g:
                street_hits.append((m.start(), g, h))
        if street_hits:
            # «Улица 1905 года м. 1905 года, Столярный переулок» — до метки метро
            # бывает название клиники/станция, настоящая улица идёт после неё.
            # Название станции с «уличным» словом («м. Проспект Мира») — не улица.
            metro_spans = _metro_station_spans(cleaned)
            if metro_spans:
                street_hits = [
                    h
                    for h in street_hits
                    if not any(s <= h[0] < e for s, e in metro_spans)
                ]
            metro_m = _METRO_MARKER_RE.search(cleaned)
            if metro_m:
                after = [h for h in street_hits if h[0] > metro_m.start()]
                if after:
                    street_hits = after
            street_hits.sort(key=lambda x: x[0])
            if street_hits:
                _, street, postfix_house = street_hits[0]
        if not street:
            bare = _BARE_STREET_RE.search(cleaned)
            if bare:
                candidate = bare.group(1).strip(" .,")
                # не принимать город / регион за улицу
                skip = {"москва", "санкт-петербург", "спб", "город", "область", "край"}
                if candidate and candidate not in skip and (
                    not city or candidate != city
                ):
                    street = candidate
        # город без префикса в начале: «москва, ...»
        if not city:
            m_city = re.match(r"^([a-zа-яё\-]+)\s*,", cleaned)
            if m_city:
                city = m_city.group(1)
        # город без префикса в начале: «москва, ...»
        if not city:
            m_city = re.match(r"^([a-zа-яё\-]+)\s*,", cleaned)
            if m_city:
                city = m_city.group(1)
        house_m = _HOUSE_RE.search(cleaned)
        house = ""
        building = _match_group(_BUILDING_RE, cleaned)
        if house_m:
            house = house_m.group(1)
            if house_m.group(2):
                # корпус из «12к1» / «10стр1»
                if not building:
                    building = house_m.group(2)
            elif house_m.group(3):
                house = house + house_m.group(3).lower()
        if not house:
            bare_h = _HOUSE_BARE_RE.search(cleaned)
            if bare_h:
                house = bare_h.group(1)
        # «Литовский бульвар 1а» — дом сразу после типа улицы (надёжнее хвоста «, 10»)
        if postfix_house:
            house = postfix_house
        # «ул. X, стр. 64» без «д.» — единственная адресная точка
        if not house and building:
            house = building
        # улица без префикса и «д.»: «…, Томск, Сибирская, 104/4»
        if not street:
            street = _street_before_house(cleaned, house, city)
        room = _match_group(_ROOM_RE, cleaned)

        if city:
            city = city.strip(" .,")
            if city.lower().replace(".", "") in {
                "переулок",
                "пер",
                "улица",
                "ул",
                "проспект",
                "пр-кт",
                "пркт",
                "пр",
                "шоссе",
                "ш",
                "бульвар",
                "б-р",
                "дом",
                "д",
                "корпус",
                "строение",
            }:
                city = ""
        if street:
            street = street.strip(" .,")
            street = _expand_street_abbrev(street)
            # «пр-кт» / «ул» сами по себе — не улица
            if street.lower().replace(".", "").replace(" ", "") in {
                "пр-кт",
                "пркт",
                "пр",
                "проспект",
                "ул",
                "улица",
                "пер",
                "переулок",
                "ш",
                "шоссе",
                "б-р",
                "бр",
                "бульвар",
                "наб",
                "проезд",
                "пл",
            }:
                street = ""

        parts = [p for p in (region, city, street, house, building, room) if p]
        normalized = ", ".join(parts) if parts else cleaned

        return AddressParts(
            raw=text,
            normalized=normalized,
            region=region or "",
            city=city or "",
            street=street or "",
            house=house or "",
            building=building or "",
            room=room or "",
            postal_code=postal or "",
            source="stub",
        )


def _match_group(pattern: re.Pattern[str], text: str) -> str:
    m = pattern.search(text)
    return m.group(1).strip() if m else ""


class AhunterClient:
    """HTTP-клиент Ahunter с fallback на stub."""

    def __init__(
        self,
        url: str | None = None,
        api_key: str | None = None,
        timeout: float = 10.0,
    ) -> None:
        self.url = (url or os.getenv("AHUNTER_URL") or "").rstrip("/")
        self.api_key = api_key or os.getenv("AHUNTER_API_KEY") or ""
        self.timeout = timeout
        self._stub = StubAddressNormalizer()

    @property
    def is_configured(self) -> bool:
        return bool(self.url and self.api_key)

    def normalize_address(self, raw: str | None) -> AddressParts:
        text = str(raw or "").strip()
        if not text:
            return AddressParts(source="ahunter" if self.is_configured else "stub")

        if not self.is_configured:
            return self._stub.normalize_address(text)

        try:
            headers = {
                "Authorization": f"Bearer {self.api_key}",
                "X-API-Key": self.api_key,
                "Content-Type": "application/json",
            }
            resp = requests.post(
                f"{self.url}/normalize",
                json={"query": text},
                headers=headers,
                timeout=self.timeout,
            )
            resp.raise_for_status()
            data = resp.json()
            return AddressParts(
                raw=text,
                normalized=str(data.get("normalized") or data.get("result") or text),
                region=str(data.get("region") or ""),
                city=str(data.get("city") or data.get("settlement") or ""),
                street=str(data.get("street") or ""),
                house=str(data.get("house") or ""),
                building=str(data.get("building") or data.get("corpus") or ""),
                room=str(data.get("room") or data.get("flat") or ""),
                postal_code=str(data.get("postal_code") or data.get("zip") or ""),
                source="ahunter",
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("Ahunter недоступен (%s), используем stub", exc)
            parts = self._stub.normalize_address(text)
            parts.source = "stub_fallback"
            return parts


def get_address_normalizer() -> AddressNormalizer:
    client = AhunterClient()
    if client.is_configured:
        logger.info("Адресный нормализатор: Ahunter")
        return client
    logger.info("Адресный нормализатор: stub")
    return StubAddressNormalizer()
