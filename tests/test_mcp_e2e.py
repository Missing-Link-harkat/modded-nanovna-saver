"""MCP end to end: an MCP client drives Saver with the virtual VNA.

The client runs in a thread with its own asyncio loop (as the real
server does); the test's main thread runs the Qt event loop.
"""

import asyncio
import base64
import json
import os
import threading
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

mcp = pytest.importorskip("mcp")

from PySide6 import QtWidgets  # noqa: E402
from PySide6.QtGui import QImage  # noqa: E402

from NanoVNASaver.Hardware import VirtualVNA  # noqa: E402
from NanoVNASaver.MCP import MCPOptions  # noqa: E402

try:
    from mcp import Client
except ImportError:  # mcp 1.x
    Client = None

pytestmark = pytest.mark.skipif(Client is None, reason="needs mcp >= 2")


@pytest.fixture(scope="module")
def saver(tmp_path_factory):
    VirtualVNA.enable()
    qapp = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    from NanoVNASaver.NanoVNASaver import NanoVNASaver

    window = NanoVNASaver(
        MCPOptions(headless=True, workspace=tmp_path_factory.mktemp("ws"))
    )
    svc = window.mcp.build_service()
    yield qapp, window, svc
    window.mcp.control.allow(False)
    if window.worker.isRunning():
        window.worker.quit()
        window.worker.wait(5000)


def run(qapp, coro_factory, timeout=120):
    """Run a coroutine in a thread while pumping the Qt event loop."""
    box = {}

    def worker():
        try:
            box["value"] = asyncio.run(coro_factory())
        except BaseException as exc:  # pylint: disable=broad-except
            box["error"] = exc

    thread = threading.Thread(target=worker)
    thread.start()
    deadline = time.monotonic() + timeout
    while thread.is_alive():
        qapp.processEvents()
        time.sleep(0.005)
        assert time.monotonic() < deadline, "timeout"
    if "error" in box:
        raise box["error"]
    return box["value"]


def is_error(result):
    return getattr(result, "is_error", None) or getattr(result, "isError", False)


def text(result):
    assert not is_error(result), result.content[0].text
    return json.loads(result.content[0].text)


def call(saver, name, args=None, elicit=None):
    qapp, _, svc = saver

    async def go():
        async with Client(svc.server, elicitation_callback=elicit) as c:
            return await c.call_tool(name, args or {})

    return run(qapp, go)


def test_tools_listed(saver):
    qapp, _, svc = saver

    async def go():
        async with Client(svc.server) as c:
            tools = await c.list_tools()
            prompts = await c.list_prompts()
            return tools, prompts

    tools, prompts = run(qapp, go)
    names = {t.name for t in tools.tools}
    assert {"sweep_run", "device_connect", "calibration_capture"} <= names
    assert {p.name for p in prompts.prompts} >= {"antenna", "filter"}


def test_act_needs_permission(saver):
    _, window, _ = saver
    window.mcp.control.allow(False)
    result = call(saver, "sweep_configure", {"start_hz": 1_000_000})
    assert is_error(result)
    assert "AI-ohjaus ei ole sallittu" in result.content[0].text
    # panel log line is Finnish and says the same as the error message,
    # the machine-readable outcome stays as it is
    entry = window.mcp.control.entries[-1]
    assert entry.outcome == "denied"
    assert entry.line().endswith("-> estetty: AI-ohjaus ei ole sallittu")
    # reading still works
    assert "start_hz" in text(call(saver, "sweep_get"))


def test_measure_virtual_antenna(saver):
    _, window, _ = saver
    window.mcp.control.allow(True)
    ports = text(call(saver, "device_list_ports"))
    assert {"port": "virtual", "type": "VirtualVNA"} in ports["ports"]
    info = text(call(saver, "device_connect", {"port": "virtual"}))
    assert info["name"] == "VirtualVNA"
    cfg = text(
        call(
            saver,
            "sweep_configure",
            {"start_hz": 10_000_000, "stop_hz": 20_000_000, "segments": 2},
        )
    )
    assert cfg["total_points"] == 202
    summary = text(call(saver, "sweep_run"))
    assert summary["points"] == 202
    best = summary["s11"]["min_vswr"]
    assert abs(best["freq_hz"] - VirtualVNA.F0) < 150_000
    assert best["vswr"] < 1.3
    assert summary["s11"]["vswr_le_2"]
    assert any(
        abs(r["freq_hz"] - VirtualVNA.F0) < 150_000
        for r in summary["s11"]["resonances"]
    )
    log = window.mcp.control.entries
    assert [e.tool for e in log if e.outcome == "ok"][-1] == "sweep_run"


