import type { JsonSchema, JsonValue } from "@punty/app-contracts";

const MAX_SCHEMA_DEPTH = 32;
const MAX_SCHEMA_NODES = 512;
const MAX_SCHEMA_BYTES = 64 * 1024;
const MAX_EXPANDED_SCHEMA_NODES = 4_096;
const MAX_INSTANCE_DEPTH = 64;
const MAX_INSTANCE_NODES = 20_000;
const MAX_INSTANCE_BYTES = 1024 * 1024;

const SUPPORTED_KEYWORDS = new Set([
  "$defs",
  "$id",
  "$ref",
  "$schema",
  "additionalProperties",
  "allOf",
  "anyOf",
  "const",
  "description",
  "else",
  "enum",
  "exclusiveMaximum",
  "exclusiveMinimum",
  "if",
  "items",
  "maxItems",
  "maxLength",
  "maxProperties",
  "maximum",
  "minItems",
  "minLength",
  "minProperties",
  "minimum",
  "multipleOf",
  "not",
  "oneOf",
  "properties",
  "required",
  "then",
  "title",
  "type",
  "uniqueItems",
]);

const SCHEMA_ARRAY_KEYS = new Set(["allOf", "anyOf", "oneOf"]);
const SCHEMA_SINGLE_KEYS = new Set(["additionalProperties", "else", "if", "items", "not", "then"]);

export class WidgetSchemaContractError extends Error {
  constructor(boundary: string, reason: string) {
    super(`${boundary} schema is not supported: ${reason}`);
    this.name = "WidgetSchemaContractError";
  }
}

export class WidgetSchemaValidationError extends Error {
  readonly boundary: string;
  readonly issues: readonly string[];

  constructor(boundary: string, issues: readonly string[]) {
    super(`${boundary} failed schema validation: ${issues.join("; ")}`);
    this.name = "WidgetSchemaValidationError";
    this.boundary = boundary;
    this.issues = Object.freeze([...issues]);
  }
}

export interface CompiledWidgetSchema {
  validate(value: unknown): asserts value is JsonValue;
}

interface SchemaGraph {
  readonly root: SchemaRecord;
  readonly boundary: string;
  readonly paths: ReadonlyMap<string, SchemaRecord>;
  readonly children: ReadonlyMap<SchemaRecord, readonly SchemaRecord[]>;
}

type SchemaRecord = Readonly<Record<string, unknown>>;

export function compileWidgetSchema(
  schema: JsonSchema,
  boundary: string,
): CompiledWidgetSchema {
  const graph = inspectSchema(schema, boundary);
  const compiled: CompiledWidgetSchema = {
    validate(value: unknown): asserts value is JsonValue {
      assertBoundedJsonValue(value, boundary);
      const budget = { nodes: 0 };
      const issues = validateValue(graph.root, value, "$", graph, budget, 0);
      if (issues.length > 0) {
        throw new WidgetSchemaValidationError(boundary, issues.slice(0, 16));
      }
    },
  };
  return Object.freeze(compiled);
}

/**
 * Enforce the host's JSON-value budget before cloning, persisting, or applying a
 * widget-owned schema. TypeScript types are not a runtime trust boundary: layout
 * documents and browser storage both enter as untrusted values.
 */
