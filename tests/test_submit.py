"""Tests for submitting a board up to JLCPCB's assembly draft."""

import copy
import hashlib
import json
import os
import re
import zipfile
from dataclasses import replace
from pathlib import Path
from typing import NamedTuple

import pytest
from click.testing import CliRunner, Result

from jlcpcb_cli import cli as cli_module
from jlcpcb_cli.core import form_options, submit, web_client
from jlcpcb_cli.core.project_config import ConfigError, load_project_config
from jlcpcb_cli.core.web_client import CART_HOST, JlcpcbAPIError, JlcpcbRefusedError

_CART_FIXTURES = Path(__file__).parent / "fixtures" / "cart"


def _fixture(name: str) -> dict:
    return json.loads((_CART_FIXTURES / f"{name}.json").read_text())


_TEMPLATES = (
    "pcb_goods_add_request.json",
    "bom_analyze_result_request.json",
    "assembly_price_request.json",
    "goods_costs_request.json",
)
# The spike's placeholders: names with a number, and the 9000xx ids.
_PLACEHOLDER = re.compile(r"^[A-Za-z]+-\d+$")


def _leaves(value):
    if isinstance(value, dict):
        for item in value.values():
            yield from _leaves(item)
    elif isinstance(value, list):
        for item in value:
            yield from _leaves(item)
    else:
        yield value


def _is_placeholder(value) -> bool:
    if isinstance(value, str):
        return bool(_PLACEHOLDER.match(value))
    return type(value) is int and 900000 <= value < 1000000


# Fields naming a JLCPCB account, which a fixture or template may hold only
# as null, "" or a placeholder.
_CUSTOMER_IDS = ("customerCode", "customerId", "userId", "updateUserId", "createUserId")


def _customer_ids(value) -> list[tuple[str, object]]:
    """The customer identifier fields at any depth, JSON text included, that
    hold a value other than null, "" or a placeholder."""
    if isinstance(value, str) and value.startswith(("{", "[")):
        try:
            value = json.loads(value)
        except ValueError:
            return []
    found: list[tuple[str, object]] = []
    if isinstance(value, dict):
        for key, item in value.items():
            if key in _CUSTOMER_IDS and item not in (None, "") and not (
                _is_placeholder(item)
            ):
                found.append((key, item))
            found += _customer_ids(item)
    elif isinstance(value, list):
        for item in value:
            found += _customer_ids(item)
    return found


class TestTemplates:
    @pytest.mark.parametrize("name", _TEMPLATES)
    def test_template_ships_without_placeholders(self, name):
        template = submit._template(name)

        assert template
        assert [v for v in _leaves(template) if _is_placeholder(v)] == []

    @pytest.mark.parametrize("name", _TEMPLATES)
    def test_template_holds_no_customer_identifier(self, name):
        assert _customer_ids(submit._template(name)) == []

    def test_draft_template_leaves_every_service_to_the_lists(self):
        template = submit._template("pcb_goods_add_request.json")

        assert template["orderServiceAddCartVos"] == []

    def test_draft_template_leaves_the_active_options_to_the_service_list(self):
        template = submit._template("pcb_goods_add_request.json")

        assert "advancedOptionsActive" not in template["pcbGoods"]

    def test_draft_template_leaves_the_quotes_values_to_the_quote(self):
        template = submit._template("pcb_goods_add_request.json")

        assert not {"orderType", "totalPrice"} & template["pcbGoods"].keys()
        assert [
            e for e in template["orderServiceAddCartVos"] if "serviceFee" in e
        ] == []


class TestFixtures:
    @pytest.mark.parametrize(
        "path", sorted(_CART_FIXTURES.glob("*.json")), ids=lambda path: path.name
    )
    def test_fixture_holds_no_customer_identifier(self, path):
        assert _customer_ids(json.loads(path.read_text())) == []

    def test_customer_identifier_is_reported(self):
        read_back = _fixture("pcb_goods_temp_info")
        read_back["data"]["smtGoodsCache"]["customerCode"] = "1234567A"

        assert _customer_ids(read_back) == [("customerCode", "1234567A")]

    def test_customer_identifier_in_json_text_is_reported(self):
        detection = _fixture("analysis_gerber_done")
        result = json.loads(detection["data"]["resultJson"])
        result["customerId"] = 1234567
        detection["data"]["resultJson"] = json.dumps(result)

        assert _customer_ids(detection) == [("customerId", 1234567)]


# The HALSPA BOM analysis: 107 lines, 3 unmatched, 1 out of stock, and 16
# matched lines JLCPCB left unselected.
_ANALYSIS = _fixture("bom_analyze_result")["data"]
# The HALSPA BOM gives U27 C84681; JLCPCB's analysis offers C7464026 for it.
_U27_BOM_PART = "C84681"


def _designators(line: dict) -> list[str]:
    text = f"{line['topDesignators']},{line['bottomDesignators']}"
    return [d for d in text.split(",") if d]


def _lines() -> list[dict]:
    return copy.deepcopy(_ANALYSIS["componentList"])


def _clean_lines() -> list[dict]:
    """The lines JLCPCB matched, selected and has in stock."""
    return [
        line
        for line in _lines()
        if (line["matchStatus"], line["selectStatus"], line["stockStatus"])
        == (1, 1, "inStock")
    ]


def _bom_parts(lines: list[dict]) -> dict[str, str]:
    """The LCSC numbers a BOM gives the lines' designators."""
    parts = {
        designator: line["componentCode"] or ""
        for line in lines
        for designator in _designators(line)
    }
    if "U27" in parts:
        parts["U27"] = _U27_BOM_PART
    return parts


def _line(lines: list[dict], designator: str) -> dict:
    return next(line for line in lines if designator in _designators(line))


def _problems(lines: list[dict], parts: dict[str, str] | None = None) -> list[dict]:
    return submit._bom_problems(lines, _bom_parts(lines) if parts is None else parts)


class TestBomProblems:
    def test_clean_lines_have_no_problem(self):
        assert _problems(_clean_lines()) == []

    def test_halspa_analysis_names_every_problem_line(self):
        problems = _problems(_lines())

        kinds = [p["problem"] for p in problems]
        assert kinds.count("unmatched") == 3
        assert kinds.count("short of stock") == 1
        assert kinds.count("not selected") == 16
        assert len(problems) == 20

    def test_cpl_designators_missing_from_the_bom_are_one_problem(self):
        parts = {"C2": "C53987", "C42": "C53987"}

        problem = submit._not_in_bom(["C2", "J99", "C42", "X1"], parts, "JLCPCB says")

        assert problem == {
            "problem": "not in the BOM",
            "designators": ["J99", "X1"],
            "part": None,
            "detail": "the CPL places these but the BOM does not list them, "
            "so JLCPCB will not assemble them",
        }

    def test_jlcpcbs_message_stands_in_when_the_files_agree(self):
        problem = submit._not_in_bom(["C2"], {"C2": "C53987"}, "JLCPCB says")

        assert problem["designators"] == []
        assert problem["detail"] == "JLCPCB says"

    def test_unmatched_line_names_its_designators(self):
        lines = _clean_lines() + [_line(_lines(), "TP1")]

        assert _problems(lines) == [
            {
                "problem": "unmatched",
                "designators": ["TP1"],
                "part": None,
                "detail": "JLCPCB matched no part to this BOM line",
            }
        ]

    def test_unselected_line_is_not_reported_as_unmatched(self):
        lines = _clean_lines()
        _line(lines, "C2")["selectStatus"] = 2

        problems = _problems(lines)

        assert [(p["problem"], p["designators"]) for p in problems] == [
            ("not selected", ["C2", "C42"])
        ]

    def test_jlcpcb_tip_on_an_unselected_line_is_passed_on(self):
        lines = _clean_lines() + [_line(_lines(), "C4")]

        (problem,) = _problems(lines)

        assert problem["problem"] == "not selected"
        assert "Multiple lines in the BOM have been matched to the same part" in (
            problem["detail"]
        )

    def test_out_of_stock_line_is_a_shortage_with_the_hint(self):
        lines = _clean_lines() + [_line(_lines(), "U27")]

        (problem,) = _problems(lines)

        assert problem["problem"] == "short of stock"
        assert problem["designators"] == ["U27"]
        assert problem["part"] == "C7464026"
        assert "short by 5" in problem["detail"]
        assert "Parts Manager" in problem["detail"]
        assert "replace the part" in problem["detail"]

    def test_shortage_names_the_bom_part_jlcpcb_replaced(self):
        lines = _clean_lines() + [_line(_lines(), "U27")]

        (problem,) = _problems(lines)

        assert _U27_BOM_PART in problem["detail"]

    def test_in_stock_line_short_by_some_units_is_a_shortage(self):
        lines = _clean_lines()
        _line(lines, "C2")["shortStockNum"] = 3

        (problem,) = _problems(lines)

        assert problem["problem"] == "short of stock"
        assert "short by 3" in problem["detail"]

    def test_selected_part_other_than_the_boms_is_a_wrong_part(self):
        lines = _clean_lines()
        parts = _bom_parts(lines)
        parts["C2"] = parts["C42"] = "C1525"

        (problem,) = _problems(lines, parts)

        assert problem == {
            "problem": "wrong part",
            "designators": ["C2", "C42"],
            "part": "C53987",
            "detail": "JLCPCB selected C53987; the BOM gives C1525",
        }

    def test_selected_part_for_a_bom_line_without_one_is_a_wrong_part(self):
        lines = _clean_lines()
        parts = _bom_parts(lines)
        parts["C2"] = parts["C42"] = ""

        (problem,) = _problems(lines, parts)

        assert problem["problem"] == "wrong part"
        assert "the BOM gives no LCSC number" in problem["detail"]

    @pytest.mark.parametrize(
        ("field", "value"),
        [("matchStatus", 2), ("selectStatus", 3), ("stockStatus", "lowStock")],
    )
    def test_status_never_observed_is_a_problem(self, field, value):
        lines = _clean_lines()
        _line(lines, "C2")[field] = value

        (problem,) = _problems(lines)

        assert problem["problem"] == "unexpected status"
        assert repr(value) in problem["detail"]

    def test_unselected_line_of_a_part_with_a_clean_line_is_reported(self):
        lines = _clean_lines()
        duplicate = _line(lines, "D234")
        duplicate.update(selectStatus=2, topDesignatorNum=0, bottomDesignatorNum=0)

        (problem,) = _problems(lines)

        assert problem["problem"] == "not selected"
        assert problem["designators"] == _designators(duplicate)

    def test_recorded_merged_rows_stay_clean(self):
        # JLCPCB merged the two BOM rows of C20617912: both lines stay
        # selected, and each carries the placements of both.
        merged = [x for x in _clean_lines() if x["componentCode"] == "C20617912"]
        counts = {(x["topDesignatorNum"], x["bottomDesignatorNum"]) for x in merged}

        assert len(merged) == 2
        assert counts == {(11, 96)}
        assert _problems(merged) == []

    def test_unselected_line_without_placements_is_reported(self):
        lines = _clean_lines() + [_line(_lines(), "J37")]

        (problem,) = _problems(lines)

        assert problem["problem"] == "not selected"
        assert problem["designators"] == ["J37", "J41"]


_CORE = "/overseas-core-platform"
_SESSION = f"{_CORE}/customer/customerInfo"
_UPLOAD_GERBER = f"{_CORE}/file/uploadGerber"
_DETECT = f"{_CORE}/order/analysisGerber"
_ADD = f"{_CORE}/newShoppingCart/temp/pcbGoods/add"
_UPLOAD_BOM_CPL = f"{_CORE}/bomCpl/upload/file"
_ANALYZE = f"{_CORE}/bomCpl/analyze/file"
_STATUS = f"{_CORE}/bomCpl/analyze/status"
_RESULT = f"{_CORE}/bomCpl/analyze/result"
_READ_BACK = f"{_CORE}/newShoppingCart/pcbGoods/temp/info"
_STOCK = f"{_CORE}/bomCpl/valid/component/stock"
_PRICE = f"{_CORE}/newShoppingCart/calculation"
_ORDER_LIMITS = f"{_CORE}/order/getOrderMaxDimensions"
_ASSEMBLY_MAX = f"{_CORE}/order/getOrderSmtMaxQty"
_THICKNESSES = f"{_CORE}/shoppingCart/queryStencilLayerPly"
_VIA_GATE = f"{_CORE}/order/getAdornBestrowOpenCustomer"
_STANDARD_GATE = f"{_CORE}/order/getSmtStandardOpenCustomer"
_BOTH_SIDES_GATE = f"{_CORE}/order/getSmtStandardDoubleOpenCustomer"
_CONFIRM_GATE = f"{_CORE}/order/getSmtConfirmFileOpenCustomer"
_STORAGE_GATE = f"{_CORE}/bomMatchRecordController/checkWhiteList/smt_fixture_storage"
_PERMISSIONS = f"{_CORE}/clientAuth/checkWhiteByCodeList"
_SERVER_CONFIG = "/overseas-basic-data/v1/config/getConfigValueList"
_ECONOMIC_LIST = f"{_CORE}/order/getSmtOrderConfig"
_COPPER_SIZE = f"{_CORE}/order/queryPcbConfigProcessLimit"
_PLATE_SIZE = f"{_CORE}/newShoppingCart/getPcbPlateSizeLimit"
_ORDER_LIMIT_CHECK = f"{_CORE}/shoppingCart/smtOrderLimitCheck"
_SERVICES = f"{_CORE}/shoppingCart/quereyOrderService"
_QUOTE = f"{_CORE}/shoppingCart/calculationGoodsCostsNew"
_UL_GATE = f"{_CORE}/order/queryPcbOrderServiceExtConfig"
_REPORT_GATE = f"{_CORE}/shoppingCart/checkInspectionReportWhiteUser"
_PLATE_BRAND_GATE = f"{_CORE}/shoppingCart/checkOrderPlateBrand"
_MATERIALS = f"{_CORE}/shoppingCart/orderPlateBrand"
_STACKUPS = f"{_CORE}/shoppingCart/getImpedanceTemplateSettings"
_ADVANCED_GATE = f"{_CORE}/bomMatchRecordController/checkWhiteList/smtPersonalList"
_ADVANCED_LIST = f"{_CORE}/shoppingCart/smtGood/getServiceNameList"
_RESTRICTION_KEY = "SYSTEM.open_common_set.pcb_temporary_restricted_1197098"
_CONFIRM_MONEY_KEY = "SYSTEM.sys_common_set.pcb_confirm_file_money"
_REPORT_MINIMUM_KEY = "SYSTEM.sys_common_set.inspection_report_support_min_num"
_TEST_RACK_SWITCH = "SYSTEM.open_common_set.pcb_testrack_switch"
_TEST_RACK_AREA = "SYSTEM.sys_common_set.pcb_testrack_area_config"
# The server config values the CLI reads, in the order efabb ra() asks for
# them (~27157-27170).
_SERVER_KEYS = [
    _CONFIRM_MONEY_KEY,
    _TEST_RACK_SWITCH,
    _TEST_RACK_AREA,
    _REPORT_MINIMUM_KEY,
    _RESTRICTION_KEY,
]

# A HALSPA run's calls up to the gerber upload: the session check, the
# service list and the PCBA advanced list with its whitelist, whose defaults
# the limits judge, then the limit calls the
# order form makes for HALSPA's options, the plate brand gate, Plugged vias
# and Standard PCBA on both sides among them, the material list, and the
# server config.
_BEFORE_UPLOAD = [
    _SESSION,
    _SERVICES,
    _ADVANCED_GATE,
    _ADVANCED_LIST,
    _ORDER_LIMITS,
    _ASSEMBLY_MAX,
    _THICKNESSES,
    _COPPER_SIZE,
    _PLATE_BRAND_GATE,
    _VIA_GATE,
    _STANDARD_GATE,
    _BOTH_SIDES_GATE,
    _STACKUPS,
    _MATERIALS,
    _SERVER_CONFIG,
]
# A HALSPA run's calls: those of the recorded browser submission, up to the
# draft and its price, with the limit calls before the upload and the
# order form's quote before the draft.
_RECORDED_FLOW = [
    *_BEFORE_UPLOAD,
    _UPLOAD_GERBER,
    _DETECT,
    _DETECT,
    _ORDER_LIMIT_CHECK,
    _QUOTE,
    _ADD,
    _UPLOAD_BOM_CPL,
    _UPLOAD_BOM_CPL,
    _ANALYZE,
    _STATUS,
    _STATUS,
    _STATUS,
    _RESULT,
    _READ_BACK,
    _STOCK,
    _PRICE,
]
_FORBIDDEN = (
    "addCart",
    "checkout",
    "pay",
    "updateJsonMergeFile",
    "uploadPatchImgFile",
    "createJsonMergeFile",
    "generatePatchMapV2",
)

# The identifiers the fixtures chain.
_FILE_ID = "fileId-2"
_GOODS_ID = "pcbGoodsAccessId-1"
_BOM_NO = "bomFileNo-1"
_CPL_NO = "coordinateFileNo-1"
_TASK_ID = 900051
# The sanitised read-back has no customer code.
_CUSTOMER_CODE = "customerCode-test"
_DRAFT_URL = "https://cart.jlcpcb.com/smt-order/?pcbFileNo=fileId-2"

_CONFIG = """\
[board]
kicad_pcb = "HALSPA.kicad_pcb"

[files]
gerbers = "assembly-panel/gerbers.zip"
bom = "assembly-panel/bom.csv"
cpl = "assembly-panel/pos.csv"

[pcb]
layers = 4
base_material = "FR-4"
thickness = 1.6
quantity = 5
product_type = "Industrial/Consumer electronics"
different_design = 1
delivery_format = "Single PCB"
color = "Green"
silkscreen = "White"
surface_finish = "HASL(with lead)"
outer_copper_weight = 1
inner_copper_weight = 0.5
via_covering = "Plugged"
mark_on_pcb = "Remove Mark"
castellated_holes = false
specify_stackup = false
material_type = "FR4 TG135"
gold_fingers = false
via_plating_method = "Not Specified"
min_via_hole = "0.3mm/(0.4/0.45mm)"
board_outline_tolerance = "±0.2mm(Regular)"
press_fit_holes = "No"
edge_plating = false
ul_marking = "No"
silkscreen_technology = "Ink-jet Printing Silkscreen"

[pcba]
type = "Standard"
side = "Both Sides"
quantity = 5
fiducials = "Added by Customer"
confirm_parts_placement = false
solder_paste = "High temp."
conformal_coating = "No"
special_stencil = "No"
depanel = false
"""
# The services HALSPA's config leaves out, at the form's defaults; the
# report gives a list option's value as a list.
_SERVICE_DEFAULTS = {
    "pcb.confirm_production_file": False,
    "pcb.kelvin_test": False,
    "pcb.paper_between_pcbs": False,
    "pcb.appearance_quality": "IPC Class 2 Standard",
    "pcb.package_box": "With JLCPCB logo",
    "pcb.inspection_report": [],
}
# The PCBA advanced options HALSPA's config leaves out, at their defaults:
# those of the advanced list for Standard PCBA, and the empty assembly remark.
_ADVANCED_DEFAULTS = {
    "pcba.bake_components": False,
    "pcba.photo_confirmation": False,
    "pcba.board_cleaning": "No",
    "pcba.packaging": "Antistatic bubble film",
    "pcba.flying_probe_test": "No",
    "pcba.nitrogen_reflow": "No",
    "pcba.function_test": False,
    "pcba.remark": "",
}
_CPL = (
    "Designator,Mid X,Mid Y,Layer,Rotation\r\n"
    "C2,223.64,-21.10,B,270.00\r\n"
    "D170,213.50,-62.85,T,270.00\r\n"
)


def _bom_csv(lines: list[dict]) -> str:
    rows = ["Comment,Designator,Footprint,LCSC"]
    parts = _bom_parts(lines)
    for line in lines:
        names = _designators(line)
        rows.append(f'part,"{",".join(names)}",footprint,{parts[names[0]]}')
    return "\r\n".join(rows) + "\r\n"


def _copper(layers: int) -> list[str]:
    """HALSPA's copper gerbers at a layer count, L1 first, as KiCad names
    them and gerber detection lists them in the fixture."""
    inner = [f"HALSPA-panel-inner{n}.g{n}" for n in range(1, layers - 1)]
    return ["HALSPA-panel-CuTop.gtl", *inner, "HALSPA-panel-CuBottom.gbl"]


def _write_gerbers(path: Path, layers: int) -> None:
    """KiKit's gerber zip: the copper gerbers and KiCad's job file, which
    gives each its layer."""
    names = _copper(layers)
    sides = ["Top", *["Inr"] * (layers - 2), "Bot"]
    job = {
        "FilesAttributes": [
            {"Path": name, "FileFunction": f"Copper,L{n},{side}"}
            for n, (name, side) in enumerate(zip(names, sides, strict=True), 1)
        ]
    }
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("gerber/HALSPA-panel.gbrjob", json.dumps(job))
        for name in names:
            archive.writestr(f"gerber/{name}", "G04 gerber*\n")


def _project(root: Path, lines: list[dict], cpl: str = _CPL):
    """A HALSPA-like project whose BOM gives the lines' parts."""
    (root / "HALSPA.kicad_pcb").write_text("(kicad_pcb)\n")
    out = root / "assembly-panel"
    out.mkdir()
    _write_gerbers(out / "gerbers.zip", 4)
    (out / "bom.csv").write_text(_bom_csv(lines))
    (out / "pos.csv").write_text(cpl)
    (root / "jlcpcb.toml").write_text(_CONFIG)
    return load_project_config(root / "jlcpcb.toml")


def _clean_analysis() -> dict:
    lines = _clean_lines()
    result = _fixture("bom_analyze_result")
    result["data"].update(
        bomTotal=len(lines),
        confirmedNum=len(lines),
        shortageNum=0,
        noneMatchNum=0,
        componentList=lines,
    )
    return result


def _responses(analysis: dict) -> dict:
    read_back = _fixture("pcb_goods_temp_info")
    read_back["data"]["pcbGoods"]["customerCode"] = _CUSTOMER_CODE
    return {
        _SESSION: _fixture("customer_info_ok"),
        _UPLOAD_GERBER: _fixture("upload_gerber"),
        _DETECT: [
            _fixture("analysis_gerber_running"),
            _fixture("analysis_gerber_done"),
        ],
        _ADD: _fixture("pcb_goods_add"),
        f"{_UPLOAD_BOM_CPL}?bom": _fixture("bom_upload_bom"),
        f"{_UPLOAD_BOM_CPL}?coordinate": _fixture("bom_upload_cpl"),
        _ANALYZE: _fixture("bom_analyze_file"),
        _STATUS: [
            _fixture("bom_analyze_status_state1"),
            _fixture("bom_analyze_status_state2"),
            _fixture("bom_analyze_status_state4"),
        ],
        _RESULT: analysis,
        _READ_BACK: read_back,
        _STOCK: _fixture("component_stock"),
        _PRICE: _fixture("assembly_price"),
        _ORDER_LIMITS: _fixture("order_max_dimensions"),
        _ASSEMBLY_MAX: _fixture("order_smt_max_qty"),
        _THICKNESSES: _fixture("stencil_layer_ply"),
        _VIA_GATE: _fixture("gate_via_covering"),
        _STANDARD_GATE: _fixture("gate_standard_pcba"),
        _BOTH_SIDES_GATE: _fixture("gate_both_sides"),
        _CONFIRM_GATE: _fixture("gate_confirm_placement"),
        _STORAGE_GATE: _fixture("gate_storage"),
        _PERMISSIONS: _fixture("permissions"),
        _UL_GATE: _fixture("service_ext_config"),
        _REPORT_GATE: _fixture("gate_inspection_report"),
        _PLATE_BRAND_GATE: _fixture("gate_plate_brand"),
        _MATERIALS: _fixture("plate_brands"),
        _STACKUPS: _fixture("stackups"),
        _SERVER_CONFIG: _fixture("server_config"),
        _ECONOMIC_LIST: _fixture("smt_order_config"),
        _COPPER_SIZE: _fixture("copper_size_limits"),
        _PLATE_SIZE: [
            _fixture("plate_size_limit_standard"),
            _fixture("plate_size_limit_economic"),
        ],
        _ORDER_LIMIT_CHECK: _fixture("smt_order_limit_check"),
        _SERVICES: _fixture("order_services"),
        _QUOTE: _fixture("goods_costs"),
        _ADVANCED_GATE: _fixture("gate_smt_personal"),
        _ADVANCED_LIST: _fixture("smt_advanced_list"),
    }


class Call(NamedTuple):
    method: str
    path: str
    body: dict
    host: str


class FakeClient:
    """Records calls and replays canned responses keyed by path.

    A list answers successive calls in order and an exception is raised.
    BOM and CPL uploads share a path, so they are keyed by path and fileType.
    """

    def __init__(self, responses: dict):
        self.responses = responses
        self.calls: list[Call] = []

    def _answer(self, call: Call, key: str) -> dict:
        self.calls.append(call)
        answer = self.responses[key]
        if isinstance(answer, list):
            answer = answer.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return copy.deepcopy(answer)

    def api_get(self, path, params=None, *, host="jlcpcb.com"):
        return self._answer(Call("GET", path, dict(params or {}), host), path)

    def api_post(self, path, data, *, host="jlcpcb.com"):
        return self._answer(Call("POST", path, copy.deepcopy(data), host), path)

    def api_post_form(self, path, fields, *, host="jlcpcb.com"):
        return self._answer(Call("FORM", path, dict(fields), host), path)

    def api_upload(
        self, path, *, file_field, file, fields, params=None, host="jlcpcb.com"
    ):
        body = {
            "file_field": file_field,
            "file": file,
            "fields": dict(fields),
            "params": params,
        }
        key = f"{path}?{params['fileType']}" if params else path
        return self._answer(Call("UPLOAD", path, body, host), key)

    def paths(self) -> list[str]:
        return [call.path for call in self.calls]

    def bodies(self, path: str) -> list[dict]:
        return [call.body for call in self.calls if call.path == path]


class _FakeClock:
    """Stands in for the time module: sleeping advances the clock."""

    def __init__(self):
        self.now = 1000.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


@pytest.fixture(autouse=True)
def clock(monkeypatch) -> _FakeClock:
    fake = _FakeClock()
    monkeypatch.setattr(web_client, "time", fake)
    return fake


def _clean_run(tmp_path: Path):
    return FakeClient(_responses(_clean_analysis())), _project(tmp_path, _clean_lines())


def _materials(client: FakeClient) -> list[dict]:
    return client.responses[_MATERIALS]["data"]


def _material(client: FakeClient, label: str) -> dict:
    (entry,) = [e for e in _materials(client) if e["showTagValue"] == label]
    return entry


def _materials_for(client: FakeClient, layers: int) -> None:
    """Have the material list answer for boards of ``layers``, as JLCPCB
    lists materials for the layer count asked for."""
    for entry in _materials(client):
        entry["stencilLayer"] = str(layers)


def _on_tg155(client: FakeClient) -> None:
    """Have JLCPCB store FR4 TG155, which a min via other than 0.3 mm
    needs."""
    client.responses[_READ_BACK]["data"]["pcbGoods"]["showTagValue"] = "FR4 TG155"
    _store(client, "FT155", "FR-4 TG155")


def _submit_error(client: FakeClient, config) -> submit.SubmitError:
    with pytest.raises(submit.SubmitError) as raised:
        submit.submit(client, config)
    return raised.value


def _board_run(tmp_path: Path, layers: int, config_text: str, **stored):
    """A clean run of another board: its config, layer count and stored fields."""
    client, config = _clean_run(tmp_path)
    config.path.write_text(config_text)
    _write_gerbers(config.gerbers.path, layers)
    _materials_for(client, layers)
    detection = _fixture("analysis_gerber_done")
    detection["data"]["stencilLayer"] = str(layers)
    # The fixture lists HALSPA's gerbers, 4 copper layers among them.
    listed = detection["data"]["gerberFileNameList"]
    listed += [
        name for name in (f"gerber\\{c}" for c in _copper(layers)) if name not in listed
    ]
    client.responses[_DETECT] = [detection]
    client.responses[_READ_BACK]["data"]["pcbGoods"].update(
        stencilLayer=layers, **stored
    )
    # JLCPCB stores the services the form sends a board of this many layers.
    unsent = {
        "BKDG": layers < 4,
        "VAPG": layers not in (2, 4),
        **dict.fromkeys(("MVHC", "BOT", "4WKT", "CKHE"), layers == 1),
    }
    for code in (code for code, left_out in unsent.items() if left_out):
        _store(client, code)
    return client, load_project_config(config.path)


class TestCleanRun:
    def test_ends_at_a_ready_draft_with_the_report(self, tmp_path):
        client, config = _clean_run(tmp_path)

        result = submit.submit(client, config)

        report = result.report
        assert result.ready
        assert (result.draft_url, result.bom_problems) == (_DRAFT_URL, 0)
        assert report["draftUrl"] == _DRAFT_URL
        assert report["detected"] == {"layers": 4, "lengthMm": 255.3, "widthMm": 194.34}
        assert report["bom"] == {
            "lines": 87,
            "confirmed": 87,
            "shortage": 0,
            "unmatched": 0,
            "problems": [],
        }
        assert report["price"] == {
            "pcb": 210.0,
            "assembly": 230.0,
            "total": 240.0,
            "currency": "USD",
            "pcbBuildTimeHours": 72,
            "pcbBuildTimes": [
                {
                    "hours": 72,
                    "label": "3-4 days",
                    "checked": True,
                    "price": 0,
                    "expedited": False,
                },
                {
                    "hours": 70,
                    "label": "3 days",
                    "checked": False,
                    "price": 0,
                    "expedited": False,
                },
                {
                    "hours": 48,
                    "label": "2-3 days",
                    "checked": False,
                    "price": 0,
                    "expedited": True,
                },
            ],
            "assemblyBuildTimes": [
                {"hours": 120, "label": "5 - 6 days", "expeditedFee": 0.0},
                {"hours": 96, "label": "4 - 5 days", "expeditedFee": 300.0},
                {"hours": 72, "label": "3 - 4 days", "expeditedFee": 310.0},
            ],
        }
        assert report["warnings"] == [_SEQUENCE_UNCHECKED]
        assert json.loads(json.dumps(report)) == report

    def test_report_gives_the_options_jlcpcb_stored(self, tmp_path):
        client, config = _clean_run(tmp_path)

        stored = submit.submit(client, config).report["storedOptions"]

        assert stored["pcb.color"] == {"pcbGoods.adornColor": "Green"}
        assert stored["pcb.product_type"] == {"pcbGoods.orderProductType": 1}
        assert stored["pcb.different_design"] == {"pcbGoods.stencilNumber": 1}
        assert stored["pcb.via_covering"] == {
            "pcbGoods.adornBestrow": "\u8fc7\u5b54\u585e\u6cb9"
        }
        assert stored["pcba.quantity"] == {
            "smtGoodsCache.patchType": "all",
            "smtGoodsCache.allPatchNum": 5,
        }
        # The options left to the PCBA advanced list's defaults among them.
        assert set(stored) == set(config.options) | set(_ADVANCED_DEFAULTS)

    def test_report_gives_the_options_that_took_the_forms_default(self, tmp_path):
        client, config = _clean_run(tmp_path)

        report = submit.submit(client, config).report

        assert report["defaultedOptions"] == {
            "pcb.electrical_test": "Flying Probe Fully Test",
            **_SERVICE_DEFAULTS,
            "pcb.remark": "",
            "pcba.stencil_storage": False,
            "pcba.fixture_storage": False,
            **_ADVANCED_DEFAULTS,
        }
        (form,) = client.bodies(_ADD)
        goods = form["pcbGoods"]
        assert (goods["flyingTest"], goods["testProduct"]) == (2, 2)
        assert report["storedOptions"]["pcb.electrical_test"] == {
            "pcbGoods.testProduct": "2"
        }
        assert (goods["remark"], goods["orderRemark"]) == ("", "")
        assert report["storedOptions"]["pcb.remark"] == {"pcbGoods.orderRemark": ""}
        assert report["storedOptions"]["pcba.stencil_storage"] == {
            "smtGoodsCache.steelBackOrderFlag": False
        }
        assert report["storedOptions"]["pcba.fixture_storage"] == {
            "smtGoodsCache.fixtureBackOrderFlag": False
        }

    def test_report_does_not_give_an_option_the_config_states(self, tmp_path):
        client, config = _clean_run(tmp_path)
        config.path.write_text(
            _CONFIG.replace(
                "gold_fingers = false\n",
                'gold_fingers = false\nelectrical_test = "Flying Probe Fully Test"\n',
            )
        )

        report = submit.submit(client, load_project_config(config.path)).report

        assert "pcb.electrical_test" not in report["defaultedOptions"]
        assert report["storedOptions"]["pcb.electrical_test"] == {
            "pcbGoods.testProduct": "2"
        }

    def test_values_other_than_the_templates_reach_draft_and_read_back(
        self, tmp_path
    ):
        client, config = _clean_run(tmp_path)
        config.path.write_text(
            _CONFIG.replace(
                '"Industrial/Consumer electronics"', '"Medical"\nkelvin_test = true'
            )
            .replace('"FR4 TG135"', '"FR4 TG155"')
            .replace(
                'different_design = 1\ndelivery_format = "Single PCB"\n',
                'different_design = 2\ndelivery_format = "Panel by Customer"\n'
                "panel_columns = 1\npanel_rows = 1\nx_out = \"Accept\"\n",
            )
            .replace('"HASL(with lead)"', '"ENIG"\ngold_thickness = \'2 U"\'')
            .replace(
                "gold_fingers = false\n",
                'gold_fingers = false\nelectrical_test = "E-Test Fixture"\n'
                'remark = "Two designs"\n',
            )
            .replace(
                "confirm_parts_placement = false\n",
                "confirm_parts_placement = true\n"
                "parts_placement_auto_confirm = false\n"
                "stencil_storage = true\nfixture_storage = true\n",
            )
        )
        data = client.responses[_READ_BACK]["data"]
        data["pcbGoods"].update(
            orderProductType=3,
            showTagValue="FR4 TG155",
            stencilNumber=2,
            customerSestencilType=2,
            adornPut="ENIG-RoHS",
            goldThickness=2.0,
            testProduct="6",
            orderRemark="Two designs",
        )
        data["smtGoodsCache"].update(
            confirmFile=True,
            autoConfirmDfmFlag=False,
            steelBackOrderFlag=True,
            fixtureBackOrderFlag=True,
        )
        _store(client, "OU_BO", "Accept")
        _store(client, "4WKT", "Yes")
        _store(client, "FT155", "FR-4 TG155")
        # E-Test Fixture needs a batch order above the test rack area.
        _test_rack(client)
        _quoted(client, "batch")

        result = submit.submit(client, load_project_config(config.path))

        (form,) = client.bodies(_ADD)
        goods = form["pcbGoods"]
        assert {
            k: goods[k]
            for k in (
                "orderProductType",
                "stencilNumber",
                "inputStencilNumber",
                "goldThickness",
                "impedanceFlag",
                "flyingTest",
                "testProduct",
                "remark",
                "orderRemark",
                "autoConfirmDfmFlag",
                "steelBackOrderFlag",
                "fixtureBackOrderFlag",
            )
        } == {
            "orderProductType": 3,
            "stencilNumber": 2,
            "inputStencilNumber": None,
            "goldThickness": 2,
            "impedanceFlag": "no",
            "flyingTest": 6,
            "testProduct": 6,
            "remark": "Two designs",
            "orderRemark": "Two designs",
            "autoConfirmDfmFlag": False,
            "steelBackOrderFlag": True,
            "fixtureBackOrderFlag": True,
        }
        stored = result.report["storedOptions"]
        assert {
            key: stored[key]
            for key in (
                "pcb.product_type",
                "pcb.different_design",
                "pcb.gold_thickness",
                "pcb.specify_stackup",
                "pcb.electrical_test",
                "pcb.remark",
                "pcba.parts_placement_auto_confirm",
                "pcba.stencil_storage",
                "pcba.fixture_storage",
            )
        } == {
            "pcb.product_type": {"pcbGoods.orderProductType": 3},
            "pcb.different_design": {"pcbGoods.stencilNumber": 2},
            "pcb.gold_thickness": {"pcbGoods.goldThickness": 2.0},
            "pcb.specify_stackup": {
                "pcbGoods.impedanceFlag": "no",
                "pcbGoods.impedanceTemplateCode": None,
            },
            "pcb.electrical_test": {"pcbGoods.testProduct": "6"},
            "pcb.remark": {"pcbGoods.orderRemark": "Two designs"},
            "pcba.parts_placement_auto_confirm": {
                "smtGoodsCache.autoConfirmDfmFlag": False
            },
            "pcba.stencil_storage": {"smtGoodsCache.steelBackOrderFlag": True},
            "pcba.fixture_storage": {"smtGoodsCache.fixtureBackOrderFlag": True},
        }
        assert result.report["defaultedOptions"] == {
            **{
                key: value
                for key, value in _SERVICE_DEFAULTS.items()
                if key != "pcb.kelvin_test"
            },
            **_ADVANCED_DEFAULTS,
        }
        assert result.report["warnings"] == [_SEQUENCE_UNCHECKED]
        assert result.ready

    def test_report_describes_the_config_and_its_files(self, tmp_path):
        client, config = _clean_run(tmp_path)
        bom = config.bom.path

        report = submit.submit(client, config).report

        assert report["config"] == str(tmp_path / "jlcpcb.toml")
        assert report["board"] == str(tmp_path / "HALSPA.kicad_pcb")
        assert report["files"]["bom"] == {
            "path": str(bom),
            "size": bom.stat().st_size,
            "modified": config.bom.modified,
            "sha256": hashlib.sha256(bom.read_bytes()).hexdigest(),
        }
        assert set(report["files"]) == {"gerbers", "bom", "cpl"}

    def test_config_warnings_go_to_the_report(self, tmp_path):
        client, config = _clean_run(tmp_path)
        board = tmp_path / "HALSPA.kicad_pcb"
        later = config.bom.path.stat().st_mtime + 60
        os.utime(board, (later, later))
        config = load_project_config(tmp_path / "jlcpcb.toml")

        report = submit.submit(client, config).report

        assert config.warnings
        assert set(config.warnings) <= set(report["warnings"])

    def test_calls_follow_the_recorded_flow_on_the_cart_host(self, tmp_path):
        client, config = _clean_run(tmp_path)

        submit.submit(client, config)

        assert client.paths() == _RECORDED_FLOW
        assert {call.host for call in client.calls} == {CART_HOST}

    def test_gets_carry_a_millisecond_timestamp(self, tmp_path):
        client, config = _clean_run(tmp_path)

        submit.submit(client, config)

        gets = [call.body for call in client.calls if call.method == "GET"]
        assert gets
        assert all(re.fullmatch(r"\d{13}", params["_t"]) for params in gets)

    def test_each_call_sends_the_identifiers_the_previous_returned(self, tmp_path):
        client, config = _clean_run(tmp_path)

        submit.submit(client, config)

        assert client.bodies(_DETECT) == [
            {"fileId": _FILE_ID, "calculationCostsType": "1"}
        ] * 2
        (form,) = client.bodies(_ADD)
        assert form["pcbGoods"]["fileAccessId"] == _FILE_ID
        assert client.bodies(_ANALYZE) == [
            {
                "pcbGoodsAccessId": _GOODS_ID,
                "bomFileNo": _BOM_NO,
                "coordinateFileNo": _CPL_NO,
            }
        ]
        assert [params["bomFileNo"] for params in client.bodies(_STATUS)] == [
            _BOM_NO
        ] * 3
        (result,) = client.bodies(_RESULT)
        assert result["fileAccessId"] == _FILE_ID
        smt = result["smtGoodsParam"]
        assert (smt["bomFileNo"], smt["coordinateFileNo"]) == (_BOM_NO, _CPL_NO)
        assert smt["bomParsingTaskId"] == _TASK_ID
        assert client.bodies(_READ_BACK)[0]["fileAccessId"] == _FILE_ID
        assert client.bodies(_STOCK)[0]["customerCode"] == _CUSTOMER_CODE
        (price,) = client.bodies(_PRICE)
        assert price["pcbGoodsRequest"] == {"pcbGoodsAccessId": _GOODS_ID}
        smt = price["smtGoodRequest"]
        assert smt["bomFileNo"] == smt["bomSmtFileUuid"] == _BOM_NO
        assert smt["coordinateFileNo"] == _CPL_NO

    def test_uploads_send_the_configured_files(self, tmp_path):
        client, config = _clean_run(tmp_path)

        submit.submit(client, config)

        uploads = [call.body for call in client.calls if call.method == "UPLOAD"]
        assert uploads == [
            {
                "file_field": "gerberFile",
                "file": config.gerbers.path,
                "fields": {"calculationCostsType": "1"},
                "params": None,
            },
            {
                "file_field": "bomCplFile",
                "file": config.bom.path,
                "fields": {"multiSheetCheckFlag": "true"},
                "params": {"fileType": "bom"},
            },
            {
                "file_field": "bomCplFile",
                "file": config.cpl.path,
                "fields": {"multiSheetCheckFlag": "true"},
                "params": {"fileType": "coordinate"},
            },
        ]

    def test_draft_is_added_once(self, tmp_path):
        client, config = _clean_run(tmp_path)

        submit.submit(client, config)

        assert client.paths().count(_ADD) == 1

    def test_polling_waits_two_seconds_between_calls(self, tmp_path, clock):
        client, config = _clean_run(tmp_path)

        submit.submit(client, config)

        assert clock.sleeps == [2, 2, 2]

    def test_no_cart_checkout_or_placement_endpoint_is_called(self, tmp_path):
        client, config = _clean_run(tmp_path)

        submit.submit(client, config)

        assert not [p for p in client.paths() for word in _FORBIDDEN if word in p]

    def test_reports_each_step_as_it_starts(self, tmp_path):
        client, config = _clean_run(tmp_path)
        steps: list[tuple[str, int]] = []

        submit.submit(
            client, config, progress=lambda step: steps.append((step, len(client.calls)))
        )

        before = len(_BEFORE_UPLOAD)
        assert steps == [
            ("Checking the session", 0),
            ("Checking the order against JLCPCB's limits", 1),
            ("Uploading gerbers", before),
            ("Waiting for gerber detection", before + 1),
            ("Checking the board against JLCPCB's limits", before + 3),
            ("Quoting the order", before + 4),
            (f"Making the assembly draft at {_DRAFT_URL}", before + 5),
            ("Draft made", before + 6),
            ("Uploading the BOM", before + 6),
            ("Uploading the CPL", before + 7),
            ("Waiting for BOM matching", before + 8),
            ("Reading back the stored options", before + 13),
            ("Checking the BOM", before + 14),
            ("Checking stock", before + 14),
            ("Getting the price", before + 15),
        ]


