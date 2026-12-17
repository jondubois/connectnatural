#!/usr/bin/env python3
"""Create the ConnectNatural schema in Saasufy. Idempotent: re-running updates in place."""
import json, urllib.request, urllib.parse, sys, os

ROOT = os.path.dirname(os.path.abspath(__file__))
KEY = open(os.path.join(ROOT, '.saasufy-api-key')).read().strip()
BASE = 'https://saasufy.com/api'

def call(method, path, body=None):
    url = f'{BASE}/{path}'
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header('Authorization', f'Bearer {KEY}')
    if data: req.add_header('Content-Type', 'application/json')
    try:
        with urllib.request.urlopen(req) as r:
            raw = r.read().decode().strip()
            if not raw: return {}
            try: return json.loads(raw)
            except json.JSONDecodeError: return raw
    except urllib.error.HTTPError as e:
        body_txt = e.read().decode()
        raise RuntimeError(f'{method} {path} -> {e.code}: {body_txt}') from None

def q(path, params):
    return f'{path}?{urllib.parse.urlencode(params)}'

# ---- caches of existing objects -------------------------------------------
def existing_models():
    out, off = {}, 0
    while True:
        r = call('GET', q('Model', {'view': 'accountAlphabeticalView',
                                    'offset': off, 'pageSize': 100}))
        d = r.get('data', [])
        for mid in d:
            m = call('GET', f'Model/{mid}') if isinstance(mid, str) else mid
            out[m['name']] = m['id']
        if r.get('isLastPage') or not d: break
        off += len(d)
    return out

def existing_children(kind, model_id):
    out, off = {}, 0
    while True:
        r = call('GET', q(kind, {'view': 'accountModelAlphabeticalView',
                                 'viewParams[modelId]': model_id,
                                 'offset': off, 'pageSize': 100}))
        d = r.get('data', [])
        for cid in d:
            c = call('GET', f'{kind}/{cid}') if isinstance(cid, str) else cid
            out[c['name']] = c['id']
        if r.get('isLastPage') or not d: break
        off += len(d)
    return out

MODELS = existing_models()

def model(name, position, **access):
    if name in MODELS:
        mid = MODELS[name]
        if access: call('PUT', f'Model/{mid}', access)
        print(f'  = Model {name}')
    else:
        body = {'name': name, 'position': position}
        body.update(access)
        r = call('POST', 'Model', body)
        mid = r['id'] if isinstance(r, dict) else r
        MODELS[name] = mid
        print(f'  + Model {name}')
    return mid

def fields(model_id, model_name, specs):
    have = existing_children('ModelField', model_id)
    for i, spec in enumerate(specs, start=1):
        spec = dict(spec); nm = spec.pop('name'); ty = spec.pop('type')
        if nm in have:
            call('PUT', f'ModelField/{have[nm]}', spec)
        else:
            body = {'modelId': model_id, 'name': nm, 'type': ty, 'position': i}
            body.update(spec)
            call('POST', 'ModelField', body)
    print(f'    fields: {len(specs)}')

def indexes(model_id, specs):
    have = existing_children('ModelIndex', model_id)
    for spec in specs:
        spec = dict(spec); nm = spec.pop('name')
        if nm in have:
            call('PUT', f'ModelIndex/{have[nm]}', spec)
        else:
            call('POST', 'ModelIndex', {'modelId': model_id, 'name': nm, **spec})
    print(f'    indexes: {len(specs)}')

def views(model_id, specs):
    have = existing_children('ModelView', model_id)
    for spec in specs:
        spec = dict(spec); nm = spec.pop('name')
        if nm in have:
            call('PUT', f'ModelView/{have[nm]}', spec)
        else:
            call('POST', 'ModelView', {'modelId': model_id, 'name': nm, **spec})
    print(f'    views: {len(specs)}')

def field_access(model_id, mapping):
    have = existing_children('ModelField', model_id)
    for nm, acc in mapping.items():
        if nm in have:
            call('PUT', f'ModelField/{have[nm]}', acc)
    print(f'    field-access: {len(mapping)}')

def _page(kind, params):
    out, off = [], 0
    while True:
        r = call('GET', q(kind, {**params, 'offset': off, 'pageSize': 100}))
        d = r.get('data', [])
        out += [call('GET', f'{kind}/{i}') if isinstance(i, str) else i for i in d]
        if r.get('isLastPage') or not d: break
        off += len(d)
    return out

def aggregation(name, target_model_id, source_model_id, **opts):
    have = {a['aggregationName']: a['id'] for a in _page(
        'Aggregation', {'view': 'accountModelAlphabeticalView',
                        'viewParams[modelId]': target_model_id})}
    if name in have:
        aid = have[name]
        # aggregationName, modelId and sourceModelId are frozen after creation.
        call('PUT', f'Aggregation/{aid}', opts)
        print(f'  = Aggregation {name}')
    else:
        r = call('POST', 'Aggregation', {'aggregationName': name,
                                         'modelId': target_model_id,
                                         'sourceModelId': source_model_id, **opts})
        aid = r['id'] if isinstance(r, dict) else r
        print(f'  + Aggregation {name}')
    return aid

def agg_rules(agg_id, kind, key_fields, specs):
    have = {tuple(r.get(k) for k in key_fields): r['id'] for r in _page(
        kind, {'view': 'accountAggregationView', 'viewParams[aggregationId]': agg_id})}
    for spec in specs:
        key = tuple(spec.get(k) for k in key_fields)
        rest = {k: v for k, v in spec.items() if k not in key_fields}
        if key in have:
            if rest: call('PUT', f'{kind}/{have[key]}', rest)
        else:
            call('POST', kind, {'aggregationId': agg_id, **spec})
    # A rule left over from an earlier grouping would go on splitting the groups.
    for key in set(have) - {tuple(s.get(k) for k in key_fields) for s in specs}:
        call('DELETE', f'{kind}/{have[key]}')
    print(f'    {kind}: {len(specs)}')