export function assertBoundedJsonValue(
  value: unknown,
  boundary: string,
): asserts value is JsonValue {
  const pending: Array<{ readonly value: unknown; readonly path: string; readonly depth: number }> = [
    { value, path: "$", depth: 0 },
  ];
  const seen = new Set<object>();
  let nodes = 0;

  while (pending.length > 0) {
    const current = pending.pop();
    if (current === undefined) break;
    nodes += 1;
    if (nodes > MAX_INSTANCE_NODES) {
      throw new WidgetSchemaValidationError(boundary, [`$ exceeds ${MAX_INSTANCE_NODES} JSON nodes`]);
    }
    if (current.depth > MAX_INSTANCE_DEPTH) {
      throw new WidgetSchemaValidationError(boundary, [`${current.path} exceeds depth ${MAX_INSTANCE_DEPTH}`]);
    }
    if (
      current.value === null
      || typeof current.value === "string"
      || typeof current.value === "boolean"
    ) {
      continue;
    }
    if (typeof current.value === "number") {
      if (!Number.isFinite(current.value)) {
        throw new WidgetSchemaValidationError(boundary, [`${current.path} must be a finite JSON number`]);
      }
      continue;
    }
    if (typeof current.value !== "object") {
      throw new WidgetSchemaValidationError(boundary, [`${current.path} is not a JSON value`]);
    }
    if (seen.has(current.value)) {
      throw new WidgetSchemaValidationError(boundary, [`${current.path} reuses or cycles an object graph`]);
    }
    seen.add(current.value);
    if (Array.isArray(current.value)) {
      for (let index = current.value.length - 1; index >= 0; index -= 1) {
        pending.push({ value: current.value[index], path: `${current.path}/${index}`, depth: current.depth + 1 });
      }
      continue;
    }
    const prototype = Object.getPrototypeOf(current.value) as unknown;
    if (prototype !== Object.prototype && prototype !== null) {
      throw new WidgetSchemaValidationError(boundary, [`${current.path} is not a plain JSON object`]);
    }
    const entries = Object.entries(current.value as Record<string, unknown>);
    for (let index = entries.length - 1; index >= 0; index -= 1) {
      const entry = entries[index];
      if (entry !== undefined) {
        pending.push({
          value: entry[1],
          path: `${current.path}/${escapePointer(entry[0])}`,
          depth: current.depth + 1,
        });
      }
    }
  }

  let encoded: string | undefined;
  try {
    encoded = JSON.stringify(value);
  } catch {
    throw new WidgetSchemaValidationError(boundary, ["$ is not JSON serializable"]);
  }
  if (encoded === undefined) {
    throw new WidgetSchemaValidationError(boundary, ["$ is not a JSON value"]);
  }
  if (new TextEncoder().encode(encoded).byteLength > MAX_INSTANCE_BYTES) {
    throw new WidgetSchemaValidationError(boundary, [`$ exceeds ${MAX_INSTANCE_BYTES} encoded bytes`]);
  }
}

export function cloneFrozenJsonValue<TValue extends JsonValue>(
  value: TValue,
  boundary: string,
): TValue {
  assertBoundedJsonValue(value, boundary);
  const cloned = structuredClone(value);
  const pending: object[] = [];
  if (typeof cloned === "object" && cloned !== null) pending.push(cloned);
  while (pending.length > 0) {
    const current = pending.pop();
    if (current === undefined) break;
    for (const child of Object.values(current)) {
      if (typeof child === "object" && child !== null) pending.push(child);
    }
    Object.freeze(current);
  }
  return cloned;
}

function inspectSchema(schema: JsonSchema, boundary: string): SchemaGraph {
  if (!isRecord(schema)) {
    throw new WidgetSchemaContractError(boundary, "root must be an object");
  }
  const root = schema as SchemaRecord;
  const paths = new Map<string, SchemaRecord>();
  const children = new Map<SchemaRecord, readonly SchemaRecord[]>();
  const seen = new Set<SchemaRecord>();
  const pending: Array<{ readonly node: SchemaRecord; readonly path: string; readonly depth: number }> = [
    { node: root, path: "#", depth: 0 },
  ];

  while (pending.length > 0) {
    const current = pending.pop();
    if (current === undefined) break;
    if (current.depth > MAX_SCHEMA_DEPTH) {
      throw new WidgetSchemaContractError(boundary, `depth exceeds ${MAX_SCHEMA_DEPTH}`);
    }
    if (seen.has(current.node)) {
      throw new WidgetSchemaContractError(boundary, "schema object graph contains a cycle");
    }
    seen.add(current.node);
    if (seen.size > MAX_SCHEMA_NODES) {
      throw new WidgetSchemaContractError(boundary, `node count exceeds ${MAX_SCHEMA_NODES}`);
    }
    paths.set(current.path, current.node);
    assertSupportedNode(current.node, boundary, current.path);
    const nested = nestedSchemas(current.node, boundary, current.path);
    children.set(current.node, Object.freeze(nested.map((entry) => entry.node)));
    for (let index = nested.length - 1; index >= 0; index -= 1) {
      const entry = nested[index];
      if (entry !== undefined) {
        pending.push({ node: entry.node, path: entry.path, depth: current.depth + 1 });
      }
    }
  }

  let serialized: string;
  try {
    serialized = JSON.stringify(schema);
  } catch {
    throw new WidgetSchemaContractError(boundary, "schema must be JSON serializable");
  }
  if (new TextEncoder().encode(serialized).byteLength > MAX_SCHEMA_BYTES) {
    throw new WidgetSchemaContractError(boundary, `encoded size exceeds ${MAX_SCHEMA_BYTES} bytes`);
  }

  const graph: SchemaGraph = { root, boundary, paths, children };
  assertReferenceGraph(graph, boundary);
  return graph;
}

