"""Submit a board's PCB and PCBA order up to JLCPCB's assembly draft.

``submit`` makes the calls of one browser submission on cart.jlcpcb.com, in
the browser's order, and stops at the assembly draft: it never adds to the
cart, checks out, pays or edits placements. The user goes on from the
draft's URL in the browser.

Request bodies start from form templates recorded from the HALSPA submission
JLCPCB accepted on 2026-12-01, shipped as package data under ``templates/``
with the recording's identifiers removed; the run writes its own in.
"""

import copy
import functools
import hashlib
import html
import json
import math
import re
import time
import urllib.parse
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from decimal import Decimal
from importlib import resources
from typing import NotRequired, TypedDict

from jlcpcb_cli.core import limits
from jlcpcb_cli.core.form_options import (
    ADVANCED,
    ADVANCED_KEYS,
    KNOWN_SERVICES,
    MATERIAL_SERVICES,
    OPTIONS,
    PCB_GOODS,
    READBACK,
    REMARK_KEYS,
    REMARKS,
    SERVICES,
    SMT_CACHE,
    STORED_ADVANCED,
    SMT_GOODS,
    UNKEYED_SERVICES,
    ConfigValue,
    JsonValue,
    Mismatch,
    OptionsError,
    Selection,
    advanced_value,
    compare_readback,
    encode_options,
    encode_values,
    flatten_readback,
    service_value,
)
from jlcpcb_cli.core.project_config import ConfigError, OutputFile, ProjectConfig
from jlcpcb_cli.core.smt import CURRENCY
from jlcpcb_cli.core.web_client import CART_HOST, JlcpcbAPIError, WebClient, poll_until

type Json = dict[str, JsonValue]

_CORE = "/overseas-core-platform"
_SESSION_PATH = f"{_CORE}/customer/customerInfo"
_GERBER_UPLOAD_PATH = f"{_CORE}/file/uploadGerber"
_DETECTION_PATH = f"{_CORE}/order/analysisGerber"
_DRAFT_PATH = f"{_CORE}/newShoppingCart/temp/pcbGoods/add"
_BOM_CPL_UPLOAD_PATH = f"{_CORE}/bomCpl/upload/file"
_ANALYSIS_PATH = f"{_CORE}/bomCpl/analyze/file"
_ANALYSIS_STATUS_PATH = f"{_CORE}/bomCpl/analyze/status"
_ANALYSIS_RESULT_PATH = f"{_CORE}/bomCpl/analyze/result"
_READ_BACK_PATH = f"{_CORE}/newShoppingCart/pcbGoods/temp/info"
_STOCK_PATH = f"{_CORE}/bomCpl/valid/component/stock"
_PRICE_PATH = f"{_CORE}/newShoppingCart/calculation"
_ORDER_LIMITS_PATH = f"{_CORE}/order/getOrderMaxDimensions"
_ASSEMBLY_LIMIT_PATH = f"{_CORE}/order/getOrderSmtMaxQty"
_THICKNESS_LIST_PATH = f"{_CORE}/shoppingCart/queryStencilLayerPly"
_PERMISSIONS_PATH = f"{_CORE}/clientAuth/checkWhiteByCodeList"
_GATE_PATHS = {
    limits.Gate.VIA_COVERING: f"{_CORE}/order/getAdornBestrowOpenCustomer",
    limits.Gate.STANDARD_PCBA: f"{_CORE}/order/getSmtStandardOpenCustomer",
    limits.Gate.BOTH_SIDES: f"{_CORE}/order/getSmtStandardDoubleOpenCustomer",
    limits.Gate.CONFIRM_PLACEMENT: f"{_CORE}/order/getSmtConfirmFileOpenCustomer",
    limits.Gate.STORAGE: (
        f"{_CORE}/bomMatchRecordController/checkWhiteList/smt_fixture_storage"
    ),
    limits.Gate.INSPECTION_REPORT: (
        f"{_CORE}/shoppingCart/checkInspectionReportWhiteUser"
    ),
    limits.Gate.PCBA_ADVANCED: (
        f"{_CORE}/bomMatchRecordController/checkWhiteList/smtPersonalList"
    ),
}
# The page posts to it without a body.
_PLATE_BRAND_GATE_PATH = f"{_CORE}/shoppingCart/checkOrderPlateBrand"
_MATERIAL_LIST_PATH = f"{_CORE}/shoppingCart/orderPlateBrand"
_STACKUP_LIST_PATH = f"{_CORE}/shoppingCart/getImpedanceTemplateSettings"
# efabb ws() (~31237-31262) reads the UL whitelist from this answer.
_SERVICE_EXT_CONFIG_PATH = f"{_CORE}/order/queryPcbOrderServiceExtConfig"
_ECONOMIC_LIST_PATH = f"{_CORE}/order/getSmtOrderConfig"
_COPPER_SIZE_PATH = f"{_CORE}/order/queryPcbConfigProcessLimit"
_PLATE_SIZE_PATH = f"{_CORE}/newShoppingCart/getPcbPlateSizeLimit"
_ORDER_LIMIT_CHECK_PATH = f"{_CORE}/shoppingCart/smtOrderLimitCheck"
_SERVICE_LIST_PATH = f"{_CORE}/shoppingCart/quereyOrderService"
_ADVANCED_LIST_PATH = f"{_CORE}/shoppingCart/smtGood/getServiceNameList"
_QUOTE_PATH = f"{_CORE}/shoppingCart/calculationGoodsCostsNew"
_SERVER_CONFIG_PATH = "/overseas-basic-data/v1/config/getConfigValueList"
# The gates efabb asks checkWhiteByCodeList for in one call
# (~29806-29836), by their permission codes.
_PERMISSION_CODES = {
    limits.Gate.HEAVY_COPPER: "cuprum_thickness_limit",
    limits.Gate.IMPEDANCE: "impedance_tolerance_white_list",
    limits.Gate.PAPER: "smt_paper_limit",
}
# efabb ra() (~27157-27195) reads these server config values in one call:
# the total from which the order confirms its production file, the test
# rack's switch and area in m², which E-Test Fixture needs, the fewest
# boards some inspection reports need, and the heavy copper restriction.
_CONFIRM_MONEY_KEY = "SYSTEM.sys_common_set.pcb_confirm_file_money"
_TEST_RACK_SWITCH_KEY = "SYSTEM.open_common_set.pcb_testrack_switch"
_TEST_RACK_AREA_KEY = "SYSTEM.sys_common_set.pcb_testrack_area_config"
_REPORT_MINIMUM_KEY = "SYSTEM.sys_common_set.inspection_report_support_min_num"
_COPPER_RESTRICTION_KEY = "SYSTEM.open_common_set.pcb_temporary_restricted_1197098"
_SERVER_CONFIG_KEYS = (
    _CONFIRM_MONEY_KEY,
    _TEST_RACK_SWITCH_KEY,
    _TEST_RACK_AREA_KEY,
    _REPORT_MINIMUM_KEY,
    _COPPER_RESTRICTION_KEY,
)

_DRAFT_TEMPLATE = "pcb_goods_add_request.json"
_ANALYSIS_TEMPLATE = "bom_analyze_result_request.json"
_PRICE_TEMPLATE = "assembly_price_request.json"
# The shape of the order form's assembly quotes, as recorded on
# 2026-12-01: the fixed top-level values, and null for each key the run
# fills from the draft request.
_QUOTE_TEMPLATE = "goods_costs_request.json"

# The page sends it with the gerbers and with each detection poll.
_COSTS_TYPE = "1"
_POLL_INTERVAL = 2
_DETECTION_TIMEOUT = 300
_ANALYSIS_TIMEOUT = 120
# Detection's head while it runs, and once it succeeded.
_DETECTING, _DETECTED = "timeout", "ok"
_ANALYSED = 4
# bomCpl/analyze/result's answer when the BOM lacks designators the CPL places.
_DESIGNATORS_MISSING = 605
_TAG = re.compile(r"<[^>]*>")
# efabb ba() (~27349) takes the thickness list's entries of orderType 1 for
# an example order, or before a quote names the order type, and of
# orderType 0 for a batch order. Stage B judges the thickness as for an
# example order, and stage C again for the last quote's order type.
_THICKNESS_ORDER_TYPES = {limits.EXAMPLE: 1, limits.BATCH: 0}
# efabb's add sends N2B's option named "不增加" for every order without a
# 2D barcode mark, with the quoted fee or 0 (~32773-32795). fr() (~28926)
# leaves N2B out of the quote and vl() (~34423) adds that option back to
# the form's quote; the CLI leaves it out, which JLCPCB's quote accepts.
_NO_BARCODE, _NOT_ADDED = "N2B", "不增加"
# The services the draft leaves out with a warning when JLCPCB's list lacks
# them: those it sends at "No", or "不增加".
_SENT_AT_NO = UNKEYED_SERVICES | {_NO_BARCODE}
# The services efabb's form marks active only for a 2D barcode mark.
_MARKED_ONLY = ("N2B", "QRCPT", "2DBS")
_ACTIVE = "advancedOptionsActive"
# efabb's lists take a service whose plateType text contains the form's
# plateType (~28977, ~32703), 1 for FR-4.
_FR4 = "1"
# The finish that forces a PCBA advanced choice on FR-4, and the field of
# the assembly limits that names it.
_LEADED_HASL = "HASL(with lead)"
_LEAD_PASTE_KEY = "leadSmtPersonalCode"
# The code of JLCPCB's answer refusing a draft's combination of PCBA
# advanced options: the shared module's SMT_EXCLUSIVE_SUBMIT_ERROR_CODE.
_EXCLUSIVE_REFUSED = 5500
_SERVICE_LIST = "service list"
_ADVANCED_LIST = "PCBA advanced list"
# A PCBA advanced child's productType: the pcbAType it is offered for, or
# this for both.
_EITHER_PCBA_TYPE = 2
_PCBA_TYPES = {0: "Standard", 1: "Economic"}
_BOTH_SIDES = "TB"
_ADVANCED_CLOSED = (
    ", ".join(
        option.key
        for option in OPTIONS
        if option.key in ADVANCED_KEYS.values() and option.changes_board
    )
    + f": these options need JLCPCB's {limits.Gate.PCBA_ADVANCED} permission, "
    "which this account does not have; order this board in the browser"
)
# The quote's top-level fields efabb gr() (~29115-29126) takes from the
# form state, and the draft's pcbGoods keys that hold it.
_QUOTE_FROM_FORM = {
    "batchNum": "batchNum",
    "achieveDate": "achieveDate",
    "originOrderAchieveDateNum": "orderAchieveDateNum",
    "holidayFlag": "holidayFlag",
}
# efabb mr() (~28866-28867) quotes no stackup below 4 layers.
_STACKUP_CODE = "impedanceTemplateCode"
_STACKUP_FIELDS = ("impedanceFlag", _STACKUP_CODE)
_STACKUP_FROM_LAYERS = 4
# efabb gr() (~29066-29067) quotes these null for an order not in the cart,
# where the draft sends spellBoardType 0.
_NOT_IN_CART = ("shoppingCartAccessId", "spellBoardType")
# What efabb wr() (~29476-29482) adds to the boards' price for an assembly
# order.
_ASSEMBLY_AMOUNTS = (
    "smtProjectMoney",
    "stencilMoney",
    "smtSteelMoney",
    "smtBigBoardMoney",
)
# The plan's limit on quoting again: the first quote and at most two more.
_QUOTES = 3

# Where the draft's form state takes the run's values: U is the gerber
# upload's data, D the detection's. Found by comparing the HALSPA form state
# with the HALSPA upload and detection responses, which came from the same
# gerbers.
#   pcbGoods.fileMsg.<key>           U.<key>, for each key the template has
#   pcbGoods.<_FROM_UPLOAD key>      U.<value>
#   pcbGoods.pcbMsg.<key>            D.<key>, for each key the template has
#   pcbGoods.pcbMsg.resultJson       D.resultJson parsed, without
#                                    _CUSTOMER_FIELDS
#   pcbGoods.<_FROM_DETECTION key>   D.<value>
#   pcbGoods.<_BOARD_LENGTH key>     D.pcsLength as a number, with JLCPCB's
#                                    edge rails (limits.edge_rails)
#   pcbGoods.<_BOARD_WIDTH key>      D.pcsWidth likewise
#   increaseLength, increaseWidth    what the rails add, in pcbGoods and
#                                    smtGoodsParam
#   pcbGoods.laminationLevels        D.gerberFileNameList's names of the job
#                                    file's copper files, L1 first; [] below
#                                    4 layers, as efabb ~32904-32907 sends
# The BOM analysis request takes the growth and the price request's
# smtGoodRequest the size and growth, as the smt-order page sends the
# stored draft's.
# The draft sends the template's build time: achieveDate hours, as option
# orderAchieveDateNum. The price step warns unless JLCPCB marks that option
# as the board's default.
_FROM_UPLOAD = {
    "fileAccessId": "fileId",
    "uploadGerberFileId": "fileId",
    "fileUrl": "fileId",
    "fileName": "fileName",
}
_FROM_DETECTION = {
    "gerberList": "gerberFileNameList",
    "colorListArr": "colorList",
    "technologyDiscernNum": "technologyDiscernRecordNum",
}
_BOARD_LENGTH = ("stencilLength", "stencilLengthInch")
_BOARD_WIDTH = ("stencilWidth", "stencilWidthInch")
_CUSTOMER_FIELDS = ("customerId", "customerCode")
_LAYER_SEQUENCE = "laminationLevels"

# The status values the spike observed in BOM analysis lines; any other is a
# problem.
_MATCHED, _UNMATCHED = 1, 4
_SELECTED, _UNSELECTED = 1, 2
_IN_STOCK, _NO_STOCK = "inStock", "noStock"
_SHORTAGE_HINT = (
    "replace the part, or order it into Parts Manager and wait for it to arrive"
)


class FileReport(TypedDict):
    path: str
    size: int
    modified: str
    sha256: str


class Detected(TypedDict):
    """What gerber detection found: the panel, as the gerbers hold it."""

    layers: int
    lengthMm: float
    widthMm: float