def drop_children(kind, model_id, names):
    have = existing_children(kind, model_id)
    for n in names:
        if n in have: call('DELETE', f'{kind}/{have[n]}')

def drop_fields(model_id, names):
    have = existing_children('ModelField', model_id)
    gone = [n for n in names if n in have]
    for n in gone: call('DELETE', f'ModelField/{have[n]}')
    print(f'    fields dropped: {len(gone)}')

def drop_aggregations(target_model_id, names):
    have = {a['aggregationName']: a['id'] for a in _page(
        'Aggregation', {'view': 'accountModelAlphabeticalView',
                        'viewParams[modelId]': target_model_id})}
    gone = [n for n in names if n in have]
    for n in gone: call('DELETE', f'Aggregation/{have[n]}')
    print(f'  - Aggregations dropped: {len(gone)}')

def rebuild(agg_id):
    import time
    call('PUT', f'Aggregation/{agg_id}', {'rebuildRequestedAt': int(time.time() * 1000)})

S, N, B = 'string', 'number', 'boolean'
ADMIN_GROUP_ID = '620af869-cb09-4a20-bcf4-ed10510b3367'   # the 'admin' Group record; see README
# An upload is served from the app's own origin under the type it declares, so a file which
# can run script (HTML, SVG, XML) could read a visitor's login token. List what is allowed
# rather than what is not. Lying about the type is harmless: it is served with nosniff.
IMAGE_UPLOAD = '^data:image/(png|jpeg|webp);base64,'
DOCUMENT_UPLOAD = '^data:(application/pdf|image/png|image/jpeg|image/webp);base64,'
OWNER = {'accessTokenAuthField': 'accountId', 'accessModelAuthField': 'accountId'}

print('== Account (Saasufy auth table) ==')
# The Account table is created and populated by Saasufy's auth layer on every
# successful login — clients can never create records in it. Declaring the Model,
# its fields and its indexes only *exposes* the existing table to this service and
# to frontend components. Saasufy applies safer defaults because of the name:
# accessModelAuthField="id" (there is no accountId field — ownership is the record's
# own id) and accessRead="restrict". Do not override those, and do not put
# constraints on the standard fields: the service validates them already and a
# stricter constraint (e.g. required on email) can break logins.
m = model('Account', -1)
fields(m, 'Account', [
    {'name': 'id', 'type': S},
    {'name': 'username', 'type': S},
    {'name': 'email', 'type': S},
    {'name': 'authSource', 'type': S},
    {'name': 'lastWalletBalance', 'type': N},
    {'name': 'lastIpAddress', 'type': S},
    {'name': 'isDeactivated', 'type': B},
    {'name': 'createdAt', 'type': N},
    {'name': 'updatedAt', 'type': N},
])
indexes(m, [{'name': 'username', 'fields': 'username'},
            {'name': 'email', 'fields': 'email'}])

print('== Category ==')
# Drives the /browse dropdown. Each row pairs the label a patient sees with the
# phase-2 filter query it applies to searchView, so adding a category is a data
# change rather than a code change. Seeded by seed-categories.py.
m = model('Category', 10, accessCreate='block', accessRead='allow',
          accessUpdate='block', accessDelete='block')
fields(m, 'Category', [
    {'name': 'label', 'type': S, 'max': 100},
    {'name': 'query', 'type': S, 'max': 300},
    # The bare value the query matches on. Carried separately so a consumer does
    # not have to parse it back out of the query fragment.
    {'name': 'slug', 'type': S, 'max': 100},
    {'name': 'kind', 'type': S, 'enum': 'region,specialisation,ailment'},
    {'name': 'position', 'type': N, 'integer': True},
    # 1 = where the practitioner is, 2 = what they treat. Each level drives its
    # own select; the two fragments are combined with ~AND~ in the frontend.
    {'name': 'level', 'type': N, 'integer': True},
])
views(m, [
    {'name': 'orderedView', 'paramFields': '', 'primaryFields': '',
     'transformOrderByField': 'position'},
    {'name': 'levelView', 'paramFields': 'level', 'primaryFields': 'level',
     'transformIndex': 'level', 'transformIndexOperation': 'equals',
     'transformIndexOperationInputA': '$paramFields.level',
     'transformOrderByField': 'position'},
    {'name': 'kindView', 'paramFields': 'kind', 'primaryFields': 'kind',
     'transformIndex': 'kind', 'transformIndexOperation': 'equals',
     'transformIndexOperationInputA': '$paramFields.kind',
     'transformOrderByField': 'position'},
])

print('== Clinician ==')
# An action-specific auth pair is an ALTERNATIVE to the general pair, not a
# replacement: for a given action access is granted if either matches. So read and
# update succeed when the token's accountId matches the record owner OR the token's
# groupMemberships contains the record's groupId. Practitioners keep editing their
# own profile; admin-group members can edit any profile and can see the fields that
# are field-level `restrict` (contactEmail, payout details), because field-level
# restrict reuses the same check.
#
# A Clinician's id IS its owner's account id, which is what accessModelAuthField='id'
# enforces: nobody can create one under another id, have two, or hand one over. Everything
# a practitioner owns is therefore found by its accountId, the field Saasufy checks, and
# needs no second field naming the profile for somebody to forge.
# For the same reason a field here cannot be writable
# by admins only: what reviewers decide lives in ClinicianAdminSettings instead.
m = model('Clinician', 2, accessCreate='restrict', accessRead='allow',
          accessUpdate='restrict', accessDelete='block',
          accessReadTokenAuthField='groupMemberships', accessReadModelAuthField='groupId',
          accessUpdateTokenAuthField='groupMemberships', accessUpdateModelAuthField='groupId',
          accessTokenAuthField='accountId', accessModelAuthField='id')
