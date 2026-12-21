const monthNames = {
  january: 1, jan: 1,
  february: 2, feb: 2,
  march: 3, mar: 3,
  april: 4, apr: 4,
  may: 5,
  june: 6, jun: 6,
  july: 7, jul: 7,
  august: 8, aug: 8,
  september: 9, sep: 9, sept: 9,
  october: 10, oct: 10,
  november: 11, nov: 11,
  december: 12, dec: 12,
};

const weekdays = ["sunday", "monday", "tuesday", "wednesday", "thursday", "friday", "saturday"];
const IST = "Asia/Kolkata";

function datePartsInIndia(date) {
  const parts = new Intl.DateTimeFormat("en-US", {
    timeZone: IST,
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
  }).formatToParts(date);
  const value = (type) => Number(parts.find((part) => part.type === type)?.value);
  return { year: value("year"), month: value("month"), day: value("day") };
}

function dateValue(year, month, day) {
  const date = new Date(Date.UTC(year, month - 1, day));
  if (date.getUTCFullYear() !== year || date.getUTCMonth() !== month - 1 || date.getUTCDate() !== day) {
    return null;
  }
  return `${String(year).padStart(4, "0")}-${String(month).padStart(2, "0")}-${String(day).padStart(2, "0")}`;
}

function laterDate(year, month, day, referenceDate, explicitThisMonth = false) {
  let value = dateValue(year, month, day);
  if (!value) return { value: null, clarification: "That date doesn't exist. Which date would you prefer?" };
  if (referenceDate && value < referenceDate && !explicitThisMonth) {
    return {
      value: null,
      clarification: "That date has already passed this year. Which upcoming date would you prefer?",
    };
  }
  return { value };
}

export function indiaDate(now = new Date()) {
  const { year, month, day } = datePartsInIndia(now);
  return `${year}-${String(month).padStart(2, "0")}-${String(day).padStart(2, "0")}`;
}

export function parseVisitDate(input, now = new Date()) {
  const text = String(input || "").trim().toLowerCase();
  if (!text) return { value: null };
  const today = datePartsInIndia(now);
  const todayValue = indiaDate(now);
  const offsetDate = (offset) => {
    const date = new Date(Date.UTC(today.year, today.month - 1, today.day + offset));
    return { value: dateValue(date.getUTCFullYear(), date.getUTCMonth() + 1, date.getUTCDate()) };
  };

  if (/\bday after tomorrow\b/.test(text)) return offsetDate(2);
  if (/\btomorrow\b/.test(text)) return offsetDate(1);
  if (/\btoday\b/.test(text)) return { value: todayValue };

  const iso = text.match(/\b(20\d{2})-(\d{1,2})-(\d{1,2})\b/);
  if (iso) {
    const value = dateValue(Number(iso[1]), Number(iso[2]), Number(iso[3]));
    return value ? { value } : { value: null, clarification: "That date doesn't exist. Which date would you prefer?" };
  }

  const numeric = text.match(/\b(\d{1,2})[/-](\d{1,2})(?:[/-](\d{4}))?\b/);
  if (numeric) {
    const first = Number(numeric[1]);
    const second = Number(numeric[2]);
    const year = Number(numeric[3]) || today.year;
    if (first < 1 || first > 31 || second < 1 || second > 31) {
      return { value: null, clarification: "I couldn't make out that date. Which date would you prefer?" };
    }
    if (first <= 12 && second <= 12 && first !== second) {
      return {
        value: null,
        ambiguous: true,
        clarification: `Just to confirm, does ${numeric[0]} mean ${first} ${new Intl.DateTimeFormat("en", { month: "long", timeZone: IST }).format(new Date(Date.UTC(year, second - 1, 1)))} or ${second} ${new Intl.DateTimeFormat("en", { month: "long", timeZone: IST }).format(new Date(Date.UTC(year, first - 1, 1)))}?`,
      };
    }
    const month = first > 12 ? second : first;
    const day = first > 12 ? first : second;
    return laterDate(year, month, day, numeric[3] ? null : todayValue);
  }

  const monthPattern = Object.keys(monthNames).join("|");
  const thisMonth = text.match(/\b(?:on\s+the\s+)?(\d{1,2})(?:st|nd|rd|th)?\s+of\s+this\s+month\b/);
  if (thisMonth) {
    return laterDate(today.year, today.month, Number(thisMonth[1]), todayValue, true);
  }

  const dayFirst = text.match(new RegExp(`\\b(\\d{1,2})(?:st|nd|rd|th)?\\s+(${monthPattern})(?:,?\\s+(20\\d{2}))?\\b`, "i"));
  const monthFirst = text.match(new RegExp(`\\b(${monthPattern})\\s+(\\d{1,2})(?:st|nd|rd|th)?(?:,?\\s+(20\\d{2}))?\\b`, "i"));
  const named = dayFirst
    ? { day: Number(dayFirst[1]), month: monthNames[dayFirst[2].toLowerCase()], year: Number(dayFirst[3]) || today.year, explicitYear: Boolean(dayFirst[3]) }
    : monthFirst
      ? { day: Number(monthFirst[2]), month: monthNames[monthFirst[1].toLowerCase()], year: Number(monthFirst[3]) || today.year, explicitYear: Boolean(monthFirst[3]) }
      : null;
  if (named) return laterDate(named.year, named.month, named.day, named.explicitYear ? null : todayValue);

  const weekdayMatch = text.match(/\b(next|coming|this)?\s*(sunday|monday|tuesday|wednesday|thursday|friday|saturday)\b/);
  if (weekdayMatch) {
    const todayWeekday = weekdays.indexOf(
      new Intl.DateTimeFormat("en-US", { timeZone: IST, weekday: "long" }).format(now).toLowerCase(),
    );
    const targetWeekday = weekdays.indexOf(weekdayMatch[2]);
    let offset = (targetWeekday - todayWeekday + 7) % 7;
    if (offset === 0 && weekdayMatch[1] !== "this") offset = 7;
    return offsetDate(offset);
  }

  return { value: null };
}

