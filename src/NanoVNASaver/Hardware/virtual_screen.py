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
"""The device's half of `preview on` for VirtualVNA and the tests: takes the
packets of MCP/device_paint.py as the Missing Link firmware does
(litevna-openvna docs/PROTOCOL.md). A wrong packet, or more than 1000 bytes
that were not answered yet, ends the drawing."""

import struct

import numpy as np

W, H = 480, 320


class VirtualScreen:
    def __init__(self) -> None:
        self.px = np.zeros((H, W, 3), np.uint8)
        self.on = False
        self.lines: list[bytes] = []  # what came to the command line
        self._in = b""
        self._out = b""
        self._box: tuple[int, int, int, int] | None = None
        self._at = 0

    @property
    def in_waiting(self) -> int:
        return len(self._out)

    def read(self, size: int = 1) -> bytes:
        data, self._out = self._out[:size], self._out[size:]
        return data

    def end(self, why: str) -> None:
        """The device ends it: a press, or no data for 5 s."""
        self.on, self._in = False, b""
        self._out += b"\r\n" + why.encode("ascii") + b"\r\n\r\nch> "

    def write(self, data: bytes) -> int:
        self._in += data
        if self.on and len(data) > 1000:
            self.end("?preview: bad packet")
        while self.on and len(self._in) >= 4:
            magic, kind, n = struct.unpack_from("<BBH", self._in)
            if magic == 0xA5 and len(self._in) < 4 + n:
                break
            body, self._in = self._in[4 : 4 + n], self._in[4 + n :]
            if magic != 0xA5 or not self._take(kind, body):
                self.end("?preview: bad packet")
        while not self.on and b"\r" in self._in:
            line, self._in = self._in.split(b"\r", 1)
            self.lines.append(line)
            self._out += line + b"\r\n"
            if line == b"preview on":
                self.on = True
                self._out += b"preview: on\r\n"
            self._out += b"\r\nch> "
        return len(data)

    def _take(self, kind: int, body: bytes) -> bool:
        if kind == 3 and len(body) == 8:
            x0, y0, x1, y1 = struct.unpack("<4H", body)
            if not (x0 <= x1 < W and y0 <= y1 < H):
                return False
            self._box, self._at = (x0, y0, x1, y1), 0
        elif kind == 4 and body and len(body) % 4 == 0 and len(body) <= 256:
            if self._box is None:
                return False
            x0, y0, x1, y1 = self._box
            view = self.px[y0 : y1 + 1, x0 : x1 + 1]
            runs = np.frombuffer(body, np.uint8).reshape(-1, 4)
            new = np.repeat(runs[:, 1:], runs[:, 0], axis=0)
            flat = view.reshape(-1, 3).copy()
            if not runs[:, 0].all() or self._at + len(new) > len(flat):
                return False
            flat[self._at : self._at + len(new)] = new
            self._at += len(new)
            view[:] = flat.reshape(view.shape)
        elif kind == 7 and not body:
            self._out += b"+"
            self.end("preview: off")
            return True
        elif kind == 8 and not body:
            r, g, b = (self.px[..., i].astype(np.uint16) for i in range(3))
            v = (r >> 3) << 11 | (g >> 2) << 5 | b >> 3
            self._out += b"\r\n" + v.astype(">u2").tobytes()
            self._box = None
        elif kind != 6 or body:
            return False
        self._out += b"+"
        return True
