"""Decision inputs, operator previews, and the service-specific policy."""
from math import exp
import unicodedata
from . import events
from .editions import identifier, identifiers, integer, switch

# Why a candidate cannot be offered to a visiting party, keyed by candidate key.
REJECTION_REASONS = {
    'source_unavailable': 'live source is missing, stale, invalid or disabled',
    'not_accepting': 'host is not accepting visitors on the latest frame',
    'lane_mismatch': 'candidate does not serve the requested lane segment',
    'access_mismatch': 'step-free access is required but not provided',
    'craft_already_seen': 'the party already visited this craft',
    'dwell_budget': 'planned stay would leave less than the budgeted connection reserve',
    'capacity': 'not enough free places for the party size',
}


def text(value, label, limit=120):
    if not isinstance(value, str):
        raise ValueError(f'{label} must be text')
    clean = ' '.join(unicodedata.normalize('NFKC', value).strip().casefold().split())
    if not 1 <= len(clean) <= limit:
        raise ValueError(f'{label} must contain 1–{limit} characters')
    return clean


def integer_field(record, key, maximum, minimum=0):
    return integer(record[key], key, minimum, maximum)


def window(data):
    start = integer_field(data, 'from', 86400)
    end = integer_field(data, 'until', 86400)
    if start >= end:
        raise ValueError('until must follow from')
    return start, end


def settings(data):
    return {'holdout_bp': integer(data.get('holdout_bp', 0), 'holdout_bp', 0, 10000),
            'min_sample': integer(data.get('min_sample', 3), 'min_sample', 1, 500),
            'budget': integer(data.get('budget', 180), 'budget', 1, 3600),
            'scope_floor': integer(data.get('scope_floor', 2), 'scope_floor', 1, 30)}


def assignment_key(request):
    ctx = request['input']
    return request['scope'] + ':' + ctx.get('subject', request['receipt'])


def segment(request):
    return request['segment']


def lease(request, assignment, current):
    return None


def choice(key, score, reason, **details):
    return {'key': key, 'score': round(score, 5), 'reason': reason, **details}


def score_order(options):
    return sorted(options, key=lambda row: (-row['score'], row['key']))


def key_and_label(data):
    return {'key': identifier(data['key'], 'key'), 'label': text(data['label'], 'label')}


def preview(data):
    """Compare inputs without recording real exposures or traffic leases."""
    context_values = context(data['context'])
    options = data['entries']
    if not isinstance(options, list) or not 1 <= len(options) <= 40:
        raise ValueError('entries must contain 1–40 candidate objects')
    candidates, observation_states = {}, {}
    for item in options:
        if not isinstance(item, dict):
            raise ValueError('Each entry must be an object')
        normalized = option(item)
        key = normalized['key']
        if key in candidates:
            raise ValueError('Candidate key is duplicated')
        candidates[key] = normalized
        proposed = item.get('frame')
        if proposed is None:
            observation_states[key] = {'state': 'missing', 'values': {}}
            continue
        if not isinstance(proposed, dict) or not isinstance(proposed.get('payload'), dict):
            raise ValueError('A frame needs a schema version and payload')
        schema = integer(proposed['schema'], 'schema', 1, 99)
        try:
            values = observation(schema, proposed['payload'])
        except (KeyError, TypeError, ValueError):
            observation_states[key] = {'state': 'invalid', 'values': {}}
        else:
            observation_states[key] = {'state': 'fresh', 'values': values, 'schema': schema}
    baseline = identifier(data['baseline'], 'baseline')
    if baseline not in candidates:
        raise ValueError('baseline must identify a candidate')
    config = {'settings': settings(data), 'baseline': baseline, 'entries': candidates}
    order = select(config, context_values, observation_states, {}, integer(data.get('bucket', 0), 'bucket', 0, 9999))
    return {'results': order['ranked'], 'rejected': order['rejected'],
            'missing': sorted(set(candidates) - {item['key'] for item in order['ranked']}),
            'states': {key: frame['state'] for key, frame in observation_states.items()}}


LABELS = ('stayed_for_demo', 'left_early')
WINDOW = 180
SHADOW = False
ACTIONS = dict(stage='stage-craft-rotation', publish='publish-craft-rotation', bind='bind-demo-host',
               observe='ingest-demonstrator-checkin', decide='suggest-next-craft-stop', feedback='record-demo-transfer')


def option(data):
    start, end = window(data)
    return {**key_and_label(data), 'craft': identifier(data['craft'], 'craft'), 'lanes': identifiers(data['lanes'], 'lanes'),
            'from': start, 'until': end, 'minutes': integer_field(data,'duration_minutes',30,1),
            'capacity': integer_field(data,'capacity',80,1), 'accessible': switch(data['accessible'],'accessible')}


