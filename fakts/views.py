import json
import logging
import secrets
import uuid
from typing import TypeVar
from urllib.parse import urlparse

from django.conf import settings
from django.http import Http404, HttpRequest, HttpResponse, JsonResponse
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views.decorators.csrf import csrf_exempt
from django.views.generic import View
from pydantic import BaseModel

from authapp.bearer import (
    InvalidBearerToken,
    audiences,
    decode_access_token,
    decode_bearer_token,
)
from authapp.throttle import (
    AUTHORIZATION_LIMIT_PER_MINUTE,
    is_throttled,
    throttled_response,
)
from authapp.views import issuer_absolute_uri, issuer_base_url
from fakts import base_models, models
from fakts.services import clients, device_codes, github, hubs, rendering, service_jwt
from fakts.services import settings as setting_services
from karakter.models import Membership, User

logger = logging.getLogger(__name__)


# --------------------------------------------------------------------------- #
# Error contract
#
# Every fakts REST error is an HTTP 4xx/5xx with a structured JSON body:
#
#     {"status": "error", "error": "<code>", "error_description": "<text>",
#      "details": <validation details when available>}
#
# ``error`` uses the OAuth / RFC 8628 vocabulary (invalid_request, invalid_grant,
# access_denied, expired_token, authorization_pending, slow_down, server_error)
# so fakts clients can branch on the same codes they already handle at the
# token endpoint. ``status: "error"`` is kept for back-compat with clients that
# only ever looked at ``status``.
# --------------------------------------------------------------------------- #

ERROR_INVALID_REQUEST = "invalid_request"
ERROR_INVALID_GRANT = "invalid_grant"
ERROR_ACCESS_DENIED = "access_denied"
ERROR_EXPIRED_TOKEN = "expired_token"
ERROR_AUTHORIZATION_PENDING = "authorization_pending"
ERROR_SLOW_DOWN = "slow_down"
ERROR_SERVER_ERROR = "server_error"
# Not OAuth vocabulary: only the hub deletion endpoint answers it.
ERROR_HUB_NOT_FOUND = "hub_not_found"


#: The pydantic model a request body is parsed into.
_Body = TypeVar("_Body", bound=BaseModel)


def _error(
    code: str,
    description: str,
    *,
    http_status: int = 400,
    details: list[dict[str, object]] | None = None,
    legacy_status: str = "error",
    **extra: object,
) -> JsonResponse:
    """Build the structured fakts error envelope (see the module comment above).

    ``legacy_status`` is the value of the back-compat ``status`` field (the mesh
    poll endpoint historically answered ``pending``/``denied``/``expired``
    there); ``extra`` keys (e.g. a legacy ``message``) are merged into the body.
    """
    body: dict[str, object] = {
        "status": legacy_status,
        "error": code,
        "error_description": description,
    }
    if details is not None:
        body["details"] = details
    body.update(extra)
    return JsonResponse(body, status=http_status)


def _parse(
    request: HttpRequest, model: type[_Body], *, error_key: str = "error"
) -> tuple[_Body, None] | tuple[None, JsonResponse]:
    """Parse the JSON request body into ``model``.

    Returns ``(instance, None)`` on success or ``(None, JsonResponse)`` — an
    HTTP 400 ``invalid_request`` envelope (with pydantic's ``errors()`` under
    ``details`` when the body parsed but failed validation) on failure.

    ``error_key`` is a legacy knob: older clients read the human text from
    ``message`` on some endpoints, so the description is mirrored there when
    asked.
    """
    try:
        payload = json.loads(request.body)
    except Exception as e:
        logger.info("Malformed JSON body: %s", e)
        return None, _error(
            ERROR_INVALID_REQUEST,
            f"Malformed request: {e}",
            **({error_key: f"Malformed request: {e}"} if error_key != "error" else {}),
        )

    try:
        return model(**payload), None
    except Exception as e:
        logger.info(
            "Request body failed validation for %s: %s",
            getattr(model, "__name__", model),
            e,
        )
        details = e.errors() if hasattr(e, "errors") else None
        if details is not None:
            # pydantic's ErrorDetails carry the original input and a ctx that may
            # hold non-JSON-serialisable exception objects; keep only the safe keys.
            details = [
                {k: v for k, v in d.items() if k in ("type", "loc", "msg")}
                for d in details
            ]
        return None, _error(
            ERROR_INVALID_REQUEST,
            f"Malformed request: {e}",
            details=details,
            **({error_key: f"Malformed request: {e}"} if error_key != "error" else {}),
        )


