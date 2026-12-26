"""Non-identifying, consent-gated, one-time events for the public website."""
EVENTS = frozenset({
    'avonmoor_garden_enquiry', 'avonmoor_rainwater_enquiry',
    'avonmoor_emergency_enquiry', 'avonmoor_other_enquiry',
    'avonmoor_calculator_complete', 'avonmoor_estimate_unlocked',
    'avonmoor_survey_requested',
})
COOKIE = 'avonmoor_analytics_v1'
SESSION_KEY = 'avonmoor_pending_analytics'


def _key(event):
    return SESSION_KEY + ('_contact' if event.endswith('_enquiry') else '_calculator')


def queue_event(request, event):
    if request.COOKIES.get(COOKIE) == 'allow' and not request.user.is_authenticated and event in EVENTS:
        request.session[_key(event)] = event
    else:
        request.session.pop(_key(event), None)


def take_event(request, scope):
    event = request.session.pop(SESSION_KEY + '_' + scope, '')
    if request.COOKIES.get(COOKIE) == 'allow' and not request.user.is_authenticated and event in EVENTS:
        return event
    return ''
