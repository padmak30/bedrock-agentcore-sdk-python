# Shared tests

Tests that every SDK must pass, written once as data. The behaviour they check is defined in [`../spec/`](../spec/):

- `spec/<area>/*.md`: the rules, as numbered decisions (`V-01`, …), each with a status. Start with `spec/<area>/README.md`.
- `spec/<area>/data.json`: the values the rules refer to (limits, queries, operation lists, waiter statuses, error kinds, defaults). The test generators read it.

```
spec/evaluation/
├── README.md            # scope, layers, conventions, decision format
├── types.md             # types, error kinds, dependency interfaces
├── core.md              # pure functions
├── workflows.md         # loops, waits and calls over the dependency interfaces
├── api.md               # public classes, pass-through operations, region, endpoints, user agent, TS packaging
├── data.json            # values
└── simulator-prompt.j2  # the simulated actor's built-in prompt (Python only)
conformance/
├── check_spec.py                    # checks that a spec and its tests agree (runs in CI)
├── evaluation/
│   ├── *.vectors.json               #   the tests, one file per suite (see below)
│   ├── check.py                     #   compares an SDK's results with the tests (standard library only)
│   └── tools/                       #   generators, fakes for AWS and the clock, OpenTelemetry fixtures
└── runners/                         # one runner per SDK and area; it feeds the tests to that SDK's public API
    ├── python/evaluation.py
    └── ts/evaluation.ts             #   to be written with the TypeScript implementation
```

Every test lists the decisions it checks in `decisions`, and every decision ends with a `**Tests:**` line naming its tests. `python3 conformance/check_spec.py evaluation` fails if:
- a test has no decision, or names one that doesn't exist;
- a decision has no status, or no tests (unless it says `none (<reason>)`);
- a `**Tests:**` line is out of date;
- a test has an unknown `langs` value;
- a decision that applies to every SDK has only Python tests.

`--fix-tests` rewrites the `**Tests:**` lines.

## Evaluation

| Suite | Tests (all / TypeScript) | What it checks | Spec |
|---|---|---|---|
| `adot` | 28 / 28 | Converting agent traces (Strands spans) to ADOT documents | core 1 |
| `client` | 65 / 63 | `EvaluationClient.run`; every pass-through operation of the three clients | core 2, workflows 1, api |
| `wait` | 24 / 22 | The "…AndWait" helpers of all three clients | workflows 3 |
| `code_evaluator` | 12 / 11 | The code-based evaluator's Lambda contract | core 4 |
| `runner` | 16 / 16 | The on-demand dataset runner | workflows 6 |
| `collector` | 10 / 10 | Collecting spans from CloudWatch Logs | workflows 2 |
| `dataset` | 20 / 20 | Dataset files and datasets from the dataset service | core 3, workflows 4 |
| `scenario` | 19 / 3 | Predefined scenarios; simulation (Python only); V-68 rejection (TS and Rust only) | workflows 5, 8 |
| `batch` | 30 / 29 | The batch evaluation runner | core 5, workflows 7 |
| **Total** | **224 / 202** | | |

Run against the Python SDK, from `python-sdk/`:

```bash
uv run python ../conformance/runners/python/evaluation.py > /tmp/evaluation-results.json
python3 ../conformance/evaluation/check.py "Python SDK" /tmp/evaluation-results.json --lang python
```

## SDK status

The spec says what every SDK must do; this section says where each SDK is today. A failing test marks a place where that SDK differs from the spec. Fix it in the SDK, not in the test.

| SDK | Result |
|---|---|
| Python | 181 of 221 pass |
| TypeScript | no Evaluation support yet; target 202 of 202 |
| Rust | no Evaluation support yet |

Simulation (simulated scenarios, the actor, its prompt) is Python only. Those tests have `"langs": ["python"]`. TypeScript and Rust instead get V-68's tests (`"langs": ["ts", "rust"]`), which expect `Unsupported`.

Python's 40 failures:

