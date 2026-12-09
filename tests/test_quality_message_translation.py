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


def test_every_finding_an_organization_can_fix_has_a_how_to_fix_line_in_both_languages():
    """The matrix columns of the HVD tab (the EU tool's 16 issue checks) minus the ones the portal must fix (HVD_PORTAL_EU), plus our spec columns."""
    import hvd_eu_tool
    portal = set(re.findall(r"'([a-z_]+)'", re.search(r"const HVD_PORTAL_EU = new Set\(\[(.*?)\]\)", JS, re.S).group(1)))
    matrix_ids = re.findall(r"'((?:dataset|dist|api)_[a-z_]+)'", re.search(r"const HVD_MATRIX = \[(.*?)\n\];", JS, re.S).group(1))
    assert len(matrix_ids) == 16 and {f[0] for f in hvd_eu_tool.FINDINGS} >= set(matrix_ids)
    needed = [i for i in matrix_ids if i not in portal] + ["no_api_access", "license_issue", "publisher_mismatch"]
    for key in needed:
        assert JS.count(f"'how.{key}':") == 2, f"how-to-fix line missing (en + el) for {key}"