class TestDraftForm:
    def _form(self, tmp_path, detection=None) -> dict:
        client, config = _clean_run(tmp_path)
        if detection is not None:
            client.responses[_DETECT] = [detection]
        submit.submit(client, config)
        (form,) = client.bodies(_ADD)
        return form

    def test_carries_the_gerber_upload(self, tmp_path):
        upload = _fixture("upload_gerber")["data"]

        goods = self._form(tmp_path)["pcbGoods"]

        assert goods["fileMsg"] == upload
        assert goods["fileAccessId"] == _FILE_ID
        assert goods["uploadGerberFileId"] == _FILE_ID
        assert goods["fileUrl"] == _FILE_ID
        assert goods["fileName"] == "gerbers.zip"

    def test_carries_the_gerber_detection(self, tmp_path):
        detection = _fixture("analysis_gerber_done")["data"]

        goods = self._form(tmp_path)["pcbGoods"]

        message = goods["pcbMsg"]
        assert {k: message[k] for k in detection if k != "resultJson"} == {
            k: v for k, v in detection.items() if k != "resultJson"
        }
        assert message["resultJson"] == json.loads(detection["resultJson"])
        assert goods["gerberList"] == detection["gerberFileNameList"]
        assert goods["colorListArr"] == detection["colorList"]
        assert goods["technologyDiscernNum"] == detection["technologyDiscernRecordNum"]
        assert goods["stencilLength"] == goods["stencilLengthInch"] == 255.3
        assert goods["stencilWidth"] == goods["stencilWidthInch"] == 194.34

    def test_result_json_loses_the_customer_fields(self, tmp_path):
        detection = _fixture("analysis_gerber_done")
        parsed = json.loads(detection["data"]["resultJson"])
        parsed.update(customerId=12345, customerCode="customer-1")
        detection["data"]["resultJson"] = json.dumps(parsed)

        result_json = self._form(tmp_path, detection)["pcbGoods"]["pcbMsg"][
            "resultJson"
        ]

        assert "customerId" not in result_json
        assert "customerCode" not in result_json
        assert result_json["gerberFileId"] == parsed["gerberFileId"]

    def test_message_fields_detection_lacks_keep_the_templates(self, tmp_path):
        template = submit._template("pcb_goods_add_request.json")["pcbGoods"]

        message = self._form(tmp_path)["pcbGoods"]["pcbMsg"]

        assert message["colorEdaVersionCheckFlag"] == (
            template["pcbMsg"]["colorEdaVersionCheckFlag"]
        )
        assert set(message) == set(template["pcbMsg"])

    def test_takes_the_config_options_over_the_template(self, tmp_path):
        client, config = _clean_run(tmp_path)

        submit.submit(client, config)

        (form,) = client.bodies(_ADD)
        for section in ("pcbGoods", "smtGoodsParam"):
            fields = config.payload[section]
            assert {k: form[section][k] for k in fields} == fields

    def test_board_below_four_layers_sends_no_inner_copper(self, tmp_path):
        # The template holds 0.5, which temp/pcbGoods/add refuses below 4
        # layers; JLCPCB stores the null the form sends.
        client, config = _clean_run(tmp_path)
        config.path.write_text(
            _CONFIG.replace("layers = 4", "layers = 2")
            .replace("inner_copper_weight = 0.5\n", "")
            .replace("specify_stackup = false\n", "")
            .replace('press_fit_holes = "No"\n', "")
        )
        detection = _fixture("analysis_gerber_done")
        detection["data"]["stencilLayer"] = "2"
        client.responses[_DETECT] = [detection]
        _materials_for(client, 2)
        stored = client.responses[_READ_BACK]["data"]["pcbGoods"]
        stored.update(stencilLayer=2, insideCuprumThickness=None)

        result = submit.submit(client, load_project_config(config.path))

        (form,) = client.bodies(_ADD)
        assert form["pcbGoods"]["insideCuprumThickness"] is None
        assert result.ready

    def test_sends_the_remark_to_both_fields(self, tmp_path):
        client, config = _clean_run(tmp_path)
        remark = "Panel of 2 \N{LATIN SMALL LETTER A WITH DIAERESIS}"
        config.path.write_text(
            _CONFIG.replace(
                "gold_fingers = false\n", f'gold_fingers = false\nremark = "{remark}"\n'
            )
        )
        client.responses[_READ_BACK]["data"]["pcbGoods"]["orderRemark"] = remark

        result = submit.submit(client, load_project_config(config.path))

        (form,) = client.bodies(_ADD)
        assert (form["pcbGoods"]["remark"], form["pcbGoods"]["orderRemark"]) == (
            remark,
            remark,
        )
        assert result.report["storedOptions"]["pcb.remark"] == {
            "pcbGoods.orderRemark": remark
        }
        assert "pcb.remark" not in result.report["defaultedOptions"]

    def test_keeps_the_forms_default_build_time(self, tmp_path):
        goods = self._form(tmp_path)["pcbGoods"]

        assert goods["achieveDate"] == 72
        assert goods["orderAchieveDateNum"] == "4E0FE932-940A-4CB4-B805-7829779467FC"

    def test_sends_only_the_runs_identifiers(self, tmp_path):
        detection = _fixture("analysis_gerber_done")["data"]
        run_values = {
            *_leaves(_fixture("upload_gerber")["data"]),
            *_leaves(detection),
            *_leaves(json.loads(detection["resultJson"])),
        }

        form = self._form(tmp_path)

        assert [
            v for v in _leaves(form) if _is_placeholder(v) and v not in run_values
        ] == []


# Gerber detection's names of HALSPA's copper files, L1 first.
_HALSPA_SEQUENCE = [
    "gerber\\HALSPA-panel-CuTop.gtl",
    "gerber\\HALSPA-panel-inner1.g1",
    "gerber\\HALSPA-panel-inner2.g2",
    "gerber\\HALSPA-panel-CuBottom.gbl",
]


_SEQUENCE_UNCHECKED = (
    "pcbGoods.laminationLevels: JLCPCB returns the layer sequence in no read, "
    "so the sequence sent could not be checked"
)


def _naming_the_sequence(warnings: list[str]) -> list[str]:
    return [w for w in warnings if "laminationLevels" in w or "layer sequence" in w]


def _detection_listing(client: FakeClient, names: object) -> None:
    detection = _fixture("analysis_gerber_done")
    detection["data"]["gerberFileNameList"] = names
    client.responses[_DETECT] = [detection]


class TestLayerSequence:
    def test_halspa_sends_detections_copper_names_in_layer_order(self, tmp_path):
        client, config = _clean_run(tmp_path)

        result = submit.submit(client, config)

        (form,) = client.bodies(_ADD)
        assert form["pcbGoods"]["laminationLevels"] == _HALSPA_SEQUENCE
        assert result.report["layerSequence"] == _HALSPA_SEQUENCE

    def test_six_layers_send_six_names_in_layer_order(self, tmp_path):
        client, config = _board_run(
            tmp_path,
            6,
            _SIX_LAYERS,
            adornPut="ENIG-RoHS",
            adornBestrow="过孔开窗",
            goldThickness=2.0,
        )

        result = submit.submit(client, config)

        (form,) = client.bodies(_ADD)
        assert form["pcbGoods"]["laminationLevels"] == [
            "gerber\\HALSPA-panel-CuTop.gtl",
            "gerber\\HALSPA-panel-inner1.g1",
            "gerber\\HALSPA-panel-inner2.g2",
            "gerber\\HALSPA-panel-inner3.g3",
            "gerber\\HALSPA-panel-inner4.g4",
            "gerber\\HALSPA-panel-CuBottom.gbl",
        ]
        assert result.ready

    def test_two_layers_send_no_layer_sequence(self, tmp_path):
        client, config = _board_run(
            tmp_path, 2, _TWO_LAYERS, insideCuprumThickness=None
        )

        result = submit.submit(client, config)

        (form,) = client.bodies(_ADD)
        assert form["pcbGoods"]["laminationLevels"] == []
        assert "layerSequence" not in result.report
        assert _naming_the_sequence(result.report["warnings"]) == []
        assert result.ready

    def test_copper_file_detection_does_not_list_stops_before_the_draft(
        self, tmp_path
    ):
        client, config = _clean_run(tmp_path)
        _detection_listing(client, [n for n in _HALSPA_SEQUENCE if "inner2" not in n])

        with pytest.raises(ConfigError) as raised:
            submit.submit(client, config)

        assert (
            "files.gerbers: JLCPCB's gerber detection lists no "
            f"HALSPA-panel-inner2.g2 in {config.gerbers.path}, which the job "
            "file names for copper layer 3"
        ) in str(raised.value)
        assert client.paths() == [*_BEFORE_UPLOAD, _UPLOAD_GERBER, _DETECT]

    def test_copper_file_detection_lists_twice_stops_before_the_draft(
        self, tmp_path
    ):
        client, config = _clean_run(tmp_path)
        twice = "panel\\HALSPA-panel-CuTop.gtl"
        _detection_listing(client, [*_HALSPA_SEQUENCE, twice])

        with pytest.raises(ConfigError) as raised:
            submit.submit(client, config)

        assert (
            "files.gerbers: JLCPCB's gerber detection lists more than one "
            f"HALSPA-panel-CuTop.gtl in {config.gerbers.path}: "
            f"gerber\\HALSPA-panel-CuTop.gtl, {twice}"
        ) in str(raised.value)
        assert client.paths() == [*_BEFORE_UPLOAD, _UPLOAD_GERBER, _DETECT]

    @pytest.mark.parametrize("names", [None, "gerber\\HALSPA-panel-CuTop.gtl", [1]])
    def test_detection_without_a_list_of_names_stops_before_the_draft(
        self, tmp_path, names
    ):
        client, config = _clean_run(tmp_path)
        _detection_listing(client, names)

        with pytest.raises(JlcpcbAPIError, match="gerberFileNameList"):
            submit.submit(client, config)

        assert _ADD not in client.paths()

    def test_failing_draft_still_reports_the_sequence(self, tmp_path):
        client, config = _clean_run(tmp_path)
        client.responses[_ADD] = JlcpcbAPIError("JLCPCB refused the draft")

        error = _submit_error(client, config)

        assert error.step == "draft"
        assert error.report["layerSequence"] == _HALSPA_SEQUENCE

    def test_read_back_without_the_sequence_warns_it_went_unchecked(self, tmp_path):
        client, config = _clean_run(tmp_path)

        result = submit.submit(client, config)

        assert result.ready
        assert _naming_the_sequence(result.report["warnings"]) == [_SEQUENCE_UNCHECKED]

    def test_null_sequence_in_the_read_back_warns_it_went_unchecked(self, tmp_path):
        # JLCPCB's cart reads hold null even where the form set the sequence.
        client, config = _clean_run(tmp_path)
        client.responses[_READ_BACK]["data"]["pcbGoods"]["laminationLevels"] = None

        result = submit.submit(client, config)

        assert result.ready
        assert _naming_the_sequence(result.report["warnings"]) == [_SEQUENCE_UNCHECKED]

    def test_null_sequence_in_a_two_layer_read_back_passes_quietly(self, tmp_path):
        client, config = _board_run(
            tmp_path,
            2,
            _TWO_LAYERS,
            insideCuprumThickness=None,
            laminationLevels=None,
        )

        result = submit.submit(client, config)

        assert result.ready
        assert _naming_the_sequence(result.report["warnings"]) == []

    def test_read_back_carrying_another_sequence_fails(self, tmp_path):
        client, config = _clean_run(tmp_path)
        stored = client.responses[_READ_BACK]["data"]["pcbGoods"]
        stored["laminationLevels"] = _HALSPA_SEQUENCE[::-1]

        error = _submit_error(client, config)

        assert error.step == "read-back"
        assert (
            f"pcbGoods.laminationLevels: sent {json.dumps(_HALSPA_SEQUENCE)}; "
            f"JLCPCB stored {json.dumps(_HALSPA_SEQUENCE[::-1])}"
        ) in str(error)
        assert error.report["layerSequence"] == _HALSPA_SEQUENCE

    def test_read_back_carrying_the_sequence_passes_without_warning(self, tmp_path):
        client, config = _clean_run(tmp_path)
        stored = client.responses[_READ_BACK]["data"]["pcbGoods"]
        stored["laminationLevels"] = _HALSPA_SEQUENCE

        result = submit.submit(client, config)

        assert result.ready
        assert _naming_the_sequence(result.report["warnings"]) == []


class TestBuildTime:
    def _warnings(self, tmp_path, edit) -> list[str]:
        client, config = _clean_run(tmp_path)
        options = client.responses[_PRICE]["data"]["itemCosts"]["achieveDateList"]
        edit(options)

        result = submit.submit(client, config)

        assert result.ready
        return [w for w in result.report["warnings"] if "build time" in w]

    def test_sent_option_that_is_jlcpcbs_default_does_not_warn(self, tmp_path):
        assert self._warnings(tmp_path, lambda options: None) == []

    def test_sent_option_other_than_jlcpcbs_default_warns(self, tmp_path):
        def default_two_to_three_days(options):
            options[0]["checked"] = ""
            options[2]["checked"] = "checked"

        (warning,) = self._warnings(tmp_path, default_two_to_three_days)

        assert "72 h" in warning
        assert "48 h (2-3 days)" in warning

    def test_sent_option_jlcpcb_does_not_offer_warns(self, tmp_path):
        def without_the_sent_option(options):
            del options[0]
            options[0]["checked"] = "checked"

        (warning,) = self._warnings(tmp_path, without_the_sent_option)

        assert "72 h" in warning
        assert "does not offer" in warning
        assert "70 h (3 days)" in warning


class TestBomRequests:
    def test_placed_parts_are_the_matched_and_selected_lines(self):
        lines = _lines()
        _line(lines, "TP1")["selectStatus"] = 1

        selected = submit._selected(lines)

        assert len(selected) == 87
        assert all(line["matchStatus"] == 1 for line in selected)

    def test_analysis_result_takes_the_config_assembly_options(self, tmp_path):
        client, config = _clean_run(tmp_path)

        submit.submit(client, config)

        (result,) = client.bodies(_RESULT)
        smt = result["smtGoodsParam"]
        fields = config.payload["smtGoodsParam"]
        assert {k: smt[k] for k in fields} == fields
        assert smt["pcbAchieveTime"] == 72

    def test_stencil_storage_is_sent_with_the_assembly_options(self, tmp_path):
        client, config = _clean_run(tmp_path)
        config.path.write_text(
            _CONFIG.replace(
                "confirm_parts_placement = false\n",
                "confirm_parts_placement = false\nstencil_storage = true\n",
            )
        )
        stored = client.responses[_READ_BACK]["data"]["smtGoodsCache"]
        stored["steelBackOrderFlag"] = True

        result = submit.submit(client, load_project_config(config.path))

        (form,) = client.bodies(_ADD)
        (analysis,) = client.bodies(_RESULT)
        assert form["pcbGoods"]["steelBackOrderFlag"] is True
        assert form["smtGoodsParam"]["steelBackOrderFlag"] is True
        assert analysis["smtGoodsParam"]["steelBackOrderFlag"] is True
        assert result.ready

    def _confirming_run(self, tmp_path, auto_confirm: str):
        """A clean run that confirms parts placement before production."""
        client, config = _clean_run(tmp_path)
        config.path.write_text(
            _CONFIG.replace(
                "confirm_parts_placement = false\n",
                f"confirm_parts_placement = true\n{auto_confirm}",
            )
        )
        stored = client.responses[_READ_BACK]["data"]["smtGoodsCache"]
        stored["confirmFile"] = True
        return client, load_project_config(config.path), stored

    def test_analysis_sends_the_drafts_auto_confirm_box(self, tmp_path):
        client, config, stored = self._confirming_run(
            tmp_path, "parts_placement_auto_confirm = false\n"
        )
        stored["autoConfirmDfmFlag"] = False

        result = submit.submit(client, config)

        (form,) = client.bodies(_ADD)
        (analysis,) = client.bodies(_RESULT)
        assert form["pcbGoods"]["autoConfirmDfmFlag"] is False
        assert "autoConfirmDfmFlag" not in form["smtGoodsParam"]
        assert analysis["smtGoodsParam"]["autoConfirmDfmFlag"] is False
        assert result.report["storedOptions"]["pcba.parts_placement_auto_confirm"] == {
            "smtGoodsCache.autoConfirmDfmFlag": False
        }
        assert result.ready

    def test_left_out_auto_confirm_box_confirms_automatically(self, tmp_path):
        client, config, _ = self._confirming_run(tmp_path, "")

        result = submit.submit(client, config)

        (analysis,) = client.bodies(_RESULT)
        assert analysis["smtGoodsParam"]["autoConfirmDfmFlag"] is True
        defaulted = result.report["defaultedOptions"]
        assert defaulted["pcba.parts_placement_auto_confirm"] is True
        assert result.ready

    def test_stock_check_sends_each_selected_part_once(self, tmp_path):
        client, config = _clean_run(tmp_path)

        submit.submit(client, config)

        (stock,) = client.bodies(_STOCK)
        entries = stock.pop("validComponentInfoList")
        assert stock == {
            "customerCode": _CUSTOMER_CODE,
            "orderCode": "",
            "pcbAType": 0,
            "checkRp2350ComponentFlag": True,
            "originalSmtOrderCode": None,
        }
        # 87 selected lines; the two rows of C20617912 share a part.
        assert len(entries) == 86
        assert entries[0] == {
            "componentCode": "C53987",
            "customerNum": None,
            "presaleNum": None,
            "shopNum": 20,
            "freeNum": None,
        }

    def test_customer_code_may_come_from_the_smt_cache(self, tmp_path):
        client, config = _clean_run(tmp_path)
        data = client.responses[_READ_BACK]["data"]
        data["smtGoodsCache"]["customerCode"] = data["pcbGoods"].pop("customerCode")

        submit.submit(client, config)

        assert client.bodies(_STOCK)[0]["customerCode"] == _CUSTOMER_CODE

    def test_price_request_is_the_draft_cache_with_the_files(self, tmp_path):
        client, config = _clean_run(tmp_path)
        cache = _fixture("pcb_goods_temp_info")["data"]["smtGoodsCache"]
        extras = submit._template("assembly_price_request.json")["smtGoodRequest"]

        submit.submit(client, config)

        (price,) = client.bodies(_PRICE)
        smt = price["smtGoodRequest"]
        assert {k: smt[k] for k in cache} == cache
        assert set(smt) == set(cache) | set(extras)
        assert smt["pasteNumber"] == 5
        assert smt["stencilLength"] == smt["stencilLengthInch"] == 255.3
        assert smt["stencilWidth"] == smt["stencilWidthInch"] == 194.34
        assert smt["selectList"] == _clean_lines()
        assert price["achieveDate"] == 72


def _designators_missing(message: str = "The below parts won't be assembled"):
    return JlcpcbAPIError(f"API error (code=605): {message}", 605)


class TestDesignatorsMissingFromTheBom:
    def _run(self, tmp_path, analysis, lines):
        client = FakeClient(_responses(analysis))
        client.responses[_RESULT] = [_designators_missing(), analysis]
        config = _project(tmp_path, lines, _CPL + "J99,1.00,1.00,T,0.00\r\n")
        return client, config

    def test_are_a_bom_problem_and_the_lines_are_still_judged(self, tmp_path):
        client, config = self._run(tmp_path, _clean_analysis(), _clean_lines())

        result = submit.submit(client, config)

        assert not result.ready
        (problem,) = result.report["bom"]["problems"]
        assert problem["problem"] == "not in the BOM"
        assert problem["designators"] == ["J99"]
        assert "will not assemble" in problem["detail"]
        retried = _RECORDED_FLOW.index(_RESULT) + 1
        flow = _RECORDED_FLOW[:retried] + [_RESULT] + _RECORDED_FLOW[retried:-2]
        assert client.paths() == flow
        flags = [body["checkDesignatorFlag"] for body in client.bodies(_RESULT)]
        assert flags == [True, False]

    def test_come_first_among_the_line_problems(self, tmp_path):
        analysis = _fixture("bom_analyze_result")
        client, config = self._run(tmp_path, analysis, _lines())

        problems = submit.submit(client, config).report["bom"]["problems"]

        assert problems[0]["problem"] == "not in the BOM"
        assert len(problems) == 21

    def test_jlcpcbs_message_stands_in_when_the_files_agree(self, tmp_path):
        client = FakeClient(_responses(_clean_analysis()))
        client.responses[_RESULT] = [
            _designators_missing("J50 designators don't exist"),
            _clean_analysis(),
        ]

        result = submit.submit(client, _project(tmp_path, _clean_lines()))

        (problem,) = result.report["bom"]["problems"]
        assert problem["designators"] == []
        assert "J50 designators don't exist" in problem["detail"]

    def test_refused_again_is_an_error(self, tmp_path):
        client, config = self._run(tmp_path, _clean_analysis(), _clean_lines())
        client.responses[_RESULT] = [_designators_missing(), _designators_missing()]

        error = _submit_error(client, config)

        assert error.step == "BOM analysis"
        assert error.cause.code == 605

    def test_other_failure_code_is_an_error(self, tmp_path):
        client, config = self._run(tmp_path, _clean_analysis(), _clean_lines())
        failure = JlcpcbAPIError("API error (code=500): Internal error", 500)
        client.responses[_RESULT] = [failure]

        error = _submit_error(client, config)

        assert error.step == "BOM analysis"
        assert error.cause is failure
        assert client.paths().count(_RESULT) == 1


class TestBomProblemRun:
    def _run(self, tmp_path):
        client = FakeClient(_responses(_fixture("bom_analyze_result")))
        return client, submit.submit(client, _project(tmp_path, _lines()))

    def test_stops_before_stock_and_price_with_the_draft(self, tmp_path):
        client, result = self._run(tmp_path)

        assert not result.ready
        assert (result.draft_url, result.bom_problems) == (_DRAFT_URL, 20)
        assert result.report["draftUrl"] == _DRAFT_URL
        assert client.paths() == _RECORDED_FLOW[:-2]
        assert "price" not in result.report

    def test_report_gives_jlcpcbs_counts_and_the_problems(self, tmp_path):
        _, result = self._run(tmp_path)

        bom = result.report["bom"]
        assert (bom["lines"], bom["confirmed"], bom["shortage"], bom["unmatched"]) == (
            107,
            103,
            1,
            3,
        )
        assert len(bom["problems"]) == 20
        assert {"designators": ["TP1"], "problem": "unmatched"}.items() <= next(
            p for p in bom["problems"] if p["designators"] == ["TP1"]
        ).items()

    def test_no_cart_checkout_or_placement_endpoint_is_called(self, tmp_path):
        client, _ = self._run(tmp_path)

        assert not [p for p in client.paths() for word in _FORBIDDEN if word in p]


class TestBeforeTheDraft:
    def test_logged_out_session_stops_before_any_upload(self, tmp_path):
        client, config = _clean_run(tmp_path)
        expired = JlcpcbAPIError("Session expired (code 460). Run 'jlcpcb-cli login'")
        client.responses[_SESSION] = expired

        with pytest.raises(JlcpcbAPIError, match="login"):
            submit.submit(client, config)

        assert client.paths() == [_SESSION]

    def test_gerbers_changed_since_loading_are_not_uploaded(self, tmp_path):
        client, config = _clean_run(tmp_path)
        config.gerbers.path.write_bytes(b"PK changed")

        with pytest.raises(ConfigError, match="changed since the config was loaded"):
            submit.submit(client, config)

        assert client.paths() == _BEFORE_UPLOAD

    def test_upload_jlcpcb_wants_sent_to_s3_is_refused(self, tmp_path):
        client, config = _clean_run(tmp_path)
        client.responses[_UPLOAD_GERBER]["data"]["s3SignatureResponse"]["local"] = False

        with pytest.raises(JlcpcbAPIError, match="S3"):
            submit.submit(client, config)

        assert client.paths() == [*_BEFORE_UPLOAD, _UPLOAD_GERBER]

    def test_detection_failure_names_jlcpcbs_message(self, tmp_path):
        client, config = _clean_run(tmp_path)
        failed = _fixture("analysis_gerber_done")
        failed["data"].update(head="error", gerberFileError="No board outline found")
        client.responses[_DETECT] = [failed]

        with pytest.raises(JlcpcbAPIError, match="No board outline found"):
            submit.submit(client, config)

        assert _ADD not in client.paths()

    def test_detection_that_never_finishes_times_out(self, tmp_path):
        client, config = _clean_run(tmp_path)
        client.responses[_DETECT] = [_fixture("analysis_gerber_running")] * 200

        with pytest.raises(JlcpcbAPIError, match="gerber detection after 300 s"):
            submit.submit(client, config)

        assert _ADD not in client.paths()

    def test_layer_count_other_than_the_configs_stops_before_the_draft(
        self, tmp_path
    ):
        client, config = _clean_run(tmp_path)
        detected = _fixture("analysis_gerber_done")
        detected["data"]["stencilLayer"] = "2"
        client.responses[_DETECT] = [detected]

        with pytest.raises(ConfigError, match="pcb.layers.*4.*2"):
            submit.submit(client, config)

        assert client.paths() == [*_BEFORE_UPLOAD, _UPLOAD_GERBER, _DETECT]

    def test_refusal_before_the_draft_is_raised_unchanged(self, tmp_path):
        client, config = _clean_run(tmp_path)
        refusal = JlcpcbRefusedError(f"{CART_HOST}/api{_UPLOAD_GERBER}", 403, None)
        client.responses[_UPLOAD_GERBER] = refusal

        with pytest.raises(JlcpcbRefusedError):
            submit.submit(client, config)


_SIX_LAYERS = (
    _CONFIG.replace("layers = 4", "layers = 6")
    .replace('"HASL(with lead)"', '"ENIG"\ngold_thickness = \'2 U"\'')
    .replace('"Plugged"', '"Epoxy Filled & Untented"')
    .replace('via_plating_method = "Not Specified"\n', "")
)


def _limited_run(tmp_path: Path, config_text: str = _CONFIG, layers: int = 4):
    """A clean run of a config whose answers a test changes, with gerbers of
    its layer count."""
    client, config = _clean_run(tmp_path)
    config.path.write_text(config_text)
    _write_gerbers(config.gerbers.path, layers)
    _materials_for(client, layers)
    return client, load_project_config(config.path)


def _refused_before_upload(client: FakeClient, config) -> str:
    with pytest.raises(ConfigError) as raised:
        submit.submit(client, config)
    assert _UPLOAD_GERBER not in client.paths()
    return str(raised.value)


def _holiday(client: FakeClient) -> None:
    client.responses[_ORDER_LIMITS]["data"]["addOrderProhibitTechnologyFlag"] = "yes"


def _offer_for_batch(client: FakeClient, layers: int, *thicknesses: float) -> None:
    """Have the thickness list offer only ``thicknesses`` for FR-4 batch
    orders of ``layers``."""
    (entry,) = [
        e
        for e in client.responses[_THICKNESSES]["data"]
        if (e["plateType"], e["stencilLayer"], e["orderType"]) == (1, layers, "0")
    ]
    for detail in entry["details"]:
        detail["chooseFlag"] = detail["stencilPly"] in thicknesses


