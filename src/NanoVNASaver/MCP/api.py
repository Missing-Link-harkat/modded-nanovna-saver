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
"""SaverAPI: every Saver function as a plain method.

Methods run on the Qt main thread (the MCP server calls them through
MainThreadBridge). They return JSON-serialisable values, PngImage, or a
Pending for things that finish later (sweeps).

Each method is registered with @action; its docstring is what the model
reads, so it says what the action does, the units and what it returns.
Do not add GUI dialogs here: everything must work headless.
"""

import bisect
import cmath
import logging
import math
import time
from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

import numpy as np
from PySide6 import QtCore, QtGui, QtWidgets

from ..Formatting import format_frequency
from ..RFTools import Datapoint
from ..Settings.Sweep import SweepMode
from ..Touchstone import Touchstone
from .bridge import Pending
from . import device_menu, device_paint, shell_allowlist
from .device_watch import MAX_WAIT_S, DeviceWatch
from .registry import Risk, action

if TYPE_CHECKING:
    from ..NanoVNASaver import NanoVNASaver as vna_app

logger = logging.getLogger(__name__)

DEFAULT_WORKSPACE = Path.home() / "NanoVNASaver-MCP"

CAL_STANDARDS = ("short", "open", "load", "through", "isolation")

_STANDARD_TEXT = {
    "short": "SHORT-standardi porttiin 1 (S11)",
    "open": "OPEN-standardi porttiin 1 (S11)",
    "load": "LOAD-standardi (50 ohm) porttiin 1 (S11)",
    "through": "THROUGH-liitin porttien 1 ja 2 väliin",
    "isolation": "LOAD-standardit molempiin portteihin (isolaatio)",
}


@dataclass
class PngImage:
    data: bytes
    description: str = ""
    note: str = ""  # sent to the model as text after the picture


class ActionError(RuntimeError):
    """Error the model can act on; the message says what to do."""


def _confirm_save(path: str, **_: Any) -> str:
    return f"Tekoäly haluaa tallentaa tiedoston: {path}. Sallitaanko?"


def _confirm_standard(standard: str, **_: Any) -> str:
    text = _STANDARD_TEXT.get(standard, standard)
    return (
        f"Kalibrointi: kytke {text}. Kuittaa kun standardi on kytketty, "
        "niin pyyhkäisy mitataan."
    )


def _confirm_shell(command: str, **_: Any) -> str:
    # Check before asking: a refused command (never-list, wrong class,
    # unlisted) must fail at once, not be shown to the user for approval.
    try:
        shell_allowlist.check(command, Risk.PERSIST)
    except shell_allowlist.ShellRefused as exc:
        raise ActionError(str(exc)) from exc
    return shell_allowlist.confirm_text(command)



def _confirm_menu(button_id: str, **_: Any) -> str:
    try:
        return device_menu.confirm_text(button_id)
    except device_menu.MenuError as exc:
        raise ActionError(str(exc)) from exc


MAX_SHELL_OUTPUT = 4000


def _round(value: float, digits: int = 4) -> float | None:
    if value is None or math.isnan(value) or math.isinf(value):
        return None
    return round(value, digits)


def _point(dp: Datapoint, parameter: str) -> dict[str, Any]:
    out: dict[str, Any] = {
        "freq_hz": dp.freq,
        "db": _round(dp.gain, 3),
        "phase_deg": _round(math.degrees(dp.phase), 2),
        "re": _round(dp.re, 5),
        "im": _round(dp.im, 5),
    }
    if parameter == "s11":
        z = dp.impedance()
        out["vswr"] = _round(dp.vswr, 3)
        out["return_loss_db"] = _round(-dp.gain, 3)
        out["r_ohm"] = _round(z.real, 2)
        out["x_ohm"] = _round(z.imag, 2)
    return out


def _interp_point(data: list[Datapoint], freq_hz: float) -> tuple[Datapoint, float, bool]:
    """Value of a sweep at freq_hz: the measured point if one is there, else interpolated between the two measured points
    around it (log magnitude, i.e. linear in dB, and phase along the shorter way round). Returns (point, step_hz, interpolated)
    where step_hz is the spacing of the two points used. Raises ActionError outside the sweep: the nearest edge point would
    be the wrong frequency."""
    pts = sorted(data, key=lambda d: d.freq)
    lo_f, hi_f = pts[0].freq, pts[-1].freq
    if not lo_f <= freq_hz <= hi_f:
        raise ActionError(
            f"Taajuus {freq_hz:.0f} Hz on pyyhkäisyn ({lo_f}–{hi_f} Hz) ulkopuolella. "
            "Aseta pyyhkäisy kattamaan se (mieluiten kapeasti sen ympärille) ja aja sweep_run."
        )
    k = bisect.bisect_left([d.freq for d in pts], freq_hz)
    if pts[k].freq == freq_hz:
        step = pts[k].freq - pts[k - 1].freq if k > 0 else (pts[1].freq - pts[0].freq if len(pts) > 1 else 0)
        return pts[k], float(step), False
    d0, d1 = pts[k - 1], pts[k]
    t = (freq_hz - d0.freq) / (d1.freq - d0.freq)
    z0, z1 = complex(d0.re, d0.im), complex(d1.re, d1.im)
    m0, m1 = abs(z0), abs(z1)
    if m0 > 0 and m1 > 0:
        mag = m0 * (m1 / m0) ** t
        dphi = math.atan2(math.sin(math.atan2(z1.imag, z1.real) - math.atan2(z0.imag, z0.real)),
                          math.cos(math.atan2(z1.imag, z1.real) - math.atan2(z0.imag, z0.real)))
        z = cmath.rect(mag, math.atan2(z0.imag, z0.real) + t * dphi)
    else:
        z = z0 + t * (z1 - z0)
    return Datapoint(round(freq_hz), z.real, z.imag), float(d1.freq - d0.freq), True


def _ranges_below(data: list[Datapoint], limit: float) -> list[dict]:
    ranges = []
    start = None
    prev = None
    for dp in data:
        if dp.vswr <= limit:
            if start is None:
                start = dp.freq
            prev = dp.freq
        elif start is not None:
            ranges.append((start, prev))
            start = None
    if start is not None:
        ranges.append((start, prev))
    return [
        {"start_hz": a, "stop_hz": b, "bandwidth_hz": b - a}
        for a, b in ranges
    ]


def _crossing(f0: float, g0: float, f1: float, g1: float, level: float) -> int:
    """Frequency where gain crosses level between two points (linear
    interpolation of dB over frequency)."""
    frac = (level - g0) / (g1 - g0) if g1 != g0 else 0.0
    return round(f0 + frac * (f1 - f0))


def _minus_3db_band(data: list[Datapoint], drop_db: float = 3.0) -> dict:
    """-3 dB band: the contiguous region around the gain maximum where
    gain >= max - drop_db. Other peaks outside that region are ignored.

    Edges are linearly interpolated to the -3 dB crossing. If the band
    runs into the end of the sweep, that edge is not known: start_hz or
    stop_hz is None and open_low / open_high is True; bandwidth_hz and
    center_hz are then None too. center_hz is the geometric mean
    sqrt(f1 * f2) of the edges."""
    gains = [d.gain for d in data]
    peak = max(range(len(gains)), key=lambda i: gains[i])
    level = gains[peak] - drop_db
    lo = peak
    while lo > 0 and gains[lo - 1] >= level:
        lo -= 1
    hi = peak
    while hi < len(gains) - 1 and gains[hi + 1] >= level:
        hi += 1
    open_low = lo == 0
    open_high = hi == len(gains) - 1
    start = None if open_low else _crossing(
        data[lo - 1].freq, gains[lo - 1], data[lo].freq, gains[lo], level
    )
    stop = None if open_high else _crossing(
        data[hi].freq, gains[hi], data[hi + 1].freq, gains[hi + 1], level
    )
    closed = start is not None and stop is not None
    return {
        "start_hz": start,
        "stop_hz": stop,
        "bandwidth_hz": stop - start if closed else None,
        "center_hz": round(math.sqrt(start * stop)) if closed else None,
        "edges_interpolated": True,
        "open_low": open_low,
        "open_high": open_high,
    }