| Tests | Decision | Python today |
|---|---|---|
| C15 | V-11 | A failed evaluator lookup silently falls back to the SESSION level, and the fallback is cached |
| C19, C38 | V-23 | The allow-list has the typo `list_dataset_generation`, so `list_dataset_generations` can't be called |
| W02, W15, W17 | V-16 | Waiters read the reason from `statusReasons`, which neither `GetEvaluator` nor `GetDataset` returns, so the reason is always "Unknown" |
| W05, W21 | V-16 | The reason is only in the message text (`"['quota']"`), not available as the field's value |
| W06 | V-16 | A multi-status timeout message prints a Python set (`{'ACTIVE'}`), not the JSON list the spec requires |
| W22 | V-16 | Online evaluation config waiters don't treat `ERROR` as a failure |
| W23, W24 | V-16 | Batch evaluation and recommendation waiters don't treat `DELETING` as a failure |
| E01 to E05, E09, E11, E12 | V-20 | Lambda responses include unset fields as `null` (`model_dump()`) |
| R09 | V-25 | The on-demand runner looks up levels and calls `Evaluate` with no spans when a scenario's collector returns none |
| R16 | V-69 | A negative `evaluationDelaySeconds` isn't rejected |
| K08 | V-39 | The session id goes into the CloudWatch query unescaped |
| K10 | V-37 | `Cancelled` and `Timeout` query statuses keep being polled until attempts run out |
| D19 | V-42 | A key repeated with a different value keeps the last value (`json.loads`) instead of being `InvalidDataset` |
| D10, D16, D17, D18 | V-42 | A missing `scenario_id`, a missing `scenarios` key, `turns: null` and a turn without `input` raise `KeyError` or `TypeError` |
| S07, S18 | V-57 | The scenario executor prints lists, numbers, booleans and `null` with `str()` |
| B02 | V-57 | The batch runner writes structured inputs with `json.dumps` defaults (spaces after separators, `\u` escapes) |
| S16, S17 | V-51 | A custom actor prompt gets `actor_goal` instead of `goal`, printed as a Python dict |
| B07 | V-55 | The online-evaluation source sends `sessionFilterConfig`; the service model's member is `timeRange`, so boto3's parameter validation rejects the request |
| B08 | V-58 | Batch sessions and failures are listed in completion order |
| B22 | V-62 | Later `GetLogEvents` pages are sent without `startFromHead: true`, which the logs API requires with `nextForwardToken` |
| B25 | V-60 | A poll response without `createdAt` raises `KeyError` |
| B27 | V-60 | A start response without `batchEvaluationId` raises `KeyError`, which surfaces as `NotFound` |
| B28 | V-61 | A `pollingIntervalSeconds` below 1 is accepted |

Python also differs from rules no shared test can check:
- **V-65:** most clients ignore the endpoint variables.
- **V-12:** any level the service returns is cached, including one not in `constants.levels`.
- **V-66:** dependencies can't be injected, so the Python runner patches module internals.
- **V-04:** if event parsing fails after the span document is built, Python keeps the span document.

Decisions with status `question` (V-06, V-07, V-08, V-19) record the current behaviour while the service team answers. Their tests may change when it does.

## Writing a runner

A runner reads every `evaluation/<suite>.vectors.json`, skips tests whose `langs` list doesn't include its language, and drives the SDK's **public API** with the fakes below, passed through the dependency parameters of V-66. It writes one JSON file: `{"<suite>": [{"id": "<test id>", "actual": <output>}, ...], ...}`.

Rules for runners:
- Every value in `actual` comes from the SDK or from what the fakes recorded. A runner never builds a result itself; for example, it doesn't write `"calls": []` when a call fails.
- Errors are mapped from the SDK's error kinds (V-64), never from message text.
- Fakes record operations they weren't given in `unexpected`; the runner adds a non-empty `unexpected` list to `actual`, and `check.py` fails the test.

The Python runner predates V-66 and breaks these rules in places:
- it patches module internals;
- it builds `InvalidConfig` results for configs Python rejects at construction;
- it maps some errors by message text;
- it re-cases batch results.

Don't copy these shortcuts.

### Inputs, per suite

All test values are JSON; integers above 2^53 occur (`u64Fields` in `data.json`) and must be read exactly (see "TypeScript runner"). Fixture values only have the right shape for the code under test; many aren't valid service requests (ids, ARNs and names are short placeholders).

