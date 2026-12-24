"""Продакшен-пайплайн сверки: без Mainslab/parity.

Entrypoint для UI и будущего API. Импортировать parity сюда нельзя.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Callable

import pandas as pd

from src.ahunter_client import AddressNormCounters, get_address_normalizer
from src.config_utils import load_matching_config
from src.contract_lpu import (
    ContractStats,
    build_contract_index,
    check_rows,
    contract_column_names,
    result_column_spec,
)
from src.enrich import enrich_sheet, summarize_matches
from src.export import (
    build_column_groups,
    detect_filled_columns,
    export_filled_zadanie,
    export_result_excel,
    export_result_workbook,
    format_worksheet,
)
from src.lpu_cache import get_or_build_lpu_cache
from src.match import LpuIndex, match_dataframe
from src.normalize import normalize_header_cell
from src.parse_zadanie import ZadanieDocument, materialize_sheet
from src.result_page import (
    BASE_COLUMNS,
    CONTRACT_EXTENSION_COLUMNS,
    TASK_EXTENSION_COLUMNS,
    ResultSheetInput,
    build_result_page,
)

logger = logging.getLogger(__name__)


@dataclass
class RunStats:
    match: dict[str, int] = field(
        default_factory=lambda: {
            "total": 0,
            "found": 0,
            "partial_or_review": 0,
            "multi": 0,
            "not_found": 0,
            "no_data": 0,
        }
    )
    address_norm: AddressNormCounters = field(default_factory=AddressNormCounters)
    lpu_hash: str = ""
    lpu_cache_mode: str = "stub"
    lpu_from_cache: bool = False
    lpu_rows_prepared: int = 0
    lpu_rows_raw: int = 0
    normalization_version: str = ""
    warnings: list[str] = field(default_factory=list)
    sheets_matched: int = 0
    sheets_skipped: int = 0
    contract: ContractStats = field(default_factory=ContractStats)
    contract_columns: list[str] = field(default_factory=list)

    def metadata_rows(self) -> list[tuple[str, str]]:
        an = self.address_norm.as_dict()
        c = self.contract.as_dict()
        rows = [
            ("СПИСОК hash", self.lpu_hash[:16] + ("…" if len(self.lpu_hash) > 16 else "")),
            ("Кэш СПИСКА", "hit" if self.lpu_from_cache else "rebuild"),
            ("Режим нормализатора (кэш)", self.lpu_cache_mode),
            ("Строк СПИСКА (после фильтра)", str(self.lpu_rows_prepared)),
            ("normalization_version", self.normalization_version),
            ("Ahunter (адресов)", str(an["ahunter"])),
            ("Stub (адресов)", str(an["stub"])),
            ("Stub fallback (адресов)", str(an["stub_fallback"])),
            ("Всего адресов ТЗ", str(an["total"])),
            ("Листов сверено", str(self.sheets_matched)),
            ("Листов пропущено", str(self.sheets_skipped)),
            ("Договор: источник", c["sources"] or "не найден"),
            ("Договор: строк", str(c["rows"])),
            ("Договор: проверено строк", str(c["checked"])),
            ("Договор: найдено", str(c["found"])),
            ("Договор: нет в договоре", str(c["not_found"])),
            ("Договор: нет данных", str(c["no_data"])),
        ]
        return rows


@dataclass
class PipelineResult:
    sheets: dict[str, pd.DataFrame]
    sheet_payloads: dict[str, Any]
    stats: RunStats
    result_bytes: bytes | None = None
    result_page: pd.DataFrame | None = None
    result_path: str | None = None


def _sheet_has_name_address(df: pd.DataFrame, mapping: dict | None) -> bool:
    from src.parse_zadanie import sheet_eligible_for_matching

    return sheet_eligible_for_matching(df, mapping)


def _attach_contract_columns(
    enriched: pd.DataFrame,
    checks: list[Any],
    carried: list[str],
) -> pd.DataFrame:
    """Добавляет колонки договора: статус, найденный код/имя/адрес + данные листа."""
    spec = result_column_spec()
    out = enriched.copy()
    out[spec["status"]] = [c.status for c in checks]
    out[spec["matched_code"]] = [c.code for c in checks]
    out[spec["matched_name"]] = [c.name for c in checks]
    out[spec["matched_address"]] = [c.address for c in checks]
    suffix = spec["suffix"]
    for col in carried:
        title = f"{col}{suffix}"
        if title in out.columns:
            continue
        out[title] = [c.enrich.get(col, "") for c in checks]
    return out


def _append_result_columns(
    enriched: pd.DataFrame,
    sheet_page: pd.DataFrame | None,
    columns: list[str],
    sheet_name: str,
) -> list[str]:
    """Дописывает в лист задания колонки формы результата, которых в нём нет."""
    existing = {normalize_header_cell(c) for c in enriched.columns}
    added: list[str] = []
    for title in columns:
        if title == "_row_index":
            continue
        if title == "Вкладка":
            key = normalize_header_cell("Вкладка")
            if key not in existing:
                enriched["Вкладка"] = sheet_name
                existing.add(key)
                added.append(title)
            continue
        key = normalize_header_cell(title)
        if title in enriched.columns or key in existing:
            continue
        values: list[Any] = [""] * len(enriched)
        if sheet_page is not None and title in sheet_page.columns:
            for _, row in sheet_page.iterrows():
                try:
                    idx = int(row.get("_row_index"))
                except (TypeError, ValueError):
                    continue
                if 0 <= idx < len(values):
                    values[idx] = row[title]
        enriched[title] = values
        existing.add(key)
        added.append(title)
    return added


def _blank_merged_continuations(
    enriched: pd.DataFrame,
    z_df: pd.DataFrame,
    flags: list[bool],
) -> pd.DataFrame:
    """Строки-продолжения объединённых ячеек: без маппингов, исходник на месте."""
    idxs = [i for i, f in enumerate(flags) if f]
    if not idxs:
        return enriched
    out = enriched.copy()
    base_cols = {c for c in z_df.columns if not str(c).startswith("_")}
    for col in out.columns:
        vals = out[col].tolist()
        if col in base_cols and col in z_df.columns:
            orig = z_df[col].tolist()
            for i in idxs:
                if i < len(vals) and i < len(orig):
                    vals[i] = orig[i]
        else:
            for i in idxs:
                if i < len(vals):
                    vals[i] = ""
        out[col] = vals
    return out


def _split_result_columns(
    added: list[str],
) -> tuple[list[str], list[str], list[str]]:
    """(базовая форма, расширения задания, расширения договора)."""
    contract = set(CONTRACT_EXTENSION_COLUMNS)
    task_ext = set(TASK_EXTENSION_COLUMNS)
    base = [t for t in added if t not in contract and t not in task_ext]
    return (
        base,
        [t for t in added if t in task_ext],
        [t for t in added if t in contract],
    )


def _forward_result_columns(
    sheet_payloads: dict[str, Any],
    page_inputs: list[ResultSheetInput],
    result_page: pd.DataFrame,
    *,
    contract_present: bool,
) -> None:
    """Все колонки Result_Service_Lab должны присутствовать в листе задания."""
    columns = [str(c) for c in result_page.columns]
    if not columns:
        return
    for inp in page_inputs:
        payload = sheet_payloads.get(inp.sheet_name)
        if payload is None:
            continue
        enriched: pd.DataFrame = payload["enriched"]
        sheet_page = build_result_page(
            [inp],
            contract_present=contract_present,
            keep_row_index=True,
        )
        added = _append_result_columns(
            enriched, sheet_page, columns, inp.sheet_name
        )
        base, task_ext, contract_ext = _split_result_columns(added)
        payload["result_base_columns"] = base
        payload["result_task_extension_columns"] = task_ext
        payload["result_contract_extension_columns"] = contract_ext
        logger.info(
            "Лист «%s»: перенесено колонок формы результата — %s",
            inp.sheet_name,
            len(added),
        )


def run_matching(
    z_doc: ZadanieDocument,
    lpu_df: pd.DataFrame | None,
    *,
    lpu_hash: str = "",
    force_rebuild: bool = False,
    overrides: dict[str, dict] | None = None,
    progress_callback: Callable[[int, int, str], None] | None = None,
    should_stop: Callable[[], bool] | None = None,
    source_xlsx_name: str = "",
    source_bytes: bytes | None = None,
    source_path: Any | None = None,
    result_path: Any | None = None,
    contract_df: pd.DataFrame | None = None,
    contract_hash: str = "",
    lpu_prepared: pd.DataFrame | None = None,
    lpu_prepared_from_cache: bool = False,
    lpu_cache_key: str = "",
    lpu_rows_raw: int | None = None,
    persist_lpu_cache: bool = True,
    persist_contract_cache: bool = True,
) -> PipelineResult:
    """Сверка всех листов ТЗ со СПИСКОМ. progress_callback(done, total, sheet_name).

    contract_df — строки листа(ов) «ЛПУ из договора» (второй барьер). Если не
    передан, в результате колонка «ЛПУ в текущем договоре» = «Договор не подгружен».
    result_path — писать готовый Excel сразу в файл (без bytes в памяти).
    lpu_prepared — уже нормализованный справочник (например, из постоянного кэша).
    persist_lpu_cache=False — не сохранять пользовательский справочник на диск.
    """
    overrides = overrides or {}
    cfg = load_matching_config()
    # кэши на весь прогон: имена ЛПУ повторяются между листами
    cfg.setdefault("_brands_cache", {})
    cfg.setdefault("_vmp_name_cache", {})
    normalizer = get_address_normalizer()
    if hasattr(normalizer, "is_configured"):
        cache_mode = "ahunter" if normalizer.is_configured else "stub"  # type: ignore[attr-defined]
    else:
        cache_mode = "stub"

    if lpu_prepared is not None:
        prepared = lpu_prepared
        from_cache = lpu_prepared_from_cache
    else:
        prepared, _key, from_cache = get_or_build_lpu_cache(
            lpu_df,  # type: ignore[arg-type]
            file_hash=lpu_hash,
            force_rebuild=force_rebuild,
            normalizer=normalizer,
            persist_cache=persist_lpu_cache,
        )
    if should_stop and should_stop():
        raise InterruptedError("Остановлено пользователем")
    # индекс строится один раз на прогон, а не на каждый лист ТЗ
    lpu_index = LpuIndex(
        prepared,
        min_token_len=int(cfg.get("min_token_length", 3)),
        cfg=cfg,
    )

    contract_index = build_contract_index(
        contract_df,
        normalizer=normalizer,
        file_hash=contract_hash,
        force_rebuild=force_rebuild,
        persist_cache=persist_contract_cache,
    )
    if should_stop and should_stop():
        raise InterruptedError("Остановлено пользователем")
    contract_stats = ContractStats(
        source_found=contract_index is not None,
        source_names=list(getattr(contract_index, "source_sheets", []) or []),
        rows=0 if contract_index is None else len(contract_index.df),
    )
    contract_carry: list[str] = (
        list(contract_index.carried) if contract_index is not None else []
    )
    contract_cols = contract_column_names(contract_carry)

    stats = RunStats(
        lpu_hash=lpu_hash or "",
        lpu_cache_mode=cache_mode,
        lpu_from_cache=from_cache,
        lpu_rows_prepared=len(prepared),
        lpu_rows_raw=(
            lpu_rows_raw
            if lpu_rows_raw is not None
            else (len(lpu_df) if lpu_df is not None else len(prepared))
        ),
        normalization_version=str(cfg.get("normalization_version") or ""),
        contract_columns=contract_cols,
    )

    if contract_index is None:
        msg = (
            "Договор не подгружен: лист «ЛПУ из договора» / «ЛПУ текущий договор» "
            "не найден ни в задании, ни в отдельном файле — второй барьер сверки "
            "не пройден."
        )
        stats.warnings.append(msg)
        logger.warning(msg)

    enrich_titles, tech_titles, _ = build_column_groups()
    result_sheets: dict[str, pd.DataFrame] = {}
    sheet_payloads: dict[str, Any] = {}
    page_inputs: list[ResultSheetInput] = []

    sheet_frames: list[tuple[Any, pd.DataFrame, dict]] = []
    for sheet in z_doc.sheets:
        ov = overrides.get(sheet.name, {})
        mapping = ov.get("mapping") or sheet.mapping
        z_df = materialize_sheet(
            sheet,
            header_row=ov.get("header_row"),
            mapping=mapping,
        )
        if not _sheet_has_name_address(z_df, mapping):
            msg = (
                f"Лист «{sheet.name}»: не найдены колонки названия и адреса — "
                "сверка пропущена."
            )
            stats.warnings.append(msg)
            stats.sheets_skipped += 1
            logger.warning(msg)
            continue
        sheet_frames.append((sheet, z_df, mapping))

    grand_total = sum(len(df) for _, df, _ in sheet_frames) or 1
    grand_done = 0

    for sheet, z_df, mapping in sheet_frames:
        if should_stop and should_stop():
            raise InterruptedError("Остановлено пользователем")

        sheet_start = grand_done

        def _cb(
            done: int,
            total: int,
            _gs: int = sheet_start,
            _name: str = sheet.name,
        ) -> None:
            nonlocal grand_done
            grand_done = _gs + done
            if progress_callback:
                progress_callback(grand_done, grand_total, _name)

        matches, sheet_addr = match_dataframe(
            z_df,
            prepared,
            normalizer=normalizer,
            progress_callback=_cb,
            should_stop=should_stop,
            sheet_name=sheet.name,
            return_addr_stats=True,
            index=lpu_index,
        )
        assert isinstance(sheet_addr, AddressNormCounters)
        if should_stop and should_stop():
            raise InterruptedError("Остановлено пользователем")
        stats.address_norm.merge(sheet_addr)
        grand_done = sheet_start + len(z_df)
        cont_flags = (
            z_df["_merged_continuation"].fillna(False).astype(bool).tolist()
            if "_merged_continuation" in z_df.columns
            else [False] * len(z_df)
        )

        enriched = enrich_sheet(z_df, matches)

        # --- второй барьер: проверка по ЛПУ из договора ---
        rows_payload = []
        for i, m in enumerate(matches):
            if cont_flags[i]:
                rows_payload.append(
                    {
                        "code": "",
                        "name": "",
                        "address": "",
                        "task_name": "",
                        "task_address": "",
                        "variant": "",
                    }
                )
                continue
            rows_payload.append(
                {
                    "code": str(m.enrich.get("code") or ""),
                    "name": str(m.matched_name or ""),
                    "address": str(m.matched_address or ""),
                    "task_name": str(z_df.iloc[i].get("_lpu_name") or ""),
                    "task_address": str(z_df.iloc[i].get("_lpu_address") or ""),
                    "variant": str(z_df.iloc[i].get("_lpu_variant") or ""),
                }
            )
        checks, sheet_contract = check_rows(
            contract_index, rows_payload, should_stop=should_stop
        )
        if should_stop and should_stop():
            raise InterruptedError("Остановлено пользователем")
        contract_stats.merge(sheet_contract)
        enriched = _attach_contract_columns(enriched, checks, contract_carry)
        enriched = _blank_merged_continuations(enriched, z_df, cont_flags)

        result_sheets[sheet.name] = enriched
        sheet_header_row = int(
            overrides.get(sheet.name, {}).get("header_row", sheet.detection.header_row)
        )
        sheet_payloads[sheet.name] = {
            "header_row": sheet_header_row,
            "enriched": enriched,
            "enrich_columns": enrich_titles,
            "technical_columns": tech_titles,
            "contract_columns": contract_cols,
            "fill_columns": detect_filled_columns(enriched),
        }
        page_inputs.append(
            ResultSheetInput(
                sheet_name=sheet.name,
                z_df=z_df,
                matches=matches,
                checks=checks,
                header_row=sheet_header_row,
                raw=sheet.raw,
                mapping=mapping,
            )
        )
        active_matches = [m for i, m in enumerate(matches) if not cont_flags[i]]
        for k, v in summarize_matches(active_matches).items():
            stats.match[k] = stats.match.get(k, 0) + v
        stats.sheets_matched += 1

    stats.contract = contract_stats
    if contract_index is not None:
        stats.warnings.append(
            f"Проверка по договору: найдено {contract_stats.found}, "
            f"нет в договоре {contract_stats.not_found}."
        )

    result_bytes: bytes | None = None
    result_page = build_result_page(
        page_inputs, contract_present=contract_index is not None
    )
    _forward_result_columns(
        sheet_payloads,
        page_inputs,
        result_page,
        contract_present=contract_index is not None,
    )
    name_l = (source_xlsx_name or "").lower()
    summary_rows = stats.metadata_rows()
    summary_warnings = list(stats.warnings)
    source_obj = source_path if source_path is not None else source_bytes
    export_kwargs = {
        "result_path": result_path,
        "summary_rows": summary_rows,
        "summary_warnings": summary_warnings,
    }
    if source_obj is not None and name_l.endswith((".xlsx", ".xlsm")):
        result_bytes = export_filled_zadanie(
            source_obj,
            sheet_payloads,
            result_page=result_page,
            **export_kwargs,
        )
    elif name_l.endswith(".pdf"):
        result_bytes = export_result_workbook(
            result_sheets,
            result_page=result_page,
            contract_columns=contract_cols,
            **export_kwargs,
        )
    elif result_sheets:
        result_bytes = export_result_excel(
            result_sheets,
            result_page=result_page,
            contract_columns=contract_cols,
            **export_kwargs,
        )

    written_path: str | None = None
    if result_bytes == b"" and result_path is not None:
        written_path = str(result_path)
        result_bytes = None

    return PipelineResult(
        sheets=result_sheets,
        sheet_payloads=sheet_payloads,
        stats=stats,
        result_bytes=result_bytes,
        result_page=result_page,
        result_path=written_path,
    )


def _append_summary_sheet(xlsx_bytes: bytes, stats: RunStats) -> bytes:
    from io import BytesIO

    from openpyxl import load_workbook

    bio = BytesIO(xlsx_bytes)
    try:
        wb = load_workbook(bio)
    except Exception:  # noqa: BLE001
        return xlsx_bytes
    title = "Сводка"
    if title in wb.sheetnames:
        wb.remove(wb[title])
    ws = wb.create_sheet(title, 0)
    ws.append(["Параметр", "Значение"])
    for k, v in stats.metadata_rows():
        ws.append([k, v])
    for w in stats.warnings:
        ws.append(["Предупреждение", w])
    format_worksheet(ws)
    out = BytesIO()
    wb.save(out)
    return out.getvalue()
