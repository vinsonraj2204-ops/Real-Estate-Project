import { useEffect, useMemo, useState } from "react";
import {
  ArrowDownUp, ArrowUpRight, Bath, BedDouble, Building2,
  CalendarDays, Check, Clock3, Heart, History, Info, MapPin,
  RotateCcw, Ruler, Search, SlidersHorizontal, Sparkles, Wallet, X,
} from "lucide-react";
import "./property-workspace.css";

const STORAGE_KEYS = {
  saved: "haven.property-search.saved.v1",
  compared: "haven.property-search.compared.v1",
  viewed: "haven.property-search.viewed.v1",
  searches: "haven.property-search.history.v1",
};

const sections = [
  ["Property Search", Search],
  ["Saved Properties", Heart],
  ["Compare Properties", ArrowDownUp],
  ["Recently Viewed", Clock3],
  ["Smart Recommendations", Sparkles],
  ["Mortgage Calculator", Wallet],
  ["Site Visits", CalendarDays],
  ["Search History", History],
];

const emptyFilters = {
  city: "",
  propertyType: "",
  transactionType: "",
  bhk: "",
  availability: "",
  minPrice: "",
  maxPrice: "",
  minArea: "",
};

function readStorage(key, fallback, isValid) {
  try {
    const stored = window.localStorage.getItem(key);
    if (stored === null) return { value: fallback, error: "" };
    const value = JSON.parse(stored);
    if (!isValid(value)) {
      console.warn(`Ignoring invalid Haven property-search history (${key}).`);
      return { value: fallback, error: "Saved property-search history was invalid and has been reset." };
    }
    return { value, error: "" };
  } catch (error) {
    console.error(`Could not read Haven property-search history (${key}).`, error);
    return { value: fallback, error: "Saved property-search history could not be read." };
  }
}

function useStoredState(key, fallback, isValid) {
  const [initial] = useState(() => readStorage(key, fallback, isValid));
  const [value, setValue] = useState(initial.value);
  const [storageError, setStorageError] = useState(initial.error);

  useEffect(() => {
    try {
      window.localStorage.setItem(key, JSON.stringify(value));
      setStorageError("");
    } catch (error) {
      console.error(`Could not persist Haven property-search history (${key}).`, error);
      setStorageError("This browser could not save your property-search history.");
    }
  }, [key, value]);

  return [value, setValue, storageError];
}

function propertyKey(property) {
  return property.property_ref || `${property.source || "listing"}:${property.id || property.property_id}`;
}

function propertyTitle(property) {
  return property.name || property.title || "Property listing";
}

function propertyImage(property) {
  return property.image_url || property.images?.[0] || "";
}

function isDemo(property) {
  return property.demo_data === true || property.source === "haven_demo";
}

function sourceLabel(property) {
  return isDemo(property) ? "Haven demo" : "Live CRM";
}

function money(value, transactionType = "sale") {
  const amount = Number(value) || 0;
  const formatted = new Intl.NumberFormat("en-IN", {
    style: "currency",
    currency: "INR",
    maximumFractionDigits: 0,
  }).format(amount);
  return transactionType === "rent" ? `${formatted} / month` : formatted;
}

function locationLabel(property) {
  const location = property.location || property.locality || property.full_address || "Location not provided";
  const city = property.city || "";
  return city && !location.toLowerCase().includes(city.toLowerCase())
    ? `${location}, ${city}`
    : location;
}

function formatDate(value) {
  const date = new Date(value);
  return Number.isNaN(date.getTime())
    ? "Date unavailable"
    : new Intl.DateTimeFormat("en-IN", {
      day: "numeric",
      month: "short",
      year: "numeric",
      timeZone: "Asia/Kolkata",
    }).format(date);
}

function sourceBadge(property) {
  return <span className={`property-source ${isDemo(property) ? "demo" : "live"}`}>{sourceLabel(property)}</span>;
}

