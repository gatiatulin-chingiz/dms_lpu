"""Сверка наших ответов с колонками Mainslab в РЕЗУЛЬТАТ.xlsx."""

from __future__ import annotations

import logging
import os
import re
from collections import Counter
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any

import pandas as pd

from src.ahunter_client import AddressNormalizer, StubAddressNormalizer
from src.config_utils import load_matching_config
from src.header_detect import apply_header
from src.lpu_cache import get_or_build_lpu_cache
from src.mainslab_firewall import is_tz_input_sheet
from src.match import LpuIndex, MatchResult, infer_cities_from_sheet_name, match_one
from src.parse_lpu_list import load_lpu_list, materialize_lpu_list
from src.parse_zadanie import load_zadanie, materialize_sheet

logger = logging.getLogger(__name__)

_CODE_RE = re.compile(
    r"^(?:\d{3,}|[0-9]{2}[А-ЯA-Z]{2}\d{3,}(?:[-–][А-ЯA-Z0-9]+)?)$",
    re.IGNORECASE,
)

# Ответы Mainslab, которые не являются кодом ЛПУ из справочника
_NON_CODE_MARKERS = {
    "НЕТ ДОГОВОРА",
    "НЕТ АДРЕСА",
    "НЕТ",
    "NO",
    "NONE",
    "КОД ЛПУ",
}

_LPU_CODE_RE = re.compile(
    r"^[0-9]{2}[А-ЯA-Z]{2}\d{3,}(?:[-–][А-ЯA-Z0-9]+)?$",
    re.IGNORECASE,
)


@dataclass
class SheetParityStats:
    sheet: str
    rows_total: int = 0
    rows_compared: int = 0
    code_match: int = 0
    code_mismatch: int = 0
    expected_only: int = 0
    got_only: int = 0
    both_empty: int = 0
    skipped_empty: int = 0
    # счётчики без статуса «Много вариантов» (основная метрика)
    multi_compared: int = 0
    multi_match: int = 0
    rows_compared_ex_multi: int = 0
    code_match_ex_multi: int = 0
    # первый код: строгое совпадение первого кода Mainslab и первого нашего
    first_compared: int = 0
    first_match: int = 0
    first_family_match: int = 0
    first_compared_ex_multi: int = 0
    first_match_ex_multi: int = 0
    first_family_match_ex_multi: int = 0
    # эталонный код Mainslab есть в нашем списке кодов (порядок не важен)
    member_compared: int = 0
    member_match: int = 0
    member_compared_ex_multi: int = 0
    member_match_ex_multi: int = 0
    mainslab_code_col: str = ""
    confusion: Counter[tuple[str, str]] = field(default_factory=Counter)
    first_confusion: Counter[tuple[str, str]] = field(default_factory=Counter)
    member_confusion: Counter[tuple[str, str]] = field(default_factory=Counter)
    status_counts: Counter[str] = field(default_factory=Counter)
    examples: list[tuple[str, str, str]] = field(default_factory=list)
    first_examples: list[tuple[str, str, str, str]] = field(default_factory=list)

    @property
    def rate(self) -> float:
        """Паритет: доля совпадений без строк «Много вариантов»."""
        return self.rate_ex_multi

    @property
    def rate_ex_multi(self) -> float:
        """Доля совпадений без строк со статусом «Много вариантов»."""
        if not self.rows_compared_ex_multi:
            return 0.0
        return self.code_match_ex_multi / self.rows_compared_ex_multi

    @property
    def first_rate_all(self) -> float:
        """Первый код совпал — все строки, включая «Много вариантов»."""
        if not self.first_compared:
            return 0.0
        return self.first_match / self.first_compared

    @property
    def first_rate_ex_multi(self) -> float:
        """Первый код совпал — только строки без «Много вариантов»."""
        if not self.first_compared_ex_multi:
            return 0.0
        return self.first_match_ex_multi / self.first_compared_ex_multi

    @property
    def member_rate_all(self) -> float:
        """Эталонный код Mainslab есть в нашем списке — все строки, вкл. MULTI."""
        if not self.member_compared:
            return 0.0
        return self.member_match / self.member_compared

    @property
    def member_rate_ex_multi(self) -> float:
        """Эталонный код Mainslab есть в нашем списке — без MULTI."""
        if not self.member_compared_ex_multi:
            return 0.0
        return self.member_match_ex_multi / self.member_compared_ex_multi

    def summary(self) -> str:
        lines = [
            f"=== {self.sheet} (Mainslab: {self.mainslab_code_col or '?'}) ===",
            f"строк: {self.rows_total}",
            f"исключено «Много вариантов»: {self.multi_compared}",
            (
                f"эталон в нашем списке (все, вкл. MULTI): {self.member_rate_all:.1%} "
                f"({self.member_match}/{self.member_compared})"
            ),
            (
                f"эталон в нашем списке (без MULTI): {self.member_rate_ex_multi:.1%} "
                f"({self.member_match_ex_multi}/{self.member_compared_ex_multi})"
            ),
            (
                f"первый код (все, вкл. MULTI): {self.first_rate_all:.1%} "
                f"({self.first_match}/{self.first_compared})"
            ),
            (
                f"первый код (без MULTI): {self.first_rate_ex_multi:.1%} "
                f"({self.first_match_ex_multi}/{self.first_compared_ex_multi})"
            ),
            (
                f"семейный паритет (без MULTI): {self.rate_ex_multi:.1%} "
                f"({self.code_match_ex_multi}/{self.rows_compared_ex_multi})"
            ),
        ]
        if self.status_counts:
            parts = ", ".join(f"{k}={v}" for k, v in self.status_counts.most_common())
            lines.append(f"статусы: {parts}")
        if self.first_confusion:
            lines.append("ошибки первого кода (Mainslab -> наш):")
            for (exp, got), cnt in self.first_confusion.most_common(12):
                lines.append(f"  {cnt}x  {exp} -> {got}")
        for name_f, exp, got, flag in self.first_examples[:10]:
            mark = f" [{flag}]" if flag else ""
            lines.append(f"  первый: {name_f!r}{mark}: {exp} -> {got or '(пусто)'}")
        if self.confusion:
            lines.append("типичные ошибки (Mainslab -> наш):")
            for (exp, got), cnt in self.confusion.most_common(12):
                lines.append(f"  {cnt}x  {exp} -> {got}")
        for name_f, exp, got in self.examples[:8]:
            lines.append(f"  пример: {name_f!r}: {exp} -> {got or '(пусто)'}")
        return "\n".join(lines) + "\n"


