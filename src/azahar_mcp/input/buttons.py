"""The one 3DS button table shared by live input and TAS movies.

Bits follow libctru's ``KEY_*`` constants, which match the HID PAD register
that Azahar movies store. Each input path accepts a named subset:

- ``LIVE_BUTTONS``: every libctru key, for the debug mailbox.
- ``NATIVE_BUTTONS``: digital buttons Azahar RPC v2 accepts (``NATIVE_BUTTON_MASK``).
- ``MOVIE_BUTTONS``: the 16-bit PadAndCircle field of a ``.ctm`` record.

``RIGHT``/``LEFT``/``UP``/``DOWN`` are the canonical D-pad names and
``DRIGHT``/``DLEFT``/``DUP``/``DDOWN`` are accepted aliases everywhere.
"""

from __future__ import annotations

from typing import Iterable

BUTTON_BITS: dict[str, int] = {
    "A": 0, "B": 1, "SELECT": 2, "START": 3,
    "RIGHT": 4, "LEFT": 5, "UP": 6, "DOWN": 7,
    "R": 8, "L": 9, "X": 10, "Y": 11,
    "DEBUG": 12, "GPIO14": 13,  # HID PAD bits without a libctru KEY_* name
    "ZL": 14, "ZR": 15, "TOUCH": 20,
    "CSTICK_RIGHT": 24, "CSTICK_LEFT": 25, "CSTICK_UP": 26, "CSTICK_DOWN": 27,
    "CPAD_RIGHT": 28, "CPAD_LEFT": 29, "CPAD_UP": 30, "CPAD_DOWN": 31,
}
ALIASES = {"DRIGHT": "RIGHT", "DLEFT": "LEFT", "DUP": "UP", "DDOWN": "DOWN"}

LIVE_BUTTONS = frozenset(BUTTON_BITS) - {"DEBUG", "GPIO14"}
NATIVE_BUTTONS = frozenset(
    ("A", "B", "SELECT", "START", "RIGHT", "LEFT", "UP", "DOWN", "R", "L", "X", "Y", "ZL", "ZR"))
# ZL/ZR travel in IR:RST records in a movie, not in the PadAndCircle field.
MOVIE_BUTTONS = frozenset(name for name, bit in BUTTON_BITS.items() if bit < 14)


def _mask_of(names: Iterable[str]) -> int:
    mask = 0
    for name in names:
        mask |= 1 << BUTTON_BITS[name]
    return mask


NATIVE_BUTTON_MASK = _mask_of(NATIVE_BUTTONS)  # 0xCFFF
MOVIE_BUTTON_MASK = _mask_of(MOVIE_BUTTONS)  # 0x3FFF


def canonical(name: str) -> str:
    upper = str(name).upper()
    return ALIASES.get(upper, upper)


def _ordered(names: Iterable[str]) -> list[str]:
    return sorted(names, key=BUTTON_BITS.__getitem__)


def mask_for(names: Iterable[str] | str, allowed: frozenset[str], context: str) -> int:
    """OR the bits of ``names``; every name must be in ``allowed``."""
    if isinstance(names, str):
        names = [names]
    mask = 0
    for name in names:
        key = canonical(name)
        if key not in allowed:
            valid = ", ".join(_ordered(allowed))
            if key in BUTTON_BITS:
                raise ValueError(f"button '{name}' is not supported in {context} (supported: {valid})")
            raise ValueError(f"unknown button '{name}' (valid for {context}: {valid}; "
                             f"aliases: {', '.join(ALIASES)})")
        mask |= 1 << BUTTON_BITS[key]
    return mask


def live_mask(names: Iterable[str] | str) -> int:
    return mask_for(names, LIVE_BUTTONS, "live input")


def native_mask(names: Iterable[str] | str) -> int:
    """Mask for Azahar RPC v2 input: digital buttons only."""
    mask = live_mask(names)
    if mask & ~NATIVE_BUTTON_MASK:
        analog = mask_to_buttons(mask & ~NATIVE_BUTTON_MASK, LIVE_BUTTONS)
        raise ValueError(f"{', '.join(analog)} cannot be sent as native buttons; "
                         "use the touch and circle_pad fields for analog input")
    return mask


def movie_mask(names: Iterable[str] | str) -> int:
    return mask_for(names, MOVIE_BUTTONS, "movies")


def mask_to_buttons(mask: int, allowed: frozenset[str] = MOVIE_BUTTONS) -> list[str]:
    """Canonical names of the bits set in ``mask``, in bit order."""
    return [name for name in _ordered(allowed) if mask & (1 << BUTTON_BITS[name])]