def _status(status: str, message: str) -> JsonResponse:
    return JsonResponse({"status": status, "message": message})


def _absolute_configure_url(template: str, base_url: str) -> str:
    """Resolve the configured `configure_url` to an **absolute** URL for the client.

    The well-known must always hand the client an absolute URL, so we resolve the
    three shapes a deployment may configure:

    - a value with a scheme (``https://host/configure/{code}``) is used verbatim;
    - a root-relative path (``/configure/{code}``) is joined to ``base_url`` (the
      deployment's base domain);
    - a bare host (``go.arkitekt.live/configure/{code}``) is promoted to ``https``.

    The literal ``{code}`` placeholder is preserved — the client substitutes it with
    the device code, so we only ever concatenate, never ``.format()`` it here.
    """
    if "://" in template:
        return template
    if template.startswith("/"):
        return base_url.rstrip("/") + template
    return "https://" + template


@method_decorator(csrf_exempt, name="dispatch")
class WellKnownFakts(View):
    """Well Known fakts Viewset (only allows get). Sends back the well known
    configuration for the fakts server, describing the endpoints for "Claim",
    "Configure", the device-code "start" and "challenge" flows, as well as the
    name and version of the Fakts Protocol."""

    def get(self, request: HttpRequest, format: str | None = None) -> HttpResponse:
        from authapp.server import (
            GRANT_TYPES_SUPPORTED,
            TOKEN_ENDPOINT_AUTH_METHODS_SUPPORTED,
        )

        # The deployment's base domain — also the base a root-relative configure_url
        # resolves against. (frontend_url is kept for back-compat but is deprecated in
        # favour of the explicit, always-absolute `configure` endpoint below.)
        base_domain = issuer_base_url(request)
        return JsonResponse(
            data=base_models.WellKnownFakts(
                name=settings.DEPLOYMENT_NAME,
                version=settings.FAKTS_PROTOCOL_VERSION,
                description=settings.DEPLOYMENT_DESCRIPTION,
                base_url=issuer_absolute_uri(request, "fakts:index"),
                frontend_url=base_domain,
                configure=_absolute_configure_url(
                    settings.DEPLOYMENT_CONFIGURE_URL, base_domain
                ),
                issuer=settings.OIDC_ISSUER,
                device_authorization_endpoint=issuer_absolute_uri(
                    request, "app_authorization"
                ),
                app_redirect_endpoint=issuer_absolute_uri(request, "app_redirect"),
                token_endpoint=issuer_absolute_uri(request, "token"),
                revocation_endpoint=issuer_absolute_uri(request, "revoke"),
                jwks_uri=issuer_absolute_uri(request, "jwks"),
                grant_types_supported=GRANT_TYPES_SUPPORTED,
                token_endpoint_auth_methods_supported=TOKEN_ENDPOINT_AUTH_METHODS_SUPPORTED,
                mesh_coord_url=settings.IONSCALE_COORD_URL,
                mesh_device_code_start=issuer_absolute_uri(request, "fakts:meshstart"),
                mesh_challenge_url=issuer_absolute_uri(request, "fakts:meshchallenge"),
                mesh_key_endpoint=issuer_absolute_uri(request, "fakts:meshkey"),
                mesh_configure=_absolute_configure_url(
                    settings.DEPLOYMENT_MESH_CONFIGURE_URL, base_domain
                ),
                hub_authorization_endpoint=issuer_absolute_uri(
                    request, "hub_authorization"
                ),
                hub_deletion_endpoint=issuer_absolute_uri(request, "fakts:hubdelete"),
                hub_claim=issuer_absolute_uri(request, "fakts:hubclaim"),
                hub_configure=_absolute_configure_url(
                    settings.DEPLOYMENT_HUB_CONFIGURE_URL, base_domain
                ),
                settings_endpoint=issuer_absolute_uri(request, "fakts:settings"),
                service_settings_endpoint=issuer_absolute_uri(
                    request, "fakts:servicesettings"
                ),
            ).model_dump()
        )


