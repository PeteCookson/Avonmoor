from .models import BusinessBranch


BRANCH_META = {
    BusinessBranch.GARDEN: {
        'label': 'Garden & Property',
        'short_label': 'Garden',
        'work_label': 'Work log',
        'record_label': 'Record work',
    },
    BusinessBranch.RAINWATER: {
        'label': 'Rainwater Harvesting',
        'short_label': 'Rainwater',
        'work_label': 'Jobs log',
        'record_label': 'Record job',
    },
}
