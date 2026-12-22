"""Streamlit-приложение сверки ЛПУ ЗАДАНИЕ ↔ СПИСОК ЛПУ."""

from __future__ import annotations

import logging
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, NamedTuple

import streamlit as st

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.combined import split_combined_file
from src.config_utils import CACHE_DIR
from src.contract_lpu import (
    ContractLpuFrame,
    combine_contract_frames,
    is_contract_lpu_sheet,
    materialize_contract_sheet,
)
from src.db_source import DatabaseSourceError
from src.file_reader import FileReadError, read_tables
from src.header_detect import detect_header_and_map
from src.lpu_cache import file_content_hash
from src.lpu_source import load_db_or_server
from src.mainslab_firewall import is_mainslab_result_sheet, is_service_result_sheet
from src.parse_lpu_list import load_lpu_list, materialize_lpu_list
from src.parse_zadanie import load_zadanie, materialize_sheet
from src.pipeline import run_matching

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
_UPLOAD_TTL_SEC = 3600


def _scratch_dir() -> Path:
    path = CACHE_DIR / "tmp"
    path.mkdir(parents=True, exist_ok=True)
    cutoff = time.time() - _UPLOAD_TTL_SEC
    for stale in path.iterdir():
        try:
            if stale.is_file() and stale.stat().st_mtime < cutoff:
                stale.unlink()
        except OSError:
            continue
    return path


def _save_upload(uploaded) -> tuple[Path, bytes]:
    data = uploaded.getvalue()
    suffix = Path(uploaded.name).suffix
    tmp = Path(tempfile.mkstemp(prefix="upload_", suffix=suffix, dir=_scratch_dir())[1])
    tmp.write_bytes(data)
    return tmp, data


def _contract_frames(tables, hash_prefix: str) -> tuple[list[ContractLpuFrame], list[str]]:
    frames: list[ContractLpuFrame] = []
    names: list[str] = []
    for table in tables or []:
        if getattr(table, "raw", None) is None or len(table.raw) < 2:
            continue
        frames.append(
            materialize_contract_sheet(table.raw, sheet_name=str(table.name))
        )
        names.append(f"{hash_prefix}: {table.name}")
    return frames, names


def _fmt_sec(sec: float) -> str:
    sec = max(0, int(sec))
    m, s = divmod(sec, 60)
    h, m = divmod(m, 60)
    if h:
        return f"{h:d}:{m:02d}:{s:02d}"
    return f"{m:d}:{s:02d}"


def _combined_file_has_lpu_list(path: Path, filename: str) -> bool:
    """В одном файле есть явный лист-справочник ЛПУ."""
    try:
        tables = read_tables(path=path, filename=filename)
    except Exception:  # noqa: BLE001 — сюда попадаем до основной обработки
        return False
    for table in tables:
        raw = getattr(table, "raw", None)
        if raw is None or len(raw) < 2:
            continue
        if is_mainslab_result_sheet(table.name) or is_service_result_sheet(table.name):
            continue
        if is_contract_lpu_sheet(table.name):
            continue
        name_l = (table.name or "").lower().replace("ё", "е")
        looks_named = (
            "список" in name_l
            or "справочник" in name_l
            or "реестр" in name_l
            or ("база" in name_l and "лпу" in name_l)
            or ("лпу" in name_l and "тз" not in name_l)
        )
        if not looks_named:
            continue
        det = detect_header_and_map(raw, section="lpu_list")
        mapping = det.mapping
        if (
            mapping.get("code")
            and (mapping.get("name_short") or mapping.get("name_full"))
            and mapping.get("address")
        ):
            return True
    return False


class _Sources(NamedTuple):
    """Итог чтения входа: задание + справочник ЛПУ с подписью его источника."""

    z_doc: Any
    lpu_df: Any
    lpu_hash: str
    lpu_label: str
    lpu_note: str | None
    z_bytes: bytes
    source_xlsx_name: str