@method_decorator(csrf_exempt, name="dispatch")
class AppAuthorizationView(View):
    """The app authorization endpoint — the canonical grant's front door,
    served at /o/app-authorization/ next to the token endpoint.

    Device authorization doubling as dynamic client registration: the manifest
    in the request mints a public OAuth2 client, and the app then polls the
    OAuth2 token endpoint with
    grant_type=urn:ietf:params:oauth:grant-type:device_code as that client.

    This is a **private** endpoint, not RFC 8628 §3.1: it takes a JSON body
    carrying a manifest rather than form-encoded `client_id`, and its response
    adds `status`/`client_id` and a `verification_uri` holding a literal
    `{code}` placeholder. It is therefore advertised only in
    /.well-known/fakts, never as `device_authorization_endpoint` in the OIDC
    or RFC 8414 metadata — a generic device-flow library reading those would
    otherwise fail here on its first request. The *grant* it feeds
    (authapp.fakts_grants.FaktsDeviceCodeGrant, at /o/token/) is conforming,
    which is why the grant type stays in `grant_types_supported`."""

    def post(
        self, request: HttpRequest, *args: object, **kwargs: object
    ) -> HttpResponse:
        if is_throttled(request, "authorization", AUTHORIZATION_LIMIT_PER_MINUTE):
            return throttled_response()

        start_grant, err = _parse(request, base_models.DeviceCodeStartRequest)
        if err:
            return err

        try:
            device_code = device_codes.start_device_code(start_grant)
        except device_codes.LogoDownloadError as e:
            return _error(
                ERROR_INVALID_REQUEST,
                "Error downloading logo",
                details=[{"msg": str(e)}],
            )

        # Opportunistically reap expired, never-approved codes so their orphan
        # dynamically-registered OAuth2 clients don't accumulate.
        device_codes.purge_expired_device_codes()

        base_domain = issuer_base_url(request)
        configure_template = _absolute_configure_url(
            settings.DEPLOYMENT_CONFIGURE_URL, base_domain
        )

        return JsonResponse(
            {
                "status": "granted",
                # `device_code` is the full-entropy polling secret; `user_code`
                # is the short human-transcribable code the configure URL carries.
                "device_code": device_code.secret,
                "user_code": device_code.code,
                "client_id": device_code.client.client_id,
                "token_endpoint": issuer_absolute_uri(request, "token"),
                "verification_uri": configure_template,
                "verification_uri_complete": configure_template.replace(
                    "{code}", device_code.code
                ),
                "expires_in": device_code.get_expires_in(),
                "interval": device_code.interval,
            }
        )


@method_decorator(csrf_exempt, name="dispatch")
class AppRedirectView(View):
    """Start a sign-in by redirect, served at /o/app-redirect/: authorization
    code with PKCE for an app or website the person signs in on itself.

    Like /o/app-authorization/ it takes a manifest and registers a public
    client; the person approves on the same configure page. Approving sends
    the browser back to ``redirect_uri`` with a code, ``state`` and ``iss``,
    and the app exchanges the code (``grant_type=authorization_code`` with its
    ``code_verifier``) at the token endpoint, which answers with tokens and its
    services, as the device code's does. Nothing is polled.
    """

    def post(
        self, request: HttpRequest, *args: object, **kwargs: object
    ) -> HttpResponse:
        from fakts.return_addresses import InvalidReturn

        if is_throttled(request, "authorization", AUTHORIZATION_LIMIT_PER_MINUTE):
            return throttled_response()

        start, err = _parse(request, base_models.AppRedirectStartRequest)
        if err:
            return err

        base_domain = issuer_base_url(request)
        try:
            device_code = device_codes.start_redirect_code(start, issuer=base_domain)
        except InvalidReturn as e:
            return _error(ERROR_INVALID_REQUEST, "Invalid redirect_uri", details=[{"msg": str(e)}])
        except device_codes.LogoDownloadError as e:
            return _error(
                ERROR_INVALID_REQUEST,
                "Error downloading logo",
                details=[{"msg": str(e)}],
            )

        device_codes.purge_expired_device_codes()
        device_codes.purge_spent_redirect_codes()

        configure_template = _absolute_configure_url(
            settings.DEPLOYMENT_CONFIGURE_URL, base_domain
        )
        return JsonResponse(
            {
                "status": "granted",
                "client_id": device_code.client.client_id,
                "authorization_url": configure_template.replace("{code}", device_code.code),
                "token_endpoint": issuer_absolute_uri(request, "token"),
                "issuer": base_domain,
                "expires_in": device_code.get_expires_in(),
            }
        )


