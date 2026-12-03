/**
 * Trusted ConversationBinding registry (C3 / C4).
 * Maps OpenCode runtimeSessionId -> authenticated userId + conversationId + agentProfileId.
 * Model parameters can NEVER supply or override userId / sessionId / agentProfileId.
 */

export interface ConversationBinding {
  readonly conversationId: string;
  readonly runtimeSessionId: string;
  readonly userId: string;
  readonly agentProfileId: string;
  readonly status: "active" | "closed";
  readonly createdAt: string;
}

export class BindingStore {
  private readonly byRuntimeSession = new Map<string, ConversationBinding>();

  register(binding: ConversationBinding): void {
    this.byRuntimeSession.set(binding.runtimeSessionId, Object.freeze({ ...binding }));
  }

  resolve(runtimeSessionId: string): ConversationBinding | undefined {
    const binding = this.byRuntimeSession.get(runtimeSessionId);
    if (!binding || binding.status !== "active") {
      return undefined;
    }
    return binding;
  }

  revoke(runtimeSessionId: string): void {
    const existing = this.byRuntimeSession.get(runtimeSessionId);
    if (existing) {
      this.byRuntimeSession.set(
        runtimeSessionId,
        Object.freeze({ ...existing, status: "closed" }),
      );
    }
  }
}
