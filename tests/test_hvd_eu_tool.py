"""The EU HVD reporting tool's own findings (hvd_eu_tool.py), computed per dataset graph and summed per run. The spec-based check (tests/test_hvd_301.py)
and the tool differ in places, so these tests pin the TOOL's definitions, quoted from its Findings tab (2026-12-08): it flags a missing English title
on datasets and APIs, counts only dct:license, accepts six licence-mapping predicates, and counts distributions / APIs / datasets as its unit."""
import rdflib

import app as appmod
import hvd_eu_tool

PRE = """
@prefix dcat:   <http://www.w3.org/ns/dcat#> .
@prefix dct:    <http://purl.org/dc/terms/> .
@prefix dcatap: <http://data.europa.eu/r5r/> .
@prefix foaf:   <http://xmlns.com/foaf/0.1/> .
@prefix skos:   <http://www.w3.org/2004/02/skos/core#> .
@prefix owl:    <http://www.w3.org/2002/07/owl#> .
@prefix rdfs:   <http://www.w3.org/2000/01/rdf-schema#> .
@prefix lic:    <http://publications.europa.eu/resource/authority/licence/> .
"""
OJ = "<http://data.europa.eu/eli/reg_impl/2023/138/oj>"
CATS = """
<http://data.europa.eu/bna/c_top>  a skos:Concept .
<http://data.europa.eu/bna/c_leaf> a skos:Concept ; skos:broader <http://data.europa.eu/bna/c_top> .
"""
DATASET = f"""
<http://e.org/ds> a dcat:Dataset ; dct:title "T"@en ; dct:description "D"@en ;
    dcatap:applicableLegislation {OJ} ; dcatap:hvdCategory <http://data.europa.eu/bna/c_leaf> ;
    dcat:distribution <http://e.org/bulk>, <http://e.org/api> .
"""
BULK = f"""
<http://e.org/bulk> a dcat:Distribution ; dcat:accessURL <http://e.org/f> ; dcat:downloadURL <http://e.org/f> ;
    dcatap:applicableLegislation {OJ} ; dct:license lic:CC_BY_4_0 .
"""
API_DIST = f"""
<http://e.org/api> a dcat:Distribution ; dcat:accessURL <http://e.org/ep> ; dcat:accessService <http://e.org/svc> ;
    dcatap:applicableLegislation {OJ} ; dct:license lic:CC_BY_4_0 .
"""
SERVICE = f"""
<http://e.org/svc> a dcat:DataService ; dct:title "API"@en ; dcat:endpointURL <http://e.org/ep> ;
    dcat:endpointDescription <http://e.org/openapi> ; dcat:contactPoint <http://e.org/c> ; foaf:page <http://e.org/docs> ;
    dcatap:hvdCategory <http://data.europa.eu/bna/c_leaf> ; dcatap:applicableLegislation {OJ} ; dct:license lic:CC_BY_4_0 .
"""
GOOD = {"cats": CATS, "dataset": DATASET, "bulk": BULK, "api": API_DIST, "service": SERVICE}


def _eval(**override):
    parts = {**GOOD, **override}
    g = rdflib.Graph()
    g.parse(data=PRE + "\n".join(parts.values()), format="turtle")
    return hvd_eu_tool.evaluate(g)


def _only(found, *ids):
    """The findings with a non-zero count are exactly `ids` (each 1)."""
    assert {k: v for k, v in found.items() if v} == {i: 1 for i in ids}, {k: v for k, v in found.items() if v}


def test_a_complete_dataset_has_no_finding():
    """Positive control: the tool's definitions CAN come out clean."""
    _only(_eval())


def test_the_tool_flags_a_missing_english_title_and_description_on_a_dataset():
    ds = GOOD["dataset"].replace('dct:title "T"@en ; dct:description "D"@en ;', 'dct:title "Τ"@el ; dct:description "Π"@el ;')
    _only(_eval(dataset=ds), "dataset_no_en_title", "dataset_no_en_description")


def test_a_dataset_with_no_title_at_all_is_the_passing_check_not_the_english_one():
    ds = GOOD["dataset"].replace('dct:title "T"@en ; dct:description "D"@en ;', "")
    _only(_eval(dataset=ds), "dataset_no_title", "dataset_no_description")


def test_the_tool_flags_an_api_title_without_english_though_the_spec_does_not_require_it():
    _only(_eval(service=GOOD["service"].replace('dct:title "API"@en', 'dct:title "API"@el')), "api_no_en_title")


def test_category_findings_missing_versus_not_granular():
    top = GOOD["dataset"].replace("c_leaf", "c_top")
    _only(_eval(dataset=top), "dataset_no_granular_category")
    none = GOOD["dataset"].replace(" dcatap:hvdCategory <http://data.europa.eu/bna/c_leaf> ;", "")
    _only(_eval(dataset=none), "dataset_no_hvd_category")
    _only(_eval(service=GOOD["service"].replace("c_leaf", "c_top")), "api_no_granular_category")
    _only(_eval(service=GOOD["service"].replace("dcatap:hvdCategory <http://data.europa.eu/bna/c_leaf> ;", "")), "api_no_hvd_category")


def test_distribution_findings():
    _only(_eval(bulk=GOOD["bulk"].replace("dcat:accessURL <http://e.org/f> ;", "")), "dist_no_access_url")
    # a distribution with neither a downloadURL nor an HVD-tagged accessService
    _only(_eval(bulk=GOOD["bulk"].replace("dcat:downloadURL <http://e.org/f> ;", "")), "dist_bulk_no_download_url")
    _only(_eval(bulk=GOOD["bulk"].replace(" ; dct:license lic:CC_BY_4_0 .", " .")), "dist_no_licence")


