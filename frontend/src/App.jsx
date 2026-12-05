import { useEffect, useRef, useState } from "react";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import {
  ArrowDownLeft, ArrowUpRight, BadgeIndianRupee, BedDouble, Building2,
  CalendarDays, Check, ChevronDown, ChevronLeft, ChevronRight, CircleHelp, Clock3,
  Eye, Home, LayoutDashboard, ListFilter, LoaderCircle, LockKeyhole, MapPin,
  Menu, MessageCircle, Plus, Search, Send, SlidersHorizontal, Sparkles, Users,
  WandSparkles, X,
} from "lucide-react";

const API_BASE = import.meta.env.VITE_API_URL || "http://localhost:8000";
const suggestions = [
  "Find a 2BHK in Porur under ₹60 lakh",
  "Show ready-to-move 3BHK villas",
  "What rentals are available on OMR?",
];
const statuses = ["New", "Contacted", "Qualified", "Site Visit Scheduled", "Converted", "Lost"];

function money(value, type = "sale") {
  if (type === "rent") return `₹${Number(value).toLocaleString("en-IN")} / mo`;
  if (value >= 10000000) return `₹${(value / 10000000).toFixed(value % 10000000 ? 2 : 0)} Cr`;
  return `₹${(value / 100000).toFixed(value % 100000 ? 1 : 0)} L`;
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

function MarkdownMessage({ children }) {
  return (
    <div className="markdown-content">
      <ReactMarkdown remarkPlugins={[remarkGfm]}>{normalizeMarkdown(children)}</ReactMarkdown>
    </div>
  );
}

async function request(path, options = {}, adminKey = "") {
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
    throw new Error(body.detail || `Request failed (${response.status})`);
  }
  return response.json();
}

function PropertyCard({ property, onViewDetails }) {
  return (
    <article className="property-card">
      <div className="property-photo">
        <img src={property.image_url} alt={property.name} loading="lazy" />
        <span className="demo-pill">DEMO LISTING</span>
        <button className="photo-open" aria-label="View listing"><ArrowUpRight size={17} /></button>
      </div>
      <div className="property-info">
        <div className="property-price">{money(property.price, property.transaction_type)}</div>
        <h3>{property.name}</h3>
        <div className="property-type">{property.bhk || "—"} BHK {property.furnishing} {property.property_type}</div>
        <div className="property-location"><MapPin size={14} /> {property.location}, Chennai</div>
        <div className="property-specs">
          <span><BedDouble size={15} /> {property.bhk || "—"} BHK</span>
          <span><Home size={15} /> {property.square_feet.toLocaleString("en-IN")} sqft</span>
          <span>{(property.amenities || []).slice(0, 3).join(" · ")}</span>
        </div>
        <div className="property-card-foot">
          <span className="availability-dot" /> {property.availability} <span className="dot-sep">·</span> {property.possession_date}
        </div>
        {onViewDetails && <button className="property-details-link" onClick={() => onViewDetails(property)}>View details <ArrowUpRight size={14} /></button>}
      </div>
    </article>
  );
}

