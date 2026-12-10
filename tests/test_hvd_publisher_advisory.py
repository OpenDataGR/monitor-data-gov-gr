"""The publisher-name check is our own heuristic (word overlap with the CKAN organization title), not a rule of DCAT-AP HVD:
it must stay visible as an advisory but never flag a dataset (e.g. 'HNMS' for 'Εθνική Μετεωρολογική Υπηρεσία')."""
import app as appmod


def _row(**kw):
    base = {"legal_citation_issue": False, "no_api_access": False, "license_status": "open", "conforms": True,
            "publisher_mismatch": False, "violation_count": 0}
    base.update(kw)
    return base


def test_publisher_mismatch_alone_does_not_flag_a_dataset():
    rows = appmod._hvd_finalize_datasets([_row(publisher_mismatch=True)])
    assert rows[0]["flagged"] is False


def test_a_real_issue_still_flags_it():
    rows = appmod._hvd_finalize_datasets([_row(publisher_mismatch=True, no_api_access=True)])
    assert rows[0]["flagged"] is True
