import type {
  CanonicalEvent,
  ProjectionHealth,
  ProjectionKey,
  ProjectionProblem,
  ProjectionReader,
  ProjectionRecord,
} from "@punty/app-contracts";

export interface ProjectionUpdate<T = unknown> {
  readonly key: ProjectionKey;
  readonly data?: T | undefined;
  readonly health?: ProjectionHealth;
  readonly cursor?: string;
  readonly updatedAt?: string;
  readonly problem?: ProjectionProblem | undefined;
}

export type ProjectionReducer = (
  current: ProjectionRecord<unknown> | undefined,
  event: CanonicalEvent,
) => ProjectionUpdate | readonly ProjectionUpdate[] | undefined;

export interface ProjectionStoreSnapshot {
  readonly cursor?: string;
  readonly records: ReadonlyMap<ProjectionKey, ProjectionRecord<unknown>>;
}

interface Subscription {
  readonly keys: ReadonlySet<ProjectionKey>;
  readonly listener: () => void;
}

export class ProjectionReducerRegistry {
  readonly #reducers = new Map<string, ProjectionReducer>();

  register(eventType: string, reducer: ProjectionReducer): void {
    if (!eventType.trim()) {
      throw new Error("Projection reducer event type cannot be empty");
    }
    if (this.#reducers.has(eventType)) {
      throw new Error(`Projection reducer already registered for ${eventType}`);
    }
    this.#reducers.set(eventType, reducer);
  }

  replace(eventType: string, reducer: ProjectionReducer): void {
    if (!this.#reducers.has(eventType)) {
      throw new Error(`Cannot replace missing projection reducer for ${eventType}`);
    }
    this.#reducers.set(eventType, reducer);
  }

  resolve(eventType: string): ProjectionReducer | undefined {
    return this.#reducers.get(eventType);
  }

