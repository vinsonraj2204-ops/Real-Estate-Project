import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import PropertyWorkspace from "./PropertyWorkspace.jsx";
import WelcomeLanding from "./WelcomeLanding.jsx";
import {
  indiaDate,
  isFutureKolkataDateTime,
  kolkataDateTimeToIso,
  parseVisitDate,
  parseVisitTime,
} from "./bookingDateTime.js";
import {
  createChatMessageId,
  createCustomerSessionToken,
  formatChatTime,
  isMissingConversationError,
  mergeChatMessages,
  normalizeChatMessages,
} from "./chatHistory.js";
import {
  ArrowDown, ArrowDownLeft, ArrowUpRight, BadgeIndianRupee, BedDouble, Building2,
  CalendarDays, Check, ChevronDown, ChevronLeft, ChevronRight, CircleHelp, Clock3,
  Copy, Eye, Home, LayoutDashboard, LoaderCircle, LockKeyhole, MapPin,
  Menu, MessageCircle, Plus, Search, Send, SlidersHorizontal, Sparkles, Users,
  WandSparkles, X,
} from "lucide-react";

const configuredApiBase = import.meta.env.VITE_API_URL?.trim();
const API_BASE = configuredApiBase
  ? configuredApiBase.replace(/\/+$/, "")
  : import.meta.env.DEV
    ? "http://localhost:8000"
    : "";
const BOOKING_ORGANIZATION_ID = import.meta.env.VITE_PUBLIC_ORGANIZATION_ID?.trim() || "";
const CHATBOT_NAME = "HAVEN";
const CHAT_WELCOME_MESSAGE = "Hi! Welcome to HAVEN. How can I help you today?";
const TELEGRAM_USERNAME = "@SHINECOREX_CRM_BOT";
const TELEGRAM_LINK = "https://t.me/SHINECOREX_CRM_BOT";
const initialMessages = [];
const suggestions = [
  "Find properties in Chennai",
  "Show 2 BHK apartments",
  "Properties under ₹50 lakhs",
  "Find properties in Bangalore",
  "Schedule a property visit",
];
const chatWelcomeSuggestions = [
  {
    title: "Buy a Property",
    description: "Find a home that fits your plans.",
    prompt: "I'm looking to buy a property",
    icon: Home,
  },
  {
    title: "Rent a Property",
    description: "Explore rentals for your next chapter.",
    prompt: "I'm looking to rent a property",
    icon: Building2,
  },
  {
    title: "Explore Locations",
    description: "Discover places to put down roots.",
    prompt: "Help me explore locations",
    icon: MapPin,
  },
  {
    title: "Schedule a Site Visit",
    description: "Arrange a visit to a property.",
    prompt: "I'd like to schedule a site visit",
    icon: CalendarDays,
  },
];
const statuses = ["New", "Contacted", "Qualified", "Site Visit Scheduled", "Converted", "Lost"];
const customerSessionKey = (conversationId) => `haven:customer-chat-session:${conversationId}`;
const CHAT_STATE_KEY = "haven:chat-state:v1";
const CHAT_HISTORY_KEY = "haven:chat-history:v1";
const INVENTORY_CACHE_KEY = "haven:inventory:v1";

function readInventoryCache() {
  try {
    const saved = sessionStorage.getItem(INVENTORY_CACHE_KEY);
    if (!saved) return null;

    const cache = JSON.parse(saved);
    if (
      !cache
      || !Array.isArray(cache.properties)
      || !cache.counts
      || !Number.isInteger(cache.total)
      || !Number.isInteger(cache.counts.demo)
      || !Number.isInteger(cache.counts.crm)
      || !cache.properties.every((property) => (
        property
        && typeof property === "object"
        && (typeof property.property_ref === "string" || typeof property.id === "string")
      ))
    ) {
      throw new Error("Cached inventory has an invalid shape.");
    }

    return cache;
  } catch (issue) {
    console.warn("Could not read cached Haven inventory.", issue);
    return null;
  }
}

function writeInventoryCache(snapshot) {
  try {
    sessionStorage.setItem(INVENTORY_CACHE_KEY, JSON.stringify(snapshot));
  } catch (issue) {
    console.warn("Could not save Haven inventory cache.", issue);
  }
}

