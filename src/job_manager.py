"""Менеджер очереди сверок: подпроцесс на задачу, лимиты и очистка."""

from __future__ import annotations

import logging
import os
import secrets
import subprocess
import sys
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any

from src import runtime
from src.config_utils import ROOT

logger = logging.getLogger("job_manager")

_TERMINAL = {"done", "error", "stopped", "needs_confirmation"}
_ACTIVE_STATUSES = {"queued", "running", "stopping"}


def _snapshot(state: dict[str, Any], queue_pos: int | None = None) -> dict[str, Any]:
    now = time.time()
    started = state.get("started_at") or state.get("t0") or now
    finished = state.get("finished_at")
    return {
        "job_id": state["job_id"],
        "session_id": state.get("session_id"),
        "status": state.get("status"),
        "phase": state.get("phase"),
        "frac": float(state.get("frac") or 0.0),
        "text": state.get("text") or "",
        "stopping": bool(state.get("stopping")),
        "elapsed": max(0.0, (finished or now) - started),
        "queued_at": state.get("queued_at"),
        "started_at": state.get("started_at"),
        "finished_at": finished,
        "queue_pos": queue_pos,
        "pid": state.get("pid"),
        "peak_rss_mb": round(float(state.get("peak_rss_mb") or 0.0), 1),
        "error": state.get("error"),
        "error_type": state.get("error_type"),
        "result_token": state.get("result_token"),
        "result_info": state.get("result_info"),
        "confirmation": state.get("confirmation"),
    }


