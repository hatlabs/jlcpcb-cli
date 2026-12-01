"""Tests for submitting a board up to JLCPCB's assembly draft."""

import copy
import json
import re
from pathlib import Path

import pytest

from jlcpcb_cli.core import submit

_CART_FIXTURES = Path(__file__).parent / "fixtures" / "cart"


def _fixture(name: str) -> dict:
    return json.loads((_CART_FIXTURES / f"{name}.json").read_text())


_TEMPLATES = (
    "pcb_goods_add_request.json",
    "bom_analyze_result_request.json",
    "assembly_price_request.json",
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


class TestTemplates:
    @pytest.mark.parametrize("name", _TEMPLATES)
    def test_template_ships_without_placeholders(self, name):
        template = submit._template(name)

        assert template
        assert [v for v in _leaves(template) if _is_placeholder(v)] == []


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
