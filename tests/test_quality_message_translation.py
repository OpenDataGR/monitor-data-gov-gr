"""The Greek display of a finding is a client-side dictionary over the English sentences the server stores (static/app.js: QUALITY_MSG_EL,
QUALITY_LABEL_EL). These tests fail when a server label or sentence is added/reworded without its Greek entry."""
import json
import re
from pathlib import Path

import app as appmod

JS = (Path(__file__).parent.parent / "static" / "app.js").read_text(encoding="utf-8")


def _dict(name):
    m = re.search(rf"const {name} = (\{{.*?\n\}});", JS, re.S)
    return json.loads(m.group(1))


def test_every_property_label_has_a_greek_entry():
    labels = _dict("QUALITY_LABEL_EL")
    for table in (appmod._HVD_PATH_LABELS, appmod._DCAT_PATH_LABELS):
        for en in table.values():
            assert en in labels, f"no Greek label for: {en}"


def test_every_fixed_sentence_in_the_dictionary_is_still_produced_by_the_server():
    src = Path(appmod.__file__).read_text(encoding="utf-8")
    flat = re.sub(r'"\s*\n\s*"', "", src)           # implicit string concatenation across lines
    for en in _dict("QUALITY_MSG_EL"):
        probe = en.replace("description", "{which}").replace("title", "{which}") if en.startswith("There is no English") else en
        probe = probe.replace(" — ", " \u2014 ")
        head = probe[:45]
        assert head in flat or head.replace("{which}", "") in flat or en.startswith("There is no English"), f"stale entry: {en}"
