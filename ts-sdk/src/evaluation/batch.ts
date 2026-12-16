/**
 * The batch evaluation runner (spec/evaluation/workflows.md 7, core.md 5).
 */

import { AwsSdkCaller } from './aws-caller.js'
import { EvaluationClient } from './clients.js'
import { BATCH_RUNNER } from './constants.js'
import { defaultRandom, systemClock } from './dependencies.js'
import { EvaluationError } from './errors.js'
import { jsonText, parseJson } from './json.js'
import { mapConcurrently } from './runner.js'
import { PredefinedScenarioExecutor, predefinedOnly } from './scenario.js'

import type { GetBatchEvaluationResponse, StartBatchEvaluationRequest } from '@aws-sdk/client-bedrock-agentcore'
import type { AwsSdkCallerOptions } from './aws-caller.js'
import type { AgentInvoker, AwsCaller, Clock, Random } from './dependencies.js'
import type {
  AgentInvocationFailure,
  BatchEvaluationResult,
  BatchEvaluationRunConfig,
  Dataset,
  Json,
  PredefinedScenario,
  ScenarioRun,
} from './types.js'

/**
 * Options for {@link BatchEvaluationRunner}.
 */
export interface BatchEvaluationRunnerOptions extends AwsSdkCallerOptions {
  /**
   * Makes the service calls. Defaults to the AWS SDK clients; when given, `region`, `credentialsProvider` and
   * `clientConfig` are unused.
   */
  awsCaller?: AwsCaller

  /**
   * Clock for scenario times, the ingestion delay and polling. Defaults to the system clock.
   */
  clock?: Clock

  /**
   * Source of session ids. Defaults to random UUIDs.
   */
  random?: Random
}

/**
 * Runs every scenario of a dataset against the agent, then has the service evaluate the sessions as one batch
 * evaluation.
 *
 * @example
 * ```typescript
 * const runner = new BatchEvaluationRunner({ region: 'us-west-2' })
 * const result = await runner.runDatasetEvaluation(
 *   {
 *     batchEvaluationName: 'nightly',
 *     evaluatorIds: ['Builtin.Helpfulness'],
 *     dataSource: { type: 'cloudWatch', serviceNames: ['my-agent'], logGroupNames: ['/aws/my-agent'] },
 *   },
 *   dataset,
 *   invoker
 * )
 * const events = await runner.fetchEvaluationEvents(result)
 * ```
 */
export class BatchEvaluationRunner {
  private readonly _client: EvaluationClient
  private readonly _logs: AwsCaller
  private readonly _clock: Clock
  private readonly _random: Random

  /**
   * @param options - Region, credentials and dependencies
   */
  constructor(options: BatchEvaluationRunnerOptions = {}) {
    this._client = new EvaluationClient(options)
    this._logs = options.awsCaller ?? new AwsSdkCaller(options)
    this._clock = options.clock ?? systemClock
    this._random = options.random ?? defaultRandom
  }

  /**
   * Invokes the agent for every scenario, starts one batch evaluation over the sessions that completed, and polls it
   * until it reaches a terminal status. A batch that ends `FAILED` or `STOPPED` is returned, not raised.
   *
   * @param config - Name, evaluators, data source, concurrency (default 5) and polling (default every 30 seconds, for
   *   up to 1800 seconds)
   * @param dataset - Scenarios to run
   * @param invoker - Invokes the agent under evaluation
   * @returns The final batch evaluation, with the scenarios whose invocation failed
   * @throws EvaluationError `InvalidConfig` or `Unsupported` (a simulated scenario) before any call;
   *   `AllScenariosFailed`, `InvalidResponse`, `UnknownStatus`, `Timeout` or a `ServiceError` from the service calls
   *   afterwards
   */
  async runDatasetEvaluation(
    config: BatchEvaluationRunConfig,
    dataset: Dataset,
    invoker: AgentInvoker
  ): Promise<BatchEvaluationResult> {
    const settings = validate(config, dataset)
    const scenarios = predefinedOnly(dataset.scenarios)

    const executor = new PredefinedScenarioExecutor(invoker, { clock: this._clock, random: this._random })
    const runs = await mapConcurrently(scenarios, settings.maxConcurrentScenarios, (scenario) =>
      executor.runScenario(scenario)
    )
    const agentInvocationFailures: AgentInvocationFailure[] = []
    const submitted: [ScenarioRun, PredefinedScenario][] = []
    runs.forEach((run, i) => {
      if (run.status === 'FAILED')
        agentInvocationFailures.push({ scenarioId: run.scenarioId, errorMessage: run.error ?? '' })
      else submitted.push([run, scenarios[i]!])
    })
    if (submitted.length === 0) {
      throw new EvaluationError('AllScenariosFailed', 'Every scenario failed during agent invocation')
    }
    if (config.dataSource.type === 'cloudWatch' && settings.ingestionDelaySeconds > 0) {
      await this._clock.sleep(settings.ingestionDelaySeconds)
    }

    const started = await this._client.startBatchEvaluation(startRequest(config, submitted))
    const { batchEvaluationId, batchEvaluationArn } = started
    if (!batchEvaluationId || !batchEvaluationArn) {
      throw new EvaluationError(
        'InvalidResponse',
        'StartBatchEvaluation response has no batchEvaluationId or batchEvaluationArn'
      )
    }

    const t0 = this._clock.monotonic()
    for (;;) {
      if (this._clock.monotonic() - t0 > settings.pollingTimeoutSeconds) {
        const message = BATCH_RUNNER.timeoutMessage
          .replace('{timeout}', () => jsonText(settings.pollingTimeoutSeconds))
          .replace('{batchEvaluationId}', () => batchEvaluationId)
        throw new EvaluationError('Timeout', message)
      }
      const poll = await this._client.getBatchEvaluation({ batchEvaluationId })
      const status = poll.status as string | undefined
      if ((BATCH_RUNNER.terminalStatuses as readonly unknown[]).includes(status)) {
        return batchResult(batchEvaluationId, batchEvaluationArn, poll, agentInvocationFailures)
      }
      if (!(BATCH_RUNNER.runningStatuses as readonly unknown[]).includes(status)) {
        throw new EvaluationError(
          'UnknownStatus',
          `Batch evaluation ${batchEvaluationId} has unknown status ${status ?? '(none)'}`
        )
      }
      await this._clock.sleep(settings.pollingIntervalSeconds)
    }
  }

