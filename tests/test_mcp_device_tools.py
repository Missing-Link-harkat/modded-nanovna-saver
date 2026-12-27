"""Device maintenance tools (litevna-openvna#191): firmware_deploy,
device_reset, device_usb_mode, sd_list/sd_get/sd_put.

The firmware shell is simulated here (FakeShell
follows litevna-openvna main src/protocol/shell.c), and deploy_fw.py is a
fake script. Nothing here talks to a real device."""

import base64
import json
import sys
import textwrap
import zlib
from pathlib import Path

import pytest

from NanoVNASaver.MCP import device_tools as dt
from NanoVNASaver.MCP.control import AIControl

def crc(data: bytes) -> int:
    return zlib.crc32(data) & 0xFFFFFFFF


class FakeShell:
    """The firmware's fs commands, in memory."""

    def __init__(self, files=None, corrupt_once_at=None):
        self.files = dict(files or {})
        self.dirs = {"MEAS"}
        self.put = None
        self.log = []
        self.corrupt_once_at = corrupt_once_at

    def __call__(self, cmd: str) -> list[str]:
        self.log.append(cmd)
        w = cmd.split()
        if w[:2] == ["fs", "ls"]:
            out = [f"[dir] {d}  0" for d in sorted(self.dirs)]
            return out + [f"{n}  {len(b)}" for n, b in sorted(self.files.items())]
        if w[:2] == ["fs", "get"]:
            name = w[2]
            if name not in self.files:
                return ["?fs get: no such file (4)"]
            data = self.files[name]
            if len(w) == 3:
                return [f"size {len(data)} crc {crc(data):08x} chunk 128"]
            off = int(w[3])
            if off >= len(data):
                return ["eof"]
            ch = data[off:off + 128]
            b64 = base64.b64encode(ch).decode()
            if self.corrupt_once_at == off:
                self.corrupt_once_at = None
                return [f"data {off} {len(ch)} {crc(ch) ^ 1:08x} {b64}"]
            return [f"data {off} {len(ch)} {crc(ch):08x} {b64}"]
        if w[:2] == ["fs", "put"]:
            folder = w[2].rpartition("/")[0]
            if folder and folder not in self.dirs:
                return [f"?fs put: folder {folder}: no such folder (4)"]
            self.put = {"name": w[2], "size": int(w[3]), "crc": int(w[4], 16),
                        "buf": bytearray()}
            return ["ready 128"]
        if w[:2] == ["fs", "chunk"]:
            off, c, b64 = int(w[2]), int(w[3], 16), w[4]
            buf = self.put["buf"]
            if self.corrupt_once_at == off:
                self.corrupt_once_at = None
                return [f"?retry {len(buf)} chunk crc"]
            data = base64.b64decode(b64)
            if crc(data) != c or off != len(buf):
                return [f"?retry {len(buf)} offset"]
            buf += data
            return [f"ok {len(buf)}"]
        if w[:2] == ["fs", "done"]:
            p, self.put = self.put, None
            if len(p["buf"]) != p["size"] or crc(bytes(p["buf"])) != p["crc"]:
                return ["?crc mismatch, nothing kept"]
            self.files[p["name"]] = bytes(p["buf"])
            return [f"done {p['name']} {p['size']} {p['crc']:08x}"]
        if w[:2] == ["fs", "abort"]:
            self.put = None
            return ["aborted"]
        return [f"?unknown {cmd}"]


# --- SD protocol --------------------------------------------------------------

def test_sd_put_then_get_roundtrip_with_retries():
    data = bytes(range(256)) * 3 + b"tail"  # 772 bytes: 7 chunks
    sh = FakeShell(corrupt_once_at=256)
    res = dt.sd_put(sh, "MEAS/T.BIN", data)
    assert res["size"] == len(data) and res["crc32"] == f"{crc(data):08x}"
    assert sh.files["MEAS/T.BIN"] == data
    assert any(c.startswith("fs chunk 256") for c in sh.log)
    sh.corrupt_once_at = 128
    assert dt.sd_get(sh, "MEAS/T.BIN") == data


def test_sd_put_aborts_on_error_and_refuses_bad_names():
    sh = FakeShell()
    with pytest.raises(dt.DeviceToolError, match="no such folder"):
        dt.sd_put(sh, "NODIR/X.BIN", b"x")
    for bad in ("", ".hidden", "A:B", "PUT.TMP", "a/b/c", "x" * 61):
        with pytest.raises(dt.DeviceToolError):
            dt.check_sd_path(bad, 2)
    with pytest.raises(dt.DeviceToolError):
        dt.sd_put(sh, "EMPTY.BIN", b"")