@method_decorator(csrf_exempt, name="dispatch")
class HubAuthorizationView(View):
    """The hub authorization endpoint — the canonical grant's front door for
    whole-hub provisioning, served at /o/hub-authorization/.

    Same shape as app authorization: the hub manifest dynamically registers a
    public OAuth2 client alongside the staged code; a human accepts in kontrol
    (creating the hub inside an organization); the hub server then polls the
    token endpoint with the device-code grant and receives tokens + its
    rendered hub config in one response."""

    def post(
        self, request: HttpRequest, *args: object, **kwargs: object
    ) -> HttpResponse:
        if is_throttled(request, "authorization", AUTHORIZATION_LIMIT_PER_MINUTE):
            return throttled_response()

        start_grant, err = _parse(request, base_models.HubStartRequest)
        if err:
            return err

        try:
            device_code = device_codes.start_hub_device_code(start_grant)
        except device_codes.LogoDownloadError as e:
            return _error(
                ERROR_INVALID_REQUEST,
                "Error downloading logo",
                details=[{"msg": str(e)}],
            )

        device_codes.purge_expired_device_codes()

        base_domain = issuer_base_url(request)
        configure_template = _absolute_configure_url(
            settings.DEPLOYMENT_HUB_CONFIGURE_URL, base_domain
        )

        return JsonResponse(
            {
                "status": "granted",
                "device_code": device_code.secret,
                "user_code": device_code.code,
                "client_id": device_code.client.client_id,
                "token_endpoint": issuer_absolute_uri(request, "token"),
                "verification_uri": configure_template,
                "verification_uri_complete": configure_template.replace(
                    "{code}", device_code.code
                ),
                "expires_in": device_code.get_expires_in(),
                "interval": device_code.interval,
            }
        )


@method_decorator(csrf_exempt, name="dispatch")
class MeshStartChallengeView(View):
    """Start endpoint for the mesh device-code flow (a machine joining an org mesh)."""

    def post(
        self, request: HttpRequest, *args: object, **kwargs: object
    ) -> HttpResponse:
        # Same anonymous brute-force surface as app authorization; same budget.
        if is_throttled(request, "authorization", AUTHORIZATION_LIMIT_PER_MINUTE):
            return throttled_response()

        start_grant, err = _parse(request, base_models.MeshDeviceCodeStartRequest)
        if err:
            return err

        try:
            device_code = device_codes.start_mesh_device_code(start_grant)
        except Exception as e:
            logger.warning("Could not stage mesh device code: %s", e, exc_info=True)
            return _error(
                ERROR_INVALID_REQUEST, f"Could not start the mesh device-code flow: {e}"
            )

        return JsonResponse(
            {
                "status": "granted",
                "code": device_code.code,
                "challenge": device_code.challenge_code,
            }
        )


