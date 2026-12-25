from uuid import uuid4

import pytest

from app.contract_analysis.review import Correction, ReviewValidationError, correct_snapshot, validate_review_snapshot
from app.contract_analysis.schemas import ExtractionCandidateV1, ManagerDateEvidence, ManagerInputsV1, TrustedSourceV1
from app.contract_analysis.validation import validate_candidate
from app.pdf_parser import parse_pdf
from backend.scripts.synthetic_sows import synthetic_sows
from backend.tests.contract_analysis_labels import OBJECTIVE, SCOPE, add_fact, cite, empty_candidate, labelled_candidate
from backend.tests.test_pdf_parser import synthetic_pdf


@pytest.fixture(scope="module", params=[1, 2])
def source_and_snapshot(request):
    version = request.param
    source = TrustedSourceV1(uuid4(), parse_pdf(synthetic_sows()[version - 1]),
                             ManagerInputsV1(client_name="Acme Logistics"))
    return source, validate_candidate(source, ExtractionCandidateV1.model_validate(labelled_candidate(version)))


def test_source_edit_preserves_item_ids_and_exact_offsets(source_and_snapshot):
    source, previous = source_and_snapshot
    objective = next(fact for fact in previous.facts.facts if fact.kind == "objectives")
    changes = Correction.model_validate({"facts": [{
        "item_id": objective.id, "kind": "objectives", "value": "forecast weekly package demand",
        "quotation": {"page": 1, "text": OBJECTIVE},
    }]})
    result = correct_snapshot(source, previous, changes, uuid4(), uuid4())
    revised = next(fact for fact in result.facts.facts if fact.id == objective.id)
    evidence = next(span for span in result.evidence.spans if span.id == revised.evidence_ids[0])
    assert revised.value == "forecast weekly package demand" and objective.value == OBJECTIVE
    assert source.parsed.pages[0].text[evidence.start:evidence.end] == OBJECTIVE
    assert result.evidence.sha256 == previous.evidence.sha256
    assert result.evidence.sow_version_id == previous.evidence.sow_version_id
    assert [fact.id for fact in result.facts.facts] == [fact.id for fact in previous.facts.facts]
    validate_review_snapshot(source, result)


def test_manager_date_is_separately_attributed_and_retained(source_and_snapshot):
    source, previous = source_and_snapshot
    first_id, first_actor = uuid4(), uuid4()
    first = correct_snapshot(source, previous, Correction.model_validate({
        "manager_dates": {"commencement": "2027-01-04"},
    }), first_id, first_actor)
    latest = correct_snapshot(source, first, Correction.model_validate({
        "manager_dates": {"deadline": "2027-03-15"},
    }), uuid4(), uuid4())
    attributed = {span.field: span for span in latest.evidence.spans if isinstance(span, ManagerDateEvidence)}
    assert attributed["commencement"].revision_id == first_id
    assert attributed["commencement"].recorded_by == first_actor
    assert attributed["commencement"].quotation == "2027-01-04"
    assert "deadline" in attributed
    assert len(previous.evidence.spans) + 2 == len(latest.evidence.spans)
    assert all(not set(fact.evidence_ids) & {span.id for span in attributed.values()} for fact in latest.facts.facts)
    validate_review_snapshot(source, latest)


@pytest.mark.parametrize(("value", "quotation", "error"), [
    ("forecasts tomorrow", OBJECTIVE, "invalid_evidence"),
    (OBJECTIVE, "Fabricated objective.", "invalid_evidence"),
])
def test_rejects_fabricated_source_evidence(source_and_snapshot, value, quotation, error):
    source, previous = source_and_snapshot
    changes = Correction.model_validate({"facts": [{
        "kind": "objectives", "value": value, "quotation": {"page": 1, "text": quotation},
    }]})
    with pytest.raises(ReviewValidationError, match=error):
        correct_snapshot(source, previous, changes, uuid4(), uuid4())


def test_missing_facts_and_gates_are_rebuilt(source_and_snapshot):
    source, _ = source_and_snapshot
    previous = validate_candidate(source, ExtractionCandidateV1.model_validate(empty_candidate()))
    changes = Correction.model_validate({"facts": [
        {"kind": "objectives", "value": OBJECTIVE, "quotation": {"page": 1, "text": OBJECTIVE}},
        {"kind": "scope_inclusions", "value": SCOPE, "quotation": {"page": 1, "text": SCOPE}},
    ]})
    latest = correct_snapshot(source, previous, changes, uuid4(), uuid4())
    assert previous.facts.gates.planning_blocked and not latest.facts.gates.planning_blocked
    assert latest.facts.gates.scheduling_blocked and latest.facts.gates.approval_blocked
    assert {item.id for item in latest.facts.facts} == {"F001", "F002"}
    validate_review_snapshot(source, latest)


