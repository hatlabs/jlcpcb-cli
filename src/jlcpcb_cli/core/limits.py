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
import math
import re
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from decimal import ROUND_CEILING, ROUND_HALF_UP, Decimal, InvalidOperation
from enum import StrEnum

from jlcpcb_cli.core.form_options import (
    ELECTRICAL_REPORT,
    NICKEL_REPORT,
    STANDARD_VIA,
    ConfigValue,
    JsonValue,
    Selection,
    chosen_reports,
    number,
    outer_copper_weights,
    remove_reports,
    ruled_out_by,
    whole,
)
from jlcpcb_cli.core.smt import CURRENCY

# The order types JLCPCB's quote names, the only ones efabb compares
# orderType with (~29350-29365, ba() ~27349).
EXAMPLE, BATCH = "example", "batch"
ORDER_TYPES = (EXAMPLE, BATCH)

# efabb stencilPlyDisabled() (~35601): while the holiday restrictions are on,
# thicknesses up to 0.6 mm are disabled.
_HOLIDAY_MAX_THIN = 0.6
# efabb (~32886): with the gold thickness switch off the form sends 1 U".
_THIN_GOLD = '1 U"'
# efabb validateStencilSize (Q, ~11672) and the castellated holes button
# (~42255-42263): the shortest side, in mm, they take.
_MIN_ASSEMBLED_SIDE = 10
_MIN_CASTELLATED_SIDE = 10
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

    # The shared module's checkOrderPlateBrand, which the store keeps as
    # isOpenPlateBrand (efabb ~26652): closed, the form shows no material
    # list (~38529) and asks for none (~34128), and Material Type is the
    # FT155 service, which the CLI does not offer.
    PLATE_BRAND = "plate brand"
    # efabb getAdornBestrowOpenCustomer (~27253): closed, the form hides the
    # via covering row (~40997) and sets Tented.
    VIA_COVERING = "via covering"
    # efabb checkWhiteByCodeList cuprum_thickness_limit (~29813-29834),
    # which Ki (~26040) reads before offering 2.5 oz and heavier.
    HEAVY_COPPER = "heavy copper"
    # efabb checkWhiteByCodeList impedance_tolerance_white_list (~29814,
    # ~29835), impedanceToleranceWhite (~26796): closed, the form hides the
    # whole Impedance Control row (~39785).
    IMPEDANCE = "impedance tolerance"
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
    # efabb queryPcbOrderServiceExtConfig's ulConfigInfo.whiteListFlag
    # (~31247), isUlMarkWhite: closed, the UL Marking row is hidden
    # (~25554, ~42811). The row also needs the plate brand gate, which
    # Material Type needs for every board.
    UL_MARKING = "UL marking"
    # efabb checkWhiteByCodeList smt_paper_limit (~29836), isOpenSmtPpbp:
    # closed, with PCBA on, Superb Quality and Paper between PCBs "Yes" are
    # disabled on batch orders (~43814-43832) and reset (~27938-27961); on
    # example orders they are disabled whatever the gate.
    PAPER = "Paper between PCBs"
    # efabb checkWhiteList/smtPersonalList (~12153), isSmtPersonalWhite:
    # closed, the PCBA panel asks for no advanced list (~12090-12100) and
    # shows none of the PCBA advanced options. Every order the CLI makes
    # sends them.
    PCBA_ADVANCED = "PCBA advanced options"
    # efabb checkInspectionReportWhiteUser (~26948), openInspectReport:
    # closed, the Inspection Report row is hidden on FR-4 (~25173-25180,
    # ~35477).
    INSPECTION_REPORT = "inspection report"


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
        "pcb.material_type",
        Gate.PLATE_BRAND,
        lambda s: True,
        "order this board in the browser",
    ),
    _Gated(
        "pcb.via_covering",
        Gate.VIA_COVERING,
        lambda s: s["pcb.via_covering"] != "Tented",
        'set "Tented"',
    ),
    _Gated(
        "pcb.outer_copper_weight",
        Gate.HEAVY_COPPER,
        lambda s: number(s, "pcb.outer_copper_weight") >= _HEAVY_COPPER,
        "set 1 or 2",
    ),
    _Gated(
        "pcb.impedance_control",
        Gate.IMPEDANCE,
        lambda s: "pcb.impedance_control" in s,
        "order this board in the browser",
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
    _Gated(
        "pcb.ul_marking",
        Gate.UL_MARKING,
        lambda s: s["pcb.ul_marking"] != "No",
        'set "No"',
    ),
    _Gated(
        "pcb.appearance_quality",
        Gate.PAPER,
        lambda s: s["pcb.appearance_quality"] == "Superb Quality",
        'set "IPC Class 2 Standard"',
    ),
    _Gated(
        "pcb.paper_between_pcbs",
        Gate.PAPER,
        lambda s: s["pcb.paper_between_pcbs"] is True,
        "set false",
    ),
    _Gated(
        "pcb.inspection_report",
        Gate.INSPECTION_REPORT,
        lambda s: s["pcb.inspection_report"] != (),
        "set []",
    ),
)


@dataclass(frozen=True, slots=True)
class Size:
    """A board's or panel's size."""

    length_mm: float
    width_mm: float

    def __str__(self) -> str:
        return f"{self.length_mm:g} x {self.width_mm:g} mm"

    @property
    def longer(self) -> float:
        return max(self.length_mm, self.width_mm)

    @property
    def shorter(self) -> float:
        return min(self.length_mm, self.width_mm)

    def fits(self, most: "Size") -> bool:
        """Whether it fits within ``most``, turned as needed; ``most`` gives
        the longer side as its length."""
        return self.shorter <= most.width_mm and self.longer <= most.length_mm


@dataclass(frozen=True, slots=True)
class Rails:
    """The board as the draft orders it, JLCPCB's edge rails included."""

    ordered: Size
    # What the rails add to each side: increaseLength and increaseWidth.
    added: Size


