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
"""Device maintenance over the firmware shell (litevna-openvna#191).

Pure protocol code without Qt, so it can be tested with a fake shell:
`run(command) -> list[str]` sends one command and returns its reply lines.

Firmware side (litevna-openvna main, src/protocol/shell.c, docs/PROTOCOL.md):

  fs ls [dir]                 "[dir] NAME  SIZE" / "NAME  SIZE" per entry
  fs get NAME                 "size N crc XXXXXXXX chunk 128"
  fs get NAME OFF             "data OFF LEN CRC B64" or "eof"
  fs put NAME SIZE CRC        "ready 128"
  fs chunk OFF CRC B64        "ok WRITTEN" or "?retry WRITTEN <why>"
  fs done                     "done NAME SIZE CRC"
  fs abort                    "aborted"
  usb mode storage --for S    5..600 s, back to Control by itself
  reset / reset loader        restart (no reply / one line), USB drops

CRC is CRC-32/IEEE (zlib.crc32), printed as %08lx. Errors are one line
starting with "?". What has been measured on a real device is listed in
docs/MCP-laitemittaus-191.md.
"""

import base64
import json
import re
import subprocess
import zlib
from collections.abc import Callable
from pathlib import Path

Run = Callable[[str], list[str]]

CHUNK = 128  # raw bytes per fs chunk: 172 base64 chars in a 255-byte line
MAX_SD_GET = 256 * 1024
# One chunk takes at least 50 ms (VNA.WAIT), so 1 MiB is 7 minutes or more;
# a bigger file would not fit in the 15 minutes sd_put has.
MAX_SD_PUT = 1024 * 1024
MAX_RETRIES = 3
USB_SECONDS = (5, 600)  # firmware src/ui/usb_mode_menu.h

# Printable ASCII without space, \ : and /. A control character would end the
# command line, and the firmware shell splits its arguments at spaces and has
# no quoting. Use fullmatch: "$" also accepts a trailing newline.
_NAME_PART = re.compile(r"(?!\.)[!-.0-9;-\[\]-~]{1,60}")
_COMMAND = re.compile(r"[ -~]+")


class DeviceToolError(RuntimeError):
    """The device refused or the transfer failed; the text says why."""


def check_sd_path(path: str, max_parts: int) -> str:
    """Same rules as the firmware (core/xfer.h xfer_name_check): parts of
    1-60 characters, not starting with '.', no '\\' or ':'; PUT.TMP is the
    firmware's own temporary file. Stricter here: only printable ASCII
    without spaces, because the name becomes part of a command line."""
    p = path.strip("/")
    parts = p.split("/") if p else []
    if not parts or len(parts) > max_parts:
        raise DeviceToolError(
            f"SD-polku {path!r} ei kelpaa: enintään {max_parts} osaa "
            "(esim. NIMI tai KANSIO/NIMI)."
        )
    for part in parts:
        if not _NAME_PART.fullmatch(part):
            raise DeviceToolError(
                f"SD-polun osa {part!r} ei kelpaa: 1–60 tulostettavaa "
                "ASCII-merkkiä, ei välilyöntejä, ei alussa pistettä, ei "
                "merkkejä \\ tai :."
            )
    if parts[-1].upper() == "PUT.TMP":
        raise DeviceToolError("PUT.TMP on laiteohjelmiston oma väliaikaistiedosto.")
    return "/".join(parts)


def check_command(cmd: str) -> str:
    """Refuse anything but one line of printable ASCII: a control character
    could end the command and start another one."""
    if not _COMMAND.fullmatch(cmd):
        raise DeviceToolError(f"Komento {cmd!r} ei kelpaa: vain yksi rivi "
                              "tulostettavia ASCII-merkkejä.")
    return cmd


def _first_error(lines: list[str]) -> str | None:
    return next((ln for ln in lines if ln.startswith("?")), None)


def _crc(data: bytes) -> int:
    return zlib.crc32(data) & 0xFFFFFFFF


def _ask(run: Run, cmd: str) -> list[str]:
    """run(cmd), but a reply damaged beyond ASCII is an empty reply, so the
    caller's retries see it (UnicodeDecodeError is a ValueError)."""
    try:
        return run(cmd)
    except ValueError:
        return []


