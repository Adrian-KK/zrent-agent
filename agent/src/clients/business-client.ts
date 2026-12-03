/**
 * Controlled HTTP client from ZRent Agent runtime to FastAPI business backend.
 * Always injects server-held service token + ConversationBinding runtimeSessionId,
 * enforces per-tool deadlines, and propagates AbortSignal.
 */
import type { ConversationBinding } from "./bindings.ts";

export interface BusinessClientConfig {
  readonly baseUrl: string;
  readonly serviceToken: string;
  readonly defaultTimeoutMs?: number;
}

export interface HttpJsonResult {
  readonly status: number;
  readonly ok: boolean;
  readonly body: Record<string, unknown>;
}

export class BusinessClientError extends Error {
  readonly code: string;
  readonly retryable: boolean;
  readonly status?: number;

  constructor(code: string, message: string, retryable: boolean, status?: number) {
    super(message);
    this.name = "BusinessClientError";
    this.code = code;
    this.retryable = retryable;
    this.status = status;
  }
}

export class BusinessClient {
  private readonly baseUrl: string;
  private readonly serviceToken: string;
  private readonly defaultTimeoutMs: number;

  constructor(config: BusinessClientConfig) {
    this.baseUrl = config.baseUrl.replace(/\/+$/, "");
    this.serviceToken = config.serviceToken;
    this.defaultTimeoutMs = config.defaultTimeoutMs ?? 5000;
  }

  async request(options: {
    method: "GET" | "POST" | "PATCH";
    path: string;
    binding?: ConversationBinding;
    idempotencyKey?: string;
    body?: unknown;
    timeoutMs?: number;
    signal?: AbortSignal;
    traceId?: string;
  }): Promise<HttpJsonResult> {
    const timeoutMs = options.timeoutMs ?? this.defaultTimeoutMs;
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(new Error("tool_timeout")), timeoutMs);

    const onParentAbort = () => controller.abort(options.signal?.reason);
    if (options.signal) {
      if (options.signal.aborted) {
        clearTimeout(timer);
        throw new BusinessClientError("tool_timeout", "调用已取消。", false);
      }
      options.signal.addEventListener("abort", onParentAbort, { once: true });
    }

    const headers: Record<string, string> = {
      Accept: "application/json",
    };
    if (options.binding) {
      headers["X-ZRent-Service-Token"] = this.serviceToken;
      headers["X-ZRent-Runtime-Session-Id"] = options.binding.runtimeSessionId;
    }
    if (options.idempotencyKey) {
      headers["Idempotency-Key"] = options.idempotencyKey;
    }
    if (options.traceId) {
      headers["X-Trace-Id"] = options.traceId;
    }
    if (options.body !== undefined) {
      headers["Content-Type"] = "application/json";
    }

    try {
      const resp = await fetch(`${this.baseUrl}${options.path}`, {
        method: options.method,
        headers,
        body: options.body !== undefined ? JSON.stringify(options.body) : undefined,
        signal: controller.signal,
      });
      const text = await resp.text();
      let parsed: Record<string, unknown>;
      try {
        parsed = text ? (JSON.parse(text) as Record<string, unknown>) : {};
      } catch {
        throw new BusinessClientError("service_error", "后端返回了非 JSON 响应。", true, resp.status);
      }
      return { status: resp.status, ok: resp.ok, body: parsed };
    } catch (err) {
      if (err instanceof BusinessClientError) throw err;
      if (controller.signal.aborted) {
        throw new BusinessClientError("tool_timeout", "业务接口请求超时或已中止。", true);
      }
      throw new BusinessClientError("service_error", "无法连接 ZRent 业务后端。", true);
    } finally {
      clearTimeout(timer);
      options.signal?.removeEventListener("abort", onParentAbort);
    }
  }

  async lookupOperation(
    binding: ConversationBinding,
    operationId: string,
    action: string,
    timeoutMs = 5000,
  ): Promise<HttpJsonResult> {
    const query = new URLSearchParams({ action }).toString();
    return this.request({
      method: "GET",
      path: `/api/internal/agent/operations/${encodeURIComponent(operationId)}?${query}`,
      binding,
      timeoutMs,
    });
  }
}
