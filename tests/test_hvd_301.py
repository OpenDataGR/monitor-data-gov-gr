"""The HVD check is judged by the official DCAT-AP HVD 3.0.1 shapes (SEMIC Recommendation, 2026-10-30) -- the version the EU's HVD reporting
tool uses. Found on three real portal datasets (2026-12-09): every API lacked dcat:endpointDescription and a language-tagged title, a
distribution carried BOTH downloadURL and accessService (3.0.1: exactly one), and the HVD category was not the most precise concept.

The positive control (a complete, compliant dataset must have NO violation) matters as much as the negative ones: a check that can never
pass is worse than none."""
import rdflib

import app as appmod

PRE = """
@prefix dcat:   <http://www.w3.org/ns/dcat#> .
@prefix dct:    <http://purl.org/dc/terms/> .
@prefix dcatap: <http://data.europa.eu/r5r/> .
@prefix foaf:   <http://xmlns.com/foaf/0.1/> .
@prefix skos:   <http://www.w3.org/2004/02/skos/core#> .
@prefix vcard:  <http://www.w3.org/2006/vcard/ns#> .
@prefix rdfs:   <http://www.w3.org/2000/01/rdf-schema#> .
@prefix eli:    <http://data.europa.eu/eli/ontology#> .
@prefix lic:    <http://publications.europa.eu/resource/authority/licence/> .
"""
OJ = "<http://data.europa.eu/eli/reg_impl/2023/138/oj>"
SCHEME = "<http://data.europa.eu/bna/asd487ae75>"

# the HVD category vocabulary, as the check has it after _augment_with_vocab: a top-level concept and one narrower concept
CATEGORIES = f"""
<http://data.europa.eu/bna/c_top>  a skos:Concept ; skos:inScheme {SCHEME} .
<http://data.europa.eu/bna/c_leaf> a skos:Concept ; skos:inScheme {SCHEME} ; skos:broader <http://data.europa.eu/bna/c_top> .
{OJ} a eli:LegalResource .
<http://publications.europa.eu/resource/authority/licence/CC_BY_4_0> a dct:LicenseDocument .
"""

CONTACT = '<http://e.org/contact> a vcard:Kind ; vcard:hasEmail <mailto:data@e.org> .'
DATASET = f"""
<http://e.org/ds> a dcat:Dataset ;
    dct:title "Dataset"@en, "Σύνολο"@el ; dct:description "About the dataset"@en ;
    dcatap:applicableLegislation {OJ} ;
    dcatap:hvdCategory <http://data.europa.eu/bna/c_leaf> ;
    dcat:contactPoint <http://e.org/contact> ;
    dcat:distribution <http://e.org/bulk>, <http://e.org/api> .
"""
BULK = f"""
<http://e.org/bulk> a dcat:Distribution ; dcat:accessURL <http://e.org/f.csv> ; dcat:downloadURL <http://e.org/f.csv> ;
    dcatap:applicableLegislation {OJ} ; dct:license lic:CC_BY_4_0 .
"""
API_DIST = f"""
<http://e.org/api> a dcat:Distribution ; dcat:accessURL <http://e.org/endpoint> ; dcat:accessService <http://e.org/svc> ;
    dcatap:applicableLegislation {OJ} ; dct:license lic:CC_BY_4_0 .
"""
SERVICE = f"""
<http://e.org/svc> a dcat:DataService ;
    dct:title "API"@en ;
    dcat:endpointURL <http://e.org/endpoint> ;
    dcat:endpointDescription <http://e.org/openapi> ;
    dcat:contactPoint <http://e.org/contact> ;
    foaf:page <http://e.org/docs> ;
    dcatap:hvdCategory <http://data.europa.eu/bna/c_leaf> ;
    dcatap:applicableLegislation {OJ} ;
    dct:license lic:CC_BY_4_0 .
<http://e.org/docs> a foaf:Document .
<http://e.org/openapi> a rdfs:Resource .
"""
GOOD = {"cats": CATEGORIES, "contact": CONTACT, "dataset": DATASET, "bulk": BULK, "api": API_DIST, "service": SERVICE}


def _check(monkeypatch, **override):
    parts = {**GOOD, **override}
    g = rdflib.Graph()
    g.parse(data=PRE + "\n".join(parts.values()), format="turtle")
    monkeypatch.setattr(appmod, "_fetch_dataset_rdf_graph", lambda name, timeout: g)
    monkeypatch.setattr(appmod, "_augment_with_vocab", lambda graph: None)
    row = appmod._hvd_check_one("ds")
    assert "error" not in row, row
    return row


def _messages(row, severity="violation"):
    return [d["message"] for d in row["details"] if d["severity"] == severity]


def test_a_complete_compliant_dataset_has_no_violation(monkeypatch):
    """The positive control: the migrated check CAN pass."""
    row = _check(monkeypatch)
    assert row["violation_count"] == 0, _messages(row)
    assert row["conforms"] is True and not row["no_api_access"] and not row["legal_citation_issue"] and not row["no_bulk_download"]


def test_a_distribution_with_both_a_download_url_and_an_access_service_is_a_violation(monkeypatch):
    """3.0.1: exactly one of the two. All three real datasets sampled on 2026-12-09 did this."""
    both = GOOD["bulk"].replace("dcat:downloadURL <http://e.org/f.csv> ;", "dcat:downloadURL <http://e.org/f.csv> ; dcat:accessService <http://e.org/svc> ;")
    row = _check(monkeypatch, bulk=both)
    assert any("EITHER a bulk download" in m for m in _messages(row)) and not row["conforms"]