def _chunk(reply: str, offset: int) -> bytes:
    """The bytes of one "data OFF LEN CRC B64" line, or b"" when any part of
    it is damaged (the caller asks again)."""
    parts = reply.split()
    if len(parts) != 5 or parts[0] != "data":
        return b""
    try:
        at, length, crc = int(parts[1]), int(parts[2]), int(parts[3], 16)
        chunk = base64.b64decode(parts[4], validate=True)
    except ValueError:
        return b""
    if at != offset or length != len(chunk) or crc != _crc(chunk):
        return b""
    return chunk


def _written(line: str) -> int | None:
    """The byte count of "ok N" / "?retry N why", or None if damaged."""
    parts = line.split()
    return int(parts[1]) if len(parts) > 1 and parts[1].isdecimal() else None


# --- SD card --------------------------------------------------------------

def sd_list(run: Run, path: str = "/") -> dict:
    cmd = "fs ls" if path in ("", "/") else (
        f"fs ls {check_sd_path(path, 3)}")
    lines = _ask(run, cmd)
    err = _first_error(lines)
    if err:
        raise DeviceToolError(f"{cmd}: {err}")
    entries = []
    for ln in lines:
        is_dir = ln.startswith("[dir]")
        body = ln[5:].strip() if is_dir else ln.strip()
        if not body:
            continue
        name, _, size = body.rpartition(" ")
        name = name.strip()
        if not name or not size.isdigit():
            name, size = body, ""
        entries.append({"name": name, "dir": is_dir,
                        "size": int(size) if size.isdigit() else None})
    return {"path": path or "/", "entries": entries}


def sd_get(run: Run, path: str, max_bytes: int = MAX_SD_GET) -> bytes:
    name = check_sd_path(path, 3)
    head = _ask(run, f"fs get {name}")
    err = _first_error(head)
    if err:
        raise DeviceToolError(f"fs get {name}: {err}")
    m = next((re.match(r"size (\d+) crc ([0-9a-fA-F]+)", ln) for ln in head
              if ln.startswith("size ")), None)
    if not m:
        raise DeviceToolError(f"fs get {name}: odottamaton vastaus {head!r}")
    size, want = int(m.group(1)), int(m.group(2), 16)
    if size > max_bytes:
        raise DeviceToolError(
            f"{name} on {size} tavua, enintään {max_bytes} haetaan kerralla.")
    data = bytearray()
    while len(data) < size:
        off = len(data)
        for _ in range(MAX_RETRIES):
            lines = _ask(run, f"fs get {name} {off}")
            reply = next((ln for ln in lines
                          if ln.startswith(("data ", "eof", "?"))), "")
            if reply.startswith("eof"):
                raise DeviceToolError(
                    f"{name}: tiedosto loppui kohdassa {off}/{size}.")
            if reply.startswith("?"):
                raise DeviceToolError(f"fs get {name} {off}: {reply}")
            chunk = _chunk(reply, off)
            if chunk:
                data += chunk
                break
        else:
            raise DeviceToolError(
                f"{name}: palan {off} siirto epäonnistui {MAX_RETRIES} kertaa.")
    if _crc(bytes(data)) != want:
        raise DeviceToolError(f"{name}: koko tiedoston CRC ei täsmää.")
    return bytes(data)


def check_sd_put(path: str, size: int) -> str:
    """What can be refused without the device; returns the SD name."""
    name = check_sd_path(path, 2)
    if not 1 <= size <= MAX_SD_PUT:
        raise DeviceToolError(
            f"Tiedoston koon pitää olla 1–{MAX_SD_PUT} tavua (nyt {size}).")
    return name


