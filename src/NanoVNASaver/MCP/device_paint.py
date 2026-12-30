#  NanoVNASaver
#
#  A python program to view and export Touchstone data from a NanoVNA
#  Copyright (C) 2019, 2020  Rune B. Broberg
#  Copyright (C) 2020,2021 NanoVNA-Saver Authors
#
#  This program is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.
#
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
#  GNU General Public License for more details.
#
#  You should have received a copy of the GNU General Public License
#  along with this program.  If not, see <https://www.gnu.org/licenses/>.
"""Drawing on the device's screen (paint_* tools, litevna-openvna#127).

Canvas is the picture, 480 x 320 in the panel's colours. PaintLink shows it on
the device with the firmware's `preview on`: the port then carries only
packets, each answered with one "+", at most WINDOW bytes on the way. The
device draws its own view again after OFF, a press, or 5 s without data.

While the picture is shown nothing else may use the port. So the lock of the
port is replaced with one that ends the drawing first: a sweep, a command or
a disconnect, from Saver or from another tool, just works. No Qt here.
"""

import re
import struct
import time
from collections import deque

import numpy as np

W, H = 480, 320
WINDOW = 1000  # bytes that may wait for their "+"
RUNS_MAX = 64  # entries in one packet
END = b"\xa5\x06\x00\x00"  # end of a picture, and the keep-alive
OFF = b"\xa5\x07\x00\x00"
CHECK = b"\xa5\x08\x00\x00"
PROMPT = b"ch> "
_COLOUR = re.compile(r"#?([0-9a-fA-F]{6})")


class PaintError(ValueError):
    """Bad arguments, or the device refused; the message says why."""


def colour(text: str) -> tuple[int, int, int]:
    """The colour "#RRGGBB" as the panel shows it (the top 6 bits of each)."""
    m = _COLOUR.fullmatch(text.strip())
    if not m:
        raise PaintError(f"Väri '{text}' ei ole muotoa #RRGGBB.")
    r, g, b = bytes.fromhex(m[1])
    return r & 0xFC, g & 0xFC, b & 0xFC


class Canvas:
    def __init__(self) -> None:
        self.px = np.zeros((H, W, 3), np.uint8)

    def rect(self, x, y, w, h, c, line: int = 0) -> None:
        """Filled, or with line > 0 only the edges, that wide, inside."""
        if w < 1 or h < 1:
            raise PaintError("Leveyden ja korkeuden pitää olla vähintään 1.")
        if line and 2 * line < min(w, h):
            self.rect(x, y, w, line, c)
            self.rect(x, y + h - line, w, line, c)
            self.rect(x, y, line, h, c)
            self.rect(x + w - line, y, line, h, c)
            return
        self.px[max(y, 0) : max(y + h, 0), max(x, 0) : max(x + w, 0)] = c

    def line(self, x1, y1, x2, y2, c, size: int = 1) -> None:
        if not all(-W <= v <= 2 * W for v in (x1, y1, x2, y2)):
            raise PaintError("Viivan pää on liian kaukana näytöstä.")
        if not 1 <= size <= 16:
            raise PaintError("Viivan paksuus on 1-16.")
        n = max(abs(x2 - x1), abs(y2 - y1), 1)
        for i in range(n + 1):
            x = x1 + round((x2 - x1) * i / n) - (size - 1) // 2
            y = y1 + round((y2 - y1) * i / n) - (size - 1) // 2
            self.rect(x, y, size, size, c)

    def fill(self, x, y, c) -> None:
        """The area of one colour around x, y (4 neighbours)."""
        if not (0 <= x < W and 0 <= y < H):
            raise PaintError(f"Piste on näytön ulkopuolella ({W} x {H}).")
        same = np.all(self.px == self.px[y, x], axis=2)
        todo = [(x, y)]
        while todo:
            x, y = todo.pop()
            if not same[y, x]:
                continue
            row = same[y]
            a = b = x
            while a > 0 and row[a - 1]:
                a -= 1
            while b < W - 1 and row[b + 1]:
                b += 1
            row[a : b + 1] = False
            self.px[y, a : b + 1] = c
            for yy in (y - 1, y + 1):
                if 0 <= yy < H:
                    cols = np.flatnonzero(same[yy, a : b + 1]) + a
                    # one start for each piece of the row
                    first = np.flatnonzero(np.diff(cols, prepend=-9) > 1)
                    todo += [(int(v), yy) for v in cols[first]]

    def blend(self, x, y, rgb, alpha) -> None:
        """A picture (h, w, 3) with its alpha 0-255 (h, w) on the canvas."""
        h, w = alpha.shape
        x0, y0, x1, y1 = max(x, 0), max(y, 0), min(x + w, W), min(y + h, H)
        if x0 >= x1 or y0 >= y1:
            raise PaintError("Jää kokonaan näytön ulkopuolelle.")
        part = np.s_[y0 - y : y1 - y, x0 - x : x1 - x]
        a = alpha[part].astype(np.uint16)[..., None]
        old = self.px[y0:y1, x0:x1]
        new = (rgb[part].astype(np.uint16) * a + old * (255 - a) + 127) // 255
        self.px[y0:y1, x0:x1] = new.astype(np.uint8) & 0xFC


