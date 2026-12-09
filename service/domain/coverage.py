"""Post-event coverage reviews for one screen shared by several viewing zones.

Five viewing zones can share a single venue screen. When the reported audience
exceeds what the screen can show, the post-event review states how many people
were covered, which zones remain uncovered and each zone's font capacity. The
screen keeps one font size for the whole session, disabled devices are excluded,
and the chosen allocation can never exceed the screen capacity.
"""
import json

from ..codec import encode, payload_hash
from ..errors import ServiceError
from .editions import identifier, integer, switch

SMALL = 'small'
LARGE = 'large'
FONTS = (SMALL, LARGE)
MAX_ZONES = 30
WHEELCHAIR_REASON = 'remote_wheelchair_no_alternative'
CAPACITY_REASON = 'font_capacity_gap'


def configure(db):
    db.execute('''CREATE TABLE IF NOT EXISTS coverage_review(
        session TEXT PRIMARY KEY, screen TEXT NOT NULL, selected_font TEXT NOT NULL,
        deferred_font TEXT NOT NULL, total_demand INTEGER NOT NULL,
        covered_people INTEGER NOT NULL, screen_small_capacity INTEGER NOT NULL,
        screen_large_capacity INTEGER NOT NULL, request_hash TEXT NOT NULL,
        result TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )''')
    db.execute('''CREATE TABLE IF NOT EXISTS coverage_zone(
        session TEXT NOT NULL, zone TEXT NOT NULL, demand INTEGER NOT NULL,
        small_capacity INTEGER NOT NULL, large_capacity INTEGER NOT NULL,
        wheelchair INTEGER NOT NULL CHECK(wheelchair IN (0,1)),
        covered_people INTEGER NOT NULL, gap_people INTEGER NOT NULL,
        PRIMARY KEY(session, zone)
    )''')
    db.execute('''CREATE TABLE IF NOT EXISTS coverage_backlog(
        origin_session TEXT NOT NULL, next_session TEXT, zone TEXT NOT NULL,
        font TEXT NOT NULL, gap_people INTEGER NOT NULL, reason TEXT NOT NULL,
        PRIMARY KEY(origin_session, zone, font)
    )''')
    db.execute('''CREATE TABLE IF NOT EXISTS coverage_transition(
        row_id INTEGER PRIMARY KEY, event TEXT NOT NULL UNIQUE, session TEXT NOT NULL,
        zone TEXT NOT NULL, people INTEGER NOT NULL, observed_at INTEGER NOT NULL,
        received_at INTEGER NOT NULL, next_session TEXT, recorded_session TEXT NOT NULL,
        late INTEGER NOT NULL CHECK(late IN (0,1))
    )''')
    db.execute('''CREATE INDEX IF NOT EXISTS transition_demand_session
        ON coverage_transition(recorded_session, row_id)''')


def _screen(data):
    screen = identifier(data['screen'], 'screen')
    enabled = switch(data.get('enabled', True), 'enabled')
    if not enabled:
        raise ServiceError(409, 'screen_disabled',
                           'A disabled device is not counted in the coverage review')
    capacities = {font: integer(data.get(f'{font}_capacity', 0), f'{font}_capacity', 0, 1_000_000)
                  for font in FONTS}
    if capacities[SMALL] == 0 and capacities[LARGE] == 0:
        raise ValueError('The screen must offer capacity for at least one font size')
    return {'key': screen, **capacities}


def _zones(data):
    raw = data['zones']
    if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_ZONES:
        raise ValueError(f'zones must contain 1–{MAX_ZONES} zone objects')
    zones, seen, wheelchair_count = [], set(), 0
    for row in raw:
        if not isinstance(row, dict):
            raise ValueError('Each zone must be an object')
        key = identifier(row['zone'], 'zone')
        if key in seen:
            raise ValueError('zone identifiers must be unique')
        seen.add(key)
        wheelchair = switch(row.get('wheelchair', False), 'wheelchair')
        capacities = {f'{font}_capacity': integer(row.get(f'{font}_capacity', 0),
                                                  f'{font}_capacity', 0, 1_000_000)
                      for font in FONTS}
        if wheelchair:
            wheelchair_count += 1
            if capacities['small_capacity'] != 0:
                raise ValueError('The remote wheelchair zone cannot be served by the small font')
        zones.append({'zone': key, 'demand': integer(row['demand'], 'demand', 0, 1_000_000),
                      'wheelchair': wheelchair, **capacities})
    if wheelchair_count > 1:
        raise ValueError('Only one remote wheelchair zone is supported')
    if sum(zone['demand'] for zone in zones) <= 0:
        raise ValueError('At least one zone must report audience demand')
    return zones