def test_marker_set_reports_new_frequency(saver):
    _, window, _ = saver
    window.mcp.control.allow(True)
    call(saver, "device_connect", {"port": "virtual"})
    # same sweep as test_measure_virtual_antenna; later tests expect 202 points
    call(saver, "sweep_configure",
         {"start_hz": 10_000_000, "stop_hz": 20_000_000, "segments": 2})
    call(saver, "sweep_run")
    call(saver, "marker_set", {"index": 0, "freq_hz": 14_200_000})
    result = call(saver, "marker_list")
    assert not is_error(result)
    # list results come as one content item per element
    markers = [json.loads(c.text) for c in result.content]
    first = next(m for m in markers if m["index"] == 0)
    assert first["freq_hz"] == first["s11"]["freq_hz"]
    assert abs(first["freq_hz"] - 14_200_000) <= 50_000

def test_chart_image(saver):
    result = call(saver, "chart_image", {"chart": "s11.smith"})
    assert not is_error(result)
    img = result.content[0]
    assert img.type == "image"
    assert (getattr(img, "mime_type", None)
            or getattr(img, "mimeType", None)) == "image/png"


def test_persist_asks_user(saver, tmp_path):
    _, window, _ = saver
    window.mcp.control.allow(True)

    async def decline(_ctx, _params):
        return mcp.types.ElicitResult(action="decline")

    result = call(saver, "file_export_touchstone", {"path": "a.s1p"},
                  elicit=decline)
    assert is_error(result)
    assert not (window.mcp.service.api.workspace / "a.s1p").exists()

    async def accept(_ctx, params):
        assert "a.s2p" in params.message
        return mcp.types.ElicitResult(action="accept", content={"ok": True})

    saved = text(call(saver, "file_export_touchstone", {"path": "a.s2p"},
                      elicit=accept))
    content = open(saved["saved"], encoding="utf-8").read()
    assert content.startswith("# HZ S RI R 50")


def test_path_outside_workspace_refused(saver):
    result = call(saver, "file_load_sweep", {"path": "../../etc/x.s1p"})
    assert is_error(result)
    assert "ulkopuolella" in result.content[0].text


def test_calibration_capture_asks_to_connect(saver):
    _, window, _ = saver
    window.mcp.control.allow(True)
    asked = []

    async def accept(_ctx, params):
        asked.append(params.message)
        return mcp.types.ElicitResult(action="accept", content={"ok": True})

    status = text(call(saver, "calibration_capture", {"standard": "short"},
                       elicit=accept))
    assert "SHORT" in asked[0]
    assert status["standards"]["short"] == 202


def test_filter_minus_3db_band(saver):
    """VirtualVNA band-pass (145 MHz, Q = 8): -3 dB width within 2 %
    of the model's exact value."""
    _, window, _ = saver
    window.mcp.control.allow(True)
    f0, q = VirtualVNA.F_FILTER, VirtualVNA.Q_FILTER
    x = (10 ** (3 / 20) - 1) ** 0.5 / q
    f_lo = f0 * (-x + (x * x + 4) ** 0.5) / 2
    f_hi = f0 * (x + (x * x + 4) ** 0.5) / 2
    text(call(saver, "sweep_configure",
              {"start_hz": 100_000_000, "stop_hz": 200_000_000,
               "segments": 1}))
    band = text(call(saver, "sweep_run"))["s21"]["minus_3db"]
    assert band["edges_interpolated"] is True
    assert not band["open_low"] and not band["open_high"]
    assert abs(band["bandwidth_hz"] - (f_hi - f_lo)) / (f_hi - f_lo) < 0.02
    assert abs(band["center_hz"] - f0) / f0 < 0.01


