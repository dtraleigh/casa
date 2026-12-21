"""Staff-only access for every video pipeline view."""
from functools import wraps

from django.contrib.auth.decorators import login_required, user_passes_test
from django.http import JsonResponse


def _is_staff(user):
    return user.is_staff


def staff_page(view):
    """Pages: send anyone who isn't logged-in staff to the login page, like core's views."""
    return login_required(user_passes_test(_is_staff)(view))


def staff_api(view):
    """JSON endpoints: answer 403 with a message instead of redirecting, so the
    upload script can say what happened (a login that expired mid-upload)."""
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return JsonResponse({"error": "You've been logged out. Log in again, then use Resume upload."}, status=403)
        if not request.user.is_staff:
            return JsonResponse({"error": "Only staff can upload videos."}, status=403)
        return view(request, *args, **kwargs)
    return wrapped
