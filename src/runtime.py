"""Общий runtime: лимиты из env, каталоги, атомарный JSON, очистка файлов."""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

from src import config_utils

logger = logging.getLogger(__name__)

_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{8,128}$")
_JOB_RE = re.compile(r"^[A-Za-z0-9_-]{8,128}$")


def _env_int(name: str, default: int, minimum: int = 1) -> int:
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        logger.warning("Переменная %s=%r не число — беру %s", name, raw, default)
        return default
    return max(minimum, value)


@dataclass(frozen=True)
class RuntimeSettings:
    max_concurrent_jobs: int = 1
    max_active_jobs_per_session: int = 1
    job_timeout_sec: int = 1800
    job_memory_limit_mb: int = 1400
    result_ttl_hours: int = 24
    results_max_mb: int = 500
    min_free_disk_mb: int = 200
    upload_ttl_hours: int = 12
    max_upload_mb: int = 50
    collect_interval_sec: int = 60


def load_settings() -> RuntimeSettings:
    return RuntimeSettings(
        max_concurrent_jobs=_env_int("MAX_CONCURRENT_JOBS", 1),
        max_active_jobs_per_session=_env_int("MAX_ACTIVE_JOBS_PER_SESSION", 1),
        job_timeout_sec=_env_int("JOB_TIMEOUT_SEC", 1800, minimum=30),
        job_memory_limit_mb=_env_int("JOB_MEMORY_LIMIT_MB", 1400),
        result_ttl_hours=_env_int("RESULT_TTL_HOURS", 24),
        results_max_mb=_env_int("RESULTS_MAX_MB", 500),
        min_free_disk_mb=_env_int("MIN_FREE_DISK_MB", 200),
        upload_ttl_hours=_env_int("UPLOAD_TTL_HOURS", 12),
        max_upload_mb=_env_int("MAX_UPLOAD_MB", 50),
        collect_interval_sec=_env_int("COLLECT_INTERVAL_SEC", 60, minimum=5),
    )


def cache_root() -> Path:
    raw = (os.getenv("DMS_CACHE_ROOT") or "").strip()
    if raw:
        return Path(raw)
    return Path(config_utils.CACHE_DIR).parent


def results_dir() -> Path:
    path = cache_root() / "results"
    path.mkdir(parents=True, exist_ok=True)
    return path


def jobs_dir() -> Path:
    path = cache_root() / "jobs"
    path.mkdir(parents=True, exist_ok=True)
    return path


def uploads_dir() -> Path:
    path = cache_root() / "uploads" / "sessions"
    path.mkdir(parents=True, exist_ok=True)
    return path


def result_path(token: str) -> Path:
    if not _TOKEN_RE.match(token or ""):
        raise ValueError("Некорректный токен результата")
    return results_dir() / f"{token}.xlsx"


def result_meta_path(token: str) -> Path:
    if not _TOKEN_RE.match(token or ""):
        raise ValueError("Некорректный токен результата")
    return results_dir() / f"{token}.json"


def valid_token(token: str | None) -> bool:
    return bool(token and _TOKEN_RE.match(token))


def valid_job_id(job_id: str | None) -> bool:
    return bool(job_id and _JOB_RE.match(job_id))


def atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{time.time_ns()}.tmp")
    text = json.dumps(data, ensure_ascii=False, default=str)
    try:
        tmp.write_text(text, encoding="utf-8")
        for attempt in range(8):
            try:
                os.replace(tmp, path)
                break
            except PermissionError:
                # Windows: читатель статуса может ещё держать файл открытым
                if attempt == 7:
                    raise
                time.sleep(0.01 * (attempt + 1))
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


def read_json(path: Path, *, retries: int = 2) -> Any:
    for attempt in range(retries + 1):
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except Exception:  # noqa: BLE001 — чтение может пересечься с заменой
            if attempt >= retries:
                return None
            time.sleep(0.03)
    return None


