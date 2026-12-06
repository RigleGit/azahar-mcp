"""Incremental multi-stream log reader (emulator log + app logs on the virtual SD)."""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class LogStream:
    name: str
    path: Path
    offset: int = 0      # read cursor for read_new()
    start: int = 0       # offset at session start (for read_session())

    def size(self) -> int:
        try:
            return self.path.stat().st_size
        except OSError:
            return 0

    def _read(self, begin: int) -> tuple[str, int]:
        size = self.size()
        if size < begin:  # truncated/rotated
            begin = 0
        if size == begin:
            return "", begin
        with self.path.open("rb") as f:
            f.seek(begin)
            data = f.read(size - begin)
        # Only consume complete lines.
        cut = data.rfind(b"\n")
        if cut < 0:
            return "", begin
        return data[:cut + 1].decode("utf-8", "replace"), begin + cut + 1


@dataclass
class LogSet:
    streams: dict[str, LogStream] = field(default_factory=dict)

    def add(self, name: str, path: Path, from_end: bool = True) -> None:
        s = LogStream(name, Path(path))
        if from_end:
            s.offset = s.start = s.size()
        self.streams[name] = s

    def _select(self, names: list[str] | str | None) -> list[LogStream]:
        if names is None or names == "all":
            return list(self.streams.values())
        if isinstance(names, str):
            names = [names]
        missing = [n for n in names if n not in self.streams]
        if missing:
            raise KeyError(f"unknown log stream(s) {missing}; available: {list(self.streams)}")
        return [self.streams[n] for n in names]

    def read_new(self, names=None, pattern: str | None = None, max_lines: int = 200,
                 advance: bool = True) -> dict[str, list[str]]:
        rx = re.compile(pattern) if pattern else None
        out: dict[str, list[str]] = {}
        for s in self._select(names):
            text, end = s._read(s.offset)
            if advance:
                s.offset = end
            lines = [l for l in text.splitlines() if not rx or rx.search(l)]
            out[s.name] = lines[-max_lines:] if max_lines else lines
        return out

    def read_session(self, names=None, pattern: str | None = None,
                     max_lines: int = 200) -> dict[str, list[str]]:
        rx = re.compile(pattern) if pattern else None
        out: dict[str, list[str]] = {}
        for s in self._select(names):
            text, _ = s._read(s.start)
            lines = [l for l in text.splitlines() if not rx or rx.search(l)]
            out[s.name] = lines[-max_lines:] if max_lines else lines
        return out

    def tail(self, names=None, lines: int = 50, pattern: str | None = None) -> dict[str, list[str]]:
        rx = re.compile(pattern) if pattern else None
        out: dict[str, list[str]] = {}
        for s in self._select(names):
            size = s.size()
            begin = max(0, size - 256 * 1024)
            text, _ = s._read(begin)
            ls = [l for l in text.splitlines() if not rx or rx.search(l)]
            out[s.name] = ls[-lines:]
        return out

    def wait_for(self, pattern: str, names=None, timeout: float = 30.0, poll: float = 0.1,
                 alive=None) -> dict | None:
        """Block until a NEW line (after the read cursor) matches ``pattern``.

        Consumes lines up to and including the match. ``alive`` is an optional
        callable; waiting aborts early when it returns False (emulator exited).
        """
        rx = re.compile(pattern)
        deadline = time.time() + timeout
        while True:
            for s in self._select(names):
                text, end = s._read(s.offset)
                if not text:
                    continue
                consumed = s.offset
                for line in text.splitlines(keepends=True):
                    consumed += len(line.encode("utf-8", "replace"))
                    if rx.search(line):
                        s.offset = min(consumed, end)
                        return {"stream": s.name, "line": line.rstrip("\r\n")}
                s.offset = end
            if time.time() >= deadline or (alive is not None and not alive()):
                return None
            time.sleep(poll)
