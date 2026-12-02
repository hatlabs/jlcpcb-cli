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
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from enum import StrEnum

from jlcpcb_cli.core.form_options import JsonValue, Selection, outer_copper_weights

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
class Size:
    """A board's or panel's size."""

    length_mm: float
    width_mm: float

    def __str__(self) -> str:
        return f"{self.length_mm:g} x {self.width_mm:g} mm"


@dataclass(frozen=True, slots=True)
class EconomicEntry:
    """An order Economic PCBA takes: an entry of ``order/getSmtOrderConfig``,
    each field as JavaScript's String() gives it, as efabb ka() compares it."""

    fields: Mapping[str, str]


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


def js_string(value: JsonValue) -> str:
    """``value`` as JavaScript's String() gives it."""
    match value:
        case None:
            return "null"
        case bool():
            return "true" if value else "false"
        case float() if value.is_integer():
            return str(int(value))
        case int() | float():
            return repr(value)
        case str():
            return value
        case _:
            return json.dumps(value, ensure_ascii=False)


_LEADING_INT = re.compile(r"\s*([+-]?\d+)")


def _parse_int(text: str) -> int | None:
    """JavaScript's parseInt(), with None for NaN."""
    match = _LEADING_INT.match(text)
    return int(match.group(1)) if match else None


def _number_or_zero(text: str) -> Decimal:
    """JavaScript's ``Number(text) || 0``."""
    try:
        number = Decimal(text.strip() or "0")
    except InvalidOperation:
        return Decimal(0)
    return number if number.is_finite() else Decimal(0)


# efabb ka() (~27461): fields that list the values an entry takes.
_LISTED = ("adornBestrow", "adornPut", "cuprumThickness")
_SIZE_FIELDS = ("minLengthWidth", "maxLengthWidth")
# efabb ka() takes the size fields in cm.
_MM_PER_CM = 10
_ECONOMIC_FROM_LAYERS_WITH_HOLE = 4


def _economic_panel(form: Mapping[str, JsonValue], size: Size) -> tuple[Decimal, Decimal]:
    """The two sides efabb ka() (~27465-27471) judges.

    Panel by Customer with columns and rows multiplies them by the width
    and length; any other order takes the panel, which for the delivery
    formats the config offers is the board.
    """
    columns = form.get("customerSestencilX")
    rows = form.get("customerSestencilY")
    if columns and rows and js_string(form.get("customerSestencilType")) == "2":
        return (
            _number_or_zero(js_string(columns)) * Decimal(str(size.width_mm)),
            _number_or_zero(js_string(rows)) * Decimal(str(size.length_mm)),
        )
    return Decimal(str(size.length_mm)), Decimal(str(size.width_mm))


def _smallest_hole(form: Mapping[str, JsonValue]) -> str | None:
    """The chosen minimum via hole size, as efabb ka() reads it."""
    active = form.get("advancedOptionsActive")
    for option in active if isinstance(active, list) else []:
        if isinstance(option, dict) and option.get("serviceConfigCode") == "MVHC":
            show = option.get("configOptionShow")
            return show.lower() if isinstance(show, str) else None
    return None


def _takes(
    entry: EconomicEntry,
    form: Mapping[str, JsonValue],
    size: Size | None,
    *,
    quantity: bool,
) -> bool:
    """Whether the entry takes the order, as efabb ka() (~27456-27540) judges.

    Without ``size`` the size fields are passed over; without ``quantity``,
    maxStencilCounts is.
    """
    for key, wanted in entry.fields.items():
        if key == "maxStencilCounts" and not quantity:
            continue
        if key in _SIZE_FIELDS and size is None:
            continue
        sent = form.get(key)
        value = "" if sent is None else js_string(sent)
        if key == "stencilPly" and "." not in wanted:
            wanted += ".0"
        match key:
            case "maxStencilCounts":
                boards = _parse_int(js_string(form.get("stencilCounts")))
                most = _parse_int(wanted)
                ok = boards is not None and most is not None and boards <= most
            case "smallestHole":
                layers = _parse_int(js_string(form.get("stencilLayer"))) or 0
                hole = _smallest_hole(form)
                ok = (
                    layers < _ECONOMIC_FROM_LAYERS_WITH_HOLE
                    or not wanted
                    or (hole is not None and hole in wanted)
                )
            case _ if key in _LISTED:
                ok = value in wanted if wanted else wanted == value
            case "minLengthWidth" | "maxLengthWidth":
                if not wanted:
                    continue
                sides = wanted.split("x")
                # efabb breaks out of the entry on a size it cannot read.
                if len(sides) != 2 or size is None:
                    return False
                a, b = (_number_or_zero(side) * _MM_PER_CM for side in sides)
                n, r = _economic_panel(form, size)
                if key == "minLengthWidth":
                    ok = (n >= a and r >= b) or (r >= a and n >= b)
                else:
                    ok = (n <= a and r <= b) or (r <= a and n <= b)
            case "selectPatch":
                ok = not (form.get("patchType") == "no" and wanted != "1")
            case "halfHole":
                ok = wanted == form.get("castellatedHoles")
            case "goldFingerBevel":
                bevel = form.get("goldFingerBevel")
                beveled = isinstance(bevel, (int, float)) and bevel >= 1
                ok = wanted == ("1" if beveled else "0")
            case _:
                ok = wanted != "" and wanted == value
        if not ok:
            return False
    return True


def economic_problems(
    entries: Sequence[EconomicEntry],
    form: Mapping[str, JsonValue],
    s: Selection,
    size: Size | None = None,
) -> list[str]:
    """Economic PCBA against JLCPCB's list of the orders it takes.

    efabb wa() (~27566) and ka() set isCanSmt, without which the Economic
    button is disabled (~13166): no entry of the list may take the order,
    and an empty list takes none. ``form`` is the form state; without
    ``size`` the size fields are passed over.
    """
    if s["pcba.type"] != "Economic":
        return []
    if any(_takes(e, form, size, quantity=True) for e in entries):
        return []
    economic = 'pcba.type: "Economic"'
    most = [
        n
        for e in entries
        if _takes(e, form, size, quantity=False)
        and (n := _parse_int(e.fields.get("maxStencilCounts", ""))) is not None
    ]
    if most:
        return [
            f"{economic} takes at most {max(most)} of these boards, and "
            f'pcb.quantity is {s["pcb.quantity"]}; set "Standard"'
        ]
    board = "this board" if size is None else f"a {size} board"
    return [f'{economic} is not offered for {board}; set "Standard"']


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
