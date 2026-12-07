"""Tests for loading and checking a project's jlcpcb.toml."""

import copy
import hashlib
import io
import json
import os
import zipfile
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from jlcpcb_cli.core import form_options
from jlcpcb_cli.core.project_config import ConfigError, load_project_config

type Table = dict[str, str | int | float | bool | list[str]]

_HALSPA: dict[str, Table] = {
    "board": {"kicad_pcb": "HALSPA.kicad_pcb"},
    "files": {
        "gerbers": "assembly-panel/gerbers.zip",
        "bom": "assembly-panel/bom.csv",
        "cpl": "assembly-panel/pos.csv",
    },
    "pcb": {
        "layers": 4,
        "base_material": "FR-4",
        "thickness": 1.6,
        "quantity": 5,
        "product_type": "Industrial/Consumer electronics",
        "different_design": 1,
        "delivery_format": "Single PCB",
        "color": "Green",
        "silkscreen": "White",
        "surface_finish": "HASL(with lead)",
        "outer_copper_weight": 1,
        "inner_copper_weight": 0.5,
        "via_covering": "Plugged",
        "mark_on_pcb": "Remove Mark",
        "castellated_holes": False,
        "specify_stackup": False,
        "material_type": "FR4 TG135",
        "gold_fingers": False,
        "via_plating_method": "Not Specified",
        "min_via_hole": "0.3mm/(0.4/0.45mm)",
        "board_outline_tolerance": "±0.2mm(Regular)",
        "press_fit_holes": "No",
        "edge_plating": False,
        "ul_marking": "No",
        "silkscreen_technology": "Ink-jet Printing Silkscreen",
    },
    "pcba": {
        "type": "Standard",
        "side": "Both Sides",
        "quantity": 5,
        "fiducials": "Added by Customer",
        "confirm_parts_placement": False,
        "solder_paste": "High temp.",
        "conformal_coating": "No",
        "special_stencil": "No",
        "depanel": False,
    },
}

# The values the browser sent for these fields in the accepted HALSPA
# submission (newShoppingCart/temp/pcbGoods/add, 2026-12-01).
_HALSPA_PCB_GOODS = {
    "stencilLayer": 4,
    "plateType": 1,
    "stencilPly": "1.6",
    "stencilCounts": 5,
    "orderProductType": 1,
    "stencilNumber": 1,
    "inputStencilNumber": None,
    "customerSestencilType": 1,
    "customerSestencilX": 1,
    "customerSestencilY": 1,
    "Panel": "No",
    "adornColor": "Green",
    "preAdornColor": "Green",
    "charFontColor": "White",
    "adornPut": "HASL(with lead)",
    "goldThickness": 1,
    "cuprumThickness": 1,
    "insideCuprumThickness": 0.5,
    "adornBestrow": 3,
    "markOnPcbType": 1,
    "markOnPcb": {"markOnPcbType": 1},
    "isAddCustomerCode": "no",
    "castellatedHoles": "no",
    "castellatedHolesNum": None,
    "halfHole": "no",
    "halfHoleNumber": None,
    "impedanceFlag": "no",
    "impedanceTemplateCode": None,
    "showTagValue": "FR4 TG135",
    "goldFingerBevel": 0,
    "advancedOptionsDisabled1": False,
    "advancedOptionsDisabled2": False,
    "flyingTest": 2,
    "testProduct": 2,
    "remark": "",
    "orderRemark": "",
    "pcbAType": 0,
    "patchLocation": "TB",
    "patchType": "all",
    "pasteNumber": None,
    "locaitonHole": "yes",
    "fiducials": "yes",
    "confirmFile": False,
    "autoConfirmDfmFlag": True,
    "steelBackOrderFlag": False,
    "fixtureBackOrderFlag": False,
    "autoConfirmProductionFile": None,
}
_HALSPA_SMT_GOODS = {
    "pcbAType": 0,
    "patchLocation": "TB",
    "patchType": "all",
    "pasteNumber": 5,
    "locaitonHole": "yes",
    "fiducials": "yes",
    "confirmFile": False,
    "steelBackOrderFlag": False,
    "fixtureBackOrderFlag": False,
}
_SERVICES = "orderServiceAddCartVos"
_ADVANCED = "smtPersonalConfigs"
_REMARKS = "personalRemark"
# The PCBA advanced items HALSPA's config states, by code and English label
# (childNameEn), and the assembly remark's item at "No".
_HALSPA_ADVANCED = {
    "S010": "High temp.",
    "S01": "No",
    "S016": "No",
    "S05": "No",
    "S07": "No",
}
# The services the browser sent in the same submission, by code and English
# label (configOptionShow), but for FT155 and OR_BR, which the material
# JLCPCB lists chooses, and N2B, which the form adds by its Chinese name.
_HALSPA_SERVICES = {
    "VAPG": ["Not Specified"],
    "MVHC": ["0.3mm/(0.4/0.45mm)"],
    "BOT": ["±0.2mm(Regular)"],
    "PTH": ["No"],
    "ME_TR": ["No"],
    "UL": ["No"],
    "SI_TE": ["Ink-jet Printing Silkscreen"],
    "CPF": ["No"],
    "4WKT": ["No"],
    "PPBP": ["No"],
    "AQ": ["IPC Class 2 Standard"],
    "PK_BOX": ["With JLCPCB logo"],
    "IR": ["No"],
    "BVH": ["No"],
    "CKHE": ["No"],
    "BKDG": ["No"],
}

# The shared module's getPcbQty for FR-4: the list for 1 to 4 layers, which is
# the HALSPA form's, and the values only 6 or more layers add to it.
_QUANTITIES_TO_4_LAYERS = (
    5, 10, 15, 20, 25, 30, 50, 75, 100, 125, 150, 200, 250, 300, 350, 400,
    450, 500, 600, 700, 750, 800, 900, 1000, 1200, 1250, 1400, 1500, 1600,
    1750, 1800, 2000, 2400, 2500, 2800, 3000, 3500, 4000, 4500, 5000, 5500,
    6000, 6500, 7000, 7500, 8000, 8500, 9000, 9500, 10000, 11000, 12000,
    13000, 14000, 15000, 16000, 17000, 18000, 19000, 25000, 30000, 40000,
    50000, 60000, 70000,
)
_QUANTITIES_ONLY_FROM_6_LAYERS = (
    40, 60, 70, 80, 90, 110, 120, 140, 160, 175, 180, 220, 240, 270, 280, 320,
    360, 550, 650,
)
_EVERY_QUANTITY = tuple(
    sorted(_QUANTITIES_TO_4_LAYERS + _QUANTITIES_ONLY_FROM_6_LAYERS)
)

_BOM = 'Comment,Designator,Footprint,LCSC\r\n3.3k,"R1,R2",R_0603,C22978\r\n'
_CPL_HEADER = "Designator,Mid X,Mid Y,Layer,Rotation\r\n"
_CPL = _CPL_HEADER + "C1,223.20,-13.52,B,90.00\r\nR1,11.52,-163.84,T,90.00\r\n"

_ROOT_SCH = """(kicad_sch (version 20250114)
  (sheet (at 10 10) (size 20 20)
    (property "Sheetname" "Power")
    (property "Sheetfile" "power.kicad_sch")
  )
  (sheet (at 40 10) (size 20 20)
    (property "Sheetname" "Power 2")
    (property "Sheetfile" "power.kicad_sch")
  )
)
"""
_POWER_SCH = """(kicad_sch (version 20250114)
  (sheet (at 10 10) (size 20 20)
    (property "Sheetname" "Buck")
    (property "Sheetfile" "sub/buck.kicad_sch")
  )
)
"""
_LEAF_SCH = "(kicad_sch (version 20250114))\n"

_SOURCE_TIME = 1_700_000_000
_OUTPUT_TIME = _SOURCE_TIME + 3600


def _toml(config: dict[str, Table]) -> str:
    lines = []
    for section, table in config.items():
        lines.append(f"[{section}]")
        for key, value in table.items():
            if isinstance(value, bool):
                text = "true" if value else "false"
            elif isinstance(value, str):
                text = json.dumps(value, ensure_ascii=False)
            else:
                text = repr(value)
            lines.append(f"{key} = {text}")
    return "\n".join(lines) + "\n"


def _write(path: Path, text: str | bytes, mtime: int) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(text, bytes):
        path.write_bytes(text)
    else:
        path.write_text(text, encoding="utf-8")
    os.utime(path, (mtime, mtime))
    return path


_JOB = "gerber/HALSPA-panel.gbrjob"


def _functions(layers: int) -> dict[str, str]:
    """HALSPA's gerbers at a layer count and the function KiCad's job file
    gives each, listed as KiCad lists them: not in layer order."""
    inner = {
        f"HALSPA-panel-inner{n}.g{n}": f"Copper,L{n + 1},Inr"
        for n in range(1, layers - 1)
    }
    return {
        "HALSPA-panel-CuTop.gtl": "Copper,L1,Top",
        "HALSPA-panel-CuBottom.gbl": f"Copper,L{layers},Bot",
        "HALSPA-panel-SilkTop.gto": "Legend,Top",
        **inner,
    }


def _gerbers(functions: dict[str, str], folder: str = "gerber/") -> dict[str, str]:
    """KiKit's gerber zip by member: the gerbers and KiCad's job file, which
    names each by its path from the job file's folder."""
    job = {
        "FilesAttributes": [
            {"Path": path, "FileFunction": function}
            for path, function in functions.items()
        ]
    }
    return {f"{folder}HALSPA-panel.gbrjob": json.dumps(job)} | {
        f"{folder}{path}": "G04 gerber*\n" for path in functions
    }


