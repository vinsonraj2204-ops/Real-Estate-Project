import {
  ArrowRight, ArrowUpRight, Building2, Check, Home, MapPin, Menu,
  MessageCircle, Search, Sparkles, X,
} from "lucide-react";
import { useState } from "react";
import "./welcome-landing.css";

const discoveryCards = [
  {
    title: "Buy a Property",
    description: "Find a home that fits your plans and your budget.",
    image: "https://images.unsplash.com/photo-1600596542815-ffad4c1539a9?auto=format&fit=crop&w=900&q=85",
    alt: "Modern home surrounded by greenery",
  },
  {
    title: "Rent a Property",
    description: "Explore inviting spaces ready for your next chapter.",
    image: "https://images.unsplash.com/photo-1600607687939-ce8a6c25118c?auto=format&fit=crop&w=900&q=85",
    alt: "Bright contemporary living room",
  },
  {
    title: "Explore Locations",
    description: "Discover neighbourhoods and places to put down roots.",
    image: "https://images.unsplash.com/photo-1511818966892-d7d671e672a2?auto=format&fit=crop&w=900&q=85",
    alt: "Tree-lined residential neighbourhood",
  },
];

function isDemoProperty(property) {
  return property.demo_data === true || property.source === "haven_demo";
}

function propertyLocation(property) {
  const place = property.location || property.locality || property.full_address || "";
  const city = property.city || "";
  if (place && city && !place.toLowerCase().includes(city.toLowerCase())) return `${place}, ${city}`;
  return place || city || "Location not provided";
}

function propertyPrice(property) {
  const amount = Number(property.price);
  if (!Number.isFinite(amount)) return "Price on request";
  const formatted = new Intl.NumberFormat("en-IN", {
    style: "currency",
    currency: "INR",
    maximumFractionDigits: 0,
  }).format(amount);
  return property.transaction_type === "rent" ? `${formatted} / month` : formatted;
}