def test_stop_revokes_control(saver):
    _, window, _ = saver
    window.mcp.control.allow(True)
    window.mcp.control.stop()
    result = call(saver, "sweep_run")
    assert is_error(result)
    assert window.mcp.control.entries[-1].outcome == "denied"
    stop = next(e for e in reversed(window.mcp.control.entries)
                if e.tool == "STOP")
    assert stop.outcome == "stopped"
    assert stop.line().endswith(
        "STOP() -> pysäytetty: käyttäjä painoi STOP, AI-ohjaus on pois"
    )



def test_http_requires_token(saver):
    httpx = pytest.importorskip("httpx")
    qapp, _, svc = saver
    url = svc.start_http(port=18765, token="testtoken")

    async def go():
        async with httpx.AsyncClient() as http:
            for _ in range(100):
                try:
                    missing = await http.post(url, json={})
                    break
                except httpx.ConnectError:
                    await asyncio.sleep(0.1)
            foreign = await http.post(
                url,
                json={},
                headers={
                    "Authorization": "Bearer testtoken",
                    "Origin": "http://evil.example",
                },
            )
            return missing.status_code, foreign.status_code

    try:
        assert run(qapp, go, timeout=30) == (401, 403)
    finally:
        svc.stop_http()


def test_device_shell(saver):
    _, window, _ = saver
    window.mcp.control.allow(True)
    call(saver, "device_connect", {"port": "virtual"})
    out = text(call(saver, "device_shell", {"command": "version"}))
    assert "proto 1.0" in out["output"] and out["error"] is False
    assert out["ms"] >= 0
    assert text(call(saver, "device_shell", {"command": "sweep"}))["output"]

    # unlisted and wrong-class commands are refused, nothing reaches the device
    log = window.vna.shell_log
    before = len(log)
    for cmd, tool in [("reset", "device_shell"),
                      ("version; reset", "device_shell"),
                      ("sweep-avg 3", "device_shell")]:
        res = call(saver, tool, {"command": cmd})
        assert is_error(res), cmd
    assert len(log) == before

    # ACT class needs AI control
    act = text(call(saver, "device_shell_act", {"command": "sweep-avg 3"}))
    assert act["output"] == "ok: sweep-avg 3"
    window.mcp.control.allow(False)
    denied = call(saver, "device_shell_act", {"command": "sweep-avg 3"})
    assert is_error(denied)
    assert "AI-ohjaus ei ole sallittu" in denied.content[0].text
    # READ works without AI control
    assert text(call(saver, "device_shell", {"command": "info"}))["output"]
    window.mcp.control.allow(True)


def test_device_shell_persist_asks_user(saver):
    _, window, _ = saver
    window.mcp.control.allow(True)
    call(saver, "device_connect", {"port": "virtual"})
    before = len(window.vna.shell_log)

    async def decline(_ctx, _params):
        return mcp.types.ElicitResult(action="decline")

    res = call(saver, "device_shell_persist", {"command": "save 2"},
               elicit=decline)
    assert is_error(res)
    assert not any(c == "save 2" for c in window.vna.shell_log[before:])

    async def accept(_ctx, params):
        assert "save 2" in params.message
        assert "overwrites" in params.message  # the rule's own reason
        return mcp.types.ElicitResult(action="accept", content={"ok": True})

    out = text(call(saver, "device_shell_persist", {"command": "save 2"},
                    elicit=accept))
    assert out["output"] == "ok: save 2"


@pytest.mark.parametrize("cmd", ["usb mode storage", "config-reset",
                                 "reset dfu", "sweep-avg 4"])
def test_device_shell_persist_refuses_before_asking(saver, cmd):
    # litevna-openvna#186: a refused command must not reach the user's
    # confirmation dialog (found on the real device 11.11.)
    _, window, _ = saver
    window.mcp.control.allow(True)
    call(saver, "device_connect", {"port": "virtual"})
    before = len(window.vna.shell_log)
    asked = []

    async def accept(_ctx, params):
        asked.append(params.message)
        return mcp.types.ElicitResult(action="accept", content={"ok": True})

    res = call(saver, "device_shell_persist", {"command": cmd}, elicit=accept)
    assert is_error(res)
    assert asked == []
    assert "Käyttäjä ei hyväksynyt" not in res.content[0].text
    assert window.vna.shell_log[before:] == []


