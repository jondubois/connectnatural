#!/usr/bin/env python3
"""Check that users cannot approve, list or pay themselves.

Creates four temporary API credentials with no admin rights (a clinician, a patient, a
reviewer and a stranger), acts as each of them against the deployed service, and asserts what
they may and may not change. The reviewer is added to the real admin group for the
length of the run. Only touches records it creates, and deletes them and the
credentials afterwards. If Clinician.listingStatus is ever writable by its owner
again, the temporary profile is publicly listed for a moment.

    ./test-access-control.py      # exits 1 if any check fails
"""
import hashlib, json, os, re, secrets, sys, time, urllib.error, urllib.request, uuid

ROOT = os.path.dirname(os.path.abspath(__file__))


def read(name):
    with open(os.path.join(ROOT, name)) as f:
        return f.read().strip()


ADMIN_KEY = read('.saasufy-api-key')
ADMIN_API = 'https://saasufy.com/api'
ADMIN_GROUP_ID = '620af869-cb09-4a20-bcf4-ed10510b3367'   # see create-schema.py
SERVICE_API = (read('.saasufy-service-url').replace('wss://', 'https://')
               .rstrip('/').removesuffix('/socketcluster') + '/api')
# Cloud functions answer only on the service's subdomain: https://sidNNNN.saasufy.com/functions
FUNCTIONS_URL = re.sub(r'^https://([^/]+)/(sid\d+)/api$', r'https://\2.\1/functions', SERVICE_API)

failures = 0
records = []      # (model, id), deleted at the end
credentials = []  # ids, deleted at the end


def call(key, method, url, body=None):
    req = urllib.request.Request(
        url, method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={'Authorization': f'Bearer {key}', 'Content-Type': 'application/json'})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            status, text = r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        status, text = e.code, e.read().decode()
    try:
        return status, json.loads(text)
    except ValueError:
        return status, text


def check(label, ok, detail=''):
    global failures
    failures += not ok
    print(f'{"PASS" if ok else "FAIL"}  {label}' + (f'  ({detail})' if not ok else ''))


def make_user(name):
    """A credential with no admin rights, bound to a random account id."""
    account_id, key = str(uuid.uuid4()), secrets.token_hex(32)
    status, res = call(ADMIN_KEY, 'POST', f'{ADMIN_API}/APICredential', {
        'name': f'TEMP access test {name}',
        'secretKeyHash': hashlib.sha256(key.encode()).hexdigest(),
        'serviceAccountId': account_id,
        'allowAdminRead': False, 'allowAdminWrite': False,
        'allowRead': True, 'allowWrite': True})
    assert status in (200, 201), f'could not create credential: {status} {res}'
    credentials.append(res['id'] if isinstance(res, dict) else res)
    return account_id, key


def create(key, model, value):
    record_id = value.get('id') or str(uuid.uuid4())
    records.append((model, record_id))
    status, res = call(key, 'POST', f'{SERVICE_API}/{model}', {'id': record_id, **value})
    return record_id, status, res


def must_create(key, model, value):
    record_id, status, res = create(key, model, value)
    assert status == 201, f'could not create {model}: {status} {res}'
    return record_id


def stored(model, record_id, field):
    status, res = call(ADMIN_KEY, 'GET', f'{SERVICE_API}/{model}/{record_id}')
    assert status == 200, f'could not read {model}: {status} {res}'
    return res.get(field)


def update(key, model, record_id, field, value):
    status, _ = call(key, 'PUT', f'{SERVICE_API}/{model}/{record_id}', {field: value})
    return status, stored(model, record_id, field)


def allowed(who, key, model, record_id, field, value):
    status, now = update(key, model, record_id, field, value)
    check(f'{who} can set {model}.{field}', status == 200 and now == value,
          f'HTTP {status}, stored {now!r}')


def denied(who, key, model, record_id, field, value):
    # Insist on 403, so an outage or a validation error cannot pass as a refusal.
    status, now = update(key, model, record_id, field, value)
    check(f'{who} cannot set {model}.{field} to {value!r}', status == 403 and now != value,
          f'HTTP {status}, stored {now!r}')


def refused(label, status, model, record_id):
    """A create which must leave nothing behind."""
    exists, _ = call(ADMIN_KEY, 'GET', f'{SERVICE_API}/{model}/{record_id}')
    check(label, status >= 400 and exists == 404, f'HTTP {status}, then GET {exists}')


def reaches(label, model, record_id, field, value, timeout=20):
    """Wait for an aggregation to copy a value across."""
    deadline = time.time() + timeout
    while (now := stored(model, record_id, field)) != value and time.time() < deadline:
        time.sleep(1)
    check(label, now == value, f'still {now!r} after {timeout}s')