@dataclass(frozen=True, slots=True)
class CopperSizeLimit:
    """Copper of ``copper_oz`` or more needs both sides under ``side_mm``."""

    side_mm: float
    copper_oz: float


@dataclass(frozen=True, slots=True)
class CopperSizeLimits:
    """What ``order/queryPcbConfigProcessLimit`` gives the form."""

    outer: CopperSizeLimit
    inner: CopperSizeLimit


@dataclass(frozen=True, slots=True)
class PlateSizeLimit:
    """What ``newShoppingCart/getPcbPlateSizeLimit`` gives for a PCBA type:
    the smallest and largest board, each with the longer side as length."""

    smallest: Size
    largest: Size


@dataclass(frozen=True, slots=True)
class EconomicEntry:
    """An order Economic PCBA takes: an entry of ``order/getSmtOrderConfig``,
    each field as JavaScript's String() gives it, as efabb ka() compares it."""

    fields: Mapping[str, str]


@dataclass(frozen=True, slots=True)
class Material:
    """An entry of ``shoppingCart/orderPlateBrand``, the material list."""

    # showTagValue: the label the form shows.
    label: str
    # tagValue: "无要求", or "TG" and the glass transition temperature.
    tag: str
    # orderPlateBrandName: "无要求" for a generic material.
    brand: str
    # plateThicknesses and stencilLayer: the thicknesses, with two decimals,
    # and the layer counts the entry is offered for, as text; "" for null.
    thicknesses: str
    layers: str


@dataclass(frozen=True, slots=True)
class Stackup:
    """An entry of ``shoppingCart/getImpedanceTemplateSettings``, the
    stackup list."""

    # showName: the label the form shows.
    name: str
    code: str
    # defaultFlag, and pricePanelFixedFeeVO's fixedFeeFlag: whether the
    # stackup is a default and carries a fixed fee on example orders.
    default: bool
    fee_on_example: bool
    # laminationType: 2 and 3 are special stackups, which rule out Economic
    # PCBA (efabb ~28589, ~27975).
    lamination: int
    # unsupportedPlateBrandTagList: the brands and tagValues of the
    # materials the stackup does not take (efabb ~26224-26231).
    unsupported: tuple[tuple[str, str], ...]


@dataclass(frozen=True, slots=True)
class OrderLimitCheck:
    """What ``shoppingCart/smtOrderLimitCheck`` answers for an order."""

    status: str
    # JLCPCB's tips, as text.
    tips: str | None
    # The pcbAType values it rules out, as text.
    ruled_out: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class OrderLimits:
    """What ``order/getOrderMaxDimensions`` gives the form."""

    # Whether the form sends the chosen gold thickness.
    gold_thickness_switch: bool
    # addOrderProhibitTechnologyFlag "yes", kept as form.holiday (~30910).
    holiday: bool
    # minLength and minWidth: the smallest board efabb checkMinSize (yi,
    # ~25948) takes.
    smallest: Size
    # orderMinHypotenuseSizeY and X: the smallest board a gold finger
    # chamfer takes.
    smallest_chamfered: Size
    # smtEconomyOrderMax* and smtStandardOrderMax*: the largest board each
    # PCBA type takes, or None for no limit.
    economic_largest: Size | None
    standard_largest: Size | None


def _quoted(text: str) -> str:
    return json.dumps(text, ensure_ascii=False)


def _value(key: str, s: Selection) -> str:
    if key == "pcb.outer_copper_weight":
        return f"{number(s, key):g} oz"
    value = s[key]
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, tuple):
        return json.dumps(list(value), ensure_ascii=False)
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
        (whole(s, "pcb.layers"), number(s, "pcb.thickness")), ()
    )


def copper_restriction_applies(s: Selection) -> bool:
    """Whether the heavy copper restriction would hide the config's weight,
    so that its server switch decides."""
    return number(s, "pcb.outer_copper_weight") in _restricted_weights(s)


def copper_restriction_problems(restricted: bool, s: Selection) -> list[str]:
    """The outer copper weight while the restriction is on.

    efabb Nl/Ml (~24308-24326) hide the restricted weights from Ki's list.
    """
    if not (restricted and copper_restriction_applies(s)):
        return []
    layers, thickness = whole(s, "pcb.layers"), number(s, "pcb.thickness")
    hidden = _restricted_weights(s)
    offered = [w for w in outer_copper_weights(layers, thickness) if w not in hidden]
    copper = number(s, "pcb.outer_copper_weight")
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


# efabb totalStencilNum (~8409-8416): a side under 70 mm takes a rail on
# each edge, of at least 5 mm and enough to reach 70 mm.
_RAILED_SIDE = Decimal(70)
_MIN_RAIL = Decimal(5)
# efabb Qo (~33980-34035): a board with both sides of 70 mm or more takes
# 10 mm on its shorter side, its length when they are equal.
_ONE_RAIL = Decimal(10)


def _railed(side: Decimal) -> Decimal:
    if side >= _RAILED_SIDE:
        return side
    rail = max(((_RAILED_SIDE - side) / 2).to_integral_value(ROUND_CEILING), _MIN_RAIL)
    return side + 2 * rail


def edge_rails(detected: Size, s: Selection) -> Rails:
    """The size the draft orders.

    efabb runs Qo, then Go (~27650, ~28033), on a Standard board whose
    fiducials JLCPCB adds (fiducials "no"). Qo rails a board with both
    sides of 70 mm or more; Go (~33925-33978) any other, each side through
    totalStencilNum.
    """
    length, width = Decimal(str(detected.length_mm)), Decimal(str(detected.width_mm))
    if s["pcba.type"] == "Standard" and s.get("pcba.fiducials") == "Added by JLCPCB":
        if length >= _RAILED_SIDE and width >= _RAILED_SIDE:
            if length <= width:
                length += _ONE_RAIL
            else:
                width += _ONE_RAIL
        else:
            length, width = _railed(length), _railed(width)
    return Rails(
        ordered=Size(float(length), float(width)),
        added=Size(
            float(length - Decimal(str(detected.length_mm))),
            float(width - Decimal(str(detected.width_mm))),
        ),
    )


