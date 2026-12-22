"""Лист «Result_Service_Lab»: вид как у Mainslab, данные — наши.

База — 28 колонок Result_Mains_Lab (так же называются и в том же порядке).
Расширения (Вкладка, ФОЗЛ по ТЗ, Предупреждение: ФОЗЛ, Франшиза,
Наличие ЛПУ в текущем договоре) добавляются, только если есть источник,
и подсвечиваются при экспорте: данные задания и данные договора — разными
цветами, с легендой справа от таблицы.

Строки — только ЛПУ из ТЗ (имя/адрес заполнены). Эталон Result_Mains_Lab
не читается и не копируется: всё собирается из наших матчей и справочника.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

import pandas as pd

from src.config_utils import load_matching_config
from src.match import (
    STATUS_MULTI,
    STATUS_NOT_FOUND,
    STATUS_REVIEW,
    _infer_vmp_from_name,
    _known_vmp_codes,
    _parse_vmp_codes,
)
from src.normalize import normalize_header_cell

logger = logging.getLogger(__name__)

RESULT_SHEET_NAME = "Result_Service_Lab"

# База 1:1 с Result_Mains_Lab (без условной «Вкладки» после ID)
BASE_COLUMNS = [
    "ID исх",
    "ID",
    "Программа",
    "Возраст",
    "Риск",
    "Город",
    "Наименование ЛПУ",
    "Адрес ЛПУ",
    "predicted_code",
    "Уверенность модели",
    "Наименование ЛПУ СК",
    "Краткое наименование СК",
    "Адрес ЛПУ СК",
    "Риски из запроса",
    "Возраст из запроса",
    "Риски из базы",
    "Возраст из базы",
    "ГО/ТО",
    "ФОЗЛ",
    "Статус",
    "Рейтинг",
    "Комментарий",
    "Предупреждение: возраст",
    "Предупреждение: риски",
    "Комментарий: адрес ЛПУ",
    "Комментарий: наименование ЛПУ",
    "Проработать",
    "Регион",
]

# Расширения Mainslab, которые появляются при наличии данных.
TASK_EXTENSION_COLUMNS = [
    "Вкладка",
    "ФОЗЛ по ТЗ",
    "Предупреждение: ФОЗЛ",
    "Франшиза",
]
CONTRACT_EXTENSION_COLUMNS = [
    "Наличие ЛПУ в текущем договоре",
]
EXTENSION_COLUMNS = [*TASK_EXTENSION_COLUMNS, *CONTRACT_EXTENSION_COLUMNS]

_ADDRESS_MARKERS = (
    "Другой город",
    "Тот же дом, другая улица",
    "Другая улица",
    "Другой дом",
    "Организация есть, улица другая",
    "Улица слабо совпала",
)
_NAME_MARKERS = (
    "название слабое",
    "Имя совпало по токенам",
    "Ключевые токены имени не покрыты",
    "Бренд запроса не найден",
    "Организация совпала",
)
_GROUP_TITLE_RE = re.compile(r"^(дет|взросл|программ)", re.IGNORECASE)
_AGE_RANGE_RE = re.compile(r"(\d+)\s*[-–—]\s*(\d+)")


@dataclass
class ResultSheetInput:
    """Один лист ТЗ: строки задания и наши результаты сверки по ним."""

    sheet_name: str
    z_df: pd.DataFrame
    matches: Sequence[Any]
    checks: Sequence[Any] | None = None
    header_row: int = 0
    raw: pd.DataFrame | None = None
    mapping: Mapping[str, Any] | None = None


def build_result_page(
    sheets: Sequence[ResultSheetInput],
    *,
    contract_present: bool = False,
    keep_row_index: bool = False,
) -> pd.DataFrame:
    """Собирает единый DataFrame страницы результата.

    keep_row_index=True добавляет служебную «_row_index» — позицию строки
    в исходном листе задания (для переноса колонок в лист «Задание»).
    """
    cfg = load_matching_config()
    known = _known_vmp_codes(cfg)
    glossary = list(((cfg.get("glossary") or {}).get("vmp") or {}).keys())

    frames: list[tuple[str, list[dict[str, Any]], bool, bool]] = []
    for sheet in sheets:
        built = _sheet_rows(
            sheet,
            cfg=cfg,
            known=known,
            glossary=glossary,
            contract_present=contract_present,
        )
        if built is not None and built[1]:
            frames.append((sheet.sheet_name, built[1], built[0], built[2]))

    if not frames:
        return pd.DataFrame(columns=BASE_COLUMNS)

    multi_sheet = len(frames) > 1
    has_fozl = any(f[3] for f in frames)
    has_franchise = any(any(r.get("Франшиза") for r in f[1]) for f in frames)

    id_ord = 0
    for _name, rows, _franchise_flag, _fozl_flag in frames:
        for row in rows:
            row["ID"] = id_ord
            id_ord += 1

    columns = ["ID исх", "ID"]
    if multi_sheet:
        columns.append("Вкладка")
    columns += [c for c in BASE_COLUMNS if c not in {"ID исх", "ID"}]
    if has_fozl:
        columns += ["ФОЗЛ по ТЗ", "Предупреждение: ФОЗЛ"]
    if has_franchise:
        columns.append("Франшиза")
    if contract_present:
        columns.append("Наличие ЛПУ в текущем договоре")
    if keep_row_index:
        columns.append("_row_index")

    out = pd.DataFrame([r for _n, rows, _f, _z in frames for r in rows])
    out = out.reindex(columns=columns)
    logger.info(
        "Result_Service_Lab: %s строк, %s колонок (расширения: %s)",
        len(out),
        len(columns),
        ", ".join(c for c in columns if c in EXTENSION_COLUMNS) or "нет",
    )
    return out


def _sheet_rows(
    sheet: ResultSheetInput,
    *,
    cfg: dict[str, Any],
    known: set[str],
    glossary: list[str],
    contract_present: bool,
) -> tuple[bool, list[dict[str, Any]], bool] | None:
    """(есть франшиза, строки, есть колонка ФОЗЛ ТЗ)."""
    df = sheet.z_df
    if df is None or len(df) == 0:
        return None
    mapping = dict(sheet.mapping or {})
    risk_col = _request_risk_col(df)
    program_col = _program_col(df)
    franchise_col = _franchise_col(df)
    fozl_col = _fozl_col(df)
    age_col, age_pos_col = _age_columns(df, sheet)
    group_col = _headerless_group_col(df)
    id_col = _id_source_col(df)
    title = _section_title(sheet.raw, sheet.header_row, df)
    fallback_program = (
        f"Программа {sheet.sheet_name}"
        if re.match(r"^\s*\d", sheet.sheet_name or "")
        else (sheet.sheet_name or "")
    )
    default_franchise = _sheet_franchise_title(sheet.raw, sheet.header_row)

    spec: dict[str, Any] | None = None
    if contract_present:
        from src.contract_lpu import result_column_spec

        spec = result_column_spec()

    rows: list[dict[str, Any]] = []
    any_franchise = False
    matches = list(sheet.matches or [])
    # Как в Result_Mains_Lab: имя показываем из исходной колонки маппинга.
    # Если в ТЗ одна общая колонка «наименование, адрес» — она идёт в имя,
    # адрес остаётся «-»; отдельная колонка адреса, если есть, берётся как есть.
    raw_name_col = mapping.get("name") or mapping.get("name_and_address")
    raw_addr_col = mapping.get("address")
    combined_only = bool(mapping.get("name_and_address")) and not raw_addr_col

    for i in range(len(df)):
        rec = df.iloc[i]
        if bool(rec.get("_merged_continuation")):
            continue
        name = _val(rec.get("_lpu_name"))
        address = _val(rec.get("_lpu_address"))
        display_name = (_val(rec.get(raw_name_col)) if raw_name_col else "") or name
        if combined_only:
            display_addr = ""
        else:
            display_addr = (_val(rec.get(raw_addr_col)) if raw_addr_col else "") or address
        if not display_name and not display_addr:
            continue
        if _is_total_row(display_name):
            continue
        match = matches[i] if i < len(matches) else None
        enrich = dict(getattr(match, "enrich", None) or {})

        group = _val(rec.get(group_col)) if group_col else ""
        prog = _val(rec.get(program_col)) if program_col else ""
        program = _join_program(
            group, prog, title, fallback_program, sheet.sheet_name
        )

        age_raw = _val(rec.get(age_pos_col or age_col)) if (age_pos_col or age_col) else ""
        age_display = _age_display(age_raw)
        age_query = _age_query(age_raw)
        if not age_display:
            hint = f"{program} {sheet.sheet_name}".lower().replace("ё", "е")
            if "дет" in hint:
                age_display, age_query = "Дети", age_query or "дети"
            elif "взр" in hint:
                age_display, age_query = "Взрослые", age_query or "взр"
            else:
                age_display, age_query = "Взрослые", age_query or "взр"

        risk_text = _val(rec.get(risk_col)) if risk_col else _val(rec.get("_lpu_vmp"))
        req_codes = _vmp_codes(risk_text, known, cfg)
        req_codes_str = _codes_str(req_codes, glossary)

        base_vmp = _val(enrich.get("vmp"))
        base_codes = _parse_vmp_codes(base_vmp, known)
        base_age = _parse_ages(_val(enrich.get("age_category")))

        age_warn = ""
        if age_query and base_age and age_query not in base_age:
            age_warn = f"Нет возраста: {age_query}"
        missing = [c for c in glossary if c in req_codes and c not in base_codes]
        risk_warn = "; ".join(f"{c} не оказывается в ЛПУ" for c in missing)

        addr_note = _address_note(match, name, address)
        full_name = _val(enrich.get("name_full")) or _val(getattr(match, "matched_name", ""))
        name_note = _name_note(match, full_name)

        fozl_req = _val(rec.get(fozl_col)) if fozl_col else ""
        fozl_warn = _fozl_warning(fozl_req, _val(enrich.get("fozl")))

        franchise = _franchise_display(
            _franchise_for_row(df, i, franchise_col, default_franchise)
        )
        if franchise:
            any_franchise = True

        row: dict[str, Any] = {
            "_row_index": i,
            "ID исх": _id_source_value(rec, id_col, sheet.header_row),
            "Программа": program,
            "Возраст": age_display,
            "Риск": risk_text,
            "Город": _city(rec, mapping, program),
            "Наименование ЛПУ": display_name,
            "Адрес ЛПУ": display_addr or "-",
            "predicted_code": _val(enrich.get("code")) if _matched(match) else "",
            "Уверенность модели": _model_confidence(match),
            "Наименование ЛПУ СК": full_name,
            "Краткое наименование СК": _val(enrich.get("name_short")),
            "Адрес ЛПУ СК": _val(enrich.get("address_list")),
            "Риски из запроса": req_codes_str,
            "Возраст из запроса": age_query,
            "Риски из базы": base_vmp,
            "Возраст из базы": _val(enrich.get("age_category")),
            "ГО/ТО": _val(enrich.get("go_to")),
            "ФОЗЛ": _val(enrich.get("fozl")),
            "Статус": _val(enrich.get("status")),
            "Рейтинг": _val(enrich.get("rating")),
            "Комментарий": _val(getattr(match, "comment", "")),
            "Предупреждение: возраст": age_warn,
            "Предупреждение: риски": risk_warn,
            "Комментарий: адрес ЛПУ": addr_note,
            "Комментарий: наименование ЛПУ": name_note,
            "Регион": _val(enrich.get("region")),
        }
        row["Вкладка"] = sheet.sheet_name
        row["ФОЗЛ по ТЗ"] = fozl_req
        row["Предупреждение: ФОЗЛ"] = fozl_warn
        row["Франшиза"] = franchise
        if contract_present:
            row["Наличие ЛПУ в текущем договоре"] = _contract_value(
                sheet.checks, i, spec
            )
        row["Проработать"] = _work_note(
            match,
            contract_value=row.get("Наличие ЛПУ в текущем договоре", ""),
            liquid=_is_liquid(row.get("Статус", "")),
            extra=[age_warn, risk_warn],
        )
        rows.append(row)

    return any_franchise, rows, bool(fozl_col)


def _matched(match: Any) -> bool:
    status = str(getattr(match, "status", "") or "")
    return status not in {"", STATUS_NOT_FOUND, "Нет данных в строке"}


def _model_confidence(match: Any) -> Any:
    if not _matched(match):
        return ""
    try:
        return round(float(match.confidence) / 100.0, 6)
    except (TypeError, ValueError):
        return ""


def _js_trim(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def _val(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and pd.isna(value):
        return ""
    text = str(value).strip()
    return "" if text.lower() in {"nan", "none"} else text


def _is_total_row(name: str) -> bool:
    """Строка-итог («Итого страховая премия…») — не ЛПУ."""
    low = (name or "").strip().lower().replace("ё", "е")
    return bool(re.match(r"^(итого|всего)\b", low))


def _join_program(
    group: str, program: str, title: str, fallback: str, sheet_name: str
) -> str:
    parts: list[str] = []
    if group:
        parts.append(group)
    if program and (not group or program.lower() != group.lower()):
        parts.append(program)
    if not parts and title:
        if re.fullmatch(r"Программа\s*\d+\.?", title, re.IGNORECASE):
            tail = re.sub(r"^\s*\d+[\.\)\s]*", "", sheet_name or "").strip()
            title = f"{title} {tail}".strip()
        parts.append(title)
    text = " / ".join(parts) if parts else fallback
    return re.sub(r"\s+", " ", text).strip()


def _join_header_col(df: pd.DataFrame, words: Sequence[str]) -> str | None:
    for col in df.columns:
        if str(col).startswith("_"):
            continue
        key = normalize_header_cell(col)
        if all(w in key for w in words):
            return str(col)
    return None


def _program_col(df: pd.DataFrame) -> str | None:
    return _join_header_col(df, ("программ",))


def _request_risk_col(df: pd.DataFrame) -> str | None:
    best: str | None = None
    for col in df.columns:
        if str(col).startswith("_"):
            continue
        key = normalize_header_cell(col)
        if key == "вмп":
            continue
        if "вид" in key and "помощ" in key:
            return str(col)
        if "услуг" in key and ("вид" in key or "риск" in key):
            best = best or str(col)
        elif "риск" in key and "запрос" not in key and "баз" not in key:
            best = best or str(col)
    return best


def _franchise_col(df: pd.DataFrame) -> str | None:
    return _join_header_col(df, ("франшиз",))


def _fozl_col(df: pd.DataFrame) -> str | None:
    return _join_header_col(df, ("фозл",))


def _id_source_col(df: pd.DataFrame) -> str | None:
    for col in df.columns:
        if str(col).startswith("_"):
            continue
        key = normalize_header_cell(col)
        if key in {"id исх", "id исходный", "номер исх"}:
            return str(col)
        if "исх" in key and "id" in key:
            return str(col)
    return None


def _headerless_group_col(df: pd.DataFrame) -> str | None:
    for col in df.columns:
        name = str(col)
        if not re.fullmatch(r"col_\d+", name):
            continue
        vals = [_val(v) for v in df[col].tolist()]
        vals = [v for v in vals if v]
        if not vals:
            continue
        sample = vals[:200]
        hits = sum(1 for v in sample if _GROUP_TITLE_RE.match(v) and len(v) <= 60)
        if hits >= 0.6 * len(sample):
            return name
    return None


def _age_columns(
    df: pd.DataFrame, sheet: ResultSheetInput
) -> tuple[str | None, str | None]:
    """(колонка возрастной категории, колонка «год/лет» из второй строки шапки)."""
    mapping = dict(sheet.mapping or {})
    age_col = mapping.get("age_category")
    if age_col and age_col in df.columns:
        return str(age_col), None
    raw = sheet.raw
    header_row = int(sheet.header_row or 0)
    if raw is not None:
        width = raw.shape[1]
        for r in (header_row, header_row + 1):
            if r >= len(raw):
                continue
            cells = raw.iloc[r].tolist()
            for c, cell in enumerate(cells[:width]):
                key = normalize_header_cell(cell)
                if "возраст" in key:
                    pos = c + 1  # перед колонками вставлен _source_row
                    if pos < len(df.columns):
                        return None, str(df.columns[pos])
    for col in df.columns:
        if str(col).startswith("_") or not re.fullmatch(r"col_\d+", str(col)):
            continue
        vals = [_val(v) for v in df[col].tolist()]
        vals = [v for v in vals if v][:100]
        if not vals:
            continue
        hits = sum(
            1
            for v in vals
            if re.search(r"лет|год|взр|дет", v.lower().replace("ё", "е"))
        )
        if hits >= 0.6 * len(vals):
            return None, str(col)
    return None, None


def _section_title(
    raw: pd.DataFrame | None, header_row: int, df: pd.DataFrame
) -> str:
    if raw is None:
        return ""
    ncols = min(3, df.shape[1] - 1 if df.shape[1] > 1 else 1)
    for r in range(max(0, header_row)):
        for c in range(ncols):
            if c >= raw.shape[1]:
                continue
            text = _val(raw.iloc[r, c])
            if not text:
                continue
            low = text.lower().replace("ё", "е")
            if low.startswith(
                (
                    "франшиз",
                    "перечень",
                    "внимание",
                    "обслуживан",
                    "наименован",
                    "адрес",
                    "страхов",
                    "возможность",
                    "тип ",
                )
            ):
                continue
            if re.fullmatch(r"[\d\s.,№/\-]+", text):
                continue
            return text
    return ""


def _sheet_franchise_title(raw: pd.DataFrame | None, header_row: int) -> str:
    if raw is None:
        return ""
    for r in range(max(0, min(header_row, len(raw)))):
        for value in raw.iloc[r].tolist():
            text = _val(value)
            low = text.lower().replace("ё", "е")
            if "франшиз" in low and ("%" in text or re.search(r"\d", text)):
                return text
    return ""


def _franchise_for_row(
    df: pd.DataFrame,
    i: int,
    franchise_col: str | None,
    default: str,
) -> str:
    if franchise_col:
        explicit = _val(df.iloc[i].get(franchise_col))
        if explicit:
            return explicit
    base_cols = [c for c in df.columns if not str(c).startswith("_")]
    j = i + 1
    while j < len(df) and j <= i + 5:
        rec = df.iloc[j]
        if not bool(rec.get("_merged_continuation")) and (
            _val(rec.get("_lpu_name")) or _val(rec.get("_lpu_address"))
        ):
            break
        if franchise_col:
            value = _val(rec.get(franchise_col))
            if value:
                return value
        for col in base_cols:
            text = _val(rec.get(col))
            if text and "франшиз" in text.lower().replace("ё", "е"):
                return text
        j += 1
    return default


_FRANCHISE_NUMBER_RE = re.compile(r"[-+]?\d+(?:[.,]\d+)?")


def _franchise_display(value: object) -> str:
    """Доля (0,1) → проценты (10%), уже проценты оставляет как есть."""
    text = _val(value).strip()
    if not text or "%" in text:
        return text
    match = _FRANCHISE_NUMBER_RE.search(text)
    if match is None:
        return text
    try:
        number = float(match.group(0).replace(",", "."))
    except ValueError:
        return text
    if not 0 < abs(number) <= 1:
        return f"{text}%"
    percent = f"{round(number * 100, 4):g}"
    return f"{text[:match.start()]}{percent}%{text[match.end():]}".strip()


def _age_display(text: str) -> str:
    low = (text or "").lower().replace("ё", "е")
    if not low:
        return ""
    if "взр" in low:
        return "Взрослые"
    m = _AGE_RANGE_RE.search(low)
    if m:
        try:
            return "Дети после года" if int(m.group(1)) >= 1 else "Дети до года"
        except ValueError:
            return "Дети"
    if "до года" in low or "0-1" in low:
        return "Дети до года"
    if "дет" in low:
        return "Дети"
    if "лет" in low or "год" in low:
        return "Дети"
    return ""


def _age_query(text: str) -> str:
    low = (text or "").lower().replace("ё", "е")
    if not low:
        return ""
    if "взр" in low:
        return "взр"
    if "дет" in low or "лет" in low or "год" in low or _AGE_RANGE_RE.search(low):
        return "дети"
    return ""


def _parse_ages(text: str) -> set[str]:
    low = (text or "").lower().replace("ё", "е")
    out: set[str] = set()
    if "взр" in low:
        out.add("взр")
    if "дет" in low:
        out.add("дети")
    return out


def _vmp_codes(text: str, known: set[str], cfg: dict[str, Any]) -> set[str]:
    return _parse_vmp_codes(text, known) | _infer_vmp_from_name(text, cfg)


def _codes_str(codes: set[str], glossary: list[str]) -> str:
    if not codes:
        return ""
    ordered = [c for c in glossary if c in codes]
    extra = sorted(codes - set(ordered))
    return "/ ".join([*ordered, *extra])


def _address_note(match: Any, name: str, address: str) -> str:
    status = str(getattr(match, "status", "") or "")
    comment = str(getattr(match, "comment", "") or "")
    if status == STATUS_NOT_FOUND and (name or address):
        return f"Нет данного адреса в БД: {address or '-'}"
    hits = [m for m in _ADDRESS_MARKERS if m in comment]
    return "; ".join(hits)


def _name_note(match: Any, full_name: str) -> str:
    if not _matched(match) or not full_name:
        return ""
    comment = str(getattr(match, "comment", "") or "")
    if any(m in comment for m in _NAME_MARKERS):
        return f"Корректное наименование: {full_name}"
    return ""


def _fozl_warning(request: str, base: str) -> str:
    req = _fozl_tokens(request)
    have = _fozl_tokens(base)
    if not req or not have or req <= have:
        return ""
    req_txt = re.sub(r"\s+", ", ", request).strip(" ,")
    return f"ФОЗЛ по ТЗ: {req_txt}; в базе: {_js_trim(base)}"


def _fozl_tokens(text: str) -> set[str]:
    raw = (text or "").upper().replace("Ё", "Е")
    if not raw or raw.strip() in {"-", "НЕТ", "NAN", "NONE"}:
        return set()
    tokens = set(re.findall(r"ПД|ГП", raw))
    return tokens


def _city(rec: pd.Series, mapping: Mapping[str, Any], program: str = "") -> str:
    city = _val(rec.get("_lpu_city"))
    if city:
        return city
    col = mapping.get("city")
    if col and col in rec.index:
        city = _val(rec.get(col))
        if city:
            return city
    city = _city_from_address(_val(rec.get("_lpu_address")))
    if city:
        return city
    tail = re.sub(r"^Программа\s*\d+\.?\s*", "", program or "", flags=re.IGNORECASE)
    return tail.strip()


def _city_from_address(address: str) -> str:
    if not address:
        return ""
    m = re.search(
        r"(?:^|,\s*)(?:г\.?\s*|город\s+)([A-Za-zА-Яа-яЁё][\w\-\s]{1,40}?)(?=,|$)",
        address,
    )
    if m:
        return _title_city(m.group(1))
    m = re.match(r"^\s*([A-Za-zА-Яа-яЁё][\w\-\s]{2,30}?)\s*,", address)
    if m:
        low = m.group(1).lower()
        if not re.search(r"обл|край|респ|росси|ул|пер|про|бул|шос|дом|наб|проезд", low):
            return _title_city(m.group(1))
    return ""


def _title_city(text: str) -> str:
    text = re.sub(r"\s+", " ", text).strip(" .,-")
    if not text:
        return ""
    return text[0].upper() + text[1:]


def _id_source_value(rec: pd.Series, id_col: str | None, header_row: int) -> Any:
    if id_col:
        value = rec.get(id_col)
        if _val(value):
            return value if isinstance(value, (int, float)) else _val(value)
    source_row = rec.get("_source_row")
    try:
        return int(source_row) - int(header_row) - 1
    except (TypeError, ValueError):
        return ""


def _contract_value(
    checks: Sequence[Any] | None, i: int, spec: dict[str, Any] | None
) -> str:
    if not checks or spec is None or i >= len(checks):
        return "-"
    status = str(getattr(checks[i], "status", "") or "")
    if status == spec.get("found"):
        return "да"
    if status == spec.get("not_found"):
        return "нет"
    return "-"


def _is_liquid(status: str) -> bool:
    return "ЛИКВИД" in (status or "").upper()


def _work_note(
    match: Any,
    *,
    contract_value: str,
    liquid: bool,
    extra: Sequence[str],
) -> str:
    reasons: list[str] = []
    if contract_value == "нет":
        reasons.append("Нет договора")
    if liquid:
        reasons.append("ЛИКВИДИРОВАНО")
    for text in extra:
        if text and text not in reasons:
            reasons.append(text)
    status = str(getattr(match, "status", "") or "")
    if status == STATUS_NOT_FOUND:
        reasons.append("Не найдено")
    elif status == STATUS_MULTI:
        reasons.append("Много вариантов")
    elif status == STATUS_REVIEW:
        reasons.append("Низкая уверенность")
    return "; ".join(dict.fromkeys(r for r in reasons if r))