def _packet(kind: int, payload: bytes) -> bytes:
    return struct.pack("<BBH", 0xA5, kind, len(payload)) + payload


def encode(new: np.ndarray, old: np.ndarray | None) -> list[bytes]:
    """The packets that change the screen from old (None: anything) to new."""
    if old is None:
        x0, y0, x1, y1 = 0, 0, W - 1, H - 1
    else:
        ys, xs = np.nonzero(np.any(new != old, axis=2))
        if not len(ys):
            return [END]
        x0, y0 = int(xs.min()), int(ys.min())
        x1, y1 = int(xs.max()), int(ys.max())
    px = new[y0 : y1 + 1, x0 : x1 + 1].reshape(-1, 3)
    starts = np.flatnonzero(np.any(px[1:] != px[:-1], axis=1)) + 1
    starts = np.concatenate(([0], starts, [len(px)]))
    out = [_packet(3, struct.pack("<4H", x0, y0, x1, y1))]
    entries = bytearray()
    for a, b in zip(starts[:-1].tolist(), starts[1:].tolist(), strict=True):
        while a < b:
            n = min(b - a, 255)
            entries += bytes((n,)) + px[a].tobytes()
            a += n
            if len(entries) == 4 * RUNS_MAX:
                out.append(_packet(4, bytes(entries)))
                entries.clear()
    if entries:
        out.append(_packet(4, bytes(entries)))
    return [*out, END]


def differences(px: np.ndarray, screen: np.ndarray) -> int:
    """Pixels where the screen (PaintLink.check) is not the picture. The
    device reads it back with 5, 6 and 5 bits."""
    mask = np.array((0xF8, 0xFC, 0xF8), np.uint8)
    return int(np.count_nonzero(np.any((px ^ screen) & mask, axis=2)))


class _EndsDrawing:
    """The port's lock while a picture is shown."""

    def __init__(self, link: "PaintLink") -> None:
        self.link = link

    def acquire(self, *args, **kwargs) -> bool:
        if not self.link.lock.acquire(*args, **kwargs):
            return False
        self.link.stop("Laitetta käytettiin muuhun.")
        return True

    def release(self) -> None:
        self.link.lock.release()

    def __enter__(self) -> bool:
        return self.acquire()

    def __exit__(self, *_exc) -> None:
        self.release()


