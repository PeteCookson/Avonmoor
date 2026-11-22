from .branches import BRANCH_META
from .models import BusinessBranch


def remembered_office_branch(request):
    """Keep global Office tools inside the branch the user selected."""

    match = request.resolver_match
    if not match or match.namespace != 'office' or match.url_name == 'dashboard':
        return {}

    branch = match.kwargs.get('branch') or request.session.get('office_branch')
    if branch not in BusinessBranch.values:
        return {}
    return {
        'branch': branch,
        'branch_meta': BRANCH_META[branch],
    }