fields(m, 'Clinician', [
    {'name': 'id', 'type': S},
    {'name': 'displayName', 'type': S, 'max': 120},
    {'name': 'professionalTitle', 'type': S, 'max': 120},
    {'name': 'bio', 'type': S, 'max': 5000},
    # max on a string field is a maximum length, so this caps the stored base64
    # data URI at ~150 KB of image. Saasufy rejects anything larger on write.
    {'name': 'photo', 'type': S, 'blob': True, 'max': 200000,
     'regex': IMAGE_UPLOAD},
    {'name': 'topics', 'type': S, 'multi': True, 'maxCardinality': 8, 'max': 500},
    {'name': 'country', 'type': S, 'max': 2, 'lowercase': True},
    {'name': 'region', 'type': S, 'max': 60, 'lowercase': True},
    {'name': 'city', 'type': S, 'max': 120},
    {'name': 'timezone', 'type': S, 'max': 60},
    {'name': 'languages', 'type': S, 'multi': True, 'maxCardinality': 10, 'max': 500},
    {'name': 'consultationMinutes', 'type': N, 'integer': True, 'min': 15, 'max': 180},
    {'name': 'priceAmount', 'type': N, 'integer': True, 'min': 0},
    {'name': 'priceCurrency', 'type': S, 'max': 3, 'uppercase': True, 'defaultValue': 'AUD'},
    {'name': 'listingStatus', 'type': S, 'enum': 'draft,pending_review,listed,suspended',
     'defaultValue': 'draft'},
    {'name': 'listingNote', 'type': S, 'max': 2000, 'allowNull': True},
    {'name': 'contactEmail', 'type': S, 'email': True, 'max': 254},
    {'name': 'pinRecipientToken', 'type': S, 'max': 200},
    {'name': 'payoutAccountLast4', 'type': S, 'max': 4},
    {'name': 'payoutStatus', 'type': S, 'enum': 'none,pending,active,restricted',
     'defaultValue': 'none'},
    {'name': 'emailVerified', 'type': B, 'defaultValue': 'false'},
    {'name': 'ratingAverage', 'type': N, 'defaultValue': '0'},
    {'name': 'ratingCount', 'type': N, 'integer': True, 'defaultValue': '0'},
    # Every UTC day-hour this practitioner works, as comma-joined 'D-HH' keys.
    # 168 possible keys at 5 bytes each.
    {'name': 'utcHours', 'type': S, 'max': 1000},
    {'name': 'availabilityCount', 'type': N, 'integer': True},
    {'name': 'groupId', 'type': S, 'defaultValue': ADMIN_GROUP_ID,
     'accessCreate': 'block', 'accessUpdate': 'block'},
])
drop_fields(m, ['availableDays', 'morningDays', 'afternoonDays', 'eveningDays',
                'earliestStartMinute', 'latestEndMinute', 'accountId'])
indexes(m, [
    {'name': 'listingStatus', 'fields': 'listingStatus'},
])
# Search is keyed on listingStatus itself. Flipping that one field puts a
# practitioner into or out of the view immediately, with nothing derived to keep
# in sync. Region/topic/price filtering happens in the second-phase query over
# ordinary fields.
views(m, [
    {'name': 'searchView', 'paramFields': 'listingStatus,query,sortBy',
     'primaryFields': 'listingStatus',
     'transformIndex': 'listingStatus', 'transformIndexOperation': 'equals',
     'transformIndexOperationInputA': '$paramFields.listingStatus',
     'transformFilterType': 'advanced', 'transformFilterQuery': '$paramFields.query',
     'transformOrderByField': '$paramFields.sortBy', 'maxOffset': 500,
     'affectingFields': 'displayName,region,country,topics,priceAmount,listingStatus,'
                        'utcHours'},
    # At most one record. A view rather than a read by id, so that a page showing that
    # there is no profile yet notices when it is created.
    {'name': 'accountView', 'paramFields': 'id', 'primaryFields': 'id',
     'transformIndex': 'id', 'transformIndexOperation': 'equals',
     'transformIndexOperationInputA': '$paramFields.id'},
    # The admin review panel. searchView cannot serve this: its ordering is a param
    # but its direction is not, and flipping it would reverse patient search too.
    {'name': 'reviewQueueView', 'paramFields': 'listingStatus', 'primaryFields': 'listingStatus',
     'transformIndex': 'listingStatus', 'transformIndexOperation': 'equals',
     'transformIndexOperationInputA': '$paramFields.listingStatus',
     'transformOrderByField': 'updatedAt', 'transformOrderByDesc': True,
     # listingNote is edited in place on that page; re-emitting the view on each
     # keystroke would reorder the list under the cursor and drop focus.
     'affectingFields': 'displayName,professionalTitle,city,region,contactEmail'},
])
field_access(m, {
    'contactEmail':       {'accessRead': 'restrict', 'accessUpdate': 'restrict'},
    # A rejection reason is for the practitioner and the admin group, not the public;
    # the rest of the record is world-readable.
    # Both are copied here from ClinicianAdminSettings by the listingDecision aggregation.
    'listingNote':        {'accessRead': 'restrict', 'accessCreate': 'block',
                           'accessUpdate': 'block', 'accessDelete': 'block'},
    'listingStatus':      {'accessCreate': 'block', 'accessUpdate': 'block',
                           'accessDelete': 'block'},
    'pinRecipientToken':  {'accessRead': 'restrict'},
    'payoutAccountLast4': {'accessRead': 'restrict'},
    'payoutStatus':       {'accessRead': 'restrict', 'accessCreate': 'block',
                           'accessUpdate': 'block'},
    # System-maintained: never written by a client.
    **{f: {'accessCreate': 'block', 'accessUpdate': 'block'} for f in (
        'utcHours', 'availabilityCount', 'emailVerified', 'ratingAverage', 'ratingCount')},
})

