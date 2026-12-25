"""Per-step percentage progress reporter with in-place single-line updates per step."""

from __future__ import annotations

import logging
import sys
import time
from typing import TextIO


logger = logging.getLogger("flac_organizer.progress")


class ProgressReporter:
    """Renders per-step progress bars: updates the same line within a step, newline between steps."""

    def __init__(
        self,
        stream: TextIO | None = None,
        enabled: bool = True,
        inline: bool = True,
        bar_width: int = 20,
    ) -> None:
        self.stream: TextIO = stream if stream is not None else sys.stderr
        self.enabled = enabled
        self.inline = inline
        self.bar_width = bar_width

        self._step_index = 0
        self._total_steps = 0
        self._label = ""
        self._total = 0
        self._current = 0
        self._step_start_ts = 0.0
        self._last_emit_ts = 0.0
        self._last_emit_pct_bucket = -1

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

        logger.info("[Step %d/%d] %s 시작 (대상: %d)", step_index, total_steps, label, self._total)
        if not self.enabled:
            return

        if self._total == 0:
            self._write_final(f"[Step {step_index}/{total_steps}] {label}: 100.0% (0/0 - 대상 없음)")
            return

        self._emit(0, detail="")

    def update(self, current: int, detail: str = "") -> None:
        """Update progress count within the active step (same line when inline=True)."""
        self._current = max(0, min(current, self._total)) if self._total > 0 else current
        if not self.enabled or self._total == 0:
            return

        now = time.monotonic()
        pct = (self._current / self._total) * 100.0
        pct_bucket = int(pct // 10)

        if self.inline:
            # Update the same line smoothly (every item if small, or throttled at ~20 fps for huge sets)
            if self._total <= 50 or self._current == self._total or (now - self._last_emit_ts) >= 0.05:
                self._emit(self._current, detail=detail)
        else:
            # Plain line-per-milestone mode for file redirection (--plain-progress)
            if self._current == self._total:
                return
            if (
                self._total <= 20
                or pct_bucket > self._last_emit_pct_bucket
                or (now - self._last_emit_ts) >= 2.0
            ):
                self._emit(self._current, detail=detail)

    def finish_step(self, detail: str = "") -> None:
        """Finalize the active step at 100% with elapsed time and move to a new line."""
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

    def _emit(self, current: int, detail: str) -> None:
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

        if self.inline:
            # \r returns to column 0, \x1b[2K clears the entire line cleanly (handles CJK wide chars)
            self.stream.write(f"\r\x1b[2K{line}")
            self.stream.flush()
        else:
            self.stream.write(f"{line}\n")
            self.stream.flush()

    def _write_final(self, line: str) -> None:
        if self.inline:
            self.stream.write(f"\r\x1b[2K{line}\n")
        else:
            self.stream.write(f"{line}\n")
        self.stream.flush()