def observation(schema, data):
    if schema == 1:
        return {'ready': switch(data['present'], 'present'), 'headcount': integer_field(data,'visitors',100), 'delay': 0}
    if schema != 2:
        raise ValueError('Unsupported check-in board version')
    return {'ready': switch(data['accepting'], 'accepting'), 'headcount': integer_field(data,'current_people',100),
            'delay': 60 * integer_field(data,'minutes_delayed',30)}


def context(data):
    earlier = data.get('previous', [])
    return {'segment': identifier(data['lane'],'lane'), 'from': integer_field(data,'slot',86399),
            'duration': integer_field(data,'minutes_left',90,1), 'visitors': integer_field(data,'party_size',50,1),
            'accessible': switch(data['accessible'],'accessible'), 'previous': identifiers(earlier,'previous') if earlier else []}


def admissibility(config, status, wanted, reserve):
    """Recheck every hard constraint, including the stay-budget reserve.

    Returns (begin, free) for an admissible candidate or None together with a
    stable rejection code so the read-back can explain every exclusion.
    """
    if status['state'] != 'fresh':
        return None, 'source_unavailable'
    values = status['values']
    if not values['ready']:
        return None, 'not_accepting'
    if wanted['segment'] not in config['lanes']:
        return None, 'lane_mismatch'
    if wanted['accessible'] and not config['accessible']:
        return None, 'access_mismatch'
    if config['craft'] in wanted['previous']:
        return None, 'craft_already_seen'
    begin = max(wanted['from'], config['from'] + values['delay'])
    end = begin + config['minutes'] * 60
    if end > min(config['until'], wanted['from'] + 60 * wanted['duration']):
        return None, 'dwell_budget'
    # The connection reserve is the slack that must remain after the planned stay.
    stay_budget = wanted['from'] + 60 * wanted['duration']
    if stay_budget - end < reserve:
        return None, 'dwell_budget'
    free = config['capacity'] - values['headcount']
    if free < wanted['visitors']:
        return None, 'capacity'
    return (begin, free), None


def rationale(key, reason, segment, segment_rate, matured, total, wait, margin,
              exploration, novelty):
    """Deterministic human-readable explanation stored on the receipt."""
    basis = f"lane {segment}: {matured}/{total} labeled visits in this request class"
    shrink = f"segment stay rate {segment_rate:.3f} after prior shrinkage"
    budget = f"connection reserve {margin}s remains after the planned dwell"
    explore = f"exploration bonus {round(novelty, 2)}" if exploration else "mature traffic, no exploration bonus"
    return f"{key}: {reason}; {basis}; {shrink}; opening wait {wait:.1f} min; {budget}; {explore}"


def select(active, wanted, sources, evidence, bucket):
    ranked, rejected = [], []
    settings = active['settings']
    exploration = bucket < settings['holdout_bp']
    segment = wanted['segment']
    for key, config in active['entries'].items():
        valid, rejection = admissibility(config, sources[key], wanted, settings['budget'])
        if valid is None:
            rejected.append({'key': key, 'rejected': rejection,
                             'reason': REJECTION_REASONS[rejection]})
            continue
        start, free = valid
        item_evidence = evidence.get(key, {})
        overall = item_evidence.get('all', {})
        total = sum(overall.get(label, 0) for label in LABELS)
        # Only same-lane (same request class) evidence decides this lane; other
        # segments never enter either the estimate or the shrinkage prior.
        stay_rate, matured = events.segment_rate(item_evidence, segment, LABELS)
        novelty = exp(-matured / 3) * 20 if exploration else 0
        wait = (start - wanted['from']) / 60
        rank = stay_rate * 60 + novelty - wait * 2 + min(5, free - wanted['visitors'])
        end = start + config['minutes'] * 60
        margin = wanted['from'] + 60 * wanted['duration'] - end
        reason = rationale(key, 'explore_stop' if exploration else 'observed_stop', segment,
                           stay_rate, matured, total, wait, margin, exploration, novelty)
        ranked.append(choice(key, rank, reason,
                             segment=segment, segment_rate=round(stay_rate, 5),
                             segment_labeled=matured, total_labeled=total,
                             planned_start=start, planned_end=end,
                             budget_reserve_seconds=settings['budget'],
                             stay_margin_seconds=margin, craft=config['craft'],
                             seats=free, matured=matured))
    # A total order: score desc, then candidate key, so identical requests and
    # tied scores always read back the same unique sequence.
    return {'ranked': score_order(ranked),
            'rejected': sorted(rejected, key=lambda row: row['key'])}
