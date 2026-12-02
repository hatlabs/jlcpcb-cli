"""A board's ``jlcpcb.toml``: the KiKit outputs to submit and the order options.

Paths in the config are relative to the config file. Every option of
``form_options.OPTIONS`` that applies to the board must be set, except one
with a default, which the config may leave out.
"""

import csv
import hashlib
import re
import tomllib
import zipfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from jlcpcb_cli.core.form_options import (
    SMT_GOODS,
    ConfigValue,
    EncodedOptions,
    OptionsError,
    Payload,
    encode_options,
)

DEFAULT_CONFIG = "jlcpcb.toml"

_OUTPUTS = ("gerbers", "bom", "cpl")
_PATHS = {"board": ("kicad_pcb",), "files": _OUTPUTS}
_OPTION_SECTIONS = ("pcb", "pcba")

# CPL Layer values JLCPCB takes, as patchLocation letters.
_CPL_SIDES = {"t": "T", "top": "T", "b": "B", "bottom": "B"}
_SIDE_NAMES = {"T": "top", "B": "bottom"}

# KiCad 7 and later write "Sheetfile"; KiCad 6 wrote "Sheet file".
_SHEET_FILE = re.compile(r'\(property\s+"Sheet ?file"\s+"((?:[^"\\]|\\.)*)"')
_ESCAPE = re.compile(r"\\(.)")


class ConfigError(Exception):
    """The project config is missing, malformed or disagrees with the board."""


@dataclass(frozen=True, slots=True)
class OutputFile:
    """A file to upload, as the report describes it."""

    path: Path
    size: int
    modified: str
    sha256: str


@dataclass(frozen=True, slots=True)
class ProjectConfig:
    """A validated project config and the order it describes."""

    path: Path
    board: Path
    gerbers: OutputFile
    bom: OutputFile
    cpl: OutputFile
    # The LCSC number the BOM gives each designator, "" for none.
    bom_parts: Mapping[str, str]
    # The designators the CPL places, in its order.
    cpl_designators: tuple[str, ...]
    layers: int
    options: dict[str, ConfigValue]
    # The options the config left out, which took their default.
    defaulted: tuple[str, ...]
    payload: Payload
    warnings: tuple[str, ...]


def load_project_config(path: Path) -> ProjectConfig:
    """Load and check a project config.

    Raises ConfigError naming every key or file at fault.
    """
    path = path.absolute()
    data = _read_toml(path)
    problems = _section_problems(data)
    paths, path_problems = _paths(data, path.parent)
    problems += path_problems
    sections = {
        name: table
        for name in _OPTION_SECTIONS
        if isinstance(table := data.get(name), dict)
    }
    try:
        encoded = encode_options(sections)
    except OptionsError as exc:
        raise ConfigError(_message(path, problems + exc.problems)) from None
    if problems:
        raise ConfigError(_message(path, problems))
    problems, bom_parts, cpl_designators = _check_files(paths, encoded)
    if problems:
        raise ConfigError(_message(path, problems))
    board = paths["board.kicad_pcb"]
    outputs = {key: paths[f"files.{key}"] for key in _OUTPUTS}
    sources = [board, *_sheets(board.with_suffix(".kicad_sch"))]
    layers = encoded.options["pcb.layers"]
    assert isinstance(layers, int)
    return ProjectConfig(
        path=path,
        board=board,
        gerbers=_describe(outputs["gerbers"]),
        bom=_describe(outputs["bom"]),
        cpl=_describe(outputs["cpl"]),
        bom_parts=bom_parts,
        cpl_designators=cpl_designators,
        layers=layers,
        options=encoded.options,
        defaulted=encoded.defaulted,
        payload=encoded.payload,
        warnings=(*_stale(outputs, sources), *_unsaved(sources)),
    )


def _message(path: Path, problems: list[str]) -> str:
    return f"{path}:\n" + "\n".join(f"  {p}" for p in problems)


def _read_toml(path: Path) -> dict[str, object]:
    try:
        with path.open("rb") as f:
            return tomllib.load(f)
    except FileNotFoundError:
        raise ConfigError(f"{path}: no such config file") from None
    except OSError as exc:
        raise ConfigError(f"{path}: {exc.strerror}") from None
    except UnicodeDecodeError:
        raise ConfigError(f"{path}: not UTF-8 text") from None
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{path}: {exc}") from None


def _section_problems(data: Mapping[str, object]) -> list[str]:
    expected = (*_PATHS, *_OPTION_SECTIONS)
    problems = [
        f"{name}: unknown section; the sections are {', '.join(expected)}"
        for name in data
        if name not in expected
    ]
    for name in expected:
        if name not in data:
            problems.append(f"{name}: missing section")
        elif not isinstance(data[name], dict):
            problems.append(f"{name}: must be a table")
    return problems


def _paths(
    data: Mapping[str, object], base: Path
) -> tuple[dict[str, Path], list[str]]:
    paths: dict[str, Path] = {}
    problems: list[str] = []
    for section, keys in _PATHS.items():
        table = data.get(section)
        if not isinstance(table, dict):
            continue
        problems += [
            f"{section}.{name}: unknown key; {section} takes {', '.join(keys)}"
            for name in table
            if name not in keys
        ]
        for name in keys:
            value = table.get(name)
            if not isinstance(value, str):
                problems.append(f"{section}.{name}: missing or not a path string")
                continue
            paths[f"{section}.{name}"] = base / value
    return paths, problems


