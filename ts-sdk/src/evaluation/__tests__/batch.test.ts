import { describe, expect, it } from 'vitest'

import { BatchEvaluationRunner } from '../batch.js'
import { EvaluationError } from '../errors.js'
import { FakeCaller, FakeClock, serviceError } from './fakes.js'

import type { AgentInvoker, Random } from '../dependencies.js'
import type { BatchEvaluationResult, BatchEvaluationRunConfig, Dataset, Scenario } from '../types.js'

const random: Random = { choice: (list) => list[0]!, uuid: () => 'u' }
const CREATED = new Date('2026-01-01T01:00:00Z')
const STARTED = { batchEvaluationId: 'be-1', batchEvaluationArn: 'arn:be-1' }
const DONE = { batchEvaluationName: 'nightly', status: 'COMPLETED', createdAt: CREATED }
const CONFIG: BatchEvaluationRunConfig = {
  batchEvaluationName: 'nightly',
  evaluatorIds: ['e1', 'e2'],
  dataSource: { type: 'cloudWatch', serviceNames: ['svc'], logGroupNames: ['/lg'] },
}

/** A clock whose wall time advances one second per read. */
class TickingClock extends FakeClock {
  private _ticks = 0
  override now(): Date {
    return new Date(Date.UTC(2026, 0, 1, 0, 0, this._ticks++))
  }
}

const scenario = (scenarioId: string, ...inputs: string[]): Scenario => ({
  type: 'predefined',
  scenarioId,
  turns: inputs.map((input) => ({ input })),
})

function setup(replies: ConstructorParameters<typeof FakeCaller>[0] = {}) {
  const caller = new FakeCaller({ StartBatchEvaluation: [STARTED], GetBatchEvaluation: [DONE], ...replies })
  const clock = new TickingClock()
  const runner = new BatchEvaluationRunner({ awsCaller: caller, clock, random })
  const invocations: unknown[] = []
  const invoker: AgentInvoker = async ({ payload }) => {
    invocations.push(payload)
    if (payload === 'FAIL') throw new Error('agent failed')
    return { agentOutput: 'ok' }
  }
  const run = (config: Partial<BatchEvaluationRunConfig>, ...scenarios: Scenario[]) =>
    runner.runDatasetEvaluation({ ...CONFIG, ...config }, { scenarios } as Dataset, invoker)
  const startParams = () => caller.calls.find((call) => call.operation === 'StartBatchEvaluation')!.params
  return { caller, clock, runner, run, startParams, invocations }
}