print('== Group / GroupMembership ==')
# Built-in models. Their schema is auto-extended on deploy; the access settings
# below are the ones the control panel applies. Only a group's owner may add
# members to it (enforced by the service, not by these flags).
m = model('Group', -2, accessTokenAuthField='accountId', accessModelAuthField='accountId',
          accessCreate='restrict', accessRead='allow',
          accessUpdate='restrict', accessDelete='restrict')
fields(m, 'Group', [
    {'name': 'name', 'type': S},
    {'name': 'accountId', 'type': S},
    {'name': 'isDeactivated', 'type': B},
])
m = model('GroupMembership', -3, accessTokenAuthField='groupOwnerships',
          accessModelAuthField='groupId', accessCreate='restrict', accessRead='allow',
          accessUpdate='restrict', accessDelete='restrict')
fields(m, 'GroupMembership', [
    {'name': 'groupId', 'type': S},
    {'name': 'accountId', 'type': S},
])

print('== ClinicianAdminSettings ==')
# What the admin group controls about a Clinician. One record per practitioner, whose
# id IS the Clinician id, so there can never be two conflicting decisions; the
# listingDecision aggregation at the end of this file copies it onto the Clinician.
#
# groupId is an enum of the one admin group on purpose. Any user may create a Group of
# their own, and without this could create a record under it and approve themselves.
m = model('ClinicianAdminSettings', 12, accessCreate='restrict', accessRead='restrict',
          accessUpdate='restrict', accessDelete='block',
          accessTokenAuthField='groupMemberships', accessModelAuthField='groupId')
fields(m, 'ClinicianAdminSettings', [
    {'name': 'id', 'type': S},
    {'name': 'groupId', 'type': S, 'required': True, 'enum': ADMIN_GROUP_ID},
    {'name': 'listingStatus', 'type': S, 'required': True,
     'enum': 'draft,pending_review,listed,suspended'},
    {'name': 'listingNote', 'type': S, 'max': 2000, 'allowNull': True},
])
views(m, [
    # groupId is a param because a view over a `restrict` model is only readable if one
    # of its params matches the model auth field.
    {'name': 'clinicianView', 'paramFields': 'id,groupId',
     'primaryFields': 'id,groupId',
     'transformIndex': 'id', 'transformIndexOperation': 'equals',
     'transformIndexOperationInputA': '$paramFields.id',
     'transformFilterType': 'basic', 'transformFilterField': 'groupId',
     'transformFilterOperation': '=', 'transformFilterOperationInput': '$paramFields.groupId'},
])
drop_children('ModelIndex', m, ['clinicianId'])
drop_fields(m, ['clinicianId'])

print('== Document ==')
# Only the admin group may update a document: the general auth pair is the group, and
# it is an action-specific pair which lets the owning practitioner create and delete.
# Replacing a file therefore means deleting it and submitting again, as pending. groupId carries the
# admin group id via defaultValue and is create/update-blocked for clients, so a
# practitioner cannot repoint it at a group they own and approve themselves.
# Replaced the Credential model; do not reintroduce a Credential block here, a run
# of this script would recreate the deleted model.
m = model('Document', 3, accessCreate='restrict', accessRead='allow',
          accessUpdate='restrict', accessDelete='restrict',
          accessReadTokenAuthField='groupMemberships', accessReadModelAuthField='groupId',
          accessUpdateTokenAuthField='groupMemberships', accessUpdateModelAuthField='groupId',
          accessCreateTokenAuthField='accountId', accessCreateModelAuthField='accountId',
          accessDeleteTokenAuthField='accountId', accessDeleteModelAuthField='accountId',
          accessTokenAuthField='groupMemberships', accessModelAuthField='groupId')
