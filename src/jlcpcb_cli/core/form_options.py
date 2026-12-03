"""JLCPCB's PCB and PCBA order form, as a project config drives it.

``OPTIONS`` maps each config key to the fields it sets in the form state that
``newShoppingCart/temp/pcbGoods/add`` takes: ``pcbGoods``, for assembly
``smtGoodsParam``, and the services the draft sends (``SERVICES``). Every
other field of the form state keeps the value of the form template.
``READBACK`` says how ``newShoppingCart/pcbGoods/temp/info`` reports each
stored field of ``pcbGoods`` and ``smtGoodsCache``, and ``compare_readback``
checks a read-back against what was sent; it compares the stored services
and PCBA advanced items by code.

Allowed values come from the cart page's JavaScript bundles, cited by file
and identifier, or from the form state of the HALSPA submission JLCPCB
accepted on 2026-12-01, cited as "HALSPA form". The bundles are
``efabb27055d0124497bc.js`` (the form), ``bbdf95849233537a0d90.js``
(``i18n_shared_*`` labels), ``8285f2f0220f71f05eaf.js`` (``i18n_cart_*``
labels), ``06a7d14270681318b0c2.js`` (shared lists and HDI defaults) and
``5169c5b29f1776bb85e7.js`` (the shared module with ``getPcbQty``). A
citation ``~N`` is a line of the prettified bundle.
"""

import copy
import difflib
import functools
import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from decimal import Decimal, InvalidOperation
from enum import StrEnum

type Scalar = str | int | float | bool
# A list option's value is a tuple of its labels.
type ConfigValue = Scalar | tuple[str, ...]
type JsonValue = (
    str | int | float | bool | None | list[JsonValue] | dict[str, JsonValue]
)
type Fields = Mapping[str, JsonValue]
type Selection = Mapping[str, ConfigValue]
type Payload = dict[str, dict[str, JsonValue]]

PCB_GOODS = "pcbGoods"
SMT_GOODS = "smtGoodsParam"
# The payload's services, as "orderServiceAddCartVos.<code>": the English
# labels (configOptionShow) of the options chosen of the service with that
# code in JLCPCB's service list. The run sends each service as the list
# gives it.
SERVICES = "orderServiceAddCartVos"
# The payload's PCBA advanced options, as "smtPersonalConfigs.<code>": the
# English label (childNameEn) of the child chosen of the item with that
# serviceItemCode in JLCPCB's advanced list; and as "personalRemark.<code>"
# the remark sent with a child that takes one. The run sends each item as
# the list gives it.
ADVANCED = "smtPersonalConfigs"
REMARKS = "personalRemark"
# The read-back's list of the PCBA advanced items JLCPCB stores, each with
# its item code, child and remark.
STORED_ADVANCED = "smtPersonalService"


class OptionsError(Exception):
    """The config's options are not an order the form accepts."""

    def __init__(self, problems: list[str]) -> None:
        super().__init__("\n".join(problems))
        self.problems = problems


def _show(value: object) -> str:
    match value:
        case bool():
            return "true" if value else "false"
        case str() | tuple() | list():
            return json.dumps(value, ensure_ascii=False)
        case _:
            return repr(value)


def scalar(value: ConfigValue) -> Scalar:
    """The value of an option that is not a list option."""
    if isinstance(value, tuple):
        raise TypeError(f"{_show(value)} is a list option's value")
    return value


def whole(s: Selection, key: str) -> int:
    """The value of an option that holds a whole number, such as pcb.layers."""
    return int(scalar(s[key]))


def number(s: Selection, key: str) -> float:
    """The value of an option that holds a number, such as pcb.thickness."""
    return float(scalar(s[key]))