describe('BatchEvaluationRunner.runDatasetEvaluation', () => {
  it('submits completed sessions with ground truth, waits for ingestion, and polls to a terminal status', async () => {
    const { caller, clock, run, startParams } = setup({
      GetBatchEvaluation: [{ ...DONE, status: 'PENDING' }, DONE],
    })
    const withRefs: Scenario = {
      type: 'predefined',
      scenarioId: 'b',
      turns: [{ input: { city: 'Zürich', n: 12345678901234567890n } as never, expectedResponse: 'sunny' }],
      assertions: ['polite'],
      expectedTrajectory: [],
    }

    const result = await run({ maxConcurrentScenarios: 1, description: 'd', tags: {} }, scenario('a', 'hi'), withRefs)

    expect(caller.operations()).toStrictEqual(['StartBatchEvaluation', 'GetBatchEvaluation', 'GetBatchEvaluation'])
    expect(clock.sleeps).toStrictEqual([180, 30])
    expect(startParams()).toStrictEqual({
      batchEvaluationName: 'nightly',
      evaluators: [{ evaluatorId: 'e1' }, { evaluatorId: 'e2' }],
      dataSourceConfig: {
        cloudWatchLogs: {
          serviceNames: ['svc'],
          logGroupNames: ['/lg'],
          filterConfig: {
            timeRange: { startTime: new Date('2026-01-01T00:00:00Z'), endTime: new Date('2026-01-01T00:00:03Z') },
            sessionIds: ['a-u', 'b-u'],
          },
        },
      },
      evaluationMetadata: {
        sessionMetadata: [
          { sessionId: 'a-u', testScenarioId: 'a', groundTruth: { inline: { turns: [{ input: { prompt: 'hi' } }] } } },
          {
            sessionId: 'b-u',
            testScenarioId: 'b',
            groundTruth: {
              inline: {
                assertions: [{ text: 'polite' }],
                expectedTrajectory: { toolNames: [] },
                turns: [
                  {
                    input: { prompt: '{"city":"Zürich","n":12345678901234567890}' },
                    expectedResponse: { text: 'sunny' },
                  },
                ],
              },
            },
          },
        ],
      },
      description: 'd',
    })
    expect(result).toStrictEqual({
      batchEvaluationId: 'be-1',
      batchEvaluationArn: 'arn:be-1',
      batchEvaluationName: 'nightly',
      status: 'COMPLETED',
      createdAt: CREATED,
      agentInvocationFailures: [],
    })
  })

  it('reports failed runs in dataset order and does not submit them', async () => {
    const { startParams, run } = setup()

    const result = await run({}, scenario('x', 'FAIL'), scenario('ok', 'hi'), scenario('y', 'FAIL'))

    expect(result.agentInvocationFailures).toStrictEqual([
      { scenarioId: 'x', errorMessage: 'agent failed' },
      { scenarioId: 'y', errorMessage: 'agent failed' },
    ])
    expect((startParams().evaluationMetadata as { sessionMetadata: unknown[] }).sessionMetadata).toHaveLength(1)
  })

  it('lists sessions and failures in dataset order when runs finish out of order', async () => {
    const caller = new FakeCaller({ StartBatchEvaluation: [STARTED], GetBatchEvaluation: [DONE] })
    const runner = new BatchEvaluationRunner({ awsCaller: caller, clock: new FakeClock(), random })
    const delays: Record<string, number> = { slow: 30, fail1: 20, fast: 0, fail2: 0 }
    const outOfOrder: AgentInvoker = async ({ payload }) => {
      await new Promise((resolve) => setTimeout(resolve, delays[payload as string]))
      if (String(payload).startsWith('fail')) throw new Error(String(payload))
      return { agentOutput: 'ok' }
    }
    const scenarios = ['slow', 'fail1', 'fast', 'fail2'].map((id) => scenario(id, id))

    const result = await runner.runDatasetEvaluation(
      { ...CONFIG, maxConcurrentScenarios: 4 },
      { scenarios },
      outOfOrder
    )

    const params = caller.calls[0]!.params as {
      dataSourceConfig: { cloudWatchLogs: { filterConfig: { sessionIds: string[] } } }
      evaluationMetadata: { sessionMetadata: { testScenarioId: string }[] }
    }
    expect(params.dataSourceConfig.cloudWatchLogs.filterConfig.sessionIds).toStrictEqual(['slow-u', 'fast-u'])
    expect(params.evaluationMetadata.sessionMetadata.map((s) => s.testScenarioId)).toStrictEqual(['slow', 'fast'])
    expect(result.agentInvocationFailures.map((f) => f.scenarioId)).toStrictEqual(['fail1', 'fail2'])
  })

  it('raises AllScenariosFailed without calling the service when every run fails', async () => {
    const { caller, run } = setup()

    await expect(run({}, scenario('x', 'FAIL'))).rejects.toMatchObject({ kind: 'AllScenariosFailed' })
    expect(caller.calls).toStrictEqual([])
  })

  it('uses an online evaluation config, with the invocation time range unless turned off', async () => {
    const { caller, clock, run } = setup()
    const arn = 'arn:online'

    await run({ dataSource: { type: 'onlineEvaluation', onlineEvaluationConfigArn: arn } }, scenario('a', 'hi'))
    await run(
      { dataSource: { type: 'onlineEvaluation', onlineEvaluationConfigArn: arn, useInvocationTimeRange: false } },
      scenario('a', 'hi')
    )

    const sources = caller.calls
      .filter((call) => call.operation === 'StartBatchEvaluation')
      .map((call) => call.params.dataSourceConfig)
    expect(sources).toStrictEqual([
      {
        onlineEvaluationConfigSource: {
          onlineEvaluationConfigArn: arn,
          timeRange: { startTime: new Date('2026-01-01T00:00:00Z'), endTime: new Date('2026-01-01T00:00:01Z') },
        },
      },
      { onlineEvaluationConfigSource: { onlineEvaluationConfigArn: arn } },
    ])
    expect(clock.sleeps).toStrictEqual([])
  })

  it('sends kmsKeyArn and non-empty tags, and skips a zero ingestion delay', async () => {
    const { clock, run, startParams } = setup()

    await run(
      {
        kmsKeyArn: 'kms',
        tags: { team: 'x' },
        dataSource: { ...CONFIG.dataSource, ingestionDelaySeconds: 0 } as BatchEvaluationRunConfig['dataSource'],
      },
      scenario('a', 'hi')
    )

    expect(startParams()).toMatchObject({ kmsKeyArn: 'kms', tags: { team: 'x' } })
    expect(clock.sleeps).toStrictEqual([])
  })

  it('returns a failed batch with the kept response fields and its output location', async () => {
    const updatedAt = new Date('2026-01-01T02:00:00Z')
    const poll = {
      ...DONE,
      status: 'FAILED',
      updatedAt,
      errorDetails: ['boom'],
      evaluationResults: { total: 1 },
      insightResults: [],
      evaluators: [{ evaluatorId: 'e1' }],
      outputConfig: { cloudWatchConfig: { logGroupName: 'g', logStreamName: 's' } },
    }
    const { run } = setup({ GetBatchEvaluation: [poll] })

    const result = await run({}, scenario('a', 'hi'))

    expect(result).toStrictEqual({
      batchEvaluationId: 'be-1',
      batchEvaluationArn: 'arn:be-1',
      batchEvaluationName: 'nightly',
      status: 'FAILED',
      createdAt: CREATED,
      updatedAt,
      errorDetails: ['boom'],
      evaluationResults: { total: 1 },
      insightResults: [],
      outputDataConfig: { logGroupName: 'g', logStreamName: 's' },
      agentInvocationFailures: [],
    })
  })

  it('leaves out outputDataConfig unless both log names are present', async () => {
    const { run } = setup({
      GetBatchEvaluation: [{ ...DONE, outputConfig: { cloudWatchConfig: { logGroupName: 'g' } } }],
    })

    expect(await run({}, scenario('a', 'hi'))).not.toHaveProperty('outputDataConfig')
  })

  it.each([
    ['start without an ARN', { StartBatchEvaluation: [{ batchEvaluationId: 'be-1' }] }, 'InvalidResponse'],
    [
      'poll without createdAt',
      { GetBatchEvaluation: [{ batchEvaluationName: 'n', status: 'COMPLETED' }] },
      'InvalidResponse',
    ],
    ['an unknown status', { GetBatchEvaluation: [{ ...DONE, status: 'WEIRD' }] }, 'UnknownStatus'],
    ['no status', { GetBatchEvaluation: [{ batchEvaluationName: 'n', createdAt: CREATED }] }, 'UnknownStatus'],
  ])('raises on %s', async (_name, replies, kind) => {
    const { run } = setup(replies)

    await expect(run({}, scenario('a', 'hi'))).rejects.toMatchObject({ kind })
  })

  it('polls at exactly the timeout, then raises Timeout before the next poll', async () => {
    const { caller, run } = setup({ GetBatchEvaluation: [{ ...DONE, status: 'IN_PROGRESS' }] })

    const error = await run(
      {
        pollingTimeoutSeconds: 2,
        pollingIntervalSeconds: 1,
        dataSource: { ...CONFIG.dataSource, ingestionDelaySeconds: 0 } as never,
      },
      scenario('a', 'hi')
    ).catch((err: unknown) => err)

    expect(error).toMatchObject({
      kind: 'Timeout',
      message: 'Polling timeout exceeded (2s) for batch evaluation be-1',
    })
    expect(caller.operations().filter((op) => op === 'GetBatchEvaluation')).toHaveLength(3)
  })

  it('propagates service errors from the start call', async () => {
    const { run } = setup({ StartBatchEvaluation: [serviceError('ValidationException')] })

    await expect(run({}, scenario('a', 'hi'))).rejects.toMatchObject({
      kind: 'ServiceError',
      code: 'ValidationException',
    })
  })

  it.each<[string, Partial<BatchEvaluationRunConfig>]>([
    ['no evaluators', { evaluatorIds: [] }],
    ['a fractional concurrency', { maxConcurrentScenarios: 1.5 }],
    ['an interval below 1', { pollingIntervalSeconds: 0.5 }],
    ['a non-finite timeout', { pollingTimeoutSeconds: Infinity }],
    ['a timeout not above the interval', { pollingTimeoutSeconds: 30, pollingIntervalSeconds: 30 }],
    ['two service names', { dataSource: { type: 'cloudWatch', serviceNames: ['a', 'b'], logGroupNames: ['/lg'] } }],
    [
      'six log groups',
      { dataSource: { type: 'cloudWatch', serviceNames: ['a'], logGroupNames: Array(6).fill('/lg') } },
    ],
    [
      'a negative ingestion delay',
      { dataSource: { type: 'cloudWatch', serviceNames: ['a'], logGroupNames: ['/lg'], ingestionDelaySeconds: -1 } },
    ],
    ['an empty online config ARN', { dataSource: { type: 'onlineEvaluation', onlineEvaluationConfigArn: '' } }],
    ['an unknown data source', { dataSource: { type: 'other' } as never }],
  ])('rejects %s as InvalidConfig before any call', async (_name, config) => {
    const { caller, run, invocations } = setup()

    await expect(run(config, scenario('a', 'hi'))).rejects.toMatchObject({ kind: 'InvalidConfig' })
    expect(invocations).toStrictEqual([])
    expect(caller.calls).toStrictEqual([])
  })

  it('rejects an empty dataset as InvalidConfig', async () => {
    const { run } = setup()

    await expect(run({})).rejects.toMatchObject({ kind: 'InvalidConfig' })
  })

  it('rejects a simulated scenario as Unsupported before any call', async () => {
    const { caller, run, invocations } = setup()
    const simulated = {
      type: 'simulated',
      scenarioId: 's',
      scenarioDescription: '',
      actorProfile: { traits: {}, context: '', goal: '' },
      maxTurns: 1,
    } as Scenario

    await expect(run({}, scenario('a', 'hi'), simulated)).rejects.toMatchObject({ kind: 'Unsupported' })
    expect(invocations).toStrictEqual([])
    expect(caller.calls).toStrictEqual([])
  })
})