class TestLimitsBeforeUpload:
    def test_each_limit_call_is_made_once_between_the_session_and_upload(
        self, tmp_path
    ):
        client, config = _clean_run(tmp_path)

        submit.submit(client, config)

        paths = client.paths()
        assert paths[: paths.index(_UPLOAD_GERBER)] == _BEFORE_UPLOAD
        assert all(paths.count(path) == 1 for path in _BEFORE_UPLOAD)
        gets = [call for call in client.calls[: len(_BEFORE_UPLOAD)] if call.method == "GET"]
        posts = (_SERVICES, _PLATE_BRAND_GATE, _STACKUPS, _MATERIALS, _SERVER_CONFIG)
        assert [call.path for call in gets] == [
            p for p in _BEFORE_UPLOAD if p not in posts
        ]
        assert all(call.body.keys() == {"_t"} for call in gets)

    def test_thickness_the_list_does_not_offer_names_the_offered_ones(
        self, tmp_path
    ):
        client, config = _limited_run(
            tmp_path, _SIX_LAYERS.replace("thickness = 1.6", "thickness = 0.6"), 6
        )
        entries = client.responses[_THICKNESSES]["data"]
        (six,) = [e for e in entries if e["stencilLayer"] == 6]
        six["details"][0]["chooseFlag"] = False

        message = _refused_before_upload(client, config)

        assert (
            "pcb.thickness: 0.6 mm is not offered for 6-layer boards; choose one "
            "of: 0.8, 1.0, 1.2, 1.6, 2.0" in message
        )

    def test_entries_for_other_materials_and_batch_orders_are_passed_over(
        self, tmp_path
    ):
        client, config = _clean_run(tmp_path)
        first = client.responses[_THICKNESSES]["data"][:2]
        assert [(e["plateType"], e["orderType"]) for e in first] == [(2, "1"), (1, "0")]
        assert all(e["stencilLayer"] == 4 for e in first)
        _offer_for_batch(client, 4, 1.0)

        assert submit.submit(client, config).ready

    def test_layer_count_the_list_does_not_have_offers_no_thickness(self, tmp_path):
        client, config = _clean_run(tmp_path)
        entries = client.responses[_THICKNESSES]["data"]
        client.responses[_THICKNESSES]["data"] = [
            e for e in entries if e["stencilLayer"] != 4
        ]

        message = _refused_before_upload(client, config)

        assert "pcb.thickness: JLCPCB offers no thickness for 4-layer boards" in message

    def test_holiday_restrictions_rule_out_0_6_mm(self, tmp_path):
        # efabb stencilPlyDisabled() (~35601) disables only thicknesses up
        # to 0.6 mm while they are on.
        client, config = _limited_run(
            tmp_path,
            _CONFIG.replace("thickness = 1.6", "thickness = 0.6").replace(
                '"HASL(with lead)"', '"ENIG"\ngold_thickness = \'1 U"\''
            ),
        )
        _holiday(client)

        message = _refused_before_upload(client, config)

        assert (
            "pcb.thickness: 0.6 mm is not offered while JLCPCB's holiday "
            "restrictions are on; choose one of: 0.8, 1.0, 1.2, 1.6, 2.0" in message
        )

    @pytest.mark.parametrize("thickness", [1.2, 1.6])
    def test_holiday_restrictions_leave_thicker_boards(self, tmp_path, thickness):
        client, config = _board_run(
            tmp_path,
            4,
            _CONFIG.replace("thickness = 1.6", f"thickness = {thickness}"),
            stencilPly=thickness,
        )
        _holiday(client)

        assert submit.submit(client, config).ready

    def test_holiday_restrictions_rule_out_yellow(self, tmp_path):
        client, config = _limited_run(tmp_path, _CONFIG.replace('"Green"', '"Yellow"'))
        _holiday(client)

        message = _refused_before_upload(client, config)

        assert (
            'pcb.color: "Yellow" is not offered while JLCPCB\'s holiday '
            "restrictions are on; choose another color" in message
        )

    def test_gold_thickness_switch_off_rules_out_2_u(self, tmp_path):
        client, config = _limited_run(tmp_path, _SIX_LAYERS, 6)
        client.responses[_ORDER_LIMITS]["data"]["goldThicknessSwitch"] = False

        message = _refused_before_upload(client, config)

        assert (
            'pcb.gold_thickness: "2 U\\"" needs JLCPCB\'s gold thickness switch, '
            'which is off; set "1 U\\""' in message
        )

    def test_gold_thickness_switch_off_takes_1_u(self, tmp_path):
        client, config = _board_run(
            tmp_path,
            6,
            _SIX_LAYERS.replace("'2 U\"'", "'1 U\"'"),
            adornPut="ENIG-RoHS",
            adornBestrow="过孔开窗",
            goldThickness=1.0,
        )
        client.responses[_ORDER_LIMITS]["data"]["goldThicknessSwitch"] = False

        result = submit.submit(client, config)

        (form,) = client.bodies(_ADD)
        assert form["pcbGoods"]["goldThickness"] == 1
        assert result.ready

    def test_pcb_quantity_above_jlcpcbs_assembly_maximum_fails(self, tmp_path):
        client, config = _clean_run(tmp_path)
        client.responses[_ASSEMBLY_MAX]["data"]["smtPcbMaxStencilCounts"] = 4

        message = _refused_before_upload(client, config)

        assert (
            "pcb.quantity: JLCPCB assembles orders of at most 4 boards; set 4 or "
            "fewer" in message
        )

    @pytest.mark.parametrize("maximum", [None, 0])
    def test_assembly_maximum_left_unset_sets_no_limit(self, tmp_path, maximum):
        client, config = _clean_run(tmp_path)
        client.responses[_ASSEMBLY_MAX]["data"]["smtPcbMaxStencilCounts"] = maximum

        assert submit.submit(client, config).ready

    def test_every_problem_is_named_at_once(self, tmp_path):
        client, config = _limited_run(tmp_path, _CONFIG.replace('"Green"', '"Yellow"'))
        _holiday(client)
        client.responses[_ASSEMBLY_MAX]["data"]["smtPcbMaxStencilCounts"] = 4

        message = _refused_before_upload(client, config)

        assert message.startswith(f"{config.path}:\n")
        assert "\n  pcb.color: " in message
        assert "\n  pcb.quantity: " in message

    @pytest.mark.parametrize(
        ("path", "data", "named"),
        [
            (_THICKNESSES, {"stencilLayer": 4}, "thickness list carries no data"),
            (_ORDER_LIMITS, {"goldThicknessSwitch": "yes"}, "goldThicknessSwitch"),
            (_ASSEMBLY_MAX, {"smtPcbMaxStencilCounts": "many"}, "smtPcbMaxStencilCounts"),
        ],
    )
    def test_answer_of_another_shape_is_an_error(self, tmp_path, path, data, named):
        client, config = _clean_run(tmp_path)
        client.responses[path]["data"] = data

        with pytest.raises(JlcpcbAPIError, match=named):
            submit.submit(client, config)

        assert _UPLOAD_GERBER not in client.paths()


def _listed_service(client: FakeClient, code: str) -> dict:
    (service,) = [
        s
        for s in client.responses[_SERVICES]["data"]
        if s["serviceConfigCode"].upper() == code
    ]
    return service


def _listed_option(client: FakeClient, code: str, label: str) -> dict:
    (option,) = [
        o
        for o in _listed_service(client, code)["configOptionListVos"]
        if o["configOptionShow"] == label
    ]
    return option


def _make_default(client: FakeClient, code: str, label: str) -> None:
    for option in _listed_service(client, code)["configOptionListVos"]:
        option["defaultOption"] = option["configOptionShow"] == label


def _out_of_date_before_upload(client: FakeClient, config) -> str:
    with pytest.raises(JlcpcbAPIError) as raised:
        submit.submit(client, config)
    assert _UPLOAD_GERBER not in client.paths()
    return str(raised.value)


def _sent(client: FakeClient) -> list[tuple[str, str, str]]:
    """The draft's services: code, Chinese option name and English label."""
    (form,) = client.bodies(_ADD)
    return [
        (e["serviceConfigCode"], e["configOptionName"], e["configOptionShow"])
        for e in form["orderServiceAddCartVos"]
    ]


def _sent_codes(client: FakeClient) -> set[str]:
    return {code for code, _, _ in _sent(client)}


# The services the browser's accepted HALSPA draft sent, in the service
# list's order.
_HALSPA_SENT = [
    ("MVHC", "0.3mm(免费)(外径0.4/0.45)", "0.3mm/(0.4/0.45mm)"),
    ("OR_BR", "无要求", "No"),
    ("BVH", "不需要", "No"),
    ("VAPG", "不指定", "Not Specified"),
    ("PTH", "没有", "No"),
    ("4WKT", "不需要", "No"),
    ("FT155", "无要求", "FR4-Standard TG 135-140"),
    ("PPBP", "不隔纸", "No"),
    ("AQ", "按IPC二级标准", "IPC Class 2 Standard"),
    ("CPF", "不需要", "No"),
    ("SI_TE", "字符打印或网版印刷", "Ink-jet Printing Silkscreen"),
    ("PK_BOX", "JLCPCB盒子", "With JLCPCB logo"),
    ("IR", "不需要", "No"),
    ("BOT", "普锣±0.2mm", "±0.2mm(Regular)"),
    ("ME_TR", "不需要", "No"),
    ("N2B", "不增加", "Don't Add"),
    ("UL", "不需要", "No"),
    ("CKHE", "不需要", "No"),
    ("BKDG", "不需要", "No"),
]
# The browser's accepted HALSPA draft's advancedOptionsActive: each listed
# service's default option, but the chosen ones for the services sent, and
# none for N2B, QRCPT and 2DBS.
_HALSPA_ACTIVE = [
    ("MVHC", "0.3mm/(0.4/0.45mm)"),
    ("OR_BR", "No"),
    ("BVH", "No"),
    ("STACKUP", "Bonded"),
    ("IM_TR", "No requirement"),
    ("VAPG", "Not Specified"),
    ("PTH", "No"),
    ("4WKT", "No"),
    ("FT155", "FR4-Standard TG 135-140"),
    ("OT", "±0.1mm"),
    ("PPBP", "No"),
    ("AQ", "IPC Class 2 Standard"),
    ("CPF", "No"),
    ("CS", "Direct Heatsink"),
    ("TH_CO", "1W"),
    ("TH_CO", "380W"),
    ("BR_VO", "3000V"),
    ("SI_TE", "Ink-jet Printing Silkscreen"),
    ("HFMT", "RO4350B(Dk=3.48,Df=0.0037)"),
    ("OU_BO", "Accept"),
    ("PK_BOX", "With JLCPCB logo"),
    ("CT", "Electro-deposited"),
    ("CTC", "PI:12.5um/AD:15um"),
    ("PCYB", "Yellow"),
    ("PIT", "No"),
    ("FRT", "No"),
    ("STT", "No"),
    ("3MT", "No"),
    ("ESF", "Without"),
    ("IR", "No"),
    ("CM", "Laser Cutting"),
    ("ST", "25µm dielectric thickness"),
    ("BOT", "±0.2mm(Regular)"),
    ("SC_PR", "No"),
    ("GF_CT", "No"),
    ("ITR", "No"),
    ("ME_TR", "No"),
    ("UL", "No"),
    ("CKHE", "No"),
    ("BKDG", "No"),
    ("HIC", "No"),
    ("FRT_HTP", "No"),
    ("THREE_MT_HTP", "No"),
    ("PIT_HTP", "No"),
    ("PBM", "25um"),
    ("STT_HTP", "No"),
]
# A service JLCPCB might add to the FR-4 list.
_NEW_SERVICE = {
    "serviceConfigCode": "NEW",
    "serviceConfigAccessId": "svc-new",
    "serviceConfigName": "新服务",
    "serviceConfigShow": "New Service",
    "plateType": "1,8",
    "configOptionListVos": [
        {
            "configOptionAccessId": "opt-new-01",
            "configOptionName": "不需要",
            "configOptionShow": "No",
            "defaultOption": False,
        },
        {
            "configOptionAccessId": "opt-new-02",
            "configOptionName": "需要",
            "configOptionShow": "Yes",
            "defaultOption": True,
        },
    ],
}


class TestServiceList:
    def test_list_is_asked_once_before_upload_as_the_form_asks(self, tmp_path):
        client, config = _clean_run(tmp_path)

        submit.submit(client, config)

        calls = [call for call in client.calls if call.path == _SERVICES]
        assert calls == [Call("POST", _SERVICES, {}, CART_HOST)]
        assert client.paths().index(_SERVICES) < client.paths().index(_UPLOAD_GERBER)

    def test_halspa_draft_sends_the_browsers_services(self, tmp_path):
        client, config = _clean_run(tmp_path)

        result = submit.submit(client, config)

        assert _sent(client) == _HALSPA_SENT
        assert _sent_services(client)["MVHC"] == {
            "serviceConfigCode": "MVHC",
            "serviceConfigName": "最小孔径/外径",
            "serviceConfigShow": "Min via hole size/diameter",
            "configOptionName": "0.3mm(免费)(外径0.4/0.45)",
            "configOptionShow": "0.3mm/(0.4/0.45mm)",
            "serviceFee": 2.5,
        }
        assert result.report["warnings"] == [_SEQUENCE_UNCHECKED]

    def test_halspa_draft_marks_the_browsers_active_options(self, tmp_path):
        client, config = _clean_run(tmp_path)

        submit.submit(client, config)

        (form,) = client.bodies(_ADD)
        assert form["pcbGoods"]["advancedOptionsActive"] == [
            {"serviceConfigCode": code, "configOptionShow": label}
            for code, label in _HALSPA_ACTIVE
        ]

    def test_active_options_are_the_chosen_ones_of_the_services_sent(
        self, tmp_path
    ):
        client, config = _board_run(
            tmp_path,
            2,
            _TWO_LAYERS.replace('"0.3mm/(0.4/0.45mm)"', '"0.2mm/(0.3/0.35mm)"')
            .replace('"FR4 TG135"', '"FR4 TG155"')
            .replace(
                "edge_plating = false\n",
                "edge_plating = false\nkelvin_test = true\ninspection_report = "
                '["Final Inspection Report", "SEM Inspection Report"]\n',
            ),
            insideCuprumThickness=None,
        )
        _on_tg155(client)
        _store(client, "MVHC", "0.2mm/(0.3/0.35mm)")
        _store(client, "4WKT", "Yes")
        _store(client, "IR", "Final Inspection Report", "SEM Inspection Report")

        assert submit.submit(client, config).ready

        (form,) = client.bodies(_ADD)
        active = [
            (entry["serviceConfigCode"], entry["configOptionShow"])
            for entry in form["pcbGoods"]["advancedOptionsActive"]
        ]
        assert [entry for entry in active if entry[0] in ("MVHC", "IR", "BKDG")] == [
            ("MVHC", "0.2mm/(0.3/0.35mm)"),
            ("IR", "Final Inspection Report"),
            ("IR", "SEM Inspection Report"),
            ("BKDG", "No"),
        ]
        assert not {"N2B", "QRCPT", "2DBS"} & {code for code, _ in active}

    def test_two_layer_board_sends_its_via_hole_and_kelvin_test(self, tmp_path):
        client, config = _board_run(
            tmp_path,
            2,
            _TWO_LAYERS.replace('"0.3mm/(0.4/0.45mm)"', '"0.2mm/(0.3/0.35mm)"')
            .replace('"FR4 TG135"', '"FR4 TG155"')
            .replace(
                "edge_plating = false\n", "edge_plating = false\nkelvin_test = true\n"
            ),
            insideCuprumThickness=None,
        )
        _on_tg155(client)
        _store(client, "MVHC", "0.2mm/(0.3/0.35mm)")
        _store(client, "4WKT", "Yes")

        assert submit.submit(client, config).ready

        sent = _sent(client)
        assert ("MVHC", "0.2mm(外径0.3/0.35)", "0.2mm/(0.3/0.35mm)") in sent
        assert ("4WKT", "需要", "Yes") in sent
        assert ("CKHE", "不需要", "No") in sent
        assert "BKDG" not in _sent_codes(client)

    @pytest.mark.parametrize(
        ("layers", "via", "flags"),
        [
            (2, "0.2mm/(0.3/0.35mm)", (True, True)),
            (4, "0.2mm/(0.3/0.35mm)", (True, False)),
            (2, "0.3mm/(0.4/0.45mm)", (False, False)),
        ],
    )
    def test_min_via_hole_sets_the_forms_advanced_option_flags(
        self, tmp_path, layers, via, flags
    ):
        two_layers = layers == 2
        client, config = _board_run(
            tmp_path,
            layers,
            (_TWO_LAYERS if two_layers else _CONFIG)
            .replace('"0.3mm/(0.4/0.45mm)"', f'"{via}"\nkelvin_test = true')
            .replace('"FR4 TG135"', '"FR4 TG155"'),
            **({"insideCuprumThickness": None} if two_layers else {}),
        )
        _on_tg155(client)
        _store(client, "MVHC", via)
        _store(client, "4WKT", "Yes")

        assert submit.submit(client, config).ready

        (form,) = client.bodies(_ADD)
        goods = form["pcbGoods"]
        assert (
            goods["advancedOptionsDisabled1"],
            goods["advancedOptionsDisabled2"],
        ) == flags

    def test_one_layer_board_sends_the_forms_initial_advanced_option_flags(
        self, tmp_path
    ):
        client, config = _one_layer_run(tmp_path, _HALSPA_SIZE)

        submit.submit(client, config)

        (form,) = client.bodies(_ADD)
        goods = form["pcbGoods"]
        assert (
            goods["advancedOptionsDisabled1"],
            goods["advancedOptionsDisabled2"],
        ) == (False, False)

    def test_one_layer_board_sends_no_via_hole_outline_or_kelvin_test(
        self, tmp_path
    ):
        client, config = _one_layer_run(tmp_path, _HALSPA_SIZE)

        submit.submit(client, config)

        assert not {"MVHC", "BOT", "4WKT", "VAPG", "CKHE", "BKDG"} & _sent_codes(
            client
        )
        assert ("PTH", "没有", "No") in _sent(client)

    def test_six_layer_board_sends_no_via_plating_method(self, tmp_path):
        client, config = _board_run(
            tmp_path,
            6,
            _SIX_LAYERS,
            adornPut="ENIG-RoHS",
            adornBestrow="过孔开窗",
            goldThickness=2.0,
        )

        submit.submit(client, config)

        assert "VAPG" not in _sent_codes(client)
        assert {"MVHC", "BOT", "PTH", "BKDG"} <= _sent_codes(client)

    def test_single_pcb_sends_no_x_out(self, tmp_path):
        client, config = _clean_run(tmp_path)

        submit.submit(client, config)

        assert "OU_BO" not in _sent_codes(client)

    def test_customer_panel_sends_its_x_out(self, tmp_path):
        client, config = _board_run(
            tmp_path,
            4,
            _CONFIG.replace(
                'delivery_format = "Single PCB"',
                'delivery_format = "Panel by Customer"\npanel_columns = 1\n'
                'panel_rows = 1\nx_out = "Not Accept"',
            ),
            customerSestencilType=2,
        )
        _store(client, "OU_BO", "Not Accept")

        assert submit.submit(client, config).ready

        assert ("OU_BO", "不接受打叉板", "Not Accept") in _sent(client)

    def test_inspection_reports_are_sent_as_one_entry_each(self, tmp_path):
        client, config = _limited_run(
            tmp_path,
            _CONFIG.replace(
                "edge_plating = false\n",
                "edge_plating = false\ninspection_report = "
                '["Microsection Analysis Report", "Final Inspection Report"]\n',
            ),
        )
        _store(client, "IR", "Final Inspection Report", "Microsection Analysis Report")

        assert submit.submit(client, config).ready

        assert [entry for entry in _sent(client) if entry[0] == "IR"] == [
            ("IR", "成品检验报告", "Final Inspection Report"),
            ("IR", "微切片检测报告", "Microsection Analysis Report"),
        ]

    def test_label_the_list_does_not_offer_fails_naming_the_offered_ones(
        self, tmp_path
    ):
        client, config = _clean_run(tmp_path)
        _listed_service(client, "BOT")["configOptionListVos"].remove(
            _listed_option(client, "BOT", "±0.2mm(Regular)")
        )

        message = _out_of_date_before_upload(client, config)

        assert (
            "\n  pcb.board_outline_tolerance: JLCPCB's Board Outline Tolerance "
            'offers no "±0.2mm(Regular)", so the CLI\'s label table is out of '
            'date; it offers "±0.1mm(Precision)"'
        ) in message

    @pytest.mark.parametrize(
        ("code", "name"), [("FT155", "无要求"), ("OR_BR", "无要求")]
    )
    def test_option_the_material_names_that_the_list_lacks_fails(
        self, tmp_path, code, name
    ):
        client, config = _clean_run(tmp_path)
        for option in _listed_service(client, code)["configOptionListVos"]:
            if option["configOptionName"] == name:
                option["configOptionName"] = "不限"

        message = _out_of_date_before_upload(client, config)

        label = _listed_service(client, code)["serviceConfigShow"]
        assert (
            f"\n  pcb.material_type: JLCPCB's {label} offers no option named "
            f'"{name}", which the material list chooses'
        ) in message

    @pytest.mark.parametrize(
        ("code", "named"),
        [
            ("BOT", "pcb.board_outline_tolerance: "),
            ("FT155", "pcb.material_type: "),
            ("OR_BR", "pcb.material_type: "),
        ],
    )
    def test_service_the_cli_chooses_that_the_list_lacks_fails(
        self, tmp_path, code, named
    ):
        client, config = _clean_run(tmp_path)
        client.responses[_SERVICES]["data"].remove(_listed_service(client, code))

        message = _out_of_date_before_upload(client, config)

        assert (
            f"\n  {named}JLCPCB's service list has no FR-4 service {code}, so "
            "the CLI's service table is out of date"
        ) in message

    @pytest.mark.parametrize("code", ["BVH", "CKHE", "BKDG", "N2B"])
    def test_service_sent_at_no_may_be_missing(self, tmp_path, code):
        client, config = _clean_run(tmp_path)
        client.responses[_SERVICES]["data"].remove(_listed_service(client, code))

        result = submit.submit(client, config)

        assert result.ready
        assert code not in _sent_codes(client)
        assert (
            f"{code}: JLCPCB's service list has no FR-4 service {code}, so the "
            "draft leaves it out"
        ) in result.report["warnings"]

    def test_n2b_without_its_not_added_option_is_left_out(self, tmp_path):
        client, config = _clean_run(tmp_path)
        _listed_option(client, "N2B", "Don't Add")["configOptionName"] = "不要"

        result = submit.submit(client, config)

        assert "N2B" not in _sent_codes(client)
        assert (
            'N2B: JLCPCB\'s Need 2D Barcode offers no option named "不增加", so '
            "the draft leaves it out"
        ) in result.report["warnings"]

    def test_unknown_service_is_sent_at_its_default_with_a_warning(
        self, tmp_path
    ):
        client, config = _clean_run(tmp_path)
        client.responses[_SERVICES]["data"].append(copy.deepcopy(_NEW_SERVICE))

        result = submit.submit(client, config)

        assert ("NEW", "需要", "Yes") in _sent(client)
        assert {
            "serviceConfigAccessId": "svc-new",
            "serviceConfigShow": "New Service",
            "configOptionAccessId": "opt-new-02",
            "configOptionShow": "Yes",
        } in _quote_request(client)["orderServiceConfigVos"]
        assert (
            "NEW (New Service): JLCPCB lists a service the CLI does not know; "
            'the draft sends its default "Yes"'
        ) in result.report["warnings"]

    def test_unknown_service_of_another_material_is_not_sent(self, tmp_path):
        client, config = _clean_run(tmp_path)
        other = copy.deepcopy(_NEW_SERVICE)
        other["plateType"] = "7"
        client.responses[_SERVICES]["data"].append(other)

        result = submit.submit(client, config)

        assert "NEW" not in _sent_codes(client)
        assert result.report["warnings"] == [_SEQUENCE_UNCHECKED]

    @pytest.mark.parametrize("defaults", [0, 2])
    def test_unknown_service_without_one_default_fails(self, tmp_path, defaults):
        client, config = _clean_run(tmp_path)
        new = copy.deepcopy(_NEW_SERVICE)
        for n, option in enumerate(new["configOptionListVos"]):
            option["defaultOption"] = n < defaults
        client.responses[_SERVICES]["data"].append(new)

        message = _out_of_date_before_upload(client, config)

        assert (
            f"\n  NEW (New Service): JLCPCB's service list marks {defaults} of its "
            "options as the default, where the CLI takes the one default"
        ) in message

    def test_left_out_option_takes_the_lists_default(self, tmp_path):
        client, config = _clean_run(tmp_path)
        _make_default(client, "PK_BOX", "Blank box")
        _store(client, "PK_BOX", "Blank box")

        result = submit.submit(client, config)

        assert result.ready
        assert ("PK_BOX", "空白盒子", "Blank box") in _sent(client)
        assert result.report["defaultedOptions"]["pcb.package_box"] == "Blank box"

    def test_changed_default_is_encoded_as_a_stated_value(self, tmp_path):
        # Confirming the production file brings in its box, at its default.
        client, config = _clean_run(tmp_path)
        _make_default(client, "CPF", "Yes")
        _store(client, "CPF", "Yes")
        client.responses[_READ_BACK]["data"]["pcbGoods"][
            "autoConfirmProductionFile"
        ] = 1

        result = submit.submit(client, config)

        assert result.ready
        (form,) = client.bodies(_ADD)
        assert form["pcbGoods"]["autoConfirmProductionFile"] == 1
        assert ("CPF", "需要", "Yes") in _sent(client)
        defaulted = result.report["defaultedOptions"]
        assert defaulted["pcb.confirm_production_file"] is True
        assert defaulted["pcb.production_file_auto_confirm"] is True

    def test_changed_default_a_rule_rules_out_fails_naming_it(self, tmp_path):
        client, config = _clean_run(tmp_path)
        _make_default(client, "AQ", "Superb Quality")

        message = _refused_before_upload(client, config)

        assert (
            "\n  pcb.paper_between_pcbs: false is not offered with "
            'pcb.appearance_quality "Superb Quality"; set true; JLCPCB\'s default '
            'for pcb.appearance_quality has changed from "IPC Class 2 Standard" to '
            '"Superb Quality", so state a value for it'
        ) in message

    def test_list_default_the_cli_has_no_value_for_fails(self, tmp_path):
        client, config = _clean_run(tmp_path)
        option = _listed_option(client, "PK_BOX", "Blank box")
        option["configOptionShow"] = "Gift box"
        _make_default(client, "PK_BOX", "Gift box")

        message = _out_of_date_before_upload(client, config)

        assert (
            "\n  pcb.package_box: JLCPCB's Package Box defaults to \"Gift box\", "
            "which the CLI has no value for, so the CLI's label table is out of "
            "date"
        ) in message

    def test_left_out_option_needs_one_list_default(self, tmp_path):
        client, config = _clean_run(tmp_path)
        _listed_option(client, "PK_BOX", "Blank box")["defaultOption"] = True

        message = _out_of_date_before_upload(client, config)

        assert (
            "\n  pcb.package_box: JLCPCB's service list marks 2 of its options as "
            "the default, where the CLI takes the one default"
        ) in message

    def test_stated_option_needs_no_list_default(self, tmp_path):
        client, config = _limited_run(
            tmp_path,
            _CONFIG.replace(
                "edge_plating = false\n",
                'edge_plating = false\npackage_box = "With JLCPCB logo"\n',
            ),
        )
        _listed_option(client, "PK_BOX", "Blank box")["defaultOption"] = True

        assert submit.submit(client, config).ready

    @pytest.mark.parametrize(
        ("edit", "named"),
        [
            (lambda services: services.clear(), "service list carries no data"),
            (lambda services: services[0].pop("serviceConfigCode"), "serviceConfigCode"),
            (
                lambda services: services[0].pop("serviceConfigAccessId"),
                "serviceConfigAccessId",
            ),
            (
                lambda services: services[0].pop("serviceConfigName"),
                "serviceConfigName",
            ),
            (lambda services: services[0].pop("plateType"), "plateType"),
            (
                lambda services: services[0]["configOptionListVos"][0].pop(
                    "configOptionAccessId"
                ),
                "configOptionAccessId",
            ),
            (
                lambda services: services[0]["configOptionListVos"][0].update(
                    defaultOption="yes"
                ),
                "defaultOption",
            ),
        ],
    )
    def test_answer_of_another_shape_is_an_error(self, tmp_path, edit, named):
        client, config = _clean_run(tmp_path)
        edit(client.responses[_SERVICES]["data"])

        with pytest.raises(JlcpcbAPIError, match=named):
            submit.submit(client, config)

        assert _UPLOAD_GERBER not in client.paths()


def _advanced_item(client: FakeClient, code: str) -> dict:
    listed = client.responses[_ADVANCED_LIST]["data"]
    (item,) = [i for i in listed if i["serviceItemCode"] == code]
    return item


def _advanced_child(client: FakeClient, code: str, label: str) -> dict:
    children = _advanced_item(client, code)["childNames"]
    (child,) = [c for c in children if c["childNameEn"] == label]
    return child


def _stored_advanced(client: FakeClient) -> list[dict]:
    return client.responses[_READ_BACK]["data"]["smtPersonalService"]


def _store_advanced(
    client: FakeClient, code: str, label: str | None = None, remark=None
) -> None:
    """Have JLCPCB store PCBA advanced item ``code`` at the child of this
    label with this remark, or not at all."""
    stored = _stored_advanced(client)
    stored[:] = [e for e in stored if e["serviceItemCode"] != code]
    if label is None:
        return
    stored.append(
        {
            "serviceItemNameEn": _advanced_item(client, code)["serviceItemNameEn"],
            "serviceItemCode": code,
            "childNameEn": label,
            "childCode": _advanced_child(client, code, label)["childCode"],
            "fileName": "",
            "personalRemark": remark,
        }
    )


def _elements(body: dict, section: str = "smtGoodsParam") -> list[dict]:
    return body[section]["smtPersonalConfigs"]


def _element(body: dict, code: str, section: str = "smtGoodsParam") -> dict:
    (element,) = [e for e in _elements(body, section) if e["serviceItemCode"] == code]
    return element


def _chosen(elements: list[dict]) -> list[tuple[str, str, str]]:
    """Each element's item code, child code and child label."""
    return [(e["serviceItemCode"], e["childCode"], e["childNameEn"]) for e in elements]


def _drafted(client: FakeClient) -> list[tuple[str, str, str]]:
    (form,) = client.bodies(_ADD)
    return _chosen(_elements(form))


# The PCBA advanced elements HALSPA's draft sends: every item of the list,
# in its order, at the child the config states or the list defaults to for
# Standard PCBA.
_HALSPA_ELEMENTS = [
    ("S15", "O1", "No"),
    ("S06", "O1", "No"),
    ("S02", "O1", "No"),
    ("S01", "O1", "No"),
    ("S03", "O1", "Antistatic bubble film"),
    ("S016", "01", "No"),
    ("S05", "O1", "No"),
    ("S010", "01", "High temp."),
    ("S20", "O1", "No"),
    ("S19", "01", "No"),
    ("S25", "O1", "No"),
    ("S07", "O1", "No"),
]
# A PCBA advanced item JLCPCB might add to the list.
_NEW_ITEM = {
    "serviceItemCode": "S99",
    "serviceItemNameEn": "New Option",
    "personalizationServiceConfigAccessId": "advanced-s99",
    "childNames": [
        {
            "childCode": "O1",
            "childNameEn": "No",
            "productType": 2,
            "orderRuleFlag": True,
            "doubleFaceFlag": True,
            "defaultCheckedFlag": True,
            "illustrationFlag": False,
            "uploadFlag": False,
            "uploadRemark": None,
        },
        {
            "childCode": "O2",
            "childNameEn": "Yes",
            "productType": 2,
            "orderRuleFlag": True,
            "doubleFaceFlag": True,
            "defaultCheckedFlag": False,
            "illustrationFlag": False,
            "uploadFlag": False,
            "uploadRemark": None,
        },
    ],
}
_SPECIAL_PARTS = 'board_cleaning = "Caution for Special Parts"\n'
_DROPPED_S19 = (
    "pcba.nitrogen_reflow: JLCPCB's form disables Nitrogen reflow soldering "
    "for this order, so the draft leaves it out"
)