def _read_sources(zadanie_file, lpu_file) -> _Sources:
    """Порядок справочника: файл из UI → лист в задании → БД → файл на сервере."""
    z_path, z_bytes = _save_upload(zadanie_file)
    source_xlsx_name = zadanie_file.name

    if lpu_file is not None:
        z_doc = load_zadanie(path=z_path, filename=zadanie_file.name)
        l_path, l_bytes = _save_upload(lpu_file)
        l_hash = file_content_hash(data=l_bytes)
        l_doc = load_lpu_list(path=l_path, filename=lpu_file.name)
        lpu_df = materialize_lpu_list(l_doc)
        if len(lpu_df) == 0:
            raise FileReadError(
                "Справочник ЛПУ пуст: не найдено строк с названием или кодом ЛПУ."
            )
        return _Sources(
            z_doc,
            lpu_df,
            l_hash,
            f"Загруженный файл «{lpu_file.name}»",
            None,
            z_bytes,
            source_xlsx_name,
        )

    if _combined_file_has_lpu_list(z_path, zadanie_file.name):
        z_doc, l_doc = split_combined_file(
            path=z_path, filename=zadanie_file.name
        )
        lpu_df = materialize_lpu_list(l_doc)
        if len(lpu_df) == 0:
            raise FileReadError(
                "В файле найден лист справочника, но в нём нет строк с ЛПУ."
            )
        return _Sources(
            z_doc,
            lpu_df,
            file_content_hash(data=z_bytes),
            f"Лист-справочник в файле «{zadanie_file.name}»",
            None,
            z_bytes,
            source_xlsx_name,
        )

    z_doc = load_zadanie(path=z_path, filename=zadanie_file.name)
    ref = load_db_or_server()
    return _Sources(
        z_doc,
        ref.df,
        ref.lpu_hash,
        ref.label,
        ref.note,
        z_bytes,
        source_xlsx_name,
    )


def _init_state() -> None:
    defaults = {
        "result_bytes": None,
        "stats": None,
        "addr_stats": None,
        "contract_stats": None,
        "contract_columns": None,
        "lpu_source": None,
        "lpu_note": None,
        "run_meta": None,
        "run_warnings": None,
        "run_notice": None,
        "job": None,
    }
    for key, value in defaults.items():
        if key not in st.session_state:
            st.session_state[key] = value


def _watch_job(job: dict[str, Any]) -> None:
    live = job["live"]
    progress = job.pop("progress", None)
    status = job.pop("status", None)
    if progress is None or status is None:
        progress = st.progress(0.0)
        status = st.empty()
    stop_slot = st.empty()
    stop_clicked = stop_slot.button(
        "Останавливаю…" if job["stopping"] else "Остановить сверку",
        key="stop_btn",
        disabled=bool(job["stopping"]),
    )
    if stop_clicked and not job["stopping"]:
        job["stopping"] = True
        job["stop"].set()
        live["text"] = "Останавливаю сверку…"
    while job["thread"].is_alive():
        progress.progress(min(1.0, max(0.0, float(live["frac"]))))
        status.caption(str(live["text"]))
        time.sleep(0.25)
    job["thread"].join()
    stop_slot.empty()
    progress.empty()
    status.empty()


def _mapping_editor(label: str, mapping: dict, options: list[str]) -> dict[str, str | None]:
    st.caption(label)
    new_map: dict[str, str | None] = {}
    cols = st.columns(3)
    keys = list(mapping.keys())
    for i, key in enumerate(keys):
        with cols[i % 3]:
            current = mapping.get(key)
            choices = ["— не выбрано —"] + options
            idx = choices.index(current) if current in choices else 0
            chosen = st.selectbox(
                key,
                choices,
                index=idx,
                key=f"map_{label}_{key}",
            )
            new_map[key] = None if chosen == "— не выбрано —" else chosen
    return new_map


_init_state()

st.title("Сверка ЛПУ")
st.caption("Загрузите задание — остальное система сделает сама.")
st.write("")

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
run = st.button(
    "Выполнить сверку",
    type="primary",
    disabled=zadanie_file is None or st.session_state.job is not None,
)

