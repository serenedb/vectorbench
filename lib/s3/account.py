#!/usr/bin/env python3
"""Object-store requests and traffic of one run, from the store's own request
log, split into the run's windows: the load, and per group its start, first
query, points and the rest of its span.

  account.py <timeline.jsonl> <audit dir> <bucket>

The driver's timeline marks the windows: the load and, per group of a view
(`g`, "<view>:<group key>"), `start` (from the engine stopped to the engine
answering, its first vector query included), `first` (the group's untimed first
query), each point (`i`, its ladder index; every timed pass of the point) and
`after` (the rest of the group's span, until the next group's engine has
stopped: setup statements, EXPLAIN, warmup, and work a point leaves on the
server). Anything else in the run is `between`. Requests of the driver itself
(user agent vectorbench-driver) are left out. Prints one JSON object.
"""
import bisect
import datetime
import glob
import json
import os
import sys

CLASSES = ('get', 'put', 'post', 'delete', 'list', 'head', 'other')
API_CLASS = {
    'GetObject': 'get',
    'HeadObject': 'head', 'HeadBucket': 'head',
    'ListObjectsV1': 'list', 'ListObjectsV2': 'list', 'ListObjectsV2M': 'list',
    'ListObjectVersions': 'list', 'ListObjectVersionsM': 'list',
    'ListMultipartUploads': 'list', 'ListObjectParts': 'list', 'ListBuckets': 'list',
    'PutObject': 'put', 'PutObjectPart': 'put', 'CopyObject': 'put', 'CopyObjectPart': 'put',
    'NewMultipartUpload': 'post', 'CompleteMultipartUpload': 'post',
    'DeleteMultipleObjects': 'post', 'SelectObjectContent': 'post', 'RestoreObject': 'post',
    'DeleteObject': 'delete', 'AbortMultipartUpload': 'delete', 'DeleteBucket': 'delete',
}
DRIVER_AGENT = 'vectorbench-driver'


def zero(by_api=False):
    c = {'requests': dict.fromkeys(CLASSES, 0), 'bytes_in': 0, 'bytes_out': 0, 'errors': 0}
    if by_api:
        c['by_api'] = {}
    return c


def add(c, api, rx, tx, status):
    c['requests'][API_CLASS.get(api, 'other')] += 1
    c['bytes_in'] += rx
    c['bytes_out'] += tx
    if status >= 400:
        c['errors'] += 1
    if 'by_api' in c:
        c['by_api'][api] = c['by_api'].get(api, 0) + 1


def epoch(ts):
    if ts.endswith('Z'):
        date, _, frac = ts[:-1].partition('.')
        base = datetime.datetime.strptime(date, '%Y-%m-%dT%H:%M:%S').replace(tzinfo=datetime.timezone.utc)
        return base.timestamp() + (float('0.' + frac) if frac else 0.0)
    return datetime.datetime.fromisoformat(ts).timestamp()


def windows(events):
    """Non-overlapping (t0, t1, key) windows, sorted, and the groups in run order."""
    at = {}
    for e in events:
        at[(e['ev'], e.get('g'), e.get('i'), e.get('p'))] = e['t']
    out = []
    if ('load_start', None, None, None) in at:
        out.append((at[('load_start', None, None, None)], at[('load_end', None, None, None)], ('load',)))
    stopped = sorted((e['t'], e['g']) for e in events if e['ev'] == 'stopped')
    groups = [g for _, g in stopped]
    final = at.get(('final_stopped', None, None, None), at[('run_end', None, None, None)])
    for n, (t_stop, g) in enumerate(stopped):
        end = stopped[n + 1][0] if n + 1 < len(stopped) else final
        ready = at.get(('ready', g, None, None), end)
        out.append((t_stop, ready, ('g', g, 'start')))
        inner = []
        if ('first_start', g, None, None) in at:
            inner.append((at[('first_start', g, None, None)], at[('first_end', g, None, None)], ('g', g, 'first')))
        for e in events:
            if e['ev'] == 'point_start' and e['g'] == g:
                key = ('point_end', g, e['i'], e.get('p'))
                inner.append((e['t'], at.get(key, end), ('g', g, 'point', e['i'])))
        cursor = ready
        for t0, t1, key in sorted(inner):
            out.append((cursor, t0, ('g', g, 'after')))
            out.append((t0, t1, key))
            cursor = t1
        out.append((cursor, end, ('g', g, 'after')))
    return sorted(w for w in out if w[1] > w[0]), groups


def main(timeline, audit_dir, bucket):
    with open(timeline) as f:
        events = [json.loads(line) for line in f if line.strip()]
    run0 = next(e['t'] for e in events if e['ev'] == 'run_start')
    run1 = next(e['t'] for e in events if e['ev'] == 'run_end')
    wins, groups = windows(events)
    starts = [w[0] for w in wins]

    result = {'load': zero(True), 'between': zero(True), 'total': zero(True),
              'driver_requests': 0, 'audit_entries': 0,
              'groups': {g: {'start': zero(), 'first': None, 'points': {}, 'after': zero()} for g in groups}}
    for g in groups:
        if any(e['ev'] == 'first_start' and e.get('g') == g for e in events):
            result['groups'][g]['first'] = zero()
        for e in events:
            if e['ev'] == 'point_start' and e.get('g') == g:
                result['groups'][g]['points'].setdefault(e['i'], zero())
    # The receiver writes one file per UTC day; a run at 247m lasts longer than a day.
    days = []
    day = datetime.datetime.fromtimestamp(run0, datetime.timezone.utc).date()
    last = datetime.datetime.fromtimestamp(run1, datetime.timezone.utc).date()
    while day <= last:
        days.append(day.strftime('%Y%m%d'))
        day += datetime.timedelta(days=1)
    for path in sorted(p for d in days for p in glob.glob(os.path.join(audit_dir, f'audit-{d}.jsonl'))):
        with open(path, 'rb') as f:
            for line in f:
                e = json.loads(line)
                if e.get('trigger', 'incoming') != 'incoming':
                    continue
                t = epoch(e['time'])
                if not run0 <= t <= run1:
                    continue
                result['audit_entries'] += 1
                api = e.get('api') or {}
                if api.get('bucket') != bucket:
                    continue
                if DRIVER_AGENT in (e.get('userAgent') or ''):
                    result['driver_requests'] += 1
                    continue
                name, rx, tx, status = api.get('name', '?'), api.get('rx', 0), api.get('tx', 0), api.get('statusCode', 0)
                add(result['total'], name, rx, tx, status)
                k = bisect.bisect_right(starts, t) - 1
                key = wins[k][2] if k >= 0 and t < wins[k][1] else ('between',)
                if key[0] in ('load', 'between'):
                    add(result[key[0]], name, rx, tx, status)
                elif key[2] == 'point':
                    add(result['groups'][key[1]]['points'][key[3]], name, rx, tx, status)
                else:
                    add(result['groups'][key[1]][key[2]], name, rx, tx, status)

    result['groups'] = [{'g': g,
                         'start': v['start'],
                         'first': v['first'],
                         'points': [{'i': i, **c} for i, c in sorted(v['points'].items())],
                         'after': v['after']}
                        for g, v in ((g, result['groups'][g]) for g in groups)]
    json.dump(result, sys.stdout, separators=(',', ':'))
    print()


if __name__ == '__main__':
    if len(sys.argv) != 4:
        sys.exit(__doc__)
    main(*sys.argv[1:])
