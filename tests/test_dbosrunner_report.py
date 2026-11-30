"""Report execution, publication, and native retry contracts."""


import pytest
from dbos_support import retry_observed_failure
from sdk_model_support import Reply, install_inference


@pytest.mark.integration
@pytest.mark.parametrize(
    "first_reply", [Reply(""), Reply("Partial synthesis", status="length")]
)
def test_incomplete_synthesis_retries_last_response_without_repeating_roles(
    native_case, monkeypatch, first_reply
):
    case = native_case
    calls = []

    def responses(request):
        if (
            request.schema_name is None
            and "Create the complete enterprise" in request.prompt
        ):
            calls.append(1)
            if len(calls) == 1:
                return first_reply
        return None

    install_inference(monkeypatch, responses)
    run = case.create()
    failed = case.wait(
        run,
        lambda r: r["status"] == "failed"
        and r["events_complete"],
    )
    assert failed["retry_safe"] and len(calls) == 1
    assert failed["current_step"] == "generate_final_report" and not failed["report"]
    retry_observed_failure(case, run, "replace-incomplete-response", failed)
    done = case.wait(
        run,
        lambda r: r["status"] == "completed"
        and r["events_complete"],
    )
    assert len(calls) == 2 and len(case.models) == 2
    assert done["usage"]["model_calls"] == failed["usage"]["model_calls"] + 1
    assert done["completed_steps"].count("generate_final_report") == 1