fields(m, 'Document', [
    {'name': 'accountId', 'type': S, 'required': True, 'max': 36},   # also the Clinician's id
    {'name': 'type', 'type': S, 'enum': 'degree,diploma,certification,registration,licence,insurance'},
    {'name': 'institution', 'type': S, 'max': 200},
    {'name': 'documentName', 'type': S, 'max': 200},
    {'name': 'yearAwarded', 'type': N, 'integer': True, 'min': 1900, 'max': 2100},
    {'name': 'registrationNumber', 'type': S, 'max': 100},
    # Base64 length, so roughly a 3.7 MB file.
    {'name': 'document', 'type': S, 'blob': True, 'max': 5000000,
     'regex': DOCUMENT_UPLOAD},
    {'name': 'reviewStatus', 'type': S, 'enum': 'pending,approved,rejected',
     'defaultValue': 'pending'},
    {'name': 'reviewNote', 'type': S, 'max': 2000},
    {'name': 'reviewedAt', 'type': N},
    {'name': 'groupId', 'type': S, 'defaultValue': ADMIN_GROUP_ID,
     'accessCreate': 'block', 'accessUpdate': 'block'},
])
indexes(m, [{'name': 'accountId', 'fields': 'accountId'}])
views(m, [
    # The public profile. accountView below is the owner's own list.
    {'name': 'clinicianView', 'paramFields': 'accountId', 'primaryFields': 'accountId',
     'transformIndex': 'accountId', 'transformIndexOperation': 'equals',
     'transformIndexOperationInputA': '$paramFields.accountId',
     'transformOrderByField': 'yearAwarded', 'transformOrderByDesc': True},
    {'name': 'accountView', 'paramFields': 'accountId', 'primaryFields': 'accountId',
     'transformIndex': 'accountId', 'transformIndexOperation': 'equals',
     'transformIndexOperationInputA': '$paramFields.accountId',
     'transformOrderByField': 'createdAt', 'transformOrderByDesc': True,
     'affectingFields': 'reviewStatus,reviewNote'},
    {'name': 'reviewQueueView', 'paramFields': 'reviewStatus', 'primaryFields': 'reviewStatus',
     'transformIndex': 'reviewStatus', 'transformIndexOperation': 'equals',
     'transformIndexOperationInputA': '$paramFields.reviewStatus',
     'transformOrderByField': 'createdAt'},
])
drop_children('ModelIndex', m, ['clinicianId'])
drop_fields(m, ['clinicianId'])
field_access(m, {
    # Documents are world-readable by design: the app only surfaces a link once a
    # document is approved, but the URL is derivable from the record id, which
    # Document.accessRead='allow' already exposes. Do not put anything in here
    # that must stay private.
    'document':           {'accessRead': 'allow'},
    'registrationNumber': {'accessRead': 'restrict'},   # admin group only
    # Blocked on create so every document starts as pending.
    'reviewNote':         {'accessRead': 'allow', 'accessCreate': 'block'},   # addressed to the practitioner
    'reviewStatus':       {'accessRead': 'allow', 'accessCreate': 'block'},
    'reviewedAt':         {'accessCreate': 'block'},
})

print('== Availability ==')
# accessRead is 'allow': the /book calendar is drawn from these blocks in the
# patient's browser, and a patient has no account at that point. Nothing here is
# private — it is the same "when I work" the calendar then renders. Search still
# goes through the utcHours rollup on Clinician, which a view *can* reach.
m = model('Availability', 4, accessCreate='restrict', accessRead='allow',
          accessUpdate='restrict', accessDelete='restrict', **OWNER)
fields(m, 'Availability', [
    {'name': 'accountId', 'type': S, 'required': True, 'max': 36},   # also the Clinician's id
    {'name': 'kind', 'type': S, 'enum': 'weekly,dayOff,extra', 'required': True},
    # weekly: minutes from local Sunday 00:00, end exclusive. One axis rather than
    # (dayOfWeek, minuteOfDay) so a block may run past local midnight into the next day.
    # A Saturday-night block runs past the end of the week, hence the wider end bound;
    # every consumer takes it modulo 10080.
    {'name': 'startMinuteOfWeek', 'type': N, 'integer': True, 'min': 0, 'max': 10079},
    {'name': 'endMinuteOfWeek', 'type': N, 'integer': True, 'min': 1, 'max': 11519},
    # The UTC day-hours the block covers, at every offset its timezone uses across the
    # year — so a DST zone reads one hour wide and never misses a match. Written by the
    # clinician's own browser, which is where the IANA database is. See README.
    {'name': 'utcHourKeys', 'type': S, 'max': 1000},
    # dayOff / extra: a concrete local date plus minutes from local midnight on it.
    {'name': 'date', 'type': N},
    {'name': 'startMinuteOfDay', 'type': N, 'integer': True, 'min': 0, 'max': 1440},
    {'name': 'endMinuteOfDay', 'type': N, 'integer': True, 'min': 0, 'max': 1440},
    {'name': 'effectiveFrom', 'type': N},
    {'name': 'effectiveUntil', 'type': N},
    {'name': 'active', 'type': B, 'defaultValue': 'true'},
])
drop_fields(m, ['dayOfWeek', 'startMinute', 'endMinute'])
indexes(m, [{'name': 'accountId', 'fields': 'accountId'}])
views(m, [
    {'name': 'accountView', 'paramFields': 'accountId', 'primaryFields': 'accountId',
     'transformIndex': 'accountId', 'transformIndexOperation': 'equals',
     'transformIndexOperationInputA': '$paramFields.accountId',
     'transformOrderByField': 'startMinuteOfWeek',
     'affectingFields': 'kind,startMinuteOfWeek,endMinuteOfWeek,startMinuteOfDay,endMinuteOfDay'},
])
drop_children('ModelView', m, ['clinicianView'])
drop_children('ModelIndex', m, ['clinicianId'])
drop_fields(m, ['clinicianId'])

print('== TimeSlot ==')
# A time which has been taken. Only the createBooking cloud function creates one, so that
# nobody can block a practitioner's calendar without a booking behind it. The clinician owns
# it and may delete it, which is how declining makes the time bookable again. The patient is
# deliberately not on it, because anyone can read a slot.
#
# There is no unique index on (accountId, startAt) and there does not need to be:
# the id is derived from that pair as a UUIDv5, so the primary key is the constraint.
# accountIdStartAt below is for range scans, not for uniqueness.
m = model('TimeSlot', 5, accessCreate='block', accessRead='allow',
          accessUpdate='block', accessDelete='restrict',
          accessEnableMultipleOwners=False, **OWNER)