export function parseVisitTime(input) {
  const text = String(input || "").trim().toLowerCase();
  if (!text) return { value: null };

  const range = text.match(/\bbetween\s+(\d{1,2}(?::[0-5]\d)?\s*(?:a\.?m\.?|p\.?m\.?)?)\s+and\s+(\d{1,2}(?::[0-5]\d)?\s*(?:a\.?m\.?|p\.?m\.?)?)\b/i);
  if (range) {
    return { value: null, clarification: `What specific time would you prefer between ${range[1]} and ${range[2]}?` };
  }
  const period = text.match(/\b(morning|afternoon|evening)\b/);
  if (period && !/\b\d{1,2}(?::[0-5]\d)?\s*(?:in the\s+)?(?:morning|afternoon|evening)\b/.test(text)) {
    return { value: null, clarification: `What specific time in the ${period[1]} would suit you?` };
  }
  if (/\b(noon|midday)\b/.test(text)) return { value: "12:00" };
  if (/\bmidnight\b/.test(text)) return { value: "00:00" };

  const naturalPeriod = text.match(/\b(\d{1,2})(?::([0-5]\d))?\s*(?:in the\s+)?(morning|afternoon|evening)\b/);
  if (naturalPeriod) {
    let hour = Number(naturalPeriod[1]);
    if (hour < 1 || hour > 12) return { value: null, clarification: "What specific time would you prefer?" };
    if ((naturalPeriod[3] === "afternoon" || naturalPeriod[3] === "evening") && hour < 12) hour += 12;
    if (naturalPeriod[3] === "morning" && hour === 12) hour = 0;
    return { value: `${String(hour).padStart(2, "0")}:${naturalPeriod[2] || "00"}` };
  }

  const twelveHour = text.match(/\b(\d{1,2})(?::([0-5]\d))?\s*(a\.?m\.?|p\.?m\.?)\b/i);
  if (twelveHour) {
    const rawHour = Number(twelveHour[1]);
    if (rawHour < 1 || rawHour > 12) return { value: null, clarification: "What specific time would you prefer?" };
    let hour = rawHour % 12;
    if (twelveHour[3].toLowerCase().startsWith("p")) hour += 12;
    return { value: `${String(hour).padStart(2, "0")}:${twelveHour[2] || "00"}` };
  }

  const twentyFourHour = text.match(/\b(?:at\s*)?([01]?\d|2[0-3]):([0-5]\d)\b/);
  if (twentyFourHour) {
    return { value: `${String(Number(twentyFourHour[1])).padStart(2, "0")}:${twentyFourHour[2]}` };
  }
  if (period) return { value: null, clarification: `What specific time in the ${period[1]} would suit you?` };
  return { value: null, clarification: "Could you give me a specific time, such as 11 AM or 14:30?" };
}

export function kolkataDateTimeToIso(date, time) {
  const dateMatch = /^(\d{4})-(\d{2})-(\d{2})$/.exec(String(date || ""));
  const timeMatch = /^([01]\d|2[0-3]):([0-5]\d)$/.exec(String(time || ""));
  if (!dateMatch || !timeMatch) return null;
  const year = Number(dateMatch[1]);
  const month = Number(dateMatch[2]);
  const day = Number(dateMatch[3]);
  const hour = Number(timeMatch[1]);
  const minute = Number(timeMatch[2]);
  if (!dateValue(year, month, day)) return null;
  return new Date(Date.UTC(year, month - 1, day, hour, minute) - 330 * 60_000).toISOString();
}

export function isFutureKolkataDateTime(date, time, now = new Date()) {
  const iso = kolkataDateTimeToIso(date, time);
  return Boolean(iso && new Date(iso) > now);
}
