/**
 * JSON parsing that keeps u64 values exact (spec/evaluation/README.md, Integers).
 */

import { isInteger, isSafeNumber, parse, stringify } from 'lossless-json'

import type { Json } from './types.js'

/**
 * Parses JSON text, reading integers beyond `Number.MAX_SAFE_INTEGER` as `bigint` and every other number as a
 * `number`.
 *
 * @param text - JSON text
 * @returns The parsed value
 */
export function parseJson(text: string): Json {
  return parse(text, null, parseNumber) as Json
}

function parseNumber(value: string): number | bigint {
  return isInteger(value) && !isSafeNumber(value) ? BigInt(value) : Number(value)
}

/**
 * Writes a value as compact JSON text, with `bigint` values as their exact digits (spec/evaluation/README.md, JSON text).
 *
 * @param value - Value to write
 * @returns Its JSON text
 */
export function jsonText(value: Json): string {
  return stringify(value) as string
}