function assertSupportedNode(node: SchemaRecord, boundary: string, path: string): void {
  if ("$dynamicRef" in node || "$recursiveRef" in node || "pattern" in node || "patternProperties" in node) {
    throw new WidgetSchemaContractError(boundary, `${path} uses an unsafe dynamic reference or regular expression`);
  }
  for (const key of Object.keys(node)) {
    if (!SUPPORTED_KEYWORDS.has(key)) {
      throw new WidgetSchemaContractError(boundary, `${path}/${escapePointer(key)} uses unsupported keyword ${key}`);
    }
  }
  const reference = node.$ref;
  if (reference !== undefined && (typeof reference !== "string" || !isLocalReference(reference))) {
    throw new WidgetSchemaContractError(boundary, `${path}/$ref must be a local JSON Pointer`);
  }
  for (const key of ["$id", "$schema", "description", "title"] as const) {
    const value = node[key];
    if (value !== undefined && typeof value !== "string") {
      throw new WidgetSchemaContractError(boundary, `${path}/${key} must be a string`);
    }
  }
  const type = node.type;
  if (type !== undefined) {
    const values = typeof type === "string" ? [type] : type;
    if (!Array.isArray(values) || values.length === 0 || values.some((value) => !isJsonType(value))) {
      throw new WidgetSchemaContractError(boundary, `${path}/type is invalid`);
    }
  }
  if (
    node.required !== undefined
    && (
      !Array.isArray(node.required)
      || node.required.some((value) => typeof value !== "string")
      || new Set(node.required).size !== node.required.length
    )
  ) {
    throw new WidgetSchemaContractError(boundary, `${path}/required must contain strings`);
  }
  if (node.enum !== undefined && !Array.isArray(node.enum)) {
    throw new WidgetSchemaContractError(boundary, `${path}/enum must be an array`);
  }
  if (Array.isArray(node.enum)) {
    for (const value of node.enum) assertSchemaJsonValue(value, boundary, `${path}/enum`);
  }
  if ("const" in node) assertSchemaJsonValue(node.const, boundary, `${path}/const`);
  for (const key of SCHEMA_ARRAY_KEYS) {
    const value = node[key];
    if (value !== undefined && (!Array.isArray(value) || value.length === 0 || value.some((entry) => !isRecord(entry)))) {
      throw new WidgetSchemaContractError(boundary, `${path}/${key} must contain schema objects`);
    }
  }
  for (const key of SCHEMA_SINGLE_KEYS) {
    const value = node[key];
    const booleanAllowed = key === "additionalProperties" || key === "items";
    if (value !== undefined && !isRecord(value) && (!booleanAllowed || typeof value !== "boolean")) {
      throw new WidgetSchemaContractError(boundary, `${path}/${key} must be a schema object or boolean`);
    }
  }
  if (node.properties !== undefined && !isRecord(node.properties)) {
    throw new WidgetSchemaContractError(boundary, `${path}/properties must be an object`);
  }
  if (node.$defs !== undefined && !isRecord(node.$defs)) {
    throw new WidgetSchemaContractError(boundary, `${path}/$defs must be an object`);
  }
  for (const key of ["maxItems", "maxLength", "maxProperties", "minItems", "minLength", "minProperties"] as const) {
    const value = node[key];
    if (value !== undefined && (!Number.isSafeInteger(value) || (value as number) < 0)) {
      throw new WidgetSchemaContractError(boundary, `${path}/${key} must be a non-negative safe integer`);
    }
  }
  for (const key of ["exclusiveMaximum", "exclusiveMinimum", "maximum", "minimum"] as const) {
    const value = node[key];
    if (value !== undefined && (typeof value !== "number" || !Number.isFinite(value))) {
      throw new WidgetSchemaContractError(boundary, `${path}/${key} must be a finite number`);
    }
  }
  if (
    node.multipleOf !== undefined
    && (typeof node.multipleOf !== "number" || !Number.isFinite(node.multipleOf) || node.multipleOf <= 0)
  ) {
    throw new WidgetSchemaContractError(boundary, `${path}/multipleOf must be a positive finite number`);
  }
  if (node.uniqueItems !== undefined && typeof node.uniqueItems !== "boolean") {
    throw new WidgetSchemaContractError(boundary, `${path}/uniqueItems must be a boolean`);
  }
}