@method_decorator(csrf_exempt, name="dispatch")
class MeshChallengeView(View):
    """Poll endpoint for the mesh device-code flow.

    The mesh flow stays outside the OAuth token endpoint: the minted result is
    an ``IonscaleAuthKey`` (a tailnet pre-auth key, not an OAuth token) and the
    machine needs the coordination URL and the authorized machine name.
    """

    def post(
        self, request: HttpRequest, *args: object, **kwargs: object
    ) -> HttpResponse:
        # Polling a secret challenge code is the brute-force target of this flow.
        if is_throttled(request, "authorization", AUTHORIZATION_LIMIT_PER_MINUTE):
            return throttled_response()

        challenge, err = _parse(request, base_models.DeviceCodeChallengeRequest)
        if err:
            return err

        try:
            device_code = models.MeshDeviceCode.objects.select_related("auth_key").get(
                challenge_code=challenge.code
            )
        except models.MeshDeviceCode.DoesNotExist:
            # Unknown *or already burned* — a granted code is single-use.
            return _error(ERROR_INVALID_GRANT, "Challenge does not exist")

        if timezone.now() > device_code.expires_at:
            device_code.delete()
            # RFC 8628 vocabulary; the legacy ``status`` keeps its old value.
            return _error(
                ERROR_EXPIRED_TOKEN,
                "The user has not given an answer in enough time",
                legacy_status="expired",
                message="The user has not given an answer in enough time",
            )

        if device_code.denied:
            device_code.delete()
            return _error(
                ERROR_ACCESS_DENIED,
                "The user has denied the request",
                legacy_status="denied",
                message="The user has denied the request",
            )

        auth_key = device_code.auth_key
        if auth_key:
            response = JsonResponse(
                {
                    "status": "granted",
                    "ionscale_auth_key": auth_key.key,
                    "ionscale_coord_url": settings.IONSCALE_COORD_URL,
                    "machine_name": device_code.machine_name,
                    # Whether it was let in as a peer relay (it may have asked
                    # and been let in as a plain machine).
                    "relay": device_code.relay,
                }
            )
            # Single-use: burn the code once it has yielded its key (mirrors the
            # device-code grant at the token endpoint). The minted auth key is
            # not touched — ``MeshDeviceCode.auth_key`` is SET_NULL the other way.
            device_code.delete()
            return response

        return _error(
            ERROR_AUTHORIZATION_PENDING,
            "User has not verified the challenge",
            legacy_status="pending",
            message="User has not verified the challenge",
        )


@method_decorator(csrf_exempt, name="dispatch")
class ClaimHubView(View):
    """Retrieve a hub faktsclaim given a hub token."""

    def post(
        self, request: HttpRequest, *args: object, **kwargs: object
    ) -> HttpResponse:
        # The hub token is a long-lived bearer secret; make guessing it expensive.
        if is_throttled(request, "claim", AUTHORIZATION_LIMIT_PER_MINUTE):
            return throttled_response()

        claim, err = _parse(
            request, base_models.ServerClaimRequest, error_key="message"
        )
        if err:
            return err

        # ``Hub.token`` is unique, so the indexed lookup finds at most one row;
        # the constant-time compare on top just avoids leaking anything through
        # the equality check itself.
        hub = (
            models.Hub.objects.filter(token=claim.token)
            .select_related("organization")
            .first()
        )
        if hub is None or not secrets.compare_digest(str(hub.token), str(claim.token)):
            return _error(
                ERROR_INVALID_GRANT,
                "No Hub found for this token",
                message="No Hub found for this token",
            )

        try:
            context = rendering.create_serverlinking_context(request, hub, claim)
            config = rendering.render_server_fakts(hub, context)
            return JsonResponse({"status": "granted", "config": config.model_dump()})
        except Exception:
            logger.exception("Rendering the server fakts for hub %s failed", hub.pk)
            return _error(
                ERROR_SERVER_ERROR,
                "Error creating configuration",
                http_status=500,
                message="Error creating configuration",
            )