def test_sd_put_stops_after_repeated_failures_and_aborts():
    sh = FakeShell()
    calls = {"n": 0}

    def flaky(cmd):
        if cmd.startswith("fs chunk"):
            calls["n"] += 1
            return ["?retry 0 bad base64"]
        return sh(cmd)

    with pytest.raises(dt.DeviceToolError):
        dt.sd_put(flaky, "X.BIN", b"abc")
    assert calls["n"] == dt.MAX_RETRIES + 1
    assert sh.log[-1] == "fs abort" and "X.BIN" not in sh.files


def test_sd_list_and_get_errors():
    sh = FakeShell({"A.S1P": b"! hello\n"})
    out = dt.sd_list(sh, "/")
    assert {"name": "MEAS", "dir": True, "size": 0} in out["entries"]
    assert {"name": "A.S1P", "dir": False, "size": 8} in out["entries"]
    with pytest.raises(dt.DeviceToolError, match="no such file"):
        dt.sd_get(sh, "NOPE.TXT")
    with pytest.raises(dt.DeviceToolError, match="enintään"):
        dt.sd_get(sh, "A.S1P", max_bytes=4)


# --- reset and USB mode -------------------------------------------------------

def test_reset_and_usb_commands():
    assert dt.reset_command("app") == "reset"
    assert dt.reset_command("loader") == "reset loader"
    for bad in ("dfu", "update", "loader install"):
        with pytest.raises(dt.DeviceToolError):
            dt.reset_command(bad)
    assert dt.usb_mode_command("storage", 30) == "usb mode storage --for 30"
    for mode, s in (("storage", 4), ("storage", 601), ("charging", 30),
                    ("control", 30)):
        with pytest.raises(dt.DeviceToolError):
            dt.usb_mode_command(mode, s)


# --- deploy_fw.py (fake) ------------------------------------------------------

FAKE_DEPLOY = textwrap.dedent("""
    import json, sys, pathlib
    args = sys.argv[1:]
    out = pathlib.Path(args[args.index("--out") + 1])
    out.mkdir(parents=True, exist_ok=True)
    code = int(pathlib.Path(args[0]).read_text().strip() or 0)
    print("PASS       image    ok")
    print(("PASS" if code == 0 else "FAIL") + "       smoke    "
          + ("dry" if "--dry-run" in args else "real"))
    (out / "deploy_20261207.json").write_text(json.dumps(
        {"meta": {"verdict": "x", "argv": args}, "results": []}))
    sys.exit(code)
""")


@pytest.fixture
def fake_deploy(tmp_path):
    script = tmp_path / "deploy_fw.py"
    script.write_text(FAKE_DEPLOY)
    return script


@pytest.mark.parametrize(("code", "verdict"), [(0, "PASS"), (1, "FAIL"),
                                                (2, "EI MITATTU")])
def test_run_deploy_reads_verdict_steps_and_report(tmp_path, fake_deploy,
                                                   code, verdict):
    image = tmp_path / "fw.bin"
    image.write_text(str(code))
    out = tmp_path / "reports"
    cmd = dt.deploy_command(sys.executable, fake_deploy, image, via="usb",
                            port="COM9", dry_run=True, skip_smoke=False,
                            out_dir=out)
    assert "--dry-run" in cmd and cmd[cmd.index("--port") + 1] == "COM9"
    res = dt.run_deploy(cmd, out, timeout=60)
    assert res["verdict"] == verdict and res["exit_code"] == code
    assert res["steps"][1]["step"] == "smoke"
    assert res["steps"][1]["detail"] == "dry"
    assert "--dry-run" in res["report"]["meta"]["argv"]


def test_deploy_command_refuses_unknown_via(tmp_path):
    with pytest.raises(dt.DeviceToolError):
        dt.deploy_command("py", tmp_path, tmp_path, via="dfu", port=None,
                          dry_run=True, skip_smoke=False, out_dir=tmp_path)


# --- permission -----------------------------------------------------------------

def test_device_permission_default_off_standing_and_stop():
    c = AIControl()
    c.allow(True, by="command line")
    assert not c.device_allowed
    assert c.device_status() == {"allowed": False, "granted": None}
    c.allow_device_standing()
    assert c.device_allowed
    assert "--mcp-allow-device" in c.entries[-1].detail
    c.stop()
    assert not c.device_allowed
    c.allow(True)
    assert not c.device_allowed  # AI control again does not bring it back