def test_device_shell_refused_on_other_firmware(saver):
    _, window, _ = saver
    window.mcp.control.allow(True)
    call(saver, "device_connect", {"port": "virtual"})
    window.vna._mcp_our_firmware = False
    try:
        res = call(saver, "device_shell", {"command": "version"})
        assert is_error(res)
        assert "Missing Linkin laiteohjelmistolla" in res.content[0].text
    finally:
        del window.vna._mcp_our_firmware


def test_device_shell_and_sweep_do_not_mix_replies(saver):
    """100 device_shell commands with a sweep between every tenth, in ONE client session (as a real client works): every
    shell reply must be its own command's output, not sweep data. Not a sweep between every command: 50 sweeps (each starts
    and ends the Qt sweep worker thread) made Python 3.11 abort at interpreter shutdown, after the tests had passed, with a
    refcount error in a C extension; ten sweeps do not."""
    qapp, window, svc = saver
    window.mcp.control.allow(True)
    call(saver, "device_connect", {"port": "virtual"})
    call(saver, "sweep_configure", {"start_hz": 3_600_000,
                                    "stop_hz": 30_000_000})
    cmds = {"sweep": "3600000 30000000 101", "version": "Version 1.0.0\nproto 1.0"}

    async def go():
        async with Client(svc.server) as c:
            await c.call_tool("sweep_run", {})   # the stub reports the last sweep range
            for i in range(100):
                if i % 10 == 9:
                    res = await c.call_tool("sweep_run", {})
                    assert not is_error(res), (i, res.content[0].text)
                cmd = "sweep" if i % 2 == 0 else "version"
                res = await c.call_tool("device_shell", {"command": cmd})
                assert not is_error(res), (i, res.content[0].text)
                out = json.loads(res.content[0].text)
                assert out["output"] == cmds[cmd], (i, cmd, out)

    run(qapp, go, timeout=240)


def test_device_input_needs_the_separate_ui_permission(saver):
    _, window, _ = saver
    ctl = window.mcp.control
    ctl.allow(True)
    call(saver, "device_connect", {"port": "virtual"})
    ctl.allow_input(False)
    log = window.vna.shell_log
    before = len(log)
    res = call(saver, "device_input", {"command": "input key 28 00 down"})
    assert is_error(res)
    assert "käyttöliittymän ohjaus ei ole sallittu" in res.content[0].text
    assert len(log) == before                      # nothing reached the device
    assert ctl.entries[-1].outcome == "denied"
    # the shell tools do not take input events either
    res = call(saver, "device_shell_act", {"command": "input key 28 00 down"})
    assert is_error(res) and "device_input" in res.content[0].text
    assert len(log) == before


def test_device_input_works_with_permission_and_is_logged(saver):
    _, window, _ = saver
    ctl = window.mcp.control
    ctl.allow(True)
    call(saver, "device_connect", {"port": "virtual"})
    assert ctl.allow_input(True)
    # the first shell call also probes the firmware ("version"): do it before counting
    call(saver, "device_shell", {"command": "version"})
    log = window.vna.shell_log
    before = len(log)
    out = text(call(saver, "device_input", {"command": "input key 28 00 down"}))
    assert out["output"] == "ok: input key 28 00 down"
    text(call(saver, "device_input", {"command": "input key 28 00 up"}))
    assert log[before:] == ["input key 28 00 down", "input key 28 00 up"]
    logged = [e for e in ctl.entries if e.tool == "device_input"]
    assert [e.outcome for e in logged[-2:]] == ["ok", "ok"]
    # only input events: other commands are refused and not sent
    before = len(log)
    for cmd in ("reset", "version", "sweep-avg 3", "input key 28 00 down; reset"):
        assert is_error(call(saver, "device_input", {"command": cmd})), cmd
    assert len(log) == before