class OrderedSize(TypedDict):
    """The size the draft orders: the detected one with any edge rails."""

    lengthMm: float
    widthMm: float


class BomProblem(TypedDict):
    """A BOM line that stops the run."""

    problem: str
    designators: list[str]
    # The LCSC number JLCPCB matched to the line, if any.
    part: str | None
    detail: str


class BomReport(TypedDict):
    # JLCPCB's counts, as its BOM step shows them.
    lines: JsonValue
    confirmed: JsonValue
    shortage: JsonValue
    unmatched: JsonValue
    problems: list[BomProblem]


class PcbBuildTime(TypedDict):
    hours: JsonValue
    label: JsonValue
    # The option JLCPCB marks as the board's default.
    checked: bool
    price: JsonValue
    expedited: bool


class AssemblyBuildTime(TypedDict):
    hours: JsonValue
    label: JsonValue
    expeditedFee: JsonValue


class Price(TypedDict):
    pcb: float
    assembly: float
    total: float
    # The quote carries no currency. Its total times the EUR rate of
    # JLCPCB's rate list equals the total the browser shows in EUR.
    currency: str
    # The build time the draft sent; the browser changes it.
    pcbBuildTimeHours: JsonValue
    pcbBuildTimes: list[PcbBuildTime]
    assemblyBuildTimes: list[AssemblyBuildTime]


class Report(TypedDict):
    """What the run found, filled in step by step."""

    config: str
    board: str
    files: dict[str, FileReport]
    # The default each option the config left out took, unless the order
    # forced another value.
    defaultedOptions: dict[str, JsonValue]
    # The value the order or the board's finish forced on each option the
    # config left out, where it differs from the default.
    forcedOptions: dict[str, JsonValue]
    warnings: list[str]
    detected: NotRequired[Detected]
    # The layer sequence the draft sends, from 4 layers.
    layerSequence: NotRequired[list[str]]
    orderedSize: NotRequired[OrderedSize]
    draftUrl: NotRequired[str]
    # The read-back's fields for each option sent, defaulted ones included.
    storedOptions: NotRequired[dict[str, Json]]
    bom: NotRequired[BomReport]
    price: NotRequired[Price]


@dataclass(frozen=True, slots=True)
class SubmitResult:
    """A draft on the account; not ready while its BOM has problems."""

    report: Report
    draft_url: str
    bom_problems: int

    @property
    def ready(self) -> bool:
        return self.bom_problems == 0


class SubmitError(Exception):
    """A step failed from making the draft on; the draft stays on the account.

    Raised from ``cause``. ``report`` holds what the run found before it,
    the draft's URL included. ``lost`` is the warning, also in the report,
    of the PCBA advanced options the draft may lack, or empty.
    """

    def __init__(
        self, step: str, report: Report, cause: Exception, lost: str = ""
    ) -> None:
        super().__init__(f"{step} failed: {cause}")
        self.step = step
        self.report = report
        self.cause = cause
        self.lost = lost


def _quiet(step: str) -> None:
    pass


def submit(
    client: WebClient,
    config: ProjectConfig,
    *,
    progress: Callable[[str], None] = _quiet,
) -> SubmitResult:
    """Submit the config's board and options up to the assembly draft.

    Errors before the draft is made propagate unchanged; any failure from
    making it on raises SubmitError. ``progress`` is called with a short
    description of each step as it starts; the draft step names the draft's
    URL before making it, so an interrupted run still hands it over.
    """
    progress("Checking the session")
    client.api_get(_SESSION_PATH, _stamped({}), host=CART_HOST)
    progress("Checking the order against JLCPCB's limits")
    config, answers = _check_before_upload(client, config)
    report = _report(config)
    report["warnings"] += answers.warnings
    progress("Uploading gerbers")
    upload = _upload_gerbers(client, config.gerbers)
    file_id = _text(upload, "fileId", "gerber upload")
    progress("Waiting for gerber detection")
    detection = _detect(client, file_id)
    detected = _detected(detection, config)
    report["detected"] = detected
    sequence = _layer_sequence(detection, config)
    if sequence:
        report["layerSequence"] = sequence
    progress("Checking the board against JLCPCB's limits")
    rails = _check_after_detection(client, config, answers, detected, report)
    report["orderedSize"] = OrderedSize(
        lengthMm=rails.ordered.length_mm, widthMm=rails.ordered.width_mm
    )
    progress("Quoting the order")
    form, quote, forced = _settled_quote(
        client,
        config,
        functools.partial(
            _draft_form,
            config,
            answers.services,
            answers.advanced,
            answers.stackup,
            upload,
            detection,
            rails,
            sequence,
        ),
        answers,
        rails.ordered,
    )
    options = config.options | forced
    report["forcedOptions"] = {
        key: _reported(value) for key, value in (answers.forced | forced).items()
    }
    for key in report["forcedOptions"]:
        # A forced automatic confirmation did not apply to the config.
        report["defaultedOptions"].pop(key, None)
    _check_order_type(config, options, answers, quote, rails.ordered)
    _take_quote(form, quote)
    # JLCPCB stores the PCBA advanced options only with the BOM analysis.
    lost = (
        "draftUrl: JLCPCB stores the PCBA advanced options with the BOM "
        "analysis, which the run did not finish, so the draft may lack "
        f"{', '.join(answers.changed)}; start the order again rather than "
        "finishing this draft"
        if answers.changed
        else ""
    )
    draft = _Draft(_draft_url(file_id), report, progress)
    report["draftUrl"] = draft.url
    with draft.step("draft", lost):
        progress(f"Making the assembly draft at {draft.url}")
        try:
            added = client.api_post(_DRAFT_PATH, form, host=CART_HOST)
        except Exception as exc:
            # JLCPCB may have made the draft before its answer was lost.
            report["warnings"].append(
                "draftUrl: making the draft failed, so it may not exist"
            )
            if isinstance(exc, JlcpcbAPIError) and exc.code == _EXCLUSIVE_REFUSED:
                raise _exclusive_refusal(exc, answers) from exc
            raise
        progress("Draft made")
        goods_id = _text(added, "message", "draft")
        goods = _object(form, PCB_GOODS, _DRAFT_TEMPLATE)
        advanced = _field(_object(form, SMT_GOODS, _DRAFT_TEMPLATE), ADVANCED, "draft")
    with draft.step("BOM upload", lost):
        progress("Uploading the BOM")
        bom_no = _upload_bom_cpl(client, config.bom, "bom")
    with draft.step("CPL upload", lost):
        progress("Uploading the CPL")
        cpl_no = _upload_bom_cpl(client, config.cpl, "coordinate")
    with draft.step("BOM analysis", lost):
        progress("Waiting for BOM matching")
        analysis = _analyse(
            client,
            config,
            file_id=file_id,
            goods_id=goods_id,
            bom_no=bom_no,
            cpl_no=cpl_no,
            build_time=goods["achieveDate"],
            auto_confirm=goods["autoConfirmDfmFlag"],
            advanced=advanced,
            rails=rails,
        )
        lines = _bom_lines(analysis.result)
    with draft.step("read-back"):
        progress("Reading back the stored options")
        # The analysis request writes the assembly options after the draft.
        smt = _object(form, SMT_GOODS, _DRAFT_TEMPLATE) | analysis.sent
        entries = _items(form, SERVICES, _DRAFT_TEMPLATE)
        services: Json = {
            code: [e for e in entries if e["serviceConfigCode"] == code]
            for code in dict.fromkeys(
                _text(e, "serviceConfigCode", _DRAFT_TEMPLATE) for e in entries
            )
        }
        elements: Json = {
            _text(e, "serviceItemCode", _DRAFT_TEMPLATE): e
            for e in _items(smt, ADVANCED, _DRAFT_TEMPLATE)
        }
        stored = _read_back(
            client,
            options,
            file_id,
            {
                PCB_GOODS: goods,
                SMT_GOODS: smt,
                SERVICES: services,
                ADVANCED: elements,
            },
            report,
        )
    with draft.step("BOM check"):
        progress("Checking the BOM")
        problems = analysis.problems + _bom_problems(lines, config.bom_parts)
        report["bom"] = _bom_report(analysis.result, problems)
    if problems:
        return SubmitResult(
            report=report, draft_url=draft.url, bom_problems=len(problems)
        )
    with draft.step("stock check"):
        progress("Checking stock")
        _check_stock(client, config, stored, lines)
    with draft.step("price"):
        progress("Getting the price")
        _price(
            client,
            config,
            report,
            stored,
            lines,
            goods=goods,
            goods_id=goods_id,
            bom_no=bom_no,
            cpl_no=cpl_no,
            advanced=advanced,
            rails=rails,
        )
    return SubmitResult(report=report, draft_url=draft.url, bom_problems=0)


@dataclass(frozen=True, slots=True)
class _Draft:
    """A draft on the account: a failing step hands it over in a SubmitError,
    with ``lost``, when given, as a warning of what the draft lacks. An
    interrupted step prints that warning, since no report follows."""

    url: str
    report: Report
    progress: Callable[[str], None]

    @contextmanager
    def step(self, name: str, lost: str = "") -> Iterator[None]:
        try:
            yield
        except KeyboardInterrupt:
            if lost:
                self.progress(f"Warning: {lost}")
            raise
        except Exception as exc:
            if lost:
                self.report["warnings"].append(lost)
            raise SubmitError(name, self.report, exc, lost) from exc


def _report(config: ProjectConfig) -> Report:
    files = {"gerbers": config.gerbers, "bom": config.bom, "cpl": config.cpl}
    return Report(
        config=str(config.path),
        board=str(config.board),
        files={
            name: FileReport(
                path=str(f.path), size=f.size, modified=f.modified, sha256=f.sha256
            )
            for name, f in files.items()
        },
        defaultedOptions={
            key: _reported(config.options[key]) for key in config.defaulted
        },
        forcedOptions={},
        warnings=list(config.warnings),
    )


def _reported(value: ConfigValue) -> JsonValue:
    """An option's value as the report gives it: a list option's as a list."""
    return list(value) if isinstance(value, tuple) else value


def _unchanged(output: OutputFile) -> bytes:
    """The file's content, refused unless it is what the config described."""
    content = output.path.read_bytes()
    if hashlib.sha256(content).hexdigest() != output.sha256:
        raise ConfigError(
            f"{output.path} changed since the config was loaded; run again"
        )
    return content