if run and st.session_state.job is None:
    st.session_state.result_bytes = None
    st.session_state.stats = None
    st.session_state.addr_stats = None
    st.session_state.contract_stats = None
    st.session_state.contract_columns = None
    st.session_state.lpu_source = None
    st.session_state.lpu_note = None
    st.session_state.run_meta = None
    st.session_state.run_warnings = None
    st.session_state.run_notice = None

    t0 = time.time()
    progress = st.progress(0.0)
    status = st.empty()

    def _update(frac: float, text: str) -> None:
        progress.progress(min(1.0, max(0.0, frac)))
        status.caption(text)

    _update(0.05, "Читаю файлы…")

    try:
        sources = _read_sources(zadanie_file, lpu_file)
    except DatabaseSourceError as exc:
        progress.empty()
        status.empty()
        st.error(
            "Список ЛПУ недоступен: база данных не отвечает, справочника "
            "на сервере нет. Загрузите файл со справочником ЛПУ."
        )
        st.caption(str(exc))
        st.stop()
    except FileReadError as exc:
        progress.empty()
        status.empty()
        st.error(str(exc))
        logger.exception("Ошибка чтения")
        st.stop()
    except Exception as exc:  # noqa: BLE001
        progress.empty()
        status.empty()
        st.error(f"Не удалось прочитать входные файлы: {exc}")
        logger.exception("Ошибка чтения входных файлов")
        st.stop()

    z_doc = sources.z_doc
    lpu_df = sources.lpu_df
    l_hash = sources.lpu_hash
    z_bytes = sources.z_bytes
    source_xlsx_name = sources.source_xlsx_name
    st.session_state.lpu_source = sources.lpu_label
    st.session_state.lpu_note = sources.lpu_note
    st.caption(f"Справочник ЛПУ: {sources.lpu_label}.")

    _update(0.15, "Определяю структуру таблиц…")

    contract_frames: list[ContractLpuFrame] = []
    contract_source_names: list[str] = []
    for table in z_doc.contract_sheets or []:
        contract_frames.append(
            materialize_contract_sheet(table.raw, sheet_name=str(table.name))
        )
        contract_source_names.append(f"ЗАДАНИЕ: {table.name}")

    if contract_file is not None:
        try:
            c_path, _c_bytes = _save_upload(contract_file)
            c_tables = read_tables(path=c_path, filename=contract_file.name)
            c_frames, c_names = _contract_frames(c_tables, contract_file.name)
            if c_frames:
                contract_frames += c_frames
                contract_source_names += c_names
        except Exception as exc:  # noqa: BLE001
            st.warning(f"Файл договора не прочитан: {exc}")
            logger.exception("Ошибка чтения договора")

    contract_doc = combine_contract_frames(contract_frames)
    contract_df = contract_doc.df if contract_doc is not None else None
    contract_hash = ""
    if contract_df is not None:
        payload = "|".join(
            [
                *contract_source_names,
                str(len(contract_df)),
                *contract_doc.carried_columns,
            ]
        )
        contract_hash = file_content_hash(data=payload.encode("utf-8"))

    for sheet in z_doc.sheets:
        for warning in getattr(sheet, "warnings", []) or []:
            st.warning(warning)
        if getattr(sheet, "source_format", "") == "pdf":
            st.info(
                f"Лист «{sheet.name}» загружен из PDF — проверьте шапку "
                "и колонки."
            )

    overrides: dict = {}
    for sheet in z_doc.sheets:
        det = sheet.detection
        header_row = det.header_row
        if det.needs_confirmation:
            st.warning(f"Проверьте шапку листа «{sheet.name}»")
            cand_labels = [
                f"строка {c.row_index + 1} (score={c.score:.1f}): "
                f"{', '.join(c.cells[:6])}"
                for c in det.candidates
            ] or [f"строка {header_row + 1}"]
            choice = st.selectbox(
                f"Шапка: {sheet.name}",
                options=list(range(len(cand_labels))),
                format_func=lambda i, labels=cand_labels: labels[i],
                key=f"hdr_{sheet.name}",
            )
            header_row = (
                det.candidates[choice].row_index if det.candidates else header_row
            )
            tmp_df = materialize_sheet(sheet, header_row=header_row)
            options = [c for c in tmp_df.columns if not str(c).startswith("_")]
            new_map = _mapping_editor(
                f"Колонки «{sheet.name}»", sheet.mapping, options
            )
            materialize_sheet(sheet, header_row=header_row, mapping=new_map)
        overrides[sheet.name] = {"header_row": header_row, "mapping": sheet.mapping}

    _update(0.3, "Сверяю ЛПУ…")

    live: dict[str, Any] = {"frac": 0.3, "text": "Сверяю ЛПУ…"}
    stop_event = threading.Event()

    def _cb(done: int, total: int, sheet_name: str) -> None:
        if done >= max(total, 1):
            live["frac"] = 0.95
            live["text"] = "Формирую Excel…"
        else:
            live["frac"] = 0.3 + 0.6 * (done / max(total, 1))
            live["text"] = f"Сверка «{sheet_name}»: {done}/{total} строк"

    job: dict[str, Any] = {
        "stop": stop_event,
        "live": live,
        "result": None,
        "error": None,
        "stopping": False,
        "t0": t0,
        "progress": progress,
        "status": status,
    }

    def _worker() -> None:
        try:
            job["result"] = run_matching(
                z_doc,
                lpu_df,
                lpu_hash=l_hash,
                overrides=overrides,
                progress_callback=_cb,
                should_stop=stop_event.is_set,
                source_xlsx_name=source_xlsx_name,
                source_bytes=z_bytes,
                contract_df=contract_df,
                contract_hash=contract_hash,
            )
        except BaseException as exc:  # noqa: BLE001
            job["error"] = exc

    job["thread"] = threading.Thread(target=_worker, daemon=True)
    job["thread"].start()
    st.session_state.job = job

