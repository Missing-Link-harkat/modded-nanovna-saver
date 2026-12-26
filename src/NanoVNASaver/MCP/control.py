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
"""Who may control Saver right now, and what the AI has done.

Rules:
  * AI control is off by default. READ actions work whenever the server
    runs; ACT and PERSIST actions need the human to allow AI control
    (GUI checkbox, or --mcp-allow / headless mode).
  * Driving the device's own user interface (device_input) needs a second,
    separate permission, granted once per device connection ("Salli
    tekoälyn ohjata laitteen käyttöliittymää"). It expires when the
    connection changes or drops, when AI control is revoked, and on STOP.
    Exception: --mcp-allow-input (with --headless only, for a test
    machine, #187) grants it for every connection until STOP.
    The device menu can do everything, including DFU, saving a calibration
    and switching the USB mode, so this is never implied by AI control.
  * Device maintenance (firmware_deploy, device_reset("loader"),
    device_usb_mode, #191) needs a third permission that only the start
    option --mcp-allow-device (with --headless) grants. STOP ends it.
  * STOP (GUI button or Esc in the AI panel) stops the sweep and revokes
    AI control (and with it the UI-control permission) at once. The human
    has to allow it again.
  * Every call is logged (memory + JSON lines file) so the human can see
    afterwards what the model did.
"""

import json
import logging
import threading
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

LOG_KEEP = 500

# Display text for LogEntry.outcome. The outcome values themselves are
# machine-readable states (tests, eval driver, JSON log): do not translate
# them, translate only here.
OUTCOME_TEXT = {
    "ok": "ok",
    "denied": "estetty",
    "error": "virhe",
    "timeout": "aikakatkaisu",
    "stopped": "pysäytetty",
}


@dataclass
class LogEntry:
    time: float
    tool: str
    risk: str
    args: dict[str, Any]
    outcome: str  # "ok", "denied", "error", "timeout", "stopped"
    detail: str = ""
    duration_ms: int = 0

    def line(self) -> str:
        stamp = time.strftime("%H:%M:%S", time.localtime(self.time))
        args = ", ".join(f"{k}={v!r}" for k, v in self.args.items())
        outcome = OUTCOME_TEXT.get(self.outcome, self.outcome)
        text = f"{stamp} {self.tool}({args}) -> {outcome}"
        if self.detail:
            text += f": {self.detail}"
        return text