def _board(ordered: Size, detected: Size) -> str:
    board = f"the board is {ordered}"
    return board if ordered == detected else f"{board} with JLCPCB's edge rails"


def assembly_size_problems(
    order: OrderLimits,
    plates: Sequence[PlateSizeLimit],
    detected: Size,
    s: Selection,
) -> list[str]:
    """The board's size against efabb smtSwitch (~12450-12477), which
    refuses assembly when PCBA is switched on: before edge rails, so on the
    gerbers' size. ``plates`` holds the plate size limits of both PCBA
    types, which Panel by Customer needs."""
    problems = []
    # efabb Q (~11672-11681).
    if detected.shorter < _MIN_ASSEMBLED_SIDE:
        problems.append(
            f"files.gerbers: JLCPCB assembles boards of at least "
            f"{_MIN_ASSEMBLED_SIDE} mm a side; the board is {detected}"
        )
    # efabb ie (~11709-11722) holds every PCBA type to the Economic limit.
    economic = order.economic_largest
    if economic is not None and not detected.fits(economic):
        problems.append(
            f"files.gerbers: JLCPCB assembles boards of at most {economic}; "
            f"the board is {detected}"
        )
    # efabb Z and ee (~11692-11702): the smaller of the two smallest boards
    # and the larger of the two largest.
    if plates and s["pcb.delivery_format"] == "Panel by Customer":
        smallest = min(plates, key=lambda p: p.smallest.length_mm).smallest
        largest = max(plates, key=lambda p: p.largest.length_mm).largest
        if (
            detected.shorter < smallest.width_mm
            or detected.longer < smallest.length_mm
            or not detected.fits(largest)
        ):
            problems.append(
                'pcb.delivery_format: JLCPCB assembles "Panel by Customer" '
                f"panels from {smallest} to {largest}; the panel is {detected}"
            )
    return problems


def board_size_problems(
    order: OrderLimits,
    copper: CopperSizeLimits,
    ordered: Size,
    detected: Size,
    s: Selection,
) -> list[str]:
    """The size the draft orders, edge rails included, against the form's
    size limits."""
    problems = []
    board = _board(ordered, detected)
    # efabb checkMinSize (yi, ~25948-25962), checked on submitting (~32372).
    smallest = order.smallest
    if ordered.longer < smallest.longer or ordered.shorter < smallest.shorter:
        problems.append(
            f"files.gerbers: JLCPCB makes boards of at least {smallest}; {board}"
        )
    # efabb (~32250-32276), on submitting. Its Economic check repeats
    # assembly_size_problems': edge rails are for Standard only.
    standard = order.standard_largest
    if s["pcba.type"] == "Standard" and standard is not None and not ordered.fits(standard):
        problems.append(
            f'pcba.type: "Standard" takes boards of at most {standard}; {board}'
        )
    # efabb castellated holes button (~42255-42263).
    if s["pcb.castellated_holes"] is True and ordered.shorter < _MIN_CASTELLATED_SIDE:
        problems.append(
            "pcb.castellated_holes: true needs both board sides of "
            f"{_MIN_CASTELLATED_SIDE} mm or more; {board}; set false"
        )
    # efabb (~28828-28836) sets a chamfer back to "No" on a smaller board.
    chamfer = s.get("pcb.gold_finger_chamfer")
    chamfered = order.smallest_chamfered
    if chamfer not in (None, "No") and (
        ordered.shorter < chamfered.width_mm or ordered.longer < chamfered.length_mm
    ):
        problems.append(
            f"pcb.gold_finger_chamfer: {_quoted(str(chamfer))} needs a board of "
            f'at least {chamfered}; {board}; set "No"'
        )
    # efabb fl and gl (~34512-34533) disable copper weights on a large board.
    for key, limit in (
        ("pcb.outer_copper_weight", copper.outer),
        ("pcb.inner_copper_weight", copper.inner),
    ):
        if (
            key in s
            and number(s, key) >= limit.copper_oz
            and ordered.longer >= limit.side_mm
        ):
            problems.append(
                f"{key}: {number(s, key):g} oz needs both board sides under "
                f"{limit.side_mm:g} mm; {board}; choose a weight under "
                f"{limit.copper_oz:g} oz"
            )
    return problems


# efabb La() (~27587-27618) reads the form state's inner copper, which
# below 4 layers keeps the 0.5 oz it starts with; the browser sent 0.5 for
# 2- and 6-layer boards alike.
_FORM_INNER_COPPER = 0.5
# efabb (~27894-27935): checkStatus "1" shows tips for the PCBA types it
# lists, "2" refuses assembly and "3" shows tips and rules out the types
# limitSmtProductType lists.
_TIPS_FOR_TYPES = "1"
_NO_ASSEMBLY = "2"
_TYPE_RULED_OUT = "3"
_PCBA_TYPES = {"Economic": "1", "Standard": "0"}


def js_number(value: JsonValue) -> int | float:
    """JavaScript's Number(value), integral values as int; NaN as 0."""
    number = float(_number_or_zero(js_string(value)))
    return int(number) if number.is_integer() else number


def order_limit_check_request(
    form: Mapping[str, JsonValue], ordered: Size
) -> dict[str, JsonValue]:
    """The body efabb La() (~27587-27618) builds from the form state, with
    the panel as ordered."""
    inner = form.get("insideCuprumThickness")
    return {
        "achieveTime": form.get("achieveDate"),
        "maxStencilCounts": _parse_int(js_string(form.get("stencilCounts"))),
        "pcbAdornColor": js_string(form.get("adornColor")),
        "pcbAdornPut": js_string(form.get("adornPut")),
        "pcbPlateType": js_string(js_number(form.get("plateType"))),
        "pcbStencilLayer": js_string(js_number(form.get("stencilLayer"))),
        "pcbThicknessType": js_string(js_number(form.get("stencilPly"))),
        "cuprumThickness": js_string(form.get("cuprumThickness")),
        "adornBestrow": js_number(form.get("adornBestrow")),
        "insideCuprumThickness": js_number(
            _FORM_INNER_COPPER if inner is None else inner
        ),
        "panelLength": js_number(ordered.length_mm),
        "panelWidth": js_number(ordered.width_mm),
    }