@method_decorator(csrf_exempt, name="dispatch")
class ReportView(View):
    """Record a client's self-report (functional flag + alias reports).

    Authenticated with the client's Bearer access token — the JWT's `client_id`
    claim identifies the reporting client."""

    def post(
        self, request: HttpRequest, *args: object, **kwargs: object
    ) -> HttpResponse:
        try:
            claims = decode_bearer_token(request)
        except InvalidBearerToken as e:
            return _error(ERROR_INVALID_GRANT, str(e), http_status=401, message=str(e))

        claim, err = _parse(request, base_models.ReportRequest, error_key="message")
        if err:
            return err

        try:
            client = models.Client.objects.get(client_id=claims.get("client_id"))
            clients.report_client(client, claim)
            return _status("reported", "Report processed successfully")
        except models.Client.DoesNotExist:
            return _error(
                ERROR_INVALID_GRANT,
                "No client found for this token",
                http_status=401,
                message="No client found for this token",
            )
        except Exception:
            logger.exception(
                "Processing the self-report of client %s failed",
                claims.get("client_id"),
            )
            return _error(
                ERROR_SERVER_ERROR,
                "Error processing report",
                http_status=500,
                message="Error processing report",
            )


@method_decorator(csrf_exempt, name="dispatch")
class HubHealthView(View):
    """A hub's health callback (``HubHealthReport``): the hub calls us on a timer,
    and the answer tells it when to call next (``next_report_in``, seconds).

    Authenticated with the hub's own Bearer access token (the one its
    device-code grant and refresh chain yield) — the JWT's `client_id` claim
    must be a hub identity."""

    def post(
        self, request: HttpRequest, *args: object, **kwargs: object
    ) -> HttpResponse:
        try:
            claims = decode_bearer_token(request)
        except InvalidBearerToken as e:
            return _error(ERROR_INVALID_GRANT, str(e), http_status=401, message=str(e))

        hub = models.Hub.objects.filter(
            client__client_id=claims.get("client_id")
        ).first()
        if hub is None:
            return _error(
                ERROR_INVALID_GRANT,
                "No hub found for this token",
                http_status=401,
                message="No hub found for this token",
            )

        report, err = _parse(request, base_models.HubHealthReport, error_key="message")
        if err:
            return err

        try:
            hubs.report_hub_health(hub, report)
        except Exception:
            logger.exception("Processing the health report of hub %s failed", hub.pk)
            return _error(
                ERROR_SERVER_ERROR,
                "Error processing health report",
                http_status=500,
                message="Error processing health report",
            )
        return JsonResponse(
            {
                "status": "reported",
                "message": "Health report processed successfully",
                "next_report_in": getattr(settings, "HUB_HEALTH_INTERVAL", 60),
            }
        )


@method_decorator(csrf_exempt, name="dispatch")
class MeshKeyView(View):
    """A client asking for a fresh key to the mesh sidecar it was already granted.

    For an app or hub that lost its mesh state and must register its node again:
    it authenticates with its own Bearer access token and gets the ``mesh``
    member the initial device-code response carried. Nothing is granted here
    that an approval did not grant before (see ``hubs.renew_mesh_key``)."""

    # reason -> (http status, error code)
    REFUSALS = {
        "not_live": (401, ERROR_INVALID_GRANT),
        "not_enrolled": (403, ERROR_ACCESS_DENIED),
        "throttled": (429, ERROR_SLOW_DOWN),
        "connected": (409, ERROR_ACCESS_DENIED),
    }

    def post(
        self, request: HttpRequest, *args: object, **kwargs: object
    ) -> HttpResponse:
        try:
            claims = decode_bearer_token(request)
        except InvalidBearerToken as e:
            return _error(ERROR_INVALID_GRANT, str(e), http_status=401, message=str(e))

        client = (
            models.Client.objects.select_related(
                "organization", "membership__user", "release__app", "node"
            )
            .filter(client_id=claims.get("client_id"))
            .first()
        )
        if client is None:
            return _error(
                ERROR_INVALID_GRANT,
                "No client found for this token",
                http_status=401,
                message="No client found for this token",
            )

        try:
            key = hubs.renew_mesh_key(client)
        except hubs.MeshKeyRefused as e:
            http_status, code = self.REFUSALS[e.reason]
            return _error(
                code, str(e), http_status=http_status, message=str(e), reason=e.reason
            )
        except Exception:
            logger.exception(
                "Renewing the mesh key of client %s failed", client.client_id
            )
            return _error(
                ERROR_SERVER_ERROR,
                "Error issuing a mesh key",
                http_status=500,
                message="Error issuing a mesh key",
            )
        return JsonResponse(
            {
                "status": "granted",
                "mesh": base_models.MeshClaim(
                    ionscale_auth_key=key.key,
                    ionscale_coord_url=settings.IONSCALE_COORD_URL,
                ).model_dump(),
            }
        )


