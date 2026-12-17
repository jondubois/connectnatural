#!/usr/bin/env node
// Check what the createBooking cloud function does with honest and hostile requests, and that
// it offers the same times as the calendar on the page.
//
// Runs the code in create-cloud-functions.py against in-memory records, so it needs no
// network, no login and no libraries, and it tests the file rather than what is deployed.
//
//     node test-create-booking.mjs      # exits 1 if any check fails
import { execFileSync } from 'node:child_process';
import { createHash } from 'node:crypto';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';

const path = name => fileURLToPath(new URL(name, import.meta.url));
const code = execFileSync('python3', [path('./create-cloud-functions.py'), '--print'],
  { encoding: 'utf8' });
const AsyncFunction = (async () => {}).constructor;
const createBooking = new AsyncFunction('params', 'request', 'response', 'crud', 'auth', 'r', code);

const MINUTE = 60000, DAY = 1440 * MINUTE;
const id = n => `00000000-0000-4000-8000-${String(n).padStart(12, '0')}`;
const PATIENT = id(1), CLINICIAN = id(2), ATTACKER = id(3), PROFILE = id(10);

function slotIdFor(clinicianId, startAt) {
  const hash = createHash('sha1')
    .update(Buffer.from('6f8c1e5a3b474d2e9a105c7e2d9f4b83', 'hex'))
    .update(`${clinicianId}:${startAt}`).digest().subarray(0, 16);
  hash[6] = hash[6] & 0x0f | 0x50;
  hash[8] = hash[8] & 0x3f | 0x80;
  return hash.toString('hex').replace(/^(.{8})(.{4})(.{4})(.{4})/, '$1-$2-$3-$4-');
}

// A weekly block in UTC around a time three days from now. Minutes of the week from Sunday.
const START = Math.ceil(Date.now() / DAY) * DAY + 3 * DAY + 600 * MINUTE;
const DAY_START = new Date(START).getUTCDay() * 1440;
const HOURS = { id: id(40), accountId: CLINICIAN, clinicianId: PROFILE, kind: 'weekly', active: true,
  startMinuteOfWeek: DAY_START + 600, endMinuteOfWeek: DAY_START + 780 };   // 10:00 to 13:00
const SLOT = slotIdFor(PROFILE, START);

// One listed practitioner at $135.00 for 45 minutes.
function world({ clinician, hours = [HOURS], slots = [], appointments = [] } = {}) {
  const byId = rows => Object.fromEntries(rows.map(row => [row.id, row]));
  return {
    Clinician: { [PROFILE]: { id: PROFILE, accountId: CLINICIAN, listingStatus: 'listed',
      timezone: 'UTC', priceAmount: 13500, consultationMinutes: 45, ...clinician } },
    Availability: byId(hours), TimeSlot: byId(slots), Appointment: byId(appointments)
  };
}

// Just enough of the ReQL builder for the two queries the function makes.
const query = rows => ({
  getAll: (key, { index }) => query(rows.filter(row => row[index] === key)),
  filter: match => query(rows.filter(row => Object.keys(match).every(k => row[k] === match[k]))),
  between: ([clinicianId, from], [, to]) => query(rows.filter(row =>
    row.clinicianId === clinicianId && row.startAt >= from && row.startAt < to)),
  limit: n => query(rows.slice(0, n)),
  run: async () => rows
});

async function book(db, caller, params = {}, crudExtra = {}) {
  let status = 200, body;
  const response = { status(code) { status = code; return this; }, json(value) { body = value; } };
  const crud = {
    async read({ type, id }) {
      if (!db[type][id]) throw new Error('Resource not found');
      return db[type][id];
    },
    async create({ type, value }) {
      if (db[type][value.id]) throw new Error('Duplicate primary key `id`');
      db[type][value.id] = value;
      return value.id;
    },
    async delete({ type, id }) { delete db[type][id]; },
    ...crudExtra
  };
  let result, error;
  try {
    result = await createBooking({ clinicianId: PROFILE, startAt: START, patientName: 'Pat', ...params },
      { headers: { authorization: caller ? `Bearer ${caller}` : '' } }, response, crud,
      { async verifyToken(t) { if (!t) throw new Error('jwt must be provided'); return { accountId: t }; } },
      { table: type => query(Object.values(db[type])) });
  } catch (e) { error = e.message; status = 500; }
  return { status, body: body ?? result, error,
    rows: Object.values(db.Appointment), slots: Object.values(db.TimeSlot) };
}

