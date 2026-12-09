"""The EU HVD reporting tool's own findings (data.europa.eu/apps/hvd-reporting-tool, "Findings" tab), computed on ONE dataset's RDF graph.

Why a second view: our HVD check applies the official DCAT-AP HVD 3.0.1 SHACL shapes (the specification). The EU's tool is its own
implementation of it and differs in places (it flags a missing English title on datasets and APIs, counts only dct:license, accepts six
licence-mapping predicates, treats "no HVD-tagged API" as acceptable when a bulk download exists ...). This module applies the tool's
OWN definitions, quoted from its Findings tab (2026-12-08), so the dashboard can show what the tool will report, next to the spec-based result.

Counting unit as in the tool: datasets, distributions or APIs. `evaluate(graph)` -> {finding id: number of affected items} (every id, 0 included).
The module is self-contained (no import of app) because the check runs inside spawned pool workers.

Interpretation notes (the tool does not publish its code): "HVD-tagged" = the node cites the HVD implementing regulation in
dcatap:applicableLegislation (a distribution), or that OR carries a dcatap:hvdCategory (an API). An API is "associated" with a dataset when one of the
dataset's distributions points to it with dcat:accessService, or it names the dataset in dcat:servesDataset. A "granular" category is a concept
with no narrower concept (the shapes' own test: nothing has it as skos:broader). Calibrate against the tool's "View affected datasets" lists."""
import rdflib
from rdflib import RDF

DCAT = rdflib.Namespace("http://www.w3.org/ns/dcat#")
DCT = rdflib.Namespace("http://purl.org/dc/terms/")
R5R = rdflib.Namespace("http://data.europa.eu/r5r/")
FOAF = rdflib.Namespace("http://xmlns.com/foaf/0.1/")
SKOS = rdflib.Namespace("http://www.w3.org/2004/02/skos/core#")

HVD_ELI = "http://data.europa.eu/eli/reg_impl/2023/138/oj"
_OPEN_LICENCES = {
    "http://publications.europa.eu/resource/authority/licence/cc_by_4_0",
    "http://publications.europa.eu/resource/authority/licence/cc0",
}
# the tool accepts all six mapping predicates (DCAT-AP HVD 3.0.1 itself kept only exactMatch, narrowMatch and sameAs)
_MAPPING_PROPS = (SKOS.exactMatch, SKOS.narrowMatch, SKOS.broadMatch, SKOS.closeMatch, rdflib.OWL.sameAs, rdflib.RDFS.seeAlso)

# (id, scope, english label) in the tool's order; the last five are the tool's "passing checks"
FINDINGS = [
    ("dataset_no_en_title",          "dataset",      "Datasets with no English title"),
    ("dataset_no_en_description",    "dataset",      "Datasets with no English description"),
    ("dataset_no_hvd_category",      "dataset",      "Datasets with no HVD category"),
    ("dataset_no_granular_category", "dataset",      "Datasets with no granular HVD category"),
    ("dataset_no_hvd_distribution",  "dataset",      "Datasets with no HVD-tagged distribution"),
    ("dataset_no_hvd_api",           "dataset",      "Datasets with no HVD-tagged API"),
    ("dist_no_access_url",           "distribution", "Distributions with no accessURL"),
    ("dist_bulk_no_download_url",    "distribution", "Bulk download distributions with no downloadURL"),
    ("dist_no_licence",              "distribution", "Distributions with no licence"),
    ("dist_bulk_not_open_licence",   "distribution", "Bulk downloads with no open EU licence or mapping"),
    ("api_no_endpoint_description",  "api",          "APIs with no endpoint description"),
    ("api_no_contact_point",         "api",          "APIs with no contact point"),
    ("api_no_en_title",              "api",          "APIs with no English title"),
    ("api_no_granular_category",     "api",          "APIs with no granular HVD category"),
    ("api_no_licence",               "api",          "APIs with no licence"),
    ("api_not_open_licence",         "api",          "APIs with no open EU licence or mapping"),
    ("dataset_no_title",             "dataset",      "Datasets with no title"),
    ("dataset_no_description",       "dataset",      "Datasets with no description"),
    ("api_no_endpoint_url",          "api",          "APIs with no endpoint URL"),
    ("api_no_qos_document",          "api",          "APIs with no QoS document"),
    ("api_no_hvd_category",          "api",          "APIs with no HVD category"),
]
PASSING_CHECKS = {"dataset_no_title", "dataset_no_description", "api_no_endpoint_url", "api_no_qos_document", "api_no_hvd_category"}
LABELS = {fid: label for fid, _scope, label in FINDINGS}


def _norm(iri) -> str:
    return str(iri).strip().rstrip("/").lower().replace("https://", "http://", 1)


