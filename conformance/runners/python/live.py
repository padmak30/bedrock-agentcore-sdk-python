"""Live smoke test for the Python SDK's Evaluation module (conformance/README.md, "Live smoke test").

Opt-in, against the real service, with the AWS credentials in your environment. It creates no AWS resources: it reads
one built-in evaluator and makes one `Evaluate` call. It prints only pass/fail lines, ids, levels and scores, never
credentials or the evaluator's explanation text.

Run from python-sdk/:  AWS_REGION=us-west-2 uv run python ../conformance/runners/python/live.py
"""
import json, pathlib, sys, time, uuid
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).parents[2] / "evaluation" / "tools"))
from otel_fixture import neutral_to_readable  # noqa: E402

from botocore.exceptions import ClientError  # noqa: E402
import bedrock_agentcore.evaluation.client as client_mod  # noqa: E402
from bedrock_agentcore.evaluation import EvaluationClient  # noqa: E402
from bedrock_agentcore.evaluation.span_to_adot_serializer import convert_strands_to_adot  # noqa: E402

LIVE = json.loads((pathlib.Path(__file__).parents[2] / "evaluation" / "live.json").read_text())
LEVELS = json.loads((pathlib.Path(__file__).parents[3] / "spec" / "evaluation" / "data.json").read_text())["constants"]["levels"]


def fixture_spans(session_id):
    """The fixture spans with this run's session id, shifted so the earliest start is 10 seconds ago."""
    spans = json.loads(json.dumps(LIVE["spans"]).replace("$sessionId", session_id))
    shift = time.time_ns() - 10_000_000_000 - min(s["startTimeUnixNano"] for s in spans)
    for s in spans:
        s["startTimeUnixNano"] += shift
        s["endTimeUnixNano"] += shift
    return spans


def l1_run(client, results):
    session_id = f"live-smoke-{uuid.uuid4()}"
    docs = json.loads(json.dumps(convert_strands_to_adot([neutral_to_readable(s) for s in fixture_spans(session_id)])))

    class Collector:  # the injected span collector (V-66): the converted fixture instead of CloudWatch
        def __init__(self, *_, **__):
            pass

        def collect(self, *_, **__):
            return docs

    with mock.patch.object(client_mod, "CloudWatchAgentSpanCollector", Collector):
        # The pass-through call, not get_evaluator_level: Python's falls back to SESSION on errors (conformance README, C15).
        level = client.get_evaluator(evaluatorId=LIVE["evaluatorId"]).get("level")
        out = client.run(evaluator_ids=[LIVE["evaluatorId"]], session_id=session_id, agent_id=LIVE["agentId"])
    problems = [] if level in LEVELS else [f"level {level!r} not in {LEVELS}"]
    if not out:
        problems.append("no evaluation results")
    for r in out:
        if r.get("evaluatorId") != LIVE["evaluatorId"]:
            problems.append(f"evaluatorId {r.get('evaluatorId')!r}")
        if r.get("errorCode"):
            problems.append(f"errorCode {r['errorCode']}: {r.get('errorMessage', '')[:200]}")
        elif "value" not in r and "label" not in r:
            problems.append("result has neither value nor label")
    scores = [{k: r[k] for k in ("value", "label") if k in r} for r in out]
    results.append(("L1", "run: GetEvaluator, planning, Evaluate", problems, f"level={level} results={scores}"))


def l2_service_error(client, results):
    try:
        client.get_evaluator(evaluatorId=LIVE["missingEvaluatorId"])
        problems, detail = ["GetEvaluator for a missing evaluator succeeded"], ""
    except ClientError as e:
        code = e.response["Error"]["Code"]
        problems = [] if code == "ResourceNotFoundException" else [f"code {code}"]
        detail = f"ServiceError:{code}"
    results.append(("L2", "a real service error maps to ServiceError with its code", problems, detail))


def main():
    client = EvaluationClient()
    results = []
    for step in (l1_run, l2_service_error):
        try:
            step(client, results)
        except Exception as e:  # report and continue; the message carries no credentials
            results.append((step.__name__, "raised", [f"{type(e).__name__}: {str(e)[:300]}"], ""))
    for sid, what, problems, detail in results:
        print(f"{sid} {'PASS' if not problems else 'FAIL'}  {what}  {detail}")
        for p in problems:
            print(f"     {p}")
    passed = sum(1 for r in results if not r[2])
    print(f"Python SDK live: {passed}/{len(results)} pass (region {client.region_name})")
    sys.exit(0 if passed == len(results) else 1)


main()