def _is_whole(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _same_kind(value: object, sample: Scalar) -> bool:
    match sample:
        case bool():
            return isinstance(value, bool)
        case str():
            return isinstance(value, str)
        case int():
            return _is_whole(value)
        case float():
            return _is_whole(value) or isinstance(value, float)


# Characters JLCPCB's labels use that a keyboard types as their ASCII
# lookalikes, so that a value typed for such a label can be told so.
_KEYBOARD = str.maketrans({"‑": "-", "（": "(", "）": ")"})


@dataclass(frozen=True, slots=True)
class Choices:
    """A fixed set of config values, each setting some payload fields."""

    by_value: Mapping[Scalar, Fields]

    def parse(self, value: object, selection: Selection) -> ConfigValue:
        sample = next(iter(self.by_value))
        if _same_kind(value, sample):
            for allowed in self.by_value:
                if allowed == value:
                    return allowed
        if isinstance(value, str):
            typed = value.translate(_KEYBOARD)
            for label in self.by_value:
                if isinstance(label, str) and label.translate(_KEYBOARD) == typed:
                    differ = ", ".join(
                        f"U+{ord(a):04X} where the value has {_show(b)}"
                        for a, b in zip(label, value)
                        if a != b
                    )
                    raise ValueError(
                        f"{_show(value)} is not one of: {self.describe()}; "
                        f"JLCPCB's label {_show(label)} has {differ}"
                    )
        raise ValueError(f"{_show(value)} is not one of: {self.describe()}")

    def encode(self, value: ConfigValue, selection: Selection) -> Fields:
        return self.by_value[scalar(value)]

    def describe(self) -> str:
        return ", ".join(_show(v) for v in self.by_value)


@dataclass(frozen=True, slots=True)
class Reports:
    """Any of a service's options, each at most once; none chooses its
    "No" option."""

    code: str
    labels: tuple[str, ...]

    def parse(self, value: object, selection: Selection) -> ConfigValue:
        if not isinstance(value, (list, tuple)):
            raise ValueError(f"{_show(value)} is not a list of: {self.describe()}")
        for label in value:
            if label not in self.labels:
                raise ValueError(
                    f"{_show(label)} is not one of: {self.describe()}"
                )
        for label in value:
            if value.count(label) > 1:
                raise ValueError(f"{_show(label)} is listed twice")
        return tuple(value)

    def encode(self, value: ConfigValue, selection: Selection) -> Fields:
        chosen = value if isinstance(value, tuple) else ()
        return _service(self.code, *(chosen or (_NO,)))

    def describe(self) -> str:
        return ", ".join(_show(label) for label in self.labels)


@dataclass(frozen=True, slots=True)
class MinViaHole:
    """The Min via hole size/diameter service's options, each chosen by its
    label, and the flags the form sets from the chosen one."""

    labels: Choices

    def parse(self, value: object, selection: Selection) -> ConfigValue:
        return self.labels.parse(value, selection)

    def encode(self, value: ConfigValue, selection: Selection) -> Fields:
        # efabb Ea() (~27782-27793) sets advancedOptionsDisabled1 for any via
        # but 0.3 mm and, on 2 layers, advancedOptionsDisabled2 for 0.25 mm or
        # less, every other label; a material change sets both from the via
        # alone (~33729-33732), so each is false otherwise.
        small = value != STANDARD_VIA
        return {
            **self.labels.encode(value, selection),
            **_pcb(
                advancedOptionsDisabled1=small,
                advancedOptionsDisabled2=small and whole(selection, "pcb.layers") == 2,
            ),
        }

    def describe(self) -> str:
        return self.labels.describe()


def _whole_number(value: object, minimum: int) -> int:
    if not isinstance(value, int) or isinstance(value, bool):
        raise ValueError(f"{_show(value)} is not a whole number")
    if value < minimum:
        raise ValueError(f"{value} is less than {minimum}")
    return value


@dataclass(frozen=True, slots=True)
class Count:
    """A whole number written as is into a pcbGoods field."""

    name: str

    def parse(self, value: object, selection: Selection) -> ConfigValue:
        return _whole_number(value, 1)

    def encode(self, value: ConfigValue, selection: Selection) -> Fields:
        return _pcb(**{self.name: scalar(value)})

    def describe(self) -> str:
        return "a whole number of at least 1"


@dataclass(frozen=True, slots=True)
class PcbQuantity:
    """The number of boards, one the form offers at the board's layer count."""

    def parse(self, value: object, selection: Selection) -> ConfigValue:
        number = _whole_number(value, 1)
        # 5169c5 getPcbQty (Ot): the list from 6 layers adds values to the
        # 1 to 4 layer list. pcb.layers is parsed first; when it is invalid,
        # only a quantity no layer count offers is refused.
        layers = selection.get("pcb.layers")
        few_layers = layers is not None and whole(selection, "pcb.layers") < 6
        offered = _QUANTITIES_TO_4_LAYERS if few_layers else _QUANTITIES_FROM_6_LAYERS
        if number in offered:
            return number
        if number in _QUANTITIES_FROM_6_LAYERS:
            raise ValueError(
                f"{number} is not offered for {layers}-layer boards, only from "
                "6 layers"
            )
        raise ValueError(f"{number} is not one of: {', '.join(map(str, offered))}")

    def encode(self, value: ConfigValue, selection: Selection) -> Fields:
        return _pcb(stencilCounts=scalar(value))

    def describe(self) -> str:
        return ", ".join(str(n) for n in _QUANTITIES_FROM_6_LAYERS)


@dataclass(frozen=True, slots=True)
class DesignCount:
    """The number of different designs the gerbers hold."""

    def parse(self, value: object, selection: Selection) -> ConfigValue:
        if (
            isinstance(value, bool)
            or not isinstance(value, int)
            or not 1 <= value <= _MAX_DESIGNS
        ):
            raise ValueError(f"{_show(value)} is not {self.describe()}")
        return value

    def encode(self, value: ConfigValue, selection: Selection) -> Fields:
        # efabb gr() (~28802-28864) sends the count as stencilNumber and the
        # input's value, set only for a count above the buttons, as
        # inputStencilNumber.
        count = int(scalar(value))
        typed = count if count > _DESIGN_BUTTONS else None
        return _pcb(stencilNumber=count, inputStencilNumber=typed)

    def describe(self) -> str:
        return f"a whole number from 1 to {_MAX_DESIGNS}"


@dataclass(frozen=True, slots=True)
class Text:
    """Text written as is into payload fields, up to the form's maxlength."""

    fields: tuple[str, ...]
    # Counted in UTF-16 code units, as the browser counts maxlength.
    max_length: int

    def parse(self, value: object, selection: Selection) -> ConfigValue:
        if not isinstance(value, str):
            raise ValueError(f"{_show(value)} is not a string")
        length = len(value.encode("utf-16-le")) // 2
        if length > self.max_length:
            raise ValueError(
                f"the text is {length} characters long as the browser counts "
                "them (an emoji or other character outside the Basic "
                "Multilingual Plane counts 2); the form takes at most "
                f"{self.max_length}"
            )
        return value

    def encode(self, value: ConfigValue, selection: Selection) -> Fields:
        return {name: scalar(value) for name in self.fields}

    def describe(self) -> str:
        return f"text of at most {self.max_length} characters"


@dataclass(frozen=True, slots=True)
class AssemblyRemark:
    """Text that chooses a PCBA advanced item's "Yes" child and is its
    remark; empty, it chooses the item's "No" child."""

    code: str
    text: Text

    def parse(self, value: object, selection: Selection) -> ConfigValue:
        return self.text.parse(value, selection)

    def encode(self, value: ConfigValue, selection: Selection) -> Fields:
        if not scalar(value):
            return {f"{ADVANCED}.{self.code}": _NO}
        return {
            f"{ADVANCED}.{self.code}": "Yes",
            **self.text.encode(value, selection),
        }

    def describe(self) -> str:
        return self.text.describe()


@dataclass(frozen=True, slots=True)
class AssemblyQuantity:
    """The number of boards to assemble, out of the PCB quantity."""

    def parse(self, value: object, selection: Selection) -> ConfigValue:
        return _whole_number(value, 1)

    def encode(self, value: ConfigValue, selection: Selection) -> Fields:
        # efabb SmtQty: assembling every board is patchType "all", where the
        # Economic button sets pasteNumber to the PCB quantity and the
        # Standard one clears it; a custom count is patchType "no".
        count = scalar(value)
        if count != selection["pcb.quantity"]:
            return _pcba(patchType="no", pasteNumber=count)
        economic = selection["pcba.type"] == "Economic"
        return _pcba(patchType="all") | {
            f"{PCB_GOODS}.pasteNumber": count if economic else None,
            f"{SMT_GOODS}.pasteNumber": count,
        }

    def describe(self) -> str:
        return "a whole number up to pcb.quantity"


@dataclass(frozen=True, slots=True)
class Listed:
    """A label of a list JLCPCB serves for the board, which the submission
    matches against the list before upload; the entry it names sets the
    fields the label alone does not."""

    # The form's label for the list's row.
    row: str
    example: str
    # The payload field that takes the label as is, if any.
    field: str | None = None

    def parse(self, value: object, selection: Selection) -> ConfigValue:
        if not isinstance(value, str) or not value:
            raise ValueError(f"{_show(value)} is not {self.describe()}")
        return value

    def encode(self, value: ConfigValue, selection: Selection) -> Fields:
        return {self.field: scalar(value)} if self.field else {}

    def describe(self) -> str:
        return (
            f"a {self.row} label JLCPCB lists for the board, such as "
            f"{_show(self.example)}"
        )


@dataclass(frozen=True, slots=True)
class Condition:
    """When an option applies; otherwise the config leaves it out."""

    depends_on: tuple[str, ...]
    holds: Callable[[Selection], bool]
    description: str
    otherwise: Fields = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class ChoiceDefault:
    """The default an earlier option's choice sets, as the form's click on
    that choice sets it."""

    key: str
    choice: ConfigValue
    value: ConfigValue


@dataclass(frozen=True, slots=True)
class Option:
    """One order-form option the config sets."""

    key: str
    values: (
        Choices
        | Count
        | PcbQuantity
        | DesignCount
        | Text
        | AssemblyQuantity
        | Reports
        | MinViaHole
        | Listed
        | AssemblyRemark
    )
    when: Condition | None = None
    # Whether it changes the board or what is delivered: a stored field of
    # such an option that the read-back cannot check fails the run; one of
    # any other option is a warning.
    changes_board: bool = True
    # The value taken when the config leaves the option out; without
    # one the option is required. Only options that keep the board have one.
    default: ConfigValue | None = None
    # Replaces default while the earlier option holds its choice.
    choice_default: ChoiceDefault | None = None
    # Left out, the option takes the default JLCPCB's list gives the order,
    # which the submission reads before upload; until then it has no value.
    listed_default: bool = False


@dataclass(frozen=True, slots=True)
class Rule:
    """A constraint the form puts between options."""

    depends_on: tuple[str, ...]
    problem: Callable[[Selection], str | None]


def _pcb(**values: JsonValue) -> Fields:
    return {f"{PCB_GOODS}.{name}": value for name, value in values.items()}


def _pcba(**values: JsonValue) -> dict[str, JsonValue]:
    """PCBA fields: the form sends them in smtGoodsParam and pcbGoods."""
    return {
        f"{target}.{name}": value
        for target in (PCB_GOODS, SMT_GOODS)
        for name, value in values.items()
    }


# 5169c5 getPcbQty (Ot): the FR-4 quantity list is the base list n with
# more values for 1 to 4 layers, and with still more from 6 layers.
_BASE_QUANTITIES = (
    5, 10, 15, 20, 25, 30, 50, 75, 100, 125, 150, 200, 250, 300, 350, 400,
    450, 500, 600, 700, 800, 900, 1000, 1500, 2000, 2500, 3000, 3500, 4000,
    4500, 5000, 5500, 6000, 6500, 7000, 7500, 8000, 8500, 9000, 9500, 10000,
    11000, 12000, 13000, 14000, 15000, 16000, 17000, 18000, 19000, 25000,
    30000, 40000, 50000, 60000, 70000,
)
_QUANTITIES_TO_4_LAYERS = tuple(
    sorted(
        _BASE_QUANTITIES + (750, 1200, 1250, 1400, 1600, 1750, 1800, 2400, 2800)
    )
)
_QUANTITIES_FROM_6_LAYERS = tuple(
    sorted(
        _BASE_QUANTITIES
        + (
            40, 60, 70, 80, 90, 110, 120, 140, 160, 175, 180, 220, 240, 270,
            280, 320, 360, 550, 650, 750, 1200, 1250, 1400, 1600, 1750, 1800,
            2400, 2800,
        )
    )
)
# HALSPA form smt_least_paste: the fewest boards a Standard order assembles.
_MIN_STANDARD_ASSEMBLY = 2
# efabb: SmtQty Economic buttons, shown with smtFiveChoiceTwoSwitch "yes".
_ECONOMIC_PARTIAL = (5, 2)
# efabb Different Design: buttons for 1 to 4 designs and an input for more
# (~19225-19300), which gr() caps at 50.
_DESIGN_BUTTONS = 4
_MAX_DESIGNS = 50

_COLOURS = ("Green", "Purple", "Red", "Yellow", "Blue", "White", "Black")

# The label of a service's "No" option.
_NO = "No"


def _service(code: str, *labels: str) -> Fields:
    return {f"{SERVICES}.{code}": list(labels)}


def _labels(code: str, *labels: str) -> Choices:
    """A service's options, each chosen by its label."""
    return Choices({label: _service(code, label) for label in labels})


def _yes_no(code: str) -> Choices:
    """A service whose only options are "Yes" and "No", as a boolean."""
    return Choices({False: _service(code, _NO), True: _service(code, "Yes")})


def _advanced(code: str, *labels: str) -> Choices:
    """A PCBA advanced item's children, each chosen by its label."""
    return Choices({label: {f"{ADVANCED}.{code}": label} for label in labels})


def _advanced_yes_no(code: str) -> Choices:
    """A PCBA advanced item whose only children are "Yes" and "No", as a
    boolean."""
    return Choices(
        {
            False: {f"{ADVANCED}.{code}": _NO},
            True: {f"{ADVANCED}.{code}": "Yes"},
        }
    )


# efabb's remark dialog of a PCBA advanced child (~9086).
_REMARK_LENGTH = 500
# The PCBA advanced children that take a remark.
_COATINGS = (
    "Single Side（50-200um）",
    "Double Sides（50-200um）",
    "Customized Thickness",
)
_SPECIAL_PARTS = "Caution for Special Parts"


def _remark(code: str) -> Text:
    """The remark of a PCBA advanced item's child that takes one."""
    return Text((f"{REMARKS}.{code}",), _REMARK_LENGTH)


def _remarked(key: str, *labels: str) -> Condition:
    """Where a PCBA advanced option is at one of its children that take a
    remark."""
    shown = [_show(label) for label in labels]
    listed = ", ".join(shown[:-1]) + f" or {shown[-1]}" if len(shown) > 1 else shown[0]
    return Condition((key,), lambda s: s[key] in labels, f"{key} is {listed}")


_NO_STACKUP = _pcb(impedanceFlag="no", impedanceTemplateCode=None)
_STACKUP_SPECIFIED = Condition(
    ("pcb.specify_stackup",),
    lambda s: s["pcb.specify_stackup"] is True,
    "pcb.specify_stackup is true",
)
_TEN_PERCENT = "±10% (±5Ω if value≤50Ω)"
_FULLY_TESTED = "Flying Probe Fully Test"

_PANEL_BY_CUSTOMER = Condition(
    ("pcb.delivery_format",),
    lambda s: s["pcb.delivery_format"] == "Panel by Customer",
    'pcb.delivery_format is "Panel by Customer"',
)
# efabb fr() (~28921-28937) and the add's list (~32750-32770) leave the
# 4-wire Kelvin test, min via hole and outline tolerance out at 1 layer.
_FROM_2_LAYERS = Condition(
    ("pcb.layers",),
    lambda s: whole(s, "pcb.layers") >= 2,
    "pcb.layers is 2 or more",
)

OPTIONS: tuple[Option, ...] = (
    # efabb: layerAllListServer, rendered by the server and not in the
    # bundles; the submission checks the count against gerber detection.
    Option("pcb.layers", Count("stencilLayer")),
    # efabb: material buttons, plateType 1 = i18n_shared_284 "FR-4". Flex (7),
    # Aluminum (2), Copper Core (4), Rogers (5) and PTFE Teflon (6) need
    # material fields the HALSPA form does not settle.
    Option("pcb.base_material", Choices({"FR-4": _pcb(plateType=1)})),
    # HALSPA form pcbThickness, entries with chooseFlag; it is the 4-layer
    # FR-4 list, and efabb Ya() takes each layer count's list from the server.
    Option(
        "pcb.thickness",
        Choices(
            {
                mm: _pcb(stencilPly=f"{mm:.1f}")
                for mm in (0.6, 0.8, 1.0, 1.2, 1.6, 2.0)
            }
        ),
    ),
    # 5169c5 getPcbQty (Ot); the 1 to 4 layer list is the HALSPA form's
    # selectqtylist.
    Option("pcb.quantity", PcbQuantity()),
    # 06a7d1 module 1532 list _, labels i18n_shared_498-500; efabb
    # ProductType buttons (~19016) set orderProductType.
    Option(
        "pcb.product_type",
        Choices(
            {
                "Industrial/Consumer electronics": _pcb(orderProductType=1),
                "Aerospace": _pcb(orderProductType=2),
                "Medical": _pcb(orderProductType=3),
            }
        ),
    ),
    Option("pcb.different_design", DesignCount()),
    # efabb Aa(): customerSestencilType 1 = i18n_shared_231 "Single PCB",
    # 2 = i18n_shared_232 "Panel by Customer". The HALSPA form sends X and Y 1
    # for a single PCB. 3 "Panel by JLCPCB" needs rails, spacing and fiducial
    # settings and is left out.
    Option(
        "pcb.delivery_format",
        Choices(
            {
                "Single PCB": _pcb(
                    customerSestencilType=1,
                    customerSestencilX=1,
                    customerSestencilY=1,
                    Panel="No",
                ),
                "Panel by Customer": _pcb(customerSestencilType=2, Panel="No"),
            }
        ),
    ),
    # efabb: Panel by Customer inputs customerSestencilX (i18n_cart_123
    # "Column") and customerSestencilY (i18n_cart_124 "Row").
    Option(
        "pcb.panel_columns",
        Count("customerSestencilX"),
        when=_PANEL_BY_CUSTOMER,
    ),
    Option(
        "pcb.panel_rows",
        Count("customerSestencilY"),
        when=_PANEL_BY_CUSTOMER,
    ),
    # 06a7d1 colour list d; HALSPA form colorListArr; labels i18n_shared_354-359
    # and 282. The form keeps preAdornColor equal to adornColor.
    Option(
        "pcb.color",
        Choices({c: _pcb(adornColor=c, preAdornColor=c) for c in _COLOURS}),
    ),
    # efabb setSelectedColor(): charFontColor follows the mask colour.
    Option(
        "pcb.silkscreen",
        Choices({c: _pcb(charFontColor=c) for c in ("White", "Black")}),
    ),
    # efabb adornputDisabled() buttons; labels from the adornPut Map in
    # colorSilkScreenLimitList (i18n_cart_65, i18n_cart_66).
    Option(
        "pcb.surface_finish",
        Choices(
            {
                "HASL(with lead)": _pcb(adornPut="HASL(with lead)"),
                "LeadFree HASL": _pcb(adornPut="LeadFree HASL-RoHS"),
                "ENIG": _pcb(adornPut="ENIG-RoHS"),
                "OSP": _pcb(adornPut="OSP"),
            }
        ),
    ),
    # efabb Oi (~25965): goldThickness 1 and 2, offered with ENIG. The form
    # sends 1 unless the finish is ENIG and its gold thickness switch is on
    # (~32886).
    Option(
        "pcb.gold_thickness",
        Choices({'1 U"': _pcb(goldThickness=1), '2 U"': _pcb(goldThickness=2)}),
        when=Condition(
            ("pcb.surface_finish",),
            lambda s: s["pcb.surface_finish"] == "ENIG",
            'pcb.surface_finish is "ENIG"',
            _pcb(goldThickness=1),
        ),
    ),
    # efabb Ki (~26035-26047): FR-4 outer copper "1 oz", "2 oz" and, on 2
    # layers, "2.5 oz", "3.5 oz", "4.5 oz" (i18n_shared_302). The heavy
    # weights are shown only to accounts whose copper gate is open and are
    # sent as numbers, which a replayed draft stored as sent for 2.5 and 3.5.
    Option(
        "pcb.outer_copper_weight",
        Choices(
            {
                1.0: _pcb(cuprumThickness=1),
                2.0: _pcb(cuprumThickness=2),
                2.5: _pcb(cuprumThickness=2.5),
                3.5: _pcb(cuprumThickness=3.5),
                4.5: _pcb(cuprumThickness=4.5),
            }
        ),
    ),
    # efabb Ji: inner copper 0.5, 1, 2 oz (i18n_shared_304), shown when
    # stencilLayer >= 4. Below that efabb gr() and bo() send null in
    # customerOrderDetail, the draft's pcbGoods; temp/pcbGoods/add answers
    # HTTP 500 to 0.5.
    Option(
        "pcb.inner_copper_weight",
        Choices(
            {
                0.5: _pcb(insideCuprumThickness=0.5),
                1.0: _pcb(insideCuprumThickness=1),
                2.0: _pcb(insideCuprumThickness=2),
            }
        ),
        when=Condition(
            ("pcb.layers",),
            lambda s: whole(s, "pcb.layers") >= 4,
            "pcb.layers is 4 or more",
            _pcb(insideCuprumThickness=None),
        ),
    ),
    # efabb un: adornBestrow 1-5, labels i18n_shared_225-229; from 6 layers
    # value 2 is i18n_shared_230. Us() disables values by layer count.
    Option(
        "pcb.via_covering",
        Choices(
            {
                "Tented": _pcb(adornBestrow=1),
                "Untented": _pcb(adornBestrow=2),
                "Epoxy Filled & Untented": _pcb(adornBestrow=2),
                "Plugged": _pcb(adornBestrow=3),
                "Epoxy Filled & Capped": _pcb(adornBestrow=4),
                "Copper paste Filled & Capped": _pcb(adornBestrow=5),
            }
        ),
    ),
    # efabb markOnPcbOptions: 1 = qrcode_mark_on_pcb_b4 "Remove Mark". 4 "2D
    # barcode (Serial Number)" needs a qrcodeConfig and is left out; 2 and 3
    # are offered only when re-ordering. isAddCustomerCode is the HALSPA
    # form's value, which no button sets.
    Option(
        "pcb.mark_on_pcb",
        Choices(
            {
                "Remove Mark": _pcb(
                    markOnPcbType=1,
                    markOnPcb={"markOnPcbType": 1},
                    isAddCustomerCode="no",
                )
            }
        ),
    ),
    # efabb castellatedHoles "no"/"yes" (i18n_shared_311); the form sends it
    # again as halfHole and the edge count as halfHoleNumber.
    Option(
        "pcb.castellated_holes",
        Choices(
            {
                False: _pcb(
                    castellatedHoles="no",
                    castellatedHolesNum=None,
                    halfHole="no",
                    halfHoleNumber=None,
                ),
                True: _pcb(castellatedHoles="yes", halfHole="yes"),
            }
        ),
    ),
    # efabb Edges buttons 1-4 (i18n_cart_141).
    Option(
        "pcb.castellated_hole_edges",
        Choices(
            {n: _pcb(castellatedHolesNum=n, halfHoleNumber=n) for n in (1, 2, 3, 4)}
        ),
        when=Condition(
            ("pcb.castellated_holes",),
            lambda s: s["pcb.castellated_holes"] is True,
            "pcb.castellated_holes is true",
        ),
    ),
    # efabb impedanceFlag row (~39551, i18n_cart_138), shown from 4 layers.
    # "yes" sends the impedanceTemplateCode of pcb.layer_stackup's entry in
    # the server's stackup list, which the submission writes. Below 4 layers efabb
    # gr() (~28866) sends null, but this sends "no": JLCPCB stored it on a
    # 2-layer draft replayed on 2026-12-02, and null was not tried.
    Option(
        "pcb.specify_stackup",
        Choices(
            {
                False: _NO_STACKUP,
                True: _pcb(impedanceFlag="yes"),
            }
        ),
        when=Condition(
            ("pcb.layers",),
            lambda s: whole(s, "pcb.layers") >= 4,
            "pcb.layers is 4 or more",
            _NO_STACKUP,
        ),
    ),
    # efabb stackup buttons, by the showName of each entry of the server's
    # stackup list for the board (~1665). The submission matches the label
    # against the list before upload and writes the entry's
    # impedanceTemplateCode as the form does (~28573).
    Option(
        "pcb.layer_stackup",
        Listed("Layer Stackup", "JLC04161H-7628"),
        when=_STACKUP_SPECIFIED,
    ),
    # efabb Impedance Control row (IM_TR, ~39780-39797), shown from 4 layers
    # with a specified stackup; fr() (~28929) and the add's list (~32760)
    # send IM_TR at its chosen option whenever the stackup is specified.
    Option(
        "pcb.impedance_control",
        _labels("IM_TR", "No requirement", _TEN_PERCENT),
        when=_STACKUP_SPECIFIED,
    ),
    # efabb isItrShow() (~36480-36488) shows the Impedance Test Report row
    # only with ±10%, and any other Impedance Control resets it to its
    # default (~35889), which fr() and the add's list send with IM_TR.
    Option(
        "pcb.impedance_test_report",
        _yes_no("ITR"),
        when=Condition(
            ("pcb.impedance_control",),
            lambda s: s["pcb.impedance_control"] == _TEN_PERCENT,
            f"pcb.impedance_control is {_show(_TEN_PERCENT)}",
            _service("ITR", _NO),
        ),
        changes_board=False,
        default=False,
    ),
    # efabb material buttons (~38529-38640), shown while the plate brand
    # gate is open: one per entry of the server's material list for the
    # board, by its showTagValue. The submission matches the label against
    # the list before upload and sends the entry's brand and services as
    # efabb nl() (~34206-34241) does.
    Option(
        "pcb.material_type",
        Listed("Material Type", "FR4 TG135", f"{PCB_GOODS}.showTagValue"),
    ),
    # efabb GoldFingers buttons (i18n_cart_140): goldFingerBevel 0 is "No",
    # any other value "Yes"; the chamfer then sets the value.
    Option(
        "pcb.gold_fingers",
        Choices({False: _pcb(goldFingerBevel=0), True: {}}),
    ),
    # efabb FingerChamfered buttons: "No" 1, "30°" 2, "45°" 3.
    Option(
        "pcb.gold_finger_chamfer",
        Choices(
            {
                "No": _pcb(goldFingerBevel=1),
                "30°": _pcb(goldFingerBevel=2),
                "45°": _pcb(goldFingerBevel=3),
            }
        ),
        when=Condition(
            ("pcb.gold_fingers",),
            lambda s: s["pcb.gold_fingers"] is True,
            "pcb.gold_fingers is true",
        ),
    ),
    # The services' labels are their configOptionShow in JLCPCB's service
    # list. efabb VAPG: fr() (~28933) and the add's list (~32767) send it at
    # 2 and 4 layers only.
    Option(
        "pcb.via_plating_method",
        _labels(
            "VAPG",
            "Not Specified",
            "Conductive Adhesive",
            "Horizontal Electroless Copper Plating",
        ),
        when=Condition(
            ("pcb.layers",),
            lambda s: whole(s, "pcb.layers") in (2, 4),
            "pcb.layers is 2 or 4",
        ),
    ),
    # efabb MVHC (~37852); the list's code is "mvhc".
    Option(
        "pcb.min_via_hole",
        MinViaHole(
            _labels(
                "MVHC",
                "0.3mm/(0.4/0.45mm)",
                "0.25mm/(0.35/0.4mm)",
                "0.2mm/(0.3/0.35mm)",
                "0.15mm/(0.25/0.3mm)",
                "0.1mm/(0.2/0.25mm)",
            )
        ),
        # At 1 layer the flags keep the form's initial values (~24552-24553).
        when=replace(
            _FROM_2_LAYERS,
            otherwise=_pcb(
                advancedOptionsDisabled1=False, advancedOptionsDisabled2=False
            ),
        ),
    ),
    # efabb BOT row, shown from 2 layers (~41287-41290).
    Option(
        "pcb.board_outline_tolerance",
        _labels("BOT", "±0.2mm(Regular)", "±0.1mm(Precision)"),
        when=_FROM_2_LAYERS,
    ),
    # efabb Press-Fit Hole row, shown above 2 layers (~42447-42451); fr()
    # keeps PTH at every layer count, so fewer layers send its "No".
    Option(
        "pcb.press_fit_holes",
        _labels("PTH", _NO, "Yes (Tolerance +/-0.05mm)"),
        when=Condition(
            ("pcb.layers",),
            lambda s: whole(s, "pcb.layers") > 2,
            "pcb.layers is 3 or more",
            _service("PTH", _NO),
        ),
    ),
    # efabb Edge Plating row (ME_TR), shown for FR-4 (~42558).
    Option("pcb.edge_plating", _yes_no("ME_TR")),
    # efabb UL Marking row (~42811). "Yes (Specify Position)" needs a
    # position the config cannot give and is left out.
    Option("pcb.ul_marking", _labels("UL", _NO, "Yes (Any Position)")),
    # efabb disabledSite() (~35450-35472) disables "High-definition Exposure
    # Silkscreen" always; "EasyEDA multi-color silkscreen" needs an EasyEDA
    # design and is left out.
    Option(
        "pcb.silkscreen_technology",
        _labels(
            "SI_TE",
            "Ink-jet Printing Silkscreen",
            "High-precision Printing Silkscreen",
        ),
    ),
    # efabb OU_BO row, shown unless the order is a single PCB (~35475);
    # fr() leaves it out for one (~28924). Panel by JLCPCB is not offered.
    Option(
        "pcb.x_out",
        _labels("OU_BO", "Accept", "Not Accept"),
        when=_PANEL_BY_CUSTOMER,
    ),
    # efabb electrical test buttons (~41630-41850; i18n_shared_308-310 and
    # i18n_shared_engineering_text_rack) set flyingTest, which gr() (~28851)
    # also sends as testProduct.
    Option(
        "pcb.electrical_test",
        Choices(
            {
                label: _pcb(flyingTest=code, testProduct=code)
                for label, code in (
                    ("Not Test", 0),
                    ("Flying Probe Random Test", 1),
                    (_FULLY_TESTED, 2),
                    ("E-Test Fixture", 6),
                )
            }
        ),
        changes_board=False,
        default=_FULLY_TESTED,
    ),
    # efabb Confirm Production file (CPF); it chooses the order's workflow.
    # handleClickImpedanceControl (~35880-35887) sets Yes, with the box
    # below ticked, on a click of Impedance Control ±10%; the buttons stay
    # enabled (~41402).
    Option(
        "pcb.confirm_production_file",
        _yes_no("CPF"),
        changes_board=False,
        default=False,
        choice_default=ChoiceDefault("pcb.impedance_control", _TEN_PERCENT, True),
    ),
    # efabb handleConfirmProductFile (~35526-35531): Yes sets
    # autoConfirmProductionFile 1, which the dialog's "Do not confirm
    # automatically" box sets to 0 (~44165-44192); No sets null.
    Option(
        "pcb.production_file_auto_confirm",
        Choices(
            {
                True: _pcb(autoConfirmProductionFile=1),
                False: _pcb(autoConfirmProductionFile=0),
            }
        ),
        when=Condition(
            ("pcb.confirm_production_file",),
            lambda s: s["pcb.confirm_production_file"] is True,
            "pcb.confirm_production_file is true",
            _pcb(autoConfirmProductionFile=None),
        ),
        changes_board=False,
        default=True,
        choice_default=ChoiceDefault("pcb.impedance_control", _TEN_PERCENT, False),
    ),
    Option(
        "pcb.kelvin_test",
        _yes_no("4WKT"),
        when=_FROM_2_LAYERS,
        changes_board=False,
        default=False,
    ),
    Option(
        "pcb.paper_between_pcbs",
        _yes_no("PPBP"),
        changes_board=False,
        default=False,
    ),
    Option(
        "pcb.appearance_quality",
        _labels("AQ", "IPC Class 2 Standard", "Superb Quality"),
        changes_board=False,
        default="IPC Class 2 Standard",
    ),
    Option(
        "pcb.package_box",
        _labels("PK_BOX", "With JLCPCB logo", "Blank box"),
        changes_board=False,
        default="With JLCPCB logo",
    ),
    # efabb IR takes several options (multipleFlag); its "No" excludes the
    # others (jr() ~29531-29541).
    Option(
        "pcb.inspection_report",
        Reports(
            "IR",
            (
                "Final Inspection Report",
                "Reliability Test Report",
                "Electrical Test Report",
                "Microsection Analysis Report",
                "ROHS Test Report",
                "Nickel Corrosion Test Report",
                "SEM Inspection Report",
                "Ionic Contamination Test Report",
            ),
        ),
        changes_board=False,
        default=(),
    ),
    # efabb PCB Remark textarea (~43942): maxlength 200 on form.remark, which
    # gr() (~28865) also sends as orderRemark.
    Option(
        "pcb.remark",
        Text((f"{PCB_GOODS}.remark", f"{PCB_GOODS}.orderRemark"), max_length=200),
        changes_board=False,
        default="",
    ),
    # efabb changePcbAType(): pcbAType 1 = i18n_shared_400 "Economic",
    # 0 = i18n_shared_394 "Standard".
    Option(
        "pcba.type",
        Choices({"Economic": _pcba(pcbAType=1), "Standard": _pcba(pcbAType=0)}),
    ),
    # efabb AssemblySide buttons, i18n_shared_403-405.
    Option(
        "pcba.side",
        Choices(
            {
                "Top Side": _pcba(patchLocation="T"),
                "Bottom Side": _pcba(patchLocation="B"),
                "Both Sides": _pcba(patchLocation="TB"),
            }
        ),
    ),
    # efabb SmtQty (i18n_shared_406).
    Option("pcba.quantity", AssemblyQuantity()),
    # efabb ToolingHoles buttons (i18n_shared_408-410), shown for Economic;
    # Standard orders send the default "yes".
    Option(
        "pcba.tooling_holes",
        Choices(
            {
                "Added by JLCPCB": _pcba(locaitonHole="yes"),
                "Added by Customer": _pcba(locaitonHole="no"),
            }
        ),
        when=Condition(
            ("pcba.type",),
            lambda s: s["pcba.type"] == "Economic",
            'pcba.type is "Economic"',
            _pcba(locaitonHole="yes"),
        ),
    ),
    # efabb "Edge Rails/Fiducials" buttons (i18n_shared_407, 409, 410), shown
    # for Standard; Economic orders send the default "no".
    Option(
        "pcba.fiducials",
        Choices(
            {
                "Added by JLCPCB": _pcba(fiducials="no"),
                "Added by Customer": _pcba(fiducials="yes"),
            }
        ),
        when=Condition(
            ("pcba.type",),
            lambda s: s["pcba.type"] == "Standard",
            'pcba.type is "Standard"',
            _pcba(fiducials="no"),
        ),
    ),
    # efabb ConfirmPartsPlacement buttons (i18n_shared_411): confirmFile. It
    # chooses the order's workflow, not the board.
    Option(
        "pcba.confirm_parts_placement",
        Choices({False: _pcba(confirmFile=False), True: _pcba(confirmFile=True)}),
        changes_board=False,
    ),
    # efabb: Confirm Parts Placement's Yes opens a dialog whose "Do not
    # confirm automatically" box sets autoConfirmDfmFlag to its negation
    # (~10919-10928). The draft request sends the flag only in pcbGoods
    # (~33066-33094); without the dialog it is the template's true.
    Option(
        "pcba.parts_placement_auto_confirm",
        Choices({flag: _pcb(autoConfirmDfmFlag=flag) for flag in (False, True)}),
        when=Condition(
            ("pcba.confirm_parts_placement",),
            lambda s: s["pcba.confirm_parts_placement"] is True,
            "pcba.confirm_parts_placement is true",
            _pcb(autoConfirmDfmFlag=True),
        ),
        changes_board=False,
        default=True,
    ),
    # efabb Stencil Storage and Fixture Storage buttons (~13712, ~13772). The
    # template sends both flags in pcbGoods and smtGoodsParam.
    Option(
        "pcba.stencil_storage",
        Choices({flag: _pcba(steelBackOrderFlag=flag) for flag in (False, True)}),
        changes_board=False,
        default=False,
    ),
    Option(
        "pcba.fixture_storage",
        Choices({flag: _pcba(fixtureBackOrderFlag=flag) for flag in (False, True)}),
        changes_board=False,
        default=False,
    ),
    # The PCBA advanced options: the items of JLCPCB's advanced list, which
    # efabb's PCBA panel shows (~12090-12100) and sends as smtPersonalConfigs
    # (~32128-32137). The labels are the list's childNameEn. Those that
    # change the assembled board or what is delivered are required; the
    # others take the list's default for the PCBA type, as efabb
    # setDefaultFlag (~9345-9395) chooses it.
    Option(
        "pcba.solder_paste",
        _advanced("S010", "High temp.", "Medium temp.", "Low temp."),
    ),
    Option("pcba.conformal_coating", _advanced("S01", _NO, *_COATINGS)),
    Option(
        "pcba.conformal_coating_remark",
        _remark("S01"),
        when=_remarked("pcba.conformal_coating", *_COATINGS),
        changes_board=False,
        default="",
    ),
    Option(
        "pcba.special_stencil",
        _advanced(
            "S016",
            _NO,
            "Step stencil",
            "Add openings for unpopulated pads",
            "Nano-coated stencil",
            "User-specified stencil file(Gerber)",
        ),
    ),
    Option("pcba.depanel", _advanced_yes_no("S05")),
    Option(
        "pcba.bake_components",
        _advanced_yes_no("S15"),
        changes_board=False,
        listed_default=True,
    ),
    Option(
        "pcba.bake_components_remark",
        _remark("S15"),
        when=Condition(
            ("pcba.bake_components",),
            lambda s: s["pcba.bake_components"] is True,
            "pcba.bake_components is true",
        ),
        changes_board=False,
        default="",
    ),
    Option(
        "pcba.photo_confirmation",
        _advanced_yes_no("S06"),
        changes_board=False,
        listed_default=True,
    ),
    Option(
        "pcba.board_cleaning",
        _advanced(
            "S02",
            _NO,
            "Dry-ice cleaning",
            _SPECIAL_PARTS,
            "Solvent‑based Cleaning",
        ),
        changes_board=False,
        listed_default=True,
    ),
    Option(
        "pcba.board_cleaning_remark",
        _remark("S02"),
        when=_remarked("pcba.board_cleaning", _SPECIAL_PARTS),
        changes_board=False,
        default="",
    ),
    Option(
        "pcba.packaging",
        _advanced(
            "S03", "Antistatic bubble film", "Cardboard packaging", "ESD+Cardboard"
        ),
        changes_board=False,
        listed_default=True,
    ),
    Option(
        "pcba.flying_probe_test",
        _advanced("S20", _NO, "Yes(Other Design)", "Yes(Easy EDA Design)"),
        changes_board=False,
        listed_default=True,
    ),
    Option(
        "pcba.nitrogen_reflow",
        _advanced("S19", _NO, "Yes (for Standard)", "Yes (for Economic)"),
        changes_board=False,
        listed_default=True,
    ),
    Option(
        "pcba.function_test",
        _advanced_yes_no("S25"),
        changes_board=False,
        listed_default=True,
    ),
    Option(
        "pcba.remark",
        AssemblyRemark("S07", _remark("S07")),
        changes_board=False,
        default="",
    ),
)


def _silkscreen(s: Selection) -> str | None:
    colour = s["pcb.color"]
    expected = "Black" if colour == "White" else "White"
    if s["pcb.silkscreen"] != expected:
        return (
            f"pcb.silkscreen: the form prints {expected} silkscreen on "
            f"{_show(colour)} solder mask; set {_show(expected)}"
        )
    return None


# efabb compares the outer copper weight with 2.5 oz wherever heavy copper
# changes what the form offers.
_HEAVY_COPPER = 2.5
# efabb Ki (~26043): the thicknesses at which 2-layer boards offer 3.5 and
# 4.5 oz; 2.5 oz is offered at 1.6 mm only (~26042).
_HEAVIEST_COPPER_THICKNESSES = (0.6, 0.8, 1.0, 1.2, 1.6, 2.0)


def via_coverings(
    layers: int, thickness: float, outer_copper: float
) -> tuple[str, ...]:
    """The via coverings efabb Us() leaves enabled for a board."""
    # Us() disables both capped coverings from 2.5 oz (~31631, ~31644).
    heavy = outer_copper >= _HEAVY_COPPER
    offered = []
    if layers != 4 and layers < 6:
        offered.append("Tented")
    offered.append("Untented" if layers < 6 else "Epoxy Filled & Untented")
    if layers != 1 and layers <= 4:
        offered.append("Plugged")
    if layers != 1 and not (layers == 2 and thickness <= 0.6) and not heavy:
        offered.append("Epoxy Filled & Capped")
    if layers > 2 and not heavy:
        offered.append("Copper paste Filled & Capped")
    return tuple(offered)


def _via_covering(s: Selection) -> str | None:
    layers, thickness = whole(s, "pcb.layers"), number(s, "pcb.thickness")
    copper = number(s, "pcb.outer_copper_weight")
    offered = via_coverings(layers, thickness, copper)
    if s["pcb.via_covering"] not in offered:
        board = f"a {layers}-layer board of {_show(thickness)} mm"
        if copper >= _HEAVY_COPPER:
            board += f" with {copper:g} oz outer copper"
        return (
            f"pcb.via_covering: {_show(s['pcb.via_covering'])} is not offered "
            f"for {board}; choose one of: " + ", ".join(_show(v) for v in offered)
        )
    return None


def _different_design(s: Selection) -> str | None:
    # efabb (~28825) switches more than one design to Panel by Customer,
    # whose 1 column and 1 row it sends (~28880), and disables Single PCB and
    # Panel by JLCPCB (~19461, ~19505).
    designs = s["pcb.different_design"]
    panel = (
        s["pcb.delivery_format"],
        s.get("pcb.panel_columns"),
        s.get("pcb.panel_rows"),
    )
    if designs != 1 and panel != ("Panel by Customer", 1, 1):
        return (
            f"pcb.different_design: {designs} designs need pcb.delivery_format "
            '"Panel by Customer" with pcb.panel_columns 1 and pcb.panel_rows 1'
        )
    return None


def _assembly_side(s: Selection) -> str | None:
    if s["pcba.side"] == "Both Sides" and s["pcba.type"] != "Standard":
        return 'pcba.side: "Both Sides" needs pcba.type "Standard"'
    return None


def _economic_osp(s: Selection) -> str | None:
    # efabb (~27995-27997) switches pcbAType to 0, Standard, when adornPut is
    # "OSP".
    if s["pcba.type"] == "Economic" and s["pcb.surface_finish"] == "OSP":
        return (
            'pcba.type: "Economic" is not offered with pcb.surface_finish '
            '"OSP"; set "Standard"'
        )
    return None


def _storage(key: str, s: Selection) -> str | None:
    # efabb disables storage's Yes for Economic (~13712, ~13772) and clears
    # both flags on choosing it (~12113): "Stencil Storage is only available
    # for Standard PCBA service."
    if s[key] is True and s["pcba.type"] == "Economic":
        return f'{key}: true needs pcba.type "Standard"'
    return None


def _assembly_quantity(s: Selection) -> str | None:
    boards, assembled = whole(s, "pcb.quantity"), whole(s, "pcba.quantity")
    if assembled > boards:
        return f"pcba.quantity: {assembled} exceeds pcb.quantity {boards}"
    if assembled == boards:
        return None
    if s["pcba.type"] == "Standard" and assembled < _MIN_STANDARD_ASSEMBLY:
        return (
            f"pcba.quantity: Standard assembly of fewer than all {boards} "
            f"boards takes at least {_MIN_STANDARD_ASSEMBLY}"
        )
    if s["pcba.type"] == "Economic" and (boards, assembled) != _ECONOMIC_PARTIAL:
        return (
            f"pcba.quantity: Economic assembly takes all {boards} boards, "
            f"or {_ECONOMIC_PARTIAL[1]} of {_ECONOMIC_PARTIAL[0]}"
        )
    return None


_HASL = ("HASL(with lead)", "LeadFree HASL")
# efabb cl(): HASL(with lead) is disabled at these layer counts and
# thicknesses; stencilPlyDisabled() repeats the 0.6 and 2.0 mm pairs.
_LEADED_HASL_DISABLED = ((1, 0.8), (4, 0.8), (1, 2.0), (2, 0.6), (4, 0.6))


def _hasl_layers(s: Selection) -> str | None:
    # efabb cl(): both HASL finishes are disabled from 6 layers.
    finish, layers = s["pcb.surface_finish"], whole(s, "pcb.layers")
    if finish in _HASL and layers >= 6:
        return (
            f"pcb.surface_finish: {_show(finish)} is not offered for "
            f'{layers}-layer boards; choose "ENIG" or "OSP"'
        )
    return None


def _leaded_hasl_thickness(s: Selection) -> str | None:
    layers, thickness = whole(s, "pcb.layers"), number(s, "pcb.thickness")
    if (
        s["pcb.surface_finish"] == "HASL(with lead)"
        and (layers, thickness) in _LEADED_HASL_DISABLED
    ):
        return (
            'pcb.surface_finish: "HASL(with lead)" is not offered for a '
            f"{layers}-layer board of {_show(thickness)} mm"
        )
    return None


def _osp_layers(s: Selection) -> str | None:
    # efabb cl(): OSP is disabled on single-layer FR-4.
    if s["pcb.surface_finish"] == "OSP" and s["pcb.layers"] == 1:
        return 'pcb.surface_finish: "OSP" is not offered for 1-layer boards'
    return None


def outer_copper_weights(layers: int, thickness: float) -> tuple[float, ...]:
    """The outer copper weights efabb Ki offers a board and leaves enabled."""
    offered = [1.0]
    # efabb cuprumThicknessDisabled(): la disables 2 oz on 1 layer and, through
    # oa, on 2 layers at 0.6 mm or less; stencilPlyDisabled() disables those
    # thicknesses for 2 oz on 1 or 2 layers.
    if layers != 1 and not (layers == 2 and thickness <= 0.6):
        offered.append(2.0)
    if layers == 2 and thickness == 1.6:
        offered.append(2.5)
    if layers == 2 and thickness in _HEAVIEST_COPPER_THICKNESSES:
        offered += [3.5, 4.5]
    return tuple(offered)


def _outer_copper(s: Selection) -> str | None:
    layers, thickness = whole(s, "pcb.layers"), number(s, "pcb.thickness")
    copper = number(s, "pcb.outer_copper_weight")
    offered = outer_copper_weights(layers, thickness)
    if copper not in offered:
        return (
            f"pcb.outer_copper_weight: {copper:g} oz is not offered for a "
            f"{layers}-layer board of {_show(thickness)} mm; choose one of: "
            + ", ".join(f"{w:g}" for w in offered)
        )
    return None


def _inner_copper(s: Selection) -> str | None:
    # efabb innerCuprumThicknessDisabled(): ca disables 2 oz on 8 layers at
    # 0.8 or 1.0 mm.
    layers, thickness = whole(s, "pcb.layers"), number(s, "pcb.thickness")
    if (
        s["pcb.inner_copper_weight"] == 2
        and layers == 8
        and thickness in (0.8, 1.0)
    ):
        return (
            "pcb.inner_copper_weight: 2 oz is not offered for an 8-layer "
            f"board of {_show(thickness)} mm"
        )
    return None


def _purple(s: Selection) -> str | None:
    # efabb Purple button: disabled below 0.8 mm unless the finish is ENIG or
    # OSP; cl() disables both HASL finishes on Purple at 0.6 mm or less.
    thickness = number(s, "pcb.thickness")
    if (
        s["pcb.color"] == "Purple"
        and thickness < 0.8
        and s["pcb.surface_finish"] not in ("ENIG", "OSP")
    ):
        return (
            f'pcb.color: "Purple" at {_show(thickness)} mm needs '
            'pcb.surface_finish "ENIG" or "OSP"'
        )
    return None


def _castellated_layers(s: Selection) -> str | None:
    # efabb castellated "Yes" button: disabled on 1 layer; layersDisabled()
    # disables 1 layer when castellated holes are on.
    if s["pcb.castellated_holes"] is True and s["pcb.layers"] == 1:
        return "pcb.castellated_holes: not offered for 1-layer boards"
    return None


def _electrical_test_layers(s: Selection) -> str | None:
    # efabb renders Not Test only when stencilLayer is 1 (~41769) and Random
    # Test only at 1 layer or for 2-layer batch orders (~41636); from 4
    # layers Sr() (~29361) and gr() (~28812) switch Random Test to Fully
    # Test. What the order allows below 4 layers needs the quote's order
    # type, so limits.electrical_test_problems checks it before the draft.
    test, layers = s["pcb.electrical_test"], whole(s, "pcb.layers")
    if (test == "Not Test" and layers != 1) or (
        test == "Flying Probe Random Test" and layers >= 4
    ):
        return (
            f"pcb.electrical_test: {_show(test)} is not offered for "
            f"{layers}-layer boards; set {_show(_FULLY_TESTED)}"
        )
    return None


def _electrical_test_purple(s: Selection) -> str | None:
    # efabb (~28278) switches Not Test on Purple solder mask to Fully Test.
    if s["pcb.electrical_test"] == "Not Test" and s["pcb.color"] == "Purple":
        return (
            'pcb.electrical_test: "Not Test" is not offered on "Purple" solder '
            f"mask; set {_show(_FULLY_TESTED)}"
        )
    return None


_ENIG = "ENIG"


def _edge_plating(s: Selection) -> str | None:
    # efabb Edge Plating "Yes" (~42618-42622): disabled at 1 layer, below
    # 0.6 mm, which pcb.thickness does not offer, and unless the finish is
    # ENIG; cl() (~34352-34406) disables the other finishes with it.
    if s["pcb.edge_plating"] is not True:
        return None
    if s["pcb.layers"] == 1:
        return "pcb.edge_plating: true is not offered for 1-layer boards; set false"
    if s["pcb.surface_finish"] != _ENIG:
        return f'pcb.edge_plating: true needs pcb.surface_finish "{_ENIG}"'
    return None


def _press_fit(s: Selection) -> str | None:
    # efabb Press-Fit Hole buttons (~42512): any but "No" is disabled unless
    # the finish is ENIG; cl() disables the other finishes with it.
    holes = s["pcb.press_fit_holes"]
    if holes != _NO and s["pcb.surface_finish"] != _ENIG:
        return (
            f"pcb.press_fit_holes: {_show(holes)} needs pcb.surface_finish "
            f'"{_ENIG}"'
        )
    return None


STANDARD_VIA = "0.3mm/(0.4/0.45mm)"
_SMALLEST_VIA = "0.1mm/(0.2/0.25mm)"


def _small_via_kelvin(s: Selection) -> str | None:
    # efabb Ea() (~27788-27790) sets advancedOptionsDisabled1 for any min via
    # but 0.3 mm, with which Rs() (~31449-31458) chooses 4-wire Kelvin Test
    # "Yes" and its buttons are disabled (~43809-43812).
    via = s["pcb.min_via_hole"]
    if via != STANDARD_VIA and s["pcb.kelvin_test"] is not True:
        return (
            f"pcb.kelvin_test: pcb.min_via_hole {_show(via)} needs the 4-wire "
            "Kelvin test; set true"
        )
    return None


def _small_via_covering(s: Selection) -> str | None:
    # efabb Ea() (~27782-27787): on 2 layers a min via of 0.25 mm or less
    # sets advancedOptionsDisabled2, with which Us() (~31608-31640) disables
    # Tented, Untented and Copper paste Filled & Capped and da() picks
    # Plugged.
    via, covering = s["pcb.min_via_hole"], s["pcb.via_covering"]
    if s["pcb.layers"] != 2 or via == STANDARD_VIA:
        return None
    offered = [
        v
        for v in via_coverings(
            2, number(s, "pcb.thickness"), number(s, "pcb.outer_copper_weight")
        )
        if v in ("Plugged", "Epoxy Filled & Capped")
    ]
    if covering not in offered:
        return (
            f"pcb.via_covering: {_show(covering)} is not offered on 2-layer "
            f"boards with pcb.min_via_hole {_show(via)}; choose one of: "
            + ", ".join(_show(v) for v in offered)
        )
    return None


def _smallest_via(s: Selection) -> str | None:
    # efabb mvhcDisabled() (~36010-36016): 0.1 mm is disabled above 1.0 mm
    # and with either HASL finish, which cl() disables with it. Its clauses
    # for 0.15 and 0.2 mm need 2.5 mm or more, which pcb.thickness does not
    # offer.
    if s["pcb.min_via_hole"] != _SMALLEST_VIA:
        return None
    thickness, finish = number(s, "pcb.thickness"), s["pcb.surface_finish"]
    if thickness > 1:
        why = "for boards thicker than 1.0 mm"
    elif finish in _HASL:
        why = f"with pcb.surface_finish {_show(finish)}"
    else:
        return None
    return (
        f"pcb.min_via_hole: {_show(_SMALLEST_VIA)} is not offered {why}; choose "
        '"0.15mm/(0.25/0.3mm)" or larger'
    )


def _silkscreen_technology(s: Selection) -> str | None:
    # efabb disabledSite() (~35467) disables High-precision on 1-layer FR-4.
    technology = s["pcb.silkscreen_technology"]
    if technology == "High-precision Printing Silkscreen" and s["pcb.layers"] == 1:
        return (
            f"pcb.silkscreen_technology: {_show(technology)} is not offered for "
            '1-layer boards; set "Ink-jet Printing Silkscreen"'
        )
    return None


def _product_kelvin(s: Selection) -> str | None:
    # efabb Rs() (~31449-31458): Aerospace and Medical (orderProductType 2
    # and 3) choose 4-wire Kelvin Test "Yes" from 2 layers and disable its
    # buttons. The rule runs only where the test applies, from 2 layers.
    product = s["pcb.product_type"]
    if product in ("Aerospace", "Medical") and s["pcb.kelvin_test"] is not True:
        return (
            f"pcb.kelvin_test: pcb.product_type {_show(product)} needs the 4-wire "
            "Kelvin test from 2 layers; set true"
        )
    return None


_HORIZONTAL_PLATING = "Horizontal Electroless Copper Plating"


def _heavy_copper(s: Selection) -> float | None:
    """The outer copper weight when it is heavy copper the board is offered;
    _outer_copper names a weight it is not offered."""
    copper = number(s, "pcb.outer_copper_weight")
    offered = outer_copper_weights(whole(s, "pcb.layers"), number(s, "pcb.thickness"))
    return copper if copper >= _HEAVY_COPPER and copper in offered else None


def _via_plating(s: Selection) -> str | None:
    # efabb viaPlatingOptionDisabled() (~35804-35812): the capped coverings
    # (adornBestrow 4 and 5) leave only horizontal electroless plating,
    # which da() (~27353) chooses, and 2.5 oz or more leaves only
    # Conductive Adhesive. Where the board is offered no capped covering,
    # which _via_covering names, the covering decides no plating method;
    # where it is offered one, the user's next covering likely needs it.
    method, covering = s["pcb.via_plating_method"], s["pcb.via_covering"]
    copper = _heavy_copper(s)
    offered = via_coverings(
        whole(s, "pcb.layers"),
        number(s, "pcb.thickness"),
        number(s, "pcb.outer_copper_weight"),
    )
    capped = ("Epoxy Filled & Capped", "Copper paste Filled & Capped")
    if covering in capped and any(c in offered for c in capped):
        if method != _HORIZONTAL_PLATING:
            return (
                f"pcb.via_plating_method: {_show(method)} is not offered with "
                f"pcb.via_covering {_show(covering)}; set {_show(_HORIZONTAL_PLATING)}"
            )
    elif copper is not None and method != "Conductive Adhesive":
        return (
            f"pcb.via_plating_method: {_show(method)} is not offered with "
            f'{copper:g} oz outer copper; set "Conductive Adhesive"'
        )
    return None


def _superb_paper(s: Selection) -> str | None:
    # efabb Ea() (~27712-27728) chooses Paper between PCBs "Yes" with Superb
    # Quality, and disabledPPBP() (~35445) disables its "No" while Superb
    # Quality is chosen.
    if (
        s["pcb.appearance_quality"] == "Superb Quality"
        and s["pcb.paper_between_pcbs"] is not True
    ):
        return (
            "pcb.paper_between_pcbs: false is not offered with "
            'pcb.appearance_quality "Superb Quality"; set true'
        )
    return None


def _economic_service(key: str, value: ConfigValue, s: Selection) -> str | None:
    # efabb (~27966-27997) switches pcbAType to 0, Standard, with Precision
    # outline tolerance, Edge Plating or Paper between PCBs chosen; the
    # Precision button is disabled with Economic PCBA (~41324).
    if s["pcba.type"] == "Economic" and s[key] == value:
        return (
            f'pcba.type: "Economic" is not offered with {key} {_show(value)}; set '
            '"Standard"'
        )
    return None


def chosen_reports(s: Selection) -> tuple[str, ...]:
    reports = s["pcb.inspection_report"]
    return reports if isinstance(reports, tuple) else ()


def remove_reports(reports: list[str], why: str) -> str:
    """The problem with chosen inspection reports the form does not offer."""
    named = ", ".join(_show(report) for report in reports)
    verb, them = ("is", "it") if len(reports) == 1 else ("are", "them")
    return f"pcb.inspection_report: {named} {verb} not offered {why}; remove {them}"


ROHS_REPORT = "ROHS Test Report"
NICKEL_REPORT = "Nickel Corrosion Test Report"
ELECTRICAL_REPORT = "Electrical Test Report"
# efabb Ki() (~26966-26975) offers 1-layer boards these reports alone.
_ONE_LAYER_REPORTS = (
    "Final Inspection Report",
    "Reliability Test Report",
    ELECTRICAL_REPORT,
)
# efabb ta (~27119) and Zi() (~27102-27108): heavy copper on 2-layer FR-4,
# the only boards that offer it, rules out these reports.
_HEAVY_COPPER_REPORTS = (
    ROHS_REPORT,
    NICKEL_REPORT,
    "SEM Inspection Report",
    "Ionic Contamination Test Report",
)


def _one_layer_reports(s: Selection) -> str | None:
    unoffered = [r for r in chosen_reports(s) if r not in _ONE_LAYER_REPORTS]
    if s["pcb.layers"] == 1 and unoffered:
        return remove_reports(unoffered, "for 1-layer boards")
    return None


def _report_finish(s: Selection) -> str | None:
    # efabb aa() (~27129-27134): the RoHS report is disabled with HASL with
    # lead, and the nickel report with either HASL or OSP; cl()
    # (~34352-34406) disables those finishes with them.
    reports, finish = chosen_reports(s), s["pcb.surface_finish"]
    if ROHS_REPORT in reports and finish == "HASL(with lead)":
        return remove_reports(
            [ROHS_REPORT], f"with pcb.surface_finish {_show(finish)}"
        )
    if NICKEL_REPORT in reports and finish != _ENIG:
        return (
            f"pcb.inspection_report: {_show(NICKEL_REPORT)} needs "
            f'pcb.surface_finish "{_ENIG}"'
        )
    return None


def _report_test(s: Selection) -> str | None:
    # efabb aa() (~27138): the Electrical Test Report is disabled unless
    # flyingTest is 2, Fully Test, or 6, E-Test Fixture.
    if ELECTRICAL_REPORT in chosen_reports(s) and s["pcb.electrical_test"] not in (
        _FULLY_TESTED,
        "E-Test Fixture",
    ):
        return (
            f"pcb.inspection_report: {_show(ELECTRICAL_REPORT)} needs "
            f'pcb.electrical_test "{_FULLY_TESTED}" or "E-Test Fixture"'
        )
    return None


def _report_copper(s: Selection) -> str | None:
    unoffered = [r for r in chosen_reports(s) if r in _HEAVY_COPPER_REPORTS]
    copper = _heavy_copper(s)
    if copper is not None and unoffered:
        return remove_reports(unoffered, f"with {copper:g} oz outer copper")
    return None


def _impedance_stackup(s: Selection) -> str | None:
    # efabb judgeImpedanceIsNoRequire() (~35944-35950) reads the chosen
    # stackup's name in lower case; "no requirement" disables Impedance
    # Control ±10% (~39846-39851), and ±10% disables that stackup
    # (~39692-39700).
    stackup = s["pcb.layer_stackup"]
    if (
        s["pcb.impedance_control"] == _TEN_PERCENT
        and isinstance(stackup, str)
        and stackup.lower() == "no requirement"
    ):
        return (
            f"pcb.impedance_control: {_show(_TEN_PERCENT)} is not offered with "
            f'pcb.layer_stackup {_show(stackup)}; set "No requirement" or name '
            "another stackup"
        )
    return None


# Clauses that depend on server state (holiday mode, build time, account
# lists), on the board size from gerber detection or on the quote are not
# checked here.
_RULES = (
    Rule(("pcb.different_design", "pcb.delivery_format"), _different_design),
    Rule(("pcb.color", "pcb.silkscreen"), _silkscreen),
    Rule(
        (
            "pcb.layers",
            "pcb.thickness",
            "pcb.outer_copper_weight",
            "pcb.via_covering",
        ),
        _via_covering,
    ),
    Rule(("pcb.layers", "pcb.surface_finish"), _hasl_layers),
    Rule(
        ("pcb.layers", "pcb.thickness", "pcb.surface_finish"),
        _leaded_hasl_thickness,
    ),
    Rule(("pcb.layers", "pcb.surface_finish"), _osp_layers),
    Rule(
        ("pcb.layers", "pcb.thickness", "pcb.outer_copper_weight"), _outer_copper
    ),
    Rule(
        ("pcb.layers", "pcb.thickness", "pcb.inner_copper_weight"), _inner_copper
    ),
    Rule(("pcb.thickness", "pcb.color", "pcb.surface_finish"), _purple),
    Rule(("pcb.layers", "pcb.castellated_holes"), _castellated_layers),
    Rule(("pcb.layers", "pcb.electrical_test"), _electrical_test_layers),
    Rule(("pcb.color", "pcb.electrical_test"), _electrical_test_purple),
    Rule(("pcba.type", "pcba.side"), _assembly_side),
    Rule(("pcb.surface_finish", "pcba.type"), _economic_osp),
    Rule(("pcb.quantity", "pcba.type", "pcba.quantity"), _assembly_quantity),
    Rule(
        ("pcba.type", "pcba.stencil_storage"),
        functools.partial(_storage, "pcba.stencil_storage"),
    ),
    Rule(
        ("pcba.type", "pcba.fixture_storage"),
        functools.partial(_storage, "pcba.fixture_storage"),
    ),
    Rule(("pcb.layers", "pcb.surface_finish", "pcb.edge_plating"), _edge_plating),
    Rule(("pcb.surface_finish", "pcb.press_fit_holes"), _press_fit),
    Rule(("pcb.min_via_hole", "pcb.kelvin_test"), _small_via_kelvin),
    Rule(
        (
            "pcb.layers",
            "pcb.thickness",
            "pcb.outer_copper_weight",
            "pcb.via_covering",
            "pcb.min_via_hole",
        ),
        _small_via_covering,
    ),
    Rule(
        ("pcb.thickness", "pcb.surface_finish", "pcb.min_via_hole"), _smallest_via
    ),
    Rule(("pcb.layers", "pcb.silkscreen_technology"), _silkscreen_technology),
    Rule(("pcb.product_type", "pcb.kelvin_test"), _product_kelvin),
    Rule(
        (
            "pcb.layers",
            "pcb.thickness",
            "pcb.outer_copper_weight",
            "pcb.via_covering",
            "pcb.via_plating_method",
        ),
        _via_plating,
    ),
    Rule(("pcb.appearance_quality", "pcb.paper_between_pcbs"), _superb_paper),
    *(
        Rule(("pcba.type", key), functools.partial(_economic_service, key, value))
        for key, value in (
            ("pcb.board_outline_tolerance", "±0.1mm(Precision)"),
            ("pcb.edge_plating", True),
            ("pcb.paper_between_pcbs", True),
        )
    ),
    Rule(("pcb.layers", "pcb.inspection_report"), _one_layer_reports),
    Rule(("pcb.surface_finish", "pcb.inspection_report"), _report_finish),
    Rule(("pcb.electrical_test", "pcb.inspection_report"), _report_test),
    Rule(
        (
            "pcb.layers",
            "pcb.thickness",
            "pcb.outer_copper_weight",
            "pcb.inspection_report",
        ),
        _report_copper,
    ),
    Rule(("pcb.layer_stackup", "pcb.impedance_control"), _impedance_stackup),
)


# Services the CLI offers no key for, which efabb fr() (~28921-28937) and
# the add's list (~32750-32770) send where they apply, at "No": Blind Slots,
# and Countersink Hole and Backdrill by layers and thickness.
_UNKEYED_SERVICES: tuple[tuple[str, Callable[[Selection], bool]], ...] = (
    ("BVH", lambda s: True),
    (
        "CKHE",
        lambda s: whole(s, "pcb.layers") != 1 and number(s, "pcb.thickness") >= 0.6,
    ),
    (
        "BKDG",
        lambda s: number(s, "pcb.thickness") > 0.6 and whole(s, "pcb.layers") >= 4,
    ),
)


UNKEYED_SERVICES = frozenset(code for code, _ in _UNKEYED_SERVICES)
# Services the draft never sends for the orders the CLI makes: the 2D
# barcode's QRCPT and 2DBS go only with mark type 4 (~32759, ~32771), and
# the humidity card not at the draft template's typeNum 4 (~32768).
_UNSENT_SERVICES = ("QRCPT", "2DBS", "HIC")


def _option_services(option: Option) -> set[str]:
    """The codes of the services an option sends for any of its values."""
    values = option.values
    if isinstance(values, MinViaHole):
        values = values.labels
    sets: list[Fields] = []
    if isinstance(values, Choices):
        sets += values.by_value.values()
    if isinstance(values, Reports):
        sets.append(values.encode((), {}))
    if option.when:
        sets.append(option.when.otherwise)
    prefix = f"{SERVICES}."
    return {
        path.removeprefix(prefix)
        for fields in sets
        for path in fields
        if path.startswith(prefix)
    }


# The services efabb nl() (~34206-34241) sets from the material chosen:
# FT155's option named by the entry's tagValue and OR_BR's by its brand.
MATERIAL_SERVICES = ("FT155", "OR_BR")

# The services some option or the board decides on, by code.
KNOWN_SERVICES = frozenset(
    {code for option in OPTIONS for code in _option_services(option)}
    | UNKEYED_SERVICES
    | set(_UNSENT_SERVICES)
    | set(MATERIAL_SERVICES)
)


def service_value(key: str, label: str) -> ConfigValue | None:
    """The value of service option ``key`` that chooses the service's option
    with this label alone; None when the CLI has none."""
    (values,) = [option.values for option in OPTIONS if option.key == key]
    if isinstance(values, MinViaHole):
        values = values.labels
    if isinstance(values, Reports):
        if label == _NO:
            return ()
        return (label,) if label in values.labels else None
    if isinstance(values, Choices):
        for value, fields in values.by_value.items():
            if list(fields.values()) == [[label]]:
                return value
    return None


def _advanced_codes(option: Option) -> set[str]:
    """The codes of the PCBA advanced items an option chooses children of."""
    values = option.values
    if isinstance(values, AssemblyRemark):
        return {values.code}
    if not isinstance(values, Choices):
        return set()
    prefix = f"{ADVANCED}."
    return {
        path.removeprefix(prefix)
        for fields in values.by_value.values()
        for path in fields
        if path.startswith(prefix)
    }


def _remark_codes(option: Option) -> set[str]:
    """The codes of the PCBA advanced items an option holds the remark of."""
    values = option.values
    if isinstance(values, AssemblyRemark):
        values = values.text
    if not isinstance(values, Text):
        return set()
    prefix = f"{REMARKS}."
    return {
        path.removeprefix(prefix) for path in values.fields if path.startswith(prefix)
    }


# The option that chooses each PCBA advanced item's child, and the one that
# holds the remark of its children that take one, by the item's code.
ADVANCED_KEYS = {
    code: option.key for option in OPTIONS for code in _advanced_codes(option)
}
REMARK_KEYS = {code: option.key for option in OPTIONS for code in _remark_codes(option)}


def advanced_value(key: str, label: str) -> ConfigValue | None:
    """The value of PCBA advanced option ``key`` that chooses the child
    with this label; None when the CLI has none."""
    (values,) = [option.values for option in OPTIONS if option.key == key]
    if isinstance(values, Choices):
        for value, fields in values.by_value.items():
            if list(fields.values()) == [label]:
                return value
    return None


@dataclass(frozen=True, slots=True)
class EncodedOptions:
    """The config's options and the payload fields they set."""

    options: dict[str, ConfigValue]
    payload: Payload
    # The options the config left out that took their default, in OPTIONS
    # order; ``options`` holds their values.
    defaulted: tuple[str, ...]


def encode_options(
    sections: Mapping[str, Mapping[str, object]], defaults: Selection | None = None
) -> EncodedOptions:
    """Validate the ``pcb`` and ``pcba`` sections and encode them.

    A left-out option that applies takes its default, or its value in
    ``defaults``: JLCPCB's default where its service list's differs. The
    rules judge the options with the defaults filled in, and a rule broken
    by one of ``defaults`` says that JLCPCB's default has changed. An option
    whose default JLCPCB's list gives takes it from ``defaults`` as the
    expected default, not a changed one; without it the option has no
    value, and an option that depends on it keeps the value the config
    states, to be judged once the default is known. Raises OptionsError
    naming every unknown, missing or invalid option.
    """
    changed = defaults or {}
    problems = _unknown_keys(sections)
    selection: dict[str, ConfigValue] = {}
    defaulted: list[str] = []
    # The CLI's default of each option that took one of ``defaults``.
    replaced: dict[str, ConfigValue | None] = {}
    fields: dict[str, JsonValue] = {}
    # Each option off the form, with where it applies.
    not_applying: dict[str, str] = {}
    # The left-out options that wait for the default JLCPCB's list gives.
    waiting: set[str] = set()
    for option in OPTIONS:
        condition = option.when
        section, name = option.key.split(".")
        table = sections.get(section, {})
        # An option whose dependency does not apply does not apply either.
        chained = condition is not None and any(
            k in not_applying for k in condition.depends_on
        )
        # A missing or invalid dependency leaves unjudged whether its
        # dependents apply.
        unjudged = (
            condition is not None
            and not chained
            and any(k not in selection for k in condition.depends_on)
        )
        waits = (
            condition is not None
            and unjudged
            and all(k in selection or k in waiting for k in condition.depends_on)
        )
        if condition and (unjudged or chained or not condition.holds(selection)):
            where = f"applies only when {condition.description}"
            # A dependency off the form is named with its own condition, so
            # that the message does not send the user to a key that cannot
            # be set either.
            off = next((k for k in condition.depends_on if k in not_applying), None)
            if off is not None:
                where += f", and {off} {not_applying[off]}"
            if name in table:
                # A value the option cannot take is named as such, so that a
                # value written for another meaning of the key lists the
                # values the key takes, and with where the option applies.
                try:
                    value = option.values.parse(table[name], selection)
                except ValueError as exc:
                    suffix = "" if unjudged else f"; it {where}"
                    problems.append(f"{option.key}: {exc}{suffix}")
                else:
                    if waits:
                        selection[option.key] = value
                    elif not unjudged:
                        problems.append(f"{option.key}: {where}")
            if unjudged:
                continue
            not_applying[option.key] = where
            # An option whose dependency is off the form is off it too, so
            # the form sends nothing for it.
            if not chained:
                fields.update(condition.otherwise)
            continue
        default = changed.get(option.key, option.default)
        by_choice = option.choice_default
        if by_choice and selection.get(by_choice.key) == by_choice.choice:
            # The form's click on the choice sets the option whatever the
            # service list's default.
            default = by_choice.value
        elif (
            name not in table
            and option.key in changed
            and not option.listed_default
        ):
            replaced[option.key] = option.default
        if name not in table and default is not None:
            selection[option.key] = default
            defaulted.append(option.key)
            continue
        if name not in table and option.listed_default:
            waiting.add(option.key)
            continue
        if name not in table:
            required = (
                f" (required when {condition.description})" if condition else ""
            )
            problems.append(
                f"{option.key}: missing{required}; set one of: "
                f"{option.values.describe()}"
            )
            continue
        try:
            selection[option.key] = option.values.parse(table[name], selection)
        except ValueError as exc:
            problems.append(f"{option.key}: {exc}")
    for rule in _RULES:
        if all(k in selection for k in rule.depends_on):
            problem = rule.problem(selection)
            if problem:
                problems.append(
                    problem
                    + "".join(
                        f"; JLCPCB's default for {key} has changed from "
                        f"{_show(replaced[key])} to {_show(selection[key])}, so "
                        "state a value for it"
                        for key in rule.depends_on
                        if key in replaced
                    )
                )
    if problems:
        raise OptionsError(problems)
    options: dict[str, ConfigValue] = {}
    for option in OPTIONS:
        if option.key in selection:
            value = selection[option.key]
            options[option.key] = value
            fields.update(option.values.encode(value, selection))
    for code, applies in _UNKEYED_SERVICES:
        if applies(selection):
            fields.update(_service(code, _NO))
    return EncodedOptions(options, _payload(fields), tuple(defaulted))


def encode_values(values: Selection, selection: Selection) -> Payload:
    """The payload fields ``values`` set, each encoded as a value the config
    states; ``selection`` holds every option's value, those of ``values``
    included."""
    fields: dict[str, JsonValue] = {}
    for option in OPTIONS:
        if option.key in values:
            fields.update(option.values.encode(values[option.key], selection))
    return _payload(fields)


def ruled_out_by(selection: Selection, key: str) -> list[str]:
    """The other options of each rule on ``key`` that ``selection`` breaks."""
    return [
        other
        for rule in _RULES
        if key in rule.depends_on
        and all(k in selection for k in rule.depends_on)
        and rule.problem(selection)
        for other in rule.depends_on
        if other != key
    ]


def _unknown_keys(sections: Mapping[str, Mapping[str, object]]) -> list[str]:
    known = {option.key for option in OPTIONS}
    problems = []
    for section, table in sections.items():
        for name in table:
            key = f"{section}.{name}"
            if key not in known:
                close = difflib.get_close_matches(key, known, n=1)
                hint = f"; did you mean {close[0]}?" if close else ""
                problems.append(f"{key}: unknown option{hint}")
    return problems


def _payload(fields: Mapping[str, JsonValue]) -> Payload:
    payload: Payload = {
        PCB_GOODS: {},
        SMT_GOODS: {},
        SERVICES: {},
        ADVANCED: {},
        REMARKS: {},
    }
    for path, value in fields.items():
        target, name = path.split(".", 1)
        payload[target][name] = copy.deepcopy(value)
    return payload


class Stored(StrEnum):
    """How the read-back reports a stored field."""

    # Compared with the sent value.
    ECHOED = "echoed"
    # Compared with JLCPCB's code for the sent value; unverified when the
    # code for that value is not known.
    RECODED = "recoded"
    # Null passes; any other value is compared with the sent value.
    NULL_OR_ECHOED = "null or echoed"
    # Not compared.
    SET_BY_JLCPCB = "set by JLCPCB"


@dataclass(frozen=True, slots=True)
class Readback:
    """The read-back's expectation for one stored field."""

    stored: Stored
    # The sent field it reflects, as "pcbGoods.name" or "smtGoodsParam.name".
    sent: str | None = None
    # For RECODED: JLCPCB's stored code for each sent value seen so far.
    recoding: Mapping[ConfigValue, JsonValue] = field(default_factory=dict)


def _echoed(section: str, sent: str, *names: str) -> dict[str, Readback]:
    return {
        f"{section}.{name}": Readback(Stored.ECHOED, f"{sent}.{name}")
        for name in names
    }


def _null_or_echoed(*names: str) -> dict[str, Readback]:
    return {
        f"{PCB_GOODS}.{name}": Readback(
            Stored.NULL_OR_ECHOED, f"{PCB_GOODS}.{name}"
        )
        for name in names
    }


def _set_by_jlcpcb(section: str, *names: str) -> dict[str, Readback]:
    return {f"{section}.{name}": Readback(Stored.SET_BY_JLCPCB) for name in names}


SMT_CACHE = "smtGoodsCache"

# Every field of the HALSPA read-back of 2026-12-01. The read-back answers
# with data.pcbGoods and, once the BOM and CPL are uploaded,
# data.smtGoodsCache; nested objects are compared field by field.
READBACK: dict[str, Readback] = {
    **_echoed(
        PCB_GOODS,
        PCB_GOODS,
        "fileAccessId",
        "stencilLayer",
        "hdiGradeLevel",
        "stencilPly",
        "stencilNumber",
        "stencilWidth",
        "stencilLength",
        "stencilCounts",
        "adornColor",
        "charFontColor",
        "testProduct",
        "needTechnics",
        "sestencilCountX",
        "sestencilCountY",
        "halfHole",
        "halfHoleNumber",
        "goldFingerBevel",
        "impedanceFlag",
        "cuprumThickness",
        "insideCuprumThickness",
        "goldThickness",
        "adornPut",
        "orderRemark",
        "technologyDiscernNum",
        "stencilCompany",
        "stencilLengthInch",
        "stencilWidthInch",
        "promptLanguageType",
        "customerSestencilType",
        "customerSestencilX",
        "customerSestencilY",
        "plateType",
        "backToSingle",
        "orderProductType",
        "stiffener",
        "showTagValue",
        "smtExclusiveAchieve",
        "edaSoftware",
        "autoConfirmProductionFile",
        "columnSpacing",
        "rowSpacing",
        "columnSpacingInch",
        "rowSpacingInch",
        "qcShortFallHandling",
        "shortFallQtyCondition",
        "pcbCountersinkHoleInfo",
        "backDrillingVO",
        "markOnPcb.markOnPcbType",
    ),
    f"{PCB_GOODS}.isAddCustomerCode": Readback(
        Stored.RECODED, f"{PCB_GOODS}.isAddCustomerCode", {"no": "nocode"}
    ),
    # Codes from drafts replayed on 2026-12-02. Value 2 has the same code at
    # 6 layers, where the form labels it Epoxy Filled & Untented.
    f"{PCB_GOODS}.adornBestrow": Readback(
        Stored.RECODED,
        f"{PCB_GOODS}.adornBestrow",
        {
            1: "过孔盖油",
            2: "过孔开窗",
            3: "过孔塞油",
            4: "过孔塞树脂",
            5: "过孔塞铜浆",
        },
    ),
    # efabb (~16714) reads a stored goodsType of 1 as an example order and
    # any other as a batch order; the drafts of 2026-12-06 stored 1 and 0.
    f"{PCB_GOODS}.goodsType": Readback(
        Stored.RECODED, f"{PCB_GOODS}.orderType", {"example": 1, "batch": 0}
    ),
    **_null_or_echoed(
        # temp/info returns null even where the draft keeps the stackup, as
        # the cart shows it.
        "impedanceTemplateCode",
        "agreeShrinkHole",
        "agreeSplitHole",
        "edgeGrindingFlag",
        "orderType",
        "orderPlateBrandName",
        "pcbAType",
        "pcbBlindViaHoleInfoDTOList",
    ),
    **_set_by_jlcpcb(
        PCB_GOODS,
        "pcbGoodsAccessId",
        "customerId",
        "customerCode",
        "technicsSize",
        "technicsSizeInch",
        "goldfingerThickness",
        "shopCartPcbProcessEditorInfo",
        "markOnPcb.serialQrCodeConfig",
        "pressNumber",
        "buriedNumber",
        "historyStencilCounts",
        "historyStencilWitdh",
        "historyStencilLength",
        "historyStencilType",
        "stencilType",
        "boardGrade",
        "cascadeStructure",
        "processGrade",
        "deliveryExtend",
        "productWeight",
        "madeSmt",
        "shoppingCartKeyId",
        "gerberName",
        "pcbAchieveTime",
        "levelOne",
        "levelTwo",
        "levelThree",
        "levelFour",
        "levelFive",
        "levelSix",
        "batCountRemark",
        "repeatOrderSceneCode",
        "pcybColor",
        "originFileAccessId",
        "edaFileUuid",
    ),
    **_echoed(
        SMT_CACHE,
        SMT_GOODS,
        "locaitonHole",
        "patchType",
        "patchLocation",
        "spellBoardType",
        "pcbAType",
        "fiducials",
        "confirmFile",
        "increaseWidth",
        "increaseLength",
        "fixtureBackOrderFlag",
        "steelBackOrderFlag",
    ),
    f"{SMT_CACHE}.allPatchNum": Readback(Stored.ECHOED, f"{SMT_GOODS}.pasteNumber"),
    f"{SMT_CACHE}.pcbAchieveTime": Readback(
        Stored.ECHOED, f"{PCB_GOODS}.achieveDate"
    ),
    f"{SMT_CACHE}.relevanceFileAccessId": Readback(
        Stored.ECHOED, f"{PCB_GOODS}.fileAccessId"
    ),
    f"{SMT_CACHE}.autoConfirmDfmFlag": Readback(
        Stored.ECHOED, f"{PCB_GOODS}.autoConfirmDfmFlag"
    ),
    **_set_by_jlcpcb(
        SMT_CACHE,
        "smtGoodsCacheKeyId",
        "customerId",
        "customerCode",
        "smtGoodsCacheAccessId",
        "relevanceGoodsKeyId",
        "relevanceGoodsType",
        "matchColumn",
        "bomFileId",
        "coordinateFileId",
        "pasterFileId",
        "createTime",
        "updateTime",
        "smtAchieveTime",
        "matchStartTime",
        "smtCategoryKeyId",
        "smtCategoryEn",
        "deleted",
        "version",
        "personalRemark",
        "smtPersonalFileId",
        "assistOrderCode",
        "storeFixtureNum",
        "reduceFixtureFeeFlag",
        "reduceSteelFeeFlag",
        "reorderSceneCode",
        "reorderSceneDesc",
        "relevanceOrderId",
    ),
    # Not in the HALSPA read-back: temp/info lacks the layer sequence, and the
    # cart's reads hold null even where the form set it, so neither a
    # missing nor a null one is compared.
    **_null_or_echoed("laminationLevels"),
    # Not in any recorded read-back, of drafts sent with either flag true or
    # false, so a missing one is not compared.
    **_null_or_echoed("advancedOptionsDisabled1", "advancedOptionsDisabled2"),
}


@dataclass(frozen=True, slots=True)
class Mismatch:
    """A stored field that differs from what was sent."""

    field: str
    sent: JsonValue
    expected: JsonValue
    stored: JsonValue


@dataclass(frozen=True, slots=True)
class ReadbackCheck:
    """The outcome of comparing a read-back with what was sent."""

    mismatches: tuple[Mismatch, ...]
    # Stored fields READBACK does not know: the form has changed.
    unknown: tuple[str, ...]
    # Fields that could not be compared: absent from the read-back or from
    # what was sent, or sent with a value whose stored code is not known.
    unverified: tuple[str, ...]
    # Read-back sections missing or null although their counterpart was
    # sent: nothing in them was compared.
    absent_sections: tuple[str, ...]
    # Stored services and PCBA advanced items that were not sent.
    unsent: tuple[str, ...]


# Each read-back section and the sent section it reports.
_SECTIONS = {PCB_GOODS: PCB_GOODS, SMT_CACHE: SMT_GOODS}
_SERVICE = f"{SERVICES}."
_ADVANCED_ITEM = f"{STORED_ADVANCED}."


class _Absent:
    """A field missing from what was sent, which may itself hold null."""


_ABSENT = _Absent()


def compare_readback(
    sent: Mapping[str, Mapping[str, JsonValue]], stored: Mapping[str, JsonValue]
) -> ReadbackCheck:
    """Compare a read-back's ``data`` with the form state that was sent.

    ``sent`` holds the ``pcbGoods`` and ``smtGoodsParam`` of the request,
    its ``SERVICES`` entries by code in capitals, and its ``ADVANCED``
    elements by item code. A service is compared on the set of its options'
    configOptionName, which JLCPCB stores as sent; Inspection Report sends
    one entry per report. A PCBA advanced item is compared on its child's
    code and its remark, a null or empty remark being none.
    """
    fields = flatten_readback(stored)
    sections = [name for name in _SECTIONS if isinstance(stored.get(name), dict)]
    absent = [
        name
        for name, sent_name in _SECTIONS.items()
        if name not in sections and sent_name in sent
    ]
    if SERVICES in sent and not isinstance(stored.get(SERVICES), list):
        absent.append(SERVICES)
    if ADVANCED in sent and not isinstance(stored.get(STORED_ADVANCED), list):
        absent.append(STORED_ADVANCED)
    mismatches: list[Mismatch] = []
    unknown: list[str] = []
    unverified: list[str] = []
    for path, value in fields.items():
        if path.startswith((_SERVICE, _ADVANCED_ITEM)):
            continue
        readback = READBACK.get(path)
        if readback is None:
            unknown.append(path)
            continue
        if readback.sent is None:
            continue
        sent_value = _lookup(sent, readback.sent)
        if isinstance(sent_value, _Absent):
            unverified.append(path)
            continue
        expected = sent_value
        if readback.stored is Stored.RECODED:
            if (
                not isinstance(sent_value, (str, int, float))
                or sent_value not in readback.recoding
            ):
                unverified.append(path)
                continue
            expected = readback.recoding[sent_value]
        if readback.stored is Stored.NULL_OR_ECHOED and value is None:
            continue
        if not _same(value, expected):
            mismatches.append(Mismatch(path, sent_value, expected, value))
    for path, readback in READBACK.items():
        if (
            path not in fields
            and path.split(".", 1)[0] in sections
            and readback.stored in (Stored.ECHOED, Stored.RECODED)
            and readback.sent
            and not isinstance(_lookup(sent, readback.sent), _Absent)
        ):
            unverified.append(path)
    services = sent.get(SERVICES, {})
    for code, entries in services.items():
        path = f"{_SERVICE}{code}"
        if path not in fields:
            if SERVICES not in absent:
                unverified.append(path)
            continue
        names = _option_names(entries, "configOptionName")
        stored_names = _option_names(fields[path], "configOptionName")
        if set(names) != set(stored_names):
            labels = _option_names(entries, "configOptionShow")
            mismatches.append(
                Mismatch(path, list(labels), list(names), list(stored_names))
            )
    advanced = sent.get(ADVANCED, {})
    for code, element in advanced.items():
        path = f"{_ADVANCED_ITEM}{code}"
        if path not in fields:
            if STORED_ADVANCED not in absent:
                unverified.append(path)
            continue
        chosen = _choice(element)
        kept = _choice(fields[path])
        if (chosen["childCode"], chosen[REMARKS]) != (kept["childCode"], kept[REMARKS]):
            mismatches.append(Mismatch(path, chosen, chosen, kept))
    # Like a section, the services and the PCBA advanced items count only
    # where the request sent them.
    unsent = [
        path
        for path in fields
        if SERVICES in sent
        and path.startswith(_SERVICE)
        and path.removeprefix(_SERVICE) not in services
    ] + [
        path
        for path in fields
        if ADVANCED in sent
        and path.startswith(_ADVANCED_ITEM)
        and path.removeprefix(_ADVANCED_ITEM) not in advanced
    ]
    return ReadbackCheck(
        tuple(mismatches),
        tuple(unknown),
        tuple(unverified),
        tuple(absent),
        tuple(unsent),
    )


def _choice(entry: JsonValue) -> dict[str, JsonValue]:
    """A PCBA advanced element's or stored item's child and remark."""
    fields = entry if isinstance(entry, dict) else {}
    return {
        "childNameEn": fields.get("childNameEn"),
        "childCode": fields.get("childCode"),
        REMARKS: fields.get(REMARKS) or None,
    }


def _option_names(entries: JsonValue, name: str) -> tuple[str, ...]:
    """The ``name`` text of each service entry."""
    listed = entries if isinstance(entries, list) else []
    return tuple(
        text
        for entry in listed
        if isinstance(entry, dict) and isinstance(text := entry.get(name), str)
    )


def flatten_readback(stored: Mapping[str, JsonValue]) -> dict[str, JsonValue]:
    """A read-back's stored fields by path, as READBACK names them, its
    services' entries as ``SERVICES.<code>``, the code in capitals, and its
    PCBA advanced items as ``STORED_ADVANCED.<code>``.

    Only the sections that report stored options count; a section that is
    missing or null holds no fields.
    """
    fields: dict[str, JsonValue] = {}
    for name in _SECTIONS:
        section = stored.get(name)
        if isinstance(section, dict):
            _flatten(name, section, fields)
    services: dict[str, list[JsonValue]] = {}
    listed = stored.get(SERVICES)
    for entry in listed if isinstance(listed, list) else []:
        code = entry.get("serviceConfigCode") if isinstance(entry, dict) else None
        if isinstance(code, str):
            services.setdefault(f"{_SERVICE}{code.upper()}", []).append(entry)
    fields.update(services)
    items = stored.get(STORED_ADVANCED)
    for entry in items if isinstance(items, list) else []:
        code = entry.get("serviceItemCode") if isinstance(entry, dict) else None
        if isinstance(code, str):
            fields[f"{_ADVANCED_ITEM}{code}"] = entry
    return fields


def _flatten(prefix: str, value: JsonValue, into: dict[str, JsonValue]) -> None:
    # An object READBACK lists as one field, such as one JLCPCB fills in, is
    # a single field whatever it holds.
    if isinstance(value, dict) and prefix not in READBACK:
        for name, item in value.items():
            _flatten(f"{prefix}.{name}", item, into)
    else:
        into[prefix] = value


def _lookup(
    sent: Mapping[str, Mapping[str, JsonValue]], path: str
) -> JsonValue | _Absent:
    section, *names = path.split(".")
    if section not in sent:
        return _ABSENT
    value: JsonValue = dict(sent[section])
    for name in names:
        if not isinstance(value, dict) or name not in value:
            return _ABSENT
        value = value[name]
    return value


def _number(value: JsonValue) -> Decimal | None:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        return None
    return number if number.is_finite() else None


def _same(stored: JsonValue, expected: JsonValue) -> bool:
    """Equal, reading numbers and numeric text alike: JLCPCB stores the
    sent "1.6" as 1.6 and 2 as "2"."""
    if isinstance(stored, bool) or isinstance(expected, bool):
        return type(stored) is type(expected) and stored == expected
    a, b = _number(stored), _number(expected)
    if a is not None and b is not None:
        return a == b
    return stored == expected