describe('BatchEvaluationRunner.fetchEvaluationEvents', () => {
  const result: BatchEvaluationResult = {
    batchEvaluationId: 'be-1',
    batchEvaluationArn: 'arn:be-1',
    batchEvaluationName: 'nightly',
    status: 'COMPLETED',
    createdAt: CREATED,
    outputDataConfig: { logGroupName: 'g', logStreamName: 's' },
    agentInvocationFailures: [],
  }

  it('pages forward until the token repeats, keeping JSON-object messages with u64 values exact', async () => {
    const { caller, runner } = setup({
      GetLogEvents: [
        {
          events: [{ message: '{"a":1,"t":1700000000000000000123}' }, { message: '[1]' }, { message: 'not json' }, {}],
          nextForwardToken: 'f1',
        },
        { events: [{ message: '{"b":2}' }], nextForwardToken: 'f2' },
        { events: [], nextForwardToken: 'f2' },
      ],
    })

    const events = await runner.fetchEvaluationEvents(result)

    expect(events).toStrictEqual([{ a: 1, t: 1700000000000000000123n }, { b: 2 }])
    expect(caller.calls.map((call) => [call.service, call.params])).toStrictEqual([
      ['logs', { logGroupName: 'g', logStreamName: 's', startFromHead: true }],
      ['logs', { logGroupName: 'g', logStreamName: 's', startFromHead: true, nextToken: 'f1' }],
      ['logs', { logGroupName: 'g', logStreamName: 's', startFromHead: true, nextToken: 'f2' }],
    ])
  })

  it('stops when a response has no forward token', async () => {
    const { caller, runner } = setup({ GetLogEvents: [{ events: [{ message: '{}' }] }] })

    expect(await runner.fetchEvaluationEvents(result)).toStrictEqual([{}])
    expect(caller.calls).toHaveLength(1)
  })

  it('raises InvalidArgument without outputDataConfig', async () => {
    const { caller, runner } = setup()
    const { outputDataConfig: _, ...withoutOutput } = result

    await expect(runner.fetchEvaluationEvents(withoutOutput)).rejects.toMatchObject({ kind: 'InvalidArgument' })
    expect(caller.calls).toStrictEqual([])
  })

  it('maps ResourceNotFoundException to NotFound and propagates other errors', async () => {
    const missing = setup({ GetLogEvents: [serviceError('ResourceNotFoundException')] })
    const denied = setup({ GetLogEvents: [serviceError('AccessDeniedException')] })

    const error = await missing.runner.fetchEvaluationEvents(result).catch((err: unknown) => err)
    expect(error).toMatchObject({ kind: 'NotFound' })
    expect((error as EvaluationError).cause).toMatchObject({ code: 'ResourceNotFoundException' })
    await expect(denied.runner.fetchEvaluationEvents(result)).rejects.toMatchObject({
      kind: 'ServiceError',
      code: 'AccessDeniedException',
    })
  })
})
