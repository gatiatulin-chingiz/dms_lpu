"""Процесс-исполнитель одной сверки (запускается из job_manager)."""

from __future__ import annotations

import copy
import json
import logging
import os
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from src import runtime
from src.combined import (
    combined_has_lpu_list,
    split_combined_tables,
)
from src.contract_lpu import (
    ContractLpuFrame,
    combine_contract_frames,
    materialize_contract_sheet,
)
from src.db_source import DatabaseSourceError, load_lpu_from_database
from src.file_reader import FileReadError, read_tables
from src.lpu_cache import (
    file_content_hash,
    get_or_build_lpu_cache,
    load_canonical_cache,
    save_canonical_cache,
)
from src.lpu_source import ENV_PATH, resolve_server_path
from src.parse_lpu_list import load_lpu_list, materialize_lpu_list
from src.parse_zadanie import (
    ZadanieDocument,
    materialize_sheet,
    zadanie_from_tables,
)
from src.pipeline import run_matching

logger = logging.getLogger("job_worker")


class _Status:
    def __init__(self, job_dir: Path) -> None:
        self.path = job_dir / "status.json"
        self.data: dict[str, Any] = {
            "status": "running",
            "phase": "start",
            "frac": 0.0,
            "text": "Запуск…",
            "pid": os.getpid(),
            "updated_at": time.time(),
        }
        self._last_write = 0.0
        self._last_text = ""

    def update(self, *, force: bool = False, **fields: Any) -> None:
        self.data.update(fields)
        self.data["pid"] = os.getpid()
        self.data["updated_at"] = time.time()
        now = time.monotonic()
        text = str(self.data.get("text") or "")
        if not force and (now - self._last_write) < 0.15 and text == self._last_text:
            return
        self._last_write = now
        self._last_text = text
        runtime.atomic_write_json(self.path, self.data)


def _log_rss(stage: str) -> None:
    mb = runtime.rss_mb()
    if mb is not None:
        logger.info("RSS[%s]=%.1f МБ", stage, mb)


def _default_lpu_label(request: dict[str, Any]) -> str:
    if request.get("lpu_path"):
        return f"Загруженный файл «{request.get('lpu_name') or Path(str(request['lpu_path'])).name}»"
    if request.get("lpu_mode") == "combined":
        return f"Лист-справочник в файле «{request.get('zadanie_name') or 'задание'}»"
    path = resolve_server_path()
    if path is not None:
        return f"Файл на сервере: {path.name}"
    return "Справочник ЛПУ по умолчанию"