def _economic_ruled_out(check: OrderLimitCheck, s: Selection) -> bool:
    # efabb (~27931): only a list of Economic alone sets isCanSmt false.
    return (
        check.status == _TYPE_RULED_OUT
        and ",".join(check.ruled_out) == _PCBA_TYPES["Economic"]
        and s["pcba.type"] == "Economic"
    )


def order_limit_problems(check: OrderLimitCheck, s: Selection) -> list[str]:
    tips = f": {check.tips}" if check.tips else ""
    if check.status == _NO_ASSEMBLY:
        # efabb smtSwitch (~12457) then switches PCBA off.
        return [f"pcba.type: JLCPCB does not assemble this order now{tips}"]
    if _economic_ruled_out(check, s):
        return [
            f'pcba.type: JLCPCB rules out "Economic" for this order{tips}; '
            'set "Standard"'
        ]
    return []


def order_limit_warnings(check: OrderLimitCheck, s: Selection) -> list[str]:
    """The tips the form shows without refusing the order."""
    shown = check.status == _TYPE_RULED_OUT or (
        check.status == _TIPS_FOR_TYPES
        and _PCBA_TYPES[str(s["pcba.type"])] in check.ruled_out
    )
    if not check.tips or not shown or order_limit_problems(check, s):
        return []
    return [f"pcba.type: JLCPCB notes for this order: {check.tips}"]


_FULLY_TEST = "Flying Probe Fully Test"
_RANDOM_TEST = "Flying Probe Random Test"
_TEST_FIXTURE = "E-Test Fixture"
# efabb pcbBoardArea (Ti, ~25972-25978) writes the area with toFixed(4).
_AREA_STEP = Decimal("0.0001")
# efabb fa() (~27286-27302) and the Fully Test button (~41750): on a batch
# order below 4 layers, a side of the size ordered under this many mm
# disables Fully Test, and fa() switches it to Random Test.
_SMALL_TESTED_SIDE = 20


_NOT_TEST = "Not Test"
_TEST_KEY = "pcb.electrical_test"


def _order_test(order_type: str, ordered: Size, s: Selection) -> ConfigValue:
    """The electrical test efabb's Sr() (~29343-29368) leaves the quoted
    order, starting from Fully Test, the CLI's default.

    fa("flyTest") first switches Fully Test to Random Test where its button
    is disabled (~27301-27308). At 1 layer Sr() then sets Not Test
    (~29351). On 2-layer boards it sets Random Test for a batch order and
    Fully Test for an example order; fa() turns that Random Test back to
    Fully Test on a board with castellated holes unless a side is under
    20 mm (~27286-27299). From 4 layers it keeps Fully Test.
    """
    layers = whole(s, "pcb.layers")
    if layers == 1:
        return _NOT_TEST
    if layers != 2 or order_type == EXAMPLE:
        return _FULLY_TEST
    if s["pcb.castellated_holes"] is True and ordered.shorter >= _SMALL_TESTED_SIDE:
        return _FULLY_TEST
    return _RANDOM_TEST


def _test_buttons(
    order_type: str, ordered: Size, s: Selection
) -> dict[str, str | None]:
    """Each test button efabb shows a quoted order below 4 layers
    (~41634-41850), with why it is not offered, or None when it is.

    The Electrical Test Report, which also disables Random Test and Not Test
    (~41654-41811), is a rule between options that _ruled_out_by applies.
    """
    layers = whole(s, "pcb.layers")
    random: str | None = None
    if not (layers == 1 or (layers == 2 and order_type == BATCH)):
        random = (
            f"for {layers}-layer boards when JLCPCB quotes the order as "
            f'"{order_type}"'
        )
    elif s["pcb.castellated_holes"] is True:
        random = "with pcb.castellated_holes true"
    fully: str | None = None
    if order_type == BATCH and ordered.shorter < _SMALL_TESTED_SIDE:
        fully = (
            f"for {layers}-layer boards with a side under {_SMALL_TESTED_SIDE} mm "
            f'when JLCPCB quotes the order as "{BATCH}"; the board is {ordered}'
        )
    not_test: str | None = None
    if layers != 1:
        not_test = f"for {layers}-layer boards"
    elif s["pcb.color"] == "Purple":
        not_test = 'on "Purple" solder mask'
    return {_RANDOM_TEST: random, _FULLY_TEST: fully, _NOT_TEST: not_test}


def _test_allowed(
    test: ConfigValue, order_type: str, ordered: Size, s: Selection
) -> bool:
    """Whether the form leaves ``test`` on the quoted order: its button is
    offered, or it is the test the form's own switching leaves."""
    buttons = _test_buttons(order_type, ordered, s)
    offered = str(test) in buttons and buttons[str(test)] is None
    return offered or test == _order_test(order_type, ordered, s)


def _left_out_test(order_type: str, ordered: Size, s: Selection) -> ConfigValue:
    """The test a left-out key takes: the test the form leaves the quoted
    order, except that at 1 layer, where the form starts at Not Test, it
    keeps the CLI's default, Fully Test, wherever the order allows it."""
    if whole(s, "pcb.layers") == 1 and _test_allowed(
        _FULLY_TEST, order_type, ordered, s
    ):
        return _FULLY_TEST
    return _order_test(order_type, ordered, s)


def _ruled_out_by(test: ConfigValue, s: Selection) -> list[str]:
    return ruled_out_by({**s, _TEST_KEY: test}, _TEST_KEY)


