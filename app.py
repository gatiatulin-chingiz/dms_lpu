"""Streamlit-приложение сверки ЛПУ ЗАДАНИЕ ↔ СПИСОК ЛПУ."""

from __future__ import annotations

import logging
import sys
import tempfile
import time
from pathlib import Path

import streamlit as st

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.combined import split_combined_file
from src.contract_lpu import (
    ContractLpuFrame,
    combine_contract_frames,
    materialize_contract_sheet,
)
from src.db_source import DatabaseSourceError, load_lpu_from_database
from src.file_reader import FileReadError, read_tables
from src.lpu_cache import file_content_hash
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

# --- стили ---
st.markdown(
    """
<style>
  .block-container { padding-top: 1.2rem; max-width: 1200px; }
  .step-ok { color: #0a7a34; }
  .step-run { color: #1f4b99; font-weight: 600; }
  .step-wait { color: #888; }
  .step-fail { color: #b00020; }
  div[data-testid="stMetric"] {
    background: #f7f9fc;
    border: 1px solid #e6ebf2;
    border-radius: 10px;
    padding: 8px 10px;
  }
  /* скрыть сайдбар полностью */
  section[data-testid="stSidebar"] { display: none !important; }
  button[kind="header"] { display: none !important; }
  div[data-testid="collapsedControl"] { display: none !important; }
</style>
""",
    unsafe_allow_html=True,
)

PIPELINE_STEPS = [
    "Чтение исходных файлов",
    "Определение структуры таблиц",
    "Подготовка СПИСКА ЛПУ (кэш)",
    "Сверка строк ЗАДАНИЯ",
    "Обогащение и формирование Excel",
    "Готово",
]

MODE_TWO = "Два файла: ЗАДАНИЕ + СПИСОК ЛПУ"
MODE_ONE = "Один файл: ЗАДАНИЕ и СПИСОК вместе"
MODE_DB = "Только ЗАДАНИЕ + база ЛПУ"


def _save_upload(uploaded) -> tuple[Path, bytes]:
    data = uploaded.getvalue()
    suffix = Path(uploaded.name).suffix
    tmp = Path(tempfile.mkstemp(suffix=suffix)[1])
    tmp.write_bytes(data)
    return tmp, data


def _contract_frames(tables, hash_prefix: str) -> tuple[list[ContractLpuFrame], list[str]]:
    """Разбирает листы договора из загруженного файла (все листы — договор)."""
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


def _init_state() -> None:
    defaults = {
        "result_bytes": None,
        "result_preview": None,
        "stats": None,
        "addr_stats": None,
        "contract_stats": None,
        "contract_columns": None,
        "contract_note": None,
        "run_meta": None,
        "stop_flag": False,
        "running": False,
        "step_idx": -1,
        "step_status": {},  # idx -> ok|run|wait|fail
        "progress_frac": 0.0,
        "progress_text": "",
        "elapsed_text": "",
        "eta_text": "",
        "run_error": None,
    }
    for k, v in defaults.items():
        if k not in st.session_state:
            st.session_state[k] = v


def _render_steps(placeholder) -> None:
    """Рисует этапы в один placeholder (без дублей)."""
    cur = st.session_state.step_idx
    statuses = st.session_state.step_status or {}
    lines = ["#### Этапы"]
    for i, title in enumerate(PIPELINE_STEPS):
        stt = statuses.get(i)
        if stt == "ok":
            mark, css = "✅", "step-ok"
        elif stt == "run" or (i == cur and stt != "fail"):
            mark, css = "▶️", "step-run"
        elif stt == "fail":
            mark, css = "❌", "step-fail"
        else:
            mark, css = "⬜️", "step-wait"
        lines.append(
            f'<div class="{css}">{mark} {i + 1}/{len(PIPELINE_STEPS)}. {title}</div>'
        )
    placeholder.markdown("\n".join(lines), unsafe_allow_html=True)


def _set_step(idx: int, status: str = "run") -> None:
    st.session_state.step_idx = idx
    st.session_state.step_status[idx] = status
    # предыдущие — ok
    for j in range(idx):
        if st.session_state.step_status.get(j) != "fail":
            st.session_state.step_status[j] = "ok"


def _finish_step(idx: int, ok: bool = True) -> None:
    st.session_state.step_status[idx] = "ok" if ok else "fail"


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

# --- header ---
st.title("Сверка ЛПУ для ДМС")
st.caption(
    "Сопоставление ЛПУ из задания заказчика со справочником страховой компании."
)

mode = st.radio(
    "Как загружаем данные?",
    [MODE_TWO, MODE_ONE, MODE_DB],
    horizontal=False,
)

zadanie_file = None
lpu_file = None
combined_file = None
contract_file = None