| Suite | Fields | Meaning |
|---|---|---|
| `adot` | `input` | `Span[]` exactly as types.md 1 defines it; call `convertStrandsToAdot(input)` |
| `client` | `method` | `"run"` or `"passthrough"` |
| | `client` | `EvaluationClient` (default), `DatasetClient` or `RecommendationClient` |
| | `args` | `run`'s arguments, or the pass-through operation's parameters |
| | `op` | the operation, for `passthrough` |
| | `pyArgs` | Python-only keyword arguments; other runners ignore them |
| | `collectedSpans` | what the fake `SpanCollector` returns |
| | `levels`, `evaluateErrors`, `evaluateMode`, `responses` | fake service setup (Fakes) |
| `wait` | `client`, `method` | the waiter, by its `data.json` name (`createEvaluatorAndWait`) |
| | `args` | the start operation's parameters |
| | `waitConfig` | `{maxWait, pollInterval}` |
| | `responses` | fake service setup |
| `code_evaluator` | `event` | the Lambda event |
| | `returns` | what the evaluator function returns: `{"output": <EvaluatorOutput fields>}`, or `{"raw": <value>}` for a value that isn't an output (Python only) |
| `runner` | `dataset` | `{scenarios: [...]}`, neutral form with `type` |
| | `evaluatorIds`, `evaluationDelaySeconds`, `maxConcurrentScenarios` | the `EvaluationRunConfig` |
| | `spansByScenario` | the fake `SpanCollector` returns `spansByScenario[scenarioId]` for a session id `<scenarioId>-<uuid>` |
| | `levels`, `evaluateErrors` | fake service setup; index-keyed `evaluateErrors` appear only in single-scenario tests |
| `collector` | `args` | constructor and `collect` arguments; `startTime`/`endTime` are ISO strings to convert to `time` |
| | `responses` | fake `logs` service setup |
| `dataset` | `method` | `"file"`: write `content` to a temporary file named `dataset.<format>` (`json` or `jsonl`) and use `FileDatasetProvider`. `"service"`: `DatasetManagementServiceProvider(args.datasetId, args.versionId?)` with the fake services and the fake `HttpGetter` |
| | `responses`, `downloads` | fake setup |
| `scenario` | `kind` | `predefined` (TS: `runScenario`/`PredefinedScenarioExecutor`) or `simulated` (TS: the same entry point, which must raise `Unsupported`); `actor`, `prompt` and `promptFile` are Python only |
| | `scenario` | one scenario in neutral form with `type` |
| | `agentReplies` | the fake invoker's replies |
| `batch` | `method` | `"run"` → `runDatasetEvaluation(config, dataset, invoker)`; `"fetchEvents"` → `fetchEvaluationEvents(result)` with a `BatchEvaluationResult` whose only relevant field is `outputDataConfig` (null means unset) |
| | `config` | the `BatchEvaluationRunConfig`; `dataSource.type` is `cloudWatch` or `onlineEvaluation` |
| | `dataset` | `{scenarios: [...]}`, neutral form with `type` |
| | `responses`, `invokeDelays`, `agentReplies` | fake setup |

### Outputs: the neutral form

- **SDK objects** (results, parsed datasets, parsed Lambda events): camelCase field names as in types.md, with unset fields left out. A waiter that returns nothing gives `"result": null`; in TypeScript, turn `undefined` into `null`. A scenario has `"type": "predefined"` or `"simulated"`.
- **Service calls** (`calls`): `{"op": "<Operation>", "params": {<request, service member names>}}`, for every service, in call order.
  - Timestamps in params and results are ISO-8601 UTC strings with whole seconds and `Z` (`2026-01-01T00:00:03Z`, not `.000Z`), except CloudWatch Logs `startTime`/`endTime`, which are epoch seconds.
  - Fake responses give timestamps as these strings. The TypeScript fake converts them to `Date` before returning, and the runner converts `Date` back when writing.