def run():
    clinician_account, clinician = make_user('clinician')
    patient_account, patient = make_user('patient')

    reviewer_account, reviewer = make_user('reviewer')
    stranger_account, stranger = make_user('stranger')
    must_create(ADMIN_KEY, 'GroupMembership', {
        'groupId': ADMIN_GROUP_ID, 'accountId': reviewer_account})

    # A profile's id is its owner's account id, so one account has one profile for good.
    for label, forged in (("under somebody else's account", patient_account),
                          ('under a made-up id', str(uuid.uuid4()))):
        _, status, _ = create(clinician, 'Clinician', {'id': forged, 'displayName': 'TEMP TEST - IGNORE'})
        refused(f'clinician cannot create a profile {label}', status, 'Clinician', forged)
    profile = must_create(clinician, 'Clinician', {
        'id': clinician_account, 'displayName': 'TEMP TEST - IGNORE'})
    status, _ = call(clinician, 'PUT', f'{SERVICE_API}/Clinician/{profile}', {'id': patient_account})
    exists, _ = call(ADMIN_KEY, 'GET', f'{SERVICE_API}/Clinician/{patient_account}')
    check('clinician cannot hand their profile to another account', status >= 400 and exists == 404,
          f'HTTP {status}, then GET {exists}')

    document = {'accountId': clinician_account, 'type': 'degree', 'documentName': 'TEMP TEST'}
    # What a profile shows is found by accountId, which nobody can forge.
    hours = {'accountId': clinician_account, 'kind': 'weekly', 'startMinuteOfWeek': 540,
             'endMinuteOfWeek': 600, 'active': True}
    for model, value in (('Document', document), ('Availability', hours)):
        forged, status, _ = create(stranger, model, value)
        refused(f"stranger cannot add {model} records to somebody else's profile", status, model, forged)
    block = must_create(clinician, 'Availability', {**hours, 'utcHourKeys': '0-09'})
    denied('stranger', stranger, 'Availability', block, 'startMinuteOfWeek', 600)
    reaches('hours reach the profile for search', 'Clinician', profile, 'utcHours', '0-09')
    doc = must_create(clinician, 'Document', document)
    booking = {
        'accountId': clinician_account,
        'patientAccountId': patient_account, 'clinicianAccountId': clinician_account,
        'timeSlotId': str(uuid.uuid4()),
        'startAt': 1, 'endAt': 2, 'amount': 10000}
    # Users cannot create one, so this stands in for the createBooking cloud function.
    appointment = must_create(ADMIN_KEY, 'Appointment', booking)

    # Baseline: owners can edit their own profile, strangers cannot.
    allowed('clinician', clinician, 'Clinician', profile, 'bio', 'written by owner')
    denied('stranger', patient, 'Clinician', profile, 'bio', 'written by stranger')
    denied('stranger', patient, 'Document', doc, 'reviewStatus', 'approved')

    # Uploads are served from the app's own origin, so none may be able to run script.
    def upload(mime):
        return f'data:{mime};base64,PGI+VEVNUCBURVNUPC9iPg=='
    for mime in ('application/pdf', 'image/png', 'image/jpeg', 'image/webp'):
        _, status, res = create(clinician, 'Document', {**document, 'document': upload(mime)})
        check(f'a {mime} document is accepted', status == 201, f'HTTP {status} {res}')
    for mime in ('text/html', 'TEXT/HTML', 'text/html;charset=utf-8', 'image/svg+xml',
                 'application/xhtml+xml', 'text/xml', 'image/png,text/html', ''):
        forged, status, _ = create(clinician, 'Document', {**document, 'document': upload(mime)})
        refused(f'a {mime or "typeless"} document is refused', status, 'Document', forged)
    for mime, ok in (('image/png', True), ('image/jpeg', True), ('image/webp', True),
                     ('text/html', False), ('image/svg+xml', False), ('application/pdf', False)):
        status, _ = call(clinician, 'PUT', f'{SERVICE_API}/Clinician/{profile}', {'photo': upload(mime)})
        check(f'a {mime} photo is {"accepted" if ok else "refused"}',
              status == 200 if ok else status >= 400, f'HTTP {status}')
    # A refused update must not have replaced the last good photo, image/webp.
    check('a refused photo is not stored', stored('Clinician', profile, 'photo') == upload('image/webp'))

    # Review decisions belong to the admin group.
    denied('clinician', clinician, 'Document', doc, 'reviewStatus', 'approved')
    doc2, status, _ = create(clinician, 'Document', {**document, 'reviewStatus': 'approved'})
    check('clinician cannot create an approved Document',
          status == 403 or (status == 201 and stored('Document', doc2, 'reviewStatus') == 'pending'),
          f'HTTP {status}')

    # System-maintained fields.
    denied('clinician', clinician, 'Clinician', profile, 'emailVerified', True)
    denied('clinician', clinician, 'Clinician', profile, 'ratingAverage', 5)
    denied('clinician', clinician, 'Clinician', profile, 'ratingCount', 100)
    denied('clinician', clinician, 'Clinician', profile, 'payoutStatus', 'active')

    # Money.
    denied('patient', patient, 'Appointment', appointment, 'paymentStatus', 'paid')
    denied('patient', patient, 'Appointment', appointment, 'amount', 1)
    denied('clinician', clinician, 'Appointment', appointment, 'payoutStatus', 'scheduled')
    denied('clinician', clinician, 'Appointment', appointment, 'clinicianPayout', 999999)

    # Booking: only the createBooking cloud function may create one, which is what stops a
    # browser choosing the price or the parties. test-create-booking.mjs covers what the
    # function itself does with a hostile request.
    for label, who, value in (
            ('patient cannot create an appointment directly', patient, booking),
            ('patient cannot book at a false price', patient, {**booking, 'amount': 1}),
            ('patient cannot name themselves as the clinician', patient,
             {**booking, 'accountId': patient_account, 'clinicianAccountId': patient_account}),
            ('stranger cannot make up a booking for a patient', stranger,
             {**booking, 'accountId': stranger_account, 'clinicianAccountId': stranger_account}),
            ('clinician cannot make up a booking for a patient', clinician, booking)):
        forged, status, _ = create(who, 'Appointment', value)
        refused(label, status, 'Appointment', forged)
    for label, key in (('nobody', ''), ('a made-up token', 'a.b.c'), ('an API key', patient)):
        status, _ = call(key, 'POST', f'{FUNCTIONS_URL}/createBooking',
                         {'clinicianId': profile, 'startAt': 1})
        check(f'createBooking refuses {label}', status == 401, f'HTTP {status}')

    # A slot is what takes a time out of the calendar, so it too only comes from createBooking.
    taken = {'accountId': clinician_account, 'startAt': 1, 'endAt': 2,
             'status': 'booked', 'appointmentId': appointment}
    for label, who, owner in (('stranger', stranger, stranger_account),
                              ('patient', patient, f'{patient_account},{clinician_account}'),
                              ('clinician', clinician, clinician_account)):
        forged, status, _ = create(who, 'TimeSlot', {**taken, 'accountId': owner})
        refused(f'{label} cannot block a time in the calendar', status, 'TimeSlot', forged)
    slot = must_create(ADMIN_KEY, 'TimeSlot', taken)
    for label, key in (('patient', patient), ('clinician', clinician)):
        denied(label, key, 'TimeSlot', slot, 'status', 'open')
        denied(label, key, 'TimeSlot', slot, 'startAt', 99)
    for label, key in (('patient', patient), ('stranger', stranger)):
        status, _ = call(key, 'DELETE', f'{SERVICE_API}/TimeSlot/{slot}')
        check(f'{label} cannot release a time', status == 403 and
              stored('TimeSlot', slot, 'status') == 'booked', f'HTTP {status}')
    call(clinician, 'DELETE', f'{SERVICE_API}/TimeSlot/{slot}')
    status, _ = call(ADMIN_KEY, 'GET', f'{SERVICE_API}/TimeSlot/{slot}')
    check('clinician can release their own time, as declining does', status == 404, f'GET {status}')

    check('a booking starts as pending_clinician',
          stored('Appointment', appointment, 'status') == 'pending_clinician')
    denied('patient', patient, 'Appointment', appointment, 'status', 'confirmed')
    denied('patient', patient, 'Appointment', appointment, 'clinicianAccountId', patient_account)
    denied('patient', patient, 'Appointment', appointment, 'accountId', patient_account)
    denied('stranger', stranger, 'Appointment', appointment, 'status', 'confirmed')
    allowed('clinician', clinician, 'Appointment', appointment, 'status', 'confirmed')
    allowed('clinician', clinician, 'Appointment', appointment, 'inviteRespondedAt', 5)
    allowed('clinician', clinician, 'Appointment', appointment, 'declineReason', 'TEMP TEST')
    denied('clinician', clinician, 'Appointment', appointment, 'startAt', 99)
    denied('clinician', clinician, 'Appointment', appointment, 'accountId', patient_account)
    denied('clinician', clinician, 'Appointment', appointment, 'paymentStatus', 'paid')
    denied('reviewer', reviewer, 'Appointment', appointment, 'paymentStatus', 'paid')

    # Both dashboards can still read it, and nobody else can.
    for who, key, expected in (('patient', patient, 200), ('clinician', clinician, 200),
                               ('reviewer', reviewer, 403), ('stranger', stranger, 403)):
        status, _ = call(key, 'GET', f'{SERVICE_API}/Appointment/{appointment}')
        check(f'{who} {"can" if expected == 200 else "cannot"} read the appointment',
              status == expected, f'HTTP {status}')
    for who, key, view, account in (('patient', patient, 'patientView', patient_account),
                                    ('clinician', clinician, 'clinicianView', clinician_account)):
        url = (f'{SERVICE_API}/Appointment?view={view}&viewParams[accountId]={account}'
               '&viewParams[fromAt]=0&viewParams[toAt]=10&viewParams[query]=')
        status, res = call(key, 'GET', url)
        check(f'{who} can list their appointments', status == 200 and appointment in
              [x['id'] if isinstance(x, dict) else x for x in res['data']], f'HTTP {status} {res}')
        status, _ = call(stranger, 'GET', url)
        check(f'stranger cannot list the appointments of the {who}', status == 403, f'HTTP {status}')

    # Listing: a practitioner can neither write the decision nor forge the admin record.
    settings = {'listingStatus': 'suspended'}
    _, status, _ = create(clinician, 'ClinicianAdminSettings', {
        'id': profile, **settings, 'groupId': ADMIN_GROUP_ID})
    refused('clinician cannot create their own admin settings', status,
            'ClinicianAdminSettings', profile)
    own_group, status, _ = create(clinician, 'Group', {
        'name': 'TEMP TEST', 'accountId': clinician_account})
    check('clinician can create a group of their own (needed for the next check)',
          status == 201, f'HTTP {status}')
    _, status, _ = create(clinician, 'ClinicianAdminSettings', {
        'id': profile, **settings, 'groupId': own_group})
    refused('clinician cannot create admin settings under their own group', status,
            'ClinicianAdminSettings', profile)
    denied('clinician', clinician, 'Clinician', profile, 'listingNote', 'written by owner')
    profile2, status, _ = create(stranger, 'Clinician', {
        'id': stranger_account, 'displayName': 'TEMP TEST - IGNORE',
        'listingStatus': 'pending_review'})
    check('clinician cannot choose a listingStatus when creating a profile',
          status == 403 or (status == 201 and stored('Clinician', profile2, 'listingStatus') == 'draft'),
          f'HTTP {status}')

    # A reviewer can do all of it, and the decision reaches the profile.
    must_create(reviewer, 'ClinicianAdminSettings', {
        'id': profile, **settings, 'groupId': ADMIN_GROUP_ID, 'listingNote': 'first note'})
    reaches("reviewer's listingStatus reaches the profile", 'Clinician', profile,
            'listingStatus', 'suspended')
    reaches("reviewer's listingNote reaches the profile", 'Clinician', profile,
            'listingNote', 'first note')
    allowed('reviewer', reviewer, 'ClinicianAdminSettings', profile, 'listingStatus', 'pending_review')
    reaches('a changed decision reaches the profile', 'Clinician', profile,
            'listingStatus', 'pending_review')
    denied('clinician', clinician, 'ClinicianAdminSettings', profile, 'listingStatus', 'listed')
    status, _ = call(clinician, 'GET', f'{SERVICE_API}/ClinicianAdminSettings/{profile}')
    check('clinician cannot read admin settings', status == 403, f'HTTP {status}')
    view = (f'{SERVICE_API}/ClinicianAdminSettings?view=clinicianView'
            f'&viewParams[id]={profile}&viewParams[groupId]={ADMIN_GROUP_ID}')
    status, res = call(reviewer, 'GET', view)
    check('reviewer can look settings up by clinician (admin page)',
          status == 200 and len(res['data']) == 1, f'HTTP {status} {res}')
    allowed('reviewer', reviewer, 'Document', doc, 'reviewStatus', 'approved')

    # Practitioners keep control of the rest.
    allowed('clinician', clinician, 'Clinician', profile, 'priceAmount', 12000)
    denied('clinician', clinician, 'Document', doc, 'documentName', 'changed after approval')
    call(clinician, 'DELETE', f'{SERVICE_API}/Document/{doc}')
    status, _ = call(ADMIN_KEY, 'GET', f'{SERVICE_API}/Document/{doc}')
    check('clinician can delete their own Document', status == 404, f'GET {status}')

    # Last, so that if it succeeds the profile is deleted straight away.
    denied('clinician', clinician, 'Clinician', profile, 'listingStatus', 'listed')


def cleanup():
    urls = [f'{SERVICE_API}/{model}/{i}' for model, i in records]
    urls += [f'{ADMIN_API}/APICredential/{i}' for i in credentials]
    for url in urls:
        try:
            status, _ = call(ADMIN_KEY, 'DELETE', url)
            # A refused create leaves nothing to delete, which is fine too.
            gone = status == 200 or call(ADMIN_KEY, 'GET', url)[0] == 404
        except OSError as e:
            status, gone = e, False
        if not gone:
            check(f'cleaned up {url}', False, f'{status}; delete it by hand')


try:
    run()
finally:
    cleanup()

print(f'\n{failures} check(s) failed.' if failures else '\nAll checks passed.')
sys.exit(1 if failures else 0)