function PropertyCard({ property, saved, compared, compareDisabled, onSave, onCompare, onOpen, onSchedule, note }) {
  const image = propertyImage(property);
  const beds = property.bhk ?? property.bedrooms;
  const area = property.square_feet;
  return (
    <article className="search-property-card">
      <button className="search-property-image" onClick={onOpen} aria-label={`View ${propertyTitle(property)} details`}>
        {image
          ? <img src={image} alt={propertyTitle(property)} loading="lazy" />
          : <span className="search-image-placeholder"><Building2 size={26} />No image supplied</span>}
        {sourceBadge(property)}
      </button>
      <div className="search-property-body">
        <div className="search-property-price">{money(property.price, property.transaction_type)}</div>
        <button className="search-property-title" onClick={onOpen}>{propertyTitle(property)}</button>
        {note && <p className="search-recommendation-note">{note}</p>}
        <p className="search-property-location"><MapPin size={14} />{locationLabel(property)}</p>
        <div className="search-property-specs">
          {beds !== null && beds !== undefined && <span><BedDouble size={15} />{beds} BHK</span>}
          {property.bathrooms !== null && property.bathrooms !== undefined && <span><Bath size={15} />{property.bathrooms} baths</span>}
          {area !== null && area !== undefined && <span><Ruler size={15} />{Number(area).toLocaleString("en-IN")} sq ft</span>}
        </div>
        <p className="search-property-status">
          <span className={`availability-indicator ${property.availability === "Available" ? "available" : ""}`} />
          {property.availability || "Status not listed"}
          <span>·</span>
          {property.transaction_type === "rent" ? "For rent" : "For sale"}
        </p>
        <div className="search-property-actions">
          <button type="button" className={saved ? "selected" : ""} onClick={onSave} aria-pressed={saved}>
            <Heart size={15} fill={saved ? "currentColor" : "none"} />{saved ? "Saved" : "Save"}
          </button>
          <button type="button" className={compared ? "selected" : ""} disabled={compareDisabled && !compared} onClick={onCompare} aria-pressed={compared}>
            {compared ? <Check size={15} /> : <ArrowDownUp size={15} />}{compared ? "Selected" : "Compare"}
          </button>
        </div>
        <div className="search-property-booking-actions">
          <button type="button" onClick={onOpen}><ArrowUpRight size={15} />View Details</button>
          <button type="button" onClick={onSchedule}><CalendarDays size={15} />Book Site Visit</button>
        </div>
      </div>
    </article>
  );
}

function EmptyState({ icon: Icon, title, description, action }) {
  return (
    <div className="property-empty">
      <span><Icon size={22} /></span>
      <h3>{title}</h3>
      <p>{description}</p>
      {action}
    </div>
  );
}

function calculateLoan(principal, annualRate, years) {
  const months = Math.max(1, Math.round(years * 12));
  const monthlyRate = annualRate / 1200;
  const emi = monthlyRate === 0
    ? principal / months
    : principal * monthlyRate / (1 - (1 + monthlyRate) ** -months);
  const totalRepayment = emi * months;
  return {
    emi,
    totalRepayment,
    totalInterest: Math.max(0, totalRepayment - principal),
    months,
    monthlyRate,
  };
}

function amortization(loan, calculation) {
  let balance = loan;
  return Array.from({ length: Math.min(calculation.months, 12) }, (_, index) => {
    const interest = balance * calculation.monthlyRate;
    const principal = Math.min(balance, calculation.emi - interest);
    balance = Math.max(0, balance - principal);
    return { month: index + 1, emi: calculation.emi, principal, interest, balance };
  });
}

function PropertyDetails({ property, isSaved, isCompared, canCompare, onClose, onSave, onCompare, onSchedule, onMortgage }) {
  const image = propertyImage(property);
  const amenities = Array.isArray(property.amenities) ? property.amenities : [];
  return (
    <div className="search-modal-backdrop" onMouseDown={(event) => {
      if (event.target === event.currentTarget) onClose();
    }}>
      <section className="search-details-modal" role="dialog" aria-modal="true" aria-labelledby="property-detail-title">
        <button className="search-modal-close" onClick={onClose} aria-label="Close property details"><X size={19} /></button>
        {image
          ? <img className="search-details-image" src={image} alt={propertyTitle(property)} />
          : <div className="search-details-placeholder"><Building2 size={34} />No property image supplied</div>}
        <div className="search-details-content">
          <div className="search-details-badges">{sourceBadge(property)}<span className="property-source live">{property.availability || "Status not listed"}</span></div>
          <h2 id="property-detail-title">{propertyTitle(property)}</h2>
          <p className="search-property-location"><MapPin size={15} />{locationLabel(property)}</p>
          <p className="search-details-price">{money(property.price, property.transaction_type)}</p>
          <div className="search-details-facts">
            <span>{property.bhk ?? property.bedrooms ?? "—"} BHK</span>
            <span>{property.bathrooms ?? "—"} bathrooms</span>
            <span>{property.square_feet ? `${Number(property.square_feet).toLocaleString("en-IN")} sq ft` : "Area not listed"}</span>
            <span>{property.property_type || "Type not listed"}</span>
            <span>{property.transaction_type === "rent" ? "For rent" : "For sale"}</span>
            {property.furnishing && <span>{property.furnishing}</span>}
          </div>
          {property.full_address && <p className="search-details-address">{property.full_address}</p>}
          {property.description && <p className="search-details-description">{property.description}</p>}
          {amenities.length > 0 && <div className="search-details-amenities"><h3>Listed amenities</h3><div>{amenities.map((amenity) => <span key={amenity}>{amenity}</span>)}</div></div>}
          <div className="search-details-actions">
            <button type="button" onClick={onSave}><Heart size={16} fill={isSaved ? "currentColor" : "none"} />{isSaved ? "Remove saved" : "Save property"}</button>
            <button type="button" disabled={!canCompare && !isCompared} onClick={onCompare}>{isCompared ? <Check size={16} /> : <ArrowDownUp size={16} />}{isCompared ? "Selected to compare" : "Compare"}</button>
            {!isDemo(property) && <button type="button" className="primary" onClick={onSchedule}><CalendarDays size={16} />Schedule visit</button>}
            {property.transaction_type === "sale" && <button type="button" onClick={onMortgage}><Wallet size={16} />Estimate EMI</button>}
          </div>
          <section className="search-nearby">
            <h3><MapPin size={16} />Nearby places</h3>
            <p><Info size={15} /> Nearby schools, hospitals, workplaces, shopping, and transit are not available from the connected property data.</p>
          </section>
        </div>
      </section>
    </div>
  );
}