def _resonances(data: list[Datapoint]) -> list[dict]:
    """Series resonances: reactance crosses zero going up."""
    out = []
    for prev, cur in zip(data, data[1:]):
        x0 = prev.impedance().imag
        x1 = cur.impedance().imag
        if x0 < 0 <= x1 and x1 - x0 < 1e4:
            frac = -x0 / (x1 - x0) if x1 != x0 else 0
            freq = round(prev.freq + frac * (cur.freq - prev.freq))
            out.append(
                {
                    "freq_hz": freq,
                    "r_ohm": _round(cur.impedance().real, 2),
                    "vswr": _round(cur.vswr, 3),
                }
            )
    return out[:10]


class SaverAPI:
    def __init__(
        self,
        app: "vna_app",
        workspace: Path = DEFAULT_WORKSPACE,
        headless: bool = False,
    ) -> None:
        self.app = app
        self.workspace = workspace
        self.headless = headless
        self.last_error = ""
        orig_show_error = app.showError

        def show_error(text: str) -> None:
            self.last_error = text
            if self.headless:
                logger.error("%s", text)
            else:
                orig_show_error(text)

        # Instance attribute shadows the method for every caller.
        app.showError = show_error  # type: ignore[method-assign]
        # follows the device across resets and mode changes (#190)
        self.watch = DeviceWatch(app)
        self.canvas = device_paint.Canvas()
        self.paint_link: device_paint.PaintLink | None = None
        self.paint_timer = QtCore.QTimer(app)
        self.paint_timer.setInterval(1500)  # the device waits 5 s
        self.paint_timer.timeout.connect(self._paint_tick)

    # --- helpers ---------------------------------------------------------

    def _path(self, path: str, suffixes: tuple[str, ...]) -> Path:
        base = self.workspace.resolve()
        base.mkdir(parents=True, exist_ok=True)
        p = Path(path)
        p = (p if p.is_absolute() else base / p).resolve()
        if not p.is_relative_to(base):
            raise ActionError(
                f"Polku {path} on työhakemiston {base} ulkopuolella. "
                "Käytä suhteellista polkua."
            )
        if suffixes and p.suffix.lower() not in suffixes:
            raise ActionError(f"Tiedostopäätteen pitää olla {suffixes}")
        return p

    def _require_idle(self) -> None:
        if self.app.worker.isRunning():
            raise ActionError(
                "Pyyhkäisy on käynnissä. Odota tai käytä sweep_stop."
            )

    def _require_device(self) -> None:
        if not self.app.vna.connected():
            raise ActionError(
                "Laitetta ei ole kytketty. Käytä device_list_ports ja "
                "device_connect."
            )

    def _data(self) -> tuple[list[Datapoint], list[Datapoint]]:
        with self.app.dataLock:
            return self.app.data.s11[:], self.app.data.s21[:]

    def _start_sweep(self) -> Future:
        """Start a sweep; the future resolves when the worker finishes."""
        self._require_device()
        self._require_idle()
        if self.app.sweep.properties.mode == SweepMode.CONTINOUS:
            raise ActionError(
                "Jatkuva pyyhkäisy on päällä, se ei pääty itsestään. "
                "Aseta sweep_configure(mode='single') ensin."
            )
        fut: Future = Future()
        signals = self.app.worker.signals

        def finished() -> None:
            disconnect()
            if not fut.done():
                fut.set_result(True)

        def failed() -> None:
            disconnect()
            if not fut.done():
                fut.set_exception(
                    ActionError(
                        self.app.worker.error_message or "Pyyhkäisy epäonnistui"
                    )
                )

        def disconnect() -> None:
            for sig, slot in ((signals.finished, finished),
                              (signals.sweep_error, failed)):
                try:
                    sig.disconnect(slot)
                except (RuntimeError, TypeError):
                    pass

        signals.finished.connect(finished)
        signals.sweep_error.connect(failed)
        self.app.sweep_start()
        return fut

    # --- device ----------------------------------------------------------

    @action(
        "device_list_ports",
        risk=Risk.READ,
        category="device",
        gui=("Serial port control: Rescan",),
    )
    def device_list_ports(self) -> dict:
        """List VNA devices found on serial ports.

        Returns {ports: [{port, type}], connected: bool}. Scanning is
        skipped while a device is connected.
        """
        sc = self.app.serial_control
        if not self.app.vna.connected():
            sc.rescanSerialPort()
        ports = []
        for i in range(sc.inp_port.count()):
            iface = sc.inp_port.itemData(i)
            if iface is not None:
                ports.append({"port": iface.port, "type": iface.comment})
        return {"ports": ports, "connected": self.app.vna.connected()}

    @action(
        "device_connect",
        risk=Risk.ACT,
        category="device",
        gui=("Serial port control: Connect to device",),
        timeout=120,
    )
    def device_connect(self, port: str | None = None) -> Any:
        """Connect to a VNA. port is e.g. "COM5" or "/dev/ttyACM0"; leave
        empty when exactly one device is found.

        Saver reads the device's current range and runs one sweep after
        connecting; this waits for it. Returns device info and a data
        summary.
        """
        if self.app.vna.connected():
            return {"note": "Laite on jo kytketty", **self.device_info()}
        sc = self.app.serial_control
        sc.rescanSerialPort()
        combo = sc.inp_port
        found = [
            (i, combo.itemData(i))
            for i in range(combo.count())
            if combo.itemData(i) is not None
        ]
        if port:
            found = [(i, f) for i, f in found if f.port == port]
        if not found:
            raise ActionError(
                f"Laitetta ei löytynyt{' portista ' + port if port else ''}."
                " Tarkista kaapeli ja käytä device_list_ports."
            )
        if len(found) > 1:
            raise ActionError(
                "Useita laitteita: "
                + ", ".join(f.port for _, f in found)
                + ". Anna port."
            )
        combo.setCurrentIndex(found[0][0])
        # connect_device starts an initial sweep; listen before it starts
        fut: Future = Future()
        signals = self.app.worker.signals

        def done() -> None:
            signals.finished.disconnect(done)
            if not fut.done():
                fut.set_result(True)

        signals.finished.connect(done)
        self.last_error = ""
        sc.connect_device(purpose="NanoVNA-Saver MCP (device_connect)")
        if not self.app.vna.connected():
            signals.finished.disconnect(done)
            raise ActionError(
                f"Yhteys {found[0][1].port} epäonnistui. "
                f"{self.last_error}".strip()
            )
        if not self.app.worker.isRunning():
            signals.finished.disconnect(done)
            return self.device_info()
        return Pending(
            fut, lambda _: {**self.device_info(), **self.data_summary()}
        )

    @action(
        "device_disconnect",
        risk=Risk.ACT,
        category="device",
        gui=("Serial port control: Disconnect",),
    )
    def device_disconnect(self) -> dict:
        """Disconnect the VNA and release the serial port."""
        if self.app.worker.isRunning():
            self.app.worker.quit()
            self.app.worker.wait(10_000)
        self.app.serial_control.disconnect_device()
        return {"connected": self.app.vna.connected()}

    @action(
        "device_info",
        risk=Risk.READ,
        category="device",
        gui=("Device settings: Refresh",),
    )
    def device_info(self) -> dict:
        """Connected device: name, firmware version, features, data points,
        IF bandwidth, frequency limits and serial number."""
        vna = self.app.vna
        mcp = getattr(self.app, "mcp", None)
        ui = mcp.control.input_status() if mcp is not None else None
        if not vna.connected():
            return {"connected": False, "usb": self.watch.snapshot(),
                    "ui_control": ui}
        return {
            "usb": self.watch.snapshot(),
            "ui_control": ui,
            "connected": True,
            "name": vna.name,
            "firmware": str(vna.version),
            "hardware": str(vna.hardware_revision),
            "serial_number": vna.SN,
            "features": sorted(vna.get_features()),
            "datapoints": vna.datapoints,
            "valid_datapoints": sorted(vna.valid_datapoints),
            "bandwidth_hz": vna.bandwidth,
            "max_freq_hz": vna.sweep_max_freq_hz,
            "port": str(vna.serial.port),
        }

    def _our_firmware(self) -> bool:
        """True for the Missing Link firmware: `version` reports proto 1.x.
        Asked once per connection."""
        vna = self.app.vna
        cached = getattr(vna, "_mcp_our_firmware", None)
        if cached is None:
            try:
                lines = list(vna.exec_command("version"))
            except Exception:  # serial trouble: not provably ours
                return False
            cached = any(
                ln.lower().startswith("proto 1.") for ln in lines
            )
            vna._mcp_our_firmware = cached  # pylint: disable=protected-access
        return cached

    def _shell(self, command: str, risk: Risk) -> dict:
        try:
            cmd = shell_allowlist.check(command, risk)
        except shell_allowlist.ShellRefused as exc:
            raise ActionError(str(exc)) from exc
        return self._send(cmd)

    def _send(self, cmd: str) -> dict:
        """Send one already validated command to the firmware shell."""
        started = time.monotonic()
        lines = self._exec(cmd)
        output = "\n".join(lines)
        truncated = len(output) > MAX_SHELL_OUTPUT
        return {
            "command": cmd,
            "output": output[:MAX_SHELL_OUTPUT],
            "truncated": truncated,
            "error": any(ln.startswith("?") for ln in lines),
            "ms": round((time.monotonic() - started) * 1000),
        }

    def _exec(self, cmd: str) -> list[str]:
        """The answer lines to one already validated command."""
        self._require_device()
        self._require_idle()
        if not self._our_firmware():
            raise ActionError(
                "device_shell toimii vain Missing Linkin laiteohjelmistolla "
                "(version-vastauksessa 'proto 1.x'). Tämä laite ei ole sellainen."
            )
        try:
            return list(self.app.vna.exec_command(cmd))
        except OSError as exc:
            raise ActionError(
                f"Laite ei vastannut komentoon '{cmd}' ajoissa: {exc}"
            ) from exc

    # --- the device's own menus (litevna-openvna#128) ---------------------

    def _menu_state(self) -> dict:
        return device_menu.parse_state(self._exec("menu state"))

    @action(
        "menu_tree",
        risk=Risk.READ,
        category="device",
        gui=("MCP only: no Saver control (the device's own user interface)",),
        timeout=60.0,
    )
    def menu_tree(self) -> dict:
        """All menus of the device's own user interface:
        {menus: [{id, buttons: [{id, kind, label, needs_confirmation}]}]},
        the main menu first. kind: menu = opens the menu with the same id,
        action = does something, back = closes the menu. The ids are fixed;
        the labels may change. Use them with menu_open and menu_press.
        Needs the Missing Link firmware and no running sweep."""
        try:
            return {"menus": device_menu.parse_tree(self._exec("menu tree"))}
        except device_menu.MenuError as exc:
            raise ActionError(str(exc)) from exc

    @action(
        "menu_state",
        risk=Risk.READ,
        category="device",
        gui=("MCP only: no Saver control (the device's own user interface)",),
        timeout=30.0,
    )
    def menu_state(self) -> dict:
        """What the device's user interface shows now: {view, menu, button,
        from_pc}. view: closed (the chart), menu, screen (a full-screen
        view), text or number (an editor), usb (USB storage or charging).
        menu and button: the open menu and the highlighted button, null
        elsewhere. from_pc: the menus were loaded from a computer."""
        try:
            return self._menu_state()
        except device_menu.MenuError as exc:
            raise ActionError(str(exc)) from exc

    @action(
        "menu_open",
        risk=Risk.ACT,
        category="device",
        gui=("MCP only: no Saver control (the device's own user interface)",),
        timeout=30.0,
        ui_permission=True,
    )
    def menu_open(self, menu_id: str = "") -> dict:
        """Open a menu on the device's screen by its id from menu_tree, e.g.
        "sweep.cal"; an empty id closes the menus. Changes no setting.
        Returns the new state as menu_state does. Refused while a
        full-screen view is open on the device. Needs AI control and the
        separate UI-control permission, as device_input does."""
        try:
            cmd = device_menu.command("open", menu_id) if menu_id else "menu close"
            device_menu.check(self._exec(cmd))
            return self._menu_state()
        except device_menu.MenuError as exc:
            raise ActionError(str(exc)) from exc

    @action(
        "menu_press",
        risk=Risk.ACT,
        category="device",
        gui=("MCP only: no Saver control (the device's own user interface)",),
        timeout=60.0,
        ui_permission=True,
    )
    def menu_press(self, button_id: str) -> dict:
        """Press one button of the device's menus by its id from menu_tree;
        the same as selecting it on the device, so it can change and store
        a setting (language, theme, averages). Returns the state after it
        as menu_state does: with view screen, text or number something is
        waiting on the device (device_screenshot shows it, device_input
        answers it). A button that measures can keep the device busy for up to
        20 s: then the answer is {pressed, view: null, note}, and menu_state
        works a little later. Buttons with needs_confirmation are refused here: use
        menu_press_confirm. Needs AI control and the separate UI-control
        permission, as device_input does."""
        try:
            device_menu.check(self._exec(device_menu.command("press", button_id)))
        except device_menu.MenuError as exc:
            raise ActionError(str(exc)) from exc
        try:
            return self._menu_state()
        except (device_menu.MenuError, ActionError) as exc:
            # not an error of the press: the model must not press again
            return {
                "pressed": button_id,
                "view": None,
                "note": "Painike painettiin, mutta laite ei vielä kerro "
                f"tilaansa ({exc}). Älä paina uudelleen: kysy menu_state "
                "hetken päästä.",
            }

    @action(
        "menu_press_confirm",
        risk=Risk.PERSIST,
        category="device",
        gui=("MCP only: no Saver control (the device's own user interface)",),
        confirm=_confirm_menu,
        timeout=60.0,
        ui_permission=True,
    )
    def menu_press_confirm(self, button_id: str) -> dict:
        """Press a button that menu_tree marks needs_confirmation (restart,
        boot menu, USB mode, manual calibration ...). The user confirms
        every call. The device may restart or its serial port may go away,
        and then only a human at the device can bring it back: check with
        device_info. Returns {pressed}. Needs AI control and the separate
        UI-control permission too."""
        try:
            device_menu.check(
                self._exec(device_menu.command("press", button_id, True))
            )
        except device_menu.MenuError as exc:
            raise ActionError(str(exc)) from exc
        return {"pressed": button_id}

    @action(
        "device_shell",
        risk=Risk.READ,
        category="device",
        gui=("MCP only: no Saver control (firmware diagnostics)",),
        timeout=60.0,
    )
    def device_shell(self, command: str) -> dict:
        """Run one READ-only diagnostic command of the device firmware
        (e.g. "version", "info", "sweep-stats", "sd stats", "cal why",
        "msc log", "usb status", "sweep") and return {command, output,
        truncated, error, ms}. Only commands on a fixed allowlist work;
        anything else is refused. Needs the Missing Link firmware and no
        running sweep. Commands that change state are in device_shell_act
        and device_shell_persist."""
        return self._shell(command, Risk.READ)

    @action(
        "device_shell_act",
        risk=Risk.ACT,
        category="device",
        gui=("MCP only: no Saver control (firmware commands)",),
        timeout=60.0,
    )
    def device_shell_act(self, command: str) -> dict:
        """Run one allowlisted firmware command that changes the running
        session only (lost at reset): "sweep <start> <stop> [points]",
        "sweep-avg <1-16>", "sweep-settle <us>", "ref on|off", "s21
        on|off|norm", "power [lo] <0-3>", "cal off", "recall <0-4>".
        Button, touch and wheel events are NOT here: use device_input.
        Returns {command, output, truncated, error, ms}. Needs AI control
        allowed, the Missing Link firmware and no running sweep."""
        return self._shell(command, Risk.ACT)

    @action(
        "device_input",
        risk=Risk.ACT,
        category="device",
        gui=("MCP only: no Saver control (the device's own user interface)",),
        timeout=30.0,
        ui_permission=True,
    )
    def device_input(self, command: str) -> dict:
        """Send ONE input event to the device's own user interface:
        "input key <hex> <hex> up|down" (HID usage and modifiers, e.g.
        "input key 28 00 down" then "... up" is SELECT, 4f = RIGHT, 50 =
        LEFT), "input ptr <x> <y> down|up|move" (touch, screen 480x320),
        "input wheel <n>". WARNING: the device menu can do everything the
        buttons can, including DFU mode, saving a calibration and
        switching the USB mode; Storage removes the device's COM port, so
        Saver loses the device and only a human at the device can bring
        it back. Needs AI control allowed AND the separate UI-control
        permission the user grants for this device connection (it ends
        when the connection changes or STOP is pressed). Returns
        {command, output, truncated, error, ms}."""
        try:
            cmd = shell_allowlist.check_input(command)
        except shell_allowlist.ShellRefused as exc:
            raise ActionError(str(exc)) from exc
        return self._send(cmd)

    @action(
        "device_shell_persist",
        risk=Risk.PERSIST,
        category="device",
        gui=("MCP only: no Saver control (firmware commands)",),
        confirm=_confirm_shell,
        timeout=60.0,
    )
    def device_shell_persist(self, command: str) -> dict:
        """Run one allowlisted firmware command that writes to the device
        flash or SD card: "save <0-4>" (overwrites a calibration slot),
        "meas save" (.s1p to the SD card), "meas antenna|test|operator|note
        <text>". The user confirms every call. Returns {command, output,
        truncated, error, ms}."""
        return self._shell(command, Risk.PERSIST)

    @action(
        "device_wait",
        risk=Risk.READ,
        category="device",
        gui=("Serial port control: Connect to device (by hand after a reset)",),
        timeout=MAX_WAIT_S + 30,
    )
    def device_wait(
        self,
        state: Literal[
            "app", "loader", "vendor_bl", "storage", "rom_dfu", "gone"
        ] = "app",
        timeout_s: float = 60,
        expect_change: bool = False,
    ) -> Pending:
        """Wait until the LiteVNA is in `state` and return the state seen.

        States (seen from USB): app = firmware running (serial port),
        vendor_bl = dark-screen update mode, storage = USB Storage mode (no
        serial port), rom_dfu = chip ROM DFU, loader = boot menu (not on
        USB yet), gone = not on USB. Use after anything that restarts the
        device: Saver reconnects by itself when the device is back in
        app, and "app" returns only when it is connected again and idle,
        so sweep_run works right after. Right after a command that
        restarts the device (reset, flash) pass expect_change=true: the
        device is still up for a moment, and the wait must first see it
        leave. timeout_s max 300. On timeout the result has "timeout":
        true and the state that was seen."""
        return Pending(self.watch.wait(state, timeout_s, expect_change))

    @action(
        "device_set_datapoints",
        risk=Risk.ACT,
        category="device",
        gui=(
            "Device settings: Datapoints",
            "Device settings: Custom points",
        ),
    )
    def device_set_datapoints(self, points: int) -> dict:
        """Set points per segment (e.g. 101, 201, 401). Total points of a
        sweep is points * segments."""
        self._require_device()
        self._require_idle()
        vna = self.app.vna
        if "Customizable data points" not in vna.get_features():
            raise ActionError("Laite ei tue pistemäärän muuttamista")
        if not vna.sweep_points_min <= points <= vna.sweep_points_max:
            raise ActionError(
                f"Pistemäärä {vna.sweep_points_min}..{vna.sweep_points_max}"
            )
        vna.datapoints = points
        self.app.sweep.set_points(points)
        self.app.sweep_control.update_step_size()
        return self.sweep_get()

    @action(
        "device_set_bandwidth",
        risk=Risk.ACT,
        category="device",
        gui=("Device settings: Bandwidth",),
    )
    def device_set_bandwidth(self, bandwidth_hz: int) -> dict:
        """Set the IF bandwidth in Hz. Lower is less noisy but slower.
        device_info lists the allowed values under features."""
        self._require_device()
        self._require_idle()
        vna = self.app.vna
        if "Bandwidth" not in vna.get_features():
            raise ActionError("Laite ei tue kaistanleveyden muuttamista")
        allowed = vna.get_bandwidths()
        if bandwidth_hz not in allowed:
            raise ActionError(f"Sallitut arvot: {allowed}")
        vna.set_bandwidth(bandwidth_hz)
        return {"bandwidth_hz": vna.bandwidth}

    @action(
        "device_set_validation",
        risk=Risk.ACT,
        category="device",
        gui=("Device settings: Validate received data",),
    )
    def device_set_validation(self, enabled: bool) -> dict:
        """Reject implausible values (|S| > 9.5) from the device and
        re-read them. Off by default."""
        self.app.vna.validateInput = enabled
        return {"validation": enabled}

    @action(
        "device_screenshot",
        risk=Risk.READ,
        category="device",
        gui=("Device settings: Screenshot",),
    )
    def device_screenshot(self) -> PngImage:
        """Screenshot of the device's own display as PNG."""
        self._require_device()
        self._require_idle()
        if "Screenshots" not in self.app.vna.get_features():
            raise ActionError("Laite ei tue kuvakaappausta")
        pixmap = self.app.vna.getScreenshot()
        return PngImage(_pixmap_png(pixmap), "device screen")

    # --- drawing on the device's screen (litevna-openvna#127) --------------

    def _paint(self, draw: Callable[[], None] | None = None) -> dict:
        """Draws on the canvas, and on the device if the picture is shown."""
        link = self.paint_link
        if draw is not None:
            try:
                draw()
            except device_paint.PaintError as exc:
                raise ActionError(str(exc)) from exc
        if link is not None and link.on:
            try:
                link.show(self.canvas.px)
            except device_paint.PaintError:
                pass  # the device has ended it: link.why, in the answer
            except OSError as exc:
                link.stop(f"Laite ei vastaa: {exc}")
        on = link is not None and link.on
        return {"on_device": on, "why": "" if on or link is None else link.why}

    def _paint_tick(self) -> None:
        link = self.paint_link
        if link is not None and link.on:
            mcp = getattr(self.app, "mcp", None)
            if mcp is not None and not mcp.control.allowed:
                link.stop("AI-ohjaus on pois.")
            else:
                link.keep()
        if link is None or not link.on:
            self.paint_timer.stop()

    @action(
        "paint_show",
        risk=Risk.ACT,
        category="paint",
        gui=("MCP only: no Saver control (the device's own user interface)",),
        timeout=60.0,
    )
    def paint_show(self, on: bool = True) -> dict:
        """Show the canvas of the paint_* tools on the connected device's
        whole screen, and draw every later change there too. The canvas is
        480 x 320, black at first, and is kept when it is not shown: draw
        first and show it then, or the other way round. on=false gives the
        device its own view back; so do a press on the device, a sweep and
        every other command to the device. Nothing is stored on the device.
        Returns {on_device, why}; why tells what ended it. Needs the
        Missing Link firmware and no running sweep."""
        link = self.paint_link
        if not on:
            if link is not None:
                link.stop()
            return self._paint()
        if link is None or not link.on:
            self._require_device()
            self._require_idle()
            if not self._our_firmware():
                raise ActionError(
                    "Piirto laitteelle toimii vain Missing Linkin "
                    "laiteohjelmistolla."
                )
            link = device_paint.PaintLink(self.app.vna.serial)
            try:
                link.start()
            except device_paint.PaintError as exc:
                raise ActionError(str(exc)) from exc
            except OSError as exc:
                raise ActionError(f"Laite ei vastaa: {exc}") from exc
            self.paint_link = link
            self.paint_timer.start()
        return self._paint()

    @action(
        "paint_line",
        risk=Risk.ACT,
        category="paint",
        gui=("MCP only: no Saver control (the device's own user interface)",),
        timeout=60.0,
    )
    def paint_line(  # pylint: disable=too-many-arguments
        self, x1: int, y1: int, x2: int, y2: int,
        colour: str = "#FFFFFF", size: int = 1,
    ) -> dict:
        """Draw a line on the 480 x 320 canvas from x1, y1 to x2, y2 (both
        ends included; 0, 0 is the top left corner). size: 1-16 pixels.
        colour: "#RRGGBB"; the panel shows the top 6 bits of each. Returns
        {on_device, why} as paint_show does."""
        return self._paint(lambda: self.canvas.line(
            x1, y1, x2, y2, device_paint.colour(colour), size))

    @action(
        "paint_rect",
        risk=Risk.ACT,
        category="paint",
        gui=("MCP only: no Saver control (the device's own user interface)",),
        timeout=60.0,
    )
    def paint_rect(  # pylint: disable=too-many-arguments
        self, x: int, y: int, width: int, height: int,
        colour: str = "#FFFFFF", line: int = 0,
    ) -> dict:
        """Draw a rectangle on the canvas with its top left corner at x, y.
        line 0 fills it; 1 or more draws only its edges, that many pixels
        wide. 0, 0, 480, 320 clears the whole canvas to the colour. Returns
        {on_device, why} as paint_show does."""
        return self._paint(lambda: self.canvas.rect(
            x, y, width, height, device_paint.colour(colour), max(line, 0)))

    @action(
        "paint_fill",
        risk=Risk.ACT,
        category="paint",
        gui=("MCP only: no Saver control (the device's own user interface)",),
        timeout=60.0,
    )
    def paint_fill(self, x: int, y: int, colour: str) -> dict:
        """Fill the area of one colour around the point x, y of the canvas
        with the colour ("#RRGGBB"), as a paint program does. Returns
        {on_device, why} as paint_show does."""
        return self._paint(
            lambda: self.canvas.fill(x, y, device_paint.colour(colour)))

    @action(
        "paint_text",
        risk=Risk.ACT,
        category="paint",
        gui=("MCP only: no Saver control (the device's own user interface)",),
        timeout=60.0,
    )
    def paint_text(  # pylint: disable=too-many-arguments
        self, x: int, y: int, text: str, colour: str = "#FFFFFF",
        size: int = 16, bold: bool = False,
    ) -> dict:
        """Write one line of text on the canvas, its top left corner at x, y.
        size: the height of a line, 8-160 pixels. The font is the
        computer's, not the device's own: the width of a text on the real
        user interface is different. Returns {on_device, why, width,
        height}, the size of the text in pixels."""
        if not text.strip() or len(text) > 200 or not text.isprintable():
            raise ActionError("Teksti: yksi rivi, 1-200 merkkiä.")
        if not 8 <= size <= 160:
            raise ActionError("Tekstin koko on 8-160.")
        font = QtGui.QFont("Sans Serif")
        font.setPixelSize(max(6, round(size * 0.8)))
        font.setBold(bold)
        fm = QtGui.QFontMetrics(font)
        width, height = max(1, fm.horizontalAdvance(text)), max(1, fm.height())
        img = QtGui.QImage(min(width, 4096), height,
                           QtGui.QImage.Format.Format_RGBA8888)
        img.fill(0)
        painter = QtGui.QPainter(img)
        painter.setFont(font)
        painter.setPen(QtGui.QColor("white"))
        painter.drawText(0, fm.ascent(), text)
        painter.end()

        def draw() -> None:
            alpha = _rgba(img)[..., 3]
            rgb = np.empty((*alpha.shape, 3), np.uint8)
            rgb[:] = device_paint.colour(colour)
            self.canvas.blend(x, y, rgb, alpha)

        return {**self._paint(draw), "width": width, "height": height}

    @action(
        "paint_image",
        risk=Risk.ACT,
        category="paint",
        gui=("MCP only: no Saver control (the device's own user interface)",),
        timeout=60.0,
    )
    def paint_image(  # pylint: disable=too-many-arguments
        self, path: str, x: int = 0, y: int = 0,
        width: int = 0, height: int = 0,
    ) -> dict:
        """Draw a picture file (.png, .bmp, .jpg) of the workspace on the
        canvas, its top left corner at x, y. width and height: the size on
        the canvas; one of them 0 keeps the proportions, both 0 the
        picture's own size. Transparent parts are not drawn. Returns
        {on_device, why, width, height}."""
        file = self._path(path, (".png", ".bmp", ".jpg", ".jpeg"))
        reader = QtGui.QImageReader(str(file))
        own = reader.size()
        if not own.isValid() or own.width() * own.height() > 50_000_000:
            raise ActionError(f"Kuvaa {file.name} ei voi avata.")
        w, h = width, height
        if w <= 0 and h <= 0:
            w, h = own.width(), own.height()
        elif w <= 0:
            w = max(1, round(own.width() * h / own.height()))
        elif h <= 0:
            h = max(1, round(own.height() * w / own.width()))
        if max(w, h) > 4096:
            raise ActionError("Kuva on liian suuri: anna width tai height.")
        img = reader.read()
        if img.isNull():
            raise ActionError(f"Kuvaa {file.name} ei voi avata.")
        if (w, h) != (img.width(), img.height()):
            img = img.scaled(
                w, h, QtCore.Qt.AspectRatioMode.IgnoreAspectRatio,
                QtCore.Qt.TransformationMode.SmoothTransformation)
        px = _rgba(img)
        out = self._paint(
            lambda: self.canvas.blend(x, y, px[..., :3], px[..., 3]))
        return {**out, "width": w, "height": h}

    @action(
        "paint_screenshot",
        risk=Risk.READ,
        category="paint",
        gui=("MCP only: no Saver control (the device's own user interface)",),
        timeout=60.0,
    )
    def paint_screenshot(self) -> PngImage:
        """The canvas of the paint_* tools as PNG. While it is shown on the
        device, the picture is read back from the device's screen instead,
        and the text after it tells how many pixels differ from the canvas.
        (device_screenshot would end the drawing.)"""
        link, px, note = self.paint_link, self.canvas.px, "canvas"
        if link is not None and link.on:
            try:
                px = link.check()
            except (device_paint.PaintError, OSError) as exc:
                raise ActionError(str(exc)) from exc
            wrong = device_paint.differences(self.canvas.px, px)
            note = f"device screen, {wrong} pixels differ from the canvas"
        img = QtGui.QImage(
            px.tobytes(), device_paint.W, device_paint.H,
            3 * device_paint.W, QtGui.QImage.Format.Format_RGB888)
        return PngImage(_pixmap_png(img), "canvas", note)

    # --- sweep -----------------------------------------------------------

    @action("sweep_get", risk=Risk.READ, category="sweep",
            gui=("Sweep control: Start/Stop/Center/Span/Segments",))
    def sweep_get(self) -> dict:
        """Current sweep settings: range in Hz, segments, points per
        segment, mode, averaging, logarithmic, name and whether a sweep
        is running."""
        s = self.app.sweep
        return {
            "start_hz": s.start,
            "stop_hz": s.end,
            "center_hz": round((s.start + s.end) / 2),
            "span_hz": s.span,
            "segments": s.segments,
            "points_per_segment": s.points,
            "total_points": s.points * s.segments,
            "step_hz": s.stepsize,
            "mode": s.properties.mode.name.lower(),
            "averages": s.properties.averages[0],
            "truncates": s.properties.averages[1],
            "logarithmic": s.properties.logarithmic,
            "name": s.properties.name,
            "running": self.app.worker.isRunning(),
            "attenuator_db": self.app.s21att,
        }

    @action(
        "sweep_configure",
        risk=Risk.ACT,
        category="sweep",
        gui=(
            "Sweep control: Start/Stop/Center/Span/Segments",
            "Sweep settings: Single/Continuous/Averaged sweep",
            "Sweep settings: Averages",
            "Sweep settings: Logarithmic sweep",
            "Sweep settings: Sweep name",
        ),
    )
    def sweep_configure(
        self,
        start_hz: int | None = None,
        stop_hz: int | None = None,
        center_hz: int | None = None,
        span_hz: int | None = None,
        segments: int | None = None,
        mode: Literal["single", "continuous", "average"] | None = None,
        averages: int | None = None,
        truncates: int | None = None,
        logarithmic: bool | None = None,
        name: str | None = None,
    ) -> dict:
        """Change sweep settings; only the given fields change.

        Give either start_hz/stop_hz or center_hz/span_hz (Hz). More
        segments give more points (points_per_segment * segments).
        mode "average" sweeps `averages` times and drops `truncates`
        outliers. Use mode "single" for sweep_run. Returns the settings.
        """
        self._require_idle()
        sc = self.app.sweep_control
        if (start_hz or stop_hz) and (center_hz or span_hz):
            raise ActionError("Anna joko start/stop tai center/span")
        new_start = start_hz if start_hz is not None else sc.get_start()
        new_stop = stop_hz if stop_hz is not None else sc.get_end()
        if center_hz is not None or span_hz is not None:
            c = center_hz if center_hz is not None else sc.get_center()
            sp = span_hz if span_hz is not None else sc.get_span()
            new_start, new_stop = round(c - sp / 2), round(c + sp / 2)
        if new_start < 1 or new_stop <= new_start:
            raise ActionError("Alkutaajuuden pitää olla > 0 ja < lopputaajuus")
        max_freq = self.app.vna.sweep_max_freq_hz
        if self.app.vna.connected() and max_freq and new_stop > max_freq:
            raise ActionError(f"Laitteen yläraja on {int(max_freq)} Hz")
        if segments is not None and not 1 <= segments <= 1000:
            raise ActionError("segments 1..1000")
        sc.set_start(new_start)
        sc.set_end(new_stop)
        if segments is not None:
            sc.set_segments(segments)
        sc.update_center_span()
        sweep = self.app.sweep
        if mode is not None:
            sweep.set_mode(
                {
                    "single": SweepMode.SINGLE,
                    "continuous": SweepMode.CONTINOUS,
                    "average": SweepMode.AVERAGE,
                }[mode]
            )
        if averages is not None or truncates is not None:
            amount = averages or sweep.properties.averages[0]
            trunc = (
                truncates
                if truncates is not None
                else sweep.properties.averages[1]
            )
            if amount < 1 or trunc < 0 or trunc >= amount:
                raise ActionError("averages >= 1 ja 0 <= truncates < averages")
            sweep.set_averages(amount, trunc)
        if logarithmic is not None:
            sweep.set_logarithmic(logarithmic)
        if name is not None:
            self.app.windows["sweep_settings"].update_title(name)
        return self.sweep_get()

    @action("band_list", risk=Risk.READ, category="sweep",
            gui=("Sweep settings: Band list",))
    def band_list(self) -> list[dict]:
        """Frequency bands defined in Saver (name, start_hz, stop_hz)."""
        return [
            {"name": name, "start_hz": int(start), "stop_hz": int(stop)}
            for name, start, stop in self.app.bands.bands
        ]

    @action("sweep_set_band", risk=Risk.ACT, category="sweep",
            gui=("Sweep settings: Set band sweep",))
    def sweep_set_band(self, band: str, padding_percent: int = 0) -> dict:
        """Set the sweep range to a band from band_list, optionally widened
        by padding_percent of the span on both sides."""
        for name, start, stop in self.app.bands.bands:
            if name.lower() == band.lower():
                start, stop = int(start), int(stop)
                pad = round((stop - start) * padding_percent / 100)
                return self.sweep_configure(
                    start_hz=max(1, start - pad), stop_hz=stop + pad
                )
        raise ActionError(f"Kaistaa {band} ei ole. Katso band_list.")

    @action("sweep_set_attenuator", risk=Risk.ACT, category="sweep",
            gui=("Sweep settings: S21 attenuator",))
    def sweep_set_attenuator(self, db: float) -> dict:
        """Attenuator in dB connected before port 2; S21 is corrected by
        this amount. 0 = none."""
        if db < 0:
            raise ActionError("Vaimennus annetaan positiivisena dB-arvona")
        self.app.s21att = db
        return {"attenuator_db": db}

    @action(
        "sweep_run",
        risk=Risk.ACT,
        category="sweep",
        gui=("Sweep control: Sweep",),
        timeout=600,
    )
    def sweep_run(self) -> Pending:
        """Run one sweep with the current settings and wait until it is
        done. Returns a summary of the result (data_summary). In it
        min_gain/max_gain are the extremes of the WHOLE sweep, not the
        value at any given frequency: to read S11/S21 at one frequency
        use data_at(freq_hz, parameter="s21") (the sweep must cover it). Full data:
        data_points or the saver://sweep resources."""
        return Pending(self._start_sweep(), lambda _: self.data_summary())

    @action("sweep_stop", risk=Risk.ACT, category="sweep",
            gui=("Sweep control: Stop",))
    def sweep_stop(self) -> dict:
        """Stop a running sweep (also a segmented sweep)."""
        win = self.app.windows["custom_sweep"]
        if getattr(win, "sweep_active", False):
            # stops the frame loop too; frames done so far are kept
            win.request_stop()
        self.app.worker.quit()
        return {"running": self.app.worker.isRunning()}

    @action(
        "sweep_segmented",
        risk=Risk.ACT,
        category="sweep",
        gui=("Segmented Sweep: Sweep",),
        timeout=3600,
    )
    def sweep_segmented(
        self, name: str, start_hz: int, stop_hz: int, step_hz: int
    ) -> Pending:
        """Long high-resolution sweep in frames (the Segmented Sweep
        window): points start_hz + k*step_hz up to stop_hz (rounded down to
        the grid), each frame measured with its own point count so the
        spacing is exactly step_hz. Files in segmented_sweeps/<time>_<name>/:
        points.csv (frequency, VSWR), settings.csv, sweep.s1p and sweep.s2p
        (full range). The full range is also the current data, so
        data_summary, data_points, data_at and the saver://sweep resources
        see all of it. Returns status (valmis/pysäytetty), point counts,
        step, calibration note, folder and files. sweep_stop stops it and
        keeps the frames done. Refused in continuous mode. Can take long."""
        self._require_device()
        self._require_idle()
        if not name.strip():
            raise ActionError("Anna pyyhkäisylle nimi")
        if stop_hz <= start_hz or step_hz <= 0:
            raise ActionError("start < stop ja step > 0")
        if self.app.sweep.properties.mode == SweepMode.CONTINOUS:
            raise ActionError(
                "Jatkuva pyyhkäisy on päällä, eikä kehys silloin pääty. "
                "Aseta sweep_configure(mode='single') ensin."
            )
        win = self.app.windows["custom_sweep"]
        win.name_input.setText(name)
        # units first: a value typed while the unit is still MHz or GHz is a
        # plan of billions of points (and the window re-plans on every edit)
        for combo in (win.start_unit, win.stop_unit, win.resolution_unit):
            combo.setCurrentText("Hz")
        for edit, value in ((win.start_input, start_hz),
                            (win.stop_input, stop_hz)):
            edit.setText(str(value))
        win.resolution_input.setMaximum(max(win.resolution_input.maximum(),
                                            step_hz))
        win.resolution_input.setValue(step_hz)
        fut: Future = Future()

        def ended(result: dict) -> None:
            try:
                win.segmented_finished.disconnect(ended)
            except (RuntimeError, TypeError):
                pass
            if fut.done():
                return
            if result.get("status") == "virhe":
                fut.set_exception(ActionError(
                    f"Segmentoitu pyyhkäisy keskeytyi: {result.get('error')} "
                    f"(kehyksiä {result.get('frames_done')}/"
                    f"{result.get('frames')}, mitatut pisteet tallessa: "
                    f"{result.get('log_dir')})"
                ))
            else:
                fut.set_result(result)

        win.segmented_finished.connect(ended)
        error = win.begin(name)
        if error:
            win.segmented_finished.disconnect(ended)
            raise ActionError(error)
        return Pending(fut, lambda result: result)

    # --- data ------------------------------------------------------------

    @action("data_summary", risk=Risk.READ, category="data",
            gui=("Main window: S11/S21 statistics",))
    def data_summary(self) -> dict:
        """Summary of the current sweep data: range, points, S11 minimum
        VSWR (frequency, return loss, impedance), ranges with VSWR <= 2
        and <= 1.5 (each with bandwidth_hz), series resonances (X = 0),
        and S21 min/max gain with the -3 dB band (s21.minus_3db): the
        contiguous region around the maximum, edges linearly
        interpolated to the -3 dB crossing, with bandwidth_hz and
        center_hz = sqrt(start_hz * stop_hz) (geometric mean). If the
        band reaches the sweep end, open_low/open_high is true and that
        edge (and bandwidth_hz, center_hz) is null: widen the sweep.
        min_gain/max_gain are the extremes of the whole sweep, not values
        at a given frequency: for one frequency use
        data_at(freq_hz, parameter="s21"|"s11")."""
        s11, s21 = self._data()
        out: dict[str, Any] = {
            "source": self.app.sweepSource,
            "points": len(s11),
        }
        if s11:
            best = min(s11, key=lambda d: d.vswr)
            out["start_hz"] = s11[0].freq
            out["stop_hz"] = s11[-1].freq
            out["s11"] = {
                "min_vswr": _point(best, "s11"),
                "vswr_le_2": _ranges_below(s11, 2.0),
                "vswr_le_1_5": _ranges_below(s11, 1.5),
                "resonances": _resonances(s11),
            }
        if s21 and any(d.re or d.im for d in s21):
            lo = min(s21, key=lambda d: d.gain)
            hi = max(s21, key=lambda d: d.gain)
            out["s21"] = {
                "min_gain": _point(lo, "s21"),
                "max_gain": _point(hi, "s21"),
                "minus_3db": _minus_3db_band(s21),
            }
        out["calibrated"] = bool(self.app.calibration.isCalculated)
        if self.app.ref_data.s11:
            out["reference"] = self.app.referenceSource
        return out

    @action("data_points", risk=Risk.READ, category="data",
            gui=("Charts: all S11/S21 chart values",))
    def data_points(
        self,
        parameter: Literal["s11", "s21"] = "s11",
        start_hz: int | None = None,
        stop_hz: int | None = None,
        max_points: int = 101,
    ) -> dict:
        """Measured points of the current sweep. Each point has freq_hz,
        db, phase_deg, re, im and for S11 also vswr, return_loss_db,
        r_ohm, x_ohm. Points are evenly decimated to max_points (<= 1001);
        narrow with start_hz/stop_hz for detail. Full data:
        saver://sweep/latest.s2p."""
        s11, s21 = self._data()
        data = s11 if parameter == "s11" else s21
        if start_hz is not None:
            data = [d for d in data if d.freq >= start_hz]
        if stop_hz is not None:
            data = [d for d in data if d.freq <= stop_hz]
        max_points = max(2, min(max_points, 1001))
        total = len(data)
        if total > max_points:
            step = (total - 1) / (max_points - 1)
            data = [data[round(i * step)] for i in range(max_points)]
        return {
            "parameter": parameter,
            "total_points": total,
            "returned": len(data),
            "points": [_point(d, parameter) for d in data],
        }

    @action("data_at", risk=Risk.READ, category="data",
            gui=("Marker: values at marker frequency",))
    def data_at(
        self,
        freq_hz: int,
        parameter: Literal["s11", "s21", "both"] = "both",
    ) -> dict:
        """Value at ONE frequency, interpolated between the two measured
        points around freq_hz (dB and phase), so it does not depend on
        where the sweep points happen to fall. Errors if freq_hz is
        outside the sweep: sweep a range that contains it first. Each
        value has interpolated (false if a point is exactly there) and
        step_hz, the spacing of the points used: if the curve changes a
        lot over one step (filter edge, resonance) narrow the sweep
        around freq_hz for a more exact value. Use parameter="s21" for
        filter gain/attenuation (its "db" is the gain) and "s11" for
        reflection; "both" returns S21 first, then S11. The min_gain /
        max_gain of sweep_run and data_summary are whole-sweep extremes,
        not this."""
        s11, s21 = self._data()
        if not s11:
            raise ActionError("Ei mittausdataa. Aja sweep_run ensin.")
        out: dict[str, Any] = {}
        if parameter in ("s21", "both"):
            if s21:
                out["s21"] = self._value_at(s21, freq_hz, "s21")
            elif parameter == "s21":
                raise ActionError("Ei S21-dataa tässä pyyhkäisyssä.")
        if parameter in ("s11", "both"):
            out["s11"] = self._value_at(s11, freq_hz, "s11")
        return out

    @staticmethod
    def _value_at(data: list[Datapoint], freq_hz: float, parameter: str) -> dict:
        dp, step, interpolated = _interp_point(data, freq_hz)
        out = _point(dp, parameter)
        out["interpolated"] = interpolated
        out["step_hz"] = step
        return out

    @action("reference_set", risk=Risk.ACT, category="data",
            gui=("Reference sweep: Set current as reference",))
    def reference_set(self) -> dict:
        """Store the current sweep as the reference trace (shown in the
        charts for comparison)."""
        if not self.app.data.s11:
            raise ActionError("Ei mittausdataa")
        self.app.setReference()
        return {"reference": self.app.referenceSource}

    @action("reference_reset", risk=Risk.ACT, category="data",
            gui=("Reference sweep: Reset reference",))
    def reference_reset(self) -> dict:
        """Remove the reference trace."""
        self.app.resetReference()
        return {"reference": None}

    # --- markers ---------------------------------------------------------

    @action("marker_list", risk=Risk.READ, category="markers",
            gui=("Markers: marker values",))
    def marker_list(self) -> list[dict]:
        """Markers with their frequency and the S11/S21 values there."""
        s11, s21 = self._data()
        out = []
        for i, m in enumerate(self.app.markers):
            item: dict[str, Any] = {
                "index": i,
                "name": m.name,
                "freq_hz": getattr(m, "freq", None),
            }
            if 0 <= m.location < len(s11):
                # The data point the marker sits on; Marker.freq can lag
                # behind it (it reported the initial position after
                # marker_set).
                item["freq_hz"] = s11[m.location].freq
                item["s11"] = _point(s11[m.location], "s11")
                if m.location < len(s21):
                    item["s21"] = _point(s21[m.location], "s21")
            out.append(item)
        return out

    @action("marker_set", risk=Risk.ACT, category="markers",
            gui=("Markers: frequency input",))
    def marker_set(self, index: int, freq_hz: int) -> list[dict]:
        """Move marker number `index` (0-based, see marker_list) to
        freq_hz."""
        if not 0 <= index < len(self.app.markers):
            raise ActionError(f"Markkereita on {len(self.app.markers)}")
        self.app.markers[index].setFrequency(str(freq_hz))
        return self.marker_list()

    @action("marker_add", risk=Risk.ACT, category="markers",
            gui=("Display settings: Add marker",))
    def marker_add(self) -> list[dict]:
        """Add a marker (placed in the middle of the data until moved
        with marker_set). Returns all markers."""
        self.app.windows["setup"].addMarker()
        return self.marker_list()

    @action("marker_remove", risk=Risk.ACT, category="markers",
            gui=("Display settings: Remove marker",))
    def marker_remove(self) -> list[dict]:
        """Remove the last marker (at least one always remains)."""
        self.app.windows["setup"].removeMarker()
        return self.marker_list()

    # --- analysis --------------------------------------------------------

    @action("analysis_list", risk=Risk.READ, category="analysis",
            gui=("Analysis: Analysis type",))
    def analysis_list(self) -> list[str]:
        """Names of the analyses available for analysis_run."""
        combo = self.app.windows["analysis"].analysis_list
        return [combo.itemText(i) for i in range(combo.count())]

    @action("analysis_run", risk=Risk.READ, category="analysis",
            gui=("Analysis: Run analysis",))
    def analysis_run(self, analysis: str) -> dict:
        """Run a Saver analysis (filter -3 dB points, peak search, VSWR,
        resonance, EFHW, MagLoop) on the current data. Returns the result
        lines as text."""
        win = self.app.windows["analysis"]
        combo = win.analysis_list
        idx = next(
            (
                i
                for i in range(combo.count())
                if combo.itemText(i).lower() == analysis.lower()
            ),
            -1,
        )
        if idx < 0:
            raise ActionError(
                f"Tuntematon analyysi. Vaihtoehdot: {self.analysis_list()}"
            )
        if not self.app.data.s11:
            raise ActionError("Ei mittausdataa. Aja sweep_run ensin.")
        combo.setCurrentIndex(idx)
        win.runAnalysis()
        labels = win.analysis.widget().findChildren(QtWidgets.QLabel)
        lines = [lbl.text() for lbl in labels if lbl.text().strip()]
        return {"analysis": combo.itemText(idx), "result": lines}

    @action("tdr_result", risk=Risk.READ, category="analysis",
            gui=("Main window: Time Domain Reflectometry",))
    def tdr_result(self) -> dict:
        """Time-domain reflectometry of S11: estimated cable length to the
        strongest reflection. Set the velocity factor in the TDR window."""
        win = self.app.windows["tdr"]
        win.updateTDR()
        return {
            "cable_length": win.tdr_result_label.text(),
            "velocity_factor": win.tdr_velocity_input.text(),
        }

    # --- charts ----------------------------------------------------------

    def _charts(self) -> dict[str, Any]:
        charts = {
            f"{group}.{key}": chart
            for group, items in self.app.charts.items()
            for key, chart in items.items()
        }
        charts["tdr"] = self.app.tdr_chart
        return charts

    @action("chart_list", risk=Risk.READ, category="charts",
            gui=("Display setup: chart selection",))
    def chart_list(self) -> list[dict]:
        """Charts that chart_image can render (id and title)."""
        return [
            {"id": key, "title": chart.name}
            for key, chart in self._charts().items()
        ]

    @action("chart_image", risk=Risk.READ, category="charts",
            gui=("Charts: view",))
    def chart_image(
        self, chart: str = "s11.smith", width: int = 800, height: int = 600
    ) -> PngImage:
        """Render a chart of the current data as PNG, e.g. "s11.smith",
        "s11.vswr", "s21.log_mag", "tdr". See chart_list."""
        charts = self._charts()
        if chart not in charts:
            raise ActionError(f"Tuntematon kaavio. Vaihtoehdot: {list(charts)}")
        widget = charts[chart]
        width = max(200, min(width, 2000))
        height = max(200, min(height, 2000))
        if widget.isVisible():
            pixmap = widget.grab()
        else:
            widget.resize(width, height)
            pixmap = widget.grab()
        return PngImage(_pixmap_png(pixmap), widget.name)

    # --- files -----------------------------------------------------------

    @action("file_list", risk=Risk.READ, category="files",
            gui=("Files: file dialogs",))
    def file_list(self) -> dict:
        """Files in the MCP work folder (Touchstone and calibration files
        can only be read from and written to this folder)."""
        base = self.workspace.resolve()
        base.mkdir(parents=True, exist_ok=True)
        files = sorted(
            str(p.relative_to(base))
            for p in base.rglob("*")
            if p.is_file() and p.suffix.lower() in {".s1p", ".s2p", ".cal"}
        )
        return {"workspace": str(base), "files": files}

    @action("file_load_sweep", risk=Risk.ACT, category="files",
            gui=("Files: Load as sweep",))
    def file_load_sweep(self, path: str) -> dict:
        """Load a Touchstone file (.s1p/.s2p) from the work folder as the
        current sweep. Returns data_summary."""
        p = self._path(path, (".s1p", ".s2p"))
        self.app.windows["file"].load_sweep(str(p))
        return self.data_summary()

    @action("file_load_reference", risk=Risk.ACT, category="files",
            gui=("Files: Load reference",))
    def file_load_reference(self, path: str) -> dict:
        """Load a Touchstone file from the work folder as the reference
        trace."""
        p = self._path(path, (".s1p", ".s2p"))
        self.app.windows["file"].load_reference(str(p))
        return {"reference": self.app.referenceSource}

    @action(
        "file_export_touchstone",
        risk=Risk.PERSIST,
        category="files",
        gui=(
            "Files: Save 1-Port file (S1P)",
            "Files: Save 2-Port file (S2P)",
        ),
        confirm=_confirm_save,
    )
    def file_export_touchstone(self, path: str) -> dict:
        """Save the current sweep in the work folder. The suffix decides
        the format: .s1p (S11) or .s2p (S11 + S21). Needs the user's
        confirmation."""
        p = self._path(path, (".s1p", ".s2p"))
        if not self.app.data.s11:
            raise ActionError("Ei tallennettavaa dataa")
        p.parent.mkdir(parents=True, exist_ok=True)
        self.app.windows["file"].export_touchstone(
            str(p), 4 if p.suffix.lower() == ".s2p" else 1
        )
        return {"saved": str(p)}

    # --- calibration -----------------------------------------------------

    @action("calibration_status", risk=Risk.READ, category="calibration",
            gui=("Calibration: status",))
    def calibration_status(self) -> dict:
        """Calibration state: points captured per standard, whether
        1-port (SOL) and 2-port data is complete, whether it is applied,
        source and frequency range."""
        cal = self.app.calibration
        ds = cal.dataset
        out = {
            "applied": bool(cal.isCalculated),
            "source": cal.source,
            "standards": {
                name: cal.data_size(name) for name in CAL_STANDARDS
            },
            "complete_1port": ds.complete1port(),
            "complete_2port": ds.complete2port(),
            "offset_delay_ps": round(self.app.worker.offsetDelay * 1e12, 3),
        }
        if ds.data:
            out["range_hz"] = [ds.freq_min(), ds.freq_max()]
            out["range_text"] = (
                f"{format_frequency(ds.freq_min())} - "
                f"{format_frequency(ds.freq_max())}"
            )
        return out

    @action(
        "calibration_capture",
        risk=Risk.ACT,
        category="calibration",
        gui=(
            "Calibration: Short",
            "Calibration: Open",
            "Calibration: Load",
            "Calibration: Through",
            "Calibration: Isolation",
            "Calibration: Calibration assistant",
        ),
        confirm=_confirm_standard,
        timeout=600,
    )
    def calibration_capture(
        self,
        standard: Literal["short", "open", "load", "through", "isolation"],
    ) -> Pending:
        """Measure one calibration standard. The user is asked to connect
        it first and must confirm. Order: short, open, load (1-port);
        add through and isolation for 2-port. Then calibration_apply.
        The sweep range should already be the range to calibrate."""
        if self.app.calibration.isCalculated:
            raise ActionError(
                "Kalibrointi on jo käytössä, joten mittaus olisi korjattua "
                "dataa. Aja calibration_reset ennen uutta kalibrointia."
            )
        win = self.app.windows["calibration"]

        def store(_: Any) -> dict:
            win.cal_save(standard)
            self.app.calibration.source = "MCP"
            return self.calibration_status()

        return Pending(self._start_sweep(), store)

    @action("calibration_apply", risk=Risk.ACT, category="calibration",
            gui=("Calibration: Apply",))
    def calibration_apply(self) -> dict:
        """Calculate and apply the calibration from the captured standards
        (ideal standards). Needs short, open and load."""
        self._require_idle()
        self.last_error = ""
        self.app.windows["calibration"].calculate()
        if not self.app.calibration.isCalculated:
            raise ActionError(
                self.last_error or "Kalibroinnin laskenta epäonnistui"
            )
        return self.calibration_status()

    @action("calibration_reset", risk=Risk.ACT, category="calibration",
            gui=("Calibration: Reset",))
    def calibration_reset(self) -> dict:
        """Remove the application calibration; data is shown as measured
        (device calibration only)."""
        self._require_idle()
        self.app.windows["calibration"].reset()
        return self.calibration_status()

    @action("calibration_set_offset_delay", risk=Risk.ACT,
            category="calibration", gui=("Calibration: Offset delay",))
    def calibration_set_offset_delay(self, delay_ps: float) -> dict:
        """Electrical delay (ps) removed from the data, e.g. for an
        adapter after the calibration plane."""
        win = self.app.windows["calibration"]
        win.setOffsetDelay(delay_ps)
        return self.calibration_status()

    @action("calibration_load", risk=Risk.ACT, category="calibration",
            gui=("Calibration: Load calibration",))
    def calibration_load(self, path: str) -> dict:
        """Load and apply a .cal file from the work folder."""
        self._require_idle()
        p = self._path(path, (".cal",))
        if not p.exists():
            raise ActionError(f"Tiedostoa {path} ei ole")
        self.app.windows["calibration"].loadCalibration(str(p))
        return self.calibration_status()

    @action(
        "calibration_save",
        risk=Risk.PERSIST,
        category="calibration",
        gui=("Calibration: Save calibration",),
        confirm=_confirm_save,
    )
    def calibration_save(self, path: str) -> dict:
        """Save the applied calibration as a .cal file in the work folder.
        Needs the user's confirmation."""
        p = self._path(path, (".cal",))
        if not self.app.calibration.isCalculated:
            raise ActionError("Kalibrointia ei ole otettu käyttöön")
        p.parent.mkdir(parents=True, exist_ok=True)
        self.last_error = ""
        self.app.windows["calibration"].saveCalibration(str(p))
        if self.last_error:
            raise ActionError(self.last_error)
        return {"saved": str(p)}

    # --- raw data for resources --------------------------------------------

    def touchstone_text(self, ports: int) -> str:
        s11, s21 = self._data()
        ts = Touchstone()
        ts.sdata[0] = s11
        if ports == 2:
            ts.sdata[1] = s21
            ts.sdata[2] = [Datapoint(d.freq, 0, 0) for d in s11]
            ts.sdata[3] = [Datapoint(d.freq, 0, 0) for d in s11]
        return ts.saves(4 if ports == 2 else 1)


def _rgba(img: QtGui.QImage) -> np.ndarray:
    """(height, width, 4) bytes, not premultiplied."""
    img = img.convertToFormat(QtGui.QImage.Format.Format_RGBA8888)
    raw = np.frombuffer(bytes(img.constBits()), np.uint8)
    return raw.reshape(img.height(), img.bytesPerLine())[
        :, : 4 * img.width()
    ].reshape(img.height(), img.width(), 4)


def _pixmap_png(pixmap: Any) -> bytes:
    buf = QtCore.QBuffer()
    buf.open(QtCore.QIODevice.OpenModeFlag.WriteOnly)
    pixmap.save(buf, "PNG")
    return bytes(buf.data())