class PaintLink:
    """iface: the port (Hardware.Serial.Interface). `on` turns False when the
    device or anyone else ends the drawing; `why` tells the reason."""

    def __init__(self, iface) -> None:
        self.iface = iface
        self.lock = iface.lock
        self.on = False
        self.why = ""
        self._shown: np.ndarray | None = None
        self._sent: deque[int] = deque()

    def start(self) -> None:
        with self.lock:
            while self.iface.read(512):  # leftovers
                pass
            self.iface.write(b"preview on\r")
            reply = self._until_prompt(3.0)
            if b"preview: on" not in reply:
                raise PaintError(
                    f"Laite ei ota kuvaa vastaan: {self._text(reply)}"
                )
            self._shown = None
            self._sent.clear()
            self.on, self.why = True, ""
            self.iface.lock = _EndsDrawing(self)

    def show(self, px: np.ndarray) -> None:
        with self.lock:
            self._need_on()
            self._send(encode(px, self._shown))
            self._wait(0)
            self._shown = px.copy()

    def check(self) -> np.ndarray:
        """The screen read back from the panel's memory, (H, W, 3)."""
        with self.lock:
            self._need_on()
            self._send([CHECK])
            need, data = 2 + 2 * W * H, b""
            end = time.monotonic() + 10
            while len(data) < need and time.monotonic() < end:
                data += self.iface.read(need - len(data))
                if data and not data.startswith(b"\r\n"[: len(data)]):
                    self._ended(data)
            if len(data) < need:
                self.stop("Laite ei lähettänyt kuvaansa.")
                raise PaintError(self.why)
            self._wait(0)
        v = np.frombuffer(data[2:], ">u2").reshape(H, W)
        return np.stack(
            (v >> 8 & 0xF8, v >> 3 & 0xFC, v << 3 & 0xF8), axis=2
        ).astype(np.uint8)

    def keep(self) -> None:
        """Every second or two; does not wait. Never raises."""
        if not self.on or not self.lock.acquire(blocking=False):
            return
        try:
            if self.on:
                self._acks()
                if not self._sent:
                    self._send([END])
        except (PaintError, OSError) as exc:
            self._over(str(exc))
        finally:
            self.lock.release()

    def stop(self, why: str = "") -> None:
        """Back to the device's own view. Never raises."""
        with self.lock:
            if not self.on:
                return
            try:
                self._wait(0)
                self.iface.write(OFF)
                self._until_prompt(2.0)
            except (PaintError, OSError) as exc:
                why = why or str(exc)
            self._over(why)

    # --- the port, the lock held ------------------------------------------

    def _need_on(self) -> None:
        if not self.on:
            raise PaintError(self.why or "Kuva ei ole laitteella.")

    def _over(self, why: str) -> None:
        if self.on:
            self.on, self.why = False, why
            self.iface.lock = self.lock

    @staticmethod
    def _text(data: bytes) -> str:
        rows = data.decode("ascii", "replace").replace("ch>", "").splitlines()
        rows = [r.strip() for r in rows if r.strip()]
        return " ".join(r for r in rows if r != "preview on") or "ei vastausta"

    def _until_prompt(self, seconds: float) -> bytes:
        data, end = b"", time.monotonic() + seconds
        while not data.endswith(PROMPT) and time.monotonic() < end:
            data += self.iface.read(max(1, self.iface.in_waiting))
        return data

    def _ended(self, data: bytes) -> None:
        """The device's text instead of a "+": it has ended the drawing."""
        if not data.endswith(PROMPT):
            data += self._until_prompt(2.0)
        # a packet written at the same moment is on the command line
        self.iface.write(b"\r")
        self._until_prompt(1.0)
        self._over(f"Laite lopetti: {self._text(data)}")
        raise PaintError(self.why)

    def _acks(self, wait: bool = False) -> bool:
        n = self.iface.in_waiting
        data = self.iface.read(n or 1) if n or wait else b""
        for i, b in enumerate(data):
            if b != ord("+") or not self._sent:
                self._ended(data[i:])
            self._sent.popleft()
        return bool(data)

    def _wait(self, room: int) -> None:
        """Until at most `room` bytes are on the way."""
        end = time.monotonic() + 3
        while sum(self._sent) > room:
            if self._acks(wait=True):
                end = time.monotonic() + 3
            elif time.monotonic() > end:
                self._over("Laite ei vastaa.")
                raise PaintError(self.why)

    def _send(self, packets: list[bytes]) -> None:
        self._acks()  # the device may have ended it while nothing was sent
        batch, room = b"", WINDOW - sum(self._sent)
        for p in packets:
            if len(p) > room:
                self.iface.write(batch)
                batch = b""
                self._wait(WINDOW - len(p))
                room = WINDOW - sum(self._sent)
            batch += p
            room -= len(p)
            self._sent.append(len(p))
        self.iface.write(batch)