class TestAdvancedList:
    def test_whitelist_then_list_are_asked_once_before_upload(self, tmp_path):
        client, config = _clean_run(tmp_path)

        submit.submit(client, config)

        calls = [c for c in client.calls if c.path in (_ADVANCED_GATE, _ADVANCED_LIST)]
        assert [(c.method, c.path, set(c.body), c.host) for c in calls] == [
            ("GET", _ADVANCED_GATE, {"_t"}, CART_HOST),
            ("GET", _ADVANCED_LIST, {"_t"}, CART_HOST),
        ]
        paths = client.paths()
        assert paths.index(_ADVANCED_LIST) < paths.index(_UPLOAD_GERBER)

    def test_closed_whitelist_fails_before_upload_naming_it(self, tmp_path):
        client, config = _clean_run(tmp_path)
        client.responses[_ADVANCED_GATE]["data"] = False

        message = _refused_before_upload(client, config)

        assert message.endswith(
            "  pcba.solder_paste, pcba.conformal_coating, pcba.special_stencil, "
            "pcba.depanel: these options need JLCPCB's PCBA advanced options "
            "permission, which this account does not have; order this board in "
            "the browser"
        )
        assert _ADVANCED_LIST not in client.paths()

    def test_halspa_sends_every_item_in_the_draft_and_the_quote(self, tmp_path):
        client, config = _clean_run(tmp_path)

        result = submit.submit(client, config)

        (form,) = client.bodies(_ADD)
        (quote,) = client.bodies(_QUOTE)
        assert _chosen(_elements(form)) == _HALSPA_ELEMENTS
        assert _elements(quote, "smtGoodRequest") == _elements(form)
        assert result.report["warnings"] == [_SEQUENCE_UNCHECKED]

    def test_analysis_and_price_carry_the_drafts_elements(self, tmp_path):
        client, config = _limited_run(
            tmp_path, _CONFIG + 'board_cleaning = "Dry-ice cleaning"\n'
        )
        _store_advanced(client, "S02", "Dry-ice cleaning")

        submit.submit(client, config)

        (form,) = client.bodies(_ADD)
        (analysis,) = client.bodies(_RESULT)
        (price,) = client.bodies(_PRICE)
        assert ("S02", "O2", "Dry-ice cleaning") in _drafted(client)
        assert _elements(analysis) == _elements(form)
        assert _elements(price, "smtGoodRequest") == _elements(form)

    @pytest.mark.parametrize(
        ("step", "path"),
        [
            ("draft", _ADD),
            ("BOM upload", f"{_UPLOAD_BOM_CPL}?bom"),
            ("BOM analysis", _RESULT),
        ],
    )
    def test_failure_before_the_analysis_names_the_options_the_draft_may_lack(
        self, tmp_path, step, path
    ):
        client, config = _limited_run(
            tmp_path, _CONFIG + 'board_cleaning = "Dry-ice cleaning"\n'
        )
        client.responses[path] = [JlcpcbAPIError("API error (code=500)", 500)]

        error = _submit_error(client, config)

        assert error.step == step
        assert error.report["warnings"][-1] == (
            "draftUrl: JLCPCB stores the PCBA advanced options with the BOM "
            "analysis, which the run did not finish, so the draft may lack "
            "pcba.board_cleaning; start the order again rather than finishing "
            "this draft"
        )

    def test_interrupt_before_the_analysis_prints_the_options_the_draft_may_lack(
        self, tmp_path
    ):
        client, config = _limited_run(
            tmp_path, _CONFIG + 'board_cleaning = "Dry-ice cleaning"\n'
        )
        client.responses[f"{_UPLOAD_BOM_CPL}?bom"] = KeyboardInterrupt()
        progress: list[str] = []

        with pytest.raises(KeyboardInterrupt):
            submit.submit(client, config, progress=progress.append)

        assert progress[-1] == (
            "Warning: draftUrl: JLCPCB stores the PCBA advanced options with the "
            "BOM analysis, which the run did not finish, so the draft may lack "
            "pcba.board_cleaning; start the order again rather than finishing "
            "this draft"
        )

    def test_failure_with_every_option_at_its_default_adds_no_warning(
        self, tmp_path
    ):
        client, config = _clean_run(tmp_path)
        client.responses[_RESULT] = [JlcpcbAPIError("API error (code=500)", 500)]

        error = _submit_error(client, config)

        assert not [w for w in error.report["warnings"] if "advanced" in w]

    def test_element_is_the_listed_item_at_its_child(self, tmp_path):
        client, config = _clean_run(tmp_path)

        submit.submit(client, config)

        (form,) = client.bodies(_ADD)
        assert _element(form, "S010") == _advanced_item(client, "S010") | {
            "uploadError": False,
            "smtAdvancedItemRemarkError": False,
            "childCode": "01",
            "childNameEn": "High temp.",
            "illustrationFlag": False,
            "uploadFlag": False,
            "uploadRemark": None,
            "disabledAll": False,
            "mustSelect": False,
            "exclusiveRequired": False,
        }

    def test_child_other_than_the_default_is_sent_and_quoted(self, tmp_path):
        client, config = _limited_run(
            tmp_path, _CONFIG + 'board_cleaning = "Dry-ice cleaning"\n'
        )
        _store_advanced(client, "S02", "Dry-ice cleaning")

        submit.submit(client, config)

        (quote,) = client.bodies(_QUOTE)
        assert ("S02", "O2", "Dry-ice cleaning") in _drafted(client)
        assert _element(quote, "S02", "smtGoodRequest")["childCode"] == "O2"

    def test_lists_default_is_the_left_out_options_value(self, tmp_path):
        client, config = _clean_run(tmp_path)
        for child in _advanced_item(client, "S03")["childNames"]:
            child["defaultCheckedFlag"] = child["childNameEn"] == "ESD+Cardboard"
        _store_advanced(client, "S03", "ESD+Cardboard")

        result = submit.submit(client, config)

        assert ("S03", "O2", "ESD+Cardboard") in _drafted(client)
        assert result.report["defaultedOptions"]["pcba.packaging"] == "ESD+Cardboard"

    def test_economic_pcba_takes_the_lists_economic_default(self, tmp_path):
        client, config = _economic_run(tmp_path)

        result = submit.submit(client, config)

        assert ("S19", "03", "Yes (for Economic)") in _drafted(client)
        report = result.report
        assert report["defaultedOptions"]["pcba.nitrogen_reflow"] == (
            "Yes (for Economic)"
        )
        assert [w for w in report["warnings"] if "nitrogen" in w] == []
        assert "has changed" not in json.dumps(report)

    def test_plate_type_default_comes_before_the_pcba_types(self, tmp_path):
        client, config = _clean_run(tmp_path)
        _advanced_item(client, "S03")["plateTypePersonalLimits"] = [
            {"plateType": "1", "disabledChildCodes": [], "defaultChildCode": "03"}
        ]
        _store_advanced(client, "S03", "Cardboard packaging")

        result = submit.submit(client, config)

        assert ("S03", "03", "Cardboard packaging") in _drafted(client)
        assert result.report["defaultedOptions"]["pcba.packaging"] == (
            "Cardboard packaging"
        )

    def test_default_the_cli_has_no_value_for_fails_before_upload(self, tmp_path):
        client, config = _clean_run(tmp_path)
        _advanced_child(client, "S03", "Antistatic bubble film")["childNameEn"] = (
            "Bubble film"
        )

        message = _out_of_date_before_upload(client, config)

        assert (
            "pcba.packaging: JLCPCB's Packaging defaults to \"Bubble film\", which "
            "the CLI has no value for, so the CLI's label table is out of date"
        ) in message

    def test_label_the_list_does_not_offer_fails_before_upload(self, tmp_path):
        client, config = _clean_run(tmp_path)
        child = _advanced_child(client, "S010", "High temp.")
        child["childNameEn"] = "High temperature"

        message = _out_of_date_before_upload(client, config)

        assert message.startswith(
            "JLCPCB's PCBA advanced list does not match what the CLI sends:\n"
        )
        assert (
            "pcba.solder_paste: JLCPCB's Solder Paste offers no \"High temp.\", so "
            "the CLI's label table is out of date; it offers \"High temperature\", "
            '"Medium temp.", "Low temp."'
        ) in message

    def test_item_the_config_states_missing_from_the_list_fails(self, tmp_path):
        client, config = _clean_run(tmp_path)
        listed = client.responses[_ADVANCED_LIST]["data"]
        listed.remove(_advanced_item(client, "S010"))

        message = _out_of_date_before_upload(client, config)

        assert (
            "pcba.solder_paste: JLCPCB's PCBA advanced list has no item S010, so "
            "the CLI's table is out of date"
        ) in message

    def test_item_left_out_missing_from_the_list_is_left_out(self, tmp_path):
        client, config = _clean_run(tmp_path)
        listed = client.responses[_ADVANCED_LIST]["data"]
        listed.remove(_advanced_item(client, "S06"))

        result = submit.submit(client, config)

        assert "S06" not in [code for code, _, _ in _drafted(client)]
        assert (
            "pcba.photo_confirmation: JLCPCB's PCBA advanced list has no item "
            "S06, so the draft leaves it out"
        ) in result.report["warnings"]
        assert "pcba.photo_confirmation" not in result.report["defaultedOptions"]

    def test_item_the_cli_does_not_know_is_sent_at_its_default(self, tmp_path):
        client, config = _clean_run(tmp_path)
        client.responses[_ADVANCED_LIST]["data"].append(copy.deepcopy(_NEW_ITEM))

        result = submit.submit(client, config)

        assert _drafted(client)[-1] == ("S99", "O1", "No")
        assert (
            "S99 (New Option): JLCPCB lists a PCBA advanced option the CLI does "
            'not know; the draft sends its default "No"'
        ) in result.report["warnings"]

    def test_item_the_cli_does_not_know_whose_default_needs_a_file_fails(
        self, tmp_path
    ):
        client, config = _clean_run(tmp_path)
        item = copy.deepcopy(_NEW_ITEM)
        item["childNames"][0]["uploadFlag"] = True
        client.responses[_ADVANCED_LIST]["data"].append(item)

        message = _out_of_date_before_upload(client, config)

        assert (
            "S99 (New Option): JLCPCB lists a PCBA advanced option the CLI does "
            'not know, whose default "No" the CLI cannot send'
        ) in message

    def test_item_the_cli_does_not_know_without_a_default_fails(self, tmp_path):
        client, config = _economic_run(tmp_path)
        item = copy.deepcopy(_NEW_ITEM)
        item["childNames"][0]["defaultCheckedFlag"] = False
        client.responses[_ADVANCED_LIST]["data"].append(item)

        message = _out_of_date_before_upload(client, config)

        assert (
            "S99 (New Option): JLCPCB's New Option marks no default for "
            'pcba.type "Economic"'
        ) in message

    def test_left_out_option_without_a_default_for_the_pcba_type_fails(
        self, tmp_path
    ):
        client, config = _economic_run(tmp_path)
        _advanced_child(client, "S06", "No")["defaultCheckedFlag"] = False

        message = _refused_before_upload(client, config)

        assert message.endswith(
            "  pcba.photo_confirmation: missing; JLCPCB's Photo Confirmation "
            'marks no default for pcba.type "Economic"'
        )

    def test_standard_only_child_with_economic_pcba_fails(self, tmp_path):
        client, config = _economic_run(
            tmp_path, _ECONOMIC.replace('"High temp."', '"Medium temp."')
        )

        message = _refused_before_upload(client, config)

        assert message.endswith(
            '  pcba.solder_paste: "Medium temp." needs pcba.type "Standard"'
        )

    def test_child_that_does_not_suit_both_sides_fails(self, tmp_path):
        client, config = _limited_run(
            tmp_path, _CONFIG.replace("depanel = false", "depanel = true")
        )
        _advanced_child(client, "S05", "Yes")["doubleFaceFlag"] = False

        message = _refused_before_upload(client, config)

        assert message.endswith(
            '  pcba.depanel: true needs pcba.side "Top Side" or "Bottom Side"'
        )

    def test_child_the_plate_type_limit_disables_fails(self, tmp_path):
        client, config = _limited_run(
            tmp_path, _CONFIG + 'flying_probe_test = "Yes(Other Design)"\n'
        )
        _advanced_item(client, "S20")["plateTypePersonalLimits"] = [
            {"plateType": 1, "disabledChildCodes": ["O2"], "defaultChildCode": "O1"}
        ]

        message = _refused_before_upload(client, config)

        assert message.endswith(
            '  pcba.flying_probe_test: "Yes(Other Design)" is not offered for '
            "FR-4 boards"
        )

    def test_plate_type_limit_of_another_material_does_not_apply(self, tmp_path):
        client, config = _limited_run(
            tmp_path, _CONFIG + 'flying_probe_test = "Yes(Other Design)"\n'
        )
        _advanced_item(client, "S20")["plateTypePersonalLimits"] = [
            {"plateType": 7, "disabledChildCodes": ["O2"], "defaultChildCode": "O1"}
        ]
        _store_advanced(client, "S20", "Yes(Other Design)")

        submit.submit(client, config)

        assert ("S20", "O2", "Yes(Other Design)") in _drafted(client)

    def test_left_out_option_whose_default_does_not_suit_is_left_out(
        self, tmp_path
    ):
        client, config = _clean_run(tmp_path)
        _advanced_child(client, "S19", "No")["doubleFaceFlag"] = False

        result = submit.submit(client, config)

        assert result.ready
        assert "S19" not in [code for code, _, _ in _drafted(client)]
        assert _DROPPED_S19 in result.report["warnings"]

    def test_item_without_a_default_for_the_pcba_type_is_left_out(self, tmp_path):
        client, config = _economic_run(tmp_path)
        _advanced_child(client, "S19", "Yes (for Economic)")["defaultCheckedFlag"] = (
            False
        )

        result = submit.submit(client, config)

        assert result.ready
        assert "S19" not in [code for code, _, _ in _drafted(client)]
        assert _DROPPED_S19 in result.report["warnings"]
        assert "pcba.nitrogen_reflow" not in result.report["defaultedOptions"]

    def test_child_that_needs_a_file_fails_before_upload(self, tmp_path):
        client, config = _limited_run(
            tmp_path,
            _CONFIG.replace(
                'special_stencil = "No"',
                'special_stencil = "User-specified stencil file(Gerber)"',
            ),
        )

        message = _refused_before_upload(client, config)

        assert message.endswith(
            '  pcba.special_stencil: "User-specified stencil file(Gerber)" needs '
            "a file uploaded with it, which the CLI does not send; order this "
            "board in the browser"
        )

    def test_remark_goes_with_the_child_that_takes_it(self, tmp_path):
        client, config = _limited_run(
            tmp_path, _CONFIG + _SPECIAL_PARTS + 'board_cleaning_remark = "Mind J1"\n'
        )
        _store_advanced(client, "S02", "Caution for Special Parts", "Mind J1")

        submit.submit(client, config)

        (form,) = client.bodies(_ADD)
        element = _element(form, "S02")
        assert (element["childCode"], element["illustrationFlag"]) == ("O3", True)
        assert element["personalRemark"] == "Mind J1"
        assert [
            e["serviceItemCode"] for e in _elements(form) if "personalRemark" in e
        ] == ["S02"]

    def test_child_that_takes_a_remark_without_one_fails_before_upload(
        self, tmp_path
    ):
        client, config = _limited_run(tmp_path, _CONFIG + _SPECIAL_PARTS)

        message = _refused_before_upload(client, config)

        assert message.endswith(
            '  pcba.board_cleaning_remark: missing; pcba.board_cleaning "Caution '
            'for Special Parts" needs a remark'
        )

    def test_remark_of_a_left_out_option_that_takes_none_fails(self, tmp_path):
        client, config = _limited_run(
            tmp_path, _CONFIG + 'bake_components_remark = "Bake 4 h"\n'
        )

        message = _refused_before_upload(client, config)

        assert message.endswith(
            "  pcba.bake_components_remark: applies only when "
            "pcba.bake_components is true"
        )

    def test_remark_the_cli_does_not_expect_fails_before_upload(self, tmp_path):
        client, config = _clean_run(tmp_path)
        _advanced_child(client, "S06", "No")["illustrationFlag"] = True

        message = _out_of_date_before_upload(client, config)

        assert (
            "pcba.photo_confirmation: JLCPCB's Photo Confirmation child \"No\" "
            "takes a remark, so the CLI's table is out of date"
        ) in message

    def test_remark_the_list_no_longer_takes_fails_before_upload(self, tmp_path):
        client, config = _limited_run(
            tmp_path, _CONFIG + _SPECIAL_PARTS + 'board_cleaning_remark = "Mind J1"\n'
        )
        _advanced_child(client, "S02", "Caution for Special Parts")[
            "illustrationFlag"
        ] = False

        message = _out_of_date_before_upload(client, config)

        assert (
            "pcba.board_cleaning: JLCPCB's Board Cleaning child \"Caution for "
            "Special Parts\" takes no remark, so the CLI's table is out of date"
        ) in message

    def test_remark_of_a_left_out_option_at_a_default_that_takes_one_is_sent(
        self, tmp_path
    ):
        client, config = _limited_run(
            tmp_path, _CONFIG + 'bake_components_remark = "Bake 4 h"\n'
        )
        for child in _advanced_item(client, "S15")["childNames"]:
            child["defaultCheckedFlag"] = child["childNameEn"] == "Yes"
        _store_advanced(client, "S15", "Yes", "Bake 4 h")

        result = submit.submit(client, config)

        (form,) = client.bodies(_ADD)
        element = _element(form, "S15")
        assert (element["childCode"], element["personalRemark"]) == ("O2", "Bake 4 h")
        assert result.report["defaultedOptions"]["pcba.bake_components"] is True

    def test_assembly_remark_goes_in_its_item(self, tmp_path):
        client, config = _limited_run(
            tmp_path, _CONFIG + 'remark = "Hand-solder J1 last"\n'
        )
        _store_advanced(client, "S07", "Yes", "Hand-solder J1 last")

        result = submit.submit(client, config)

        (form,) = client.bodies(_ADD)
        element = _element(form, "S07")
        assert (element["childCode"], element["childNameEn"]) == ("O2", "Yes")
        assert element["personalRemark"] == "Hand-solder J1 last"
        assert "pcba.remark" not in result.report["defaultedOptions"]


def _stored_entry(client: FakeClient, code: str) -> dict:
    (entry,) = [e for e in _stored_advanced(client) if e["serviceItemCode"] == code]
    return entry


class TestAdvancedReadBack:
    def test_report_gives_each_items_stored_entry(self, tmp_path):
        client, config = _limited_run(
            tmp_path, _CONFIG + _SPECIAL_PARTS + 'board_cleaning_remark = "Mind J1"\n'
        )
        _store_advanced(client, "S02", "Caution for Special Parts", "Mind J1")

        result = submit.submit(client, config)

        stored = result.report["storedOptions"]
        assert result.report["warnings"] == [_SEQUENCE_UNCHECKED]
        assert stored["pcba.solder_paste"] == {
            "smtPersonalService.S010": _stored_entry(client, "S010")
        }
        cleaning = {"smtPersonalService.S02": _stored_entry(client, "S02")}
        assert stored["pcba.board_cleaning"] == cleaning
        assert stored["pcba.board_cleaning_remark"] == cleaning
        assert stored["pcba.remark"] == {
            "smtPersonalService.S07": _stored_entry(client, "S07")
        }

    def test_item_stored_at_another_child_fails(self, tmp_path):
        client, config = _clean_run(tmp_path)
        _store_advanced(client, "S02", "Dry-ice cleaning")

        error = _submit_error(client, config)

        assert error.step == "read-back"
        assert (
            '  pcba.board_cleaning (smtPersonalService.S02): sent {"childNameEn": '
            '"No", "childCode": "O1", "personalRemark": null}; JLCPCB stored '
            '{"childNameEn": "Dry-ice cleaning", "childCode": "O2", '
            '"personalRemark": null}'
        ) in str(error)
        assert _STOCK not in client.paths()

    def test_item_stored_with_another_remark_fails(self, tmp_path):
        client, config = _limited_run(
            tmp_path, _CONFIG + 'remark = "Hand-solder J1 last"\n'
        )
        _store_advanced(client, "S07", "Yes", "Hand-solder J1")

        error = _submit_error(client, config)

        assert (
            '  pcba.remark (smtPersonalService.S07): sent {"childNameEn": "Yes", '
            '"childCode": "O2", "personalRemark": "Hand-solder J1 last"}; JLCPCB '
            'stored {"childNameEn": "Yes", "childCode": "O2", "personalRemark": '
            '"Hand-solder J1"}'
        ) in str(error)

    def test_remark_stored_for_an_item_sent_without_one_fails(self, tmp_path):
        client, config = _clean_run(tmp_path)
        _store_advanced(client, "S07", "No", "Hand-solder J1")

        error = _submit_error(client, config)

        assert "  pcba.remark (smtPersonalService.S07): sent" in str(error)

    def test_required_item_missing_from_the_read_back_fails(self, tmp_path):
        client, config = _clean_run(tmp_path)
        _store_advanced(client, "S010")

        error = _submit_error(client, config)

        assert error.step == "read-back"
        assert (
            "  pcba.solder_paste (smtPersonalService.S010): could not be checked "
            "against what was sent"
        ) in str(error)
        assert error.report["storedOptions"]["pcba.solder_paste"] == {}

    def test_defaulted_item_missing_from_the_read_back_warns(self, tmp_path):
        client, config = _clean_run(tmp_path)
        _store_advanced(client, "S06")

        result = submit.submit(client, config)

        assert result.ready
        assert result.report["warnings"] == [
            "smtPersonalService.S06: could not be checked against what was sent",
            _SEQUENCE_UNCHECKED,
        ]

    def test_item_the_cli_does_not_know_missing_from_the_read_back_warns(
        self, tmp_path
    ):
        client, config = _clean_run(tmp_path)
        client.responses[_ADVANCED_LIST]["data"].append(copy.deepcopy(_NEW_ITEM))

        result = submit.submit(client, config)

        assert result.ready
        assert (
            "smtPersonalService.S99: could not be checked against what was sent"
        ) in result.report["warnings"]

    def test_stored_item_the_draft_left_out_warns(self, tmp_path):
        client, config = _clean_run(tmp_path)
        _advanced_child(client, "S19", "No")["doubleFaceFlag"] = False

        result = submit.submit(client, config)

        assert result.ready
        assert (
            "smtPersonalService.S19: JLCPCB stores a service the draft did not send"
        ) in result.report["warnings"]

    @pytest.mark.parametrize("stored", [None, "missing"])
    def test_read_back_without_the_items_fails(self, tmp_path, stored):
        client, config = _clean_run(tmp_path)
        if stored is None:
            client.responses[_READ_BACK]["data"]["smtPersonalService"] = None
        else:
            del client.responses[_READ_BACK]["data"]["smtPersonalService"]

        error = _submit_error(client, config)

        assert "the read-back has no smtPersonalService" in str(error)

    def test_stored_item_without_its_code_fails(self, tmp_path):
        client, config = _clean_run(tmp_path)
        del _stored_entry(client, "S06")["serviceItemCode"]

        error = _submit_error(client, config)

        assert "read-back carries no serviceItemCode" in str(error)


def _lead_paste(client: FakeClient, code: str | None) -> None:
    """Have JLCPCB name ``code`` as the PCBA advanced choice an FR-4 board
    with HASL(with lead) forces."""
    client.responses[_ASSEMBLY_MAX]["data"]["leadSmtPersonalCode"] = code


class TestForcedSolderPaste:
    def test_halspa_states_the_forced_choice_and_loads(self, tmp_path):
        client, config = _clean_run(tmp_path)

        result = submit.submit(client, config)

        assert result.ready
        assert ("S010", "01", "High temp.") in _drafted(client)
        assert result.report["forcedOptions"] == {}

    def test_stated_choice_other_than_the_forced_one_fails(self, tmp_path):
        client, config = _limited_run(
            tmp_path, _CONFIG.replace('"High temp."', '"Low temp."')
        )

        message = _refused_before_upload(client, config)

        assert (
            '\n  pcba.solder_paste: "Low temp." is not offered with '
            'pcb.surface_finish "HASL(with lead)", which forces "High temp."'
        ) in message

    def test_left_out_option_takes_the_forced_choice(self, tmp_path):
        client, config = _clean_run(tmp_path)
        _lead_paste(client, "S03,03")
        _store_advanced(client, "S03", "Cardboard packaging")

        result = submit.submit(client, config)

        assert result.ready
        assert ("S03", "03", "Cardboard packaging") in _drafted(client)
        report = result.report
        assert report["forcedOptions"] == {"pcba.packaging": "Cardboard packaging"}
        assert "pcba.packaging" not in report["defaultedOptions"]

    def test_forced_choice_that_is_the_default_is_reported_as_the_default(
        self, tmp_path
    ):
        client, config = _clean_run(tmp_path)
        _lead_paste(client, "S03,O1")

        result = submit.submit(client, config)

        assert result.report["forcedOptions"] == {}
        assert result.report["defaultedOptions"]["pcba.packaging"] == (
            "Antistatic bubble film"
        )

    def test_finish_other_than_leaded_hasl_forces_nothing(self, tmp_path):
        client, config = _limited_run(
            tmp_path, _CONFIG.replace('"HASL(with lead)"', '"LeadFree HASL"')
        )
        _lead_paste(client, "S03,03")
        client.responses[_ADD] = JlcpcbAPIError("stop after the checks")

        error = _submit_error(client, config)

        assert ("S03", "O1", "Antistatic bubble film") in _drafted(client)
        assert error.report["forcedOptions"] == {}

    @pytest.mark.parametrize("code", ["", None, "S03", ",03"])
    def test_code_naming_no_child_forces_nothing(self, tmp_path, code):
        client, config = _limited_run(
            tmp_path, _CONFIG + 'packaging = "ESD+Cardboard"\n'
        )
        _lead_paste(client, code)
        _store_advanced(client, "S03", "ESD+Cardboard")

        result = submit.submit(client, config)

        assert result.ready
        assert ("S03", "O2", "ESD+Cardboard") in _drafted(client)

    def test_forced_child_the_list_lacks_is_an_error(self, tmp_path):
        client, config = _clean_run(tmp_path)
        _lead_paste(client, "S010,09")

        message = _out_of_date_before_upload(client, config)

        assert (
            "\n  pcba.solder_paste: JLCPCB's PCBA advanced list has no child 09 "
            'of item S010, which pcb.surface_finish "HASL(with lead)" forces'
        ) in message

    @pytest.mark.parametrize(
        "data",
        [
            {"smtPcbMaxStencilCounts": 9999999},
            {"smtPcbMaxStencilCounts": 9999999, "leadSmtPersonalCode": ["S010"]},
        ],
    )
    def test_answer_without_a_lead_code_text_is_an_error(self, tmp_path, data):
        client, config = _clean_run(tmp_path)
        client.responses[_ASSEMBLY_MAX]["data"] = data

        with pytest.raises(JlcpcbAPIError, match="leadSmtPersonalCode"):
            submit.submit(client, config)

        assert _UPLOAD_GERBER not in client.paths()


def _trigger(client: FakeClient, code: str, label: str, trigger: str) -> dict:
    """The exclusive trigger of PCBA advanced item ``code``'s child ``label``
    whose triggerNameEn is ``trigger``."""
    child = _advanced_child(client, code, label)
    (found,) = [t for t in child["exclusiveTriggers"] if t["triggerNameEn"] == trigger]
    return found


def _excludes(client: FakeClient, code: str, label: str, by: tuple[str, str]) -> None:
    """Have the list rule out item ``code``'s child ``label`` when item
    ``by[0]`` is at child ``by[1]``."""
    _advanced_child(client, code, label)["exclusiveTriggers"].append(
        {
            "triggerServiceCode": by[0],
            "triggerChildCode": by[1],
            "patchNumMin": None,
            "patchNumMax": None,
            "triggerNameEn": "made up",
        }
    )


_DOUBLE_COATING = _CONFIG.replace(
    'conformal_coating = "No"',
    'conformal_coating = "Double Sides（50-200um）"\n'
    'conformal_coating_remark = "Coat both sides"',
)
_MEDIUM_PASTE = _CONFIG.replace('"High temp."', '"Medium temp."')
_DOUBLE_SIDES_TRIGGER = "Conformal Coating (cleaning included)-Double Sides（50-200um）"


class TestExclusions:
    def test_stated_paste_the_finish_refuses_rules_out_nothing(self, tmp_path):
        client, config = _limited_run(
            tmp_path, _CONFIG.replace('"High temp."', '"Medium temp."')
        )

        message = _refused_before_upload(client, config)

        assert '\n  pcba.solder_paste: "Medium temp." is not offered' in message
        assert "pcba.packaging" not in message

    def test_stated_choice_the_pcba_type_refuses_rules_out_nothing(self, tmp_path):
        client, config = _economic_run(
            tmp_path,
            _ECONOMIC.replace(
                'conformal_coating = "No"',
                'conformal_coating = "Double Sides（50-200um）"\n'
                'conformal_coating_remark = "Coat both sides"',
            ),
        )

        message = _refused_before_upload(client, config)

        assert '\n  pcba.conformal_coating: "Double Sides' in message
        assert "pcba.flying_probe_test" not in message

    def test_left_out_default_the_form_disables_still_rules_out(self, tmp_path):
        client, config = _limited_run(tmp_path)
        _advanced_child(client, "S03", "Antistatic bubble film")["doubleFaceFlag"] = False
        _excludes(client, "S20", "No", ("S03", "O1"))

        message = _refused_before_upload(client, config)

        assert (
            '\n  pcba.flying_probe_test: missing; its default "No" cannot be '
            'combined with pcba.packaging "Antistatic bubble film"; set '
        ) in message

    def test_stated_choice_another_stated_choice_rules_out_fails(self, tmp_path):
        client, config = _limited_run(
            tmp_path, _DOUBLE_COATING + 'flying_probe_test = "No"\n'
        )

        message = _refused_before_upload(client, config)

        assert (
            '\n  pcba.flying_probe_test: "No" cannot be combined with '
            'pcba.conformal_coating "Double Sides（50-200um）"\n'
        ) in message + "\n"

    @pytest.mark.parametrize(
        ("fewest", "most"), [(6, None), (None, 4), ("6", ""), (6, 50), (1, 4)]
    )
    def test_quantity_outside_the_triggers_range_lifts_it(
        self, tmp_path, fewest, most
    ):
        client, config = _limited_run(
            tmp_path, _DOUBLE_COATING + 'flying_probe_test = "No"\n'
        )
        trigger = _trigger(client, "S20", "No", _DOUBLE_SIDES_TRIGGER)
        trigger["patchNumMin"], trigger["patchNumMax"] = fewest, most
        client.responses[_ADD] = JlcpcbAPIError("stop after the checks")

        _submit_error(client, config)

        assert ("S20", "O1", "No") in _drafted(client)

    @pytest.mark.parametrize(
        ("fewest", "most", "orders"),
        [
            (5, 5, "of 5–5 boards"),
            (1, 50, "of 1–50 boards"),
            ("1", None, "of 1 or more boards"),
            (None, 5, "of up to 5 boards"),
            ("", "", None),
            ("many", None, None),
        ],
    )
    def test_quantity_within_the_triggers_range_is_named(
        self, tmp_path, fewest, most, orders
    ):
        client, config = _limited_run(
            tmp_path, _DOUBLE_COATING + 'flying_probe_test = "No"\n'
        )
        trigger = _trigger(client, "S20", "No", _DOUBLE_SIDES_TRIGGER)
        trigger["patchNumMin"], trigger["patchNumMax"] = fewest, most

        message = _refused_before_upload(client, config)

        rule = (
            '\n  pcba.flying_probe_test: "No" cannot be combined with '
            'pcba.conformal_coating "Double Sides（50-200um）"'
        )
        if orders is None:
            assert rule + "\n" in message + "\n"
        else:
            assert f"{rule} for orders {orders}, and pcba.quantity is 5" in message

    def test_left_out_option_whose_default_is_ruled_out_fails(self, tmp_path):
        client, config = _limited_run(tmp_path, _MEDIUM_PASTE)
        _lead_paste(client, "")

        message = _refused_before_upload(client, config)

        assert (
            '\n  pcba.packaging: missing; its default "Antistatic bubble film" '
            'cannot be combined with pcba.solder_paste "Medium temp."; set '
            '"Cardboard packaging" or "ESD+Cardboard"'
        ) in message
        assert "has changed" not in message

    def test_stated_choice_a_left_out_options_default_rules_out_fails(
        self, tmp_path
    ):
        client, config = _limited_run(tmp_path, _DOUBLE_COATING)

        message = _refused_before_upload(client, config)

        assert (
            '\n  pcba.flying_probe_test: missing; its default "No" cannot be '
            'combined with pcba.conformal_coating "Double Sides（50-200um）"; set '
            '"Yes(Other Design)" or "Yes(Easy EDA Design)"'
        ) in message

    def test_left_out_option_without_a_choice_left_names_none(self, tmp_path):
        client, config = _limited_run(tmp_path, _MEDIUM_PASTE)
        _lead_paste(client, "")
        for label in ("Cardboard packaging", "ESD+Cardboard"):
            _excludes(client, "S03", label, ("S010", "02"))

        message = _refused_before_upload(client, config)

        assert (
            '\n  pcba.packaging: missing; its default "Antistatic bubble film" '
            'cannot be combined with pcba.solder_paste "Medium temp.", and '
            "JLCPCB's Packaging offers no other choice for this order"
        ) in message

    def test_stating_a_choice_left_loads_and_is_drafted(self, tmp_path):
        client, config = _limited_run(
            tmp_path, _MEDIUM_PASTE + 'packaging = "ESD+Cardboard"\n'
        )
        _lead_paste(client, "")
        _store_advanced(client, "S010", "Medium temp.")
        _store_advanced(client, "S03", "ESD+Cardboard")

        result = submit.submit(client, config)

        assert result.ready
        drafted = _drafted(client)
        assert ("S03", "O2", "ESD+Cardboard") in drafted
        assert ("S010", "02", "Medium temp.") in drafted

    @pytest.mark.parametrize(("lead", "ready"), [("S010,01", True), ("", False)])
    def test_forced_choice_is_not_ruled_out(self, tmp_path, lead, ready):
        client, config = _clean_run(tmp_path)
        _lead_paste(client, lead)
        _excludes(client, "S010", "High temp.", ("S01", "O1"))

        if ready:
            assert submit.submit(client, config).ready
        else:
            assert (
                '\n  pcba.solder_paste: "High temp." cannot be combined with '
                'pcba.conformal_coating "No"'
            ) in _refused_before_upload(client, config)

    def test_unknown_item_whose_default_is_ruled_out_is_an_error(self, tmp_path):
        client, config = _clean_run(tmp_path)
        item = copy.deepcopy(_NEW_ITEM)
        item["childNames"][0]["exclusiveTriggers"] = [
            {"triggerServiceCode": "S010", "triggerChildCode": "01"}
        ]
        client.responses[_ADVANCED_LIST]["data"].append(item)

        message = _out_of_date_before_upload(client, config)

        assert (
            "\n  S99 (New Option): JLCPCB lists a PCBA advanced option the CLI "
            'does not know, whose default "No" cannot be combined with '
            'pcba.solder_paste "High temp."'
        ) in message

    def test_unknown_items_default_is_named_by_its_list_name(self, tmp_path):
        client, config = _clean_run(tmp_path)
        client.responses[_ADVANCED_LIST]["data"].append(copy.deepcopy(_NEW_ITEM))
        _excludes(client, "S20", "No", ("S99", "O1"))

        message = _refused_before_upload(client, config)

        assert (
            '\n  pcba.flying_probe_test: missing; its default "No" cannot be '
            'combined with S99 (New Option) "No"'
        ) in message

    @pytest.mark.parametrize(
        "triggers",
        [
            None,
            "S010",
            ["S010"],
            [{"triggerServiceCode": "S010", "triggerChildCode": ""}],
            [{"triggerServiceCode": None, "triggerChildCode": "02"}],
        ],
    )
    def test_trigger_without_both_codes_rules_out_nothing(self, tmp_path, triggers):
        client, config = _limited_run(tmp_path, _MEDIUM_PASTE)
        _lead_paste(client, "")
        child = _advanced_child(client, "S03", "Antistatic bubble film")
        child["exclusiveTriggers"] = triggers
        client.responses[_ADD] = JlcpcbAPIError("stop after the checks")

        _submit_error(client, config)

        assert ("S03", "O1", "Antistatic bubble film") in _drafted(client)


def _refusing_draft(client: FakeClient, message: str | None = None, **conflict) -> None:
    """Have JLCPCB refuse the draft's PCBA advanced options with code 5500,
    raised as the web client raises the answer: the fixture's conflict with
    ``conflict``'s fields changed, or ``message`` as its text."""
    answer = _fixture("pcb_goods_add_exclusive")
    answer["message"] = (
        json.dumps(json.loads(answer["message"]) | conflict)
        if message is None
        else message
    )
    with pytest.raises(JlcpcbAPIError) as raised:
        web_client.WebClient._check_success(answer)
    client.responses[_ADD] = raised.value


_REFUSED = "JLCPCB refused the PCBA advanced options (code=5500): "
_DRY_ICE = _CONFIG + 'board_cleaning = "Dry-ice cleaning"\n'


class TestExclusiveRefusal:
    def test_refusal_names_jlcpcbs_conflict_and_the_options_set(self, tmp_path):
        client, config = _limited_run(tmp_path, _DRY_ICE)
        _refusing_draft(client)

        error = _submit_error(client, config)

        assert error.step == "draft"
        assert error.cause.code == 5500
        assert str(error.cause) == (
            f'{_REFUSED}"Board Cleaning-Dry-ice cleaning cannot be combined with '
            'Packaging-Antistatic bubble film."; it names pcba.board_cleaning and '
            "pcba.packaging; the config sets pcba.board_cleaning off JLCPCB's "
            "defaults"
        )
        assert error.report["warnings"][-2:] == [
            "draftUrl: making the draft failed, so it may not exist",
            "draftUrl: JLCPCB stores the PCBA advanced options with the BOM "
            "analysis, which the run did not finish, so the draft may lack "
            "pcba.board_cleaning; start the order again rather than finishing "
            "this draft",
        ]

    @pytest.mark.parametrize(
        ("fewest", "most", "orders"),
        [(1, "10", " for orders of 1–10 boards"), (1, None, ""), ("", 10, "")],
    )
    def test_refusal_with_a_range_of_boards_names_it(
        self, tmp_path, fewest, most, orders
    ):
        client, config = _limited_run(tmp_path, _DRY_ICE)
        _refusing_draft(client, patchNumMin=fewest, patchNumMax=most)

        error = _submit_error(client, config)

        assert (
            "cannot be combined with Packaging-Antistatic bubble film"
            f'{orders}."; it names'
        ) in str(error.cause)

    def test_refusal_in_plain_text_is_quoted(self, tmp_path):
        client, config = _clean_run(tmp_path)
        _refusing_draft(client, "These options cannot go together")

        error = _submit_error(client, config)

        assert str(error.cause) == (
            f'{_REFUSED}"These options cannot go together"; the config sets no '
            "PCBA advanced option off JLCPCB's defaults"
        )

    def test_refusal_names_a_forced_option(self, tmp_path):
        client, config = _clean_run(tmp_path)
        _lead_paste(client, "S03,03")
        _refusing_draft(client)

        error = _submit_error(client, config)

        assert str(error.cause).endswith(
            "; the config sets pcba.packaging off JLCPCB's defaults"
        )

    def test_refusal_names_items_by_their_list_names(self, tmp_path):
        client, config = _clean_run(tmp_path)
        client.responses[_ADVANCED_LIST]["data"].append(copy.deepcopy(_NEW_ITEM))
        _refusing_draft(client, triggerNameEn="New Option-No", targetNameEn="Gone-No")

        error = _submit_error(client, config)

        assert '."; it names S99 (New Option); the config' in str(error.cause)

    def test_other_refusal_of_the_draft_is_jlcpcbs_error(self, tmp_path):
        client, config = _clean_run(tmp_path)
        answer = _fixture("pcb_goods_add_exclusive") | {"code": 5000}
        with pytest.raises(JlcpcbAPIError) as raised:
            web_client.WebClient._check_success(answer)
        client.responses[_ADD] = raised.value

        error = _submit_error(client, config)

        assert error.cause is raised.value

    def test_cli_exits_1_with_the_refusal(self, tmp_path, monkeypatch):
        client, config = _clean_run(tmp_path)
        config.path.write_text(_DRY_ICE)
        _refusing_draft(client)

        result = _invoke(monkeypatch, client, "--config", str(config.path))

        assert result.exit_code == 1
        error = result.stderr.splitlines()[-1]
        assert error.startswith(f"Error: draft failed: {_REFUSED}")
        assert error.endswith(
            "; the config sets pcba.board_cleaning off JLCPCB's defaults"
        )


_TWO_LAYERS = (
    _CONFIG.replace("layers = 4", "layers = 2")
    .replace("inner_copper_weight = 0.5\n", "")
    .replace("specify_stackup = false\n", "")
    .replace('press_fit_holes = "No"\n', "")
)
_TOP_CPL = "Designator,Mid X,Mid Y,Layer,Rotation\r\nD170,213.50,-62.85,T,270.00\r\n"
_ECONOMIC = (
    _CONFIG.replace('type = "Standard"', 'type = "Economic"')
    .replace('"Both Sides"', '"Top Side"')
    .replace('fiducials = "Added by Customer"', 'tooling_holes = "Added by JLCPCB"')
)
# What JLCPCB stores in smtGoodsCache for _ECONOMIC.
_ECONOMIC_CACHE = {
    "pcbAType": 1,
    "patchLocation": "T",
    "fiducials": "no",
    "locaitonHole": "yes",
}


def _assembly_run(tmp_path: Path, config_text: str, *, cpl: str = _CPL, **cache):
    """A clean run with other assembly options: its config, CPL and the
    fields JLCPCB stores in smtGoodsCache."""
    client, config = _clean_run(tmp_path)
    config.path.write_text(config_text)
    config.cpl.path.write_text(cpl)
    client.responses[_READ_BACK]["data"]["smtGoodsCache"].update(cache)
    return client, load_project_config(config.path)


def _heavy_copper_run(
    tmp_path: Path, copper: float = 2.5, *, stored: float | None = None
):
    """A 2-layer 1.6 mm run of heavy copper, with the via plating method it
    takes, which JLCPCB stores as ``stored`` or else as sent."""
    client, config = _board_run(
        tmp_path,
        2,
        _TWO_LAYERS.replace(
            "outer_copper_weight = 1", f"outer_copper_weight = {copper}"
        ).replace('"Not Specified"', '"Conductive Adhesive"'),
        insideCuprumThickness=None,
        cuprumThickness=copper if stored is None else stored,
    )
    _store(client, "VAPG", "Conductive Adhesive")
    return client, config


_NO_PAPER = "edge_plating = false\n"
_PAPER = "edge_plating = false\npaper_between_pcbs = true\n"
_SUPERB = _CONFIG.replace(
    _NO_PAPER, _PAPER + 'appearance_quality = "Superb Quality"\n'
)
# UL marking needs a branded material.
_UL_MARKED = _CONFIG.replace(
    'ul_marking = "No"', 'ul_marking = "Yes (Any Position)"'
).replace('"FR4 TG135"', '"KB6164 - TG135"')
_REPORTED = _CONFIG.replace(
    _NO_PAPER, _NO_PAPER + 'inspection_report = ["Final Inspection Report"]\n'
)