function assertSchemaJsonValue(value: unknown, boundary: string, path: string): void {
  try {
    assertBoundedJsonValue(value, `${boundary} schema keyword`);
  } catch (error) {
    const reason = error instanceof Error ? error.message : "is not JSON";
    throw new WidgetSchemaContractError(boundary, `${path} ${reason}`);
  }
}

function nestedSchemas(
  node: SchemaRecord,
  boundary: string,
  path: string,
): Array<{ readonly node: SchemaRecord; readonly path: string }> {
  const nested: Array<{ readonly node: SchemaRecord; readonly path: string }> = [];
  for (const containerKey of ["$defs", "properties"] as const) {
    const container = node[containerKey];
    if (container === undefined) continue;
    if (!isRecord(container)) {
      throw new WidgetSchemaContractError(boundary, `${path}/${containerKey} must be an object`);
    }
    for (const [key, value] of Object.entries(container)) {
      if (!isRecord(value)) {
        throw new WidgetSchemaContractError(boundary, `${path}/${containerKey}/${escapePointer(key)} must be a schema object`);
      }
      nested.push({
        node: value,
        path: `${path}/${escapePointer(containerKey)}/${escapePointer(key)}`,
      });
    }
  }
  for (const key of SCHEMA_ARRAY_KEYS) {
    const value = node[key];
    if (!Array.isArray(value)) continue;
    value.forEach((entry, index) => {
      if (isRecord(entry)) nested.push({ node: entry, path: `${path}/${key}/${index}` });
    });
  }
  for (const key of SCHEMA_SINGLE_KEYS) {
    const value = node[key];
    if (isRecord(value)) nested.push({ node: value, path: `${path}/${key}` });
  }
  return nested;
}

function assertReferenceGraph(graph: SchemaGraph, boundary: string): void {
  const memo = new Map<SchemaRecord, number>();
  const visiting = new Set<SchemaRecord>();
  const expandedCost = (node: SchemaRecord): number => {
    const known = memo.get(node);
    if (known !== undefined) return known;
    if (visiting.has(node)) {
      throw new WidgetSchemaContractError(boundary, "local reference graph contains a cycle");
    }
    visiting.add(node);
    let cost = 1;
    const edges = [...(graph.children.get(node) ?? [])];
    if (typeof node.$ref === "string") {
      edges.push(resolveReference(graph, node.$ref, boundary));
    }
    for (const edge of edges) {
      cost += expandedCost(edge);
      if (cost > MAX_EXPANDED_SCHEMA_NODES) {
        throw new WidgetSchemaContractError(
          boundary,
          `expanded reference cost exceeds ${MAX_EXPANDED_SCHEMA_NODES}`,
        );
      }
    }
    visiting.delete(node);
    memo.set(node, cost);
    return cost;
  };
  for (const node of graph.paths.values()) expandedCost(node);
}

function validateValue(
  schema: SchemaRecord,
  value: JsonValue,
  path: string,
  graph: SchemaGraph,
  budget: { nodes: number },
  depth: number,
): string[] {
  budget.nodes += 1;
  if (budget.nodes > MAX_INSTANCE_NODES || depth > MAX_INSTANCE_DEPTH) {
    throw new WidgetSchemaValidationError(
      graph.boundary,
      [`${path} exceeds the widget-state validation budget`],
    );
  }
  const issues: string[] = [];
  if (typeof schema.$ref === "string") {
    issues.push(...validateValue(resolveReference(graph, schema.$ref, graph.boundary), value, path, graph, budget, depth + 1));
  }
  const types = schema.type === undefined
    ? undefined
    : typeof schema.type === "string" ? [schema.type] : schema.type;
  if (Array.isArray(types) && !types.some((type) => matchesType(type, value))) {
    issues.push(`${path} has the wrong type`);
    return issues;
  }
  if (Array.isArray(schema.enum) && !schema.enum.some((candidate) => jsonEqual(candidate, value))) {
    issues.push(`${path} is not an allowed value`);
  }
  if ("const" in schema && !jsonEqual(schema.const, value)) {
    issues.push(`${path} does not match the required constant`);
  }

  applyCombinators(schema, value, path, graph, budget, depth, issues);
  if (typeof value === "string") validateString(schema, value, path, issues);
  if (typeof value === "number") validateNumber(schema, value, path, issues);
  if (Array.isArray(value)) validateArray(schema, value, path, graph, budget, depth, issues);
  if (isJsonObject(value)) validateObject(schema, value, path, graph, budget, depth, issues);
  return issues;
}

