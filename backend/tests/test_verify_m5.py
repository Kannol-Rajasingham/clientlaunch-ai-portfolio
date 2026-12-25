import json
from argparse import Namespace
from hashlib import sha256
from unittest.mock import Mock
from uuid import uuid4

import httpx
import pytest

from backend.scripts import verify_m5 as verifier


def source_receipt():
    m4 = verifier.m4
    return dict(target=m4.TARGET, head=m4.LEGACY_HEAD, resume_head=verifier.M4_RESUME,
                phase="exercising", step=m4.PLANNING_STEP, **verifier.M4_DEBIT,
                retrieval_evaluation=dict(observed_hits=8, observed_answerable=8, full_score="inconclusive"),
                retrieval_rankings={str(number): [] for number in range(9, 19)})


def provider_request(model, operation, body):
    return httpx.Request("POST", f"https://generativelanguage.googleapis.com/v1beta/models/{model}:{operation}",
                         json=body)


def generate(budget, cap):
    budget.reserve(provider_request(verifier.m4.MODEL, "generateContent", {"generationConfig": {"maxOutputTokens": cap}}))


def embed(budget):
    budget.reserve(provider_request(verifier.m4.EMBEDDING_MODEL, "embedContent", {"outputDimensionality": 768}))


def test_planning_budget_keeps_prior_reservations_and_rejects_retry(tmp_path):
    path = tmp_path / "state.json"
    receipt = {}
    budget = verifier._budget(path, receipt, 0, planning=True)
    generate(budget, 800)
    for _ in range(3):
        embed(budget)
    with pytest.raises(verifier.m4.ManagerError, match="Embedding request"):
        embed(budget)
    generate(budget, 4200)
    with pytest.raises(verifier.m4.ManagerError, match="Planning request"):
        generate(budget, 4200)
    assert json.loads(path.read_bytes())["m4_budget"] == dict(
        embedding_requests=30, embedding_texts=38, planning_requests=4, output_ceiling=10000,
    )


def test_allocation_budget_is_separate_and_denies_embeddings(tmp_path):
    path = tmp_path / "state.json"
    budget = verifier._budget(path, {"m4_budget": verifier.M4_DEBIT}, 0, planning=False)
    with pytest.raises(verifier.m4.ManagerError, match="Embedding request"):
        embed(budget)
    for cap in (800, 800, 2200):
        generate(budget, cap)
    with pytest.raises(verifier.m4.ManagerError, match="Planning request"):
        generate(budget, 800)
    assert json.loads(path.read_bytes()) == dict(m4_budget=verifier.M4_DEBIT, m5_budget=dict(
        embedding_requests=0, embedding_texts=0, planning_requests=3, output_ceiling=3800,
    ))


@pytest.mark.parametrize("phase, flags", [
    ("plan", []), ("allocate", ["--provider-approved", "--confirm-free-tier"]), ("apply", []),
    ("approve", []), ("postflight", ["--apply-approved"]), ("inspect", ["--provider-approved"]),
])
def test_action_flags_stop_before_connections(monkeypatch, phase, flags):
    checkout = Mock()
    monkeypatch.setattr(verifier, "_reviewed_head", checkout)
    with pytest.raises(SystemExit) as exc:
        verifier.main(["--target", verifier.m4.TARGET, "--phase", phase, "--confirm-live", "--confirm-pinned-ci", *flags])
    assert exc.value.code == 2
    checkout.assert_not_called()


def receipts(tmp_path, phase):
    source, atlas, combined = [tmp_path / file for file in ("m4.json", "atlas.json", "m5.json")]
    source.write_text(json.dumps(source_receipt()))
    atlas.write_text(json.dumps(dict(target=verifier.m4.TARGET, pending=None,
                                     recovery_state=["failed", "contract", "extraction_attempts_exhausted"])))
    combined.write_text(json.dumps(dict(head="reviewed", target=verifier.m4.TARGET,
                                        source_sha256=sha256(source.read_bytes()).hexdigest(), phase=phase,
                                        proposal_id=str(uuid4()))))
    return source, atlas, combined


@pytest.mark.parametrize("phase, pending", [("plan", "planning_pending"), ("apply", "applying"),
                                             ("allocate", "allocation_pending"), ("approve", "approval_pending")])
def test_pending_phase_cannot_replay(monkeypatch, tmp_path, phase, pending):
    paths = receipts(tmp_path, pending)
    original = [path.read_bytes() for path in paths]
    db = Mock()
    db.execute.return_value.fetchone.return_value = (True,)
    monkeypatch.setattr(verifier.m4.bootstrap, "private_env", lambda: b"original")
    with pytest.raises(verifier.m4.ManagerError, match="already started"):
        verifier._run(Namespace(phase=phase, target=verifier.m4.TARGET), db, None, "reviewed", paths, b"original")
    assert db.execute.call_count == 1
    assert [path.read_bytes() for path in paths] == original


def test_exact_proposal_is_required_before_approval(monkeypatch, tmp_path):
    paths = receipts(tmp_path, "staffed")
    db = Mock()
    db.execute.return_value.fetchone.return_value = (True,)
    monkeypatch.setattr(verifier.m4.bootstrap, "private_env", lambda: b"original")
    with pytest.raises(verifier.m4.ManagerError, match="supplied proposal"):
        verifier._run(Namespace(phase="approve", target=verifier.m4.TARGET, proposal=uuid4()),
                      db, None, "reviewed", paths, b"original")
    assert db.execute.call_count == 1


def test_migration_postflight_rejects_table_wide_employee_update(monkeypatch):
    db = Mock()
    db.execute.return_value.fetchall.return_value = [(True, "true")]
    monkeypatch.setattr(verifier.m4, "_grants", lambda *_: [
        ["SELECT", "", verifier.m4.bootstrap.RUNTIME, False],
        ["UPDATE", "", verifier.m4.bootstrap.RUNTIME, False],
    ])
    with pytest.raises(verifier.m4.ManagerError, match="employee grants"):
        verifier._migration_grants(db, migrated=True)
    assert db.execute.call_count == 1
