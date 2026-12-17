#!/usr/bin/env python3
"""Give every Clinician a ClinicianAdminSettings record holding its current listing.

Idempotent: a practitioner who already has one is left alone, because that record is
then the source of truth. Run once the service is deployed with the new model.

    ./migrate-listing-to-admin-settings.py            # report only
    ./migrate-listing-to-admin-settings.py --apply    # write
"""
import json, os, sys, urllib.error, urllib.request
from concurrent.futures import ThreadPoolExecutor

ROOT = os.path.dirname(os.path.abspath(__file__))
KEY = open(os.path.join(ROOT, '.saasufy-api-key')).read().strip()
SVC = 'https://saasufy.com/sid8016/api'
ADMIN_GROUP_ID = '620af869-cb09-4a20-bcf4-ed10510b3367'   # see create-schema.py
APPLY = '--apply' in sys.argv[1:]


def call(method, path, body=None):
    req = urllib.request.Request(
        f'{SVC}/{path}', method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={'Authorization': f'Bearer {KEY}', 'Content-Type': 'application/json'})
    try:
        text = urllib.request.urlopen(req, timeout=60).read().decode().strip()
    except urllib.error.HTTPError as e:
        if e.code == 404: return None
        raise SystemExit(f'{method} {path} -> {e.code}: {e.read().decode()[:300]}')
    return json.loads(text) if text[:1] in ('{', '[') else text


def listing():
    ids, offset = [], 0
    while True:
        page = call('GET', f'Clinician?offset={offset}&pageSize=100')
        ids += [x['id'] if isinstance(x, dict) else x for x in page['data']]
        if page.get('isLastPage') or not page['data']: return ids
        offset += len(page['data'])


def migrate(cid):
    if call('GET', f'ClinicianAdminSettings/{cid}'): return f'  = {cid} already has settings'
    clin = call('GET', f'Clinician/{cid}')
    body = {'id': cid, 'clinicianId': cid, 'groupId': ADMIN_GROUP_ID,
            'listingStatus': clin.get('listingStatus') or 'draft'}
    if clin.get('listingNote'): body['listingNote'] = clin['listingNote']
    if APPLY: call('POST', 'ClinicianAdminSettings', body)
    return f'  + {cid} {body["listingStatus"]}' + (' (with note)' if 'listingNote' in body else '')


with ThreadPoolExecutor(4) as pool:
    print('\n'.join(pool.map(migrate, listing())))
if not APPLY: print('\nReport only. Run again with --apply to write.')