fields(m, 'TimeSlot', [
    {'name': 'accountId', 'type': S, 'required': True, 'max': 36},   # the clinician's
    {'name': 'startAt', 'type': N, 'required': True},
    {'name': 'endAt', 'type': N, 'required': True},
    {'name': 'status', 'type': S, 'enum': 'open,held,booked,expired,cancelled',
     'defaultValue': 'open'},
    {'name': 'holdExpiresAt', 'type': N, 'defaultValue': '0'},
    {'name': 'appointmentId', 'type': S, 'max': 36},
    {'name': 'priceAmount', 'type': N, 'integer': True, 'min': 0},
    {'name': 'consultationMinutes', 'type': N, 'integer': True},
])
indexes(m, [
    {'name': 'accountIdStartAt', 'fields': 'accountId,startAt'},
    {'name': 'appointmentId', 'fields': 'appointmentId'},
])
views(m, [
    {'name': 'clinicianRangeView', 'paramFields': 'accountId,fromAt,toAt,query',
     'primaryFields': 'accountId',
     'transformIndex': 'accountIdStartAt', 'transformIndexOperation': 'between',
     'transformIndexOperationInputA': '$paramFields.accountId,$paramFields.fromAt',
     'transformIndexOperationInputB': '$paramFields.accountId,$paramFields.toAt',
     'transformFilterType': 'advanced', 'transformFilterQuery': '$paramFields.query',
     'transformOrderByField': 'startAt', 'affectingFields': 'status'},
    {'name': 'appointmentView', 'paramFields': 'appointmentId', 'primaryFields': 'appointmentId',
     'transformIndex': 'appointmentId', 'transformIndexOperation': 'equals',
     'transformIndexOperationInputA': '$paramFields.appointmentId'},
])
drop_children('ModelIndex', m, ['clinicianIdStartAt'])
drop_fields(m, ['clinicianId'])

print('== Appointment ==')
# Nobody creates one directly: the createBooking cloud function does, so that the patient,
# the clinician and the price are the server's word and not the browser's.
#
# The clinician owns it (accountId), so the patient cannot change a booking once made; they
# read it through the read-specific pair on patientAccountId. The general pair has to be a
# party because it is the only one a view honours, and it applies to every action.
m = model('Appointment', 6, accessCreate='block', accessRead='restrict',
          accessUpdate='restrict', accessDelete='block',
          accessEnableMultipleOwners=False, accessEnableMultipleReaders=False, **OWNER,
          accessReadTokenAuthField='accountId', accessReadModelAuthField='patientAccountId',
          accessUpdateTokenAuthField='accountId', accessUpdateModelAuthField='accountId')
fields(m, 'Appointment', [
    {'name': 'accountId', 'type': S, 'required': True, 'max': 36},   # the clinician's
    {'name': 'patientAccountId', 'type': S, 'required': True, 'max': 36},
    {'name': 'clinicianAccountId', 'type': S, 'required': True, 'max': 36},
    # Denormalised from Patient, which the clinician cannot read: the invitation and
    # the clinician's dashboard both name the patient.
    {'name': 'patientName', 'type': S, 'max': 120},
    {'name': 'patientTimezone', 'type': S, 'max': 60},
    {'name': 'timeSlotId', 'type': S, 'required': True, 'max': 36},
    {'name': 'startAt', 'type': N, 'required': True},
    {'name': 'endAt', 'type': N, 'required': True},
    {'name': 'status', 'type': S,
     'enum': ('pending_payment,pending_clinician,confirmed,declined,expired,'
              'cancelled_patient,cancelled_clinician,completed,no_show_patient,'
              'no_show_clinician,disputed'),
     # Clients cannot set it on create, so this is where every booking starts.
     'defaultValue': 'pending_clinician'},
    {'name': 'intakeReason', 'type': S, 'max': 500},
    {'name': 'intakeNotes', 'type': S, 'max': 4000},
    {'name': 'amount', 'type': N, 'integer': True, 'min': 0},
    {'name': 'platformFee', 'type': N, 'integer': True, 'min': 0},
    {'name': 'clinicianPayout', 'type': N, 'integer': True, 'min': 0},
    {'name': 'currency', 'type': S, 'max': 3, 'uppercase': True, 'defaultValue': 'AUD'},
    {'name': 'paymentStatus', 'type': S,
     'enum': 'none,paid,refunded,partially_refunded,failed', 'defaultValue': 'none'},
    {'name': 'pinChargeToken', 'type': S, 'max': 200},
    {'name': 'pinRefundToken', 'type': S, 'max': 200},
    {'name': 'pinTransferToken', 'type': S, 'max': 200},
    {'name': 'inviteToken', 'type': S, 'max': 200},
    {'name': 'inviteRespondedAt', 'type': N, 'defaultValue': '0'},
    # Why the clinician declined, in their own words. Shown to the patient, so it is
    # readable by both owners like the rest of the record.
    {'name': 'declineReason', 'type': S, 'max': 500},
    {'name': 'inviteExpiresAt', 'type': N, 'defaultValue': '0'},
    {'name': 'meetingTokenPatient', 'type': S, 'max': 200},
    {'name': 'meetingTokenClinician', 'type': S, 'max': 200},
    {'name': 'zoomMeetingId', 'type': S, 'max': 100},
    {'name': 'zoomJoinUrl', 'type': S, 'max': 500},
    {'name': 'zoomStartUrl', 'type': S, 'max': 1000},
    {'name': 'patientAttendedAt', 'type': N, 'defaultValue': '0'},
    {'name': 'clinicianAttendedAt', 'type': N, 'defaultValue': '0'},
    {'name': 'attendanceSource', 'type': S, 'enum': 'link,zoom_report,manual'},
    {'name': 'payoutStatus', 'type': S, 'enum': 'pending,scheduled,paid,withheld',
     'defaultValue': 'pending'},
])
indexes(m, [
    {'name': 'patientAccountIdStartAt', 'fields': 'patientAccountId,startAt'},
    {'name': 'clinicianAccountIdStartAt', 'fields': 'clinicianAccountId,startAt'},
    {'name': 'accountIdStartAt', 'fields': 'accountId,startAt'},
    {'name': 'statusStartAt', 'fields': 'status,startAt'},
])
# Both party views take the caller's id in a param named `accountId`, because a view over a
# `restrict` model is only readable if one of its params is the model's general
# accessModelAuthField, whose value is checked against the caller's own token. The index
# decides which column it is matched against.
views(m, [
    {'name': 'patientView', 'paramFields': 'accountId,fromAt,toAt,query',
     'primaryFields': 'accountId',
     'transformIndex': 'patientAccountIdStartAt', 'transformIndexOperation': 'between',
     'transformIndexOperationInputA': '$paramFields.accountId,$paramFields.fromAt',
     'transformIndexOperationInputB': '$paramFields.accountId,$paramFields.toAt',
     'transformFilterType': 'advanced', 'transformFilterQuery': '$paramFields.query',
     'transformOrderByField': 'startAt', 'affectingFields': 'status,paymentStatus'},
    {'name': 'clinicianView', 'paramFields': 'accountId,fromAt,toAt,query',
     'primaryFields': 'accountId',
     'transformIndex': 'accountIdStartAt', 'transformIndexOperation': 'between',
     'transformIndexOperationInputA': '$paramFields.accountId,$paramFields.fromAt',
     'transformIndexOperationInputB': '$paramFields.accountId,$paramFields.toAt',
     'transformFilterType': 'advanced', 'transformFilterQuery': '$paramFields.query',
     'transformOrderByField': 'startAt', 'affectingFields': 'status,payoutStatus'},
    {'name': 'statusDueView', 'paramFields': 'status,fromAt,toAt,query',
     'primaryFields': 'status',
     'transformIndex': 'statusStartAt', 'transformIndexOperation': 'between',
     'transformIndexOperationInputA': '$paramFields.status,$paramFields.fromAt',
     'transformIndexOperationInputB': '$paramFields.status,$paramFields.toAt',
     'transformFilterType': 'advanced', 'transformFilterQuery': '$paramFields.query',
     'transformOrderByField': 'startAt'},
])
drop_fields(m, ['clinicianId'])
# What a user may write, by exception: the clinician's answer. Everything else is for cloud
# functions and the admin API, which these rules do not apply to. A field added to the model
# and not listed here is writable by no user, which is the safe way to forget one.
APPOINTMENT_ANSWER = {'status', 'inviteRespondedAt', 'declineReason'}
APPOINTMENT_SECRET = {
    'pinChargeToken', 'pinRefundToken', 'pinTransferToken', 'inviteToken',
    'meetingTokenPatient', 'meetingTokenClinician', 'zoomStartUrl'}
