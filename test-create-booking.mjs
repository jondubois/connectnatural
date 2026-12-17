#!/usr/bin/env node
// Check what the createBooking cloud function does with honest and hostile requests.
//
// Runs the code in create-cloud-functions.py against in-memory records, so it needs no
// network, no login and no libraries, and it tests the file rather than what is deployed.
//
//     node test-create-booking.mjs      # exits 1 if any check fails
import { readFileSync } from 'node:fs';

const source = readFileSync(new URL('./create-cloud-functions.py', import.meta.url), 'utf8');
const code = source.match(/^CREATE_BOOKING = r'''\n([\s\S]*?)'''/m)[1];
const AsyncFunction = (async () => {}).constructor;
const createBooking = new AsyncFunction('params', 'request', 'response', 'crud', 'auth', code);

const id = n => `00000000-0000-4000-8000-${String(n).padStart(12, '0')}`;
const PATIENT = id(1), CLINICIAN = id(2), ATTACKER = id(3);
const PROFILE = id(10), SLOT = id(20), APPOINTMENT = id(30);
const START = Date.now() + 86400000;

// One listed practitioner at $135.00 for 45 minutes, and a slot the patient has claimed.
function world({ slot, clinician, appointment } = {}) {
  return {
    Clinician: { [PROFILE]: { id: PROFILE, accountId: CLINICIAN, listingStatus: 'listed',
      priceAmount: 13500, consultationMinutes: 45, ...clinician } },
    TimeSlot: { [SLOT]: { id: SLOT, accountId: `${PATIENT},${CLINICIAN}`, clinicianId: PROFILE,
      startAt: START, endAt: START + 45 * 60000, status: 'booked',
      appointmentId: APPOINTMENT, ...slot } },
    Appointment: appointment ? { [appointment.id]: appointment } : {}
  };
}

async function book(db, caller, params = {}) {
  let status = 200, body;
  const response = { status(code) { status = code; return this; }, json(value) { body = value; } };
  const result = await createBooking({ timeSlotId: SLOT, patientName: 'Pat', ...params },
    { headers: { authorization: caller ? `Bearer ${caller}` : '' } }, response, {
      async read({ type, id }) {
        if (!db[type][id]) throw new Error('Resource not found');
        return db[type][id];
      },
      async create({ type, value }) {
        if (db[type][value.id]) throw new Error('Duplicate primary key `id`');
        db[type][value.id] = value;
        return value.id;
      }
    }, { async verifyToken(t) { if (!t) throw new Error('jwt must be provided'); return { accountId: t }; } });
  return { status, body: body ?? result, rows: Object.values(db.Appointment) };
}

let failures = 0;
function check(label, ok, detail) {
  if (!ok) failures++;
  console.log(`${ok ? 'PASS' : 'FAIL'}  ${label}${ok ? '' : `  (${JSON.stringify(detail)})`}`);
}
async function refuses(label, code, db, caller, params) {
  const before = Object.keys(db.Appointment).length;
  const r = await book(db, caller, params);
  check(label, r.status === code && r.rows.length === before, r);
}

let db = world();
let r = await book(db, PATIENT, { patientTimezone: 'Australia/Sydney', intakeReason: 'Sleep' });
let row = r.rows[0] || {};
check('an honest booking is created', r.status === 200 && r.body.appointmentId === APPOINTMENT &&
  row.status === 'pending_clinician' && row.patientName === 'Pat' && row.intakeReason === 'Sleep', r);
check('price, fee and payout come from the practitioner',
  row.amount === 13500 && row.platformFee === 2025 && row.clinicianPayout === 11475, row);
r = await book(db, PATIENT);
check('asking twice returns the same booking', r.status === 200 && r.rows.length === 1, r);

// 1. A false price.
r = await book(world({ slot: { priceAmount: 1, consultationMinutes: 600, endAt: START + 600 * 60000 } }),
  PATIENT, { amount: 1, platformFee: 0, clinicianPayout: 1, currency: 'XXX', endAt: START + 1e9 });
row = r.rows[0] || {};
check('a false price is ignored', row.amount === 13500 && row.platformFee === 2025 &&
  row.clinicianPayout === 11475 && row.currency === 'AUD', row);
check('a longer appointment for the same price is ignored', row.endAt === START + 45 * 60000, row);

// 2. The patient as their own clinician.
r = await book(world(), PATIENT, { accountId: PATIENT, clinicianAccountId: PATIENT,
  status: 'confirmed', paymentStatus: 'paid' });
row = r.rows[0] || {};
check('a patient naming themselves as the clinician is ignored',
  row.accountId === CLINICIAN && row.clinicianAccountId === CLINICIAN, row);
check('a status or payment sent by the patient is ignored',
  row.status === 'pending_clinician' && !('paymentStatus' in row), row);
await refuses('a slot which names the patient as both parties is refused', 409,
  world({ slot: { accountId: `${PATIENT},${PATIENT}` } }), PATIENT);
await refuses('an unlisted profile of their own is refused', 409,
  world({ clinician: { accountId: PATIENT, listingStatus: 'draft' },
    slot: { accountId: `${PATIENT},${PATIENT}` } }), PATIENT);

// 3. A booking in someone else's name.
await refuses('a slot claimed by someone else is refused', 403, world(), ATTACKER,
  { patientAccountId: PATIENT });
r = await book(world({ slot: { accountId: `${ATTACKER},${CLINICIAN}` } }), ATTACKER,
  { patientAccountId: PATIENT });
check('naming somebody else as the patient is ignored',
  r.rows.length === 1 && r.rows[0].patientAccountId === ATTACKER, r);
await refuses("a slot pointing at somebody else's appointment is refused", 409,
  world({ slot: { accountId: `${ATTACKER},${CLINICIAN}` },
    appointment: { id: APPOINTMENT, patientAccountId: PATIENT, timeSlotId: SLOT } }), ATTACKER);

// The rest of the door.
await refuses('nobody signed in is refused', 401, world(), '');
await refuses('a slot which does not exist is refused', 404, world(), PATIENT, { timeSlotId: id(99) });
await refuses('a slot id which is not one is refused', 404, world(), PATIENT, { timeSlotId: { a: 1 } });
await refuses('a released slot is refused', 409, world({ slot: { status: 'open' } }), PATIENT);
await refuses('a time in the past is refused', 409, world({ slot: { startAt: 1 } }), PATIENT);
await refuses('an overlong reason is refused', 400, world(), PATIENT, { intakeReason: 'x'.repeat(501) });

console.log(failures ? `\n${failures} check(s) failed.` : '\nAll checks passed.');
process.exit(failures ? 1 : 0);