def _not_permitted(key: str, value: str, permission: str, instead: str) -> str:
    return (
        f"{key}: {value} needs JLCPCB's {permission} permission, which this "
        f"account does not have; {instead}"
    )


class TestAccountGates:
    @pytest.mark.parametrize(
        ("gate", "problem"),
        [
            (
                _VIA_GATE,
                _not_permitted(
                    "pcb.via_covering", '"Plugged"', "via covering", 'set "Tented"'
                ),
            ),
            (
                _STANDARD_GATE,
                _not_permitted(
                    "pcba.type", '"Standard"', "Standard PCBA", 'set "Economic"'
                ),
            ),
            (
                _BOTH_SIDES_GATE,
                _not_permitted(
                    "pcba.side",
                    '"Both Sides"',
                    "assembly on both sides",
                    'set "Top Side" or "Bottom Side"',
                ),
            ),
            (
                _PLATE_BRAND_GATE,
                _not_permitted(
                    "pcb.material_type",
                    '"FR4 TG135"',
                    "plate brand",
                    "order this board in the browser",
                ),
            ),
        ],
    )
    def test_closed_gate_of_a_halspa_value_fails_before_upload(
        self, tmp_path, gate, problem
    ):
        client, config = _clean_run(tmp_path)
        client.responses[gate]["data"] = False

        assert problem in _refused_before_upload(client, config)

    def test_values_that_need_no_gate_make_no_gate_call(self, tmp_path):
        # 1 oz copper, Confirm Parts Placement false, no storage, no UL
        # marking, the services' defaults and no inspection report.
        client, config = _clean_run(tmp_path)

        submit.submit(client, config)

        for path in (
            _PERMISSIONS,
            _CONFIRM_GATE,
            _STORAGE_GATE,
            _UL_GATE,
            _REPORT_GATE,
        ):
            assert path not in client.paths()

    def test_tented_vias_make_no_via_covering_call(self, tmp_path):
        client, config = _board_run(
            tmp_path,
            2,
            _TWO_LAYERS.replace('"Plugged"', '"Tented"'),
            insideCuprumThickness=None,
            adornBestrow="\u8fc7\u5b54\u76d6\u6cb9",
        )
        client.responses[_VIA_GATE]["data"] = False

        assert submit.submit(client, config).ready
        assert _VIA_GATE not in client.paths()

    def test_one_side_makes_no_both_sides_call(self, tmp_path):
        client, config = _assembly_run(
            tmp_path,
            _CONFIG.replace('"Both Sides"', '"Top Side"'),
            cpl=_TOP_CPL,
            patchLocation="T",
        )
        client.responses[_BOTH_SIDES_GATE]["data"] = False

        assert submit.submit(client, config).ready
        assert _BOTH_SIDES_GATE not in client.paths()

    def test_economic_makes_no_standard_call(self, tmp_path):
        client, config = _economic_run(tmp_path)
        client.responses[_STANDARD_GATE]["data"] = False

        assert submit.submit(client, config).ready
        assert _STANDARD_GATE not in client.paths()

    def test_confirm_parts_placement_needs_its_gate(self, tmp_path):
        client, config = _limited_run(
            tmp_path,
            _CONFIG.replace(
                "confirm_parts_placement = false", "confirm_parts_placement = true"
            ),
        )
        client.responses[_CONFIRM_GATE]["data"] = False

        assert _not_permitted(
            "pcba.confirm_parts_placement",
            "true",
            "Confirm Parts Placement",
            "set false",
        ) in _refused_before_upload(client, config)

    def test_either_storage_needs_the_one_storage_gate(self, tmp_path):
        client, config = _limited_run(
            tmp_path, _CONFIG + "stencil_storage = true\nfixture_storage = true\n"
        )
        client.responses[_STORAGE_GATE]["data"] = False

        message = _refused_before_upload(client, config)

        for key in ("pcba.stencil_storage", "pcba.fixture_storage"):
            assert _not_permitted(
                key, "true", "stencil and fixture storage", "set false"
            ) in message
        assert client.paths().count(_STORAGE_GATE) == 1

    def test_open_gates_let_their_values_through(self, tmp_path):
        client, config = _assembly_run(
            tmp_path,
            _CONFIG.replace(
                "confirm_parts_placement = false", "confirm_parts_placement = true"
            )
            + "stencil_storage = true\n",
            confirmFile=True,
            steelBackOrderFlag=True,
        )

        assert submit.submit(client, config).ready
        assert _CONFIRM_GATE in client.paths()
        assert _STORAGE_GATE in client.paths()

    def test_heavy_copper_needs_its_permission(self, tmp_path):
        client, config = _heavy_copper_run(tmp_path)
        client.responses[_PERMISSIONS]["data"]["cuprum_thickness_limit"] = False

        assert _not_permitted(
            "pcb.outer_copper_weight", "2.5 oz", "heavy copper", "set 1 or 2"
        ) in _refused_before_upload(client, config)

    def test_heavy_copper_permission_is_asked_by_its_code(self, tmp_path):
        client, config = _heavy_copper_run(tmp_path)

        assert submit.submit(client, config).ready
        assert client.bodies(_PERMISSIONS) == [["cuprum_thickness_limit"]]

    @pytest.mark.parametrize(
        ("path", "data", "named"),
        [
            (_VIA_GATE, "yes", "via covering permission"),
            (_PLATE_BRAND_GATE, None, "plate brand permission"),
            (_PERMISSIONS, {}, "cuprum_thickness_limit"),
        ],
    )
    def test_gate_answer_of_another_shape_is_an_error(
        self, tmp_path, path, data, named
    ):
        client, config = _heavy_copper_run(tmp_path)
        client.responses[path]["data"] = data

        with pytest.raises(JlcpcbAPIError, match=named):
            submit.submit(client, config)

        assert _UPLOAD_GERBER not in client.paths()

    def test_ul_marking_needs_its_whitelist(self, tmp_path):
        client, config = _limited_run(tmp_path, _UL_MARKED)
        client.responses[_UL_GATE]["data"]["ulConfigInfo"]["whiteListFlag"] = False

        assert _not_permitted(
            "pcb.ul_marking", '"Yes (Any Position)"', "UL marking", 'set "No"'
        ) in _refused_before_upload(client, config)

    def test_ul_marking_on_the_whitelist_is_sent(self, tmp_path):
        client, config = _limited_run(tmp_path, _UL_MARKED)
        _store(client, "UL", "Yes (Any Position)")
        _store(client, "OR_BR", "KB")
        client.responses[_READ_BACK]["data"]["pcbGoods"]["showTagValue"] = (
            "KB6164 - TG135"
        )

        assert submit.submit(client, config).ready
        assert client.paths().count(_UL_GATE) == 1
        assert ("UL", "无要求", "Yes (Any Position)") in _sent(client)

    def test_ul_answer_without_its_flag_is_an_error(self, tmp_path):
        client, config = _limited_run(tmp_path, _UL_MARKED)
        del client.responses[_UL_GATE]["data"]["ulConfigInfo"]

        with pytest.raises(JlcpcbAPIError, match="UL marking permission"):
            submit.submit(client, config)

        assert _UPLOAD_GERBER not in client.paths()

    def test_superb_quality_and_paper_between_pcbs_need_their_permission(
        self, tmp_path
    ):
        client, config = _limited_run(tmp_path, _SUPERB)
        client.responses[_PERMISSIONS]["data"]["smt_paper_limit"] = False

        message = _refused_before_upload(client, config)

        assert _not_permitted(
            "pcb.paper_between_pcbs", "true", "Paper between PCBs", "set false"
        ) in message
        assert _not_permitted(
            "pcb.appearance_quality",
            '"Superb Quality"',
            "Paper between PCBs",
            'set "IPC Class 2 Standard"',
        ) in message
        assert client.bodies(_PERMISSIONS) == [["smt_paper_limit"]]

    def test_permissions_are_asked_by_their_codes_in_one_call(self, tmp_path):
        client, config = _heavy_copper_run(tmp_path)
        config.path.write_text(config.path.read_text().replace(_NO_PAPER, _PAPER))
        client.responses[_PERMISSIONS]["data"]["smt_paper_limit"] = False

        _refused_before_upload(client, load_project_config(config.path))

        assert client.bodies(_PERMISSIONS) == [
            ["cuprum_thickness_limit", "smt_paper_limit"]
        ]

    def test_changed_default_needs_its_permission(self, tmp_path):
        client, config = _clean_run(tmp_path)
        _make_default(client, "PPBP", "Yes")
        client.responses[_PERMISSIONS]["data"]["smt_paper_limit"] = False

        assert _not_permitted(
            "pcb.paper_between_pcbs", "true", "Paper between PCBs", "set false"
        ) in _refused_before_upload(client, config)

    def test_inspection_report_needs_its_whitelist(self, tmp_path):
        client, config = _limited_run(tmp_path, _REPORTED)
        client.responses[_REPORT_GATE]["data"] = False

        assert _not_permitted(
            "pcb.inspection_report",
            '["Final Inspection Report"]',
            "inspection report",
            "set []",
        ) in _refused_before_upload(client, config)

    def test_inspection_report_on_the_whitelist_is_sent(self, tmp_path):
        client, config = _limited_run(tmp_path, _REPORTED)
        _store(client, "IR", "Final Inspection Report")

        assert submit.submit(client, config).ready
        assert client.paths().count(_REPORT_GATE) == 1


class TestServerConfig:
    def test_values_are_asked_in_one_call_before_upload(self, tmp_path):
        client, config = _clean_run(tmp_path)

        submit.submit(client, config)

        assert client.bodies(_SERVER_CONFIG) == [_SERVER_KEYS]

    @pytest.mark.parametrize("key", [_CONFIRM_MONEY_KEY, _REPORT_MINIMUM_KEY])
    def test_value_that_is_not_a_number_is_an_error(self, tmp_path, key):
        client, config = _clean_run(tmp_path)
        client.responses[_SERVER_CONFIG]["data"][key] = "many"

        named = f"server config carries no number in {key}"
        with pytest.raises(JlcpcbAPIError, match=named):
            submit.submit(client, config)

        assert _UPLOAD_GERBER not in client.paths()


_NAN_YA = _CONFIG.replace('"FR4 TG135"', '"Nan Ya NP-155F"')
# The materials HALSPA's material list offers, in its order.
_HALSPA_MATERIALS = (
    '"FR4 TG135", "FR4 TG155", "Nan Ya NP-140F", "KB6164 - TG135", '
    '"Nan Ya NP-155F", "KB-6165 - TG155"'
)


def _branded_run(tmp_path: Path, config_text: str = _NAN_YA):
    """A run of HALSPA on Nan Ya NP-155F, which JLCPCB stores as sent but
    for the brand, which it returns null as it did for HALSPA."""
    client, config = _limited_run(tmp_path, config_text)
    client.responses[_READ_BACK]["data"]["pcbGoods"]["showTagValue"] = (
        "Nan Ya NP-155F"
    )
    _store(client, "FT155", "FR-4 TG155")
    _store(client, "OR_BR", "台湾南亚")
    return client, config


class TestMaterialList:
    def test_list_is_asked_before_upload_for_the_board_as_an_example_order(
        self, tmp_path
    ):
        client, config = _clean_run(tmp_path)

        submit.submit(client, config)

        assert [call for call in client.calls if call.path == _MATERIALS] == [
            Call(
                "POST",
                _MATERIALS,
                {
                    "plateType": 1,
                    "stencilPly": 1.6,
                    "stencilLayer": 4,
                    "orderType": "example",
                    "adornPut": "HASL(with lead)",
                    "cuprumThickness": 1,
                    "insideCuprumThickness": 0.5,
                    "madeSmt": True,
                    "halfHole": False,
                },
                CART_HOST,
            )
        ]

    def test_list_follows_the_plate_brand_gate_asked_without_a_body(
        self, tmp_path
    ):
        client, config = _clean_run(tmp_path)

        submit.submit(client, config)

        gates = [call for call in client.calls if call.path == _PLATE_BRAND_GATE]
        assert gates == [Call("POST", _PLATE_BRAND_GATE, None, CART_HOST)]
        assert client.paths().index(_PLATE_BRAND_GATE) < client.paths().index(
            _MATERIALS
        )

    def test_closed_plate_brand_gate_asks_for_no_list(self, tmp_path):
        client, config = _clean_run(tmp_path)
        client.responses[_PLATE_BRAND_GATE]["data"] = False

        _refused_before_upload(client, config)

        assert _MATERIALS not in client.paths()

    def test_two_layer_castellated_board_asks_without_inner_copper(self, tmp_path):
        client, config = _two_layer_run(
            tmp_path, _HALSPA_SIZE, _CASTELLATED, **_STORED_CASTELLATED
        )

        assert submit.submit(client, config).ready

        (body,) = client.bodies(_MATERIALS)
        assert (body["stencilLayer"], body["insideCuprumThickness"]) == (2, None)
        assert body["halfHole"] is True

    def test_branded_material_sends_its_brand_and_services(self, tmp_path):
        client, config = _branded_run(tmp_path)

        assert submit.submit(client, config).ready

        (form,) = client.bodies(_ADD)
        goods = form["pcbGoods"]
        assert (goods["showTagValue"], goods["orderPlateBrandName"]) == (
            "Nan Ya NP-155F",
            "台湾南亚",
        )
        assert ("FT155", "TG155", "FR-4 TG155") in _sent(client)
        assert ("OR_BR", "台湾南亚", "台湾南亚") in _sent(client)
        assert {
            "serviceConfigCode": "FT155",
            "configOptionShow": "FR-4 TG155",
        } in goods["advancedOptionsActive"]

    def test_first_quote_carries_the_material(self, tmp_path):
        client, config = _branded_run(tmp_path)

        submit.submit(client, config)

        quote = client.bodies(_QUOTE)[0]
        pcb = quote["pcbGoodsRequest"]
        assert (pcb["showTagValue"], pcb["orderPlateBrandName"]) == (
            "Nan Ya NP-155F",
            "台湾南亚",
        )
        shown = {
            (entry["serviceConfigShow"], entry["configOptionShow"])
            for entry in quote["orderServiceConfigVos"]
        }
        assert ("Material Type", "FR-4 TG155") in shown
        assert ("order_plate_brand", "台湾南亚") in shown

    def test_null_brand_passes_where_its_services_are_stored_as_sent(
        self, tmp_path
    ):
        client, config = _branded_run(tmp_path)

        result = submit.submit(client, config)

        assert client.responses[_READ_BACK]["data"]["pcbGoods"][
            "orderPlateBrandName"
        ] is None
        assert result.ready
        assert result.report["storedOptions"]["pcb.material_type"] == {
            "pcbGoods.showTagValue": "Nan Ya NP-155F",
            "orderServiceAddCartVos.FT155": [_stored_service(client, "FT155")],
            "orderServiceAddCartVos.OR_BR": [_stored_service(client, "OR_BR")],
        }

    def test_material_the_list_does_not_offer_fails_naming_the_offered_ones(
        self, tmp_path
    ):
        client, config = _limited_run(
            tmp_path, _CONFIG.replace('"FR4 TG135"', '"FR4 TG170"')
        )

        message = _refused_before_upload(client, config)

        assert (
            "\n  pcb.material_type: JLCPCB's material list offers no \"FR4 TG170\" "
            f"for this board; choose one of: {_HALSPA_MATERIALS}"
        ) in message

    @pytest.mark.parametrize(
        ("field", "value"), [("plateThicknesses", "1.20"), ("stencilLayer", "6")]
    )
    def test_material_whose_brand_lists_no_such_board_fails(
        self, tmp_path, field, value
    ):
        client, config = _limited_run(
            tmp_path, _CONFIG.replace('"FR4 TG135"', '"KB6164 - TG135"')
        )
        for entry in _materials(client):
            if entry["orderPlateBrandName"] == "KB":
                entry[field] = value

        message = _refused_before_upload(client, config)

        assert (
            '\n  pcb.material_type: JLCPCB lists "KB6164 - TG135", but no '
            "material of its brand for 1.6 mm 4-layer boards, so the form does "
            'not quote it; choose one of: "FR4 TG135", "FR4 TG155", '
            '"Nan Ya NP-140F", "Nan Ya NP-155F"'
        ) in message

    def test_brand_that_lists_the_board_for_another_material_passes(
        self, tmp_path
    ):
        # efabb (~27846-27862) quotes once any entry of the brand lists the
        # board's thickness and layer count; KB6164 lists 1.2 and 1.6 mm.
        client, config = _limited_run(
            tmp_path,
            _CONFIG.replace('"FR4 TG135"', '"KB6164 - TG135"').replace(
                "thickness = 1.6", "thickness = 2.0"
            ),
        )
        client.responses[_READ_BACK]["data"]["pcbGoods"].update(
            showTagValue="KB6164 - TG135", stencilPly=2.0
        )
        _store(client, "OR_BR", "KB")

        assert submit.submit(client, config).ready

    @pytest.mark.parametrize("data", [[], None])
    def test_empty_list_offers_no_material(self, tmp_path, data):
        client, config = _clean_run(tmp_path)
        client.responses[_MATERIALS]["data"] = data

        assert (
            "\n  pcb.material_type: JLCPCB's material list offers no material "
            "for this board"
        ) in _refused_before_upload(client, config)

    @pytest.mark.parametrize(
        ("data", "named"),
        [
            ({"showTagValue": "FR4 TG135"}, "material list carries no data list"),
            ([{"tagValue": "TG155"}], "material list carries no showTagValue"),
            (
                [{**_fixture("plate_brands")["data"][0], "plateThicknesses": 1.6}],
                "material list carries plateThicknesses that is not text",
            ),
        ],
    )
    def test_answer_of_another_shape_is_an_error(self, tmp_path, data, named):
        client, config = _clean_run(tmp_path)
        client.responses[_MATERIALS]["data"] = data

        with pytest.raises(JlcpcbAPIError, match=named):
            submit.submit(client, config)

        assert _UPLOAD_GERBER not in client.paths()

    def test_stored_material_other_than_sent_fails(self, tmp_path):
        client, config = _clean_run(tmp_path)
        client.responses[_READ_BACK]["data"]["pcbGoods"]["showTagValue"] = (
            "FR4 TG155"
        )

        error = _submit_error(client, config)

        assert error.step == "read-back"
        assert (
            '  pcb.material_type (pcbGoods.showTagValue): sent "FR4 TG135"; '
            'JLCPCB stored "FR4 TG155"'
        ) in str(error)

    def test_material_service_stored_with_another_option_fails(self, tmp_path):
        client, config = _clean_run(tmp_path)
        _store(client, "FT155", "FR-4 TG155")

        error = _submit_error(client, config)

        assert error.step == "read-back"
        assert (
            "  pcb.material_type (orderServiceAddCartVos.FT155): sent "
            '["FR4-Standard TG 135-140"], stored as ["无要求"]; JLCPCB stored '
            '["TG155"]'
        ) in str(error)


_MEDICAL = _CONFIG.replace(
    '"Industrial/Consumer electronics"', '"Medical"\nkelvin_test = true'
)
_SMALL_VIA = _TWO_LAYERS.replace(
    '"0.3mm/(0.4/0.45mm)"', '"0.2mm/(0.3/0.35mm)"\nkelvin_test = true'
)
_TG155_HEAVY_COPPER = (
    _TWO_LAYERS.replace("thickness = 1.6", "thickness = 2.0")
    .replace("outer_copper_weight = 1", "outer_copper_weight = 3.5")
    .replace('"Not Specified"', '"Conductive Adhesive"')
    .replace('"FR4 TG135"', '"FR4 TG155"')
)


class TestMaterialRules:
    def test_ul_marking_with_a_generic_material_fails_naming_the_branded_ones(
        self, tmp_path
    ):
        client, config = _limited_run(
            tmp_path, _UL_MARKED.replace('"KB6164 - TG135"', '"FR4 TG135"')
        )

        message = _refused_before_upload(client, config)

        assert (
            '\n  pcb.material_type: "FR4 TG135" is a generic material, which '
            'pcb.ul_marking "Yes (Any Position)" rules out; choose one of: '
            '"Nan Ya NP-140F", "KB6164 - TG135", "Nan Ya NP-155F", '
            '"KB-6165 - TG155"'
        ) in message

    def test_medical_on_four_layers_needs_tg155_or_higher(self, tmp_path):
        client, config = _limited_run(tmp_path, _MEDICAL)

        message = _refused_before_upload(client, config)

        assert (
            '\n  pcb.material_type: "FR4 TG135" is below TG155, which '
            'pcb.product_type "Medical" needs from 4 layers; choose one of: '
            '"FR4 TG155", "Nan Ya NP-155F", "KB-6165 - TG155"'
        ) in message

    def test_medical_on_two_layers_takes_any_material(self, tmp_path):
        client, config = _board_run(
            tmp_path,
            2,
            _MEDICAL.replace("layers = 4", "layers = 2")
            .replace("inner_copper_weight = 0.5\n", "")
            .replace("specify_stackup = false\n", "")
            .replace('press_fit_holes = "No"\n', ""),
            insideCuprumThickness=None,
            orderProductType=3,
        )
        _store(client, "4WKT", "Yes")

        assert submit.submit(client, config).ready

    def test_small_via_needs_tg155_or_tg170_on_two_layers(self, tmp_path):
        client, config = _limited_run(tmp_path, _SMALL_VIA, layers=2)

        message = _refused_before_upload(client, config)

        assert (
            '\n  pcb.material_type: "FR4 TG135" is not TG155 or TG170, which '
            'pcb.min_via_hole "0.2mm/(0.3/0.35mm)" needs; choose one of: '
            '"FR4 TG155", "Nan Ya NP-155F", "KB-6165 - TG155"'
        ) in message

    def test_tg155_on_a_two_layer_2_mm_board_of_heavy_copper_fails(self, tmp_path):
        client, config = _limited_run(tmp_path, _TG155_HEAVY_COPPER, layers=2)

        message = _refused_before_upload(client, config)

        assert (
            '\n  pcb.material_type: "FR4 TG155" is TG155, which is not offered '
            "on 2-layer 2.0 mm boards with 3.5 oz outer copper; choose one of: "
            '"FR4 TG135", "Nan Ya NP-140F", "KB6164 - TG135"'
        ) in message


_SPECIFIED = _CONFIG.replace(
    "specify_stackup = false",
    'specify_stackup = true\nlayer_stackup = "JLC04161H-7628"\n'
    'impedance_control = "No requirement"',
)
# The 6-layer board of Unit 5's happy path: TG155 on a named stackup.
_SIX_LAYERS_SPECIFIED = _SIX_LAYERS.replace('"FR4 TG135"', '"FR4 TG155"').replace(
    "specify_stackup = false",
    'specify_stackup = true\nlayer_stackup = "JLC06161H-3313"\n'
    'impedance_control = "No requirement"',
)
_STACKUP_UNCHECKED = (
    "pcbGoods.impedanceTemplateCode: JLCPCB's read-back returns the stackup "
    "code null, so pcb.layer_stackup could not be checked"
)


def _stackup_run(tmp_path: Path, config_text: str = _SPECIFIED):
    """A run of HALSPA on a named stackup, which JLCPCB stores as the cart
    showed it: impedanceFlag "yes" and the code null, with Impedance Control
    and its report as sent."""
    client, config = _limited_run(tmp_path, config_text)
    client.responses[_READ_BACK]["data"]["pcbGoods"]["impedanceFlag"] = "yes"
    _store(client, "IM_TR", "No requirement")
    _store(client, "ITR", "No")
    return client, config


def _stackups(client: FakeClient) -> list[dict]:
    return client.responses[_STACKUPS]["data"]


class TestLayerStackup:
    def test_list_is_asked_before_upload_for_the_board(self, tmp_path):
        client, config = _clean_run(tmp_path)

        submit.submit(client, config)

        assert [call for call in client.calls if call.path == _STACKUPS] == [
            Call(
                "POST",
                _STACKUPS,
                {
                    "plateType": 1,
                    "cuprumThickness": 1,
                    "insideCuprumThickness": 0.5,
                    "stencilLayer": 4,
                    "stencilPly": 1.6,
                    "delamination": False,
                },
                CART_HOST,
            )
        ]

    def test_two_layer_board_asks_for_no_list(self, tmp_path):
        client, config = _board_run(
            tmp_path, 2, _TWO_LAYERS, insideCuprumThickness=None
        )

        assert submit.submit(client, config).ready
        assert _STACKUPS not in client.paths()

    def test_six_layer_board_on_a_named_stackup_reaches_the_draft(self, tmp_path):
        client, config = _board_run(
            tmp_path,
            6,
            _SIX_LAYERS_SPECIFIED,
            adornPut="ENIG-RoHS",
            adornBestrow="过孔开窗",
            goldThickness=2.0,
            showTagValue="FR4 TG155",
            impedanceFlag="yes",
        )
        client.responses[_STACKUPS] = _fixture("stackups_6_layers")
        _store(client, "FT155", "FR-4 TG155")
        _store(client, "IM_TR", "No requirement")
        _store(client, "ITR", "No")

        result = submit.submit(client, config)

        (form,) = client.bodies(_ADD)
        goods = form["pcbGoods"]
        fields = ("showTagValue", "orderPlateBrandName", "impedanceFlag")
        expected = ("FR4 TG155", "无要求", "yes")
        assert tuple(goods[k] for k in fields) == expected
        assert goods["impedanceTemplateCode"] == "templateCode-12"
        assert ("FT155", "TG155", "FR-4 TG155") in _sent(client)
        assert ("OR_BR", "无要求", "No") in _sent(client)
        pcb = client.bodies(_QUOTE)[0]["pcbGoodsRequest"]
        assert tuple(pcb[k] for k in fields) == expected
        assert pcb["impedanceTemplateCode"] == "templateCode-12"
        assert result.ready
        assert _STACKUP_UNCHECKED in result.report["warnings"]
        assert result.report["storedOptions"]["pcb.layer_stackup"] == {
            "pcbGoods.impedanceTemplateCode": None
        }

    def test_named_stackup_the_list_does_not_offer_fails(self, tmp_path):
        client, config = _stackup_run(
            tmp_path, _SPECIFIED.replace("JLC04161H-7628", "JLC04161H-9999")
        )

        assert (
            '\n  pcb.layer_stackup: JLCPCB\'s stackup list offers no '
            '"JLC04161H-9999" for this board; choose one of: "No requirement", '
            '"JLC04161H-7628", "JLC04161H-3313", "JLC04161H-1080", '
            '"JLC04161H-2116A"'
        ) in _refused_before_upload(client, config)

    @pytest.mark.parametrize("data", [[], None])
    def test_specified_stackup_with_an_empty_list_fails(self, tmp_path, data):
        client, config = _stackup_run(tmp_path)
        client.responses[_STACKUPS]["data"] = data

        assert (
            "\n  pcb.specify_stackup: JLCPCB's stackup list offers no stackup for "
            "this board; set false"
        ) in _refused_before_upload(client, config)

    def test_material_the_stackup_does_not_take_fails(self, tmp_path):
        client, config = _stackup_run(
            tmp_path, _SPECIFIED.replace('"FR4 TG135"', '"Nan Ya NP-155F"')
        )
        (stackup,) = [s for s in _stackups(client) if s["showName"] == "JLC04161H-7628"]
        stackup["unsupportedPlateBrandTagList"] = [
            {"brandName": "台湾南亚", "tagValue": "TG155"}
        ]

        assert (
            '\n  pcb.material_type: "Nan Ya NP-155F" is not offered with '
            'pcb.layer_stackup "JLC04161H-7628"; choose one of: "FR4 TG135", '
            '"FR4 TG155", "Nan Ya NP-140F", "KB6164 - TG135", "KB-6165 - TG155"'
        ) in _refused_before_upload(client, config)

    def test_brand_unsupported_by_another_stackup_passes(self, tmp_path):
        client, config = _stackup_run(tmp_path)
        (other,) = [s for s in _stackups(client) if s["showName"] == "JLC04161H-1080"]
        other["unsupportedPlateBrandTagList"] = [
            {"brandName": "无要求", "tagValue": "无要求"}
        ]

        assert submit.submit(client, config).ready

    def test_special_stackup_rules_out_economic_pcba(self, tmp_path):
        client, config = _economic_run(
            tmp_path,
            _ECONOMIC.replace(
                "specify_stackup = false",
                'specify_stackup = true\nlayer_stackup = "JLC04161H-3313"\n'
    'impedance_control = "No requirement"',
            ),
        )

        assert (
            '\n  pcba.type: "Economic" is not offered with pcb.layer_stackup '
            '"JLC04161H-3313", a special stackup; set "Standard"'
        ) in _refused_before_upload(client, config)

    def test_unspecified_stackup_sends_no_code(self, tmp_path):
        client, config = _clean_run(tmp_path)

        result = submit.submit(client, config)

        (form,) = client.bodies(_ADD)
        assert form["pcbGoods"]["impedanceTemplateCode"] is None
        assert _STACKUP_UNCHECKED not in result.report["warnings"]

    def test_stored_flag_other_than_sent_fails(self, tmp_path):
        client, config = _stackup_run(tmp_path)
        client.responses[_READ_BACK]["data"]["pcbGoods"]["impedanceFlag"] = "no"

        error = _submit_error(client, config)

        assert error.step == "read-back"
        assert (
            '  pcb.specify_stackup (pcbGoods.impedanceFlag): sent "yes"; JLCPCB '
            'stored "no"'
        ) in str(error)

    def test_stored_code_other_than_sent_fails(self, tmp_path):
        client, config = _stackup_run(tmp_path)
        client.responses[_READ_BACK]["data"]["pcbGoods"]["impedanceTemplateCode"] = (
            "templateCode-3"
        )

        error = _submit_error(client, config)

        assert error.step == "read-back"
        assert (
            "  pcb.layer_stackup (pcbGoods.impedanceTemplateCode): sent "
            '"templateCode-2"; JLCPCB stored "templateCode-3"'
        ) in str(error)

    @pytest.mark.parametrize(
        ("entry", "named"),
        [
            ({"impedanceTemplateCode": "templateCode-1"}, "carries no showName"),
            ({"showName": "No requirement"}, "carries no impedanceTemplateCode"),
            (
                {
                    "showName": "No requirement",
                    "impedanceTemplateCode": "templateCode-1",
                    "laminationType": 1,
                    "unsupportedPlateBrandTagList": [{"brandName": "KB"}],
                },
                "carries no tagValue",
            ),
            (
                {
                    "showName": "No requirement",
                    "impedanceTemplateCode": "templateCode-1",
                    "laminationType": 1,
                    "defaultFlag": "yes",
                },
                "carries no true or false in defaultFlag",
            ),
        ],
    )
    def test_answer_of_another_shape_is_an_error(self, tmp_path, entry, named):
        client, config = _clean_run(tmp_path)
        client.responses[_STACKUPS]["data"] = [entry]

        with pytest.raises(JlcpcbAPIError, match=f"stackup list {named}"):
            submit.submit(client, config)

        assert _UPLOAD_GERBER not in client.paths()


_HALSPA_STACKUPS = (
    '"No requirement", "JLC04161H-7628", "JLC04161H-3313", "JLC04161H-1080", '
    '"JLC04161H-2116A"'
)


def _default_stackup(client: FakeClient) -> dict:
    (default,) = [s for s in _stackups(client) if s["defaultFlag"]]
    return default


_FORCED = (
    "\n  pcb.specify_stackup: JLCPCB's stackup list has no default stackup "
    "free for example orders, so the form specifies one; set true and choose "
    f"pcb.layer_stackup from: {_HALSPA_STACKUPS}"
)


class TestForcedStackup:
    def test_list_without_a_default_forces_a_stackup_before_upload(self, tmp_path):
        client, config = _clean_run(tmp_path)
        _default_stackup(client)["defaultFlag"] = False

        assert _FORCED in _refused_before_upload(client, config)

    def test_default_with_a_fee_on_example_orders_forces_a_stackup(self, tmp_path):
        client, config = _clean_run(tmp_path)
        _default_stackup(client)["pricePanelFixedFeeVO"]["fixedFeeFlag"] = True

        assert _FORCED in _refused_before_upload(client, config)

    @pytest.mark.parametrize("order_type", ["example", "batch"])
    def test_default_with_a_fee_on_batch_orders_passes(self, tmp_path, order_type):
        # The form judges the list when it fetches it, before the first
        # quote and so on an example order; a quote's order type does not
        # fetch it again (efabb ~35206-35212).
        client, config = _clean_run(tmp_path)
        _default_stackup(client)["pricePanelFixedFeeVO"]["fixedFeeFlagBatch"] = True
        _quoted(client, order_type)

        assert submit.submit(client, config).ready

    @pytest.mark.parametrize("data", [[], None])
    def test_empty_list_forces_no_stackup(self, tmp_path, data):
        # efabb ~28524 forces a stackup only from a non-empty list.
        client, config = _clean_run(tmp_path)
        client.responses[_STACKUPS]["data"] = data

        assert submit.submit(client, config).ready

    def test_default_without_fees_is_free(self, tmp_path):
        client, config = _clean_run(tmp_path)
        _default_stackup(client)["pricePanelFixedFeeVO"] = None
        _quoted(client, "batch")

        assert submit.submit(client, config).ready

    def test_specified_stackup_passes_a_list_without_a_free_default(
        self, tmp_path
    ):
        client, config = _stackup_run(tmp_path)
        _default_stackup(client)["defaultFlag"] = False

        assert submit.submit(client, config).ready


def _batch_materials(client: FakeClient) -> dict:
    """Have the material list answer the example order with the fixture's
    list and the batch order with a copy, which the caller changes."""
    example = client.responses[_MATERIALS]
    batch = copy.deepcopy(example)
    client.responses[_MATERIALS] = [example, batch]
    return batch


def _quoted_options(client: FakeClient) -> set[str]:
    return {
        e["configOptionAccessId"]
        for e in _quote_request(client)["orderServiceConfigVos"]
    }


_TEN_PERCENT = "±10% (±5Ω if value≤50Ω)"
_IMPEDANCE_10 = _SPECIFIED.replace('"No requirement"', f'"{_TEN_PERCENT}"')
_IMPEDANCE_GATE = "impedance_tolerance_white_list"


def _ten_percent_run(tmp_path: Path, pcb: str = ""):
    """A run of HALSPA on a named stackup with Impedance Control ±10% and
    these more [pcb] lines, which JLCPCB stores as sent."""
    client, config = _stackup_run(
        tmp_path, _IMPEDANCE_10.replace(_NO_PAPER, _NO_PAPER + pcb)
    )
    _store(client, "IM_TR", _TEN_PERCENT)
    return client, config


