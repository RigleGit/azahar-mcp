"""Azahar/Citra TAS movie (.ctm) reader/writer and step compiler.

Binary layout (core/movie.cpp, packed, little endian):

    CTMHeader (256 bytes)
        u8[4]   filetype      "CTM\\x1B"
        u64     program_id    title id (0 for .3dsx homebrew)
        u8[20]  revision      emulator git revision (mismatch only warns)
        u64     clock_init_time
        u64     id            movie id
        char[32] author
        u32     rerecord_count
        u64     input_count
        u8[164] reserved

    ControllerState (7 bytes each): u8 type + 6-byte union
        0 PadAndCircle: u16 buttons, s16 circle_x, s16 circle_y
        1 Touch:        u16 x, u16 y, u8 valid, u8 pad
        2 Accelerometer / 3 Gyroscope: s16 x, y, z
        4 IrRst:        s16 x, s16 y, u8 zl, u8 zr
        5 ExtraHidResponse (Circle Pad Pro)

Azahar consumes one PadAndCircle + one Touch record per HID pad update
(every ~4.27 ms, 234 Hz); accelerometer/gyro/IR records only appear when
the application enables those services, so the compiler accepts a
``TimingModel`` calibrated from a real recording of the target app
(:func:`calibrate`).
"""

from __future__ import annotations

import struct
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

from .buttons import MOVIE_BUTTON_MASK, MOVIE_BUTTONS, movie_mask
from .buttons import mask_to_buttons as _mask_to_buttons
from .scenario import CIRCLE_MAX as CIRCLE_MAX  # the one Circle Pad limit, re-exported
from .scenario import TOUCH_SIZE, check_step, step_option, validate_scenario

MAGIC = b"CTM\x1b"
HEADER_SIZE = 256
STATE_SIZE = 7
HEADER_FMT = "<4sQ20sQQ32sIQ164s"
assert struct.calcsize(HEADER_FMT) == HEADER_SIZE

T_PAD, T_TOUCH, T_ACCEL, T_GYRO, T_IRRST, T_EXTRA = range(6)
TYPE_NAMES = {T_PAD: "pad", T_TOUCH: "touch", T_ACCEL: "accel", T_GYRO: "gyro",
              T_IRRST: "irrst", T_EXTRA: "extra_hid"}
NAME_TYPES = {v: k for k, v in TYPE_NAMES.items()}

HID_RATE_HZ = 234.0

# Idle input appended to movies that runners play back. When a movie ends,
# Azahar pauses the game and opens a modal "Playback Completed" dialog that
# blocks a graceful close (it ends in a forced kill), so runners stop Azahar
# while this padding is still playing.
HOLD_OPEN_MS = 60_000.0


def button_mask(buttons: Iterable[str] | str) -> int:
    """PadAndCircle bits for ``buttons`` (shared table in :mod:`.buttons`)."""
    return movie_mask(buttons)


def mask_to_buttons(mask: int) -> list[str]:
    """Canonical names (``RIGHT`` etc.) of the PadAndCircle bits in ``mask``."""
    return _mask_to_buttons(mask, MOVIE_BUTTONS)


@dataclass
class Header:
    program_id: int = 0
    revision: bytes = b"\0" * 20
    clock_init_time: int = 0
    movie_id: int = 0
    author: str = "azahar-mcp"
    rerecord_count: int = 0
    input_count: int = 0

    def pack(self) -> bytes:
        return struct.pack(HEADER_FMT, MAGIC, self.program_id, self.revision[:20].ljust(20, b"\0"),
                           self.clock_init_time, self.movie_id,
                           self.author.encode()[:32].ljust(32, b"\0"), self.rerecord_count,
                           self.input_count, b"\0" * 164)

    @classmethod
    def unpack(cls, data: bytes) -> "Header":
        magic, pid, rev, clk, mid, author, rr, cnt, _ = struct.unpack(HEADER_FMT, data[:HEADER_SIZE])
        if magic != MAGIC:
            raise ValueError("not a CTM file (bad magic)")
        return cls(pid, rev, clk, mid, author.rstrip(b"\0").decode("utf-8", "replace"), rr, cnt)