- **`collector`** (client suite): what `EvaluationClient.run` passed to its `SpanCollectorFactory` and collector: `{logGroupName, maxWaitSeconds, pollIntervalSeconds, sessionId, windowSeconds}`, where `windowSeconds` = `endTime − startTime` of the `collect` call, in whole seconds.
- **`invocations`**: in the scenario suite, the list of `{payload, sessionId}` calls in order; in the runner and batch suites, a map from scenario id to the list of payloads.
- **`downloads`**: the URLs fetched, in order.
- **Generated session ids** (`<scenarioId>-<uuid4>`, lowercase v4 UUID) become tokens wherever they appear: the first distinct id for a scenario is `{session:<scenarioId>}`, and later distinct ids for the same scenario are `{session:<scenarioId>#2}`, `#3` and so on, numbered by first appearance in the output.
- **Errors**: `{"error": "<kind>"}` with a kind from `errors` in `data.json`, written `ServiceError:<Code>` for service errors. `Timeout` adds `message`. `Failed` adds `status`, and `reason` when the error carries one.
- **Sleeps**: the list of every `Clock.sleep` the SDK made, in seconds, in order.
- **Per suite**: `adot` writes the document list itself (not an object). `code_evaluator` writes `{input, response}`: the parsed event as the evaluator function saw it, and the Lambda response. The `runner` suite writes `evaluateCalls` (the `Evaluate` requests) and `result` (the `scenarioResults` list); the other suites write `calls`.
- **Serializing**: drop `undefined` members (never write `null` for them, except a waiter's `result`); dates match `^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$`.

### Comparison

`check.py` asserts only the top-level keys in `expect`. Inside them:
- maps must have exactly the expected keys;
- an expected integer matches only an integer (so a rounded float fails);
- booleans match only booleans;
- `"$any"` matches anything;
- `"$greeting"` matches any string in `scenarios.greetings`;
- a top-level `"$absent"` means the key must not be present.

In the `runner` suite, `evaluateCalls` compare as a multiset of per-session ordered lists, since scenarios run concurrently but each session's requests are ordered.

### Fakes

| Fake | Behaviour |
|---|---|
| AWS services | One fake stands in for every service (`dataPlane`, `controlPlane`, `logs`) and records each call as `{op, params}`. Behaviour by operation: (1) `GetEvaluator` for an id in `levels` returns `{evaluatorId, level}`, or raises if the entry is `{"error": code}`. (2) `Evaluate`, unless it is in `responses`, returns `{"evaluationResults": [{"evaluatorId", "targets": <traceIds, else spanIds, else "SESSION">}]}`, or `{}` when `evaluateMode` is `"empty"`; `evaluateErrors` raises by 0-based `Evaluate` call index (`"0"`) or by evaluator id. (3) Every other operation returns the next item of `responses[op]`, and the last item repeats; an item `{"error": code}` raises a `ServiceError` with that code. An operation not in `responses` raises and is recorded in `unexpected`. |
| Clock | `monotonic()` starts at 1,000,000. `sleep(s)` records `s` and advances `monotonic` by `s` without waiting. `now()`: the *k*-th wall-clock reading (from 0) is `2026-01-01T00:00:00Z` + *k* seconds, so expected times depend on the SDK reading the wall clock exactly where the spec says (README, Time; V-47). |
| Random | Real. Session ids must match `<scenarioId>-<lowercase uuid4>` to be tokenized. |
| Agent invoker | Records each call. A payload of `"FAIL"` raises an error with the message `agent failed on FAIL`. Otherwise it returns the next item of `agentReplies` (one shared sequence), or `"ok"`. It first waits `invokeDelays[scenarioId]` **real** seconds, not through the fake Clock, so completion order really differs from dataset order (B08). |
| Span collector | `collectedSpans` (client suite) or `spansByScenario` (runner suite), returned as given. |
| HTTP getter (`dataset`) | `downloads[url]` is the body, or `{"status": code}` for an HTTP error. Fetched URLs are recorded. |
| Simulated actor and LLM | Python only; see `runners/python/evaluation.py`. |

## TypeScript runner

`conformance/runners/ts/` holds the runner, written before the implementation so the SDK can't shape its own checks:
- `evaluation.ts` drives the SDK through the signatures in api.md (V-72);
- `fakes.ts` has the fakes above, as the SDK's interfaces;
- `package.json` sets `"type": "module"` and depends on `lossless-json` and `tsx`.

It imports the SDK from `ts-sdk/src/evaluation/index.ts` (override with `EVALUATION_SDK=<path>`), so run `npm install` in `ts-sdk/` too:

```bash
cd conformance/runners/ts && npm install
npx tsx evaluation.ts > /tmp/evaluation-results-ts.json
python3 ../../evaluation/check.py "TypeScript SDK" /tmp/evaluation-results-ts.json --lang ts
```

The job is done when this reports 202/202 pass. Until then, an export the SDK doesn't have yet fails only the tests that need it (`"crash"` in the result).

`npx tsx evaluation.ts --self-check` doesn't load the SDK: it writes each test's expected values as its result, which checks the runner's JSON round trip. check.py should report 202/202. `npm run typecheck` type-checks the runner.

How it works:
- **Big integers.** Test files are read with `lossless-json` and the number parser from the spec README (Integers), so unsafe `u64Fields` values arrive as `bigint`; results are written with `bigint` as plain digits.
- **Fakes.** Service errors are raised as the SDK's `EvaluationError` of kind `ServiceError` with `code` set (the `AwsCaller` contract, types.md 3). Recorded `params` are deep-copied. A call sent to the wrong `service` (V-65) is recorded in `unexpected`, so the test fails. SDK errors are mapped to output by `err.kind`.
- **Dates.** ISO strings in fake responses become `Date`; `Date` in recorded calls and results is written back as second-precision ISO.
- **Changing it.** The runner is test infrastructure: change it only together with the spec or `tools/fakes.py`, never to make an SDK pass.

## Live smoke test

The shared tests run against fakes, so they can't catch a request the real service rejects. The live smoke test sends a few real calls with the credentials in your environment:

| Step | What it checks |
|---|---|
| L1 | `EvaluationClient.run` on the spans in `evaluation/live.json`, converted with the SDK's converter and passed through an injected span collector. The real `GetEvaluator` returns a known level, and the real `Evaluate` accepts the planned request (19-digit timestamps included) and returns results with a `value` or `label` and no `errorCode` |
| L2 | `GetEvaluator` for a missing built-in evaluator raises `ServiceError` with code `ResourceNotFoundException` |

Run it:

```bash
cd python-sdk && AWS_REGION=us-west-2 uv run python ../conformance/runners/python/live.py
cd conformance/runners/ts && AWS_REGION=us-west-2 npx tsx live.ts    # needs EvaluationClient (TS issue 3)
```

Each prints one PASS or FAIL line per step and exits non-zero on a failure.

The fixture is a full Strands agent trace (agent, cycle, chat, tool, chat). The service rejects spans with no agent-invocation span (`ValidationException: Provided input has no spans to evaluate`), which a chat and tool span alone don't satisfy.

Rules:
- **Opt-in only.** It never runs in CI or in the shared-test runners, and it doesn't need the factory.
- **No resources.** It reads one built-in evaluator and makes one `Evaluate` call, which runs one model-based evaluation. It creates, changes and deletes nothing.
- **Least privilege.** The caller needs only `bedrock-agentcore:GetEvaluator` and `bedrock-agentcore:Evaluate`; check the action names in the Service Authorization Reference.
- **No secrets in output.** Credentials come from the standard AWS chain. The runners print ids, levels, scores and error codes, never credentials or the evaluator's explanation text.
- **When to run it:** after a change to an SDK's AWS wiring, request building or service-error mapping, and before merging an SDK's Evaluation work into `main`. Paste the summary line in the PR.


- Don't edit a test to make an SDK pass. Change the spec first, with a decision, then the test.
- To change behaviour:
  1. Edit the decision in `spec/<area>/*.md`, and the value in `spec/<area>/data.json` if it changes.
  2. Regenerate the tests with `tools/build_*_vectors.py` from `python-sdk/`.
  3. Run `check_spec.py --fix-tests`.
  4. Run each SDK's runner.
- Expected values are written by hand from the spec, with two exceptions:
  - the `adot` suite's, which were recorded from the Python SDK and reviewed against core.md section 1;
  - the built-in prompt text, which is the spec's own template file.