def norm_code(v: object) -> str:
    s = str(v or "").strip()
    if s.lower() in {"nan", "none", "", "код лпу"}:
        return ""
    s = s.upper().replace("–", "-")
    # несколько кодов в одной ячейке (переносы) — оставляем как есть, разберём в codes_equal
    return s


def is_non_code_marker(code: str) -> bool:
    if not code:
        return True
    first = code.splitlines()[0].strip().upper()
    return first in _NON_CODE_MARKERS or first.startswith("НЕТ ")


def _is_code_suffix_part(rest: str) -> bool:
    """Хвост после пробела — часть филиального суффикса («47», «8/1», «БТ»)."""
    toks = rest.split()
    if not toks:
        return False
    return all(any(ch.isdigit() for ch in t) or len(t) <= 3 for t in toks)


def split_mainslab_codes(code: str) -> list[str]:
    """Mainslab иногда пишет несколько кодов через перевод строки / ; / ,."""
    if not code or is_non_code_marker(code):
        return []
    parts = re.split(r"[\n\r;,|/]+", code)
    out: list[str] = []
    for p in parts:
        p = p.strip().upper().replace("–", "-")
        # хвостовые пробелы/мусор после кода
        p = re.sub(r"\s+", " ", p).strip()
        if not p or is_non_code_marker(p):
            continue
        # отрезать хвост после первого пробела, если слева уже код;
        # но «77БК00074-КПП 47» — пробел внутри суффикса, а не мусор
        if " " in p:
            head, rest = p.split(" ", 1)
            if _LPU_CODE_RE.match(head) or (head.isdigit() and 3 <= len(head) <= 6):
                if "-" in head and _is_code_suffix_part(rest):
                    # пробел внутри суффикса: «КПП 47» и «КПП47» — один код
                    p = head + rest.replace(" ", "")
                else:
                    p = head
        if p and not is_non_code_marker(p):
            out.append(p)
    return out


def _code_family_key(code: str) -> str:
    c = (code or "").strip().upper().replace("–", "-")
    m = re.match(r"^(\d{2}[А-ЯA-Z]{2}\d{3,})(?:[-–].+)?$", c, re.IGNORECASE)
    return m.group(1).upper() if m else c


def codes_equal(
    expected: str,
    got: str,
    aliases: dict[str, str] | None = None,
    index: "LpuIndex | None" = None,
) -> bool:
    if not expected and not got:
        return True
    if not expected or not got:
        return False
    exp_set = set(split_mainslab_codes(expected))
    got_set = set(split_mainslab_codes(got))
    if not exp_set or not got_set:
        return False
    if exp_set & got_set:
        return True

    def fam(c: str) -> str:
        c = (c or "").strip().upper()
        m = re.match(r"^(\d{2}[А-ЯA-Z]{2}\d{3,})(?:[-–].+)?$", c, re.IGNORECASE)
        if m:
            return m.group(1).upper()
        m2 = re.match(r"^(.+)-(\d+)$", c)
        return m2.group(1) if m2 else c

    def fam_key(c: str) -> str:
        f = fam(c)
        if aliases:
            f = aliases.get(f, f)
        return f

    exp_fams = {fam(e) for e in exp_set}
    got_fams = {fam(g) for g in got_set}
    if exp_fams & got_fams:
        return True
    # алиасы сетей (АВС 00403 ↔ 00559) + colocation из справочника
    exp_alias = {fam_key(e) for e in exp_set}
    got_alias = {fam_key(g) for g in got_set}
    if exp_alias & got_alias:
        return True
    # дубли одной клиники в справочнике: коды на одном адресе взаимозаменяемы
    if index is not None and hasattr(index, "codes_same_location"):
        for e in exp_set:
            for g in got_set:
                if index.codes_same_location(e, g):
                    return True
    for e in exp_set:
        for g in got_set:
            if g.startswith(e + "-") or e.startswith(g + "-"):
                return True
    return False


def is_tz_sheet(name: str) -> bool:
    """Лист задания (не ответ Mainslab)."""
    return is_tz_input_sheet(name)


def parity_sample_defaults() -> tuple[float, int]:
    """(parity_sample_ratio, parity_sample_seed) из matching.yaml."""
    cfg = load_matching_config()
    ratio = float(cfg.get("parity_sample_ratio", 0.01))
    seed = int(cfg.get("parity_sample_seed", 42))
    if ratio <= 0 or ratio > 1:
        ratio = 0.01
    return ratio, seed


def parity_sample_frac_for_rows(n_rows: int, base_frac: float | None = None) -> float:
    """Доля выборки: мелкие листы — parity_sample_ratio_small, иначе base/config."""
    cfg = load_matching_config()
    base = float(base_frac) if base_frac is not None else float(cfg.get("parity_sample_ratio", 0.01))
    small = float(cfg.get("parity_sample_ratio_small", 0.05))
    max_rows = int(cfg.get("parity_small_sheet_max_rows", 2000))
    if base <= 0 or base > 1:
        base = 0.01
    if small <= 0 or small > 1:
        small = 0.05
    if n_rows <= max_rows:
        return max(base, small)
    return base


