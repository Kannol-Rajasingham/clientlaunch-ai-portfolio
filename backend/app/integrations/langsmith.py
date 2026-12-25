from collections.abc import Callable
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any, Iterator
from uuid import UUID, uuid4

from langsmith import Client
from langsmith.run_helpers import tracing_context
from requests.adapters import Retry

from app.core.config import Settings

Payload = dict[str, Any]
PrivacyFilter = Callable[[Payload], Payload]
SANITIZED_ERROR = "Operation failed (details suppressed)."


class LangSmithConfigurationError(ValueError):
    """Tracing was explicitly requested without the necessary configuration."""


def create_langsmith_client(
    settings: Settings, *, synthetic_filter: PrivacyFilter | None = None
) -> Client | None:
    if not settings.langsmith_tracing:
        return None
    key = settings.langsmith_api_key
    if key is None or not key.get_secret_value().strip():
        raise LangSmithConfigurationError("Set CLIENTLAUNCH_LANGSMITH_API_KEY in the root .env.")
    return Client(
        api_url="https://api.smith.langchain.com",
        api_key=key.get_secret_value().strip(),
        timeout_ms=(3000, 5000),
        retry_config=Retry(total=0),
        auto_batch_tracing=False,
        tracing_sampling_rate=1.0,
        tracing_mode="langsmith",
        omit_traced_runtime_info=True,
        hide_inputs=synthetic_filter or True,
        hide_outputs=synthetic_filter or True,
        hide_metadata=synthetic_filter or True,
    )


def new_run(
    name: str, run_type: str, *, parent: Payload | None = None, run_id: UUID | None = None
) -> Payload:
    run_id = run_id or uuid4()
    start = datetime.now(UTC)
    order = f"{start:%Y%m%dT%H%M%S%fZ}{run_id}"
    return {
        "id": run_id,
        "name": name,
        "run_type": run_type,
        "trace_id": parent["trace_id"] if parent else run_id,
        "parent_run_id": parent["id"] if parent else None,
        "dotted_order": f"{parent['dotted_order']}.{order}" if parent else order,
        "start_time": start,
        "inputs": {},
        "outputs": {},
        "tags": ["clientlaunch-synthetic"],
    }


@contextmanager
def record_run(runs: list[Payload], run: Payload) -> Iterator[Payload]:
    runs.append(run)
    try:
        # Existing LangChain calls stay untraced even if ambient tracing is enabled.
        with tracing_context(enabled=False, parent=False, inherit_parent_tags_and_metadata=False):
            yield run
    except Exception:
        run["error"] = SANITIZED_ERROR
        raise
    finally:
        run["end_time"] = datetime.now(UTC)


def publish_runs(client: Client | None, project: str, runs: list[Payload]) -> bool:
    """Export completed spans after work finishes. Delivery failure stays separate."""
    if client is None:
        return False
    try:
        client.batch_ingest_runs(create=[{**run, "session_name": project} for run in runs])
        client.flush(timeout=5)
    except Exception:
        return False
    return True