if mode == MODE_TWO:
    c1, c2 = st.columns(2)
    with c1:
        zadanie_file = st.file_uploader(
            "Файл ЗАДАНИЕ",
            type=["xlsx", "xls", "csv", "pdf"],
            key="zadanie",
        )
    with c2:
        lpu_file = st.file_uploader(
            "Файл СПИСОК ЛПУ",
            type=["xlsx", "xls", "csv", "pdf"],
            key="lpu",
        )
elif mode == MODE_ONE:
    combined_file = st.file_uploader(
        "Общий Excel (листы ЗАДАНИЯ + лист СПИСКА ЛПУ)",
        type=["xlsx", "xls"],
        key="combined",
    )
else:
    zadanie_file = st.file_uploader(
        "Файл ЗАДАНИЕ",
        type=["xlsx", "xls", "csv", "pdf"],
        key="zadanie_db",
    )
    st.info("Источник СПИСКА ЛПУ — база данных (модуль-заглушка).")

if mode != MODE_ONE:
    contract_file = st.file_uploader(
        "Файл ЛПУ ИЗ ДОГОВОРА (необязательно)",
        type=["xlsx", "xls", "csv"],
        key="contract",
        help=(
            "Отдельный файл с листом «ЛПУ из договора» / «ЛПУ текущий договор». "
            "Если лист уже есть в файле ЗАДАНИЯ, загружать не нужно."
        ),
    )
st.caption(
    "🧾 Второй барьер: ЛПУ из задания сверяются со СПИСКОМ ЛПУ, а затем "
    "проверяются по «ЛПУ из договора» (лист в файле ЗАДАНИЯ или отдельный файл). "
    "Если источник договора не найден — в результате будет «Договор не подгружен»."
)

force_rebuild = st.checkbox(
    "Пересобрать кэш СПИСКА ЛПУ",
    value=False,
    help="Если включено — нормализация адресов СПИСКА выполнится заново.",
)

btn_col1, btn_col2, _ = st.columns([1, 1, 4])
with btn_col1:
    run = st.button("Выполнить сверку", type="primary", use_container_width=True)
with btn_col2:
    stop = st.button("Стоп", use_container_width=True)

if stop:
    st.session_state.stop_flag = True
    st.session_state.running = False
    st.warning("Запрошена остановка. Текущий прогон будет прерван при следующей проверке.")

# один placeholder для этапов — обновляем его, не дописываем новые блоки
steps_ph = st.empty()
_render_steps(steps_ph)

prog_box = st.container()
prog_bar = prog_box.progress(float(st.session_state.progress_frac or 0.0))
prog_caption = prog_box.empty()
time_caption = prog_box.empty()
if st.session_state.progress_text:
    prog_caption.caption(st.session_state.progress_text)
if st.session_state.elapsed_text or st.session_state.eta_text:
    time_caption.caption(
        f"⏱ Прошло: {st.session_state.elapsed_text or '—'} · "
        f"Осталось ≈ {st.session_state.eta_text or '—'}"
    )