def _check_files(
    paths: Mapping[str, Path], encoded: EncodedOptions
) -> tuple[list[str], dict[str, str], tuple[str, ...]]:
    """The problems with the files the config names, the BOM's parts and the
    designators the CPL places."""
    problems = []
    for key, path in paths.items():
        if not path.exists():
            problems.append(f"{key}: {path} does not exist")
        elif not path.is_file():
            problems.append(f"{key}: {path} is not a file")
    gerbers, bom, cpl = (paths[f"files.{key}"] for key in _OUTPUTS)
    if gerbers.is_file() and not zipfile.is_zipfile(gerbers):
        problems.append(f"files.gerbers: {gerbers} is not a zip file")
    bom_parts: dict[str, str] = {}
    if bom.is_file():
        try:
            bom_parts = _bom_parts(bom)
        except ValueError as exc:
            problems.append(f"files.bom: {exc}")
    if not cpl.is_file():
        return problems, bom_parts, ()
    try:
        placements, placed = _placements(cpl)
    except ValueError as exc:
        problems.append(f"files.cpl: {exc}")
        return problems, bom_parts, ()
    assembled = str(encoded.payload[SMT_GOODS]["patchLocation"])
    for side, count in placements.items():
        if side not in assembled:
            problems.append(
                f'pcba.side: "{encoded.options["pcba.side"]}" leaves out the '
                f"{count} {_SIDE_NAMES[side]}-side placements in {cpl}"
            )
    return problems, bom_parts, placed


def _csv_rows(path: Path) -> list[list[str]]:
    """The non-blank rows of a CSV file, header included."""
    try:
        with path.open(encoding="utf-8-sig", newline="") as f:
            return [row for row in csv.reader(f) if any(c.strip() for c in row)]
    except (UnicodeDecodeError, csv.Error):
        raise ValueError(f"{path} is not a UTF-8 CSV file") from None


def _bom_parts(bom: Path) -> dict[str, str]:
    """The LCSC number the BOM gives each designator, "" for none.

    JLCPCB's BOM analysis names only the part it matched; the submission
    checks that part against these.
    """
    rows = _csv_rows(bom)
    if len(rows) < 2:
        raise ValueError(f"{bom} has no data rows")
    header = [name.strip().lower() for name in rows[0]]
    missing = [name for name in ("Designator", "LCSC") if name.lower() not in header]
    if missing:
        raise ValueError(f"{bom} has no {' or '.join(missing)} column")
    designators, lcsc = header.index("designator"), header.index("lcsc")
    parts: dict[str, str] = {}
    for row in rows[1:]:
        number = row[lcsc].strip() if lcsc < len(row) else ""
        names = row[designators] if designators < len(row) else ""
        for name in names.split(","):
            if name.strip():
                parts[name.strip()] = number
    return parts


def _placements(cpl: Path) -> tuple[dict[str, int], tuple[str, ...]]:
    """The number of placements on each side, by patchLocation letter, and
    the designators placed, in CPL order."""
    rows = _csv_rows(cpl)
    if len(rows) < 2:
        raise ValueError(f"{cpl} has no data rows")
    header = [name.strip().lower() for name in rows[0]]
    missing = [name for name in ("Designator", "Layer") if name.lower() not in header]
    if missing:
        raise ValueError(f"{cpl} has no {' or '.join(missing)} column")
    column, designator = header.index("layer"), header.index("designator")
    counts: dict[str, int] = {}
    placed: list[str] = []
    unknown = set()
    for row in rows[1:]:
        name = row[designator].strip() if designator < len(row) else ""
        if name:
            placed.append(name)
        value = row[column].strip() if column < len(row) else ""
        side = _CPL_SIDES.get(value.lower())
        if side is None:
            unknown.add(value)
        else:
            counts[side] = counts.get(side, 0) + 1
    if unknown:
        raise ValueError(
            f"{cpl} has unknown Layer values {', '.join(map(repr, sorted(unknown)))}"
            "; JLCPCB takes T, B, Top or Bottom"
        )
    return counts, tuple(placed)


def _sheets(root: Path) -> list[Path]:
    """The schematic hierarchy under a root sheet, as far as its files exist."""
    sheets: list[Path] = []
    seen: set[Path] = set()
    pending = [root]
    while pending:
        sheet = pending.pop(0)
        if not sheet.is_file() or sheet.resolve() in seen:
            continue
        seen.add(sheet.resolve())
        sheets.append(sheet)
        text = sheet.read_text(encoding="utf-8", errors="replace")
        pending += [
            sheet.parent / _ESCAPE.sub(r"\1", name)
            for name in _SHEET_FILE.findall(text)
        ]
    return sheets


def _stale(outputs: Mapping[str, Path], sources: Sequence[Path]) -> list[str]:
    warnings = []
    for key, output in outputs.items():
        made = output.stat().st_mtime_ns
        newer = [s for s in sources if s.stat().st_mtime_ns > made]
        if newer:
            newest = max(newer, key=lambda s: s.stat().st_mtime_ns)
            warnings.append(
                f"files.{key}: {output} is older than {newest}; "
                "regenerate the outputs"
            )
    return warnings


def _unsaved(sources: Sequence[Path]) -> list[str]:
    return [
        f"{autosave}: KiCad holds unsaved edits to {source.name}"
        for source in sources
        if (autosave := source.with_name(f"_autosave-{source.name}")).exists()
    ]


def _describe(path: Path) -> OutputFile:
    stat = path.stat()
    with path.open("rb") as f:
        digest = hashlib.file_digest(f, "sha256").hexdigest()
    modified = datetime.fromtimestamp(stat.st_mtime, UTC).isoformat()
    return OutputFile(path, stat.st_size, modified, digest)