field_access(m, {f: {'accessCreate': 'block',
                     **({} if f in APPOINTMENT_ANSWER else {'accessUpdate': 'block'}),
                     **({'accessRead': 'block'} if f in APPOINTMENT_SECRET else {})}
                 for f in sorted(existing_children('ModelField', m))})

print('== Attendance ==')
m = model('Attendance', 7, accessCreate='block', accessRead='restrict',
          accessUpdate='block', accessDelete='block',
          accessEnableMultipleOwners=True, **OWNER)
fields(m, 'Attendance', [
    {'name': 'accountId', 'type': S, 'required': True},
    {'name': 'appointmentId', 'type': S, 'required': True},
    {'name': 'party', 'type': S, 'enum': 'patient,clinician', 'required': True},
    {'name': 'source', 'type': S, 'enum': 'link,zoom_report', 'required': True},
    {'name': 'occurredAt', 'type': N, 'required': True},
    {'name': 'ipHash', 'type': S, 'max': 64},
    {'name': 'userAgent', 'type': S, 'max': 500},
    {'name': 'zoomParticipantId', 'type': S, 'max': 100},
    {'name': 'durationSeconds', 'type': N, 'integer': True, 'defaultValue': '0'},
])
indexes(m, [{'name': 'appointmentId', 'fields': 'appointmentId'}])
views(m, [
    {'name': 'appointmentView', 'paramFields': 'appointmentId', 'primaryFields': 'appointmentId',
     'transformIndex': 'appointmentId', 'transformIndexOperation': 'equals',
     'transformIndexOperationInputA': '$paramFields.appointmentId',
     'transformOrderByField': 'occurredAt'},
])

print('== Review ==')
m = model('Review', 8, accessCreate='restrict', accessRead='allow',
          accessUpdate='restrict', accessDelete='restrict', **OWNER)
fields(m, 'Review', [
    {'name': 'accountId', 'type': S, 'required': True, 'max': 36},     # the patient's
    {'name': 'clinicianId', 'type': S, 'required': True, 'max': 36},   # who it is about
    {'name': 'appointmentId', 'type': S, 'required': True, 'max': 36},
    {'name': 'rating', 'type': N, 'integer': True, 'min': 1, 'max': 5, 'required': True},
    {'name': 'comment', 'type': S, 'max': 2000},
    {'name': 'published', 'type': B, 'defaultValue': 'true'},
])
indexes(m, [{'name': 'clinicianId', 'fields': 'clinicianId'},
            {'name': 'appointmentId', 'fields': 'appointmentId'}])
views(m, [
    {'name': 'clinicianView', 'paramFields': 'clinicianId', 'primaryFields': 'clinicianId',
     'transformIndex': 'clinicianId', 'transformIndexOperation': 'equals',
     'transformIndexOperationInputA': '$paramFields.clinicianId',
     'transformOrderByField': 'createdAt', 'transformOrderByDesc': True},
])

