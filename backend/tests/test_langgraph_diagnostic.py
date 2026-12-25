import sys
from collections import Counter
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock
from uuid import UUID

import pytest
from langgraph.checkpoint.memory import InMemorySaver

from app.core.config import Settings
from backend.scripts import langgraph_diagnostic as diagnostic
from backend.scripts.langgraph_workflow import DiagnosticFailure, build_graph

RUN_ID = UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")


@pytest.fixture(autouse=True)
def disable_tracing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LANGSMITH_TRACING", "false")
    monkeypatch.setenv("LANGCHAIN_TRACING_V2", "false")


def test_diagnostic_routes_and_replays_with_a_fresh_graph(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    saver = InMemorySaver()
    contexts: list[str] = []
    settings = Settings(_env_file=None)

    @contextmanager
    def open_saver(_settings: Settings):
        contexts.append("open")
        try:
            yield saver
        finally:
            contexts.append("close")

    def fake_child(argv: list[str], *, check: bool, timeout: int):
        assert contexts == ["open", "close"]
        assert argv == [
            sys.executable, "-m", "backend.scripts.langgraph_diagnostic",
            "--confirm-free-tier", "--resume-run", RUN_ID.hex,
        ]
        assert check is False and timeout == 90
        diagnostic.resume_threads(settings, UUID(argv[-1]))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(diagnostic, "open_postgres_checkpointer", open_saver)
    monkeypatch.setattr(diagnostic, "uuid4", lambda: RUN_ID)
    monkeypatch.setattr(diagnostic.subprocess, "run", fake_child)
    unrelated = diagnostic.thread_config(UUID(int=1), "approved")
    build_graph(saver, Counter(), {}).invoke(
        diagnostic.workflow_input(UUID(int=1), "approved"), unrelated, durability="sync"
    )

    diagnostic.run_diagnostic(settings)

    assert contexts == ["open", "close"] * 3
    assert saver.get_tuple(unrelated) is not None
    for case in diagnostic.CASES:
        assert saver.get_tuple(diagnostic.thread_config(RUN_ID, case)) is None
    output = capsys.readouterr().out
    assert "Rejection executed zero times" in output
    assert "proposal zero times" in output
    assert "still had one receipt" in output
    assert "removed checkpoints for 2 diagnostic threads" in output


def test_invalid_and_missing_threads_do_not_run_nodes() -> None:
    saver = InMemorySaver()
    calls: Counter[str] = Counter()
    graph = build_graph(saver, calls, {})
    config = diagnostic.thread_config(RUN_ID, "approved")
    with pytest.raises(DiagnosticFailure, match="not waiting"):
        diagnostic.resume_workflow(graph, config, "approve")
    assert saver.get_tuple(config) is None
    assert not calls

    graph.invoke(diagnostic.workflow_input(RUN_ID, "approved"), config, durability="sync")
    before = diagnostic.verify_pending(graph, RUN_ID, "approved")
    for value in (None, False, 1, "APPROVE", ["approve"]):
        with pytest.raises(DiagnosticFailure, match="must be exactly"):
            diagnostic.resume_workflow(graph, config, value)
    assert diagnostic.verify_pending(graph, RUN_ID, "approved") == before
    assert calls == {"analyze": 1, "propose": 1, "approval": 1}
    diagnostic.resume_workflow(graph, config, "approve")
    with pytest.raises(DiagnosticFailure, match="not waiting"):
        diagnostic.resume_workflow(graph, config, "approve")
    assert calls["execute"] == 1


def test_child_failure_still_cleans_owned_threads(monkeypatch: pytest.MonkeyPatch) -> None:
    saver = InMemorySaver()

    @contextmanager
    def open_saver(_settings: Settings):
        yield saver

    monkeypatch.setattr(diagnostic, "open_postgres_checkpointer", open_saver)
    monkeypatch.setattr(diagnostic, "uuid4", lambda: RUN_ID)
    monkeypatch.setattr(diagnostic.subprocess, "run", Mock(return_value=SimpleNamespace(returncode=1)))
    with pytest.raises(DiagnosticFailure, match="resume process failed"):
        diagnostic.run_diagnostic(Settings(_env_file=None))
    assert list(saver.list(None)) == []


def test_cleanup_reports_failure_and_attempts_both_threads(monkeypatch: pytest.MonkeyPatch) -> None:
    factory = MagicMock()
    saver = factory.return_value.__enter__.return_value
    saver.get_tuple.return_value = None
    saver.delete_thread.side_effect = [RuntimeError("synthetic-secret-detail"), None]
    monkeypatch.setattr(diagnostic, "open_postgres_checkpointer", factory)
    configs = [diagnostic.thread_config(RUN_ID, case) for case in diagnostic.CASES]
    with pytest.raises(DiagnosticFailure, match="cleanup unconfirmed") as error:
        diagnostic.cleanup(Settings(_env_file=None), configs)
    assert saver.delete_thread.call_count == 2
    assert "synthetic-secret-detail" not in str(error.value)


def test_cli_confirmation_precedes_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = Mock()
    monkeypatch.setattr(diagnostic, "Settings", settings)
    monkeypatch.setattr(sys, "argv", ["langgraph_diagnostic", "--setup"])
    with pytest.raises(SystemExit) as error:
        diagnostic.main()
    assert error.value.code == 2
    settings.assert_not_called()