if run:
    st.session_state.stop_flag = False
    st.session_state.running = True
    st.session_state.result_bytes = None
    st.session_state.result_preview = None
    st.session_state.stats = None
    st.session_state.addr_stats = None
    st.session_state.run_meta = None
    st.session_state.run_error = None
    st.session_state.step_status = {i: "wait" for i in range(len(PIPELINE_STEPS))}
    st.session_state.step_idx = 0
    st.session_state.progress_frac = 0.0

    # валидация входов
    if mode == MODE_TWO and (not zadanie_file or not lpu_file):
        st.error("Загрузите оба файла: ЗАДАНИЕ и СПИСОК ЛПУ.")
        st.session_state.running = False
        st.stop()
    if mode == MODE_ONE and not combined_file:
        st.error("Загрузите общий файл.")
        st.session_state.running = False
        st.stop()
    if mode == MODE_DB and not zadanie_file:
        st.error("Загрузите файл ЗАДАНИЕ.")
        st.session_state.running = False
        st.stop()

    t0 = time.time()

    def _update_times(frac: float, text: str, done: int = 0, total: int = 0) -> None:
        elapsed = time.time() - t0
        st.session_state.progress_frac = frac
        st.session_state.progress_text = text
        st.session_state.elapsed_text = _fmt_sec(elapsed)
        if done > 0 and total > 0 and elapsed > 0.5:
            rate = done / elapsed
            remain = (total - done) / rate if rate > 0 else 0
            st.session_state.eta_text = _fmt_sec(remain)
        elif frac > 0.05 and elapsed > 0.5:
            remain = elapsed * (1 - frac) / frac
            st.session_state.eta_text = _fmt_sec(remain)
        else:
            st.session_state.eta_text = "…"
        prog_bar.progress(min(1.0, max(0.0, frac)))
        prog_caption.caption(text)
        time_caption.caption(
            f"⏱ Прошло: {st.session_state.elapsed_text} · "
            f"Осталось ≈ {st.session_state.eta_text}"
        )

    def _stopped() -> bool:
        return bool(st.session_state.get("stop_flag"))

    try:
        # --- 1. чтение ---
        _set_step(0, "run")
        _render_steps(steps_ph)
        _update_times(0.05, "Читаю файлы…")

        z_bytes: bytes | None = None
        source_xlsx_name = ""
        contract_frames: list[ContractLpuFrame] = []
        contract_source_names: list[str] = []

        if mode == MODE_ONE:
            path, z_bytes = _save_upload(combined_file)
            source_xlsx_name = combined_file.name
            z_doc, l_doc = split_combined_file(path=path, filename=combined_file.name)
            l_hash = file_content_hash(data=z_bytes)
            lpu_df = materialize_lpu_list(l_doc)
        elif mode == MODE_DB:
            path, z_bytes = _save_upload(zadanie_file)
            source_xlsx_name = zadanie_file.name
            z_doc = load_zadanie(path=path, filename=zadanie_file.name)
            try:
                load_lpu_from_database()
            except DatabaseSourceError as exc:
                st.error(str(exc))
                _finish_step(0, False)
                st.session_state.running = False
                st.stop()
            lpu_df = None  # unreachable if stub raises
            l_hash = "db"
        else:
            z_path, z_bytes = _save_upload(zadanie_file)
            source_xlsx_name = zadanie_file.name
            z_doc = load_zadanie(path=z_path, filename=zadanie_file.name)
            l_path, l_bytes = _save_upload(lpu_file)
            l_hash = file_content_hash(data=l_bytes)
            l_doc = load_lpu_list(path=l_path, filename=lpu_file.name)
            lpu_df = materialize_lpu_list(l_doc)

        # --- источник «ЛПУ из договора»: лист в ЗАДАНИИ + отдельный файл ---
        for table in z_doc.contract_sheets or []:
            contract_frames.append(
                materialize_contract_sheet(table.raw, sheet_name=str(table.name))
            )
            contract_source_names.append(f"ЗАДАНИЕ: {table.name}")

        if contract_file is not None:
            c_path, _c_bytes = _save_upload(contract_file)
            c_tables = read_tables(path=c_path, filename=contract_file.name)
            c_frames, c_names = _contract_frames(c_tables, contract_file.name)
            if not c_frames:
                st.warning(
                    f"В файле «{contract_file.name}» не нашлось листа с данными — "
                    "проверьте файл договора."
                )
            contract_frames += c_frames
            contract_source_names += c_names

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
            st.caption(
                f"🧾 Договор: {', '.join(contract_source_names)} "
                f"({len(contract_df)} строк)"
            )
        else:
            st.warning(
                "ЛПУ из договора не подгружен: не найден лист «ЛПУ из договора» / "
                "«ЛПУ текущий договор» и не загружен отдельный файл. "
                "В результате будет статус «Договор не подгружен»."
            )

        # предупреждения формата (PDF и т.п.)
        for sh in z_doc.sheets:
            for w in getattr(sh, "warnings", []) or []:
                st.warning(w)
            if getattr(sh, "source_format", "") == "pdf":
                st.info(
                    f"Лист «{sh.name}» загружен из PDF — проверьте шапку и маппинг колонок."
                )

        if _stopped():
            raise InterruptedError("Остановлено пользователем")
        _finish_step(0, True)

        # --- 2. структура ---
        _set_step(1, "run")
        _render_steps(steps_ph)
        _update_times(0.12, "Определяю шапки и колонки…")

        overrides: dict = {}
        for sheet in z_doc.sheets:
            det = sheet.detection
            header_row = det.header_row
            if det.needs_confirmation:
                st.warning(f"Проверьте шапку листа «{sheet.name}»")
                cand_labels = [
                    f"строка {c.row_index + 1} (score={c.score:.1f}): {', '.join(c.cells[:6])}"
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

        if _stopped():
            raise InterruptedError("Остановлено пользователем")
        _finish_step(1, True)

        # --- 3–5. кэш + сверка + excel (через pipeline) ---
        _set_step(2, "run")
        _render_steps(steps_ph)
        _update_times(0.2, "Готовлю СПИСОК ЛПУ и сверку…")

        def _cb(done: int, total: int, sheet_name: str) -> None:
            frac = 0.25 + 0.65 * (done / max(total, 1))
            _update_times(
                frac,
                f"Сверка «{sheet_name}»: {done}/{total} строк",
                done=done,
                total=total,
            )

        pipe = run_matching(
            z_doc,
            lpu_df,
            lpu_hash=l_hash,
            force_rebuild=force_rebuild,
            overrides=overrides,
            progress_callback=_cb,
            should_stop=_stopped,
            source_xlsx_name=source_xlsx_name,
            source_bytes=z_bytes,
            contract_df=contract_df,
            contract_hash=contract_hash,
        )
        for w in pipe.stats.warnings:
            st.warning(w)
        st.caption(
            f"СПИСОК: {pipe.stats.lpu_rows_prepared} строк "
            f"({'кэш hit' if pipe.stats.lpu_from_cache else 'rebuild'}); "
            f"сырых {pipe.stats.lpu_rows_raw}. "
            f"Адреса ТЗ: {pipe.stats.address_norm.format_line()}"
        )
        st.caption(f"🧾 {pipe.stats.contract.summary_line()}")
        _finish_step(2, True)
        _set_step(3, "ok")
        _set_step(4, "run")
        _render_steps(steps_ph)
        _update_times(0.95, "Формирую Excel…")

        st.session_state.result_bytes = pipe.result_bytes
        st.session_state.stats = pipe.stats.match
        st.session_state.addr_stats = pipe.stats.address_norm.as_dict()
        st.session_state.contract_stats = pipe.stats.contract.as_dict()
        st.session_state.contract_columns = pipe.stats.contract_columns
        st.session_state.run_meta = pipe.stats.metadata_rows()
        st.session_state.result_preview = pipe.preview
        _finish_step(4, True)

        # --- 6. готово ---
        _set_step(5, "ok")
        st.session_state.step_status[5] = "ok"
        _render_steps(steps_ph)
        _update_times(1.0, "Готово")
        st.success(f"Сверка завершена за {_fmt_sec(time.time() - t0)}.")
        st.session_state.running = False

    except InterruptedError as exc:
        st.warning(str(exc))
        st.session_state.running = False
        cur = st.session_state.step_idx
        if cur >= 0:
            st.session_state.step_status[cur] = "fail"
    except FileReadError as exc:
        st.error(str(exc))
        logger.exception("Ошибка чтения")
        st.session_state.running = False
        cur = st.session_state.step_idx
        if cur >= 0:
            st.session_state.step_status[cur] = "fail"
    except Exception as exc:  # noqa: BLE001
        st.error(f"Ошибка обработки: {exc}")
        logger.exception("Ошибка сверки")
        st.session_state.running = False
        cur = st.session_state.step_idx
        if cur >= 0:
            st.session_state.step_status[cur] = "fail"

# --- results ---
if st.session_state.stats:
    s = st.session_state.stats
    st.markdown("### Результат")
    m1, m2, m3, m4, m5, m6 = st.columns(6)
    m1.metric("Строк", s["total"])
    m2.metric("Найдено", s["found"])
    m3.metric("Низкая уверенность", s["partial_or_review"])
    m4.metric("Много вариантов", s["multi"])
    m5.metric("Не найдено", s["not_found"])
    m6.metric("Нет данных", s["no_data"])

if st.session_state.addr_stats:
    a = st.session_state.addr_stats
    st.info(
        f"Нормализация адресов ТЗ: Ahunter {a.get('ahunter', 0)} / "
        f"Stub {a.get('stub', 0)} / Fallback {a.get('stub_fallback', 0)} "
        f"(из {a.get('total', 0)})"
    )

if st.session_state.contract_stats:
    c = st.session_state.contract_stats
    if c.get("source_found"):
        st.info(
            f"🧾 ЛПУ из договора («{c.get('sources') or '—'}», {c.get('rows', 0)} строк): "
            f"найдено {c.get('found', 0)}, нет в договоре {c.get('not_found', 0)}, "
            f"нет данных {c.get('no_data', 0)}"
        )
    else:
        st.warning(
            "🧾 ЛПУ из договора не подгружен — второй барьер не пройден. "
            "Загрузите файл договора или добавьте лист «ЛПУ из договора» / "
            "«ЛПУ текущий договор»."
        )
    if st.session_state.contract_columns:
        with st.expander("Колонки из договора в результате", expanded=False):
            for col in st.session_state.contract_columns:
                st.text(f"• {col}")

if st.session_state.run_meta:
    with st.expander("Метаданные прогона", expanded=False):
        for k, v in st.session_state.run_meta:
            st.text(f"{k}: {v}")

if st.session_state.result_preview is not None:
    with st.expander("Предпросмотр (до 100 строк)", expanded=True):
        st.dataframe(
            st.session_state.result_preview.head(100),
            use_container_width=True,
            height=360,
        )

if st.session_state.result_bytes:
    st.download_button(
        "⬇️ Скачать результат Excel",
        data=st.session_state.result_bytes,
        file_name="ЗАДАНИЕ_сверка.xlsx",
        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        type="primary",
    )
