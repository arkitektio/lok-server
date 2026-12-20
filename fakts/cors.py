"""CORS for websites that sign in by redirect: a website an organization allowed
as a return address (``fakts.return_addresses``) exchanges its code at
``/o/token/`` from the browser, so it gets CORS on the API surfaces
(``CORS_URLS_REGEX``) as if it were in ``CORS_ALLOWED_ORIGINS``."""

from fakts import enums


def allow_return_origins(sender, request, **kwargs) -> bool:
    origin = request.headers.get("origin")
    if not origin:
        return False
    from fakts.models import ReturnAddressEntry

    return ReturnAddressEntry.objects.filter(
        kind=enums.ReturnAddressKindChoices.ORIGIN.value,
        value=origin.rstrip("/").lower(),
        status=enums.ReturnAddressStatus.ALLOWED.value,
    ).exists()


def connect() -> None:
    try:
        from corsheaders.signals import check_request_enabled
    except ImportError:  # pragma: no cover — see the CORS section of settings
        return
    check_request_enabled.connect(allow_return_origins, dispatch_uid="fakts_return_origins")