@dataclass
class State:
    type: int
    payload: bytes  # 6 bytes

    @staticmethod
    def pad(buttons: int = 0, cx: int = 0, cy: int = 0) -> "State":
        return State(T_PAD, struct.pack("<Hhh", buttons & 0xFFFF, cx, cy))

    @staticmethod
    def touch(x: int = 0, y: int = 0, valid: bool = False) -> "State":
        return State(T_TOUCH, struct.pack("<HHBx", x, y, 1 if valid else 0))

    @staticmethod
    def neutral(t: int) -> "State":
        if t == T_PAD:
            return State.pad()
        if t == T_TOUCH:
            return State.touch()
        return State(t, b"\0" * 6)

    def pack(self) -> bytes:
        return bytes([self.type]) + self.payload


@dataclass
class Movie:
    header: Header = field(default_factory=Header)
    states: list[State] = field(default_factory=list)

    def to_bytes(self) -> bytes:
        # Azahar stores the number of PadAndCircle records (one per HID tick).
        self.header.input_count = sum(1 for s in self.states if s.type == T_PAD)
        return self.header.pack() + b"".join(s.pack() for s in self.states)

    def save(self, path: str | Path) -> None:
        Path(path).write_bytes(self.to_bytes())

    @classmethod
    def from_bytes(cls, data: bytes) -> "Movie":
        hdr = Header.unpack(data)
        body = data[HEADER_SIZE:]
        states = [State(body[i], body[i + 1:i + STATE_SIZE])
                  for i in range(0, len(body) - STATE_SIZE + 1, STATE_SIZE)]
        return cls(hdr, states)

    @classmethod
    def load(cls, path: str | Path) -> "Movie":
        return cls.from_bytes(Path(path).read_bytes())

    def ticks(self) -> list[list[State]]:
        """Group records into HID ticks (each tick starts at a PadAndCircle record)."""
        out: list[list[State]] = []
        for s in self.states:
            if s.type == T_PAD or not out:
                out.append([])
            out[-1].append(s)
        return out


# ---------------------------------------------------------------------------
# Timing model
# ---------------------------------------------------------------------------

BASE_CLOCK_RATE_ARM11 = 268111856
PAD_PERIOD = BASE_CLOCK_RATE_ARM11 // 234


def ms_to_cycles(ms: int) -> int:
    return BASE_CLOCK_RATE_ARM11 * ms // 1000