  /**
   * Reads the per-turn evaluation events a batch evaluation wrote to CloudWatch Logs.
   *
   * @param result - A result of {@link runDatasetEvaluation}
   * @returns Each event's message that is a JSON object, in log order, with u64 values exact
   * @throws EvaluationError `InvalidArgument` if the result has no `outputDataConfig`; `NotFound` if the log stream
   *   doesn't exist
   */
  async fetchEvaluationEvents(result: BatchEvaluationResult): Promise<{ [key: string]: Json }[]> {
    if (!result.outputDataConfig) {
      throw new EvaluationError('InvalidArgument', 'The batch evaluation result has no outputDataConfig')
    }
    const { logGroupName, logStreamName } = result.outputDataConfig
    const events: { [key: string]: Json }[] = []
    let token: string | undefined
    for (;;) {
      let response: Record<string, unknown>
      try {
        response = await this._logs.call('logs', 'GetLogEvents', {
          logGroupName,
          logStreamName,
          startFromHead: true,
          ...(token !== undefined && { nextToken: token }),
        })
      } catch (err) {
        if (err instanceof EvaluationError && err.kind === 'ServiceError' && err.code === 'ResourceNotFoundException') {
          throw new EvaluationError('NotFound', `Log stream ${logGroupName}/${logStreamName} not found`, { cause: err })
        }
        throw err
      }
      for (const event of (response.events as { message?: string }[] | undefined) ?? []) {
        const message = parseMessage(event.message)
        if (message) events.push(message)
      }
      const next = response.nextForwardToken as string | undefined
      if (next === undefined || next === token) return events
      token = next
    }
  }
}

function validate(
  config: BatchEvaluationRunConfig,
  dataset: Dataset
): { [K in keyof typeof BATCH_RUNNER.defaults]: number } {
  const {
    maxConcurrentScenarios = BATCH_RUNNER.defaults.maxConcurrentScenarios,
    pollingTimeoutSeconds = BATCH_RUNNER.defaults.pollingTimeoutSeconds,
    pollingIntervalSeconds = BATCH_RUNNER.defaults.pollingIntervalSeconds,
  } = config
  const invalid = (message: string): never => {
    throw new EvaluationError('InvalidConfig', message)
  }
  if (!Array.isArray(dataset.scenarios) || dataset.scenarios.length === 0) invalid('The dataset has no scenarios')
  for (const [name, value] of Object.entries({ pollingIntervalSeconds, pollingTimeoutSeconds })) {
    if (!Number.isFinite(value) || value < 1) invalid(`${name} must be a finite number of at least 1`)
  }
  if (pollingTimeoutSeconds <= pollingIntervalSeconds) {
    invalid('pollingTimeoutSeconds must be greater than pollingIntervalSeconds')
  }
  if (!Number.isInteger(maxConcurrentScenarios) || maxConcurrentScenarios < 1) {
    invalid('maxConcurrentScenarios must be an integer of at least 1')
  }
  if (!Array.isArray(config.evaluatorIds) || config.evaluatorIds.length === 0) {
    invalid('evaluatorIds must name at least one evaluator')
  }

  const source = config.dataSource
  let ingestionDelaySeconds: number = BATCH_RUNNER.defaults.ingestionDelaySeconds
  if (source?.type === 'cloudWatch') {
    for (const field of ['serviceNames', 'logGroupNames'] as const) {
      const { min, max } = BATCH_RUNNER.cloudWatchSource[field]
      const names = source[field]
      if (!Array.isArray(names) || names.length < min || names.length > max) {
        invalid(`${field} must have ${min} to ${max} entries`)
      }
    }
    ingestionDelaySeconds = source.ingestionDelaySeconds ?? ingestionDelaySeconds
    if (!(ingestionDelaySeconds >= 0)) invalid('ingestionDelaySeconds must be at least 0')
  } else if (source?.type === 'onlineEvaluation') {
    if (!source.onlineEvaluationConfigArn) invalid('onlineEvaluationConfigArn must not be empty')
  } else {
    invalid('dataSource.type must be "cloudWatch" or "onlineEvaluation"')
  }
  return { maxConcurrentScenarios, pollingTimeoutSeconds, pollingIntervalSeconds, ingestionDelaySeconds }
}