class AIControl:
    def __init__(self, log_file: Path | None = None) -> None:
        self._lock = threading.Lock()
        self._allowed = False
        self._input_allowed = False
        self._input_conn: object | None = None
        # --mcp-allow-input (headless test machine, #187): valid for every
        # connection, so a remote test survives resets and reconnects;
        # still needs AI control and a connected device; STOP ends it.
        self._input_standing = False
        # --mcp-allow-device (headless test machine, #191): firmware_deploy,
        # device_reset("loader") and device_usb_mode. Only from the command
        # line; there is no GUI switch. STOP ends it.
        self._device_standing = False
        self._active_tool: str | None = None
        # Identifies the current device connection (the VNA object while it
        # is connected, else None); MCPSupport sets it. The UI-control
        # permission is bound to it.
        self.connection: Callable[[], object | None] = lambda: None
        self.entries: list[LogEntry] = []
        self.log_file = log_file
        # Called (from any thread) after state changes; the GUI panel
        # connects a queued signal here.
        self.listeners: list[Callable[[], None]] = []

    # --- state -----------------------------------------------------------

    @property
    def allowed(self) -> bool:
        return self._allowed

    @property
    def active_tool(self) -> str | None:
        return self._active_tool

    def allow(self, allowed: bool, by: str = "user") -> None:
        with self._lock:
            changed = allowed != self._allowed
            self._allowed = allowed
        if not allowed:
            self._revoke_input("AI-ohjaus otettu pois")
            self._revoke_device("AI-ohjaus otettu pois")
        if changed:
            logger.info("AI control %s by %s", "allowed" if allowed else
                        "revoked", by)
            self._notify()

    # --- UI-control permission (device_input) -------------------------------

    @property
    def input_allowed(self) -> bool:
        """Permission to drive the device's own user interface: valid only
        for the connection it was granted on and only while AI control is
        allowed. A stale permission is revoked (and logged) here."""
        reason = None
        with self._lock:
            if self._input_standing:
                return self._allowed and self.connection() is not None
            if not self._input_allowed:
                return False
            if not self._allowed:
                reason = "AI-ohjaus ei ole sallittu"
            elif (self._input_conn is None
                  or self.connection() is not self._input_conn):
                reason = "laiteyhteys vaihtui tai katkesi"
        if reason is None:
            return True
        self._revoke_input(reason)
        return False

    def allow_input(self, allowed: bool, by: str = "user") -> bool:
        """Grant (for the current connection) or revoke the UI-control
        permission. Granting needs AI control allowed and a connected
        device; returns whether the permission is valid afterwards."""
        if not allowed:
            self._revoke_input("käyttäjä peruutti luvan")
            return False
        conn = self.connection()
        with self._lock:
            if not self._allowed or conn is None:
                return False
            changed = not self._input_allowed or self._input_conn is not conn
            self._input_allowed = True
            self._input_conn = conn
        if changed:
            logger.info("UI control allowed by %s for this connection", by)
            self.record(LogEntry(time.time(), "ui_control", "act", {}, "ok",
                                 "Käyttöliittymän ohjaus sallittu tälle "
                                 "laiteyhteydelle"))
        return True

    def allow_input_standing(self, by: str = "command line") -> None:
        """--mcp-allow-input: UI control for every device connection of
        this Saver process (headless test machine only). Logged."""
        with self._lock:
            self._input_standing = True
        logger.warning("UI control allowed by %s for all connections", by)
        self.record(LogEntry(time.time(), "ui_control", "act", {"by": by},
                             "ok",
                             "Käyttöliittymän ohjaus sallittu "
                             "käynnistysvalitsimella --mcp-allow-input "
                             "kaikille laiteyhteyksille"))
        self._notify()

    def input_status(self) -> dict:
        """For device_info: is UI control allowed, and by what."""
        allowed = self.input_allowed
        with self._lock:
            standing = self._input_standing
        return {
            "allowed": allowed,
            "granted": ("command line (--mcp-allow-input), all connections"
                        if standing else
                        "user, this connection" if allowed else None),
        }

    def _revoke_input(self, reason: str) -> None:
        with self._lock:
            was = self._input_allowed or self._input_standing
            self._input_allowed = False
            self._input_standing = False
            self._input_conn = None
        if was:
            logger.info("UI control revoked: %s", reason)
            self.record(LogEntry(time.time(), "ui_control", "act", {},
                                 "stopped",
                                 f"Käyttöliittymän ohjauslupa päättyi: {reason}"))

    # --- device-maintenance permission (#191) ------------------------------

    @property
    def device_allowed(self) -> bool:
        """Permission for firmware_deploy, device_reset("loader") and
        device_usb_mode: only --mcp-allow-device grants it, and only while
        AI control is allowed."""
        with self._lock:
            return self._device_standing and self._allowed

    def allow_device_standing(self, by: str = "command line") -> None:
        """--mcp-allow-device: device-maintenance actions for this Saver
        process (headless test machine only). Logged."""
        with self._lock:
            self._device_standing = True
        logger.warning("Device maintenance allowed by %s", by)
        self.record(LogEntry(time.time(), "device_control", "act", {"by": by},
                             "ok",
                             "Laitehuolto (flashaus, reset loaderiin, "
                             "USB-tila) sallittu käynnistysvalitsimella "
                             "--mcp-allow-device"))
        self._notify()

    def device_status(self) -> dict:
        """For device_info: is device maintenance allowed, and by what."""
        allowed = self.device_allowed
        return {
            "allowed": allowed,
            "granted": "command line (--mcp-allow-device)" if allowed else None,
        }

    def _revoke_device(self, reason: str) -> None:
        with self._lock:
            was = self._device_standing
            self._device_standing = False
        if was:
            logger.info("Device maintenance revoked: %s", reason)
            self.record(LogEntry(time.time(), "device_control", "act", {},
                                 "stopped",
                                 f"Laitehuollon lupa päättyi: {reason}"))

    def stop(self) -> None:
        """Human pressed STOP: revoke control. Sweep stop is done by GUI."""
        self.allow(False, by="STOP")
        self.record(LogEntry(time.time(), "STOP", "user", {}, "stopped",
                             "käyttäjä painoi STOP, AI-ohjaus on pois"))

    def begin(self, tool: str) -> None:
        self._active_tool = tool
        self._notify()

    def end(self) -> None:
        self._active_tool = None
        self._notify()

    # --- log -------------------------------------------------------------

    def record(self, entry: LogEntry) -> None:
        with self._lock:
            self.entries.append(entry)
            del self.entries[:-LOG_KEEP]
        if self.log_file is not None:
            try:
                self.log_file.parent.mkdir(parents=True, exist_ok=True)
                with self.log_file.open("a", encoding="utf-8") as fp:
                    fp.write(json.dumps(asdict(entry), default=str) + "\n")
            except OSError as exc:
                logger.warning("Cannot write AI log %s: %s",
                               self.log_file, exc)
        self._notify()

    def _notify(self) -> None:
        for listener in list(self.listeners):
            try:
                listener()
            except Exception:  # pylint: disable=broad-except
                logger.exception("AI control listener failed")
