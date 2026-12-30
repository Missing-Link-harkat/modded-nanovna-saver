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
"""The device's own menus by their fixed ids (menu_* tools, litevna-openvna#128).

The firmware answers `menu tree` and `menu state` in plain lines; this module
reads them and builds the `menu open|close|press` commands. No Qt, so that it
can be tested without a display.

Which buttons need a confirmation (restart, USB mode, manual calibration ...)
is decided by the firmware: it marks them in the tree and refuses a press
without the word `confirm`. Saver sends that word only from the tool
menu_press_confirm, which asks the user first.
"""

import re

MENU_ID = re.compile(r"[a-z0-9][a-z0-9.\-]{0,46}")
_BUTTON = re.compile(r"(\S+) (menu|action|back|label) (confirm|-) (.*)")


class MenuError(ValueError):
    """Bad id, or the device refused; the message says why."""


def command(op: str, menu_id: str, confirmed: bool = False) -> str:
    """`menu <op> <id>[ confirm]`; the id must look like one."""
    if not MENU_ID.fullmatch(menu_id):
        raise MenuError(
            f"'{menu_id}' ei ole valikon tunniste. menu_tree luettelee ne "
            "(esim. sweep.cal)."
        )
    return f"menu {op} {menu_id}" + (" confirm" if confirmed else "")


def check(lines: list[str]) -> list[str]:
    """The answer without empty lines; MenuError if the device refused."""
    rows = [ln.strip() for ln in lines if ln.strip()]
    for row in rows:
        if row.startswith("?unknown command"):
            raise MenuError(
                "Laitteen ohjelmisto ei tunne menu-komentoa (liian vanha)."
            )
        if row.startswith("?menu:") and "press <id> confirm" in row:
            raise MenuError(
                "Tämä painike tarvitsee käyttäjän hyväksynnän: käytä "
                "työkalua menu_press_confirm."
            )
        if row.startswith("?"):
            raise MenuError(f"Laite ei tehnyt sitä: {row.lstrip('?')}")
    return rows


def parse_tree(lines: list[str]) -> list[dict]:
    """[{id, buttons: [{id, kind, label, needs_confirmation}]}], the main
    menu first. A line that is neither is an error, not skipped: a part of
    the menus must not look like all of them."""
    menus: list[dict] = []
    for row in check(lines):
        if row.startswith("[") and row.endswith("]"):
            menus.append({"id": row[1:-1], "buttons": []})
            continue
        m = _BUTTON.fullmatch(row)
        if not m or not menus:
            raise MenuError(f"Laitteen vastausta ei ymmärretty: '{row}'")
        menus[-1]["buttons"].append(
            {
                "id": m[1],
                "kind": m[2],
                "label": m[4],
                "needs_confirmation": m[3] == "confirm",
            }
        )
    if not menus:
        raise MenuError("Laite ei kertonut valikoitaan.")
    return menus


def parse_state(lines: list[str]) -> dict:
    """{view, menu, button, from_pc}; menu and button are None outside a menu."""
    for row in check(lines):
        if row.startswith("view="):
            got = dict(w.split("=", 1) for w in row.split() if "=" in w)
            return {
                "view": got["view"],
                "menu": got.get("menu"),
                "button": got.get("button"),
                "from_pc": got.get("loaded") == "1",
            }
    raise MenuError("Laite ei kertonut valikon tilaa.")


def confirm_text(button_id: str) -> str:
    """The question to the user; a bad id fails before anything is asked."""
    command("press", button_id, True)
    return (
        f"Tekoäly haluaa painaa laitteen valikon painiketta {button_id}. "
        "Laite on merkinnyt sen riskialttiiksi: se voi käynnistää laitteen "
        "uudelleen, katkaista USB-yhteyden tai muuttaa kalibrointia. "
        "Sallitaanko?"
    )