def test_an_api_without_an_endpoint_description_is_a_violation(monkeypatch):
    """Mandatory since 3.0.1 (it was only recommended in 3.0.0); missing on every API of the portal's HVD datasets."""
    row = _check(monkeypatch, service=GOOD["service"].replace("dcat:endpointDescription <http://e.org/openapi> ;", ""))
    assert any("endpoint documentation" in m for m in _messages(row)) and not row["conforms"]


def test_an_api_title_without_a_language_tag_is_a_violation(monkeypatch):
    row = _check(monkeypatch, service=GOOD["service"].replace('dct:title "API"@en ;', 'dct:title "API" ;'))
    assert any("no language tag" in m for m in _messages(row)) and not row["conforms"]


def test_an_api_without_a_contact_point_is_a_violation(monkeypatch):
    row = _check(monkeypatch, service=GOOD["service"].replace("dcat:contactPoint <http://e.org/contact> ;", ""))
    assert any("contact point" in m for m in _messages(row)) and not row["conforms"]


def test_an_hvd_category_that_is_not_the_most_precise_is_a_violation(monkeypatch):
    """3.0.1 turned 'the most precise concept' from a recommendation into a MUST (the EU reports 1,227 datasets without it)."""
    top = GOOD["dataset"].replace("c_leaf", "c_top")
    row = _check(monkeypatch, dataset=top)
    assert any("most precise" in m for m in _messages(row)) and not row["conforms"]
    [finding] = [d for d in row["details"] if "most precise" in d["message"]]
    assert finding["count"] == 1   # reported once, not once per nested shape result (the live portal showed x4 and x8)


def test_a_missing_english_title_is_only_a_warning_and_does_not_fail_the_dataset(monkeypatch):
    """The 3.0.1 shapes report it as a Warning, and pyshacl's own `conforms` would still say False: ours must not."""
    no_en = GOOD["dataset"].replace('dct:title "Dataset"@en, "Σύνολο"@el ;', 'dct:title "Σύνολο"@el ;')
    row = _check(monkeypatch, dataset=no_en)
    assert any("no English title" in m for m in _messages(row, "warning"))
    assert row["violation_count"] == 0 and row["conforms"] is True


def test_legislation_cited_as_text_is_flagged(monkeypatch):
    text = GOOD["dataset"].replace(f"dcatap:applicableLegislation {OJ} ;", 'dcatap:applicableLegislation "law as text" ;')
    row = _check(monkeypatch, dataset=text)
    assert row["legal_citation_issue"] is True and not row["conforms"]


def test_a_dataset_without_any_data_service_has_no_api_access(monkeypatch):
    no_api = GOOD["dataset"].replace("dcat:distribution <http://e.org/bulk>, <http://e.org/api> .", "dcat:distribution <http://e.org/bulk> .")
    row = _check(monkeypatch, dataset=no_api, api="", service="")
    assert row["no_api_access"] is True and not row["conforms"]


def test_no_licence_and_no_rights_on_a_distribution_is_a_violation(monkeypatch):
    """The legal-information rule: it was always in the shapes, so a distribution without a licence fails the dataset."""
    bare = GOOD["bulk"].replace(" ; dct:license lic:CC_BY_4_0 .", " .")
    row = _check(monkeypatch, bulk=bare)
    assert any("No licence and no rights" in m for m in _messages(row)) and not row["conforms"]


def test_the_eu_licence_document_we_merge_in_is_not_judged_as_the_providers_data(monkeypatch):
    """The EU's own CC_BY_4_0 document carries two skos:exactMatch; 3.0.1's LicenseDocument shape objects to that. It is vocabulary data
    we merged, not the provider's metadata (found on real datasets 2026-12-09), so it must not fail a dataset."""
    eu_doc = ('<http://publications.europa.eu/resource/authority/licence/CC_BY_4_0> skos:exactMatch <http://a.example/x>, <http://b.example/y> .\n'
              + GOOD["cats"])
    row = _check(monkeypatch, cats=eu_doc)
    assert row["violation_count"] == 0, _messages(row)


def test_the_check_version_was_bumped_for_the_new_shapes():
    assert appmod._HVD_CHECK_VERSION >= 7


def test_the_dataset_level_licence_echo_is_dropped_when_the_per_node_result_reports_it():
    """An sh:or over the *LicenceShape shapes fires on the Dataset as well; as raw SHACL text it duplicated the friendly line."""
    import rdflib
    SH = appmod._SH_NS
    OR, XSD = SH.OrConstraintComponent, rdflib.XSD

    def result(g, focus, comp, msg):
        r = rdflib.BNode()
        g.add((r, rdflib.RDF.type, SH.ValidationResult)); g.add((r, SH.resultSeverity, SH.Violation))
        g.add((r, SH.focusNode, rdflib.URIRef(focus))); g.add((r, SH.sourceConstraintComponent, comp))
        g.add((r, SH.resultMessage, rdflib.Literal(msg)))

    per_node = "Node <http://x/d1> must conform to one or more shapes in [ sh:path dct:license ] , [ sh:path dct:rights ]"
    echo = "Node <http://x/ds> must conform to one or more shapes in [ shacl:node :ServiceLicenceShape ; shacl:path [ shacl:inversePath dcat:servesDataset ] ]"
    both = rdflib.Graph(); result(both, "http://x/d1", OR, per_node); result(both, "http://x/ds", OR, echo)
    violations, *_ = appmod._classify_shacl_results(both)
    assert [v["message"][:20] for v in violations] == ["No licence and no ri"]          # the echo is gone, the real one stays
    alone = rdflib.Graph(); result(alone, "http://x/ds", OR, echo)
    violations, *_ = appmod._classify_shacl_results(alone)
    assert len(violations) == 1 and violations[0]["message"].startswith("No licence")   # on its own it is kept, with friendly wording