class JobManager:
    def __init__(self, *, auto_start: bool = True) -> None:
        self._lock = threading.RLock()
        self._jobs: dict[str, dict[str, Any]] = {}
        self._queue: deque[str] = deque()
        self._active: dict[str, subprocess.Popen[bytes]] = {}
        self._protected_results: dict[str, float] = {}
        self._last_cleanup = 0.0
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._settings = runtime.load_settings()
        if auto_start:
            self.start()

    # --- lifecycle ---

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._thread = threading.Thread(
                target=self._loop, name="dms-job-manager", daemon=True
            )
            self._thread.start()

    def shutdown(self) -> None:
        self._stop_event.set()
        with self._lock:
            procs = list(self._active.values())
        for proc in procs:
            try:
                if proc.poll() is None:
                    proc.kill()
            except Exception:  # noqa: BLE001
                pass
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=3.0)

    # --- public API ---

    def submit(self, request: dict[str, Any]) -> str:
        settings = self._settings
        free_mb = runtime.free_disk_mb()
        if free_mb is not None and free_mb < settings.min_free_disk_mb:
            raise RuntimeError(
                "Недостаточно свободного места на диске для сверки "
                f"(свободно {free_mb:.0f} МБ, нужно минимум "
                f"{settings.min_free_disk_mb} МБ). Попробуйте позже."
            )
        self._ensure_started()
        now = time.time()
        job_id = secrets.token_urlsafe(12)
        token = secrets.token_urlsafe(16)
        session_id = str(request.get("session_id") or "")
        with self._lock:
            if session_id:
                active = sum(
                    1
                    for st in self._jobs.values()
                    if st.get("session_id") == session_id
                    and st.get("status") in _ACTIVE_STATUSES
                )
                if active >= settings.max_active_jobs_per_session:
                    raise RuntimeError("У вас уже есть выполняющаяся сверка.")
            job_dir = runtime.jobs_dir() / job_id
            job_dir.mkdir(parents=True, exist_ok=True)
            payload = {
                **request,
                "job_id": job_id,
                "result_token": token,
                "submitted_at": now,
            }
            runtime.atomic_write_json(job_dir / "request.json", payload)
            state: dict[str, Any] = {
                "job_id": job_id,
                "session_id": session_id,
                "job_dir": str(job_dir),
                "request": payload,
                "cleanup_dir": request.get("cleanup_dir"),
                "status": "queued",
                "phase": "queued",
                "frac": 0.0,
                "text": "В очереди на сверку…",
                "t0": now,
                "queued_at": now,
                "started_at": None,
                "finished_at": None,
                "stopping": False,
                "stop_requested_at": None,
                "kill_reason": None,
                "terminated_at": None,
                "error": None,
                "error_type": None,
                "result_token": None,
                "result_info": None,
                "confirmation": None,
                "pid": None,
                "peak_rss_mb": 0.0,
            }
            self._jobs[job_id] = state
            self._queue.append(job_id)
            queue_len = len(self._queue)
            active_cnt = len(self._active)
        logger.info(
            "Задача %s поставлена в очередь (session=%s, queue=%s, active=%s, pid=%s)",
            job_id,
            session_id[:8],
            queue_len,
            active_cnt,
            os.getpid(),
        )
        return job_id

    def get(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            state = self._jobs.get(job_id)
            if state is None:
                return None
            queue_pos = None
            if state.get("status") == "queued":
                try:
                    queue_pos = list(self._queue).index(job_id) + 1
                except ValueError:
                    queue_pos = None
            return _snapshot(state, queue_pos)

    def cancel(self, job_id: str) -> bool:
        with self._lock:
            state = self._jobs.get(job_id)
            if state is None or state.get("status") in _TERMINAL:
                return False
            if state.get("status") == "queued":
                self._queue = deque(j for j in self._queue if j != job_id)
                state["status"] = "stopped"
                state["phase"] = "stopped"
                state["text"] = "Сверка отменена."
                state["stopping"] = True
                state["finished_at"] = time.time()
                self._cleanup_finished_files(state)
                logger.info("Задача %s отменена в очереди", job_id)
                return True
            if not state.get("stopping"):
                state["stopping"] = True
                state["stop_requested_at"] = time.time()
                state["status"] = "stopping"
                state["text"] = "Останавливаю сверку…"
                try:
                    (Path(state["job_dir"]) / "cancel").touch()
                except OSError:
                    pass
                logger.info("Запрошена остановка задачи %s", job_id)
            return True

    def remove(self, job_id: str) -> None:
        with self._lock:
            state = self._jobs.get(job_id)
            if state is None:
                return
            if job_id in self._active:
                return
            if state.get("status") in _TERMINAL or state.get("status") == "queued":
                self._jobs.pop(job_id, None)

    def protect_result(self, token: str | None, *, ttl_sec: int = 3600) -> None:
        if not runtime.valid_token(token):
            return
        with self._lock:
            self._protected_results[str(token)] = time.time() + ttl_sec

    def overview(self) -> dict[str, Any]:
        with self._lock:
            active_ids = list(self._active)
            active_states = [self._jobs[job_id] for job_id in active_ids if job_id in self._jobs]
            worker_rss_values: list[float] = []
            worker_peak = 0.0
            for state in active_states:
                pid = state.get("pid")
                if pid:
                    rss = runtime.rss_mb(pid)
                    if rss is not None:
                        worker_rss_values.append(rss)
                worker_peak = max(worker_peak, float(state.get("peak_rss_mb") or 0.0))
            return {
                "active": len(active_ids),
                "queued": len(self._queue),
                "job_memory_limit_mb": self._settings.job_memory_limit_mb,
                "max_concurrent_jobs": self._settings.max_concurrent_jobs,
                "worker_rss_mb": round(max(worker_rss_values), 1) if worker_rss_values else None,
                "worker_peak_mb": round(worker_peak, 1) if worker_peak > 0 else None,
            }

    # --- internals ---

    def _ensure_started(self) -> None:
        thread = self._thread
        if thread is None or not thread.is_alive():
            self.start()

    def _loop(self) -> None:
        logger.info(
            "Менеджер задач запущен: параллельно=%s, лимит памяти задачи=%s МБ, "
            "таймаут=%s с",
            self._settings.max_concurrent_jobs,
            self._settings.job_memory_limit_mb,
            self._settings.job_timeout_sec,
        )
        while not self._stop_event.is_set():
            try:
                self._tick()
            except Exception:  # noqa: BLE001
                logger.exception("Ошибка менеджера задач")
            self._stop_event.wait(0.12)

    def _tick(self) -> None:
        settings = self._settings
        now = time.time()

        if now - self._last_cleanup >= settings.collect_interval_sec:
            self._last_cleanup = now
            with self._lock:
                self._protected_results = {
                    t: until
                    for t, until in self._protected_results.items()
                    if until > now
                }
                protect = list(self._protected_results)
                active_ids = set(self._active) | {
                    j for j in self._queue if j in self._jobs
                }
                for state in self._jobs.values():
                    req = state.get("request") or {}
                    token = req.get("result_token")
                    if token:
                        protect.append(str(token))
            try:
                runtime.cleanup_results(
                    now=now, protect_tokens=protect, settings=settings
                )
                runtime.cleanup_stale_uploads(now=now, settings=settings)
                runtime.cleanup_stale_jobs(
                    active_job_ids=active_ids, now=now, settings=settings
                )
                runtime.cleanup_temp_results()
            except Exception:  # noqa: BLE001
                logger.exception("Ошибка очистки runtime-файлов")

        # 1) наблюдаем активные процессы
        with self._lock:
            active_items = list(self._active.items())
        for job_id, proc in active_items:
            with self._lock:
                state = self._jobs.get(job_id)
                if state is None:
                    continue
                # статус/прогресс из файла
                status_data = runtime.read_json(Path(state["job_dir"]) / "status.json")
                if isinstance(status_data, dict):
                    for key in ("phase", "frac", "text"):
                        if key in status_data:
                            state[key] = status_data[key]
                    if status_data.get("status") == "running":
                        if state.get("stopping"):
                            state["status"] = "stopping"
                        else:
                            state["status"] = "running"
                pid = proc.pid
                state["pid"] = pid
                rss = runtime.rss_mb(pid)
                if rss is not None:
                    state["peak_rss_mb"] = max(
                        float(state.get("peak_rss_mb") or 0.0), rss
                    )
                    if (
                        rss > settings.job_memory_limit_mb
                        and not state.get("kill_reason")
                    ):
                        state["kill_reason"] = "memory"
                        state["error_type"] = "MemoryLimit"
                        state["error"] = (
                            "Превышен лимит памяти задачи "
                            f"({settings.job_memory_limit_mb} МБ). "
                            "Файл слишком большой для обработки одним куском."
                        )
                        logger.error(
                            "Задача %s убита по памяти: RSS=%.0f МБ > %s МБ",
                            job_id,
                            rss,
                            settings.job_memory_limit_mb,
                        )
                elapsed = now - float(state.get("started_at") or now)
                if (
                    elapsed > settings.job_timeout_sec
                    and not state.get("kill_reason")
                ):
                    state["kill_reason"] = "timeout"
                    state["error_type"] = "Timeout"
                    state["error"] = (
                        "Превышено время выполнения сверки "
                        f"({settings.job_timeout_sec} с)."
                    )
                    logger.error(
                        "Задача %s убита по таймауту: %.0f с",
                        job_id,
                        elapsed,
                    )
                kill_reason = state.get("kill_reason")
                stopping = bool(state.get("stopping"))
                if kill_reason:
                    self._hard_kill(proc, state, job_id, kill_reason)
                    continue
                if stopping:
                    since = now - float(state.get("stop_requested_at") or now)
                    if since >= 2.0:
                        if state.get("terminated_at") is None:
                            state["terminated_at"] = now
                            try:
                                proc.terminate()
                            except Exception:  # noqa: BLE001
                                pass
                            logger.info(
                                "Задача %s: мягкая остановка не сработала за %.1f с, terminate",
                                job_id,
                                since,
                            )
                        elif now - float(state["terminated_at"]) >= 1.5:
                            self._hard_kill(proc, state, job_id, "cancel")
                            continue

            if proc.poll() is not None:
                self._finalize(job_id, proc)

        # 2) запускаем следующие из очереди
        while True:
            with self._lock:
                if len(self._active) >= settings.max_concurrent_jobs:
                    break
                next_id = None
                while self._queue:
                    candidate = self._queue.popleft()
                    st = self._jobs.get(candidate)
                    if st is not None and st.get("status") == "queued":
                        next_id = candidate
                        break
                if next_id is None:
                    break
            self._launch(next_id)

    def _hard_kill(
        self,
        proc: subprocess.Popen[bytes],
        state: dict[str, Any],
        job_id: str,
        reason: str,
    ) -> None:
        state["kill_reason"] = reason
        if reason == "cancel":
            state["stopping"] = True
        try:
            if proc.poll() is None:
                proc.kill()
                logger.info("Задача %s: kill (%s)", job_id, reason)
        except Exception:  # noqa: BLE001
            pass

    def _launch(self, job_id: str) -> None:
        with self._lock:
            state = self._jobs.get(job_id)
            if state is None or state.get("status") != "queued":
                return
            job_dir = Path(state["job_dir"])
            request_path = job_dir / "request.json"
            if not request_path.is_file():
                state["status"] = "error"
                state["phase"] = "error"
                state["text"] = "Не удалось выполнить сверку"
                state["error_type"] = "RuntimeError"
                state["error"] = "Файл запроса задачи не найден."
                state["finished_at"] = time.time()
                self._cleanup_finished_files(state)
                return
            env = os.environ.copy()
            env.setdefault("PYTHONUTF8", "1")
            env.setdefault("PYTHONUNBUFFERED", "1")
            env.setdefault("PYTHONIOENCODING", "utf-8")
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
            try:
                proc = subprocess.Popen(
                    [sys.executable, "-u", "-m", "src.job_worker", str(job_dir)],
                    cwd=str(ROOT),
                    env=env,
                    creationflags=creationflags,
                )
            except Exception as exc:  # noqa: BLE001
                logger.exception("Не удалось запустить worker для %s", job_id)
                state["status"] = "error"
                state["phase"] = "error"
                state["text"] = "Не удалось запустить сверку"
                state["error_type"] = type(exc).__name__
                state["error"] = str(exc)
                state["finished_at"] = time.time()
                self._cleanup_finished_files(state)
                return
            now = time.time()
            state["started_at"] = now
            state["pid"] = proc.pid
            state["status"] = "running"
            state["phase"] = "start"
            state["frac"] = 0.02
            state["text"] = "Запуск сверки…"
            self._active[job_id] = proc
            logger.info(
                "Задача %s запущена: pid=%s, в работе=%s/%s, в очереди=%s",
                job_id,
                proc.pid,
                len(self._active),
                self._settings.max_concurrent_jobs,
                len(self._queue),
            )

    def _drop_result(self, token: str | None) -> None:
        if not runtime.valid_token(token):
            return
        try:
            for path in (
                runtime.result_path(str(token)),
                runtime.result_meta_path(str(token)),
                runtime.results_dir() / f".{token}.xlsx.tmp",
            ):
                path.unlink(missing_ok=True)
        except Exception:  # noqa: BLE001
            logger.debug("Не удалось удалить файл результата %s", token, exc_info=True)

    def _cleanup_finished_files(self, state: dict[str, Any]) -> None:
        runtime.safe_rmtree(state.get("job_dir"))
        runtime.safe_rmtree(state.get("cleanup_dir"))

    def _finalize(self, job_id: str, proc: subprocess.Popen[bytes]) -> None:
        with self._lock:
            self._active.pop(job_id, None)
            state = self._jobs.get(job_id)
            if state is None:
                return
            job_dir = Path(state["job_dir"])
            status_data = runtime.read_json(job_dir / "status.json") or {}
            if not isinstance(status_data, dict):
                status_data = {}
            worker_status = str(status_data.get("status") or "")
            kill_reason = state.get("kill_reason")
            stopping = bool(state.get("stopping"))
            now = time.time()
            state["finished_at"] = now
            state["pid"] = None
            state["queue_pos"] = None
            if status_data.get("text"):
                state["text"] = status_data.get("text")

            if kill_reason == "memory":
                state["status"] = "error"
                state["phase"] = "error"
                state["error_type"] = "MemoryLimit"
                state["error"] = state.get("error") or "Превышен лимит памяти задачи."
            elif kill_reason == "timeout":
                state["status"] = "error"
                state["phase"] = "error"
                state["error_type"] = "Timeout"
                state["error"] = state.get("error") or "Превышено время выполнения."
            elif worker_status == "done":
                state["status"] = "done"
                state["phase"] = "done"
                state["frac"] = 1.0
                state["text"] = "Готово"
                result_info = runtime.read_json(job_dir / "result.json")
                if isinstance(result_info, dict):
                    state["result_info"] = result_info
                    token = result_info.get("result_token")
                    if token:
                        if runtime.result_path(str(token)).is_file() and runtime.result_meta_path(
                            str(token)
                        ).is_file():
                            state["result_token"] = str(token)
                            self._protected_results[str(token)] = now + 3600
                        else:
                            state["result_token"] = None
                            result_info["result_token"] = None
                self._cleanup_finished_files(state)
            elif worker_status == "needs_confirmation" and not stopping:
                confirmation = runtime.read_json(job_dir / "confirmation.json")
                state["confirmation"] = (
                    confirmation if isinstance(confirmation, dict) else {"sheets": []}
                )
                state["status"] = "needs_confirmation"
                state["phase"] = "confirmation"
                state["frac"] = 1.0
                state["text"] = "Нужно подтвердить шапку и колонки."
                # каталог загрузок сохраняем до подтверждения/отмены
                runtime.safe_rmtree(job_dir)
            elif worker_status == "stopped" or stopping or kill_reason == "cancel":
                state["status"] = "stopped"
                state["phase"] = "stopped"
                state["text"] = "Сверка остановлена пользователем."
                self._drop_result(state.get("request", {}).get("result_token"))
                self._cleanup_finished_files(state)
            else:
                err_type = status_data.get("error_type") or "RuntimeError"
                err_text = status_data.get("error") or status_data.get("text")
                if not err_text:
                    code = proc.returncode
                    err_text = f"Процесс сверки завершился неожиданно (код {code})."
                state["status"] = "error"
                state["phase"] = "error"
                state["error_type"] = err_type
                state["error"] = err_text
                state["text"] = str(status_data.get("text") or "Не удалось выполнить сверку")
                self._drop_result(state.get("request", {}).get("result_token"))
                self._cleanup_finished_files(state)

            logger.info(
                "Задача %s завершена: status=%s, длительность=%.1f с, пик RSS=%.0f МБ",
                job_id,
                state["status"],
                now - float(state.get("started_at") or state.get("queued_at") or now),
                float(state.get("peak_rss_mb") or 0.0),
            )


_MANAGER: JobManager | None = None
_MANAGER_LOCK = threading.Lock()


def get_manager() -> JobManager:
    global _MANAGER
    with _MANAGER_LOCK:
        if _MANAGER is None:
            _MANAGER = JobManager(auto_start=True)
        else:
            _MANAGER._ensure_started()
        return _MANAGER
