from django.http import JsonResponse


def failure(request, reason=""):
    return JsonResponse(
        {
            "code": "csrf_failed",
            "detail": "Refresh this page before submitting again.",
            "fields": {},
        },
        status=403,
    )