function readChatState() {
  try {
    const saved = sessionStorage.getItem(CHAT_STATE_KEY);
    if (!saved) return null;
    const state = JSON.parse(saved);
    if (
      !state?.conversationId
      && Array.isArray(state.messages)
      && state.messages.length === 1
      && state.messages[0]?.role === "assistant"
      && /^Hi! I(?:'m| am) from RE Firm\./i.test(state.messages[0].content || "")
    ) {
      return { ...state, messages: [] };
    }
    return state;
  } catch {
    return null;
  }
}

function customerFacingError(message, fallback = "This request could not be completed. Please try again.") {
  if (
    typeof message !== "string"
    || /shinecorex|crm|gemini|google|failed to fetch|network|request failed/i.test(message)
  ) {
    return fallback;
  }
  return message;
}

function chatStateValue(name, initialValue) {
  const state = readChatState();
  return state && state[name] !== undefined ? state[name] : initialValue;
}

function chatMessageSender(item) {
  const sender = String(item.sender ?? item.direction ?? item.role ?? "").toLowerCase();
  if (["employee", "agent", "staff", "outbound", "sent", "own", "self"].includes(sender)) return "employee";
  if (["assistant", "ai", "bot", "model"].includes(sender)) return "assistant";
  return "customer";
}

function readChatHistory() {
  try {
    const saved = sessionStorage.getItem(CHAT_HISTORY_KEY);
    const history = saved ? JSON.parse(saved) : [];
    return Array.isArray(history) ? history : [];
  } catch {
    return [];
  }
}

function getListingsPresentation(status, counts, demoListingsEnabled) {
  const liveCount = Number(counts.crm || 0);
  const sampleCount = demoListingsEnabled ? Number(counts.demo || 0) : 0;
  if (status === "loading") {
    return {
      badge: "CHECKING LISTINGS",
      profile: "Checking property listings",
      conversation: "Checking property inventory…",
      tone: "is-checking",
    };
  }
  if (status === "unavailable") {
    return {
      badge: "INVENTORY OFFLINE",
      profile: "Live property inventory unavailable",
      conversation: sampleCount
        ? `Live inventory unavailable · ${sampleCount} sample listings`
        : "Live property inventory unavailable",
      tone: "is-unavailable",
    };
  }
  if (status === "not_configured") {
    return sampleCount
      ? {
        badge: "SAMPLE LISTINGS ONLY",
        profile: `${sampleCount} sample listings · live inventory not configured`,
        conversation: `Showing ${sampleCount} sample listings · live inventory not configured`,
        tone: "is-unavailable",
      }
      : {
        badge: "LIVE INVENTORY NOT SET",
        profile: "Live property inventory not configured",
        conversation: "Live property inventory is not configured",
        tone: "is-unavailable",
      };
  }
  if (liveCount > 0) {
    return {
      badge: "LIVE LISTINGS AVAILABLE",
      profile: `${liveCount} live listing${liveCount === 1 ? "" : "s"} available`,
      conversation: `Browsing ${liveCount} live listing${liveCount === 1 ? "" : "s"}`,
      tone: "is-connected",
    };
  }
  if (sampleCount > 0) {
    return {
      badge: "SAMPLE LISTINGS ONLY",
      profile: `${sampleCount} sample listings · no live matches`,
      conversation: `No live matches · ${sampleCount} sample listings`,
      tone: "is-unavailable",
    };
  }
  return {
    badge: "NO LISTINGS",
    profile: "No property listings currently available",
    conversation: "No property listings currently available",
    tone: "is-unavailable",
  };
}

function listingLocation(property) {
  const location = property.location || property.locality || property.full_address || "Location not provided";
  const city = property.city;
  return city && !location.toLowerCase().includes(city.toLowerCase())
    ? `${location}, ${city}`
    : location;
}

function serializeBookingDraft(bookingFlow) {
  if (!bookingFlow || bookingFlow.status === "confirmed") return null;
  const property = bookingFlow.property;
  const propertySource = property?.property_source
    || (property?.demo_data === true || property?.source === "haven_demo" ? "LOCAL_AI" : "CRM");
  const propertyId = property?.original_source_property_id || property?.property_id || property?.id;
  const price = Number(property?.price);
  const propertyType = property?.property_type || property?.type;
  const location = property && (property.location || property.locality || property.full_address);
  if (!property || !propertyId || !property.name || !propertyType || !location || !Number.isFinite(price)) return null;

  return {
    status: bookingFlow.status === "confirming" ? "summary" : bookingFlow.status,
    step: bookingFlow.status === "confirming" ? "summary" : bookingFlow.step || "summary",
    property: {
      property_id: propertyId,
      property_name: property.name,
      location: listingLocation(property),
      price,
      property_type: propertyType,
      image_url: property.image_url || null,
      property_source: propertySource,
      original_source_property_id: propertyId,
    },
    answers: {
      name: bookingFlow.answers?.name || "",
      phone: bookingFlow.answers?.phone || "",
      email: bookingFlow.answers?.email || "",
      date: bookingFlow.answers?.date || "",
      time: bookingFlow.answers?.time || "",
      meeting_location: bookingFlow.answers?.meeting_location || "",
    },
    availability_status: bookingFlow.availabilityStatus === "Verified Available"
      ? "Verified Available"
      : "Not Yet Verified",
    transcript: (bookingFlow.transcript || []).map(({ role, content }) => ({ role, content })),
  };
}

function restoreBookingDraft(draft) {
  const snapshot = draft.property;
  const property = {
    id: snapshot.property_source === "LOCAL_AI" ? snapshot.original_source_property_id : null,
    property_id: snapshot.property_source === "CRM" ? snapshot.original_source_property_id : null,
    original_source_property_id: snapshot.original_source_property_id,
    property_source: snapshot.property_source,
    name: snapshot.property_name,
    location: snapshot.location,
    price: snapshot.price,
    property_type: snapshot.property_type,
    image_url: snapshot.image_url,
  };
  const status = draft.status === "confirming" ? "summary" : draft.status;
  return {
    property,
    step: status === "summary" ? "summary" : draft.step,
    answers: draft.answers,
    availabilityStatus: draft.availability_status,
    status,
    booking: null,
    chatRequested: false,
    transcript: draft.transcript || [],
  };
}

function isSiteVisitIntent(message) {
  return /\b(site[\s-]?visit|property visit|(?:book|schedule|arrange|request|plan).{0,35}\bvisit\b|\bvisit\b.{0,50}\b(?:property|home|listing)\b|\bsee\b.{0,50}\b(?:property|home|listing)\b)/i.test(message);
}

function isHumanAssistanceIntent(message) {
  return /\b(?:human|employee|team|specialist|representative|someone|call me|contact me|speak with|talk to)\b/i.test(message);
}

function parseBookingAnswers(message, property) {
  const answers = {};
  const name = message.match(/\b(?:my name is|name is|i am|i'm)\s+([a-z][a-z.'-]*(?:\s+[a-z][a-z.'-]*){0,3})/i)?.[1]?.trim();
  if (name && !/^(?:interested|looking|trying|planning|hoping|happy)\b/i.test(name)) answers.name = name;

  const email = message.match(/\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b/i)?.[0];
  if (email) answers.email = email;

  const phoneMatches = message.match(/(?:\+\s*)?\d[\d\s()-]{8,}\d/g) || [];
  const phone = phoneMatches.find((candidate) => {
    const digits = candidate.replace(/\D/g, "");
    return digits.length >= 10 && digits.length <= 15;
  });
  if (phone) answers.phone = phone.trim();

  const parsedDate = parseVisitDate(message);
  if (parsedDate.value && parsedDate.value >= indiaDate()) answers.date = parsedDate.value;
  else if (parsedDate.value || parsedDate.ambiguous || parsedDate.clarification) {
    answers.dateClarification = parsedDate.clarification || "That date has passed. Which upcoming date would you prefer?";
  }

  const parsedTime = parseVisitTime(message);
  if (parsedTime.value) answers.time = parsedTime.value;
  else if (
    parsedTime.clarification
    && /\b(?:am|pm|morning|afternoon|evening|noon|midnight|around|about|between|at\s+\d)\b/i.test(message)
  ) {
    answers.timeClarification = parsedTime.clarification;
  }
  if (answers.date && answers.time && !isFutureKolkataDateTime(answers.date, answers.time)) {
    answers.time = "";
    answers.timeClarification = "That time has already passed. What future time would be convenient?";
  }

  const meeting = message.match(/\b(?:meeting\s+(?:location|place)|meet(?:ing)?\s+me\s+at|meet(?:ing)?\s+at)\s*:?\s*(?:(?:is|at|in)\s+)?([^,.!?;]+)/i)?.[1]?.trim().replace(/^["']|["']$/g, "");
  if (meeting) answers.meeting_location = meeting;
  else if (/\b(?:directly|at the property|property location)\b/i.test(message)) {
    answers.meeting_location = listingLocation(property);
  }
  return answers;
}

function money(value, type = "sale") {
  if (type === "rent") return `₹${Number(value).toLocaleString("en-IN")} / mo`;
  if (value >= 10000000) return `₹${(value / 10000000).toFixed(value % 10000000 ? 2 : 0)} Cr`;
  return `₹${(value / 100000).toFixed(value % 100000 ? 1 : 0)} L`;
}

function displayScalar(value) {
  return typeof value === "string" || (typeof value === "number" && Number.isFinite(value))
    ? String(value)
    : "";
}

function timeLabel(value) {
  if (!value) return "Just now";
  const date = new Date(value);
  return date.toLocaleDateString("en-IN", { day: "numeric", month: "short", year: "numeric" });
}

function sortDirectionLabel(sortBy, order) {
  if (sortBy === "created_at" || sortBy === "updated_at") {
    return order === "asc" ? "Oldest first" : "Newest first";
  }
  return order === "asc" ? "Ascending" : "Descending";
}

function dateTimeLabel(value) {
  if (!value) return "—";
  return new Date(value).toLocaleString("en-IN", {
    day: "numeric", month: "short", year: "numeric", hour: "2-digit", minute: "2-digit",
  });
}

function normalizeMarkdown(value) {
  return String(value || "")
    .replace(/\r\n?/g, "\n")
    .replace(/\\+([*_`#>\[\]()])/g, "$1");
}

function sanitizeAssistantText(value) {
  return String(value || "")
    .replace(/\bShinecoreX\s+CRM(?:\s+Property)?(?:\s+(?:Assistant|Bot))?\b/gi, "HAVEN")
    .replace(/\bShinecoreX\b/gi, "HAVEN")
    .replace(/\b(?:Powered\s+by\s+)?(?:Google\s+)?Gemini(?:\s+AI)?(?:\s+powered)?\b/gi, "HAVEN")
    .replace(/\b(?:HAVEN\s+AI|Haven\s+AI|AI[- ](?:Chatbot|Assistant)|AI-powered)\b/gi, "HAVEN")
    .replace(/\bCRM\b/gi, "HAVEN")
    .replace(/\bHAVEN\s+powered\b/gi, "HAVEN")
    .replace(/[ \t]{2,}/g, " ");
}

function MarkdownMessage({ children }) {
  return (
    <div className="markdown-content">
      <ReactMarkdown remarkPlugins={[remarkGfm]}>{sanitizeAssistantText(normalizeMarkdown(children))}</ReactMarkdown>
    </div>
  );
}

async function request(path, options = {}, adminKey = "") {
  if (!API_BASE) {
    throw new Error("HAVEN is temporarily unavailable. Please try again later.");
  }
  const response = await fetch(`${API_BASE}${path}`, {
    ...options,
    headers: {
      "Content-Type": "application/json",
      ...(adminKey ? { "X-Admin-Key": adminKey } : {}),
      ...options.headers,
    },
  });
  if (!response.ok) {
    const body = await response.json().catch(() => ({}));
    const detail = body.detail;
    const rawMessage = typeof detail === "string"
      ? detail
      : detail?.message || `Request failed (${response.status})`;
    const message = customerFacingError(rawMessage);
    const issue = new Error(message);
    issue.status = response.status;
    issue.code = typeof detail === "object" ? detail?.code : body.code;
    issue.rawMessage = rawMessage;
    issue.conversation_id = body.conversation_id;
    issue.customer_session_token = body.customer_session_token;
    throw issue;
  }
  return response.json();
}

function PropertyCard({ property, onViewDetails, onRequestVisit, onSelectProperty, isSelected = false }) {
  const isPlot = /\b(?:plot|land)\b/i.test(property.property_type || "");
  const isDemoListing = property.demo_data === true || property.source === "haven_demo";
  return (
    <article className="property-card">
      <div className="property-photo">
        {property.image_url
          ? <img src={property.image_url} alt={property.name} loading="lazy" />
          : <div className="property-image-placeholder"><Building2 size={28} /></div>}
        <span className="crm-pill">{isDemoListing ? "HAVEN SAMPLE LISTING" : "CRM LISTING"}</span>
        <button className="photo-open" aria-label="View listing"><ArrowUpRight size={17} /></button>
      </div>
      <div className="property-info">
        <div className="property-price">{money(property.price, property.transaction_type)}</div>
        <h3>{property.name}</h3>
        <div className="property-type">
          {isPlot ? property.property_type : `${property.bhk || "—"} BHK ${property.furnishing ? `${property.furnishing} ` : ""}${property.property_type}`}
        </div>
        <div className="property-location"><MapPin size={14} /> {listingLocation(property)}</div>
        <div className="property-specs">
          {!isPlot && <span><BedDouble size={15} /> {property.bhk || "—"} BHK</span>}
          <span><Home size={15} /> {Number(property.square_feet || 0).toLocaleString("en-IN")} sqft</span>
          <span>{(property.amenities || []).slice(0, 3).join(" · ")}</span>
        </div>
        {property.match_reasons?.length > 0 && (
          <div className="property-match-reasons">Matches: {property.match_reasons.join(" · ")}</div>
        )}
        <div className="property-card-foot">
          <span className="availability-dot" /> {property.availability} <span className="dot-sep">·</span> {property.possession_date}
        </div>
        <div className="property-card-actions">
          {onViewDetails && <button className="property-details-link" onClick={() => onViewDetails(property)}>View Details <ArrowUpRight size={14} /></button>}
          {onSelectProperty && (
            <button
              className="property-details-link"
              type="button"
              onClick={() => onSelectProperty(property)}
              disabled={isSelected}
            >
              {isSelected ? "Selected" : "Select property"}
            </button>
          )}
          {onRequestVisit && (
            <button className="property-visit-link" type="button" onClick={() => onRequestVisit(property)}>
              <CalendarDays size={14} /> Book Site Visit
            </button>
          )}
        </div>
      </div>
    </article>
  );
}

function TelegramConnectionCard({
  compact = false,
  booking = false,
  username = TELEGRAM_USERNAME,
  link = TELEGRAM_LINK,
}) {
  const [copyStatus, setCopyStatus] = useState("");
  const displayUsername = username.startsWith("@") ? username : `@${username}`;

  async function copyUsername() {
    try {
      if (!navigator.clipboard?.writeText) {
        setCopyStatus("Clipboard access is unavailable. Select the username to copy it.");
        return;
      }
      await navigator.clipboard.writeText(displayUsername);
      setCopyStatus("Username copied.");
    } catch (issue) {
      setCopyStatus("Could not copy the username. Select it and copy it manually.");
    }
  }

  return (
    <section className={`telegram-connect-card${compact ? " telegram-connect-card-compact" : ""}${booking ? " telegram-connect-card-booking" : ""}`}>
      <div className="telegram-connect-copy">
        <span className="telegram-connect-kicker">{booking ? "BOOKING SUPPORT" : "HAVEN ON TELEGRAM"}</span>
        {(!compact || booking) && <h3>Connect with {CHATBOT_NAME}</h3>}
        {!booking && <strong className="telegram-connect-name">{CHATBOT_NAME}</strong>}
        {!compact && <p>Scan the QR code to continue chatting with HAVEN on Telegram.</p>}
        <a className="telegram-connect-username" href={link} target="_blank" rel="noreferrer">HAVEN on Telegram</a>
        {!compact && <p className="telegram-scan-help">On desktop, scan with your phone’s Telegram app. On mobile, tap Open Telegram.</p>}
        <div className="telegram-connect-actions">
          <a className="telegram-open-link" href={link} target="_blank" rel="noreferrer">
            <Send size={14} /> Open Telegram <ArrowUpRight size={13} />
          </a>
          <button type="button" className="telegram-copy-button" onClick={copyUsername}>
            {copyStatus === "Username copied." ? <Check size={14} /> : <Copy size={14} />}
            {copyStatus === "Username copied." ? "Copied" : "Copy username"}
          </button>
        </div>
        {copyStatus && <span className="telegram-copy-status" role="status">{copyStatus}</span>}
      </div>
      {(!compact || booking) && (
        <div className="telegram-qr-frame">
          <img
            src="/assets/shinecorex-crm-bot-telegram.jpeg"
            alt="Scan to continue chatting with HAVEN on Telegram."
            loading="eager"
          />
        </div>
      )}
    </section>
  );
}

function ChatBubble({
  item,
  onViewDetails,
  onRequestVisit,
  onConfirmBooking,
  onEditBooking,
  onSelectBookingEdit,
  onRequestTeamChat,
  onDeclineTeamChat,
  onWorkflowAction,
  onSelectProperty,
  selectedPropertyRef,
  bookingTimeLeft,
  bookingTeamChatStatus,
  bookingSubmitting,
}) {
  const sender = chatMessageSender(item);
  const ownMessage = sender === "employee";
  const aiMessage = sender === "assistant";
  const workflowActions = (item.actions || []).filter(
    (action) => action.type !== "property_selection",
  );
  const telegramBotUsername = String(item.bookingConfirmation?.telegramBotUsername || "").replace(/^@/, "");
  const telegramBotLink = /^[A-Za-z0-9_]{5,32}$/.test(telegramBotUsername)
    ? `https://t.me/${telegramBotUsername}?start=booking_lookup`
    : null;
  return (
    <div className={`chat-row ${ownMessage ? "chat-row-own" : aiMessage ? "chat-row-ai" : "chat-row-customer"}`}>
      {!ownMessage && <div className="assistant-avatar small">{aiMessage ? <Sparkles size={15} /> : <Users size={15} />}</div>}
      <div className={`chat-bubble ${ownMessage ? "employee-bubble" : aiMessage ? "ai-bubble" : "customer-bubble"} ${item.bookingConfirmation ? "chat-bubble-booking-confirmation" : ""} ${item.properties?.length ? "chat-bubble-with-properties" : ""}`}>
        {aiMessage && <span className="chat-ai-label">{CHATBOT_NAME}</span>}
        {ownMessage && item.sender_name && <span className="chat-employee-label">{item.sender_name}</span>}
        {item.role === "user" ? <div className="bubble-text">{item.content}</div> : <MarkdownMessage>{item.content}</MarkdownMessage>}
        {aiMessage && workflowActions.length > 0 && (
          <div className="booking-inline-actions team-chat-options" aria-label="Choose how to connect">
            {workflowActions.map((action) => (
              <button
                type="button"
                className={action.value.toLowerCase() === "phone call" ? "secondary" : ""}
                key={action.value}
                onClick={() => onWorkflowAction(action.value)}
                disabled={bookingSubmitting}
              >
                {action.label}
              </button>
            ))}
          </div>
        )}
        {item.properties?.length > 0 && (
          <div className="chat-property-list">
            {item.properties.map((property) => {
              const propertyRef = property.property_ref;
              const canSelect = item.actions?.some((action) => (
                action.type === "property_selection" && action.value === propertyRef
              ));
              return (
                <PropertyCard
                  key={propertyRef || `${property.source || "listing"}:${property.property_id || property.id}`}
                  property={property}
                  onViewDetails={onViewDetails}
                  onRequestVisit={item.showSiteVisitAction ? onRequestVisit : undefined}
                  onSelectProperty={canSelect ? onSelectProperty : undefined}
                  isSelected={selectedPropertyRef === propertyRef}
                />
              );
            })}
          </div>
        )}
        {item.bookingSummary && (
          <div className="booking-summary-card">
            <strong>Site visit details</strong>
            <dl>
              <dt>Customer Name</dt><dd>{item.bookingSummary.name}</dd>
              <dt>Phone Number</dt><dd>{item.bookingSummary.phone}</dd>
              <dt>Email</dt><dd>{item.bookingSummary.email}</dd>
              <dt>Property Name</dt><dd>{item.bookingSummary.property}</dd>
              <dt>Property Location</dt><dd>{item.bookingSummary.location}</dd>
              <dt>Preferred Visit Date</dt><dd>{item.bookingSummary.date}</dd>
              <dt>Preferred Visit Time</dt><dd>{item.bookingSummary.time}</dd>
              <dt>Meeting Location</dt><dd>{item.bookingSummary.meetingLocation}</dd>
              <dt>Availability Status</dt><dd>{item.bookingSummary.availabilityStatus}</dd>
            </dl>
            <div className="booking-inline-actions">
              <button type="button" disabled={bookingSubmitting} onClick={onConfirmBooking}>
                {bookingSubmitting ? "Submitting…" : "Confirm Booking"}
              </button>
              <button type="button" className="secondary" disabled={bookingSubmitting} onClick={onEditBooking}>Edit Details</button>
            </div>
          </div>
        )}
        {item.bookingEditOptions && (
          <div className="booking-edit-options">
            {item.bookingEditOptions.map(([field, label]) => (
              <button type="button" key={field} onClick={() => onSelectBookingEdit(field)}>{label}</button>
            ))}
          </div>
        )}
        {item.bookingConfirmation && (
          <div className="booking-confirmation-card">
            <strong>Site visit request received</strong>
            <span>{item.bookingConfirmation.property}</span>
            <span>Reference: {item.bookingConfirmation.reference}</span>
            <span>{item.bookingConfirmation.date} at {item.bookingConfirmation.time}</span>
            <span>Assigned to: {item.bookingConfirmation.employee || "Property team"}</span>
            <span>Status: {item.bookingConfirmation.status}</span>
            <span>Availability: {item.bookingConfirmation.availabilityStatus}</span>
            {item.bookingConfirmation.emailStatus && (
              <span>
                Confirmation email: {item.bookingConfirmation.emailStatus}
                {item.bookingConfirmation.emailRecipient ? ` · ${item.bookingConfirmation.emailRecipient}` : ""}
              </span>
            )}
            {bookingTeamChatStatus === "IN_PROGRESS" && (
              <span>Employee connected · Our property specialist has joined the conversation.</span>
            )}
            {bookingTimeLeft !== null && bookingTeamChatStatus !== "IN_PROGRESS" && (
              <span className="booking-countdown">
                {bookingTimeLeft > 0 ? "Estimated employee response" : "Estimated response time elapsed"}: {String(Math.floor(bookingTimeLeft / 60)).padStart(2, "0")}:{String(bookingTimeLeft % 60).padStart(2, "0")}
              </span>
            )}
            {item.bookingConfirmation.teamChatPrompt && (
              <div className="booking-inline-actions team-chat-options">
                <button type="button" onClick={() => onRequestTeamChat()}>Yes, I'd like to know more.</button>
                <button type="button" className="secondary" onClick={onDeclineTeamChat}>No, Thank You</button>
              </div>
            )}
            {telegramBotLink ? (
              <TelegramConnectionCard
                compact
                booking
                username={telegramBotUsername}
                link={telegramBotLink}
              />
            ) : (
              <div className="telegram-booking-enquiry">
                <strong>HAVEN</strong>
                <span>You can check your property booking details through our Telegram bot.</span>
                <span className="telegram-booking-unavailable">
                  {item.bookingConfirmation.telegramBotUnavailable
                    ? "Telegram booking enquiry is temporarily unavailable."
                    : "Telegram bot is not currently configured."}
                </span>
              </div>
            )}
          </div>
        )}
        {item.role === "assistant" && item.properties?.length > 0 && (
          <div className="demo-disclaimer">Sample listings are illustrative; available properties reflect current inventory. Availability can change.</div>
        )}
        <time className="chat-message-time" dateTime={item.timestamp}>{formatChatTime(item.timestamp)}</time>
      </div>
      {ownMessage && <div className="assistant-avatar small"><Users size={15} /></div>}
    </div>
  );
}

function MetricCard({ label, value, note, icon: Icon, tone }) {
  return (
    <div className="metric-card">
      <div className={`metric-icon ${tone}`}><Icon size={18} /></div>
      <div className="metric-label">{label}</div>
      <div className="metric-value">{value ?? "—"}</div>
      <div className="metric-note"><span className="metric-trend"><ArrowUpRight size={13} /></span>{note}</div>
    </div>
  );
}

function App() {
  const [cachedInventory] = useState(readInventoryCache);
  const [showWelcome] = useState(() => (
    window.location.pathname === "/" || window.location.pathname === "/index.html"
  ));
  const inventorySnapshot = useRef(cachedInventory || {
    properties: [],
    total: 0,
    counts: { demo: 0, crm: 0 },
    demoListingsEnabled: false,
  });
  const [section, setSection] = useState(() => (
    window.location.pathname === "/properties" ? "search" : "chat"
  ));
  const [messages, setMessageState] = useState(() => normalizeChatMessages(chatStateValue("messages", initialMessages)));
  const [newMessageCount, setNewMessageCount] = useState(0);
  const [conversationId, setConversationId] = useState(() => chatStateValue("conversationId", null));
  const [bookingFlow, setBookingFlow] = useState(() => chatStateValue("bookingFlow", null));
  const [customerContext, setCustomerContext] = useState(() => chatStateValue("customerContext", {}));
  const [bookingTimeLeft, setBookingTimeLeft] = useState(null);
  const [customerSessionStatus, setCustomerSessionStatus] = useState(null);
  const [liveChatStatus, setLiveChatStatus] = useState(() => chatStateValue("liveChatStatus", null));
  const [customerChatError, setCustomerChatError] = useState("");
  const [crmRetry, setCrmRetry] = useState(false);
  const [crmSyncStatus, setCrmSyncStatus] = useState(null);
  const [input, setInput] = useState("");
  const [sending, setSending] = useState(false);
  const [failedMessage, setFailedMessage] = useState(null);
  const teamChatSubmission = useRef(false);
  const bookingDraftWriteQueue = useRef(Promise.resolve());
  const bookingDraftWriteVersion = useRef(0);
  const [teamChatRetry, setTeamChatRetry] = useState(false);
  const [error, setError] = useState("");
  const [adminKey, setAdminKey] = useState("");
  const [adminModal, setAdminModal] = useState(false);
  const [adminInput, setAdminInput] = useState("");
  const [adminError, setAdminError] = useState("");
  const [dashboard, setDashboard] = useState(null);
  const [properties, setProperties] = useState(cachedInventory?.properties || []);
  const [inventoryTotal, setInventoryTotal] = useState(cachedInventory?.total || 0);
  const [inventoryCounts, setInventoryCounts] = useState(cachedInventory?.counts || { demo: 0, crm: 0 });
  const [demoListingsEnabled, setDemoListingsEnabled] = useState(cachedInventory?.demoListingsEnabled === true);
  const [inventoryError, setInventoryError] = useState("");
  const [crmInventoryStatus, setCrmInventoryStatus] = useState("loading");
  const [conversations, setConversations] = useState([]);
  const [selectedConversation, setSelectedConversation] = useState(null);
  const [history, setHistory] = useState([]);
  const [databaseTab, setDatabaseTab] = useState("properties");
  const [databaseStats, setDatabaseStats] = useState(null);
  const [databaseRows, setDatabaseRows] = useState([]);
  const [databaseTotal, setDatabaseTotal] = useState(0);
  const [databasePage, setDatabasePage] = useState(1);
  const [databaseQuery, setDatabaseQuery] = useState("");
  const [databaseSearchInput, setDatabaseSearchInput] = useState("");
  const [databaseFilter, setDatabaseFilter] = useState("");
  const [databaseSort, setDatabaseSort] = useState("created_at");
  const [databaseOrder, setDatabaseOrder] = useState("desc");
  const [selectedRecord, setSelectedRecord] = useState(null);
  const [loadingPage, setLoadingPage] = useState(false);
  const [mobileNav, setMobileNav] = useState(false);
  const messagesArea = useRef(null);
  const previousMessageIds = useRef(new Set(messages.map((message) => message.id)));
  const previousScrollHeight = useRef(0);
  const initializedMessageScroll = useRef(false);
  const nearChatBottom = useRef(true);
  const chatScrollFrame = useRef(null);
  const inputRef = useRef(null);
  const customerMessageCursor = useRef(null);
  const seenCustomerMessageIds = useRef(new Set(
    messages.map((message) => message.external_id).filter((id) => typeof id === "string"),
  ));
  const chatHistoryRef = useRef(readChatHistory());
  const inventoryRefresh = useRef(false);
  const bookingSubmission = useRef(false);
  const setMessages = useCallback((update) => {
    setMessageState((current) => normalizeChatMessages(
      typeof update === "function" ? update(current) : update,
    ));
  }, []);

  async function loadInventory() {
    if (inventoryRefresh.current) return;
    inventoryRefresh.current = true;
    setInventoryError("");
    try {
      const firstPage = await request("/api/inventory?page=1&limit=50");
      const pages = [firstPage];
      const pageCount = Math.max(1, Number(firstPage.pages) || 1);
      for (let start = 2; start <= pageCount; start += 5) {
        const batch = await Promise.all(
          Array.from({ length: Math.min(5, pageCount - start + 1) }, (_, index) => (
            request(`/api/inventory?page=${start + index}&limit=50`)
          )),
        );
        pages.push(...batch);
      }
      const fetchedProperties = pages.flatMap((page) => page.properties || []);
      const crmStatus = firstPage.crm_status || "not_configured";
      const previous = inventorySnapshot.current;
      const cachedCrmProperties = crmStatus === "unavailable"
        ? previous.properties.filter((property) => property.source === "crm" && property.demo_data !== true)
        : [];
      const uniqueProperties = new Map();
      [...fetchedProperties, ...cachedCrmProperties].forEach((property, index) => {
        const key = property.property_ref || property.id || `unkeyed-${index}`;
        uniqueProperties.set(key, property);
      });
      const nextProperties = [...uniqueProperties.values()];
      const nextInventory = {
        properties: nextProperties,
        total: nextProperties.length,
        counts: {
          demo: Number(firstPage.demo_total ?? 0),
          crm: crmStatus === "unavailable"
            ? previous.counts.crm
            : Number(firstPage.crm_total ?? 0),
        },
        demoListingsEnabled: firstPage.demo_listings_enabled === true,
      };

      inventorySnapshot.current = nextInventory;
      setProperties(nextInventory.properties);
      setInventoryTotal(nextInventory.total);
      setInventoryCounts(nextInventory.counts);
      setDemoListingsEnabled(nextInventory.demoListingsEnabled);
      setCrmInventoryStatus(crmStatus);
      setInventoryError(customerFacingError(
        firstPage.crm_error,
        "Property listings are temporarily unavailable.",
      ));
      writeInventoryCache(nextInventory);
    } catch (issue) {
      setCrmInventoryStatus("unavailable");
      setInventoryError(customerFacingError(issue.message, "Property listings are temporarily unavailable."));
    } finally {
      inventoryRefresh.current = false;
    }
  }

  function handleMessagesScroll(event) {
    const element = event.currentTarget;
    const atBottom = element.scrollHeight - element.scrollTop - element.clientHeight <= 100;
    nearChatBottom.current = atBottom;
    if (atBottom) setNewMessageCount(0);
  }

  function scrollToLatestMessage() {
    const element = messagesArea.current;
    if (!element) return;
    setNewMessageCount(0);
    element.scrollTo({ top: element.scrollHeight, behavior: "smooth" });
  }

  useLayoutEffect(() => {
    const element = messagesArea.current;
    if (!element) return undefined;
    const currentIds = new Set(messages.map((message) => message.id));
    const previousIds = previousMessageIds.current;
    const arrivals = messages.filter((message) => !previousIds.has(message.id));
    const initial = !initializedMessageScroll.current;
    const firstExistingIndex = messages.findIndex((message) => previousIds.has(message.id));
    const hasOlderArrivals = firstExistingIndex > 0
      && arrivals.some((message) => messages.indexOf(message) < firstExistingIndex);
    const shouldScroll = initial || (!hasOlderArrivals && arrivals.length > 0 && nearChatBottom.current);

    if (arrivals.length > 0 && !shouldScroll && !hasOlderArrivals) {
      setNewMessageCount((count) => count + arrivals.length);
    }
    if (hasOlderArrivals && !initial) {
      element.scrollTop += element.scrollHeight - previousScrollHeight.current;
    } else if (shouldScroll) {
      setNewMessageCount(0);
      if (initial) {
        element.scrollTo({ top: element.scrollHeight, behavior: "auto" });
        nearChatBottom.current = true;
      } else {
        if (chatScrollFrame.current !== null) window.cancelAnimationFrame(chatScrollFrame.current);
        chatScrollFrame.current = window.requestAnimationFrame(() => {
          element.scrollTo({ top: element.scrollHeight, behavior: "auto" });
          nearChatBottom.current = true;
          chatScrollFrame.current = null;
        });
      }
    }
    previousScrollHeight.current = element.scrollHeight;
    previousMessageIds.current = currentIds;
    initializedMessageScroll.current = true;
    return () => {
      if (chatScrollFrame.current !== null) {
        window.cancelAnimationFrame(chatScrollFrame.current);
        chatScrollFrame.current = null;
      }
    };
  }, [messages]);
  useEffect(() => {
    loadInventory();
    const refresh = window.setInterval(loadInventory, 60000);
    return () => window.clearInterval(refresh);
  }, []);

  useEffect(() => {
    try {
      sessionStorage.setItem(CHAT_STATE_KEY, JSON.stringify({
        messages,
        conversationId,
        bookingFlow,
        customerContext,
        liveChatStatus,
      }));
      if (conversationId && messages.some((message) => message.role === "user")) {
        const firstUserMessage = messages.find((message) => message.role === "user");
        const nextHistory = [
          {
            conversationId,
            title: firstUserMessage.content.slice(0, 72),
            updatedAt: new Date().toISOString(),
            messages,
            bookingFlow,
            customerContext,
          },
          ...chatHistoryRef.current.filter((item) => item.conversationId !== conversationId),
        ].slice(0, 20);
        chatHistoryRef.current = nextHistory;
        sessionStorage.setItem(CHAT_HISTORY_KEY, JSON.stringify(nextHistory));
      }
    } catch {
      setError("This browser cannot preserve this conversation after a refresh. Continue without refreshing.");
    }
  }, [messages, conversationId, bookingFlow, customerContext, liveChatStatus]);

  useEffect(() => {
    if (!conversationId) return;
    try {
      if (sessionStorage.getItem(customerSessionKey(conversationId))) {
        setCustomerSessionStatus("connected");
      }
    } catch {
      setCustomerSessionStatus("unavailable");
      setCustomerChatError("This browser cannot restore the secure team-chat session.");
    }
  }, [conversationId]);

  useEffect(() => {
    if (!conversationId) return undefined;
    let active = true;
    const token = sessionStorage.getItem(customerSessionKey(conversationId));
    if (!token) return undefined;
    request(`/api/chat/${encodeURIComponent(conversationId)}/history`, {
      headers: { Authorization: `Bearer ${token}` },
    }).then((result) => {
      if (!active || result.conversation_id !== conversationId) return;
      let restored = normalizeChatMessages(result.messages || []);
      if (result.booking_draft) {
        const restoredDraft = restoreBookingDraft(result.booking_draft);
        const lastTranscriptIndex = restoredDraft.transcript.length - 1;
        const lastBookingMessageId = lastTranscriptIndex >= 0
          ? `booking:${conversationId}:transcript:${lastTranscriptIndex}`
          : null;
        restored = restored.map((message) => {
          if (message.external_id !== lastBookingMessageId) return message;
          if (restoredDraft.status === "summary") {
            return {
              ...message,
              bookingSummary: bookingSummary(
                restoredDraft.answers,
                restoredDraft.property,
                restoredDraft.availabilityStatus,
              ),
            };
          }
          if (restoredDraft.status === "editing") {
            return {
              ...message,
              bookingEditOptions: bookingOrder.map((field) => [field, bookingLabels[field]]),
            };
          }
          return message;
        });
        setBookingFlow(restoredDraft);
      }
      restored.forEach((message) => {
        if (typeof message.external_id === "string") {
          seenCustomerMessageIds.current.add(message.external_id);
        }
      });
      setMessages((current) => mergeChatMessages(current, restored));
      if (result.customer_context && typeof result.customer_context === "object") {
        setCustomerContext((current) => ({ ...current, ...result.customer_context }));
      }
      const restoredLiveChatStatus = result.requirements?.live_chat_workflow?.status;
      if (restoredLiveChatStatus === "WAITING_FOR_EMPLOYEE") {
        setLiveChatStatus("waiting");
      }
      const restoredCrmSyncStatus = result.requirements?.sales_assistant?.crm_sync_status || null;
      setCrmSyncStatus(restoredCrmSyncStatus);
      setCrmRetry(restoredCrmSyncStatus === "failed" || restoredCrmSyncStatus === "retry_required");
      setCustomerChatError("");
    }).catch((issue) => {
      if (active && issue.status !== 404) {
        setCustomerChatError("Saved conversation history could not be restored.");
      }
    });
    return () => {
      active = false;
    };
  }, [conversationId, setMessages]);

  useEffect(() => {
    if (section !== "chat" || !conversationId || crmSyncStatus !== "pending") return undefined;
    let active = true;
    let polling = false;
    const pollCallbackStatus = async () => {
      if (polling) return;
      const token = sessionStorage.getItem(customerSessionKey(conversationId));
      if (!token) return;
      polling = true;
      try {
        const result = await request(`/api/chat/${encodeURIComponent(conversationId)}/history`, {
          headers: { Authorization: `Bearer ${token}` },
        });
        if (!active || result.conversation_id !== conversationId) return;
        const status = result.requirements?.sales_assistant?.crm_sync_status;
        if (status === "saved" || status === "failed") {
          setCrmSyncStatus(status);
          setCrmRetry(status === "failed");
          setMessages((current) => mergeChatMessages(
            current,
            normalizeChatMessages(result.messages || []),
          ));
          setCustomerChatError("");
        }
      } catch {
        if (active) setCustomerChatError("Callback status is temporarily unavailable.");
      } finally {
        polling = false;
      }
    };
    pollCallbackStatus();
    const interval = window.setInterval(pollCallbackStatus, 3000);
    return () => {
      active = false;
      window.clearInterval(interval);
    };
  }, [conversationId, crmSyncStatus, section]);

  useEffect(() => {
    if (!conversationId || !bookingFlow) return;
    const token = sessionStorage.getItem(customerSessionKey(conversationId));
    if (!token) return;
    const draft = serializeBookingDraft(bookingFlow);
    if (bookingFlow.status !== "confirmed" && !draft) {
      setError("Your site-visit progress could not be saved because the selected property details are incomplete.");
      return;
    }

    const version = ++bookingDraftWriteVersion.current;
    const saveDraft = async () => {
      await request(`/api/chat/${encodeURIComponent(conversationId)}/booking-draft`, {
        method: "PUT",
        headers: { Authorization: `Bearer ${token}` },
        body: JSON.stringify({ draft }),
      });
    };
    bookingDraftWriteQueue.current = bookingDraftWriteQueue.current
      .catch(() => undefined)
      .then(saveDraft)
      .catch((issue) => {
        console.error("Site-visit progress could not be saved.", issue);
        if (version === bookingDraftWriteVersion.current) {
          setError("Your site-visit progress could not be saved. Please keep this page open and try again.");
        }
      });
  }, [bookingFlow, conversationId]);

  useEffect(() => {
    const deadline = bookingFlow?.booking?.responseDeadlineAt;
    if (!deadline) {
      setBookingTimeLeft(null);
      return undefined;
    }
    const updateTimeLeft = () => {
      const remaining = Math.max(0, Math.ceil((new Date(deadline).getTime() - Date.now()) / 1000));
      setBookingTimeLeft(remaining);
    };
    updateTimeLeft();
    const timer = window.setInterval(updateTimeLeft, 1000);
    return () => window.clearInterval(timer);
  }, [bookingFlow?.booking?.responseDeadlineAt]);

  useEffect(() => {
    if (!bookingFlow?.chatRequested || !bookingFlow?.booking?.reference || !bookingFlow?.booking?.bookingAccessToken) {
      return undefined;
    }
    if (bookingFlow.teamChatStatus === "IN_PROGRESS" || bookingFlow.teamChatStatus === "EMPLOYEE_CONNECTED") {
      return undefined;
    }
    let active = true;
    let polling = false;
    const pollStatus = async () => {
      if (polling) return;
      polling = true;
      try {
        const result = await request("/api/chat/site-visit-bookings/status", {
          method: "POST",
          body: JSON.stringify({
            reference: bookingFlow.booking.reference,
            booking_token: bookingFlow.booking.bookingAccessToken,
          }),
        });
        if (!active) return;
        if (result.status === "IN_PROGRESS" || result.status === "EMPLOYEE_CONNECTED") {
          setBookingFlow((old) => old ? {
            ...old,
            teamChatStatus: "IN_PROGRESS",
            booking: { ...old.booking, responseDeadlineAt: null },
          } : old);
          setBookingTimeLeft(null);
          setMessages((old) => {
            const connectedMessage = "Our property specialist has joined the conversation. You can now chat directly with our team.";
            if (old.some((item) => item.content === connectedMessage)) return old;
            return [
              ...old,
              { role: "assistant", content: connectedMessage, properties: [] },
            ];
          });
        }
      } catch (issue) {
        if (active) setCustomerChatError(issue.message || "Team chat status is temporarily unavailable.");
      } finally {
        polling = false;
      }
    };
    pollStatus();
    const timer = window.setInterval(pollStatus, 3000);
    return () => {
      active = false;
      window.clearInterval(timer);
    };
  }, [
    bookingFlow?.chatRequested,
    bookingFlow?.teamChatStatus,
    bookingFlow?.booking?.reference,
    bookingFlow?.booking?.bookingAccessToken,
  ]);

  useEffect(() => {
    if (
      section !== "chat"
      || sending
      || !conversationId
      || customerSessionStatus !== "connected"
      || !["waiting", "connected"].includes(liveChatStatus)
    ) return undefined;
    let active = true;
    let polling = false;
    const pollEmployeeMessages = async () => {
      if (polling) return;
      const token = sessionStorage.getItem(customerSessionKey(conversationId));
      if (!token) {
        setCustomerSessionStatus("unavailable");
        setCustomerChatError("The live chat session is no longer available. Send a message to reconnect.");
        return;
      }
      polling = true;
      const query = new URLSearchParams({ limit: "100" });
      if (customerMessageCursor.current) query.set("after_id", customerMessageCursor.current);
      try {
        const result = await request(`/api/customer-chat/messages?${query}`, {
          headers: { Authorization: `Bearer ${token}` },
        });
        if (!active) return;
        const responseData = result.data || {};
        const received = Array.isArray(responseData.data) ? responseData.data : [];
        const employeeMessages = received.filter((item) => (
          item.role === "employee"
          && typeof item.id === "string"
          && !seenCustomerMessageIds.current.has(item.id)
          && !seenCustomerMessageIds.current.has(item.external_id || `crm:${item.id}`)
        ));
        received.forEach((item) => {
          if (typeof item.id === "string") {
            seenCustomerMessageIds.current.add(item.id);
            seenCustomerMessageIds.current.add(item.external_id || `crm:${item.id}`);
          }
        });
        const nextCursor = responseData.meta?.next_after_id;
        if (typeof nextCursor === "string") customerMessageCursor.current = nextCursor;
        else if (received.length && typeof received[received.length - 1].id === "string") {
          customerMessageCursor.current = received[received.length - 1].id;
        }
        if (employeeMessages.length) {
          setLiveChatStatus("connected");
          setMessages((old) => mergeChatMessages(old, employeeMessages.map((item) => ({
              role: "employee",
              content: item.content,
              sender_name: item.sender_name,
              properties: [],
              id: item.external_id || `crm:${item.id}`,
              external_id: item.external_id || `crm:${item.id}`,
              timestamp: item.occurred_at,
            }))));
        }
        setCustomerChatError("");
      } catch (issue) {
        if (!active) return;
        setCustomerChatError("Team chat is temporarily unavailable.");
        if (issue.status === 401) {
          sessionStorage.removeItem(customerSessionKey(conversationId));
          setCustomerSessionStatus("unavailable");
          setLiveChatStatus("unavailable");
        }
      } finally {
        polling = false;
      }
    };
    pollEmployeeMessages();
    const interval = window.setInterval(pollEmployeeMessages, 10000);
    return () => {
      active = false;
      window.clearInterval(interval);
    };
  }, [section, sending, conversationId, customerSessionStatus, liveChatStatus]);

  async function sendMessage(text = input, options = {}) {
    const content = text.trim();
    if (!content || sending) return null;
    if (failedMessage && options.retry !== true) {
      setError("Please retry your unsent message before sending another one.");
      return null;
    }
    if (
      bookingFlow?.status === "confirmed"
      && bookingFlow.followUpStep
      && options.skipBookingFollowUp !== true
    ) {
      return handleBookingFollowUp(content);
    }
    const bookingIntent = options.startBooking !== false && isSiteVisitIntent(content);
    const firstTurn = !conversationId && !bookingFlow;
    let requestConversationId = options.conversationId || conversationId || createChatMessageId();
    const messageId = options.messageId || createChatMessageId();
    let customerSessionToken;
    try {
      const sessionKey = customerSessionKey(requestConversationId);
      customerSessionToken = sessionStorage.getItem(sessionKey) || createCustomerSessionToken();
      sessionStorage.setItem(sessionKey, customerSessionToken);
    } catch {
      setError("This browser could not preserve the secure chat session. Your message has not been sent.");
      return null;
    }

    setConversationId(requestConversationId);
    setInput("");
    setError("");
    if (options.retry !== true) {
      const openingGreeting = {
        role: "assistant",
        content: CHAT_WELCOME_MESSAGE,
        conversation_id: requestConversationId,
        external_id: `web:${requestConversationId}:greeting`,
      };
      setMessages((old) => mergeChatMessages(old, [
        ...(firstTurn && !old.some((item) => (
          item.role === "assistant" && item.content === CHAT_WELCOME_MESSAGE
        ))
          ? [openingGreeting]
          : []),
        {
          role: "user",
          content,
          conversation_id: requestConversationId,
          external_id: `web:${messageId}:user`,
        },
      ]));
    }
    setSending(true);
    try {
      let result;
      let recoveryAttempted = false;
      while (!result) {
        try {
          result = await request("/api/chat", {
            method: "POST",
            body: JSON.stringify({
              ...(requestConversationId ? { conversation_id: requestConversationId } : {}),
              ...(!recoveryAttempted ? { message_id: messageId } : {}),
              message: content,
              ...(options.selectedPropertyRef
                ? { selected_property_ref: options.selectedPropertyRef }
                : {}),
              customer_timezone: "Asia/Kolkata",
              greeting_shown: firstTurn,
              ...(!recoveryAttempted && customerSessionToken
                ? { customer_session_token: customerSessionToken }
                : {}),
            }),
          });
        } catch (issue) {
          if (recoveryAttempted || !isMissingConversationError(issue)) throw issue;
          recoveryAttempted = true;
          const staleConversationId = requestConversationId;
          requestConversationId = null;
          customerSessionToken = null;
          setMessages((old) => old.map((message) => ({
            ...message,
            conversation_id: message.conversation_id || staleConversationId,
          })));
          setConversationId(null);
        }
      }
      setConversationId(result.conversation_id);
      const receivedContext = result.customer_context && typeof result.customer_context === "object"
        ? Object.fromEntries(
          Object.entries(result.customer_context)
            .filter(([, value]) => typeof value === "string" && value.trim()),
        )
        : {};
      const nextCustomerContext = { ...customerContext, ...receivedContext };
      setCustomerContext(nextCustomerContext);
      result.customer_context = nextCustomerContext;
      setCrmRetry(result.crm_sync_status === "retry_required" || result.retry_available === true);
      setCrmSyncStatus(result.crm_sync_status || null);
      setFailedMessage(null);
      if (result.customer_session_token) {
        sessionStorage.setItem(customerSessionKey(result.conversation_id), result.customer_session_token);
      }
      setCustomerSessionStatus("connected");
      setCustomerChatError("");
      if (result.control === "human") {
        setLiveChatStatus("connected");
      } else if (result.live_chat_status === "WAITING_FOR_EMPLOYEE") {
        setLiveChatStatus("waiting");
      } else if (result.live_chat_status === "UNAVAILABLE") {
        setLiveChatStatus("unavailable");
      }
      if (result.control === "human") setSection("chat");
      const responseProperties = result.properties || [];
      const hasBookableProperties = responseProperties.length > 0;
      const bookingProperty = bookingIntent ? resolveBookingProperty(content, responseProperties) : null;
      const allowSiteVisitAction = bookingIntent || result.allow_site_visit_action === true;
      const selectionPrompt = allowSiteVisitAction
        && hasBookableProperties
        && !/which property would you like to visit/i.test(result.message)
        && !bookingProperty
        ? "\n\nWhich property would you like to visit? Select a listing below to continue."
        : "";
      const fallbackReplies = !result.suppress_response && options.suppressChatResponse !== true
        ? [
          {
            role: result.response_role || (result.control === "human" ? "employee" : "assistant"),
            content: `${result.message}${selectionPrompt}`,
            properties: responseProperties,
            showSiteVisitAction: allowSiteVisitAction,
            external_id: `web:${messageId}:assistant`,
          },
          ...(result.followup_message
            ? [{
              role: result.response_role || "assistant",
              content: result.followup_message,
              properties: [],
              external_id: `web:${messageId}:followup`,
            }]
            : []),
        ]
        : [];
      const savedTurnMessages = Array.isArray(result.messages)
        ? result.messages
        : Array.isArray(result.assistant_messages)
          ? result.assistant_messages
          : fallbackReplies;
      const visibleTurnMessages = options.suppressChatResponse === true
        ? savedTurnMessages.filter((message) => message.role === "user")
        : savedTurnMessages;
      const normalizedVisibleMessages = visibleTurnMessages.map((message) => {
        let externalId = message.external_id;
        if (!externalId && message.role === "user" && message.content === content) {
          externalId = `web:${messageId}:user`;
        } else if (!externalId && message.role === "assistant") {
          if (message.content === result.message) externalId = `web:${messageId}:assistant`;
          else if (message.content === result.followup_message) externalId = `web:${messageId}:followup`;
        }
        if (
          selectionPrompt
          && externalId === `web:${messageId}:assistant`
        ) {
          return {
            ...message,
            external_id: externalId,
            conversation_id: message.conversation_id || result.conversation_id,
            content: `${message.content}${selectionPrompt}`,
          };
        }
        return {
          ...message,
          external_id: externalId,
          conversation_id: message.conversation_id || result.conversation_id,
        };
      });
      setMessages((old) => mergeChatMessages(old, normalizedVisibleMessages.filter((message) => (
        message.role !== "assistant"
        || message.content !== CHAT_WELCOME_MESSAGE
        || !old.some((existing) => (
          existing.role === "assistant" && existing.content === CHAT_WELCOME_MESSAGE
        ))
      ))));
      if (bookingIntent) {
        if (bookingProperty) {
          await startBookingFlow(
            bookingProperty,
            parseBookingAnswers(content, bookingProperty),
            nextCustomerContext,
          );
        } else if (hasBookableProperties) {
          setMessages((old) => [...old, {
            role: "assistant",
            content: "I'd be happy to arrange a visit. Please choose the property you'd like to see from the listings above.",
            properties: [],
          }]);
        }
      }
      return result;
    } catch (issue) {
      if (issue.conversation_id && issue.customer_session_token) {
        setConversationId(issue.conversation_id);
        sessionStorage.setItem(customerSessionKey(issue.conversation_id), issue.customer_session_token);
      }
      if (options.retry !== true) {
        setMessages((old) => old.map((message) => (
          message.external_id === `web:${messageId}:user`
            ? { ...message, sendFailed: true }
            : message
        )));
      }
      setFailedMessage({
        messageId,
        content,
        conversationId: requestConversationId,
        options: {
          startBooking: options.startBooking,
          skipBookingFollowUp: options.skipBookingFollowUp,
          suppressChatResponse: options.suppressChatResponse,
          selectedPropertyRef: options.selectedPropertyRef,
        },
      });
      setError(issue.message);
      return null;
    } finally {
      setSending(false);
      inputRef.current?.focus();
    }
  }

  function retryFailedMessage() {
    if (!failedMessage) return null;
    return sendMessage(failedMessage.content, {
      ...failedMessage.options,
      conversationId: failedMessage.conversationId,
      messageId: failedMessage.messageId,
      retry: true,
    });
  }

  async function handleBookingFollowUp(content) {
    const currentStep = bookingFlow?.followUpStep;
    if (currentStep === "yes_no" && /^(?:yes|yeah|yep|sure|please|yes please)\b[.! ]*$/i.test(content)) {
      return requestTeamMemberChat("Customer requested a property specialist to follow up.");
    }
    if (currentStep === "yes_no" && /^(?:no|nope|not now|nothing|no thanks|that's all)\b[.! ]*$/i.test(content)) {
      setBookingFlow((old) => old ? { ...old, followUpStep: "done" } : old);
      return sendMessage(content, { skipBookingFollowUp: true, startBooking: false });
    }
    if (isHumanAssistanceIntent(content)) {
      return requestTeamMemberChat(content);
    }
    setBookingFlow((old) => old ? { ...old, followUpStep: "done" } : old);
    return sendMessage(content, { skipBookingFollowUp: true, startBooking: false });
  }

  function resolveBookingProperty(message, responseProperties = []) {
    const normalize = (value) => String(value || "").toLowerCase().replace(/[^a-z0-9]+/g, " ").trim();
    const sourceOf = (property) => property.property_source
      || (property.demo_data === true || property.source === "haven_demo" ? "LOCAL_AI" : "CRM");
    const sourceIdOf = (property) => property.original_source_property_id || property.property_id || property.id;
    const allProperties = [
      ...responseProperties,
      ...messages.flatMap((item) => item.properties || []),
      ...properties,
    ];
    const uniqueProperties = [...new Map(allProperties.map((property) => [
      `${sourceOf(property)}:${sourceIdOf(property)}`,
      property,
    ])).values()];
    const text = normalize(message);
    const namedMatches = uniqueProperties.filter((property) => {
      const name = normalize(property.name);
      return name.length > 2 && text.includes(name);
    });
    if (namedMatches.length === 1) return namedMatches[0];
    if (namedMatches.length > 1) return null;
    const mentionsListing = /\b(?:this|that|the)\s+(?:property|home|listing)\b/i.test(message);
    const latestPropertyMessage = [...messages].reverse().find((item) => item.role === "assistant" && item.properties?.length);
    const contextualProperties = (
      responseProperties.length
        ? responseProperties
        : latestPropertyMessage?.properties || properties
    )
      .filter((property) => sourceOf(property) === "LOCAL_AI" || sourceOf(property) === "CRM");
    return mentionsListing && contextualProperties.length === 1
      ? contextualProperties[0]
      : null;
  }

  async function checkBookingAvailability(property, answers) {
    const startsAt = kolkataDateTimeToIso(answers.date, answers.time);
    if (!startsAt) return { status: "unverified", alternatives: [] };
    if (!isFutureKolkataDateTime(answers.date, answers.time)) return { status: "conflict", alternatives: [] };
    const propertySource = property.property_source
      || (property.demo_data === true || property.source === "haven_demo" ? "LOCAL_AI" : "CRM");
    const sourcePropertyId = property.original_source_property_id || property.property_id || property.id;
    const query = new URLSearchParams({
      property_id: sourcePropertyId,
      property_source: propertySource,
      starts_at: startsAt,
    });
    const controller = new AbortController();
    const timeout = window.setTimeout(() => controller.abort(), 5000);
    try {
      const availability = await request(`/api/chat/site-visit-bookings/availability?${query}`, {
        signal: controller.signal,
      });
      if (availability.available === true) return { status: "available", alternatives: [] };
      if (availability.available === false) {
        return {
          status: "conflict",
          alternatives: Array.isArray(availability.alternatives) ? availability.alternatives : [],
        };
      }
      console.error("Site-visit availability API returned an invalid response.", availability);
      return { status: "unverified", alternatives: [] };
    } catch (issue) {
      console.error("Site-visit availability check failed.", issue);
      return { status: "unverified", alternatives: [] };
    } finally {
      window.clearTimeout(timeout);
    }
  }

  async function startBookingFlow(property, initialAnswers = {}, customerInfo = customerContext) {
    if (!property || !(property.original_source_property_id || property.property_id || property.id)) {
      setError("I couldn't identify that property. Please choose it again from the listings.");
      return;
    }
    setError("");
    setSection("chat");
    const propertySource = property.property_source
      || (property.demo_data === true || property.source === "haven_demo" ? "LOCAL_AI" : "CRM");
    const sourcePropertyId = property.original_source_property_id || property.property_id || property.id;
    const bookingProperty = {
      ...property,
      property_source: propertySource,
      original_source_property_id: sourcePropertyId,
      property_id: propertySource === "CRM" ? sourcePropertyId : null,
    };
    const answers = {
      name: customerInfo.name || "",
      phone: customerInfo.phone || "",
      email: customerInfo.email || "",
      ...initialAnswers,
    };
    const dateClarification = answers.dateClarification;
    const timeClarification = answers.timeClarification;
    delete answers.dateClarification;
    delete answers.timeClarification;
    let nextField = bookingOrder.find((field) => !answers[field]);
    let unavailableMessage = "";
    let availabilityStatus = "Not Yet Verified";
    if (!nextField) {
      if (!isFutureKolkataDateTime(answers.date, answers.time)) {
        answers.time = "";
        nextField = "time";
        unavailableMessage = "That time has already passed. What future time would be convenient?";
      }
    }
    if (!nextField) {
      const available = await checkBookingAvailability(bookingProperty, answers);
      if (available.status === "conflict") {
        answers.time = "";
        nextField = "time";
        const alternativeTimes = available.alternatives.map((slot) => (
          new Intl.DateTimeFormat("en-IN", {
            timeZone: "Asia/Kolkata",
            hour: "numeric",
            minute: "2-digit",
          }).format(new Date(slot))
        ));
        unavailableMessage = alternativeTimes.length
          ? `That time is not available. These times on ${answers.date} are currently open: ${alternativeTimes.join(", ")} IST. Please choose one.`
          : "That time is not available for this property. Please choose another time.";
      } else if (available.status === "available") {
        availabilityStatus = "Verified Available";
      }
    }
    const greeting = {
      role: "assistant",
      content: `Great choice! You would like to schedule a site visit for ${property.name || "this property"} in ${listingLocation(property)}.`,
    };
    const prompt = nextField
      ? {
        role: "assistant",
        content: unavailableMessage
          || (nextField === "date" && dateClarification)
          || (nextField === "time" && timeClarification)
          || bookingQuestion(nextField, answers, bookingProperty),
      }
      : null;
    const summary = nextField ? null : bookingSummary(answers, bookingProperty, availabilityStatus);
    const summaryMessage = summary ? {
      role: "assistant",
      content: `Perfect! Let me confirm your site visit details.`,
    } : null;
    const openingMessages = [
      greeting,
      ...(prompt ? [prompt] : []),
      ...(summaryMessage ? [summaryMessage] : []),
    ];
    setBookingFlow({
      property: bookingProperty,
      step: nextField || "summary",
      answers,
      availabilityStatus,
      status: nextField ? "collecting" : "summary",
      booking: null,
      chatRequested: false,
      transcript: openingMessages.map(({ role, content }) => ({ role, content })),
    });
    setInput("");
    setMessages((old) => [
      ...old,
      ...openingMessages.map((message, index) => ({
        ...message,
        properties: [],
        ...(index === openingMessages.length - 1 && summary ? { bookingSummary: summary } : {}),
      })),
    ]);
  }

  async function requestSiteVisit(property) {
    if (sending) {
      setError("Please wait for the current HAVEN response before scheduling a visit.");
      return;
    }
    if (!(property.original_source_property_id || property.property_id || property.id)) {
      setError("I couldn't identify that property. Please choose it again from the listings.");
      return;
    }
    setSection("chat");
    const result = await sendMessage(
      `I would like to schedule a site visit for ${property.name || "this property"}.`,
      {
        startBooking: false,
        skipBookingFollowUp: true,
        suppressChatResponse: true,
      },
    );
    if (!result) return;
    if (result.control === "human" || result.control === "waiting") {
      setError("This conversation is with the property team. Please continue with them to arrange the visit.");
      return;
    }
    await startBookingFlow(property, {}, result.customer_context || customerContext);
  }

  const bookingCustomerName = bookingFlow?.answers?.name;
  const bookingPrompts = {
    name: "What is your full name?",
    phone: `${bookingCustomerName ? `Thanks, ${bookingCustomerName}. ` : ""}What's the best phone number for the property team to reach you on?`,
    email: `${bookingCustomerName ? `Thanks, ${bookingCustomerName}. ` : ""}Which email address would you like us to use for your confirmation?`,
    date: "Great! Which date would you prefer for your site visit?",
    time: "Sounds good! What time would be convenient for you?",
    meeting_location: `Would you like to meet at ${bookingFlow?.property ? listingLocation(bookingFlow.property) : "the property"} directly, or would another meeting location suit you?`,
  };
  const bookingOrder = ["name", "phone", "email", "date", "time", "meeting_location"];
  const bookingLabels = {
    name: "Full name",
    phone: "Phone number",
    email: "Email address",
    date: "Visit date",
    time: "Visit time",
    meeting_location: "Meeting location",
  };

  function bookingQuestion(field, answers, property) {
    if (field === "name") return "May I know your full name?";
    if (field === "phone") return `${answers.name ? `Nice to meet you, ${answers.name.split(" ")[0]}! ` : ""}Could you share your contact number?`;
    if (field === "email") return "Which email address would you like us to use for your confirmation?";
    if (field === "date") return `Great! Which date would you prefer for your site visit to ${property.name || "the property"}?`;
    if (field === "time") return "Sounds good! What time would be convenient for you?";
    return `Would you like to visit the property at ${listingLocation(property)} directly, or would you prefer another meeting location?`;
  }

  function displayVisitDate(date) {
    if (!date) return "—";
    return new Date(`${date}T12:00:00`).toLocaleDateString("en-IN", {
      day: "numeric", month: "long", year: "numeric",
    });
  }

  function displayVisitTime(time) {
    if (!time) return "—";
    const [hour, minute] = time.split(":").map(Number);
    return new Date(2000, 0, 1, hour, minute).toLocaleTimeString("en-IN", {
      hour: "numeric", minute: "2-digit",
    });
  }

  function bookingSummary(answers, property, availabilityStatus) {
    return {
      name: answers.name,
      property: property.name,
      phone: answers.phone,
      email: answers.email,
      location: listingLocation(property),
      date: displayVisitDate(answers.date),
      time: displayVisitTime(answers.time),
      meetingLocation: answers.meeting_location,
      availabilityStatus,
    };
  }

  function askBookingClarification(value, prompt) {
    const userMessage = { role: "user", content: value };
    const assistantMessage = { role: "assistant", content: prompt };
    setInput("");
    setError("");
    setBookingFlow((old) => old ? {
      ...old,
      transcript: [...(old.transcript || []), userMessage, assistantMessage],
    } : old);
    setMessages((old) => [
      ...old,
      { ...userMessage, properties: [] },
      { ...assistantMessage, properties: [] },
    ]);
  }

  async function submitBookingAnswer(text = input) {
    if (!bookingFlow || bookingFlow.status !== "collecting" || sending) return;
    const value = text.trim();
    const field = bookingFlow.step;
    if (!value) return;
    let normalizedValue = value;
    if (field === "name" && value.length < 2) {
      setError("Please enter your full name.");
      return;
    }
    if (field === "phone" && !/^[+()\d\s-]{10,18}$/.test(value)) {
      setError("Enter a valid phone number, including its country code if needed.");
      return;
    }
    if (field === "email" && !/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(value)) {
      setError("Enter a valid email address.");
      return;
    }
    if (field === "meeting_location" && (value.length < 2 || value.length > 1000)) {
      setError("Enter a property location or another meeting place.");
      return;
    }
    if (field === "date") {
      const parsed = parseVisitDate(value);
      if (!parsed.value) {
        askBookingClarification(
          value,
          parsed.clarification || "I didn't catch that date. Which date would you prefer? You can say tomorrow or 20 December.",
        );
        return;
      }
      if (parsed.value < localToday) {
        askBookingClarification(value, "That date has already passed. Which upcoming date would you prefer?");
        return;
      }
      normalizedValue = parsed.value;
    }
    if (field === "time") {
      const parsed = parseVisitTime(value);
      if (!parsed.value) {
        askBookingClarification(
          value,
          parsed.clarification || "Could you give me a specific time, such as 11 AM or 14:30?",
        );
        return;
      }
      if (!isFutureKolkataDateTime(bookingFlow.answers.date, parsed.value)) {
        askBookingClarification(value, "That time has already passed. What future time would be convenient?");
        return;
      }
      normalizedValue = parsed.value;
    }

    setError("");
    setInput("");
    const answers = { ...bookingFlow.answers, [field]: normalizedValue };
    const nextField = bookingOrder.find((item) => !answers[item]);
    const userTranscriptMessage = { role: "user", content: value };
    if (nextField) {
      const assistantTranscriptMessage = {
        role: "assistant",
        content: bookingQuestion(nextField, answers, bookingFlow.property),
      };
      setBookingFlow({
        ...bookingFlow,
        answers,
        step: nextField,
        transcript: [...(bookingFlow.transcript || []), userTranscriptMessage, assistantTranscriptMessage],
      });
      setMessages((old) => [
        ...old,
        { ...userTranscriptMessage, properties: [] },
        { ...assistantTranscriptMessage, properties: [] },
      ]);
      return;
    }

    const availability = await checkBookingAvailability(bookingFlow.property, answers);
    if (availability.status === "conflict") {
      const alternativeTimes = availability.alternatives.map((slot) => (
        new Intl.DateTimeFormat("en-IN", {
          timeZone: "Asia/Kolkata",
          hour: "numeric",
          minute: "2-digit",
        }).format(new Date(slot))
      ));
      const prompt = alternativeTimes.length
        ? `That time is not available. These times on ${answers.date} are currently open: ${alternativeTimes.join(", ")} IST. Please choose one.`
        : "That time is not available for this property. Please choose another time.";
      const assistantTranscriptMessage = {
        role: "assistant",
        content: prompt,
      };
      setBookingFlow({
        ...bookingFlow,
        answers: { ...answers, time: "" },
        status: "collecting",
        step: "time",
        availabilityStatus: "Not Yet Verified",
        transcript: [...(bookingFlow.transcript || []), userTranscriptMessage, assistantTranscriptMessage],
      });
      setMessages((old) => [
        ...old,
        { ...userTranscriptMessage, properties: [] },
        { ...assistantTranscriptMessage, properties: [] },
      ]);
      return;
    }

    const availabilityStatus = availability.status === "available" ? "Verified Available" : "Not Yet Verified";
    const summary = bookingSummary(answers, bookingFlow.property, availabilityStatus);
    const summaryMessage = {
      role: "assistant",
      content: "Perfect! Let me confirm your site visit details.",
    };
    setBookingFlow({
      ...bookingFlow,
      answers,
      availabilityStatus,
      status: "summary",
      transcript: [...(bookingFlow.transcript || []), userTranscriptMessage, summaryMessage],
    });
    setMessages((old) => [
      ...old,
      { ...userTranscriptMessage, properties: [] },
      {
        ...summaryMessage,
        properties: [],
        bookingSummary: summary,
      },
    ]);
  }

  function editBookingDetails() {
    setInput("");
    const editPrompt = {
      role: "assistant",
      content: "Which detail would you like to edit?",
    };
    setBookingFlow((old) => old ? {
      ...old,
      status: "editing",
      transcript: [...(old.transcript || []), editPrompt],
    } : old);
    setMessages((old) => [
      ...old.filter((item) => !item.bookingSummary && !item.bookingEditOptions),
      {
        ...editPrompt,
        properties: [],
        bookingEditOptions: bookingOrder.map((field) => [field, bookingLabels[field]]),
      },
    ]);
  }

  function selectBookingEdit(field) {
    if (!bookingFlow || !bookingOrder.includes(field)) return;
    const prompt = { role: "assistant", content: bookingPrompts[field] };
    setBookingFlow({
      ...bookingFlow,
      status: "collecting",
      step: field,
      transcript: [...(bookingFlow.transcript || []), prompt],
    });
    setMessages((old) => [
      ...old.filter((item) => !item.bookingEditOptions),
      { ...prompt, properties: [] },
    ]);
    setError("");
  }

  function beginBookingConfirmation() {
    if (!bookingFlow || bookingFlow.status !== "summary") return;
    setBookingFlow({ ...bookingFlow, status: "confirming" });
    setError("");
    void confirmSiteVisitBooking();
  }

  async function confirmSiteVisitBooking() {
    if (!bookingFlow?.answers || sending || bookingSubmission.current) return;
    const startsAt = kolkataDateTimeToIso(bookingFlow.answers.date, bookingFlow.answers.time);
    if (!startsAt) {
      setError("I couldn't read that date and time. Please edit them before confirming.");
      return;
    }
    bookingSubmission.current = true;
    setSending(true);
    setError("");
    const { answers, property } = bookingFlow;
    try {
      const result = await request("/api/chat/site-visit-bookings", {
        method: "POST",
        body: JSON.stringify({
          conversation_id: conversationId,
          organization_id: BOOKING_ORGANIZATION_ID,
          property_id: property.property_source === "CRM" ? property.original_source_property_id : null,
          property_source: property.property_source,
          original_source_property_id: property.original_source_property_id,
          availability_status: bookingFlow.availabilityStatus || "Not Yet Verified",
          property_snapshot: {
            property_id: property.original_source_property_id,
            property_name: property.name,
            location: listingLocation(property),
            price: property.price,
            property_type: property.property_type,
            image_url: property.image_url || null,
            property_source: property.property_source,
            original_source_property_id: property.original_source_property_id,
          },
          customer_name: answers.name,
          customer_email: answers.email,
          phone: answers.phone,
          meeting_location: answers.meeting_location,
          customer_requirements: "",
          starts_at: startsAt,
          timezone: "Asia/Kolkata",
          transcript: bookingFlow.transcript || [],
        }),
      });
      const booking = result.booking;
      let telegramBotUsername = null;
      let telegramBotUnavailable = false;
      try {
        const telegramBot = await request("/api/chat/telegram-booking-bot");
        const username = String(telegramBot.bot_username || "").replace(/^@/, "");
        if (/^[A-Za-z0-9_]{5,32}$/.test(username)) {
          telegramBotUsername = username;
        } else {
          telegramBotUnavailable = true;
        }
      } catch {
        telegramBotUnavailable = true;
      }
      const appointmentDate = new Date(booking.startsAt);
      const confirmation = {
        reference: booking.reference,
        property: booking.property?.title || property.name,
        date: appointmentDate.toLocaleDateString("en-IN", { day: "numeric", month: "long", year: "numeric" }),
        time: appointmentDate.toLocaleTimeString("en-IN", { hour: "numeric", minute: "2-digit" }),
        employee: booking.employee?.fullName || "",
        status: booking.status || "Pending Confirmation",
        availabilityStatus: booking.availability_status || bookingFlow.availabilityStatus || "Not Yet Verified",
        responseDeadlineAt: booking.responseDeadlineAt,
        emailStatus: booking.emailCommunication?.status || "Not submitted",
        emailRecipient: answers.email,
        chatRequested: false,
        teamChatPrompt: true,
        telegramBotUsername,
        telegramBotUnavailable,
      };
      setBookingFlow({
        ...bookingFlow,
        status: "confirmed",
        followUpStep: "yes_no",
        booking,
        chatRequested: false,
      });
      setMessages((old) => [
        ...old.filter((item) => !item.bookingSummary),
        {
          role: "assistant",
          content: result.message || "Your site visit request has been successfully submitted! Our team will contact you shortly to confirm your appointment.",
          properties: [],
          bookingConfirmation: confirmation,
        },
      ]);
    } catch (issue) {
      if (issue.code === "SITE_VISIT_TIME_UNAVAILABLE") {
        const availability = await checkBookingAvailability(property, answers);
        const alternativeTimes = availability.alternatives.map((slot) => (
          new Intl.DateTimeFormat("en-IN", {
            timeZone: "Asia/Kolkata",
            hour: "numeric",
            minute: "2-digit",
          }).format(new Date(slot))
        ));
        const prompt = alternativeTimes.length
          ? `That time is no longer available. These times on ${answers.date} are currently open: ${alternativeTimes.join(", ")} IST. Please choose one.`
          : "That time is no longer available for this property. Please choose another time.";
        const assistantMessage = { role: "assistant", content: prompt };
        setBookingFlow({
          ...bookingFlow,
          status: "collecting",
          step: "time",
          answers: { ...answers, time: "" },
          availabilityStatus: "Not Yet Verified",
          transcript: [...(bookingFlow.transcript || []), assistantMessage],
        });
        setMessages((old) => [
          ...old.filter((item) => !item.bookingSummary),
          { ...assistantMessage, properties: [] },
        ]);
      } else {
        setBookingFlow({ ...bookingFlow, status: "summary" });
        setMessages((old) => [...old, {
          role: "assistant",
          content: issue.message
            ? `${issue.message} Your details are preserved; use Confirm Booking to retry.`
            : "I'm sorry, I couldn't submit your request just now. Your details are preserved; please try again shortly.",
          properties: [],
        }]);
      }
    } finally {
      bookingSubmission.current = false;
      setSending(false);
    }
  }

  async function requestTeamMemberChat(question = "Customer requested a property specialist to follow up.") {
    const booking = bookingFlow?.booking;
    const normalizedQuestion = typeof question === "string" && question.trim()
      ? question.trim()
      : "Customer requested a property specialist to follow up.";
    if (bookingFlow?.chatRequested || sending || teamChatSubmission.current) return;
    teamChatSubmission.current = true;
    setSending(true);
    setInput("");
    setError("");
    setTeamChatRetry(false);
    if (!booking) {
      if (!conversationId) {
        setError("Start a conversation before requesting a property specialist.");
        setTeamChatRetry(true);
        teamChatSubmission.current = false;
        setSending(false);
        return;
      }
      try {
        const result = await request("/api/chat/request-human-chat", {
          method: "POST",
          body: JSON.stringify({
            conversation_id: conversationId,
            question: normalizedQuestion,
          }),
        });
        setLiveChatStatus(result.control === "human" ? "connected" : "waiting");
        const handoffMessage = "Absolutely! Please wait for up to 2 minutes. A property specialist will join this conversation.";
        setMessages((old) => [
          ...old,
          { role: "assistant", content: handoffMessage, properties: [] },
        ]);
        setCustomerChatError("");
        setTeamChatRetry(false);
        setSection("chat");
        setBookingFlow((old) => old ? { ...old, chatRequested: true, teamChatStatus: "WAITING_FOR_EMPLOYEE" } : old);
      } catch (issue) {
        setError(issue.message || "Team chat is temporarily unavailable.");
        setTeamChatRetry(true);
      } finally {
        teamChatSubmission.current = false;
        setSending(false);
      }
      return;
    }
    const customerQuestion = normalizedQuestion === "Customer requested a property specialist to follow up."
      ? null
      : { role: "user", content: normalizedQuestion };
    if (customerQuestion) {
      setBookingFlow((old) => old ? {
        ...old,
        transcript: [...(old.transcript || []), customerQuestion],
      } : old);
      setMessages((old) => [...old, { ...customerQuestion, properties: [] }]);
    }
    try {
      const result = await request("/api/chat/site-visit-bookings/request-human-chat", {
        method: "POST",
        body: JSON.stringify({
          reference: booking.reference,
          booking_token: booking.bookingAccessToken,
          question: normalizedQuestion,
        }),
      });
      if (!conversationId || !/^[A-Za-z0-9_-]{43}$/.test(result.token || "")) {
        throw new Error("The secure team-chat session could not be established.");
      }
      sessionStorage.setItem(customerSessionKey(conversationId), result.token);
      customerMessageCursor.current = null;
      seenCustomerMessageIds.current.clear();
      setCustomerSessionStatus("connected");
      setCustomerChatError("");
      setTeamChatRetry(false);
      setBookingFlow({
        ...bookingFlow,
        chatRequested: true,
        teamChatStatus: "WAITING_FOR_EMPLOYEE",
        followUpStep: "requested",
        booking: {
          ...bookingFlow.booking,
          responseDeadlineAt: result.response_deadline_at || result.responseDeadlineAt || bookingFlow.booking.responseDeadlineAt,
        },
        transcript: [
          ...(bookingFlow.transcript || []),
          ...(customerQuestion ? [customerQuestion] : []),
          {
            role: "assistant",
            content: "Absolutely! 😊 Please wait for up to 2 minutes. Our property specialist will contact you here in the message section and help you with your questions. You can continue chatting here while we connect you with our team.",
          },
        ],
      });
      setMessages((old) => [
        ...old.map((item) => item.bookingConfirmation
          ? { ...item, bookingConfirmation: { ...item.bookingConfirmation, chatRequested: true, teamChatPrompt: false } }
          : item),
        {
          role: "assistant",
          content: "Absolutely! 😊 Please wait for up to 2 minutes. Our property specialist will contact you here in the message section and help you with your questions. You can continue chatting here while we connect you with our team.",
          properties: [],
        },
      ]);
    } catch {
      setInput(normalizedQuestion === "Customer requested a property specialist to follow up." ? "" : normalizedQuestion);
      setError("Team chat is temporarily unavailable. Your site-visit request is still saved.");
      setTeamChatRetry(true);
    } finally {
      teamChatSubmission.current = false;
      setSending(false);
    }
  }

  async function loadAdminSection(nextSection, key = adminKey) {
    setSection(nextSection);
    setMobileNav(false);
    setLoadingPage(true);
    try {
      if (nextSection === "dashboard") setDashboard(await request("/api/admin/dashboard", {}, key));
      if (nextSection === "properties") await loadInventory();
      if (nextSection === "conversations") setConversations(await request("/api/admin/conversations", {}, key));
      if (nextSection === "database") {
        const stats = await request("/api/admin/database/stats", {}, key);
        const result = await loadDatabaseRows(databaseTab, 1, databaseQuery, databaseFilter, databaseSort, databaseOrder, key);
        setDatabaseStats(stats);
        setDatabaseRows(result.items);
        setDatabaseTotal(result.total);
        setDatabasePage(1);
      }
      setAdminError("");
    } catch (issue) {
      if (issue.message.includes("admin key")) {
        setAdminError("");
        setAdminModal(true);
      } else {
        setError(issue.message);
      }
    } finally {
      setLoadingPage(false);
    }
  }

  async function loadDatabaseRows(tab, page, query, filter, sort, order, key = adminKey) {
    const params = new URLSearchParams({ q: query, page: String(page), page_size: "10", sort_by: sort, order });
    const endpoint = {
      properties: "/api/admin/database/properties",
      enquiries: "/api/admin/database/enquiries",
      conversations: "/api/admin/database/conversations",
    }[tab];
    if (tab === "properties" && filter) params.set("transaction_type", filter);
    if (tab === "enquiries" && filter) params.set("status", filter);
    const result = await request(`${endpoint}?${params.toString()}`, {}, key);
    return result;
  }

  async function loadDatabase(tab = databaseTab, page = 1, query = databaseQuery, filter = databaseFilter, sort = databaseSort, order = databaseOrder, key = adminKey) {
    setSection("database");
    setLoadingPage(true);
    try {
      const [stats, result] = await Promise.all([
        request("/api/admin/database/stats", {}, key),
        loadDatabaseRows(tab, page, query, filter, sort, order, key),
      ]);
      setDatabaseTab(tab);
      setDatabaseStats(stats);
      setDatabaseRows(result.items);
      setDatabaseTotal(result.total);
      setDatabasePage(page);
      setDatabaseQuery(query);
      setDatabaseSearchInput(query);
      setDatabaseFilter(filter);
      setDatabaseSort(sort);
      setDatabaseOrder(order);
      setAdminError("");
      setError("");
    } catch (issue) {
      if (issue.message.toLowerCase().includes("admin key")) setAdminModal(true);
      else setError(issue.message);
    } finally {
      setLoadingPage(false);
    }
  }

  async function openPropertyDetails(property) {
    try {
      if (property.demo_data === false) {
        setSelectedRecord({ type: "property", property });
        return;
      }
      const propertyId = property.id || property.property_id;
      const record = await request(`/api/properties/${encodeURIComponent(propertyId)}`);
      setSelectedRecord({ type: "property", property: record });
    } catch (issue) {
      setError(issue.message);
    }
  }

  async function openEnquiryDetails(id) {
    try {
      const record = await request(`/api/admin/database/enquiries/${id}`, {}, adminKey);
      setSelectedRecord({ type: "enquiry", enquiry: record });
    } catch (issue) {
      setError(issue.message);
    }
  }

  async function submitAdminKey(event) {
    event.preventDefault();
    setAdminError("");
    try {
      await request("/api/admin/dashboard", {}, adminInput);
      setAdminKey(adminInput);
      setAdminModal(false);
      await loadAdminSection(section, adminInput);
    } catch (issue) {
      setAdminError(issue.message);
    }
  }

  async function openConversation(id) {
    try {
      setSelectedConversation(id);
      setHistory((await request(`/api/admin/conversations/${id}`, {}, adminKey)).messages);
    } catch (issue) {
      setError(issue.message);
    }
  }

  function startNewChat() {
    if (conversationId) sessionStorage.removeItem(customerSessionKey(conversationId));
    sessionStorage.removeItem(CHAT_STATE_KEY);
    setInput("");
    customerMessageCursor.current = null;
    seenCustomerMessageIds.current.clear();
    setConversationId(null);
    setBookingFlow(null);
    setLiveChatStatus(null);
    setCustomerContext({});
    setBookingTimeLeft(null);
    setCustomerSessionStatus(null);
    setCustomerChatError("");
    setCrmRetry(false);
    setCrmSyncStatus(null);
    setFailedMessage(null);
    setError("");
    nearChatBottom.current = true;
    previousMessageIds.current = new Set();
    setNewMessageCount(0);
    setMessages(initialMessages);
  }

  function navigate(item) {
    setError("");
    if (item === "chat" || item === "search") {
      setSection(item);
      setMobileNav(false);
      return;
    }
    if (item === "database") {
      loadDatabase();
      setMobileNav(false);
      return;
    }
    loadAdminSection(item);
  }

  const activeSectionName = {
    chat: "HAVEN", search: "Property Search", dashboard: "Overview",
    properties: "Property Listings", conversations: "AI Conversations",
    database: "Database",
  }[section];
  const listingsPresentation = getListingsPresentation(
    crmInventoryStatus,
    inventoryCounts,
    demoListingsEnabled,
  );
  const isFreshChat = !conversationId && messages.length === 0 && !bookingFlow;
  const activeBookingStep = bookingFlow?.status === "collecting" ? bookingFlow.step : null;
  const bookingInputTypes = {
    name: "text",
    phone: "tel",
    email: "email",
    date: "text",
    time: "text",
    meeting_location: "text",
  };
  const localToday = indiaDate();

  if (showWelcome) {
    return (
      <WelcomeLanding
        properties={properties}
        inventoryCounts={inventoryCounts}
        crmStatus={crmInventoryStatus}
        inventoryError={inventoryError}
      />
    );
  }

  return (
    <div className="app-shell" data-theme="light">
      <aside className={`sidebar ${mobileNav ? "sidebar-open" : ""}`}>
        <div className="brand">
          <div className="brand-mark"><Home size={19} strokeWidth={2.2} /></div>
          <div><div className="brand-name">HAVEN</div><div className="brand-caption">PROPERTY, THOUGHTFULLY FOUND</div></div>
          <button className="mobile-close" onClick={() => setMobileNav(false)} aria-label="Close menu"><X size={18} /></button>
        </div>
        <div className="workspace-label">WORKSPACE</div>
        <nav className="main-nav">
          <button className={`nav-item ${section === "chat" ? "active" : ""}`} onClick={() => navigate("chat")}><MessageCircle size={17} /><span>HAVEN</span><span className="nav-live" /></button>
          <button className={`nav-item ${section === "search" ? "active" : ""}`} onClick={() => navigate("search")}><Search size={17} /><span>Property Search</span></button>
          <button className={`nav-item ${section === "dashboard" ? "active" : ""}`} onClick={() => navigate("dashboard")}><LayoutDashboard size={17} /><span>Overview</span></button>
          <button className={`nav-item ${section === "properties" ? "active" : ""}`} onClick={() => navigate("properties")}><Building2 size={17} /><span>Property listings</span></button>
          <button className={`nav-item ${section === "conversations" ? "active" : ""}`} onClick={() => navigate("conversations")}><MessageCircle size={17} /><span>Conversations</span></button>
          <button className={`nav-item ${section === "database" ? "active" : ""}`} onClick={() => navigate("database")}><Building2 size={17} /><span>Database</span></button>
        </nav>
        <div className="sidebar-bottom">
          <div className="demo-side-card">
            <div className="demo-side-icon"><Sparkles size={15} /></div>
            <div className="demo-side-title">A thoughtful first step.</div>
            <div className="demo-side-copy">HAVEN is ready to help you find a place that feels like home.</div>
            <button onClick={() => navigate("chat")}>Start a conversation <ArrowUpRight size={13} /></button>
          </div>
          <div className="user-profile">
            <div className="profile-avatar">H</div>
            <div className="profile-copy"><strong>HAVEN</strong><span>{listingsPresentation.profile}</span></div>
            <button aria-label="Workspace settings" onClick={() => { setAdminInput(""); setAdminModal(true); }}><ChevronDown size={16} /></button>
          </div>
        </div>
      </aside>
      {mobileNav && <button className="nav-scrim" onClick={() => setMobileNav(false)} aria-label="Close navigation" />}

      <main className="main-panel">
        <header className="topbar">
          <div className="topbar-left"><button className="mobile-menu" onClick={() => setMobileNav(true)} aria-label="Open menu"><Menu size={19} /></button><span className="breadcrumb">Workspace</span><span className="crumb-slash">/</span><span className="breadcrumb-current">{activeSectionName}</span></div>
          <div className="topbar-right">
            <span className={`demo-top-pill ${listingsPresentation.tone}`}><span />{listingsPresentation.badge}</span>
            <div className="topbar-divider" />
            <div className="top-avatar">H</div>
          </div>
        </header>

        <div className="page-content">
          {error && <div className="error-banner"><CircleHelp size={16} />{error}<button onClick={() => setError("")}><X size={14} /></button></div>}
          {section === "chat" && (
            <section className="assistant-page">
              <div className={`chat-heading ${isFreshChat ? "chat-heading-empty" : ""}`}>
                <div>
                  <div className="eyebrow"><span className="eyebrow-dot" /> YOUR INDIA-WIDE PROPERTY CONCIERGE</div>
                  <h1>Find your place.<br /><span>Start with a conversation.</span></h1>
                  <p>Tell me what matters most — I’ll search current property listings for you.</p>
                </div>
                <div className="assistant-status"><div className="assistant-avatar"><Sparkles size={20} /></div><div><strong>{CHATBOT_NAME}</strong><span><i /> Here to help</span></div></div>
              </div>
              <div className="chat-workspace">
                <div className="conversation-panel">
                  <div className="conversation-meta">
                    <span><span className="live-dot" /> HAVEN</span>
                    <span>{listingsPresentation.conversation}</span>
                    <button className="new-chat-button" type="button" onClick={startNewChat}>
                      <Plus size={14} /> New chat
                    </button>
                  </div>
                  <div className="messages-viewport">
                    <div className="messages-area" ref={messagesArea} onScroll={handleMessagesScroll}>
                      {isFreshChat ? (
                        <div className="chat-welcome">
                          <div className="chat-welcome-mark"><Sparkles size={27} /></div>
                          <div className="chat-welcome-kicker">HAVEN · YOUR PROPERTY CONCIERGE</div>
                          <p className="chat-welcome-greeting">{CHAT_WELCOME_MESSAGE}</p>
                          <h2>Let&apos;s find your perfect home.</h2>
                          <p>Tell HAVEN what you&apos;re looking for. Discover properties, explore locations and find a home that matches your lifestyle and budget.</p>
                          <div className="chat-welcome-prompts">
                            {chatWelcomeSuggestions.map(({ title, description, prompt, icon: SuggestionIcon }) => (
                              <button type="button" key={title} onClick={() => sendMessage(prompt)} aria-label={`${title}: ${description}`}>
                                <span className="chat-welcome-prompt-icon"><SuggestionIcon size={17} /></span>
                                <span className="chat-welcome-prompt-copy"><strong>{title}</strong><small>{description}</small></span>
                                <ArrowUpRight size={15} className="chat-welcome-prompt-arrow" />
                              </button>
                            ))}
                          </div>
                        </div>
                      ) : messages.map((item) => (
                        <ChatBubble
                          item={item}
                          onViewDetails={openPropertyDetails}
                          onRequestVisit={requestSiteVisit}
                          onConfirmBooking={beginBookingConfirmation}
                          onEditBooking={editBookingDetails}
                          onSelectBookingEdit={selectBookingEdit}
                          onRequestTeamChat={requestTeamMemberChat}
                          onDeclineTeamChat={() => handleBookingFollowUp("No, thank you")}
                          onWorkflowAction={(action) => sendMessage(action, { startBooking: false })}
                          onSelectProperty={(property) => sendMessage(
                            "I'd like to select this property.",
                            {
                              startBooking: false,
                              selectedPropertyRef: property.property_ref,
                            },
                          )}
                          selectedPropertyRef={customerContext.selected_property_ref}
                          bookingTimeLeft={bookingTimeLeft}
                          bookingTeamChatStatus={bookingFlow?.teamChatStatus}
                          bookingSubmitting={sending}
                          key={item.id}
                        />
                      ))}
                      {sending && <div className="chat-row chat-row-ai" role="status" aria-label="HAVEN is responding"><div className="assistant-avatar small"><Sparkles size={15} /></div><div className="typing-bubble"><span /><span /><span /></div></div>}
                    </div>
                    <button
                      type="button"
                      className={`new-messages-button${newMessageCount > 0 ? " is-visible" : ""}`}
                      onClick={scrollToLatestMessage}
                      disabled={newMessageCount === 0}
                      aria-label={newMessageCount > 0 ? `${newMessageCount} new messages. Scroll to latest` : "No new messages"}
                      aria-hidden={newMessageCount === 0}
                      tabIndex={newMessageCount > 0 ? 0 : -1}
                    >
                      <ArrowDown size={17} />
                      <span className="new-messages-count">{newMessageCount}</span>
                    </button>
                  </div>
                  {(error || crmRetry || failedMessage) && <div className="chat-error" role="status">
                    <CircleHelp size={14} /> {error || "Your enquiry has not been confirmed yet."}
                    {failedMessage && <button type="button" onClick={retryFailedMessage} disabled={sending}>Retry message</button>}
                    {teamChatRetry && <button type="button" onClick={() => requestTeamMemberChat()}>Retry team chat</button>}
                    {crmRetry && <button type="button" onClick={() => sendMessage("Please retry saving my enquiry.", { startBooking: false })} disabled={sending}>Retry enquiry</button>}
                  </div>}
                  <div className="composer-wrap">
                    {!bookingFlow && !isFreshChat && messages.length < 3 && <div className="suggestion-row">{suggestions.map((prompt) => <button key={prompt} onClick={() => sendMessage(prompt)}>{prompt}<ArrowUpRight size={12} /></button>)}</div>}
                    <form className="composer" onSubmit={(event) => {
                      event.preventDefault();
                      if (activeBookingStep) submitBookingAnswer();
                      else if (!["summary", "editing", "confirming"].includes(bookingFlow?.status)) sendMessage();
                    }}>
                      <input
                        ref={inputRef}
                        type={activeBookingStep ? bookingInputTypes[activeBookingStep] : "text"}
                        value={input}
                        onChange={(event) => setInput(event.target.value)}
                        placeholder={activeBookingStep ? bookingPrompts[activeBookingStep] : "Describe the home you have in mind..."}
                        aria-label={activeBookingStep ? bookingLabels[activeBookingStep] : `Message ${CHATBOT_NAME}`}
                        maxLength={activeBookingStep ? 1000 : 4000}
                        disabled={Boolean(bookingFlow && !activeBookingStep && bookingFlow.status !== "confirmed")}
                      />
                      <button type="submit" className="send-btn" disabled={!input.trim() || sending || Boolean(bookingFlow && !activeBookingStep && bookingFlow.status !== "confirmed")} aria-label={activeBookingStep ? "Send booking detail" : `Message ${CHATBOT_NAME}`}>
                        {sending ? <LoaderCircle size={17} className="spin" /> : <Send size={17} />}
                      </button>
                    </form>
                    {bookingFlow?.chatRequested && bookingFlow?.teamChatStatus === "WAITING_FOR_EMPLOYEE" && (
                      <div className="live-chat-status" role="status">
                        {customerChatError ? `Team chat temporarily unavailable: ${customerChatError}` : "Your request is with the property team. Replies will appear here."}
                      </div>
                    )}
                    {customerSessionStatus === "unavailable" && (
                      <div className="live-chat-status unavailable" role="status">
                        Live chat with the property team is unavailable right now{customerChatError ? `: ${customerChatError}` : ""}. {CHATBOT_NAME} is still available.
                      </div>
                    )}
                    <div className="composer-note"><LockKeyhole size={12} /> Your conversation is private <span>·</span> {listingsPresentation.profile}</div>
                  </div>
                </div>
              </div>
              <div className="chat-support-cards">
                  <TelegramConnectionCard compact />
                  <div className="concierge-note"><div className="concierge-icon"><Sparkles size={15} /></div><div><strong>A better search, together.</strong><p>Share your budget, ideal location, and what you need in a home. HAVEN will take it from there.</p></div></div>
              </div>
            </section>
          )}

          {section === "search" && (
            <PropertyWorkspace
              properties={properties}
              inventoryCounts={inventoryCounts}
              demoListingsEnabled={demoListingsEnabled}
              crmStatus={crmInventoryStatus}
              inventoryError={inventoryError}
              onRefresh={loadInventory}
              onRequestVisit={requestSiteVisit}
              bookingFlow={bookingFlow}
            />
          )}

          {section === "dashboard" && (
            <section className="admin-page">
              <div className="page-title-row"><div><div className="eyebrow">YOUR BUSINESS AT A GLANCE</div><h1>Good morning, HAVEN.</h1><p>Here’s what’s happening with your enquiries today.</p></div><div className="date-chip"><CalendarDays size={15} /> Live overview</div></div>
              <div className="metric-grid">
                <MetricCard label="Total enquiries" value={dashboard?.total_enquiries ?? "—"} note="All customer conversations" icon={Users} tone="lilac" />
                <MetricCard label="New enquiries" value={dashboard?.new_enquiries ?? "—"} note="Awaiting first response" icon={Sparkles} tone="mint" />
                <MetricCard label="Qualified leads" value={dashboard?.qualified_leads ?? "—"} note="Ready for a conversation" icon={WandSparkles} tone="peach" />
                <MetricCard label="Follow-up required" value={dashboard?.follow_up_required ?? "—"} note="Keep the conversation going" icon={Clock3} tone="blue" />
                <MetricCard label="Site visits" value={dashboard?.interested_customers ?? "—"} note="Customers ready to visit" icon={CalendarDays} tone="lilac" />
                <MetricCard label="Converted leads" value={dashboard?.converted_leads ?? "—"} note="Marked as converted" icon={Check} tone="mint" />
              </div>
              <div className="dashboard-grid">
                <div className="table-card">
                  <div className="card-heading"><div><h2>Recent enquiries</h2><p>The latest people looking for a place to call home.</p></div><button className="text-button" onClick={() => loadDatabase("enquiries", 1, "", "", "created_at", "desc")}>View all <ArrowUpRight size={14} /></button></div>
                  <EnquiryTable items={dashboard?.recent_enquiries || []} />
                </div>
                <div className="dashboard-aside">
                  <div className="inventory-card"><div className="inventory-card-top"><div className="inventory-icon large"><Building2 size={19} /></div><span className="mini-status"><i /> Updated</span></div><div className="inventory-count">{inventoryTotal}</div><h3>Available properties</h3><p>{inventoryCounts.demo} illustrative sample{demoListingsEnabled ? "" : " (not shown)"} · {inventoryCounts.crm} available listings.</p><button className="text-button" onClick={() => navigate("properties")}>Explore properties <ArrowUpRight size={14} /></button></div>
                  <div className="pipeline-card"><div className="pipeline-heading"><h3>Lead pipeline</h3><span>{dashboard?.total_enquiries || 0} total</span></div>{(dashboard?.lead_pipeline || []).map((item) => <div className="pipeline-row" key={item.status}><span>{item.status}</span><div className="pipeline-track"><i style={{ width: `${dashboard?.total_enquiries ? Math.max(0, item.count / dashboard.total_enquiries * 100) : 0}%` }} /></div><strong>{item.count}</strong></div>)}</div>
                  <div className="followup-card"><div className="followup-icon"><BadgeIndianRupee size={18} /></div><h3>Thoughtful follow-ups<br />make a difference.</h3><p>Every conversation is a chance to understand what home means to someone.</p><button onClick={() => loadDatabase("enquiries", 1, "", "", "created_at", "desc")}>View inquiries in Database <ArrowUpRight size={13} /></button></div>
                </div>
              </div>
            </section>
          )}

          {section === "properties" && (
            <section className="admin-page">
              <div className="page-title-row"><div><div className="eyebrow">PROPERTY INVENTORY</div><h1>Property listings</h1><p>{demoListingsEnabled ? "Browse illustrative sample properties and currently available listings." : "Browse currently available property listings."}</p></div><div className="count-chip"><Building2 size={15} /> {inventoryTotal} properties</div></div>
              {inventoryError && <div className="chat-error" role="alert">{inventoryError}</div>}
              {properties.length ? <div className="listing-grid">{properties.map((property) => <PropertyCard key={property.property_ref || property.id} property={property} onViewDetails={openPropertyDetails} />)}</div> : !inventoryError && <p className="empty-state">No currently available properties were found.</p>}
            </section>
          )}

          {section === "conversations" && (
            <section className="admin-page">
              <div className="page-title-row"><div><div className="eyebrow">EVERY QUESTION, UNDERSTOOD</div><h1>Conversations</h1><p>Review how HAVEN supports customers through their property search.</p></div><div className="count-chip"><MessageCircle size={15} /> {conversations.length} conversations</div></div>
              {selectedConversation ? (
                <div className="history-card"><div className="card-heading"><div><h2>Conversation transcript</h2><p>Conversation {selectedConversation.slice(0, 8)} · Private admin view</p></div><button className="text-button" onClick={() => { setSelectedConversation(null); setHistory([]); }}><ArrowDownLeft size={14} /> Back to conversations</button></div><div className="history-messages">{history.map((item, index) => <div key={index} className={`history-message ${item.role === "user" ? "user" : ""}`}><span>{item.role === "user" ? "CUSTOMER" : item.role === "employee" ? "TEAM HANDOFF" : "HAVEN"}</span>{item.role === "user" ? <p>{item.content}</p> : <MarkdownMessage>{item.content}</MarkdownMessage>}</div>)}</div></div>
              ) : loadingPage ? <LoadingState /> : <div className="conversation-list">{conversations.map((item) => <button className="conversation-item" key={item.conversation_id} onClick={() => openConversation(item.conversation_id)}><div className="conversation-avatar"><MessageCircle size={17} /></div><div className="conversation-summary"><strong>{item.customer_name}</strong><span>{sanitizeAssistantText(item.last_message) || "No messages yet"}</span><small>{item.message_count} messages · {timeLabel(item.updated_at)}</small></div><ArrowUpRight size={16} /></button>)}{!conversations.length && <EmptyState title="No conversations yet" copy="Customer conversations will appear here after the first chat." />}</div>}
            </section>
          )}

          {section === "database" && (
            <section className="admin-page">
              <div className="page-title-row">
                <div><div className="eyebrow">CONNECTED RECORDS</div><h1>Database management</h1><p>Search and inspect property inventory, customer inquiries and conversation history. Customer data is admin-protected.</p></div>
                <div className="count-chip"><LockKeyhole size={15} /> Private workspace</div>
              </div>
              <div className="database-stat-grid">
                <MetricCard label="HAVEN Demo Properties" value={databaseStats?.demo_total ?? "—"} note="Original local demo records" icon={Sparkles} tone="peach" />
                <MetricCard label="Live Properties" value={databaseStats?.crm_total ?? "—"} note="All listing statuses" icon={Building2} tone="mint" />
                <MetricCard label="Total Properties" value={databaseStats?.total_properties ?? "—"} note="Distinct records across sources" icon={Building2} tone="blue" />
                {databaseStats?.other_local_total > 0 && <MetricCard label="Other local properties" value={databaseStats.other_local_total} note="Stored outside the two inventory sources" icon={Home} tone="peach" />}
                <MetricCard label="Customer enquiries" value={databaseStats?.total_enquiries ?? "—"} note="Saved lead records" icon={Users} tone="lilac" />
                <MetricCard label="Conversations" value={databaseStats?.total_conversations ?? "—"} note="Persisted chat threads" icon={MessageCircle} tone="blue" />
              </div>
              <div className="database-panel">
                <div className="database-tabs" role="tablist" aria-label="Database tables">
                  {[["properties", "Properties", Building2], ["enquiries", "Customer enquiries", Users], ["conversations", "Conversation history", MessageCircle]].map(([tab, title, Icon]) => (
                    <button className={`database-tab ${databaseTab === tab ? "selected" : ""}`} key={tab} onClick={() => loadDatabase(tab, 1, "", "", "created_at", "desc")} role="tab" aria-selected={databaseTab === tab}><Icon size={16} />{title}</button>
                  ))}
                </div>
                <form className="database-toolbar" onSubmit={(event) => { event.preventDefault(); loadDatabase(databaseTab, 1, databaseSearchInput, databaseFilter, databaseSort, databaseOrder); }}>
                  <label className="database-search"><Search size={16} /><input value={databaseSearchInput} onChange={(event) => setDatabaseSearchInput(event.target.value)} placeholder={`Search ${databaseTab}...`} aria-label="Search database records" /><button type="submit">Search</button></label>
                  {databaseTab !== "conversations" && <label className="database-filter"><SlidersHorizontal size={15} /><select value={databaseFilter} onChange={(event) => loadDatabase(databaseTab, 1, databaseQuery, event.target.value, databaseSort, databaseOrder)} aria-label="Filter records">
                    <option value="">All {databaseTab === "properties" ? "transactions" : "lead statuses"}</option>
                    {databaseTab === "properties" ? <><option value="sale">For sale</option><option value="rent">For rent</option></> : statuses.map((status) => <option key={status} value={status}>{status}</option>)}
                  </select></label>}
                  <label className="database-sort"><span>Sort by</span><select value={databaseSort} onChange={(event) => loadDatabase(databaseTab, 1, databaseQuery, databaseFilter, event.target.value, databaseOrder)} aria-label="Sort records">
                    {(databaseTab === "properties" ? [["created_at", "Created date"], ["name", "Name"], ["location", "Location"], ["price", "Price"], ["bhk", "Bedrooms"]] : databaseTab === "enquiries" ? [["created_at", "Created date"], ["customer_name", "Customer"], ["lead_status", "Status"], ["category", "Category"]] : [["updated_at", "Last updated"], ["created_at", "Created date"]]).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
                  </select></label>
                  <button type="button" className="sort-direction" onClick={() => loadDatabase(databaseTab, 1, databaseQuery, databaseFilter, databaseSort, databaseOrder === "asc" ? "desc" : "asc")} title={sortDirectionLabel(databaseSort, databaseOrder)}><ArrowUpRight size={16} />{sortDirectionLabel(databaseSort, databaseOrder)}</button>
                </form>
                {loadingPage ? <LoadingState /> : (
                  <>
                    <div className="database-table-wrap">
                      {databaseTab === "properties" && <DatabasePropertiesTable items={databaseRows} onDetails={openPropertyDetails} />}
                      {databaseTab === "enquiries" && <DatabaseEnquiriesTable items={databaseRows} onDetails={openEnquiryDetails} />}
                      {databaseTab === "conversations" && <DatabaseConversationsTable items={databaseRows} onDetails={async (item) => {
                        try {
                          const detail = await request(`/api/admin/conversations/${item.conversation_id}`, {}, adminKey);
                          setSelectedRecord({ type: "conversation", conversation: item, messages: detail.messages });
                        } catch (issue) { setError(issue.message); }
                      }} />}
                    </div>
                    <div className="database-pagination"><span>{databaseTotal ? `Showing ${(databasePage - 1) * 10 + 1}–${Math.min(databasePage * 10, databaseTotal)} of ${databaseTotal} records` : "No matching records"}</span><div><button disabled={databasePage <= 1} onClick={() => loadDatabase(databaseTab, databasePage - 1)} aria-label="Previous page"><ChevronLeft size={17} /></button><strong>Page {databasePage} of {Math.max(1, Math.ceil(databaseTotal / 10))}</strong><button disabled={databasePage >= Math.ceil(databaseTotal / 10)} onClick={() => loadDatabase(databaseTab, databasePage + 1)} aria-label="Next page"><ChevronRight size={17} /></button></div></div>
                  </>
                )}
              </div>
            </section>
          )}
        </div>
      </main>

      {selectedRecord && <RecordModal record={selectedRecord} onClose={() => setSelectedRecord(null)} />}
      {adminModal && <div className="modal-backdrop" onMouseDown={(event) => { if (event.target === event.currentTarget) setAdminModal(false); }}><form className="admin-modal" onSubmit={submitAdminKey}><button type="button" className="modal-close" onClick={() => setAdminModal(false)} aria-label="Close"><X size={17} /></button><div className="modal-lock"><LockKeyhole size={20} /></div><div className="eyebrow">PRIVATE WORKSPACE</div><h2>Admin access</h2><p>Enter the existing backend Admin Key to unlock property inventory, customer inquiries, and conversation history.</p><label htmlFor="admin-key">Admin key</label><input id="admin-key" type="password" autoFocus value={adminInput} onChange={(event) => setAdminInput(event.target.value)} placeholder="Enter your admin key" />{adminError && <div className="modal-error">{adminError}</div>}<button type="submit" className="modal-submit" disabled={!adminInput.trim()}>Unlock workspace <ArrowUpRight size={15} /></button><div className="modal-footnote">Set ADMIN_API_KEY in the backend .env file.</div></form></div>}
    </div>
  );
}

function EnquiryTable({ items }) {
  if (!items.length) return <EmptyState title="No enquiries just yet" copy="When a customer starts a conversation, their lead will appear here." />;
  return (
    <div className="table-scroll">
      <table className="enquiry-table">
        <thead><tr><th>Customer</th><th>Interest</th><th>Received</th><th>Status</th></tr></thead>
        <tbody>{items.map((item) => {
          const customerName = displayScalar(item.customer_name) || "New customer";
          const contact = displayScalar(item.email) || displayScalar(item.phone) || "Contact not shared";
          const category = displayScalar(item.category) || "general";
          const location = displayScalar(item.requirements?.location);
          const leadStatus = displayScalar(item.lead_status) || "New";
          return <tr key={item.id}>
            <td><div className="customer-cell"><div className="customer-avatar">{customerName[0].toUpperCase()}</div><div><strong>{customerName}</strong><small>{contact}</small></div></div></td>
            <td><span className="interest-pill">{category}</span>{location && <small className="interest-location"><MapPin size={11} />{location}</small>}</td>
            <td className="date-cell">{timeLabel(item.created_at)}</td>
            <td><span className={`status-label status-${leadStatus.toLowerCase().replaceAll(" ", "-")}`}>{leadStatus}</span></td>
          </tr>;
        })}</tbody>
      </table>
    </div>
  );
}

function DatabasePropertiesTable({ items, onDetails }) {
  if (!items.length) return <EmptyState title="No properties found" copy="Try a different search or filter." />;
  return (
    <div className="table-scroll">
      <table className="enquiry-table database-table">
        <thead><tr><th>Source</th><th>Property ID</th><th>Property</th><th>Location</th><th>Type</th><th>BHK</th><th>Price</th><th>Rent / month</th><th>Area</th><th>Availability</th><th>Created</th><th /></tr></thead>
        <tbody>{items.map((item) => <tr key={item.id}>
          <td><span className="interest-pill">{item.demo_data ? "HAVEN Sample" : item.source === "crm" ? "Live listing" : "Local"}</span></td>
          <td className="mono-cell">{item.id}</td>
          <td><strong>{item.name}</strong><small className="table-subline">{item.furnishing}</small></td>
          <td>{item.location}</td><td>{item.property_type}</td><td>{item.bhk ?? "—"}</td>
          <td>{item.transaction_type === "sale" ? money(item.price) : "—"}</td>
          <td>{item.transaction_type === "rent" ? money(item.rent ?? item.price, "rent") : "—"}</td>
          <td>{Number(item.square_feet).toLocaleString("en-IN")} sqft</td>
          <td><span className="availability-label"><i />{item.availability}</span></td>
          <td className="date-cell">{timeLabel(item.created_at)}</td>
          <td><button className="row-action" onClick={() => onDetails(item)} aria-label={`View ${item.name}`}><Eye size={16} /></button></td>
        </tr>)}</tbody>
      </table>
    </div>
  );
}

function DatabaseEnquiriesTable({ items, onDetails }) {
  if (!items.length) return <EmptyState title="No enquiries found" copy="Enquiries saved from customer conversations will appear here." />;
  return (
    <div className="table-scroll">
      <table className="enquiry-table database-table">
        <thead><tr><th>ID</th><th>Customer</th><th>Email / phone</th><th>Requirements</th><th>Budget</th><th>Preferred location</th><th>Property type</th><th>Status</th><th>Created</th><th /></tr></thead>
        <tbody>{items.map((item) => {
          const requirements = item.requirements && typeof item.requirements === "object" && !Array.isArray(item.requirements)
            ? item.requirements
            : {};
          const bhk = displayScalar(requirements.bhk);
          const transactionType = displayScalar(requirements.transaction_type);
          const budget = typeof requirements.budget === "number" && Number.isFinite(requirements.budget)
            ? money(requirements.budget, transactionType)
            : "—";
          const location = displayScalar(requirements.location);
          const propertyType = displayScalar(requirements.property_type);
          return <tr key={item.id}>
            <td className="mono-cell">ENQ-{item.id}</td>
            <td><strong>{item.customer_name || "New customer"}</strong></td>
            <td>{item.email || item.phone || "Not shared"}</td>
            <td className="summary-cell">{[bhk && `${bhk} BHK`, transactionType].filter(Boolean).join(" · ") || displayScalar(item.summary) || "Not specified"}</td>
            <td>{budget}</td>
            <td>{location || "—"}</td>
            <td>{propertyType || "—"}</td>
            <td><span className={`status-label status-${(item.lead_status || "New").toLowerCase().replaceAll(" ", "-")}`}>{item.lead_status || "New"}</span></td>
            <td className="date-cell">{timeLabel(item.created_at)}</td>
            <td><button className="row-action" onClick={() => onDetails(item.id)} aria-label={`View enquiry ${item.id}`}><Eye size={16} /></button></td>
          </tr>;
        })}</tbody>
      </table>
    </div>
  );
}

function DatabaseConversationsTable({ items, onDetails }) {
  if (!items.length) return <EmptyState title="No conversation records found" copy="Saved customer and AI messages will appear here." />;
  return (
    <div className="table-scroll">
      <table className="enquiry-table database-table">
        <thead><tr><th>Conversation ID</th><th>Customer / lead ID</th><th>Customer message</th><th>AI response</th><th>Timestamp</th><th /></tr></thead>
        <tbody>{items.map((item, index) => <tr key={`${item.conversation_id}-${index}`}>
          <td className="mono-cell">{item.conversation_id.slice(0, 8)}…</td>
          <td>{item.customer_id ? `ENQ-${item.customer_id}` : "—"}</td>
          <td className="message-preview">{item.customer_message}</td>
          <td className="message-preview">{item.ai_response || "Awaiting response"}</td>
          <td className="date-cell">{dateTimeLabel(item.timestamp)}</td>
          <td><button className="row-action" onClick={() => onDetails(item)} aria-label="View full conversation"><Eye size={16} /></button></td>
        </tr>)}</tbody>
      </table>
    </div>
  );
}

function RecordModal({ record, onClose }) {
  const detail = record;
  const property = detail.type === "property" ? detail.property : null;
  const enquiry = detail.type === "enquiry" ? detail.enquiry : null;
  const conversation = detail.type === "conversation" ? detail.conversation : null;
  const requirements = enquiry?.requirements || {};
  return (
    <div className="modal-backdrop" onMouseDown={(event) => { if (event.target === event.currentTarget) onClose(); }}>
      <section className="record-modal" role="dialog" aria-modal="true" aria-label="Database record details">
        <button type="button" className="modal-close" onClick={onClose} aria-label="Close record details"><X size={17} /></button>
        {property && <>
          <div className="record-photo">{property.image_url ? <img src={property.image_url} alt={property.name} /> : <div className="property-image-placeholder"><Building2 size={30} /></div>}<span className="crm-pill">LIVE LISTING</span></div>
          <div className="record-content"><div className="eyebrow">{property.id || property.property_id} · {listingLocation(property)}</div><h2>{property.name}</h2><p className="record-intro">{property.description}</p>
            <div className="record-fact-grid"><span>Property type<strong>{property.bhk || "—"} BHK {property.property_type}</strong></span><span>{property.transaction_type === "rent" ? "Monthly rent" : "Price"}<strong>{money(property.price, property.transaction_type)}</strong></span><span>Built-up area<strong>{Number(property.square_feet || 0).toLocaleString("en-IN")} sq.ft.</strong></span><span>Availability<strong>{property.availability || "Confirm with team"}</strong></span><span>Furnishing<strong>{property.furnishing || "Not specified"}</strong></span><span>Possession<strong>{property.possession_date || "Confirm with team"}</strong></span><span>Full address<strong>{property.full_address || property.address || "Contact the property team for the address."}</strong></span></div>
            <h3>Amenities</h3><div className="amenity-chips">{(property.amenities || []).map((amenity) => <span key={amenity}>{amenity}</span>)}</div><p className="record-footnote">Availability can change; please confirm with the property team.</p>
          </div>
        </>}
        {enquiry && <div className="record-content"><div className="eyebrow">CUSTOMER ENQUIRY · ENQ-{enquiry.id}</div><h2>{enquiry.customer_name}</h2><p className="record-intro">{enquiry.summary || "No summary saved for this enquiry."}</p>
          <div className="record-fact-grid"><span>Email<strong>{enquiry.email || "Not provided"}</strong></span><span>Phone<strong>{enquiry.phone || "Not provided"}</strong></span><span>Category<strong>{enquiry.category}</strong></span><span>Lead status<strong>{enquiry.lead_status}</strong></span><span>Created<strong>{dateTimeLabel(enquiry.created_at)}</strong></span><span>Budget<strong>{requirements.budget ? money(requirements.budget, requirements.transaction_type) : "Not provided"}</strong></span><span>Preferred location<strong>{requirements.location || "Not provided"}</strong></span><span>Property type<strong>{requirements.property_type || "Not provided"}</strong></span></div>
          <h3>Requirements shared</h3><div className="requirement-chips">{Object.entries(requirements).filter(([, value]) => value !== null && value !== "" && value !== undefined).map(([key, value]) => <span key={key}><b>{key.replaceAll("_", " ")}:</b> {key === "budget" ? money(value, requirements.transaction_type) : String(value)}</span>)}</div>
          <h3>Conversation</h3><div className="record-transcript">{(enquiry.messages || []).map((item, index) => <div className={`history-message ${item.role === "user" ? "user" : ""}`} key={index}><span>{item.role === "user" ? "CUSTOMER" : "HAVEN"} · {dateTimeLabel(item.created_at)}</span>{item.role === "user" ? <p>{item.content}</p> : <MarkdownMessage>{item.content}</MarkdownMessage>}</div>)}</div>
        </div>}
        {conversation && <div className="record-content"><div className="eyebrow">CONVERSATION · CUSTOMER {conversation.customer_id ? `ENQ-${conversation.customer_id}` : "NOT IDENTIFIED"}</div><h2>Conversation history</h2><p className="record-intro">Started with: “{conversation.customer_message}”</p><div className="record-transcript">{(detail.messages || []).map((item, index) => <div className={`history-message ${item.role === "user" ? "user" : ""}`} key={index}><span>{item.role === "user" ? "CUSTOMER" : "HAVEN"} · {dateTimeLabel(item.created_at)}</span>{item.role === "user" ? <p>{item.content}</p> : <MarkdownMessage>{item.content}</MarkdownMessage>}</div>)}</div></div>}
      </section>
    </div>
  );
}

function EmptyState({ title, copy }) {
  return <div className="empty-state"><div className="empty-icon"><MessageCircle size={20} /></div><strong>{title}</strong><p>{copy}</p></div>;
}

function LoadingState() {
  return <div className="loading-state"><LoaderCircle className="spin" size={22} /> Loading workspace data…</div>;
}

export default App;
