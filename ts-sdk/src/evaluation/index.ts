/**
 * AgentCore Evaluation.
 */

export { convertStrandsToAdot, fromReadableSpan } from './adot.js'
export type { ReadableSpanLike } from './adot.js'
export type { AwsSdkCallerOptions } from './aws-caller.js'
export { BatchEvaluationRunner } from './batch.js'
export type { BatchEvaluationRunnerOptions } from './batch.js'
export { DatasetClient, EvaluationClient, RecommendationClient } from './clients.js'
export type { EvaluationClientOptions, RunParams, ServiceClientOptions } from './clients.js'
export { CloudWatchAgentSpanCollector } from './collector.js'
export type { CloudWatchAgentSpanCollectorOptions } from './collector.js'
export { codeEvaluatorHandler } from './code-evaluator/handler.js'
export type { CodeEvaluator } from './code-evaluator/handler.js'
export { DatasetManagementServiceProvider, FileDatasetProvider, parseDataset } from './dataset.js'
export type { DatasetManagementServiceProviderOptions, DatasetProvider } from './dataset.js'
export { EvaluationError } from './errors.js'
export { isToolSpan, planEvaluation, toolSpanIds, traceIds } from './planning.js'
export { OnDemandEvaluationDatasetRunner } from './runner.js'
export type { OnDemandEvaluationDatasetRunnerOptions } from './runner.js'
export { PredefinedScenarioExecutor } from './scenario.js'
export type { PredefinedScenarioExecutorOptions } from './scenario.js'
export type { ErrorKind, EvaluationErrorOptions } from './errors.js'
export type {
  AgentInvoker,
  AwsCaller,
  AwsService,
  Clock,
  HttpGetter,
  Random,
  SpanCollector,
  SpanCollector as AgentSpanCollector,
  SpanCollectorFactory,
} from './dependencies.js'
export type * from './types.js'
export type { EvaluatorInput, EvaluatorOutput, ReferenceInput } from './code-evaluator/types.js'