def test_device_input_permission_ends_on_stop_and_on_reconnect(saver):
    _, window, _ = saver
    ctl = window.mcp.control
    ctl.allow(True)
    call(saver, "device_connect", {"port": "virtual"})
    assert ctl.allow_input(True)
    ctl.stop()                                     # STOP revokes both
    ctl.allow(True)
    assert not ctl.input_allowed
    res = call(saver, "device_input", {"command": "input key 28 00 down"})
    assert is_error(res)
    # a dropped or new connection ends it: disconnect, reconnect, still denied
    assert ctl.allow_input(True)
    call(saver, "device_disconnect")
    assert not ctl.input_allowed
    call(saver, "device_connect", {"port": "virtual"})
    assert not ctl.input_allowed                   # must be granted again
    before = len(window.vna.shell_log)
    res = call(saver, "device_input", {"command": "input key 28 00 down"})
    assert is_error(res)
    assert len(window.vna.shell_log) == before
    assert any("laiteyhteys vaihtui" in e.detail for e in ctl.entries
               if e.tool == "ui_control")
    assert ctl.allow_input(True)                   # granting again works


def test_device_menus_by_id(saver):
    _, window, _ = saver
    ctl = window.mcp.control
    ctl.allow(True)
    call(saver, "device_connect", {"port": "virtual"})
    ctl.allow_input(False)
    tree = text(call(saver, "menu_tree"))          # reading needs no permission
    assert [m["id"] for m in tree["menus"]] == ["main", "sweep"]
    assert text(call(saver, "menu_state"))["view"] == "closed"
    log = window.vna.shell_log
    before = len(log)
    for tool, args in (("menu_open", {"menu_id": "sweep"}),
                       ("menu_press", {"button_id": "sweep.start"}),
                       ("menu_press_confirm", {"button_id": "restart"})):
        assert is_error(call(saver, tool, args)), tool
    assert len(log) == before                      # nothing reached the device

    assert ctl.allow_input(True)
    assert text(call(saver, "menu_open", {"menu_id": "sweep"}))["menu"] == "sweep"
    state = text(call(saver, "menu_press", {"button_id": "sweep.start"}))
    assert (state["menu"], state["button"]) == ("sweep", "sweep.start")
    real = window.vna.exec_command                 # a press that measures

    def busy(command, wait=0.0):
        if command == "menu state":
            raise OSError("too many retries")
        return real(command, wait)

    window.vna.exec_command = busy
    out = text(call(saver, "menu_press", {"button_id": "sweep.start"}))
    window.vna.exec_command = real
    assert out["pressed"] == "sweep.start" and out["view"] is None
    res = call(saver, "menu_press", {"button_id": "restart"})
    assert is_error(res) and "menu_press_confirm" in res.content[0].text
    assert is_error(call(saver, "menu_press", {"button_id": "nothing"}))
    before = len(log)
    res = call(saver, "menu_press", {"button_id": "restart confirm"})
    assert is_error(res) and len(log) == before    # the word cannot be slipped in
    assert text(call(saver, "menu_open"))["view"] == "closed"

    async def decline(_ctx, _params):
        return mcp.types.ElicitResult(action="decline")

    async def accept(_ctx, params):
        assert "restart" in params.message
        return mcp.types.ElicitResult(action="accept", content={"ok": True})

    before = len(log)
    assert is_error(call(saver, "menu_press_confirm", {"button_id": "restart"},
                         elicit=decline))
    assert is_error(call(saver, "menu_press_confirm", {"button_id": "bad id"},
                         elicit=accept))
    assert len(log) == before
    out = text(call(saver, "menu_press_confirm", {"button_id": "restart"},
                    elicit=accept))
    assert out == {"pressed": "restart"}
    assert log[before:] == ["menu press restart confirm"]


