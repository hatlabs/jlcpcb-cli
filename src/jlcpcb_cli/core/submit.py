"""Submit a board's PCB and PCBA order up to JLCPCB's assembly draft.

Request bodies start from form templates recorded from the HALSPA submission
JLCPCB accepted on 2026-12-01, shipped as package data under ``templates/``
with the recording's identifiers removed; the run writes its own in.
"""

import json
from importlib import resources

from jlcpcb_cli.core.form_options import JsonValue

type Json = dict[str, JsonValue]


def _template(name: str) -> Json:
    text = resources.files("jlcpcb_cli").joinpath("templates", name).read_text(
        encoding="utf-8"
    )
    template: Json = json.loads(text)
    return template
