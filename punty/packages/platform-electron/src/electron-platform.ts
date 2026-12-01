import type { EventSubscription, ServiceCatalog } from "@punty/app-contracts";

export interface ElectronAppMetadata {
  readonly name: string;
  readonly version: string;
  readonly platform: "linux" | "darwin" | "win32";
  readonly dataPlane: {
    readonly controlPlaneOrigin: string;
    readonly authentication: "authenticated" | "not-required" | "unavailable";
    readonly problem?: string;
  };
}

export type ElectronLifecycleEvent =
  | { readonly type: "window.focused" }
  | { readonly type: "window.blurred" }
  | { readonly type: "system.resumed" }
  | { readonly type: "system.suspended" };

export interface ElectronNotificationRequest {
  readonly title: string;
  readonly body: string;
  readonly silent?: boolean;
}

export interface ElectronHostBridge {
  readonly app: {
    getMetadata(): Promise<ElectronAppMetadata>;
  };
  readonly window: {
    minimize(): Promise<void>;
    toggleMaximize(): Promise<void>;
    close(): Promise<void>;
  };
  readonly notifications: {
    show(request: ElectronNotificationRequest): Promise<void>;
  };
  readonly lifecycle: {
    subscribe(listener: (event: ElectronLifecycleEvent) => void): () => void;
  };
}

export interface ElectronHostPlatform {
  readonly kind: "electron";
  readonly bridge: ElectronHostBridge;
  readonly capabilities: ReadonlySet<
    "app.metadata" | "window.controls" | "notifications.show" | "host.lifecycle"
  >;
}

export interface ApplicationDataPlane {
  readonly services: ServiceCatalog;
  readonly events: EventSubscription;
}

export interface ElectronApplicationPlatform extends ElectronHostPlatform {
  readonly data: ApplicationDataPlane;
}

export class InvalidElectronBridgeError extends Error {
  constructor(message: string) {
    super(message);
    this.name = "InvalidElectronBridgeError";
  }
}

export function createElectronHostPlatform(candidate: unknown): ElectronHostPlatform {
  const bridge = validateElectronHostBridge(candidate);
  return Object.freeze({
    kind: "electron" as const,
    bridge,
    capabilities: new Set([
      "app.metadata" as const,
      "window.controls" as const,
      "notifications.show" as const,
      "host.lifecycle" as const,
    ]),
  });
}

export function createElectronApplicationPlatform(
  candidate: unknown,
  data: ApplicationDataPlane,
): ElectronApplicationPlatform {
  const host = createElectronHostPlatform(candidate);
  return Object.freeze({
    ...host,
    data: Object.freeze({ services: data.services, events: data.events }),
  });
}

export function validateElectronHostBridge(candidate: unknown): ElectronHostBridge {
  if (!isRecord(candidate)) {
    throw new InvalidElectronBridgeError("Electron preload bridge is unavailable");
  }
  assertExactKeys(candidate, ["app", "window", "notifications", "lifecycle"], "bridge");
  const app = requireRecord(candidate.app, "bridge.app");
  const windowControls = requireRecord(candidate.window, "bridge.window");
  const notifications = requireRecord(candidate.notifications, "bridge.notifications");
  const lifecycle = requireRecord(candidate.lifecycle, "bridge.lifecycle");
  assertExactFunctionKeys(app, ["getMetadata"], "bridge.app");
  assertExactFunctionKeys(windowControls, ["minimize", "toggleMaximize", "close"], "bridge.window");
  assertExactFunctionKeys(notifications, ["show"], "bridge.notifications");
  assertExactFunctionKeys(lifecycle, ["subscribe"], "bridge.lifecycle");
  return candidate as unknown as ElectronHostBridge;
}

export function assertSafeNotification(
  candidate: unknown,
): ElectronNotificationRequest {
  if (
    !isRecord(candidate) ||
    typeof candidate.title !== "string" ||
    typeof candidate.body !== "string" ||
    (candidate.silent !== undefined && typeof candidate.silent !== "boolean")
  ) {
    throw new Error("Invalid notification request");
  }
  const title = normalizeText(candidate.title, "notification title", 120);
  const body = normalizeText(candidate.body, "notification body", 500);
  return Object.freeze({
    title,
    body,
    ...(candidate.silent === undefined ? {} : { silent: candidate.silent }),
  });
}

function normalizeText(value: string, label: string, maxLength: number): string {
  const normalized = value.trim();
  if (!normalized || normalized.length > maxLength || /[\u0000-\u0008\u000B\u000C\u000E-\u001F]/.test(normalized)) {
    throw new Error(`Invalid ${label}`);
  }
  return normalized;
}

function assertExactFunctionKeys(
  value: Record<string, unknown>,
  expected: readonly string[],
  path: string,
): void {
  assertExactKeys(value, expected, path);
  for (const key of expected) {
    if (typeof value[key] !== "function") {
      throw new InvalidElectronBridgeError(`${path}.${key} must be a function`);
    }
  }
}

function assertExactKeys(
  value: Record<string, unknown>,
  expected: readonly string[],
  path: string,
): void {
  const actual = Object.keys(value).sort();
  const wanted = [...expected].sort();
  if (actual.length !== wanted.length || actual.some((key, index) => key !== wanted[index])) {
    throw new InvalidElectronBridgeError(`${path} exposes unexpected capabilities`);
  }
}

function requireRecord(value: unknown, path: string): Record<string, unknown> {
  if (!isRecord(value)) {
    throw new InvalidElectronBridgeError(`${path} must be an object`);
  }
  return value;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}
