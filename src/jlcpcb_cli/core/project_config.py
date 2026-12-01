"""A board's ``jlcpcb.toml``: the KiKit outputs to submit and the order options.

Paths in the config are relative to the config file. Every option of
``form_options.OPTIONS`` that applies to the board must be set.
"""

import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from jlcpcb_cli.core.form_options import (
    ConfigValue,
    OptionsError,
    Payload,
    encode_options,
)

DEFAULT_CONFIG = "jlcpcb.toml"

_PATHS = {"board": ("kicad_pcb",), "files": ("gerbers", "bom", "cpl")}
_OPTION_SECTIONS = ("pcb", "pcba")


class ConfigError(Exception):
    """The project config is missing, malformed or disagrees with the board."""


@dataclass(frozen=True, slots=True)
class ProjectConfig:
    """A validated project config and the order it describes."""

    path: Path
    board: Path
    gerbers: Path
    bom: Path
    cpl: Path
    layers: int
    options: dict[str, ConfigValue]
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
    layers = encoded.options["pcb.layers"]
    assert isinstance(layers, int)
    return ProjectConfig(
        path=path,
        board=paths["board.kicad_pcb"],
        gerbers=paths["files.gerbers"],
        bom=paths["files.bom"],
        cpl=paths["files.cpl"],
        layers=layers,
        options=encoded.options,
        payload=encoded.payload,
        warnings=(),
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