def sd_put(run: Run, path: str, data: bytes) -> dict:
    name = check_sd_put(path, len(data))
    crc = _crc(data)
    try:
        lines = _ask(run, f"fs put {name} {len(data)} {crc:08x}")
        if not any(ln.startswith("ready") for ln in lines):
            raise DeviceToolError(
                f"fs put {name}: {_first_error(lines) or lines!r}")
        written = 0
        retries = 0
        while written < len(data):
            chunk = data[written:written + CHUNK]
            b64 = base64.b64encode(chunk).decode("ascii")
            lines = _ask(run, f"fs chunk {written} {_crc(chunk):08x} {b64}")
            ok = next((ln for ln in lines if ln.startswith("ok ")), "")
            if _written(ok) == written + len(chunk):
                written += len(chunk)
                retries = 0
                continue
            err = _first_error(lines)
            retry = err is not None and err.startswith("?retry")
            retries += 1
            if (err and not retry) or retries > MAX_RETRIES:
                raise DeviceToolError(f"fs chunk {written}: {err or lines!r}")
            # A damaged reply: send the same chunk again. The firmware
            # answers "ok" to a repeat of the last chunk (xfer_chunk_check).
            at = _written(err) if err else None
            if at is not None and at <= len(data):
                written = at
        lines = _ask(run, "fs done")
        done = next((ln for ln in lines if ln.startswith("done ")), None)
        if done is None:
            raise DeviceToolError(f"fs done: {_first_error(lines) or lines!r}")
    except BaseException:
        try:
            run("fs abort")
        except Exception:  # pylint: disable=broad-except
            pass
        raise
    return {"path": name, "size": len(data), "crc32": f"{crc:08x}",
            "reply": done}


# --- USB mode and reset ---------------------------------------------------

def usb_mode_command(mode: str, seconds: int) -> str:
    if mode != "storage":
        raise DeviceToolError(
            "Vain mode='storage' on sallittu, ja aina ajastimella: laite palaa "
            "itse Control-tilaan. Pysyvää tilanvaihtoa ei ole MCP:ssä.")
    lo, hi = USB_SECONDS
    if not lo <= int(seconds) <= hi:
        raise DeviceToolError(f"seconds pitää olla {lo}–{hi}.")
    return f"usb mode storage --for {int(seconds)}"


RESET_COMMANDS = {"app": "reset", "loader": "reset loader"}


def reset_command(target: str) -> str:
    if target not in RESET_COMMANDS:
        raise DeviceToolError(
            f"target='{target}' ei ole sallittu. Sallitut: app, loader. DFU:ta "
            "ei ole MCP:ssä: siitä pääsee pois vain laitteen ääressä (#176).")
    return RESET_COMMANDS[target]


# --- firmware deploy (tools/deploy_fw.py, #182) ---------------------------

def deploy_command(python: str, script: Path, image: Path, *, via: str,
                   port: str | None, dry_run: bool, skip_smoke: bool,
                   out_dir: Path) -> list[str]:
    if via not in ("usb", "sd"):
        raise DeviceToolError("via pitää olla 'usb' tai 'sd'.")
    cmd = [python, str(script), str(image), "--via", via,
           "--out", str(out_dir)]
    if port:
        cmd += ["--port", port]
    if dry_run:
        cmd.append("--dry-run")
    if skip_smoke:
        cmd.append("--skip-smoke")
    return cmd


VERDICT = {0: "PASS", 1: "FAIL", 2: "EI MITATTU"}


def run_deploy(cmd: list[str], out_dir: Path, timeout: float,
               env: dict | None = None) -> dict:
    """Run deploy_fw.py and return its result: verdict from the exit code
    (0 PASS, 1 FAIL, 2 not measured), the step lines it printed and the
    JSON report it wrote, if any."""
    out_dir.mkdir(parents=True, exist_ok=True)
    before = set(out_dir.glob("deploy_*.json"))
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True,
                              timeout=timeout, env=env, check=False)
    except subprocess.TimeoutExpired as exc:
        raise DeviceToolError(
            f"deploy_fw.py ei valmistunut {timeout:.0f} s:ssa.") from exc
    steps = []
    for ln in proc.stdout.splitlines():
        m = re.match(r"^(PASS|FAIL|EI MITATTU)\s+(\S+)\s*(.*)$", ln)
        if m:
            steps.append({"state": m.group(1), "step": m.group(2),
                          "detail": m.group(3)})
    report = None
    new = sorted(set(out_dir.glob("deploy_*.json")) - before)
    if new:
        try:
            report = json.loads(new[-1].read_text(encoding="utf-8"))
        except (OSError, ValueError):
            report = None
    return {
        "verdict": VERDICT.get(proc.returncode, f"exit {proc.returncode}"),
        "exit_code": proc.returncode,
        "steps": steps,
        "report_file": str(new[-1]) if new else None,
        "report": report,
        "stderr_tail": proc.stderr[-2000:],
    }
