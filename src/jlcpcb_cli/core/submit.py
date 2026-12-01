"""Submit a board's PCB and PCBA order up to JLCPCB's assembly draft.

Request bodies start from form templates recorded from the HALSPA submission
JLCPCB accepted on 2026-12-01, shipped as package data under ``templates/``
with the recording's identifiers removed; the run writes its own in.
"""

import json
from collections.abc import Mapping, Sequence
from importlib import resources
from typing import TypedDict

from jlcpcb_cli.core.form_options import JsonValue

type Json = dict[str, JsonValue]

# The status values the spike observed in BOM analysis lines; any other is a
# problem.
_MATCHED, _UNMATCHED = 1, 4
_SELECTED, _UNSELECTED = 1, 2
_IN_STOCK, _NO_STOCK = "inStock", "noStock"
_SHORTAGE_HINT = (
    "replace the part, or order it into Parts Manager and wait for it to arrive"
)


class BomProblem(TypedDict):
    """A BOM line that stops the run."""

    problem: str
    designators: list[str]
    # The LCSC number JLCPCB matched to the line, if any.
    part: str | None
    detail: str


def _template(name: str) -> Json:
    text = resources.files("jlcpcb_cli").joinpath("templates", name).read_text(
        encoding="utf-8"
    )
    template: Json = json.loads(text)
    return template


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
