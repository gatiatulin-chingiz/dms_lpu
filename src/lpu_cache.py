"""Дисковый кэш нормализованного СПИСКА ЛПУ + дедуп + fingerprint сырой таблицы."""

from __future__ import annotations

import hashlib
import json
import logging
import time
from pathlib import Path
from typing import Any

import pandas as pd

from src.ahunter_client import AddressNormalizer, AddressParts, get_address_normalizer
from src.config_utils import CACHE_DIR, load_matching_config
from src.normalize import basic_clean, normalize_name, significant_tokens

logger = logging.getLogger(__name__)

# bump при смене схемы кэша / правил дедупа / нормализации
CACHE_VERSION = "20"

# Колонки сырого СПИСКА, участвующие в отпечатке и полном дедупе
_RAW_FINGERPRINT_COLS = [
    "_lpu_code",
    "_lpu_name",
    "_lpu_name_full",
    "_lpu_name_short",
    "_lpu_address",
    "_lpu_address_old",
    "_lpu_address_legal",
    "_lpu_status",
    "_lpu_rating",
    "_lpu_go_to",
    "_lpu_fozl",
    "_lpu_region",
    "_lpu_vmp",
    "_lpu_age",
]


def file_content_hash(path: str | Path | None = None, data: bytes | None = None) -> str:
    h = hashlib.sha256()
    if data is not None:
        h.update(data)
    elif path is not None:
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1024 * 1024), b""):
                h.update(chunk)
    else:
        raise ValueError("Нужен path или data")
    return h.hexdigest()[:24]


def raw_table_fingerprint(df: pd.DataFrame) -> str:
    """
    Отпечаток сырой таблицы: число строк + hash ячеек значимых колонок.
    Без Ahunter — только сырые значения (для сравнения с meta кэша).
    """
    n = len(df)
    cols = [c for c in _RAW_FINGERPRINT_COLS if c in df.columns]
    if not cols:
        # Лист договора идёт со своими колонками (_contract_*) — без значимых
        # колонок отпечаток схлопнулся бы в «число строк», и два разных файла
        # одинаковой длины получили бы один кэш.
        cols = [str(c) for c in df.columns]
    h = hashlib.sha256()
    h.update(f"rows:{n}|".encode())
    h.update(("|".join(cols) + "|").encode())
    if cols and n:
        # стабильный обход: порядок строк как в выгрузке
        subset = df.loc[:, cols].fillna("").astype(str)
        for row in subset.itertuples(index=False, name=None):
            line = "\t".join(
                "" if v in {"nan", "None", "NaT"} else v.strip() for v in row
            )
            h.update(line.encode("utf-8", errors="replace"))
            h.update(b"\n")
    return h.hexdigest()[:32]


def cache_key(raw_fingerprint: str, normalizer_mode: str, prefix: str = "") -> str:
    cfg = load_matching_config()
    norm_ver = str(cfg.get("normalization_version", "1"))
    raw = f"{prefix}|{CACHE_VERSION}|{norm_ver}|{normalizer_mode}|{raw_fingerprint}"
    return hashlib.sha256(raw.encode()).hexdigest()[:32]


def _meta_path(key: str) -> Path:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    return CACHE_DIR / f"{key}.meta.json"


def _data_path(key: str) -> Path:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    return CACHE_DIR / f"{key}.parquet"


def cache_exists(key: str) -> bool:
    return _meta_path(key).exists() and _data_path(key).exists()


def _normalizer_mode(normalizer: AddressNormalizer | None) -> str:
    if normalizer is not None and hasattr(normalizer, "is_configured"):
        return "ahunter" if normalizer.is_configured else "stub"  # type: ignore[attr-defined]
    return "stub"


def canonical_cache_key(file_hash: str, mode: str) -> str:
    """Ключ постоянного кэша справочника из образа/registry по hash файла."""
    return cache_key(f"file:{file_hash}", mode, prefix="canonical")


def load_canonical_cache(
    file_hash: str,
    normalizer: AddressNormalizer | None = None,
) -> tuple[pd.DataFrame, str, dict[str, Any]] | None:
    if not file_hash:
        return None
    mode = _normalizer_mode(normalizer)
    key = canonical_cache_key(file_hash, mode)
    meta = load_meta(key)
    if not meta:
        return None
    if (
        meta.get("cache_prefix") != "canonical"
        or meta.get("file_hash") != file_hash
        or str(meta.get("cache_version")) != CACHE_VERSION
    ):
        return None
    cached = load_cache(key)
    if cached is None:
        return None
    return cached, key, meta


