#!/usr/bin/env python3
"""Check that users cannot approve, list or pay themselves.

Creates three temporary API credentials with no admin rights (a clinician, a patient
and a reviewer), acts as each of them against the deployed service, and asserts what
they may and may not change. The reviewer is added to the real admin group for the
length of the run. Only touches records it creates, and deletes them and the
credentials afterwards. If Clinician.listingStatus is ever writable by its owner
again, the temporary profile is publicly listed for a moment.

    ./test-access-control.py      # exits 1 if any check fails
"""
import hashlib, json, os, secrets, sys, time, urllib.error, urllib.request, uuid

ROOT = os.path.dirname(os.path.abspath(__file__))


def read(name):
    with open(os.path.join(ROOT, name)) as f:
        return f.read().strip()


ADMIN_KEY = read('.saasufy-api-key')
ADMIN_API = 'https://saasufy.com/api'
ADMIN_GROUP_ID = '620af869-cb09-4a20-bcf4-ed10510b3367'   # see create-schema.py
SERVICE_API = (read('.saasufy-service-url').replace('wss://', 'https://')
               .rstrip('/').removesuffix('/socketcluster') + '/api')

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
    must_create(ADMIN_KEY, 'GroupMembership', {
        'groupId': ADMIN_GROUP_ID, 'accountId': reviewer_account})

    profile = must_create(clinician, 'Clinician', {
        'accountId': clinician_account, 'displayName': 'TEMP TEST - IGNORE'})
    document = {'accountId': clinician_account, 'clinicianId': profile,
                'type': 'degree', 'documentName': 'TEMP TEST'}
    doc = must_create(clinician, 'Document', document)
    appointment = must_create(patient, 'Appointment', {
        'accountId': f'{patient_account},{clinician_account}',
        'patientAccountId': patient_account, 'clinicianAccountId': clinician_account,
        'clinicianId': profile, 'timeSlotId': str(uuid.uuid4()),
        'startAt': 1, 'endAt': 2, 'status': 'pending_clinician'})

    # Baseline: owners can edit their own profile, strangers cannot.
    allowed('clinician', clinician, 'Clinician', profile, 'bio', 'written by owner')
    denied('stranger', patient, 'Clinician', profile, 'bio', 'written by stranger')
    denied('stranger', patient, 'Document', doc, 'reviewStatus', 'approved')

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

    # Listing: a practitioner can neither write the decision nor forge the admin record.
    settings = {'clinicianId': profile, 'listingStatus': 'suspended'}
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
    profile2, status, _ = create(clinician, 'Clinician', {
        'accountId': clinician_account, 'displayName': 'TEMP TEST - IGNORE',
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
            f'&viewParams[clinicianId]={profile}&viewParams[groupId]={ADMIN_GROUP_ID}')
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