export default function PropertyWorkspace({
  properties = [],
  inventoryCounts = { demo: 0, crm: 0 },
  demoListingsEnabled = false,
  crmStatus = "loading",
  inventoryError = "",
  onRefresh,
  onRequestVisit,
  bookingFlow,
}) {
  const [view, setView] = useState("Property Search");
  const [draftQuery, setDraftQuery] = useState("");
  const [query, setQuery] = useState("");
  const [filters, setFilters] = useState(emptyFilters);
  const [sort, setSort] = useState("relevance");
  const [layout, setLayout] = useState("grid");
  const [details, setDetails] = useState(null);
  const [filterError, setFilterError] = useState("");
  const [saved, setSaved, savedError] = useStoredState(
    STORAGE_KEYS.saved, [], (value) => Array.isArray(value) && value.every((item) => typeof item === "string"),
  );
  const [compared, setCompared, comparedError] = useStoredState(
    STORAGE_KEYS.compared, [], (value) => Array.isArray(value) && value.every((item) => typeof item === "string"),
  );
  const [viewed, setViewed, viewedError] = useStoredState(
    STORAGE_KEYS.viewed, [], (value) => Array.isArray(value) && value.every((item) => item && typeof item.key === "string" && typeof item.at === "string"),
  );
  const [searches, setSearches, searchesError] = useStoredState(
    STORAGE_KEYS.searches, [], (value) => Array.isArray(value) && value.every((item) => item && typeof item.id === "string" && item.filters),
  );
  const [loanPropertyKey, setLoanPropertyKey] = useState("");
  const [loanValues, setLoanValues] = useState({ downPayment: "", annualRate: "8.5", years: "20" });

  const inventory = useMemo(() => {
    const records = new Map();
    for (const property of properties) {
      const code = property.property_code || property.id || property.property_id;
      const key = String(code || propertyKey(property));
      const current = records.get(key);
      if (!current || (isDemo(property) && !isDemo(current))) records.set(key, property);
    }
    return [...records.values()];
  }, [properties]);
  const purchaseInventory = useMemo(
    () => inventory.filter((property) => property.transaction_type === "sale"),
    [inventory],
  );

  const cityOptions = useMemo(
    () => [...new Set(inventory.map((property) => property.city).filter(Boolean))].sort(),
    [inventory],
  );
  const typeOptions = useMemo(
    () => [...new Set(inventory.map((property) => property.property_type).filter(Boolean))].sort(),
    [inventory],
  );
  const availabilityOptions = useMemo(
    () => [...new Set(inventory.map((property) => property.availability).filter(Boolean))].sort(),
    [inventory],
  );

  const filtered = useMemo(() => {
    const needle = query.trim().toLowerCase();
    const results = inventory.filter((property) => {
      const searchable = [
        propertyTitle(property), property.location, property.city, property.full_address,
        property.property_type, property.description, property.transaction_type,
        ...(property.amenities || []),
      ].filter(Boolean).join(" ").toLowerCase();
      const price = Number(property.price) || 0;
      const area = Number(property.square_feet) || 0;
      const beds = property.bhk ?? property.bedrooms;
      return (!needle || searchable.includes(needle))
        && (!filters.city || property.city === filters.city)
        && (!filters.propertyType || property.property_type === filters.propertyType)
        && (!filters.transactionType || property.transaction_type === filters.transactionType)
        && (!filters.bhk || (filters.bhk === "5+" ? Number(beds) >= 5 : Number(beds) === Number(filters.bhk)))
        && (!filters.availability || property.availability === filters.availability)
        && (!filters.minPrice || price >= Number(filters.minPrice))
        && (!filters.maxPrice || price <= Number(filters.maxPrice))
        && (!filters.minArea || area >= Number(filters.minArea));
    });

    if (sort === "price-low") results.sort((a, b) => Number(a.price) - Number(b.price));
    if (sort === "price-high") results.sort((a, b) => Number(b.price) - Number(a.price));
    if (sort === "area") results.sort((a, b) => Number(b.square_feet || 0) - Number(a.square_feet || 0));
    if (sort === "name") results.sort((a, b) => propertyTitle(a).localeCompare(propertyTitle(b)));
    return results;
  }, [filters, inventory, query, sort]);

  const selected = compared
    .map((key) => inventory.find((property) => propertyKey(property) === key))
    .filter(Boolean)
    .slice(0, 3);
  const savedProperties = saved
    .map((key) => inventory.find((property) => propertyKey(property) === key))
    .filter(Boolean);
  const recentlyViewed = viewed
    .map((item) => ({ property: inventory.find((property) => propertyKey(property) === item.key), at: item.at }))
    .filter((item) => item.property);
  const currentSearch = searches[0];
  const lastViewed = recentlyViewed[0]?.property;
  const recommendations = useMemo(() => {
    return inventory.map((property, index) => {
      let score = 0;
      const reasons = [];
      if (currentSearch?.filters?.city && property.city === currentSearch.filters.city) {
        score += 4;
        reasons.push(`in ${property.city}`);
      }
      if (currentSearch?.filters?.propertyType && property.property_type === currentSearch.filters.propertyType) {
        score += 3;
        reasons.push(`a ${property.property_type}`);
      }
      if (currentSearch?.filters?.bhk && Number(property.bhk ?? property.bedrooms) === Number(currentSearch.filters.bhk)) {
        score += 3;
        reasons.push(`${property.bhk ?? property.bedrooms} BHK`);
      }
      if (lastViewed && propertyKey(property) !== propertyKey(lastViewed)) {
        if (property.property_type === lastViewed.property_type) {
          score += 2;
          reasons.push(`similar type to ${propertyTitle(lastViewed)}`);
        }
        if ((property.bhk ?? property.bedrooms) === (lastViewed.bhk ?? lastViewed.bedrooms)) {
          score += 1;
          if (!reasons.length) reasons.push(`similar size to ${propertyTitle(lastViewed)}`);
        }
      }
      return { property, score, reasons, index };
    }).sort((a, b) => b.score - a.score || a.index - b.index);
  }, [currentSearch, inventory, lastViewed]);

  const selectedLoanProperty = purchaseInventory.find((property) => propertyKey(property) === loanPropertyKey);
  const propertyPrice = Number(selectedLoanProperty?.price) || 0;
  const inputDownPayment = loanValues.downPayment === "" ? NaN : Number(loanValues.downPayment);
  const inputRate = loanValues.annualRate === "" ? NaN : Number(loanValues.annualRate);
  const inputYears = loanValues.years === "" ? NaN : Number(loanValues.years);
  const invalidLoanTerms = propertyPrice <= 0
    || !Number.isFinite(inputDownPayment)
    || inputDownPayment < 0
    || inputDownPayment > propertyPrice
    || !Number.isFinite(inputRate)
    || inputRate < 0
    || inputRate > 25
    || !Number.isFinite(inputYears)
    || inputYears < 1
    || inputYears > 40;
  const downPayment = Math.min(propertyPrice, Math.max(0, Number.isFinite(inputDownPayment) ? inputDownPayment : 0));
  const loanAmount = Math.max(0, propertyPrice - downPayment);
  const rate = Math.max(0, Number.isFinite(inputRate) ? inputRate : 0);
  const years = Math.max(1, Number.isFinite(inputYears) ? inputYears : 1);
  const repayment = calculateLoan(loanAmount, rate, years);
  const rows = amortization(loanAmount, repayment);
  const persistenceError = savedError || comparedError || viewedError || searchesError;
  const activeFilters = Object.values(filters).filter(Boolean).length;
  const invalidRange = filters.minPrice !== "" && filters.maxPrice !== ""
    && Number(filters.minPrice) > Number(filters.maxPrice);

  useEffect(() => {
    if (!loanPropertyKey && purchaseInventory.length) {
      setLoanPropertyKey(propertyKey(purchaseInventory[0]));
      setLoanValues((current) => ({
        ...current,
        downPayment: String(Math.round(Number(purchaseInventory[0].price) * 0.2)),
      }));
    }
  }, [purchaseInventory, loanPropertyKey]);

  useEffect(() => {
    if (!details) return undefined;
    const handleKeyDown = (event) => {
      if (event.key === "Escape") setDetails(null);
    };
    window.addEventListener("keydown", handleKeyDown);
    return () => window.removeEventListener("keydown", handleKeyDown);
  }, [details]);

  const recordSearch = (searchQuery = query, searchFilters = filters, searchSort = sort) => {
    if (!searchQuery.trim() && !Object.values(searchFilters).some(Boolean)) return;
    if (searchFilters.minPrice && searchFilters.maxPrice
      && Number(searchFilters.minPrice) > Number(searchFilters.maxPrice)) {
      setFilterError("Minimum price must be less than or equal to maximum price.");
      return;
    }
    const next = {
      id: globalThis.crypto?.randomUUID?.() || `${Date.now()}-${Math.random().toString(36).slice(2)}`,
      query: searchQuery.trim(),
      filters: { ...searchFilters },
      sort: searchSort,
      at: new Date().toISOString(),
    };
    setSearches((current) => [
      next,
      ...current.filter((item) => item.query !== next.query
        || item.sort !== next.sort
        || Object.keys(emptyFilters).some((key) => item.filters[key] !== next.filters[key])),
    ].slice(0, 50));
  };

  const submitSearch = (event) => {
    event.preventDefault();
    if (invalidRange) {
      setFilterError("Minimum price must be less than or equal to maximum price.");
      return;
    }
    setFilterError("");
    setQuery(draftQuery.trim());
    recordSearch(draftQuery, filters, sort);
  };

  const updateFilter = (key, value) => {
    setFilters((current) => ({ ...current, [key]: value }));
    setFilterError("");
  };

  const resetSearch = () => {
    setDraftQuery("");
    setQuery("");
    setFilters(emptyFilters);
    setSort("relevance");
    setFilterError("");
  };

  const repeatSearch = (item) => {
    setDraftQuery(item.query);
    setQuery(item.query);
    setFilters({ ...emptyFilters, ...item.filters });
    setSort(item.sort || "relevance");
    setView("Property Search");
  };

  const toggleProperty = (key, setter, limit) => {
    setter((current) => {
      if (current.includes(key)) return current.filter((item) => item !== key);
      return current.length < limit ? [...current, key] : current;
    });
  };

  const openProperty = (property) => {
    const key = propertyKey(property);
    setViewed((current) => [
      { key, at: new Date().toISOString() },
      ...current.filter((item) => item.key !== key),
    ].slice(0, 30));
    setDetails(property);
  };

  const schedule = (property) => {
    setDetails(null);
    onRequestVisit?.(property);
  };

  const openMortgage = (property) => {
    const purchaseProperty = property.transaction_type === "sale" ? property : purchaseInventory[0];
    setLoanPropertyKey(purchaseProperty ? propertyKey(purchaseProperty) : "");
    setLoanValues((current) => ({
      ...current,
      downPayment: String(Math.round(Number(purchaseProperty?.price || 0) * 0.2)),
    }));
    setDetails(null);
    setView("Mortgage Calculator");
  };

  const card = (property, note) => {
    const key = propertyKey(property);
    const isSaved = saved.includes(key);
    const isCompared = compared.includes(key);
    return (
      <PropertyCard
        key={key}
        property={property}
        saved={isSaved}
        compared={isCompared}
        compareDisabled={compared.length >= 3}
        onSave={() => toggleProperty(key, setSaved, Number.MAX_SAFE_INTEGER)}
        onCompare={() => toggleProperty(key, setCompared, 3)}
        onOpen={() => openProperty(property)}
        onSchedule={() => schedule(property)}
        note={note}
      />
    );
  };

  const renderCards = (items) => (
    <div className={`search-property-grid ${layout === "list" ? "list" : ""}`}>
      {items.map((item) => card(item.property || item, item.note))}
    </div>
  );

  const currentBooking = bookingFlow?.booking;
  const bookingProperty = currentBooking
    ? bookingFlow.property || inventory.find((property) => property.property_id === currentBooking.propertyId
      || property.property_id === currentBooking.property_id
      || propertyKey(property) === currentBooking.property?.property_id)
    : null;

  return (
    <section className="property-workspace admin-page" aria-label="Property search workspace">
      <header className="property-workspace-heading">
        <div>
          <div className="eyebrow">HAVEN PROPERTY WORKSPACE</div>
          <h1>{view}</h1>
          <p>{demoListingsEnabled ? "Explore connected Haven demo and active ShinecoreX CRM inventory." : "Browse active ShinecoreX CRM inventory. Haven demo listings are disabled."}</p>
        </div>
        <div className="property-workspace-actions">
          <span className={`property-connection ${crmStatus}`}>
            <i />{crmStatus === "connected" ? "CRM connected" : crmStatus === "loading" ? "Checking CRM" : "CRM unavailable"}
          </span>
          <button type="button" className="property-refresh" onClick={onRefresh}><RotateCcw size={15} />Refresh</button>
        </div>
      </header>

      <nav className="property-workspace-nav" aria-label="Property tools">
        {sections.map(([title, Icon]) => (
          <button key={title} type="button" className={view === title ? "active" : ""} onClick={() => setView(title)}>
            <Icon size={15} />{title}
          </button>
        ))}
      </nav>

      {persistenceError && <p className="property-workspace-warning" role="status">{persistenceError}</p>}
      {inventoryError && <p className="property-workspace-warning" role="status">
        {inventoryError} {demoListingsEnabled
          ? `${inventoryCounts.demo} Haven demo listings returned by the API remain available.`
          : "Haven demo listings are disabled; no substitute listings were shown."}
      </p>}

      {view === "Property Search" && <>
        <div className="property-search-hero">
          <div className="eyebrow">UNIFIED PROPERTY INVENTORY</div>
          <h2>Find a property that fits your life.</h2>
          <p>{inventoryCounts.demo || 0} Haven demo listings{demoListingsEnabled ? "" : " (not shown)"} · {inventoryCounts.crm || 0} live CRM listings</p>
          <form onSubmit={submitSearch} role="search">
            <Search size={18} />
            <input value={draftQuery} onChange={(event) => setDraftQuery(event.target.value)} placeholder="Search by location, property name, or keyword" aria-label="Search by location, property name, or keyword" />
            <button type="submit">Search</button>
          </form>
        </div>

        <section className="property-search-filters" aria-label="Property filters">
          <div className="property-filter-heading">
            <h2><SlidersHorizontal size={17} /> Filters {activeFilters > 0 && <span>{activeFilters}</span>}</h2>
            <button type="button" onClick={resetSearch}>Reset filters</button>
          </div>
          <div className="property-filter-grid">
            <label>City
              <select value={filters.city} onChange={(event) => updateFilter("city", event.target.value)}>
                <option value="">All cities</option>{cityOptions.map((city) => <option key={city}>{city}</option>)}
              </select>
            </label>
            <label>Property type
              <select value={filters.propertyType} onChange={(event) => updateFilter("propertyType", event.target.value)}>
                <option value="">All types</option>{typeOptions.map((type) => <option key={type}>{type}</option>)}
              </select>
            </label>
            <label>Transaction
              <select value={filters.transactionType} onChange={(event) => updateFilter("transactionType", event.target.value)}>
                <option value="">Sale or rent</option><option value="sale">For sale</option><option value="rent">For rent</option>
              </select>
            </label>
            <label>BHK
              <select value={filters.bhk} onChange={(event) => updateFilter("bhk", event.target.value)}>
                <option value="">Any BHK</option>{["1", "2", "3", "4", "5+"].map((beds) => <option key={beds} value={beds}>{beds} BHK</option>)}
              </select>
            </label>
            <label>Availability
              <select value={filters.availability} onChange={(event) => updateFilter("availability", event.target.value)}>
                <option value="">Any status</option>{availabilityOptions.map((status) => <option key={status}>{status}</option>)}
              </select>
            </label>
            <label>Minimum price (₹)
              <input inputMode="numeric" type="number" min="0" value={filters.minPrice} onChange={(event) => updateFilter("minPrice", event.target.value)} />
            </label>
            <label>Maximum price (₹)
              <input inputMode="numeric" type="number" min="0" value={filters.maxPrice} onChange={(event) => updateFilter("maxPrice", event.target.value)} />
            </label>
            <label>Minimum area (sq ft)
              <input inputMode="numeric" type="number" min="0" value={filters.minArea} onChange={(event) => updateFilter("minArea", event.target.value)} />
            </label>
          </div>
          {invalidRange && <p className="property-filter-error" role="alert">Minimum price must be less than or equal to maximum price.</p>}
          {filterError && <p className="property-filter-error" role="alert">{filterError}</p>}
        </section>

        <div className="property-results-toolbar">
          <div><h2>{filtered.length} {filtered.length === 1 ? "property" : "properties"} found</h2><p>{query ? `Results for “${query}”` : "Results from the connected inventory"}</p></div>
          <div>
            <label><ArrowDownUp size={15} /><select aria-label="Sort properties" value={sort} onChange={(event) => setSort(event.target.value)}>
              <option value="relevance">Default order</option><option value="price-low">Price: low to high</option><option value="price-high">Price: high to low</option><option value="area">Largest area</option><option value="name">Name</option>
            </select></label>
            <button type="button" className={layout === "grid" ? "selected" : ""} onClick={() => setLayout("grid")}>Grid</button>
            <button type="button" className={layout === "list" ? "selected" : ""} onClick={() => setLayout("list")}>List</button>
          </div>
        </div>
        {compared.length > 0 && <div className="property-compare-callout">
          <span>{compared.length} of 3 properties selected for comparison</span>
          <button type="button" onClick={() => setView("Compare Properties")}>Compare now <ArrowUpRight size={15} /></button>
        </div>}
        {filtered.length ? renderCards(filtered) : <EmptyState
          icon={Search}
          title={inventory.length ? "No properties match those filters" : "No property inventory available"}
          description={inventory.length
            ? "Try a different keyword, broaden your price range, or clear some filters."
            : "No verified listings were returned by Haven or the connected CRM."}
          action={inventory.length > 0 && <button type="button" onClick={resetSearch}>Clear search</button>}
        />}
      </>}

      {view === "Saved Properties" && <>
        <div className="property-tool-intro"><h2>Your saved properties</h2><p>Saved listing references are stored in this browser.</p></div>
        {savedProperties.length ? renderCards(savedProperties) : <EmptyState icon={Heart} title="No saved properties yet" description="Save a listing from Property Search to keep it here." />}
      </>}

      {view === "Compare Properties" && <>
        <div className="property-tool-intro"><h2>Compare up to three properties</h2><p>Compare verified facts returned by the existing inventory API.</p></div>
        <div className="property-compare-add">
          <label>Add property
            <select value="" disabled={compared.length >= 3} onChange={(event) => {
              if (event.target.value) toggleProperty(event.target.value, setCompared, 3);
            }}>
              <option value="">{compared.length >= 3 ? "Comparison full" : "Choose from inventory"}</option>
              {inventory.filter((property) => !compared.includes(propertyKey(property))).map((property) => (
                <option key={propertyKey(property)} value={propertyKey(property)}>{propertyTitle(property)} · {locationLabel(property)}</option>
              ))}
            </select>
          </label>
        </div>
        {selected.length >= 2 ? <div className="property-comparison-wrap" role="region" aria-label="Property comparison" tabIndex={0}>
          <table className="property-comparison">
            <thead><tr><th>Property detail</th>{selected.map((property) => <th key={propertyKey(property)}>{propertyTitle(property)}<button type="button" onClick={() => openProperty(property)}>Details</button><button type="button" onClick={() => toggleProperty(propertyKey(property), setCompared, 3)}>Remove</button></th>)}</tr></thead>
            <tbody>{[
              ["Source", (property) => sourceLabel(property)],
              ["Price", (property) => money(property.price, property.transaction_type)],
              ["Transaction", (property) => property.transaction_type === "rent" ? "Rent" : "Sale"],
              ["Location", locationLabel],
              ["Type", (property) => property.property_type || "Not listed"],
              ["Bedrooms", (property) => `${property.bhk ?? property.bedrooms ?? "—"} BHK`],
              ["Bathrooms", (property) => String(property.bathrooms ?? "—")],
              ["Area", (property) => property.square_feet ? `${Number(property.square_feet).toLocaleString("en-IN")} sq ft` : "Not listed"],
              ["Availability", (property) => property.availability || "Not listed"],
              ["Amenities", (property) => (property.amenities || []).join(", ") || "Not listed"],
            ].map(([label, read]) => <tr key={label}><th>{label}</th>{selected.map((property) => <td key={propertyKey(property)}>{read(property)}</td>)}</tr>)}</tbody>
          </table>
        </div> : <EmptyState
          icon={ArrowDownUp}
          title={selected.length ? "Select one more property" : "Choose properties to compare"}
          description={selected.length
            ? "At least two listings are needed for a useful comparison. Add another from the selector above."
            : "Select two or three listings from Property Search or use the selector above."}
          action={!selected.length && <button type="button" onClick={() => setView("Property Search")}>Browse properties</button>}
        />}
      </>}

      {view === "Recently Viewed" && <>
        <div className="property-tool-intro"><h2>Recently viewed</h2><p>Your last 30 property detail views are saved in this browser.</p></div>
        {recentlyViewed.length ? <div className="property-history-list">{recentlyViewed.map(({ property, at }) => <article key={propertyKey(property)}>
          <div>{sourceBadge(property)}<h3>{propertyTitle(property)}</h3><p>{locationLabel(property)} · {money(property.price, property.transaction_type)}</p><time>{formatDate(at)}</time></div>
          <button type="button" onClick={() => openProperty(property)}>View details <ArrowUpRight size={14} /></button>
        </article>)}</div> : <EmptyState icon={Clock3} title="Nothing viewed yet" description="Open a property from search and it will appear here." />}
      </>}

      {view === "Smart Recommendations" && <>
        <div className="property-tool-intro"><h2>Recommendations from connected listings</h2><p>Ranked from your saved search filters and recently viewed property facts; no listings or features are generated.</p></div>
        {recommendations.length ? renderCards(recommendations.map(({ property, reasons }) => ({
          property,
          note: reasons.length ? `Based on your activity: ${reasons.join(" · ")}.` : "From the available inventory; no matching preferences have been recorded yet.",
        }))) : <EmptyState icon={Sparkles} title="No recommendations available" description="Recommendations appear when verified listings are available." />}
      </>}

      {view === "Mortgage Calculator" && <>
        <div className="property-tool-intro"><h2>Estimate a home-loan EMI</h2><p>Estimates use the selected verified listing and your loan assumptions. They are not a lender quote.</p></div>
        {purchaseInventory.length ? <div className="property-mortgage-layout">
          <section className="property-mortgage-inputs">
            <label>Start with a property
              <select value={loanPropertyKey} onChange={(event) => {
                const next = inventory.find((property) => propertyKey(property) === event.target.value);
                setLoanPropertyKey(event.target.value);
                setLoanValues((current) => ({ ...current, downPayment: String(Math.round(Number(next?.price || 0) * 0.2)) }));
              }}>
                {purchaseInventory.map((property) => <option key={propertyKey(property)} value={propertyKey(property)}>{propertyTitle(property)} · {locationLabel(property)}</option>)}
              </select>
            </label>
            <label>Property price<input type="text" readOnly value={money(propertyPrice)} /></label>
            <label>Down payment (₹)<input type="number" min="0" max={propertyPrice} value={loanValues.downPayment} onChange={(event) => setLoanValues((current) => ({ ...current, downPayment: event.target.value }))} /></label>
            <label>Annual interest rate (%)<input type="number" min="0" max="25" step="0.1" value={loanValues.annualRate} onChange={(event) => setLoanValues((current) => ({ ...current, annualRate: event.target.value }))} /></label>
            <label>Loan tenure (years)<input type="number" min="1" max="40" step="1" value={loanValues.years} onChange={(event) => setLoanValues((current) => ({ ...current, years: event.target.value }))} /></label>
            <p>Loan amount: <strong>{money(loanAmount)}</strong></p>
          </section>
          <section className="property-mortgage-results">
            {invalidLoanTerms
              ? <p className="property-mortgage-error" role="alert">Enter a down payment between ₹0 and the property price, an annual rate from 0% to 25%, and a tenure from 1 to 40 years.</p>
              : <>
                <span>Estimated monthly EMI</span><strong>{money(repayment.emi)}</strong>
                <dl><div><dt>Loan principal</dt><dd>{money(loanAmount)}</dd></div><div><dt>Total interest</dt><dd>{money(repayment.totalInterest)}</dd></div><div><dt>Total repayment</dt><dd>{money(repayment.totalRepayment)}</dd></div></dl>
                <p>Estimate only. Assumes fixed monthly payments and excludes taxes, fees, insurance, and lender charges.</p>
              </>}
          </section>
          <section className="property-amortization">
            <h3>First 12 monthly payments</h3>
            {invalidLoanTerms ? <p className="property-mortgage-error" role="alert">Correct the loan inputs to display the repayment breakdown.</p> : <div className="property-comparison-wrap"><table className="property-comparison"><thead><tr><th>Month</th><th>Payment</th><th>Principal</th><th>Interest</th><th>Balance</th></tr></thead><tbody>
              {rows.map((row) => <tr key={row.month}><td>{row.month}</td><td>{money(row.emi)}</td><td>{money(row.principal)}</td><td>{money(row.interest)}</td><td>{money(row.balance)}</td></tr>)}
            </tbody></table></div>}
          </section>
        </div> : <EmptyState icon={Wallet} title="No sale property price to calculate" description="The connected inventory has no sale listing with a purchase price to estimate a home loan." />}
      </>}

      {view === "Site Visits" && <>
        <div className="property-tool-intro"><h2>Site visits</h2><p>Bookings are created through Haven’s existing secured booking flow from an active AI conversation.</p></div>
        {currentBooking ? <article className="property-booking-status">
          {sourceBadge(bookingProperty || { source: "crm" })}
          <h3>{(typeof currentBooking.property === "string" ? currentBooking.property : currentBooking.property?.title) || bookingProperty?.name || "Booked property visit"}</h3>
          <p>Reference: {currentBooking.reference || "Pending reference"}</p>
          <p>Status: <strong>{currentBooking.status || "Pending"}</strong></p>
          {(currentBooking.startsAt || currentBooking.starts_at) && <p>{formatDate(currentBooking.startsAt || currentBooking.starts_at)}</p>}
          <button type="button" onClick={() => setView("Property Search")}>Back to property search</button>
        </article> : <EmptyState icon={CalendarDays} title="No visit in the active conversation" description="Choose Book Site Visit on an active CRM listing to start the Haven booking conversation." action={<button type="button" onClick={() => setView("Property Search")}>Browse live listings</button>} />}
      </>}

      {view === "Search History" && <>
        <div className="property-tool-intro property-tool-intro-actions">
          <div><h2>Search history</h2><p>Previous property searches and their filters are saved in this browser.</p></div>
          {searches.length > 0 && <button type="button" onClick={() => setSearches([])}>Clear history</button>}
        </div>
        {searches.length ? <div className="property-history-list">{searches.map((item) => <article key={item.id}>
          <div><h3>{item.query || item.filters.city || "Filtered property search"}</h3><p>{Object.entries(item.filters).filter(([, value]) => value).map(([key, value]) => `${key}: ${value}`).join(" · ") || "No filters"}</p><time>{formatDate(item.at)}</time></div>
          <div><button type="button" onClick={() => repeatSearch(item)}>Repeat search</button><button type="button" aria-label={`Remove search ${item.query}`} onClick={() => setSearches((current) => current.filter((entry) => entry.id !== item.id))}><X size={15} />Remove</button></div>
        </article>)}</div> : <EmptyState icon={History} title="No previous searches" description="Search the live inventory to start building your history." action={<button type="button" onClick={() => setView("Property Search")}>Search properties</button>} />}
      </>}

      {view === "Property Search" && inventory.length > 0 && <div className="property-source-summary">
        <span><i className="demo-dot" />{inventoryCounts.demo || 0} Haven demo listings{demoListingsEnabled ? "" : " (not shown)"}</span>
        <span><i className="live-dot" />{inventoryCounts.crm || 0} live CRM listings</span>
      </div>}

      {details && <PropertyDetails
        property={details}
        isSaved={saved.includes(propertyKey(details))}
        isCompared={compared.includes(propertyKey(details))}
        canCompare={compared.length < 3}
        onClose={() => setDetails(null)}
        onSave={() => toggleProperty(propertyKey(details), setSaved, Number.MAX_SAFE_INTEGER)}
        onCompare={() => toggleProperty(propertyKey(details), setCompared, 3)}
        onSchedule={() => schedule(details)}
        onMortgage={() => openMortgage(details)}
      />}
    </section>
  );
}
