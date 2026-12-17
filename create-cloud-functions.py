#!/usr/bin/env python3
"""Create/update the Saasufy cloud functions. Idempotent: re-running updates the code.

A cloud function's `name` is immutable and its record id is derived from it, so this
script matches on name and PUTs the code rather than POSTing a second time.

Saasufy reads its cloud functions only when the service starts, so a change here
needs a deploy to take effect:

    curl -H "Authorization:Bearer $(cat .saasufy-api-key)" \\
      -XPOST 'https://saasufy.com/api/service/start'

`--print` writes the finished createBooking code to stdout and changes nothing.
"""
import json, os, sys, urllib.error, urllib.parse, urllib.request
from datetime import datetime, timezone
from zoneinfo import ZoneInfo, available_timezones

ROOT = os.path.dirname(os.path.abspath(__file__))
KEY = open(os.path.join(ROOT, '.saasufy-api-key')).read().strip()
BASE = 'https://saasufy.com/api'


def call(method, path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(f'{BASE}/{path}', data=data, method=method)
    req.add_header('Authorization', f'Bearer {KEY}')
    if data:
        req.add_header('Content-Type', 'application/json')
    try:
        with urllib.request.urlopen(req) as r:
            raw = r.read().decode().strip()
            try:
                return json.loads(raw) if raw else {}
            except json.JSONDecodeError:
                return raw
    except urllib.error.HTTPError as e:
        raise SystemExit(f'{method} {path} -> {e.code}: {e.read().decode()[:400]}')


def existing():
    out, off = {}, 0
    while True:
        r = call('GET', 'CloudFunction?' + urllib.parse.urlencode(
            {'view': 'accountAlphabeticalView', 'offset': off, 'pageSize': 100}))
        d = r.get('data', [])
        for fid in d:
            f = call('GET', f'CloudFunction/{fid}') if isinstance(fid, str) else fid
            out[f['name']] = f['id']
        if r.get('isLastPage') or not d:
            break
        off += len(d)
    return out


def function(name, code, **opts):
    have = existing()
    if name in have:
        call('PUT', f'CloudFunction/{have[name]}', {'code': code, 'isDisabled': False, **opts})
        print(f'  = CloudFunction {name}')
    else:
        call('POST', 'CloudFunction', {'name': name, 'code': code, **opts})
        print(f'  + CloudFunction {name}')


# ---------------------------------------------------------------------------
# appointmentInvite
#
# Called by the booking success page once the Appointment row exists. It is what will
# eventually send the clinician their invitation and the patient their receipt; for now
# it only logs what it would send, so the shape of the call and its access control can
# be settled before an email provider is wired in.
#
# The hook is unauthenticated and `crud` runs as the account admin, so the caller's
# JWT is verified first and every read is scoped to the appointment that token's
# account actually owns.
# ---------------------------------------------------------------------------
APPOINTMENT_INVITE = r'''
let signedToken = (request.headers.authorization || '').replace(/^Bearer /i, '');
let token;
try {
  token = await auth.verifyToken(signedToken);
} catch (error) {
  response.status(401).json({ error: 'Unauthorized' });
  return;
}

let { appointmentId } = params;
if (!appointmentId) {
  response.status(400).json({ error: 'appointmentId is required' });
  return;
}

let appointment = await crud.read({ type: 'Appointment', id: appointmentId });
if (!appointment) {
  response.status(404).json({ error: 'No such appointment' });
  return;
}

// The row names both parties; only they may trigger its email.
let parties = [appointment.patientAccountId, appointment.accountId];
if (!token.accountId || !parties.includes(token.accountId)) {
  response.status(403).json({ error: 'Not your appointment' });
  return;
}

let [clinician, patientAccount, clinicianAccount] = await Promise.all([
  crud.read({ type: 'Clinician', id: appointment.clinicianId }),
  crud.read({ type: 'Account', id: appointment.patientAccountId }),
  crud.read({ type: 'Account', id: appointment.clinicianAccountId })
]);

// Stands in for the Email queue row and the provider call. The patient's address
// comes from the Keycloak-verified Account, never from the booking form.
console.log('would send appointment invite', JSON.stringify({
  appointmentId,
  template: 'clinician-invite',
  to: clinicianAccount && clinicianAccount.email,
  replyToPatient: patientAccount && patientAccount.email,
  clinician: clinician && clinician.displayName,
  patientName: appointment.patientName,
  startAt: appointment.startAt,
  endAt: appointment.endAt,
  patientTimezone: appointment.patientTimezone,
  clinicianTimezone: clinician && clinician.timezone,
  intakeReason: appointment.intakeReason,
  amount: appointment.amount,
  clinicianPayout: appointment.clinicianPayout,
  currency: appointment.currency
}));

return { queued: true, appointmentId };
'''.strip()


# ---------------------------------------------------------------------------
# createBooking
#
# The only way a TimeSlot or an Appointment comes into existence: both models block every
# user from creating one. The patient is whoever the JWT says; they choose a practitioner, a
# start time and their own details. The price, the length and the clinician come from the
# Clinician record, and the time has to be one which their Availability really offers.
#
# The slot's id is derived from the practitioner and the start time, so when two patients
# race for one time the database lets exactly one slot through. The slot names its
# appointment before that exists, so a call which died half way is finished by the next one
# for the same time, and calling twice returns the same booking.
# ---------------------------------------------------------------------------
CREATE_BOOKING = r'''
const PLATFORM_FEE_RATE = 0.15;   // our share; the patient sees one inclusive price
const MINUTE = 60000, DAY = 1440 * MINUTE;
const MIN_NOTICE = 60 * MINUTE;   // the page offers times from 2 hours ahead; this leaves one to finish
const HORIZON = 61 * DAY;         // the page offers 60 of the patient's own calendar days
const MAX_LENGTH = 180 * MINUTE;  // the limit on Clinician.consultationMinutes
const RELEASED = ['declined', 'expired', 'cancelled_patient', 'cancelled_clinician'];
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
// Fixed forever, as is the name `<clinicianId>:<startAt>`: see README.
const SLOT_NAMESPACE = '6f8c1e5a-3b47-4d2e-9a10-5c7e2d9f4b83';
// The sandbox has no timezone database. Each entry is [zone names, [offset, from, offset, ...]]
// in minutes, filled in by create-cloud-functions.py.
const TIMEZONES = __TIMEZONES__;
const TIMEZONES_UNTIL = __TIMEZONES_UNTIL__;

function refuse(code, message) {
  response.status(code).json({ error: message });
}

async function find(type, id) {
  if (typeof id !== 'string' || !UUID.test(id)) return null;
  try {
    return await crud.read({ type, id });
  } catch (error) {
    if (/not found/i.test(error.message)) return null;
    throw error;
  }
}

// RFC 4122 version 5. The sandbox has no SHA-1 either. `name` must be ASCII.
function uuidv5(namespace, name) {
  let bytes = namespace.replace(/-/g, '').match(/../g).map(hex => parseInt(hex, 16));
  for (let i = 0; i < name.length; i++) bytes.push(name.charCodeAt(i));
  let bits = bytes.length * 8;
  bytes.push(0x80);
  while (bytes.length % 64 !== 60) bytes.push(0);
  bytes.push(bits >>> 24, bits >>> 16 & 255, bits >>> 8 & 255, bits & 255);

  let rotate = (x, n) => x << n | x >>> 32 - n;
  let hash = [0x67452301, 0xefcdab89, 0x98badcfe, 0x10325476, 0xc3d2e1f0];
  for (let at = 0; at < bytes.length; at += 64) {
    let w = [];
    for (let i = 0; i < 80; i++) {
      let j = at + i * 4;
      w[i] = i < 16 ? bytes[j] << 24 | bytes[j + 1] << 16 | bytes[j + 2] << 8 | bytes[j + 3]
        : rotate(w[i - 3] ^ w[i - 8] ^ w[i - 14] ^ w[i - 16], 1);
    }
    let [a, b, c, d, e] = hash;
    for (let i = 0; i < 80; i++) {
      let [f, k] = i < 20 ? [b & c | ~b & d, 0x5a827999] : i < 40 ? [b ^ c ^ d, 0x6ed9eba1]
        : i < 60 ? [b & c | b & d | c & d, 0x8f1bbcdc] : [b ^ c ^ d, 0xca62c1d6];
      [a, b, c, d, e] = [rotate(a, 5) + f + e + k + w[i] | 0, a, rotate(b, 30), c, d];
    }
    hash = [a, b, c, d, e].map((x, i) => hash[i] + x | 0);
  }
  hash[1] = hash[1] & 0xffff0fff | 0x5000;
  hash[2] = hash[2] & 0x3fffffff | 0x80000000;
  let hex = hash.slice(0, 4).map(x => (x >>> 0).toString(16).padStart(8, '0')).join('');
  return hex.replace(/^(.{8})(.{4})(.{4})(.{4})/, '$1-$2-$3-$4-');
}

// The offsets of a timezone, or undefined if there is no such zone.
function zoneRule(name) {
  let entry = TIMEZONES.find(([names]) => names.split(' ').includes(name));
  return entry && entry[1];
}

function offsetAt(rule, at) {
  let offset = rule[0];
  for (let i = 1; i < rule.length && rule[i] * MINUTE <= at; i += 2) offset = rule[i + 1];
  return offset;
}

// Whether the practitioner's hours offer an appointment starting at exactly `startAt`. This
// is instantsFrom in index.html asked about one instant, and has to agree with it or the page
// offers times which are then refused; test-create-booking.mjs compares the two.
function offers(blocks, rule, minutes, startAt) {
  let blackedOut = block => {
    let from = block.date + (block.startMinuteOfDay || 0) * MINUTE;
    let until = block.date + (block.endMinuteOfDay == null ? 1440 : block.endMinuteOfDay) * MINUTE;
    return startAt >= from && startAt < until;
  };
  let hits = (block, start, span, instantOf) => {
    if (block.effectiveFrom && startAt < block.effectiveFrom) return false;
    if (block.effectiveUntil && startAt >= block.effectiveUntil) return false;
    for (let at = start; at + minutes <= start + span; at += minutes) {
      if (instantOf(at) === startAt) return true;
    }
    return false;
  };
  // A local time as an instant. The first lookup can land the wrong side of a clock change.
  let instantIn = (day, minute) => {
    let naive = day + minute * MINUTE;
    return naive - offsetAt(rule, naive - offsetAt(rule, naive) * MINUTE) * MINUTE;
  };

  blocks = blocks.filter(block => block.active !== false);
  if (blocks.some(block => block.kind === 'dayOff' && block.date != null && blackedOut(block))) {
    return false;
  }
  let today = Math.floor((startAt + offsetAt(rule, startAt) * MINUTE) / DAY) * DAY;
  return blocks.some(block => {
    if (block.kind === 'extra' && block.date != null) {
      let start = block.startMinuteOfDay || 0;
      return hits(block, start, (block.endMinuteOfDay || 0) - start, at => block.date + at * MINUTE);
    }
    if (block.kind !== 'weekly' || block.startMinuteOfWeek == null) return false;
    // From the day before, for a block which runs past midnight.
    return [today - DAY, today, today + DAY].some(day =>
      Math.floor(block.startMinuteOfWeek / 1440) % 7 === new Date(day).getUTCDay() &&
      hits(block, block.startMinuteOfWeek % 1440,
        block.endMinuteOfWeek - block.startMinuteOfWeek, at => instantIn(day, at)));
  });
}

let token;
try {
  token = await auth.verifyToken((request.headers.authorization || '').replace(/^Bearer /i, ''));
} catch (error) {
  return refuse(401, 'Unauthorized');
}
let patientAccountId = token && token.accountId;
if (!patientAccountId) return refuse(401, 'Unauthorized');

// The patient's own details, bounded as the schema bounds them.
let details = {};
for (let [name, max] of [['patientName', 120], ['patientTimezone', 60], ['intakeReason', 500]]) {
  let value = params[name] == null ? '' : params[name];
  if (typeof value !== 'string' || value.length > max) {
    return refuse(400, `${name} must be text of at most ${max} characters`);
  }
  details[name] = value;
}
let { startAt } = params;
if (!Number.isSafeInteger(startAt)) return refuse(400, 'startAt must be a time in milliseconds');

let clinician = await find('Clinician', params.clinicianId);
let minutes = clinician && Number(clinician.consultationMinutes) || 0;
let rule = clinician && zoneRule(clinician.timezone);
if (!clinician || clinician.listingStatus !== 'listed' || !minutes || !rule) {
  return refuse(409, 'this practitioner is not taking bookings');
}
let endAt = startAt + minutes * MINUTE;
let slotId = uuidv5(SLOT_NAMESPACE, `${clinician.id}:${startAt}`);

// Answers the caller if an appointment already holds this slot.
function answerWith(appointment) {
  if (appointment.patientAccountId === patientAccountId && appointment.timeSlotId === slotId &&
      !RELEASED.includes(appointment.status)) {
    return { appointmentId: appointment.id };
  }
  return refuse(409, 'that time has just been taken');
}

// Other bookings which overlap this one: they can if the practitioner changed their hours.
async function clashes() {
  let nearby = await r.table('TimeSlot')
    .between([clinician.id, startAt - MAX_LENGTH], [clinician.id, endAt], { index: 'clinicianIdStartAt' })
    .run();
  return nearby.some(other => other.id !== slotId && other.endAt > startAt &&
    (other.status === 'booked' || other.status === 'held'));
}

let slot = await find('TimeSlot', slotId);
let existing = slot && await find('Appointment', slot.appointmentId);
if (existing) return answerWith(existing);

if (startAt < Date.now() + MIN_NOTICE) return refuse(409, 'that time is too soon to book');
if (startAt > Date.now() + HORIZON) return refuse(409, 'that time is too far ahead to book');
if (startAt >= TIMEZONES_UNTIL) throw new Error('The timezone table is out of date');

// Only the practitioner's own blocks: any user can still create one naming their profile.
let blocks = await r.table('Availability')
  .getAll(clinician.id, { index: 'clinicianId' })
  .filter({ accountId: clinician.accountId })
  .limit(200)
  .run();
if (!offers(blocks, rule, minutes, startAt)) return refuse(409, 'that time is not available');
if (await clashes()) return refuse(409, 'that time overlaps another booking');

let amount = Number(clinician.priceAmount) || 0;
if (!slot) {
  let value = {
    id: slotId,
    accountId: clinician.accountId,
    clinicianId: clinician.id,
    startAt,
    endAt,
    status: 'booked',
    // Random, because anyone can read a slot.
    appointmentId: uuidv5(slotId, `${Date.now()}:${Math.random()}`),
    priceAmount: amount,
    consultationMinutes: minutes
  };
  try {
    await crud.create({ type: 'TimeSlot', value });
    slot = value;
  } catch (error) {
    // Another call got there first. Whichever creates the appointment it names has the time.
    slot = await find('TimeSlot', slotId);
    if (!slot) throw error;
  }
  // Two overlapping times can be claimed at once, so look again now that ours is visible.
  if (await clashes()) {
    if (slot === value) await crud.delete({ type: 'TimeSlot', id: slotId });
    return refuse(409, 'that time overlaps another booking');
  }
}
if (slot.status !== 'booked' || !UUID.test(String(slot.appointmentId || ''))) {
  return refuse(409, 'that time is not available');
}

let platformFee = Math.round(amount * PLATFORM_FEE_RATE);
try {
  await crud.create({
    type: 'Appointment',
    value: {
      id: slot.appointmentId,
      accountId: clinician.accountId,
      patientAccountId,
      clinicianAccountId: clinician.accountId,
      clinicianId: clinician.id,
      timeSlotId: slotId,
      startAt,
      endAt,
      status: 'pending_clinician',
      ...details,
      amount,
      platformFee,
      clinicianPayout: amount - platformFee,
      currency: 'AUD'
    }
  });
} catch (error) {
  existing = await find('Appointment', slot.appointmentId);
  if (!existing) throw error;
  return answerWith(existing);
}

return { appointmentId: slot.appointmentId };
'''.strip()


def timezone_table(years=10):
    """Every timezone's UTC offsets, and when the table ends, for createBooking.

    Zones sharing the same clock changes share an entry. Running this script refreshes it,
    which is also how a change to a country's daylight saving rules gets in.
    """
    first = datetime(datetime.now(timezone.utc).year, 1, 1, tzinfo=timezone.utc)
    start, end = (int(d.timestamp()) // 60 for d in (first, first.replace(year=first.year + years)))
    rules = {}
    for name in sorted(available_timezones()):
        zone = ZoneInfo(name)

        def offset(minute):
            return int(datetime.fromtimestamp(minute * 60, zone).utcoffset().total_seconds()) // 60
        rule = [offset(start)]
        for week in range(start, end, 10080):
            low, high = week, week + 10080
            if offset(low) == offset(high):
                continue
            while high - low > 1:
                middle = (low + high) // 2
                low, high = (middle, high) if offset(middle) == offset(low) else (low, middle)
            rule += [high, offset(high)]
        rules.setdefault(tuple(rule), []).append(name)
    table = [[' '.join(names), rule] for rule, names in rules.items()]
    return json.dumps(table, separators=(',', ':')), end * 60000


def create_booking_code():
    table, until = timezone_table()
    return (CREATE_BOOKING.replace('__TIMEZONES__', table)
            .replace('__TIMEZONES_UNTIL__', str(until)))


if __name__ == '__main__':
    if '--print' in sys.argv[1:]:   # for test-create-booking.mjs
        print(create_booking_code())
        sys.exit()

    print('== Cloud functions ==')
    function('createBooking', create_booking_code(), timeout=10000)
    function('appointmentInvite', APPOINTMENT_INVITE, timeout=10000)

    print('\nDeploy for the service to pick this up:')
    print("  curl -H \"Authorization:Bearer $(cat .saasufy-api-key)\" -XPOST "
          "'https://saasufy.com/api/service/start'")
