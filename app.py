"""Streamlit-приложение сверки ЛПУ ЗАДАНИЕ ↔ СПИСОК ЛПУ."""

from __future__ import annotations

import logging
import os
import re
import secrets
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import streamlit as st

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src import runtime
from src.job_manager import get_manager

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("app")

st.set_page_config(
    page_title="Сверка ЛПУ ДМС",
    page_icon="🏥",
    layout="wide",
    initial_sidebar_state="collapsed",
)

st.markdown(
    """
<style>
  [data-testid="stAppViewContainer"] { background: #fbfbfd; }
  .block-container { padding-top: 2.2rem; padding-bottom: 3rem; max-width: 1080px; }
  h1 { font-size: 2rem !important; font-weight: 650 !important;
       letter-spacing: -0.02em; margin-bottom: 0.1rem; }
  div[data-testid="stCaptionContainer"] p { color: #7a8190; }

  div[data-testid="stFileUploader"] {
    background: #ffffff;
    border: 1px solid #e8ebf0;
    border-radius: 14px;
    padding: 12px 14px 8px;
    box-shadow: 0 1px 2px rgba(16, 24, 40, 0.04);
  }
  div[data-testid="stFileUploader"] section[data-testid="stFileUploaderDropzone"] {
    background: #fafbfc;
    border: 1px dashed #d7dce5;
    border-radius: 10px;
  }

  div[data-testid="stMetric"] {
    background: #ffffff;
    border: 1px solid #e8ebf0;
    border-radius: 12px;
    padding: 12px 14px;
    box-shadow: 0 1px 2px rgba(16, 24, 40, 0.04);
  }
  div[data-testid="stMetricLabel"] p { color: #7a8190; font-size: 0.78rem; }
  div[data-testid="stMetricValue"] { font-size: 1.55rem; }

  .stButton > button[kind="primary"] {
    border-radius: 10px;
    font-weight: 600;
    padding: 0.55rem 1.25rem;
  }

  div[data-testid="stExpander"] {
    border: 1px solid #e8ebf0;
    border-radius: 12px;
    background: #ffffff;
  }

  section[data-testid="stSidebar"],
  div[data-testid="collapsedControl"],
  button[kind="header"] { display: none !important; }
</style>
""",
    unsafe_allow_html=True,
)

UPLOAD_TYPES = ["xlsx", "xls", "csv", "pdf"]
CONTRACT_TYPES = ["xlsx", "xls", "csv"]

_FIELD_LABELS: dict[str, str] = {
    "name": "Название ЛПУ *",
    "address": "Адрес *",
    "city": "Город (необязательно)",
    "vmp": "ВМП (необязательно)",
    "variant": "Программа / вариант (необязательно)",
    "age_category": "Возрастная категория (необязательно)",
}

_XLSX_MIME = (
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
)


def _fmt_sec(sec: float) -> str:
    sec = max(0, int(sec))
    m, s = divmod(sec, 60)
    h, m = divmod(m, 60)
    if h:
        return f"{h:d}:{m:02d}:{s:02d}"
    return f"{m:d}:{s:02d}"


def _safe_suffix(name: str) -> str:
    suffix = Path(name or "").suffix.lower()
    return suffix if re.fullmatch(r"\.[A-Za-z0-9]{1,10}", suffix) else ""