@method_decorator(csrf_exempt, name="dispatch")
class SettingsView(View):
    """An app's setting values: exactly the slots of its approved manifest, by its Bearer access token."""

    def post(
        self, request: HttpRequest, *args: object, **kwargs: object
    ) -> HttpResponse:
        try:
            claims = decode_bearer_token(request)
        except InvalidBearerToken as e:
            return _error(ERROR_INVALID_GRANT, str(e), http_status=401)
        try:
            client = models.Client.for_token_client_id(
                str(claims.get("client_id")),
                models.Client.objects.select_related("membership__user"),
            )
        except models.Client.DoesNotExist:
            client = None
        if client is None or client.membership_id is None:
            return _error(
                ERROR_INVALID_GRANT, "No client found for this token", http_status=401
            )
        resolved = setting_services.resolve_client(client)
        return JsonResponse({"values": resolved.values, "missing": resolved.missing})


@method_decorator(csrf_exempt, name="dispatch")
class ServiceSettingsView(View):
    """A service instance reading a user's values of the slots its release declares.

    The instance signs the request (``Authorization: RekuestService <jwt>``) and sends
    the user's access token, which must name the instance (``aud``) in its hub (``hub``).
    """

    TTL = 300

    def post(
        self, request: HttpRequest, *args: object, **kwargs: object
    ) -> HttpResponse:
        body = request.body
        try:
            service_token = service_jwt.parse(request.headers.get("Authorization"))
        except service_jwt.ServiceTokenInvalid as e:
            return _error(ERROR_INVALID_GRANT, str(e), http_status=401)
        ask, err = _parse(request, base_models.ServiceSettingsRequest)
        if ask is None:
            # _parse returns the body or the error response, never neither.
            return err or _error(ERROR_INVALID_REQUEST, "No settings request")
        try:
            user_claims = decode_access_token(ask.token)
            hub_uid = uuid.UUID(str(service_token.hub))
            token_hub = uuid.UUID(str(user_claims.get("hub")))
        except (InvalidBearerToken, ValueError) as e:
            return _error(ERROR_INVALID_GRANT, f"Invalid token: {e}", http_status=401)

        # A hub's uid is unique per organization: the user's token says which one.
        instance = (
            models.ServiceInstance.objects.select_related("hub", "release")
            .filter(
                instance_id=service_token.issuer,
                hub__uid=hub_uid,
                hub__organization_id=user_claims.get("org"),
            )
            .first()
        )
        if instance is None or not instance.public_key:
            return _error(
                ERROR_INVALID_GRANT, "No instance found for this token", http_status=401
            )
        try:
            service_jwt.verify(
                service_token,
                instance.public_key,
                method=request.method or "POST",
                paths={
                    request.path,
                    request.path_info,
                    urlparse(
                        issuer_absolute_uri(request, "fakts:servicesettings")
                    ).path,
                },
                body=body,
            )
        except service_jwt.ServiceTokenInvalid as e:
            return _error(ERROR_INVALID_GRANT, str(e), http_status=401)

        # Every service of the user's app is in its aud: only this one, in its own hub, may read.
        if instance.instance_id not in audiences(user_claims) or token_hub != hub_uid:
            return _error(
                ERROR_ACCESS_DENIED,
                "The user's token is not for this service",
                http_status=403,
            )
        user = User.objects.filter(pk=user_claims.get("sub"), is_active=True).first()
        if (
            user is None
            or not Membership.objects.filter(
                user=user, organization_id=instance.organization_id
            ).exists()
        ):
            return _error(ERROR_ACCESS_DENIED, "Unknown user", http_status=403)

        try:
            resolved = setting_services.resolve_instance(instance, user, ask.keys)
        except KeyError as e:
            return _error(
                ERROR_INVALID_REQUEST,
                f"The service declares no setting(s) {e.args[0]}",
            )
        return JsonResponse(
            {
                "values": resolved.values,
                "missing": resolved.missing,
                "ttl": self.TTL,
                "version": resolved.version,
            }
        )