def save_canonical_cache(
    file_hash: str,
    prepared: pd.DataFrame,
    *,
    normalizer: AddressNormalizer | None = None,
    meta: dict[str, Any] | None = None,
) -> str:
    mode = _normalizer_mode(normalizer)
    key = canonical_cache_key(file_hash, mode)
    payload = {
        **(meta or {}),
        "file_hash": file_hash,
        "mode": mode,
        "cache_version": CACHE_VERSION,
        "cache_prefix": "canonical",
    }
    save_cache(key, prepared, payload)
    prune_canonical_cache(keep_key=key)
    return key


def prune_canonical_cache(*, keep_key: str) -> int:
    """Оставляет только актуальный справочник из образа, старые версии удаляет."""
    folder = Path(CACHE_DIR)
    if not folder.exists():
        return 0
    keep_names = {
        _meta_path(keep_key).name,
        _data_path(keep_key).name,
    }
    removed = 0
    for path in list(folder.glob("*.meta.json")) + list(folder.glob("*.parquet")):
        if path.name in keep_names:
            continue
        try:
            path.unlink(missing_ok=True)
        except OSError:
            continue
        removed += 1
    if removed:
        logger.info("Удалены устаревшие кэши справочника: %s", removed)
    return removed


def load_meta(key: str) -> dict[str, Any] | None:
    path = _meta_path(key)
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        logger.warning("Не удалось прочитать meta кэша: %s", exc)
        return None


def load_cache(key: str) -> pd.DataFrame | None:
    if not cache_exists(key):
        return None
    try:
        df = pd.read_parquet(_data_path(key))
        logger.info("Кэш СПИСКА загружен: %s строк (%s)", len(df), key[:8])
        return df
    except Exception as exc:  # noqa: BLE001
        logger.warning("Не удалось прочитать кэш: %s", exc)
        return None