def _save_upload(uploaded, dest_dir: Path, max_mb: int) -> Path:
    """Потоково сохраняет загрузку на диск, не поднимая весь файл в память."""
    name = str(getattr(uploaded, "name", "upload"))
    size_hint = getattr(uploaded, "size", None)
    limit = max_mb * 1024 * 1024
    if size_hint is not None and int(size_hint) > limit:
        raise ValueError(
            f"Файл «{name}» больше {max_mb} МБ. Уменьшите файл или попросите "
            "администратора увеличить лимит MAX_UPLOAD_MB."
        )
    free_mb = runtime.free_disk_mb()
    settings = runtime.load_settings()
    if free_mb is not None and free_mb < settings.min_free_disk_mb:
        raise ValueError(
            "На сервере недостаточно свободного места для загрузки файла."
        )
    dest_dir.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix="upload_", suffix=_safe_suffix(name), dir=dest_dir
    )
    path = Path(tmp_name)
    total = 0
    try:
        try:
            uploaded.seek(0)
        except Exception:  # noqa: BLE001
            pass
        with os.fdopen(fd, "wb") as out:
            while True:
                chunk = uploaded.read(1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > limit:
                    raise ValueError(
                        f"Файл «{name}» больше {max_mb} МБ. Уменьшите файл или "
                        "попросите администратора увеличить лимит MAX_UPLOAD_MB."
                    )
                out.write(chunk)
        if total == 0:
            raise ValueError(f"Файл «{name}» пустой.")
    except BaseException:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    logger.info("Загрузка сохранена: %s (%.2f МБ)", name, total / (1024 * 1024))
    return path


def _init_state() -> None:
    defaults = {
        "session_id": secrets.token_hex(8),
        "job": None,
        "pending": None,
        "pending_request": None,
        "result_token": None,
        "result_meta": None,
        "run_notice": None,
        "run_notice_detail": None,
    }
    for key, value in defaults.items():
        if key not in st.session_state:
            st.session_state[key] = value


def _clear_result_state() -> None:
    st.session_state.result_token = None
    st.session_state.result_meta = None
    st.session_state.run_notice = None
    st.session_state.run_notice_detail = None



def _fmt_mb(value: float | None) -> str:
    if value is None:
        return "—"
    return f"{value:,.0f} МБ".replace(",", " ")


def _fmt_percent(value: float | None) -> str:
    if value is None:
        return "—"
    return f"{value:.0f}%"


def _fmt_cores(value: float | None) -> str:
    if value is None:
        return "—"
    if abs(value - round(value)) <= 0.005:
        n = int(round(value))
        mod10 = n % 10
        mod100 = n % 100
        if 11 <= mod100 <= 14:
            word = "ядер"
        elif mod10 == 1:
            word = "ядро"
        elif 2 <= mod10 <= 4:
            word = "ядра"
        else:
            word = "ядер"
        return f"{n} {word}"
    text = f"{value:.2f}".rstrip("0").rstrip(".")
    return f"{text} ядра"


def _resource_snapshot() -> dict[str, Any]:
    snap = runtime.resource_usage()
    snap["jobs"] = get_manager().overview()

    cpu_used_usec = snap.get("cpu_used_usec")
    cpu_percent = None
    now = time.time()
    if cpu_used_usec is not None:
        cpu_used_usec = float(cpu_used_usec)
        prev = st.session_state.get("resource_cpu_sample")
        if isinstance(prev, dict) and prev.get("used_usec") is not None:
            dt = max(0.2, now - float(prev.get("t") or now))
            du = max(0.0, cpu_used_usec - float(prev.get("used_usec") or cpu_used_usec))
            cores = float(snap.get("cpu_limit") or os.cpu_count() or 1)
            if cores > 0:
                cpu_percent = du / 1_000_000.0 / (dt * cores) * 100.0
                cpu_percent = max(0.0, min(100.0, cpu_percent))
        st.session_state["resource_cpu_sample"] = {
            "t": now,
            "used_usec": cpu_used_usec,
        }

    snap["cpu_used_percent"] = cpu_percent
    return snap


def _render_resources() -> None:
    with st.expander("Ресурсы", expanded=False):
        try:
            snap = _resource_snapshot()
            jobs = snap.get("jobs") or {}

            mem_limit = snap.get("memory_limit_mb")
            mem_used = snap.get("memory_used_mb")
            mem_percent = None
            mem_free = None
            if mem_limit and mem_used is not None:
                mem_percent = max(0.0, min(100.0, mem_used / mem_limit * 100.0))
                mem_free = max(0.0, mem_limit - mem_used)

            col1, col2, col3, col4 = st.columns(4)
            col1.metric(
                "Память",
                _fmt_mb(mem_used),
                f"лимит {_fmt_mb(mem_limit)}" if mem_limit is not None else None,
                delta_color="off",
            )
            if mem_free is not None:
                col2.metric(
                    "Занято",
                    _fmt_percent(mem_percent),
                    f"свободно {_fmt_mb(mem_free)}",
                    delta_color="off",
                )
            else:
                col2.metric("Занято", _fmt_percent(mem_percent))
            col3.metric("CPU", _fmt_cores(snap.get("cpu_limit")))
            col4.metric("Загрузка CPU", _fmt_percent(snap.get("cpu_used_percent")))

            details = []
            if snap.get("parent_rss_mb") is not None:
                details.append(f"Интерфейс: {_fmt_mb(snap.get('parent_rss_mb'))}")
            if jobs.get("worker_rss_mb") is not None:
                details.append(f"Worker сейчас: {_fmt_mb(jobs.get('worker_rss_mb'))}")
            if jobs.get("worker_peak_mb") is not None:
                details.append(f"Пик worker: {_fmt_mb(jobs.get('worker_peak_mb'))}")
            details.append(
                f"Задачи: активные {jobs.get('active', 0)} · очередь {jobs.get('queued', 0)}"
            )
            details.append(f"Лимит на задачу: {_fmt_mb(jobs.get('job_memory_limit_mb'))}")
            if snap.get("free_disk_mb") is not None:
                details.append(f"Свободно на диске: {_fmt_mb(snap.get('free_disk_mb'))}")
            if snap.get("cpu_usage_source") == "process":
                details.append("CPU считается по процессу приложения: cgroup недоступен")

            st.caption(" · ".join(details))
            st.caption(f"Снимок: {time.strftime('%d.%m.%Y %H:%M:%S')}")
            if st.button("Обновить", key="refresh_resources"):
                st.rerun()
        except Exception as exc:  # noqa: BLE001
            st.caption(f"Метрики недоступны: {exc}")


def _start_job(request_base: dict[str, Any], overrides: dict | None = None) -> str:
    request = dict(request_base)
    if overrides is not None:
        request["overrides"] = overrides
    job_id = get_manager().submit(request)
    st.session_state.job = {"id": job_id, "t0": time.time()}
    return job_id


def _watch_job() -> dict[str, Any] | None:
    manager = get_manager()
    job_id = st.session_state.job["id"]
    info = manager.get(job_id)
    if info is None:
        return None
    st_name = info.get("status")
    if st_name in {"done", "error", "stopped", "needs_confirmation"}:
        return info

    frac = float(info.get("frac") or 0.0)
    text = str(info.get("text") or "")
    if st_name == "queued":
        pos = info.get("queue_pos")
        text = f"В очереди на сверку{f' (позиция {pos})' if pos else ''}…"
        frac = 0.0
    elif info.get("stopping"):
        text = "Останавливаю сверку…" if not text else text
    elapsed = _fmt_sec(float(info.get("elapsed") or 0.0))
    st.progress(min(1.0, max(0.0, frac)))
    st.caption(f"{text} · {elapsed}" if text else elapsed)
    stop_clicked = st.button(
        "Останавливаю…" if info.get("stopping") else "Остановить сверку",
        key="stop_btn",
        disabled=bool(info.get("stopping")),
    )
    if stop_clicked:
        manager.cancel(job_id)
        time.sleep(0.15)
        st.rerun()
    time.sleep(0.4)
    st.rerun()

def _mapping_editor(sheet_name: str, candidate: dict[str, Any]) -> dict[str, Any]:
    mapping = dict(candidate.get("mapping") or {})
    options = [str(c) for c in (candidate.get("options") or [])]
    header_row = int(candidate.get("header_row") or 0)
    st.caption(f"Колонки «{sheet_name}»")
    new_map: dict[str, Any] = {k: None for k in mapping}
    for key in _FIELD_LABELS:
        new_map.setdefault(key, None)
    cols = st.columns(3)
    choices = ["— не выбрано —"] + options
    for i, key in enumerate(_FIELD_LABELS):
        with cols[i % 3]:
            current = mapping.get(key)
            current_s = None if current is None else str(current)
            idx = choices.index(current_s) if current_s in choices else 0
            chosen = st.selectbox(
                _FIELD_LABELS[key],
                choices,
                index=idx,
                key=f"map_{sheet_name}_{header_row}_{key}",
            )
            new_map[key] = None if chosen == "— не выбрано —" else chosen
    return new_map


def _render_confirmation(confirmation: dict[str, Any]) -> dict[str, Any]:
    sheets = confirmation.get("sheets") or []
    for item in sheets:
        for warning in item.get("warnings") or []:
            st.warning(warning)
        if item.get("source_format") == "pdf":
            st.info(
                f"Лист «{item.get('name')}» загружен из PDF — проверьте шапку "
                "и колонки."
            )
    overrides: dict[str, Any] = {}
    for item in sheets:
        name = str(item.get("name"))
        if item.get("needs_confirmation"):
            st.warning(f"Проверьте шапку листа «{name}»")
            st.caption(
                "Система не уверена, где шапка. Укажите строку шапки и "
                "колонки с названием ЛПУ и адресом."
            )
            st.caption(
                "* Обязательно заполнить «Название ЛПУ» и «Адрес». "
                "Если ЛПУ и адрес записаны в одной колонке, выберите её "
                "в обоих полях. Остальные поля необязательны."
            )
            candidates = list(item.get("candidates") or [])
            if not candidates:
                candidates = [
                    {"header_row": 0, "score": 0.0, "cells": [], "options": [], "mapping": {}}
                ]
            labels = [
                f"строка {int(c.get('header_row', 0)) + 1} "
                f"(score={float(c.get('score', 0.0)):.1f}): "
                f"{', '.join(str(x) for x in (c.get('cells') or [])[:6])}"
                for c in candidates
            ]
            choice = st.selectbox(
                f"Шапка: {name}",
                options=list(range(len(labels))),
                format_func=lambda i, labels=labels: labels[i],
                key=f"hdr_{name}",
            )
            cand = candidates[int(choice or 0)]
            mapping = _mapping_editor(name, cand)
            overrides[name] = {
                "header_row": int(cand.get("header_row") or 0),
                "mapping": mapping,
            }
        else:
            overrides[name] = {
                "header_row": int(item.get("header_row") or 0),
                "mapping": dict(item.get("mapping") or {}),
            }
    return overrides


def _download_button(token: str, meta: dict[str, Any]) -> None:
    path = runtime.result_path(token)
    if not path.is_file():
        st.warning(
            "Файл результата уже удалён по сроку хранения или квоте. "
            "Запустите сверку заново."
        )
        return
    get_manager().protect_result(token)
    file_name = str(meta.get("file_name") or "ЗАДАНИЕ_сверка.xlsx")

    def _load_result(p: str = str(path)) -> bytes:
        return Path(p).read_bytes()

    st.download_button(
        "Скачать Excel",
        data=_load_result,
        file_name=file_name,
        mime=_XLSX_MIME,
        type="primary",
        key="download_result",
    )


def _render_result(meta: dict[str, Any], token: str | None) -> None:
    s = meta.get("stats") or {}
    total = int(s.get("total", 0) or 0)
    found = int(s.get("found", 0) or 0)
    multi = int(s.get("multi", 0) or 0)
    review_only = max(0, int(s.get("partial_or_review", 0) or 0) - multi)

    st.markdown("### Результат")
    row1 = st.columns(3)
    row1[0].metric("Всего строк", total)
    row1[1].metric("Найдено", found)
    row1[2].metric("Низкая уверенность", review_only)
    row2 = st.columns(3)
    row2[0].metric("Много вариантов", multi)
    row2[1].metric("Не найдено", int(s.get("not_found", 0) or 0))
    row2[2].metric("Нет данных", int(s.get("no_data", 0) or 0))

    if token and runtime.result_path(token).is_file():
        _download_button(token, meta)
        expires = meta.get("expires_at")
        expires_text = ""
        if expires:
            try:
                expires_text = time.strftime("%d.%m.%Y %H:%M", time.localtime(float(expires)))
            except Exception:  # noqa: BLE001
                expires_text = ""
        st.caption(
            "Файл результата хранится на сервере ограниченное время"
            + (f" (до {expires_text})" if expires_text else "")
            + "."
        )
    else:
        st.info(
            "Excel-файл результата не сформирован: в задании не нашлось "
            "листов с данными для сверки."
        )

    with st.expander("Технические детали"):
        if meta.get("lpu_source"):
            st.caption(f"Источник СПИСКА ЛПУ: {meta.get('lpu_source')}.")
        if meta.get("lpu_note"):
            st.caption(f"База данных не использована: {meta.get('lpu_note')}")
        contract_stats = meta.get("contract_stats")
        if contract_stats:
            c = contract_stats
            if c.get("source_found"):
                st.caption(
                    f"Договор («{c.get('sources') or '—'}», "
                    f"{c.get('rows', 0)} строк): найдено {c.get('found', 0)}, "
                    f"нет в договоре {c.get('not_found', 0)}, "
                    f"нет данных {c.get('no_data', 0)}."
                )
            else:
                st.caption(
                    "Договор не подгружен — в результате отмечено "
                    "«Договор не подгружен»."
                )
        addr_stats = meta.get("addr_stats")
        if addr_stats:
            a = addr_stats
            st.caption(
                f"Нормализация адресов: Ahunter {a.get('ahunter', 0)}, "
                f"Stub {a.get('stub', 0)}, Fallback {a.get('stub_fallback', 0)} "
                f"из {a.get('total', 0)}."
            )
        contract_columns = meta.get("contract_columns")
        if contract_columns:
            st.caption("Колонки договора: " + ", ".join(contract_columns))
        for warning in meta.get("warnings") or []:
            st.caption(warning)
        for row in meta.get("run_meta") or []:
            if isinstance(row, (list, tuple)) and len(row) >= 2:
                st.text(f"{row[0]}: {row[1]}")
            else:
                st.text(str(row))


_init_state()

st.title("Сверка ЛПУ")
st.caption("Загрузите задание — остальное система сделает сама.")
st.write("")
_render_resources()

col_z, col_l, col_c = st.columns(3, gap="medium")
with col_z:
    zadanie_file = st.file_uploader(
        "Задание",
        type=UPLOAD_TYPES,
        key="zadanie",
    )
with col_l:
    lpu_file = st.file_uploader(
        "Справочник ЛПУ",
        type=UPLOAD_TYPES,
        key="lpu",
        help=(
            "Необязательно. Без файла справочник берётся из базы данных, "
            "а если база недоступна — из файла, положенного на сервер."
        ),
    )
with col_c:
    contract_file = st.file_uploader(
        "ЛПУ из договора",
        type=CONTRACT_TYPES,
        key="contract",
        help=(
            "Необязательно. Можно не загружать, если лист «ЛПУ из договора» "
            "уже есть в файле задания."
        ),
    )

st.write("")
run_disabled = (
    zadanie_file is None
    or st.session_state.job is not None
    or st.session_state.pending is not None
)
run = st.button("Выполнить сверку", type="primary", disabled=run_disabled)

if run and st.session_state.job is None and st.session_state.pending is None:
    _clear_result_state()
    settings = runtime.load_settings()
    run_dir = (
        runtime.uploads_dir()
        / str(st.session_state.session_id)
        / secrets.token_hex(8)
    )
    try:
        with st.spinner("Сохраняю загруженные файлы…"):
            z_path = _save_upload(zadanie_file, run_dir, settings.max_upload_mb)
            l_path = (
                _save_upload(lpu_file, run_dir, settings.max_upload_mb)
                if lpu_file is not None
                else None
            )
            c_path = (
                _save_upload(contract_file, run_dir, settings.max_upload_mb)
                if contract_file is not None
                else None
            )
    except Exception as exc:  # noqa: BLE001
        runtime.safe_rmtree(run_dir)
        st.error(str(exc))
        st.stop()

    request_base = {
        "session_id": str(st.session_state.session_id),
        "zadanie_path": str(z_path),
        "zadanie_name": zadanie_file.name,
        "lpu_path": str(l_path) if l_path is not None else None,
        "lpu_name": lpu_file.name if lpu_file is not None else None,
        "contract_path": str(c_path) if c_path is not None else None,
        "contract_name": contract_file.name if contract_file is not None else None,
        "cleanup_dir": str(run_dir),
    }
    st.session_state.pending_request = {
        "base": request_base,
        "cleanup_dir": str(run_dir),
        "t0": time.time(),
    }
    try:
        _start_job(request_base, overrides=None)
    except Exception as exc:  # noqa: BLE001
        runtime.safe_rmtree(run_dir)
        st.session_state.pending_request = None
        st.error(f"Не удалось запустить сверку: {exc}")
        st.stop()

# --- подтверждение шапки/колонок ---
pending = st.session_state.pending
if pending is not None and st.session_state.job is None:
    confirmation = pending.get("confirmation") or {}
    if confirmation.get("lpu_label"):
        st.caption(f"Справочник ЛПУ: {confirmation['lpu_label']}.")
    overrides = _render_confirmation(confirmation)
    st.write("")
    col_ok, col_cancel = st.columns(2)
    confirm = col_ok.button(
        "Запустить сверку с выбранными колонками",
        type="primary",
        key="confirm_start",
    )
    cancel = col_cancel.button("Отмена", key="cancel_pending")
    if cancel:
        runtime.safe_rmtree(pending.get("cleanup_dir"))
        st.session_state.pending = None
        st.session_state.pending_request = None
        st.rerun()
    if not confirm:
        st.stop()
    base = pending.get("base") or {}
    st.session_state.pending = None
    try:
        _start_job(base, overrides=overrides)
    except Exception as exc:  # noqa: BLE001
        runtime.safe_rmtree(pending.get("cleanup_dir"))
        st.session_state.pending_request = None
        st.error(f"Не удалось запустить сверку: {exc}")
        st.stop()

# --- ожидание сверки ---
job = st.session_state.job
if job is not None:
    info = _watch_job()
    job_id = job["id"]
    manager = get_manager()
    if info is not None:
        manager.remove(job_id)
    st.session_state.job = None
    if info is None:
        st.session_state.pending_request = None
        st.session_state.run_notice = (
            "error",
            "Задача сверки не найдена (возможно, приложение перезапускалось).",
        )
        st.session_state.run_notice_detail = None
    else:
        status = info.get("status")
        if status == "needs_confirmation":
            req = st.session_state.pending_request or {}
            st.session_state.pending = {
                "base": req.get("base") or {},
                "cleanup_dir": req.get("cleanup_dir"),
                "confirmation": info.get("confirmation") or {"sheets": []},
                "t0": req.get("t0") or time.time(),
            }
            st.session_state.pending_request = None
        elif status == "done":
            meta = info.get("result_info") or {}
            st.session_state.result_token = info.get("result_token")
            st.session_state.result_meta = meta
            st.session_state.pending_request = None
            elapsed = _fmt_sec(float(info.get("elapsed") or 0.0))
            st.session_state.run_notice = ("success", f"Готово за {elapsed}.")
            st.session_state.run_notice_detail = None
            if info.get("result_token"):
                manager.protect_result(info.get("result_token"))
        elif status == "stopped":
            st.session_state.pending_request = None
            st.session_state.run_notice = (
                "warning",
                "Сверка остановлена пользователем.",
            )
            st.session_state.run_notice_detail = None
        else:
            st.session_state.pending_request = None
            err = str(info.get("error") or "неизвестная ошибка")
            err_type = info.get("error_type")
            if err_type == "DatabaseSourceError":
                st.session_state.run_notice = (
                    "error",
                    "Список ЛПУ недоступен: база данных не отвечает, справочника "
                    "на сервере нет. Загрузите файл со справочником ЛПУ.",
                )
                st.session_state.run_notice_detail = err
            elif err_type == "FileReadError":
                st.session_state.run_notice = ("error", err)
                st.session_state.run_notice_detail = None
            else:
                st.session_state.run_notice = (
                    "error",
                    f"Не удалось выполнить сверку: {err}",
                )
                st.session_state.run_notice_detail = None
    st.rerun()

notice = st.session_state.run_notice
if notice:
    kind, text = notice
    if kind == "warning":
        st.warning(text)
    elif kind == "error":
        st.error(text)
    else:
        st.success(text)
if st.session_state.run_notice_detail:
    st.caption(str(st.session_state.run_notice_detail))

# --- результаты ---
if st.session_state.result_meta:
    _render_result(
        st.session_state.result_meta,
        st.session_state.result_token,
    )
