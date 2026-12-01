import assert from "node:assert/strict";
import test from "node:test";

import type { ServiceCatalog } from "../../app-contracts/src/index.ts";
import {
  BrowserHttpError,
  createBrowserPlatform,
  type BrowserHttpClient,
  type EventSourceLike,
} from "../src/index.ts";

test("generated services receive private HTTP transport with header credentials", async () => {
  let client: BrowserHttpClient | undefined;
  const requests: Request[] = [];
  const platform = createBrowserPlatform({
    apiBaseUrl: "https://harness.example.test/api/",
    accessToken: () => "secret-token",
    fetchImpl: async (input, init) => {
      requests.push(new Request(input, init));
      return new Response(JSON.stringify({ id: "task-1" }), {
        status: 200,
        headers: { "content-type": "application/json" },
      });
    },
    eventSourceFactory: () => fakeEventSource(),
    serviceClientFactory: {
      create(nextClient) {
        client = nextClient;
        return {} as ServiceCatalog;
      },
    },
  });

  assert.equal(platform.kind, "browser");
  const body = await client?.request<{ id: string }>({ method: "GET", path: "/tasks/task-1" });
  assert.equal(body?.id, "task-1");
  assert.equal(requests[0]?.headers.get("authorization"), "Bearer secret-token");
  assert.equal(requests[0]?.url.includes("secret-token"), false);
});

test("HTTP errors preserve typed status without exposing transport to widgets", async () => {
  let client: BrowserHttpClient | undefined;
  createBrowserPlatform({
    apiBaseUrl: "https://harness.example.test/",
    fetchImpl: async () =>
      new Response(JSON.stringify({ code: "task.conflict", message: "Revision conflict" }), {
        status: 409,
        headers: { "content-type": "application/json" },
      }),
    eventSourceFactory: () => fakeEventSource(),
    serviceClientFactory: {
      create(nextClient) {
        client = nextClient;
        return {} as ServiceCatalog;
      },
    },
  });

  await assert.rejects(
    () => client!.request({ method: "PATCH", path: "/tasks/task-1", body: { revision: 3 } }),
    (error: unknown) => error instanceof BrowserHttpError && error.status === 409 && error.code === "task.conflict",
  );
});

test("HTTP requests enforce deadlines even when fetch ignores AbortSignal", async () => {
  let client: BrowserHttpClient | undefined;
  createBrowserPlatform({
    apiBaseUrl: "https://harness.example.test/",
    requestTimeoutMs: 10,
    fetchImpl: () => new Promise<Response>(() => undefined),
    eventSourceFactory: () => fakeEventSource(),
    serviceClientFactory: {
      create(nextClient) {
        client = nextClient;
        return {} as ServiceCatalog;
      },
    },
  });

  await assert.rejects(
    () => client!.request({ method: "GET", path: "/tasks/task-1" }),
    (error: unknown) => error instanceof BrowserHttpError
      && error.status === 0
      && error.code === "http.request.timeout"
      && error.message === "Control-plane request timed out",
  );
});

test("HTTP deadlines include a response body that never completes", async () => {
  let client: BrowserHttpClient | undefined;
  createBrowserPlatform({
    apiBaseUrl: "https://harness.example.test/",
    requestTimeoutMs: 10,
    fetchImpl: async () => new Response(new ReadableStream<Uint8Array>({ start: () => undefined })),
    eventSourceFactory: () => fakeEventSource(),
    serviceClientFactory: {
      create(nextClient) {
        client = nextClient;
        return {} as ServiceCatalog;
      },
    },
  });

  await assert.rejects(
    () => client!.request({ method: "GET", path: "/stalled-body" }),
    (error: unknown) => error instanceof BrowserHttpError && error.code === "http.request.timeout",
  );
});

test("caller abort composes with the deadline and returns a fixed typed error", async () => {
  let client: BrowserHttpClient | undefined;
  createBrowserPlatform({
    apiBaseUrl: "https://harness.example.test/",
    requestTimeoutMs: 1_000,
    fetchImpl: () => new Promise<Response>(() => undefined),
    eventSourceFactory: () => fakeEventSource(),
    serviceClientFactory: {
      create(nextClient) {
        client = nextClient;
        return {} as ServiceCatalog;
      },
    },
  });
  const controller = new AbortController();
  const pending = client!.request({ method: "GET", path: "/tasks/task-1", signal: controller.signal });
  controller.abort("caller-private-reason");

  await assert.rejects(
    () => pending,
    (error: unknown) => error instanceof BrowserHttpError
      && error.status === 0
      && error.code === "http.request.aborted"
      && error.message === "Control-plane request was aborted"
      && !error.message.includes("caller-private-reason"),
  );
});

test("HTTP responses reject declared and streamed bodies above the byte cap", async () => {
  const responses = [
    new Response("small", { headers: { "content-length": "4096", "content-type": "text/plain" } }),
    new Response(new ReadableStream<Uint8Array>({
      start(controller) {
        controller.enqueue(new TextEncoder().encode("12345678"));
        controller.enqueue(new TextEncoder().encode("9"));
        controller.close();
      },
    }), { headers: { "content-type": "text/plain" } }),
  ];
  let client: BrowserHttpClient | undefined;
  createBrowserPlatform({
    apiBaseUrl: "https://harness.example.test/",
    maxResponseBytes: 8,
    fetchImpl: async () => responses.shift()!,
    eventSourceFactory: () => fakeEventSource(),
    serviceClientFactory: {
      create(nextClient) {
        client = nextClient;
        return {} as ServiceCatalog;
      },
    },
  });

  for (const path of ["/declared", "/streamed"] as const) {
    await assert.rejects(
      () => client!.request({ method: "GET", path }),
      (error: unknown) => error instanceof BrowserHttpError
        && error.status === 0
        && error.code === "http.response.too-large"
        && error.message === "Control-plane response exceeded the configured byte limit",
    );
  }
});

function fakeEventSource(): EventSourceLike {
  return {
    onopen: null,
    onmessage: null,
    onerror: null,
    close: () => undefined,
  };
}