@pytest.mark.parametrize("argv", [
    ["--mcp-allow-device"],
    ["--mcp-allow-device", "--headless"],
    ["--mcp-allow-device", "--mcp", "stdio"],
])
def test_command_line_refuses_allow_device_without_headless(
        argv, monkeypatch, capsys):
    # In-process: argparse refuses before Qt starts, so this needs no second
    # interpreter loading PySide6 (that timed out on a heavily loaded host).
    from NanoVNASaver import __main__ as cli
    monkeypatch.setattr(sys, "argv", ["NanoVNASaver", *argv])
    with pytest.raises(SystemExit) as stop:
        cli.main()
    assert stop.value.code == 2
    assert "--mcp-allow-device needs --headless" in capsys.readouterr().err


# --- through the MCP server, virtual device ----------------------------------

def _session(tmp_path, monkeypatch, allow_device, calls, deploy_fw=None,
             elicit=None):
    import asyncio
    import threading
    import time

    mcp = pytest.importorskip("mcp")
    Client = getattr(mcp, "Client", None)
    if Client is None:
        pytest.skip("needs mcp >= 2")
    import serial.tools.list_ports as list_ports
    from PySide6 import QtWidgets

    from NanoVNASaver.Hardware import VirtualVNA
    from NanoVNASaver.MCP import MCPOptions
    from NanoVNASaver.NanoVNASaver import NanoVNASaver

    monkeypatch.setattr(list_ports, "comports", lambda *a, **k: [])
    VirtualVNA.enable()
    qapp = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    window = NanoVNASaver(MCPOptions(headless=True, workspace=tmp_path,
                                     allow_device=allow_device,
                                     deploy_fw=deploy_fw))
    window.mcp.control.log_file = None
    svc = window.mcp.build_service()
    window.mcp.control.allow(True, by="command line")
    if allow_device:
        window.mcp.control.allow_device_standing()
    box = {}

    async def go():
        out = []
        async with Client(svc.server, elicitation_callback=elicit) as c:
            await c.call_tool("device_connect", {"port": "virtual"})
            for name, args in calls:
                try:
                    res = await c.call_tool(name, args)
                    out.append(res.content[0].text)
                except Exception as exc:  # pylint: disable=broad-except
                    out.append(f"EXC {exc}")
        return out

    t = threading.Thread(target=lambda: box.setdefault("r", asyncio.run(go())))
    t.start()
    deadline = time.monotonic() + 120
    while t.is_alive():
        qapp.processEvents()
        time.sleep(0.005)
        assert time.monotonic() < deadline
    return window, qapp, box["r"]


def _close(window):
    if window.worker.isRunning():
        window.worker.quit()
        window.worker.wait(5000)
    window.serial_control.disconnect_device()


def test_dangerous_tools_refused_without_allow_device(tmp_path, monkeypatch):
    (tmp_path / "fw.bin").write_bytes(b"0")
    window, _, out = _session(tmp_path, monkeypatch, False, [
        ("device_usb_mode", {"mode": "storage", "seconds": 30}),
        ("device_reset", {"target": "loader"}),
        ("firmware_deploy", {"file": "fw.bin"}),
        ("device_info", {}),
    ])
    _close(window)
    assert "Laitehuolto" in out[0] and "ei ole sallittu" in out[0]
    assert "--mcp-allow-device" in out[1]
    assert "Laitehuolto" in out[2]
    assert json.loads(out[3])["device_control"]["allowed"] is False
    sent = window.vna.shell_log
    assert not any(c.startswith(("usb mode", "reset")) for c in sent)


def test_device_reset_app_and_dfu_never(tmp_path, monkeypatch):
    window, _, out = _session(tmp_path, monkeypatch, False, [
        ("device_reset", {}),
        ("device_reset", {"target": "dfu"}),
    ])
    _close(window)
    assert json.loads(out[0])["command"] == "reset"
    assert "reset dfu" not in window.vna.shell_log
    assert '"command"' not in out[1]  # refused by the schema


def test_with_allow_device_usb_mode_and_loader_are_sent(tmp_path, monkeypatch):
    window, _, out = _session(tmp_path, monkeypatch, True, [
        ("device_usb_mode", {"mode": "storage", "seconds": 30}),
        ("device_usb_mode", {"mode": "storage", "seconds": 3}),
        ("device_reset", {"target": "loader"}),
        ("device_info", {}),
    ])
    _close(window)
    assert json.loads(out[0])["command"] == "usb mode storage --for 30"
    assert "5–600" in out[1]
    assert json.loads(out[2])["command"] == "reset loader"
    assert json.loads(out[3])["device_control"]["allowed"] is True