class TestImpedanceControl:
    @pytest.mark.parametrize(
        ("config_text", "choice"),
        [(_SPECIFIED, "No requirement"), (_IMPEDANCE_10, _TEN_PERCENT)],
    )
    def test_needs_its_permission_at_either_choice(
        self, tmp_path, config_text, choice
    ):
        # efabb ~39785: closed, the form hides the whole Impedance Control row.
        client, config = _stackup_run(tmp_path, config_text)
        client.responses[_PERMISSIONS]["data"][_IMPEDANCE_GATE] = False

        assert _not_permitted(
            "pcb.impedance_control",
            f'"{choice}"',
            "impedance tolerance",
            "order this board in the browser",
        ) in _refused_before_upload(client, config)

    def test_permission_is_asked_by_its_code(self, tmp_path):
        client, config = _stackup_run(tmp_path)

        assert submit.submit(client, config).ready
        assert client.bodies(_PERMISSIONS) == [[_IMPEDANCE_GATE]]

    def test_permission_is_asked_in_the_forms_order(self, tmp_path):
        # efabb ~29813-29815 asks it between the copper and paper codes.
        client, config = _stackup_run(tmp_path, _SPECIFIED.replace(_NO_PAPER, _PAPER))
        client.responses[_PERMISSIONS]["data"]["smt_paper_limit"] = False

        _refused_before_upload(client, config)

        assert client.bodies(_PERMISSIONS) == [[_IMPEDANCE_GATE, "smt_paper_limit"]]

    def test_ten_percent_confirms_the_production_file_by_default(self, tmp_path):
        client, config = _ten_percent_run(tmp_path)
        _store_confirmed(client, 0)

        result = submit.submit(client, config)

        assert result.ready
        assert ("CPF", "需要", "Yes") in _sent(client)
        (form,) = client.bodies(_ADD)
        assert form["pcbGoods"]["autoConfirmProductionFile"] == 0
        defaulted = result.report["defaultedOptions"]
        assert defaulted["pcb.confirm_production_file"] is True
        assert defaulted["pcb.production_file_auto_confirm"] is False
        assert result.report["forcedOptions"] == {}

    def test_ten_percent_defaults_are_not_forced_at_the_threshold(self, tmp_path):
        client, config = _ten_percent_run(tmp_path)
        _store_confirmed(client, 0)
        _confirm_threshold(client, "80")

        result = submit.submit(client, config)

        assert result.ready
        assert result.report["forcedOptions"] == {}
        assert {
            "pcb.confirm_production_file",
            "pcb.production_file_auto_confirm",
        } <= result.report["defaultedOptions"].keys()

    def test_price_rule_judges_a_stated_box_with_ten_percent(self, tmp_path):
        client, config = _ten_percent_run(
            tmp_path, "production_file_auto_confirm = true\n"
        )
        _confirm_threshold(client, "80")

        assert (
            f"\n  pcb.production_file_auto_confirm: true {_reached('80.00')}; set false"
        ) in _refused_before_draft(client, config)

    def test_ten_percent_sends_a_stated_unconfirmed_production_file(
        self, tmp_path
    ):
        client, config = _ten_percent_run(
            tmp_path, "confirm_production_file = false\n"
        )
        _confirm_threshold(client, "89.12")

        result = submit.submit(client, config)

        assert result.ready
        assert ("CPF", "不需要", "No") in _sent(client)
        (form,) = client.bodies(_ADD)
        assert form["pcbGoods"]["autoConfirmProductionFile"] is None

    @pytest.mark.parametrize(
        ("report", "name", "label"), [(True, "需要", "Yes"), (False, "不需要", "No")]
    )
    def test_ten_percent_sends_quotes_and_reads_back_the_report(
        self, tmp_path, report, name, label
    ):
        client, config = _ten_percent_run(
            tmp_path, f"impedance_test_report = {str(report).lower()}\n"
        )
        _store_confirmed(client, 0)
        _store(client, "ITR", label)

        result = submit.submit(client, config)

        assert result.ready
        assert ("IM_TR", "+/-10%（小于50Ω±5Ω）", _TEN_PERCENT) in _sent(client)
        assert ("ITR", name, label) in _sent(client)
        assert {
            _listed_option(client, "IM_TR", _TEN_PERCENT)["configOptionAccessId"],
            _listed_option(client, "ITR", label)["configOptionAccessId"],
        } <= _quoted_options(client)
        stored = result.report["storedOptions"]
        assert stored["pcb.impedance_control"] == {
            "orderServiceAddCartVos.IM_TR": [_stored_service(client, "IM_TR")]
        }
        assert stored["pcb.impedance_test_report"] == {
            "orderServiceAddCartVos.ITR": [_stored_service(client, "ITR")]
        }

    def test_report_stored_with_another_option_fails(self, tmp_path):
        client, config = _ten_percent_run(tmp_path)
        _store_confirmed(client, 0)
        _store(client, "ITR", "Yes")

        error = _submit_error(client, config)

        assert error.step == "read-back"
        assert (
            "  pcb.impedance_test_report (orderServiceAddCartVos.ITR): sent "
            '["No"], stored as ["不需要"]; JLCPCB stored ["需要"]'
        ) in str(error)

    def test_no_requirement_is_sent_quoted_and_read_back(self, tmp_path):
        # efabb's add (~32760-32761) and fr() (~28929) send IM_TR and ITR at
        # their chosen options once the stackup is specified.
        client, config = _stackup_run(tmp_path)

        result = submit.submit(client, config)

        assert result.ready
        assert ("IM_TR", "无要求", "No requirement") in _sent(client)
        assert ("ITR", "不需要", "No") in _sent(client)
        assert {
            _listed_option(client, "IM_TR", "No requirement")["configOptionAccessId"],
            _listed_option(client, "ITR", "No")["configOptionAccessId"],
        } <= _quoted_options(client)
        assert result.report["storedOptions"]["pcb.impedance_control"] == {
            "orderServiceAddCartVos.IM_TR": [_stored_service(client, "IM_TR")]
        }

    def test_unspecified_stackup_sends_and_quotes_neither(self, tmp_path):
        client, config = _clean_run(tmp_path)

        submit.submit(client, config)

        assert not {"IM_TR", "ITR"} & _sent_codes(client)
        listed = {
            o["configOptionAccessId"]
            for code in ("IM_TR", "ITR")
            for o in _listed_service(client, code)["configOptionListVos"]
        }
        assert not listed & _quoted_options(client)

    def test_impedance_control_stored_with_another_option_fails(self, tmp_path):
        client, config = _stackup_run(tmp_path)
        _stored_service(client, "IM_TR")["configOptionName"] = "+/-10%（小于50Ω±5Ω）"

        error = _submit_error(client, config)

        assert error.step == "read-back"
        assert (
            "  pcb.impedance_control (orderServiceAddCartVos.IM_TR): sent "
            '["No requirement"], stored as ["无要求"]; JLCPCB stored '
            '["+/-10%（小于50Ω±5Ω）"]'
        ) in str(error)


class TestMaterialByOrderType:
    def test_batch_quote_asks_for_the_list_again_once(self, tmp_path):
        client, config = _two_layer_run(tmp_path, _SMALL, testProduct="1")
        first, second = _quoted(client, "batch", "batch")
        second["data"]["orderCountTolls"]["dummyMoney"] = 60.5
        second["data"]["smtPriceInfo"] = None

        assert submit.submit(client, config).ready

        assert [body["orderType"] for body in client.bodies(_MATERIALS)] == [
            "example",
            "batch",
        ]
        assert client.paths().index(_MATERIALS, client.paths().index(_QUOTE)) < (
            client.paths().index(_ADD)
        )
        (form,) = client.bodies(_ADD)
        assert (form["pcbGoods"]["orderType"], form["pcbGoods"]["totalPrice"]) == (
            "batch",
            60.5,
        )

    def test_entry_the_batch_list_changes_is_quoted_again(self, tmp_path):
        client, config = _branded_run(tmp_path)
        _quoted(client, "batch", "batch")
        for entry in _batch_materials(client)["data"]:
            if entry["showTagValue"] == "Nan Ya NP-155F":
                entry["orderPlateBrandName"] = "KB"
        _store(client, "OR_BR", "KB")

        assert submit.submit(client, config).ready

        brands = [
            body["pcbGoodsRequest"]["orderPlateBrandName"]
            for body in client.bodies(_QUOTE)
        ]
        assert brands == ["台湾南亚", "KB"]
        (form,) = client.bodies(_ADD)
        assert form["pcbGoods"]["orderPlateBrandName"] == "KB"
        assert ("OR_BR", "KB", "KB") in _sent(client)

    def test_material_the_batch_list_does_not_offer_fails_before_the_draft(
        self, tmp_path
    ):
        client, config = _clean_run(tmp_path)
        _quoted(client, "batch")
        batch = _batch_materials(client)
        batch["data"] = [e for e in batch["data"] if e["showTagValue"] != "FR4 TG135"]

        assert (
            '\n  pcb.material_type: JLCPCB\'s material list for "batch" orders '
            'offers no "FR4 TG135" for this board; choose one of: "FR4 TG155", '
            '"Nan Ya NP-140F", "KB6164 - TG135", "Nan Ya NP-155F", '
            '"KB-6165 - TG155"'
        ) in _refused_before_draft(client, config)

    def test_material_whose_lists_differ_by_order_type_may_not_settle(
        self, tmp_path
    ):
        client, config = _branded_run(tmp_path)
        _quoted(client, "batch", "example", "batch")
        for entry in _batch_materials(client)["data"]:
            if entry["showTagValue"] == "Nan Ya NP-155F":
                entry["orderPlateBrandName"] = "KB"

        message = _refused_before_draft(client, config)

        assert (
            '\n  pcb.material_type: JLCPCB lists "Nan Ya NP-155F" differently '
            'for "example" and "batch" orders and quotes the order as each in '
            "turn, so its order type does not settle"
        ) in message
        assert client.paths().count(_MATERIALS) == 2


def _stored_services(client: FakeClient) -> list[dict]:
    return client.responses[_READ_BACK]["data"]["orderServiceAddCartVos"]


def _stored_service(client: FakeClient, code: str) -> dict:
    (entry,) = [e for e in _stored_services(client) if e["serviceConfigCode"] == code]
    return entry


def _store(client: FakeClient, code: str, *labels: str) -> None:
    """Have JLCPCB store service ``code`` with the listed options of these
    labels, or not at all."""
    stored = _stored_services(client)
    stored[:] = [e for e in stored if e["serviceConfigCode"] != code]
    service = _listed_service(client, code)
    stored += [
        {
            "serviceConfigCode": code,
            "serviceConfigName": service["serviceConfigName"],
            "serviceConfigShow": service["serviceConfigShow"],
            "configOptionName": _listed_option(client, code, label)["configOptionName"],
            "configOptionShow": label,
            "serviceFee": 0.0,
            "configOptionAccessId": None,
        }
        for label in labels
    ]


def _economic_run(tmp_path: Path, config_text: str = _ECONOMIC):
    client, config = _assembly_run(
        tmp_path, config_text, cpl=_TOP_CPL, **_ECONOMIC_CACHE
    )
    # The list's default for Economic PCBA.
    _store_advanced(client, "S19", "Yes (for Economic)")
    return client, config


def _four_layer_economic(client: FakeClient) -> dict:
    (entry,) = [
        e for e in client.responses[_ECONOMIC_LIST]["data"] if e["stencilLayer"] == 4
    ]
    return entry


def _refused_before_draft(client: FakeClient, config) -> str:
    with pytest.raises(ConfigError) as raised:
        submit.submit(client, config)
    assert _UPLOAD_GERBER in client.paths()
    assert _ADD not in client.paths()
    return str(raised.value)


_NO_ECONOMIC = 'pcba.type: "Economic" is not offered for this board; set "Standard"'


class TestEconomicList:
    def test_economic_board_the_list_takes_passes(self, tmp_path):
        client, config = _economic_run(tmp_path)

        assert submit.submit(client, config).ready
        paths = client.paths()
        assert paths.count(_ECONOMIC_LIST) == 1
        assert paths.index(_ECONOMIC_LIST) < paths.index(_UPLOAD_GERBER)

    def test_entry_judges_the_configs_min_via_hole(self, tmp_path):
        client, config = _economic_run(
            tmp_path,
            _ECONOMIC.replace(
                '"0.3mm/(0.4/0.45mm)"', '"0.2mm/(0.3/0.35mm)"\nkelvin_test = true'
            ),
        )

        assert _NO_ECONOMIC in _refused_before_upload(client, config)

    def test_standard_makes_no_economic_list_call(self, tmp_path):
        client, config = _clean_run(tmp_path)

        submit.submit(client, config)

        assert _ECONOMIC_LIST not in client.paths()

    def test_empty_list_offers_no_economic(self, tmp_path):
        client, config = _economic_run(tmp_path)
        client.responses[_ECONOMIC_LIST]["data"] = []

        assert _NO_ECONOMIC in _refused_before_upload(client, config)

    def test_list_without_an_entry_for_the_board_fails_naming_standard(
        self, tmp_path
    ):
        client, config = _economic_run(tmp_path)
        _four_layer_economic(client)["adornBestrow"] = "1,2"

        assert _NO_ECONOMIC in _refused_before_upload(client, config)

    def test_quantity_above_the_entrys_maximum_fails_naming_standard(self, tmp_path):
        client, config = _economic_run(tmp_path)
        _four_layer_economic(client)["maxStencilCounts"] = 4

        assert (
            'pcba.type: "Economic" takes at most 4 of these boards, and '
            'pcb.quantity is 5; set "Standard"'
        ) in _refused_before_upload(client, config)

    def test_board_above_the_entrys_size_fails_after_detection(self, tmp_path):
        client, config = _economic_run(tmp_path)
        _four_layer_economic(client)["maxLengthWidth"] = "25x19"

        assert (
            'pcba.type: "Economic" is not offered for a 255.3 x 194.34 mm board; '
            'set "Standard"'
        ) in _refused_before_draft(client, config)

    def test_entry_of_another_shape_is_an_error(self, tmp_path):
        client, config = _economic_run(tmp_path)
        client.responses[_ECONOMIC_LIST]["data"] = {"stencilLayer": 4}

        with pytest.raises(JlcpcbAPIError, match="Economic PCBA list"):
            submit.submit(client, config)

        assert _UPLOAD_GERBER not in client.paths()


def _detected_as(client: FakeClient, length: float, width: float) -> None:
    detection = _fixture("analysis_gerber_done")
    detection["data"].update(pcsLength=str(length), pcsWidth=str(width))
    client.responses[_DETECT] = [detection]


def _order_limit(client: FakeClient, **limits) -> None:
    client.responses[_ORDER_LIMITS]["data"].update(limits)


class TestSizeLimits:
    def test_halspa_passes_every_size_limit(self, tmp_path):
        client, config = _clean_run(tmp_path)

        assert submit.submit(client, config).ready
        assert _PLATE_SIZE not in client.paths()

    def test_castellated_holes_on_a_board_with_an_8_mm_side_fail(self, tmp_path):
        client, config = _limited_run(
            tmp_path,
            _CONFIG.replace(
                "castellated_holes = false",
                "castellated_holes = true\ncastellated_hole_edges = 1",
            ),
        )
        _detected_as(client, 50, 8)

        message = _refused_before_draft(client, config)

        assert (
            "pcb.castellated_holes: true needs both board sides of 10 mm or more; "
            "the board is 50 x 8 mm; set false" in message
        )
        assert (
            "files.gerbers: JLCPCB assembles boards of at least 10 mm a side; "
            "the board is 50 x 8 mm" in message
        )

    @pytest.mark.parametrize(("length", "width"), [(60, 45), (45, 60), (49.9, 80)])
    def test_chamfer_below_the_minimum_size_fails(self, tmp_path, length, width):
        client, config = _limited_run(
            tmp_path,
            _CONFIG.replace(
                "gold_fingers = false", 'gold_fingers = true\ngold_finger_chamfer = "45°"'
            ),
        )
        _detected_as(client, length, width)

        assert (
            'pcb.gold_finger_chamfer: "45°" needs a board of at least 50 x 50 mm; '
            f'the board is {length:g} x {width:g} mm; set "No"'
        ) in _refused_before_draft(client, config)

    def test_chamfer_on_a_board_of_the_minimum_size_is_allowed(self, tmp_path):
        client, config = _limited_run(
            tmp_path,
            _CONFIG.replace(
                "gold_fingers = false", 'gold_fingers = true\ngold_finger_chamfer = "45°"'
            ),
        )
        _detected_as(client, 50, 50)
        client.responses[_ADD] = JlcpcbAPIError("stop after the checks")

        with pytest.raises(submit.SubmitError):
            submit.submit(client, config)

        assert _ADD in client.paths()

    @pytest.mark.parametrize(
        ("key", "limit"),
        [
            ("pcb.outer_copper_weight", "outerCopperAndSizeLimit"),
            ("pcb.inner_copper_weight", "innerCopperAndSizeLimit"),
        ],
    )
    def test_2_oz_copper_above_the_copper_size_limit_fails(self, tmp_path, key, limit):
        name = key.removeprefix("pcb.")
        client, config = _limited_run(
            tmp_path,
            re.sub(rf"^{name} = .*$", f"{name} = 2", _CONFIG, flags=re.MULTILINE),
        )
        client.responses[_COPPER_SIZE]["data"][limit]["stencilSize"] = 255.3

        assert (
            f"{key}: 2 oz needs both board sides under 255.3 mm; the board is "
            "255.3 x 194.34 mm; choose a weight under 2 oz"
        ) in _refused_before_draft(client, config)

    def test_standard_pcba_above_the_standard_maximum_fails(self, tmp_path):
        client, config = _clean_run(tmp_path)
        _order_limit(client, smtStandardOrderMaxLength=250)

        assert (
            'pcba.type: "Standard" takes boards of at most 250 x 460 mm; '
            "the board is 255.3 x 194.34 mm"
        ) in _refused_before_draft(client, config)

    def test_board_above_the_economic_maximum_is_not_assembled(self, tmp_path):
        # efabb ie (~11709) holds Standard to the Economic maximum as well.
        client, config = _clean_run(tmp_path)
        _order_limit(client, smtEconomyOrderMaxWidth=190)

        assert (
            "files.gerbers: JLCPCB assembles boards of at most 570 x 190 mm; "
            "the board is 255.3 x 194.34 mm"
        ) in _refused_before_draft(client, config)

    def test_maximum_left_unset_sets_no_limit(self, tmp_path):
        client, config = _clean_run(tmp_path)
        _order_limit(
            client, smtStandardOrderMaxLength=None, smtEconomyOrderMaxWidth=None
        )

        assert submit.submit(client, config).ready

    def test_board_below_the_minimum_size_fails(self, tmp_path):
        client, config = _clean_run(tmp_path)
        _order_limit(client, minLength=260)

        assert (
            "files.gerbers: JLCPCB makes boards of at least 260 x 3 mm; "
            "the board is 255.3 x 194.34 mm"
        ) in _refused_before_draft(client, config)

    def test_panel_by_customer_outside_both_plate_limits_fails(self, tmp_path):
        client, config = _limited_run(
            tmp_path,
            _CONFIG.replace(
                'delivery_format = "Single PCB"',
                'delivery_format = "Panel by Customer"\npanel_columns = 1\n'
                'panel_rows = 1\nx_out = "Accept"',
            ),
        )
        # efabb ee (~11697) takes the larger of the two maximum lengths.
        standard, economic = client.responses[_PLATE_SIZE]
        standard["data"]["pcbMaxLength"] = 250
        economic["data"]["pcbMaxLength"] = 240

        message = _refused_before_draft(client, config)

        assert (
            'pcb.delivery_format: JLCPCB assembles "Panel by Customer" panels from '
            "10 x 10 mm to 250 x 460 mm; the panel is 255.3 x 194.34 mm"
        ) in message
        assert [body["pcbAType"] for body in client.bodies(_PLATE_SIZE)] == ["0", "1"]

    def test_panel_by_customer_within_either_plate_limit_passes_them(self, tmp_path):
        client, config = _limited_run(
            tmp_path,
            _CONFIG.replace(
                'delivery_format = "Single PCB"',
                'delivery_format = "Panel by Customer"\npanel_columns = 1\n'
                'panel_rows = 1\nx_out = "Accept"',
            ),
        )
        client.responses[_PLATE_SIZE][0]["data"]["pcbMaxLength"] = 250
        client.responses[_ADD] = JlcpcbAPIError("stop after the checks")

        with pytest.raises(submit.SubmitError):
            submit.submit(client, config)

        assert _ADD in client.paths()

    def test_every_size_problem_is_named_at_once(self, tmp_path):
        client, config = _clean_run(tmp_path)
        _order_limit(client, smtStandardOrderMaxLength=250, minLength=260)

        message = _refused_before_draft(client, config)

        assert message.startswith(f"{config.path}:\n")
        assert "\n  files.gerbers: JLCPCB makes boards" in message
        assert '\n  pcba.type: "Standard" takes boards' in message

    def test_answer_of_another_shape_is_an_error_before_upload(self, tmp_path):
        client, config = _clean_run(tmp_path)
        del client.responses[_COPPER_SIZE]["data"]["outerCopperAndSizeLimit"]

        with pytest.raises(JlcpcbAPIError, match="copper size limits carries no"):
            submit.submit(client, config)

        assert _UPLOAD_GERBER not in client.paths()


def _order_limit_check(client: FakeClient, status: str, tips, ruled_out) -> None:
    client.responses[_ORDER_LIMIT_CHECK]["data"] = {
        "checkStatus": status,
        "tips": tips,
        "limitSmtProductType": ruled_out,
    }


_TIPS = "<p>Assembly of <b>this order</b> is paused &amp; resumes on 1 March.</p>"
_TIPS_TEXT = "Assembly of this order is paused & resumes on 1 March."


class TestOrderLimitCheck:
    def test_request_is_built_as_the_form_builds_it(self, tmp_path):
        client, config = _clean_run(tmp_path)

        submit.submit(client, config)

        assert client.bodies(_ORDER_LIMIT_CHECK) == [
            {
                "achieveTime": 72,
                "maxStencilCounts": 5,
                "pcbAdornColor": "Green",
                "pcbAdornPut": "HASL(with lead)",
                "pcbPlateType": "1",
                "pcbStencilLayer": "4",
                "pcbThicknessType": "1.6",
                "cuprumThickness": "1",
                "adornBestrow": 3,
                "insideCuprumThickness": 0.5,
                "panelLength": 255.3,
                "panelWidth": 194.34,
            }
        ]

    def test_two_layer_request_sends_the_forms_inner_copper(self, tmp_path):
        client, config = _heavy_copper_run(tmp_path)

        submit.submit(client, config)

        (body,) = client.bodies(_ORDER_LIMIT_CHECK)
        assert body["insideCuprumThickness"] == 0.5
        assert body["cuprumThickness"] == "2.5"
        assert body["pcbStencilLayer"] == "2"

    def test_whole_thickness_is_sent_as_javascript_writes_it(self, tmp_path):
        client, config = _board_run(
            tmp_path,
            4,
            _CONFIG.replace("thickness = 1.6", "thickness = 2.0"),
            stencilPly=2.0,
        )

        submit.submit(client, config)

        (body,) = client.bodies(_ORDER_LIMIT_CHECK)
        assert body["pcbThicknessType"] == "2"

    def test_no_assembly_fails_after_detection_with_the_tip_as_text(self, tmp_path):
        client, config = _clean_run(tmp_path)
        _order_limit_check(client, "2", _TIPS, None)

        assert (
            f"pcba.type: JLCPCB does not assemble this order now: {_TIPS_TEXT}"
        ) in _refused_before_draft(client, config)

    def test_economic_ruled_out_fails_naming_standard(self, tmp_path):
        client, config = _economic_run(tmp_path)
        _order_limit_check(client, "3", _TIPS, ["1"])

        assert (
            f'pcba.type: JLCPCB rules out "Economic" for this order: {_TIPS_TEXT}; '
            'set "Standard"'
        ) in _refused_before_draft(client, config)

    def test_economic_ruled_out_is_a_warning_for_standard(self, tmp_path):
        client, config = _clean_run(tmp_path)
        _order_limit_check(client, "3", _TIPS, ["1"])

        result = submit.submit(client, config)

        assert result.ready
        assert result.report["warnings"] == [
            f"pcba.type: JLCPCB notes for this order: {_TIPS_TEXT}",
            _SEQUENCE_UNCHECKED,
        ]

    def test_standard_ruled_out_is_only_a_warning(self, tmp_path):
        # efabb (~27929) sets isCanStandard, which leaves the Standard button
        # enabled.
        client, config = _clean_run(tmp_path)
        _order_limit_check(client, "3", _TIPS, ["0"])

        result = submit.submit(client, config)

        assert result.ready
        assert result.report["warnings"] == [
            f"pcba.type: JLCPCB notes for this order: {_TIPS_TEXT}",
            _SEQUENCE_UNCHECKED,
        ]

    @pytest.mark.parametrize(("ruled_out", "warned"), [(["0"], True), (["1"], False)])
    def test_tips_for_a_type_are_warnings_for_that_type(
        self, tmp_path, ruled_out, warned
    ):
        client, config = _clean_run(tmp_path)
        _order_limit_check(client, "1", _TIPS, ruled_out)

        result = submit.submit(client, config)

        assert result.ready
        tips = [w for w in result.report["warnings"] if w.startswith("pcba.type:")]
        assert bool(tips) is warned

    @pytest.mark.parametrize(
        ("data", "named"),
        [
            ({"checkStatus": 0}, "checkStatus"),
            ({"checkStatus": "0", "tips": 5}, "tips"),
            ({"checkStatus": "3", "limitSmtProductType": "1"}, "limitSmtProductType"),
        ],
    )
    def test_answer_of_another_shape_is_an_error_before_the_draft(
        self, tmp_path, data, named
    ):
        client, config = _clean_run(tmp_path)
        client.responses[_ORDER_LIMIT_CHECK]["data"] = data

        with pytest.raises(JlcpcbAPIError, match=named):
            submit.submit(client, config)

        assert _ADD not in client.paths()


_JLCPCB_RAILS = _CONFIG.replace(
    'fiducials = "Added by Customer"', 'fiducials = "Added by JLCPCB"'
)


def _rails_run(tmp_path: Path, detected: tuple[float, float], ordered: tuple[float, float]):
    """A Standard run with JLCPCB's edge rails on a board detected at
    ``detected``, which JLCPCB stores at ``ordered``."""
    (length, width), (railed_length, railed_width) = detected, ordered
    added = {
        "increaseLength": round(railed_length - length, 6),
        "increaseWidth": round(railed_width - width, 6),
    }
    client, config = _assembly_run(tmp_path, _JLCPCB_RAILS, fiducials="no", **added)
    _detected_as(client, length, width)
    client.responses[_READ_BACK]["data"]["pcbGoods"].update(
        stencilLength=railed_length,
        stencilLengthInch=railed_length,
        stencilWidth=railed_width,
        stencilWidthInch=railed_width,
    )
    return client, config


def _sizes(fields: dict) -> dict:
    keys = (
        "stencilLength",
        "stencilLengthInch",
        "stencilWidth",
        "stencilWidthInch",
        "increaseLength",
        "increaseWidth",
    )
    return {key: fields.get(key) for key in keys if key in fields}


class TestEdgeRails:
    def test_halspa_orders_the_detected_size_without_growth(self, tmp_path):
        client, config = _clean_run(tmp_path)

        result = submit.submit(client, config)

        (form,) = client.bodies(_ADD)
        assert _sizes(form["pcbGoods"]) == {
            "stencilLength": 255.3,
            "stencilLengthInch": 255.3,
            "stencilWidth": 194.34,
            "stencilWidthInch": 194.34,
            "increaseLength": 0,
            "increaseWidth": 0,
        }
        assert _sizes(form["smtGoodsParam"]) == {"increaseLength": 0, "increaseWidth": 0}
        detected = result.report["detected"]
        assert result.report["orderedSize"] == {
            "lengthMm": detected["lengthMm"],
            "widthMm": detected["widthMm"],
        }

    @pytest.mark.parametrize(
        ("detected", "ordered"),
        [
            ((60, 100), (70, 100)),
            ((207.3, 243.3), (217.3, 243.3)),
            ((66, 66), (76, 76)),
        ],
    )
    def test_rails_enlarge_every_request_and_the_report(
        self, tmp_path, detected, ordered
    ):
        client, config = _rails_run(tmp_path, detected, ordered)

        result = submit.submit(client, config)

        assert result.ready
        length, width = ordered
        # Exact: 217.3 - 207.3 in floats is 10.000000000000014.
        growth = {
            "increaseLength": round(length - detected[0], 6),
            "increaseWidth": round(width - detected[1], 6),
        }
        board = {
            "stencilLength": length,
            "stencilLengthInch": length,
            "stencilWidth": width,
            "stencilWidthInch": width,
        }
        (form,) = client.bodies(_ADD)
        assert _sizes(form["pcbGoods"]) == board | growth
        assert _sizes(form["smtGoodsParam"]) == growth
        analysis = client.bodies(_RESULT)[-1]["smtGoodsParam"]
        assert _sizes(analysis) == growth
        (price,) = client.bodies(_PRICE)
        assert _sizes(price["smtGoodRequest"]) == board | growth
        (check,) = client.bodies(_ORDER_LIMIT_CHECK)
        assert (check["panelLength"], check["panelWidth"]) == ordered
        assert result.report["orderedSize"] == {"lengthMm": length, "widthMm": width}
        assert result.report["detected"]["lengthMm"] == detected[0]

    def test_sizes_are_sent_as_javascript_writes_them(self, tmp_path):
        # The browser sends a whole number without a fraction: 0, not 0.0.
        client, config = _rails_run(tmp_path, (60, 100), (70, 100))

        submit.submit(client, config)

        (form,) = client.bodies(_ADD)
        (price,) = client.bodies(_PRICE)
        analysis = client.bodies(_RESULT)[-1]["smtGoodsParam"]
        for sent in (form["pcbGoods"], form["smtGoodsParam"], analysis, price["smtGoodRequest"]):
            assert all(type(value) is int for value in _sizes(sent).values()), sent

    def test_growth_stored_otherwise_fails_naming_the_field(self, tmp_path):
        client, config = _rails_run(tmp_path, (60, 100), (70, 100))
        client.responses[_READ_BACK]["data"]["smtGoodsCache"]["increaseLength"] = 0.0

        error = _submit_error(client, config)

        assert error.step == "read-back"
        assert "smtGoodsCache.increaseLength: sent 10; JLCPCB stored 0.0" in str(
            error
        )

    def test_size_limits_judge_the_board_with_its_rails(self, tmp_path):
        client, config = _rails_run(tmp_path, (400, 455), (410, 455))
        _order_limit(client, smtStandardOrderMaxLength=405)

        assert (
            'pcba.type: "Standard" takes boards of at most 405 x 460 mm; '
            "the board is 410 x 455 mm with JLCPCB's edge rails"
        ) in _refused_before_draft(client, config)

    def test_assembly_switch_judges_the_board_before_its_rails(self, tmp_path):
        # efabb smtSwitch runs as PCBA is switched on, before the rails.
        client, config = _rails_run(tmp_path, (9, 100), (70, 100))

        assert (
            "files.gerbers: JLCPCB assembles boards of at least 10 mm a side; "
            "the board is 9 x 100 mm"
        ) in _refused_before_draft(client, config)


class TestHeavyCopperRestriction:
    @pytest.mark.parametrize("value", ["yes", "", None])
    def test_restriction_on_rules_out_2_5_oz_at_1_6_mm(self, tmp_path, value):
        # efabb Fl (~24305): any value but "no" turns it on.
        client, config = _heavy_copper_run(tmp_path)
        client.responses[_SERVER_CONFIG]["data"][_RESTRICTION_KEY] = value

        assert (
            "pcb.outer_copper_weight: 2.5 oz is not offered for a 2-layer board of "
            "1.6 mm while JLCPCB restricts heavy copper; choose one of: 1, 2, 3.5, "
            "4.5" in _refused_before_upload(client, config)
        )

    def test_restriction_missing_from_the_answer_is_on(self, tmp_path):
        client, config = _heavy_copper_run(tmp_path)
        client.responses[_SERVER_CONFIG]["data"] = {}

        assert "while JLCPCB restricts heavy copper" in _refused_before_upload(
            client, config
        )

    def test_restriction_no_lets_2_5_oz_through(self, tmp_path):
        client, config = _heavy_copper_run(tmp_path)

        assert submit.submit(client, config).ready
        assert client.bodies(_SERVER_CONFIG) == [_SERVER_KEYS]

    def test_restriction_does_not_judge_a_weight_it_does_not_hide(self, tmp_path):
        client, config = _heavy_copper_run(tmp_path, 3.5)
        client.responses[_SERVER_CONFIG]["data"][_RESTRICTION_KEY] = "yes"

        assert submit.submit(client, config).ready

    def test_answer_other_than_code_200_is_an_error(self, tmp_path):
        client, config = _heavy_copper_run(tmp_path)
        client.responses[_SERVER_CONFIG] = {"code": 500, "message": "busy", "data": None}

        with pytest.raises(JlcpcbAPIError, match="server config answered code 500"):
            submit.submit(client, config)

        assert _UPLOAD_GERBER not in client.paths()


# The keys of the PCBA quotes the order form sent in a browser session
# recorded on 2026-12-01.
_QUOTE_KEYS = {
    "batchNum",
    "achieveDate",
    "originOrderAchieveDateNum",
    "calculationCostsType",
    "steelmeshGoodsRequest",
    "pcbGoodsRequest",
    "edaLink",
    "orderServiceConfigVos",
    "smtGoodRequest",
    "holidayFlag",
    "editCartFlag",
}
_QUOTE_PCB_KEYS = {
    "adornBestrow",
    "adornColor",
    "adornPut",
    "backToSingle",
    "charFontColor",
    "cuprumThickness",
    "customerSestencilType",
    "customerSestencilX",
    "customerSestencilY",
    "edaOrderUrl",
    "edgeGrindingFlag",
    "fileAccessId",
    "goldFingerBevel",
    "goldThickness",
    "goodsType",
    "halfHole",
    "hdiGradeLevel",
    "hdiStackupType",
    "halfHoleNumber",
    "impedanceFlag",
    "impedanceTemplateCode",
    "insideCuprumThickness",
    "isAddCustomerCode",
    "laminationLevels",
    "needTechnics",
    "orderProductType",
    "orderRemark",
    "pcbGoodsAccessId",
    "plateType",
    "promptLanguageType",
    "sestencilCountX",
    "sestencilCountY",
    "shoppingCartAccessId",
    "stencilCompany",
    "stencilCounts",
    "stencilLayer",
    "stencilLength",
    "stencilLengthInch",
    "stencilNumber",
    "stencilPly",
    "stencilWidth",
    "stencilWidthInch",
    "stiffener",
    "technicsSize",
    "rowSpacing",
    "columnSpacing",
    "rowSpacingInch",
    "columnSpacingInch",
    "technicsSizeInch",
    "technologyDiscernRecordId",
    "testProduct",
    "useNewCalculation",
    "orderPlateBrandName",
    "showTagValue",
    "edaSoftware",
    "pcbBlindViaHoleInfoDTOList",
    "shopCartPcbProcessEditorInfo",
    "pcbCountersinkHoleInfo",
    "backDrillingVO",
    "markOnPcb",
}
_QUOTE_SMT_KEYS = {
    "patchLocation",
    "patchType",
    "locaitonHole",
    "pcbAType",
    "fiducials",
    "confirmFile",
    "pasteNumber",
    "smtPersonalConfigs",
    "shoppingCartAccessId",
    "spellBoardType",
}
# efabb gr() (~29076-29077) sends these null for an order not in the cart.
_NOT_IN_CART = {"shoppingCartAccessId", "spellBoardType"}


def _quote_request(client: FakeClient) -> dict:
    (body,) = client.bodies(_QUOTE)
    return body