# --- ожидание сверки с кнопкой «Остановить» ---
job = st.session_state.job
if job is not None:
    _watch_job(job)
    st.session_state.job = None
    err = job["error"]
    if isinstance(err, InterruptedError):
        st.session_state.run_notice = (
            "warning",
            "Сверка остановлена пользователем.",
        )
    elif err is not None:
        if isinstance(err, FileReadError):
            st.session_state.run_notice = ("error", str(err))
            logger.error("Ошибка чтения", exc_info=err)
        else:
            st.session_state.run_notice = (
                "error",
                f"Не удалось выполнить сверку: {err}",
            )
            logger.error("Ошибка сверки", exc_info=err)
    else:
        pipe = job["result"]
        st.session_state.result_bytes = pipe.result_bytes
        st.session_state.stats = pipe.stats.match
        st.session_state.addr_stats = pipe.stats.address_norm.as_dict()
        st.session_state.contract_stats = pipe.stats.contract.as_dict()
        st.session_state.contract_columns = pipe.stats.contract_columns
        st.session_state.run_meta = pipe.stats.metadata_rows()
        st.session_state.run_warnings = list(pipe.stats.warnings)
        st.session_state.run_notice = (
            "success",
            f"Готово за {_fmt_sec(time.time() - job['t0'])}.",
        )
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

# --- результаты ---
if st.session_state.stats:
    s = st.session_state.stats
    review_only = max(0, s["partial_or_review"] - s["multi"])

    st.markdown("### Результат")
    row1 = st.columns(3)
    row1[0].metric("Всего строк", s["total"])
    row1[1].metric("Найдено", s["found"])
    row1[2].metric("Низкая уверенность", review_only)

    row2 = st.columns(3)
    row2[0].metric("Много вариантов", s["multi"])
    row2[1].metric("Не найдено", s["not_found"])
    row2[2].metric("Нет данных", s["no_data"])

    if st.session_state.result_bytes:
        st.download_button(
            "Скачать Excel",
            data=st.session_state.result_bytes,
            file_name="ЗАДАНИЕ_сверка.xlsx",
            mime=(
                "application/vnd.openxmlformats-officedocument."
                "spreadsheetml.sheet"
            ),
            type="primary",
        )

    with st.expander("Технические детали"):
        if st.session_state.lpu_source:
            st.caption(f"Источник СПИСКА ЛПУ: {st.session_state.lpu_source}.")
        if st.session_state.lpu_note:
            st.caption(f"База данных не использована: {st.session_state.lpu_note}")
        if st.session_state.contract_stats:
            c = st.session_state.contract_stats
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
        if st.session_state.addr_stats:
            a = st.session_state.addr_stats
            st.caption(
                f"Нормализация адресов: Ahunter {a.get('ahunter', 0)}, "
                f"Stub {a.get('stub', 0)}, Fallback {a.get('stub_fallback', 0)} "
                f"из {a.get('total', 0)}."
            )
        if st.session_state.contract_columns:
            st.caption("Колонки договора: " + ", ".join(st.session_state.contract_columns))
        if st.session_state.run_warnings:
            for warning in st.session_state.run_warnings:
                st.caption(warning)
        if st.session_state.run_meta:
            for key, value in st.session_state.run_meta:
                st.text(f"{key}: {value}")