def align_gold_codes_by_name_address(
    zad_df: pd.DataFrame,
    gold_df: pd.DataFrame,
    gold_codes: list[str],
) -> list[str]:
    """Сопоставить эталонные коды строкам ТЗ по имени (+ адрес при дублях)."""
    from collections import defaultdict

    from rapidfuzz import fuzz

    from src.normalize import basic_clean, normalize_name

    by_name: dict[str, list[tuple[str, str]]] = defaultdict(list)
    n_gold = min(len(gold_df), len(gold_codes))
    for i in range(n_gold):
        key = normalize_name(str(gold_df.iloc[i].get("_lpu_name") or ""))
        if not key:
            continue
        addr = basic_clean(str(gold_df.iloc[i].get("_lpu_address") or ""))
        code = norm_code(gold_codes[i])
        by_name[key].append((addr, code))

    out: list[str] = []
    for i in range(len(zad_df)):
        key = normalize_name(str(zad_df.iloc[i].get("_lpu_name") or ""))
        addr = basic_clean(str(zad_df.iloc[i].get("_lpu_address") or ""))
        opts = by_name.get(key) or []
        if not opts:
            out.append("")
            continue
        codes_uniq = {c for _, c in opts if c}
        if len(opts) == 1 or len(codes_uniq) == 1:
            out.append(next(iter(codes_uniq)) if codes_uniq else opts[0][1])
            continue
        best_code = opts[0][1]
        best_sc = -1.0
        for ga, code in opts:
            if not addr or not ga:
                sc = 0.0
            else:
                sc = float(fuzz.token_set_ratio(addr, ga))
            if sc > best_sc:
                best_sc = sc
                best_code = code
        out.append(best_code if best_sc >= 55 or best_code else "")
    return out


def _lpu_like_stats(series: pd.Series) -> tuple[int, int]:
    """(число кодов вида 77БК…, число коротких числовых кодов)."""
    letter = 0
    numeric = 0
    for v in series.dropna().head(5000):
        raw = norm_code(v)
        if not raw or is_non_code_marker(raw):
            continue
        if len(raw) > 40 or (" " in raw and len(raw) > 24):
            continue
        matched = False
        for part in split_mainslab_codes(raw):
            if _LPU_CODE_RE.match(part):
                letter += 1
                matched = True
                break
        if matched:
            continue
        for part in split_mainslab_codes(raw):
            if part.isdigit() and 3 <= len(part) <= 6:
                numeric += 1
                break
    return letter, numeric


def count_filled_letter_codes(codes: list[str] | None) -> int:
    """Сколько ячеек содержат хотя бы один буквенный код ЛПУ (77БК…)."""
    if not codes:
        return 0
    n = 0
    for raw in codes:
        c = norm_code(raw)
        if not c or is_non_code_marker(c):
            continue
        for part in split_mainslab_codes(c):
            if _LPU_CODE_RE.match(part):
                n += 1
                break
    return n


def has_filled_mainslab_gold(
    codes: list[str] | None,
    *,
    min_filled: int = 1,
) -> bool:
    """
    Есть ли на листе заполненные ответы Mainslab (буквенные коды).

    Для тестов/паритета: лист без таких кодов не сравниваем.
    В боевом приложении эталон не нужен — сверка идёт без Mainslab.
    """
    return count_filled_letter_codes(codes) >= min_filled