function startRequest(
  config: BatchEvaluationRunConfig,
  submitted: [ScenarioRun, PredefinedScenario][]
): StartBatchEvaluationRequest {
  const startTime = new Date(Math.min(...submitted.map(([run]) => run.startTime.getTime())))
  const endTime = new Date(Math.max(...submitted.map(([run]) => run.endTime.getTime())))
  const sessionIds = submitted.map(([run]) => run.sessionId)
  const source = config.dataSource
  const dataSourceConfig =
    source.type === 'cloudWatch'
      ? {
          cloudWatchLogs: {
            serviceNames: source.serviceNames,
            logGroupNames: source.logGroupNames,
            filterConfig: { timeRange: { startTime, endTime }, sessionIds },
          },
        }
      : {
          onlineEvaluationConfigSource: {
            onlineEvaluationConfigArn: source.onlineEvaluationConfigArn,
            ...((source.useInvocationTimeRange ?? true) && { timeRange: { startTime, endTime } }),
          },
        }
  return {
    batchEvaluationName: config.batchEvaluationName,
    evaluators: config.evaluatorIds.map((evaluatorId) => ({ evaluatorId })),
    dataSourceConfig,
    evaluationMetadata: {
      sessionMetadata: submitted.map(([run, scenario]) => {
        const groundTruth = inlineGroundTruth(scenario)
        return {
          sessionId: run.sessionId,
          testScenarioId: scenario.scenarioId,
          ...(groundTruth && { groundTruth: { inline: groundTruth } }),
        }
      }),
    },
    ...(config.description !== undefined && { description: config.description }),
    ...(config.kmsKeyArn !== undefined && { kmsKeyArn: config.kmsKeyArn }),
    ...(config.tags && Object.keys(config.tags).length > 0 && { tags: config.tags }),
  }
}

function inlineGroundTruth(scenario: PredefinedScenario): Record<string, unknown> | undefined {
  const inline = {
    ...(scenario.assertions?.length && { assertions: scenario.assertions.map((text) => ({ text })) }),
    ...(scenario.expectedTrajectory && { expectedTrajectory: { toolNames: scenario.expectedTrajectory } }),
    ...(scenario.turns.length > 0 && {
      turns: scenario.turns.map((turn) => ({
        input: { prompt: typeof turn.input === 'string' ? turn.input : jsonText(turn.input) },
        ...(turn.expectedResponse !== undefined && { expectedResponse: { text: turn.expectedResponse } }),
      })),
    }),
  }
  return Object.keys(inline).length > 0 ? inline : undefined
}

function batchResult(
  batchEvaluationId: string,
  batchEvaluationArn: string,
  poll: GetBatchEvaluationResponse,
  agentInvocationFailures: AgentInvocationFailure[]
): BatchEvaluationResult {
  const { batchEvaluationName, createdAt, outputConfig } = poll
  if (batchEvaluationName === undefined || createdAt === undefined) {
    throw new EvaluationError('InvalidResponse', 'GetBatchEvaluation response has no batchEvaluationName or createdAt')
  }
  const kept = (
    ['updatedAt', 'description', 'errorDetails', 'kmsKeyArn', 'evaluationResults', 'insightResults'] as const
  )
    .filter((key) => poll[key] !== undefined)
    .map((key) => [key, poll[key]])
  const { logGroupName, logStreamName } = outputConfig?.cloudWatchConfig ?? {}
  return {
    batchEvaluationId,
    batchEvaluationArn,
    batchEvaluationName,
    status: poll.status as string,
    createdAt,
    ...(Object.fromEntries(kept) as Partial<BatchEvaluationResult>),
    ...(logGroupName !== undefined &&
      logStreamName !== undefined && { outputDataConfig: { logGroupName, logStreamName } }),
    agentInvocationFailures,
  }
}

function parseMessage(message: string | undefined): { [key: string]: Json } | undefined {
  if (typeof message !== 'string') return undefined
  let value: Json
  try {
    value = parseJson(message)
  } catch {
    return undefined
  }
  return value !== null && typeof value === 'object' && !Array.isArray(value) ? value : undefined
}
