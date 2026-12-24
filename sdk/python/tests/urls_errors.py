"""Views that answer 5xx, for `test_errors`."""
import contextvars
import functools
import itertools
import logging

from django.http import HttpResponse
from django.urls import path
from django.views import View

current = contextvars.ContextVar("request_id", default="")
_ids = itertools.count(1)


def request_id_middleware(get_response):
    """Bound only while the view runs, as a product's usually is: Django logs the answer after it."""
    def middleware(request):
        if request.headers.get("X-Closed"):
            return HttpResponse(status=503)
        request.request_id = f"req-{next(_ids):04d}"
        token = current.set(request.request_id)
        try:
            return get_response(request)
        finally:
            current.reset(token)
    return middleware


def away(request):
    return HttpResponse("pat@example.org is away", status=503)


def _passes_on(view):
    @functools.wraps(view)
    def inner(*args, **kwargs):
        return view(*args, **kwargs)
    return inner


@_passes_on
def wrapped(request):
    return HttpResponse(status=502)


class Status(View):
    def get(self, request):
        return HttpResponse(status=503)


def operation(request):
    return HttpResponse(status=503)


class _PathView:
    """What django-ninja puts behind one path (`ninja.operation.PathView`)."""

    view_func = staticmethod(operation)

    def _find_operation(self, request):
        return self

    def get_view(self):
        def sync_view_wrapper(request):
            return self._find_operation(request).view_func(request)
        return sync_view_wrapper


def handled(request):
    try:
        raise KeyError("pat@example.org")
    except KeyError:
        logging.getLogger("shop.api").exception("unhandled")
    return HttpResponse(status=500)


def refused(request):
    return HttpResponse(status=404)


def fine(request):
    return HttpResponse("ok")


urlpatterns = [path(f"{name}/", view) for name, view in (
    ("away", away), ("wrapped", wrapped), ("class", Status.as_view()), ("ninja", _PathView().get_view()),
    ("handled", handled), ("refused", refused), ("fine", fine))]
