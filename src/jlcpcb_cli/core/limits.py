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
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum

from jlcpcb_cli.core.form_options import Selection, outer_copper_weights

# efabb stencilPlyDisabled() (~35601): while the holiday restrictions are on,
# thicknesses up to 0.6 mm are disabled.
_HOLIDAY_MAX_THIN = 0.6
# efabb (~32886): with the gold thickness switch off the form sends 1 U".
_THIN_GOLD = '1 U"'
# efabb Ki (~26040) offers 2.5 oz and heavier only to accounts with the heavy
# copper permission.
_HEAVY_COPPER = 2.5
# efabb jl (~24301): the outer copper weights the heavy copper restriction
# hides, by layer count and thickness.
_RESTRICTED_OUTER_COPPER: Mapping[tuple[int, float], tuple[float, ...]] = {
    (2, 2.0): (2.5, 3.5),
    (2, 1.6): (2.5,),
}


class Gate(StrEnum):
    """An account permission the form reads before offering some values."""

    # efabb getAdornBestrowOpenCustomer (~27253): closed, the form hides the
    # via covering row (~40997) and sets Tented.
    VIA_COVERING = "via covering"
    # efabb checkWhiteByCodeList cuprum_thickness_limit (~29813-29834),
    # which Ki (~26040) reads before offering 2.5 oz and heavier.
    HEAVY_COPPER = "heavy copper"
    # efabb getSmtStandardOpenCustomer (~31276): closed, the Standard button
    # is disabled (~13215).
    STANDARD_PCBA = "Standard PCBA"
    # efabb getSmtStandardDoubleOpenCustomer (~31213): closed, the Both Sides
    # button is hidden (~13292).
    BOTH_SIDES = "assembly on both sides"
    # efabb getSmtConfirmFileOpenCustomer (~31183): closed, the Confirm Parts
    # Placement row is hidden (~13622).
    CONFIRM_PLACEMENT = "Confirm Parts Placement"
    # efabb checkWhiteList/smt_fixture_storage (~12191): closed, both the
    # Stencil Storage and Fixture Storage rows are hidden (~13669).
    STORAGE = "stencil and fixture storage"


@dataclass(frozen=True, slots=True)
class _Gated:
    """A config value that needs a gate open."""

    key: str
    gate: Gate
    needs: Callable[[Selection], bool]
    # What to set instead, as the message says it.
    instead: str


_GATED = (
    _Gated(
        "pcb.via_covering",
        Gate.VIA_COVERING,
        lambda s: s["pcb.via_covering"] != "Tented",
        'set "Tented"',
    ),
    _Gated(
        "pcb.outer_copper_weight",
        Gate.HEAVY_COPPER,
        lambda s: float(s["pcb.outer_copper_weight"]) >= _HEAVY_COPPER,
        "set 1 or 2",
    ),
    _Gated(
        "pcba.type",
        Gate.STANDARD_PCBA,
        lambda s: s["pcba.type"] == "Standard",
        'set "Economic"',
    ),
    _Gated(
        "pcba.side",
        Gate.BOTH_SIDES,
        lambda s: s["pcba.side"] == "Both Sides",
        'set "Top Side" or "Bottom Side"',
    ),
    _Gated(
        "pcba.confirm_parts_placement",
        Gate.CONFIRM_PLACEMENT,
        lambda s: s["pcba.confirm_parts_placement"] is True,
        "set false",
    ),
    _Gated(
        "pcba.stencil_storage",
        Gate.STORAGE,
        lambda s: s["pcba.stencil_storage"] is True,
        "set false",
    ),
    _Gated(
        "pcba.fixture_storage",
        Gate.STORAGE,
        lambda s: s["pcba.fixture_storage"] is True,
        "set false",
    ),
)


@dataclass(frozen=True, slots=True)
class OrderLimits:
    """What ``order/getOrderMaxDimensions`` gives the form."""

    # Whether the form sends the chosen gold thickness.
    gold_thickness_switch: bool
    # addOrderProhibitTechnologyFlag "yes", kept as form.holiday (~30910).
    holiday: bool


def _quoted(text: str) -> str:
    return json.dumps(text, ensure_ascii=False)


def _value(key: str, s: Selection) -> str:
    value = s[key]
    if key == "pcb.outer_copper_weight":
        return f"{float(value):g} oz"
    if isinstance(value, bool):
        return "true" if value else "false"
    return _quoted(str(value))


def gates_needed(s: Selection) -> list[Gate]:
    """The gates the config's values need, each once, in a fixed order."""
    return list(dict.fromkeys(g.gate for g in _GATED if g.needs(s)))


def gate_problems(open_gates: Mapping[Gate, bool], s: Selection) -> list[str]:
    """The values whose gate is closed; ``open_gates`` holds those asked."""
    return [
        f"{g.key}: {_value(g.key, s)} needs JLCPCB's {g.gate} permission, which "
        f"this account does not have; {g.instead}"
        for g in _GATED
        if g.needs(s) and not open_gates[g.gate]
    ]


def _restricted_weights(s: Selection) -> tuple[float, ...]:
    return _RESTRICTED_OUTER_COPPER.get(
        (int(s["pcb.layers"]), float(s["pcb.thickness"])), ()
    )


def copper_restriction_applies(s: Selection) -> bool:
    """Whether the heavy copper restriction would hide the config's weight,
    so that its server switch decides."""
    return float(s["pcb.outer_copper_weight"]) in _restricted_weights(s)


def copper_restriction_problems(restricted: bool, s: Selection) -> list[str]:
    """The outer copper weight while the restriction is on.

    efabb Nl/Ml (~24308-24326) hide the restricted weights from Ki's list.
    """
    if not (restricted and copper_restriction_applies(s)):
        return []
    layers, thickness = int(s["pcb.layers"]), float(s["pcb.thickness"])
    hidden = _restricted_weights(s)
    offered = [w for w in outer_copper_weights(layers, thickness) if w not in hidden]
    copper = float(s["pcb.outer_copper_weight"])
    return [
        f"pcb.outer_copper_weight: {copper:g} oz is not offered for a {layers}-layer "
        f"board of {thickness:.1f} mm while JLCPCB restricts heavy copper; "
        "choose one of: " + ", ".join(f"{w:g}" for w in offered)
    ]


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