def _test_to_set(order_type: str, ordered: Size, s: Selection) -> str:
    """What to set in place of a test the quoted order rules out: the test
    a left-out key takes or, when the config's other options rule that out,
    one of the tests that remain."""
    test = _left_out_test(order_type, ordered, s)
    others = _ruled_out_by(test, s)
    if not others:
        return f"set {_quoted(str(test))}"
    remaining = [
        _quoted(t)
        for t in _test_buttons(order_type, ordered, s)
        if _test_allowed(t, order_type, ordered, s) and not _ruled_out_by(t, s)
    ]
    ruling = " and ".join(f"{key} {_value(key, s)}" for key in others)
    return (
        f"{_quoted(str(test))}, which the form leaves for this order, is not "
        f"offered with {ruling}; state one of: {', '.join(remaining)}"
    )


def _no_test_left(order_type: str, ordered: Size, s: Selection) -> list[str]:
    """Where the config's other options rule out every test the form leaves
    the quoted order, a problem for each option that rules some out;
    otherwise none."""
    left = [
        t
        for t in _test_buttons(order_type, ordered, s)
        if _test_allowed(t, order_type, ordered, s)
    ]
    ruling: dict[str, list[str]] = {}
    for test in left:
        keys = _ruled_out_by(test, s)
        if not keys:
            return []
        for key in keys:
            ruling.setdefault(key, []).append(test)
    problems: list[str] = []
    for key, tests in ruling.items():
        named = " and ".join(_quoted(t) for t in tests)
        if tests == left:
            only = "test" if len(tests) == 1 else "tests"
            named += f", the only electrical {only} the form leaves this order"
        else:
            named += ", which the form leaves this order"
        # Of the reports, the Electrical Test Report alone rules out a test.
        if key == _REPORT_KEY:
            problems.append(
                f"{key}: {_quoted(ELECTRICAL_REPORT)} rules out {named}; remove it"
            )
        else:
            problems.append(
                f"{key}: {_value(key, s)} rules out {named}; choose another"
            )
    return problems


# efabb hi (~25907-25937), the form's minSizePPBP: a side of the size
# ordered under this many mm disables Paper between PCBs "Yes" (~43825) and
# Superb Quality (~35446-35447), which the form also switches off
# (~28998-29012), the Precision outline (~41323-41324) and the ionic report
# (~26994-26998).
_SMALL_SIDE = 50
_QUALITY_KEY = "pcb.appearance_quality"
_PAPER_KEY = "pcb.paper_between_pcbs"
_REPORT_KEY = "pcb.inspection_report"
_SUPERB = "Superb Quality"
_STANDARD_QUALITY = "IPC Class 2 Standard"
_PRECISION = "±0.1mm(Precision)"
_RELIABILITY_REPORT = "Reliability Test Report"
_IONIC_REPORT = "Ionic Contamination Test Report"
# efabb Ki() (~26966-27000): an order of fewer boards than the server's
# inspection report minimum is offered no Reliability Test Report at 1
# layer, and none of these from 2 layers.
_FEW_BOARDS_REPORTS = (
    _RELIABILITY_REPORT,
    "Microsection Analysis Report",
    NICKEL_REPORT,
    "SEM Inspection Report",
    _IONIC_REPORT,
)


def _small_board(ordered: Size) -> str:
    return f"for boards with a side under {_SMALL_SIDE} mm; the board is {ordered}"


def _paper_ruled_out(order_type: str, ordered: Size) -> str | None:
    """Why the form offers neither Superb Quality nor Paper between PCBs
    "Yes" on the quoted order, or None.

    On the CLI's PCBA orders of FR-4 efabb disables both on an example
    order (~43814-43832); the order type watcher also switches Superb
    Quality off where its option's orderType excludes the quote's
    (~29318-29340). Without the Paper between PCBs gate a batch order
    disables them too, which stage B checks.
    """
    if order_type == EXAMPLE:
        return f'when JLCPCB quotes the order as "{EXAMPLE}"'
    if ordered.shorter < _SMALL_SIDE:
        return _small_board(ordered)
    return None


def _few_boards_reports(report_minimum: float | None, s: Selection) -> dict[str, str]:
    """Each chosen inspection report efabb Ki() (~26966-27000) does not
    offer an order of pcb.quantity boards, with why. ``report_minimum`` is
    the server's; Ki() applies none when it is missing or 0."""
    quantity = whole(s, "pcb.quantity")
    if not report_minimum or quantity >= report_minimum:
        return {}
    few = (
        (_RELIABILITY_REPORT,) if whole(s, "pcb.layers") == 1 else _FEW_BOARDS_REPORTS
    )
    why = f"for fewer than {report_minimum:g} boards; pcb.quantity is {quantity}"
    return {report: why for report in chosen_reports(s) if report in few}


def _ionic_ruled_out(ordered: Size, s: Selection) -> bool:
    """Whether efabb Ki() (~26994-26998) does not offer the chosen ionic
    report on a board of the size ordered."""
    return _IONIC_REPORT in chosen_reports(s) and ordered.shorter < _SMALL_SIDE


def _unoffered_reports(
    ordered: Size, report_minimum: float | None, s: Selection
) -> dict[str, str]:
    """Each chosen inspection report efabb Ki() (~26966-27000) does not
    offer the order, with why."""
    unoffered = _few_boards_reports(report_minimum, s)
    if _ionic_ruled_out(ordered, s):
        unoffered.setdefault(_IONIC_REPORT, _small_board(ordered))
    return unoffered


def report_quantity_problems(
    report_minimum: float | None, s: Selection, left_out: Collection[str]
) -> list[str]:
    """The stated inspection reports against the server's fewest boards for
    some of them, which needs no board size. A left-out list is left to
    order_forced, as the form drops those reports from it."""
    if _REPORT_KEY in left_out:
        return []
    unoffered = _few_boards_reports(report_minimum, s)
    return [remove_reports(list(unoffered), why) for why in set(unoffered.values())]


