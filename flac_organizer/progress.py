"""Per-step percentage progress reporter for interactive terminals and Docker/NAS logs."""

from __future__ import annotations

import logging
import sys
import time
from typing import TextIO


logger = logging.getLogger("flac_organizer.progress")


class ProgressReporter:
    """Renders per-step progress bars and percentages for TTY and non-TTY (Docker/log) output."""

    def __init__(
        self,
        stream: TextIO | None = None,
        enabled: bool = True,
        force_tty: bool | None = None,
        bar_width: int = 20,
    ) -> None:
        self.stream: TextIO = stream if stream is not None else sys.stderr
        self.enabled = enabled
        self.bar_width = bar_width
        self._is_tty = (
            force_tty
            if force_tty is not None
            else (hasattr(self.stream, "isatty") and bool(self.stream.isatty()))
        )

        self._step_index = 0
        self._total_steps = 0
        self._label = ""
        self._total = 0
        self._current = 0
        self._step_start_ts = 0.0
        self._last_emit_ts = 0.0
        self._last_emit_pct_bucket = -1
        self._last_line_len = 0

    def start_step(self, step_index: int, total_steps: int, label: str, total: int) -> None:
        """Begin a new numbered pipeline step."""
        self._step_index = step_index
        self._total_steps = total_steps
        self._label = label
        self._total = max(0, total)
        self._current = 0
        self._step_start_ts = time.monotonic()
        self._last_emit_ts = 0.0
        self._last_emit_pct_bucket = -1
        self._last_line_len = 0

        logger.info("[Step %d/%d] %s 시작 (대상: %d)", step_index, total_steps, label, self._total)
        if not self.enabled:
            return

        if self._total == 0:
            self._write_final(f"[Step {step_index}/{total_steps}] {label}: 100.0% (0/0 - 대상 없음)")
            return

        self._emit(0, detail="", force=True)

    def update(self, current: int, detail: str = "") -> None:
        """Update progress count within the active step."""
        self._current = max(0, min(current, self._total)) if self._total > 0 else current
        if not self.enabled or self._total == 0:
            return

        now = time.monotonic()
        pct = (self._current / self._total) * 100.0
        pct_bucket = int(pct // 10)

        if self._is_tty:
            # Update smoothly on TTY (every item if small, or at most every 0.05s)
            if self._current == self._total or (now - self._last_emit_ts) >= 0.05:
                self._emit(self._current, detail=detail, force=True)
        else:
            # Non-TTY (Docker logs / Synology scheduler): emit every item if <= 20 items,
            # or every 10% milestone, or at least every 2 seconds for slow network/ReplayGain steps.
            # Skip current == total here so finish_step() prints the single clean 100.0% line with elapsed time.
            if self._current == self._total:
                return
            should_emit = (
                self._total <= 20
                or pct_bucket > self._last_emit_pct_bucket
                or (now - self._last_emit_ts) >= 2.0
            )
            if should_emit:
                self._emit(self._current, detail=detail, force=True)

    def finish_step(self, detail: str = "") -> None:
        """Finalize the active step at 100% with elapsed duration."""
        elapsed = max(0.0, time.monotonic() - self._step_start_ts)
        logger.info(
            "[Step %d/%d] %s 완료 (100.0%%, %d/%d, %.1fs)%s",
            self._step_index,
            self._total_steps,
            self._label,
            self._total,
            self._total,
            elapsed,
            f" - {detail}" if detail else "",
        )
        if not self.enabled or self._total == 0:
            return

        suffix = f" - {detail}" if detail else ""
        bar = self._render_bar(100.0)
        line = (
            f"[Step {self._step_index}/{self._total_steps}] {self._label}: "
            f"{bar} 100.0% ({self._total}/{self._total}, {elapsed:.1f}s){suffix}"
        )
        self._write_final(line)

    def _render_bar(self, pct: float) -> str:
        filled = int(round((pct / 100.0) * self.bar_width))
        filled = max(0, min(self.bar_width, filled))
        return "[" + "#" * filled + "-" * (self.bar_width - filled) + "]"

    def _emit(self, current: int, detail: str, force: bool = False) -> None:
        if not force:
            return
        pct = (current / self._total) * 100.0 if self._total > 0 else 100.0
        self._last_emit_ts = time.monotonic()
        self._last_emit_pct_bucket = int(pct // 10)

        bar = self._render_bar(pct)
        short_detail = detail if len(detail) <= 44 else f"...{detail[-41:]}"
        suffix = f" - {short_detail}" if short_detail else ""
        line = (
            f"[Step {self._step_index}/{self._total_steps}] {self._label}: "
            f"{bar} {pct:5.1f}% ({current}/{self._total}){suffix}"
        )

        if self._is_tty:
            pad = max(0, self._last_line_len - len(line))
            self.stream.write(f"\r{line}{' ' * pad}")
            self.stream.flush()
            self._last_line_len = len(line)
        else:
            self.stream.write(f"{line}\n")
            self.stream.flush()

    def _write_final(self, line: str) -> None:
        if self._is_tty:
            pad = max(0, self._last_line_len - len(line))
            self.stream.write(f"\r{line}{' ' * pad}\n")
        else:
            self.stream.write(f"{line}\n")
        self.stream.flush()
        self._last_line_len = 0