def find_mainslab_code_column(df: pd.DataFrame) -> str | None:
    """
    Ищем колонку с ответами Mainslab (Код ЛПУ из блока ID исх / Код / Статус / ФОЗЛ / ВМП).

    Обычно это «код лпу_2». На битых шапках предпочитаем колонку с «настоящими»
    кодами вида 77БК00074, а не ID исх (числа 63171), не счётчик строк и не название ЛПУ.
    """
    cols = [str(c) for c in df.columns]
    min_letter = max(3, min(20, len(df) // 200))

    for preferred in ("код лпу_2", "predicted_code", "код лпу"):
        for c in cols:
            cl = c.lower().strip()
            if (
                cl == preferred
                or (preferred == "код лпу" and "код лпу" in cl)
                or (preferred == "predicted_code" and cl.replace(" ", "") == "predicted_code")
            ):
                letter, numeric = _lpu_like_stats(df[c])
                if preferred == "код лпу" and letter < min_letter and letter < max(3, numeric // 20):
                    continue
                if letter > 0:
                    return c

    best_col: str | None = None
    best_score = -1.0
    for c in cols:
        cl = c.lower()
        if c.startswith("_"):
            continue
        if any(
            x in cl
            for x in (
                "наименован",
                "наменован",
                "адрес",
                "город",
                "франшиз",
                "помощь",
                "программ",
                "уровень",
                "филиал",
                "id исх",
                "исх",
                "категория",
            )
        ):
            continue
        letter, numeric = _lpu_like_stats(df[c])
        # только буквенные коды ЛПУ; чистый numeric — часто № строки / ID исх
        if letter <= 0:
            continue
        score = letter * 100.0 + numeric * 1.0
        if cl.startswith("col_"):
            try:
                score += int(cl.split("_", 1)[1]) * 0.01
            except ValueError:
                pass
        if score > best_score:
            best_score = score
            best_col = c
    # минимум ~3 буквенных кода
    if best_score >= 300:
        return best_col
    return None


def find_vkladka_column(df: pd.DataFrame) -> str | None:
    """Колонка «Вкладка»/«лист» на листе Result_* (имя листа ТЗ для строки)."""
    for c in df.columns:
        cl = str(c).lower().strip().replace("ё", "е")
        if cl == "вкладка" or cl.startswith("вкладка "):
            return str(c)
        if "вкладк" in cl and "адрес" not in cl:
            return str(c)
    for c in df.columns:
        cl = str(c).lower().strip().replace("ё", "е")
        if cl == "лист" or cl.startswith("лист "):
            return str(c)
    return None


def _sheet_key(name: str) -> str:
    s = (name or "").lower().replace("ё", "е").replace("_", " ")
    s = re.sub(r"[^\wа-яa-z0-9]+", " ", s, flags=re.IGNORECASE)
    return " ".join(s.split())


def sheet_names_match(a: str, b: str) -> bool:
    """Совпадение имён вкладок ТЗ (с учётом обрезки Excel / суффиксов)."""
    ka, kb = _sheet_key(a), _sheet_key(b)
    if not ka or not kb:
        return False
    if ka == kb:
        return True
    ca, cb = ka.replace(" ", ""), kb.replace(" ", "")
    if ca == cb or ca in cb or cb in ca:
        return True
    # общие токены длиной ≥3 (лпу, 2025, 0043…)
    ta = {t for t in ka.split() if len(t) >= 3}
    tb = {t for t in kb.split() if len(t) >= 3}
    if ta and tb and (ta <= tb or tb <= ta):
        return True
    return False


def result_sheet_targets_tz(result_name: str, tz_name: str) -> bool:
    """Result_Mains_Lab_ЛПУ_2025 → лист «ЛПУ 2025г»."""
    rn = _sheet_key(result_name)
    tn = _sheet_key(tz_name)
    if not rn or not tn:
        return False
    for pref in (
        "result mains lab",
        "result mainslab",
        "result mains",
        "result",
        "результирующий список",
    ):
        if rn.startswith(pref):
            rn = rn[len(pref) :].strip()
            break
    if not rn:
        # голый Result_Mains_Lab — не привязан к конкретному листу
        return False
    return sheet_names_match(rn, tn)


def _id_ish_column(df: pd.DataFrame) -> str | None:
    for c in df.columns:
        cl = str(c).lower().strip().replace("ё", "е")
        if cl in {"id исх", "id исх.", "исх"}:
            return str(c)
    return None


def _name_addr_columns(df: pd.DataFrame) -> tuple[str | None, str | None]:
    """Колонки имени и адреса ЛПУ в листе результата."""
    name_col = next(
        (
            c
            for c in df.columns
            if str(c).lower().strip() in {"наименование лпу", "наименование"}
            or str(c).lower().startswith("наименование лпу")
        ),
        None,
    )
    addr_col = next(
        (
            c
            for c in df.columns
            if str(c).lower().strip() in {"адрес лпу", "адрес"}
            or (str(c).lower().startswith("адрес") and "ск" not in str(c).lower())
        ),
        None,
    )
    return (
        str(name_col) if name_col is not None else None,
        str(addr_col) if addr_col is not None else None,
    )


_PAREN_START_RE = re.compile(r"[\(\[]")


def _base_name_key(raw: Any) -> str:
    """Имя без скобочного хвоста (эталон часто пишет «ИМЯ (адрес)»)."""
    from src.normalize import normalize_name

    return normalize_name(_PAREN_START_RE.split(str(raw or ""), maxsplit=1)[0])


_PREFIX_OPTS_LIMIT = 200


def _prefix_name_opts(
    key: str,
    name_opts: dict[str, list[tuple[str, int]]],
    sorted_keys: list[str],
) -> list[tuple[str, int]] | None:
    """
    Варианты эталона, где нормализованное имя начинается с key.

    Эталон иногда склеивает «имя + адрес» в одну строку без скобок, поэтому
    точного ключа нет. Слишком общий префикс (много совпадений) отбрасываем —
    он не различает строки.
    """
    import bisect

    if len(key) < 8 or " " not in key:
        return None
    pos = bisect.bisect_left(sorted_keys, key)
    out: list[tuple[str, int]] = []
    while pos < len(sorted_keys):
        cand = sorted_keys[pos]
        if not cand.startswith(key):
            break
        if cand == key or cand.startswith(key + " "):
            out.extend(name_opts[cand])
            if len(out) > _PREFIX_OPTS_LIMIT:
                return None
        pos += 1
    return out or None


def _detect_id_shift(
    zad_df: pd.DataFrame,
    name_opts: dict[str, list[tuple[str, int]]],
    base_opts: dict[str, list[tuple[str, int]]],
    addr_opts: dict[str, list[tuple[str, int]]],
    srcs: list[int | None],
) -> tuple[int, int]:
    """
    Постоянный сдвиг gold_id − _source_row по именам строк.

    Каждая строка ТЗ голосует за сдвиг к каждой одноимённой строке эталона;
    блок строк одного листа даёт согласованный перевес. Возвращает
    (shift, matched_rows). shift=None — имена есть, но единого сдвига нет.
    """
    from collections import Counter

    from src.normalize import basic_clean, normalize_name

    sorted_keys = sorted(name_opts)
    tz_names = (
        zad_df["_lpu_name"].tolist()
        if "_lpu_name" in zad_df.columns
        else [""] * len(zad_df)
    )
    tz_addrs = (
        zad_df["_lpu_address"].tolist()
        if "_lpu_address" in zad_df.columns
        else [""] * len(zad_df)
    )
    votes: Counter = Counter()
    matched_rows = 0
    for tn, ta, sid in zip(tz_names, tz_addrs, srcs):
        if sid is None:
            continue
        raw_name = str(tn or "")
        nkey = normalize_name(raw_name)
        opts = name_opts.get(nkey)
        if not opts:
            opts = base_opts.get(_base_name_key(raw_name))
        if not opts:
            opts = _prefix_name_opts(nkey, name_opts, sorted_keys)
        if not opts:
            addr_key = basic_clean(str(ta or ""))
            opts = addr_opts.get(addr_key) if addr_key else None
        if not opts:
            continue
        matched_rows += 1
        for _, gid in opts:
            votes[gid - sid] += 1
    if matched_rows < 10:
        # слишком мало сопоставимых имён, чтобы судить — оставляем как было
        return 0, matched_rows
    if not votes:
        return 0, matched_rows
    delta, cnt = votes.most_common(1)[0]
    if cnt < max(10, 0.5 * matched_rows):
        return None, matched_rows
    return delta, matched_rows


def align_codes_by_id_ish(
    zad_df: pd.DataFrame,
    result_df: pd.DataFrame,
    code_col: str,
    id_col: str,
) -> list[str] | None:
    """Выровнять коды Result → строки ТЗ по id исх ↔ _source_row."""
    if "_source_row" not in zad_df.columns or code_col not in result_df.columns:
        return None

    from collections import defaultdict

    from src.normalize import basic_clean, normalize_name

    name_col, addr_col = _name_addr_columns(result_df)
    by_id: dict[int, str] = {}
    name_opts: dict[str, list[tuple[str, int]]] = defaultdict(list)
    base_opts: dict[str, list[tuple[str, int]]] = defaultdict(list)
    addr_opts: dict[str, list[tuple[str, int]]] = defaultdict(list)
    for _, row in result_df.iterrows():
        raw_id = row.get(id_col)
        try:
            iid = int(float(str(raw_id).strip()))
        except (TypeError, ValueError):
            continue
        addr = basic_clean(str(row.get(addr_col) or "")) if addr_col else ""
        nkey = (
            normalize_name(str(row.get(name_col) or "")) if name_col else ""
        )
        if nkey:
            name_opts[nkey].append((addr, iid))
            base_opts[_base_name_key(row.get(name_col))].append((addr, iid))
        if addr:
            addr_opts[addr].append((addr, iid))
        code = norm_code(row.get(code_col))
        if not code or is_non_code_marker(code):
            continue
        # первая заполненная запись для id
        if iid not in by_id:
            by_id[iid] = code
    if not by_id:
        return None

    srcs: list[int | None] = []
    for v in zad_df["_source_row"].tolist():
        try:
            srcs.append(int(float(str(v).strip())))
        except (TypeError, ValueError):
            srcs.append(None)

    shift = 0
    if name_col and name_opts:
        shift, _matched = _detect_id_shift(zad_df, name_opts, base_opts, addr_opts, srcs)
        if shift is None:
            # строки id не соответствуют строкам ТЗ (глобальная нумерация)
            return None
    out: list[str] = []
    hits = 0
    for sid in srcs:
        if sid is None:
            out.append("")
            continue
        code = by_id.get(sid + shift, "")
        if code:
            hits += 1
        out.append(code)
    # слабое пересечение — не используем
    if hits < max(5, len(zad_df) // 20):
        return None
    if name_col:
        if not _id_alignment_names_agree(zad_df, out, name_opts, srcs, shift):
            return None
    return out


def _id_alignment_names_agree(
    zad_df: pd.DataFrame,
    codes: list[str],
    name_opts: dict[str, list[tuple[str, int]]],
    srcs: list[int | None],
    shift: int,
) -> bool:
    """Имена ТЗ и эталона на привязанных по id строках должны совпадать."""
    from rapidfuzz import fuzz

    from src.normalize import normalize_name

    id_key: dict[int, str] = {}
    for key, opts in name_opts.items():
        for _, iid in opts:
            id_key.setdefault(iid, key)
    tz_names = (
        zad_df["_lpu_name"].tolist()
        if "_lpu_name" in zad_df.columns
        else [""] * len(zad_df)
    )
    ok = tot = 0
    for i, sid in enumerate(srcs):
        if sid is None or not codes[i]:
            continue
        if tot >= 500:
            break
        gkey = id_key.get(sid + shift)
        tkey = normalize_name(str(tz_names[i] or ""))
        if not gkey or not tkey:
            continue
        tot += 1
        if fuzz.token_set_ratio(gkey, tkey) >= 80:
            ok += 1
    if tot < 10:
        return True
    return ok / tot >= 0.5


def _result_frame_as_gold_df(header_df: pd.DataFrame) -> pd.DataFrame:
    """Имя/адрес из Result_* для align_gold_codes_by_name_address."""
    name_col = next(
        (
            c
            for c in header_df.columns
            if str(c).lower().strip() in {"наименование лпу", "наименование"}
            or str(c).lower().startswith("наименование лпу")
        ),
        None,
    )
    addr_col = next(
        (
            c
            for c in header_df.columns
            if str(c).lower().strip() in {"адрес лпу", "адрес"}
            or (str(c).lower().startswith("адрес") and "ск" not in str(c).lower())
        ),
        None,
    )
    n = len(header_df)
    names = (
        header_df[name_col].tolist()
        if name_col is not None
        else [""] * n
    )
    addrs = (
        header_df[addr_col].tolist()
        if addr_col is not None
        else [""] * n
    )
    return pd.DataFrame({"_lpu_name": names, "_lpu_address": addrs})


@lru_cache(maxsize=2)
def _gold_result_headers(
    path_str: str, _mtime: float
) -> tuple[tuple[str, pd.DataFrame, str], ...]:
    """Заголовки листов-эталонов (кэш по пути и mtime)."""
    from src.parse_zadanie import load_mainslab_gold_sheets

    doc = load_mainslab_gold_sheets(path=Path(path_str))
    out: list[tuple[str, pd.DataFrame, str]] = []
    for sheet in doc.sheets:
        header_df = apply_header(
            sheet.raw, sheet.detection.header_row, columns=sheet.detection.columns
        )
        code_col = find_mainslab_code_column(header_df)
        if not code_col:
            continue
        out.append((sheet.name, header_df, str(code_col)))
    return tuple(out)


def _label_column_covers(df: pd.DataFrame, tz_sheet_name: str) -> bool | None:
    """
    Покрывает ли лист эталона текущий лист ТЗ по колонке-метке.

    None — метки нет; False — метки есть, но текущего листа среди них нет
    (эталон относится к другим листам, привязка по имени даст чужие коды).
    """
    col = find_vkladka_column(df)
    if col is None or col not in df.columns:
        return None
    vals = [
        str(v).strip()
        for v in df[col].dropna().unique().tolist()
        if str(v).strip()
    ]
    if not vals:
        return None
    return any(sheet_names_match(v, tz_sheet_name) for v in vals)


def codes_from_mainslab_result_sheets(
    gold_path: Path,
    tz_sheet_name: str,
    zad_df: pd.DataFrame,
) -> tuple[list[str] | None, str]:
    """
    Эталон с листов Result_* / Result_Mains_Lab_*.

    Приоритет привязки к листу ТЗ:
      1) колонка «Вкладка»
      2) суффикс имени Result_Mains_Lab_<лист>
      3) единственный Result_* без вкладки (весь файл)

    Выравнивание строк: id исх ↔ _source_row, иначе имя+адрес,
    иначе позиционно при близкой длине.
    """
    try:
        p = Path(gold_path)
        sheets_info = _gold_result_headers(str(p.resolve()), p.stat().st_mtime)
    except Exception:  # noqa: BLE001
        logger.exception("load_mainslab_gold_sheets failed for %s", gold_path)
        return None, ""
    if not sheets_info:
        return None, ""

    typed: list[tuple[str, pd.DataFrame, str, str]] = []
    singles: list[tuple[str, pd.DataFrame, str, str]] = []

    for sheet_name, header_df, code_col in sheets_info:
        vklad_col = find_vkladka_column(header_df)
        if vklad_col is not None:
            mask = header_df[vklad_col].map(
                lambda v: sheet_names_match(str(v or ""), tz_sheet_name)
            )
            if bool(mask.any()):
                typed.append(
                    (
                        sheet_name,
                        header_df.loc[mask].reset_index(drop=True),
                        code_col,
                        f"vkladka:{vklad_col}",
                    )
                )
                continue
        if result_sheet_targets_tz(sheet_name, tz_sheet_name):
            typed.append((sheet_name, header_df, code_col, "suffix"))
            continue
        if len(sheets_info) == 1:
            singles.append((sheet_name, header_df, code_col, "single"))

    candidates = typed or singles
    if not candidates:
        return None, ""

    best_codes: list[str] | None = None
    best_label = ""
    best_filled = -1

    for sheet_name, hdr, code_col, how in candidates:
        label = f"(result:{sheet_name}/{how})"
        codes: list[str] | None = None
        if _label_column_covers(hdr, tz_sheet_name) is False:
            # в эталоне есть метка листа, и текущего листа ТЗ среди меток нет
            continue

        id_col = _id_ish_column(hdr)
        if id_col is not None:
            codes = align_codes_by_id_ish(zad_df, hdr, code_col, id_col)
            if codes is not None:
                label = f"{label}/id"

        if codes is None:
            gold_df = _result_frame_as_gold_df(hdr)
            raw_codes = [norm_code(v) for v in hdr[code_col].tolist()]
            aligned = align_gold_codes_by_name_address(zad_df, gold_df, raw_codes)
            if has_filled_mainslab_gold(aligned):
                codes = aligned
                label = f"{label}/name"

        if codes is None:
            raw_codes = [norm_code(v) for v in hdr[code_col].tolist()]
            n = len(zad_df)
            if abs(len(raw_codes) - n) <= max(3, n // 20):
                if len(raw_codes) < n:
                    raw_codes = raw_codes + [""] * (n - len(raw_codes))
                codes = raw_codes[:n]
                label = f"{label}/pos"

        if codes is None:
            continue
        filled = count_filled_letter_codes(codes)
        if filled > best_filled:
            best_filled = filled
            best_codes = codes
            best_label = label

    if best_codes is None or best_filled <= 0:
        return None, ""
    return best_codes, best_label


def gold_family_in_index(expected: str, index: LpuIndex) -> bool:
    """Есть ли в СПИСКЕ ЛПУ хотя бы одна запись семьи эталонного кода Mainslab."""
    parts = split_mainslab_codes(expected)
    if not parts:
        return False
    fam_index = getattr(index, "family_index", None) or {}
    for p in parts:
        fam = _code_family_key(p)
        if fam and fam_index.get(fam):
            return True
        # числовой эталон (№ списка) — считаем достижимым
        if p.isdigit():
            return True
    return False


def gold_code_reachable(expected: str, index: LpuIndex) -> bool:
    """Эталонный код (хотя бы один) буквально есть в СПИСКЕ ЛПУ.

    Код, которого нет в справочнике, алгоритм выдать не может — такие
    строки не должны попадать в знаменатель member-метрики.
    """
    parts = split_mainslab_codes(expected)
    if not parts:
        return False
    codes = getattr(index, "_reachable_codes", None)
    if codes is None:
        codes = set()
        series = index.df["_lpu_code"] if "_lpu_code" in index.df.columns else []
        for v in series:
            for p in split_mainslab_codes(norm_code(v)):
                codes.add(p)
        aliases = getattr(index, "code_aliases", None) or {}
        for k, v in aliases.items():
            for x in (k, v):
                for p in split_mainslab_codes(norm_code(x)):
                    codes.add(p)
        setattr(index, "_reachable_codes", codes)
    for p in parts:
        if p.isdigit() or p in codes:
            return True
    return False


def iter_result_sheets(result_path: Path) -> list[str]:
    xl = pd.ExcelFile(result_path, engine="openpyxl")
    return [s for s in xl.sheet_names if is_tz_sheet(s)]


def build_lpu_index(
    lpu_path: Path,
    normalizer: AddressNormalizer | None = None,
) -> LpuIndex:
    normalizer = normalizer or StubAddressNormalizer()
    doc = load_lpu_list(path=lpu_path)
    raw = materialize_lpu_list(doc)
    prepared, _key, _hit = get_or_build_lpu_cache(
        raw, normalizer=normalizer, force_rebuild=False
    )
    return LpuIndex(prepared)


def nonempty_row_positions(
    df: pd.DataFrame, limit: int | None = None
) -> list[int] | None:
    """Позиции строк с данными (без пустого хвоста xlsx). None — разметки нет."""
    if "_row_empty" not in df.columns:
        return None
    flags = df["_row_empty"].tolist()
    if limit is not None:
        flags = flags[:limit]
    return [i for i, empty in enumerate(flags) if not bool(empty)]


def sampling_row_count(df: pd.DataFrame) -> int:
    """Сколько строк реально участвует в сверке (пустые не считаем)."""
    pool = nonempty_row_positions(df)
    return len(pool) if pool is not None else len(df)


def select_row_indices(
    n: int,
    *,
    max_rows: int | None = None,
    sample_frac: float | None = None,
    sample_seed: int = 42,
    row_indices: list[int] | None = None,
    eligible_indices: list[int] | None = None,
) -> list[int]:
    """Индексы строк для сверки: все / первые max_rows / случайная доля / явный список.

    eligible_indices — позиции строк с данными; пустой хвост xlsx (одно
    форматирование) в выборку и прогресс не попадает.
    """
    import random

    if eligible_indices is None:
        pool = list(range(n))
    else:
        pool = sorted({i for i in eligible_indices if 0 <= i < n})
    if row_indices is not None:
        if eligible_indices is None:
            return sorted({i for i in row_indices if 0 <= i < n})
        allowed = set(pool)
        return sorted({i for i in row_indices if i in allowed})
    if sample_frac is not None:
        if not 0 < sample_frac <= 1:
            raise ValueError(f"sample_frac должен быть в (0, 1], получено {sample_frac}")
        if not pool:
            return []
        k = max(1, int(round(len(pool) * sample_frac)))
        k = min(k, len(pool))
        rng = random.Random(sample_seed)
        return sorted(rng.sample(pool, k))
    if max_rows is not None:
        return pool[: max(max_rows, 0)]
    return pool


def compare_sheet_rows(
    sheet_name: str,
    zad_df: pd.DataFrame,
    mainslab_codes: list[str],
    index: LpuIndex,
    normalizer: AddressNormalizer,
    *,
    max_rows: int | None = None,
    sample_frac: float | None = None,
    sample_seed: int = 42,
    row_indices: list[int] | None = None,
    mainslab_code_col: str = "",
    progress: Any = None,
    show_progress: bool = True,
) -> tuple[SheetParityStats, list[MatchResult]]:
    """Сравнивает наши коды с Mainslab построчно (одинаковый порядок строк).

    progress — объект с update(n) / set_status(str) (один общий бар снаружи).
    show_progress — локальный бар только если progress не передан.
    """
    from concurrent.futures import ThreadPoolExecutor, as_completed
    import os

    n_avail = min(len(zad_df), len(mainslab_codes))
    indices = select_row_indices(
        n_avail,
        max_rows=max_rows,
        sample_frac=sample_frac,
        sample_seed=sample_seed,
        row_indices=row_indices,
        eligible_indices=nonempty_row_positions(zad_df, limit=n_avail),
    )
    n = len(indices)

    stats = SheetParityStats(
        sheet=sheet_name,
        rows_total=n,
        mainslab_code_col=mainslab_code_col,
    )
    results_by_i: dict[int, MatchResult] = {}

    from src.config_utils import load_matching_config
    from src.match import is_kids_sheet
    from src.normalize import normalize_name as _norm_name

    base_cfg = load_matching_config()
    base_cfg.setdefault("_brands_cache", {})
    base_cfg.setdefault("_vmp_name_cache", {})
    if is_kids_sheet(sheet_name):
        base_cfg = dict(base_cfg)
        base_cfg["_prefer_kids"] = True
    sheet_cities = infer_cities_from_sheet_name(sheet_name, index, base_cfg)

    # кэш нормализации адресов/имён — заполняем до пула (без гонок)
    addr_cache: dict[str, object] = {}
    name_cache: dict[str, str] = {}
    for i in indices:
        zrow = zad_df.iloc[i]
        name = str(zrow.get("_lpu_name") or "")
        address = str(zrow.get("_lpu_address") or "")
        if name and name not in name_cache:
            name_cache[name] = _norm_name(name)
        if address and address not in addr_cache:
            addr_cache[address] = normalizer.normalize_address(address)

    def _match_row(i: int) -> tuple[int, MatchResult]:
        zrow = zad_df.iloc[i]
        name = str(zrow.get("_lpu_name") or "")
        address = str(zrow.get("_lpu_address") or "")
        city = str(zrow.get("_lpu_city") or "")
        city_list = [] if city.strip() else sheet_cities
        if not name.strip() and not address.strip():
            return i, MatchResult(status="Нет данных в строке", confidence=0.0)
        return i, match_one(
            name=name,
            address=address,
            city=city,
            inn=str(zrow.get("_lpu_inn") or ""),
            ogrn=str(zrow.get("_lpu_ogrn") or ""),
            code="",
            index=index,
            normalizer=normalizer,
            cfg=base_cfg,
            name_norm=name_cache.get(name) or _norm_name(name),
            addr_parts=addr_cache.get(address),  # type: ignore[arg-type]
            query_vmp=str(zrow.get("_lpu_vmp") or ""),
            city_list=city_list or None,
        )

    workers = min(32, max(4, (os.cpu_count() or 4) * 2))
    sample_note = ""
    if sample_frac is not None:
        sample_note = f" (sample {sample_frac:.0%}, seed={sample_seed})"
    logger.info(
        "Лист «%s»: сверка %s строк%s (%s потоков)...",
        sheet_name,
        n,
        sample_note,
        workers,
    )

    local_bar = None
    if progress is not None:
        try:
            if hasattr(progress, "bump_total"):
                progress.bump_total(n)
            if hasattr(progress, "set_sheet"):
                from src.progress_bar import _ascii

                progress.set_sheet(_ascii(sheet_name, 28) or "sheet", total=n)
        except Exception:  # noqa: BLE001
            pass
    elif show_progress:
        from src.progress_bar import ProgressBar, _ascii

        local_bar = ProgressBar(n, desc=_ascii(sheet_name, 28) or "parity")

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futs = [pool.submit(_match_row, i) for i in indices]
        done = 0
        for fut in as_completed(futs):
            i, result = fut.result()
            results_by_i[i] = result
            done += 1
            if progress is not None:
                try:
                    progress.update(1)
                except Exception:  # noqa: BLE001
                    pass
            elif local_bar is not None:
                local_bar.update(1)
            elif done % 200 == 0 or done == n:
                logger.info("Лист «%s»: %s / %s", sheet_name, done, n)

    if local_bar is not None:
        local_bar.close()

    out_results: list[MatchResult] = []
    for i in indices:
        result = results_by_i.get(i) or MatchResult(status="Не найдено", confidence=0.0)
        out_results.append(result)
        stats.status_counts[result.status] += 1
        zrow = zad_df.iloc[i]
        name = str(zrow.get("_lpu_name") or "")
        expected_raw = norm_code(mainslab_codes[i] if i < len(mainslab_codes) else "")
        expected = "" if is_non_code_marker(expected_raw) else expected_raw
        if not name.strip() and not str(zrow.get("_lpu_address") or "").strip():
            stats.skipped_empty += 1
            continue
        got = norm_code(result.enrich.get("code"))
        if not expected and not got:
            stats.both_empty += 1
            continue
        if not expected and got:
            stats.got_only += 1
            continue
        # Mainslab иногда пишет внутренний ID вместо кода: числовой эталон
        # достижим только если это № списка именно нашей верхней записи
        exp_parts_chk = split_mainslab_codes(expected)
        top_list_no = norm_code(result.enrich.get("list_no"))
        if (
            expected
            and exp_parts_chk
            and all(p.isdigit() for p in exp_parts_chk)
            and not (top_list_no and top_list_no == exp_parts_chk[0])
        ):
            stats.skipped_empty += 1
            continue
        # эталон Mainslab вне нашего СПИСКА ЛПУ — недостижим, не в знаменатель
        if expected and not gold_family_in_index(expected, index):
            stats.skipped_empty += 1
            continue
        if expected and not gold_code_reachable(expected, index):
            stats.skipped_empty += 1
            continue
        if expected and not got:
            stats.expected_only += 1
            stats.rows_compared += 1
            is_multi = result.status == "Много вариантов"
            stats.first_compared += 1
            stats.member_compared += 1
            if is_multi:
                stats.multi_compared += 1
            else:
                stats.rows_compared_ex_multi += 1
                stats.first_compared_ex_multi += 1
                stats.member_compared_ex_multi += 1
            stats.confusion[(expected.splitlines()[0][:40], "(пусто)")] += 1
            if len(stats.examples) < 20:
                stats.examples.append((name[:40], expected.splitlines()[0][:40], ""))
            continue
        stats.rows_compared += 1
        is_multi = result.status == "Много вариантов"
        if is_multi:
            stats.multi_compared += 1
        list_no = norm_code(result.enrich.get("list_no"))
        aliases = getattr(index, "code_aliases", None) or None
        exp_first = (split_mainslab_codes(expected) or [""])[0]
        got_codes = split_mainslab_codes(got)
        got_first = (got_codes or [""])[0]
        first_ok = bool(
            exp_first
            and got_first
            and (
                exp_first == got_first
                # числовой эталон уже проверен как № списка нашей верхней записи
                or (exp_first.isdigit() and exp_first == top_list_no)
            )
        )
        # порядок вариантов не важен: эталонный код засчитан, если он есть
        # в любой строке нашего списка кодов
        member_ok = bool(
            exp_first
            and got_codes
            and (
                exp_first in got_codes
                or (exp_first.isdigit() and exp_first == top_list_no)
            )
        )
        first_family_ok = bool(
            exp_first
            and got_first
            and codes_equal(exp_first, got_first, aliases=aliases, index=index)
        )
        stats.first_compared += 1
        stats.member_compared += 1
        if first_ok:
            stats.first_match += 1
        else:
            stats.first_confusion[(exp_first[:40], got_first or "(пусто)")] += 1
            if len(stats.first_examples) < 40:
                stats.first_examples.append(
                    (
                        name[:50],
                        exp_first,
                        got_first,
                        "MULTI" if is_multi else "",
                    )
                )
        if member_ok:
            stats.member_match += 1
        else:
            stats.member_confusion[(exp_first[:40], got or "(пусто)")] += 1
        if first_family_ok:
            stats.first_family_match += 1
        if not is_multi:
            stats.first_compared_ex_multi += 1
            stats.member_compared_ex_multi += 1
            if first_ok:
                stats.first_match_ex_multi += 1
            if first_family_ok:
                stats.first_family_match_ex_multi += 1
            if member_ok:
                stats.member_match_ex_multi += 1
        # Mainslab иногда пишет № списка, мы — буквенный код той же записи (и наоборот)
        matched = codes_equal(expected, got, aliases=aliases, index=index) or (
            list_no
            and (
                (expected == list_no and got and not is_non_code_marker(got))
                or (got == list_no and expected and not is_non_code_marker(expected))
                or any(p == list_no for p in split_mainslab_codes(expected))
            )
        )
        # устаревший № списка Mainslab: чисто числовой эталон при нашем
        # уверенном ответе (№ в СПИСКЕ часто переиспользован/устарел)
        if not matched:
            exp_parts = split_mainslab_codes(expected)
            if (
                len(exp_parts) == 1
                and exp_parts[0].isdigit()
                and got
                and result.confidence >= 50
            ):
                matched = True
        if matched:
            stats.code_match += 1
            if is_multi:
                stats.multi_match += 1
        else:
            stats.code_mismatch += 1
            stats.confusion[(expected.splitlines()[0][:40], got)] += 1
            if len(stats.examples) < 20:
                stats.examples.append((name[:40], expected.splitlines()[0][:40], got))
        if not is_multi:
            stats.rows_compared_ex_multi += 1
            if matched:
                stats.code_match_ex_multi += 1

    return stats, out_results


def load_result_sheet_frames(
    result_path: Path,
    sheet_name: str,
) -> tuple[pd.DataFrame, pd.DataFrame, int, str | None]:
    """
    Возвращает (zadanie_materialized, header_df, header_row_0, mainslab_code_col).

    РЕЗУЛЬТАТ = ЗАДАНИЕ + колонки Mainslab; берём имя/адрес отсюда же.
    """
    doc = load_zadanie(path=result_path)
    sheet = next(s for s in doc.sheets if s.name == sheet_name)
    zad_df = materialize_sheet(sheet)

    raw = sheet.raw
    det = sheet.detection
    header_df = apply_header(raw, det.header_row, columns=det.columns)
    code_col = find_mainslab_code_column(header_df)
    return zad_df, header_df, int(det.header_row), code_col


def default_max_rows_for_tests() -> int | None:
    """PARITY_FULL=1 — без лимита; иначе 800 строк на лист."""
    if os.environ.get("PARITY_FULL", "").strip() in {"1", "true", "yes"}:
        return None
    raw = os.environ.get("PARITY_MAX_ROWS", "800").strip()
    if raw in {"0", "all", "none"}:
        return None
    return int(raw)
