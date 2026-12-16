# AgentCore Evaluation

Score an agent's sessions with [Amazon Bedrock AgentCore Evaluations](https://docs.aws.amazon.com/bedrock-agentcore/):
evaluate one session on demand, run a dataset of scenarios against your agent, or hand the sessions to the service as
one batch evaluation. The module is exported as the `evaluation` namespace and the `bedrock-agentcore/evaluation`
subpath.

```typescript
import { BatchEvaluationRunner, EvaluationClient, FileDatasetProvider } from 'bedrock-agentcore/evaluation'
```

## Evaluate one session

`EvaluationClient.run` reads the session's spans from CloudWatch Logs and calls `Evaluate` once per evaluator and
target. Pass `agentId` (spans are read from the agent's runtime log group) or `logGroupName`.

```typescript
const client = new EvaluationClient({ region: 'us-west-2' })
const results = await client.run({
  evaluatorIds: ['Builtin.Helpfulness', 'Builtin.Correctness'],
  sessionId: 'my-session-id',
  agentId: 'my-agent-id',
  referenceInputs: { assertions: ['The agent is polite'] },
})
```

Spans you already have in memory can be converted with `convertStrandsToAdot(spans)`, or `fromReadableSpan(span)` for
an OpenTelemetry `ReadableSpan` (`@opentelemetry/sdk-trace-base` 1.x or 2.x).

`EvaluationClient`, `DatasetClient` and `RecommendationClient` also expose the service operations as methods
(`client.listEvaluators({...})`) and waiters such as `startBatchEvaluationAndWait`.

## Datasets

A dataset is a JSON file `{"scenarios": [...]}` or a `.jsonl` file with one scenario per line. Each predefined
scenario has a `scenario_id` and `turns`, each with an `input` and an optional `expected_response`, plus optional
`assertions` and `expected_trajectory` (tool names).

```json
{
  "scenario_id": "weather",
  "turns": [{ "input": "What's the weather in Paris?", "expected_response": "Sunny" }],
  "assertions": ["Gives a temperature"]
}
```

Load one with `new FileDatasetProvider(path).getDataset()`, `parseDataset(text, jsonLines)`, or from the dataset
service with `new DatasetManagementServiceProvider({ datasetId }).getDataset()`.

The invoker is your code: a function that sends one turn's `payload` to the agent in the given `sessionId`. It must be
safe to call concurrently.

```typescript
import type { AgentInvoker } from 'bedrock-agentcore/evaluation'

const invoker: AgentInvoker = async ({ payload, sessionId }) => ({ agentOutput: await callMyAgent(payload, sessionId) })
```

## Run a dataset

**On demand** — `OnDemandEvaluationDatasetRunner.run` invokes every scenario, waits `evaluationDelaySeconds` for spans
to arrive (default 180), then evaluates each session with `Evaluate`. Results are per scenario; an agent failure marks
only that scenario `FAILED`.

```typescript
const runner = new OnDemandEvaluationDatasetRunner({ region: 'us-west-2' })
const collector = new CloudWatchAgentSpanCollector({ logGroupName: '/aws/bedrock-agentcore/runtimes/my-agent-DEFAULT' })
const { scenarioResults } = await runner.run({ evaluatorIds: ['Builtin.Helpfulness'] }, dataset, invoker, collector)
```

**Batch** — `BatchEvaluationRunner.runDatasetEvaluation` invokes every scenario, then starts one batch evaluation over
the sessions that completed, with each scenario's turns, expected responses, assertions and trajectory as ground truth.
It polls until the batch reaches a terminal status and returns it; a `FAILED` or `STOPPED` batch is returned, not
thrown. Scenarios whose invocation failed are listed in `agentInvocationFailures` and not submitted.

```typescript
const runner = new BatchEvaluationRunner({ region: 'us-west-2' })
const result = await runner.runDatasetEvaluation(
  {
    batchEvaluationName: 'nightly',
    evaluatorIds: ['Builtin.Helpfulness'],
    dataSource: {
      type: 'cloudWatch',
      serviceNames: ['my-agent'],
      logGroupNames: ['/aws/bedrock-agentcore/runtimes/my-agent-DEFAULT'],
    },
  },
  dataset,
  invoker
)
const events = await runner.fetchEvaluationEvents(result) // per-turn results the service wrote to CloudWatch Logs
```

The data source is either CloudWatch Logs (`type: 'cloudWatch'`: one service name, one to five log groups,
`ingestionDelaySeconds` default 180) or an online evaluation configuration (`type: 'onlineEvaluation'`,
`onlineEvaluationConfigArn`, `useInvocationTimeRange` default `true`). Polling defaults to every 30 seconds for up to
1800 seconds (`pollingIntervalSeconds`, `pollingTimeoutSeconds`); `maxConcurrentScenarios` defaults to 5.

## Code-based evaluators

`codeEvaluatorHandler` turns a scoring function into an AWS Lambda handler. Import it from its own subpath, which has
no AWS SDK dependency, to keep the Lambda bundle small.

```typescript
import { codeEvaluatorHandler } from 'bedrock-agentcore/evaluation/code-evaluator'

export const handler = codeEvaluatorHandler(async (input) => ({
  value: input.sessionSpans.length > 0 ? 1 : 0,
  label: 'has-spans',
}))
```

## Errors

Every failure is an `EvaluationError`. Check `err.kind` (`'InvalidConfig'`, `'ServiceError'`, `'Timeout'`,
`'AllScenariosFailed'`, ...) rather than `instanceof`; `ServiceError` carries the service's error `code`.

## Differences from the Python SDK

- **No simulation.** Datasets with simulated scenarios (`actor_profile`) parse, but running one, or passing a dataset
  that contains one to either runner, throws `Unsupported` before any agent or service call. Use the Python SDK for
  simulated scenarios.
- **Large integers in code evaluators.** Span timestamps are 64-bit nanosecond values above `Number.MAX_SAFE_INTEGER`.
  The SDK keeps them exact (as `bigint`) everywhere it parses JSON itself, but the Lambda runtime parses a code
  evaluator's event with `JSON.parse` first, so those values reach your evaluator function rounded. Don't rely on their
  last digits there.