def test_confirmation_rejects_corrupt_derived_gates(source_and_snapshot):
    source, previous = source_and_snapshot
    changed = previous.model_copy(deep=True)
    changed.facts.gates.planning_blocked = not changed.facts.gates.planning_blocked
    with pytest.raises(ReviewValidationError, match="invalid_snapshot"):
        validate_review_snapshot(source, changed)


def test_correction_does_not_reassign_an_obligation_to_unrelated_evidence(source_and_snapshot):
    source, previous = source_and_snapshot
    existing = next(fact for fact in previous.facts.facts if fact.kind == "objectives")
    changes = Correction.model_validate({"facts": [{
        "item_id": existing.id, "kind": "objectives", "value": SCOPE, "quotation": {"page": 1, "text": SCOPE},
    }]})
    with pytest.raises(ReviewValidationError, match="ambiguous_fact_edit"):
        correct_snapshot(source, previous, changes, uuid4(), uuid4())


def test_narrowed_quote_does_not_drop_a_known_planning_blocker():
    clause = "Nexora must deploy the dashboard once the hosting prerequisites are confirmed. Hosting prerequisites TBD."
    source = TrustedSourceV1(uuid4(), parse_pdf(synthetic_pdf(f"{OBJECTIVE} {clause}")))
    candidate = empty_candidate()
    add_fact(candidate, "objective", "objectives", OBJECTIVE, [cite(candidate, 1, OBJECTIVE)])
    add_fact(candidate, "scope", "requirements", clause, [cite(candidate, 1, clause)], modality="required")
    candidate["gaps"].append({"kind": "scope_prerequisite", "item": "scope"})
    previous = validate_candidate(source, ExtractionCandidateV1.model_validate(candidate))
    assert previous.facts.gates.planning_blocked
    changes = Correction.model_validate({"facts": [{
        "item_id": "R001", "kind": "requirements", "modality": "required",
        "value": "Nexora must deploy the dashboard", "quotation": {"page": 1, "text": clause},
    }]})
    with pytest.raises(ReviewValidationError, match="unresolved_contract_issue"):
        correct_snapshot(source, previous, changes, uuid4(), uuid4())


def test_enclosing_quote_cannot_reassign_an_existing_objective():
    other_clause = "The provider will produce a security report."
    page = f"{OBJECTIVE} {other_clause}"
    source = TrustedSourceV1(uuid4(), parse_pdf(synthetic_pdf(page)))
    candidate = empty_candidate()
    add_fact(candidate, "objective", "objectives", OBJECTIVE, [cite(candidate, 1, OBJECTIVE)])
    previous = validate_candidate(source, ExtractionCandidateV1.model_validate(candidate))
    changes = Correction.model_validate({"facts": [{
        "item_id": "F001", "kind": "objectives", "value": other_clause,
        "quotation": {"page": 1, "text": page},
    }]})
    with pytest.raises(ReviewValidationError, match="ambiguous_fact_edit"):
        correct_snapshot(source, previous, changes, uuid4(), uuid4())


def test_enclosing_quote_cannot_use_an_unrelated_client_mention():
    client_clause = "The client is Atlas Logistics."
    page = f"{client_clause} Acme Logistics is a reference customer."
    source = TrustedSourceV1(uuid4(), parse_pdf(synthetic_pdf(page)), ManagerInputsV1(client_name="Acme Logistics"))
    candidate = empty_candidate()
    candidate["identity"]["client_name"] = {
        "state": "stated", "value": "Atlas Logistics", "alternatives": [],
        "quotes": [cite(candidate, 1, client_clause)],
    }
    previous = validate_candidate(source, ExtractionCandidateV1.model_validate(candidate))
    assert any(issue.code == "client_identity_conflict" for issue in previous.facts.contradictions)
    changes = Correction.model_validate({"identity": [{
        "field": "client_name", "value": "Acme Logistics", "quotation": {"page": 1, "text": page},
    }]})
    with pytest.raises(ReviewValidationError, match="ambiguous_fact_edit"):
        correct_snapshot(source, previous, changes, uuid4(), uuid4())


def test_narrowed_requirement_cannot_drop_a_second_commitment(source_and_snapshot):
    source, previous = source_and_snapshot
    requirement = next(fact for fact in previous.facts.facts if fact.kind == "requirements" and fact.value == SCOPE)
    changes = Correction.model_validate({"facts": [{
        "item_id": requirement.id, "kind": "requirements", "modality": "required",
        "value": "Nexora will audit shipment history", "quotation": {"page": 1, "text": SCOPE},
    }]})
    with pytest.raises(ReviewValidationError, match="unresolved_contract_issue"):
        correct_snapshot(source, previous, changes, uuid4(), uuid4())