def _allocate(zones, font, screen_capacity):
    """Serve zones in submission order without exceeding zone or screen capacity."""
    remaining = screen_capacity
    allocation = []
    for zone in zones:
        capacity = zone[f'{font}_capacity']
        covered = min(zone['demand'], capacity, remaining)
        remaining -= covered
        allocation.append({'zone': zone['zone'], 'demand': zone['demand'], 'capacity': capacity,
                           'covered': covered, 'gap': zone['demand'] - covered})
    return allocation


def _plan(zones, font, screen_capacity):
    allocation = _allocate(zones, font, screen_capacity)
    return {'font': font, 'allocation': allocation,
            'covered': sum(row['covered'] for row in allocation),
            'uncovered': [row['zone'] for row in allocation if row['gap'] > 0],
            'total_demand': sum(zone['demand'] for zone in zones)}


def _choose_font(small_plan, large_plan):
    # Maximize covered people; on a tie protect the remote wheelchair zone,
    # which has no alternative screen, by keeping the large font legible.
    if large_plan['covered'] >= small_plan['covered']:
        return LARGE, SMALL
    return SMALL, LARGE


def submit_review(db, data):
    session = identifier(data['session'], 'session')
    screen = _screen(data)
    zones = _zones(data)
    next_session = data.get('next_session')
    if next_session is not None:
        next_session = identifier(next_session, 'next_session')
        if next_session == session:
            raise ValueError('next_session must differ from the reviewed session')
    total_demand = sum(zone['demand'] for zone in zones)
    signature = payload_hash({'screen': screen, 'zones': zones, 'next_session': next_session})
    existing = db.execute('SELECT request_hash, result FROM coverage_review WHERE session=?',
                          (session,)).fetchone()
    if existing is not None:
        # A same-session retry never opens a second review; changed input is a conflict.
        if existing['request_hash'] != signature:
            raise ServiceError(409, 'review_conflict',
                               'This session already has a review with different inputs')
        return {**json.loads(existing['result']), 'replayed': True}

    plans = {SMALL: _plan(zones, SMALL, screen[SMALL]),
             LARGE: _plan(zones, LARGE, screen[LARGE])}
    chosen_font, deferred_font = _choose_font(plans[SMALL], plans[LARGE])
    selected, deferred = plans[chosen_font], plans[deferred_font]
    wheelchair_zones = {zone['zone'] for zone in zones if zone['wheelchair']}

    backlog = []
    for row in deferred['allocation']:
        if row['gap'] <= 0:
            continue
        reason = (WHEELCHAIR_REASON if row['zone'] in wheelchair_zones else CAPACITY_REASON)
        backlog.append({'origin_session': session, 'next_session': next_session, 'zone': row['zone'],
                        'font': deferred_font, 'gap_people': row['gap'], 'reason': reason})

    db.execute('''INSERT INTO coverage_review(session,screen,selected_font,deferred_font,total_demand,
        covered_people,screen_small_capacity,screen_large_capacity,request_hash,result)
        VALUES(?,?,?,?,?,?,?,?,?,?)''',
               (session, screen['key'], chosen_font, deferred_font, total_demand, selected['covered'],
                screen[SMALL], screen[LARGE], signature, ''))
    for zone, row in zip(zones, selected['allocation']):
        db.execute('''INSERT INTO coverage_zone(session,zone,demand,small_capacity,large_capacity,
            wheelchair,covered_people,gap_people) VALUES(?,?,?,?,?,?,?,?)''',
                   (session, zone['zone'], zone['demand'], zone['small_capacity'], zone['large_capacity'],
                    int(zone['wheelchair']), row['covered'], row['gap']))
    for item in backlog:
        db.execute('''INSERT INTO coverage_backlog(origin_session,next_session,zone,font,gap_people,reason)
            VALUES(?,?,?,?,?,?)''',
                   (item['origin_session'], item['next_session'], item['zone'], item['font'],
                    item['gap_people'], item['reason']))

    zone_report = [{'zone': zone['zone'], 'demand': zone['demand'], 'wheelchair': zone['wheelchair'],
                    'capacities': {SMALL: zone['small_capacity'], LARGE: zone['large_capacity']},
                    'covered_people': row['covered'], 'gap_people': row['gap']}
                   for zone, row in zip(zones, selected['allocation'])]
    carried = [dict(row) for row in db.execute('''SELECT origin_session,next_session,zone,font,
        gap_people,reason FROM coverage_backlog WHERE next_session=?
        ORDER BY origin_session,zone,font''', (session,))]
    result = {
        'session': session, 'screen': screen['key'], 'selected_font': chosen_font,
        'deferred_font': deferred_font, 'total_demand': total_demand,
        'covered_people': selected['covered'],
        'uncovered_people': total_demand - selected['covered'],
        'uncovered_zones': selected['uncovered'],
        'screen_capacity': {SMALL: screen[SMALL], LARGE: screen[LARGE]},
        'zones': zone_report,
        'font_plans': {font: {'covered_people': plan['covered'], 'uncovered_zones': plan['uncovered']}
                       for font, plan in plans.items()},
        'backlog': backlog, 'carried_backlog': carried, 'replayed': False,
    }
    db.execute('UPDATE coverage_review SET result=? WHERE session=?', (encode(result), session))
    return result