  eventTypes(): readonly string[] {
    return Object.freeze([...this.#reducers.keys()].sort());
  }
}

export class InMemoryProjectionStore implements ProjectionReader {
  readonly #records = new Map<ProjectionKey, ProjectionRecord<unknown>>();
  readonly #subscriptions = new Set<Subscription>();
  readonly #seenEventIds = new Set<string>();
  readonly #seenEventOrder: string[] = [];
  readonly #reducers: ProjectionReducerRegistry;
  readonly #seenEventLimit: number;
  #cursor: string | undefined;

  constructor(reducers = new ProjectionReducerRegistry(), seenEventLimit = 10_000) {
    if (!Number.isSafeInteger(seenEventLimit) || seenEventLimit < 1) {
      throw new Error("seenEventLimit must be a positive integer");
    }
    this.#reducers = reducers;
    this.#seenEventLimit = seenEventLimit;
  }

  read<T = unknown>(key: ProjectionKey): ProjectionRecord<T> | undefined {
    return this.#records.get(key) as ProjectionRecord<T> | undefined;
  }

  select<TSource, TResult>(
    key: ProjectionKey,
    selector: (value: TSource | undefined, record: ProjectionRecord<TSource> | undefined) => TResult,
  ): TResult {
    const record = this.read<TSource>(key);
    return selector(record?.data, record);
  }

  subscribe(keys: readonly ProjectionKey[], listener: () => void): () => void {
    const subscription: Subscription = {
      keys: new Set(keys),
      listener,
    };
    this.#subscriptions.add(subscription);
    return () => this.#subscriptions.delete(subscription);
  }

  publish<T>(update: ProjectionUpdate<T>): ProjectionRecord<T> {
    const previous = this.read<T>(update.key);
    const hasData = Object.prototype.hasOwnProperty.call(update, "data");
    const hasProblem = Object.prototype.hasOwnProperty.call(update, "problem");
    const nextCursor = update.cursor ?? previous?.cursor;
    const nextUpdatedAt = update.updatedAt ?? previous?.updatedAt;
    const next: ProjectionRecord<T> = Object.freeze({
      key: update.key,
      health: update.health ?? previous?.health ?? "ready",
      revision: (previous?.revision ?? 0) + 1,
      ...(nextCursor === undefined ? {} : { cursor: nextCursor }),
      ...(nextUpdatedAt === undefined ? {} : { updatedAt: nextUpdatedAt }),
      ...(hasData
        ? update.data === undefined
          ? {}
          : { data: freezeProjection(update.data) }
        : previous?.data !== undefined
          ? { data: previous.data }
          : {}),
      ...(hasProblem
        ? update.problem === undefined
          ? {}
          : { problem: Object.freeze({ ...update.problem }) }
        : previous?.problem !== undefined
          ? { problem: previous.problem }
          : {}),
    });
    this.#records.set(update.key, next as ProjectionRecord<unknown>);
    this.#notify(new Set([update.key]));
    return next;
  }

  setHealth(key: ProjectionKey, health: ProjectionHealth, problem?: ProjectionProblem): void {
    this.publish({ key, health, ...(problem === undefined ? {} : { problem }) });
  }

  apply(event: CanonicalEvent): boolean {
    if (this.#seenEventIds.has(event.eventId)) {
      return false;
    }
    this.#remember(event.eventId);
    this.#cursor = event.cursor;
    const reducer = this.#reducers.resolve(event.eventType);
    if (reducer === undefined) {
      return false;
    }
    const current = event.resource === undefined ? undefined : this.#records.get(event.resource.projection);
    const result = reducer(current, event);
    if (result === undefined) {
      return true;
    }
    const updates = Array.isArray(result) ? result : [result];
    const changed = new Set<ProjectionKey>();
    for (const update of updates) {
      const previous = this.#records.get(update.key);
      const next: ProjectionRecord<unknown> = Object.freeze({
        key: update.key,
        health: update.health ?? previous?.health ?? "ready",
        revision: (previous?.revision ?? 0) + 1,
        cursor: update.cursor ?? event.cursor,
        updatedAt: update.updatedAt ?? event.occurredAt,
        ...(Object.prototype.hasOwnProperty.call(update, "data")
          ? update.data === undefined
            ? {}
            : { data: freezeProjection(update.data) }
          : previous?.data !== undefined
            ? { data: previous.data }
            : {}),
        ...(Object.prototype.hasOwnProperty.call(update, "problem")
          ? update.problem === undefined
            ? {}
            : { problem: Object.freeze({ ...update.problem }) }
          : previous?.problem !== undefined
            ? { problem: previous.problem }
            : {}),
      });
      this.#records.set(update.key, next);
      changed.add(update.key);
    }
    this.#notify(changed);
    return true;
  }

  snapshot(): ProjectionStoreSnapshot {
    return Object.freeze({
      ...(this.#cursor === undefined ? {} : { cursor: this.#cursor }),
      records: new Map(this.#records),
    });
  }

  restore(snapshot: ProjectionStoreSnapshot): void {
    const changed = new Set<ProjectionKey>(this.#records.keys());
    this.#records.clear();
    for (const [key, record] of snapshot.records) {
      this.#records.set(key, freezeProjection(record));
      changed.add(key);
    }
    this.#cursor = snapshot.cursor;
    this.#seenEventIds.clear();
    this.#seenEventOrder.length = 0;
    this.#notify(changed);
  }

  #remember(eventId: string): void {
    this.#seenEventIds.add(eventId);
    this.#seenEventOrder.push(eventId);
    while (this.#seenEventOrder.length > this.#seenEventLimit) {
      const expired = this.#seenEventOrder.shift();
      if (expired !== undefined) {
        this.#seenEventIds.delete(expired);
      }
    }
  }

  #notify(changed: ReadonlySet<ProjectionKey>): void {
    for (const subscription of [...this.#subscriptions]) {
      if (
        subscription.keys.size === 0 ||
        [...subscription.keys].some((key) => changed.has(key))
      ) {
        subscription.listener();
      }
    }
  }
}

function freezeProjection<T>(value: T): T {
  return freezeValue(structuredClone(value));
}

function freezeValue<T>(value: T): T {
  if (value === null || typeof value !== "object" || Object.isFrozen(value)) {
    return value;
  }
  if (Array.isArray(value)) {
    for (const item of value) {
      freezeValue(item);
    }
    return Object.freeze(value) as T;
  }
  for (const item of Object.values(value as Record<string, unknown>)) {
    freezeValue(item);
  }
  return Object.freeze(value);
}