class TestQuote:
    def test_request_carries_the_keys_of_the_forms_assembly_quotes(self, tmp_path):
        client, config = _clean_run(tmp_path)

        submit.submit(client, config)

        body = _quote_request(client)
        assert set(body) == _QUOTE_KEYS
        assert set(body["pcbGoodsRequest"]) == _QUOTE_PCB_KEYS
        assert set(body["smtGoodRequest"]) == _QUOTE_SMT_KEYS

    def test_request_takes_the_draft_requests_values(self, tmp_path):
        client, config = _clean_run(tmp_path)
        detection = _fixture("analysis_gerber_done")["data"]

        submit.submit(client, config)

        body = _quote_request(client)
        (form,) = client.bodies(_ADD)
        goods, smt = form["pcbGoods"], form["smtGoodsParam"]
        pcb = body["pcbGoodsRequest"]
        assert pcb.pop("technologyDiscernRecordId") == (
            detection["technologyDiscernRecordId"]
        )
        assert pcb == {key: goods[key] for key in pcb}
        assert body["smtGoodRequest"] == {
            key: None if key in _NOT_IN_CART else smt[key] for key in _QUOTE_SMT_KEYS
        }
        assert {
            key: body[key]
            for key in ("batchNum", "achieveDate", "originOrderAchieveDateNum")
        } == {
            "batchNum": goods["batchNum"],
            "achieveDate": goods["achieveDate"],
            "originOrderAchieveDateNum": goods["orderAchieveDateNum"],
        }
        assert body["holidayFlag"] == goods["holidayFlag"]
        # efabb gr() (~29110-29127) for an assembly order made in the form.
        assert {
            key: body[key]
            for key in (
                "calculationCostsType",
                "steelmeshGoodsRequest",
                "edaLink",
                "editCartFlag",
            )
        } == {
            "calculationCostsType": 0,
            "steelmeshGoodsRequest": None,
            "edaLink": None,
            "editCartFlag": False,
        }

    def test_halspa_quote_sends_the_drafts_layer_sequence(self, tmp_path):
        client, config = _clean_run(tmp_path)

        submit.submit(client, config)

        (form,) = client.bodies(_ADD)
        quoted = _quote_request(client)["pcbGoodsRequest"]["laminationLevels"]
        assert quoted == form["pcbGoods"]["laminationLevels"] == _HALSPA_SEQUENCE

    def test_two_layer_quote_sends_no_layer_sequence_and_no_stackup(self, tmp_path):
        # efabb mr() (~28866) sends no stackup below 4 layers, where the
        # draft sends "no".
        client, config = _board_run(
            tmp_path, 2, _TWO_LAYERS, insideCuprumThickness=None
        )

        submit.submit(client, config)

        pcb = _quote_request(client)["pcbGoodsRequest"]
        (form,) = client.bodies(_ADD)
        assert pcb["laminationLevels"] == []
        assert (pcb["impedanceFlag"], pcb["impedanceTemplateCode"]) == (None, None)
        assert form["pcbGoods"]["impedanceFlag"] == "no"

    def test_services_are_the_drafts_but_n2b_with_the_lists_ids(self, tmp_path):
        # efabb fr() (~28921-28937) drops N2B from the quote's services,
        # which otherwise match the add's (~32700-32800).
        client, config = _clean_run(tmp_path)

        submit.submit(client, config)

        assert _quote_request(client)["orderServiceConfigVos"] == [
            {
                "serviceConfigAccessId": _listed_service(client, code)[
                    "serviceConfigAccessId"
                ],
                "serviceConfigShow": _listed_service(client, code)["serviceConfigShow"],
                "configOptionAccessId": _listed_option(client, code, label)[
                    "configOptionAccessId"
                ],
                "configOptionShow": label,
            }
            for code, _, label in _HALSPA_SENT
            if code != "N2B"
        ]

    def test_more_than_four_designs_quote_their_count_as_the_form_does(
        self, tmp_path
    ):
        # efabb gr() (~28856) quotes a typed count as stencilNumber; none of
        # the form's recorded quotes carries inputStencilNumber.
        client, config = _clean_run(tmp_path)
        config.path.write_text(
            _CONFIG.replace(
                'different_design = 1\ndelivery_format = "Single PCB"\n',
                'different_design = 6\ndelivery_format = "Panel by Customer"\n'
                "panel_columns = 1\npanel_rows = 1\nx_out = \"Accept\"\n",
            )
        )
        client.responses[_READ_BACK]["data"]["pcbGoods"].update(
            stencilNumber=6, customerSestencilType=2
        )
        _store(client, "OU_BO", "Accept")

        submit.submit(client, load_project_config(config.path))

        (form,) = client.bodies(_ADD)
        assert (form["pcbGoods"]["stencilNumber"], form["pcbGoods"]["inputStencilNumber"]) == (6, 6)
        pcb = _quote_request(client)["pcbGoodsRequest"]
        assert pcb["stencilNumber"] == 6
        assert "inputStencilNumber" not in pcb

    def test_quote_jlcpcb_refuses_stops_before_the_draft(self, tmp_path):
        # WebClient raises this for an answer of success false.
        client, config = _clean_run(tmp_path)
        client.responses[_QUOTE] = JlcpcbAPIError(
            "API error (code=500): Internal error", 500
        )

        with pytest.raises(JlcpcbAPIError, match="Internal error"):
            submit.submit(client, config)

        assert client.paths()[-1] == _QUOTE
        assert _ADD not in client.paths()

    @pytest.mark.parametrize(
        "edit",
        [lambda data: None, lambda data: data.update(orderCountTolls=None)],
        ids=["every-field-present", "orderCountTolls-null"],
    )
    def test_answer_with_an_error_message_stops_before_the_draft(
        self, tmp_path, edit
    ):
        # efabb disabledSaveBtn (~2964-2978) disables the button that makes
        # the draft while the quote carries an errorMessage.
        message = "Made-up reason the order cannot be quoted"
        client, config = _clean_run(tmp_path)
        data = client.responses[_QUOTE]["data"]
        data["errorMessage"] = message
        edit(data)

        with pytest.raises(JlcpcbAPIError) as raised:
            submit.submit(client, config)

        assert "quote" in str(raised.value)
        assert message in str(raised.value)
        assert client.paths()[-1] == _QUOTE
        assert _ADD not in client.paths()

    @pytest.mark.parametrize(
        ("edit", "named"),
        [
            (lambda answer: answer.update(data=None), "quote carries no data"),
            (lambda answer: answer["data"].pop("orderType"), "orderType"),
            (lambda answer: answer["data"].update(orderType=""), "orderType"),
            (lambda answer: answer["data"].update(orderType="sample"), "orderType"),
            (lambda answer: answer["data"].pop("orderCountTolls"), "orderCountTolls"),
            (
                lambda answer: answer["data"]["orderCountTolls"].pop("dummyMoney"),
                "dummyMoney",
            ),
            (lambda answer: answer["data"].pop("smtPriceInfo"), "smtPriceInfo"),
            (lambda answer: answer["data"].update(smtPriceInfo=[]), "smtPriceInfo"),
            (lambda answer: answer["data"].pop("serviceFeeVoList"), "serviceFeeVoList"),
            (
                lambda answer: answer["data"]["serviceFeeVoList"][0].pop("serviceFee"),
                "serviceFee",
            ),
        ],
    )
    def test_answer_without_a_field_the_draft_takes_stops_before_the_draft(
        self, tmp_path, edit, named
    ):
        client, config = _clean_run(tmp_path)
        edit(client.responses[_QUOTE])

        with pytest.raises(JlcpcbAPIError, match=named):
            submit.submit(client, config)

        assert _ADD not in client.paths()


def _sent_services(client: FakeClient) -> dict[str, dict]:
    (form,) = client.bodies(_ADD)
    return {e["serviceConfigCode"]: e for e in form["orderServiceAddCartVos"]}


class TestDraftFromTheQuote:
    def test_draft_carries_the_quotes_order_type(self, tmp_path):
        client, config = _clean_run(tmp_path)
        client.responses[_QUOTE]["data"]["orderType"] = "batch"
        _stores_order_type(client, "batch")

        assert submit.submit(client, config).ready

        (form,) = client.bodies(_ADD)
        assert form["pcbGoods"]["orderType"] == "batch"

    def test_total_adds_the_assembly_amounts_to_the_boards_price(self, tmp_path):
        client, config = _clean_run(tmp_path)

        submit.submit(client, config)

        (form,) = client.bodies(_ADD)
        # 48.25 + 31.1 + 7.86 + 1.5 + 0.4 in the fixture quote.
        assert form["pcbGoods"]["totalPrice"] == 89.11

    def test_total_without_assembly_amounts_is_the_boards_price(self, tmp_path):
        client, config = _clean_run(tmp_path)
        client.responses[_QUOTE]["data"]["smtPriceInfo"] = None

        submit.submit(client, config)

        (form,) = client.bodies(_ADD)
        assert form["pcbGoods"]["totalPrice"] == 48.25

    @pytest.mark.parametrize(
        ("amount", "total"), [(None, 81.25), ("", 81.25), ("7.86", 89.11)]
    )
    def test_assembly_amount_counts_as_javascripts_number_or_zero(
        self, tmp_path, amount, total
    ):
        client, config = _clean_run(tmp_path)
        client.responses[_QUOTE]["data"]["smtPriceInfo"]["stencilMoney"] = amount

        submit.submit(client, config)

        (form,) = client.bodies(_ADD)
        assert form["pcbGoods"]["totalPrice"] == total

    def test_each_service_takes_the_fee_quoted_for_its_code(self, tmp_path):
        client, config = _clean_run(tmp_path)

        submit.submit(client, config)

        quoted = {
            fee["serviceConfigCode"].upper(): fee["serviceFee"]
            for fee in client.responses[_QUOTE]["data"]["serviceFeeVoList"]
        }
        sent = _sent_services(client)
        assert {code: sent[code]["serviceFee"] for code in quoted} == quoted
        assert sent["MVHC"]["serviceFee"] == 2.5

    def test_service_the_quote_gives_no_fee_is_sent_without_one(self, tmp_path):
        # The form's add sets a fee only where the quote lists one (~32751).
        client, config = _clean_run(tmp_path)
        fees = client.responses[_QUOTE]["data"]["serviceFeeVoList"]
        fees.remove(next(f for f in fees if f["serviceConfigCode"] == "BOT"))

        submit.submit(client, config)

        assert "serviceFee" not in _sent_services(client)["BOT"]

    @pytest.mark.parametrize(("quoted", "fee"), [(None, 0), (1.25, 1.25)])
    def test_no_2d_barcode_takes_its_quoted_fee_or_none(
        self, tmp_path, quoted, fee
    ):
        # The form's add sends N2B's "不增加" with the quoted fee or 0
        # (~32773-32795).
        client, config = _clean_run(tmp_path)
        if quoted is not None:
            client.responses[_QUOTE]["data"]["serviceFeeVoList"].append(
                {"serviceConfigCode": "N2B", "serviceFee": quoted}
            )

        submit.submit(client, config)

        assert _sent_services(client)["N2B"]["serviceFee"] == fee

    def test_stored_order_type_other_than_the_quotes_is_an_error(self, tmp_path):
        client, config = _clean_run(tmp_path)
        client.responses[_READ_BACK]["data"]["pcbGoods"]["orderType"] = "batch"

        error = _submit_error(client, config)

        assert error.step == "read-back"
        assert "pcbGoods.orderType" in str(error)


def _quoted(client: FakeClient, *order_types: str) -> list[dict]:
    """The answers to successive quotes: the fixture's, each with its order
    type. The read-back stores the last one's goodsType, as the draft takes
    the last quote's order type."""
    answers = []
    for order_type in order_types:
        answer = _fixture("goods_costs")
        answer["data"]["orderType"] = order_type
        answers.append(answer)
    client.responses[_QUOTE] = answers
    _stores_order_type(client, order_types[-1])
    return answers


def _stores_order_type(client: FakeClient, order_type: str) -> None:
    client.responses[_READ_BACK]["data"]["pcbGoods"]["goodsType"] = (
        1 if order_type == "example" else 0
    )


# A board with a side under the 20 mm from which efabb offers Fully Test on
# a batch order (~41750).
_SMALL = (50.0, 18.0)
_HALSPA_SIZE = (255.3, 194.34)


def _sized_run(
    tmp_path: Path, layers: int, size: tuple[float, float], config_text: str, **stored
):
    """A clean run of a board of ``layers`` detected at ``size``, which
    JLCPCB stores as sent, and the other ``stored`` fields."""
    length, width = size
    client, config = _board_run(
        tmp_path,
        layers,
        config_text,
        insideCuprumThickness=None,
        stencilLength=length,
        stencilLengthInch=length,
        stencilWidth=width,
        stencilWidthInch=width,
        **stored,
    )
    client.responses[_DETECT][0]["data"].update(
        pcsLength=str(length), pcsWidth=str(width)
    )
    return client, config


def _two_layer_run(
    tmp_path: Path, size: tuple[float, float], config_text: str = _TWO_LAYERS, **stored
):
    return _sized_run(tmp_path, 2, size, config_text, **stored)


# 1 layer offers no plugged vias; JLCPCB stores tented ones so.
_TENTED = "\u8fc7\u5b54\u76d6\u6cb9"
_ONE_LAYER = (
    _TWO_LAYERS.replace("layers = 2", "layers = 1")
    .replace('"Plugged"', '"Tented"')
    .replace('via_plating_method = "Not Specified"\n', "")
    .replace('min_via_hole = "0.3mm/(0.4/0.45mm)"\n', "")
    .replace('board_outline_tolerance = "±0.2mm(Regular)"\n', "")
)


def _one_layer_run(
    tmp_path: Path, size: tuple[float, float], config_text: str = _ONE_LAYER, **stored
):
    return _sized_run(tmp_path, 1, size, config_text, adornBestrow=_TENTED, **stored)


def _stating(test: str, config_text: str = _TWO_LAYERS) -> str:
    return config_text.replace(
        "gold_fingers = false\n", f'gold_fingers = false\nelectrical_test = "{test}"\n'
    )


def _quoted_tests(client: FakeClient) -> list[object]:
    return [body["pcbGoodsRequest"]["testProduct"] for body in client.bodies(_QUOTE)]


_RANDOM, _FULLY = "Flying Probe Random Test", "Flying Probe Fully Test"
_CASTELLATED = _TWO_LAYERS.replace(
    "castellated_holes = false", "castellated_holes = true\ncastellated_hole_edges = 1"
)
# What JLCPCB stores for _CASTELLATED.
_STORED_CASTELLATED = {"halfHole": "yes", "halfHoleNumber": 1}


class TestElectricalTestByOrder:
    def test_small_two_layer_batch_order_is_quoted_again_with_random_test(
        self, tmp_path
    ):
        client, config = _two_layer_run(tmp_path, _SMALL, testProduct="1")
        _quoted(client, "batch", "batch")

        result = submit.submit(client, config)

        assert _quoted_tests(client) == [2, 1]
        (form,) = client.bodies(_ADD)
        assert (form["pcbGoods"]["flyingTest"], form["pcbGoods"]["testProduct"]) == (1, 1)
        report = result.report
        assert report["forcedOptions"] == {"pcb.electrical_test": _RANDOM}
        assert "pcb.electrical_test" not in report["defaultedOptions"]
        assert report["storedOptions"]["pcb.electrical_test"] == {
            "pcbGoods.testProduct": "1"
        }
        assert result.ready

    def test_two_layer_batch_order_takes_random_test_whatever_the_size(
        self, tmp_path
    ):
        client, config = _two_layer_run(tmp_path, _HALSPA_SIZE, testProduct="1")
        _quoted(client, "batch", "batch")

        report = submit.submit(client, config).report

        assert _quoted_tests(client) == [2, 1]
        assert report["forcedOptions"] == {"pcb.electrical_test": _RANDOM}

    def test_electrical_test_report_keeps_fully_test_on_a_batch_order(
        self, tmp_path
    ):
        # The report needs Fully Test, whose button the order leaves enabled.
        client, config = _two_layer_run(
            tmp_path,
            _HALSPA_SIZE,
            _TWO_LAYERS.replace(
                "gold_fingers = false\n",
                'gold_fingers = false\ninspection_report = ["Electrical Test Report"]\n',
            ),
        )
        _store(client, "IR", "Electrical Test Report")
        _quoted(client, "batch")

        result = submit.submit(client, config)

        assert _quoted_tests(client) == [2]
        assert result.report["forcedOptions"] == {}
        assert result.ready

    def test_fully_test_stated_on_a_small_two_layer_batch_order_fails(
        self, tmp_path
    ):
        client, config = _two_layer_run(tmp_path, _SMALL, _stating(_FULLY))
        _quoted(client, "batch")

        message = _refused_before_draft(client, config)

        assert (
            f'pcb.electrical_test: "{_FULLY}" is not offered for 2-layer boards '
            'with a side under 20 mm when JLCPCB quotes the order as "batch"; '
            f'the board is 50 x 18 mm; set "{_RANDOM}"'
        ) in message
        assert client.paths().count(_QUOTE) == 1

    def test_electrical_test_report_on_a_small_two_layer_batch_order_fails(
        self, tmp_path
    ):
        # The report rules out Random Test, the only test the order leaves.
        client, config = _two_layer_run(
            tmp_path,
            _SMALL,
            _TWO_LAYERS.replace(
                "gold_fingers = false\n",
                'gold_fingers = false\ninspection_report = ["Electrical Test Report"]\n',
            ),
        )
        _quoted(client, "batch")

        message = _refused_before_draft(client, config)

        assert (
            'pcb.inspection_report: "Electrical Test Report" rules out '
            f'"{_RANDOM}", the only electrical test the form leaves this order; '
            "remove it"
        ) in message
        assert "pcb.electrical_test" not in message

    @pytest.mark.parametrize("size", [(20.0, 20.0), _HALSPA_SIZE])
    def test_fully_test_stated_on_a_two_layer_batch_order_of_20_mm_stays(
        self, tmp_path, size
    ):
        client, config = _two_layer_run(tmp_path, size, _stating(_FULLY))
        _quoted(client, "batch")

        result = submit.submit(client, config)

        assert _quoted_tests(client) == [2]
        (form,) = client.bodies(_ADD)
        assert form["pcbGoods"]["flyingTest"] == 2
        assert result.report["forcedOptions"] == {}
        assert result.ready

    def test_two_layer_example_order_quotes_once_keeping_fully_test(self, tmp_path):
        client, config = _two_layer_run(tmp_path, _SMALL)

        report = submit.submit(client, config).report

        assert _quoted_tests(client) == [2]
        assert report["defaultedOptions"]["pcb.electrical_test"] == _FULLY
        assert report["forcedOptions"] == {}

    def test_random_test_stated_on_a_two_layer_example_order_fails(self, tmp_path):
        client, config = _two_layer_run(tmp_path, _SMALL, _stating(_RANDOM))

        message = _refused_before_draft(client, config)

        assert (
            f'pcb.electrical_test: "{_RANDOM}" is not offered for 2-layer boards '
            f'when JLCPCB quotes the order as "example"; set "{_FULLY}"'
        ) in message

    def test_castellated_holes_keep_fully_test_on_a_two_layer_batch_order(
        self, tmp_path
    ):
        # efabb fa() (~27299) turns the Random Test Sr() sets back to Fully
        # Test on a board with castellated holes.
        client, config = _two_layer_run(
            tmp_path, _HALSPA_SIZE, _CASTELLATED, **_STORED_CASTELLATED
        )
        _quoted(client, "batch")

        result = submit.submit(client, config)

        assert _quoted_tests(client) == [2]
        assert result.report["defaultedOptions"]["pcb.electrical_test"] == _FULLY
        assert result.ready

    def test_small_castellated_batch_order_is_quoted_again_with_random_test(
        self, tmp_path
    ):
        client, config = _two_layer_run(
            tmp_path, _SMALL, _CASTELLATED, testProduct="1", **_STORED_CASTELLATED
        )
        _quoted(client, "batch", "batch")

        result = submit.submit(client, config)

        assert _quoted_tests(client) == [2, 1]
        assert result.report["forcedOptions"] == {"pcb.electrical_test": _RANDOM}
        assert result.ready

    def test_random_test_stated_on_a_small_castellated_batch_order_stays(
        self, tmp_path
    ):
        client, config = _two_layer_run(
            tmp_path,
            _SMALL,
            _stating(_RANDOM, _CASTELLATED),
            testProduct="1",
            **_STORED_CASTELLATED,
        )
        _quoted(client, "batch")

        assert submit.submit(client, config).ready
        assert _quoted_tests(client) == [1]

    def test_random_test_with_castellated_holes_fails_before_the_draft(
        self, tmp_path
    ):
        client, config = _two_layer_run(
            tmp_path,
            _HALSPA_SIZE,
            _stating(_RANDOM, _CASTELLATED),
            **_STORED_CASTELLATED,
        )
        _quoted(client, "batch")

        assert (
            f'pcb.electrical_test: "{_RANDOM}" is not offered with '
            f'pcb.castellated_holes true; set "{_FULLY}"'
        ) in _refused_before_draft(client, config)

    @pytest.mark.parametrize("order_type", ["example", "batch"])
    def test_halspa_quotes_exactly_once(self, tmp_path, order_type):
        client, config = _clean_run(tmp_path)
        _quoted(client, order_type)

        result = submit.submit(client, config)

        assert client.paths().count(_QUOTE) == 1
        assert result.report["forcedOptions"] == {}
        assert result.ready

    def test_small_one_layer_batch_order_is_quoted_again_with_not_test(
        self, tmp_path
    ):
        # Sr() sets Not Test at 1 layer (~29351) once the order is batch.
        client, config = _one_layer_run(tmp_path, _SMALL, testProduct="0")
        _quoted(client, "batch", "batch")

        result = submit.submit(client, config)

        assert _quoted_tests(client) == [2, 0]
        (form,) = client.bodies(_ADD)
        goods = form["pcbGoods"]
        assert (goods["flyingTest"], goods["testProduct"]) == (0, 0)
        assert result.report["forcedOptions"] == {"pcb.electrical_test": "Not Test"}
        assert result.ready

    def test_one_layer_batch_order_of_20_mm_keeps_fully_test(self, tmp_path):
        client, config = _one_layer_run(tmp_path, (20.0, 20.0))
        _quoted(client, "batch")

        result = submit.submit(client, config)

        assert _quoted_tests(client) == [2]
        assert result.report["defaultedOptions"]["pcb.electrical_test"] == _FULLY
        assert result.ready

    def test_small_one_layer_batch_order_on_purple_asks_for_a_test(self, tmp_path):
        # The form leaves Not Test, which Purple rules out.
        client, config = _one_layer_run(
            tmp_path, _SMALL, _ONE_LAYER.replace('"Green"', '"Purple"')
        )
        _quoted(client, "batch")

        message = _refused_before_draft(client, config)

        assert (
            '"Not Test", which the form leaves for this order, is not offered '
            f'with pcb.color "Purple"; state one of: "{_RANDOM}"'
        ) in message
        assert client.paths().count(_QUOTE) == 1

    def test_forced_random_test_stored_as_fully_test_fails_the_read_back(
        self, tmp_path
    ):
        client, config = _two_layer_run(tmp_path, _SMALL)
        _quoted(client, "batch", "batch")

        error = _submit_error(client, config)

        assert error.step == "read-back"
        assert 'pcb.electrical_test (pcbGoods.testProduct): sent 1; JLCPCB stored "2"' in (
            str(error)
        )


class TestQuotingAgain:
    def test_second_quote_that_leaves_the_request_unchanged_ends_the_quoting(
        self, tmp_path
    ):
        client, config = _two_layer_run(tmp_path, _SMALL, testProduct="1")
        first, second = _quoted(client, "batch", "batch")
        second["data"]["orderCountTolls"]["dummyMoney"] = 60.5
        second["data"]["smtPriceInfo"] = None

        assert submit.submit(client, config).ready

        assert client.paths().count(_QUOTE) == 2
        (form,) = client.bodies(_ADD)
        assert (form["pcbGoods"]["orderType"], form["pcbGoods"]["totalPrice"]) == (
            "batch",
            60.5,
        )

    def test_draft_takes_the_last_quotes_order_type(self, tmp_path):
        # The example quote takes Random Test back to the default, which
        # changes the request again.
        client, config = _two_layer_run(tmp_path, _SMALL)
        _quoted(client, "batch", "example", "example")

        assert submit.submit(client, config).ready

        assert _quoted_tests(client) == [2, 1, 2]
        (form,) = client.bodies(_ADD)
        assert form["pcbGoods"]["orderType"] == "example"
        assert form["pcbGoods"]["testProduct"] == 2

    def test_order_type_that_does_not_settle_fails_after_three_quotes(
        self, tmp_path
    ):
        client, config = _two_layer_run(tmp_path, _SMALL)
        _quoted(client, "batch", "example", "batch")

        message = _refused_before_draft(client, config)

        assert _quoted_tests(client) == [2, 1, 2]
        assert (
            'pcb.electrical_test: JLCPCB quotes the order as "example" with '
            f'"{_FULLY}" and as "batch" with "{_RANDOM}", so its order type '
            "does not settle; set one of them"
        ) in message


class TestThicknessByOrderType:
    def test_thickness_the_batch_list_lacks_fails_on_a_batch_quote(self, tmp_path):
        client, config = _clean_run(tmp_path)
        _offer_for_batch(client, 4, 1.0, 1.2)
        _quoted(client, "batch")

        message = _refused_before_draft(client, config)

        assert (
            "pcb.thickness: 1.6 mm is not offered for 4-layer batch orders; "
            "choose one of: 1.0, 1.2"
        ) in message
        assert client.paths().count(_THICKNESSES) == 1

    def test_thickness_the_batch_list_lacks_passes_an_example_quote(self, tmp_path):
        client, config = _clean_run(tmp_path)
        _offer_for_batch(client, 4, 1.0)

        assert submit.submit(client, config).ready


_ECONOMIC_DESIGNS = _ECONOMIC.replace(
    'different_design = 1\ndelivery_format = "Single PCB"\n',
    'different_design = 2\ndelivery_format = "Panel by Customer"\n'
    "panel_columns = 1\npanel_rows = 1\nx_out = \"Accept\"\n",
)


def _economic_designs_run(tmp_path: Path, config_text: str = _ECONOMIC_DESIGNS):
    client, config = _economic_run(tmp_path)
    config.path.write_text(config_text)
    client.responses[_READ_BACK]["data"]["pcbGoods"].update(
        stencilNumber=2, customerSestencilType=2
    )
    _store(client, "OU_BO", "Accept")
    return client, load_project_config(config.path)


class TestEconomicByOrderType:
    def test_economic_batch_order_of_two_designs_fails_naming_standard(
        self, tmp_path
    ):
        # efabb (~27989) switches such an order to Standard.
        client, config = _economic_designs_run(tmp_path)
        _quoted(client, "batch")

        assert (
            'pcba.type: "Economic" is not offered for more than one design '
            '(pcb.different_design 2) when JLCPCB quotes the order as "batch"; '
            'set "Standard"'
        ) in _refused_before_draft(client, config)

    def test_economic_example_order_of_two_designs_passes(self, tmp_path):
        client, config = _economic_designs_run(tmp_path)

        assert submit.submit(client, config).ready

    def test_economic_batch_order_of_one_design_passes(self, tmp_path):
        client, config = _economic_run(tmp_path)
        _quoted(client, "batch")

        assert submit.submit(client, config).ready


# A board with a side under the 50 mm from which efabb offers Superb
# Quality, Paper between PCBs, Precision outline and the ionic report
# (~25907-25937, ~35519-35524, ~27136).
_UNDER_50_MM = (60.0, 40.0)
_UNDER_50_MM_BOARD = "for boards with a side under 50 mm; the board is 60 x 40 mm"


_BLANK_BOX = _CONFIG.replace(_NO_PAPER, f'{_NO_PAPER}package_box = "Blank box"\n')


def _reporting(*reports: str) -> str:
    listed = ", ".join(f'"{report}"' for report in reports)
    return _CONFIG.replace(_NO_PAPER, f"{_NO_PAPER}inspection_report = [{listed}]\n")


def _report_minimum(client: FakeClient, minimum: str) -> None:
    client.responses[_SERVER_CONFIG]["data"][_REPORT_MINIMUM_KEY] = minimum


def _sent_reports(client: FakeClient) -> list[str]:
    return [label for code, _, label in _sent(client) if code == "IR"]


class TestServicesByOrder:
    def test_superb_quality_stated_on_an_example_order_fails(self, tmp_path):
        client, config = _limited_run(tmp_path, _SUPERB)

        message = _refused_before_draft(client, config)

        assert (
            '\n  pcb.appearance_quality: "Superb Quality" is not offered when '
            'JLCPCB quotes the order as "example"; set "IPC Class 2 Standard"'
        ) in message
        assert (
            "\n  pcb.paper_between_pcbs: true is not offered when JLCPCB quotes "
            'the order as "example"; set false'
        ) in message
        # The service list's batch-only Superb Quality is named once.
        assert message.count("pcb.appearance_quality:") == 1

    def test_superb_quality_stated_on_a_batch_order_is_sent(self, tmp_path):
        client, config = _limited_run(tmp_path, _SUPERB)
        _store(client, "AQ", "Superb Quality")
        _store(client, "PPBP", "Yes")
        _quoted(client, "batch")

        assert submit.submit(client, config).ready
        sent = _sent_services(client)
        assert sent["AQ"]["configOptionShow"] == "Superb Quality"
        assert sent["PPBP"]["configOptionShow"] == "Yes"

    def test_superb_quality_stated_on_a_board_under_50_mm_fails(self, tmp_path):
        client, config = _limited_run(tmp_path, _SUPERB)
        _detected_as(client, *_UNDER_50_MM)
        _quoted(client, "batch")

        message = _refused_before_draft(client, config)

        assert (
            '\n  pcb.appearance_quality: "Superb Quality" is not offered '
            f'{_UNDER_50_MM_BOARD}; set "IPC Class 2 Standard"'
        ) in message
        assert (
            "\n  pcb.paper_between_pcbs: true is not offered "
            f"{_UNDER_50_MM_BOARD}; set false"
        ) in message

    def test_left_out_superb_quality_is_forced_off_on_an_example_order(
        self, tmp_path
    ):
        # JLCPCB's defaults: Superb Quality and the paper it needs.
        client, config = _clean_run(tmp_path)
        _make_default(client, "AQ", "Superb Quality")
        _make_default(client, "PPBP", "Yes")
        _quoted(client, "example", "example")

        result = submit.submit(client, config)

        assert result.ready
        assert client.paths().count(_QUOTE) == 2
        assert result.report["forcedOptions"] == {
            "pcb.appearance_quality": "IPC Class 2 Standard",
            "pcb.paper_between_pcbs": False,
        }
        assert "pcb.appearance_quality" not in result.report["defaultedOptions"]
        sent = _sent_services(client)
        assert sent["AQ"]["configOptionShow"] == "IPC Class 2 Standard"
        assert sent["PPBP"]["configOptionShow"] == "No"

    def test_left_out_superb_quality_is_forced_off_on_a_board_under_50_mm(
        self, tmp_path
    ):
        client, config = _two_layer_run(tmp_path, _UNDER_50_MM, testProduct="1")
        _make_default(client, "AQ", "Superb Quality")
        _make_default(client, "PPBP", "Yes")
        _quoted(client, "batch", "batch")

        result = submit.submit(client, config)

        assert result.ready
        assert result.report["forcedOptions"] == {
            "pcb.electrical_test": _RANDOM,
            "pcb.appearance_quality": "IPC Class 2 Standard",
            "pcb.paper_between_pcbs": False,
        }

    def test_reports_at_the_server_minimum_are_sent(self, tmp_path):
        reports = ("Final Inspection Report", "Microsection Analysis Report")
        client, config = _limited_run(tmp_path, _reporting(*reports))
        _report_minimum(client, "5")
        _store(client, "IR", *reports)

        assert submit.submit(client, config).ready
        assert _sent_reports(client) == list(reports)

    def test_report_below_the_server_minimum_fails_before_upload(self, tmp_path):
        client, config = _limited_run(
            tmp_path,
            _reporting("Final Inspection Report", "Microsection Analysis Report"),
        )
        _report_minimum(client, "6")

        message = _refused_before_upload(client, config)

        assert (
            '\n  pcb.inspection_report: "Microsection Analysis Report" is not '
            "offered for fewer than 6 boards; pcb.quantity is 5; remove it"
        ) in message

    @pytest.mark.parametrize("minimum", ["", "0"])
    def test_reports_without_a_server_minimum_are_sent(self, tmp_path, minimum):
        client, config = _limited_run(
            tmp_path, _reporting("Microsection Analysis Report")
        )
        _report_minimum(client, minimum)
        _store(client, "IR", "Microsection Analysis Report")

        assert submit.submit(client, config).ready

    def test_ionic_report_on_a_board_under_50_mm_fails(self, tmp_path):
        client, config = _limited_run(
            tmp_path, _reporting("Ionic Contamination Test Report")
        )
        _report_minimum(client, "")
        _detected_as(client, *_UNDER_50_MM)

        assert (
            '\n  pcb.inspection_report: "Ionic Contamination Test Report" is not '
            f"offered {_UNDER_50_MM_BOARD}; remove it"
        ) in _refused_before_draft(client, config)

    def test_left_out_reports_the_quantity_rules_out_are_forced_off(
        self, tmp_path
    ):
        client, config = _clean_run(tmp_path)
        _make_default(client, "IR", "Microsection Analysis Report")
        _report_minimum(client, "6")
        _quoted(client, "example", "example")

        result = submit.submit(client, config)

        assert result.ready
        assert result.report["forcedOptions"] == {"pcb.inspection_report": []}
        assert _sent_reports(client) == ["No"]

    def test_precision_outline_on_a_board_under_50_mm_fails_before_the_quote(
        self, tmp_path
    ):
        client, config = _limited_run(
            tmp_path, _CONFIG.replace('"±0.2mm(Regular)"', '"±0.1mm(Precision)"')
        )
        _detected_as(client, *_UNDER_50_MM)

        assert (
            '\n  pcb.board_outline_tolerance: "±0.1mm(Precision)" is not offered '
            f'{_UNDER_50_MM_BOARD}; set "±0.2mm(Regular)"'
        ) in _refused_before_draft(client, config)
        assert _QUOTE not in client.paths()

    def test_option_the_list_offers_other_orders_fails(self, tmp_path):
        client, config = _limited_run(tmp_path, _BLANK_BOX)
        _listed_option(client, "PK_BOX", "Blank box")["orderType"] = "batch"

        assert (
            '\n  pcb.package_box: "Blank box" is offered only for "batch" orders, '
            'and JLCPCB quotes this one as "example"; choose one of: "With JLCPCB '
            'logo"'
        ) in _refused_before_draft(client, config)

    def test_option_whose_order_types_include_the_quotes_is_sent(self, tmp_path):
        client, config = _limited_run(tmp_path, _BLANK_BOX)
        _listed_option(client, "PK_BOX", "Blank box")["orderType"] = "batch,example"
        _store(client, "PK_BOX", "Blank box")

        assert submit.submit(client, config).ready

    def test_report_the_list_offers_other_orders_fails(self, tmp_path):
        client, config = _limited_run(tmp_path, _reporting("Final Inspection Report"))
        _listed_option(client, "IR", "Final Inspection Report")["orderType"] = "batch"

        assert (
            '\n  pcb.inspection_report: "Final Inspection Report" is offered only '
            'for "batch" orders, and JLCPCB quotes this one as "example"; remove it'
        ) in _refused_before_draft(client, config)

    def test_left_out_option_the_list_offers_other_orders_is_sent(self, tmp_path):
        # The form sends the list's default whatever its orderType.
        client, config = _clean_run(tmp_path)
        _listed_option(client, "PK_BOX", "With JLCPCB logo")["orderType"] = "batch"

        assert submit.submit(client, config).ready

    def test_option_order_type_of_another_shape_is_an_error(self, tmp_path):
        client, config = _clean_run(tmp_path)
        _listed_option(client, "PK_BOX", "Blank box")["orderType"] = ["batch"]

        with pytest.raises(JlcpcbAPIError, match="service list carries no orderType"):
            submit.submit(client, config)


# The quote fixture's total, as wr() sums it.
_QUOTED_TOTAL = 89.11
_CPF_STATED_FALSE = _CONFIG.replace(
    _NO_PAPER, f"{_NO_PAPER}confirm_production_file = false\n"
)
_CPF_STATED = "confirm_production_file = true\n"


def _confirm_threshold(client: FakeClient, threshold: str) -> None:
    client.responses[_SERVER_CONFIG]["data"][_CONFIRM_MONEY_KEY] = threshold


def _store_confirmed(client: FakeClient, auto_confirm: int) -> None:
    _store(client, "CPF", "Yes")
    goods = client.responses[_READ_BACK]["data"]["pcbGoods"]
    goods["autoConfirmProductionFile"] = auto_confirm


def _reached(threshold: str) -> str:
    return (
        "is not offered when the quoted total reaches JLCPCB's threshold of "
        f"{threshold} USD; the total is {_QUOTED_TOTAL} USD"
    )