def _windows_rss_mb(pid: int) -> float | None:
    import ctypes
    from ctypes import wintypes

    class ProcessMemoryCounters(ctypes.Structure):
        _fields_ = [
            ("cb", ctypes.c_ulong),
            ("PageFaultCount", ctypes.c_ulong),
            ("PeakWorkingSetSize", ctypes.c_size_t),
            ("WorkingSetSize", ctypes.c_size_t),
            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
            ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
            ("PagefileUsage", ctypes.c_size_t),
            ("PeakPagefileUsage", ctypes.c_size_t),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    psapi = ctypes.WinDLL("psapi.dll", use_last_error=True)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    psapi.GetProcessMemoryInfo.restype = wintypes.BOOL

    process_query_limited = 0x1000
    process_query_information = 0x0400
    process_vm_read = 0x0010
    handle = kernel32.OpenProcess(process_query_limited, False, pid)
    if not handle:
        handle = kernel32.OpenProcess(
            process_query_information | process_vm_read, False, pid
        )
    if not handle:
        return None
    try:
        counters = ProcessMemoryCounters()
        counters.cb = ctypes.sizeof(ProcessMemoryCounters)
        if not psapi.GetProcessMemoryInfo(
            handle, ctypes.byref(counters), counters.cb
        ):
            return None
        return counters.WorkingSetSize / (1024 * 1024)
    finally:
        kernel32.CloseHandle(handle)


def rss_mb(pid: int | str | None = None) -> float | None:
    """RSS процесса: Linux — /proc, Windows — psapi; None, если недоступно."""
    if os.name == "nt":
        try:
            target = os.getpid() if pid in (None, "self") else int(pid)
        except (TypeError, ValueError):
            return None
        try:
            return _windows_rss_mb(target)
        except Exception:  # noqa: BLE001
            return None

    target = "self" if pid is None else str(pid)
    try:
        statm = Path(f"/proc/{target}/statm").read_text(encoding="ascii").split()
        pages = int(statm[1])
        page_size = os.sysconf("SC_PAGE_SIZE")
        return pages * page_size / (1024 * 1024)
    except Exception:  # noqa: BLE001
        return None


def free_disk_mb(path: Path | None = None) -> float | None:
    try:
        target = path or cache_root()
        target.mkdir(parents=True, exist_ok=True)
        usage = shutil.disk_usage(str(target))
        return usage.free / (1024 * 1024)
    except Exception:  # noqa: BLE001
        return None


def _read_text_file(path: Path) -> str | None:
    try:
        return path.read_text(encoding="ascii").strip()
    except OSError:
        return None


def _read_int_file(path: Path, *, reject_huge: bool = False) -> int | None:
    raw = _read_text_file(path)
    if not raw or raw == "max":
        return None
    try:
        value = int(raw.split()[0])
    except (ValueError, IndexError):
        return None
    if value < 0 or (reject_huge and value > 2**62):
        return None
    return value


def _first_int_file(paths: Iterable[Path], *, reject_huge: bool = False) -> int | None:
    for path in paths:
        value = _read_int_file(path, reject_huge=reject_huge)
        if value is not None:
            return value
    return None


def _bytes_to_mb(value: int | None) -> float | None:
    if value is None:
        return None
    return round(value / (1024 * 1024), 1)


def _parse_cpu_set(raw: str | None) -> int | None:
    if not raw or raw == "0":
        return 1 if raw == "0" else None
    count = 0
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            try:
                left, right = part.split("-", 1)
                count += max(0, int(right) - int(left) + 1)
            except ValueError:
                continue
        elif part.isdigit():
            count += 1
    return count or None


def container_memory_mb() -> tuple[float | None, float | None]:
    cgroup = Path("/sys/fs/cgroup")
    limit = _first_int_file(
        (cgroup / "memory.max", cgroup / "memory" / "memory.limit_in_bytes"),
        reject_huge=True,
    )
    used = _first_int_file(
        (cgroup / "memory.current", cgroup / "memory" / "memory.usage_in_bytes")
    )
    return _bytes_to_mb(limit), _bytes_to_mb(used)


def container_cpu_limit() -> float | None:
    cgroup = Path("/sys/fs/cgroup")
    raw = _read_text_file(cgroup / "cpu.max")
    if raw:
        parts = raw.split()
        if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
            quota = int(parts[0])
            period = int(parts[1])
            if period > 0:
                return round(quota / period, 2)
        if len(parts) == 1 and parts[0].isdigit():
            return round(int(parts[0]) / 100_000, 2)

    quota = _read_int_file(cgroup / "cpu" / "cpu.cfs_quota_us")
    period = _read_int_file(cgroup / "cpu" / "cpu.cfs_period_us")
    if quota is not None and period:
        return round(quota / period, 2)

    cpus = _parse_cpu_set(_read_text_file(cgroup / "cpuset.cpus.effective"))
    if cpus is None:
        cpus = _parse_cpu_set(_read_text_file(cgroup / "cpuset" / "cpuset.cpus"))
    if cpus is not None:
        return float(cpus)
    return None


def container_cpu_usage_usec() -> int | None:
    cgroup = Path("/sys/fs/cgroup")
    raw = _read_text_file(cgroup / "cpu.stat")
    if raw:
        for line in raw.splitlines():
            parts = line.split()
            if len(parts) == 2 and parts[0] == "usage_usec":
                try:
                    return int(parts[1])
                except ValueError:
                    break

    raw = _read_text_file(cgroup / "cpuacct" / "cpuacct.usage")
    if raw:
        try:
            return max(0, int(raw) // 1000)
        except ValueError:
            return None
    return None


def resource_usage() -> dict[str, Any]:
    settings = load_settings()
    mem_limit_mb, mem_used_mb = container_memory_mb()
    cpu_limit = container_cpu_limit()
    cpu_usage_source = "cgroup"
    cpu_used_usec = container_cpu_usage_usec()
    if cpu_used_usec is None:
        cpu_used_usec = max(0, int(time.process_time() * 1_000_000))
        cpu_usage_source = "process"

    parent_rss = rss_mb()
    free_disk = free_disk_mb()

    return {
        "memory_limit_mb": mem_limit_mb,
        "memory_used_mb": mem_used_mb,
        "cpu_limit": cpu_limit,
        "cpu_used_usec": cpu_used_usec,
        "cpu_usage_source": cpu_usage_source,
        "parent_rss_mb": round(parent_rss, 1) if parent_rss is not None else None,
        "free_disk_mb": round(free_disk, 1) if free_disk is not None else None,
        "job_memory_limit_mb": settings.job_memory_limit_mb,
        "max_concurrent_jobs": settings.max_concurrent_jobs,
        "upload_limit_mb": settings.max_upload_mb,
    }


def safe_rmtree(path: Path | str | None) -> None:
    if not path:
        return
    target = Path(path)
    try:
        resolved = target.resolve()
        root = cache_root().resolve()
        if resolved == root or root not in resolved.parents:
            logger.warning("Отказ удалять путь вне кэша: %s", target)
            return
        if resolved.is_dir():
            shutil.rmtree(resolved, ignore_errors=True)
        elif resolved.is_file():
            resolved.unlink(missing_ok=True)
    except OSError:
        logger.debug("Не удалось удалить %s", path, exc_info=True)


def cleanup_results(
    *,
    now: float | None = None,
    protect_tokens: Iterable[str] = (),
    settings: RuntimeSettings | None = None,
) -> dict[str, int]:
    settings = settings or load_settings()
    folder = results_dir()
    now = time.time() if now is None else now
    protected = {t for t in protect_tokens if t}
    ttl_sec = settings.result_ttl_hours * 3600
    removed = 0
    freed = 0

    entries: list[tuple[float, str, Path, int]] = []
    for meta_file in list(folder.glob("*.json")):
        token = meta_file.stem
        if not valid_token(token):
            continue
        meta = read_json(meta_file) or {}
        data_file = folder / f"{token}.xlsx"
        created = meta.get("created_at")
        if created is None:
            try:
                created = data_file.stat().st_mtime if data_file.exists() else meta_file.stat().st_mtime
            except OSError:
                created = now
        created = float(created)
        expires = float(meta.get("expires_at") or (created + ttl_sec))
        if expires <= now:
            if token not in protected:
                for p in (data_file, meta_file):
                    if p.exists():
                        try:
                            freed += p.stat().st_size
                            p.unlink()
                        except OSError:
                            pass
                removed += 1
            continue
        if data_file.exists():
            size = data_file.stat().st_size
            entries.append((created, token, data_file, size))
        else:
            # метаданные без файла — мусор
            if token not in protected:
                meta_file.unlink(missing_ok=True)

    # осиротевшие xlsx без meta — чистим по mtime
    for data_file in list(folder.glob("*.xlsx")):
        token = data_file.stem
        if valid_token(token) and not (folder / f"{token}.json").exists():
            if token not in protected and data_file.stat().st_mtime + ttl_sec <= now:
                try:
                    freed += data_file.stat().st_size
                    data_file.unlink()
                    removed += 1
                except OSError:
                    pass

    limit_bytes = settings.results_max_mb * 1024 * 1024
    total = sum(size for _, _, _, size in entries)
    if total > limit_bytes:
        for created, token, data_file, size in sorted(entries, key=lambda x: x[0]):
            if total <= limit_bytes:
                break
            if token in protected:
                continue
            for p in (data_file, folder / f"{token}.json"):
                if p.exists():
                    try:
                        freed += p.stat().st_size
                        p.unlink()
                        removed += 1
                    except OSError:
                        pass
            total -= size
    if removed:
        logger.info(
            "Очистка результатов: удалено %s файлов, освобождено %.1f МБ, осталось %.1f МБ",
            removed,
            freed / (1024 * 1024),
            total / (1024 * 1024),
        )
    return {"removed": removed, "freed_bytes": freed, "remaining_bytes": total}


def cleanup_stale_uploads(
    *,
    now: float | None = None,
    settings: RuntimeSettings | None = None,
) -> int:
    settings = settings or load_settings()
    root = uploads_dir()
    now = time.time() if now is None else now
    ttl_sec = settings.upload_ttl_hours * 3600
    removed = 0
    for session_dir in list(root.iterdir()):
        if not session_dir.is_dir():
            continue
        newest = 0.0
        for path in session_dir.rglob("*"):
            try:
                newest = max(newest, path.stat().st_mtime)
            except OSError:
                continue
        if newest and newest + ttl_sec <= now:
            # возраст сессии = самый свежий файл; если старых файлов нет — папка пустая
            safe_rmtree(session_dir)
            removed += 1
            continue
        # внутри живой сессии убираем давно неиспользуемые прогоны
        for run_dir in list(session_dir.iterdir()):
            if not run_dir.is_dir():
                continue
            run_newest = 0.0
            for path in run_dir.rglob("*"):
                try:
                    run_newest = max(run_newest, path.stat().st_mtime)
                except OSError:
                    continue
            if run_newest and run_newest + ttl_sec <= now:
                safe_rmtree(run_dir)
                removed += 1
        try:
            if not any(session_dir.iterdir()):
                session_dir.rmdir()
        except OSError:
            pass
    if removed:
        logger.info("Очистка загрузок: удалено %s каталогов", removed)
    return removed


def cleanup_stale_jobs(
    *,
    active_job_ids: Iterable[str] = (),
    now: float | None = None,
    settings: RuntimeSettings | None = None,
) -> int:
    settings = settings or load_settings()
    root = jobs_dir()
    now = time.time() if now is None else now
    active = set(active_job_ids)
    ttl_sec = max(settings.upload_ttl_hours * 3600, 2 * 3600)
    removed = 0
    for job_dir in list(root.iterdir()):
        if not job_dir.is_dir() or job_dir.name in active:
            continue
        try:
            mtime = job_dir.stat().st_mtime
        except OSError:
            continue
        if mtime + ttl_sec <= now:
            safe_rmtree(job_dir)
            removed += 1
    return removed


def cleanup_temp_results() -> int:
    folder = results_dir()
    removed = 0
    for path in folder.glob(".*.tmp"):
        try:
            path.unlink()
            removed += 1
        except OSError:
            pass
    return removed