def test_paint_on_the_device(saver):
    _, window, _ = saver
    ctl = window.mcp.control
    ctl.allow(True)
    call(saver, "device_connect", {"port": "virtual"})
    screen = window.vna.serial.screen

    def paint(tool, **args):
        res = call(saver, tool, args)
        assert not is_error(res), res.content[0].text
        return text(res)

    def shot():
        res = call(saver, "paint_screenshot")
        assert not is_error(res), res.content[0].text
        img, note = res.content
        assert note.text.startswith("device screen, 0 pixels"
                                    if screen.on else "canvas")
        return QImage.fromData(base64.b64decode(img.data))

    # drawn first, shown then, and later strokes go there at once
    assert paint("paint_rect", x=0, y=0, width=480, height=320,
                 colour="#102040") == {"on_device": False, "why": ""}
    assert not screen.on and shot().pixelColor(5, 5).name() == "#102040"
    assert paint("paint_show")["on_device"] and screen.on
    paint("paint_line", x1=0, y1=319, x2=479, y2=319, colour="#FC0000")
    size = paint("paint_text", x=100, y=100, text="VNA 6 GHz", size=40)
    assert size["on_device"] and size["width"] > size["height"] > 10
    paint("paint_fill", x=300, y=10, colour="#00FC00")
    assert tuple(screen.px[319, 240]) == (0xFC, 0, 0)
    assert tuple(screen.px[10, 10]) == (0, 0xFC, 0)
    assert (screen.px[100:150, 100:300].min(axis=2) > 200).any()  # the text
    seen = shot()
    assert seen.pixelColor(10, 10).name() == "#00fc00"
    window.mcp.service.api._paint_tick()
    assert screen.on

    folder = window.mcp.service.api.workspace
    folder.mkdir(parents=True, exist_ok=True)
    picture = QImage(20, 10, QImage.Format.Format_RGB32)
    picture.fill(0xFFFC00FC)
    assert picture.save(str(folder / "logo.png"))
    out = paint("paint_image", path="logo.png", x=40, y=50, width=60)
    assert (out["width"], out["height"]) == (60, 30)
    assert tuple(screen.px[65, 70]) == (0xFC, 0, 0xFC)
    assert tuple(screen.px[81, 70]) == (0, 0xFC, 0)
    for tool, args in (
        ("paint_image", {"path": "../logo.png"}),
        ("paint_image", {"path": "no.png"}),
        ("paint_line", {"x1": 0, "y1": 0, "x2": 5, "y2": 5, "size": 99}),
        ("paint_rect", {"x": 0, "y": 0, "width": 5, "height": 5,
                        "colour": "red"}),
        ("paint_text", {"x": 0, "y": 0, "text": "two\nlines"}),
    ):
        assert is_error(call(saver, tool, args)), tool
    assert screen.on

    # a press on the device ends it; the canvas is kept
    screen.end("preview: off (a press on the device)")
    out = paint("paint_line", x1=0, y1=0, x2=9, y2=0, colour="#FFFFFF")
    assert not out["on_device"] and "press" in out["why"]
    assert is_error(call(saver, "paint_fill",
                         {"x": 480, "y": 0, "colour": "#000000"}))
    assert paint("paint_show")["on_device"]
    assert tuple(screen.px[0, 5]) == (0xFC, 0xFC, 0xFC)
    assert paint("paint_show", on=False) == {"on_device": False, "why": ""}
    assert not screen.on

    # anything else that takes the port, and STOP, end it too
    assert paint("paint_show")["on_device"]
    with window.vna.serial.lock:
        assert not screen.on
    assert paint("paint_show")["on_device"]
    ctl.stop()
    window.mcp.service.api._paint_tick()
    assert not screen.on
    assert is_error(call(saver, "paint_show"))