export default function WelcomeLanding({
  properties = [],
  inventoryCounts = { demo: 0, crm: 0 },
  crmStatus = "loading",
  inventoryError = "",
}) {
  const [mobileMenuOpen, setMobileMenuOpen] = useState(false);
  const featuredProperties = [...properties]
    .sort((first, second) => Number(isDemoProperty(first)) - Number(isDemoProperty(second)))
    .slice(0, 3);
  const crmConnected = crmStatus === "connected";

  function closeMenu() {
    setMobileMenuOpen(false);
  }

  return (
    <main className="welcome-page">
      <header className="welcome-header">
        <a className="welcome-brand" href="/" aria-label="Haven home" onClick={closeMenu}>
          <span className="welcome-brand-mark"><Home size={19} strokeWidth={2.2} /></span>
          <span className="welcome-brand-copy">
            <strong>haven<span>.</span></strong>
            <small>PROPERTY, THOUGHTFULLY FOUND</small>
          </span>
        </a>
        <button
          className="welcome-menu-toggle"
          type="button"
          aria-label={mobileMenuOpen ? "Close navigation menu" : "Open navigation menu"}
          aria-expanded={mobileMenuOpen}
          onClick={() => setMobileMenuOpen((open) => !open)}
        >
          {mobileMenuOpen ? <X size={21} /> : <Menu size={21} />}
        </button>
        <nav className={`welcome-nav ${mobileMenuOpen ? "is-open" : ""}`} aria-label="Main navigation">
          <a href="/" onClick={closeMenu}>Home</a>
          <a href="/properties" onClick={closeMenu}>Explore Properties</a>
          <a href="#about-haven" onClick={closeMenu}>About Haven</a>
          <a href="/workspace" onClick={closeMenu}>AI Assistant</a>
          <a className="welcome-nav-cta" href="/workspace" onClick={closeMenu}>
            Get Started <ArrowRight size={15} />
          </a>
        </nav>
      </header>

      <section className="welcome-hero" aria-labelledby="welcome-title">
        <div className="welcome-hero-copy">
          <span className="welcome-eyebrow"><Sparkles size={14} /> A more thoughtful way to find home</span>
          <h1 id="welcome-title">Find a Place That <span>Feels Like Home.</span></h1>
          <p>Discover properties, explore neighbourhoods and find your perfect home with Haven AI — your intelligent real estate companion.</p>
          <div className="welcome-hero-actions">
            <a className="welcome-button welcome-button-primary" href="/workspace">
              Get Started <ArrowRight size={16} />
            </a>
            <a className="welcome-button welcome-button-secondary" href="/properties">
              <Search size={16} /> Explore Properties
            </a>
          </div>
          <div className="welcome-trust-row">
            <span><Check size={14} /> Live property discovery</span>
            <span><Check size={14} /> Personalised with AI</span>
          </div>
        </div>
        <div className="welcome-hero-visual">
          <img
            className="welcome-hero-image"
            src="https://images.unsplash.com/photo-1600607687920-4e2a09cf159d?auto=format&fit=crop&w=1600&q=90"
            alt="Warm, modern home with a garden and inviting outdoor space"
          />
          <div className="welcome-photo-caption">
            <span className="welcome-photo-icon"><Home size={17} /></span>
            <span><strong>Somewhere to feel at home</strong><small>Start with what matters to you.</small></span>
            <span className="welcome-photo-arrow"><ArrowUpRight size={17} /></span>
          </div>
          <div className="welcome-hero-floating"><span><Sparkles size={15} /></span> Your search, thoughtfully guided</div>
        </div>
      </section>

      <section className="welcome-discovery welcome-section" aria-labelledby="discovery-title">
        <div className="welcome-section-heading">
          <div>
            <span className="welcome-eyebrow">A good place to begin</span>
            <h2 id="discovery-title">What does home look like to you?</h2>
          </div>
          <a className="welcome-text-link" href="/properties">Explore all properties <ArrowRight size={15} /></a>
        </div>
        <div className="welcome-discovery-grid">
          {discoveryCards.map((card, index) => (
            <a className="welcome-discovery-card" href="/properties" key={card.title}>
              <div className="welcome-discovery-image">
                <img src={card.image} alt={card.alt} loading="lazy" />
                <span className="welcome-discovery-number">0{index + 1}</span>
              </div>
              <div className="welcome-discovery-copy">
                <span><strong>{card.title}</strong><small>{card.description}</small></span>
                <ArrowUpRight size={18} />
              </div>
            </a>
          ))}
        </div>
      </section>

      <section className="welcome-featured welcome-section" aria-labelledby="featured-title">
        <div className="welcome-section-heading">
          <div>
            <span className="welcome-eyebrow">Thoughtfully selected</span>
            <h2 id="featured-title">Featured properties</h2>
            <p className="welcome-section-description">A glimpse of the homes available through Haven’s connected inventory.</p>
          </div>
          <a className="welcome-text-link" href="/properties">View property search <ArrowRight size={15} /></a>
        </div>
        <div className="welcome-inventory-status" role="status">
          <span className={`welcome-status-dot ${crmConnected ? "is-connected" : crmStatus === "unavailable" ? "is-unavailable" : ""}`} />
          {crmConnected
            ? "Live ShinecoreX CRM connected"
            : crmStatus === "loading"
              ? "Connecting to property inventory…"
              : crmStatus === "unavailable"
                ? "Property inventory temporarily unavailable"
                : "ShinecoreX CRM is not configured"}
          <span className="welcome-inventory-counts">
            {inventoryCounts.crm} live{inventoryCounts.demo ? ` · ${inventoryCounts.demo} demo` : ""}
          </span>
        </div>
        {inventoryError && <p className="welcome-inventory-error" role="alert">{inventoryError}</p>}
        {featuredProperties.length > 0 ? (
          <div className="welcome-featured-grid">
            {featuredProperties.map((property) => {
              const isDemo = isDemoProperty(property);
              const image = property.image_url || property.images?.[0];
              return (
                <article className="welcome-property-card" key={property.property_ref || property.id || property.property_id}>
                  <div className="welcome-property-image">
                    {image
                      ? <img src={image} alt={property.name || property.title || "Property"} loading="lazy" />
                      : <div className="welcome-property-placeholder"><Building2 size={26} /><span>Image unavailable</span></div>}
                    <span className={`welcome-property-source ${isDemo ? "is-demo" : ""}`}>
                      {isDemo ? "Haven demo" : "Live CRM"}
                    </span>
                  </div>
                  <div className="welcome-property-info">
                    <div className="welcome-property-price">{propertyPrice(property)}</div>
                    <h3>{property.name || property.title || "Property listing"}</h3>
                    <p><MapPin size={14} /> {propertyLocation(property)}</p>
                    <a href="/properties">View Property <ArrowUpRight size={15} /></a>
                  </div>
                </article>
              );
            })}
          </div>
        ) : (
          <div className="welcome-inventory-empty">
            <Building2 size={21} />
            <p>{crmStatus === "loading" ? "Loading available properties…" : "No properties are available to feature right now."}</p>
            {crmStatus !== "loading" && <a href="/properties">Open property search <ArrowRight size={14} /></a>}
          </div>
        )}
      </section>

      <section className="welcome-assistant" id="about-haven" aria-labelledby="assistant-title">
        <div className="welcome-assistant-mark"><Sparkles size={22} /></div>
        <div className="welcome-assistant-copy">
          <span className="welcome-eyebrow">Meet your property companion</span>
          <h2 id="assistant-title">Your Property Search, Made Smarter.</h2>
          <p>Meet Haven AI, your intelligent property assistant. Find matching homes, explore locations and schedule property visits through a natural conversation.</p>
        </div>
        <a className="welcome-button welcome-button-primary" href="/workspace">
          <MessageCircle size={16} /> Talk to Haven AI <ArrowRight size={15} />
        </a>
      </section>

      <footer className="welcome-footer">
        <a className="welcome-footer-brand" href="/"><Home size={15} /> HAVEN</a>
        <span>Find a place that feels like home.</span>
        <a href="/workspace">Start a conversation <ArrowRight size={14} /></a>
      </footer>
    </main>
  );
}