@method_decorator(csrf_exempt, name="dispatch")
class HubDeleteView(View):
    """A hub removing itself: what it calls when it is being destroyed.

    Authenticated like the health callback, with the hub's own Bearer access
    token. Deleting the hub takes its identity client, its mesh key and its
    mesh nodes with it (see ``karakter.signals``).

    A token that names no hub is a 404 ``hub_not_found`` rather than a 401: the
    caller tells "already removed" from "refused" by it, and from a server that
    has no such route by the error code."""

    def post(
        self, request: HttpRequest, *args: object, **kwargs: object
    ) -> HttpResponse:
        try:
            claims = decode_bearer_token(request)
        except InvalidBearerToken as e:
            return _error(ERROR_INVALID_GRANT, str(e), http_status=401, message=str(e))

        hub = models.Hub.objects.filter(
            client__client_id=claims.get("client_id")
        ).first()
        if hub is None:
            return _error(
                ERROR_HUB_NOT_FOUND,
                "No hub found for this token",
                http_status=404,
                message="No hub found for this token",
            )

        try:
            hub.delete()
        except Exception:
            logger.exception("Deleting hub %s on its own request failed", hub.pk)
            return _error(
                ERROR_SERVER_ERROR,
                "Error deleting hub",
                http_status=500,
                message="Error deleting hub",
            )
        return JsonResponse({"status": "deleted", "message": "Hub deleted"})


@method_decorator(csrf_exempt, name="dispatch")
class GithubWebhookView(View):
    """Deliveries of lok's GitHub App. Only ``issues`` events matter: an issue lok
    opened from a bug report was closed or reopened, and the report follows.

    Authenticated by the App's webhook secret (``X-Hub-Signature-256``)."""

    def post(
        self, request: HttpRequest, *args: object, **kwargs: object
    ) -> HttpResponse:
        if not github.signature_is_valid(
            request.body, request.headers.get("X-Hub-Signature-256")
        ):
            return JsonResponse(
                {"status": "error", "error": "invalid_signature"}, status=401
            )
        event = request.headers.get("X-GitHub-Event")
        if event == "ping":
            return JsonResponse({"status": "pong"})
        if event != "issues":
            return HttpResponse(status=204)
        try:
            payload = json.loads(request.body)
        except ValueError:
            return JsonResponse(
                {"status": "error", "error": "invalid_request"}, status=400
            )
        changed = github.apply_issue_event(payload if isinstance(payload, dict) else {})
        return JsonResponse({"status": "ok", "changed": changed})


class BugReportScreenshotView(View):
    """The screenshot of a bug report an admin forwarded to GitHub *with* its
    screenshot. Served without sign-in, so the issue can show it; the token is
    unguessable and exists only after that explicit choice. Deleting the report,
    or taking the forward back, ends it."""

    def get(
        self, request: HttpRequest, token: str, *args: object, **kwargs: object
    ) -> HttpResponse:
        report = (
            models.BugReport.objects.filter(screenshot_token=token)
            .only("screenshot", "screenshot_content_type")
            .first()
        )
        if (
            report is None
            or not report.screenshot
            or report.screenshot_content_type
            not in ("image/jpeg", "image/png", "image/webp")
        ):
            raise Http404()
        response = HttpResponse(
            bytes(report.screenshot), content_type=report.screenshot_content_type
        )
        response["X-Content-Type-Options"] = "nosniff"
        response["Content-Security-Policy"] = "default-src 'none'"
        response["Cache-Control"] = "public, max-age=3600"
        return response