def order_forced(
    order_type: str,
    ordered: Size,
    report_minimum: float | None,
    s: Selection,
    left_out: Collection[str],
) -> dict[str, ConfigValue]:
    """The values the quoted order forces on the options the config left
    out, where they differ from the defaults ``s`` holds.

    Below 4 layers a left-out test takes the test _left_out_test gives. A
    forced test the config's other options rule out is left for
    electrical_test_problems to name. Superb Quality and Paper between
    PCBs "Yes" are switched off where the order rules them out, and the
    inspection reports the order is not offered are dropped; a left-out
    key holds such a value only where JLCPCB's default differs from the
    CLI's.
    ``ordered`` is the size the draft orders, which the form judges.
    """
    forced: dict[str, ConfigValue] = {}
    if _TEST_KEY in left_out and whole(s, "pcb.layers") < 4:
        test = _left_out_test(order_type, ordered, s)
        if test != s[_TEST_KEY] and not _ruled_out_by(test, s):
            forced[_TEST_KEY] = test
    if _paper_ruled_out(order_type, ordered) is not None:
        if _QUALITY_KEY in left_out and s[_QUALITY_KEY] == _SUPERB:
            forced[_QUALITY_KEY] = _STANDARD_QUALITY
        if _PAPER_KEY in left_out and s[_PAPER_KEY] is True:
            forced[_PAPER_KEY] = False
    if _REPORT_KEY in left_out:
        unoffered = _unoffered_reports(ordered, report_minimum, s)
        if unoffered:
            kept = tuple(r for r in chosen_reports(s) if r not in unoffered)
            forced[_REPORT_KEY] = kept
    return forced


def order_service_problems(order_type: str, ordered: Size, s: Selection) -> list[str]:
    """Superb Quality, Paper between PCBs and the ionic report against what
    the form offers the quoted order of this size; report_quantity_problems
    judges the reports against the quantity before upload."""
    problems: list[str] = []
    paper = _paper_ruled_out(order_type, ordered)
    if paper is not None and s[_QUALITY_KEY] == _SUPERB:
        problems.append(
            f"{_QUALITY_KEY}: {_quoted(_SUPERB)} is not offered {paper}; set "
            f"{_quoted(_STANDARD_QUALITY)}"
        )
    if paper is not None and s[_PAPER_KEY] is True:
        problems.append(f"{_PAPER_KEY}: true is not offered {paper}; set false")
    if _ionic_ruled_out(ordered, s):
        problems.append(remove_reports([_IONIC_REPORT], _small_board(ordered)))
    return problems


_CONFIRM_KEY = "pcb.confirm_production_file"
_AUTO_CONFIRM_KEY = "pcb.production_file_auto_confirm"


def price_forced(
    total: float, threshold: float | None, s: Selection, left_out: Collection[str]
) -> dict[str, ConfigValue]:
    """The values the quoted total forces on the options the config left
    out: once wr()'s total reaches the server's threshold, efabb's watcher
    on the total (~34924-34962) chooses Confirm Production file "Yes" and
    sets autoConfirmProductionFile 0. ``threshold`` is None where the
    server sets none, as the watcher then does nothing."""
    if threshold is None or total < threshold:
        return {}
    forced: dict[str, ConfigValue] = {}
    if _CONFIRM_KEY in left_out and s[_CONFIRM_KEY] is not True:
        forced[_CONFIRM_KEY] = True
    # Automatic confirmation applies only while the file is confirmed, so
    # it is stated only where the confirmation is.
    stated = _AUTO_CONFIRM_KEY in s and _AUTO_CONFIRM_KEY not in left_out
    confirmed = forced.get(_CONFIRM_KEY, s[_CONFIRM_KEY]) is True
    if confirmed and not stated and s.get(_AUTO_CONFIRM_KEY) is not False:
        forced[_AUTO_CONFIRM_KEY] = False
    return forced


def price_problems(total: float, threshold: float | None, s: Selection) -> list[str]:
    """Confirm Production file and its automatic confirmation against the
    quoted total, which efabb's watcher (~34924-34962) changes once the
    total reaches the server's threshold."""
    if threshold is None or total < threshold:
        return []
    reached = (
        "is not offered when the quoted total reaches JLCPCB's threshold of "
        f"{threshold:.2f} {CURRENCY}; the total is {total:.2f} {CURRENCY}"
    )
    if s[_CONFIRM_KEY] is not True:
        return [f"{_CONFIRM_KEY}: false {reached}; set true"]
    if s.get(_AUTO_CONFIRM_KEY) is True:
        return [f"{_AUTO_CONFIRM_KEY}: true {reached}; set false"]
    return []


def outline_problems(ordered: Size, s: Selection) -> list[str]:
    """The Precision outline against the size ordered, as efabb disables
    its button on a board with a side under 50 mm (~41323-41324)."""
    precision = s.get("pcb.board_outline_tolerance") == _PRECISION
    if precision and ordered.shorter < _SMALL_SIDE:
        return [
            f"pcb.board_outline_tolerance: {_quoted(_PRECISION)} is not offered "
            f'{_small_board(ordered)}; set "±0.2mm(Regular)"'
        ]
    return []


def electrical_test_problems(order_type: str, ordered: Size, s: Selection) -> list[str]:
    """The electrical test below 4 layers against what the form leaves the
    quoted order: a test passes when its button is offered or when it is
    the test the form's own switching leaves, and otherwise names the test
    to set.

    From 4 layers stage A judges the test; E-Test Fixture has its own
    checks.
    """
    test = s[_TEST_KEY]
    buttons = _test_buttons(order_type, ordered, s)
    if (
        whole(s, "pcb.layers") >= 4
        or str(test) not in buttons
        or _test_allowed(test, order_type, ordered, s)
    ):
        return []
    return _no_test_left(order_type, ordered, s) or [
        f"pcb.electrical_test: {_quoted(str(test))} is not offered "
        f"{buttons[str(test)]}; {_test_to_set(order_type, ordered, s)}"
    ]


def fixture_chosen(s: Selection) -> bool:
    """Whether the config chose E-Test Fixture, for which the form reads
    two server config values."""
    return s["pcb.electrical_test"] == _TEST_FIXTURE