def _candidate_periods() -> list[int]:
    cands = {ms_to_cycles(m) for m in range(1, 101)}
    cands |= {BASE_CLOCK_RATE_ARM11 // n for n in range(10, 1001)}
    return sorted(cands)


@dataclass
class Stream:
    type: int
    period: int  # ARM11 cycles
    phase: int   # first event time, relative to the first pad (cycles)


@dataclass
class TimingModel:
    """Exact record interleaving of a movie for a given app + console model.

    Azahar schedules HID pad updates and each optional sensor service
    (IR:RST on New 3DS, accelerometer, gyroscope) as independent periodic
    core-timing events, so the type sequence is fully determined by the
    periods and the phase of each stream relative to the first pad update.
    """

    pad_types: list[int] = field(default_factory=lambda: [T_PAD, T_TOUCH])
    streams: list[Stream] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {"pad_types": [TYPE_NAMES[t] for t in self.pad_types],
                "streams": [{"type": TYPE_NAMES[s.type], "period": s.period, "phase": s.phase}
                            for s in self.streams]}

    @classmethod
    def from_dict(cls, d: dict) -> "TimingModel":
        return cls([NAME_TYPES[t] for t in d.get("pad_types", ["pad", "touch"])],
                   [Stream(NAME_TYPES[s["type"]], int(s["period"]), int(s["phase"]))
                    for s in d.get("streams", [])])

    def sequence(self, n_pads: int) -> list[list[int]]:
        """Per pad tick, the record types emitted (pad group + trailing stream events)."""
        out: list[list[int]] = [list(self.pad_types) for _ in range(n_pads)]
        for s in self.streams:
            j = 0
            while True:
                t = s.phase + j * s.period
                k = t // PAD_PERIOD
                if k >= n_pads:
                    break
                if k >= 0:
                    out[k].append(s.type)
                j += 1
        # Several streams in the same tick: order by event time.
        if len(self.streams) > 1:
            for k, tick in enumerate(out):
                extra = tick[len(self.pad_types):]
                if len(extra) > 1:
                    times = []
                    for s in self.streams:
                        j0 = max(0, -(-(k * PAD_PERIOD - s.phase) // s.period))
                        t = s.phase + j0 * s.period
                        while t < (k + 1) * PAD_PERIOD:
                            times.append((t, s.type))
                            t += s.period
                    out[k] = list(self.pad_types) + [ty for _, ty in sorted(times)]
        return out

    @classmethod
    def fit(cls, movie: "Movie") -> "TimingModel":
        types = [s.type for s in movie.states]
        if not types:
            return cls()
        # Pad group = pad + records that always follow it immediately (touch).
        pad_types = [T_PAD]
        if all(types[i + 1] == T_TOUCH for i, t in enumerate(types[:-1]) if t == T_PAD):
            pad_types.append(T_TOUCH)
        # Index of the pad tick each stream record belongs to.
        events: dict[int, list[int]] = {}
        k = -1
        i = 0
        while i < len(types):
            if types[i] == T_PAD:
                k += 1
                i += len(pad_types)
                continue
            events.setdefault(types[i], []).append(k)
            i += 1
        n_pads = k + 1
        streams: list[Stream] = []
        for typ, ks in events.items():
            approx = (ks[-1] - ks[0] + 1) * PAD_PERIOD / max(1, len(ks) - 1) if len(ks) > 1 else 0
            best = None
            for period in sorted(_candidate_periods(), key=lambda p: abs(p - approx)):
                if approx and abs(period - approx) > 0.05 * approx:
                    break
                lo, hi = -(1 << 62), 1 << 62
                for j, kk in enumerate(ks):
                    lo = max(lo, kk * PAD_PERIOD - j * period)
                    hi = min(hi, (kk + 1) * PAD_PERIOD - j * period - 1)
                    if lo > hi:
                        break
                if lo <= hi:
                    best = Stream(typ, period, (lo + hi) // 2)
                    break
            if best is None:
                raise ValueError(f"could not fit a periodic model for {TYPE_NAMES.get(typ, typ)} "
                                 f"records ({len(ks)} events over {n_pads} pads)")
            streams.append(best)
        return cls(pad_types, streams)

    def verify(self, movie: "Movie") -> bool:
        """True if the model reproduces the movie's record types.

        The final tick may be truncated (recording stopped mid-tick)."""
        types = [s.type for s in movie.states]
        n = sum(1 for t in types if t == T_PAD)
        seq = self.sequence(n)
        gen = [t for tick in seq for t in tick]
        if gen[:len(types)] != types:
            return False
        return len(gen) - len(types) <= (len(seq[-1]) - len(self.pad_types) if seq else 0)


def calibrate(movie: Movie) -> TimingModel:
    """Fit a :class:`TimingModel` to a recorded movie and check it reproduces it.

    Raises ValueError when the movie has no pad records or the fitted model
    does not regenerate the movie's exact record sequence.
    """
    if not any(s.type == T_PAD for s in movie.states):
        raise ValueError("movie has no PadAndCircle records to calibrate from")
    model = TimingModel.fit(movie)
    if not model.verify(movie):
        raise ValueError("the fitted timing model does not reproduce this movie's record "
                         "sequence; record a longer, uninterrupted movie of the same app")
    return model


# ---------------------------------------------------------------------------
# Step compiler
# ---------------------------------------------------------------------------


def ms_to_ticks(ms: float, rate: float = HID_RATE_HZ) -> int:
    return max(1, int(round(ms * rate / 1000.0)))


@dataclass
class TickInput:
    buttons: int = 0
    cx: int = 0
    cy: int = 0
    touch: tuple[int, int] | None = None


class MovieBuilder:
    """Build a movie tick by tick from high level steps.

    Supported steps (dicts):
        {"wait": 500}                                  milliseconds idle
        {"press": "A"} / {"press": ["L","R"], "hold_ms": 100, "after_ms": 150}
        {"hold": "R", "ms": 1500}
        {"circle": [x, y], "ms": 300, "after_ms": 150}  -154..154
        {"tap": [x, y], "hold_ms": 80, "after_ms": 150}
        {"drag": [[x1, y1], [x2, y2]], "ms": 400, "after_ms": 150}
        {"repeat": N, "steps": [...]}
    Omitted options take ``scenario.DEFAULTS``, the same values live mode
    uses. Each step is checked with ``scenario.check_step(live=False)``:
    unknown options, bad coordinates and live-only steps (log waits,
    screenshots, memory asserts, native input, save states) raise a
    ValueError instead of being skipped. Run those scenarios in live mode.
    """

    def __init__(self, timing: TimingModel | None = None, rate: float = HID_RATE_HZ) -> None:
        self.timing = timing or TimingModel()
        self.rate = rate
        self.ticks: list[TickInput] = []
        self.markers: list[tuple[int, str]] = []

    def _add(self, n: int, inp: TickInput) -> None:
        self.ticks.extend(TickInput(inp.buttons, inp.cx, inp.cy, inp.touch) for _ in range(n))

    def idle(self, ms: float) -> None:
        if ms > 0:
            self._add(ms_to_ticks(ms, self.rate), TickInput())

    def step(self, st: dict) -> None:
        action = check_step(st, live=False)
        if "label" in st:
            self.markers.append((len(self.ticks), st["label"]))
        if action is None:
            return
        after = step_option(st, action, "after_ms") if action not in {"wait", "repeat"} else 0
        if action == "wait":
            self.idle(float(st["wait"]))
        elif action == "press":
            mask = button_mask(st["press"])
            for _ in range(st.get("times", 1)):
                self._add(ms_to_ticks(step_option(st, action, "hold_ms"), self.rate), TickInput(buttons=mask))
                self.idle(after)
        elif action == "hold":
            self._add(ms_to_ticks(step_option(st, action, "ms"), self.rate),
                      TickInput(buttons=button_mask(st["hold"])))
            self.idle(after)
        elif action == "circle":
            x, y = st["circle"]  # validated to ±CIRCLE_MAX
            self._add(ms_to_ticks(step_option(st, action, "ms"), self.rate), TickInput(cx=x, cy=y))
            self.idle(after)
        elif action == "tap":
            x, y = st["tap"]
            self._add(ms_to_ticks(step_option(st, action, "hold_ms"), self.rate), TickInput(touch=(x, y)))
            self.idle(after)
        elif action == "drag":
            (x1, y1), (x2, y2) = st["drag"]
            n = ms_to_ticks(step_option(st, action, "ms"), self.rate)
            for i in range(n + 1):
                t = i / n
                self.ticks.append(TickInput(touch=(round(x1 + (x2 - x1) * t), round(y1 + (y2 - y1) * t))))
            self.idle(after)
        elif action == "repeat":
            for _ in range(st["repeat"]):
                for sub in st["steps"]:
                    self.step(sub)

    def build(self, header: Header | None = None, tail_ms: float = 500) -> Movie:
        self.idle(tail_ms)
        states: list[State] = []
        for t, types in zip(self.ticks, self.timing.sequence(len(self.ticks)), strict=False):
            for typ in types:
                if typ == T_PAD:
                    states.append(State.pad(t.buttons, t.cx, t.cy))
                elif typ == T_TOUCH:
                    if t.touch:
                        states.append(State.touch(max(0, min(319, t.touch[0])),
                                                  max(0, min(239, t.touch[1])), True))
                    else:
                        states.append(State.touch())
                else:
                    states.append(State.neutral(typ))
        return Movie(header or Header(), states)

    def duration_ms(self) -> float:
        return len(self.ticks) * 1000.0 / self.rate


def compile_steps(steps: list[dict], timing: TimingModel | None = None,
                  header: Header | None = None, rate: float = HID_RATE_HZ,
                  tail_ms: float = 500) -> tuple[Movie, float]:
    """Compile scenario steps into a movie.

    Returns the movie and the duration of the scenario's own input in ms,
    excluding the ``tail_ms`` of idle input appended at the end.
    """
    validate_scenario(steps, live=False)
    b = MovieBuilder(timing, rate)
    for st in steps:
        b.step(st)
    duration = b.duration_ms()
    movie = b.build(header, tail_ms=tail_ms)
    return movie, duration


def _clamp(value: int, lo: int, hi: int) -> int:
    return max(lo, min(hi, value))


def decompile(movie: Movie, rate: float = HID_RATE_HZ) -> list[dict]:
    """Turn a recorded movie back into movie-mode steps (hold/circle/tap/drag/wait).

    The result always passes ``validate_scenario(live=False)`` and compiles
    again: Circle Pad values are clamped to ±CIRCLE_MAX (Azahar records up
    to ±156), touch points to the 320x240 screen, and pad bits that movies
    cannot name are dropped. A tick with buttons and the Circle Pad held at
    once becomes a ``hold`` (the circle part is not representable).
    """
    ticks = movie.ticks()
    tick_ms = 1000.0 / rate
    touch_w, touch_h = TOUCH_SIZE

    def summarize(tick: list[State]) -> tuple:
        btn, cx, cy, touch = 0, 0, 0, None
        for s in tick:
            if s.type == T_PAD:
                btn, cx, cy = struct.unpack("<Hhh", s.payload)
                btn &= MOVIE_BUTTON_MASK
                cx, cy = _clamp(cx, -CIRCLE_MAX, CIRCLE_MAX), _clamp(cy, -CIRCLE_MAX, CIRCLE_MAX)
            elif s.type == T_TOUCH:
                x, y, v = struct.unpack("<HHB", s.payload[:5])
                if v:
                    touch = (_clamp(x, 0, touch_w - 1), _clamp(y, 0, touch_h - 1))
        return btn, cx, cy, touch

    summaries = [summarize(tick) for tick in ticks]
    steps: list[dict] = []
    i = 0
    while i < len(summaries):
        btn, cx, cy, touch = summaries[i]
        j = i + 1
        if touch:
            pts = [touch]
            while j < len(summaries) and summaries[j][3]:
                pts.append(summaries[j][3])
                j += 1
            if max(abs(p[0] - pts[0][0]) + abs(p[1] - pts[0][1]) for p in pts) <= 3:
                steps.append({"tap": list(pts[0]), "hold_ms": round((j - i) * tick_ms), "after_ms": 0})
            else:
                # A drag of ``ms`` compiles to ms_to_ticks(ms) + 1 touch ticks.
                steps.append({"drag": [list(pts[0]), list(pts[-1])],
                              "ms": round((j - i - 1) * tick_ms), "after_ms": 0})
        else:
            key = (btn, cx, cy)
            while j < len(summaries) and summaries[j][:3] == key and not summaries[j][3]:
                j += 1
            dur = round((j - i) * tick_ms)
            if btn:
                steps.append({"hold": mask_to_buttons(btn), "ms": dur, "after_ms": 0})
            elif cx or cy:
                steps.append({"circle": [cx, cy], "ms": dur, "after_ms": 0})
            elif steps and "wait" in steps[-1]:
                steps[-1]["wait"] += dur
            else:
                steps.append({"wait": dur})
        i = j
    return steps


def decompile_movie(path: str | Path, rate: float = HID_RATE_HZ) -> list[dict]:
    """Load a ``.ctm`` file and return validated movie-mode steps for it."""
    movie = Movie.load(Path(path).expanduser())
    steps = decompile(movie, rate)
    if not steps:
        raise ValueError("movie has no input records")
    validate_scenario(steps, live=False)
    return steps