def _stamped(params: dict[str, str]) -> dict[str, str]:
    # The page adds a millisecond timestamp to every GET.
    return params | {"_t": str(time.time_ns() // 1_000_000)}


def _template(name: str) -> Json:
    text = resources.files("jlcpcb_cli").joinpath("templates", name).read_text(
        encoding="utf-8"
    )
    template: Json = json.loads(text)
    return template


def _object(parent: Json, key: str, what: str) -> Json:
    value = parent.get(key)
    if not isinstance(value, dict):
        raise JlcpcbAPIError(f"{what} carries no {key}")
    return value


def _field(data: Json, key: str, what: str) -> JsonValue:
    if key not in data:
        raise JlcpcbAPIError(f"{what} carries no {key}")
    return data[key]


def _text(data: Json, key: str, what: str) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value:
        raise JlcpcbAPIError(f"{what} carries no {key}")
    return value


def _number(data: Json, key: str, what: str) -> float:
    value = data.get(key)
    if not isinstance(value, bool) and isinstance(value, (int, float, str)):
        try:
            return float(value)
        except ValueError:
            pass
    raise JlcpcbAPIError(f"{what} carries no number in {key}: {value!r}")


def _items(data: Json, key: str, what: str) -> list[Json]:
    """A non-empty list of objects; an empty one would read as nothing found."""
    value = data.get(key)
    if not isinstance(value, list) or not value:
        raise JlcpcbAPIError(f"{what} carries no {key}")
    items = [item for item in value if isinstance(item, dict)]
    if len(items) != len(value):
        raise JlcpcbAPIError(f"{what} carries a {key} entry that is not an object")
    return items


def _flag(data: Json, key: str, what: str) -> bool:
    value = data.get(key)
    if not isinstance(value, bool):
        raise JlcpcbAPIError(f"{what} carries no true or false in {key}: {value!r}")
    return value


def _limit(client: WebClient, path: str) -> Json:
    return client.api_get(path, _stamped({}), host=CART_HOST)


def _refused(config: ProjectConfig, problems: Sequence[str]) -> ConfigError:
    return ConfigError(f"{config.path}:\n" + "\n".join(f"  {p}" for p in problems))


@dataclass(frozen=True, slots=True)
class _Answers:
    """What stage B read that stage C judges the board's size against and
    quotes with."""

    # The form state the limits judge: the draft template's with the
    # config's options.
    form: Json
    order: limits.OrderLimits
    copper: limits.CopperSizeLimits
    plates: tuple[limits.PlateSizeLimit, ...]
    economic: tuple[limits.EconomicEntry, ...]
    # The thickness list's entries.
    thicknesses: tuple[Json, ...]
    # The server's test rack area in m², read only for E-Test Fixture and
    # None while its switch is off.
    rack_area: float | None
    # The quote total from which the order confirms its production file,
    # and the fewest boards some inspection reports need; None where the
    # server config sets none.
    confirm_threshold: float | None
    report_minimum: float | None
    # JLCPCB's service list.
    services: tuple[_Service, ...]
    # The PCBA advanced elements the draft sends.
    advanced: tuple[Json, ...]
    # The PCBA advanced options the config sets off the list's default.
    changed: tuple[str, ...]
    # The PCBA advanced list, whose names a refused draft's answer gives.
    items: tuple[_AdvancedItem, ...]
    # The PCBA advanced options the config left out that the board's finish
    # forces off the list's default, with the value forced.
    forced: dict[str, ConfigValue]
    # The material list for an example order, and its entry of the config's
    # material.
    materials: tuple[limits.Material, ...]
    material: limits.Material
    # The stackup list's entry of the config's stackup if it names one.
    stackup: limits.Stackup | None
    warnings: tuple[str, ...]


def _check_before_upload(
    client: WebClient, config: ProjectConfig
) -> tuple[ProjectConfig, _Answers]:
    """Stage B: the config, with the defaults of the service list and the
    PCBA advanced list, against JLCPCB's limits that need no board size, and
    the draft's services and PCBA advanced options against those lists.
    Returns the config with those defaults.

    Raises ConfigError naming every problem with the config, and
    JlcpcbAPIError naming every service, item or label a list lacks.
    """
    services = _service_list(client)
    items = _advanced_list(client, config)
    order = _order_limits(client)
    max_boards, lead = _assembly_limits(client)
    forced = _forced_children(config, items, lead)
    defaults, problems = _listed_defaults(config, services)
    advanced_defaults, forced_keys, unknown_defaults = _advanced_defaults(
        config, items, forced
    )
    _check_list(_ADVANCED_LIST, unknown_defaults)
    config = _with_defaults(config, defaults | advanced_defaults)
    thicknesses = _thickness_list(client)
    copper = _copper_size_limits(client)
    s = config.options
    # efabb (~29785) asks for both PCBA types' plate size limits; only Panel
    # by Customer is judged against them.
    plates = (
        tuple(_plate_size_limit(client, pcba_type) for pcba_type in ("0", "1"))
        if s["pcb.delivery_format"] == "Panel by Customer"
        else ()
    )
    open_gates = _open_gates(client, limits.gates_needed(s))
    # The form shows the stackup row from 4 layers (~39551).
    stackups = _stackup_list(client, config) if config.layers >= 4 else ()
    stackup = limits.chosen_stackup(stackups, s)
    plate_brand = open_gates[limits.Gate.PLATE_BRAND]
    materials = _material_list(client, config, limits.EXAMPLE) if plate_brand else ()
    material = limits.chosen_material(materials, s)
    server = _server_config(client, _SERVER_CONFIG_KEYS)
    restricted = limits.copper_restriction_applies(s) and _copper_restricted(server)
    economic = _economic_list(client) if s["pcba.type"] == "Economic" else ()
    rack_area = _test_rack_area(server) if limits.fixture_chosen(s) else None
    report_minimum = _server_number(server, _REPORT_MINIMUM_KEY)
    template = _template(_DRAFT_TEMPLATE)
    sent, warnings, unmatched = _sent_services(
        services,
        config.payload[SERVICES],
        _material_options(material) if material else {},
        _service_keys(s),
    )
    _check_list(_SERVICE_LIST, problems + unmatched)
    advanced = _advanced_elements(items, config, forced)
    _check_list(_ADVANCED_LIST, advanced.unmatched)
    # The limits judge the form the draft sends, its services' options
    # among them.
    form = (
        _object(template, PCB_GOODS, _DRAFT_TEMPLATE)
        | config.payload[PCB_GOODS]
        | {_ACTIVE: _active_options(services, sent)}
    )
    problems = (
        limits.thickness_problems(
            _offered_thicknesses(thicknesses, config, limits.EXAMPLE), order, s
        )
        + limits.holiday_problems(order, s)
        + limits.gold_thickness_problems(order, s)
        + limits.assembly_quantity_problems(max_boards, s)
        + limits.gate_problems(open_gates, s)
        + limits.stackup_problems(stackups, s)
        + limits.forced_stackup_problems(stackups, s)
        + (limits.material_problems(materials, stackup, s) if plate_brand else [])
        + limits.copper_restriction_problems(restricted, s)
        + limits.economic_problems(economic, form, s)
        + limits.fixture_switch_problems(rack_area, s)
        + limits.report_quantity_problems(report_minimum, s, config.defaulted)
        + list(advanced.refused)
    )
    # Without a material, the gate or the list has named a problem.
    if problems or material is None:
        raise _refused(config, problems)
    return config, _Answers(
        form=form,
        order=order,
        copper=copper,
        plates=plates,
        economic=economic,
        thicknesses=thicknesses,
        rack_area=rack_area,
        confirm_threshold=_server_number(server, _CONFIRM_MONEY_KEY),
        report_minimum=report_minimum,
        services=services,
        advanced=advanced.elements,
        changed=advanced.changed,
        items=items,
        forced={key: config.options[key] for key in forced_keys},
        materials=materials,
        material=material,
        stackup=stackup,
        warnings=(*warnings, *advanced.warnings),
    )


@dataclass(frozen=True, slots=True)
class _ServiceOption:
    access_id: str
    # configOptionName, Chinese.
    name: str
    # configOptionShow, the English label the form shows.
    label: str
    default: bool
    # The order types it is offered for, as text: "batch"; None for every
    # order type.
    order_types: str | None


@dataclass(frozen=True, slots=True)
class _Service:
    """A service of JLCPCB's service list."""

    # In capitals, as efabb jr() (~29534) writes the list's codes.
    code: str
    access_id: str
    name: str
    label: str
    # The materials it is offered for, as plateType text: "1,8".
    plates: str
    options: tuple[_ServiceOption, ...]


def _service_list(client: WebClient) -> tuple[_Service, ...]:
    """JLCPCB's service list, asked for as efabb jr() (~29516) asks."""
    what = "service list"
    response = client.api_post(_SERVICE_LIST_PATH, {}, host=CART_HOST)
    return tuple(
        _Service(
            code=_text(service, "serviceConfigCode", what).upper(),
            access_id=_text(service, "serviceConfigAccessId", what),
            name=_text(service, "serviceConfigName", what),
            label=_text(service, "serviceConfigShow", what),
            plates=_text(service, "plateType", what),
            options=tuple(
                _ServiceOption(
                    access_id=_text(option, "configOptionAccessId", what),
                    name=_text(option, "configOptionName", what),
                    label=_text(option, "configOptionShow", what),
                    default=_flag(option, "defaultOption", what),
                    order_types=_order_types(option, what),
                )
                for option in _items(service, "configOptionListVos", what)
            ),
        )
        for service in _items(response, "data", what)
    )


def _order_types(option: Json, what: str) -> str | None:
    """An option's orderType, which efabb reads as text and takes as no
    limit when it is missing or empty (~43826)."""
    order_types = option.get("orderType")
    if order_types is not None and not isinstance(order_types, str):
        raise JlcpcbAPIError(f"{what} carries no orderType text: {order_types!r}")
    return order_types or None


def _fr4(services: Sequence[_Service]) -> dict[str, _Service]:
    return {service.code: service for service in services if _FR4 in service.plates}


def _service_keys(options: Selection) -> dict[str, str]:
    """The config key that chooses each service, by code."""
    prefix = f"{SERVICES}."
    return {
        path.removeprefix(prefix): option.key
        for option in OPTIONS
        if option.key in options
        for path in option.values.encode(options[option.key], options)
        if path.startswith(prefix)
    } | dict.fromkeys(MATERIAL_SERVICES, "pcb.material_type")


def _one_default(options: Sequence[_ServiceOption]) -> str:
    return (
        f"JLCPCB's service list marks {len(options)} of its options as the "
        "default, where the CLI takes the one default"
    )


def _listed_defaults(
    config: ProjectConfig, services: Sequence[_Service]
) -> tuple[dict[str, ConfigValue], list[str]]:
    """The value the service list's default option gives each service
    option the config left out, where it is not the CLI's default, as the
    form starts from the list's defaults (efabb jr() ~29535-29541); and the
    problems with the list's defaults."""
    listed = _fr4(services)
    defaults: dict[str, ConfigValue] = {}
    problems: list[str] = []
    for code, key in _service_keys(config.options).items():
        service = listed.get(code)
        if key not in config.defaulted or service is None:
            continue
        marked = [option for option in service.options if option.default]
        if len(marked) != 1:
            problems.append(f"{key}: {_one_default(marked)}")
            continue
        label = marked[0].label
        value = service_value(key, label)
        if value is None:
            problems.append(
                f"{key}: JLCPCB's {service.label} defaults to {_show(label)}, "
                "which the CLI has no value for, so the CLI's label table is "
                "out of date"
            )
        elif value != config.options[key]:
            defaults[key] = value
    return defaults, problems


def _with_defaults(
    config: ProjectConfig, defaults: dict[str, ConfigValue]
) -> ProjectConfig:
    """The config with the service list's defaults in place of the CLI's,
    encoded again from the options it states, so that the rules and what
    applies judge those defaults as they judge stated values.

    Raises ConfigError naming each rule a default breaks.
    """
    stated: dict[str, dict[str, object]] = {}
    for key, value in config.options.items():
        if key not in config.defaulted:
            section, name = key.split(".")
            stated.setdefault(section, {})[name] = value
    try:
        encoded = encode_options(stated, defaults)
    except OptionsError as exc:
        raise _refused(config, exc.problems) from None
    return replace(
        config,
        options=encoded.options,
        defaulted=encoded.defaulted,
        payload=encoded.payload,
    )


@dataclass(frozen=True, slots=True)
class _Sent:
    """A service the draft sends, and its options it sends."""

    service: _Service
    options: tuple[_ServiceOption, ...]


def _sent_services(
    services: Sequence[_Service],
    chosen: Mapping[str, JsonValue],
    named: Mapping[str, str],
    keys: Mapping[str, str],
) -> tuple[list[_Sent], list[str], list[str]]:
    """The services the draft sends, in the list's order, as efabb's add
    builds its list (~32700-32800): the options ``chosen`` names by label,
    the option ``named`` names by its configOptionName, N2B's "不增加", and
    the default of any FR-4 service the CLI does not know.

    ``keys`` gives the config key that chooses a service. Returns the
    services, the warnings and the problems.
    """
    listed = _fr4(services)
    wanted = {
        code: [label for label in value if isinstance(label, str)]
        for code, value in chosen.items()
        if isinstance(value, list)
    }
    warnings: list[str] = []
    problems: list[str] = []
    missing = (wanted.keys() | named.keys() | {_NO_BARCODE}) - listed.keys()
    for code in sorted(missing):
        lacking = f"JLCPCB's service list has no FR-4 service {code}, so the"
        if code in _SENT_AT_NO:
            warnings.append(f"{code}: {lacking} draft leaves it out")
        else:
            problems.append(
                f"{keys.get(code, code)}: {lacking} CLI's service table is out of "
                "date"
            )
    sent: list[_Sent] = []
    for service in listed.values():
        key = keys.get(service.code, service.code)
        if service.code == _NO_BARCODE:
            options = [o for o in service.options if o.name == _NOT_ADDED]
            if not options:
                warnings.append(
                    f"{_NO_BARCODE}: JLCPCB's {service.label} offers no option "
                    f"named {_show(_NOT_ADDED)}, so the draft leaves it out"
                )
        elif service.code in named:
            name = named[service.code]
            options = [o for o in service.options if o.name == name]
            if not options:
                problems.append(
                    f"{key}: JLCPCB's {service.label} offers no option "
                    f"named {_show(name)}, which the material list chooses"
                )
        elif service.code in wanted:
            labels = wanted[service.code]
            options = [o for o in service.options if o.label in labels]
            for label in labels:
                if label not in [o.label for o in options]:
                    offered = ", ".join(_show(o.label) for o in service.options)
                    problems.append(
                        f"{key}: JLCPCB's {service.label} offers no "
                        f"{_show(label)}, so the CLI's label table is out of "
                        f"date; it offers {offered}"
                    )
        elif service.code not in KNOWN_SERVICES:
            options = [o for o in service.options if o.default]
            unknown = f"{service.code} ({service.label})"
            if len(options) != 1:
                problems.append(f"{unknown}: {_one_default(options)}")
                continue
            warnings.append(
                f"{unknown}: JLCPCB lists a service the CLI does not know; the "
                f"draft sends its default {_show(options[0].label)}"
            )
        else:
            continue
        if options:
            sent.append(_Sent(service, tuple(options)))
    return sent, warnings, problems


def _active_options(
    services: Sequence[_Service], sent: Sequence[_Sent]
) -> list[JsonValue]:
    """The form's advancedOptionsActive, as efabb Dr() (~29735-29744) builds
    it: the active options of every listed service, of every material.

    The form starts each service at its default options (jr() ~29535), the
    sent ones at the options sent. N2B, QRCPT and 2DBS start with none, as
    es() (~30729) marks them only for a 2D barcode mark.
    """
    chosen = {s.service.code: s.options for s in sent}
    return [
        {"serviceConfigCode": service.code, "configOptionShow": option.label}
        for service in services
        if service.code not in _MARKED_ONLY
        for option in chosen.get(
            service.code, [o for o in service.options if o.default]
        )
    ]


def _check_list(what: str, problems: Sequence[str]) -> None:
    if problems:
        raise JlcpcbAPIError(
            f"JLCPCB's {what} does not match what the CLI sends:\n"
            + "\n".join(f"  {p}" for p in problems)
        )


@dataclass(frozen=True, slots=True)
class _Trigger:
    """An exclusiveTriggers entry of a PCBA advanced child: the child is
    ruled out while item ``item`` is at child ``child`` and the paste count
    is within the bounds, a None bound being open."""

    item: str
    child: str
    fewest: float | None
    most: float | None


@dataclass(frozen=True, slots=True)
class _AdvancedChild:
    """A child of an item of JLCPCB's PCBA advanced list."""

    code: str
    # childNameEn, the English label the form shows.
    label: str
    # productType: the pcbAType it is offered for, or _EITHER_PCBA_TYPE.
    product_type: int
    # orderRuleFlag: whether product_type limits it.
    order_rule: bool
    # doubleFaceFlag: whether it is offered for assembly on both sides.
    both_sides: bool
    # defaultCheckedFlag
    default: bool
    # illustrationFlag: it takes a remark.
    remark: bool
    # uploadFlag: it needs a file uploaded with it.
    file: bool
    # uploadRemark, which the element carries.
    upload_remark: JsonValue
    # exclusiveTriggers: what rules it out.
    triggers: tuple[_Trigger, ...]


@dataclass(frozen=True, slots=True)
class _AdvancedItem:
    """An item of JLCPCB's PCBA advanced list."""

    code: str
    label: str
    children: tuple[_AdvancedChild, ...]
    # Its plate-type limit for FR-4: the children it disables, and the one
    # it defaults to.
    disabled: tuple[str, ...]
    plate_default: str | None
    # The item as listed, which its element carries.
    entry: Json


def _advanced_list(
    client: WebClient, config: ProjectConfig
) -> tuple[_AdvancedItem, ...]:
    """JLCPCB's PCBA advanced list, asked for as efabb (~12090-12100) asks:
    once its whitelist is open.

    Raises ConfigError when the whitelist is closed.
    """
    gate = limits.Gate.PCBA_ADVANCED
    if not _open_gates(client, [gate])[gate]:
        raise _refused(config, [_ADVANCED_CLOSED])
    what = _ADVANCED_LIST
    items: list[_AdvancedItem] = []
    for item in _items(_limit(client, _ADVANCED_LIST_PATH), "data", what):
        # The shared module's getPlateTypePersonalLimit takes the entry for
        # the board's plateType that lists the children it disables.
        listed = item.get("plateTypePersonalLimits")
        limit = next(
            (
                entry
                for entry in (listed if isinstance(listed, list) else [])
                if isinstance(entry, dict)
                and limits.js_number(entry.get("plateType")) == int(_FR4)
                and isinstance(entry.get("disabledChildCodes"), list)
            ),
            {},
        )
        disabled = limit.get("disabledChildCodes")
        plate_default = limit.get("defaultChildCode")
        items.append(
            _AdvancedItem(
                code=_text(item, "serviceItemCode", what),
                label=_text(item, "serviceItemNameEn", what),
                children=tuple(
                    _AdvancedChild(
                        code=_text(child, "childCode", what),
                        label=_text(child, "childNameEn", what),
                        product_type=int(_number(child, "productType", what)),
                        order_rule=_flag(child, "orderRuleFlag", what),
                        both_sides=_flag(child, "doubleFaceFlag", what),
                        default=_flag(child, "defaultCheckedFlag", what),
                        remark=_flag(child, "illustrationFlag", what),
                        file=_flag(child, "uploadFlag", what),
                        upload_remark=child.get("uploadRemark"),
                        triggers=_triggers(child),
                    )
                    for child in _items(item, "childNames", what)
                ),
                disabled=tuple(
                    code
                    for code in (disabled if isinstance(disabled, list) else [])
                    if isinstance(code, str)
                ),
                plate_default=plate_default
                if isinstance(plate_default, str) and plate_default
                else None,
                entry=item,
            )
        )
    return tuple(items)


def _triggers(child: Json) -> tuple[_Trigger, ...]:
    """A child's exclusiveTriggers as the shared module's
    getExclusiveDisabledMap reads them: an entry without both codes rules
    out nothing."""
    listed = child.get("exclusiveTriggers")
    triggers: list[_Trigger] = []
    for entry in listed if isinstance(listed, list) else []:
        if not isinstance(entry, dict):
            continue
        item, code = entry.get("triggerServiceCode"), entry.get("triggerChildCode")
        if isinstance(item, str) and item and isinstance(code, str) and code:
            fewest, most = entry.get("patchNumMin"), entry.get("patchNumMax")
            triggers.append(_Trigger(item, code, _bound(fewest), _bound(most)))
    return tuple(triggers)


def _bound(value: JsonValue) -> float | None:
    """A trigger's patchNumMin or patchNumMax as the shared module's ke
    reads it: null, blank text and what is not a finite number are open."""
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        number = float(value)
    except ValueError:
        return None
    return number if math.isfinite(number) else None


def _excluding(
    child: _AdvancedChild, picked: Mapping[str, str], paste: float
) -> _Trigger | None:
    """The first of ``child``'s triggers that the order sets off, as the
    shared module's getExclusiveDisabledMap finds it: its item is at its
    child in ``picked`` (child codes by item code), and the paste count is
    within its bounds (Le)."""
    return next(
        (
            t
            for t in child.triggers
            if picked.get(t.item) == t.child
            and (t.fewest is None or paste >= t.fewest)
            and (t.most is None or paste <= t.most)
        ),
        None,
    )


def _exclusive_refusal(exc: JlcpcbAPIError, answers: _Answers) -> JlcpcbAPIError:
    """The error for a draft JLCPCB refused with _EXCLUSIVE_REFUSED: its
    message as the shared module's buildSmtExclusiveSubmitMessage words it,
    the options of the items the conflict names, and those the config sets
    off the list's defaults.

    The web client keeps the answer's message only in its error's text.
    """
    message = str(exc).removeprefix(f"API error (code={_EXCLUSIVE_REFUSED}): ")
    try:
        conflict: JsonValue = json.loads(message)
    except ValueError:
        conflict = None
    text, named = message, []
    # parseSmtExclusiveSubmitConflict takes a message whose JSON object
    # names a scene; buildSmtExclusiveCombineMessage words it.
    if isinstance(conflict, dict) and conflict.get("scene"):
        trigger, target = (
            "" if (name := conflict.get(key)) is None else str(name)
            for key in ("triggerNameEn", "targetNameEn")
        )
        fewest = _bound(conflict.get("patchNumMin"))
        most = _bound(conflict.get("patchNumMax"))
        orders = (
            f" for orders of {fewest:g}–{most:g} boards"
            if fewest is not None and most is not None
            else ""
        )
        text = f"{trigger} cannot be combined with {target}{orders}."
        names = {
            f"{item.label}-{child.label}": ADVANCED_KEYS.get(
                item.code, f"{item.code} ({item.label})"
            )
            for item in answers.items
            for child in item.children
        }
        named = list(dict.fromkeys(names[n] for n in (trigger, target) if n in names))
    parts = [
        f"JLCPCB refused the PCBA advanced options (code={_EXCLUSIVE_REFUSED}): "
        + _show(text)
    ]
    if named:
        parts.append(f"it names {' and '.join(named)}")
    changed = ", ".join(answers.changed) or "no PCBA advanced option"
    parts.append(f"the config sets {changed} off JLCPCB's defaults")
    return JlcpcbAPIError("; ".join(parts), exc.code)


def _clash(trigger: _Trigger, named: Mapping[str, str], paste: float) -> str:
    """Why ``trigger`` rules a child out, after the shared module's
    buildSmtExclusiveCombineMessage, with the paste count for a bounded
    trigger. ``named`` gives each item as the config sets it."""
    rule = f"cannot be combined with {named[trigger.item]}"
    fewest, most = trigger.fewest, trigger.most
    if fewest is None and most is None:
        return rule
    if fewest is None:
        orders = f"up to {most:g}"
    elif most is None:
        orders = f"{fewest:g} or more"
    else:
        orders = f"{fewest:g}–{most:g}"
    return f"{rule} for orders of {orders} boards, and pcba.quantity is {paste:g}"


def _default_child(item: _AdvancedItem, pcba_type: int) -> _AdvancedChild | None:
    """The child efabb setDefaultFlag (~9345-9395) chooses: the plate-type
    limit's default, else the first marked default among the children
    offered for the PCBA type."""
    plate = next((c for c in item.children if c.code == item.plate_default), None)
    if plate is not None:
        return plate
    return next(
        (
            c
            for c in item.children
            if c.default and c.product_type in (_EITHER_PCBA_TYPE, pcba_type)
        ),
        None,
    )


def _unsuited(child: _AdvancedChild | None, pcba_type: int, side: str) -> list[str]:
    """What keeps a child from the order, as efabb isValidOrderRule
    (~9429-9433) judges it, an item without a child as no child: the PCBA
    type it is offered for, and assembly on both sides."""
    reasons = []
    if (
        child is not None
        and child.order_rule
        and child.product_type not in (_EITHER_PCBA_TYPE, pcba_type)
    ):
        offered = _PCBA_TYPES.get(child.product_type, str(child.product_type))
        reasons.append(f"needs pcba.type {_show(offered)}")
    if side == _BOTH_SIDES and (child is None or not child.both_sides):
        reasons.append('needs pcba.side "Top Side" or "Bottom Side"')
    return reasons


def _forced_children(
    config: ProjectConfig,
    items: Sequence[_AdvancedItem],
    lead: tuple[str, str] | None,
) -> dict[str, _AdvancedChild]:
    """The PCBA advanced child the board forces, by its item's code: on FR-4
    with HASL(with lead), the child ``lead`` names, which efabb chooses for
    its item (setDefaultFlag ~9369-9372, and on a change of finish
    ~9286-9300) while disabling the item's other children
    (isLeadSmtCondition ~9420-9426).

    A list without the item forces nothing, as the form has no item to
    force. Raises JlcpcbAPIError when the item lacks the child, which
    leaves the form's item with every child disabled.
    """
    goods = config.payload[PCB_GOODS]
    if (
        lead is None
        or goods["adornPut"] != _LEADED_HASL
        or limits.js_number(goods["plateType"]) != int(_FR4)
    ):
        return {}
    code, child_code = lead
    item = next((i for i in items if i.code == code), None)
    if item is None:
        return {}
    found = {code: c for c in item.children if c.code == child_code}
    _check_list(
        _ADVANCED_LIST,
        []
        if found
        else [
            f"{ADVANCED_KEYS.get(code, code)}: JLCPCB's {_ADVANCED_LIST} has "
            f"no child {child_code} of item {code}, which pcb.surface_finish "
            f"{_show(_LEADED_HASL)} forces"
        ],
    )
    return found


def _advanced_defaults(
    config: ProjectConfig,
    items: Sequence[_AdvancedItem],
    forced: Mapping[str, _AdvancedChild],
) -> tuple[dict[str, ConfigValue], tuple[str, ...], list[str]]:
    """The value of each PCBA advanced option the config left out: the child
    the board forces, or else the child the list defaults to for the order's
    PCBA type; the options forced to a child other than that default; and
    the problems with those values."""
    waiting = {o.key for o in OPTIONS if o.listed_default} - config.options.keys()
    pcba_type = int(limits.js_number(config.payload[SMT_GOODS]["pcbAType"]))
    defaults: dict[str, ConfigValue] = {}
    off_default: list[str] = []
    problems: list[str] = []
    for item in items:
        key = ADVANCED_KEYS.get(item.code)
        default = _default_child(item, pcba_type)
        child = forced.get(item.code, default)
        if key is None or key not in waiting or child is None:
            continue
        value = advanced_value(key, child.label)
        if value is None:
            problems.append(
                f"{key}: JLCPCB's {item.label} defaults to {_show(child.label)}, "
                "which the CLI has no value for, so the CLI's label table is out "
                "of date"
            )
            continue
        defaults[key] = value
        if child != default:
            off_default.append(key)
    return defaults, tuple(off_default), problems


@dataclass(frozen=True, slots=True)
class _Advanced:
    """The PCBA advanced elements the draft sends, and what matching the
    config against JLCPCB's advanced list found."""

    elements: tuple[Json, ...]
    warnings: tuple[str, ...]
    # The config's values the list does not take.
    refused: tuple[str, ...]
    # Where the list and the CLI's table disagree.
    unmatched: tuple[str, ...]
    # The options whose child is not the list's default for the PCBA type.
    changed: tuple[str, ...]


def _advanced_elements(
    items: Sequence[_AdvancedItem],
    config: ProjectConfig,
    forced: Mapping[str, _AdvancedChild],
) -> _Advanced:
    """The elements efabb's add sends as smtPersonalConfigs (~32128-32137),
    in the list's order: each item at the child the config chooses, the
    board forces or the list defaults to. An item whose child does not suit
    the order, which the form disables (~9231-9246), is left out; a child
    the config states that does not suit it, or that the board's forced
    child rules out, is refused.

    A child another item's child rules out (exclusiveDisabledMap
    ~12049-12064), unless the board forces it, is refused whether the
    config states it or left it out: the form clears it
    (reconcileSmtExclusiveItem, clearExclusiveSelection ~9490-9510), and
    vo() (~32146-32152) stops the submit while an item is cleared. The
    exclusions are judged by the child each item can hold in the form: the
    forced child of an item the board forces, and no child where the config
    states one the form disables. A left-out default the form disables still
    counts: disabledAll (~9231-9246) keeps it selected, and
    exclusiveDisabledMap reads the selected child without checking it.

    Each element is the item as listed with the fields the panel adds on
    loading the list (~12263) and choosing a child (changeSelect
    ~9524-9536), and the remark of a child that takes one. mustSelect and
    exclusiveRequired are false, as the form's are once a child is chosen
    (markSmtExclusiveUserChosen); clearExclusiveSelection sets mustSelect
    only on an item it clears, which co() leaves out.
    """
    s = config.options
    smt = config.payload[SMT_GOODS]
    pcba_type = int(limits.js_number(smt["pcbAType"]))
    side = str(smt["patchLocation"])
    chosen = config.payload[ADVANCED]
    remarks = config.payload[REMARKS]
    listed = {item.code for item in items}
    # efabb smtExclusivePatchQty (~12021-12028) judges the triggers' bounds
    # by the PCB quantity when every board is assembled, else by
    # pasteNumber: pcba.quantity either way.
    paste = float(limits.js_number(smt["pasteNumber"]))
    picked: dict[str, _AdvancedChild | None] = {}
    # The child each item holds in the form, which the exclusions are judged
    # by: the forced one, or the picked one unless the config states a child
    # the form disables. A disabled item keeps its default selected.
    codes: dict[str, str] = {}
    named: dict[str, str] = {}
    for item in items:
        label = chosen.get(item.code)
        picked[item.code] = child = (
            (forced.get(item.code) or _default_child(item, pcba_type))
            if label is None
            else next((c for c in item.children if c.label == label), None)
        )
        key = ADVANCED_KEYS.get(item.code)
        stated = key in s and key not in config.defaulted
        held = forced.get(item.code) or (
            None
            if child is None
            or stated
            and (_unsuited(child, pcba_type, side) or child.code in item.disabled)
            else child
        )
        if held is None:
            continue
        codes[item.code] = held.code
        named[item.code] = (
            f"{key} {_show(s.get(key, held.label) if held is child else held.label)}"
            if key is not None
            else f"{item.code} ({item.label}) {_show(held.label)}"
        )
    elements: list[Json] = []
    warnings: list[str] = []
    refused: list[str] = []
    unmatched: list[str] = []
    changed: list[str] = []
    for code, key in ADVANCED_KEYS.items():
        if code in listed:
            continue
        lacking = f"JLCPCB's {_ADVANCED_LIST} has no item {code}, so the"
        if key in s and key not in config.defaulted:
            unmatched.append(f"{key}: {lacking} CLI's table is out of date")
        else:
            warnings.append(f"{key}: {lacking} draft leaves it out")
    for item in items:
        known = ADVANCED_KEYS.get(item.code)
        name = known or f"{item.code} ({item.label})"
        label = chosen.get(item.code)
        forcing = forced.get(item.code)
        child = picked[item.code]
        if label is not None and child is None:
            offered = ", ".join(_show(c.label) for c in item.children)
            unmatched.append(
                f"{name}: JLCPCB's {item.label} offers no {_show(label)}, so the "
                f"CLI's label table is out of date; it offers {offered}"
            )
            continue
        stated = name in s and name not in config.defaulted
        reasons = _unsuited(
            child or next((c for c in item.children if c.default), None),
            pcba_type,
            side,
        )
        clash = (
            _excluding(child, codes, paste)
            if child is not None and child != forcing
            else None
        )
        if stated and clash is not None:
            reasons.insert(0, _clash(clash, named, paste))
        if stated and forcing is not None and child != forcing:
            reasons.insert(
                0,
                f"is not offered with pcb.surface_finish {_show(_LEADED_HASL)}, "
                f"which forces {_show(forcing.label)}",
            )
        if reasons and stated:
            refused += [f"{name}: {_show(s[name])} {reason}" for reason in reasons]
            continue
        if reasons:
            warnings.append(
                f"{name}: JLCPCB's form disables {item.label} for this order, so "
                "the draft leaves it out"
            )
            continue
        if child is None:
            no_default = (
                f"JLCPCB's {item.label} marks no default for pcba.type "
                f"{_show(_PCBA_TYPES.get(pcba_type, str(pcba_type)))}"
            )
            if known is None:
                unmatched.append(f"{name}: {no_default}")
            else:
                refused.append(f"{known}: missing; {no_default}")
            continue
        value = _show(s.get(name, child.label))
        remark = remarks.get(item.code)
        if clash is not None and known is None:
            unmatched.append(
                f"{name}: JLCPCB lists a PCBA advanced option the CLI does not "
                f"know, whose default {value} {_clash(clash, named, paste)}"
            )
            continue
        if clash is not None and known is not None:
            left = [
                _show(shown)
                for c in item.children
                if c != child
                and not c.file
                and c.code not in item.disabled
                and not _unsuited(c, pcba_type, side)
                and _excluding(c, codes, paste) is None
                and (shown := advanced_value(known, c.label)) is not None
            ]
            choices = (
                f"; set {' or '.join(left)}"
                if left
                else f", and JLCPCB's {item.label} offers no other choice for "
                "this order"
            )
            refused.append(
                f"{known}: missing; its default {value} "
                f"{_clash(clash, named, paste)}{choices}"
            )
            continue
        if known is None:
            if child.file or child.remark:
                unmatched.append(
                    f"{name}: JLCPCB lists a PCBA advanced option the CLI does not "
                    f"know, whose default {value} the CLI cannot send"
                )
                continue
            warnings.append(
                f"{name}: JLCPCB lists a PCBA advanced option the CLI does not "
                f"know; the draft sends its default {value}"
            )
        elif stated and child.code in item.disabled:
            refused.append(f"{known}: {value} is not offered for FR-4 boards")
            continue
        elif child.file:
            refused.append(
                f"{known}: {value} needs a file uploaded with it, which the CLI does "
                "not send; order this board in the browser"
            )
            continue
        elif child.remark != (remark is not None):
            takes = "takes a" if child.remark else "takes no"
            unmatched.append(
                f"{known}: JLCPCB's {item.label} child {_show(child.label)} {takes} "
                "remark, so the CLI's table is out of date"
            )
            continue
        elif child.remark and not remark:
            refused.append(
                f"{REMARK_KEYS[item.code]}: missing; {known} {value} needs a remark"
            )
            continue
        element = copy.deepcopy(item.entry) | {
            "uploadError": False,
            "smtAdvancedItemRemarkError": False,
            "childCode": child.code,
            "childNameEn": child.label,
            "illustrationFlag": child.remark,
            "uploadFlag": child.file,
            "uploadRemark": child.upload_remark,
            "disabledAll": False,
            "mustSelect": False,
            "exclusiveRequired": False,
        }
        if child.remark:
            element["personalRemark"] = remark
        elements.append(element)
        if known is not None and child != _default_child(item, pcba_type):
            changed.append(known)
    return _Advanced(
        tuple(elements),
        tuple(warnings),
        tuple(refused),
        tuple(unmatched),
        tuple(changed),
    )


def _check_after_detection(
    client: WebClient,
    config: ProjectConfig,
    answers: _Answers,
    detected: Detected,
    report: Report,
) -> limits.Rails:
    """Stage C: the board, with any edge rails, against JLCPCB's limits, and
    JLCPCB's check of the order, whose tips the form shows as warnings.

    Raises ConfigError naming every problem.
    """
    s = config.options
    size = limits.Size(detected["lengthMm"], detected["widthMm"])
    rails = limits.edge_rails(size, s)
    ordered = rails.ordered
    check = _order_limit_check(
        client, limits.order_limit_check_request(answers.form, ordered)
    )
    report["warnings"] += limits.order_limit_warnings(check, s)
    problems = (
        limits.assembly_size_problems(answers.order, answers.plates, size, s)
        + limits.board_size_problems(answers.order, answers.copper, ordered, size, s)
        + limits.economic_problems(answers.economic, answers.form, s, ordered)
        + limits.order_limit_problems(check, s)
        + limits.outline_problems(ordered, s)
    )
    if problems:
        raise _refused(config, problems)
    return rails


def _order_limit_check(client: WebClient, body: Json) -> limits.OrderLimitCheck:
    what = "order limit check"
    response = client.api_post(_ORDER_LIMIT_CHECK_PATH, body, host=CART_HOST)
    data = _object(response, "data", what)
    tips = data.get("tips")
    if tips is not None and not isinstance(tips, str):
        raise JlcpcbAPIError(f"{what} carries tips that are not text: {tips!r}")
    listed = data.get("limitSmtProductType") or []
    if not isinstance(listed, list) or any(not isinstance(t, str) for t in listed):
        raise JlcpcbAPIError(
            f"{what} carries a limitSmtProductType that is not a list of text: "
            f"{listed!r}"
        )
    ruled_out = tuple(t for t in listed if isinstance(t, str))
    # The form renders the tips as HTML (~27900).
    text = " ".join(html.unescape(_TAG.sub(" ", tips)).split()) if tips else ""
    return limits.OrderLimitCheck(
        status=_text(data, "checkStatus", what),
        tips=text or None,
        ruled_out=ruled_out,
    )


def _economic_list(client: WebClient) -> tuple[limits.EconomicEntry, ...]:
    """JLCPCB's list of the orders Economic PCBA takes; it may be empty."""
    what = "Economic PCBA list"
    entries = _field(_limit(client, _ECONOMIC_LIST_PATH), "data", what)
    if not isinstance(entries, list):
        raise JlcpcbAPIError(f"{what} carries no data list")
    parsed = []
    for entry in entries:
        if not isinstance(entry, dict) or any(
            isinstance(v, (dict, list)) for v in entry.values()
        ):
            raise JlcpcbAPIError(f"{what} carries an entry that is not flat: {entry!r}")
        parsed.append(
            limits.EconomicEntry({k: limits.js_string(v) for k, v in entry.items()})
        )
    return tuple(parsed)


def _open_gates(
    client: WebClient, gates: Sequence[limits.Gate]
) -> dict[limits.Gate, bool]:
    """Whether each gate is open, asked as efabb asks: the permissions by
    their codes in one call, UL Marking's whitelist in the service ext
    config, the plate brand gate by a post without a body, and each other
    gate by its own call."""
    coded = [gate for gate in gates if gate in _PERMISSION_CODES]
    open_gates: dict[limits.Gate, bool] = {}
    if coded:
        codes = [_PERMISSION_CODES[gate] for gate in coded]
        answer = client.api_post(_PERMISSIONS_PATH, codes, host=CART_HOST)
        data = _object(answer, "data", "permissions")
        for gate, code in zip(coded, codes, strict=True):
            open_gates[gate] = _flag(data, code, f"the {gate} permission")
    for gate in gates:
        what = f"the {gate} permission"
        if gate is limits.Gate.UL_MARKING:
            data = _object(_limit(client, _SERVICE_EXT_CONFIG_PATH), "data", what)
            ul = _object(data, "ulConfigInfo", what)
            open_gates[gate] = _flag(ul, "whiteListFlag", what)
        elif gate is limits.Gate.PLATE_BRAND:
            answer = client.api_post(_PLATE_BRAND_GATE_PATH, None, host=CART_HOST)
            open_gates[gate] = _flag(answer, "data", what)
        elif gate not in open_gates:
            open_gates[gate] = _flag(_limit(client, _GATE_PATHS[gate]), "data", what)
    return open_gates


def _material_list(
    client: WebClient, config: ProjectConfig, order_type: str
) -> tuple[limits.Material, ...]:
    """JLCPCB's material list for the board on an order of ``order_type``,
    asked for as efabb (~34137-34152) asks; it may be empty."""
    goods = config.payload[PCB_GOODS]
    body: Json = {
        "plateType": goods["plateType"],
        "stencilPly": limits.js_number(goods["stencilPly"]),
        "stencilLayer": goods["stencilLayer"],
        "orderType": order_type,
        "adornPut": goods["adornPut"],
        "cuprumThickness": goods["cuprumThickness"],
        "insideCuprumThickness": (
            goods["insideCuprumThickness"] if config.layers > 2 else None
        ),
        # typeNum 4, the draft template's: an assembly order.
        "madeSmt": True,
        "halfHole": goods["castellatedHoles"] == "yes",
    }
    what = "material list"
    # The form takes a null list as empty.
    entries = _field(
        client.api_post(_MATERIAL_LIST_PATH, body, host=CART_HOST), "data", what
    )
    if entries is None:
        return ()
    if not isinstance(entries, list) or any(not isinstance(e, dict) for e in entries):
        raise JlcpcbAPIError(f"{what} carries no data list")
    return tuple(
        limits.Material(
            label=_text(entry, "showTagValue", what),
            tag=_text(entry, "tagValue", what),
            brand=_text(entry, "orderPlateBrandName", what),
            thicknesses=_optional_text(entry, "plateThicknesses", what),
            layers=_optional_text(entry, "stencilLayer", what),
        )
        for entry in entries
        if isinstance(entry, dict)
    )


def _stackup_list(
    client: WebClient, config: ProjectConfig
) -> tuple[limits.Stackup, ...]:
    """JLCPCB's stackup list for the board, asked for as efabb
    (~28433-28440) asks; it may be empty."""
    goods = config.payload[PCB_GOODS]
    body: Json = {
        "plateType": goods["plateType"],
        "cuprumThickness": goods["cuprumThickness"],
        "insideCuprumThickness": goods["insideCuprumThickness"],
        "stencilLayer": goods["stencilLayer"],
        "stencilPly": limits.js_number(goods["stencilPly"]),
        # delaminationChecked (~26774), which the CLI does not offer.
        "delamination": False,
    }
    what = "stackup list"
    # The form takes a null list as empty.
    entries = _field(
        client.api_post(_STACKUP_LIST_PATH, body, host=CART_HOST), "data", what
    )
    if entries is None:
        return ()
    if not isinstance(entries, list) or any(not isinstance(e, dict) for e in entries):
        raise JlcpcbAPIError(f"{what} carries no data list")
    return tuple(_stackup(entry, what) for entry in entries if isinstance(entry, dict))


def _stackup(entry: Json, what: str) -> limits.Stackup:
    unsupported = entry.get("unsupportedPlateBrandTagList") or []
    if not isinstance(unsupported, list) or any(
        not isinstance(u, dict) for u in unsupported
    ):
        raise JlcpcbAPIError(f"{what} carries no unsupportedPlateBrandTagList list")
    fees = entry.get("pricePanelFixedFeeVO") or {}
    if not isinstance(fees, dict):
        raise JlcpcbAPIError(f"{what} carries no pricePanelFixedFeeVO object")
    return limits.Stackup(
        name=_text(entry, "showName", what),
        code=_text(entry, "impedanceTemplateCode", what),
        default=_truthy(entry, "defaultFlag", what),
        fee_on_example=_truthy(fees, "fixedFeeFlag", what),
        lamination=int(_number(entry, "laminationType", what)),
        unsupported=tuple(
            (_text(u, "brandName", what), _text(u, "tagValue", what))
            for u in unsupported
            if isinstance(u, dict)
        ),
    )


def _truthy(data: Json, key: str, what: str) -> bool:
    """A flag the form reads by JavaScript's truthiness, null as false."""
    value = data.get(key)
    if value is not None and not isinstance(value, bool):
        raise JlcpcbAPIError(f"{what} carries no true or false in {key}: {value!r}")
    return bool(value)


def _optional_text(data: Json, key: str, what: str) -> str:
    """Text the form reads null-safely, null as ""."""
    value = data.get(key)
    if value is None:
        return ""
    if not isinstance(value, str):
        raise JlcpcbAPIError(f"{what} carries {key} that is not text: {value!r}")
    return value


def _material_options(material: limits.Material) -> dict[str, str]:
    """The options efabb nl() (~34206-34241) chooses for a material, by
    service code: FT155's named by its tagValue and OR_BR's by its brand."""
    return {"FT155": material.tag, "OR_BR": material.brand}


_SERVER_CONFIG = "server config"


def _server_config(client: WebClient, keys: Sequence[str]) -> Json:
    """The server config's values for ``keys``."""
    answer = client.api_post(_SERVER_CONFIG_PATH, [*keys], host=CART_HOST)
    # Its answer has no success field for WebClient to check.
    if answer.get("code") != 200:
        raise JlcpcbAPIError(
            f"{_SERVER_CONFIG} answered code {answer.get('code')!r}: "
            f"{answer.get('message')}"
        )
    return _object(answer, "data", _SERVER_CONFIG)


def _copper_restricted(server: Json) -> bool:
    """Whether the server config restricts heavy copper.

    efabb Fl (~24305) takes any value but "no" as on, a missing one included.
    """
    value = server.get(_COPPER_RESTRICTION_KEY)
    if value is not None and not isinstance(value, str):
        raise JlcpcbAPIError(
            f"{_SERVER_CONFIG} carries no text in {_COPPER_RESTRICTION_KEY}"
        )
    return (value or "").lower() != "no"


def _test_rack_area(server: Json) -> float | None:
    """The server's test rack area in m², or None while its E-Test Fixture
    switch is off: efabb (~27188) takes the switch as on only when it is
    "true"."""
    if server.get(_TEST_RACK_SWITCH_KEY) != "true":
        return None
    return _number(server, _TEST_RACK_AREA_KEY, _SERVER_CONFIG)


def _server_number(server: Json, key: str) -> float | None:
    """A number the server config gives as text, or None where it gives
    none, with which efabb applies no rule: it compares the production
    file threshold only when it is set and not empty (~34931) and the
    inspection report minimum only when it is not 0 (~26977-26982)."""
    if server.get(key) in (None, ""):
        return None
    return _number(server, key, _SERVER_CONFIG)


def _order_limits(client: WebClient) -> limits.OrderLimits:
    what = "order limits"
    data = _object(_limit(client, _ORDER_LIMITS_PATH), "data", what)

    def size(length: str, width: str) -> limits.Size:
        return limits.Size(_number(data, length, what), _number(data, width, what))

    def largest(prefix: str) -> limits.Size | None:
        # efabb ie and ae (~11709-11735) set no limit when either is null.
        length, width = f"{prefix}Length", f"{prefix}Width"
        if _field(data, length, what) is None or _field(data, width, what) is None:
            return None
        return size(length, width)

    return limits.OrderLimits(
        gold_thickness_switch=_flag(data, "goldThicknessSwitch", what),
        holiday=_text(data, "addOrderProhibitTechnologyFlag", what) == "yes",
        smallest=size("minLength", "minWidth"),
        smallest_chamfered=size("orderMinHypotenuseSizeY", "orderMinHypotenuseSizeX"),
        economic_largest=largest("smtEconomyOrderMax"),
        standard_largest=largest("smtStandardOrderMax"),
    )


def _copper_size_limits(client: WebClient) -> limits.CopperSizeLimits:
    what = "copper size limits"
    data = _object(_limit(client, _COPPER_SIZE_PATH), "data", what)

    def limit(key: str) -> limits.CopperSizeLimit:
        entry = _object(data, key, what)
        return limits.CopperSizeLimit(
            side_mm=_number(entry, "stencilSize", what),
            copper_oz=_number(entry, "copper", what),
        )

    return limits.CopperSizeLimits(
        outer=limit("outerCopperAndSizeLimit"), inner=limit("innerCopperAndSizeLimit")
    )


def _plate_size_limit(client: WebClient, pcba_type: str) -> limits.PlateSizeLimit:
    what = "plate size limits"
    response = client.api_get(
        _PLATE_SIZE_PATH, _stamped({"pcbAType": pcba_type}), host=CART_HOST
    )
    data = _object(response, "data", what)
    return limits.PlateSizeLimit(
        smallest=limits.Size(
            _number(data, "pcbMinLength", what), _number(data, "pcbMinWidth", what)
        ),
        largest=limits.Size(
            _number(data, "pcbMaxLength", what), _number(data, "pcbMaxWidth", what)
        ),
    )


def _assembly_limits(client: WebClient) -> tuple[int | None, tuple[str, str] | None]:
    """The most boards an assembly order takes, None for no limit; and the
    item and child codes of the PCBA advanced choice HASL(with lead) forces
    on FR-4, None where the answer names none.

    efabb (~30869) reads the choice as leadSmtPersonalCode, and its
    smtExclusiveForcedSelections (~12030-12046) takes it only as text of
    two codes before and after a comma.
    """
    what, key = "assembly limits", "smtPcbMaxStencilCounts"
    data = _object(_limit(client, _ASSEMBLY_LIMIT_PATH), "data", what)
    boards = None if _field(data, key, what) is None else int(_number(data, key, what))
    lead = _field(data, _LEAD_PASTE_KEY, what)
    if lead is not None and not isinstance(lead, str):
        raise JlcpcbAPIError(f"{what} carries no text in {_LEAD_PASTE_KEY}")
    codes = (lead or "").split(",")
    return boards, (codes[0], codes[1]) if len(codes) >= 2 and all(codes[:2]) else None


def _thickness_list(client: WebClient) -> tuple[Json, ...]:
    return tuple(_items(_limit(client, _THICKNESS_LIST_PATH), "data", "thickness list"))


def _offered_thicknesses(
    entries: Sequence[Json], config: ProjectConfig, order_type: str
) -> list[float]:
    """The thicknesses efabb Ya() offers the board on an order of
    ``order_type``: the details, with chooseFlag, of the list's first entry
    for its material, order type and layer count."""
    what = "thickness list"
    plate = config.payload[PCB_GOODS]["plateType"]
    entry = next(
        (
            e
            for e in entries
            if _number(e, "plateType", what) == plate
            and _number(e, "orderType", what) == _THICKNESS_ORDER_TYPES[order_type]
            and _number(e, "stencilLayer", what) == config.layers
        ),
        None,
    )
    if entry is None:
        return []
    return [
        _number(detail, "stencilPly", what)
        for detail in _items(entry, "details", what)
        if _flag(detail, "chooseFlag", what)
    ]


def _upload_gerbers(client: WebClient, gerbers: OutputFile) -> Json:
    _unchanged(gerbers)
    response = client.api_upload(
        _GERBER_UPLOAD_PATH,
        file_field="gerberFile",
        file=gerbers.path,
        fields={"calculationCostsType": _COSTS_TYPE},
        host=CART_HOST,
    )
    upload = _object(response, "data", "gerber upload")
    for key in ("fileId", "fileName", "fileSystemAccessId"):
        _field(upload, key, "gerber upload")
    s3 = upload.get("s3SignatureResponse")
    if not isinstance(s3, dict) or s3.get("local") is not True:
        raise JlcpcbAPIError(
            "JLCPCB asked for the gerbers to be uploaded to S3 directly, "
            "which the CLI does not support"
        )
    return upload


def _detect(client: WebClient, file_id: str) -> Json:
    fields = {"fileId": file_id, "calculationCostsType": _COSTS_TYPE}

    def fetch() -> Json:
        response: Json = client.api_post_form(_DETECTION_PATH, fields, host=CART_HOST)
        _object(response, "data", "gerber detection")
        return response

    response = poll_until(
        fetch,
        lambda r: r["data"].get("head") != _DETECTING,
        job="gerber detection",
        interval=_POLL_INTERVAL,
        timeout=_DETECTION_TIMEOUT,
    )
    detection = _object(response, "data", "gerber detection")
    head = detection.get("head")
    if head != _DETECTED:
        reason = (
            detection.get("gerberFileError")
            or response.get("message")
            or f"it answered {head!r}"
        )
        raise JlcpcbAPIError(f"JLCPCB's gerber detection failed: {reason}")
    return detection


def _detected(detection: Json, config: ProjectConfig) -> Detected:
    layers = detection.get("stencilLayer")
    if (
        isinstance(layers, bool)
        or not isinstance(layers, (int, str))
        or not str(layers).isdigit()
    ):
        raise JlcpcbAPIError(f"gerber detection gave no layer count: {layers!r}")
    if int(layers) != config.layers:
        raise ConfigError(
            f"pcb.layers: the config gives {config.layers}, but JLCPCB detected "
            f"{layers} copper layers in {config.gerbers.path}"
        )
    return Detected(
        layers=int(layers),
        lengthMm=_number(detection, "pcsLength", "gerber detection"),
        widthMm=_number(detection, "pcsWidth", "gerber detection"),
    )


def _layer_sequence(detection: Json, config: ProjectConfig) -> list[str]:
    """Detection's name of each copper file the job file lists, L1 first;
    none below 4 layers.

    Raises ConfigError naming each copper file detection does not list
    exactly once.
    """
    if not config.copper_files:
        return []
    what, key = "gerber detection", "gerberFileNameList"
    listed = detection.get(key)
    if not isinstance(listed, list) or any(not isinstance(n, str) for n in listed):
        raise JlcpcbAPIError(f"{what} carries no {key} list of text: {listed!r}")
    names = [name for name in listed if isinstance(name, str)]
    sequence: list[str] = []
    problems: list[str] = []
    zip_path = config.gerbers.path
    for layer, copper in enumerate(config.copper_files, 1):
        # Detection names a file by its folder in the zip, a backslash and
        # its name.
        matches = [name for name in names if name.rsplit("\\", 1)[-1] == copper]
        if len(matches) == 1:
            sequence += matches
        elif not matches:
            problems.append(
                f"files.gerbers: JLCPCB's gerber detection lists no {copper} in "
                f"{zip_path}, which the job file names for copper layer {layer}"
            )
        else:
            problems.append(
                "files.gerbers: JLCPCB's gerber detection lists more than one "
                f"{copper} in {zip_path}: {', '.join(matches)}"
            )
    if problems:
        raise _refused(config, problems)
    return sequence


def _draft_form(
    config: ProjectConfig,
    services: Sequence[_Service],
    advanced: Sequence[Json],
    stackup: limits.Stackup | None,
    upload: Json,
    detection: Json,
    rails: limits.Rails,
    sequence: list[str],
    forced: Mapping[str, ConfigValue],
    material: limits.Material,
) -> Json:
    """The form state ``temp/pcbGoods/add`` takes, as the mapping above says,
    with the values the order forced in place of the defaults they replace,
    the material list's entry of the config's material, the stackup list's
    entry of its stackup, the services JLCPCB's list gives for the options
    and the material, and the PCBA advanced elements."""
    options = {**config.options, **forced}
    payload = encode_values(forced, options)
    form = _template(_DRAFT_TEMPLATE)
    sent, _, problems = _sent_services(
        services,
        config.payload[SERVICES] | payload[SERVICES],
        _material_options(material),
        _service_keys(options),
    )
    _check_list(_SERVICE_LIST, problems)
    form[SERVICES] = [
        {
            "serviceConfigCode": s.service.code,
            "serviceConfigName": s.service.name,
            "serviceConfigShow": s.service.label,
            "configOptionName": option.name,
            "configOptionShow": option.label,
        }
        for s in sent
        for option in s.options
    ]
    goods = _object(form, PCB_GOODS, _DRAFT_TEMPLATE)
    goods.update(config.payload[PCB_GOODS] | payload[PCB_GOODS])
    goods["orderPlateBrandName"] = material.brand
    if stackup:
        goods["impedanceTemplateCode"] = stackup.code
    goods[_ACTIVE] = _active_options(services, sent)
    goods[_LAYER_SEQUENCE] = [*sequence]
    elements: list[JsonValue] = [copy.deepcopy(e) for e in advanced]
    _object(form, SMT_GOODS, _DRAFT_TEMPLATE).update(
        config.payload[SMT_GOODS]
        | payload[SMT_GOODS]
        | _growth(rails)
        | {ADVANCED: elements}
    )
    goods["fileMsg"] = _merged(_object(goods, "fileMsg", _DRAFT_TEMPLATE), upload)
    message = _merged(_object(goods, "pcbMsg", _DRAFT_TEMPLATE), detection)
    message["resultJson"] = _result_json(detection)
    goods["pcbMsg"] = message
    for name, key in _FROM_UPLOAD.items():
        goods[name] = _field(upload, key, "gerber upload")
    for name, key in _FROM_DETECTION.items():
        goods[name] = _field(detection, key, "gerber detection")
    goods.update(_board_size(rails))
    return form


@dataclass(frozen=True, slots=True)
class _Quote:
    """What the draft takes from the order form's quote."""

    order_type: str
    # The total efabb wr() computes.
    total: float
    # Each quoted service's fee, by its code in capitals.
    fees: Mapping[str, float]


def _quote_request(form: Json, services: Sequence[_Service]) -> Json:
    """The quote efabb gr() (~29018-29127) asks for the form state the draft
    request holds.

    Its services are the draft's as efabb fr() (~28921-28937) quotes them:
    each but N2B, by the ids JLCPCB's list gives the service and option.

    pcbGoodsRequest is mr()'s customerOrderDetail (~28842-28870), which the
    form's add also sends as pcbGoods, cut to the keys the template lists.
    smtGoodRequest takes the form's assembly fields (~29058-29065) from
    smtGoodsParam, whose pasteNumber is already the PCB quantity when every
    board is assembled, as gr() quotes it.
    """
    body = _template(_QUOTE_TEMPLATE)
    goods = _object(form, PCB_GOODS, _DRAFT_TEMPLATE)
    for name, key in _QUOTE_FROM_FORM.items():
        body[name] = _field(goods, key, _DRAFT_TEMPLATE)
    pcb = _merged(_object(body, "pcbGoodsRequest", _QUOTE_TEMPLATE), goods)
    # gr() (~29025) takes it from the detection the form state holds.
    message = _object(goods, "pcbMsg", _DRAFT_TEMPLATE)
    pcb["technologyDiscernRecordId"] = message.get("technologyDiscernRecordId")
    if limits.js_number(goods.get("stencilLayer")) < _STACKUP_FROM_LAYERS:
        pcb.update(dict.fromkeys(_STACKUP_FIELDS))
    body["pcbGoodsRequest"] = pcb
    smt = _object(form, SMT_GOODS, _DRAFT_TEMPLATE)
    body["smtGoodRequest"] = _merged(
        _object(body, "smtGoodRequest", _QUOTE_TEMPLATE),
        {key: value for key, value in smt.items() if key not in _NOT_IN_CART},
    )
    listed = _fr4(services)
    quoted: list[JsonValue] = []
    for entry in _items(form, SERVICES, _DRAFT_TEMPLATE):
        service = listed[_text(entry, "serviceConfigCode", _DRAFT_TEMPLATE)]
        if service.code == _NO_BARCODE:
            continue
        (option,) = [
            o
            for o in service.options
            if (o.name, o.label)
            == (entry["configOptionName"], entry["configOptionShow"])
        ]
        quoted.append(
            {
                "serviceConfigAccessId": service.access_id,
                "serviceConfigShow": service.label,
                "configOptionAccessId": option.access_id,
                "configOptionShow": option.label,
            }
        )
    body["orderServiceConfigVos"] = quoted
    return body


def _quote(client: WebClient, body: Json) -> _Quote:
    """The order form's quote before the draft: its order type, the total
    efabb wr() (~29471-29486) computes from it and each service's fee."""
    what = "quote"
    response = client.api_post(_QUOTE_PATH, body, host=CART_HOST)
    data = _object(response, "data", what)
    # The form keeps this answer as countPrice (~29135) and disables the
    # button that makes the draft while its errorMessage is one JavaScript
    # takes as true (efabb disabledSaveBtn ~2964-2978, savetocart ~4571).
    message = data.get("errorMessage")
    if message or isinstance(message, (list, dict)):
        raise JlcpcbAPIError(f"JLCPCB's quote failed: {message}")
    boards = _number(_object(data, "orderCountTolls", what), "dummyMoney", what)
    # For the assembly orders the CLI makes (typeNum 4, isShowSmtBox false),
    # wr() adds the assembly amounts, each as Number(x) || 0, to the boards'
    # price when the answer has them, and takes the boards' price alone
    # when it has none. It adds with a helper this bundle does not hold;
    # the CLI adds as decimals.
    match _field(data, "smtPriceInfo", what):
        case None:
            total = boards
        case dict() as assembly:
            total = float(
                sum(
                    (
                        Decimal(str(limits.js_number(assembly.get(key))))
                        for key in _ASSEMBLY_AMOUNTS
                    ),
                    Decimal(str(boards)),
                )
            )
        case other:
            raise JlcpcbAPIError(f"{what} carries no smtPriceInfo object: {other!r}")
    order_type = _text(data, "orderType", what)
    if order_type not in limits.ORDER_TYPES:
        raise JlcpcbAPIError(
            f"{what} carries an orderType the CLI does not know: {order_type!r}"
        )
    return _Quote(
        order_type=order_type,
        total=total,
        fees={
            _text(fee, "serviceConfigCode", what).upper(): _number(
                fee, "serviceFee", what
            )
            for fee in _items(data, "serviceFeeVoList", what)
        },
    )


def _settled_quote(
    client: WebClient,
    config: ProjectConfig,
    draft_form: Callable[[Mapping[str, ConfigValue], limits.Material], Json],
    answers: _Answers,
    ordered: limits.Size,
) -> tuple[Json, _Quote, dict[str, ConfigValue]]:
    """Quote the draft request until the values the quote's order type
    forces and its material list's entry leave it unchanged, as the form
    runs efabb Sr() after each quote whose order type changed (~29319),
    asks for the material list of that order type (~35206-35212) and quotes the
    order it leaves.

    ``draft_form`` gives the draft request with the forced values and the
    material list's entry. Returns the draft request, the last quote and
    the values its order type forces. Raises ConfigError when a quote's
    material list does not offer the material, or when the last quote
    would still change the request.
    """
    forced: dict[str, ConfigValue] = {}
    form = draft_form(forced, answers.material)
    request = _quote_request(form, answers.services)
    material_lists = {limits.EXAMPLE: answers.materials}
    quoted: list[tuple[str, dict[str, ConfigValue], limits.Material]] = []
    for _ in range(_QUOTES):
        quote = _quote(client, request)
        order_type = quote.order_type
        forced = limits.order_forced(
            order_type,
            ordered,
            answers.report_minimum,
            config.options,
            config.defaulted,
        ) | limits.price_forced(
            quote.total, answers.confirm_threshold, config.options, config.defaulted
        )
        if order_type not in material_lists:
            material_lists[order_type] = _material_list(client, config, order_type)
        materials = material_lists[order_type]
        options = {**config.options, **forced}
        problems = limits.material_problems(
            materials, answers.stackup, options, order_type
        )
        material = limits.chosen_material(materials, options)
        if problems or material is None:
            raise _refused(config, problems)
        quoted.append((order_type, forced, material))
        form = draft_form(forced, material)
        again = _quote_request(form, answers.services)
        if again == request:
            return form, quote, forced
        request = again
    (before, forced_before, material_before), (last, forced_last, material_last) = (
        quoted[-2:]
    )
    problems = []
    if material_before != material_last:
        problems.append(
            f"pcb.material_type: JLCPCB lists {_show(material_last.label)} "
            f"differently for {_show(before)} and {_show(last)} orders and quotes "
            "the order as each in turn, so its order type does not settle"
        )
    for key in config.defaulted:
        first = forced_before.get(key, config.options[key])
        second = forced_last.get(key, config.options[key])
        if first != second:
            problems.append(
                f"{key}: JLCPCB quotes the order as {_show(before)} with "
                f"{_show(first)} and as {_show(last)} with {_show(second)}, so "
                "its order type does not settle; set one of them"
            )
    raise _refused(config, problems)


def _check_order_type(
    config: ProjectConfig,
    options: Selection,
    answers: _Answers,
    quote: _Quote,
    ordered: limits.Size,
) -> None:
    """Stage C on the last quote: the options, the forced ones included,
    against what the form offers the quote's order type and total.

    Raises ConfigError naming every problem.
    """
    order_type = quote.order_type
    offered = _offered_thicknesses(answers.thicknesses, config, order_type)
    problems = (
        limits.electrical_test_problems(order_type, ordered, options)
        + limits.thickness_problems(offered, answers.order, options, order_type)
        + limits.economic_design_problems(order_type, options)
        + limits.fixture_area_problems(order_type, ordered, answers.rack_area, options)
        + limits.order_service_problems(order_type, ordered, options)
        + limits.price_problems(quote.total, answers.confirm_threshold, options)
    )
    # A key a check above names is not named again for its option's
    # orderType, as the list limits Superb Quality to batch orders.
    named = {problem.split(":", 1)[0] for problem in problems}
    problems += _listed_order_type_problems(config, answers.services, order_type, named)
    if problems:
        raise _refused(config, problems)


def _listed_order_type_problems(
    config: ProjectConfig,
    services: Sequence[_Service],
    order_type: str,
    named: Collection[str],
) -> list[str]:
    """Stated service options against the order types the service list
    offers each option for: efabb disables an option whose orderType text
    does not include the quote's (~43826), as JavaScript's includes on text
    does. A key in ``named`` is left to the check that named it."""
    keys = _service_keys(config.options)
    problems: list[str] = []
    for service in _fr4(services).values():
        key = keys.get(service.code)
        labels = config.payload[SERVICES].get(service.code)
        if key is None or key in config.defaulted or key in named:
            continue
        offered = [
            option
            for option in service.options
            if option.order_types is None or order_type in option.order_types
        ]
        for option in service.options:
            if option in offered or not isinstance(labels, list):
                continue
            if option.label not in labels:
                continue
            only = (
                f"is offered only for {_show(option.order_types)} orders, and "
                f"JLCPCB quotes this one as {_show(order_type)}"
            )
            if isinstance(config.options[key], tuple):
                problems.append(f"{key}: {_show(option.label)} {only}; remove it")
                continue
            values = [service_value(key, o.label) for o in offered]
            choices = ", ".join(_show(v) for v in values if v is not None)
            problems.append(
                f"{key}: {_show(config.options[key])} {only}; choose one of: {choices}"
            )
    return problems


def _take_quote(form: Json, quote: _Quote) -> None:
    """Write into the draft request what the form's add takes from the
    quote: the order type and wr()'s total (~29137, ~29150), and each
    service's quoted fee (~32700-32795)."""
    goods = _object(form, PCB_GOODS, _DRAFT_TEMPLATE)
    goods["orderType"] = quote.order_type
    goods["totalPrice"] = quote.total
    for entry in _items(form, "orderServiceAddCartVos", _DRAFT_TEMPLATE):
        code = _text(entry, "serviceConfigCode", _DRAFT_TEMPLATE).upper()
        fee = quote.fees.get(code)
        # The form adds N2B's "不增加" with the quoted fee or 0, and leaves
        # the fee out of any other service the quote gives none.
        if code == "N2B":
            entry["serviceFee"] = fee or 0
        elif fee is not None:
            entry["serviceFee"] = fee


def _growth(rails: limits.Rails) -> Json:
    return {
        "increaseLength": limits.js_number(rails.added.length_mm),
        "increaseWidth": limits.js_number(rails.added.width_mm),
    }


def _board_size(rails: limits.Rails) -> Json:
    return (
        dict.fromkeys(_BOARD_LENGTH, limits.js_number(rails.ordered.length_mm))
        | dict.fromkeys(_BOARD_WIDTH, limits.js_number(rails.ordered.width_mm))
        | _growth(rails)
    )


def _merged(template: Json, values: Json) -> Json:
    return {key: values.get(key, value) for key, value in template.items()}


def _result_json(detection: Json) -> Json:
    raw = detection.get("resultJson")
    try:
        parsed = json.loads(raw) if isinstance(raw, str) else None
    except ValueError:
        parsed = None
    if not isinstance(parsed, dict):
        raise JlcpcbAPIError("gerber detection carries no resultJson object")
    return {k: v for k, v in parsed.items() if k not in _CUSTOMER_FIELDS}


def _draft_url(file_id: str) -> str:
    query = urllib.parse.urlencode({"pcbFileNo": file_id})
    return f"https://{CART_HOST}/smt-order/?{query}"


def _upload_bom_cpl(client: WebClient, output: OutputFile, file_type: str) -> str:
    _unchanged(output)
    response = client.api_upload(
        _BOM_CPL_UPLOAD_PATH,
        params={"fileType": file_type},
        file_field="bomCplFile",
        file=output.path,
        fields={"multiSheetCheckFlag": "true"},
        host=CART_HOST,
    )
    return _text(response, "message", f"{file_type} upload")


@dataclass(frozen=True, slots=True)
class _Analysis:
    result: Json
    # The result request's smtGoodsParam, which JLCPCB stores.
    sent: Json
    problems: list[BomProblem]


def _analyse(
    client: WebClient,
    config: ProjectConfig,
    *,
    file_id: str,
    goods_id: str,
    bom_no: str,
    cpl_no: str,
    build_time: JsonValue,
    auto_confirm: JsonValue,
    advanced: JsonValue,
    rails: limits.Rails,
) -> _Analysis:
    """Run JLCPCB's BOM matching on the uploaded BOM and CPL.

    When JLCPCB refuses the CPL's designators that the BOM does not list,
    they become a BOM problem and the result is asked for again without that
    check, so the other lines are still judged.
    """
    files = {"bomFileNo": bom_no, "coordinateFileNo": cpl_no}
    started = client.api_post(
        _ANALYSIS_PATH, {"pcbGoodsAccessId": goods_id} | files, host=CART_HOST
    )
    if started.get("data") is not True:
        raise JlcpcbAPIError("JLCPCB did not start the BOM analysis")
    status = poll_until(
        lambda: _analysis_status(client, bom_no),
        lambda s: s.get("taskState") == _ANALYSED,
        job="BOM analysis",
        interval=_POLL_INTERVAL,
        timeout=_ANALYSIS_TIMEOUT,
    )
    task_id = status.get("bomParsingTaskId")
    if isinstance(task_id, bool) or not isinstance(task_id, int):
        raise JlcpcbAPIError("BOM analysis status carries no bomParsingTaskId")
    body = _template(_ANALYSIS_TEMPLATE)
    body["fileAccessId"] = file_id
    sent = _object(body, SMT_GOODS, _ANALYSIS_TEMPLATE)
    # The smt-order page's bundle cdcad91d846a50f33bee.js (~4083) sends the
    # draft's autoConfirmDfmFlag, which the draft request carries only in
    # pcbGoods. The analysis carries the same PCBA advanced elements as the
    # draft, as the smt-order page's analysis carries them.
    sent.update(
        config.payload[SMT_GOODS]
        | files
        | _growth(rails)
        | {
            "bomParsingTaskId": task_id,
            "pcbAchieveTime": build_time,
            "autoConfirmDfmFlag": auto_confirm,
            ADVANCED: advanced,
        }
    )
    problems: list[BomProblem] = []
    try:
        response = client.api_post(_ANALYSIS_RESULT_PATH, body, host=CART_HOST)
    except JlcpcbAPIError as exc:
        if exc.code != _DESIGNATORS_MISSING:
            raise
        problems.append(
            _not_in_bom(config.cpl_designators, config.bom_parts, str(exc))
        )
        body["checkDesignatorFlag"] = False
        response = client.api_post(_ANALYSIS_RESULT_PATH, body, host=CART_HOST)
    result = _object(response, "data", "BOM analysis result")
    return _Analysis(result, sent, problems)


def _analysis_status(client: WebClient, bom_no: str) -> Json:
    response = client.api_get(
        _ANALYSIS_STATUS_PATH, _stamped({"bomFileNo": bom_no}), host=CART_HOST
    )
    status = _object(response, "data", "BOM analysis status")
    failed = status.get("failedMsg")
    if failed:
        raise JlcpcbAPIError(f"JLCPCB's BOM analysis failed: {failed}")
    return status


def _bom_lines(analysis: Json) -> list[Json]:
    return _items(analysis, "componentList", "BOM analysis result")


def _bom_report(analysis: Json, problems: list[BomProblem]) -> BomReport:
    return BomReport(
        lines=analysis.get("bomTotal"),
        confirmed=analysis.get("confirmedNum"),
        shortage=analysis.get("shortageNum"),
        unmatched=analysis.get("noneMatchNum"),
        problems=problems,
    )


def _read_back(
    client: WebClient,
    options: Selection,
    file_id: str,
    sent: Mapping[str, Json],
    report: Report,
) -> Json:
    """Read the draft's stored options and check them against those sent.

    Adds the stored options and the warnings to the report, then raises if
    a stored value, service option or PCBA advanced child or remark differs
    from the sent one, a section, the services or the PCBA advanced items
    are missing, or a field, service or PCBA advanced item of an option
    that changes the board could not be checked.
    """
    response = client.api_get(
        _READ_BACK_PATH, _stamped({"fileAccessId": file_id}), host=CART_HOST
    )
    stored = _object(response, "data", "read-back")
    if stored.get(SERVICES) is not None:
        for entry in _items(stored, SERVICES, "read-back"):
            _text(entry, "serviceConfigCode", "read-back")
            _text(entry, "configOptionName", "read-back")
    if stored.get(STORED_ADVANCED) is not None:
        for entry in _items(stored, STORED_ADVANCED, "read-back"):
            _text(entry, "serviceItemCode", "read-back")
            _text(entry, "childCode", "read-back")
    check = compare_readback(sent, stored)
    reads = _option_reads(options)
    fields = flatten_readback(stored)
    report["storedOptions"] = {
        key: {path: fields[path] for path in paths if path in fields}
        for key, paths in reads.items()
    }
    owners: dict[str, list[str]] = {}
    for key, paths in reads.items():
        for path in paths:
            owners.setdefault(path, []).append(key)
    board_keys = {option.key for option in OPTIONS if option.changes_board}
    unchecked = [
        path
        for path in check.unverified
        if any(key in board_keys for key in owners.get(path, []))
    ]
    report["warnings"] += [
        f"{path}: JLCPCB stores a field the CLI does not know; its order form "
        "may have changed, so check the draft and update the CLI"
        for path in check.unknown
    ]
    report["warnings"] += [
        f"{path}: could not be checked against what was sent"
        for path in check.unverified
        if path not in unchecked
    ]
    report["warnings"] += [
        f"{path}: JLCPCB stores a service the draft did not send"
        for path in check.unsent
    ]
    code = f"{PCB_GOODS}.{_STACKUP_CODE}"
    if sent[PCB_GOODS].get(_STACKUP_CODE) and fields.get(code) is None:
        report["warnings"].append(
            f"{code}: JLCPCB's read-back returns the stackup code null, so "
            "pcb.layer_stackup could not be checked"
        )
    sequence = f"{PCB_GOODS}.{_LAYER_SEQUENCE}"
    if sent[PCB_GOODS].get(_LAYER_SEQUENCE) and fields.get(sequence) is None:
        report["warnings"].append(
            f"{sequence}: JLCPCB returns the layer sequence in no read, so the "
            "sequence sent could not be checked"
        )
    problems = (
        [_mismatch(m, owners) for m in check.mismatches]
        + [
            f"{_named(path, owners)}: could not be checked against what was sent"
            for path in unchecked
        ]
        + [f"the read-back has no {section}" for section in check.absent_sections]
    )
    if problems:
        raise JlcpcbAPIError(
            "JLCPCB's stored options differ from those sent or could not be "
            "checked:\n" + "\n".join(f"  {p}" for p in problems)
        )
    return stored


def _option_reads(options: Selection) -> dict[str, list[str]]:
    """The read-back fields that reflect each option the run set."""
    reads: dict[str, list[str]] = {}
    for option in OPTIONS:
        if option.key not in options:
            continue
        sent = option.values.encode(options[option.key], options)
        reads[option.key] = [
            path
            for path, readback in READBACK.items()
            if readback.sent and any(_within(readback.sent, f) for f in sent)
        ]
    for code, key in _service_keys(options).items():
        reads[key].append(f"{SERVICES}.{code}")
    for keys in (ADVANCED_KEYS, REMARK_KEYS):
        for code, key in keys.items():
            path = f"{STORED_ADVANCED}.{code}"
            if key in options and path not in reads[key]:
                reads[key].append(path)
    # The submission writes the stackup's code.
    if "pcb.layer_stackup" in options:
        reads["pcb.layer_stackup"].append(f"{PCB_GOODS}.{_STACKUP_CODE}")
    return reads


def _within(path: str, field: str) -> bool:
    """Whether ``path`` is ``field`` or one of its nested fields."""
    return path == field or path.startswith(f"{field}.")


def _named(path: str, owners: Mapping[str, list[str]]) -> str:
    """The read-back path, after the config keys that set it."""
    keys = ", ".join(owners.get(path, []))
    return f"{keys} ({path})" if keys else path


def _mismatch(mismatch: Mismatch, owners: Mapping[str, list[str]]) -> str:
    name = _named(mismatch.field, owners)
    sent = _show(mismatch.sent)
    if mismatch.expected != mismatch.sent:
        sent += f", stored as {_show(mismatch.expected)}"
    return f"{name}: sent {sent}; JLCPCB stored {_show(mismatch.stored)}"


def _show(value: JsonValue | ConfigValue) -> str:
    return json.dumps(value, ensure_ascii=False)


def _selected(lines: Sequence[Json]) -> list[Json]:
    """The lines JLCPCB matched and selected: the parts it will place."""
    return [
        line
        for line in lines
        if line.get("matchStatus") == _MATCHED
        and line.get("selectStatus") == _SELECTED
    ]


def _check_stock(
    client: WebClient, config: ProjectConfig, stored: Json, lines: Sequence[Json]
) -> None:
    components: dict[str, JsonValue] = {}
    for line in _selected(lines):
        code = line.get("componentCode")
        if isinstance(code, str) and code not in components:
            components[code] = {
                "componentCode": code,
                "customerNum": None,
                "presaleNum": None,
                "shopNum": line.get("totalNum"),
                "freeNum": None,
            }
    body: Json = {
        "customerCode": _customer_code(stored),
        "orderCode": "",
        "pcbAType": config.payload[SMT_GOODS]["pcbAType"],
        "checkRp2350ComponentFlag": True,
        "originalSmtOrderCode": None,
        "validComponentInfoList": list(components.values()),
    }
    response = client.api_post(_STOCK_PATH, body, host=CART_HOST)
    if response.get("data") is not True:
        raise JlcpcbAPIError("JLCPCB did not confirm the stock of the selected parts")


def _customer_code(stored: Json) -> str:
    fields = flatten_readback(stored)
    for section in (PCB_GOODS, SMT_CACHE):
        code = fields.get(f"{section}.customerCode")
        if isinstance(code, str) and code:
            return code
    raise JlcpcbAPIError(
        "read-back carries no customerCode, which the stock check sends"
    )


def _price(
    client: WebClient,
    config: ProjectConfig,
    report: Report,
    stored: Json,
    lines: Sequence[Json],
    *,
    goods: Json,
    goods_id: str,
    bom_no: str,
    cpl_no: str,
    advanced: JsonValue,
    rails: limits.Rails,
) -> None:
    """Quote the PCB and the assembly for the draft as it stands, its PCBA
    advanced elements included.

    Adds the price and build-time options to the report, and a warning
    unless the build time the draft sent is JLCPCB's default for the board.
    """
    build_time = goods["achieveDate"]
    body = _template(_PRICE_TEMPLATE)
    body["achieveDate"] = build_time
    _object(body, "pcbGoodsRequest", _PRICE_TEMPLATE)["pcbGoodsAccessId"] = goods_id
    selected: list[JsonValue] = [*_selected(lines)]
    body["smtGoodRequest"] = (
        _object(stored, SMT_CACHE, "read-back")
        | _object(body, "smtGoodRequest", _PRICE_TEMPLATE)
        | _board_size(rails)
        | {
            "bomSmtFileUuid": bom_no,
            "bomFileNo": bom_no,
            "coordinateFileNo": cpl_no,
            "pasteNumber": config.payload[SMT_GOODS]["pasteNumber"],
            "selectList": selected,
            ADVANCED: advanced,
        }
    )
    response = client.api_post(_PRICE_PATH, body, host=CART_HOST)
    quote = _object(response, "data", "price")
    costs = _object(quote, "itemCosts", "price")
    assembly = _object(costs, "smtPriceInfo", "price")
    pcb_options = _items(costs, "achieveDateList", "price")
    report["price"] = Price(
        pcb=_number(quote, "pcbRealMoney", "price"),
        assembly=_number(quote, "smtDummyMoney", "price"),
        total=_number(quote, "totalRealMoney", "price"),
        currency=CURRENCY,
        pcbBuildTimeHours=build_time,
        pcbBuildTimes=[
            PcbBuildTime(
                hours=option.get("value"),
                label=option.get("name"),
                checked=_is_default(option),
                price=option.get("price"),
                expedited=option.get("isUrgent") == 1,
            )
            for option in pcb_options
        ],
        assemblyBuildTimes=[
            AssemblyBuildTime(
                hours=option.get("productArchiveDate"),
                label=option.get("archiveDateShow"),
                expeditedFee=option.get("expeditedFee"),
            )
            for option in _items(assembly, "smtAchieves", "price")
        ],
    )
    warning = _build_time_warning(
        build_time, goods["orderAchieveDateNum"], pcb_options
    )
    if warning:
        report["warnings"].append(warning)


def _is_default(option: Json) -> bool:
    return option.get("checked") == "checked"


def _build_time_warning(
    hours: JsonValue, option_id: JsonValue, options: Sequence[Json]
) -> str | None:
    """A warning unless the option the draft sent is JLCPCB's default."""
    sent = next((o for o in options if o.get("orderAchieveDateNum") == option_id), None)
    default = next((o for o in options if _is_default(o)), None)
    if sent is not None and sent is default:
        return None
    if default is None:
        jlcpcbs = "JLCPCB marks no default for this board"
    else:
        jlcpcbs = (
            f"JLCPCB's default for this board is {default.get('value')} h "
            f"({default.get('name')})"
        )
    if sent is None:
        return (
            f"PCB build time: the draft sent {hours} h, which JLCPCB does not "
            f"offer for this board; {jlcpcbs}. Choose the build time in the browser."
        )
    return (
        f"PCB build time: the draft sent {hours} h; {jlcpcbs}. "
        "Check the build time in the browser."
    )


def _bom_problems(
    lines: Sequence[Json], bom_parts: Mapping[str, str]
) -> list[BomProblem]:
    """The analysis lines that are not clean, in JLCPCB's order.

    A line is clean when JLCPCB matched, selected and has in stock the part
    the BOM gives it; every other line is a problem.
    """
    return [
        _problem(line, bom_parts) for line in lines if not _is_clean(line, bom_parts)
    ]


def _not_in_bom(
    placed: Sequence[str], bom_parts: Mapping[str, str], message: str
) -> BomProblem:
    """The CPL's designators the BOM does not list, which JLCPCB refuses.

    ``message`` is JLCPCB's, the detail when the files themselves agree.
    """
    missing = [name for name in placed if name not in bom_parts]
    detail = (
        "the CPL places these but the BOM does not list them, "
        "so JLCPCB will not assemble them"
        if missing
        else message
    )
    return BomProblem(
        problem="not in the BOM", designators=missing, part=None, detail=detail
    )


def _is_clean(line: Json, bom_parts: Mapping[str, str]) -> bool:
    return (
        line.get("matchStatus") == _MATCHED
        and line.get("selectStatus") == _SELECTED
        and line.get("stockStatus") == _IN_STOCK
        and line.get("shortStockNum") in (0, None)
        and _bom_numbers(line, bom_parts) == [line.get("componentCode")]
    )


def _problem(line: Json, bom_parts: Mapping[str, str]) -> BomProblem:
    code = line.get("componentCode")
    part = code if isinstance(code, str) else None
    match, select = line.get("matchStatus"), line.get("selectStatus")
    stock, short = line.get("stockStatus"), line.get("shortStockNum")
    bom = _bom_numbers(line, bom_parts)
    gives = "the BOM gives " + (", ".join(n for n in bom if n) or "no LCSC number")
    replaced = "" if bom == [part] else f" ({gives})"
    if (
        match not in (_MATCHED, _UNMATCHED)
        or select not in (_SELECTED, _UNSELECTED)
        or stock not in (_IN_STOCK, _NO_STOCK, None)
        or not (short is None or isinstance(short, int))
        or (match == _MATCHED and stock is None)
    ):
        kind = "unexpected status"
        detail = (
            "JLCPCB reports a status the CLI does not know: "
            f"matchStatus {match!r}, selectStatus {select!r}, "
            f"stockStatus {stock!r}, shortStockNum {short!r}"
        )
    elif match == _UNMATCHED:
        kind, detail = "unmatched", "JLCPCB matched no part to this BOM line"
    elif stock == _NO_STOCK or (isinstance(short, int) and short > 0):
        kind = "short of stock"
        short_by = isinstance(short, int) and short > 0
        amount = f"short by {short}" if short_by else "out of stock"
        detail = f"{part} is {amount}{replaced}; {_SHORTAGE_HINT}"
    elif select == _UNSELECTED:
        kind = "not selected"
        detail = f"JLCPCB matched {part} but did not select it{replaced}"
        tip = line.get("multipleBomRowTipMessage")
        if isinstance(tip, str) and tip.strip():
            detail += f": {tip.strip()}"
    else:
        kind, detail = "wrong part", f"JLCPCB selected {part}; {gives}"
    return BomProblem(
        problem=kind, designators=_designators(line), part=part, detail=detail
    )


def _designators(line: Json) -> list[str]:
    names: list[str] = []
    for side in ("topDesignators", "bottomDesignators"):
        text = line.get(side)
        if isinstance(text, str):
            names += [n.strip() for n in text.split(",") if n.strip()]
    return names


def _bom_numbers(line: Json, bom_parts: Mapping[str, str]) -> list[str]:
    """The distinct LCSC numbers the BOM gives a line's designators."""
    return sorted({bom_parts.get(name, "") for name in _designators(line)})