let failures = 0;
function check(label, ok, detail) {
  if (!ok) failures++;
  console.log(`${ok ? 'PASS' : 'FAIL'}  ${label}${ok ? '' : `  (${JSON.stringify(detail)})`}`);
}
async function refuses(label, code, db, caller, params) {
  const count = () => [Object.keys(db.Appointment).length, Object.keys(db.TimeSlot).length].join();
  const before = count();
  const r = await book(db, caller, params);
  check(label, r.status === code && count() === before, r);
}

let db = world();
let r = await book(db, PATIENT, { patientTimezone: 'Australia/Sydney', intakeReason: 'Sleep' });
let row = r.rows[0] || {}, slot = r.slots[0] || {};
check('an honest booking is created', r.status === 200 && r.body.appointmentId === row.id &&
  row.patientAccountId === PATIENT && row.status === 'pending_clinician' &&
  row.patientName === 'Pat' && row.intakeReason === 'Sleep' && row.startAt === START, r);
check('its slot has the derived id and belongs to the clinician alone', slot.id === SLOT &&
  row.timeSlotId === SLOT && slot.appointmentId === row.id && slot.accountId === CLINICIAN &&
  slot.status === 'booked' && slot.endAt === START + 45 * MINUTE, slot);
check('the slot does not say who booked it', !JSON.stringify(slot).includes(PATIENT), slot);
check('price, fee and payout come from the practitioner',
  row.amount === 13500 && row.platformFee === 2025 && row.clinicianPayout === 11475, row);
r = await book(db, PATIENT);
check('asking twice returns the same booking', r.status === 200 &&
  r.body.appointmentId === row.id && r.rows.length === 1 && r.slots.length === 1, r);
await refuses('a time somebody else has booked is refused', 409, db, ATTACKER);

// 1. Things the server decides, sent anyway.
const forged = { amount: 1, platformFee: 0, clinicianPayout: 1, currency: 'XXX', endAt: START + 1e9,
  priceAmount: 1, consultationMinutes: 600, accountId: ATTACKER, clinicianAccountId: ATTACKER,
  patientAccountId: PATIENT, status: 'confirmed', paymentStatus: 'paid', timeSlotId: id(99),
  appointmentId: id(98), id: id(97) };
r = await book(world(), ATTACKER, forged);
row = r.rows[0] || {}; slot = r.slots[0] || {};
check('a false price or length is ignored', row.amount === 13500 && row.platformFee === 2025 &&
  row.clinicianPayout === 11475 && row.currency === 'AUD' && row.endAt === START + 45 * MINUTE &&
  slot.endAt === START + 45 * MINUTE, r);
check('naming yourself as the clinician is ignored', row.accountId === CLINICIAN &&
  row.clinicianAccountId === CLINICIAN && slot.accountId === CLINICIAN, r);
check('naming somebody else as the patient is ignored', row.patientAccountId === ATTACKER, row);
check('a status, payment or id sent by the patient is ignored', row.status === 'pending_clinician' &&
  !('paymentStatus' in row) && ![id(97), id(98)].includes(row.id) && slot.id === SLOT, r);

// 2. Times which are not on offer.
await refuses('a time before their hours is refused', 409, world(), PATIENT, { startAt: START - 45 * MINUTE });
await refuses('a time which is off the grid is refused', 409, world(), PATIENT, { startAt: START + MINUTE });
await refuses('a time too near the end of their hours is refused', 409, world(), PATIENT,
  { startAt: START + 180 * MINUTE });
await refuses('a day they do not work is refused', 409, world(), PATIENT, { startAt: START + DAY });
await refuses('a practitioner with no hours is refused', 409, world({ hours: [] }), PATIENT);
await refuses('hours which are switched off are refused', 409,
  world({ hours: [{ ...HOURS, active: false }] }), PATIENT);
await refuses('hours added by somebody else are ignored', 409,
  world({ hours: [{ ...HOURS, accountId: ATTACKER }] }), ATTACKER);