def test_firmware_deploy_dry_run_by_default(tmp_path, monkeypatch,
                                            fake_deploy):
    """The API body (the confirmation is the server's job, tested in
    test_mcp_e2e for every PERSIST action): default dry_run, Saver lets go
    of the device first, the fake deploy_fw sees --dry-run."""
    import time

    (tmp_path / "fw.bin").write_text("0")
    window, qapp, _ = _session(tmp_path, monkeypatch, True, [],
                               deploy_fw=fake_deploy)
    api = window.mcp.service.api
    pending = api.firmware_deploy("fw.bin")
    assert not window.vna.connected()  # released for deploy_fw
    deadline = time.monotonic() + 60
    while not pending.future.done():
        qapp.processEvents()
        time.sleep(0.01)
        assert time.monotonic() < deadline
    res = pending.then(pending.future.result())
    _close(window)
    assert res["dry_run"] is True and res["verdict"] == "PASS"
    assert res["port"]  # the port Saver was connected to goes to --port
    assert "--dry-run" in res["report"]["meta"]["argv"]
    assert Path(res["report_file"]).parent == tmp_path.resolve() / "deploy_reports"


def test_firmware_deploy_needs_the_script_path(tmp_path, monkeypatch):
    (tmp_path / "fw.bin").write_text("0")
    window, _, out = _session(tmp_path, monkeypatch, True, [])
    from NanoVNASaver.MCP.api import ActionError
    with pytest.raises(ActionError, match="--deploy-fw"):
        window.mcp.service.api.firmware_deploy("fw.bin")
    _close(window)


def _decliner(asked):
    mcp = pytest.importorskip("mcp")

    async def decline(_ctx, params):
        asked.append(params.message)
        return mcp.types.ElicitResult(action="decline")

    return decline


def test_firmware_deploy_refuses_before_asking(tmp_path, monkeypatch,
                                               fake_deploy):
    """Nobody is asked to approve a deploy that would be refused anyway."""
    (tmp_path / "fw.bin").write_text("0")
    (tmp_path / "fw.txt").write_text("0")
    asked = []
    bad = [("missing.bin", "ei ole työhakemistossa"),
           ("../../fw.bin", "ulkopuolella"),
           ("fw.txt", "Tiedostopäätteen")]
    window, _, out = _session(
        tmp_path, monkeypatch, True,
        [("firmware_deploy", {"file": f, "dry_run": False}) for f, _ in bad],
        deploy_fw=fake_deploy, elicit=_decliner(asked))
    connected = window.vna.connected()
    _close(window)
    for (_, why), text in zip(bad, out, strict=True):
        assert why in text
    assert asked == []
    assert connected  # a refused call does not disconnect the device
    assert not (tmp_path / "deploy_reports").exists()


@pytest.mark.parametrize(("allow", "script", "why"), [
    (False, True, "--mcp-allow-device"),
    (True, False, "--deploy-fw"),
])
def test_firmware_deploy_does_not_ask_without_permission_or_script(
        tmp_path, monkeypatch, fake_deploy, allow, script, why):
    (tmp_path / "fw.bin").write_text("0")
    asked = []
    window, _, out = _session(
        tmp_path, monkeypatch, allow,
        [("firmware_deploy", {"file": "fw.bin", "dry_run": False})],
        deploy_fw=fake_deploy if script else None, elicit=_decliner(asked))
    _close(window)
    assert why in out[0]
    assert asked == []
    assert not (tmp_path / "deploy_reports").exists()


def test_firmware_deploy_valid_call_is_asked_and_can_be_declined(
        tmp_path, monkeypatch, fake_deploy):
    (tmp_path / "fw.bin").write_text("0")
    asked = []
    window, _, out = _session(
        tmp_path, monkeypatch, True,
        [("firmware_deploy", {"file": "fw.bin", "dry_run": False}),
         ("firmware_deploy", {"file": "fw.bin"})],
        deploy_fw=fake_deploy, elicit=_decliner(asked))
    connected = window.vna.connected()
    _close(window)
    assert len(asked) == 2
    assert "FLASHATA" in asked[0] and "fw.bin" in asked[0]
    assert "KUIVAHARJOITUKSENA" in asked[1]
    assert all("ei hyväksynyt" in text for text in out)
    assert connected
    assert not (tmp_path / "deploy_reports").exists()