function applyCombinators(
  schema: SchemaRecord,
  value: JsonValue,
  path: string,
  graph: SchemaGraph,
  budget: { nodes: number },
  depth: number,
  issues: string[],
): void {
  const allOf = schema.allOf;
  if (Array.isArray(allOf)) {
    for (const candidate of allOf) {
      if (isRecord(candidate)) issues.push(...validateValue(candidate, value, path, graph, budget, depth + 1));
    }
  }
  for (const [keyword, expected] of [["anyOf", 1], ["oneOf", 1]] as const) {
    const candidates = schema[keyword];
    if (!Array.isArray(candidates)) continue;
    let matches = 0;
    for (const candidate of candidates) {
      if (isRecord(candidate) && validateValue(candidate, value, path, graph, budget, depth + 1).length === 0) matches += 1;
    }
    if ((keyword === "anyOf" && matches < expected) || (keyword === "oneOf" && matches !== expected)) {
      issues.push(`${path} does not satisfy ${keyword}`);
    }
  }
  if (isRecord(schema.not) && validateValue(schema.not, value, path, graph, budget, depth + 1).length === 0) {
    issues.push(`${path} satisfies a forbidden schema`);
  }
  if (isRecord(schema.if)) {
    const matched = validateValue(schema.if, value, path, graph, budget, depth + 1).length === 0;
    const branch = matched ? schema.then : schema.else;
    if (isRecord(branch)) issues.push(...validateValue(branch, value, path, graph, budget, depth + 1));
    if (branch === false) issues.push(`${path} is rejected by a conditional schema`);
  }
}

function validateString(schema: SchemaRecord, value: string, path: string, issues: string[]): void {
  const length = [...value].length;
  if (typeof schema.minLength === "number" && length < schema.minLength) issues.push(`${path} is shorter than minLength`);
  if (typeof schema.maxLength === "number" && length > schema.maxLength) issues.push(`${path} is longer than maxLength`);
}

function validateNumber(schema: SchemaRecord, value: number, path: string, issues: string[]): void {
  if (!Number.isFinite(value)) {
    issues.push(`${path} must be finite`);
    return;
  }
  if (typeof schema.minimum === "number" && value < schema.minimum) issues.push(`${path} is below minimum`);
  if (typeof schema.maximum === "number" && value > schema.maximum) issues.push(`${path} is above maximum`);
  if (typeof schema.exclusiveMinimum === "number" && value <= schema.exclusiveMinimum) issues.push(`${path} is below exclusiveMinimum`);
  if (typeof schema.exclusiveMaximum === "number" && value >= schema.exclusiveMaximum) issues.push(`${path} is above exclusiveMaximum`);
  if (typeof schema.multipleOf === "number" && schema.multipleOf > 0) {
    const quotient = value / schema.multipleOf;
    if (Math.abs(quotient - Math.round(quotient)) > Number.EPSILON * Math.max(1, Math.abs(quotient))) {
      issues.push(`${path} is not a multipleOf value`);
    }
  }
}

function validateArray(
  schema: SchemaRecord,
  value: readonly JsonValue[],
  path: string,
  graph: SchemaGraph,
  budget: { nodes: number },
  depth: number,
  issues: string[],
): void {
  if (typeof schema.minItems === "number" && value.length < schema.minItems) issues.push(`${path} has too few items`);
  if (typeof schema.maxItems === "number" && value.length > schema.maxItems) issues.push(`${path} has too many items`);
  if (schema.uniqueItems === true) {
    const values = new Set<string>();
    for (const entry of value) {
      const canonical = canonicalJson(entry);
      if (values.has(canonical)) {
        issues.push(`${path} contains duplicate items`);
        break;
      }
      values.add(canonical);
    }
  }
  if (isRecord(schema.items)) {
    value.forEach((entry, index) => {
      issues.push(...validateValue(schema.items as SchemaRecord, entry, `${path}/${index}`, graph, budget, depth + 1));
    });
  } else if (schema.items === false && value.length > 0) {
    issues.push(`${path} does not allow items`);
  }
}