def _clean_mapping(mapping: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in mapping.items():
        out[str(key)] = None if value is None else str(value)
    return out


def _candidate_payload(sheet, row_index: int, score: float, cells: list[str]) -> dict[str, Any]:
    tmp_sheet = copy.copy(sheet)
    tmp_df = materialize_sheet(tmp_sheet, header_row=row_index)
    options = [c for c in tmp_df.columns if not str(c).startswith("_")]
    form_mapping = _clean_mapping(dict(tmp_sheet.mapping))
    combo = form_mapping.get("name_and_address")
    if combo:
        if not form_mapping.get("name"):
            form_mapping["name"] = combo
        if not form_mapping.get("address"):
            form_mapping["address"] = combo
    return {
        "header_row": int(row_index),
        "score": float(score),
        "cells": [str(c) for c in (cells or [])[:6]],
        "options": [str(c) for c in options],
        "mapping": form_mapping,
    }


def _build_confirmation(z_doc: ZadanieDocument, lpu_label: str) -> dict[str, Any]:
    sheets_desc: list[dict[str, Any]] = []
    for sheet in z_doc.sheets:
        det = sheet.detection
        warnings = [str(w) for w in (sheet.warnings or [])]
        if det.needs_confirmation:
            candidates = []
            for cand in det.candidates or []:
                candidates.append(
                    _candidate_payload(sheet, cand.row_index, cand.score, cand.cells)
                )
            if not candidates:
                candidates.append(
                    _candidate_payload(sheet, det.header_row, det.confidence, [])
                )
            sheets_desc.append(
                {
                    "name": sheet.name,
                    "warnings": warnings,
                    "source_format": sheet.source_format,
                    "needs_confirmation": True,
                    "candidates": candidates,
                }
            )
        else:
            sheets_desc.append(
                {
                    "name": sheet.name,
                    "warnings": warnings,
                    "source_format": sheet.source_format,
                    "needs_confirmation": False,
                    "header_row": int(det.header_row),
                    "mapping": _clean_mapping(dict(sheet.mapping)),
                }
            )
    return {"lpu_label": lpu_label, "sheets": sheets_desc}


def _contract_from_task_and_file(
    z_doc: ZadanieDocument,
    contract_path: str | None,
    contract_name: str | None,
) -> tuple[Any, str, str | None]:
    frames: list[ContractLpuFrame] = []
    names: list[str] = []
    for table in z_doc.contract_sheets or []:
        if getattr(table, "raw", None) is None or len(table.raw) < 2:
            continue
        frames.append(materialize_contract_sheet(table.raw, sheet_name=str(table.name)))
        names.append(f"ЗАДАНИЕ: {table.name}")
    read_warning: str | None = None
    if contract_path:
        try:
            tables = read_tables(
                path=contract_path,
                filename=contract_name or Path(contract_path).name,
            )
            for table in tables or []:
                if getattr(table, "raw", None) is None or len(table.raw) < 2:
                    continue
                frames.append(
                    materialize_contract_sheet(table.raw, sheet_name=str(table.name))
                )
                names.append(f"{contract_name or Path(contract_path).name}: {table.name}")
        except Exception as exc:  # noqa: BLE001 — как раньше: предупреждение и идём дальше
            logger.exception("Ошибка чтения файла договора")
            read_warning = f"Файл договора не прочитан: {exc}"
    contract_doc = combine_contract_frames(frames)
    contract_df = contract_doc.df if contract_doc is not None else None
    contract_hash = ""
    if contract_df is not None:
        payload = "|".join(
            [
                *names,
                str(len(contract_df)),
                *contract_doc.carried_columns,
            ]
        )
        contract_hash = file_content_hash(data=payload.encode("utf-8"))
    return contract_df, contract_hash, read_warning


def _load_lpu_for_run(
    request: dict[str, Any],
    z_doc: ZadanieDocument,
    l_doc: Any,
    *,
    settings: runtime.RuntimeSettings,
) -> dict[str, Any]:
    """Возвращает параметры справочника для run_matching.

    Канонический справочник из образа получает постоянный parquet-кэш по hash
    файла; пользовательские (загруженный файл / лист комбинированного файла)
    не пишутся на диск и живут только в этом процессе.
    """
    lpu_path = request.get("lpu_path")
    z_path = str(request.get("zadanie_path") or "")
    z_name = str(request.get("zadanie_name") or Path(z_path).name)
    if lpu_path:
        l_name = str(request.get("lpu_name") or Path(lpu_path).name)
        doc = load_lpu_list(path=lpu_path, filename=l_name)
        raw_df = materialize_lpu_list(doc)
        if len(raw_df) == 0:
            raise FileReadError(
                "Справочник ЛПУ пуст: не найдено строк с названием или кодом ЛПУ."
            )
        return {
            "lpu_df": raw_df,
            "lpu_prepared": None,
            "lpu_hash": file_content_hash(path=lpu_path),
            "lpu_label": f"Загруженный файл «{l_name}»",
            "lpu_note": None,
            "lpu_rows_raw": len(raw_df),
            "persist_lpu_cache": False,
            "lpu_prepared_from_cache": False,
        }
    if l_doc is not None:
        raw_df = materialize_lpu_list(l_doc)
        if len(raw_df) == 0:
            raise FileReadError(
                "В файле найден лист справочника, но в нём нет строк с ЛПУ."
            )
        return {
            "lpu_df": raw_df,
            "lpu_prepared": None,
            "lpu_hash": file_content_hash(path=z_path),
            "lpu_label": f"Лист-справочник в файле «{z_name}»",
            "lpu_note": None,
            "lpu_rows_raw": len(raw_df),
            "persist_lpu_cache": False,
            "lpu_prepared_from_cache": False,
        }

    # Сначала БД (как раньше), при её недоступности — файл из образа.
    from src.ahunter_client import get_address_normalizer

    note: str | None = None
    try:
        db_df = load_lpu_from_database()
    except DatabaseSourceError as exc:
        note = str(exc)
    except Exception as exc:  # noqa: BLE001
        note = f"База данных недоступна: {exc}"
        logger.warning("Источник БД недоступен", exc_info=True)
    else:
        if db_df is not None and len(db_df) > 0:
            return {
                "lpu_df": db_df,
                "lpu_prepared": None,
                "lpu_hash": "db",
                "lpu_label": "База данных страховой",
                "lpu_note": None,
                "lpu_rows_raw": len(db_df),
                "persist_lpu_cache": True,
                "lpu_prepared_from_cache": False,
            }
        note = "В базе данных нет записей ЛПУ."

    path = resolve_server_path()
    if path is None:
        msg = (
            f"Серверный справочник не настроен: секция server_file "
            f"в config/sources.yaml или переменная {ENV_PATH}."
        )
        raise DatabaseSourceError(f"{note} {msg}" if note else msg)
    if not path.is_file():
        msg = f"Справочник на сервере не найден: {path}."
        raise DatabaseSourceError(f"{note} {msg}" if note else msg)

    lpu_hash = file_content_hash(path=path)
    normalizer = get_address_normalizer()
    updated = datetime.fromtimestamp(path.stat().st_mtime)
    cached = load_canonical_cache(lpu_hash, normalizer)
    if cached is not None:
        prepared, key, meta = cached
        rows_raw = int(meta.get("row_count_raw") or len(prepared))
        label = (
            f"Файл на сервере: {path.name} "
            f"({rows_raw} строк, от {updated:%d.%m.%Y})"
        )
        logger.info(
            "Канонический справочник из постоянного кэша: %s строк (key=%s)",
            len(prepared),
            key[:8],
        )
        return {
            "lpu_df": None,
            "lpu_prepared": prepared,
            "lpu_cache_key": key,
            "lpu_hash": lpu_hash,
            "lpu_label": label,
            "lpu_note": note,
            "lpu_rows_raw": rows_raw,
            "persist_lpu_cache": False,
            "lpu_prepared_from_cache": True,
        }

    doc = load_lpu_list(path=path, filename=path.name)
    raw_df = materialize_lpu_list(doc)
    if len(raw_df) == 0:
        raise DatabaseSourceError(f"В файле {path.name} не найдено строк ЛПУ.")
    prepared, _k, _hit = get_or_build_lpu_cache(
        raw_df,
        file_hash=lpu_hash,
        normalizer=normalizer,
        persist_cache=False,
    )
    key = save_canonical_cache(
        lpu_hash,
        prepared,
        normalizer=normalizer,
        meta={"row_count_raw": len(raw_df), "rows_prepared": len(prepared)},
    )
    label = (
        f"Файл на сервере: {path.name} "
        f"({len(raw_df)} строк, от {updated:%d.%m.%Y})"
    )
    logger.info(
        "Канонический справочник нормализован и сохранён: %s строк (key=%s)",
        len(prepared),
        key[:8],
    )
    return {
        "lpu_df": None,
        "lpu_prepared": prepared,
        "lpu_cache_key": key,
        "lpu_hash": lpu_hash,
        "lpu_label": label,
        "lpu_note": note,
        "lpu_rows_raw": len(raw_df),
        "persist_lpu_cache": False,
        "lpu_prepared_from_cache": False,
    }


def _process(job_dir: Path, request: dict[str, Any], status: _Status) -> None:
    settings = runtime.load_settings()
    job_id = str(request.get("job_id") or job_dir.name)
    token = str(request.get("result_token") or "")
    if not runtime.valid_token(token):
        raise RuntimeError("Некорректный токен результата")
    cancel_path = job_dir / "cancel"
    z_path = str(request.get("zadanie_path") or "")
    z_name = str(request.get("zadanie_name") or Path(z_path).name)
    if not z_path or not Path(z_path).is_file():
        raise FileReadError("Файл задания не найден на диске.")

    status.update(
        force=True,
        status="running",
        phase="parse",
        frac=0.04,
        text="Читаю файлы…",
    )
    _log_rss("parse:start")
    tables = read_tables(path=z_path, filename=z_name)
    if not tables:
        raise FileReadError("В файле задания нет листов с данными.")

    l_doc = None
    lpu_mode = "default"
    lpu_path = request.get("lpu_path")
    if lpu_path:
        lpu_mode = "uploaded"
        z_doc = zadanie_from_tables(tables, source_name=z_name)
    elif combined_has_lpu_list(tables):
        lpu_mode = "combined"
        z_doc, l_doc = split_combined_tables(tables, source_name=z_name)
    else:
        lpu_mode = "default"
        z_doc = zadanie_from_tables(tables, source_name=z_name)
    request_for_label = {**request, "lpu_mode": lpu_mode}
    if not z_doc.sheets:
        raise FileReadError("В файле не найдено листов задания для сверки.")

    overrides = request.get("overrides")
    needs_confirm = any(
        sheet.detection.needs_confirmation for sheet in z_doc.sheets
    )
    if needs_confirm and overrides is None:
        descriptor = _build_confirmation(z_doc, _default_lpu_label(request_for_label))
        runtime.atomic_write_json(job_dir / "confirmation.json", descriptor)
        status.update(
            force=True,
            status="needs_confirmation",
            phase="confirmation",
            frac=1.0,
            text="Нужно подтвердить шапку и колонки.",
        )
        logger.info("Задача %s: требуется подтверждение шапки", job_id)
        return

    if cancel_path.exists():
        raise InterruptedError("Остановлено пользователем")
    status.update(
        force=True,
        phase="sources",
        frac=0.12,
        text="Готовлю справочник ЛПУ…",
    )
    _log_rss("parse:done")

    lpu_info = _load_lpu_for_run(request, z_doc, l_doc, settings=settings)
    _log_rss("lpu:ready")

    contract_df, contract_hash, contract_warning = _contract_from_task_and_file(
        z_doc,
        request.get("contract_path"),
        request.get("contract_name"),
    )

    if cancel_path.exists():
        raise InterruptedError("Остановлено пользователем")

    total_frac_start = 0.2
    total_frac_end = 0.92
    last_progress = 0.0

    def _cb(done: int, total: int, sheet_name: str) -> None:
        nonlocal last_progress
        if cancel_path.exists():
            return
        now = time.monotonic()
        if done < max(total, 1):
            frac = total_frac_start + (total_frac_end - total_frac_start) * (
                done / max(total, 1)
            )
            text = f"Сверка «{sheet_name}»: {done}/{total} строк"
            phase = "match"
        else:
            frac = 0.94
            text = "Формирую Excel…"
            phase = "export"
        if now - last_progress < 0.15 and phase == "match":
            return
        last_progress = now
        status.update(force=True, phase=phase, frac=frac, text=text)

    status.update(
        force=True,
        phase="match",
        frac=total_frac_start,
        text="Сверяю ЛПУ…",
    )
    out_file = runtime.result_path(token)
    tmp_meta = runtime.result_meta_path(token)
    try:
        pipe = run_matching(
            z_doc,
            lpu_info["lpu_df"],
            lpu_hash=lpu_info["lpu_hash"],
            overrides=overrides or {},
            progress_callback=_cb,
            should_stop=lambda: cancel_path.exists(),
            source_xlsx_name=z_name,
            source_path=z_path,
            result_path=out_file,
            contract_df=contract_df,
            contract_hash=contract_hash,
            lpu_prepared=lpu_info["lpu_prepared"],
            lpu_prepared_from_cache=lpu_info["lpu_prepared_from_cache"],
            lpu_cache_key=lpu_info.get("lpu_cache_key", ""),
            lpu_rows_raw=lpu_info["lpu_rows_raw"],
            persist_lpu_cache=lpu_info["persist_lpu_cache"],
            persist_contract_cache=False,
        )
        if cancel_path.exists():
            raise InterruptedError("Остановлено пользователем")
        _log_rss("match:done")

        stats = pipe.stats
        warnings = [str(w) for w in stats.warnings]
        if contract_warning:
            warnings.append(contract_warning)
        created = time.time()
        has_file = out_file.is_file()
        meta = {
            "result_token": token if has_file else None,
            "file_name": "ЗАДАНИЕ_сверка.xlsx",
            "result_file": f"{token}.xlsx" if has_file else None,
            "created_at": created,
            "expires_at": created + settings.result_ttl_hours * 3600,
            "size_bytes": out_file.stat().st_size if has_file else 0,
            "stats": dict(stats.match),
            "addr_stats": stats.address_norm.as_dict(),
            "contract_stats": stats.contract.as_dict(),
            "contract_columns": list(stats.contract_columns),
            "run_meta": stats.metadata_rows(),
            "warnings": warnings,
            "lpu_source": lpu_info["lpu_label"],
            "lpu_note": lpu_info["lpu_note"],
            "duration_sec": time.time() - float(request.get("submitted_at") or created),
        }
        if has_file:
            runtime.atomic_write_json(tmp_meta, meta)
        runtime.atomic_write_json(job_dir / "result.json", meta)
        status.update(
            force=True,
            status="done",
            phase="done",
            frac=1.0,
            text="Готово",
            result_token=token if has_file else None,
            lpu_label=lpu_info["lpu_label"],
            lpu_note=lpu_info["lpu_note"],
        )
        logger.info(
            "Задача %s завершена: найдено=%s, всего=%s, файл=%s (%.1f МБ)",
            job_id,
            stats.match.get("found", 0),
            stats.match.get("total", 0),
            has_file,
            (out_file.stat().st_size / (1024 * 1024)) if has_file else 0.0,
        )
    except BaseException:
        # не оставляем полуфабрикаты результата
        for path in (out_file, out_file.with_name(f".{out_file.name}.tmp"), tmp_meta):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
        raise


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    args = argv if argv is not None else sys.argv[1:]
    job_dir = Path(args[0] if args else "").resolve()
    request = runtime.read_json(job_dir / "request.json")
    if not isinstance(request, dict):
        logger.error("Нет request.json в %s", job_dir)
        return 2
    status = _Status(job_dir)
    status.update(force=True)
    try:
        _process(job_dir, request, status)
        return 0
    except InterruptedError as exc:
        logger.info("Задача остановлена: %s", job_dir.name)
        status.update(
            force=True,
            status="stopped",
            phase="stopped",
            frac=1.0,
            text=str(exc) or "Остановлено пользователем",
        )
        return 0
    except DatabaseSourceError as exc:
        logger.error("Источник справочника недоступен: %s", exc)
        status.update(
            force=True,
            status="error",
            phase="error",
            frac=1.0,
            text="Список ЛПУ недоступен",
            error_type="DatabaseSourceError",
            error=str(exc),
        )
        return 1
    except FileReadError as exc:
        logger.error("Ошибка чтения: %s", exc)
        status.update(
            force=True,
            status="error",
            phase="error",
            frac=1.0,
            text=str(exc),
            error_type="FileReadError",
            error=str(exc),
        )
        return 1
    except Exception as exc:  # noqa: BLE001
        logger.exception("Ошибка выполнения задачи %s", job_dir.name)
        status.update(
            force=True,
            status="error",
            phase="error",
            frac=1.0,
            text="Не удалось выполнить сверку",
            error_type=type(exc).__name__,
            error=str(exc),
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