def test_data_at_parameter(saver):
    _, window, _ = saver
    window.mcp.control.allow(True)
    call(saver, "device_connect", {"port": "virtual"})
    call(saver, "sweep_configure", {"start_hz": 140_000_000, "stop_hz": 146_000_000})
    text(call(saver, "sweep_run"))
    both = text(call(saver, "data_at", {"freq_hz": 143_000_000}))
    assert list(both)[0] == "s21" and "s11" in both
    only = text(call(saver, "data_at", {"freq_hz": 143_000_000, "parameter": "s21"}))
    assert list(only) == ["s21"]
    assert only["s21"]["db"] == both["s21"]["db"]
    assert isinstance(both["s21"]["interpolated"], bool) and both["s21"]["step_hz"] > 0
    # exactly at a measured point: that point, not interpolated
    pt = text(call(saver, "data_points", {"parameter": "s21", "max_points": 5}))["points"][1]
    at_pt = text(call(saver, "data_at", {"freq_hz": pt["freq_hz"], "parameter": "s21"}))
    assert at_pt["s21"]["interpolated"] is False and at_pt["s21"]["db"] == pt["db"]
    # between two measured points: interpolated, with the spacing of the points used
    mid = text(call(saver, "data_at", {"freq_hz": 143_030_000, "parameter": "s21"}))
    assert mid["s21"]["interpolated"] is True and mid["s21"]["freq_hz"] == 143_030_000
    # outside the sweep: an error that says what to do, not the value of the edge point
    far = call(saver, "data_at", {"freq_hz": 500_000_000, "parameter": "s21"})
    assert is_error(far) and "ulkopuolella" in far.content[0].text
    only11 = text(call(saver, "data_at", {"freq_hz": 143_000_000, "parameter": "s11"}))
    assert list(only11) == ["s11"]


def test_unknown_argument_refused(saver):
    """A guessed parameter is an error, not a silent "ok" (the model
    would believe it was used)."""
    _, window, _ = saver
    window.mcp.control.allow(True)
    call(saver, "device_connect", {"port": "virtual"})
    before = text(call(saver, "sweep_get"))["start_hz"]
    result = call(saver, "sweep_configure",
                  {"start_hz": before + 1_000_000, "bogus_param": 123})
    assert is_error(result)
    msg = result.content[0].text
    assert "Tuntematon parametri bogus_param" in msg
    assert "start_hz" in msg and "stop_hz" in msg
    # nothing was applied
    assert text(call(saver, "sweep_get"))["start_hz"] == before
    # a tool without parameters says so
    none = call(saver, "marker_add", {"freq_hz": 14_200_000})
    assert is_error(none)
    assert "ei parametreja" in none.content[0].text


def test_schema_forbids_additional_properties(saver):
    qapp, _, svc = saver

    async def go():
        async with Client(svc.server) as c:
            return (await c.list_tools()).tools

    for tool in run(qapp, go):
        schema = getattr(tool, "input_schema", None) or tool.inputSchema
        assert schema.get("additionalProperties") is False, tool.name


def test_persist_without_confirmation_channel(saver):
    """Headless with a client that cannot be asked: refused with a
    reason, not as if the user had said no."""
    _, window, _ = saver
    window.mcp.control.allow(True)
    result = call(saver, "file_export_touchstone", {"path": "noask.s1p"})
    assert is_error(result)
    msg = result.content[0].text
    assert "Kuittausta ei voitu pyytää" in msg
    assert "ei hyväksynyt" not in msg
    assert not (window.mcp.service.api.workspace / "noask.s1p").exists()
    entry = window.mcp.control.entries[-1]
    assert entry.outcome == "denied"
    assert entry.detail == "kuittausta ei voitu pyytää"


def test_virtual_device_screenshot(saver):
    """VirtualVNA has a simulated 480x320 screen. The same range gives
    the same image (no noise), another range a different one."""
    _, window, _ = saver
    window.mcp.control.allow(True)
    call(saver, "device_connect", {"port": "virtual"})
    call(saver, "sweep_configure",
         {"start_hz": 10_000_000, "stop_hz": 20_000_000, "segments": 1})
    call(saver, "sweep_run")  # the device's range follows the sweep

    def shot():
        result = call(saver, "device_screenshot")
        assert not is_error(result), result.content[0].text
        img = result.content[0]
        assert img.type == "image"
        return img.data

    first, again = shot(), shot()
    assert first == again
    image = QImage.fromData(base64.b64decode(first))
    assert (image.width(), image.height()) == (480, 320)
    yellow = sum(
        1
        for x in range(40, 480, 4)
        for y in range(24, 296, 2)
        if image.pixelColor(x, y).name() == "#ffff00"
    )
    assert yellow > 20  # the S11 trace is drawn
    call(saver, "sweep_configure",
         {"start_hz": 1_000_000, "stop_hz": 5_000_000, "segments": 1})
    call(saver, "sweep_run")
    assert shot() != first