def fixture_switch_problems(rack_area: float | None, s: Selection) -> list[str]:
    """E-Test Fixture against JLCPCB's switch for it, without which efabb
    shows no E-Test Fixture button (~41835); ``rack_area`` is the server's
    test rack area, None while the switch is off."""
    if fixture_chosen(s) and rack_area is None:
        return [
            f"pcb.electrical_test: {_quoted(_TEST_FIXTURE)} needs JLCPCB's "
            f"E-Test Fixture switch, which is off; set {_quoted(_FULLY_TEST)}"
        ]
    return []


def _board_area(ordered: Size) -> float:
    """efabb pcbBoardArea (Ti, ~25972-25978): the form's width times its
    length, in m², as toFixed(4) writes it."""
    area = Decimal(ordered.width_mm / 1000 * (ordered.length_mm / 1000))
    return float(area.quantize(_AREA_STEP, ROUND_HALF_UP))


def fixture_area_problems(
    order_type: str, ordered: Size, rack_area: float | None, s: Selection
) -> list[str]:
    """E-Test Fixture against the quoted order: efabb shows its button only
    on a batch order whose board area times pcb.quantity exceeds the
    server's test rack area (~41834-41837). ``rack_area`` is None unless
    the config chose E-Test Fixture.

    The button also needs FR-4 or plateType 8 and is disabled at 0.4 mm
    (~41837-41839); pcb.base_material and pcb.thickness offer neither
    other choice. The value to set is the test a left-out key takes.
    """
    if not fixture_chosen(s) or rack_area is None:
        return []
    instead = _test_to_set(order_type, ordered, s)
    fixture = f"pcb.electrical_test: {_quoted(_TEST_FIXTURE)} needs"
    if order_type != BATCH:
        return _no_test_left(order_type, ordered, s) or [
            f'{fixture} a {BATCH} order, and JLCPCB quotes this one as "{order_type}"; '
            f"{instead}"
        ]
    area, quantity = _board_area(ordered), whole(s, "pcb.quantity")
    if area * quantity > rack_area:
        return []
    return _no_test_left(order_type, ordered, s) or [
        f"{fixture} the board area times pcb.quantity above JLCPCB's test rack "
        f"area of {rack_area:g} m²; the order has {area:g} m² x {quantity} = "
        f"{area * quantity:g} m²; {instead}"
    ]


def _thicknesses(values: Sequence[float]) -> str:
    return ", ".join(f"{mm:.1f}" for mm in values)


def thickness_problems(
    offered: Sequence[float],
    limits: OrderLimits,
    s: Selection,
    order_type: str | None = None,
) -> list[str]:
    """The thickness against the list efabb Ya() shows for the layer count,
    and the quote's order type once there is one.

    ``offered`` holds the list's thicknesses with chooseFlag; a thickness
    without it is a disabled button (~37628).
    """
    layers, thickness = whole(s, "pcb.layers"), number(s, "pcb.thickness")
    orders = "boards" if order_type is None else f"{order_type} orders"
    boards = f"{layers}-layer {orders}"
    if not offered:
        return [f"pcb.thickness: JLCPCB offers no thickness for {boards}"]
    open_now = [
        mm for mm in offered if not (limits.holiday and mm <= _HOLIDAY_MAX_THIN)
    ]
    if thickness not in offered:
        return [
            f"pcb.thickness: {thickness:.1f} mm is not offered for {boards}; "
            f"choose one of: {_thicknesses(open_now)}"
        ]
    if thickness not in open_now:
        return [
            f"pcb.thickness: {thickness:.1f} mm is not offered while JLCPCB's "
            f"holiday restrictions are on; choose one of: {_thicknesses(open_now)}"
        ]
    return []


