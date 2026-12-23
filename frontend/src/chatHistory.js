let nextLocalMessageId = 0;

export function normalizeChatMessages(items) {
  return (Array.isArray(items) ? items : []).map((item) => {
    const externalId = typeof item.external_id === "string" ? item.external_id : undefined;
    const id = externalId
      || (typeof item.id === "number" ? `server:${item.id}` : item.id)
      || `haven-message-${Date.now()}-${nextLocalMessageId++}`;
    return {
      ...item,
      id,
      external_id: externalId,
      sequence: item.sequence ?? (typeof item.id === "number" ? item.id : undefined),
      timestamp: item.timestamp || item.occurred_at || item.created_at || new Date().toISOString(),
      properties: Array.isArray(item.properties) ? item.properties : [],
      actions: Array.isArray(item.actions) ? item.actions : [],
      showSiteVisitAction: item.showSiteVisitAction ?? item.show_site_visit_action ?? false,
    };
  });
}

export function formatChatTime(timestamp) {
  return new Date(timestamp).toLocaleTimeString("en-IN", {
    hour: "numeric",
    minute: "2-digit",
    timeZone: "Asia/Kolkata",
  });
}

function messageKey(message) {
  return message.external_id
    ? `external:${message.external_id}`
    : `id:${message.id}`;
}

function sameRole(first, second) {
  const normalize = (role) => role === "model" ? "assistant" : role;
  return normalize(first.role) === normalize(second.role);
}

export function mergeChatMessages(current, incoming) {
  const merged = [];
  for (const message of normalizeChatMessages(current)) {
    if (!merged.some((item) => messageKey(item) === messageKey(message))) {
      merged.push(message);
    }
  }
  for (const message of normalizeChatMessages(incoming)) {
    let index = merged.findIndex((item) => messageKey(item) === messageKey(message));
    if (index < 0 && Number.isFinite(message.sequence)) {
      index = merged.findIndex((item) => (
        !item.external_id
        && !Number.isFinite(item.sequence)
        && sameRole(item, message)
        && item.content === message.content
      ));
    }
    if (index < 0) {
      merged.push(message);
      continue;
    }
    const previous = merged[index];
    merged[index] = {
      ...previous,
      ...message,
      content: previous.content && message.content && previous.content.startsWith(message.content)
        ? previous.content
        : message.content,
      properties: message.properties.length ? message.properties : previous.properties,
      actions: message.actions.length ? message.actions : previous.actions,
      showSiteVisitAction: message.showSiteVisitAction || previous.showSiteVisitAction,
      sendFailed: false,
    };
  }

  return merged.sort((first, second) => {
    const firstHasSequence = Number.isFinite(first.sequence);
    const secondHasSequence = Number.isFinite(second.sequence);
    if (
      first.conversation_id
      && second.conversation_id
      && first.conversation_id !== second.conversation_id
    ) {
      const firstTimestamp = Date.parse(first.timestamp);
      const secondTimestamp = Date.parse(second.timestamp);
      if (Number.isFinite(firstTimestamp) && Number.isFinite(secondTimestamp)) {
        return firstTimestamp - secondTimestamp;
      }
      return 0;
    }
    if (firstHasSequence && secondHasSequence) return first.sequence - second.sequence;
    if (firstHasSequence) return -1;
    if (secondHasSequence) return 1;
    return 0;
  });
}

export function isMissingConversationError(issue) {
  return issue?.status === 404
    && (
      issue.code === "CONVERSATION_NOT_FOUND"
      || /\bconversation not found\b/i.test(issue.rawMessage || issue.message || "")
    );
}

export function createChatMessageId() {
  return window.crypto.randomUUID();
}

export function createCustomerSessionToken() {
  const bytes = window.crypto.getRandomValues(new Uint8Array(32));
  const binary = Array.from(bytes, (byte) => String.fromCharCode(byte)).join("");
  return window.btoa(binary).replace(/=/g, "").replace(/\+/g, "-").replace(/\//g, "_");
}
