/**
 * Live smoke test for ts-sdk's Evaluation module (conformance/README.md, "Live smoke test").
 *
 * Opt-in, against the real service, with the AWS credentials in your environment. It creates no AWS resources: it
 * reads one built-in evaluator and makes one `Evaluate` call. It prints only pass/fail lines, ids, levels and
 * scores, never credentials or the evaluator's explanation text. Needs `EvaluationClient` (issue 3 of the TS work).
 *
 *   cd conformance/runners/ts && npm install
 *   AWS_REGION=us-west-2 npx tsx live.ts
 */
import { readFileSync } from 'node:fs'
import { randomUUID } from 'node:crypto'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { parseJson, type Obj } from './fakes.ts'

const ROOT = join(dirname(fileURLToPath(import.meta.url)), '..', '..', '..')
const SDK_PATH = process.env.EVALUATION_SDK ?? join(ROOT, 'ts-sdk', 'src', 'evaluation', 'index.ts')
const LIVE = parseJson(readFileSync(join(ROOT, 'conformance', 'evaluation', 'live.json'), 'utf8'))
const LEVELS: string[] = parseJson(readFileSync(join(ROOT, 'spec', 'evaluation', 'data.json'), 'utf8')).constants.levels

type Result = [id: string, what: string, problems: string[], detail: string]

/** The fixture spans with this run's session id, shifted so the earliest start is 10 seconds ago. */
function fixtureSpans(sessionId: string): Obj[] {
  const spans: Obj[] = structuredClone(LIVE.spans)
  const set = (x: any): any =>
    typeof x === 'string' ? x.replaceAll('$sessionId', sessionId)
      : Array.isArray(x) ? x.map(set)
        : x && typeof x === 'object' ? Object.fromEntries(Object.entries(x).map(([k, v]) => [k, set(v)])) : x
  const out = spans.map(set)
  const min = out.reduce((m, s) => (BigInt(s.startTimeUnixNano) < m ? BigInt(s.startTimeUnixNano) : m), BigInt(out[0].startTimeUnixNano))
  const shift = BigInt(Date.now()) * 1_000_000n - 10_000_000_000n - min
  for (const s of out) {
    s.startTimeUnixNano = BigInt(s.startTimeUnixNano) + shift // 19-digit u64 values, sent exactly (README, Integers)
    s.endTimeUnixNano = BigInt(s.endTimeUnixNano) + shift
  }
  return out
}

async function l1Run(sdk: any, client: any): Promise<Result> {
  const sessionId = `live-smoke-${randomUUID()}`
  const docs = sdk.convertStrandsToAdot(fixtureSpans(sessionId))
  const level = (await client.getEvaluator({ evaluatorId: LIVE.evaluatorId })).level
  const runClient = new sdk.EvaluationClient({
    // The injected span collector (V-66): the converted fixture instead of CloudWatch.
    spanCollectorFactory: { create: () => ({ collect: async () => docs }) },
  })
  const out: Obj[] = await runClient.run({ evaluatorIds: [LIVE.evaluatorId], sessionId, agentId: LIVE.agentId })
  const problems = LEVELS.includes(level) ? [] : [`level ${level} not in ${LEVELS.join(', ')}`]
  if (!out.length) problems.push('no evaluation results')
  for (const r of out) {
    if (r.evaluatorId !== LIVE.evaluatorId) problems.push(`evaluatorId ${r.evaluatorId}`)
    if (r.errorCode) problems.push(`errorCode ${r.errorCode}: ${String(r.errorMessage ?? '').slice(0, 200)}`)
    else if (!('value' in r) && !('label' in r)) problems.push('result has neither value nor label')
  }
  const scores = out.map((r) => ({ ...('value' in r && { value: r.value }), ...('label' in r && { label: r.label }) }))
  return ['L1', 'run: GetEvaluator, planning, Evaluate', problems, `level=${level} results=${JSON.stringify(scores)}`]
}

async function l2ServiceError(_sdk: any, client: any): Promise<Result> {
  try {
    await client.getEvaluator({ evaluatorId: LIVE.missingEvaluatorId })
    return ['L2', 'a real service error maps to ServiceError with its code', ['GetEvaluator for a missing evaluator succeeded'], '']
  } catch (e: any) {
    const ok = e?.kind === 'ServiceError' && e.code === 'ResourceNotFoundException'
    const detail = e?.kind === 'ServiceError' ? `ServiceError:${e.code}` : `${e?.kind ?? e?.name}`
    return ['L2', 'a real service error maps to ServiceError with its code', ok ? [] : [`got ${detail}`], detail]
  }
}

const sdk = await import(SDK_PATH)
const client = new sdk.EvaluationClient({})
const results: Result[] = []
for (const [name, step] of [['l1Run', l1Run], ['l2ServiceError', l2ServiceError]] as const) {
  try {
    results.push(await step(sdk, client))
  } catch (e: any) {
    // Report and continue; error messages carry no credentials.
    results.push([name, 'raised', [`${e?.kind ?? e?.name}: ${String(e?.message ?? e).slice(0, 300)}`], ''])
  }
}
for (const [id, what, problems, detail] of results) {
  console.log(`${id} ${problems.length ? 'FAIL' : 'PASS'}  ${what}  ${detail}`)
  for (const p of problems) console.log(`     ${p}`)
}
const passed = results.filter((r) => !r[2].length).length
console.log(`TypeScript SDK live: ${passed}/${results.length} pass (region ${process.env.AWS_REGION ?? 'us-west-2, the default'})`)
process.exitCode = passed === results.length ? 0 : 1
