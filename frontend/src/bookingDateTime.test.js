import test from "node:test";
import assert from "node:assert/strict";
import {
  indiaDate,
  isFutureKolkataDateTime,
  kolkataDateTimeToIso,
  parseVisitDate,
  parseVisitTime,
} from "./bookingDateTime.js";

const now = new Date("2026-12-15T09:08:00.000Z");

test("date parser accepts relative, named, ordinal, and India/US numeric dates", () => {
  assert.equal(parseVisitDate("Tomorrow", now).value, "2026-12-16");
  assert.equal(parseVisitDate("Day after tomorrow", now).value, "2026-12-17");
  assert.equal(parseVisitDate("December 20", now).value, "2026-12-20");
  assert.equal(parseVisitDate("20 December 2026", now).value, "2026-12-20");
  assert.equal(parseVisitDate("20/12/2026", now).value, "2026-12-20");
  assert.equal(parseVisitDate("12/20/2026", now).value, "2026-12-20");
  assert.equal(parseVisitDate("20th December", now).value, "2026-12-20");
  assert.equal(parseVisitDate("On the 25th of this month", now).value, "2026-12-25");
  assert.equal(parseVisitDate("Next Monday", now).value, "2026-12-21");
  assert.equal(parseVisitDate("Coming Friday", now).value, "2026-12-18");
});

test("ambiguous numeric dates request clarification instead of choosing a locale", () => {
  const parsed = parseVisitDate("04/05/2027", now);
  assert.equal(parsed.value, null);
  assert.equal(parsed.ambiguous, true);
  assert.match(parsed.clarification, /4 May.*5 April/);
});

test("a past date without a year asks for clarification instead of assuming next year", () => {
  const parsed = parseVisitDate("December 10", now);
  assert.equal(parsed.value, null);
  assert.match(parsed.clarification, /already passed/i);
});

test("time parser accepts conversational and 24-hour times, and clarifies ranges", () => {
  assert.equal(parseVisitTime("11 AM").value, "11:00");
  assert.equal(parseVisitTime("2:30 PM").value, "14:30");
  assert.equal(parseVisitTime("14:30").value, "14:30");
  assert.equal(parseVisitTime("around 4 PM").value, "16:00");
  assert.equal(parseVisitTime("11 in the morning").value, "11:00");
  assert.match(parseVisitTime("Morning").clarification, /specific time/i);
  assert.match(parseVisitTime("Between 10 AM and 12 PM").clarification, /specific time/i);
});

test("booking timestamps use Asia/Kolkata regardless of the host timezone", () => {
  assert.equal(indiaDate(now), "2026-12-15");
  assert.equal(kolkataDateTimeToIso("2026-12-20", "11:00"), "2026-12-20T05:30:00.000Z");
  assert.equal(isFutureKolkataDateTime("2026-12-16", "11:00", now), true);
  assert.equal(isFutureKolkataDateTime("2026-12-15", "10:00", now), false);
});

test("combined natural date and time can be parsed from one message", () => {
  const message = "Please book tomorrow at 2:30 PM.";
  assert.equal(parseVisitDate(message, now).value, "2026-12-16");
  assert.equal(parseVisitTime(message).value, "14:30");
});
