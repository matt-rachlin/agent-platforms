export interface RegistryEntry {
  readonly id: string;
  readonly version: string;
  readonly deprecated?: {
    readonly since: string;
    readonly replacementId?: string;
    readonly removalVersion?: string;
  } | undefined;
}

export interface RegistrySnapshot<TEntry extends RegistryEntry> {
  readonly name: string;
  readonly revision: number;
  readonly entries: readonly TEntry[];
}

export class DuplicateRegistrationError extends Error {
  constructor(registryName: string, id: string) {
    super(`${registryName} already contains registration ${id}`);
    this.name = "DuplicateRegistrationError";
  }
}

export class MissingRegistrationError extends Error {
  constructor(registryName: string, id: string) {
    super(`${registryName} has no registration ${id}`);
    this.name = "MissingRegistrationError";
  }
}

export class AuthoritativeRegistry<TEntry extends RegistryEntry> {
  readonly #name: string;
  readonly #entries = new Map<string, TEntry>();
  #revision = 0;

  constructor(name: string) {
    this.#name = name;
  }

  get name(): string {
    return this.#name;
  }

  get revision(): number {
    return this.#revision;
  }

  register(entry: TEntry): void {
    assertEntry(entry);
    if (this.#entries.has(entry.id)) {
      throw new DuplicateRegistrationError(this.#name, entry.id);
    }
    this.#entries.set(entry.id, Object.freeze(entry));
    this.#revision++;
  }

  registerAll(entries: readonly TEntry[]): void {
    const incomingIds = new Set<string>();
    for (const entry of entries) {
      assertEntry(entry);
      if (incomingIds.has(entry.id) || this.#entries.has(entry.id)) {
        throw new DuplicateRegistrationError(this.#name, entry.id);
      }
      incomingIds.add(entry.id);
    }
    for (const entry of entries) {
      this.#entries.set(entry.id, Object.freeze(entry));
      this.#revision++;
    }
  }

  replace(entry: TEntry): TEntry {
    assertEntry(entry);
    const previous = this.#entries.get(entry.id);
    if (previous === undefined) {
      throw new MissingRegistrationError(this.#name, entry.id);
    }
    this.#entries.set(entry.id, Object.freeze(entry));
    this.#revision++;
    return previous;
  }

  resolve(id: string): TEntry | undefined {
    return this.#entries.get(id);
  }

  require(id: string): TEntry {
    const entry = this.resolve(id);
    if (entry === undefined) {
      throw new MissingRegistrationError(this.#name, id);
    }
    return entry;
  }

  has(id: string): boolean {
    return this.#entries.has(id);
  }

  list(): readonly TEntry[] {
    return Object.freeze([...this.#entries.values()].sort((left, right) => left.id.localeCompare(right.id)));
  }

  snapshot(): RegistrySnapshot<TEntry> {
    return Object.freeze({
      name: this.#name,
      revision: this.#revision,
      entries: this.list(),
    });
  }
}

function assertEntry(entry: RegistryEntry): void {
  if (!entry.id.trim()) {
    throw new Error("Registry entry id cannot be empty");
  }
  if (!entry.version.trim()) {
    throw new Error(`Registry entry ${entry.id} must declare a version`);
  }
}