await refuses('a day off is refused', 409, world({ hours: [HOURS,
  { ...HOURS, id: id(41), kind: 'dayOff', date: START - 600 * MINUTE }] }), PATIENT);
r = await book(world({ hours: [{ accountId: CLINICIAN, clinicianId: PROFILE, id: id(42), kind: 'extra',
  date: START - 600 * MINUTE, startMinuteOfDay: 600, endMinuteOfDay: 645 }] }), PATIENT);
check('a one-off opening can be booked', r.status === 200, r);
await refuses('a time in the past is refused', 409, world(), PATIENT, { startAt: START - 14 * DAY });
await refuses('a time too far ahead is refused', 409, world(), PATIENT, { startAt: START + 63 * DAY });
const soon = Math.ceil(Date.now() / MINUTE) * MINUTE + 30 * MINUTE;
await refuses('a time half an hour away is refused', 409, world({ hours: [{ ...HOURS, kind: 'extra',
  date: soon, startMinuteOfDay: 0, endMinuteOfDay: 45 }] }), PATIENT, { startAt: soon });

// 3. Overlaps, which the derived id alone does not catch.
const other = (startAt, minutes, extra) => ({ id: slotIdFor(PROFILE, startAt), accountId: CLINICIAN,
  clinicianId: PROFILE, startAt, endAt: startAt + minutes * MINUTE, status: 'booked',
  appointmentId: id(30), ...extra });
await refuses('a booking which runs into this one is refused', 409,
  world({ slots: [other(START - 15 * MINUTE, 30)] }), PATIENT);
await refuses('a three hour booking which runs into this one is refused', 409,
  world({ slots: [other(START - 170 * MINUTE, 180)] }), PATIENT);
await refuses('a booking which starts during this one is refused', 409,
  world({ slots: [other(START + 30 * MINUTE, 30)] }), PATIENT);
r = await book(world({ slots: [other(START - 45 * MINUTE, 45), other(START + 45 * MINUTE, 45)] }), PATIENT);
check('bookings either side are no obstacle', r.status === 200, r);
r = await book(world({ slots: [other(START - 15 * MINUTE, 30, { clinicianId: id(11) })] }), PATIENT);
check("another practitioner's booking is no obstacle", r.status === 200, r);

// 4. Races and half-finished bookings.
db = world();
let both = await Promise.all([book(db, PATIENT), book(db, ATTACKER)]);
check('two patients racing for one time get one booking', both.map(x => x.status).sort().join() ===
  '200,409' && both[0].rows.length === 1 && both[0].slots.length === 1, both);
db = world();
both = await Promise.all([book(db, PATIENT), book(db, PATIENT)]);
check('a double click gets one booking', both.every(x => x.status === 200) &&
  both[0].body.appointmentId === both[1].body.appointmentId && both[0].rows.length === 1, both);
db = world({ clinician: { consultationMinutes: 30 } });
r = await book(db, PATIENT, {}, { async create({ type, value }) {
  db[type][value.id] = value;
  if (type === 'TimeSlot') Object.assign(db.TimeSlot, { x: other(START - 15 * MINUTE, 30) });
} });
check('an overlapping time claimed at the same moment is refused and released', r.status === 409 &&
  r.rows.length === 0 && !db.TimeSlot[SLOT], r);
db = world();
r = await book(db, PATIENT, {}, { async create({ type, value }) {
  if (type === 'Appointment') throw new Error('database is down');
  db[type][value.id] = value;
} });
check('a failure half way is reported', r.status === 500 && r.rows.length === 0, r);
r = await book(db, PATIENT);
check('and the next attempt finishes it', r.status === 200 && r.rows.length === 1 && r.slots.length === 1, r);
for (const status of ['declined', 'expired', 'cancelled_patient', 'cancelled_clinician']) {
  await refuses(`a ${status} booking is not returned as a live one`, 409, world({ slots: [other(START, 45)],
    appointments: [{ id: id(30), patientAccountId: PATIENT, timeSlotId: SLOT, status }] }), PATIENT);
}
await refuses("a slot naming somebody else's appointment is refused", 409, world({ slots: [other(START, 45)],
  appointments: [{ id: id(30), patientAccountId: PATIENT, timeSlotId: SLOT, status: 'confirmed' }] }), ATTACKER);

