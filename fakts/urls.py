from django.http import HttpRequest, HttpResponse
from django.urls import re_path

from . import views

app_name = "fakts"


def index(request: HttpRequest) -> HttpResponse:
    # Render that in the index template
    raise NotImplementedError("This view is not implemented yet.")


# Basic url patterns for fakts
# App-facing API endpoints only (user-facing views are handled by React frontend)
#
# The client flow's endpoints all live under the OAuth handle now: the app
# authorization (device authorization + dynamic client registration) endpoint
# is /o/app-authorization/ (see authapp/urls.py, view in fakts/views.py), and
# the canonical fakts grant runs on the token endpoint (/o/token/) — apps poll
# it with grant_type=urn:ietf:params:oauth:grant-type:device_code, headless
# clients exchange a mandate key via urn:fakts:grant-type:mandate-key (see
# fakts/services/mandates.py), and both receive tokens + instances in one
# response.
base_urlpatterns = [
    re_path(r"^$", index, name="index"),
    re_path(r"^report/$", views.ReportView.as_view(), name="report"),
    re_path(r"^hubhealth/$", views.HubHealthView.as_view(), name="hubhealth"),
    re_path(r"^hubdelete/$", views.HubDeleteView.as_view(), name="hubdelete"),
    re_path(r"^meshkey/$", views.MeshKeyView.as_view(), name="meshkey"),
    re_path(r"^settings/$", views.SettingsView.as_view(), name="settings"),
    re_path(
        r"^servicesettings/$",
        views.ServiceSettingsView.as_view(),
        name="servicesettings",
    ),
    re_path(r"^meshstart/$", views.MeshStartChallengeView.as_view(), name="meshstart"),
    re_path(
        r"^meshchallenge/$", views.MeshChallengeView.as_view(), name="meshchallenge"
    ),
    re_path(r"^claimhub/$", views.ClaimHubView.as_view(), name="hubclaim"),
    re_path(
        r"^github/webhook/$", views.GithubWebhookView.as_view(), name="github-webhook"
    ),
    re_path(
        r"^bugshot/(?P<token>[A-Za-z0-9_-]{20,64})/$",
        views.BugReportScreenshotView.as_view(),
        name="bugshot",
    ),
]


urlpatterns = base_urlpatterns
