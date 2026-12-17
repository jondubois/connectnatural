#!/usr/bin/env python3
"""Create/update the Saasufy cloud functions. Idempotent: re-running updates the code.

A cloud function's `name` is immutable and its record id is derived from it, so this
script matches on name and PUTs the code rather than POSTing a second time.

Saasufy reads its cloud functions only when the service starts, so a change here
needs a deploy to take effect:

    curl -H "Authorization:Bearer $(cat .saasufy-api-key)" \\
      -XPOST 'https://saasufy.com/api/service/start'
"""
import json, os, urllib.error, urllib.parse, urllib.request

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
# The only way an Appointment comes into existence: the model blocks every user from
# creating one. The caller has already claimed the time by creating its TimeSlot, whose
# derived id is what prevents a double booking, and names that slot here.
#
# Nothing which matters is taken from the request. The patient is whoever the JWT says,
# the clinician comes from the Clinician record, and so do the price and the length; the
# caller only supplies their own name, timezone and reason. The slot is written by the
# patient's browser too, so it is checked rather than trusted.
#
# Safe to call twice: the appointment's id is the one the slot already names, so a retry
# collides with the first attempt and is answered with it.
# ---------------------------------------------------------------------------
CREATE_BOOKING = r'''
const PLATFORM_FEE_RATE = 0.15;   // our share; the patient sees one inclusive price
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

function refuse(code, message) {
  response.status(code).json({ error: message });
}

async function find(type, id) {
  if (!UUID.test(String(id || ''))) return null;
  try {
    return await crud.read({ type, id });
  } catch (error) {
    if (/not found/i.test(error.message)) return null;
    throw error;
  }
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

let slot = await find('TimeSlot', params.timeSlotId);
if (!slot) return refuse(404, 'that time is no longer held');
// The patient who claimed a slot is its first owner, the clinician its second.
if (String(slot.accountId).split(',')[0] !== patientAccountId) {
  return refuse(403, 'that time is held by someone else');
}
if (slot.status !== 'booked' || !UUID.test(String(slot.appointmentId || ''))) {
  return refuse(409, 'that time is no longer held');
}

let clinician = await find('Clinician', slot.clinicianId);
if (!clinician || clinician.listingStatus !== 'listed') {
  return refuse(409, 'this practitioner is not taking bookings');
}

// Both parties must own the slot, or the clinician could not release it by declining.
if (slot.accountId !== `${patientAccountId},${clinician.accountId}`) {
  return refuse(409, 'that time is no longer held');
}

let existing = await find('Appointment', slot.appointmentId);
if (!existing) {
  let minutes = Number(clinician.consultationMinutes) || 0;
  if (!minutes) return refuse(409, 'this practitioner is not taking bookings');
  if (!Number.isInteger(slot.startAt) || slot.startAt <= Date.now()) {
    return refuse(409, 'that time has already passed');
  }
  let amount = Number(clinician.priceAmount) || 0;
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
        timeSlotId: slot.id,
        startAt: slot.startAt,
        endAt: slot.startAt + minutes * 60000,
        status: 'pending_clinician',
        ...details,
        amount,
        platformFee,
        clinicianPayout: amount - platformFee,
        currency: 'AUD'
      }
    });
  } catch (error) {
    // A concurrent call for the same slot may have got there first.
    existing = await find('Appointment', slot.appointmentId);
    if (!existing) throw error;
  }
}
// A slot may name any id its creator chose, including somebody else's appointment.
if (existing && (existing.patientAccountId !== patientAccountId || existing.timeSlotId !== slot.id)) {
  return refuse(409, 'that time is no longer held');
}

return { appointmentId: slot.appointmentId };
'''.strip()

print('== Cloud functions ==')
function('createBooking', CREATE_BOOKING, timeout=10000)
function('appointmentInvite', APPOINTMENT_INVITE, timeout=10000)

print('\nDeploy for the service to pick this up:')
print("  curl -H \"Authorization:Bearer $(cat .saasufy-api-key)\" -XPOST "
      "'https://saasufy.com/api/service/start'")