class TestProductionFilePrice:
    def test_left_out_confirmation_is_forced_at_the_threshold(self, tmp_path):
        client, config = _clean_run(tmp_path)
        _confirm_threshold(client, str(_QUOTED_TOTAL))
        _store_confirmed(client, 0)
        _quoted(client, "example", "example")

        result = submit.submit(client, config)

        assert result.ready
        assert result.report["forcedOptions"] == {
            "pcb.confirm_production_file": True,
            "pcb.production_file_auto_confirm": False,
        }
        assert "pcb.confirm_production_file" not in result.report["defaultedOptions"]
        assert client.paths().count(_QUOTE) == 2
        (form,) = client.bodies(_ADD)
        assert form["pcbGoods"]["autoConfirmProductionFile"] == 0
        assert ("CPF", "需要", "Yes") in _sent(client)

    @pytest.mark.parametrize("threshold", ["89.12", ""])
    def test_total_below_the_threshold_forces_nothing(self, tmp_path, threshold):
        client, config = _clean_run(tmp_path)
        _confirm_threshold(client, threshold)

        result = submit.submit(client, config)

        assert result.ready
        assert result.report["forcedOptions"] == {}
        assert client.paths().count(_QUOTE) == 1

    def test_stated_false_at_the_threshold_fails_naming_it(self, tmp_path):
        client, config = _limited_run(tmp_path, _CPF_STATED_FALSE)
        _confirm_threshold(client, "80")

        assert (
            f"\n  pcb.confirm_production_file: false {_reached('80.00')}; set true"
        ) in _refused_before_draft(client, config)

    def test_stated_automatic_confirmation_at_the_threshold_fails(self, tmp_path):
        client, config = _limited_run(
            tmp_path,
            _CONFIG.replace(
                _NO_PAPER,
                f"{_NO_PAPER}{_CPF_STATED}production_file_auto_confirm = true\n",
            ),
        )
        _confirm_threshold(client, "80")

        assert (
            f"\n  pcb.production_file_auto_confirm: true {_reached('80.00')}; set false"
        ) in _refused_before_draft(client, config)

    def test_left_out_automatic_confirmation_is_forced_off(self, tmp_path):
        client, config = _limited_run(
            tmp_path, _CONFIG.replace(_NO_PAPER, f"{_NO_PAPER}{_CPF_STATED}")
        )
        _confirm_threshold(client, "80")
        _store_confirmed(client, 0)
        _quoted(client, "example", "example")

        result = submit.submit(client, config)

        assert result.ready
        assert result.report["forcedOptions"] == {
            "pcb.production_file_auto_confirm": False
        }
        (form,) = client.bodies(_ADD)
        assert form["pcbGoods"]["autoConfirmProductionFile"] == 0

    def test_confirmation_is_forced_on_the_second_quote_of_a_requote(
        self, tmp_path
    ):
        # The batch order forces Random Test, and the order quoted again
        # reaches the threshold.
        client, config = _two_layer_run(tmp_path, (100, 100), testProduct="1")
        _store_confirmed(client, 0)
        _confirm_threshold(client, "1000")
        answers = _quoted(client, "batch", "batch", "batch")
        for answer in answers[1:]:
            answer["data"]["orderCountTolls"]["dummyMoney"] = 1000

        result = submit.submit(client, config)

        assert result.ready
        assert result.report["forcedOptions"] == {
            "pcb.electrical_test": _RANDOM,
            "pcb.confirm_production_file": True,
            "pcb.production_file_auto_confirm": False,
        }
        cpf = _listed_service(client, "CPF")["serviceConfigAccessId"]
        assert [
            [
                entry["configOptionShow"]
                for entry in body["orderServiceConfigVos"]
                if entry["serviceConfigAccessId"] == cpf
            ]
            for body in client.bodies(_QUOTE)
        ] == [["No"], ["No"], ["Yes"]]


_STATING_FIXTURE = 'gold_fingers = false\nelectrical_test = "E-Test Fixture"\n'
_TEST_FIXTURE = _CONFIG.replace("gold_fingers = false\n", _STATING_FIXTURE)


def _test_rack(client: FakeClient, **values: str | None) -> None:
    """The server's E-Test Fixture values: the fixture's, open with a test
    rack area of 0.2 m², and ``switch`` and ``area`` besides."""
    keys = {"switch": _TEST_RACK_SWITCH, "area": _TEST_RACK_AREA}
    for name, value in values.items():
        client.responses[_SERVER_CONFIG]["data"][keys[name]] = value


def _test_fixture_run(tmp_path: Path, **rack: str | None):
    """HALSPA with E-Test Fixture, stored as sent: 0.0496 m² as the form
    computes its area, 0.248 m² for its 5 boards."""
    client, config = _limited_run(tmp_path, _TEST_FIXTURE)
    client.responses[_READ_BACK]["data"]["pcbGoods"]["testProduct"] = "6"
    _test_rack(client, **rack)
    return client, config


_NO_TEST_RACK = (
    'pcb.electrical_test: "E-Test Fixture" needs JLCPCB\'s E-Test Fixture '
    f'switch, which is off; set "{_FULLY}"'
)


class TestTestFixture:
    def test_batch_order_above_the_test_rack_area_passes(self, tmp_path):
        client, config = _test_fixture_run(tmp_path)
        _quoted(client, "batch")

        result = submit.submit(client, config)

        (form,) = client.bodies(_ADD)
        goods = form["pcbGoods"]
        assert (goods["flyingTest"], goods["testProduct"]) == (6, 6)
        assert result.ready

    def test_test_rack_values_are_asked_in_one_call_before_upload(self, tmp_path):
        client, config = _test_fixture_run(tmp_path)
        _quoted(client, "batch")

        submit.submit(client, config)

        assert client.bodies(_SERVER_CONFIG) == [_SERVER_KEYS]
        paths = client.paths()
        assert paths.index(_SERVER_CONFIG) < paths.index(_UPLOAD_GERBER)

    @pytest.mark.parametrize("switch", ["false", None])
    def test_switch_off_fails_before_upload(self, tmp_path, switch):
        client, config = _test_fixture_run(tmp_path, switch=switch)

        assert _NO_TEST_RACK in _refused_before_upload(client, config)

    def test_switch_off_leaves_the_area_unread(self, tmp_path):
        client, config = _test_fixture_run(tmp_path, switch="false", area=None)

        assert _NO_TEST_RACK in _refused_before_upload(client, config)

    def test_example_order_fails_before_the_draft(self, tmp_path):
        client, config = _test_fixture_run(tmp_path)

        assert (
            'pcb.electrical_test: "E-Test Fixture" needs a batch order, and '
            f'JLCPCB quotes this one as "example"; set "{_FULLY}"'
        ) in _refused_before_draft(client, config)

    def test_area_equal_to_the_test_rack_area_fails_before_the_draft(
        self, tmp_path
    ):
        # The form offers E-Test Fixture above the area only (~41836).
        client, config = _test_fixture_run(tmp_path, area="0.248")
        _quoted(client, "batch")

        assert (
            'pcb.electrical_test: "E-Test Fixture" needs the board area times '
            "pcb.quantity above JLCPCB's test rack area of 0.248 m²; the order "
            f'has 0.0496 m² x 5 = 0.248 m²; set "{_FULLY}"'
        ) in _refused_before_draft(client, config)

    def test_small_two_layer_order_is_told_the_test_its_order_takes(
        self, tmp_path
    ):
        client, config = _two_layer_run(
            tmp_path,
            _SMALL,
            _TWO_LAYERS.replace("gold_fingers = false\n", _STATING_FIXTURE),
        )
        _test_rack(client)
        _quoted(client, "batch")

        assert f'm²; set "{_RANDOM}"' in _refused_before_draft(client, config)

    def test_small_two_layer_order_is_told_the_report_that_rules_out_its_test(
        self, tmp_path
    ):
        client, config = _two_layer_run(
            tmp_path,
            _SMALL,
            _TWO_LAYERS.replace(
                "gold_fingers = false\n",
                f'{_STATING_FIXTURE}inspection_report = ["Electrical Test Report"]\n',
            ),
        )
        _test_rack(client)
        _quoted(client, "batch")

        assert (
            'pcb.inspection_report: "Electrical Test Report" rules out '
            f'"{_RANDOM}", the only electrical test the form leaves this order; '
            "remove it"
        ) in _refused_before_draft(client, config)

    def test_one_layer_order_of_20_mm_is_told_the_default_it_keeps(self, tmp_path):
        # The form leaves Not Test at 1 layer, but a left-out test keeps
        # Fully Test wherever the order offers it.
        client, config = _one_layer_run(
            tmp_path,
            (20.0, 20.0),
            _ONE_LAYER.replace("gold_fingers = false\n", _STATING_FIXTURE),
        )
        _test_rack(client)
        _quoted(client, "batch")

        assert f'm²; set "{_FULLY}"' in _refused_before_draft(client, config)

    @pytest.mark.parametrize("area", ["", "large", None])
    def test_area_that_is_not_a_number_is_an_error_before_upload(
        self, tmp_path, area
    ):
        client, config = _test_fixture_run(tmp_path, area=area)

        with pytest.raises(JlcpcbAPIError, match=_TEST_RACK_AREA):
            submit.submit(client, config)

        assert _UPLOAD_GERBER not in client.paths()


class TestAfterTheDraft:
    def test_stored_option_other_than_sent_is_an_error(self, tmp_path):
        client, config = _clean_run(tmp_path)
        client.responses[_READ_BACK]["data"]["pcbGoods"]["adornColor"] = "Black"

        error = _submit_error(client, config)

        assert error.step == "read-back"
        assert error.report["draftUrl"] == _DRAFT_URL
        assert "pcb.color" in str(error)
        assert '"Green"' in str(error) and '"Black"' in str(error)
        assert error.report["storedOptions"]["pcb.color"] == {
            "pcbGoods.adornColor": "Black"
        }
        assert _STOCK not in client.paths()

    def test_stored_product_type_other_than_sent_is_an_error(self, tmp_path):
        client, config = _clean_run(tmp_path)
        client.responses[_READ_BACK]["data"]["pcbGoods"]["orderProductType"] = 3

        error = _submit_error(client, config)

        assert error.step == "read-back"
        assert (
            "pcb.product_type (pcbGoods.orderProductType): sent 1; JLCPCB "
            "stored 3" in str(error)
        )

    def test_product_type_missing_from_the_read_back_is_an_error(self, tmp_path):
        client, config = _clean_run(tmp_path)
        del client.responses[_READ_BACK]["data"]["pcbGoods"]["orderProductType"]

        error = _submit_error(client, config)

        assert error.step == "read-back"
        assert (
            "pcb.product_type (pcbGoods.orderProductType): could not be checked "
            "against what was sent" in str(error)
        )

    def test_recoded_option_names_the_sent_value_and_its_code(self, tmp_path):
        client, config = _clean_run(tmp_path)
        client.responses[_READ_BACK]["data"]["pcbGoods"]["adornBestrow"] = "other"

        message = str(_submit_error(client, config))

        assert "pcb.via_covering" in message
        assert 'sent 3, stored as "\u8fc7\u5b54\u585e\u6cb9"' in message
        assert 'JLCPCB stored "other"' in message

    def test_tented_vias_on_two_layers_are_checked(self, tmp_path):
        client, config = _board_run(
            tmp_path,
            2,
            _CONFIG.replace("layers = 4", "layers = 2")
            .replace("inner_copper_weight = 0.5\n", "")
            .replace("specify_stackup = false\n", "")
            .replace('press_fit_holes = "No"\n', "")
            .replace('"Plugged"', '"Tented"'),
            insideCuprumThickness=None,
            adornBestrow="\u8fc7\u5b54\u76d6\u6cb9",
        )

        result = submit.submit(client, config)

        assert result.ready
        assert result.report["warnings"] == []


    def test_heavy_copper_reaches_the_draft_and_read_back(self, tmp_path):
        client, config = _heavy_copper_run(tmp_path)

        result = submit.submit(client, config)

        (form,) = client.bodies(_ADD)
        assert form["pcbGoods"]["cuprumThickness"] == 2.5
        assert result.ready
        assert result.report["warnings"] == []
        assert result.report["storedOptions"]["pcb.outer_copper_weight"] == {
            "pcbGoods.cuprumThickness": 2.5
        }

    def test_heavy_copper_stored_as_another_weight_is_an_error(self, tmp_path):
        client, config = _heavy_copper_run(tmp_path, stored=2.0)

        error = _submit_error(client, config)

        assert error.step == "read-back"
        assert (
            "pcb.outer_copper_weight (pcbGoods.cuprumThickness): sent 2.5; "
            "JLCPCB stored 2.0" in str(error)
        )

    def test_epoxy_filled_untented_vias_on_six_layers_are_checked(self, tmp_path):
        # Both HASL finishes are refused from 6 layers.
        client, config = _board_run(
            tmp_path,
            6,
            _CONFIG.replace("layers = 4", "layers = 6")
            .replace('"HASL(with lead)"', '"ENIG"\ngold_thickness = \'2 U"\'')
            .replace('"Plugged"', '"Epoxy Filled & Untented"')
            .replace('via_plating_method = "Not Specified"\n', ""),
            adornPut="ENIG-RoHS",
            adornBestrow="\u8fc7\u5b54\u5f00\u7a97",
            goldThickness=2.0,
        )

        result = submit.submit(client, config)

        assert result.ready
        assert result.report["warnings"] == [_SEQUENCE_UNCHECKED]
        assert result.report["storedOptions"]["pcb.via_covering"] == {
            "pcbGoods.adornBestrow": "\u8fc7\u5b54\u5f00\u7a97"
        }
        assert result.report["storedOptions"]["pcb.gold_thickness"] == {
            "pcbGoods.goldThickness": 2.0
        }

    def test_read_back_without_the_assembly_section_is_an_error(self, tmp_path):
        client, config = _clean_run(tmp_path)
        del client.responses[_READ_BACK]["data"]["smtGoodsCache"]

        error = _submit_error(client, config)

        assert error.step == "read-back"
        assert re.search("smtGoods(Cache|Param)", str(error))

    def test_assembly_options_are_checked_against_the_analysis_request(
        self, tmp_path
    ):
        # The draft and the analysis request send different spellBoardType
        # values, as the browser does; JLCPCB stores the analysis one.
        client, config = _clean_run(tmp_path)

        result = submit.submit(client, config)

        (form,) = client.bodies(_ADD)
        (analysis,) = client.bodies(_RESULT)
        assert form["smtGoodsParam"]["spellBoardType"] == 0
        assert analysis["smtGoodsParam"]["spellBoardType"] == 1
        assert result.ready

    def test_assembly_option_stored_as_the_draft_sent_it_is_an_error(
        self, tmp_path
    ):
        client, config = _clean_run(tmp_path)
        client.responses[_READ_BACK]["data"]["smtGoodsCache"]["spellBoardType"] = 0

        error = _submit_error(client, config)

        assert "smtGoodsCache.spellBoardType: sent 1" in str(error)

    def test_stored_field_the_cli_does_not_know_warns(self, tmp_path):
        client, config = _clean_run(tmp_path)
        client.responses[_READ_BACK]["data"]["pcbGoods"]["newOption"] = "x"

        result = submit.submit(client, config)

        assert result.ready
        assert any("pcbGoods.newOption" in w for w in result.report["warnings"])

    def test_board_option_missing_from_the_read_back_is_an_error(self, tmp_path):
        client, config = _clean_run(tmp_path)
        del client.responses[_READ_BACK]["data"]["pcbGoods"]["adornColor"]

        error = _submit_error(client, config)

        assert error.step == "read-back"
        assert (
            "pcb.color (pcbGoods.adornColor): could not be checked against what "
            "was sent" in str(error)
        )
        assert error.report["storedOptions"]["pcb.color"] == {}
        assert not [w for w in error.report["warnings"] if "adornColor" in w]
        assert _STOCK not in client.paths()

    def test_board_option_without_a_recorded_code_is_an_error(
        self, tmp_path, monkeypatch
    ):
        path = "pcbGoods.adornBestrow"
        unrecorded = replace(form_options.READBACK[path], recoding={})
        monkeypatch.setitem(form_options.READBACK, path, unrecorded)
        client, config = _clean_run(tmp_path)

        error = _submit_error(client, config)

        assert error.step == "read-back"
        assert (
            "pcb.via_covering (pcbGoods.adornBestrow): could not be checked "
            "against what was sent" in str(error)
        )
        assert _STOCK not in client.paths()

    def test_unchecked_and_differing_options_fail_together(self, tmp_path):
        client, config = _clean_run(tmp_path)
        stored = client.responses[_READ_BACK]["data"]["pcbGoods"]
        del stored["adornColor"]
        stored["charFontColor"] = "Black"

        message = str(_submit_error(client, config))

        assert (
            "JLCPCB's stored options differ from those sent or could not be "
            "checked:\n" in message
        )
        assert "  pcb.color (pcbGoods.adornColor): could not be checked" in message
        assert '  pcb.silkscreen (pcbGoods.charFontColor): sent "White"' in message

    def test_workflow_option_missing_from_the_read_back_warns(self, tmp_path):
        # Confirming parts placement chooses the order's workflow, not the
        # board or what is delivered.
        client, config = _clean_run(tmp_path)
        del client.responses[_READ_BACK]["data"]["smtGoodsCache"]["confirmFile"]

        result = submit.submit(client, config)

        assert result.ready
        assert result.report["warnings"] == [
            "smtGoodsCache.confirmFile: could not be checked against what was sent",
            _SEQUENCE_UNCHECKED,
        ]

    def test_template_field_missing_from_the_read_back_warns(self, tmp_path):
        client, config = _clean_run(tmp_path)
        del client.responses[_READ_BACK]["data"]["pcbGoods"]["goodsType"]

        result = submit.submit(client, config)

        assert result.ready
        assert result.report["warnings"] == [
            "pcbGoods.goodsType: could not be checked against what was sent",
            _SEQUENCE_UNCHECKED,
        ]

    def test_report_gives_each_services_stored_entries(self, tmp_path):
        client, config = _clean_run(tmp_path)

        stored = submit.submit(client, config).report["storedOptions"]

        assert stored["pcb.board_outline_tolerance"] == {
            "orderServiceAddCartVos.BOT": [_stored_service(client, "BOT")]
        }
        assert stored["pcb.inspection_report"] == {
            "orderServiceAddCartVos.IR": [_stored_service(client, "IR")]
        }

    def test_service_stored_with_another_option_fails_naming_its_key(
        self, tmp_path
    ):
        client, config = _clean_run(tmp_path)
        _stored_service(client, "BOT")["configOptionName"] = "精锣±0.1mm"

        error = _submit_error(client, config)

        assert error.step == "read-back"
        assert (
            "  pcb.board_outline_tolerance (orderServiceAddCartVos.BOT): sent "
            '["±0.2mm(Regular)"], stored as ["普锣±0.2mm"]; JLCPCB stored '
            '["精锣±0.1mm"]'
        ) in str(error)
        assert _STOCK not in client.paths()

    def test_board_service_missing_from_the_read_back_is_an_error(self, tmp_path):
        client, config = _clean_run(tmp_path)
        _stored_services(client).remove(_stored_service(client, "MVHC"))

        error = _submit_error(client, config)

        assert error.step == "read-back"
        assert (
            "  pcb.min_via_hole (orderServiceAddCartVos.MVHC): could not be "
            "checked against what was sent"
        ) in str(error)

    @pytest.mark.parametrize("code", ["PK_BOX", "BVH"])
    def test_other_service_missing_from_the_read_back_warns(self, tmp_path, code):
        client, config = _clean_run(tmp_path)
        _stored_services(client).remove(_stored_service(client, code))

        result = submit.submit(client, config)

        assert result.ready
        assert result.report["warnings"] == [
            f"orderServiceAddCartVos.{code}: could not be checked against what "
            "was sent",
            _SEQUENCE_UNCHECKED,
        ]

    def test_stored_service_that_was_not_sent_warns(self, tmp_path):
        client, config = _clean_run(tmp_path)
        _stored_services(client).append(
            {
                "serviceConfigCode": "OU_BO",
                "serviceConfigName": "不接受打叉板",
                "serviceConfigShow": "X-out board",
                "configOptionName": "接受打叉板",
                "configOptionShow": "Accept",
                "serviceFee": 0.0,
                "configOptionAccessId": None,
            }
        )

        result = submit.submit(client, config)

        assert result.ready
        assert (
            "orderServiceAddCartVos.OU_BO: JLCPCB stores a service the draft did "
            "not send"
        ) in result.report["warnings"]

    def test_read_back_without_services_is_an_error(self, tmp_path):
        client, config = _clean_run(tmp_path)
        client.responses[_READ_BACK]["data"]["orderServiceAddCartVos"] = None

        error = _submit_error(client, config)

        assert error.step == "read-back"
        assert "the read-back has no orderServiceAddCartVos" in str(error)

    def test_stored_service_of_another_shape_is_an_error(self, tmp_path):
        client, config = _clean_run(tmp_path)
        del _stored_service(client, "BOT")["configOptionName"]

        error = _submit_error(client, config)

        assert error.step == "read-back"
        assert "configOptionName" in str(error)

    def test_refusal_carries_the_step_the_draft_and_the_report(self, tmp_path):
        client, config = _clean_run(tmp_path)
        refusal = JlcpcbRefusedError(f"{CART_HOST}/api{_PRICE}", 403, "text/html")
        client.responses[_PRICE] = refusal

        error = _submit_error(client, config)

        assert error.step == "price"
        assert error.cause is refusal
        assert error.report["draftUrl"] == _DRAFT_URL
        assert error.report["bom"]["problems"] == []

    def test_bom_changed_since_loading_is_not_uploaded(self, tmp_path):
        client, config = _clean_run(tmp_path)
        config.bom.path.write_text(config.bom.path.read_text() + "x,X1,fp,C1\r\n")

        error = _submit_error(client, config)

        assert error.step == "BOM upload"
        assert error.report["draftUrl"] == _DRAFT_URL
        assert isinstance(error.cause, ConfigError)
        assert "changed since the config was loaded" in str(error)
        assert client.paths()[-1] == _ADD

    def test_any_failure_is_handed_over_with_the_draft(self, tmp_path):
        client, config = _clean_run(tmp_path)
        config.cpl.path.write_text(_CPL + "R1,1.00,1.00,T,0.00\r\n")

        error = _submit_error(client, config)

        assert error.step == "CPL upload"
        assert error.report["draftUrl"] == _DRAFT_URL
        assert isinstance(error.cause, ConfigError)
        assert client.paths()[-1] == _UPLOAD_BOM_CPL

    def test_draft_answer_without_its_id_is_an_error(self, tmp_path):
        client, config = _clean_run(tmp_path)
        client.responses[_ADD]["message"] = None

        error = _submit_error(client, config)

        assert error.step == "draft"
        assert error.report["draftUrl"] == _DRAFT_URL
        assert not [w for w in error.report["warnings"] if "may not exist" in w]

    @pytest.mark.parametrize(
        "failure",
        [
            JlcpcbAPIError("Connection error: timed out"),
            JlcpcbRefusedError(f"{CART_HOST}/api{_ADD}", 403, "text/html"),
            TimeoutError("The read operation timed out"),
        ],
    )
    def test_failure_to_make_the_draft_hands_over_its_url(self, tmp_path, failure):
        # JLCPCB may have made the draft before the answer was lost.
        client, config = _clean_run(tmp_path)
        client.responses[_ADD] = failure

        error = _submit_error(client, config)

        assert error.step == "draft"
        assert error.cause is failure
        assert error.report["draftUrl"] == _DRAFT_URL
        assert [w for w in error.report["warnings"] if "may not exist" in w]
        assert client.paths()[-1] == _ADD

    @pytest.mark.parametrize("lines", [None, []])
    def test_analysis_without_its_lines_is_an_error(self, tmp_path, lines):
        client, config = _clean_run(tmp_path)
        data = client.responses[_RESULT]["data"]
        if lines is None:
            del data["componentList"]
        else:
            data["componentList"] = lines

        error = _submit_error(client, config)

        assert error.step == "BOM analysis"
        assert "componentList" in str(error)
        assert "bom" not in error.report

    def test_failed_analysis_names_jlcpcbs_message(self, tmp_path):
        client, config = _clean_run(tmp_path)
        failed = _fixture("bom_analyze_status_state2")
        failed["data"]["failedMsg"] = "Designator column not found"
        client.responses[_STATUS] = [failed]

        error = _submit_error(client, config)

        assert error.step == "BOM analysis"
        assert "Designator column not found" in str(error)
        assert _RESULT not in client.paths()

    def test_stock_check_that_does_not_confirm_is_an_error(self, tmp_path):
        client, config = _clean_run(tmp_path)
        client.responses[_STOCK]["data"] = False

        error = _submit_error(client, config)

        assert error.step == "stock check"
        assert _PRICE not in client.paths()

    def test_read_back_without_a_customer_code_fails_the_stock_check(
        self, tmp_path
    ):
        client, config = _clean_run(tmp_path)
        del client.responses[_READ_BACK]["data"]["pcbGoods"]["customerCode"]

        error = _submit_error(client, config)

        assert error.step == "stock check"
        assert "customerCode" in str(error)
        assert _STOCK not in client.paths()

    @pytest.mark.parametrize(
        ("path", "key"),
        [
            (("itemCosts",), "achieveDateList"),
            (("itemCosts", "smtPriceInfo"), "smtAchieves"),
        ],
    )
    def test_price_without_its_build_times_is_an_error(self, tmp_path, path, key):
        client, config = _clean_run(tmp_path)
        costs = client.responses[_PRICE]["data"]
        for name in path:
            costs = costs[name]
        del costs[key]

        error = _submit_error(client, config)

        assert error.step == "price"
        assert key in str(error)


def _invoke(monkeypatch, client: FakeClient, *args: str) -> Result:
    monkeypatch.setattr(cli_module, "get_web_client", lambda: client)
    return CliRunner().invoke(cli_module.cli, ["submit", *args])


def _bom_problem_run(tmp_path: Path):
    return FakeClient(_responses(_fixture("bom_analyze_result"))), _project(
        tmp_path, _lines()
    )


class TestSubmitCommand:
    def test_ready_draft_exits_0_with_the_report_on_stdout(
        self, tmp_path, monkeypatch
    ):
        client, config = _clean_run(tmp_path)

        result = _invoke(monkeypatch, client, "--config", str(config.path))

        assert result.exit_code == 0
        expected = submit.submit(FakeClient(_responses(_clean_analysis())), config)
        assert json.loads(result.stdout) == expected.report
        assert json.loads(result.stdout)["draftUrl"] == _DRAFT_URL
        assert result.stderr.splitlines()[-1] == f"Draft ready: {_DRAFT_URL}"

    def test_draft_step_names_the_url_before_making_the_draft(
        self, tmp_path, monkeypatch
    ):
        client, config = _clean_run(tmp_path)

        result = _invoke(monkeypatch, client, "--config", str(config.path))

        lines = result.stderr.splitlines()
        making = lines.index(f"Making the assembly draft at {_DRAFT_URL}")
        assert lines[making + 1] == "Draft made"

    def test_run_interrupted_at_the_draft_request_has_shown_its_url(
        self, tmp_path, monkeypatch
    ):
        client, config = _clean_run(tmp_path)
        post = client.api_post

        def interrupted_at_the_draft(path, data, **kwargs):
            if path == _ADD:
                raise KeyboardInterrupt
            return post(path, data, **kwargs)

        monkeypatch.setattr(client, "api_post", interrupted_at_the_draft)

        result = _invoke(monkeypatch, client, "--config", str(config.path))

        assert result.exit_code == 1
        assert result.stdout == ""
        lines = result.stderr.splitlines()
        assert f"Making the assembly draft at {_DRAFT_URL}" in lines
        assert "Draft made" not in lines

    def test_uses_the_config_in_the_working_directory(self, tmp_path, monkeypatch):
        client, config = _clean_run(tmp_path)
        monkeypatch.chdir(tmp_path)

        result = _invoke(monkeypatch, client)

        assert result.exit_code == 0
        assert json.loads(result.stdout)["config"] == str(config.path)

    def test_config_warnings_then_each_step_go_to_stderr(self, tmp_path, monkeypatch):
        client, config = _clean_run(tmp_path)
        later = config.bom.path.stat().st_mtime + 60
        os.utime(tmp_path / "HALSPA.kicad_pcb", (later, later))
        warnings = load_project_config(config.path).warnings

        result = _invoke(monkeypatch, client, "--config", str(config.path))

        lines = result.stderr.splitlines()
        assert warnings
        assert lines[: len(warnings)] == [f"Warning: {w}" for w in warnings]
        assert all(lines.count(f"Warning: {w}") == 1 for w in warnings)
        assert lines[len(warnings)] == "Checking the session"
        assert "Waiting for gerber detection" in lines
        assert lines.index("Uploading gerbers") < lines.index("Getting the price")

    @pytest.mark.parametrize("problems", [False, True])
    def test_warnings_the_run_adds_go_to_stderr_before_the_last_line(
        self, tmp_path, monkeypatch, problems
    ):
        client, config = (_bom_problem_run if problems else _clean_run)(tmp_path)
        client.responses[_READ_BACK]["data"]["pcbGoods"]["newOption"] = "x"

        result = _invoke(monkeypatch, client, "--config", str(config.path))

        unknown, unchecked = json.loads(result.stdout)["warnings"]
        assert "pcbGoods.newOption" in unknown
        assert unchecked == _SEQUENCE_UNCHECKED
        lines = result.stderr.splitlines()
        assert lines[-3:-1] == [f"Warning: {unknown}", f"Warning: {unchecked}"]
        assert lines[-1] == (
            f"Stopped on 20 BOM problems, listed in the report. Draft: {_DRAFT_URL}"
            if problems
            else f"Draft ready: {_DRAFT_URL}"
        )

    def test_bom_problems_exit_3_with_the_report_on_stdout(
        self, tmp_path, monkeypatch
    ):
        client, config = _bom_problem_run(tmp_path)

        result = _invoke(monkeypatch, client, "--config", str(config.path))

        assert result.exit_code == cli_module.EXIT_BOM_PROBLEMS
        report = json.loads(result.stdout)
        assert report["draftUrl"] == _DRAFT_URL
        assert len(report["bom"]["problems"]) == 20
        assert "price" not in report
        summary = result.stderr.splitlines()[-1]
        assert "20 BOM problems" in summary and _DRAFT_URL in summary

    def test_one_bom_problem_is_named_in_the_singular(self, tmp_path, monkeypatch):
        analysis = _clean_analysis()
        analysis["data"]["componentList"][0]["matchStatus"] = 4
        client = FakeClient(_responses(analysis))
        config = _project(tmp_path, _clean_lines())

        result = _invoke(monkeypatch, client, "--config", str(config.path))

        assert result.exit_code == cli_module.EXIT_BOM_PROBLEMS
        assert len(json.loads(result.stdout)["bom"]["problems"]) == 1
        assert result.stderr.splitlines()[-1] == (
            f"Stopped on 1 BOM problem, listed in the report. Draft: {_DRAFT_URL}"
        )

    def test_failure_after_the_draft_exits_1_with_the_report(
        self, tmp_path, monkeypatch
    ):
        client, config = _clean_run(tmp_path)
        client.responses[_STOCK]["data"] = False

        result = _invoke(monkeypatch, client, "--config", str(config.path))

        assert result.exit_code == 1
        report = json.loads(result.stdout)
        assert report["step"] == "stock check"
        assert report["error"] == "JLCPCB did not confirm the stock of the selected parts"
        assert report["draftUrl"] == _DRAFT_URL
        assert report["bom"]["problems"] == []
        assert result.stderr.splitlines()[-1] == (
            "Error: stock check failed: "
            "JLCPCB did not confirm the stock of the selected parts"
        )

    def test_failed_draft_request_says_the_draft_may_not_exist(
        self, tmp_path, monkeypatch
    ):
        client, config = _clean_run(tmp_path)
        client.responses[_ADD] = JlcpcbAPIError("Connection error: timed out")

        result = _invoke(monkeypatch, client, "--config", str(config.path))

        assert result.exit_code == 1
        report = json.loads(result.stdout)
        assert (report["step"], report["draftUrl"]) == ("draft", _DRAFT_URL)
        warning = "draftUrl: making the draft failed, so it may not exist"
        assert report["warnings"] == [warning]
        assert result.stderr.splitlines()[-2:] == [
            f"Warning: {warning}",
            "Error: draft failed: Connection error: timed out",
        ]

    def test_failure_outside_jlcpcbs_errors_after_the_draft_gives_the_report(
        self, tmp_path, monkeypatch
    ):
        client, config = _clean_run(tmp_path)
        client.responses[_PRICE] = TimeoutError("The read operation timed out")

        result = _invoke(monkeypatch, client, "--config", str(config.path))

        assert result.exit_code == 1
        report = json.loads(result.stdout)
        assert (report["step"], report["error"], report["draftUrl"]) == (
            "price",
            "The read operation timed out",
            _DRAFT_URL,
        )
        assert result.stderr.splitlines()[-1] == (
            "Error: price failed: The read operation timed out"
        )

    def test_failure_before_the_draft_prints_only_the_error(
        self, tmp_path, monkeypatch
    ):
        client, config = _clean_run(tmp_path)
        expired = "Session expired (code 460). Run 'jlcpcb-cli login'"
        client.responses[_SESSION] = JlcpcbAPIError(expired)

        result = _invoke(monkeypatch, client, "--config", str(config.path))

        assert result.exit_code == 1
        assert result.stdout == ""
        assert result.stderr.splitlines()[-1] == f"Error: {expired}"

    def test_config_error_exits_1_with_only_the_error(self, tmp_path, monkeypatch):
        client, config = _clean_run(tmp_path)
        config.path.write_text(_CONFIG.replace('"Green"', '"Plaid"'))

        result = _invoke(monkeypatch, client, "--config", str(config.path))

        assert result.exit_code == 1
        assert result.stdout == ""
        assert result.stderr.startswith(f"Error: {config.path}:\n")
        assert "pcb.color" in result.stderr
        assert client.calls == []

    @pytest.mark.parametrize(
        ("args", "named"),
        [
            (("--config", "missing.toml"), "'missing.toml' does not exist"),
            (("--conf", "other.toml"), "no such option"),
            ((), "'jlcpcb.toml' does not exist"),
        ],
    )
    def test_usage_errors_exit_2(self, tmp_path, monkeypatch, args, named):
        client, _ = _clean_run(tmp_path)
        (tmp_path / "jlcpcb.toml").rename(tmp_path / "other.toml")
        monkeypatch.chdir(tmp_path)

        result = _invoke(monkeypatch, client, *args)

        assert result.exit_code == 2
        assert result.stdout == ""
        assert named in result.stderr.lower()
        assert client.calls == []

    @pytest.mark.parametrize(
        ("path", "draft"), [(_UPLOAD_GERBER, False), (_PRICE, True)]
    )
    def test_refusal_says_to_finish_in_the_browser(
        self, tmp_path, monkeypatch, path, draft
    ):
        client, config = _clean_run(tmp_path)
        client.responses[path] = JlcpcbRefusedError(
            f"{CART_HOST}/api{path}", 403, "text/html"
        )

        result = _invoke(monkeypatch, client, "--config", str(config.path))

        assert result.exit_code == 1
        assert bool(result.stdout) == draft
        error = result.stderr.splitlines()[-1]
        assert error.startswith("Error: ")
        assert "JLCPCB refused the request" in error
        assert "finish the submission in the browser" in error.lower()

    def test_refusal_before_the_analysis_says_to_start_the_order_again(
        self, tmp_path, monkeypatch
    ):
        client, config = _clean_run(tmp_path)
        config.path.write_text(_CONFIG + 'board_cleaning = "Dry-ice cleaning"\n')
        client.responses[f"{_UPLOAD_BOM_CPL}?bom"] = JlcpcbRefusedError(
            f"{CART_HOST}/api{_UPLOAD_BOM_CPL}", 403, "text/html"
        )

        result = _invoke(monkeypatch, client, "--config", str(config.path))

        assert result.exit_code == 1
        *_, warning, error = result.stderr.splitlines()
        assert warning.startswith(
            "Warning: draftUrl: JLCPCB stores the PCBA advanced options"
        )
        assert error.startswith("Error: BOM upload failed: JLCPCB refused")
        assert error.endswith(
            " Start the order again in the browser instead of finishing this "
            "draft."
        )

    @pytest.mark.parametrize("problems", [False, True])
    def test_no_call_goes_past_the_draft(self, tmp_path, monkeypatch, problems):
        client, config = (_bom_problem_run if problems else _clean_run)(tmp_path)

        result = _invoke(monkeypatch, client, "--config", str(config.path))

        assert result.exit_code == (cli_module.EXIT_BOM_PROBLEMS if problems else 0)
        assert set(client.paths()) <= set(_RECORDED_FLOW)
        assert not [p for p in client.paths() for word in _FORBIDDEN if word in p]


class TestReadme:
    def test_sample_config_is_the_halspa_example(self, tmp_path):
        readme = (Path(__file__).parents[1] / "README.md").read_text()
        section = readme.split("\n## Submitting an order\n", 1)[1]
        sample = re.search(r"```toml\n(.*?)```", section, re.S)
        halspa = _project(tmp_path, _clean_lines())
        assert sample
        (tmp_path / "jlcpcb.toml").write_text(sample[1])

        config = load_project_config(tmp_path / "jlcpcb.toml")

        assert config.options == halspa.options
        assert config.payload == halspa.payload
        assert (config.board, config.gerbers.path, config.bom.path, config.cpl.path) == (
            halspa.board,
            halspa.gerbers.path,
            halspa.bom.path,
            halspa.cpl.path,
        )