function ChatBubble({ item, onViewDetails }) {
  return (
    <div className={`chat-row ${item.role === "user" ? "chat-row-user" : ""}`}>
      {item.role !== "user" && <div className="assistant-avatar small"><Sparkles size={15} /></div>}
      <div className={`chat-bubble ${item.role === "user" ? "user-bubble" : "assistant-bubble"}`}>
        {item.role === "user" ? <div className="bubble-text">{item.content}</div> : <MarkdownMessage>{item.content}</MarkdownMessage>}
        {item.properties?.length > 0 && (
          <div className="chat-property-list">
            {item.properties.map((property) => <PropertyCard key={property.property_id || property.id} property={property} onViewDetails={onViewDetails} />)}
          </div>
        )}
        {item.role !== "user" && <div className="demo-disclaimer">Sample listings · DEMO DATA · Not verified inventory</div>}
      </div>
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
  const [section, setSection] = useState("chat");
  const [messages, setMessages] = useState([
    { role: "assistant", content: "Hello, I’m Haven — your personal property assistant for Chennai. Tell me what you’re looking for, and I’ll search our sample listings to find a good fit.", properties: [] },
  ]);
  const [conversationId, setConversationId] = useState(null);
  const [input, setInput] = useState("");
  const [sending, setSending] = useState(false);
  const [error, setError] = useState("");
  const [adminKey, setAdminKey] = useState("");
  const [adminModal, setAdminModal] = useState(false);
  const [adminInput, setAdminInput] = useState("");
  const [adminError, setAdminError] = useState("");
  const [dashboard, setDashboard] = useState(null);
  const [enquiries, setEnquiries] = useState([]);
  const [properties, setProperties] = useState([]);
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
  const chatEnd = useRef(null);
  const inputRef = useRef(null);

  useEffect(() => { chatEnd.current?.scrollIntoView({ behavior: "smooth" }); }, [messages, sending]);
  useEffect(() => {
    request("/api/properties").then(setProperties).catch(() => {});
  }, []);

  async function sendMessage(text = input) {
    const content = text.trim();
    if (!content || sending) return;
    setInput("");
    setError("");
    setMessages((old) => [...old, { role: "user", content }]);
    setSending(true);
    try {
      const result = await request("/api/chat", {
        method: "POST",
        body: JSON.stringify({ conversation_id: conversationId, message: content }),
      });
      setConversationId(result.conversation_id);
      setMessages((old) => [...old, { role: "assistant", content: result.message, properties: result.properties || [] }]);
    } catch (issue) {
      setError(issue.message);
    } finally {
      setSending(false);
      inputRef.current?.focus();
    }
  }

  async function loadAdminSection(nextSection, key = adminKey) {
    setSection(nextSection);
    setMobileNav(false);
    setLoadingPage(true);
    try {
      if (nextSection === "dashboard") setDashboard(await request("/api/admin/dashboard", {}, key));
      if (nextSection === "enquiries" || nextSection === "leads") setEnquiries(await request("/api/admin/enquiries", {}, key));
      if (nextSection === "properties") setProperties(await request("/api/properties"));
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

  async function updateStatus(id, status) {
    try {
      const updated = await request(`/api/admin/enquiries/${id}/status`, { method: "PATCH", body: JSON.stringify({ status }) }, adminKey);
      setEnquiries((old) => old.map((item) => item.id === id ? updated : item));
      if (dashboard) setDashboard(await request("/api/admin/dashboard", {}, adminKey));
    } catch (issue) {
      setError(issue.message);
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

  function navigate(item) {
    setError("");
    if (item === "chat") {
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
    chat: "AI Assistant", dashboard: "Overview", enquiries: "Customer Enquiries",
    properties: "Property Listings", conversations: "AI Conversations", leads: "Lead Management",
    database: "Database",
  }[section];

  return (
    <div className="app-shell">
      <aside className={`sidebar ${mobileNav ? "sidebar-open" : ""}`}>
        <div className="brand">
          <div className="brand-mark"><Home size={19} strokeWidth={2.2} /></div>
          <div><div className="brand-name">haven<span>.</span></div><div className="brand-caption">PROPERTY, THOUGHTFULLY FOUND</div></div>
          <button className="mobile-close" onClick={() => setMobileNav(false)} aria-label="Close menu"><X size={18} /></button>
        </div>
        <div className="workspace-label">WORKSPACE</div>
        <nav className="main-nav">
          <button className={`nav-item ${section === "chat" ? "active" : ""}`} onClick={() => navigate("chat")}><MessageCircle size={17} /><span>AI Assistant</span><span className="nav-live" /></button>
          <button className={`nav-item ${section === "dashboard" ? "active" : ""}`} onClick={() => navigate("dashboard")}><LayoutDashboard size={17} /><span>Overview</span></button>
          <button className={`nav-item ${section === "enquiries" ? "active" : ""}`} onClick={() => navigate("enquiries")}><Users size={17} /><span>Customer enquiries</span></button>
          <button className={`nav-item ${section === "properties" ? "active" : ""}`} onClick={() => navigate("properties")}><Building2 size={17} /><span>Property listings</span></button>
          <button className={`nav-item ${section === "conversations" ? "active" : ""}`} onClick={() => navigate("conversations")}><MessageCircle size={17} /><span>AI conversations</span></button>
          <button className={`nav-item ${section === "leads" ? "active" : ""}`} onClick={() => navigate("leads")}><WandSparkles size={17} /><span>Lead management</span></button>
          <button className={`nav-item ${section === "database" ? "active" : ""}`} onClick={() => navigate("database")}><Building2 size={17} /><span>Database</span></button>
        </nav>
        <div className="sidebar-bottom">
          <div className="demo-side-card">
            <div className="demo-side-icon"><Sparkles size={15} /></div>
            <div className="demo-side-title">A thoughtful first step.</div>
            <div className="demo-side-copy">Your AI assistant is ready to find a place that feels like home.</div>
            <button onClick={() => navigate("chat")}>Start a conversation <ArrowUpRight size={13} /></button>
          </div>
          <div className="user-profile">
            <div className="profile-avatar">H</div>
            <div className="profile-copy"><strong>Haven Workspace</strong><span>Demo account</span></div>
            <button aria-label="Workspace settings" onClick={() => { setAdminInput(""); setAdminModal(true); }}><ChevronDown size={16} /></button>
          </div>
        </div>
      </aside>
      {mobileNav && <button className="nav-scrim" onClick={() => setMobileNav(false)} aria-label="Close navigation" />}

      <main className="main-panel">
        <header className="topbar">
          <div className="topbar-left"><button className="mobile-menu" onClick={() => setMobileNav(true)} aria-label="Open menu"><Menu size={19} /></button><span className="breadcrumb">Workspace</span><span className="crumb-slash">/</span><span className="breadcrumb-current">{activeSectionName}</span></div>
          <div className="topbar-right"><span className="demo-top-pill"><span /> DEMO ENVIRONMENT</span><div className="topbar-divider" /><div className="top-avatar">H</div></div>
        </header>

        <div className="page-content">
          {error && <div className="error-banner"><CircleHelp size={16} />{error}<button onClick={() => setError("")}><X size={14} /></button></div>}
          {section === "chat" && (
            <section className="assistant-page">
              <div className="chat-heading">
                <div>
                  <div className="eyebrow"><span className="eyebrow-dot" /> YOUR CHENNAI PROPERTY CONCIERGE</div>
                  <h1>Find your place.<br /><span>Start with a conversation.</span></h1>
                  <p>Tell us what matters most — we’ll help you explore the possibilities.</p>
                </div>
                <div className="assistant-status"><div className="assistant-avatar"><Sparkles size={20} /></div><div><strong>Haven AI</strong><span><i /> Online · Gemini powered</span></div><button className="icon-btn" aria-label="Start a new conversation" title="Start a new conversation" onClick={() => { setConversationId(null); setMessages([{ role: "assistant", content: "Hello, I’m Haven — your personal property assistant for Chennai. Tell me what you’re looking for, and I’ll search our sample listings to find a good fit.", properties: [] }]); }}><Plus size={17} /></button></div>
              </div>
              <div className="chat-workspace">
                <div className="conversation-panel">
                  <div className="conversation-meta"><span><span className="live-dot" /> LIVE CONVERSATION</span><span>Sample inventory only</span></div>
                  <div className="messages-area">
                    {messages.map((item, index) => <ChatBubble item={item} onViewDetails={openPropertyDetails} key={`${item.role}-${index}`} />)}
                    {sending && <div className="chat-row"><div className="assistant-avatar small"><Sparkles size={15} /></div><div className="typing-bubble"><span /><span /><span /></div></div>}
                    <div ref={chatEnd} />
                  </div>
                  {error && <div className="chat-error"><CircleHelp size={14} /> {error}</div>}
                  <div className="composer-wrap">
                    {messages.length < 3 && <div className="suggestion-row">{suggestions.map((prompt) => <button key={prompt} onClick={() => sendMessage(prompt)}>{prompt}<ArrowUpRight size={12} /></button>)}</div>}
                    <form className="composer" onSubmit={(event) => { event.preventDefault(); sendMessage(); }}>
                      <input ref={inputRef} value={input} onChange={(event) => setInput(event.target.value)} placeholder="Describe the home you have in mind..." aria-label="Message Haven" maxLength={4000} />
                      <button type="submit" className="send-btn" disabled={!input.trim() || sending} aria-label="Send message">{sending ? <LoaderCircle size={17} className="spin" /> : <Send size={17} />}</button>
                    </form>
                    <div className="composer-note"><LockKeyhole size={12} /> Your conversation is private <span>·</span> Sample data is clearly labelled</div>
                  </div>
                </div>
                <aside className="chat-side-panel">
                  <div className="side-panel-title"><span>Curated for Chennai</span><button aria-label="Filter properties"><ListFilter size={15} /></button></div>
                  <p className="side-panel-description">A few places to spark your search.</p>
                  <div className="side-listings">
                    {properties.slice(0, 3).map((property) => (
                      <button className="side-listing" key={property.id} onClick={() => sendMessage(`Tell me more about ${property.name}, listing ${property.id}`)}>
                        <img src={property.image_url} alt="" />
                        <span className="side-listing-copy"><strong>{property.name}</strong><span><MapPin size={12} /> {property.location}</span><b>{money(property.price, property.transaction_type)}</b></span>
                        <ArrowUpRight size={14} className="side-arrow" />
                      </button>
                    ))}
                  </div>
                  <div className="inventory-note"><span className="inventory-icon"><Building2 size={15} /></span><span><strong>15 sample properties</strong><small>Across 7 Chennai neighbourhoods</small></span><ArrowUpRight size={14} /></div>
                  <div className="concierge-note"><div className="concierge-icon"><Sparkles size={15} /></div><div><strong>A better search, together.</strong><p>Share your budget, ideal location, and what you need in a home. Haven will take it from there.</p></div></div>
                </aside>
              </div>
            </section>
          )}

          {section === "dashboard" && (
            <section className="admin-page">
              <div className="page-title-row"><div><div className="eyebrow">YOUR BUSINESS AT A GLANCE</div><h1>Good morning, Haven.</h1><p>Here’s what’s happening with your enquiries today.</p></div><div className="date-chip"><CalendarDays size={15} /> Live overview</div></div>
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
                  <div className="card-heading"><div><h2>Recent enquiries</h2><p>The latest people looking for a place to call home.</p></div><button className="text-button" onClick={() => navigate("enquiries")}>View all <ArrowUpRight size={14} /></button></div>
                  <EnquiryTable items={dashboard?.recent_enquiries || []} onStatus={updateStatus} />
                </div>
                <div className="dashboard-aside">
                  <div className="inventory-card"><div className="inventory-card-top"><div className="inventory-icon large"><Building2 size={19} /></div><span className="mini-status"><i /> Live</span></div><div className="inventory-count">{dashboard?.property_count ?? "—"}</div><h3>Sample listings</h3><p>DEMO DATA only · Chennai inventory for product demonstration.</p><button className="text-button" onClick={() => navigate("properties")}>Explore properties <ArrowUpRight size={14} /></button></div>
                  <div className="pipeline-card"><div className="pipeline-heading"><h3>Lead pipeline</h3><span>{dashboard?.total_enquiries || 0} total</span></div>{(dashboard?.lead_pipeline || []).map((item) => <div className="pipeline-row" key={item.status}><span>{item.status}</span><div className="pipeline-track"><i style={{ width: `${dashboard?.total_enquiries ? Math.max(0, item.count / dashboard.total_enquiries * 100) : 0}%` }} /></div><strong>{item.count}</strong></div>)}</div>
                  <div className="followup-card"><div className="followup-icon"><BadgeIndianRupee size={18} /></div><h3>Thoughtful follow-ups<br />make a difference.</h3><p>Every conversation is a chance to understand what home means to someone.</p><button onClick={() => navigate("leads")}>Review lead pipeline <ArrowUpRight size={13} /></button></div>
                </div>
              </div>
            </section>
          )}

          {(section === "enquiries" || section === "leads") && (
            <section className="admin-page">
              <div className="page-title-row"><div><div className="eyebrow">{section === "leads" ? "KEEP EVERY OPPORTUNITY MOVING" : "THE PEOPLE BEHIND THE SEARCH"}</div><h1>{section === "leads" ? "Lead management" : "Customer enquiries"}</h1><p>{section === "leads" ? "Update lead status as each conversation progresses." : "Understand every customer’s needs and where they are in their journey."}</p></div><div className="count-chip"><Users size={15} /> {enquiries.length} enquiries</div></div>
              {loadingPage ? <LoadingState /> : <div className="table-card full-table"><div className="card-heading"><div><h2>{section === "leads" ? "Lead pipeline" : "All enquiries"}</h2><p>Personal details appear only when provided by the customer.</p></div><button className="filter-button"><ListFilter size={15} /> Filter</button></div><EnquiryTable items={enquiries} onStatus={updateStatus} detailed /></div>}
            </section>
          )}

          {section === "properties" && (
            <section className="admin-page">
              <div className="page-title-row"><div><div className="eyebrow">CHENNAI SAMPLE INVENTORY</div><h1>Property listings</h1><p>Explore the sample properties Haven searches for customer matches.</p></div><div className="count-chip"><Building2 size={15} /> {properties.length} demo listings</div></div>
              <div className="demo-alert"><Sparkles size={16} /><span><strong>Demonstration inventory</strong> These listings are fictional sample data for this prototype and are not verified real-world properties.</span></div>
              <div className="listing-grid">{properties.map((property) => <PropertyCard key={property.id} property={property} onViewDetails={openPropertyDetails} />)}</div>
            </section>
          )}

          {section === "conversations" && (
            <section className="admin-page">
              <div className="page-title-row"><div><div className="eyebrow">EVERY QUESTION, UNDERSTOOD</div><h1>AI conversations</h1><p>Review how Haven supports customers through their property search.</p></div><div className="count-chip"><MessageCircle size={15} /> {conversations.length} conversations</div></div>
              {selectedConversation ? (
                <div className="history-card"><div className="card-heading"><div><h2>Conversation transcript</h2><p>Conversation {selectedConversation.slice(0, 8)} · Private admin view</p></div><button className="text-button" onClick={() => { setSelectedConversation(null); setHistory([]); }}><ArrowDownLeft size={14} /> Back to conversations</button></div><div className="history-messages">{history.map((item, index) => <div key={index} className={`history-message ${item.role === "user" ? "user" : ""}`}><span>{item.role === "user" ? "CUSTOMER" : "HAVEN AI"}</span>{item.role === "user" ? <p>{item.content}</p> : <MarkdownMessage>{item.content}</MarkdownMessage>}</div>)}</div></div>
              ) : loadingPage ? <LoadingState /> : <div className="conversation-list">{conversations.map((item) => <button className="conversation-item" key={item.conversation_id} onClick={() => openConversation(item.conversation_id)}><div className="conversation-avatar"><MessageCircle size={17} /></div><div className="conversation-summary"><strong>{item.customer_name}</strong><span>{item.last_message || "No messages yet"}</span><small>{item.message_count} messages · {timeLabel(item.updated_at)}</small></div><ArrowUpRight size={16} /></button>)}{!conversations.length && <EmptyState title="No conversations yet" copy="Customer conversations will appear here after the first chat." />}</div>}
            </section>
          )}

          {section === "database" && (
            <section className="admin-page">
              <div className="page-title-row">
                <div><div className="eyebrow">LIVE SQLITE RECORDS</div><h1>Database management</h1><p>Search and inspect records stored by the application. Customer data is admin-protected.</p></div>
                <div className="count-chip"><LockKeyhole size={15} /> Private workspace</div>
              </div>
              <div className="database-stat-grid">
                <MetricCard label="Properties stored" value={databaseStats?.total_properties ?? "—"} note="Sale and rental listings" icon={Building2} tone="mint" />
                <MetricCard label="Customer enquiries" value={databaseStats?.total_enquiries ?? "—"} note="Saved lead records" icon={Users} tone="lilac" />
                <MetricCard label="Conversations" value={databaseStats?.total_conversations ?? "—"} note="Persisted chat threads" icon={MessageCircle} tone="blue" />
                <MetricCard label="New leads" value={databaseStats?.new_leads ?? "—"} note="Need first contact" icon={Sparkles} tone="peach" />
                <MetricCard label="Qualified leads" value={databaseStats?.qualified_leads ?? "—"} note="Active opportunities" icon={WandSparkles} tone="mint" />
                <MetricCard label="Converted leads" value={databaseStats?.converted_leads ?? "—"} note="Marked as converted" icon={Check} tone="blue" />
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
      {adminModal && <div className="modal-backdrop" onMouseDown={(event) => { if (event.target === event.currentTarget) setAdminModal(false); }}><form className="admin-modal" onSubmit={submitAdminKey}><button type="button" className="modal-close" onClick={() => setAdminModal(false)} aria-label="Close"><X size={17} /></button><div className="modal-lock"><LockKeyhole size={20} /></div><div className="eyebrow">PRIVATE WORKSPACE</div><h2>Admin access</h2><p>Enter the backend admin key to view private customer enquiries and conversations.</p><label htmlFor="admin-key">Admin key</label><input id="admin-key" type="password" autoFocus value={adminInput} onChange={(event) => setAdminInput(event.target.value)} placeholder="Enter your admin key" />{adminError && <div className="modal-error">{adminError}</div>}<button type="submit" className="modal-submit" disabled={!adminInput.trim()}>Unlock workspace <ArrowUpRight size={15} /></button><div className="modal-footnote">Set ADMIN_API_KEY in the backend .env file.</div></form></div>}
    </div>
  );
}

function EnquiryTable({ items, onStatus, detailed = false }) {
  if (!items.length) return <EmptyState title="No enquiries just yet" copy="When a customer starts a conversation, their lead will appear here." />;
  return (
    <div className="table-scroll">
      <table className="enquiry-table">
        <thead><tr><th>Customer</th><th>Interest</th>{detailed && <th>Summary</th>}<th>Received</th><th>Lead status</th></tr></thead>
        <tbody>{items.map((item) => <tr key={item.id}>
          <td><div className="customer-cell"><div className="customer-avatar">{(item.customer_name || "?")[0].toUpperCase()}</div><div><strong>{item.customer_name || "New customer"}</strong><small>{item.email || item.phone || "Contact not shared"}</small></div></div></td>
          <td><span className="interest-pill">{item.category || "general"}</span>{item.requirements?.location && <small className="interest-location"><MapPin size={11} />{item.requirements.location}</small>}</td>
          {detailed && <td className="summary-cell">{item.summary || item.requirements?.additional_requirements || "No summary yet"}</td>}
          <td className="date-cell">{timeLabel(item.created_at)}</td>
          <td><select className={`status-select status-${(item.lead_status || "New").toLowerCase().replaceAll(" ", "-")}`} value={item.lead_status || "New"} onChange={(event) => onStatus(item.id, event.target.value)} aria-label={`Lead status for ${item.customer_name}`}>{statuses.map((status) => <option key={status}>{status}</option>)}</select></td>
        </tr>)}</tbody>
      </table>
    </div>
  );
}

function DatabasePropertiesTable({ items, onDetails }) {
  if (!items.length) return <EmptyState title="No properties found" copy="Try a different search or filter." />;
  return (
    <div className="table-scroll">
      <table className="enquiry-table database-table">
        <thead><tr><th>Property ID</th><th>Property</th><th>Location</th><th>Type</th><th>BHK</th><th>Price</th><th>Rent / month</th><th>Area</th><th>Availability</th><th>Created</th><th /></tr></thead>
        <tbody>{items.map((item) => <tr key={item.id}>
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
          const requirements = item.requirements || {};
          return <tr key={item.id}>
            <td className="mono-cell">ENQ-{item.id}</td>
            <td><strong>{item.customer_name || "New customer"}</strong></td>
            <td>{item.email || item.phone || "Not shared"}</td>
            <td className="summary-cell">{[requirements.bhk && `${requirements.bhk} BHK`, requirements.transaction_type].filter(Boolean).join(" · ") || item.summary || "Not specified"}</td>
            <td>{requirements.budget ? money(requirements.budget, requirements.transaction_type) : "—"}</td>
            <td>{requirements.location || "—"}</td>
            <td>{requirements.property_type || "—"}</td>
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
          <div className="record-photo"><img src={property.image_url} alt={property.name} /><span className="demo-pill">DEMO DATA</span></div>
          <div className="record-content"><div className="eyebrow">{property.id} · {property.location}, CHENNAI</div><h2>{property.name}</h2><p className="record-intro">{property.description}</p>
            <div className="record-fact-grid"><span>Property type<strong>{property.bhk || "—"} BHK {property.property_type}</strong></span><span>{property.transaction_type === "rent" ? "Monthly rent" : "Price"}<strong>{money(property.price, property.transaction_type)}</strong></span><span>Built-up area<strong>{Number(property.square_feet).toLocaleString("en-IN")} sq.ft.</strong></span><span>Availability<strong>{property.availability}</strong></span><span>Furnishing<strong>{property.furnishing}</strong></span><span>Possession<strong>{property.possession_date}</strong></span></div>
            <h3>Amenities</h3><div className="amenity-chips">{(property.amenities || []).map((amenity) => <span key={amenity}>{amenity}</span>)}</div><p className="record-footnote">Demonstration listing. Availability has not been independently verified.</p>
          </div>
        </>}
        {enquiry && <div className="record-content"><div className="eyebrow">CUSTOMER ENQUIRY · ENQ-{enquiry.id}</div><h2>{enquiry.customer_name}</h2><p className="record-intro">{enquiry.summary || "No summary saved for this enquiry."}</p>
          <div className="record-fact-grid"><span>Email<strong>{enquiry.email || "Not provided"}</strong></span><span>Phone<strong>{enquiry.phone || "Not provided"}</strong></span><span>Category<strong>{enquiry.category}</strong></span><span>Lead status<strong>{enquiry.lead_status}</strong></span><span>Created<strong>{dateTimeLabel(enquiry.created_at)}</strong></span><span>Budget<strong>{requirements.budget ? money(requirements.budget, requirements.transaction_type) : "Not provided"}</strong></span><span>Preferred location<strong>{requirements.location || "Not provided"}</strong></span><span>Property type<strong>{requirements.property_type || "Not provided"}</strong></span></div>
          <h3>Requirements shared</h3><div className="requirement-chips">{Object.entries(requirements).filter(([, value]) => value !== null && value !== "" && value !== undefined).map(([key, value]) => <span key={key}><b>{key.replaceAll("_", " ")}:</b> {key === "budget" ? money(value, requirements.transaction_type) : String(value)}</span>)}</div>
          <h3>Conversation</h3><div className="record-transcript">{(enquiry.messages || []).map((item, index) => <div className={`history-message ${item.role === "user" ? "user" : ""}`} key={index}><span>{item.role === "user" ? "CUSTOMER" : "HAVEN AI"} · {dateTimeLabel(item.created_at)}</span>{item.role === "user" ? <p>{item.content}</p> : <MarkdownMessage>{item.content}</MarkdownMessage>}</div>)}</div>
        </div>}
        {conversation && <div className="record-content"><div className="eyebrow">CONVERSATION · CUSTOMER {conversation.customer_id ? `ENQ-${conversation.customer_id}` : "NOT IDENTIFIED"}</div><h2>Conversation history</h2><p className="record-intro">Started with: “{conversation.customer_message}”</p><div className="record-transcript">{(detail.messages || []).map((item, index) => <div className={`history-message ${item.role === "user" ? "user" : ""}`} key={index}><span>{item.role === "user" ? "CUSTOMER" : "HAVEN AI"} · {dateTimeLabel(item.created_at)}</span>{item.role === "user" ? <p>{item.content}</p> : <MarkdownMessage>{item.content}</MarkdownMessage>}</div>)}</div></div>}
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
