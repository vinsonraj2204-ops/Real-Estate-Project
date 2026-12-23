import assert from "node:assert/strict";
import test from "node:test";
import { formatChatTime, isMissingConversationError, mergeChatMessages } from "./chatHistory.js";

test("chat message timestamps always use Asia/Kolkata", () => {
  assert.equal(formatChatTime("2026-12-23T12:26:00.000Z"), "5:56 pm");
});

test("history merge preserves a long chronological transcript and property cards", () => {
  const localMessages = [];
  const serverMessages = [];

  for (let exchange = 0; exchange < 15; exchange += 1) {
    const userExternalId = `web:message-${exchange}:user`;
    const assistantExternalId = `web:message-${exchange}:assistant`;
    localMessages.push(
      { external_id: userExternalId, role: "user", content: `Question ${exchange}` },
      {
        external_id: assistantExternalId,
        role: "assistant",
        content: `Answer ${exchange}`,
        properties: exchange === 2 ? [{ property_id: "crm-porur-1" }] : [],
      },
    );
    serverMessages.push(
      {
        id: exchange * 2 + 1,
        external_id: userExternalId,
        sequence: exchange * 2 + 1,
        role: "user",
        content: `Question ${exchange}`,
      },
      {
        id: exchange * 2 + 2,
        external_id: assistantExternalId,
        sequence: exchange * 2 + 2,
        role: "assistant",
        content: `Answer ${exchange}`,
        properties: exchange === 2 ? [{ property_id: "crm-porur-1" }] : [],
      },
    );
  }

  const merged = mergeChatMessages(localMessages, serverMessages);

  assert.equal(merged.length, 30);
  assert.deepEqual(merged.map((message) => message.content), serverMessages.map((message) => message.content));
  assert.equal(merged[5].properties[0].property_id, "crm-porur-1");
  assert.equal(mergeChatMessages(merged, serverMessages).length, 30);
});

test("history merge reconciles pre-ID local messages without losing cached cards", () => {
  const cachedCards = [{ property_id: "crm-porur-1" }];
  const merged = mergeChatMessages(
    [{ role: "assistant", content: "Porur homes are available.", properties: cachedCards }],
    [{
      id: 8,
      sequence: 8,
      role: "assistant",
      content: "Porur homes are available.",
      properties: [],
    }],
  );

  assert.equal(merged.length, 1);
  assert.equal(merged[0].id, "server:8");
  assert.deepEqual(merged[0].properties, cachedCards);
});

test("stale conversation recovery only handles a conversation-not-found response", () => {
  assert.equal(isMissingConversationError({
    status: 404,
    rawMessage: "Conversation not found.",
  }), true);
  assert.equal(isMissingConversationError({
    status: 401,
    rawMessage: "The customer chat session is invalid.",
  }), false);
  assert.equal(isMissingConversationError({
    status: 404,
    rawMessage: "Property not found.",
  }), false);
});

test("messages from a recovered conversation follow the retained old conversation", () => {
  const merged = mergeChatMessages(
    [{
      conversation_id: "old-conversation",
      sequence: 20,
      timestamp: "2026-12-23T08:00:00.000Z",
      external_id: "web:old-message:assistant",
      role: "assistant",
      content: "Earlier reply",
    }],
    [{
      conversation_id: "new-conversation",
      sequence: 1,
      timestamp: "2026-12-23T08:01:00.000Z",
      external_id: "web:new-message:assistant",
      role: "assistant",
      content: "Reply in the recovered chat",
    }],
  );

  assert.deepEqual(merged.map((message) => message.content), [
    "Earlier reply",
    "Reply in the recovered chat",
  ]);
});