def economic_design_problems(order_type: str, s: Selection) -> list[str]:
    """Economic PCBA against the quoted order type: efabb (~27989) switches
    a batch order of more than one design to Standard."""
    designs = whole(s, "pcb.different_design")
    if s["pcba.type"] == "Economic" and order_type == BATCH and designs > 1:
        return [
            'pcba.type: "Economic" is not offered for more than one design '
            f"(pcb.different_design {designs}) when JLCPCB quotes the order as "
            f'"{BATCH}"; set "Standard"'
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
    boards = whole(s, "pcb.quantity")
    if max_boards and boards > max_boards:
        return [
            f"pcb.quantity: JLCPCB assembles orders of at most {max_boards} "
            f"boards; set {max_boards} or fewer"
        ]
    return []


# laminationType of the special stackups (efabb ~28589).
_SPECIAL_LAMINATIONS = (2, 3)
# The material list's brand and tagValue of a generic material.
_GENERIC = "无要求"
# efabb material buttons (~38631): the tags a min via other than 0.3 mm
# leaves enabled.
_SMALL_VIA_TAGS = ("TG155", "TG170")
# efabb tl() (~34195): the lowest glass transition temperature il(true)
# keeps.
_HIGH_TG = 155


def _tg(tag: str) -> float:
    """efabb's Number(tagValue.substring(2)): NaN for "无要求"."""
    try:
        return float(tag[2:])
    except ValueError:
        return math.nan


def _ruled_out(
    material: Material, stackup: Stackup | None, s: Selection
) -> str | None:
    """Why the form does not keep ``material`` with the stackup and the
    config's other options, or None when it does."""
    layers, ul = whole(s, "pcb.layers"), s["pcb.ul_marking"]
    via, product = s.get("pcb.min_via_hole", STANDARD_VIA), s["pcb.product_type"]
    copper = number(s, "pcb.outer_copper_weight")
    # efabb material buttons (~38618-38634): a generic material is disabled
    # with UL Marking other than No, and nl() resets UL Marking when one is
    # chosen (~34255).
    if material.brand == _GENERIC and ul != "No":
        return (
            f"is a generic material, which pcb.ul_marking {_quoted(str(ul))} "
            "rules out"
        )
    # The buttons (~38631): advancedOptionsDisabled1, which a min via other
    # than 0.3 mm sets, leaves only TG155 and TG170 enabled.
    if via != STANDARD_VIA and material.tag not in _SMALL_VIA_TAGS:
        return (
            f"is not TG155 or TG170, which pcb.min_via_hole {_quoted(str(via))} "
            "needs"
        )
    # efabb Rs() (~31449-31483) runs Ia() from 4 layers for Aerospace and
    # Medical, whose il(true) (~27689-27696, ~34259-34268) switches a
    # material below TG155 to tl()'s first of TG155 or more.
    if layers >= 4 and product in ("Aerospace", "Medical") and not (
        _tg(material.tag) >= _HIGH_TG
    ):
        return (
            f"is below TG155, which pcb.product_type {_quoted(str(product))} needs "
            "from 4 layers"
        )
    # efabb isTg155CopperConflict (qn ~25673) disables TG155 on 2-layer
    # 2.0 mm FR-4 with 2.5 oz or more (~38633).
    if (
        material.tag == "TG155"
        and layers == 2
        and number(s, "pcb.thickness") == 2.0
        and copper >= _HEAVY_COPPER
    ):
        return (
            "is TG155, which is not offered on 2-layer 2.0 mm boards with "
            f"{copper:g} oz outer copper"
        )
    # efabb isPlateBrandImpedanceConflict (~26224-26231), which disables
    # the material's button (~38634).
    if stackup and (material.brand, material.tag) in stackup.unsupported:
        return f"is not offered with pcb.layer_stackup {_quoted(stackup.name)}"
    return None


def chosen_material(materials: Sequence[Material], s: Selection) -> Material | None:
    """The list's entry of the config's material, as efabb (~34162) finds
    the form's by its showTagValue."""
    return next((m for m in materials if m.label == s["pcb.material_type"]), None)


def _quoted_brand(
    material: Material, materials: Sequence[Material], s: Selection
) -> bool:
    # efabb Ha() (~27846-27862) quotes only while some entry of the
    # material's brand has the thickness, with two decimals, in its
    # plateThicknesses and the layer count in its stencilLayer, each as
    # JavaScript's includes on text finds them.
    thickness = f"{number(s, 'pcb.thickness'):.2f}"
    layers = str(whole(s, "pcb.layers"))
    return any(
        m.brand == material.brand and thickness in m.thicknesses and layers in m.layers
        for m in materials
    )


def material_problems(
    materials: Sequence[Material],
    stackup: Stackup | None,
    s: Selection,
    order_type: str = EXAMPLE,
) -> list[str]:
    """The config's material against the material list JLCPCB gives the
    board on an order of ``order_type`` and the stackup chosen, if any."""
    if not materials:
        return [
            "pcb.material_type: JLCPCB's material list offers no material for "
            "this board"
        ]
    label = _quoted(str(s["pcb.material_type"]))
    offered = [
        m
        for m in materials
        if _quoted_brand(m, materials, s) and _ruled_out(m, stackup, s) is None
    ]
    choose = (
        "choose one of: " + ", ".join(_quoted(m.label) for m in offered)
        if offered
        else "JLCPCB lists no material that fits"
    )
    orders = "" if order_type == EXAMPLE else f' for "{order_type}" orders'
    chosen = chosen_material(materials, s)
    if chosen is None:
        return [
            f"pcb.material_type: JLCPCB's material list{orders} offers no "
            f"{label} for this board; {choose}"
        ]
    if not _quoted_brand(chosen, materials, s):
        thickness, layers = number(s, "pcb.thickness"), whole(s, "pcb.layers")
        board = f"{thickness:.1f} mm {layers}-layer boards"
        return [
            f"pcb.material_type: JLCPCB lists {label}{orders}, but no material "
            f"of its brand for {board}, so the form does not quote it; {choose}"
        ]
    why = _ruled_out(chosen, stackup, s)
    if why:
        return [f"pcb.material_type: {label} {why}; {choose}"]
    return []


def chosen_stackup(stackups: Sequence[Stackup], s: Selection) -> Stackup | None:
    """The list's entry of the config's stackup, if it names one."""
    if s.get("pcb.specify_stackup") is not True:
        return None
    return next((t for t in stackups if t.name == s["pcb.layer_stackup"]), None)


def stackup_problems(stackups: Sequence[Stackup], s: Selection) -> list[str]:
    """The config's stackup against the stackup list JLCPCB gives the board."""
    if s.get("pcb.specify_stackup") is not True:
        return []
    # efabb (~28524-28530) turns Specify Stackup off when the list is empty.
    if not stackups:
        return [
            "pcb.specify_stackup: JLCPCB's stackup list offers no stackup for "
            "this board; set false"
        ]
    chosen = chosen_stackup(stackups, s)
    if chosen is None:
        offered = ", ".join(_quoted(t.name) for t in stackups)
        return [
            "pcb.layer_stackup: JLCPCB's stackup list offers no "
            f"{_quoted(str(s['pcb.layer_stackup']))} for this board; choose one "
            f"of: {offered}"
        ]
    if chosen.lamination in _SPECIAL_LAMINATIONS and s["pcba.type"] == "Economic":
        return [
            'pcba.type: "Economic" is not offered with pcb.layer_stackup '
            f'{_quoted(chosen.name)}, a special stackup; set "Standard"'
        ]
    return []


def forced_stackup_problems(stackups: Sequence[Stackup], s: Selection) -> list[str]:
    """Specify Stackup left off against the stackup list: efabb
    (~28510-28545) turns it on and picks a stackup when the list has no
    default stackup free for the order type. The form judges the list when
    it fetches it, on a board parameter's change and so before the first
    quote, on an example order; a quote's order type does not fetch it
    again (~35206-35212)."""
    if s.get("pcb.specify_stackup") is not False or not stackups:
        return []
    if any(t.default and not t.fee_on_example for t in stackups):
        return []
    offered = ", ".join(_quoted(t.name) for t in stackups)
    return [
        "pcb.specify_stackup: JLCPCB's stackup list has no default stackup free "
        "for example orders, so the form specifies one; set true and choose "
        f"pcb.layer_stackup from: {offered}"
    ]

