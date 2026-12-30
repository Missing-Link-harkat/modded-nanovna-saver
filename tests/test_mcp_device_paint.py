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
"""Drawing on the device's screen (MCP/device_paint.py) against a simulated
device, without Qt."""

import threading
import time

import numpy as np
import pytest

from NanoVNASaver.Hardware.Serial import PortLock
from NanoVNASaver.Hardware.virtual_screen import VirtualScreen
from NanoVNASaver.MCP import device_paint as dp

RED = (0xFC, 0, 0)


class Port(VirtualScreen):
    def __init__(self):
        super().__init__()
        self.lock = PortLock()


def test_colour():
    assert dp.colour("#FF8003") == dp.colour("ff8003") == (0xFC, 0x80, 0)
    for bad in ("red", "#12345", "#1234567", ""):
        with pytest.raises(dp.PaintError):
            dp.colour(bad)


def test_canvas():
    c = dp.Canvas()
    c.rect(10, 20, 5, 4, RED)
    assert np.count_nonzero(c.px[..., 0]) == 20 and c.px[23, 14, 0]
    c.rect(-5, -5, 7, 7, RED)
    assert np.count_nonzero(c.px[..., 0]) == 24
    c.rect(-50, 300, 7, 7, RED)  # beside the screen: nothing
    c.rect(500, 330, 7, 7, RED)
    assert np.count_nonzero(c.px[..., 0]) == 24

    c = dp.Canvas()
    c.rect(100, 100, 20, 10, RED, line=1)
    assert np.count_nonzero(c.px[..., 0]) == 2 * 20 + 2 * 8
    c.fill(105, 105, (0, 0, 0xFC))  # the inside only
    assert np.count_nonzero(c.px[..., 2]) == 18 * 8
    c.fill(0, 0, (0, 0xFC, 0))
    assert np.count_nonzero(c.px[..., 1]) == dp.W * dp.H - 200
    with pytest.raises(dp.PaintError):
        c.fill(480, 0, RED)

    c = dp.Canvas()
    c.line(5, 5, 9, 5, RED)
    assert list(np.flatnonzero(c.px[5, :, 0])) == [5, 6, 7, 8, 9]
    c.line(100, 50, 100, 50, RED, 16)
    assert np.count_nonzero(c.px[:, 80:, 0]) == 256
    for bad in ((0, 0, 99999, 0, RED), (0, 0, 1, 1, RED, 17)):
        with pytest.raises(dp.PaintError):
            c.line(*bad)

    c = dp.Canvas()
    rgb = np.full((4, 6, 3), 200, np.uint8)
    alpha = np.zeros((4, 6), np.uint8)
    alpha[:, 3:] = 255
    c.blend(478, 318, rgb, alpha)  # its corner is on the screen, but clear
    assert not c.px.any()
    c.blend(-3, 0, rgb, alpha)
    assert np.count_nonzero(c.px[..., 0]) == 12 and c.px[0, 0, 0] == 200
    with pytest.raises(dp.PaintError):
        c.blend(480, 0, rgb, alpha)


def test_fill_a_labyrinth():
    c = dp.Canvas()
    for i in range(0, dp.W - 4, 4):  # walls with a gap at the other end
        c.rect(i, 0 if i % 8 else 1, 1, dp.H - 1, RED)
    c.fill(2, 100, (0, 0, 0xFC))
    assert np.count_nonzero(np.any(c.px != 0, axis=2)) == dp.W * dp.H


def test_shown_and_changed():
    port, canvas = Port(), dp.Canvas()
    rng = np.random.default_rng(1)
    canvas.px[:] = rng.integers(0, 64, canvas.px.shape, np.uint8) << 2
    link = dp.PaintLink(port)
    link.start()
    link.show(canvas.px)
    assert port.on and np.array_equal(port.px, canvas.px)
    canvas.line(3, 300, 470, 7, RED, 3)
    link.show(canvas.px)
    assert np.array_equal(port.px, canvas.px)
    assert dp.differences(canvas.px, link.check()) == 0
    port.px[5, 5] ^= 0x80
    assert dp.differences(canvas.px, link.check()) == 1
    for _ in range(5):
        link.keep()
    assert link.on and port.in_waiting <= 1
    link.stop()
    assert not port.on and not link.on and port.lock.guest is None
    assert port.lines == [b"preview on"]
    link.stop()  # twice is fine
    with pytest.raises(dp.PaintError):
        link.show(canvas.px)