def _licence_open(g, lic) -> bool:
    """CC BY 4.0 / CC0, or mapped to one of them through any of the tool's six predicates (up to four hops through the merged licence documents)."""
    seen, frontier = {_norm(lic)}, [lic]
    for _ in range(4):
        nxt = []
        for node in frontier:
            if _norm(node) in _OPEN_LICENCES:
                return True
            targets = [o for p in _MAPPING_PROPS for o in g.objects(node, p)] + list(g.subjects(rdflib.OWL.sameAs, node))
            for t in targets:
                if isinstance(t, rdflib.URIRef) and _norm(t) not in seen:
                    seen.add(_norm(t))
                    nxt.append(t)
        frontier = nxt
    return False


def _has_english(g, node, prop) -> bool:
    return any(isinstance(o, rdflib.Literal) and (o.language or "").lower().startswith("en") for o in g.objects(node, prop))


def _cites_hvd(g, node) -> bool:
    return any(_norm(o) == _norm(HVD_ELI) for o in g.objects(node, R5R.applicableLegislation))


def _granular(g, concept) -> bool:
    return not any(True for _ in g.subjects(SKOS.broader, concept)) and not any(True for _ in g.objects(concept, SKOS.narrower))


def _licence_state(g, licences) -> str:
    """'none' (no licence), 'open', or 'not_open'."""
    licences = list(licences)
    if not licences:
        return "none"
    return "open" if any(_licence_open(g, lic) for lic in licences) else "not_open"


def evaluate(g: "rdflib.Graph") -> dict:
    out = {fid: 0 for fid, _s, _l in FINDINGS}
    datasets = set(g.subjects(RDF.type, DCAT.Dataset))
    apis, dists_seen = set(), set()
    for ds in datasets:
        if not any(isinstance(o, rdflib.Literal) for o in g.objects(ds, DCT.title)):
            out["dataset_no_title"] += 1
        elif not _has_english(g, ds, DCT.title):
            out["dataset_no_en_title"] += 1
        if not any(isinstance(o, rdflib.Literal) for o in g.objects(ds, DCT.description)):
            out["dataset_no_description"] += 1
        elif not _has_english(g, ds, DCT.description):
            out["dataset_no_en_description"] += 1

        cats = list(g.objects(ds, R5R.hvdCategory))
        if not cats:
            out["dataset_no_hvd_category"] += 1
        elif not any(_granular(g, c) for c in cats):
            out["dataset_no_granular_category"] += 1

        dists = list(g.objects(ds, DCAT.distribution))
        hvd_dists = [d for d in dists if _cites_hvd(g, d)]
        if dists and not hvd_dists:
            out["dataset_no_hvd_distribution"] += 1
        ds_apis = {s for d in dists for s in g.objects(d, DCAT.accessService)} | set(g.subjects(DCAT.servesDataset, ds))
        if not any(_cites_hvd(g, a) or any(True for _ in g.objects(a, R5R.hvdCategory)) for a in ds_apis):
            out["dataset_no_hvd_api"] += 1
        apis |= {a for a in ds_apis if _cites_hvd(g, a) or any(True for _ in g.objects(a, R5R.hvdCategory))}

        for d in hvd_dists:
            if d in dists_seen:
                continue
            dists_seen.add(d)
            has_download = any(True for _ in g.objects(d, DCAT.downloadURL))
            if not any(True for _ in g.objects(d, DCAT.accessURL)):
                out["dist_no_access_url"] += 1
            svc_hvd = any(_cites_hvd(g, a) or any(True for _ in g.objects(a, R5R.hvdCategory)) for a in g.objects(d, DCAT.accessService))
            if not has_download and not svc_hvd:
                out["dist_bulk_no_download_url"] += 1
            state = _licence_state(g, g.objects(d, DCT.license))
            if state == "none":
                out["dist_no_licence"] += 1
            elif state == "not_open" and has_download:
                out["dist_bulk_not_open_licence"] += 1

    for a in apis:
        if not any(True for _ in g.objects(a, DCAT.endpointURL)):
            out["api_no_endpoint_url"] += 1
        if not any(True for _ in g.objects(a, DCAT.endpointDescription)):
            out["api_no_endpoint_description"] += 1
        if not any(True for _ in g.objects(a, DCAT.contactPoint)):
            out["api_no_contact_point"] += 1
        if not any(True for _ in g.objects(a, FOAF.page)):
            out["api_no_qos_document"] += 1
        if not _has_english(g, a, DCT.title):
            out["api_no_en_title"] += 1
        cats = list(g.objects(a, R5R.hvdCategory))
        if not cats:
            out["api_no_hvd_category"] += 1
        elif not any(_granular(g, c) for c in cats):
            out["api_no_granular_category"] += 1
        # the API's own licence, else the licence of an HVD-tagged distribution that gives access through it
        licences = list(g.objects(a, DCT.license))
        if not licences:
            licences = [lic for d in g.subjects(DCAT.accessService, a) if _cites_hvd(g, d) for lic in g.objects(d, DCT.license)]
        state = _licence_state(g, licences)
        if state == "none":
            out["api_no_licence"] += 1
        elif state == "not_open":
            out["api_not_open_licence"] += 1
    return out