def test_a_bulk_download_licence_counts_when_it_is_open_or_mapped_by_any_of_the_six_predicates():
    other = GOOD["bulk"].replace("lic:CC_BY_4_0", "<http://e.org/national>")
    _only(_eval(bulk=other), "dist_bulk_not_open_licence")
    # the TOOL accepts closeMatch / seeAlso / broadMatch (DCAT-AP HVD 3.0.1 itself removed them); our spec-based check does not
    for prop in ("skos:exactMatch", "skos:narrowMatch", "skos:broadMatch", "skos:closeMatch", "owl:sameAs", "rdfs:seeAlso"):
        _only(_eval(bulk=other, cats=GOOD["cats"] + f"<http://e.org/national> {prop} lic:CC_BY_4_0 ."))


def test_api_findings():
    _only(_eval(service=GOOD["service"].replace("dcat:endpointDescription <http://e.org/openapi> ;", "")), "api_no_endpoint_description")
    _only(_eval(service=GOOD["service"].replace("dcat:contactPoint <http://e.org/c> ;", "")), "api_no_contact_point")
    _only(_eval(service=GOOD["service"].replace("dcat:endpointURL <http://e.org/ep> ;", "")), "api_no_endpoint_url")
    _only(_eval(service=GOOD["service"].replace("foaf:page <http://e.org/docs> ;", "")), "api_no_qos_document")


def test_an_apis_licence_may_come_from_the_distribution_that_gives_access_through_it():
    no_own = GOOD["service"].replace(" ; dct:license lic:CC_BY_4_0 .", " .")
    _only(_eval(service=no_own))                                   # the API distribution's licence stands in for it
    no_dist_licence = GOOD["api"].replace(" ; dct:license lic:CC_BY_4_0 .", " .")
    found = _eval(service=no_own, api=no_dist_licence)
    assert found["api_no_licence"] == 1 and found["dist_no_licence"] == 1
    # the API's OWN licence takes precedence over its distribution's, and a national licence with no mapping is not open
    _only(_eval(service=GOOD["service"].replace("lic:CC_BY_4_0", "<http://e.org/national>")), "api_not_open_licence")


def test_a_dataset_with_no_linked_api_or_no_hvd_tagged_distribution():
    no_api = GOOD["dataset"].replace("dcat:distribution <http://e.org/bulk>, <http://e.org/api> .", "dcat:distribution <http://e.org/bulk> .")
    _only(_eval(dataset=no_api, api="", service=""), "dataset_no_hvd_api")
    untagged = GOOD["bulk"].replace(f"dcatap:applicableLegislation {OJ} ;", "")
    found = _eval(dataset=GOOD["dataset"].replace("<http://e.org/bulk>, <http://e.org/api>", "<http://e.org/bulk>"), bulk=untagged, api="", service="")
    assert found["dataset_no_hvd_distribution"] == 1


def test_the_unit_is_the_items_not_the_datasets():
    """Two APIs without an endpoint description = 2 (the tool counts APIs), not 1."""
    svc2 = GOOD["service"].replace("<http://e.org/svc>", "<http://e.org/svc2>").replace("dcat:endpointDescription <http://e.org/openapi> ;", "")
    svc1 = GOOD["service"].replace("dcat:endpointDescription <http://e.org/openapi> ;", "")
    api2 = GOOD["api"].replace("<http://e.org/api>", "<http://e.org/api2>").replace("<http://e.org/svc>", "<http://e.org/svc2>")
    ds = GOOD["dataset"].replace("<http://e.org/bulk>, <http://e.org/api>", "<http://e.org/bulk>, <http://e.org/api>, <http://e.org/api2>")
    assert _eval(dataset=ds, service=svc1 + svc2, api=GOOD["api"] + api2)["api_no_endpoint_description"] == 2


def test_the_findings_are_summed_per_run_in_the_tools_units():
    rows = [{"eu_findings": {"api_no_endpoint_description": 2, "dataset_no_granular_category": 1}},
            {"eu_findings": {"api_no_endpoint_description": 1}}, {"eu_findings": {}}, {}]
    eu = appmod._hvd_summary_extra(rows)["eu_tool"]
    assert eu["api_no_endpoint_description"] == {"items": 3, "datasets": 2}
    assert eu["dataset_no_granular_category"] == {"items": 1, "datasets": 1}


def test_a_check_row_carries_the_tools_findings_and_the_excel_text_reads_well(monkeypatch):
    parts = {**GOOD, "service": GOOD["service"].replace("dcat:endpointDescription <http://e.org/openapi> ;", "")}
    g = rdflib.Graph()
    g.parse(data=PRE + "\n".join(parts.values()), format="turtle")
    monkeypatch.setattr(appmod, "_fetch_dataset_rdf_graph", lambda name, timeout: g)
    monkeypatch.setattr(appmod, "_augment_with_vocab", lambda graph: None)
    row = appmod._hvd_check_one("ds")
    assert row["eu_findings"] == {"api_no_endpoint_description": 1}
    assert appmod._eu_findings_text(row) == "APIs with no endpoint description"
    assert appmod._eu_findings_text({"eu_findings": {"dist_no_licence": 3}}) == "Distributions with no licence (x3)"


def test_every_finding_has_a_label_a_scope_and_the_check_version_was_bumped():
    assert {f[1] for f in hvd_eu_tool.FINDINGS} == {"dataset", "distribution", "api"}
    assert len(hvd_eu_tool.FINDINGS) == 21 and len(hvd_eu_tool.PASSING_CHECKS) == 5
    assert appmod._HVD_CHECK_VERSION >= 8
