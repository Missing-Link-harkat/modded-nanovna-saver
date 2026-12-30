"""The device's menus by id (MCP/device_menu.py, litevna-openvna#128)."""

import pytest

from NanoVNASaver.MCP import device_menu as dm

TREE = ["[main]", "close back - CLOSE", "sweep menu - SWEEP",
        "restart action confirm RESTART", "", "[sweep]",
        "sweep.back back - BACK", "sweep.f action - TAKAISIN < 2"]


def test_tree():
    menus = dm.parse_tree(TREE)
    assert [m["id"] for m in menus] == ["main", "sweep"]
    assert menus[0]["buttons"][2] == {
        "id": "restart", "kind": "action", "label": "RESTART",
        "needs_confirmation": True}
    assert menus[1]["buttons"][1]["label"] == "TAKAISIN < 2"
    assert not menus[1]["buttons"][1]["needs_confirmation"]


@pytest.mark.parametrize("lines, why", [
    ([], "ei kertonut"),
    (["close back - CLOSE"], "ei ymmärretty"),       # a button before a menu
    (["[main]", "clo"], "ei ymmärretty"),            # cut in the middle
    (["?unknown command: menu"], "liian vanha"),
    (["?menu: a full-screen view is open"], "full-screen"),
])
def test_bad_tree_is_an_error(lines, why):
    with pytest.raises(dm.MenuError, match=why):
        dm.parse_tree(lines)


def test_state():
    assert dm.parse_state(["view=menu menu=sweep button=sweep.f loaded=1"]) == {
        "view": "menu", "menu": "sweep", "button": "sweep.f", "from_pc": True}
    assert dm.parse_state(["view=closed"]) == {
        "view": "closed", "menu": None, "button": None, "from_pc": False}
    with pytest.raises(dm.MenuError):
        dm.parse_state(["ok"])


@pytest.mark.parametrize("bad", [
    "", "sweep confirm", "restart\r\nreset", "A", ".x", "a;b", "x" * 48, "a\n"])
def test_an_id_cannot_carry_anything_else(bad):
    with pytest.raises(dm.MenuError):
        dm.command("press", bad)
    with pytest.raises(dm.MenuError):                # before the user is asked
        dm.confirm_text(bad)


def test_the_word_confirm_only_on_request():
    assert dm.command("press", "sweep.cal-2") == "menu press sweep.cal-2"
    assert dm.command("press", "restart", True) == "menu press restart confirm"
    assert "restart" in dm.confirm_text("restart")
    with pytest.raises(dm.MenuError, match="menu_press_confirm"):
        dm.check(["?menu: this one restarts, cuts the connection or changes "
                  "the calibration: menu press <id> confirm"])