def save_cache(key: str, df: pd.DataFrame, meta: dict[str, Any]) -> None:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    df.to_parquet(_data_path(key), index=False)
    meta = {**meta, "saved_at": time.time(), "rows_normalized": len(df)}
    _meta_path(key).write_text(
        json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    logger.info("Кэш СПИСКА сохранён: %s строк", len(df))


def _cell_str(val: object) -> str:
    if val is None or (isinstance(val, float) and pd.isna(val)):
        return ""
    s = str(val).strip()
    return "" if s.lower() in {"nan", "none", "nat"} else s


def _name_addr_key(name: str, address: str) -> str:
    """Лёгкий ключ для дедупа (без Ahunter)."""
    n = normalize_name(name)
    a = basic_clean(address)
    return f"{n}|{a}"


def filter_lpu_by_status(df: pd.DataFrame) -> tuple[pd.DataFrame, dict[str, int]]:
    """
    Оставляет только ЛПУ со статусом из allowed_statuses
    (рабочий набор Mainslab: АКТИВ / Доп.база / РЕЗЕРВ*).

    Сравнение без учёта регистра; лишние пробелы обрезаются.
    """
    cfg = load_matching_config()
    allowed = {
        str(s).strip().upper()
        for s in cfg.get("allowed_statuses", ["АКТИВ", "ДОП.БАЗА", "РЕЗЕРВ"])
    }
    before = len(df)
    if "_lpu_status" not in df.columns:
        logger.warning("Нет колонки _lpu_status — фильтр статусов пропущен")
        return df, {"before": before, "after": before, "removed": 0}

    status = df["_lpu_status"].fillna("").astype(str).map(lambda x: x.strip().upper())
    mask = status.isin(allowed)
    out = df.loc[mask].reset_index(drop=True)
    removed = before - len(out)
    logger.info(
        "Фильтр статусов %s: %s → %s (убрано %s)",
        sorted(allowed),
        before,
        len(out),
        removed,
    )
    return out, {"before": before, "after": len(out), "removed": int(removed)}


def deduplicate_lpu_list(df: pd.DataFrame) -> tuple[pd.DataFrame, dict[str, int]]:
    """
    Дедуп СПИСКА. Во всех правилах keep='last'.

    1) одинаковый непустой Код → last;
    2) пустой Код при том же имени+адресе, что у строки с кодом → убрать;
    3) пустые Код между собой (имя+адрес) → last;
    4) полное совпадение значимых полей → last.
    """
    before = len(df)
    if before == 0:
        return df.copy(), {
            "before": 0,
            "after": 0,
            "removed_by_code": 0,
            "removed_empty_vs_coded": 0,
            "removed_empty_dup": 0,
            "removed_full_dup": 0,
        }

    out = df.copy().reset_index(drop=True)
    codes = out.get("_lpu_code", pd.Series([""] * len(out))).map(_cell_str)
    names = out.get("_lpu_name", pd.Series([""] * len(out))).map(_cell_str)
    addrs = out.get("_lpu_address", pd.Series([""] * len(out))).map(_cell_str)
    out["_dedup_code"] = codes
    out["_dedup_key"] = [
        _name_addr_key(n, a) for n, a in zip(names, addrs, strict=True)
    ]

    has_code = out["_dedup_code"] != ""
    with_code = out.loc[has_code]
    without_code = out.loc[~has_code]

    n_code_before = len(with_code)
    with_code = with_code.drop_duplicates(subset=["_dedup_code"], keep="last")
    removed_by_code = n_code_before - len(with_code)

    coded_keys = set(with_code["_dedup_key"].tolist())
    # не считать пустой ключ «|» совпадением со всеми пустыми
    coded_keys.discard("|")
    coded_keys = {k for k in coded_keys if k and k != "|"}

    n_empty_before = len(without_code)
    if coded_keys:
        mask_keep_empty = ~without_code["_dedup_key"].isin(coded_keys)
        without_code = without_code.loc[mask_keep_empty]
    removed_empty_vs_coded = n_empty_before - len(without_code)

    n_empty2 = len(without_code)
    without_code = without_code.drop_duplicates(subset=["_dedup_key"], keep="last")
    removed_empty_dup = n_empty2 - len(without_code)

    merged = pd.concat([with_code, without_code], ignore_index=True)
    # восстановить порядок «last» по исходному индексу, если сохранили
    if "_source_row" in merged.columns:
        merged = merged.sort_values("_source_row", kind="mergesort")

    n_full_before = len(merged)
    subset = [c for c in _RAW_FINGERPRINT_COLS if c in merged.columns]
    if subset:
        merged = merged.drop_duplicates(subset=subset, keep="last")
    removed_full_dup = n_full_before - len(merged)

    merged = merged.drop(columns=["_dedup_code", "_dedup_key"], errors="ignore")
    merged = merged.reset_index(drop=True)

    stats = {
        "before": before,
        "after": len(merged),
        "removed_by_code": int(removed_by_code),
        "removed_empty_vs_coded": int(removed_empty_vs_coded),
        "removed_empty_dup": int(removed_empty_dup),
        "removed_full_dup": int(removed_full_dup),
    }
    logger.info(
        "Дедуп СПИСКА: %s → %s (код=%s, пустые_vs_код=%s, пустые_дубли=%s, полные=%s)",
        stats["before"],
        stats["after"],
        stats["removed_by_code"],
        stats["removed_empty_vs_coded"],
        stats["removed_empty_dup"],
        stats["removed_full_dup"],
    )
    return merged, stats


def prepare_lpu_dataframe(
    df: pd.DataFrame,
    normalizer: AddressNormalizer | None = None,
    *,
    fallback_columns: dict[str, str] | None = None,
) -> pd.DataFrame:
    """Добавляет нормализованные поля названия и адреса.

    fallback_columns — подстановка значений, если «родной» колонки нет
    (например, лист договора: `_lpu_name` ← `_contract_name`).
    """
    normalizer = normalizer or get_address_normalizer()
    out = df.copy()
    for target, source in (fallback_columns or {}).items():
        if target in out.columns:
            continue
        if source in out.columns:
            out[target] = out[source]
        else:
            out[target] = ""

    shorts = out.get("_lpu_name_short", pd.Series([""] * len(out))).fillna("").astype(str)
    fulls = out.get("_lpu_name_full", pd.Series([""] * len(out))).fillna("").astype(str)
    names = out.get("_lpu_name", pd.Series([""] * len(out))).fillna("").astype(str)
    addrs = out.get("_lpu_address", pd.Series([""] * len(out))).fillna("").astype(str)
    addrs_old = out.get("_lpu_address_old", pd.Series([""] * len(out))).fillna("").astype(str)
    legals = out.get("_lpu_address_legal", pd.Series([""] * len(out))).fillna("").astype(str)

    name_norms: list[str] = []
    name_tokens: list[str] = []
    addr_parts: list[str] = []
    addr_old_parts: list[str] = []
    cities: list[str] = []
    streets: list[str] = []
    houses: list[str] = []

    for i in range(len(out)):
        combined_name = " ".join(
            x for x in (shorts.iloc[i], fulls.iloc[i], names.iloc[i]) if x and x != "nan"
        )
        nn = normalize_name(combined_name)
        name_norms.append(nn)
        name_tokens.append(" ".join(significant_tokens(combined_name)))

        primary = addrs.iloc[i] if addrs.iloc[i] and addrs.iloc[i] != "nan" else legals.iloc[i]
        if primary == "nan":
            primary = ""
        parts = normalizer.normalize_address(primary)
        old_raw = addrs_old.iloc[i]
        old_parts = (
            normalizer.normalize_address(old_raw)
            if old_raw and old_raw != "nan"
            else AddressParts()
        )
        addr_parts.append(json.dumps(parts.to_dict(), ensure_ascii=False))
        addr_old_parts.append(json.dumps(old_parts.to_dict(), ensure_ascii=False))
        cities.append(parts.city or "")
        streets.append(parts.street or "")
        houses.append(parts.house or "")

    out["_name_norm"] = name_norms
    out["_name_tokens"] = name_tokens
    out["_addr_parts_json"] = addr_parts
    out["_addr_old_parts_json"] = addr_old_parts
    out["_city_norm"] = [normalize_name(c, remove_stop_words=False) for c in cities]
    out["_street_norm"] = [normalize_name(s, remove_stop_words=False) for s in streets]
    out["_house_norm"] = [h.lower() for h in houses]
    return out


def get_or_build_lpu_cache(
    df: pd.DataFrame,
    file_hash: str = "",
    force_rebuild: bool = False,
    normalizer: AddressNormalizer | None = None,
    cache_prefix: str = "",
    skip_dedup: bool = False,
    fallback_columns: dict[str, str] | None = None,
    persist_cache: bool = True,
) -> tuple[pd.DataFrame, str, bool]:
    """
    Кэш по отпечатку сырой таблицы (число строк + ячейки).

    1) fingerprint сырого df (без Ahunter);
    2) если meta.raw_fingerprint совпал — отдать нормализованный parquet;
    3) иначе: дедуп → нормализация → сохранить parquet + meta с fingerprint.

    cache_prefix отделяет пространства кэша (например, «contract» для
    листа «ЛПУ из договора»).
    skip_dedup=True — не схлопывать строки (в договоре один код встречается
    много раз: разные варианты/доступы/даты — это не дубли).
    persist_cache=False — не читать и не писать диск (пользовательский
    справочник живёт только внутри процесса-задачи и исчезает с его выходом).
    """
    normalizer = normalizer or get_address_normalizer()
    mode = _normalizer_mode(normalizer)

    fp = ""
    key = ""
    if persist_cache:
        fp = raw_table_fingerprint(df)
        key = cache_key(fp, mode, prefix=cache_prefix)

        if not force_rebuild:
            meta = load_meta(key)
            cached = load_cache(key)
            if (
                cached is not None
                and meta is not None
                and meta.get("raw_fingerprint") == fp
                and int(meta.get("row_count_raw", -1)) == len(df)
            ):
                logger.info(
                    "Кэш hit: raw_fingerprint=%s… rows=%s",
                    fp[:8],
                    len(df),
                )
                return cached, key, True

    if skip_dedup:
        deduped = df.copy()
        dedup_stats: dict[str, int] = {"before": len(df), "after": len(df), "skipped": 1}
    else:
        deduped, dedup_stats = deduplicate_lpu_list(df)
    if skip_dedup:
        # у договора своя логика: строки не дубли, а варианты; статусы — из листа
        filtered = deduped
        status_stats = {"before": len(deduped), "after": len(deduped), "removed": 0}
    else:
        filtered, status_stats = filter_lpu_by_status(deduped)
    if len(filtered) == 0 and len(deduped) > 0:
        # статус в источнике не совпал со словарём — лучше работать без фильтра
        logger.warning(
            "Фильтр статусов убрал все %s строк — беру таблицу без фильтра",
            len(deduped),
        )
        filtered = deduped
        status_stats = {"before": len(deduped), "after": len(deduped), "removed": 0}
    logger.info(
        "Нормализация СПИСКА ЛПУ (%s строк после дедупа и фильтра статусов, было %s)...",
        len(filtered),
        len(df),
    )
    prepared = prepare_lpu_dataframe(
        filtered, normalizer=normalizer, fallback_columns=fallback_columns
    )
    if persist_cache:
        save_cache(
            key,
            prepared,
            meta={
                "file_hash": file_hash or "",
                "mode": mode,
                "cache_version": CACHE_VERSION,
                "cache_prefix": cache_prefix,
                "skip_dedup": skip_dedup,
                "fallback_columns": dict(fallback_columns or {}),
                "raw_fingerprint": fp,
                "row_count_raw": len(df),
                "row_count_deduped": len(deduped),
                "row_count_status_filtered": len(filtered),
                "dedup_stats": dedup_stats,
                "status_filter_stats": status_stats,
            },
        )
    return prepared, key, False
