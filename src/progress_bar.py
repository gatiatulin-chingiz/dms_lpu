"""Один прогрессбар: в TTY — \\r; в логе агента — редкие строки с \\n."""

from __future__ import annotations

import sys
import time
from typing import TextIO


def _fmt_sec(sec: float) -> str:
    sec = max(0, int(sec))
    m, s = divmod(sec, 60)
    h, m = divmod(m, 60)
    if h:
        return f"{h:d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def _bar(frac: float, width: int = 20) -> str:
    frac = min(1.0, max(0.0, frac))
    filled = int(round(width * frac))
    return "#" * filled + "-" * (width - filled)


def _ascii(text: str, max_len: int = 40) -> str:
    """Только ASCII — иначе Windows/Cursor рисует кракозябры."""
    cleaned = "".join(ch if 32 <= ord(ch) < 127 else " " for ch in (text or ""))
    cleaned = " ".join(cleaned.split())
    return cleaned[:max_len]


class ProgressBar:
    """
    TTY: одна строка через \\r.
    Non-TTY (Cursor log): отдельные строки \\n, редко (чтобы не было «лесенки»
    и не слипалось в одну длинную строку из-за игнора \\r).
    """

    def __init__(
        self,
        total: int = 0,
        *,
        desc: str = "Parity",
        min_interval: float | None = None,
        file: TextIO | None = None,
    ) -> None:
        self.total = max(0, int(total))
        self._fixed_total = self.total > 0
        self.n = 0
        self.desc = _ascii(desc, 16) or "Parity"
        self.status = ""
        self.ex_label = ""
        self.ex_n = 0
        self.ex_total = 0
        self.sheet_n = 0
        self.sheet_total = 0
        self.file = file or sys.stderr
        self.t0 = time.monotonic()
        self._last_draw = 0.0
        self._last_pct_emitted = -1
        self._closed = False
        self._tty = bool(getattr(self.file, "isatty", lambda: False)())
        if min_interval is not None:
            self.min_interval = float(min_interval)
        else:
            # non-TTY: редко; плюс ещё фильтр по % в _draw
            self.min_interval = 0.35 if self._tty else 8.0
        self._draw(force=True)

    def set_description(self, desc: str) -> None:
        self.desc = _ascii(desc, 16) or "Parity"
        self._draw()

    def set_status(self, status: str) -> None:
        """Текущий лист / короткая метка (без force — не спамим лог)."""
        self.status = _ascii(status, 36)
        self._draw()

    def set_example(self, label: str, *, done: int = 0, total: int = 0) -> None:
        """Сменить пример: сбросить счётчики примера."""
        self.ex_label = _ascii(label, 12)
        self.ex_n = max(0, int(done))
        self.ex_total = max(0, int(total))
        self.sheet_n = 0
        self.sheet_total = 0
        self.status = ""
        self._draw(force=True)

    def set_sheet(self, name: str, *, total: int = 0) -> None:
        """Новый лист внутри примера."""
        self.status = _ascii(name, 28)
        self.sheet_n = 0
        self.sheet_total = max(0, int(total))
        # force только в TTY; в логе дождёмся тика по интервалу/%
        self._draw(force=self._tty)

    def bump_total(self, n: int) -> None:
        """Новый лист: если total заранее известен — только sheet_total; иначе растим all."""
        add = max(0, int(n))
        self.sheet_total = add
        if self._fixed_total:
            return
        self.total += add
        self.ex_total += add

    def update(self, n: int = 1) -> None:
        if self._closed:
            return
        n = int(n)
        if self.total:
            self.n = min(self.total, self.n + n)
        else:
            self.n += n
        self.ex_n += n
        self.sheet_n += n
        self._draw()

    def close(self) -> None:
        if self._closed:
            return
        self._draw(force=True, final=True)
        self._closed = True

    def _line(self) -> str:
        elapsed = time.monotonic() - self.t0
        if self.total > 0:
            frac = self.n / self.total
            eta = (elapsed / frac - elapsed) if frac > 0.01 else 0.0
            rate = self.n / elapsed if elapsed > 0.2 else 0.0
            left_all = max(0, self.total - self.n)
            parts = [
                f"{self.desc} {_bar(frac)} {100 * frac:4.1f}%",
                f"all {self.n}/{self.total} left {left_all}",
                f"{_fmt_sec(elapsed)} ETA {_fmt_sec(eta)} {rate:4.1f}/s",
            ]
        else:
            rate = self.n / elapsed if elapsed > 0.2 else 0.0
            parts = [
                f"{self.desc} {self.n} rows",
                f"{_fmt_sec(elapsed)} {rate:4.1f}/s",
            ]

        if self.ex_label:
            if self.ex_total > 0:
                left_ex = max(0, self.ex_total - self.ex_n)
                parts.append(
                    f"{self.ex_label} {self.ex_n}/{self.ex_total} left {left_ex}"
                )
            else:
                parts.append(f"{self.ex_label} {self.ex_n}")

        if self.status:
            if self.sheet_total > 0:
                parts.append(f"{self.status} {self.sheet_n}/{self.sheet_total}")
            else:
                parts.append(self.status)

        return " | ".join(parts)[:140]

    def _draw(self, force: bool = False, final: bool = False) -> None:
        now = time.monotonic()
        pct = int(100 * self.n / self.total) if self.total > 0 else 0

        if not force and not final:
            if (now - self._last_draw) < self.min_interval:
                return
            # non-TTY: ещё реже — только при росте % (или раз в интервал если total=0)
            if not self._tty and self.total > 0 and pct <= self._last_pct_emitted:
                return

        self._last_draw = now
        if self.total > 0:
            self._last_pct_emitted = pct
        line = self._line()
        try:
            if self._tty:
                self.file.write("\r" + line.ljust(140))
                if final:
                    self.file.write("\n")
            else:
                # лог Cursor не понимает \\r — пишем нормальные строки
                self.file.write(line + "\n")
            self.file.flush()
        except Exception:  # noqa: BLE001
            pass