def _zip(members: dict[str, str]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, text in members.items():
            archive.writestr(name, text)
    return buffer.getvalue()


def _project(
    root: Path,
    config: dict[str, Table] | None = None,
    *,
    cpl: str = _CPL,
    bom: str = _BOM,
    gerbers: dict[str, str] | None = None,
) -> Path:
    """Write a HALSPA-like KiCad project with fresh KiKit outputs: by
    default, gerbers of the config's layer count."""
    config = config or _HALSPA
    layers = config.get("pcb", {}).get("layers")
    if gerbers is None:
        gerbers = _gerbers(_functions(layers if isinstance(layers, int) else 4))
    _write(root / "HALSPA.kicad_pcb", "(kicad_pcb)\n", _SOURCE_TIME)
    _write(root / "HALSPA.kicad_sch", _ROOT_SCH, _SOURCE_TIME)
    _write(root / "power.kicad_sch", _POWER_SCH, _SOURCE_TIME)
    _write(root / "sub" / "buck.kicad_sch", _LEAF_SCH, _SOURCE_TIME)
    out = root / "assembly-panel"
    _write(out / "gerbers.zip", _zip(gerbers), _OUTPUT_TIME)
    _write(out / "bom.csv", bom, _OUTPUT_TIME)
    _write(out / "pos.csv", cpl, _OUTPUT_TIME)
    return _write(root / "jlcpcb.toml", _toml(config), _SOURCE_TIME)


def _halspa() -> dict[str, Table]:
    return copy.deepcopy(_HALSPA)


def _load_error(tmp_path: Path, config: dict[str, Table], **files) -> str:
    with pytest.raises(ConfigError) as exc:
        load_project_config(_project(tmp_path, config, **files))
    return str(exc.value)


def _problems(tmp_path: Path, config: dict[str, Table], **files) -> list[str]:
    """The problem lines of the error, after the line naming the file."""
    error = _load_error(tmp_path, config, **files)
    return [line.strip() for line in error.splitlines()[1:]]


_TEN_PERCENT = "±10% (±5Ω if value≤50Ω)"
_IMPEDANCE_CHOICES = f'"No requirement", "{_TEN_PERCENT}"'


def _specified(**pcb: str | bool) -> dict[str, Table]:
    """The HALSPA config on a named stackup without impedance control."""
    config = _halspa()
    config["pcb"].update(
        specify_stackup=True,
        layer_stackup="JLC04161H-7628",
        impedance_control="No requirement",
    )
    config["pcb"].update(pcb)
    return config


def _board(
    layers: int, thickness: float, **pcb: str | int | float | bool
) -> dict[str, Table]:
    """The HALSPA config for another stack-up, with options it allows."""
    config = _halspa()
    config["pcb"].update(layers=layers, thickness=thickness)
    if layers < 4:
        del config["pcb"]["inner_copper_weight"]
        del config["pcb"]["specify_stackup"]
    if layers <= 2:
        del config["pcb"]["press_fit_holes"]
    if layers not in (2, 4):
        del config["pcb"]["via_plating_method"]
    if layers == 1:
        config["pcb"]["via_covering"] = "Untented"
        del config["pcb"]["min_via_hole"]
        del config["pcb"]["board_outline_tolerance"]
    if layers >= 6:
        config["pcb"].update(
            surface_finish="ENIG", via_covering="Epoxy Filled & Capped"
        )
    config["pcb"].update(pcb)
    if config["pcb"]["surface_finish"] == "ENIG":
        config["pcb"].setdefault("gold_thickness", '1 U"')
    return config


class TestHalspa:
    def test_payload_matches_the_accepted_browser_submission(self, tmp_path):
        loaded = load_project_config(_project(tmp_path))

        pcb_goods = loaded.payload["pcbGoods"]
        smt_goods = loaded.payload["smtGoodsParam"]
        assert {k: pcb_goods[k] for k in _HALSPA_PCB_GOODS} == _HALSPA_PCB_GOODS
        assert {k: smt_goods[k] for k in _HALSPA_SMT_GOODS} == _HALSPA_SMT_GOODS

    def test_payload_holds_only_mapped_fields(self, tmp_path):
        loaded = load_project_config(_project(tmp_path))

        assert set(loaded.payload) == {
            "pcbGoods",
            "smtGoodsParam",
            _SERVICES,
            _ADVANCED,
            _REMARKS,
        }
        assert set(loaded.payload["pcbGoods"]) == set(_HALSPA_PCB_GOODS)
        assert set(loaded.payload["smtGoodsParam"]) == set(_HALSPA_SMT_GOODS)
        assert loaded.payload[_SERVICES] == _HALSPA_SERVICES
        assert loaded.payload[_ADVANCED] == _HALSPA_ADVANCED
        assert loaded.payload[_REMARKS] == {}

    def test_paths_resolve_next_to_the_config(self, tmp_path):
        loaded = load_project_config(_project(tmp_path))

        assert loaded.path == tmp_path / "jlcpcb.toml"
        assert loaded.board == tmp_path / "HALSPA.kicad_pcb"
        assert loaded.gerbers.path == tmp_path / "assembly-panel" / "gerbers.zip"
        assert loaded.bom.path == tmp_path / "assembly-panel" / "bom.csv"
        assert loaded.cpl.path == tmp_path / "assembly-panel" / "pos.csv"

    def test_exposes_the_configured_layer_count(self, tmp_path):
        assert load_project_config(_project(tmp_path)).layers == 4

    def test_options_echo_the_config(self, tmp_path):
        loaded = load_project_config(_project(tmp_path))

        assert loaded.options["pcb.via_covering"] == "Plugged"
        assert loaded.options["pcba.side"] == "Both Sides"

    def test_left_out_options_take_the_forms_defaults(self, tmp_path):
        loaded = load_project_config(_project(tmp_path))

        assert loaded.defaulted == (
            "pcb.electrical_test",
            "pcb.confirm_production_file",
            "pcb.kelvin_test",
            "pcb.paper_between_pcbs",
            "pcb.appearance_quality",
            "pcb.package_box",
            "pcb.inspection_report",
            "pcb.remark",
            "pcba.stencil_storage",
            "pcba.fixture_storage",
            "pcba.remark",
        )
        assert loaded.options["pcb.electrical_test"] == "Flying Probe Fully Test"

    def test_fresh_outputs_give_no_warning(self, tmp_path):
        assert load_project_config(_project(tmp_path)).warnings == ()

    def test_config_elsewhere_resolves_paths_relative_to_itself(
        self, tmp_path, monkeypatch
    ):
        project = tmp_path / "hardware"
        _project(project)
        config = _halspa()
        config["board"]["kicad_pcb"] = "../hardware/HALSPA.kicad_pcb"
        outputs = {"gerbers": "gerbers.zip", "bom": "bom.csv", "cpl": "pos.csv"}
        for key, name in outputs.items():
            config["files"][key] = f"../hardware/assembly-panel/{name}"
        path = _write(tmp_path / "orders" / "halspa.toml", _toml(config), _SOURCE_TIME)
        monkeypatch.chdir(tmp_path)

        loaded = load_project_config(path)

        assert loaded.board.resolve() == (project / "HALSPA.kicad_pcb").resolve()
        cpl = project / "assembly-panel" / "pos.csv"
        assert loaded.cpl.path.resolve() == cpl.resolve()


class TestConfigFile:
    def test_missing_config_names_the_path(self, tmp_path):
        with pytest.raises(ConfigError, match="jlcpcb.toml"):
            load_project_config(tmp_path / "jlcpcb.toml")

    def test_invalid_toml_names_the_file(self, tmp_path):
        path = _project(tmp_path)
        path.write_text("[pcb\nlayers = 4\n", encoding="utf-8")

        with pytest.raises(ConfigError, match="jlcpcb.toml"):
            load_project_config(path)

    def test_directory_in_place_of_the_config_is_named(self, tmp_path):
        with pytest.raises(ConfigError, match="Is a directory") as exc:
            load_project_config(tmp_path)

        assert str(tmp_path) in str(exc.value)

    @pytest.mark.skipif(os.geteuid() == 0, reason="root reads any file")
    def test_unreadable_config_is_named(self, tmp_path):
        path = _project(tmp_path)
        path.chmod(0)
        try:
            with pytest.raises(ConfigError, match="Permission denied") as exc:
                load_project_config(path)
        finally:
            path.chmod(0o644)

        assert str(path) in str(exc.value)

    def test_config_that_is_not_utf8_is_named(self, tmp_path):
        path = _project(tmp_path)
        path.write_bytes(b'[pcb]\ncolor = "\xff"\n')

        with pytest.raises(ConfigError, match="not UTF-8") as exc:
            load_project_config(path)

        assert str(path) in str(exc.value)

    def test_unknown_section_is_rejected(self, tmp_path):
        config = _halspa()
        config["stencil"] = {"thickness": 0.12}

        assert "stencil" in _load_error(tmp_path, config)

    def test_missing_section_is_rejected(self, tmp_path):
        config = _halspa()
        del config["pcba"]

        assert "pcba: missing section" in _problems(tmp_path, config)

    def test_missing_files_section_is_rejected(self, tmp_path):
        config = _halspa()
        del config["files"]

        assert "files: missing section" in _problems(tmp_path, config)

    def test_board_written_as_a_plain_key_is_rejected(self, tmp_path):
        config = _halspa()
        del config["board"]
        path = _project(tmp_path, config)
        path.write_text(
            'board = "HALSPA.kicad_pcb"\n' + _toml(config), encoding="utf-8"
        )

        with pytest.raises(ConfigError) as exc:
            load_project_config(path)

        assert "  board: must be a table" in str(exc.value).splitlines()


class TestOptionKeys:
    def test_misspelled_key_is_rejected_by_name(self, tmp_path):
        config = _halspa()
        config["pcb"]["thicknes"] = config["pcb"].pop("thickness")

        assert (
            "pcb.thicknes: unknown option; did you mean pcb.thickness?"
            in _problems(tmp_path, config)
        )

    def test_stray_key_with_no_close_match_is_rejected(self, tmp_path):
        config = _halspa()
        config["pcb"]["hovercraft"] = True

        assert _problems(tmp_path, config) == ["pcb.hovercraft: unknown option"]

    @pytest.mark.parametrize(
        ("layers", "missing", "where"),
        [
            (
                2,
                "",
                "; it applies only when pcb.specify_stackup is true, and "
                "pcb.specify_stackup applies only when pcb.layers is 4 or more",
            ),
            (
                4,
                "  pcb.specify_stackup: missing (required when pcb.layers is 4 "
                "or more); set one of: false, true\n",
                "",
            ),
        ],
    )
    @pytest.mark.parametrize("flag", [False, True])
    def test_boolean_impedance_control_names_its_choices(
        self, tmp_path, layers, missing, where, flag
    ):
        # Configs written before pcb.specify_stackup set Specify Stackup with
        # a boolean pcb.impedance_control; no boolean is an Impedance
        # Control choice.
        config = _board(layers, 1.6, impedance_control=flag)
        config["pcb"].pop("specify_stackup", None)

        assert _load_error(tmp_path, config) == (
            f"{tmp_path / 'jlcpcb.toml'}:\n{missing}"
            f"  pcb.impedance_control: {str(flag).lower()} is not one of: "
            f"{_IMPEDANCE_CHOICES}{where}"
        )

    def test_boolean_impedance_control_beside_specify_stackup_false(self, tmp_path):
        # A config that renamed the key but kept the old line is told both
        # that the value is not a choice and that the key does not apply.
        config = _board(4, 1.6, specify_stackup=False, impedance_control=False)

        assert _problems(tmp_path, config) == [
            f"pcb.impedance_control: false is not one of: {_IMPEDANCE_CHOICES}; "
            "it applies only when pcb.specify_stackup is true"
        ]

    def test_unknown_files_key_is_rejected(self, tmp_path):
        config = _halspa()
        config["files"]["stencil"] = "stencil.zip"

        assert "files.stencil" in _load_error(tmp_path, config)

    def test_missing_option_is_rejected_by_name(self, tmp_path):
        config = _halspa()
        del config["pcb"]["surface_finish"]

        assert "pcb.surface_finish" in _load_error(tmp_path, config)

    def test_every_missing_option_is_named_at_once(self, tmp_path):
        config = _halspa()
        del config["pcb"]["surface_finish"]
        del config["pcba"]["type"]

        message = _load_error(tmp_path, config)

        assert "pcb.surface_finish" in message
        assert "pcba.type" in message

    def test_missing_board_path_is_rejected(self, tmp_path):
        config = _halspa()
        del config["board"]["kicad_pcb"]

        assert "board.kicad_pcb" in _load_error(tmp_path, config)


class TestOptionValues:
    def test_colour_outside_the_allowed_set_lists_them(self, tmp_path):
        config = _halspa()
        config["pcb"]["color"] = "Pink"

        message = _load_error(tmp_path, config)

        assert "pcb.color" in message
        for colour in ("Green", "Purple", "Red", "Yellow", "Blue", "White", "Black"):
            assert colour in message

    def test_wrong_type_is_rejected(self, tmp_path):
        config = _halspa()
        config["pcb"]["layers"] = "4"

        assert "pcb.layers" in _load_error(tmp_path, config)

    def test_boolean_is_not_a_number(self, tmp_path):
        config = _halspa()
        config["pcb"]["quantity"] = True

        assert "pcb.quantity" in _load_error(tmp_path, config)

    def test_number_is_not_a_boolean(self, tmp_path):
        config = _halspa()
        config["pcb"]["castellated_holes"] = 0

        assert "pcb.castellated_holes" in _load_error(tmp_path, config)

    def test_quantity_outside_the_form_list_is_rejected(self, tmp_path):
        config = _halspa()
        config["pcb"]["quantity"] = 7

        assert "pcb.quantity" in _load_error(tmp_path, config)

    @pytest.mark.parametrize(
        ("layers", "offered"),
        [
            (2, _QUANTITIES_TO_4_LAYERS),
            (4, _QUANTITIES_TO_4_LAYERS),
            (6, _EVERY_QUANTITY),
        ],
    )
    def test_quantity_in_no_list_is_rejected_listing_those_the_layers_offer(
        self, tmp_path, layers, offered
    ):
        config = _board(layers, 1.6, quantity=45)

        assert _problems(tmp_path, config) == [
            "pcb.quantity: 45 is not one of: " + ", ".join(map(str, offered))
        ]

    def test_layer_count_below_one_is_rejected(self, tmp_path):
        config = _halspa()
        config["pcb"]["layers"] = 0

        assert "pcb.layers" in _load_error(tmp_path, config)

    def test_thickness_accepts_an_integer(self, tmp_path):
        config = _halspa()
        config["pcb"]["thickness"] = 2

        loaded = load_project_config(_project(tmp_path, config))

        assert loaded.payload["pcbGoods"]["stencilPly"] == "2.0"

    def test_thickness_outside_the_allowed_set_is_rejected(self, tmp_path):
        config = _halspa()
        config["pcb"]["thickness"] = 0.4

        assert "pcb.thickness" in _load_error(tmp_path, config)

    @pytest.mark.parametrize(("product", "code"), [("Aerospace", 2), ("Medical", 3)])
    def test_product_type_label_maps_to_its_code(self, tmp_path, product, code):
        config = _halspa()
        # Aerospace and Medical need the 4-wire Kelvin test.
        config["pcb"].update(product_type=product, kelvin_test=True)

        loaded = load_project_config(_project(tmp_path, config))

        assert loaded.payload["pcbGoods"]["orderProductType"] == code

    def test_product_type_is_required(self, tmp_path):
        config = _halspa()
        del config["pcb"]["product_type"]

        assert _problems(tmp_path, config) == [
            'pcb.product_type: missing; set one of: "Industrial/Consumer '
            'electronics", "Aerospace", "Medical"'
        ]

    def test_material_type_is_required(self, tmp_path):
        config = _halspa()
        del config["pcb"]["material_type"]

        assert _problems(tmp_path, config) == [
            "pcb.material_type: missing; set one of: a Material Type label "
            'JLCPCB lists for the board, such as "FR4 TG135"'
        ]

    def test_material_type_is_a_label(self, tmp_path):
        config = _halspa()
        config["pcb"]["material_type"] = 135

        assert _problems(tmp_path, config) == [
            "pcb.material_type: 135 is not a Material Type label JLCPCB lists "
            'for the board, such as "FR4 TG135"'
        ]

    def test_surface_finish_label_maps_to_the_payload_value(self, tmp_path):
        config = _board(4, 1.6, surface_finish="ENIG")

        loaded = load_project_config(_project(tmp_path, config))

        assert loaded.payload["pcbGoods"]["adornPut"] == "ENIG-RoHS"


class TestQuantityByLayers:
    @pytest.mark.parametrize("layers", [2, 4, 6])
    @pytest.mark.parametrize("quantity", _QUANTITIES_TO_4_LAYERS)
    def test_every_quantity_of_the_short_list_loads(self, tmp_path, quantity, layers):
        config = _board(layers, 1.6, quantity=quantity)

        loaded = load_project_config(_project(tmp_path, config))

        assert loaded.payload["pcbGoods"]["stencilCounts"] == quantity

    @pytest.mark.parametrize("quantity", _QUANTITIES_ONLY_FROM_6_LAYERS)
    def test_every_quantity_only_six_layers_offer_loads_there(
        self, tmp_path, quantity
    ):
        config = _board(6, 1.6, quantity=quantity)

        loaded = load_project_config(_project(tmp_path, config))

        assert loaded.payload["pcbGoods"]["stencilCounts"] == quantity

    def test_quantity_only_six_layers_offer_loads_on_eight(self, tmp_path):
        config = _board(8, 1.6, quantity=40)

        assert load_project_config(_project(tmp_path, config)).layers == 8

    @pytest.mark.parametrize("layers", [1, 2, 4])
    def test_quantity_only_six_layers_offer_is_rejected_below_six(
        self, tmp_path, layers
    ):
        config = _board(layers, 1.6, quantity=40)

        assert _problems(tmp_path, config) == [
            f"pcb.quantity: 40 is not offered for {layers}-layer boards, only "
            "from 6 layers"
        ]

    def test_quantity_in_no_list_lists_every_quantity_when_layers_are_invalid(
        self, tmp_path
    ):
        config = _halspa()
        config["pcb"].update(layers="four", quantity=45)

        assert (
            "pcb.quantity: 45 is not one of: " + ", ".join(map(str, _EVERY_QUANTITY))
            in _problems(tmp_path, config)
        )

    @pytest.mark.parametrize("quantity", [45, 40])
    def test_assembly_quantity_is_not_judged_against_a_quantity_not_offered(
        self, tmp_path, quantity
    ):
        config = _halspa()
        config["pcb"]["quantity"] = quantity
        config["pcba"]["quantity"] = 50

        assert [p.split(":")[0] for p in _problems(tmp_path, config)] == [
            "pcb.quantity"
        ]


class TestConditionalOptions:
    def test_inner_copper_is_required_for_four_layers(self, tmp_path):
        config = _halspa()
        del config["pcb"]["inner_copper_weight"]

        assert "pcb.inner_copper_weight" in _load_error(tmp_path, config)

    def test_inner_copper_is_rejected_for_two_layers(self, tmp_path):
        config = _halspa()
        config["pcb"]["layers"] = 2

        assert "pcb.inner_copper_weight" in _load_error(tmp_path, config)

    def test_two_layer_board_sends_no_inner_copper(self, tmp_path):
        config = _board(2, 1.6)

        loaded = load_project_config(_project(tmp_path, config))

        assert loaded.payload["pcbGoods"]["insideCuprumThickness"] is None

    def test_value_of_another_type_is_named_where_its_dependency_is_missing(
        self, tmp_path
    ):
        config = _halspa()
        del config["pcb"]["delivery_format"]
        config["pcb"]["panel_columns"] = "two"

        assert _problems(tmp_path, config) == [
            'pcb.delivery_format: missing; set one of: "Single PCB", '
            '"Panel by Customer"',
            'pcb.panel_columns: "two" is not a whole number',
        ]

    def test_value_of_another_type_is_named_where_the_option_does_not_apply(
        self, tmp_path
    ):
        config = _board(2, 1.6, inner_copper_weight="thick")

        assert _problems(tmp_path, config) == [
            'pcb.inner_copper_weight: "thick" is not one of: 0.5, 1.0, 2.0; '
            "it applies only when pcb.layers is 4 or more"
        ]

    def test_specify_stackup_is_required_from_four_layers(self, tmp_path):
        config = _halspa()
        del config["pcb"]["specify_stackup"]

        assert _problems(tmp_path, config) == [
            "pcb.specify_stackup: missing (required when pcb.layers is 4 or more); "
            "set one of: false, true"
        ]

    def test_specify_stackup_is_rejected_below_four_layers(self, tmp_path):
        config = _board(2, 1.6, specify_stackup=False)

        assert _problems(tmp_path, config) == [
            "pcb.specify_stackup: applies only when pcb.layers is 4 or more"
        ]

    def test_specified_stackup_sends_yes_and_leaves_the_code_to_the_list(
        self, tmp_path
    ):
        loaded = load_project_config(_project(tmp_path, _specified()))

        assert loaded.payload["pcbGoods"]["impedanceFlag"] == "yes"
        assert "impedanceTemplateCode" not in loaded.payload["pcbGoods"]
        assert loaded.options["pcb.layer_stackup"] == "JLC04161H-7628"

    def test_layer_stackup_is_required_with_a_specified_stackup(self, tmp_path):
        config = _specified()
        del config["pcb"]["layer_stackup"]

        assert _problems(tmp_path, config) == [
            "pcb.layer_stackup: missing (required when pcb.specify_stackup is "
            "true); set one of: a Layer Stackup label JLCPCB lists for the board, "
            'such as "JLC04161H-7628"'
        ]

    def test_layer_stackup_applies_only_with_a_specified_stackup(self, tmp_path):
        config = _halspa()
        config["pcb"]["layer_stackup"] = "JLC04161H-7628"

        assert _problems(tmp_path, config) == [
            "pcb.layer_stackup: applies only when pcb.specify_stackup is true"
        ]

    def test_layer_stackup_is_rejected_below_four_layers(self, tmp_path):
        # pcb.specify_stackup does not apply, so neither does its dependent.
        config = _board(2, 1.6, layer_stackup="JLC04161H-7628")

        assert _problems(tmp_path, config) == [
            "pcb.layer_stackup: applies only when pcb.specify_stackup is true, "
            "and pcb.specify_stackup applies only when pcb.layers is 4 or more"
        ]

    def test_two_layer_board_sends_no_stackup(self, tmp_path):
        loaded = load_project_config(_project(tmp_path, _board(2, 1.6)))

        assert loaded.payload["pcbGoods"]["impedanceFlag"] == "no"
        assert loaded.payload["pcbGoods"]["impedanceTemplateCode"] is None

    def test_dependent_of_an_invalid_option_is_not_judged(self, tmp_path):
        config = _halspa()
        config["pcb"]["layers"] = "four"

        message = _load_error(tmp_path, config)

        assert "pcb.layers" in message
        assert "pcb.inner_copper_weight" not in message

    def test_panel_by_customer_sends_its_columns_and_rows(self, tmp_path):
        config = _halspa()
        config["pcb"]["delivery_format"] = "Panel by Customer"
        config["pcb"]["panel_columns"] = 3
        config["pcb"]["panel_rows"] = 2
        config["pcb"]["x_out"] = "Accept"

        goods = load_project_config(_project(tmp_path, config)).payload["pcbGoods"]

        assert goods["customerSestencilType"] == 2
        assert goods["customerSestencilX"] == 3
        assert goods["customerSestencilY"] == 2

    def test_panel_by_customer_requires_its_columns(self, tmp_path):
        config = _halspa()
        config["pcb"]["delivery_format"] = "Panel by Customer"
        config["pcb"]["panel_rows"] = 2

        assert "pcb.panel_columns" in _load_error(tmp_path, config)

    def test_panel_columns_are_rejected_for_a_single_pcb(self, tmp_path):
        config = _halspa()
        config["pcb"]["panel_columns"] = 3

        assert "pcb.panel_columns" in _load_error(tmp_path, config)

    def test_castellated_holes_send_their_edges(self, tmp_path):
        config = _halspa()
        config["pcb"]["castellated_holes"] = True
        config["pcb"]["castellated_hole_edges"] = 2

        goods = load_project_config(_project(tmp_path, config)).payload["pcbGoods"]

        assert goods["castellatedHoles"] == "yes"
        assert goods["castellatedHolesNum"] == 2
        assert goods["halfHole"] == "yes"
        assert goods["halfHoleNumber"] == 2

    def test_gold_thickness_is_required_with_enig(self, tmp_path):
        config = _board(4, 1.6, surface_finish="ENIG")
        del config["pcb"]["gold_thickness"]

        assert _problems(tmp_path, config) == [
            'pcb.gold_thickness: missing (required when pcb.surface_finish is '
            '"ENIG"); set one of: "1 U\\"", "2 U\\""'
        ]

    def test_gold_thickness_is_rejected_without_enig(self, tmp_path):
        config = _halspa()
        config["pcb"]["gold_thickness"] = '1 U"'

        assert _problems(tmp_path, config) == [
            'pcb.gold_thickness: applies only when pcb.surface_finish is "ENIG"'
        ]

    def test_enig_sends_its_gold_thickness(self, tmp_path):
        config = _board(4, 1.6, surface_finish="ENIG", gold_thickness='2 U"')

        goods = load_project_config(_project(tmp_path, config)).payload["pcbGoods"]

        assert goods["goldThickness"] == 2

    def test_finish_other_than_enig_sends_one_microinch_of_gold(self, tmp_path):
        loaded = load_project_config(_project(tmp_path))

        assert loaded.payload["pcbGoods"]["goldThickness"] == 1

    def test_gold_fingers_send_their_chamfer(self, tmp_path):
        config = _halspa()
        config["pcb"]["gold_fingers"] = True
        config["pcb"]["gold_finger_chamfer"] = "45°"

        goods = load_project_config(_project(tmp_path, config)).payload["pcbGoods"]

        assert goods["goldFingerBevel"] == 3

    def test_economic_assembly_requires_tooling_holes(self, tmp_path):
        config = _halspa()
        config["pcba"].update(type="Economic", side="Top Side")
        del config["pcba"]["fiducials"]

        assert "pcba.tooling_holes" in _load_error(tmp_path, config)

    def test_economic_assembly_rejects_fiducials(self, tmp_path):
        config = _halspa()
        config["pcba"].update(
            type="Economic", side="Top Side", tooling_holes="Added by Customer"
        )

        assert "pcba.fiducials" in _load_error(tmp_path, config)

    def test_economic_assembly_sends_tooling_holes(self, tmp_path):
        config = _halspa()
        del config["pcba"]["fiducials"]
        config["pcba"].update(
            type="Economic", side="Top Side", tooling_holes="Added by Customer"
        )
        cpl = _CPL_HEADER + "R1,1,1,T,0\r\n"

        loaded = load_project_config(_project(tmp_path, config, cpl=cpl))

        smt_goods = loaded.payload["smtGoodsParam"]
        assert smt_goods["pcbAType"] == 1
        assert smt_goods["locaitonHole"] == "no"
        assert smt_goods["fiducials"] == "no"


class TestImpedanceControl:
    def test_is_required_with_a_specified_stackup(self, tmp_path):
        config = _specified()
        del config["pcb"]["impedance_control"]

        assert _problems(tmp_path, config) == [
            "pcb.impedance_control: missing (required when pcb.specify_stackup is "
            f"true); set one of: {_IMPEDANCE_CHOICES}"
        ]

    def test_applies_only_with_a_specified_stackup(self, tmp_path):
        config = _halspa()
        config["pcb"]["impedance_control"] = "No requirement"

        assert _problems(tmp_path, config) == [
            "pcb.impedance_control: applies only when pcb.specify_stackup is true"
        ]

    def test_is_rejected_below_four_layers(self, tmp_path):
        config = _board(2, 1.6, impedance_control="No requirement")

        assert _problems(tmp_path, config) == [
            "pcb.impedance_control: applies only when pcb.specify_stackup is true, "
            "and pcb.specify_stackup applies only when pcb.layers is 4 or more"
        ]

    def test_no_requirement_sends_its_service_and_the_report_at_no(self, tmp_path):
        # efabb's add (~32760) sends IM_TR and ITR at their chosen options
        # whenever the stackup is specified.
        loaded = load_project_config(_project(tmp_path, _specified()))

        services = loaded.payload[_SERVICES]
        assert (services["IM_TR"], services["ITR"]) == (["No requirement"], ["No"])
        assert "pcb.impedance_test_report" not in loaded.options

    def test_unspecified_stackup_sends_neither_service(self, tmp_path):
        services = load_project_config(_project(tmp_path)).payload[_SERVICES]

        assert "IM_TR" not in services
        assert "ITR" not in services

    def test_ten_percent_leaves_the_report_out_by_default(self, tmp_path):
        config = _specified(impedance_control=_TEN_PERCENT)

        loaded = load_project_config(_project(tmp_path, config))

        services = loaded.payload[_SERVICES]
        assert (services["IM_TR"], services["ITR"]) == ([_TEN_PERCENT], ["No"])
        assert loaded.options["pcb.impedance_test_report"] is False
        assert "pcb.impedance_test_report" in loaded.defaulted

    def test_ten_percent_takes_the_report(self, tmp_path):
        config = _specified(
            impedance_control=_TEN_PERCENT, impedance_test_report=True
        )

        services = load_project_config(_project(tmp_path, config)).payload[_SERVICES]

        assert services["ITR"] == ["Yes"]

    def test_ten_percent_confirms_the_production_file_by_default(self, tmp_path):
        # efabb handleClickImpedanceControl (~35880-35887): ±10% sets Confirm
        # Production file Yes with "Do not confirm automatically" ticked.
        config = _specified(impedance_control=_TEN_PERCENT)

        loaded = load_project_config(_project(tmp_path, config))

        assert loaded.payload[_SERVICES]["CPF"] == ["Yes"]
        assert loaded.payload["pcbGoods"]["autoConfirmProductionFile"] == 0
        assert loaded.options["pcb.confirm_production_file"] is True
        assert loaded.options["pcb.production_file_auto_confirm"] is False
        assert {
            "pcb.confirm_production_file",
            "pcb.production_file_auto_confirm",
        } <= set(loaded.defaulted)

    def test_ten_percent_keeps_a_stated_production_file(self, tmp_path):
        # efabb ~41402: the Confirm Production file buttons stay enabled.
        config = _specified(
            impedance_control=_TEN_PERCENT, confirm_production_file=False
        )

        loaded = load_project_config(_project(tmp_path, config))

        assert loaded.payload[_SERVICES]["CPF"] == ["No"]
        assert loaded.payload["pcbGoods"]["autoConfirmProductionFile"] is None

    def test_ten_percent_keeps_a_stated_automatic_confirmation(self, tmp_path):
        config = _specified(
            impedance_control=_TEN_PERCENT, production_file_auto_confirm=True
        )

        loaded = load_project_config(_project(tmp_path, config))

        assert loaded.payload[_SERVICES]["CPF"] == ["Yes"]
        assert loaded.payload["pcbGoods"]["autoConfirmProductionFile"] == 1

    def test_no_requirement_keeps_the_production_file_defaults(self, tmp_path):
        loaded = load_project_config(_project(tmp_path, _specified()))

        assert loaded.payload[_SERVICES]["CPF"] == ["No"]
        assert loaded.payload["pcbGoods"]["autoConfirmProductionFile"] is None

    def test_ten_percent_is_not_offered_on_the_no_requirement_stackup(
        self, tmp_path
    ):
        config = _specified(
            impedance_control=_TEN_PERCENT, layer_stackup="No requirement"
        )

        assert _problems(tmp_path, config) == [
            f'pcb.impedance_control: "{_TEN_PERCENT}" is not offered with '
            'pcb.layer_stackup "No requirement"; set "No requirement" or name '
            "another stackup"
        ]

    def test_no_requirement_is_offered_on_the_no_requirement_stackup(
        self, tmp_path
    ):
        config = _specified(layer_stackup="No requirement")

        loaded = load_project_config(_project(tmp_path, config))

        assert loaded.options["pcb.impedance_control"] == "No requirement"

    @pytest.mark.parametrize("report", [True, False])
    def test_report_applies_only_with_ten_percent(self, tmp_path, report):
        config = _specified(impedance_test_report=report)

        assert _problems(tmp_path, config) == [
            "pcb.impedance_test_report: applies only when pcb.impedance_control "
            f'is "{_TEN_PERCENT}"'
        ]

    def test_report_is_rejected_without_a_specified_stackup(self, tmp_path):
        config = _halspa()
        config["pcb"]["impedance_test_report"] = False

        assert _problems(tmp_path, config) == [
            "pcb.impedance_test_report: applies only when pcb.impedance_control "
            f'is "{_TEN_PERCENT}", and pcb.impedance_control applies only when '
            "pcb.specify_stackup is true"
        ]


class TestCrossOptionRules:
    def test_white_mask_needs_black_silkscreen(self, tmp_path):
        config = _halspa()
        config["pcb"]["color"] = "White"

        message = _load_error(tmp_path, config)

        assert "pcb.silkscreen" in message
        assert "Black" in message

    def test_via_covering_must_be_offered_for_the_layer_count(self, tmp_path):
        config = _halspa()
        config["pcb"]["via_covering"] = "Tented"

        assert "pcb.via_covering" in _load_error(tmp_path, config)

    def test_six_layer_boards_name_untented_vias_epoxy_filled(self, tmp_path):
        config = _halspa()
        config["pcb"].update(layers=6, via_covering="Untented")

        assert "Epoxy Filled & Untented" in _load_error(tmp_path, config)

    def test_both_sides_needs_standard_assembly(self, tmp_path):
        config = _halspa()
        del config["pcba"]["fiducials"]
        config["pcba"].update(type="Economic", tooling_holes="Added by JLCPCB")

        assert "pcba.side" in _load_error(tmp_path, config)

    def test_economic_assembly_of_an_osp_board_needs_standard(self, tmp_path):
        config = _halspa()
        del config["pcba"]["fiducials"]
        config["pcb"]["surface_finish"] = "OSP"
        config["pcba"].update(
            type="Economic", side="Top Side", tooling_holes="Added by JLCPCB"
        )

        assert _problems(tmp_path, config) == [
            'pcba.type: "Economic" is not offered with pcb.surface_finish '
            '"OSP"; set "Standard"'
        ]

    def test_standard_assembly_of_an_osp_board_loads(self, tmp_path):
        config = _halspa()
        config["pcb"]["surface_finish"] = "OSP"

        loaded = load_project_config(_project(tmp_path, config))

        assert loaded.payload["pcbGoods"]["adornPut"] == "OSP"
        assert loaded.payload["smtGoodsParam"]["pcbAType"] == 0

    @pytest.mark.parametrize("finish", ["HASL(with lead)", "LeadFree HASL", "ENIG"])
    def test_economic_assembly_of_other_finishes_loads(self, tmp_path, finish):
        config = _board(4, 1.6, surface_finish=finish)
        del config["pcba"]["fiducials"]
        config["pcba"].update(
            type="Economic", side="Top Side", tooling_holes="Added by JLCPCB"
        )
        cpl = _CPL_HEADER + "R1,1,1,T,0\r\n"

        loaded = load_project_config(_project(tmp_path, config, cpl=cpl))

        assert loaded.payload["smtGoodsParam"]["pcbAType"] == 1

    def test_pcba_quantity_above_the_pcb_quantity_is_rejected(self, tmp_path):
        config = _halspa()
        config["pcba"]["quantity"] = 10

        assert "pcba.quantity" in _load_error(tmp_path, config)

    def test_standard_assembly_of_some_boards_sends_a_custom_quantity(self, tmp_path):
        config = _halspa()
        config["pcb"]["quantity"] = 10
        config["pcba"]["quantity"] = 3

        payload = load_project_config(_project(tmp_path, config)).payload

        assert payload["smtGoodsParam"]["patchType"] == "no"
        assert payload["smtGoodsParam"]["pasteNumber"] == 3
        assert payload["pcbGoods"]["patchType"] == "no"
        assert payload["pcbGoods"]["pasteNumber"] == 3

    def test_standard_assembly_needs_at_least_two_boards(self, tmp_path):
        config = _halspa()
        config["pcba"]["quantity"] = 1

        assert "pcba.quantity" in _load_error(tmp_path, config)

    def test_economic_assembly_takes_all_boards_or_two_of_five(self, tmp_path):
        config = _halspa()
        del config["pcba"]["fiducials"]
        config["pcb"]["quantity"] = 10
        config["pcba"].update(
            type="Economic", side="Top Side", tooling_holes="Added by JLCPCB",
            quantity=2,
        )

        assert "pcba.quantity" in _load_error(tmp_path, config)

    def test_economic_assembly_of_two_of_five_sends_a_custom_quantity(
        self, tmp_path
    ):
        config = _halspa()
        del config["pcba"]["fiducials"]
        config["pcba"].update(
            type="Economic", side="Top Side", tooling_holes="Added by JLCPCB",
            quantity=2,
        )
        cpl = _CPL_HEADER + "R1,1,1,T,0\r\n"

        loaded = load_project_config(_project(tmp_path, config, cpl=cpl))

        smt_goods = loaded.payload["smtGoodsParam"]
        assert smt_goods["patchType"] == "no"
        assert smt_goods["pasteNumber"] == 2

    def test_economic_assembly_of_all_boards_sends_the_pcb_quantity(
        self, tmp_path
    ):
        config = _halspa()
        del config["pcba"]["fiducials"]
        config["pcba"].update(
            type="Economic", side="Top Side", tooling_holes="Added by JLCPCB"
        )
        cpl = _CPL_HEADER + "R1,1,1,T,0\r\n"

        loaded = load_project_config(_project(tmp_path, config, cpl=cpl))

        pcb_goods = loaded.payload["pcbGoods"]
        assert pcb_goods["patchType"] == "all"
        assert pcb_goods["pasteNumber"] == 5


class TestFormDisables:
    """One test per disable clause of the cart page's form."""

    @pytest.mark.parametrize("finish", ["HASL(with lead)", "LeadFree HASL"])
    def test_hasl_is_not_offered_from_six_layers(self, tmp_path, finish):
        config = _board(6, 1.6, surface_finish=finish)

        assert _problems(tmp_path, config) == [
            f'pcb.surface_finish: "{finish}" is not offered for 6-layer boards; '
            'choose "ENIG" or "OSP"'
        ]

    @pytest.mark.parametrize(
        ("layers", "thickness"), [(1, 0.8), (4, 0.8), (1, 2.0), (2, 0.6), (4, 0.6)]
    )
    def test_leaded_hasl_is_not_offered_on_some_stack_ups(
        self, tmp_path, layers, thickness
    ):
        config = _board(layers, thickness)

        assert _problems(tmp_path, config) == [
            'pcb.surface_finish: "HASL(with lead)" is not offered for a '
            f"{layers}-layer board of {thickness} mm"
        ]

    def test_lead_free_hasl_is_offered_where_leaded_is_not(self, tmp_path):
        config = _board(4, 0.6, surface_finish="LeadFree HASL")

        assert load_project_config(_project(tmp_path, config)).layers == 4

    def test_osp_is_not_offered_on_one_layer(self, tmp_path):
        config = _board(1, 1.6, surface_finish="OSP")

        assert _problems(tmp_path, config) == [
            'pcb.surface_finish: "OSP" is not offered for 1-layer boards'
        ]

    @pytest.mark.parametrize(
        ("layers", "thickness", "offered"),
        [(1, 1.6, "1"), (2, 0.6, "1, 3.5, 4.5")],
    )
    def test_two_oz_outer_copper_is_not_offered_on_thin_stack_ups(
        self, tmp_path, layers, thickness, offered
    ):
        config = _board(layers, thickness, outer_copper_weight=2, surface_finish="ENIG")

        assert _problems(tmp_path, config) == [
            "pcb.outer_copper_weight: 2 oz is not offered for a "
            f"{layers}-layer board of {thickness} mm; choose one of: {offered}"
        ]

    @pytest.mark.parametrize("thickness", [0.8, 1.0])
    def test_two_oz_inner_copper_is_not_offered_on_thin_eight_layer_boards(
        self, tmp_path, thickness
    ):
        config = _board(8, thickness, inner_copper_weight=2)

        assert _problems(tmp_path, config) == [
            "pcb.inner_copper_weight: 2 oz is not offered for an 8-layer board "
            f"of {thickness} mm"
        ]

    def test_capped_vias_are_not_offered_on_thin_two_layer_boards(self, tmp_path):
        config = _board(
            2,
            0.6,
            via_covering="Epoxy Filled & Capped",
            via_plating_method="Horizontal Electroless Copper Plating",
            surface_finish="ENIG",
        )

        assert _problems(tmp_path, config) == [
            'pcb.via_covering: "Epoxy Filled & Capped" is not offered for a '
            '2-layer board of 0.6 mm; choose one of: "Tented", "Untented", '
            '"Plugged"'
        ]

    def test_purple_below_0_8_mm_needs_enig_or_osp(self, tmp_path):
        config = _board(4, 0.6, color="Purple", surface_finish="LeadFree HASL")

        assert _problems(tmp_path, config) == [
            'pcb.color: "Purple" at 0.6 mm needs pcb.surface_finish "ENIG" or "OSP"'
        ]

    def test_purple_below_0_8_mm_is_offered_with_enig(self, tmp_path):
        config = _board(4, 0.6, color="Purple", surface_finish="ENIG")

        assert load_project_config(_project(tmp_path, config)).layers == 4

    def test_castellated_holes_are_not_offered_on_one_layer(self, tmp_path):
        config = _board(1, 1.6, castellated_holes=True, castellated_hole_edges=1)

        assert _problems(tmp_path, config) == [
            "pcb.castellated_holes: not offered for 1-layer boards"
        ]


# efabb viaPlatingOptionDisabled() (~35804-35812) leaves heavy copper this
# via plating method alone.
_HEAVY_PLATING = {"via_plating_method": "Conductive Adhesive"}


class TestHeavyCopper:
    def test_two_and_a_half_oz_on_a_two_layer_1_6_mm_board_is_sent(self, tmp_path):
        config = _board(2, 1.6, outer_copper_weight=2.5, **_HEAVY_PLATING)

        loaded = load_project_config(_project(tmp_path, config))

        assert loaded.options["pcb.outer_copper_weight"] == 2.5
        assert loaded.payload["pcbGoods"]["cuprumThickness"] == 2.5

    @pytest.mark.parametrize("copper", [3.5, 4.5])
    @pytest.mark.parametrize("thickness", [0.6, 2.0])
    def test_three_and_a_half_and_four_and_a_half_oz_span_the_thicknesses(
        self, tmp_path, copper, thickness
    ):
        # HASL(with lead) is not offered on 2 layers at 0.6 mm.
        config = _board(
            2,
            thickness,
            outer_copper_weight=copper,
            surface_finish="LeadFree HASL",
            **_HEAVY_PLATING,
        )

        loaded = load_project_config(_project(tmp_path, config))

        assert loaded.payload["pcbGoods"]["cuprumThickness"] == copper

    @pytest.mark.parametrize("copper", [2.5, 3.5, 4.5])
    def test_heavy_copper_is_not_offered_on_four_layers(self, tmp_path, copper):
        config = _board(4, 1.6, outer_copper_weight=copper)

        assert _problems(tmp_path, config) == [
            f"pcb.outer_copper_weight: {copper} oz is not offered for a 4-layer "
            "board of 1.6 mm; choose one of: 1, 2"
        ]

    def test_two_and_a_half_oz_is_offered_only_at_1_6_mm(self, tmp_path):
        config = _board(2, 2.0, outer_copper_weight=2.5)

        assert _problems(tmp_path, config) == [
            "pcb.outer_copper_weight: 2.5 oz is not offered for a 2-layer board "
            "of 2.0 mm; choose one of: 1, 2, 3.5, 4.5"
        ]

    def test_weight_the_form_never_offers_lists_the_weights(self, tmp_path):
        config = _board(2, 1.6, outer_copper_weight=3)

        assert _problems(tmp_path, config) == [
            "pcb.outer_copper_weight: 3 is not one of: 1.0, 2.0, 2.5, 3.5, 4.5"
        ]

    @pytest.mark.parametrize("copper", [2.5, 3.5, 4.5])
    def test_heavy_copper_rules_out_capped_vias(self, tmp_path, copper):
        config = _board(
            2,
            1.6,
            outer_copper_weight=copper,
            via_covering="Epoxy Filled & Capped",
            **_HEAVY_PLATING,
        )

        assert _problems(tmp_path, config) == [
            'pcb.via_covering: "Epoxy Filled & Capped" is not offered for a '
            f"2-layer board of 1.6 mm with {copper} oz outer copper; choose one "
            'of: "Tented", "Untented", "Plugged"'
        ]

    def test_heavy_copper_loads_with_tented_vias(self, tmp_path):
        config = _board(
            2, 1.6, outer_copper_weight=2.5, via_covering="Tented", **_HEAVY_PLATING
        )

        loaded = load_project_config(_project(tmp_path, config))

        assert loaded.payload["pcbGoods"]["adornBestrow"] == 1

    def test_two_oz_copper_loads_with_capped_vias(self, tmp_path):
        config = _board(
            2,
            1.6,
            outer_copper_weight=2,
            via_covering="Epoxy Filled & Capped",
            via_plating_method="Horizontal Electroless Copper Plating",
        )

        loaded = load_project_config(_project(tmp_path, config))

        assert loaded.payload["pcbGoods"]["adornBestrow"] == 4


def _designs(count: int, columns: int = 1, rows: int = 1) -> dict[str, Table]:
    """The HALSPA config with several designs on a Panel by Customer."""
    config = _halspa()
    config["pcb"].update(
        different_design=count,
        delivery_format="Panel by Customer",
        panel_columns=columns,
        panel_rows=rows,
        x_out="Accept",
    )
    return config


class TestDifferentDesign:
    def test_count_above_the_buttons_is_also_sent_as_typed(self, tmp_path):
        loaded = load_project_config(_project(tmp_path, _designs(5)))

        goods = loaded.payload["pcbGoods"]
        assert (goods["stencilNumber"], goods["inputStencilNumber"]) == (5, 5)

    def test_count_a_button_offers_is_not_typed(self, tmp_path):
        loaded = load_project_config(_project(tmp_path, _designs(4)))

        goods = loaded.payload["pcbGoods"]
        assert (goods["stencilNumber"], goods["inputStencilNumber"]) == (4, None)

    def test_fifty_designs_are_the_most(self, tmp_path):
        loaded = load_project_config(_project(tmp_path, _designs(50)))

        assert loaded.payload["pcbGoods"]["stencilNumber"] == 50

    @pytest.mark.parametrize(("value", "shown"), [(0, "0"), (51, "51"), (True, "true")])
    def test_count_outside_the_range_is_rejected(self, tmp_path, value, shown):
        config = _halspa()
        config["pcb"]["different_design"] = value

        assert _problems(tmp_path, config) == [
            f"pcb.different_design: {shown} is not a whole number from 1 to 50"
        ]

    def test_count_is_required(self, tmp_path):
        config = _halspa()
        del config["pcb"]["different_design"]

        assert _problems(tmp_path, config) == [
            "pcb.different_design: missing; set one of: a whole number from 1 to 50"
        ]

    @pytest.mark.parametrize(
        "config",
        [
            pytest.param(
                {"different_design": 2, "delivery_format": "Single PCB"},
                id="single PCB",
            ),
            pytest.param(
                {
                    "different_design": 2,
                    "delivery_format": "Panel by Customer",
                    "panel_columns": 2,
                    "panel_rows": 1,
                    "x_out": "Accept",
                },
                id="2x1 panel",
            ),
        ],
    )
    def test_several_designs_need_a_one_by_one_customer_panel(
        self, tmp_path, config
    ):
        halspa = _halspa()
        halspa["pcb"].update(config)

        assert _problems(tmp_path, halspa) == [
            'pcb.different_design: 2 designs need pcb.delivery_format "Panel by '
            'Customer" with pcb.panel_columns 1 and pcb.panel_rows 1'
        ]


class TestElectricalTest:
    def test_stated_test_is_sent_and_not_defaulted(self, tmp_path):
        config = _halspa()
        config["pcb"]["electrical_test"] = "E-Test Fixture"

        loaded = load_project_config(_project(tmp_path, config))

        goods = loaded.payload["pcbGoods"]
        assert (goods["flyingTest"], goods["testProduct"]) == (6, 6)
        assert "pcb.electrical_test" not in loaded.defaulted

    def test_one_layer_board_defaults_to_fully_test(self, tmp_path):
        loaded = load_project_config(_project(tmp_path, _board(1, 1.6)))

        goods = loaded.payload["pcbGoods"]
        assert (goods["flyingTest"], goods["testProduct"]) == (2, 2)
        assert "pcb.electrical_test" in loaded.defaulted

    @pytest.mark.parametrize(
        ("layers", "test", "code"),
        [
            (1, "Not Test", 0),
            (1, "Flying Probe Random Test", 1),
            (2, "Flying Probe Random Test", 1),
        ],
    )
    def test_low_layer_counts_offer_lighter_tests(self, tmp_path, layers, test, code):
        config = _board(layers, 1.6, electrical_test=test)

        goods = load_project_config(_project(tmp_path, config)).payload["pcbGoods"]

        assert (goods["flyingTest"], goods["testProduct"]) == (code, code)

    @pytest.mark.parametrize(
        ("layers", "test"),
        [
            (2, "Not Test"),
            (4, "Not Test"),
            (4, "Flying Probe Random Test"),
            (6, "Flying Probe Random Test"),
        ],
    )
    def test_test_not_offered_for_the_layer_count_is_rejected(
        self, tmp_path, layers, test
    ):
        config = _board(layers, 1.6, electrical_test=test)

        assert _problems(tmp_path, config) == [
            f'pcb.electrical_test: "{test}" is not offered for {layers}-layer '
            'boards; set "Flying Probe Fully Test"'
        ]

    def test_not_test_on_purple_is_rejected(self, tmp_path):
        config = _board(1, 1.6, color="Purple", electrical_test="Not Test")

        assert _problems(tmp_path, config) == [
            'pcb.electrical_test: "Not Test" is not offered on "Purple" solder '
            'mask; set "Flying Probe Fully Test"'
        ]

    def test_random_test_with_castellated_holes_is_left_to_the_quoted_order(
        self, tmp_path
    ):
        # The form leaves Random Test on a castellated 2-layer batch order of
        # a board with a side under 20 mm, which only the quote names.
        config = _board(
            2,
            1.6,
            castellated_holes=True,
            castellated_hole_edges=1,
            electrical_test="Flying Probe Random Test",
        )

        loaded = load_project_config(_project(tmp_path, config))

        assert loaded.options["pcb.electrical_test"] == "Flying Probe Random Test"

    def test_default_the_board_rules_out_names_the_value_to_set(
        self, tmp_path, monkeypatch
    ):
        options = tuple(
            replace(option, default="Not Test")
            if option.key == "pcb.electrical_test"
            else option
            for option in form_options.OPTIONS
        )
        monkeypatch.setattr(form_options, "OPTIONS", options)

        assert _problems(tmp_path, _halspa()) == [
            'pcb.electrical_test: "Not Test" is not offered for 4-layer boards; '
            'set "Flying Probe Fully Test"'
        ]

    def test_unknown_test_lists_the_tests(self, tmp_path):
        config = _halspa()
        config["pcb"]["electrical_test"] = "Fully"

        assert _problems(tmp_path, config) == [
            'pcb.electrical_test: "Fully" is not one of: "Not Test", '
            '"Flying Probe Random Test", "Flying Probe Fully Test", "E-Test Fixture"'
        ]


# A character outside the Basic Multilingual Plane: two UTF-16 code units.
_EMOJI = "\N{GRINNING FACE}"


class TestRemark:
    def test_left_out_remark_is_sent_empty(self, tmp_path):
        loaded = load_project_config(_project(tmp_path))

        goods = loaded.payload["pcbGoods"]
        assert (goods["remark"], goods["orderRemark"]) == ("", "")
        assert "pcb.remark" in loaded.defaulted

    def test_remark_of_the_most_characters_is_sent_to_both_fields(self, tmp_path):
        remark = "\N{LATIN SMALL LETTER A WITH DIAERESIS}" * 200
        config = _halspa()
        config["pcb"]["remark"] = remark

        loaded = load_project_config(_project(tmp_path, config))

        goods = loaded.payload["pcbGoods"]
        assert (goods["remark"], goods["orderRemark"]) == (remark, remark)
        assert "pcb.remark" not in loaded.defaulted

    def test_remark_of_too_many_characters_is_rejected(self, tmp_path):
        config = _halspa()
        config["pcb"]["remark"] = "x" * 201

        assert _problems(tmp_path, config) == [
            "pcb.remark: the text is 201 characters long as the browser counts "
            "them (an emoji or other character outside the Basic Multilingual "
            "Plane counts 2); the form takes at most 200"
        ]

    def test_characters_outside_the_bmp_count_twice(self, tmp_path):
        config = _halspa()
        config["pcb"]["remark"] = _EMOJI * 200

        (problem,) = _problems(tmp_path, config)

        assert problem.startswith("pcb.remark: the text is 400 characters long")

    def test_characters_outside_the_bmp_up_to_the_limit_load(self, tmp_path):
        config = _halspa()
        config["pcb"]["remark"] = _EMOJI * 100

        loaded = load_project_config(_project(tmp_path, config))

        assert loaded.payload["pcbGoods"]["orderRemark"] == _EMOJI * 100

    def test_remark_that_is_not_text_is_rejected(self, tmp_path):
        config = _halspa()
        config["pcb"]["remark"] = 5

        assert _problems(tmp_path, config) == ["pcb.remark: 5 is not a string"]


class TestPartsPlacement:
    def test_left_out_box_confirms_automatically(self, tmp_path):
        config = _halspa()
        config["pcba"]["confirm_parts_placement"] = True

        loaded = load_project_config(_project(tmp_path, config))

        assert loaded.payload["pcbGoods"]["autoConfirmDfmFlag"] is True
        assert "pcba.parts_placement_auto_confirm" in loaded.defaulted

    def test_ticked_box_is_sent_only_in_pcb_goods(self, tmp_path):
        config = _halspa()
        config["pcba"].update(
            confirm_parts_placement=True, parts_placement_auto_confirm=False
        )

        payload = load_project_config(_project(tmp_path, config)).payload

        assert payload["pcbGoods"]["autoConfirmDfmFlag"] is False
        assert "autoConfirmDfmFlag" not in payload["smtGoodsParam"]

    def test_box_is_rejected_without_confirming_placements(self, tmp_path):
        config = _halspa()
        config["pcba"]["parts_placement_auto_confirm"] = False

        assert _problems(tmp_path, config) == [
            "pcba.parts_placement_auto_confirm: applies only when "
            "pcba.confirm_parts_placement is true"
        ]


_MIN_VIA_HOLES = (
    '"0.3mm/(0.4/0.45mm)", "0.25mm/(0.35/0.4mm)", "0.2mm/(0.3/0.35mm)", '
    '"0.15mm/(0.25/0.3mm)", "0.1mm/(0.2/0.25mm)"'
)
_REPORTS = (
    '"Final Inspection Report", "Reliability Test Report", "Electrical Test '
    'Report", "Microsection Analysis Report", "ROHS Test Report", "Nickel '
    'Corrosion Test Report", "SEM Inspection Report", "Ionic Contamination '
    'Test Report"'
)


def _services(tmp_path: Path, config: dict[str, Table]) -> dict:
    return load_project_config(_project(tmp_path, config)).payload[_SERVICES]


# What the form needs alongside some services' values (TestServiceRules).
_NEEDED_WITH: dict[str, Table] = {
    "min_via_hole": {"kelvin_test": True},
    "press_fit_holes": {"surface_finish": "ENIG", "gold_thickness": '1 U"'},
    "edge_plating": {"surface_finish": "ENIG", "gold_thickness": '1 U"'},
    "appearance_quality": {"paper_between_pcbs": True},
}


class TestServiceOptions:
    @pytest.mark.parametrize(
        ("key", "value", "code", "label"),
        [
            ("via_plating_method", "Conductive Adhesive", "VAPG", None),
            ("min_via_hole", "0.2mm/(0.3/0.35mm)", "MVHC", None),
            ("board_outline_tolerance", "±0.1mm(Precision)", "BOT", None),
            ("press_fit_holes", "Yes (Tolerance +/-0.05mm)", "PTH", None),
            ("edge_plating", True, "ME_TR", "Yes"),
            ("ul_marking", "Yes (Any Position)", "UL", None),
            (
                "silkscreen_technology",
                "High-precision Printing Silkscreen",
                "SI_TE",
                None,
            ),
            ("confirm_production_file", True, "CPF", "Yes"),
            ("kelvin_test", True, "4WKT", "Yes"),
            ("paper_between_pcbs", True, "PPBP", "Yes"),
            ("appearance_quality", "Superb Quality", "AQ", None),
            ("package_box", "Blank box", "PK_BOX", None),
        ],
    )
    def test_value_sends_its_label(self, tmp_path, key, value, code, label):
        config = _halspa()
        config["pcb"].update({key: value, **_NEEDED_WITH.get(key, {})})

        loaded = load_project_config(_project(tmp_path, config))

        assert loaded.payload[_SERVICES][code] == [label or value]
        assert loaded.options[f"pcb.{key}"] == value
        assert f"pcb.{key}" not in loaded.defaulted

    def test_left_out_workflow_services_take_the_forms_defaults(self, tmp_path):
        loaded = load_project_config(_project(tmp_path))

        left_out = ("pcb.electrical_test", "pcb.remark")
        assert {
            key: loaded.options[key]
            for key in loaded.defaulted
            if key.startswith("pcb.") and key not in left_out
        } == {
            "pcb.confirm_production_file": False,
            "pcb.kelvin_test": False,
            "pcb.paper_between_pcbs": False,
            "pcb.appearance_quality": "IPC Class 2 Standard",
            "pcb.package_box": "With JLCPCB logo",
            "pcb.inspection_report": (),
        }

    def test_inspection_reports_are_sent_as_the_forms_options(self, tmp_path):
        # efabb's add sends one entry per active option of a service
        # (~32735-32769); Inspection Report takes several (multipleFlag).
        config = _halspa()
        reports = ["Final Inspection Report", "Microsection Analysis Report"]
        config["pcb"]["inspection_report"] = reports

        loaded = load_project_config(_project(tmp_path, config))

        assert loaded.payload[_SERVICES]["IR"] == reports
        assert loaded.options["pcb.inspection_report"] == tuple(reports)

    def test_no_inspection_report_is_its_no_option(self, tmp_path):
        config = _halspa()
        config["pcb"]["inspection_report"] = []

        loaded = load_project_config(_project(tmp_path, config))

        assert loaded.payload[_SERVICES]["IR"] == ["No"]
        assert "pcb.inspection_report" not in loaded.defaulted

    def test_label_typo_names_the_labels(self, tmp_path):
        config = _halspa()
        config["pcb"]["min_via_hole"] = "0.2mm"

        assert _problems(tmp_path, config) == [
            f'pcb.min_via_hole: "0.2mm" is not one of: {_MIN_VIA_HOLES}'
        ]

    def test_boolean_service_takes_no_label(self, tmp_path):
        config = _halspa()
        config["pcb"]["edge_plating"] = "No"

        assert _problems(tmp_path, config) == [
            'pcb.edge_plating: "No" is not one of: false, true'
        ]

    def test_report_typo_names_the_reports(self, tmp_path):
        config = _halspa()
        config["pcb"]["inspection_report"] = ["Final Inspection Reprot"]

        assert _problems(tmp_path, config) == [
            'pcb.inspection_report: "Final Inspection Reprot" is not one of: '
            + _REPORTS
        ]

    def test_report_outside_a_list_is_rejected(self, tmp_path):
        config = _halspa()
        config["pcb"]["inspection_report"] = "Final Inspection Report"

        assert _problems(tmp_path, config) == [
            'pcb.inspection_report: "Final Inspection Report" is not a list of: '
            + _REPORTS
        ]

    def test_report_listed_twice_is_rejected(self, tmp_path):
        config = _halspa()
        config["pcb"]["inspection_report"] = ["SEM Inspection Report"] * 2

        assert _problems(tmp_path, config) == [
            'pcb.inspection_report: "SEM Inspection Report" is listed twice'
        ]

    def test_required_service_left_out_names_its_labels(self, tmp_path):
        config = _halspa()
        del config["pcb"]["min_via_hole"]

        assert _problems(tmp_path, config) == [
            "pcb.min_via_hole: missing (required when pcb.layers is 2 or more); "
            f"set one of: {_MIN_VIA_HOLES}"
        ]

    def test_x_out_is_rejected_for_a_single_pcb(self, tmp_path):
        config = _halspa()
        config["pcb"]["x_out"] = "Accept"

        assert _problems(tmp_path, config) == [
            'pcb.x_out: applies only when pcb.delivery_format is "Panel by '
            'Customer"'
        ]

    def test_x_out_is_required_for_a_customer_panel(self, tmp_path):
        config = _designs(1)
        del config["pcb"]["x_out"]

        assert _problems(tmp_path, config) == [
            "pcb.x_out: missing (required when pcb.delivery_format is "
            '"Panel by Customer"); set one of: "Accept", "Not Accept"'
        ]

    def test_x_out_on_a_customer_panel_is_sent(self, tmp_path):
        config = _designs(1)
        config["pcb"]["x_out"] = "Not Accept"

        assert _services(tmp_path, config)["OU_BO"] == ["Not Accept"]

    def test_single_pcb_sends_no_x_out(self, tmp_path):
        assert "OU_BO" not in _services(tmp_path, _halspa())

    @pytest.mark.parametrize(
        ("layers", "key", "applies"),
        [
            (1, "min_via_hole", "pcb.layers is 2 or more"),
            (1, "board_outline_tolerance", "pcb.layers is 2 or more"),
            (1, "kelvin_test", "pcb.layers is 2 or more"),
            (1, "via_plating_method", "pcb.layers is 2 or 4"),
            (6, "via_plating_method", "pcb.layers is 2 or 4"),
            (2, "press_fit_holes", "pcb.layers is 3 or more"),
        ],
    )
    def test_service_stated_where_it_does_not_apply_is_rejected(
        self, tmp_path, layers, key, applies
    ):
        config = _board(layers, 1.6)
        config["pcb"][key] = _halspa()["pcb"].get(key, False)

        assert _problems(tmp_path, config) == [
            f"pcb.{key}: applies only when {applies}"
        ]

    def test_one_layer_board_sends_no_via_outline_or_kelvin_services(
        self, tmp_path
    ):
        # efabb fr() (~28921-28937) and the add's list (~32750-32770) leave
        # these out at 1 layer, and VAPG outside 2 and 4 layers.
        services = _services(tmp_path, _board(1, 1.6))

        assert not {"MVHC", "BOT", "4WKT", "VAPG", "CKHE", "BKDG"} & set(services)
        assert services["PTH"] == ["No"]

    def test_two_layer_board_sends_press_fit_no(self, tmp_path):
        # The form shows Press-Fit Hole above 2 layers (~42447-42451) but
        # sends its option at every layer count.
        services = _services(tmp_path, _board(2, 1.6))

        assert services["PTH"] == ["No"]
        assert services["VAPG"] == ["Not Specified"]

    def test_six_layer_board_sends_no_via_plating_method(self, tmp_path):
        assert "VAPG" not in _services(tmp_path, _board(6, 1.6))

    @pytest.mark.parametrize(
        ("layers", "thickness", "sent"),
        [
            (1, 1.6, {"BVH"}),
            (2, 1.6, {"BVH", "CKHE"}),
            (4, 0.6, {"BVH", "CKHE"}),
            (4, 1.6, {"BVH", "CKHE", "BKDG"}),
        ],
    )
    def test_services_without_a_key_are_sent_at_no_where_they_apply(
        self, tmp_path, layers, thickness, sent
    ):
        config = _board(layers, thickness)
        if (layers, thickness) == (4, 0.6):
            config["pcb"].update(surface_finish="ENIG", gold_thickness='1 U"')

        services = _services(tmp_path, config)

        assert {
            code for code in ("BVH", "CKHE", "BKDG") if code in services
        } == sent
        assert all(services[code] == ["No"] for code in sent)


_SMALL_VIA = "0.2mm/(0.3/0.35mm)"
_SMALLEST_VIA = "0.1mm/(0.2/0.25mm)"


def _economic(**pcb: str | int | float | bool) -> dict[str, Table]:
    """The HALSPA config with ENIG and Economic assembly of the top side."""
    config = _board(4, 1.6, surface_finish="ENIG", **pcb)
    del config["pcba"]["fiducials"]
    config["pcba"].update(
        type="Economic", side="Top Side", tooling_holes="Added by JLCPCB"
    )
    return config


class TestServiceRules:
    """One test per rule the form puts between a service and other options."""

    def test_edge_plating_needs_enig(self, tmp_path):
        config = _halspa()
        config["pcb"]["edge_plating"] = True

        assert _problems(tmp_path, config) == [
            'pcb.edge_plating: true needs pcb.surface_finish "ENIG"'
        ]

    def test_edge_plating_with_enig_is_sent(self, tmp_path):
        config = _board(4, 1.6, surface_finish="ENIG", edge_plating=True)

        assert _services(tmp_path, config)["ME_TR"] == ["Yes"]

    def test_edge_plating_is_not_offered_on_one_layer(self, tmp_path):
        config = _board(1, 1.6, surface_finish="ENIG", edge_plating=True)

        assert _problems(tmp_path, config) == [
            "pcb.edge_plating: true is not offered for 1-layer boards; set false"
        ]

    def test_press_fit_holes_need_enig(self, tmp_path):
        config = _halspa()
        config["pcb"]["press_fit_holes"] = "Yes (Tolerance +/-0.05mm)"

        assert _problems(tmp_path, config) == [
            'pcb.press_fit_holes: "Yes (Tolerance +/-0.05mm)" needs '
            'pcb.surface_finish "ENIG"'
        ]

    @pytest.mark.parametrize(
        "via",
        [
            "0.25mm/(0.35/0.4mm)",
            _SMALL_VIA,
            "0.15mm/(0.25/0.3mm)",
        ],
    )
    def test_via_below_0_3_mm_needs_the_kelvin_test(self, tmp_path, via):
        config = _halspa()
        config["pcb"]["min_via_hole"] = via

        assert _problems(tmp_path, config) == [
            f'pcb.kelvin_test: pcb.min_via_hole "{via}" needs the 4-wire Kelvin '
            "test; set true"
        ]

    def test_small_via_with_the_kelvin_test_is_sent(self, tmp_path):
        config = _board(2, 1.6, min_via_hole=_SMALL_VIA, kelvin_test=True)

        services = _services(tmp_path, config)

        assert services["MVHC"] == [_SMALL_VIA]
        assert services["4WKT"] == ["Yes"]

    def test_small_via_on_two_layers_needs_plugged_or_capped_vias(self, tmp_path):
        config = _board(
            2, 1.6, min_via_hole=_SMALL_VIA, kelvin_test=True, via_covering="Tented"
        )

        assert _problems(tmp_path, config) == [
            'pcb.via_covering: "Tented" is not offered on 2-layer boards with '
            f'pcb.min_via_hole "{_SMALL_VIA}"; choose one of: "Plugged", '
            '"Epoxy Filled & Capped"'
        ]

    def test_smallest_via_is_not_offered_above_1_mm(self, tmp_path):
        config = _board(
            4, 1.2, surface_finish="ENIG", min_via_hole=_SMALLEST_VIA, kelvin_test=True
        )

        assert _problems(tmp_path, config) == [
            f'pcb.min_via_hole: "{_SMALLEST_VIA}" is not offered for boards '
            'thicker than 1.0 mm; choose "0.15mm/(0.25/0.3mm)" or larger'
        ]

    @pytest.mark.parametrize("finish", ["HASL(with lead)", "LeadFree HASL"])
    def test_smallest_via_is_not_offered_with_hasl(self, tmp_path, finish):
        config = _board(
            4, 1.0, surface_finish=finish, min_via_hole=_SMALLEST_VIA, kelvin_test=True
        )

        assert _problems(tmp_path, config) == [
            f'pcb.min_via_hole: "{_SMALLEST_VIA}" is not offered with '
            f'pcb.surface_finish "{finish}"; choose "0.15mm/(0.25/0.3mm)" or larger'
        ]

    def test_smallest_via_with_enig_up_to_1_mm_is_sent(self, tmp_path):
        config = _board(
            4, 1.0, surface_finish="ENIG", min_via_hole=_SMALLEST_VIA, kelvin_test=True
        )

        assert _services(tmp_path, config)["MVHC"] == [_SMALLEST_VIA]

    def test_high_precision_silkscreen_is_not_offered_on_one_layer(self, tmp_path):
        config = _board(
            1, 1.6, silkscreen_technology="High-precision Printing Silkscreen"
        )

        assert _problems(tmp_path, config) == [
            'pcb.silkscreen_technology: "High-precision Printing Silkscreen" is not '
            'offered for 1-layer boards; set "Ink-jet Printing Silkscreen"'
        ]

    @pytest.mark.parametrize("product", ["Aerospace", "Medical"])
    def test_aerospace_and_medical_boards_need_the_kelvin_test(
        self, tmp_path, product
    ):
        config = _board(2, 1.6, product_type=product)

        assert _problems(tmp_path, config) == [
            f'pcb.kelvin_test: pcb.product_type "{product}" needs the 4-wire '
            "Kelvin test from 2 layers; set true"
        ]

    def test_medical_one_layer_board_needs_no_kelvin_test(self, tmp_path):
        config = _board(1, 1.6, product_type="Medical")

        loaded = load_project_config(_project(tmp_path, config))

        assert loaded.options["pcb.product_type"] == "Medical"

    @pytest.mark.parametrize(
        ("layers", "covering"),
        [(2, "Epoxy Filled & Capped"), (4, "Copper paste Filled & Capped")],
    )
    @pytest.mark.parametrize("method", ["Not Specified", "Conductive Adhesive"])
    def test_capped_vias_need_horizontal_electroless_plating(
        self, tmp_path, layers, covering, method
    ):
        config = _board(layers, 1.6, via_covering=covering, via_plating_method=method)

        assert _problems(tmp_path, config) == [
            f'pcb.via_plating_method: "{method}" is not offered with '
            f'pcb.via_covering "{covering}"; set "Horizontal Electroless Copper '
            'Plating"'
        ]

    @pytest.mark.parametrize(
        "method", ["Not Specified", "Horizontal Electroless Copper Plating"]
    )
    def test_heavy_copper_needs_conductive_adhesive(self, tmp_path, method):
        config = _board(2, 1.6, outer_copper_weight=2.5, via_plating_method=method)

        assert _problems(tmp_path, config) == [
            f'pcb.via_plating_method: "{method}" is not offered with 2.5 oz outer '
            'copper; set "Conductive Adhesive"'
        ]

    def test_heavy_copper_capped_vias_are_told_a_covering_and_plating_that_load(
        self, tmp_path
    ):
        # The board is offered no capped covering, so the covering does not
        # decide the plating method.
        config = _board(
            2,
            1.6,
            outer_copper_weight=2.5,
            via_covering="Epoxy Filled & Capped",
            via_plating_method="Not Specified",
        )

        assert _problems(tmp_path, config) == [
            'pcb.via_covering: "Epoxy Filled & Capped" is not offered for a '
            "2-layer board of 1.6 mm with 2.5 oz outer copper; choose one of: "
            '"Tented", "Untented", "Plugged"',
            'pcb.via_plating_method: "Not Specified" is not offered with 2.5 oz '
            'outer copper; set "Conductive Adhesive"',
        ]
        config["pcb"].update(
            via_covering="Plugged", via_plating_method="Conductive Adhesive"
        )
        loaded = load_project_config(_project(tmp_path, config))
        assert loaded.options["pcb.via_covering"] == "Plugged"

    def test_unoffered_copper_paste_is_told_the_plating_epoxy_needs(self, tmp_path):
        # The board is offered Epoxy Filled & Capped, the covering the user
        # will likely switch to, so its plating method is named at once.
        config = _board(
            2,
            1.6,
            via_covering="Copper paste Filled & Capped",
            via_plating_method="Not Specified",
        )

        assert _problems(tmp_path, config) == [
            'pcb.via_covering: "Copper paste Filled & Capped" is not offered for '
            'a 2-layer board of 1.6 mm; choose one of: "Tented", "Untented", '
            '"Plugged", "Epoxy Filled & Capped"',
            'pcb.via_plating_method: "Not Specified" is not offered with '
            'pcb.via_covering "Copper paste Filled & Capped"; set '
            '"Horizontal Electroless Copper Plating"',
        ]
        config["pcb"].update(
            via_covering="Epoxy Filled & Capped",
            via_plating_method="Horizontal Electroless Copper Plating",
        )
        loaded = load_project_config(_project(tmp_path, config))
        assert loaded.options["pcb.via_covering"] == "Epoxy Filled & Capped"

    def test_superb_quality_needs_paper_between_pcbs(self, tmp_path):
        config = _halspa()
        config["pcb"]["appearance_quality"] = "Superb Quality"

        assert _problems(tmp_path, config) == [
            "pcb.paper_between_pcbs: false is not offered with "
            'pcb.appearance_quality "Superb Quality"; set true'
        ]

    def test_rohs_report_is_not_offered_with_leaded_hasl(self, tmp_path):
        config = _halspa()
        config["pcb"]["inspection_report"] = ["ROHS Test Report"]

        assert _problems(tmp_path, config) == [
            'pcb.inspection_report: "ROHS Test Report" is not offered with '
            'pcb.surface_finish "HASL(with lead)"; remove it'
        ]

    @pytest.mark.parametrize("finish", ["HASL(with lead)", "LeadFree HASL", "OSP"])
    def test_nickel_report_needs_enig(self, tmp_path, finish):
        config = _board(4, 1.6, surface_finish=finish)
        config["pcb"]["inspection_report"] = ["Nickel Corrosion Test Report"]

        assert _problems(tmp_path, config) == [
            'pcb.inspection_report: "Nickel Corrosion Test Report" needs '
            'pcb.surface_finish "ENIG"'
        ]

    @pytest.mark.parametrize("test", ["Not Test", "Flying Probe Random Test"])
    def test_electrical_test_report_needs_a_full_test(self, tmp_path, test):
        config = _board(1, 1.6, electrical_test=test)
        config["pcb"]["inspection_report"] = ["Electrical Test Report"]

        assert _problems(tmp_path, config) == [
            'pcb.inspection_report: "Electrical Test Report" needs '
            'pcb.electrical_test "Flying Probe Fully Test" or "E-Test Fixture"'
        ]

    def test_one_layer_boards_offer_four_reports(self, tmp_path):
        config = _board(1, 1.6)
        config["pcb"]["inspection_report"] = [
            "Final Inspection Report",
            "Microsection Analysis Report",
            "SEM Inspection Report",
        ]

        assert _problems(tmp_path, config) == [
            'pcb.inspection_report: "Microsection Analysis Report", "SEM '
            'Inspection Report" are not offered for 1-layer boards; remove them'
        ]

    def test_heavy_copper_rules_out_four_reports(self, tmp_path):
        config = _board(
            2, 1.6, outer_copper_weight=2.5, via_plating_method="Conductive Adhesive"
        )
        config["pcb"]["inspection_report"] = [
            "Final Inspection Report",
            "Ionic Contamination Test Report",
        ]

        assert _problems(tmp_path, config) == [
            'pcb.inspection_report: "Ionic Contamination Test Report" is not '
            "offered with 2.5 oz outer copper; remove it"
        ]

    @pytest.mark.parametrize(
        ("key", "value", "shown"),
        [
            ("board_outline_tolerance", "±0.1mm(Precision)", '"±0.1mm(Precision)"'),
            ("edge_plating", True, "true"),
            ("paper_between_pcbs", True, "true"),
        ],
    )
    def test_economic_assembly_is_not_offered_with_some_services(
        self, tmp_path, key, value, shown
    ):
        # efabb (~27966-27997) switches to Standard with any of them.
        config = _economic(**{key: value})

        assert _problems(tmp_path, config) == [
            f'pcba.type: "Economic" is not offered with pcb.{key} {shown}; set '
            '"Standard"'
        ]


class TestConfirmProductionFile:
    def test_confirming_confirms_automatically_by_default(self, tmp_path):
        # efabb handleConfirmProductFile (~35526-35531): Yes sets 1.
        config = _halspa()
        config["pcb"]["confirm_production_file"] = True

        loaded = load_project_config(_project(tmp_path, config))

        assert loaded.payload["pcbGoods"]["autoConfirmProductionFile"] == 1
        assert "pcb.production_file_auto_confirm" in loaded.defaulted

    def test_ticked_box_sends_0(self, tmp_path):
        config = _halspa()
        config["pcb"].update(
            confirm_production_file=True, production_file_auto_confirm=False
        )

        goods = load_project_config(_project(tmp_path, config)).payload["pcbGoods"]

        assert goods["autoConfirmProductionFile"] == 0

    def test_not_confirming_sends_null(self, tmp_path):
        goods = load_project_config(_project(tmp_path)).payload["pcbGoods"]

        assert goods["autoConfirmProductionFile"] is None

    def test_box_is_rejected_without_confirming(self, tmp_path):
        config = _halspa()
        config["pcb"]["production_file_auto_confirm"] = True

        assert _problems(tmp_path, config) == [
            "pcb.production_file_auto_confirm: applies only when "
            "pcb.confirm_production_file is true"
        ]


_STORAGE = pytest.mark.parametrize(
    ("key", "flag"),
    [
        ("stencil_storage", "steelBackOrderFlag"),
        ("fixture_storage", "fixtureBackOrderFlag"),
    ],
)


class TestStorage:
    @_STORAGE
    def test_storage_for_standard_assembly_is_sent(self, tmp_path, key, flag):
        config = _halspa()
        config["pcba"][key] = True

        payload = load_project_config(_project(tmp_path, config)).payload

        assert payload["pcbGoods"][flag] is True
        assert payload["smtGoodsParam"][flag] is True

    @_STORAGE
    def test_storage_for_economic_assembly_is_rejected(self, tmp_path, key, flag):
        config = _halspa()
        del config["pcba"]["fiducials"]
        config["pcba"].update(
            type="Economic", side="Top Side", tooling_holes="Added by JLCPCB"
        )
        config["pcba"][key] = True

        assert _problems(tmp_path, config) == [
            f'pcba.{key}: true needs pcba.type "Standard"'
        ]


_COATINGS = (
    "Single Side（50-200um）",
    "Double Sides（50-200um）",
    "Customized Thickness",
)
_LISTED_DEFAULTS = (
    "pcba.bake_components",
    "pcba.photo_confirmation",
    "pcba.board_cleaning",
    "pcba.packaging",
    "pcba.flying_probe_test",
    "pcba.nitrogen_reflow",
    "pcba.function_test",
)


class TestAdvancedOptions:
    @pytest.mark.parametrize(
        ("key", "values"),
        [
            ("solder_paste", '"High temp.", "Medium temp.", "Low temp."'),
            (
                "conformal_coating",
                '"No", "Single Side（50-200um）", "Double Sides（50-200um）", '
                '"Customized Thickness"',
            ),
            (
                "special_stencil",
                '"No", "Step stencil", "Add openings for unpopulated pads", '
                '"Nano-coated stencil", "User-specified stencil file(Gerber)"',
            ),
            ("depanel", "false, true"),
        ],
    )
    def test_required_option_left_out_is_rejected(self, tmp_path, key, values):
        config = _halspa()
        del config["pcba"][key]

        assert _problems(tmp_path, config) == [
            f"pcba.{key}: missing; set one of: {values}"
        ]

    def test_option_left_out_waits_for_jlcpcbs_default(self, tmp_path):
        loaded = load_project_config(_project(tmp_path))

        assert not set(_LISTED_DEFAULTS) & set(loaded.options)
        assert not set(_LISTED_DEFAULTS) & set(loaded.defaulted)

    def test_stated_label_is_sent_by_its_item_code(self, tmp_path):
        config = _halspa()
        config["pcba"]["board_cleaning"] = "Solvent‑based Cleaning"

        payload = load_project_config(_project(tmp_path, config)).payload

        assert payload[_ADVANCED]["S02"] == "Solvent‑based Cleaning"

    def test_label_the_cli_does_not_know_is_rejected(self, tmp_path):
        config = _halspa()
        config["pcba"]["board_cleaning"] = "Steam cleaning"

        assert _problems(tmp_path, config) == [
            'pcba.board_cleaning: "Steam cleaning" is not one of: "No", '
            '"Dry-ice cleaning", "Caution for Special Parts", '
            '"Solvent‑based Cleaning"'
        ]

    def test_label_typed_with_an_ascii_hyphen_names_the_hyphen(self, tmp_path):
        config = _halspa()
        config["pcba"]["board_cleaning"] = "Solvent-based Cleaning"

        assert _problems(tmp_path, config) == [
            'pcba.board_cleaning: "Solvent-based Cleaning" is not one of: "No", '
            '"Dry-ice cleaning", "Caution for Special Parts", '
            '"Solvent‑based Cleaning"; JLCPCB\'s label '
            '"Solvent‑based Cleaning" has U+2011 where the value has "-"'
        ]

    def test_label_typed_with_ascii_parentheses_names_them(self, tmp_path):
        config = _halspa()
        config["pcba"]["conformal_coating"] = "Single Side(50-200um)"

        assert _problems(tmp_path, config) == [
            'pcba.conformal_coating: "Single Side(50-200um)" is not one of: "No", '
            + ", ".join(f'"{c}"' for c in _COATINGS)
            + "; JLCPCB's label \"Single Side（50-200um）\" has U+FF08 "
            'where the value has "(", U+FF09 where the value has ")"'
        ]

    @pytest.mark.parametrize(("flag", "label"), [(False, "No"), (True, "Yes")])
    def test_yes_and_no_option_is_a_boolean(self, tmp_path, flag, label):
        config = _halspa()
        config["pcba"]["depanel"] = flag

        payload = load_project_config(_project(tmp_path, config)).payload

        assert payload[_ADVANCED]["S05"] == label

    @pytest.mark.parametrize("coating", _COATINGS)
    def test_remark_of_a_child_that_takes_one_is_sent(self, tmp_path, coating):
        config = _halspa()
        config["pcba"].update(
            conformal_coating=coating, conformal_coating_remark="Mask J1"
        )

        payload = load_project_config(_project(tmp_path, config)).payload

        assert payload[_ADVANCED]["S01"] == coating
        assert payload[_REMARKS] == {"S01": "Mask J1"}

    def test_remark_left_out_waits_for_jlcpcbs_list(self, tmp_path):
        config = _halspa()
        config["pcba"]["conformal_coating"] = _COATINGS[0]

        loaded = load_project_config(_project(tmp_path, config))

        assert loaded.payload[_REMARKS] == {"S01": ""}

    @pytest.mark.parametrize(
        ("option", "remark", "applies"),
        [
            (
                {},
                "conformal_coating_remark",
                "pcba.conformal_coating is "
                + ", ".join(f'"{c}"' for c in _COATINGS[:-1])
                + f' or "{_COATINGS[-1]}"',
            ),
            (
                {"bake_components": False},
                "bake_components_remark",
                "pcba.bake_components is true",
            ),
            (
                {"board_cleaning": "No"},
                "board_cleaning_remark",
                'pcba.board_cleaning is "Caution for Special Parts"',
            ),
        ],
    )
    def test_remark_of_a_child_that_takes_none_is_rejected(
        self, tmp_path, option, remark, applies
    ):
        config = _halspa()
        config["pcba"].update(option)
        config["pcba"][remark] = "Mask J1"

        assert _problems(tmp_path, config) == [
            f"pcba.{remark}: applies only when {applies}"
        ]

    def test_remark_of_an_option_left_out_waits_for_jlcpcbs_default(
        self, tmp_path
    ):
        config = _halspa()
        config["pcba"]["bake_components_remark"] = "Bake 4 h"

        loaded = load_project_config(_project(tmp_path, config))

        assert loaded.options["pcba.bake_components_remark"] == "Bake 4 h"
        assert "pcba.bake_components" not in loaded.options

    def test_remark_of_an_option_left_out_is_checked_at_load(self, tmp_path):
        config = _halspa()
        config["pcba"]["bake_components_remark"] = 5

        assert _problems(tmp_path, config) == [
            "pcba.bake_components_remark: 5 is not a string"
        ]

    def test_remark_of_too_many_characters_is_rejected(self, tmp_path):
        config = _halspa()
        config["pcba"].update(
            board_cleaning="Caution for Special Parts",
            board_cleaning_remark="x" * 501,
        )

        assert _problems(tmp_path, config) == [
            "pcba.board_cleaning_remark: the text is 501 characters long as the "
            "browser counts them (an emoji or other character outside the Basic "
            "Multilingual Plane counts 2); the form takes at most 500"
        ]

    def test_left_out_assembly_remark_chooses_no(self, tmp_path):
        loaded = load_project_config(_project(tmp_path))

        assert loaded.options["pcba.remark"] == ""
        assert loaded.payload[_ADVANCED]["S07"] == "No"
        assert "S07" not in loaded.payload[_REMARKS]

    def test_assembly_remark_chooses_yes_and_is_its_remark(self, tmp_path):
        remark = "\N{LATIN SMALL LETTER A WITH DIAERESIS}" * 500
        config = _halspa()
        config["pcba"]["remark"] = remark

        payload = load_project_config(_project(tmp_path, config)).payload

        assert payload[_ADVANCED]["S07"] == "Yes"
        assert payload[_REMARKS] == {"S07": remark}

    def test_assembly_remark_of_too_many_characters_is_rejected(self, tmp_path):
        config = _halspa()
        config["pcba"]["remark"] = _EMOJI * 251

        (problem,) = _problems(tmp_path, config)

        assert problem.startswith("pcba.remark: the text is 502 characters long")


class TestMessages:
    def test_float_is_shown_as_written(self, tmp_path):
        config = _halspa()
        config["pcb"]["layers"] = 4.0

        assert _problems(tmp_path, config) == ["pcb.layers: 4.0 is not a whole number"]

    def test_missing_option_lists_its_values(self, tmp_path):
        config = _halspa()
        del config["pcb"]["via_covering"]

        message = _load_error(tmp_path, config)

        assert '"Plugged"' in message
        assert '"Tented"' in message

    def test_message_names_the_config_file(self, tmp_path):
        config = _halspa()
        config["pcb"]["color"] = "Pink"

        assert str(tmp_path / "jlcpcb.toml") in _load_error(tmp_path, config)


def _touch(path: Path, mtime: int) -> None:
    os.utime(path, (mtime, mtime))


class TestOutputFiles:
    def test_missing_gerber_zip_is_reported_by_path(self, tmp_path):
        path = _project(tmp_path)
        gerbers = tmp_path / "assembly-panel" / "gerbers.zip"
        gerbers.unlink()

        with pytest.raises(ConfigError, match="files.gerbers") as exc:
            load_project_config(path)

        assert str(gerbers) in str(exc.value)

    def test_missing_board_is_reported_by_path(self, tmp_path):
        path = _project(tmp_path)
        (tmp_path / "HALSPA.kicad_pcb").unlink()

        with pytest.raises(ConfigError, match="board.kicad_pcb") as exc:
            load_project_config(path)

        assert str(tmp_path / "HALSPA.kicad_pcb") in str(exc.value)

    def test_gerbers_that_are_not_a_zip_are_rejected(self, tmp_path):
        path = _project(tmp_path)
        gerbers = tmp_path / "assembly-panel" / "gerbers.zip"
        gerbers.write_text("G04 not a zip*\n", encoding="utf-8")

        with pytest.raises(ConfigError) as exc:
            load_project_config(path)

        assert f"files.gerbers: {gerbers} is not a zip file" in str(exc.value)

    def test_directory_in_place_of_a_file_is_rejected(self, tmp_path):
        path = _project(tmp_path)
        bom = tmp_path / "assembly-panel" / "bom.csv"
        bom.unlink()
        bom.mkdir()

        with pytest.raises(ConfigError, match="files.bom"):
            load_project_config(path)

    def test_cpl_without_data_rows_is_rejected_by_name(self, tmp_path):
        path = _project(tmp_path, cpl=_CPL_HEADER + "\r\n")

        with pytest.raises(ConfigError, match="files.cpl") as exc:
            load_project_config(path)

        assert "pos.csv" in str(exc.value)
        assert "no data rows" in str(exc.value)

    def test_bom_without_data_rows_is_rejected_by_name(self, tmp_path):
        path = _project(tmp_path, bom="Comment,Designator,Footprint,LCSC\r\n")

        with pytest.raises(ConfigError, match="files.bom") as exc:
            load_project_config(path)

        assert "bom.csv" in str(exc.value)
        assert "no data rows" in str(exc.value)

    def test_empty_bom_is_rejected(self, tmp_path):
        path = _project(tmp_path, bom="")

        with pytest.raises(ConfigError, match="files.bom") as exc:
            load_project_config(path)

        assert "no data rows" in str(exc.value)

    @pytest.mark.parametrize(
        ("header", "missing"),
        [
            ("Comment,Designator,Footprint", "LCSC"),
            ("Comment,Footprint,LCSC", "Designator"),
        ],
    )
    def test_bom_without_designator_or_lcsc_column_is_rejected(
        self, tmp_path, header, missing
    ):
        bom = f"{header}\r\n3.3k,R1,C22978\r\n"
        path = _project(tmp_path, bom=bom)

        with pytest.raises(ConfigError, match="files.bom") as exc:
            load_project_config(path)

        assert f"no {missing} column" in str(exc.value)

    def test_bom_column_problem_is_reported_with_the_others(self, tmp_path):
        bom = "Comment,Designator,Footprint\r\n3.3k,R1,R_0603\r\n"
        path = _project(tmp_path, bom=bom, cpl=_CPL_HEADER + "\r\n")

        with pytest.raises(ConfigError) as exc:
            load_project_config(path)

        assert "files.bom" in str(exc.value)
        assert "files.cpl" in str(exc.value)

    def test_bom_parts_map_each_designator_to_its_lcsc_number(self, tmp_path):
        bom = 'Comment,Designator,Footprint,LCSC\r\n3.3k,"R1, R2",R_0603,C22978\r\n'
        bom += "TP,TP1,TestPoint,\r\n"

        loaded = load_project_config(_project(tmp_path, bom=bom))

        assert loaded.bom_parts == {"R1": "C22978", "R2": "C22978", "TP1": ""}

    def test_bom_that_is_not_text_is_rejected(self, tmp_path):
        path = _project(tmp_path)
        (tmp_path / "assembly-panel" / "bom.csv").write_bytes(b"PK\x03\x04\xff\xfe")

        with pytest.raises(ConfigError, match="files.bom"):
            load_project_config(path)

    def test_cpl_without_a_layer_column_is_rejected(self, tmp_path):
        path = _project(tmp_path, cpl="Designator,Mid X,Mid Y,Rotation\r\nR1,1,1,0\r\n")

        with pytest.raises(ConfigError, match="files.cpl") as exc:
            load_project_config(path)

        assert "Layer" in str(exc.value)

    def test_cpl_without_a_designator_column_is_rejected(self, tmp_path):
        path = _project(tmp_path, cpl="Mid X,Mid Y,Layer,Rotation\r\n1,1,T,0\r\n")

        with pytest.raises(ConfigError, match="files.cpl") as exc:
            load_project_config(path)

        assert "no Designator column" in str(exc.value)

    def test_cpl_designators_are_read_in_order(self, tmp_path):
        loaded = load_project_config(_project(tmp_path))

        assert loaded.cpl_designators == ("C1", "R1")

    def test_cpl_with_an_unknown_layer_is_rejected(self, tmp_path):
        path = _project(tmp_path, cpl=_CPL_HEADER + "R1,1,1,Inner1,0\r\n")

        with pytest.raises(ConfigError, match="files.cpl") as exc:
            load_project_config(path)

        assert "Inner1" in str(exc.value)

    def test_bottom_placements_with_top_only_assembly_are_rejected(self, tmp_path):
        config = _halspa()
        config["pcba"]["side"] = "Top Side"

        message = _load_error(tmp_path, config)

        assert "pcba.side" in message
        assert "bottom" in message

    def test_both_sides_cover_a_top_only_cpl(self, tmp_path):
        loaded = load_project_config(
            _project(tmp_path, cpl=_CPL_HEADER + "R1,1,1,T,0\r\n")
        )

        assert loaded.options["pcba.side"] == "Both Sides"

    def test_layer_names_are_read_in_any_spelling(self, tmp_path):
        config = _halspa()
        config["pcba"]["side"] = "Bottom Side"
        cpl = _CPL_HEADER + "R1,1,1,Bottom,0\r\nR2,1,1,b,0\r\n"

        loaded = load_project_config(_project(tmp_path, config, cpl=cpl))

        assert loaded.options["pcba.side"] == "Bottom Side"

    def test_file_problems_are_reported_together(self, tmp_path):
        path = _project(tmp_path, bom="")
        (tmp_path / "assembly-panel" / "gerbers.zip").unlink()

        with pytest.raises(ConfigError) as exc:
            load_project_config(path)

        assert "files.gerbers" in str(exc.value)
        assert "files.bom" in str(exc.value)

    def test_each_output_is_described_for_the_report(self, tmp_path):
        loaded = load_project_config(_project(tmp_path))

        bom = tmp_path / "assembly-panel" / "bom.csv"
        assert loaded.bom.path == bom
        assert loaded.bom.size == len(_BOM.encode())
        assert loaded.bom.sha256 == hashlib.sha256(_BOM.encode()).hexdigest()
        assert loaded.bom.modified == datetime.fromtimestamp(
            _OUTPUT_TIME, UTC
        ).isoformat()
        assert loaded.gerbers.size == len(_zip(_gerbers(_functions(4))))
        assert loaded.cpl.sha256 == hashlib.sha256(_CPL.encode()).hexdigest()


def _gerbers_path(tmp_path: Path) -> Path:
    return tmp_path / "assembly-panel" / "gerbers.zip"


class TestLayerSequence:
    def test_halspa_gives_its_copper_files_in_layer_order(self, tmp_path):
        loaded = load_project_config(_project(tmp_path))

        assert loaded.copper_files == (
            "HALSPA-panel-CuTop.gtl",
            "HALSPA-panel-inner1.g1",
            "HALSPA-panel-inner2.g2",
            "HALSPA-panel-CuBottom.gbl",
        )

    def test_six_layers_give_six_files_in_layer_order(self, tmp_path):
        loaded = load_project_config(_project(tmp_path, _board(6, 1.6)))

        assert loaded.copper_files == (
            "HALSPA-panel-CuTop.gtl",
            "HALSPA-panel-inner1.g1",
            "HALSPA-panel-inner2.g2",
            "HALSPA-panel-inner3.g3",
            "HALSPA-panel-inner4.g4",
            "HALSPA-panel-CuBottom.gbl",
        )

    def test_job_file_at_the_zip_root_names_files_beside_it(self, tmp_path):
        path = _project(tmp_path, gerbers=_gerbers(_functions(4), folder=""))

        assert load_project_config(path).copper_files[0] == "HALSPA-panel-CuTop.gtl"

    def test_two_layer_board_needs_no_job_file(self, tmp_path):
        gerbers = {"gerber/HALSPA-panel-CuTop.gtl": "G04 gerber*\n"}

        loaded = load_project_config(_project(tmp_path, _board(2, 1.6), gerbers=gerbers))

        assert loaded.copper_files == ()

    def test_two_layer_board_does_not_read_the_job_file(self, tmp_path):
        gerbers = _gerbers(_functions(2)) | {_JOB: "not JSON"}

        loaded = load_project_config(_project(tmp_path, _board(2, 1.6), gerbers=gerbers))

        assert loaded.copper_files == ()

    def test_four_layer_zip_without_a_job_file_is_rejected(self, tmp_path):
        gerbers = _gerbers(_functions(4))
        del gerbers[_JOB]

        problems = _problems(tmp_path, _halspa(), gerbers=gerbers)

        assert problems == [
            f"files.gerbers: {_gerbers_path(tmp_path)} holds no Gerber job file "
            "(.gbrjob); boards of 4 or more layers need KiCad's job file to "
            "give the layer sequence"
        ]

    def test_job_file_of_another_layer_count_is_rejected(self, tmp_path):
        gerbers = _gerbers(_functions(6))

        problems = _problems(tmp_path, _halspa(), gerbers=gerbers)

        assert problems == [
            f"pcb.layers: the config gives 4, but the job file {_JOB} in "
            f"{_gerbers_path(tmp_path)} lists 6 copper layers"
        ]

    def test_two_job_files_are_rejected_by_name(self, tmp_path):
        gerbers = _gerbers(_functions(4))
        gerbers["gerber/old.gbrjob"] = gerbers[_JOB]

        problems = _problems(tmp_path, _halspa(), gerbers=gerbers)

        assert problems == [
            f"files.gerbers: {_gerbers_path(tmp_path)} holds more than one Gerber "
            f"job file: {_JOB}, gerber/old.gbrjob"
        ]

    def test_job_file_that_is_not_json_is_rejected(self, tmp_path):
        gerbers = _gerbers(_functions(4)) | {_JOB: "%TF.FileFunction*%"}

        problems = _problems(tmp_path, _halspa(), gerbers=gerbers)

        assert problems == [
            f"files.gerbers: the job file {_JOB} in {_gerbers_path(tmp_path)} "
            "is not JSON"
        ]

    @pytest.mark.parametrize(
        "job",
        [
            [],
            {},
            {"FilesAttributes": {}},
            {"FilesAttributes": ["HALSPA-panel-CuTop.gtl"]},
            {"FilesAttributes": [{"Path": "HALSPA-panel-CuTop.gtl"}]},
            {"FilesAttributes": [{"Path": 1, "FileFunction": "Copper,L1,Top"}]},
        ],
    )
    def test_job_file_without_file_attributes_is_rejected(self, tmp_path, job):
        gerbers = _gerbers(_functions(4)) | {_JOB: json.dumps(job)}

        problems = _problems(tmp_path, _halspa(), gerbers=gerbers)

        assert problems == [
            f"files.gerbers: the job file {_JOB} in {_gerbers_path(tmp_path)} has "
            "no FilesAttributes list of objects with text Path and FileFunction"
        ]

    @pytest.mark.parametrize(
        ("bottom", "inner2", "found"),
        [(5, 3, "1, 2, 3, 5"), (4, 2, "1, 2, 2, 4")],
    )
    def test_copper_layers_not_numbered_1_to_n_are_rejected(
        self, tmp_path, bottom, inner2, found
    ):
        functions = _functions(4) | {
            "HALSPA-panel-CuBottom.gbl": f"Copper,L{bottom},Bot",
            "HALSPA-panel-inner2.g2": f"Copper,L{inner2},Inr",
        }

        problems = _problems(tmp_path, _halspa(), gerbers=_gerbers(functions))

        assert problems == [
            f"files.gerbers: the job file {_JOB} in {_gerbers_path(tmp_path)} "
            f"numbers its copper layers {found}; they must run from 1 to 4, "
            "each once"
        ]

    def test_one_file_named_for_two_layers_is_rejected(self, tmp_path):
        gerbers = _gerbers(_functions(4))
        job = json.loads(gerbers[_JOB])
        for entry in job["FilesAttributes"]:
            if entry["FileFunction"] == "Copper,L3,Inr":
                entry["Path"] = "HALSPA-panel-inner1.g1"
        gerbers[_JOB] = json.dumps(job)

        problems = _problems(tmp_path, _halspa(), gerbers=gerbers)

        assert problems == [
            f"files.gerbers: the job file {_JOB} in {_gerbers_path(tmp_path)} "
            "names HALSPA-panel-inner1.g1 for copper layers 2, 3"
        ]

    def test_copper_file_missing_from_the_zip_is_rejected(self, tmp_path):
        gerbers = _gerbers(_functions(4))
        del gerbers["gerber/HALSPA-panel-inner1.g1"]

        problems = _problems(tmp_path, _halspa(), gerbers=gerbers)

        assert problems == [
            f"files.gerbers: {_gerbers_path(tmp_path)} holds no "
            f"gerber/HALSPA-panel-inner1.g1, which the job file {_JOB} names "
            "for copper layer 2"
        ]

    def test_copper_file_outside_the_job_files_folder_is_missing(self, tmp_path):
        gerbers = _gerbers(_functions(4))
        gerbers["HALSPA-panel-CuTop.gtl"] = gerbers.pop("gerber/HALSPA-panel-CuTop.gtl")

        problems = _problems(tmp_path, _halspa(), gerbers=gerbers)

        assert problems == [
            f"files.gerbers: {_gerbers_path(tmp_path)} holds no "
            f"gerber/HALSPA-panel-CuTop.gtl, which the job file {_JOB} names "
            "for copper layer 1"
        ]

    def test_job_file_problem_is_reported_with_the_others(self, tmp_path):
        gerbers = _gerbers(_functions(4))
        del gerbers[_JOB]

        problems = _problems(tmp_path, _halspa(), gerbers=gerbers, bom="")

        assert [p.split(":")[0] for p in problems] == ["files.gerbers", "files.bom"]


class TestStaleness:
    def test_bom_older_than_a_sheet_warns_and_still_loads(self, tmp_path):
        path = _project(tmp_path)
        _touch(tmp_path / "power.kicad_sch", _OUTPUT_TIME + 60)

        loaded = load_project_config(path)

        stale = [w for w in loaded.warnings if "bom.csv" in w]
        assert len(stale) == 1
        assert "power.kicad_sch" in stale[0]

    def test_outputs_older_than_the_board_warn(self, tmp_path):
        path = _project(tmp_path)
        _touch(tmp_path / "HALSPA.kicad_pcb", _OUTPUT_TIME + 60)

        warnings = load_project_config(path).warnings

        assert len(warnings) == 3
        assert all("HALSPA.kicad_pcb" in w for w in warnings)

    def test_sheet_two_levels_down_counts(self, tmp_path):
        path = _project(tmp_path)
        _touch(tmp_path / "sub" / "buck.kicad_sch", _OUTPUT_TIME + 60)

        warnings = load_project_config(path).warnings

        assert len(warnings) == 3
        assert all("buck.kicad_sch" in w for w in warnings)

    def test_newer_board_of_another_project_gives_no_warning(self, tmp_path):
        path = _project(tmp_path)
        _write(tmp_path / "HALSPA-protos.kicad_pcb", "(kicad_pcb)\n", _OUTPUT_TIME + 60)
        _write(tmp_path / "HALSPA-protos.kicad_sch", _LEAF_SCH, _OUTPUT_TIME + 60)

        assert load_project_config(path).warnings == ()

    def test_newer_sheet_outside_the_hierarchy_gives_no_warning(self, tmp_path):
        path = _project(tmp_path)
        _write(tmp_path / "unused.kicad_sch", _LEAF_SCH, _OUTPUT_TIME + 60)

        assert load_project_config(path).warnings == ()

    def test_board_without_a_schematic_loads(self, tmp_path):
        path = _project(tmp_path)
        for sheet in tmp_path.rglob("*.kicad_sch"):
            sheet.unlink()

        assert load_project_config(path).warnings == ()

    def test_missing_sub_sheet_is_skipped(self, tmp_path):
        path = _project(tmp_path)
        (tmp_path / "sub" / "buck.kicad_sch").unlink()

        assert load_project_config(path).warnings == ()

    def test_autosave_of_the_board_warns_of_unsaved_edits(self, tmp_path):
        path = _project(tmp_path)
        _write(tmp_path / "_autosave-HALSPA.kicad_pcb", "(kicad_pcb)\n", _SOURCE_TIME)

        warnings = load_project_config(path).warnings

        assert len(warnings) == 1
        assert "unsaved" in warnings[0]
        assert "_autosave-HALSPA.kicad_pcb" in warnings[0]

    def test_autosave_of_a_sheet_warns_of_unsaved_edits(self, tmp_path):
        path = _project(tmp_path)
        _write(tmp_path / "sub" / "_autosave-buck.kicad_sch", _LEAF_SCH, _SOURCE_TIME)

        warnings = load_project_config(path).warnings

        assert len(warnings) == 1
        assert "_autosave-buck.kicad_sch" in warnings[0]

    def test_autosave_of_another_board_gives_no_warning(self, tmp_path):
        path = _project(tmp_path)
        other = tmp_path / "_autosave-HALSPA-protos.kicad_pcb"
        _write(other, "(kicad_pcb)\n", _SOURCE_TIME)

        assert load_project_config(path).warnings == ()

    def test_older_kicad_sheet_property_name_is_followed(self, tmp_path):
        path = _project(tmp_path)
        root = tmp_path / "HALSPA.kicad_sch"
        _write(root, _ROOT_SCH.replace('"Sheetfile"', '"Sheet file"'), _SOURCE_TIME)
        _touch(tmp_path / "power.kicad_sch", _OUTPUT_TIME + 60)

        assert len(load_project_config(path).warnings) == 3