// The rest of the door.
await refuses('nobody signed in is refused', 401, world(), '');
await refuses('an unlisted practitioner is refused', 409, world({ clinician: { listingStatus: 'draft' } }), PATIENT);
await refuses('a practitioner with no timezone is refused', 409, world({ clinician: { timezone: null } }), PATIENT);
await refuses('a practitioner who does not exist is refused', 409, world(), PATIENT, { clinicianId: id(99) });
await refuses('a practitioner id which is not one is refused', 409, world(), PATIENT, { clinicianId: [PROFILE] });
for (const startAt of [String(START), START + 0.5, null, { a: 1 }, -1e300]) {
  await refuses(`a start time of ${JSON.stringify(startAt)} is refused`, 400, world(), PATIENT, { startAt });
}
await refuses('an overlong reason is refused', 400, world(), PATIENT, { intakeReason: 'x'.repeat(501) });

// 5. The calendar on the page and the function must agree on what is open. Runs the page's
// own code over zones with and without clock changes, including odd ones, for a year.
const page = readFileSync(path('./index.html'), 'utf8');
const between = (from, to) => page.slice(page.indexOf(from), page.indexOf(to, page.indexOf(from)));
const instantsFrom = new Function('window', `const DAY_MS = 86400000;
  ${between('    var offsetFormats = {};', '    window.tzOffsetMinutes')}
  window.tzOffsetMinutes = offsetAt;
  ${between('    var civilFormats = {};', "    // The clinician's availability, stashed")}
  return instantsFrom;`)({});
const { offers, zoneRule } = await new AsyncFunction(
  code.slice(0, code.indexOf('let token;')) + '\nreturn { offers, zoneRule };')();

const local = { accountId: CLINICIAN, active: true };
let compared = 0, open = 0;
const disagreements = [];
for (const zone of ['Australia/Sydney', 'Australia/Adelaide', 'Australia/Lord_Howe', 'Australia/Brisbane',
  'America/New_York', 'America/St_Johns', 'Europe/London', 'Africa/Casablanca', 'Asia/Kolkata',
  'Asia/Kathmandu', 'Pacific/Chatham', 'Pacific/Kiritimati', 'Pacific/Pago_Pago', 'UTC']) {
  const year = Date.UTC(new Date().getUTCFullYear(), 0, 1);
  const day = n => year + n * DAY;
  const blocks = [
    { ...local, kind: 'weekly', startMinuteOfWeek: 0, endMinuteOfWeek: 300 },            // Sunday, 0:00 to 5:00
    { ...local, kind: 'weekly', startMinuteOfWeek: 1980, endMinuteOfWeek: 2460 },        // Monday, 9:00 to 17:00
    { ...local, kind: 'weekly', startMinuteOfWeek: 9960, endMinuteOfWeek: 10260 },       // Saturday night
    { ...local, kind: 'weekly', startMinuteOfWeek: 4500, endMinuteOfWeek: 4800, effectiveFrom: day(100), effectiveUntil: day(200) },
    { ...local, kind: 'weekly', startMinuteOfWeek: 6000, endMinuteOfWeek: 6300, active: false },
    { ...local, kind: 'dayOff', date: day(60) }, { ...local, kind: 'dayOff', date: day(90), startMinuteOfDay: 60, endMinuteOfDay: 900 },
    { ...local, kind: 'extra', date: day(120), startMinuteOfDay: 600, endMinuteOfDay: 720 }];
  const shown = new Set(instantsFrom(blocks, zone, 45, year, day(365)));
  const rule = zoneRule(zone);
  open += shown.size;
  for (let at = year; at < day(365); at += 15 * MINUTE) {
    compared++;
    if (offers(blocks, rule, 45, at) !== shown.has(at)) disagreements.push([zone, new Date(at).toISOString(), shown.has(at)]);
  }
}
check(`the page and the function agree on ${compared} times, ${open} of them open`,
  open > 5000 && disagreements.length === 0, disagreements.slice(0, 5));
const missing = Intl.supportedValuesOf('timeZone').filter(zone => !zoneRule(zone));
check('every timezone a browser can report is known', missing.length === 0, missing);

console.log(failures ? `\n${failures} check(s) failed.` : '\nAll checks passed.');
process.exit(failures ? 1 : 0);