def test_small_change_is_small():
    a = np.zeros((dp.H, dp.W, 3), np.uint8)
    b = a.copy()
    b[10:12, 20:30] = RED
    assert sum(map(len, dp.encode(b, a))) < 40
    assert dp.encode(b, b) == [dp.END]


def test_anyone_else_ends_it():
    port = Port()
    link = dp.PaintLink(port)
    link.start()
    with port.lock:  # as VNA.exec_command does
        assert not port.on and not link.on and "muuhun" in link.why
        port.read(9999)
        port.write(b"version\r")
        assert port.read(99).startswith(b"version")
    assert port.lock.guest is None


def test_a_thread_that_waited_during_the_start():
    port = Port()
    link = dp.PaintLink(port)
    seen = []

    def other():
        with port.lock:
            seen.append(port.on)

    with port.lock.raw:
        thread = threading.Thread(target=other)
        thread.start()
        link.start()
        link.show(dp.Canvas().px)
    thread.join(5)
    assert seen == [False] and not link.on


def test_a_press_and_then_a_command():
    """The device has ended it, and nobody has read that yet: nothing of the
    drawing may come to the command line in front of the command."""
    port = Port()
    link = dp.PaintLink(port)
    link.start()
    link.show(dp.Canvas().px)
    port.end("preview: off (a press on the device)")
    with port.lock:
        port.write(b"version\r")
    assert port.lines == [b"preview on", b"", b"version"]
    assert "a press on the device" in link.why


def test_check_right_after_keep():
    """The "+" of the keep-alive comes late, not in front of the picture."""

    class Late(Port):
        hold = 0

        @property
        def in_waiting(self):
            if self.hold:
                self.hold -= 1
                return 0
            return super().in_waiting

        def read(self, size=1):
            return super().read(size) if self.in_waiting else b""

    port, canvas = Late(), dp.Canvas()
    link = dp.PaintLink(port)
    link.start()
    link.show(canvas.px)
    port.hold = 3
    link.keep()
    assert dp.differences(canvas.px, link.check()) == 0 and link.on


@pytest.mark.parametrize("act", ["show", "keep", "check"])
def test_a_press_on_the_device(act):
    port, canvas = Port(), dp.Canvas()
    link = dp.PaintLink(port)
    link.start()
    link.show(canvas.px)
    port.end("preview: off (a press on the device)")
    if act == "keep":
        link.keep()
    else:
        with pytest.raises(dp.PaintError, match="a press on the device"):
            link.show(canvas.px) if act == "show" else link.check()
    assert not link.on and "a press on the device" in link.why
    assert port.lock.guest is None and not port.in_waiting


def test_a_press_as_check_leaves():
    class Pressed(Port):
        def write(self, data):
            if data == dp.CHECK:
                self.end("preview: off (a press on the device)")
                return len(data)
            return super().write(data)

    port = Pressed()
    link = dp.PaintLink(port)
    link.start()
    started = time.monotonic()
    with pytest.raises(dp.PaintError, match="a press on the device"):
        link.check()
    assert time.monotonic() - started < 2 and port.lock.guest is None


def test_a_guest_that_fails_leaves_the_lock_free():
    lock = PortLock()

    def fail():
        raise TypeError("x")

    lock.guest = fail
    with pytest.raises(TypeError):
        lock.acquire()
    got = []
    thread = threading.Thread(
        target=lambda: got.append(lock.raw.acquire(blocking=False)))
    thread.start()
    thread.join(5)
    assert got == [True]


def test_refused_and_dead():
    class Refuses(Port):
        def write(self, data):
            self._out += b"preview on\r\n?busy\r\n\r\nch> "
            return len(data)

    port = Refuses()
    link = dp.PaintLink(port)
    with pytest.raises(dp.PaintError, match=r"\?busy"):
        link.start()
    assert not link.on

    port = Port()
    link = dp.PaintLink(port)
    link.start()

    def gone(*_):
        raise OSError("port closed")

    port.write = gone
    link.keep()
    assert not link.on and "port closed" in link.why