function validateObject(
  schema: SchemaRecord,
  value: Readonly<Record<string, JsonValue>>,
  path: string,
  graph: SchemaGraph,
  budget: { nodes: number },
  depth: number,
  issues: string[],
): void {
  const keys = Object.keys(value);
  if (typeof schema.minProperties === "number" && keys.length < schema.minProperties) issues.push(`${path} has too few properties`);
  if (typeof schema.maxProperties === "number" && keys.length > schema.maxProperties) issues.push(`${path} has too many properties`);
  if (Array.isArray(schema.required)) {
    for (const key of schema.required) {
      if (typeof key === "string" && !Object.hasOwn(value, key)) issues.push(`${path}/${escapePointer(key)} is required`);
    }
  }
  const properties = isRecord(schema.properties) ? schema.properties : {};
  for (const key of keys) {
    const propertySchema = Object.hasOwn(properties, key) ? properties[key] : undefined;
    if (isRecord(propertySchema)) {
      const entry = value[key];
      if (entry !== undefined) issues.push(...validateValue(propertySchema, entry, `${path}/${escapePointer(key)}`, graph, budget, depth + 1));
      continue;
    }
    if (schema.additionalProperties === false) {
      issues.push(`${path}/${escapePointer(key)} is not allowed`);
    } else if (isRecord(schema.additionalProperties)) {
      const entry = value[key];
      if (entry !== undefined) issues.push(...validateValue(schema.additionalProperties, entry, `${path}/${escapePointer(key)}`, graph, budget, depth + 1));
    }
  }
}

function resolveReference(graph: SchemaGraph, reference: string, boundary: string): SchemaRecord {
  const normalized = reference === "#" ? "#" : `#${reference.slice(1)}`;
  const target = graph.paths.get(normalized);
  if (target === undefined) {
    throw new WidgetSchemaContractError(boundary, `unresolved local reference ${reference}`);
  }
  return target;
}

function isLocalReference(value: string): boolean {
  return value === "#" || value.startsWith("#/");
}

function isJsonType(value: unknown): value is string {
  return typeof value === "string" && ["array", "boolean", "integer", "null", "number", "object", "string"].includes(value);
}

function matchesType(type: unknown, value: JsonValue): boolean {
  switch (type) {
    case "array": return Array.isArray(value);
    case "boolean": return typeof value === "boolean";
    case "integer": return typeof value === "number" && Number.isFinite(value) && Number.isInteger(value);
    case "null": return value === null;
    case "number": return typeof value === "number" && Number.isFinite(value);
    case "object": return isJsonObject(value);
    case "string": return typeof value === "string";
    default: return false;
  }
}

function isRecord(value: unknown): value is SchemaRecord {
  if (typeof value !== "object" || value === null || Array.isArray(value)) return false;
  const prototype = Object.getPrototypeOf(value) as unknown;
  return prototype === Object.prototype || prototype === null;
}

function isJsonObject(value: JsonValue): value is Readonly<Record<string, JsonValue>> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function jsonEqual(left: unknown, right: unknown): boolean {
  if (Object.is(left, right)) return true;
  if (Array.isArray(left) && Array.isArray(right)) {
    return left.length === right.length && left.every((entry, index) => jsonEqual(entry, right[index]));
  }
  if (isRecord(left) && isRecord(right)) {
    const leftKeys = Object.keys(left).sort();
    const rightKeys = Object.keys(right).sort();
    return leftKeys.length === rightKeys.length
      && leftKeys.every((key, index) => key === rightKeys[index] && jsonEqual(left[key], right[key]));
  }
  return false;
}

function canonicalJson(value: JsonValue): string {
  if (value === null || typeof value !== "object") return JSON.stringify(value);
  if (Array.isArray(value)) return `[${value.map((entry) => canonicalJson(entry)).join(",")}]`;
  const objectValue = value as Readonly<Record<string, JsonValue>>;
  return `{${Object.keys(objectValue).sort().map((key) => `${JSON.stringify(key)}:${canonicalJson(objectValue[key] as JsonValue)}`).join(",")}}`;
}

function escapePointer(value: string): string {
  return value.replaceAll("~", "~0").replaceAll("/", "~1");
}
