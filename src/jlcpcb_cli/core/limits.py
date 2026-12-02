"""JLCPCB's server-side limits on an order, as its order form applies them.

The order form reads limits from JLCPCB that change over time or differ by
account. ``submit`` asks for those a config needs and these functions judge
the config against the answers: the stage B ones before the gerbers are
uploaded, the stage C ones once gerber detection has given the board's size.
Each problem starts with the config key at fault and says what to set.

Citations follow form_options: ``efabb`` is the form bundle
``efabb27055d0124497bc.js`` and ``~N`` a line of the prettified bundle.
"""

import json
from collections.abc import Sequence
from dataclasses import dataclass

from jlcpcb_cli.core.form_options import Selection

# efabb stencilPlyDisabled() (~35601): while the holiday restrictions are on,
# thicknesses up to 0.6 mm are disabled.
_HOLIDAY_MAX_THIN = 0.6
# efabb (~32886): with the gold thickness switch off the form sends 1 U".
_THIN_GOLD = '1 U"'


@dataclass(frozen=True, slots=True)
class OrderLimits:
    """What ``order/getOrderMaxDimensions`` gives the form."""

    # Whether the form sends the chosen gold thickness.
    gold_thickness_switch: bool
    # addOrderProhibitTechnologyFlag "yes", kept as form.holiday (~30910).
    holiday: bool


def _quoted(text: str) -> str:
    return json.dumps(text, ensure_ascii=False)


def _thicknesses(values: Sequence[float]) -> str:
    return ", ".join(f"{mm:.1f}" for mm in values)


def thickness_problems(
    offered: Sequence[float], limits: OrderLimits, s: Selection
) -> list[str]:
    """The thickness against the list efabb Ya() shows for the layer count.

    ``offered`` holds the list's thicknesses with chooseFlag; a thickness
    without it is a disabled button (~37628).
    """
    layers, thickness = int(s["pcb.layers"]), float(s["pcb.thickness"])
    if not offered:
        return [f"pcb.thickness: JLCPCB offers no thickness for {layers}-layer boards"]
    open_now = [
        mm for mm in offered if not (limits.holiday and mm <= _HOLIDAY_MAX_THIN)
    ]
    if thickness not in offered:
        return [
            f"pcb.thickness: {thickness:.1f} mm is not offered for {layers}-layer "
            f"boards; choose one of: {_thicknesses(open_now)}"
        ]
    if thickness not in open_now:
        return [
            f"pcb.thickness: {thickness:.1f} mm is not offered while JLCPCB's "
            f"holiday restrictions are on; choose one of: {_thicknesses(open_now)}"
        ]
    return []


def holiday_problems(limits: OrderLimits, s: Selection) -> list[str]:
    # efabb Yellow button (~38097): disabled while the holiday restrictions
    # are on.
    if limits.holiday and s["pcb.color"] == "Yellow":
        return [
            'pcb.color: "Yellow" is not offered while JLCPCB\'s holiday '
            "restrictions are on; choose another color"
        ]
    return []


def gold_thickness_problems(limits: OrderLimits, s: Selection) -> list[str]:
    gold = s.get("pcb.gold_thickness")
    if gold is not None and gold != _THIN_GOLD and not limits.gold_thickness_switch:
        return [
            f"pcb.gold_thickness: {_quoted(str(gold))} needs JLCPCB's gold "
            f"thickness switch, which is off; set {_quoted(_THIN_GOLD)}"
        ]
    return []


def assembly_quantity_problems(max_boards: int | None, s: Selection) -> list[str]:
    """The PCB quantity against getOrderSmtMaxQty's smtPcbMaxStencilCounts.

    efabb re (~11738) compares the PCB quantity, not the assembled one, and
    a missing or zero limit sets none; the PCBA switch then refuses
    assembly (~12467).
    """
    boards = int(s["pcb.quantity"])
    if max_boards and boards > max_boards:
        return [
            f"pcb.quantity: JLCPCB assembles orders of at most {max_boards} "
            f"boards; set {max_boards} or fewer"
        ]
    return []
