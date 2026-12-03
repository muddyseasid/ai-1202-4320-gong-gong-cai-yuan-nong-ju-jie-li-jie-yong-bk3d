from ..borrower_intake import service as language
from ..checkout_events import service as signals
from ..checkout_events.contracts import LiveView, Signal
from ..handoff_plan import service as results
from ..handoff_solver import service as review
from ..handoff_solver.contracts import BorrowerIntake
from ..lending_queue import service as finder
from ..primitives import Problem, RequestFrame, record


def committed_view(live, committed):
    """Layer slots already assigned in this batch over the live snapshot.

    Each committed slot looks like a reservation event so the solver keeps
    counting the cleaning handover around it. The real snapshot is copied,
    never mutated.
    """
    if not committed:
        return live
    states = {}
    for name, signal in live.states.items():
        states[name] = Signal(signal.blocked, signal.audience, dict(signal.reading),
                              list(signal.exposure), list(signal.outcome), list(signal.reservations))
    for name, slots in committed.items():
        states.setdefault(name, Signal()).reservations.extend(dict(slot) for slot in slots)
    return LiveView(live.edition, live.sequence, states)


def schedule(journal, edition, caller, data):
    """Assign one borrow slot per query, in submission order, on one edition."""
    role_key = ':'.join((caller.market, caller.role, caller.name))
    committed = {}
    decisions = []
    for message in data:
        decisions.append(schedule_one(journal, edition, caller, role_key, message, committed))
    return {'edition': edition.number, 'decisions': decisions}


def schedule_one(journal, edition, caller, role_key, message, committed):
    scenario, original, mark = None, None, None
    guarded = False
    try:
        scenario = RequestFrame.read(record(message, 'query'), caller)
        if scenario.follows is not None and caller.name == 'anonymous':
            raise Problem('CONVERSATION_REQUIRES_IDENTITY', status=401)
        original, mark = results.guard(journal, role_key, scenario.request, message)
        guarded = True
        thread = results.previous(journal, role_key, scenario.follows)
        requested = language.prepare(scenario, edition, thread)
        market = signals.snapshot(journal, edition, scenario.at)
        layered = committed_view(market, committed)
        listing = finder.retrieve(requested, edition, scenario, layered)
        vetted = review.decide(listing, layered, scenario, requested)
    except Problem as invalid:
        return invalid_decision(journal, edition, role_key, message, scenario, original, mark, guarded, invalid)
    # The unconstrained leader shows what the recall favourite would have been
    # before this batch's earlier assignments consumed capacity.
    baseline = review.decide(finder.retrieve(requested, edition, scenario, market), market, scenario, requested)
    leader = baseline.allowed[0].hit.row['key'] if baseline.allowed else None
    if vetted.allowed:
        chosen = vetted.allowed[0]
        details = chosen.details
        asset = chosen.hit.row['key']
        borrower = BorrowerIntake.read(requested.facts).borrower
        committed.setdefault(asset, []).append(
            {'opens': details['opens'], 'closes': details['returns_at'], 'request': borrower})
        extra = {'outcome': 'assigned',
                 'assignment': {'asset': asset, 'opens': details['opens'], 'returns_at': details['returns_at'],
                                'clean_until': details['clean_until'], 'pick_up': details['pick_up'],
                                'score': round(chosen.value, 6),
                                'reassigned': leader is not None and leader != asset}}
    else:
        extra = {'outcome': 'waitlisted', 'assignment': None, 'displaced': leader is not None}
    return results.issue(journal, original, role_key, mark, scenario, requested, listing, vetted, extra)


def invalid_decision(journal, edition, role_key, message, scenario, original, mark, guarded, invalid):
    """One invalid borrow request must not stop the rest of the batch."""
    error = invalid.response()
    if guarded:
        head = signals.snapshot(journal, edition, scenario.at)
        return results.issue_outcome(journal, original, role_key, mark, scenario, edition, head.sequence, error)
    request = scenario.request if scenario is not None else (message.get('request') if type(message) is dict else None)
    return {'edition': edition.number, 'request': request, 'status': 'invalid',
            'outcome': 'invalid', 'assignment': None, 'error': error}