def read_review(db, data):
    session = identifier(data['session'], 'session')
    row = db.execute('SELECT result FROM coverage_review WHERE session=?', (session,)).fetchone()
    if row is None:
        raise ServiceError(404, 'review_missing', 'No coverage review exists for this session')
    return json.loads(row['result'])


def read_backlog(db, data):
    session = identifier(data['session'], 'session')
    originating = [dict(row) for row in db.execute('''SELECT origin_session,next_session,zone,font,
        gap_people,reason FROM coverage_backlog WHERE origin_session=? ORDER BY zone,font''', (session,))]
    carried = [dict(row) for row in db.execute('''SELECT origin_session,next_session,zone,font,
        gap_people,reason FROM coverage_backlog WHERE next_session=? ORDER BY origin_session,zone,font''',
        (session,))]
    return {'session': session, 'originating': originating, 'carried': carried}


def record_transition(db, data):
    """Record an audience transition; late arrivals after the review go next session only."""
    event = identifier(data['event'], 'event')
    session = identifier(data['session'], 'session')
    zone = identifier(data['zone'], 'zone')
    people = integer(data['people'], 'people', 1, 1_000_000)
    observed_at = integer(data['observed_at'], 'observed_at')
    received_at = integer(data['received_at'], 'received_at')
    if received_at < observed_at:
        raise ValueError('received_at must not precede observed_at')
    next_session = data.get('next_session')
    if next_session is not None:
        next_session = identifier(next_session, 'next_session')
    review_closed = db.execute('SELECT 1 FROM coverage_review WHERE session=?', (session,)).fetchone()
    if review_closed is None:
        if next_session is not None:
            raise ServiceError(409, 'review_open',
                               'Arrivals before the review belong to the current session')
        recorded_session, late = session, False
    else:
        if next_session is None:
            raise ServiceError(409, 'review_closed',
                               'The session review is submitted; name the next session')
        recorded_session, late = next_session, True
    identity = (session, zone, people, observed_at, received_at, next_session, recorded_session, int(late))
    known = db.execute('SELECT * FROM coverage_transition WHERE event=?', (event,)).fetchone()
    if known is not None:
        stored = (known['session'], known['zone'], known['people'], known['observed_at'],
                  known['received_at'], known['next_session'], known['recorded_session'], known['late'])
        if stored != identity:
            raise ServiceError(409, 'transition_clash', 'The event identifier was used with different input')
        return {'recorded': False, 'event': event, 'recorded_session': known['recorded_session'],
                'late': bool(known['late'])}
    db.execute('''INSERT INTO coverage_transition(event,session,zone,people,observed_at,received_at,
        next_session,recorded_session,late) VALUES(?,?,?,?,?,?,?,?,?)''',
               (event, session, zone, people, observed_at, received_at, next_session,
                recorded_session, int(late)))
    return {'recorded': True, 'event': event, 'recorded_session': recorded_session, 'late': late}


def query_demand(db, data):
    """Keyset-paginated demand ledger for one session with bounded index lookups."""
    session = identifier(data['session'], 'session')
    after = integer(data.get('after', 0), 'after', 0)
    limit = integer(data.get('limit', 50), 'limit', 1, 100)
    rows = db.execute('''SELECT row_id,event,zone,people,observed_at,received_at,recorded_session,late
        FROM coverage_transition WHERE recorded_session=? AND row_id>? ORDER BY row_id LIMIT ?''',
                      (session, after, limit + 1)).fetchall()
    totals = db.execute('''SELECT count(*) AS records, coalesce(sum(people),0) AS people,
        coalesce(sum(late),0) AS late FROM coverage_transition WHERE recorded_session=?''',
                        (session,)).fetchone()
    items = [dict(row) for row in rows[:limit]]
    for item in items:
        item['late'] = bool(item['late'])
    return {'session': session, 'items': items,
            'next': items[-1]['row_id'] if len(rows) > limit else None,
            'total_records': totals['records'], 'total_people': totals['people'],
            'late_records': totals['late']}