print('== Email ==')
m = model('Email', 9, accessCreate='block', accessRead='block',
          accessUpdate='block', accessDelete='block')
fields(m, 'Email', [
    {'name': 'toAccountId', 'type': S},
    {'name': 'toEmail', 'type': S, 'required': True},
    {'name': 'template', 'type': S, 'required': True, 'max': 100},
    {'name': 'payload', 'type': S, 'max': 8000},
    {'name': 'status', 'type': S, 'enum': 'queued,sent,failed', 'defaultValue': 'queued'},
    {'name': 'sentAt', 'type': N, 'defaultValue': '0'},
    {'name': 'error', 'type': S, 'max': 2000},
    {'name': 'dedupeKey', 'type': S, 'max': 200},
])
indexes(m, [{'name': 'statusCreatedAt', 'fields': 'status,createdAt'},
            {'name': 'dedupeKey', 'fields': 'dedupeKey'}])
views(m, [
    {'name': 'queueView', 'paramFields': 'status', 'primaryFields': 'status',
     'transformIndex': 'status', 'transformIndexOperation': 'equals',
     'transformIndexOperationInputA': '$paramFields.status',
     'transformOrderByField': 'createdAt'},
    {'name': 'dedupeView', 'paramFields': 'dedupeKey', 'primaryFields': 'dedupeKey',
     'transformIndex': 'dedupeKey', 'transformIndexOperation': 'equals',
     'transformIndexOperationInputA': '$paramFields.dedupeKey'},
])

print('== Patient ==')
# A person who books consultations, and the details they give us. Its existence is
# not what makes an account a patient — every account without a Clinician record is
# one. This only holds what the patient dashboard lets them edit, and is created the
# first time they book.
m = model('Patient', 11, accessCreate='restrict', accessRead='restrict',
          accessUpdate='restrict', accessDelete='block', **OWNER)
fields(m, 'Patient', [
    {'name': 'accountId', 'type': S, 'required': True, 'max': 36},
    {'name': 'fullName', 'type': S, 'max': 120},
    {'name': 'timezone', 'type': S, 'max': 60},
    {'name': 'phone', 'type': S, 'max': 40},
])
indexes(m, [{'name': 'accountId', 'fields': 'accountId'}])
views(m, [
    {'name': 'accountView', 'paramFields': 'accountId', 'primaryFields': 'accountId',
     'transformIndex': 'accountId', 'transformIndexOperation': 'equals',
     'transformIndexOperationInputA': '$paramFields.accountId'},
])

print('== Availability -> Clinician aggregations ==')
# Rolls the weekly blocks' UTC hour keys onto the Clinician record so searchView can
# filter on them; Availability itself is accessRead='restrict' and views cannot join.
# The keys are already UTC, so a search converts the viewer's local day and time band
# to UTC in the browser and matches against one field. See README.
drop_aggregations(MODELS['Clinician'], ['availabilityDays', 'availabilityMorning',
                                        'availabilityAfternoon', 'availabilityEvening'])

a = aggregation('availabilityHours', MODELS['Clinician'], MODELS['Availability'],
                sourceFilterQuery='kind = weekly ~AND~ active = true',
                useGroupAsId=True, updateOnly=True, disablePurge=True)
agg_rules(a, 'AggregationGroupRule', ['sourceField'],
          [{'sourceField': 'accountId', 'operation': 'exact', 'targetField': 'id'}])
# 'join' does not dedupe, but the target is only ever tested with 'contains', so keys
# repeated across overlapping blocks cost bytes and nothing else.
agg_rules(a, 'AggregationAggregateRule', ['sourceField', 'operation'], [
    {'sourceField': 'utcHourKeys', 'operation': 'join', 'stringOperand': ',',
     'targetField': 'utcHours'},
    {'sourceField': 'id', 'operation': 'count', 'targetField': 'availabilityCount'},
])

print('== ClinicianAdminSettings -> Clinician aggregation ==')
# One source record per Clinician, so 'join' just copies the value across. A Clinician
# with no settings record is left alone and keeps the default, draft.
a = aggregation('listingDecision', MODELS['Clinician'], MODELS['ClinicianAdminSettings'],
                useGroupAsId=True, updateOnly=True, disablePurge=True)
agg_rules(a, 'AggregationGroupRule', ['sourceField'],
          [{'sourceField': 'id', 'operation': 'exact', 'targetField': 'id'}])
agg_rules(a, 'AggregationAggregateRule', ['sourceField', 'operation'], [
    {'sourceField': 'listingStatus', 'operation': 'join', 'targetField': 'listingStatus'},
    {'sourceField': 'listingNote', 'operation': 'join', 'targetField': 'listingNote'},
])

print('== Asset ==')
# Static files the page refers to (the header logo and the like), written by
# deploy.py from the assets/ folder and served from /files/Asset/:id/file. The id
# is derived from the path under assets/, so a redeploy overwrites the same record
# and the URL never changes. World-readable; only the admin API key writes.
m = model('Asset', 11, accessCreate='block', accessRead='allow',
          accessUpdate='block', accessDelete='block')
fields(m, 'Asset', [
    {'name': 'name', 'type': S, 'max': 300},      # path under assets/
    {'name': 'hash', 'type': S, 'max': 64},       # sha256 of the bytes; skips unchanged uploads
    {'name': 'file', 'type': S, 'blob': True, 'max': 10000000},
])

print('\nAll models created/updated.')
print('Deploy, then rebuild the aggregations to fill in existing Clinician records:')
print("  curl -H \"Authorization:Bearer $(cat .saasufy-api-key)\" -XPOST "
      "'https://saasufy.com/api/service/start'")
