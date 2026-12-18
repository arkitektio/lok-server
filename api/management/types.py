import datetime
from enum import Enum
from typing import Any, NoReturn, Optional, TypeVar, cast

import kante
import strawberry
import strawberry_django
from allauth.socialaccount import models as smodels
from django.conf import settings
from django.contrib.auth import get_user_model
from django.db.models import Model, Q, QuerySet
from kante.types import Info
from pydantic import ValidationError as PydanticValidationError
from strawberry.experimental import pydantic
from strawberry.scalars import JSON

from api.management import enums, filters, scalars
from api.management.authz import (
    as_model,
    get_user,
    is_owner_or_admin,
    owner_or_admin_q,
)
from fakts import base_models
from fakts import enums as fakts_enums
from fakts import filters as fakts_filters
from fakts import models as fakts_models
from fakts import scalars as fakts_scalars
from fakts.services import versions
from ionscale.base_models import Machine
from ionscale.repo import get_ionscale_repo
from karakter import filters as karakter_filters
from karakter import models
from karakter.collaboration_grants import full_member_q, is_full_member
from karakter.datalayer import get_current_datalayer

#: The row a scoped list is about.
_M = TypeVar("_M", bound=Model)

#: What a mesh sidecar belongs to: an app enrollment or a hub.
SidecarOwner = fakts_models.AppMeshEnrollment | fakts_models.Hub


def build_prescoper(field: str = "organization") -> NoReturn:
    """Deliberately absent: use `karakter.types.build_prescoper`.

    A no-op copy used to live here under the same name as the real scoping
    helper, returning the queryset unchanged. Nothing called it, but any future
    `create_stats_type(..., prescope=build_prescoper(...))` in this module would
    have aggregated across every tenant while reading as if it were scoped.
    """
    raise NotImplementedError(
        "api.management.types.build_prescoper was a no-op. Import "
        "karakter.types.build_prescoper (or write real scoping) instead."
    )


def _caller(info: Info) -> models.User | None:
    """The authenticated caller, or ``None``.

    Field resolvers on types reachable from the public ``inviteByCode`` root run
    for anonymous visitors too, and reading ``request.user`` raises on kante's
    ``UniversalRequest`` when no principal was set — so this never raises and
    fails closed (``None``) instead.
    """
    try:
        user = info.context.request.user
    except Exception:
        return None
    if user is None or not getattr(user, "is_authenticated", False):
        return None
    # AUTH_USER_MODEL: the principal is a karakter User.
    return cast(models.User, user)


def _can_see_user_details(info: Info, target: models.User) -> bool:
    """Whether the caller may read ``target``'s personal details.

    Mirrors the ``friends`` scoping in ``ManagementUser.get_queryset``: the user
    themselves, or anyone who shares an organization with them. ``get_queryset``
    only runs for list fields — a forward FK hop (``createdBy { email }``,
    ``membership { user { email } }``) reaches the type unscoped, so the
    per-field gate is what actually protects the data.
    """
    caller = _caller(info)
    if caller is None:
        return False
    if caller.id == target.id:
        return True
    request = getattr(info.context, "request", None)
    cache = getattr(request, "_lok_visible_user_ids", None)
    if cache is None:
        cache = {}
        try:
            request._lok_visible_user_ids = cache
        except Exception:
            pass
    key = (caller.id, target.id)
    if key not in cache:
        # Only a full member sees their colleagues; someone with just shared
        # objects (a scoped membership) sees nobody through it.
        cache[key] = models.User.objects.filter(
            Q(id=target.id) & full_member_q("memberships__organization", caller)
        ).exists()
    return cache[key]


def _hidden_hubs(info: Info) -> QuerySet:
    """The hubs hidden from the caller (a subquery; fakts.services.hub_visibility)."""
    from fakts.services.hub_visibility import hidden_hub_ids

    return hidden_hub_ids(info.context.request.user)


def _hidden_hub_for(
    info: Info, hub: fakts_models.Hub | None
) -> fakts_models.Hub | None:
    """``hub``, or None when it is hidden from the caller: for single-object hub fields."""
    if hub is None:
        return None
    return None if _hidden_hubs(info).filter(hub_id=hub.pk).exists() else hub


def _membership_scoped(queryset: QuerySet[_M], info: Info, path: str) -> QuerySet[_M]:
    """Filter ``queryset`` to rows whose organization (reached via ``path``) the
    caller belongs to. ``path`` is the ORM lookup from the row to its
    organization, e.g. ``"organization"`` or ``"instance__organization"``."""
    return queryset.filter(full_member_q(path, info.context.request.user)).distinct()


@strawberry_django.type(
    models.Group,
    filters=karakter_filters.GroupFilter,
    pagination=True,
    description="""
A Group is the base unit of Role Based Access Control. A Group can have many users and many permissions. A user can have many groups. A user with a group that has a permission can perform the action that the permission allows.
Groups are propagated to the respecting subservices. Permissions are not. Each subservice has to define its own permissions and mappings to groups.
""",
)
class ManagementGroup:
    id: strawberry.ID
    name: str
    profile: Optional["ManagementGroupProfile"]

    @strawberry_django.field(description="The users that are in the group")
    def users(self, info: Info) -> list["ManagementUser"]:
        return models.User.objects.filter(groups=self)


@strawberry_django.type(models.MediaStore)
class ManagementMediaStore:
    id: strawberry.ID
    path: str | None
    bucket: str
    key: str

    @strawberry_django.field()
    def presigned_url(self, info: Info, host: str | None = None) -> str:
        datalayer = get_current_datalayer()
        return cast(models.MediaStore, self).get_presigned_url(
            info, datalayer=datalayer, host=host
        )


@strawberry_django.type(
    models.User,
    ordering=filters.ManagementUserOrdering,
    filters=karakter_filters.UserFilter,
    pagination=True,
    description="""
A User is a person that can log in to the system. They are uniquely identified by their username.
And can have an email address associated with them (but don't have to).

A user can be assigned to groups and has a profile that can be used to display information about them.
Detail information about a user can be found in the profile.

All users can have social accounts associated with them. These are used to authenticate the user with external services,
such as ORCID or GitHub.

""",
)
class ManagementUser:
    id: strawberry.ID
    username: str
    groups: list[ManagementGroup]
    memberships: list["ManagementMembership"] = strawberry_django.field(
        description="The memberships of the user in organizations"
    )
    profile: "ManagementProfile"

    @strawberry_django.field(
        description="A short-lived URL of the user's avatar (`profile.avatar`), if they have one."
    )
    def avatar(self, info: Info) -> str | None:
        store = cast(models.User, self).avatar
        return (
            store.get_presigned_url(info, datalayer=get_current_datalayer())
            if store
            else None
        )

    com_channels: list["ManagementComChannel"] = strawberry_django.field(
        description="The communication channels that the user has"
    )

    @strawberry_django.field(
        description="The user's email address. Only returned to the user themselves and to people who share an organization with them.",
        only=["email"],
    )
    def email(self, info: Info) -> str | None:
        """Gate personal details on the `friends` relationship.

        `get_queryset` below scopes *listings*, but it does not run on FK
        traversal — and `inviteByCode` is a deliberately public root field, so an
        anonymous visitor holding a public invite code could read the inviter's
        email through `createdBy { email }`. The kontrol invite page renders
        `username` and the avatar, never the email, so this costs the SPA nothing.
        """
        if not _can_see_user_details(info, self):
            return None
        return self.email

    @strawberry_django.field(
        description="The user's first name. Only returned to the user themselves and to people who share an organization with them.",
        only=["first_name"],
    )
    def first_name(self, info: Info) -> str | None:
        if not _can_see_user_details(info, self):
            return None
        return self.first_name

    @strawberry_django.field(
        description="The user's last name. Only returned to the user themselves and to people who share an organization with them.",
        only=["last_name"],
    )
    def last_name(self, info: Info) -> str | None:
        if not _can_see_user_details(info, self):
            return None
        return self.last_name

    @strawberry_django.field(
        description="The social (external login) accounts linked to this user. Only the user themselves can see their own; empty for everyone else."
    )
    def social_accounts(self, info: Info) -> list["ManagementSocialAccount"]:
        caller = _caller(info)
        if caller is None or caller.id != self.id:
            return []
        return smodels.SocialAccount.objects.filter(user_id=self.id)

    @classmethod
    def get_queryset(
        cls, queryset: QuerySet[models.User], info: Info, **kwargs: Any
    ) -> QuerySet[models.User]:
        """Restrict user listings to people the caller shares an organization with.

        This type exposes `email`, real names, `memberships` and `com_channels`,
        and backs the root `friends` field — which, unscoped, was a directory dump
        of every user in the deployment to anyone who registered an account
        (signup is open and `ACCOUNT_EMAIL_VERIFICATION` defaults to "none").

        Scoped the same way as `ManagementOrganization`: any organization the
        caller is a member of, not just their active one, so a user legitimately
        in several organizations still sees all their colleagues.
        """
        user = info.context.request.user
        return queryset.filter(
            full_member_q("memberships__organization", user)
        ).distinct()


@strawberry_django.type(
    models.Profile,
    filters=karakter_filters.ProfileFilter,
    pagination=True,
    description="""
A Profile of a User. A Profile can be used to display personalied information about a user.

""",
)
class ManagementProfile:
    id: strawberry.ID
    bio: str | None = strawberry.field(description="A short bio of the user")
    name: str | None = strawberry.field(description="The name of the user")
    avatar: ManagementMediaStore | None = strawberry.field(
        description="The avatar of the user"
    )
    banner: ManagementMediaStore | None = strawberry.field(
        description="The banner of the user"
    )
    public_link_preview: bool = strawberry.field(
        description="Whether the user opted in to being shown, by name and picture, on link pages for links they shared."
    )


@strawberry_django.type(
    models.OrganizationProfile,
    filters=karakter_filters.OrganizationFilter,
    pagination=True,
    description="""
A Profile of an Organization. A Profile can be used to display personalised information about an organization.

""",
)
class ManagementOrganizationProfile:
    id: strawberry.ID
    organization: "ManagementOrganization"
    bio: str | None = strawberry.field(description="A short bio of the organization")
    name: str | None = strawberry.field(
        description="The display name of the organization"
    )
    avatar: ManagementMediaStore | None = strawberry.field(
        description="The avatar of the organization"
    )
    banner: ManagementMediaStore | None = strawberry.field(
        description="The banner of the organization"
    )


@strawberry_django.type(
    models.GroupProfile,
    filters=karakter_filters.GroupProfileFilter,
    pagination=True,
    description="""
A Profile of a Group. A Profile can be used to display personalised information about a group.

""",
)
class ManagementGroupProfile:
    id: strawberry.ID
    bio: str | None = strawberry.field(description="A short bio of the group")
    name: str | None = strawberry.field(description="The name of the group")
    avatar: ManagementMediaStore | None = strawberry.field(
        description="The avatar of the group"
    )


@strawberry_django.interface(
    smodels.SocialAccount,
    description="""
A Social Account is an account that is associated with a user. It can be used to authenticate the user with external services. It
can be used to store extra data about the user that is specific to the provider. We provide typed access to the extra data for
some providers. For others we provide a generic json field that can be used to store arbitrary data. Generic accounts are
always available, but typed accounts are only available for some providers.
""",
)
class ManagementSocialAccount:
    id: strawberry.ID
    provider: str = strawberry.field(
        description="The provider of the account. This can be used to determine the type of the account."
    )
    uid: str = strawberry.field(
        description="The unique identifier of the account. This is unique for the provider."
    )
    extra_data: scalars.ExtraData = strawberry.field(
        description="Extra data that is specific to the provider. This is a json field and can be used to store arbitrary data."
    )

    @classmethod
    def get_queryset(
        cls, queryset: QuerySet[smodels.SocialAccount], info: Info
    ) -> QuerySet[smodels.SocialAccount]:
        return queryset.filter(user=info.context.request.user)


@strawberry.type(
    description="""The ORCID Identifier of a user. This is a unique identifier that is used to identify a user on the ORCID service. It is composed of a uri, a path and a host."""
)
class ManagementOrcidIdentifier:
    uri: str = strawberry.field(description="The uri of the identifier")
    path: str = strawberry.field(description="The path of the identifier")
    host: str = strawberry.field(description="The host of the identifier")


@strawberry.type(
    description="""The ORCID Preferences of a user. This is a set of preferences that are specific to the ORCID service. Currently only the locale is supported."""
)
class ManagementOrcidPreferences:
    locale: str = strawberry.field(
        description="The locale of the user. This is used to determine the language of the ORCID service."
    )


@strawberry.type(description="""Assoiated OridReseracher Result""")
class ManagementOrcidResearcherURLS:
    path: str
    urls: list[str]


@strawberry.type()
class ManagementOrcidAddresses:
    path: str
    addresses: list[str]


@strawberry.type()
class ManagementOrcidPerson:
    researcher_urls: list[str]
    addresses: list[str]


@strawberry.type()
class ManagementOrcidActivities:
    educations: list[str]


@strawberry_django.type(
    smodels.SocialAccount,
    filters=karakter_filters.SocialAccountFilter,
    pagination=True,
    description="""
An ORCID Account is a Social Account that maps to an ORCID Account. It provides information about the
user that is specific to the ORCID service. This includes the ORCID Identifier, the ORCID Preferences and
the ORCID Person. The ORCID Person contains information about the user that is specific to the ORCID service.
This includes the ORCID Activities, the ORCID Researcher URLs and the ORCID Addresses.

""",
)
class ManagementOrcidAccount(ManagementSocialAccount):
    @strawberry_django.field(
        description="The ORCID Identifier of the user. The UID of the account is the same as the path of the identifier."
    )
    def identifier(self) -> ManagementOrcidIdentifier | None:
        data = (self.extra_data or {}).get("orcid-identifier")
        if not isinstance(data, dict):
            return None
        try:
            return ManagementOrcidIdentifier(
                uri=data["uri"], path=data["path"], host=data["host"]
            )
        except (KeyError, TypeError):
            return None

    @strawberry_django.field(
        description="Information about the person that is specific to the ORCID service."
    )
    def person(self) -> ManagementOrcidPerson | None:
        person = self.extra_data.get("person", None)
        if not person:
            return None

        researcher_urls = self.extra_data.get("researcher-urls", {}).get(
            "researcher-urls", []
        )
        addresses = self.extra_data.get("addresses", {}).get("addresses", [])

        return ManagementOrcidPerson(
            researcher_urls=researcher_urls, addresses=addresses
        )

    @staticmethod
    def is_type_of(ob: object, info: Info) -> bool:
        return ob.provider == "orcid"


@strawberry_django.type(
    smodels.SocialAccount,
    filters=karakter_filters.SocialAccountFilter,
    pagination=True,
    description="""
The Github Account is a Social Account that maps to a Github Account. It provides information about the
user that is specific to the Github service. This includes the Github Identifier.

""",
)
class ManagementGithubAccount(ManagementSocialAccount):
    @strawberry_django.field(
        description="Not available for GitHub accounts; always null."
    )
    def identifier(self) -> str | None:
        return None

    @staticmethod
    def is_type_of(ob: object, info: Info) -> bool:
        return ob.provider == "github"


@strawberry_django.type(
    smodels.SocialAccount,
    filters=karakter_filters.SocialAccountFilter,
    pagination=True,
    description="""
The Generic Account is a Social Account that maps to a generic account. It provides information about the
user that is specific to the provider. This includes untyped extra data.

""",
)
class ManagementGenericAccount(ManagementSocialAccount):
    extra_data: scalars.ExtraData

    @staticmethod
    def is_type_of(ob: object, info: Info) -> bool:
        return ob.provider != "orcid"


@strawberry_django.type(
    smodels.SocialAccount,
    pagination=True,
    description="""
The Google Account is a Social Account that maps to a Google Account. It provides information about the
user that is specific to the Google service.

""",
)
class ManagementGoogleAccount(ManagementSocialAccount):
    extra_data: scalars.ExtraData

    @staticmethod
    def is_type_of(ob: object, info: Info) -> bool:
        return ob.provider == "google"


@strawberry.type(description="""A Communication""")
class ManagementCommunication:
    channel: strawberry.ID


@strawberry_django.type(
    models.SystemMessage,
    filters=filters.ManagementSystemMessageFilter,
    pagination=True,
    description="""
A System Message is a message that is sent to a user. 
It can be used to notify the user of important events or to request their attention.
System messages can use Rekuest Hooks as actions to allow the user to interact with the message.


""",
)
class ManagementSystemMessage:
    id: strawberry.ID
    title: str
    message: str
    action: str
    user: ManagementUser


@strawberry_django.type(
    models.Role,
    filters=filters.ManagementRoleFilter,
    ordering=filters.ManagementRoleOrdering,
    pagination=True,
    description="""A Role is a set of permissions that can be assigned to a user. It is used to define what a user can do in the system.""",
)
class ManagementRole:
    id: strawberry.ID
    identifier: str
    organization: "ManagementOrganization"
    creating_instance: Optional["ManagementServiceInstance"]
    is_builtin: bool = strawberry.field(
        description="If this role is a built-in role that cannot be deleted (admin)"
    )
    is_admin_role: bool = strawberry.field(
        description="The role lets a member do everything in the service declaring it. Lok gives it to the organization's owner and admins."
    )
    is_default_role: bool = strawberry.field(
        description="Every full member holds the role, unless an admin took it away."
    )
    memberships: list["ManagementMembership"] = strawberry_django.field(
        description="The memberships that have this role"
    )
    used_by: list["ManagementServiceInstance"] = strawberry_django.field(
        description="The service instances that use this role"
    )

    @kante.django_field()
    def description(self, info: Info) -> "str":
        return self.description or self.identifier

    @classmethod
    def get_queryset(
        cls, queryset: QuerySet[models.Role], info: Info
    ) -> QuerySet[models.Role]:
        return queryset.filter(
            full_member_q("organization", info.context.request.user)
        ).distinct()


@strawberry_django.type(
    models.RoleSet,
    pagination=True,
    description="""A RoleSet is a named bundle of roles within an organization that can be applied together — to seed an invite or to grant to a member in one action.""",
)
class ManagementRoleSet:
    id: strawberry.ID
    name: str
    organization: "ManagementOrganization"
    roles: list["ManagementRole"] = strawberry_django.field(
        description="The roles bundled in this set"
    )

    @classmethod
    def get_queryset(
        cls, queryset: QuerySet[models.RoleSet], info: Info
    ) -> QuerySet[models.RoleSet]:
        return queryset.filter(
            full_member_q("organization", info.context.request.user)
        ).distinct()


@strawberry_django.type(
    models.Scope,
    filters=filters.ManagementScopeFilter,
    ordering=filters.ManagementScopeOrdering,
    pagination=True,
    description="""A Scope represents a permission or capability that can be granted to clients and users. It is used to define what access level a user or client has in the system.""",
)
class ManagementScope:
    id: strawberry.ID
    identifier: str
    organization: "ManagementOrganization"
    creating_instance: Optional["ManagementServiceInstance"]
    is_builtin: bool = strawberry.field(
        description="If this scope is a built-in scope that cannot be deleted (admin)"
    )
    is_all_scope: bool = strawberry.field(
        description="The scope grants an app everything the service declaring it offers."
    )
    used_by: list["ManagementServiceInstance"] = strawberry_django.field(
        description="The service instances that use this scope"
    )

    @kante.django_field()
    def description(self, info: Info) -> "str":
        return self.description or self.identifier

    @classmethod
    def get_queryset(
        cls, queryset: QuerySet[models.Scope], info: Info
    ) -> QuerySet[models.Scope]:
        return queryset.filter(
            full_member_q("organization", info.context.request.user)
        ).distinct()


@strawberry_django.type(
    models.Membership,
    filters=filters.ManagementMembershipFilter,
    ordering=filters.ManagementMembershipOrdering,
    pagination=True,
    description="""
A Membership is a relation between a User and an Organization. It can have multiple Roles assigned to it.
""",
)
class ManagementMembership:
    id: strawberry.ID
    user: ManagementUser
    organization: "ManagementOrganization"
    roles: list["ManagementRole"] = strawberry.field(
        description="The roles that the user has in the organization"
    )

    @strawberry_django.field(
        description="The invite that created this membership. Null unless you may see that invite (its organization's owner and admins, or whoever created it)."
    )
    def created_through(self, info: Info) -> Optional["ManagementInvite"]:
        return _visible_invite(info, self.created_through_id)

    brand_hue: float | None = strawberry.field(
        description="The member's personal brand hue (0–360) for this organization, if set."
    )
    brand_chroma: float | None = strawberry.field(
        description="The member's personal brand chroma (0–1) for this organization, if set."
    )
    allow_notifications: bool = strawberry.field(
        description="Whether this organization is allowed to push notifications to the member's registered devices."
    )
    role_requests: list["ManagementRoleRequest"] = strawberry_django.field(
        description="The role requests this member has made in the organization"
    )
    collaboration_grants: list["ManagementCollaborationGrant"] = (
        strawberry_django.field(
            description="The collaborations granted to this person as a guest. Empty for a full member."
        )
    )

    @strawberry_django.field(
        description="Whether this person is only a guest of some collaborations, rather than being a full member."
    )
    def is_scoped(self) -> bool:
        return self.collaboration_grants.exists()

    @strawberry_django.field(
        description="Whether the member has at least one device registered for notifications (e.g. through the companion app). Opting in does nothing until they do."
    )
    def has_notification_channel(self) -> bool:
        return models.ComChannel.objects.filter(user_id=self.user_id).exists()

    @strawberry_django.field(
        description="Whether this member owns the organization. The owner cannot be removed by others; ownership must be transferred first.",
        only=["user_id", "organization_id"],
    )
    def is_owner(self) -> bool:
        return models.Organization.objects.filter(
            pk=self.organization_id, owner_id=self.user_id
        ).exists()

    @classmethod
    def get_queryset(
        cls, queryset: QuerySet[models.Membership], info: Info
    ) -> QuerySet[models.Membership]:
        # A full member sees the memberships of their organization; a guest of
        # some collaborations sees just their own.
        user = info.context.request.user
        return queryset.filter(
            full_member_q("organization", user) | Q(user=user)
        ).distinct()


@strawberry_django.type(
    models.RoleRequest,
    filters=filters.ManagementRoleRequestFilter,
    ordering=filters.ManagementRoleRequestOrdering,
    pagination=True,
    description="""A member's request to be granted an additional role in their organization. The organization owner approves or declines it.""",
)
class ManagementRoleRequest:
    id: strawberry.ID
    membership: "ManagementMembership"
    role: "ManagementRole"
    reason: str | None = strawberry.field(
        description="An optional note from the member explaining the request."
    )
    status: str = strawberry.field(
        description="The status of the request: pending, approved, or declined."
    )
    created_at: datetime.datetime
    resolved_by: ManagementUser | None = strawberry.field(
        description="The owner who approved or declined the request."
    )
    responded_at: datetime.datetime | None

    @classmethod
    def get_queryset(
        cls, queryset: QuerySet[models.RoleRequest], info: Info
    ) -> QuerySet[models.RoleRequest]:
        # A caller may see a role request only if it is their own, or if they own
        # *or administer* the organization it targets (so the admin inbox can list
        # what its holder is already allowed to approve). This deliberately mirrors
        # `is_owner_or_admin`, the bar `approve_role_request`/`decline_role_request`
        # enforce — an admin who could approve a request but not read it could only
        # ever act on ids they guessed.
        user = info.context.request.user
        return queryset.filter(
            Q(membership__user=user)
            | owner_or_admin_q(user, "membership__organization")
        ).distinct()


@strawberry_django.type(
    models.MembershipRequest,
    description="""A request of a user who is not a member of an organization to become one. Its owner or an admin approves or declines it.""",
)
class ManagementMembershipRequest:
    id: strawberry.ID
    reason: str | None = strawberry.field(
        description="An optional note from the user explaining the request."
    )
    status: str = strawberry.field(
        description="The status of the request: pending, approved, or declined."
    )
    created_at: datetime.datetime

    @strawberry_django.field(
        description="The user who asks to join. Not a member yet, so they are visible here and nowhere else."
    )
    def user(self) -> ManagementUser:
        # Fetched as a row, not a queryset: the requester is not a member, and by
        # asking they chose to be seen by the people who can answer.
        return models.User.objects.get(pk=self.user_id)

    @classmethod
    def get_queryset(
        cls, queryset: QuerySet[models.MembershipRequest], info: Info
    ) -> QuerySet[models.MembershipRequest]:
        # Who asked to join is nobody else's business, and only the owner and
        # admins can answer — the same bar the approve/decline mutations enforce.
        return queryset.filter(
            owner_or_admin_q(info.context.request.user, "organization")
        ).distinct()


@strawberry.type(
    description="What a link page may show about the organization a link belongs to. Only for organizations that opted in."
)
class ManagementLinkPreviewOrganization:
    slug: str
    name: str | None
    description: str | None
    avatar: ManagementMediaStore | None


@strawberry.type(
    description="What a link page may show about the person who shared a link. Only for users who opted in."
)
class ManagementLinkPreviewUser:
    name: str
    avatar: ManagementMediaStore | None


@strawberry.type(
    description="The public face of a shared link: which organization it leads into and who shared it. Each part is null unless its subject opted in."
)
class ManagementLinkPreview:
    organization: ManagementLinkPreviewOrganization | None
    inviter: ManagementLinkPreviewUser | None


@strawberry.type(description="An app an organization's deep links may open.")
class ManagementDeeplinkApp:
    protocol: str = strawberry.field(
        description="The app's URL scheme, e.g. 'orkestrator'."
    )
    name: str = strawberry.field(description="The app's display name.")
    install_url: str | None = strawberry.field(
        description="An https page where the app can be installed, if the organization set one."
    )
    mobile: bool = strawberry.field(
        description="Whether the app also exists on phones and tablets."
    )


@strawberry_django.type(
    models.Organization,
    filters=karakter_filters.OrganizationFilter,
    pagination=True,
    description="""An Organization is a group of users that can work together on a project.""",
    ordering=filters.ManagementOrganizationOrdering,
)
class ManagementOrganization:
    id: strawberry.ID
    slug: str
    name: str | None = strawberry.field(description="The name of this organization")
    description: str | None = strawberry.field(
        description="A short description of the organization"
    )
    brand_hue: float | None = strawberry.field(
        description="The organization's default brand hue (0–360), if set. Members can override it per-membership."
    )
    brand_chroma: float | None = strawberry.field(
        description="The organization's default brand chroma (0–1), if set. Members can override it per-membership."
    )
    require_device_auth: bool | None = strawberry.field(
        description="Whether clients created in this organization must present a device_id. None/False means device auth is not required."
    )
    locked_down: bool = strawberry.field(
        description="Locked-down mode: only an admin may allow a new address sign-ins return to; members request one instead."
    )
    access_token_lifetime: int | None = strawberry.field(
        description="Access-token lifetime in seconds for this organization's clients. Null means the server default (one hour). Clamped into the server's allowed range when tokens are issued."
    )
    active_users: list[ManagementUser] = strawberry.field(
        description="The users that are currently active in the organization"
    )
    profile: Optional["ManagementOrganizationProfile"] = strawberry.field(
        description="The profile of the organization"
    )
    memberships: list["ManagementMembership"] = strawberry_django.field(
        description="the memberships of people"
    )
    invites: list["ManagementInvite"] = strawberry_django.field(
        description="the invites for this organization"
    )
    return_addresses: list["ManagementReturnAddress"] = strawberry_django.field(
        description="App schemes and website origins sign-ins into this organization may (or may not) return to, and members' requests for new ones."
    )
    clients: list["ManagementClient"] = strawberry_django.field(
        description="The clients that belong to this organization"
    )
    service_instances: list["ManagementServiceInstance"] = strawberry_django.field(
        description="The service instances that belong to this organization"
    )

    @strawberry_django.field(
        description="The users that are part of the organization. Empty for a guest who was only granted some collaborations."
    )
    def users(self, info: Info) -> list[ManagementUser]:
        if not is_full_member(info.context.request.user, self):
            return []
        return (
            get_user_model().objects.filter(memberships__organization=self).distinct()
        )

    @strawberry_django.field(
        description="The roles that are available in the organization"
    )
    def roles(self) -> list["ManagementRole"]:
        return self.roles.all()

    @strawberry_django.field(
        description="The role sets (named bundles of roles) defined in the organization"
    )
    def role_sets(self) -> list["ManagementRoleSet"]:
        return self.role_sets.all()

    public_link_preview: bool = strawberry.field(
        description="Whether the organization opted in to showing its name, description and logo on link pages to visitors who are not members."
    )

    @strawberry_django.field(
        description="The apps kontrol may forward this organization's deep links to. The first entry is the default (on a mobile device, the first with `mobile`); an empty list switches forwarding off."
    )
    def deeplink_apps(self) -> list["ManagementDeeplinkApp"]:
        return [
            ManagementDeeplinkApp(
                protocol=app["protocol"],
                name=app.get("name") or app["protocol"].capitalize(),
                install_url=app.get("install_url"),
                mobile=bool(app.get("mobile")),
            )
            for app in self.deeplink_apps or []
        ]

    @strawberry_django.field(
        description="Pending requests of outsiders to join this organization, oldest first. Empty for anyone but its owner and admins."
    )
    def membership_requests(self, info: Info) -> list["ManagementMembershipRequest"]:
        user = info.context.request.user
        if not user.is_authenticated or not is_owner_or_admin(user, self):
            return []
        return list(
            models.MembershipRequest.objects.filter(
                organization=self, status=models.MembershipRequest.Status.PENDING
            ).order_by("created_at")
        )

    @strawberry_django.field(
        description="Whether the currently authenticated user is the owner of this organization."
    )
    def am_i_owner(self, info: Info) -> bool:
        user = info.context.request.user
        if not user.is_authenticated:
            return False
        return self.owner_id == user.id

    @strawberry_django.field(
        description="Whether the currently authenticated user owns this organization or holds its `admin` role — the bar for privileged operations such as adding a hub."
    )
    def am_i_admin(self, info: Info) -> bool:
        user = info.context.request.user
        if not user.is_authenticated:
            return False
        return is_owner_or_admin(user, self)

    @classmethod
    def get_queryset(
        cls, queryset: QuerySet[models.Organization], info: Info
    ) -> QuerySet[models.Organization]:
        # Any membership, scoped ones included: a guest of some collaborations sees
        # the organization's name, logo and link apps. Everything that reaches
        # further (members, invites, hubs, clients…) is gated on full membership
        # by its own type.
        return queryset.filter(memberships__user=info.context.request.user).distinct()


@strawberry_django.type(
    models.ComChannel,
    filters=filters.ManagementComChannelFilter,
    pagination=True,
    description="""A communication channel (e.g. a push-notification endpoint) through which a user can be notified.""",
)
class ManagementComChannel:
    id: strawberry.ID
    user: ManagementUser


@strawberry.type(
    description="""The outcome of sending a notification to a member. `delivered` counts the devices the push actually reached, so a send to a member with no registered device is visibly a no-op rather than a silent success."""
)
class ManagementNotificationResult:
    delivered: int = strawberry.field(
        description="How many of the member's devices accepted the notification."
    )
    attempted: int = strawberry.field(
        description="How many registered devices were tried."
    )
    membership: "ManagementMembership" = strawberry.field(
        description="The member the notification was addressed to."
    )


@strawberry.type(
    description="""One collaboration a collaboration invite grants, by its key, with the roles that hold inside it."""
)
class ManagementSharedCollaboration:
    collaboration: strawberry.ID = strawberry.field(
        description="The collaboration's key: what every service of the organization names it by."
    )
    name: str | None = strawberry.field(
        description="The collaboration's name; null once it is deleted."
    )
    roles: list[str] = strawberry.field(
        description="Identifiers of the organization's roles that hold inside the collaboration. Empty: view only."
    )

    @classmethod
    def from_entries(
        cls, entries: list[dict] | None
    ) -> list["ManagementSharedCollaboration"] | None:
        if entries is None:
            return None
        names = dict(
            models.Collaboration.objects.filter(
                key__in=[e["collaboration"] for e in entries]
            ).values_list("key", "name")
        )
        return [
            cls(
                collaboration=strawberry.ID(str(e["collaboration"])),
                name=next(
                    (n for k, n in names.items() if str(k) == e["collaboration"]),
                    None,
                ),
                roles=list(e.get("roles") or []),
            )
            for e in entries
        ]


@strawberry_django.type(
    models.Invite,
    filters=filters.ManagementInviteFilter,
    pagination=True,
    description="""A single-use magic invite link that allows one person to join an organization.""",
)
class ManagementInvite:
    id: strawberry.ID
    token: str
    created_by: ManagementUser
    created_for: ManagementOrganization
    created_at: datetime.datetime
    expires_at: datetime.datetime | None
    public: bool
    status: str
    accepted_by: ManagementUser | None
    declined_by: ManagementUser | None
    responded_at: datetime.datetime | None
    roles: list["ManagementRole"]
    created_memberships: list["ManagementMembership"]
    max_uses: int | None = strawberry.field(
        description="For a collaboration invite: how many people may accept it. Null: anyone with the link until it expires."
    )
    uses: int = strawberry.field(description="How many people accepted it so far.")
    mesh: bool = strawberry.field(
        description="For a collaboration invite: whether its guests' apps may join the organization's mesh, reaching only its hubs."
    )
    collaboration_grants: list["ManagementCollaborationGrant"] = (
        strawberry_django.field(
            description="What this invite has granted, to whom. Only for the people who may see the grants."
        )
    )

    @strawberry_django.field(
        description="The collaborations this invite grants, with the roles that hold inside each. Null for an invite that makes its holder a member."
    )
    def collaborations(self) -> list[ManagementSharedCollaboration] | None:
        return ManagementSharedCollaboration.from_entries(self.shared_collaborations)

    @strawberry_django.field(
        description="The e-mail address this invite was addressed to, if any. Only visible to the organization's owner and admins.",
        only=["email", "created_for"],
        select_related=["created_for"],
    )
    def email(self, info: Info) -> str | None:
        """`inviteByCode` is public, so an anonymous visitor with a public invite
        link must not learn who it was addressed to."""
        caller = _caller(info)
        if caller is None or not is_owner_or_admin(caller, self.created_for):
            return None
        return self.email

    @strawberry_django.field(
        description="Check if the invite is still valid and pending"
    )
    def valid(self) -> bool:
        """Check if the invite is still valid"""
        return self.is_valid()

    @strawberry_django.field(description="Get the full URL for accepting this invite")
    def invite_url(self, info: Info) -> str:
        """Generate the full URL for accepting this invite on the kontrol SPA."""
        return f"{settings.KONTROL_FRONTEND_URL}/invite/{self.token}"

    @classmethod
    def get_queryset(
        cls, queryset: QuerySet[models.Invite], info: Info, **kwargs: Any
    ) -> QuerySet[models.Invite]:
        """Only an organization's owner or admins may list its invites.

        This type exposes `token` (and `invite_url`, which embeds it), and an invite
        token is a bearer credential: whoever holds it can redeem it and receive
        whatever roles the invite carries. Without this scoping the type had none,
        so any member — including a `guest` — could reach it through
        `ManagementOrganization.invites` and read pending tokens for their own
        organization, redeeming one that grants `admin`.

        The bar matches the single-invite `invite(id)` query and the privileged bar
        in `authz.assert_owner_or_admin`. `inviteByCode` is unaffected: it returns a
        model instance directly, and its caller already holds the token.
        """
        user = info.context.request.user
        return queryset.filter(
            owner_or_admin_q(user, "created_for")
            # Whoever granted collaborations sees the invites they granted them with.
            | Q(
                created_by=user,
                shared_collaborations__isnull=False,
                created_for__memberships__user=user,
                created_for__memberships__collaboration_grants__isnull=True,
            )
        ).distinct()


def _visible_invite(info: Info, invite_id: object) -> ManagementInvite | None:
    """The invite behind a foreign key, if the caller may see it.

    A forward FK reaches its type unscoped (`ManagementInvite.get_queryset` only
    runs for lists), and an invite carries `token` and `inviteUrl`, a bearer
    credential. A collaboration invite stays redeemable until `max_uses`, so any
    full member, `guest` role included, could read
    `memberships { createdThrough { token } }` and hand the link to an outsider.
    The hop now answers by the same policy as the list.
    """
    if invite_id is None:
        return None
    return ManagementInvite.get_queryset(
        models.Invite.objects.filter(pk=invite_id), info
    ).first()


@strawberry_django.type(
    models.Collaboration,
    filters=filters.ManagementCollaborationFilter,
    pagination=True,
    description="""What a guest of an organization is let in to: one key across all of its services, each of which holds what was put in it there. lok names it and grants it; it never sees what is in it.""",
)
class ManagementCollaboration:
    id: strawberry.ID
    name: str
    description: str | None
    created_at: datetime.datetime
    created_by: ManagementUser | None
    organization: ManagementOrganization
    grants: list["ManagementCollaborationGrant"] = strawberry_django.field(
        description="Who it is granted to. Only for the people who may see the grants."
    )

    @strawberry_django.field(
        description="The collaboration's key: what a guest's token lists, and what every service names it by (shareWorkflow, addToCollaboration, inCollaboration)."
    )
    def key(self) -> strawberry.ID:
        return strawberry.ID(str(self.key))  # type: ignore[attr-defined]

    @classmethod
    def get_queryset(
        cls, queryset: QuerySet[models.Collaboration], info: Info, **kwargs: Any
    ) -> QuerySet[models.Collaboration]:
        # Full members see their organization's collaborations; a guest those granted to them.
        user = info.context.request.user
        return queryset.filter(
            full_member_q("organization", user) | Q(grants__membership__user=user)
        ).distinct()


@strawberry_django.type(
    models.CollaborationGrant,
    pagination=True,
    description="""One collaboration of an organization granted to someone who is not a full member of it (a guest). `roles` are the organization's roles that hold for the guest inside it (none: view only), cut to the granter's own roles whenever a token is minted.""",
)
class ManagementCollaborationGrant:
    id: strawberry.ID
    membership: ManagementMembership
    collaboration: ManagementCollaboration = strawberry.field(
        description="The collaboration granted."
    )
    roles: list[str] = strawberry.field(
        description="Identifiers of the organization's roles that hold inside the collaboration. Empty: view only."
    )
    granted_by: ManagementUser | None = strawberry.field(description="Who granted it.")

    @strawberry_django.field(
        description="The invite it was granted through. Null unless you may see that invite (its organization's owner and admins, or whoever created it)."
    )
    def granted_through(self, info: Info) -> ManagementInvite | None:
        return _visible_invite(info, self.granted_through_id)

    created_at: datetime.datetime
    expires_at: datetime.datetime | None
    mesh: bool = strawberry.field(
        description="Whether the guest's apps may join the organization's mesh to reach its hubs."
    )

    @classmethod
    def get_queryset(
        cls, queryset: QuerySet[models.CollaborationGrant], info: Info, **kwargs: Any
    ) -> QuerySet[models.CollaborationGrant]:
        # Full members see who their organization's collaborations are granted to; the
        # guest they are granted to sees their own.
        user = info.context.request.user
        return queryset.filter(
            full_member_q("membership__organization", user) | Q(membership__user=user)
        ).distinct()


@pydantic.type(base_models.Requirement)
class ManagementStagingRequirement:
    service: str
    key: str
    description: str | None = None
    optional: bool = False
    version: str | None = strawberry.field(
        default=None,
        description="The versions of the service the app was written for, as a specifier (`>=12.1,<14`). Null: any.",
    )


@pydantic.type(base_models.PublicSource)
class ManagementStagingPublicSource:
    kind: str
    url: str


@pydantic.type(base_models.Manifest)
class ManagementStagingManifest:
    version: str
    identifier: str
    title: str | None = None
    description: str | None = None
    logo: str | None = None
    scopes: list[str]
    authors: list[str]
    keywords: list[str]
    license: str | None = None
    homepage: str | None = None
    repo_url: str | None = None
    public_sources: list[ManagementStagingPublicSource] | None = strawberry.field(
        description="Public sources for this staging service"
    )
    requirements: list[ManagementStagingRequirement]
    # The raw device id is a secret-ish identifier (it is hashed per organization
    # before it is ever persisted on a Device). It is deliberately NOT exposed; the UI only
    # needs to know whether the manifest is device-bound.
    device_id: strawberry.Private[str | None] = None

    @strawberry.field(
        description="Whether this manifest is bound to a device (carries a device id). The id itself is never exposed."
    )
    def has_device_id(self) -> bool:
        return bool(self.device_id)

    @strawberry.field(deprecation_reason="Use hasDeviceId.")
    def has_node_id(self) -> bool:
        return bool(self.device_id)


@pydantic.type(base_models.Role)
class StagingRole:
    key: str
    description: str | None = None


@pydantic.type(base_models.Scope)
class StagingScope:
    key: str
    description: str | None = None


@pydantic.type(base_models.StagingAlias)
class StagingAlias:
    id: strawberry.ID
    kind: str
    name: str | None
    host: str | None
    port: int | None
    ssl: bool = True
    path: str | None = None
    challenge: str | None = None
    scope: str = "local"
    public: bool = False


@pydantic.type(base_models.ServiceManifest)
class ManagementStagingServiceManifest:
    version: str
    identifier: str
    description: str | None = None
    logo: str | None = None
    scopes: list[StagingScope] | None = None
    roles: list[StagingRole] | None = None
    instance_id: str | None = None
    public_sources: list[ManagementStagingPublicSource] | None = None


@pydantic.type(base_models.InstanceRequest)
class ManagementStagingInstanceRequest:
    manifest: ManagementStagingServiceManifest
    aliases: list[StagingAlias] | None = None
    identifier: str
    description: str | None = None


@pydantic.type(base_models.ClientRequest)
class ManagementStagingClientRequest:
    manifest: ManagementStagingManifest
    identifier: str
    description: str | None = None


@pydantic.type(base_models.HubManifest)
class ManagementHubManifest:
    identifier: str
    instances: list[ManagementStagingInstanceRequest]
    clients: list[ManagementStagingClientRequest]


@strawberry_django.type(
    fakts_models.Service,
    ordering=filters.ManagementServiceOrdering,
    description="A Service is a Webservice that a Client might want to access. It is not the configured instance of the service, but the service itself.",
    pagination=True,
    filters=fakts_filters.ServiceFilter,
)
class ManagementService:
    id: strawberry.ID
    name: str = strawberry.field(description="The name of the service")
    identifier: fakts_scalars.ServiceIdentifier = strawberry.field(
        description="The identifier of the service. This should be a globally unique string that identifies the service. We encourage you to use the reverse domain name notation. E.g. `com.example.myservice`"
    )
    description: str | None = strawberry.field(
        description="The description of the service. This should be a human readable description of the service."
    )
    releases: list["ManagementServiceRelease"] = strawberry_django.field(
        description="The releases of the service. A service release is a configured instance of a service. It will be configured by a configuration backend and will be used to send to the client as a configuration. It should never contain sensitive information."
    )
    logo: ManagementMediaStore | None = strawberry.field(
        description="The logo of the service. This should be a url to a logo that can be used to represent the service."
    )

    @classmethod
    def get_queryset(
        cls, queryset: QuerySet[fakts_models.Service], info: Info
    ) -> QuerySet[fakts_models.Service]:
        return _membership_scoped(queryset, info, "organization")


@strawberry_django.type(
    fakts_models.KommunityPartner,
    description="A KommunityPartner represents a pre-configured partner that can provide hubs and services to organizations. Partners can be auto-configured to automatically create hubs for new organizations.",
    pagination=True,
    filters=filters.ManagementKommunityPartnerFilter,
    ordering=filters.ManagementKommunityPartnerOrdering,
)
class ManagementKommunityPartner:
    id: strawberry.ID
    auth_url: str | None = strawberry.field(
        description="The authentication URL of the partner."
    )
    logo_url: str | None = strawberry.field(description="The logo URL of the partner.")
    image_url: str | None = strawberry.field(
        description="A larger marketing image URL for the partner."
    )
    description: str | None = strawberry.field(
        description="The description of the partner."
    )
    short_description: str | None = strawberry.field(
        description="A short description of the partner for cards and previews."
    )
    license_agreement: str | None = strawberry.field(
        description="Optional license agreement text that must be signed before connecting this partner."
    )
    name: str = strawberry.field(description="The name of the partner.")
    identifier: str = strawberry.field(
        description="The unique identifier of the partner."
    )
    website_url: str | None = strawberry.field(
        description="The website URL of the partner."
    )
    partner_kind: str = strawberry.field(
        description="The kind of partner (e.g., 'preauthorized', 'oauth2')."
    )
    kommunity_kind: str = strawberry.field(
        description="The kind of kommunity (e.g., 'open', 'restricted', 'private')."
    )
    auto_configure: bool = strawberry.field(
        description="Whether this partner should automatically create hubs for new organizations."
    )
    oauth_client: Optional["ManagementOAuth2Client"] = strawberry.field(
        description="The OAuth2 client associated with this partner, if any."
    )

    @strawberry.field(
        description="Check if this partner applies to the current user based on filter conditions."
    )
    def applies_to_me(self, info: Info) -> bool:
        user = info.context.request.user
        if not user.is_authenticated:
            return False
        return self.applies_to_user(user)


@strawberry.type(
    description="Result of validating a device code against an organization"
)
class PotentialMapping:
    service_instance: Optional["ManagementServiceInstance"]
    key: str
    reason: str | None
    wants_version: str | None = strawberry.field(
        default=None,
        description="The requirement's version specifier (`>=12.1,<14`), if it named one.",
    )
    satisfied: bool | None = strawberry.field(
        default=None,
        description="Whether the instance's version is within `wantsVersion`. Null when either is unknown. Advisory: the instance is mapped either way.",
    )


@strawberry.type(description="A setting slot an app or service declares.")
class ManagementSettingSlot:
    key: str
    kind: str | None
    description: str | None
    secret: bool
    optional: bool
    default: str | None


def _setting_slots(raw: list[dict] | None) -> list[base_models.Setting]:
    return [base_models.Setting.model_validate(s) for s in raw or []]


@strawberry.type(description="A value a setting slot could be bound to.")
class SettingCandidate:
    id: strawberry.ID
    name: str
    kind: str | None
    secret: bool
    last4: str | None = strawberry.field(
        description="A secret value's last characters."
    )
    value: str | None = strawberry.field(
        description="A plain value itself. Null for a secret."
    )
    organization_value: bool = strawberry.field(
        description="The organization's value, not your own."
    )


@strawberry.type(
    description="A setting slot of the app, or of a service it maps, and what approval would bind it to."
)
class PotentialSettingBinding:
    key: str
    kind: str | None
    description: str | None
    secret: bool
    optional: bool
    has_default: bool
    service_instance: Optional["ManagementServiceInstance"] = strawberry.field(
        description="The service the slot belongs to. Null: the app's own slot."
    )
    candidates: list[SettingCandidate] = strawberry.field(
        description="The values you may use for the slot."
    )
    picked: SettingCandidate | None = strawberry.field(
        description="What is bound without a pick: the existing binding or the automatic one."
    )
    ambiguous: bool = strawberry.field(description="Several values fit: pick one.")
    blocks: bool = strawberry.field(
        description="Required and unbound: approval is refused until a value is picked or entered."
    )


@strawberry.type
class ValidationResult:
    valid: bool
    reason: str | None
    mappings: list[PotentialMapping]
    settings: list[PotentialSettingBinding] = strawberry.field(
        default_factory=list, description="The setting slots and their bindings."
    )
    existing_device: Optional["ManagementDevice"] = strawberry.field(
        default=None,
        description=(
            "The device that already exists for this node in the selected hub's "
            "organization. If null, accepting will create a new device."
        ),
    )


@strawberry_django.type(
    fakts_models.ServiceRelease,
    ordering=filters.ManagementServiceReleaseOrdering,
    description="A ServiceRelease is a specific version of a Service. Service instances are always instances of one release.",
    pagination=True,
    filters=filters.ManagementServiceReleaseFilter,
)
class ManagementServiceRelease:
    id: strawberry.ID

    @strawberry_django.field(
        description="The setting slots the release declares.", only=["settings"]
    )
    def settings(self, info: Info) -> list["ManagementSettingSlot"]:
        return [
            ManagementSettingSlot(**slot.model_dump())
            for slot in _setting_slots(self.settings)
        ]

    service: ManagementService = strawberry_django.field(
        description="The service that this release belongs to."
    )
    version: str = strawberry.field(description="The version of the service release.")
    instances: list["ManagementServiceInstance"] = strawberry_django.field(
        description="The instances of the service release. A service instance is a configured instance of a service. It will be configured by a configuration backend and will be used to send to the client as a configuration. It should never contain sensitive information."
    )

    @classmethod
    def get_queryset(
        cls, queryset: QuerySet[fakts_models.ServiceRelease], info: Info
    ) -> QuerySet[fakts_models.ServiceRelease]:
        return _membership_scoped(queryset, info, "service__organization")


@strawberry_django.type(
    fakts_models.ServiceInstance,
    description="A ServiceInstance is a configured instance of a Service. It will be configured by a configuration backend and will be used to send to the client as a configuration. It should never contain sensitive information.",
    pagination=True,
    filters=filters.ManagementServiceInstanceFilter,
    ordering=filters.ManagementServiceInstanceOrdering,
)
class ManagementServiceInstance:
    id: strawberry.ID
    release: ManagementServiceRelease = strawberry_django.field(
        description="The service that this instance belongs to."
    )
    organization: "ManagementOrganization" = strawberry_django.field(
        description="The organization that owns this instance."
    )
    device: Optional["ManagementDevice"] = strawberry.field(
        description="The device that this instance is associated with, if any."
    )
    instance_id: str = strawberry.field(
        description="The identifier of the instance. This is a unique string that identifies the instance. It is used to identify the instance in the code and in the database."
    )
    allowed_users: list[ManagementUser] = strawberry_django.field(
        description="The users that are allowed to use this instance."
    )
    denied_users: list[ManagementUser] = strawberry_django.field(
        description="The users that are denied to use this instance."
    )
    allowed_groups: list[ManagementGroup] = strawberry_django.field(
        description="The groups that are allowed to use this instance."
    )
    denied_groups: list[ManagementGroup] = strawberry_django.field(
        description="The groups that are denied to use this instance."
    )
    mappings: list["ManagementServiceInstanceMapping"] = strawberry_django.field(
        description="The mappings of the hub. A mapping is a mapping of a service to a service instance. This is used to configure the hub."
    )
    logo: ManagementMediaStore | None = strawberry.field(
        description="The logo of the app. This should be a url to a logo that can be used to represent the app."
    )
    aliases: list["ManagementInstanceAlias"] = strawberry_django.field(
        description="The aliases of the instance. An alias is a way to reach the instance. Clients can use these aliases to check if they can reach the instance."
    )
    roles: list["ManagementRole"] = strawberry_django.field(
        description="The roles that are associated with this instance. These roles will be assigned to users that are allowed to use this instance."
    )
    scopes: list["ManagementScope"] = strawberry_django.field(
        description="The scopes that are associated with this instance. These scopes will be assigned to users that are allowed to use this instance."
    )

    @strawberry_django.field(
        description="A human-readable identifier of the instance: `instance_id @ device @ organization`."
    )
    def identifier(self) -> str:
        return f"{self.instance_id} @ {self.device.name if self.device else 'no-device'} @ {self.organization.slug}"

    @classmethod
    def get_queryset(
        cls, queryset: QuerySet[fakts_models.ServiceInstance], info: Info
    ) -> QuerySet[fakts_models.ServiceInstance]:
        return _membership_scoped(queryset, info, "organization").exclude(
            hub_id__in=_hidden_hubs(info)
        )


@strawberry_django.type(
    fakts_models.Hub,
    description="A Hub is a collection of service instances and clients that work together. It represents a deployable configuration for an organization.",
    pagination=True,
    filters=filters.ManagementHubFilter,
    ordering=filters.ManagementHubOrdering,
)
class ManagementHub:
    id: strawberry.ID
    name: str = strawberry.field(description="The name of the hub")
    description: str | None = strawberry.field(
        description="The description of the hub. This should be a human readable description of the hub."
    )
    creator: ManagementUser = strawberry_django.field(
        description="The user who created this hub"
    )
    organization: "ManagementOrganization" = strawberry_django.field(
        description="The organization that owns this hub."
    )
    instances: list["ManagementServiceInstance"] = strawberry_django.field(
        description="The instances of the hub. A service instance is a configured instance of a service."
    )
    clients: list["ManagementClient"] = strawberry_django.field(
        description="The clients that are part of this hub. A client is an application that uses the services in the hub."
    )
    mandates: list["ManagementMandate"] = strawberry_django.field(
        description="The mandates that log apps into this hub (the ones you may see)."
    )
    last_seen_at: datetime.datetime | None = strawberry.field(
        description="When the hub last reported its health. Null if it never has."
    )
    last_healthy: bool | None = strawberry.field(
        description="Whether the hub's last health report said it was healthy."
    )
    version: str = strawberry.field(
        description="The hub software version, as last reported."
    )
    mesh_connected: bool | None = strawberry.field(
        description="Whether the hub's last health report said its node is on the mesh. Null if it never reported mesh state."
    )
    mesh_host: str = strawberry.field(
        description="The hub node's MagicDNS name (or mesh IP), as last reported by the hub."
    )
    health_snapshots: list["ManagementHubHealthSnapshot"] = strawberry_django.field(
        description="The hub's most recent health reports, newest first."
    )

    @strawberry_django.field(
        description="Whether the hub has reported its health within the last three reporting intervals."
    )
    def online(self) -> bool:
        return self.online

    @strawberry_django.field(
        description="The members this hub is hidden from: they neither see it nor use it. Only the organization's owner and admins are told; everyone else gets an empty list."
    )
    def hidden_from(self, info: Info) -> list["ManagementMembership"]:
        if not is_owner_or_admin(info.context.request.user, self.organization):
            return []
        return list(  # type: ignore[return-value]
            models.Membership.objects.filter(hub_hidings__hub=self)
            .select_related("user", "organization")
            .order_by("hub_hidings__created_at", "id")
        )

    @strawberry_django.field(
        description="Whether lok proved one of the hub's public aliases up and authentic (a signed challenge) within the last three probe intervals. Independent of `online`: a hosted hub that never reports its own health can still be reachable."
    )
    def reachable(self) -> bool:
        return self.reachable

    @strawberry_django.field(
        description="When lok last proved one of the hub's public aliases up and authentic. Null if it never has."
    )
    def last_verified_at(self) -> datetime.datetime | None:
        return self.last_verified_at

    @strawberry_django.field(
        description="The hub's public aliases: the ones lok probes itself, with each one's last probe outcome."
    )
    def public_aliases(self, info: Info) -> list["ManagementInstanceAlias"]:
        queryset = fakts_models.InstanceAlias.objects.filter(
            instance__hub=self, public=True
        ).select_related("instance__release__service")
        return list(ManagementInstanceAlias.get_queryset(queryset, info).order_by("id"))

    @classmethod
    def get_queryset(
        cls, queryset: QuerySet[fakts_models.Hub], info: Info
    ) -> QuerySet[fakts_models.Hub]:
        # A full member sees the organization's hubs. A guest sees the hubs their live
        # collaborations run on, to approve an app into one: of a hub they read only what
        # it is, since its instances, clients and mandates are gated on full membership by
        # their own types.
        from karakter.collaboration_grants import granted_hub_ids

        user = info.context.request.user
        guest_hubs: set[int] = set()
        for membership in models.Membership.objects.filter(
            user=user, collaboration_grants__isnull=False
        ).distinct():
            guest_hubs |= granted_hub_ids(membership)
        from fakts.services.hub_visibility import hidden_hub_ids

        return (
            queryset.filter(full_member_q("organization", user) | Q(pk__in=guest_hubs))
            .exclude(pk__in=hidden_hub_ids(user))
            .distinct()
        )


@strawberry.type(description="The health one instance reported in a hub health report.")
class ManagementInstanceHealth:
    identifier: str = strawberry.field(
        description="The instance identifier the hub reported under."
    )
    healthy: bool
    reason: str | None = None


@strawberry_django.type(
    fakts_models.HubHealthSnapshot,
    description="One health report a hub posted to /f/hubhealth/.",
)
class ManagementHubHealthSnapshot:
    id: strawberry.ID
    healthy: bool = strawberry.field(description="Did the hub report itself healthy?")
    created_at: datetime.datetime

    @strawberry_django.field(description="The per-instance health the hub reported.")
    def instances(self) -> list[ManagementInstanceHealth]:
        return [
            ManagementInstanceHealth(
                identifier=key,
                healthy=bool(value.get("healthy")),
                reason=value.get("reason"),
            )
            for key, value in ((self.payload or {}).get("instances") or {}).items()
        ]


@strawberry_django.type(
    fakts_models.InstanceAlias,
    description="An alias for a service instance. This is used to provide a more user-friendly name for the instance.",
    filters=filters.ManagementInstanceAliasFilter,
    ordering=filters.ManagementInstanceAliasOrdering,
    pagination=True,
)
class ManagementInstanceAlias:
    id: strawberry.ID
    layer: Optional["ManagementLayer"] = strawberry.field(
        description="The layer that this alias belongs to."
    )
    instance: ManagementServiceInstance = strawberry_django.field(
        description="The instance that this alias belongs to."
    )
    name: str | None = strawberry.field(description="The name of the alias.")
    kind: str = strawberry.field(
        description="The kind of alias (absolute, mesh or docker). A mesh alias has no host of its own: it resolves to its hub node's MagicDNS name. A docker alias is only reachable from inside the hub's own docker environment."
    )
    host: str | None = strawberry.field(
        description="The host of the alias (e.g. 'example.com'). Not set for a mesh alias, which resolves to its hub node's MagicDNS name."
    )
    port: int | None = strawberry.field(
        description="The port of the alias (e.g. 8080 for 'example.com:8080'). If not set, the scheme's default port is used."
    )
    path: str | None = strawberry.field(
        description="The path of the alias (e.g. 'path' for 'example.com/path')."
    )
    ssl: bool = strawberry.field(
        description="Is this alias using SSL? If true, the alias will be accessed via https:// instead of http://."
    )
    challenge: str = strawberry.field(
        description="The challenge of the alias. This is used to verify that the alias is reachable."
    )
    usages: list["ManagementUsedAlias"] = strawberry_django.field(
        description="The usages of this alias by clients."
    )
    scope: str = strawberry.field(
        description="Deprecated: see `reach`. The scope of the alias. E.g 'local' means that the alias can only be used within the local network."
    )
    reach: str = strawberry.field(
        description="Where the address works: 'loopback' (this machine), 'internal' (only inside the deployment's own network), 'lan' (the local network), 'mesh' (the organization's mesh) or 'public' (the internet)."
    )
    public: bool = strawberry.field(
        description="Is this alias publicly reachable? If true, the coordination server can also check the alias's health directly, enabling health checks from the kontrol interface."
    )
    priority: int | None = strawberry.field(
        description="Where the hub's owner ranks this alias, lower first. Null: its reach's default (see effectivePriority)."
    )
    enabled: bool = strawberry.field(
        description="Whether clients are handed this alias at all."
    )
    rules: list["ManagementAliasRule"] = strawberry_django.field(
        description="Rules that disable or re-rank this alias for some clients."
    )
    probe_status: str | None = strawberry.field(
        description="The outcome of lok's last probe of this alias's signed challenge: 'verified' (up, and proven to be the instance), "
        "'no_key', 'unsigned', 'bad_signature', 'unhealthy', 'invalid_response', 'unreachable', 'tls_failed', 'timeout', "
        "'non_public_address' or 'not_probeable'. Null if lok never probed it (only public aliases are probed)."
    )
    probed_at: datetime.datetime | None = strawberry.field(
        description="When lok last probed this alias."
    )
    probe_http_status: int | None = strawberry.field(
        description="The HTTP status of lok's last probe, if it got one."
    )
    probe_latency_ms: int | None = strawberry.field(
        description="How long lok's last probe took, in milliseconds."
    )
    last_verified_at: datetime.datetime | None = strawberry.field(
        description="When a probe last got a valid signature from the instance."
    )

    @strawberry_django.field(
        description="The organization that owns this alias (via the instance)."
    )
    def organization(self) -> "ManagementOrganization":
        return self.instance.organization

    @strawberry_django.field(
        description="For a mesh alias, the host it currently resolves to (its hub node's MagicDNS name, or mesh IP). Null for other kinds, or while the hub is not on the mesh."
    )
    def resolved_host(self) -> str | None:
        if (
            self.kind != fakts_enums.AliasKindChoices.MESH.value
            or not self.instance.hub_id
        ):
            return None
        from fakts.services.mesh import resolve_hub_mesh_host

        return resolve_hub_mesh_host(self.instance.hub)

    @strawberry_django.field(
        description="Where clients without a rule for this alias get it, lower first: priority, or its reach's default (internal 10, loopback 20, lan 30, mesh 40, public 50; one more for the other of plain and https)."
    )
    def effective_priority(self) -> int:
        from fakts.services.alias_priority import own_priority

        return own_priority(self)

    @classmethod
    def get_queryset(
        cls, queryset: QuerySet[fakts_models.InstanceAlias], info: Info
    ) -> QuerySet[fakts_models.InstanceAlias]:
        return _membership_scoped(queryset, info, "instance__organization").exclude(
            instance__hub_id__in=_hidden_hubs(info)
        )


@strawberry_django.type(
    fakts_models.AliasRule,
    description="Disables or re-ranks one alias for some clients: one client, every client of an app, of a user, or of a member holding a role. The most specific rule wins (client, app, user, role).",
)
class ManagementAliasRule:
    id: strawberry.ID
    alias: ManagementInstanceAlias = strawberry_django.field(
        description="The alias the rule is about."
    )
    effect: str = strawberry.field(
        description="'disable' (these clients are not handed the alias) or 'priority' (they get it ranked at `priority`)."
    )
    priority: int | None = strawberry.field(
        description="The alias's priority for these clients (effect 'priority' only), lower first."
    )
    app: Optional["ManagementApp"] = strawberry_django.field(
        description="Every client of this app."
    )
    client: Optional["ManagementClient"] = strawberry_django.field(
        description="This one client."
    )
    user: Optional["ManagementUser"] = strawberry_django.field(
        description="Every client of this user."
    )
    role: Optional["ManagementRole"] = strawberry_django.field(
        description="Every client of a member holding this role."
    )
    created_at: datetime.datetime = strawberry.field(
        description="When the rule was made."
    )

    @classmethod
    def get_queryset(
        cls, queryset: QuerySet[fakts_models.AliasRule], info: Info
    ) -> QuerySet[fakts_models.AliasRule]:
        return _membership_scoped(queryset, info, "alias__instance__organization")


@strawberry_django.type(
    fakts_models.ServiceInstanceMapping,
    ordering=filters.ManagementServiceInstanceMappingOrdering,
    filters=filters.ServiceInstanceMappingFilter,
    pagination=True,
    description="A ServiceInstanceMapping binds one of a client's requirement keys to the service instance that fulfils it.",
)
class ManagementServiceInstanceMapping:
    id: strawberry.ID
    instance: ManagementServiceInstance = strawberry_django.field(
        description="The service instance this mapping points at."
    )
    client: "ManagementClient" = strawberry_django.field(
        description="The client this mapping belongs to."
    )
    key: str = strawberry.field(
        description="The requirement key of the client that this mapping fulfils."
    )
    optional: bool = strawberry.field(
        description="Is this mapping optional? If a mapping is optional, you can configure the client without this mapping."
    )
    wants_version: str | None = strawberry.field(
        description="The versions of the service the client was written for, as a specifier (`>=12.1,<14`)."
    )

    @strawberry_django.field(
        description="Whether the instance's reported version is within `wantsVersion`. Null when either is unknown."
    )
    def satisfied(self) -> bool | None:
        return versions.satisfies(self.instance.release.version, self.wants_version)

    @classmethod
    def get_queryset(
        cls, queryset: QuerySet[fakts_models.ServiceInstanceMapping], info: Info
    ) -> QuerySet[fakts_models.ServiceInstanceMapping]:
        return _membership_scoped(queryset, info, "instance__organization")


@strawberry_django.type(
    fakts_models.App,
    ordering=filters.ManagementAppOrdering,
    filters=fakts_filters.AppFilter,
    description="An App is the Arkitekt equivalent of a Software Application. It is a collection of `Releases` that can be all part of the same application. E.g the App `Napari` could have the releases `0.1.0` and `0.2.0`.",
    pagination=True,
)
class ManagementApp:
    id: strawberry.ID
    name: str = strawberry.field(description="The name of the app")
    identifier: fakts_scalars.AppIdentifier = strawberry.field(
        description="The identifier of the app. This should be a globally unique string that identifies the app. We encourage you to use the reverse domain name notation. E.g. `com.example.myapp`"
    )

    releases: list["ManagementRelease"] = strawberry_django.field(
        description="The releases of the app. A release is a version of the app that can be installed by a user."
    )

    logo: ManagementMediaStore | None = strawberry.field(
        description="The logo of the app. This should be a url to a logo that can be used to represent the app."
    )

    @classmethod
    def get_queryset(
        cls, queryset: QuerySet[fakts_models.App], info: Info
    ) -> QuerySet[fakts_models.App]:
        return _membership_scoped(queryset, info, "organization")


@strawberry.enum(description="What a machine on a mesh is.")
class MachineKind(str, Enum):
    DEVICE = "device"
    APP = "app"
    HUB = "hub"


def mesh_sidecar_owners(
    layer: fakts_models.IonscaleLayer,
) -> dict[str, SidecarOwner]:
    """Sidecar tag -> what owns it, for every app enrollment and hub of the
    layer's organization: `tag:app-<n>` -> AppMeshEnrollment, `tag:hub-<m>` -> Hub.
    Two queries for a whole machine list."""
    owners: dict[str, SidecarOwner] = {}
    enrollments = fakts_models.AppMeshEnrollment.objects.filter(
        organization_id=layer.organization_id
    ).select_related("app", "device", "membership__user")
    for enrollment in enrollments:
        owners[enrollment.tag] = enrollment
    for hub in fakts_models.Hub.objects.filter(organization_id=layer.organization_id):
        owners[hub.mesh_tag] = hub
    return owners


_UNRESOLVED = object()


@strawberry.type
class ManagementMachine:
    instance: strawberry.Private[Machine]
    tailnet: strawberry.Private[str]
    layer_id: strawberry.Private[strawberry.ID]
    magic_dns_enabled: strawberry.Private[bool]
    sidecar_owners: strawberry.Private[object]

    def __init__(
        self,
        instance: Machine,
        tailnet: str,
        layer_id: strawberry.ID,
        magic_dns_enabled: bool = False,
        sidecar_owners: dict[str, SidecarOwner] | None = None,
    ) -> None:
        self.instance = instance
        self.tailnet = tailnet
        self.layer_id = layer_id
        # Whether the owning layer has MagicDNS on. Threaded in at construction so the
        # `magic_dns_name` field doesn't hit the DB per machine (avoids N+1 on the list page).
        self.magic_dns_enabled = magic_dns_enabled
        # `mesh_sidecar_owners(layer)`, loaded once by whoever builds the machine:
        # the fields below are plain resolvers and must not touch the database.
        self.sidecar_owners = sidecar_owners or {}
        self._owner = _UNRESOLVED

    def _sidecar_owner(self) -> SidecarOwner | None:
        """The AppMeshEnrollment or Hub whose sidecar this machine is, or None for
        a machine that joined on its own (an auth key or a login)."""
        if self._owner is _UNRESOLVED:
            owners = self.sidecar_owners
            self._owner = next(
                (owners[t] for t in self.instance.tags or [] if t in owners), None
            )
        return self._owner

    @strawberry.field(
        description="DEVICE: a machine that joined on its own (an auth key or a login). APP: the node an app runs as (its sidecar). HUB: the node of a hub server."
    )
    def kind(self) -> MachineKind:
        owner = self._sidecar_owner()
        if isinstance(owner, fakts_models.Hub):
            return MachineKind.HUB
        if owner is not None:
            return MachineKind.APP
        # A sidecar whose owner is gone (about to be swept) is still not a device.
        for tag in self.instance.tags or []:
            if tag.startswith("tag:app-"):
                return MachineKind.APP
            if tag.startswith("tag:hub-"):
                return MachineKind.HUB
        return MachineKind.DEVICE

    @strawberry.field(description="For an app node: the app it runs.")
    def app(self) -> Optional["ManagementApp"]:
        owner = self._sidecar_owner()
        return owner.app if isinstance(owner, fakts_models.AppMeshEnrollment) else None

    @strawberry.field(description="For an app node: the member who approved the app.")
    def user(self) -> Optional["ManagementUser"]:
        owner = self._sidecar_owner()
        return (
            owner.membership.user
            if isinstance(owner, fakts_models.AppMeshEnrollment)
            else None
        )

    @strawberry.field(
        description="For an app node: the registered device the app runs on, if it named one."
    )
    def device(self) -> Optional["ManagementDevice"]:
        owner = self._sidecar_owner()
        return (
            owner.device if isinstance(owner, fakts_models.AppMeshEnrollment) else None
        )

    @strawberry_django.field(
        description="For an app node: the app's most recently approved client (the page to reject it from)."
    )
    def client(self) -> Optional["ManagementClient"]:
        owner = self._sidecar_owner()
        if not isinstance(owner, fakts_models.AppMeshEnrollment):
            return None
        from fakts.services.mesh import enrollment_clients

        return (
            enrollment_clients(owner.membership_id, owner.app_id, owner.device_id)
            .order_by("-created_at")
            .first()
        )

    # strawberry_django.field, not strawberry.field: the hidden-hub check queries, and a
    # plain sync resolver runs on the event loop under ASGI (SynchronousOnlyOperation).
    @strawberry_django.field(description="For a hub node: the hub.")
    def hub(self, info: Info) -> Optional["ManagementHub"]:
        owner = self._sidecar_owner()
        return (  # type: ignore[return-value]
            _hidden_hub_for(info, owner)
            if isinstance(owner, fakts_models.Hub)
            else None
        )

    @strawberry.field
    def id(self) -> strawberry.ID:
        return strawberry.ID(self.instance.id)

    @strawberry.field
    def local_id(self) -> str:
        return self.instance.id

    @strawberry.field
    def name(self) -> str:
        return self.instance.name

    @strawberry.field
    def ipv4(self) -> str | None:
        return self.instance.ipv4

    @strawberry.field
    def ipv6(self) -> str | None:
        return self.instance.ipv6

    @strawberry.field
    def ephemeral(self) -> bool:
        return self.instance.ephemeral

    @strawberry.field
    def connected(self) -> bool:
        return self.instance.connected

    @strawberry.field
    def last_seen(self) -> datetime.datetime | None:
        return self.instance.last_seen

    @strawberry.field
    def tags(self) -> list[str]:
        return self.instance.tags

    @strawberry.field(
        description="The operating system reported by the machine, if known."
    )
    def os(self) -> str | None:
        return getattr(self.instance, "os", None)

    @strawberry.field(
        description="When the machine's node key expires, if key expiry is enabled."
    )
    def key_expiry(self) -> datetime.datetime | None:
        return getattr(self.instance, "key_expiry", None)

    @strawberry.field(
        description="Whether the machine is authorized on the tailnet, or null when unknown."
    )
    def authorized(self) -> bool | None:
        return getattr(self.instance, "authorized", None)

    @strawberry.field(
        description="Whether the machine is an external node (belongs to another tailnet), or null when unknown."
    )
    def is_external(self) -> bool | None:
        return getattr(self.instance, "is_external", None)

    @strawberry.field(
        description="The machine's MagicDNS name (e.g. `myhost.mytailnet.mesh.example.com`), or null "
        "when MagicDNS is disabled for the mesh or no suffix is configured."
    )
    def magic_dns_name(self) -> str | None:
        # MagicDNS off for this mesh -> the name would not resolve, so surface nothing.
        if not self.magic_dns_enabled:
            return None
        from ionscale.manager import magic_dns_name

        return magic_dns_name(
            self.instance.name, self.tailnet, getattr(self.instance, "fqdn", None)
        )


@strawberry.type(description="One machine's standing under tailnet lock.")
class ManagementTailnetLockNode:
    machine_id: str = strawberry.field(description="The ionscale machine id.")
    name: str = strawberry.field(description="The machine's name.")
    signed: bool = strawberry.field(
        description="Whether the machine's node key is signed by the key authority. An unsigned machine is registered but unreachable by locked peers until an existing signing node signs it."
    )


@strawberry.type(
    description="The state of tailnet lock for a mesh. Tailnet lock has two independent halves: the control plane grants the capability, but the key authority itself is created by running `tailscale lock init` on a machine. A mesh can sit with the capability granted and no authority indefinitely."
)
class ManagementTailnetLockStatus:
    capability_enabled: bool = strawberry.field(
        description="Whether the control plane grants machines the tailnet-lock capability. Required before `tailscale lock init` will work."
    )
    authority_active: bool = strawberry.field(
        description="Whether a key authority actually exists and is enforcing signatures. Only a client can bring this about."
    )
    authority_disabled: bool = strawberry.field(
        description="Whether an authority existed and was shut down with a disablement secret. Distinct from never having had one."
    )
    head: str = strawberry.field(
        description="The head of the tailnet key authority chain, empty when there is no authority."
    )
    nodes: list[ManagementTailnetLockNode] = strawberry.field(
        description="Every machine on the mesh and whether its key is signed."
    )


@strawberry_django.type(
    fakts_models.IonscaleLayer,
    description="A Layer is a transport layer that needs to be used to reach an alias. E.g a VPN layer or a Tor layer.",
    pagination=True,
    filters=filters.ManagementLayerFilter,
    ordering=filters.ManagementLayerOrdering,
)
class ManagementLayer:
    id: strawberry.ID
    organization: "ManagementOrganization" = strawberry_django.field(
        description="The organization that owns this alias."
    )
    kind: enums.LayerKind = strawberry.field(
        description="The kind of the layer. E.g. `VPN` or `TOR`"
    )
    name: str = strawberry.field(description="The name of the layer")
    description: str | None = strawberry.field(
        description="The description of the layer. This should be a human readable description of the layer."
    )
    logo: ManagementMediaStore | None = strawberry.field(
        description="The logo of the layer. This should be a url to a logo that can be used to represent the layer."
    )
    aliases: list["ManagementInstanceAlias"] = strawberry_django.field(
        description="The aliases that are reachable through this layer. An alias is a way to reach a service instance over this transport layer."
    )
    tailnet_name: str = strawberry.field(
        description="The tailnet name of the layer. This is only set for Ionscale layers."
    )
    magic_dns_enabled: bool = strawberry.field(
        description="Whether MagicDNS is enabled for this mesh."
    )
    https_enabled: bool = strawberry.field(
        description="Whether HTTPS certificates are enabled for this mesh. Requires MagicDNS."
    )
    auth_keys: list["ManagementIonscaleAuthKey"] = strawberry_django.field(
        description="The auth keys that are associated with this layer."
    )

    @strawberry.field(
        description="Tailnet lock status for this mesh (only works for IonscaleLayers). Null when the layer has no tailnet or ionscale is unreachable."
    )
    def tailnet_lock(self, info: Info) -> ManagementTailnetLockStatus | None:
        if not self.tailnet_name:
            return None
        try:
            status = get_ionscale_repo().get_tailnet_lock_status(self.tailnet_name)
        except Exception:
            # Same degradation as `machine` above: a mesh page should still
            # render when ionscale is down, rather than failing the whole query.
            return None
        return ManagementTailnetLockStatus(
            capability_enabled=status.capability_enabled,
            authority_active=status.authority_active,
            authority_disabled=status.authority_disabled,
            head=status.head,
            nodes=[
                ManagementTailnetLockNode(
                    machine_id=n.machine_id, name=n.name, signed=n.signed
                )
                for n in status.nodes
            ],
        )

    @strawberry_django.field(
        description="The machines associated with this layer (only works for IonscaleLayers)"
    )
    def machines(self, info: Info) -> list[ManagementMachine]:
        if self.tailnet_name:
            machines = get_ionscale_repo().list_machines(self.tailnet_name)
            owners = mesh_sidecar_owners(self)
            return [
                ManagementMachine(
                    instance=m,
                    tailnet=self.tailnet_name,
                    layer_id=self.id,
                    magic_dns_enabled=self.magic_dns_enabled,
                    sidecar_owners=owners,
                )
                for m in machines
            ]
        return []

    @strawberry_django.field(
        description="A specific machine associated with this layer (only works for IonscaleLayers)"
    )
    def machine(self, info: Info, id: str) -> ManagementMachine | None:
        """Look one machine up *within this layer's tailnet*.

        `ionscale machines get --machine-id` is a global lookup that takes no
        tailnet argument, so fetching by raw id and trusting the result returned
        another organization's machine — hostname, OS, tailnet IPs, ACL tags,
        key expiry — labelled as if it were on the caller's own tailnet. Resolve
        through `list_machines(self.tailnet_name)` instead, which is the same
        pattern the root `machine` resolver uses and documents as its
        authorization check.
        """
        if not self.tailnet_name:
            return None
        try:
            machines = get_ionscale_repo().list_machines(self.tailnet_name)
        except Exception:
            return None
        match = next((m for m in machines if str(m.id) == str(id)), None)
        if match is None:
            return None
        return ManagementMachine(
            instance=match,
            tailnet=self.tailnet_name,
            layer_id=self.id,
            magic_dns_enabled=self.magic_dns_enabled,
            sidecar_owners=mesh_sidecar_owners(self),
        )

    @classmethod
    def get_queryset(
        cls, queryset: QuerySet[fakts_models.IonscaleLayer], info: Info
    ) -> QuerySet[fakts_models.IonscaleLayer]:
        return queryset.filter(
            full_member_q("organization", info.context.request.user)
        ).distinct()


@strawberry_django.type(
    fakts_models.IonscaleAuthKey,
    filters=filters.ManagementIonscaleAuthKeyFilter,
    ordering=filters.ManagementIonscaleAuthKeyOrdering,
    pagination=True,
)
class ManagementIonscaleAuthKey:
    id: strawberry.ID
    created_at: datetime.datetime
    ephemeral: bool
    tags: list[str]
    creator: "ManagementUser"
    layer: ManagementLayer

    @strawberry_django.field(
        description="The pre-authorized mesh key. A live mesh-join credential: only returned to the key's creator and to the organization's owner/admins, null for everyone else.",
        only=["key", "creator", "layer"],
        select_related=["layer"],
    )
    def key(self, info: Info) -> str | None:
        caller = _caller(info)
        if caller is None:
            return None
        if self.creator_id == caller.id or is_owner_or_admin(
            caller, self.layer.organization
        ):
            return self.key
        return None

    @classmethod
    def get_queryset(
        cls, queryset: QuerySet[fakts_models.IonscaleAuthKey], info: Info
    ) -> QuerySet[fakts_models.IonscaleAuthKey]:
        return queryset.filter(
            full_member_q("layer__organization", info.context.request.user)
        ).distinct()


@strawberry_django.type(
    fakts_models.Release,
    ordering=filters.ManagementReleaseOrdering,
    description="A Release is a version of an app. Releases might change over time. E.g. a release might be updated to fix a bug, and the release might be updated to add a new feature. This is why they are the home for `scopes` and `requirements`, which might change over the release cycle.",
)
class ManagementRelease:
    id: strawberry.ID
    app: ManagementApp = strawberry_django.field(
        description="The app that this release belongs to."
    )
    version: fakts_scalars.Version = strawberry.field(
        description="The version of the release. This should be a string that identifies the version of the release. We enforce semantic versioning notation. E.g. `0.1.0`. The version is unique per app."
    )
    name: str = strawberry.field(
        description="The name of the release. This should be a string that identifies the release beyond the version number. E.g. `canary`."
    )
    logo: ManagementMediaStore | None = strawberry.field(
        description="The logo of the release. This should be a url to a logo that can be used to represent the release."
    )
    scopes: list[str] = strawberry.field(
        description="The scopes of the release. Scopes are used to limit the access of a client to a user's data. They represent app-level permissions."
    )
    clients: list["ManagementClient"] = strawberry_django.field(
        description="The clients of the release"
    )

    @strawberry_django.field(
        description="The requirements of the release: the services a client of this release needs mapped before it can run."
    )
    def requirements(self, info: Info) -> list[ManagementStagingRequirement]:
        raw = self.requirements
        if isinstance(raw, dict):
            raw = list(raw.values())
        if not isinstance(raw, list):
            return []
        out: list[ManagementStagingRequirement] = []
        for entry in raw:
            if not isinstance(entry, dict):
                continue
            try:
                out.append(
                    ManagementStagingRequirement.from_pydantic(
                        base_models.Requirement(**entry)
                    )
                )
            except (PydanticValidationError, TypeError):
                continue
        return out

    @classmethod
    def get_queryset(
        cls, queryset: QuerySet[fakts_models.Release], info: Info
    ) -> QuerySet[fakts_models.Release]:
        return _membership_scoped(queryset, info, "app__organization")


@strawberry_django.type(
    fakts_models.DeviceGroup,
    description="A DeviceGroup is a group of compute nodes that can be used to run clients. DeviceGroups can be used to group compute nodes by location, hardware type, or any other criteria.",
    pagination=True,
    filters=filters.ManagementDeviceGroupFilter,
    ordering=filters.ManagementDeviceGroupOrdering,
)
class ManagementDeviceGroup:
    id: strawberry.ID
    name: str = strawberry.field(description="The name of the device group.")

    @strawberry_django.field(description="The number of devices in this device group.")
    def devices(self, info: Info) -> list["ManagementDevice"]:
        return self.devices.all()

    @classmethod
    def get_queryset(
        cls, queryset: QuerySet[fakts_models.DeviceGroup], info: Info
    ) -> QuerySet[fakts_models.DeviceGroup]:
        return queryset.filter(
            full_member_q("organization", info.context.request.user)
        ).distinct()


@strawberry_django.type(
    fakts_models.Device,
    filters=filters.ManagementDeviceFilter,
    ordering=filters.ManagementDeviceOrdering,
    pagination=True,
)
class ManagementDevice:
    id: strawberry.ID
    name: str | None
    node_id: strawberry.ID = strawberry_django.field(deprecation_reason="Use deviceId.")

    @strawberry_django.field(
        description="The (per-organization hashed) id of the device."
    )
    def device_id(self) -> strawberry.ID:
        return self.node_id

    clients: list["ManagementClient"]
    organization: "ManagementOrganization" = strawberry_django.field(
        description="The organization that owns this compute node."
    )
    service_instances: list[ManagementServiceInstance] = strawberry_django.field(
        description="The service instances that are associated with this compute node."
    )
    device_groups: list[ManagementDeviceGroup] = strawberry_django.field(
        description="The device groups that belong to this compute node."
    )

    @classmethod
    def get_queryset(
        cls, queryset: QuerySet[fakts_models.Device], info: Info
    ) -> QuerySet[fakts_models.Device]:
        # Devices are scoped to every organization the caller is a member of (matching
        # ManagementDeviceGroup / ManagementClient). Callers narrow to a single org via
        # the `organization` filter (e.g. the /organization/:orgId/devices page); scoping
        # to only the active org would hide devices of orgs the user is legitimately in.
        return queryset.filter(
            full_member_q("organization", info.context.request.user)
        ).distinct()


@strawberry.type(
    description="A Public Source is a source of information about a client that is publicly available. E.g. a GitHub repository or a website."
)
class ManagementPublicSource:
    kind: str = strawberry.field(
        description="The kind of the public source. E.g. `github` or `website`."
    )
    url: str = strawberry.field(description="The url of the public source.")


@strawberry_django.type(
    fakts_models.UsedAlias,
    pagination=True,
    ordering=filters.ManagementUsedAliasOrdering,
)
class ManagementUsedAlias:
    id: strawberry.ID
    key: str
    alias: ManagementInstanceAlias | None = strawberry.field(
        description="The alias that is used."
    )
    client: "ManagementClient" = strawberry_django.field(
        description="The client that is using the alias."
    )
    valid: bool = strawberry.field(description="Is the alias valid for the client?")
    reason: str | None = strawberry.field(
        description="If the alias is not valid, the reason why it is not valid."
    )

    @classmethod
    def get_queryset(
        cls, queryset: QuerySet[fakts_models.UsedAlias], info: Info
    ) -> QuerySet[fakts_models.UsedAlias]:
        return _membership_scoped(queryset, info, "client__organization")


@strawberry.type(
    description="One per-requirement entry in a client report snapshot: which alias was resolved for a requirement key and whether it was reachable."
)
class ManagementReportEntry:
    key: str = strawberry.field(
        description="The requirement key this entry reports on."
    )
    valid: bool = strawberry.field(
        description="Was the resolved alias reachable when the client reported?"
    )
    reason: str | None = strawberry.field(
        description="If the alias was not reachable, the reason the client gave."
    )
    alias: ManagementInstanceAlias | None = strawberry.field(
        description="The alias the client resolved this requirement to (resolved live; may be null if it no longer exists or none was reported)."
    )


@strawberry_django.type(
    fakts_models.Report,
    description="A point-in-time snapshot of a client's self-report (functional flag + per-requirement alias reports). Only the latest few per client are retained.",
    filters=filters.ManagementReportFilter,
    ordering=filters.ManagementReportOrdering,
    pagination=True,
)
class ManagementReport:
    id: strawberry.ID
    client: "ManagementClient" = strawberry_django.field(
        description="The client this report belongs to."
    )
    functional: bool = strawberry_django.field(
        description="Did the client report itself as functional at report time?"
    )
    created_at: datetime.datetime = strawberry_django.field(
        description="When the client submitted this report."
    )
    resolved_at: datetime.datetime | None = strawberry_django.field(
        description="When an operator acknowledged this report; null while it still needs attention."
    )
    resolved_by: Optional["ManagementUser"] = strawberry_django.field(
        description="The member who acknowledged this report."
    )
    resolution_note: str | None = strawberry_django.field(
        description="Optional note the operator left when acknowledging this report."
    )

    @strawberry_django.field(
        description="Has this report been acknowledged? Acknowledging does not change what the client reported — it only takes the client off the dashboard's action list until its next report."
    )
    def is_resolved(self, info: Info) -> bool:
        return self.resolved_at is not None

    @strawberry_django.field(
        description="The per-requirement alias reports captured in this snapshot."
    )
    def entries(self, info: Info) -> list[ManagementReportEntry]:
        entries: list[ManagementReportEntry] = []
        for key, report in (self.alias_reports or {}).items():
            alias_id = report.get("alias_id")
            alias = (
                fakts_models.InstanceAlias.objects.filter(id=alias_id).first()
                if alias_id
                else None
            )
            entries.append(
                ManagementReportEntry(
                    key=key,
                    valid=report.get("valid", False),
                    reason=report.get("reason"),
                    alias=alias,
                )
            )
        return entries

    @classmethod
    def get_queryset(
        cls, queryset: QuerySet[fakts_models.Report], info: Info
    ) -> QuerySet[fakts_models.Report]:
        return queryset.filter(
            full_member_q("client__organization", info.context.request.user)
        ).distinct()


@strawberry_django.type(
    fakts_models.BugReport,
    description="A bug a person reported from inside a client, with what the client recorded around it. It belongs to the client it was filed from and remembers that client's release. Owners and admins of an organization see all of its reports; anyone sees the ones they filed.",
    filters=filters.ManagementBugReportFilter,
    ordering=filters.ManagementBugReportOrdering,
    pagination=True,
)
class ManagementBugReport:
    id: strawberry.ID
    organization: "ManagementOrganization" = strawberry_django.field(
        description="The organization the report was filed in."
    )
    client: Optional["ManagementClient"] = strawberry_django.field(
        description="The client the report was filed from. Null once that client is gone."
    )
    release: ManagementRelease | None = strawberry_django.field(
        description="The release that client ran when the report was filed."
    )
    reporter: Optional["ManagementUser"] = strawberry_django.field(
        description="Who filed it."
    )
    title: str = strawberry_django.field(
        description="The first line of what the reporter wrote."
    )
    description: str = strawberry_django.field(
        description="What happened, in the reporter's words."
    )
    expected: str | None = strawberry_django.field(
        description="What the reporter expected instead."
    )
    route: str | None = strawberry_django.field(
        description="The page the reporter was on."
    )
    app_version: str | None = strawberry_django.field(
        description="The version the client says it runs."
    )
    platform: str | None = strawberry_django.field(
        description="The operating system the client says it runs on."
    )
    diagnostics: JSON = strawberry_django.field(
        description="What the client recorded: recent errors, failed requests, steps, console. Its shape is the client's."
    )
    created_at: datetime.datetime = strawberry_django.field(
        description="When it was filed."
    )
    resolved_at: datetime.datetime | None = strawberry_django.field(
        description="When an admin closed it; null while it is open."
    )
    resolved_by: Optional["ManagementUser"] = strawberry_django.field(
        description="The admin who closed it."
    )
    resolution_note: str | None = strawberry_django.field(
        description="What the admin noted when closing it."
    )
    forwarded_at: datetime.datetime | None = strawberry_django.field(
        description="When an admin passed it on to the app's issue tracker."
    )
    forwarded_by: Optional["ManagementUser"] = strawberry_django.field(
        description="The admin who passed it on."
    )
    forwarded_url: str | None = strawberry_django.field(
        description="The issue it became, when the admin recorded it."
    )
    github_repo: str | None = strawberry_django.field(
        description="owner/name of the repository lok opened the issue in, when lok opened it."
    )
    github_issue_number: int | None = strawberry_django.field(
        description="The number of the issue lok opened."
    )
    github_issue_state: str | None = strawberry_django.field(
        description="`open` or `closed`, as GitHub last reported it."
    )

    @strawberry_django.field(
        description="Is the screenshot published with the forwarded issue (readable without signing in)?",
        only=["screenshot_token"],
    )
    def screenshot_published(self, info: Info) -> bool:
        return bool(self.screenshot_token)

    @strawberry_django.field(
        description="Whether lok can open the GitHub issue for this report itself (the app declared a repository and lok's GitHub App is installed there), and the issue it would open, for an admin to review. Ask for it on one report, not on a list: it may call GitHub.",
        select_related=["client"],
    )
    def github_forwarding(self, info: Info) -> "ManagementGithubForwarding":
        from fakts.services import github

        found = github.availability(self)
        return ManagementGithubForwarding(
            available=found.available,
            repo=found.repo,
            reason=found.reason,
            title=github.issue_title(self),
            body=github.issue_body(self),
        )

    @strawberry_django.field(
        description="Has an admin closed this report?", only=["resolved_at"]
    )
    def is_resolved(self, info: Info) -> bool:
        return self.resolved_at is not None

    @strawberry_django.field(
        description="The app the report is about: the app of the release it was filed from.",
        select_related=["release__app"],
    )
    def app(self, info: Info) -> ManagementApp | None:
        return self.release.app if self.release_id else None

    @strawberry_django.field(
        description="Does the report carry a screenshot?",
        only=["screenshot_content_type"],
    )
    def has_screenshot(self, info: Info) -> bool:
        return bool(self.screenshot_content_type)

    @strawberry_django.field(
        description="The screenshot as a data URL. Kept in the database and served only here, to those who may read the report. Ask for it on one report, not on a list.",
        only=["screenshot", "screenshot_content_type"],
    )
    def screenshot(self, info: Info) -> str | None:
        import base64

        if not self.screenshot or not self.screenshot_content_type:
            return None
        return f"data:{self.screenshot_content_type};base64,{base64.b64encode(bytes(self.screenshot)).decode('ascii')}"

    @classmethod
    def get_queryset(
        cls, queryset: QuerySet[fakts_models.BugReport], info: Info
    ) -> QuerySet[fakts_models.BugReport]:
        return fakts_models.BugReport.visible_to(queryset, info.context.request.user)


@strawberry.type(
    description="Forwarding a bug report to GitHub through lok's GitHub App."
)
class ManagementGithubForwarding:
    available: bool = strawberry.field(
        description="Can lok open the issue itself? When false, forward with the prefilled link."
    )
    repo: str | None = strawberry.field(
        description="owner/name of the repository the app declared."
    )
    reason: str | None = strawberry.field(
        description="Why lok cannot open the issue itself, when it cannot."
    )
    title: str = strawberry.field(description="The issue title lok proposes.")
    body: str = strawberry.field(
        description="The issue body lok proposes, rendered from the report. Review it: the repository is usually public."
    )


@strawberry_django.type(
    fakts_models.Client,
    description="""A client is a way of authenticating users with a release.
 The strategy of authentication is defined by the kind of client. And allows for different authentication flow. 
 E.g a client can be a DESKTOP app, that might be used by multiple users, or a WEBSITE that wants to connect to a user's account, 
 but also a DEVELOPMENT client that is used by a developer to test the app. The client model thinly wraps the oauth2 client model, which is used to authenticate users.""",
    filters=filters.ManagementClientFilter,
    ordering=filters.ManagementClientOrdering,
    pagination=True,
)
class ManagementClient:
    id: strawberry.ID
    mandate: Optional["ManagementMandate"] = strawberry_django.field(
        description="The mandate this client logs in with, if it logs in with a key."
    )
    functional: bool = strawberry_django.field(
        description="Is this client functional? A non-functional client cannot be used to authenticate users."
    )
    release: ManagementRelease | None = strawberry_django.field(
        description="The release that this client belongs to. Null for clients that are not bound to an app release: hub identities, relying parties, and registrations that are still awaiting approval."
    )
    public: bool = strawberry_django.field(
        description="Is this client public? A public client has no client secret and authenticates through a user-facing flow (device code / PKCE) instead."
    )

    @strawberry_django.field(
        description="The kind of the client. The kind defines the authentication flow that is used to authenticate users with this client.",
        only=["kind"],
    )
    def kind(self, info: Info) -> fakts_enums.ClientKind:
        # The strawberry enum members wrap `enum_value(...)` definitions, so map
        # by member name (the model stores the lowercase value).
        try:
            return fakts_enums.ClientKind[str(self.kind or "").upper()]
        except KeyError:
            return fakts_enums.ClientKind.DEVELOPMENT

    @strawberry_django.field(
        description="The operational role of the client: INTERFACE (a human interface operated by a user) vs AGENT (an autonomous client authorized once that then runs unattended, receiving tasks).",
        only=["role"],
    )
    def role(self, info: Info) -> fakts_enums.ClientRole:
        try:
            return fakts_enums.ClientRole[str(self.role or "").upper()]
        except KeyError:
            return fakts_enums.ClientRole.INTERFACE

    @strawberry_django.field(
        description="The user this client acts for (derived from its membership).",
        only=["membership"],
        select_related=["membership__user"],
    )
    def user(self, info: Info) -> ManagementUser | None:
        return self.membership.user if self.membership_id else None

    organization: ManagementOrganization | None = strawberry_django.field(
        description="The organization this client is bound to. Null until a registration is approved, and for global relying-party clients."
    )
    logo: ManagementMediaStore | None = strawberry_django.field(
        description="The logo of the release. This should be a url to a logo that can be used to represent the release."
    )
    name: str = strawberry_django.field(
        description="The name of the client. This is a human readable name of the client."
    )
    mappings: list["ManagementServiceInstanceMapping"] = strawberry_django.field(
        description="The mappings of the client. A mapping is a mapping of a service to a service instance. This is used to configure the hub."
    )
    used_aliases: list[ManagementUsedAlias] = strawberry_django.field(
        description="The aliases that are used by this client."
    )
    last_reported_at: datetime.datetime | None = strawberry_django.field(
        description="The last time the client reported in. This is used to determine if the client is active or not."
    )
    scopes: list["ManagementScope"] = strawberry_django.field(
        description="The scopes that are granted to this client."
    )
    reports: list["ManagementReport"] = strawberry_django.field(
        description="The retained self-reports of this client, most recent first."
    )
    last_healthy_report: Optional["ManagementReport"] = strawberry_django.field(
        description="The most recent report where the client was functional; null if it has never reported healthy."
    )
    latest_report_resolved: bool = strawberry_django.field(
        description="Has an operator acknowledged this client's most recent report? Reset by every incoming report."
    )
    report_requested_at: datetime.datetime | None = strawberry_django.field(
        description="When an operator asked this client to re-report its configuration; null when nothing is pending. While set, the client's token responses carry `please_report`."
    )
    report_requested_by: ManagementUser | None = strawberry_django.field(
        description="The operator who asked this client to re-report."
    )

    @strawberry_django.field(
        description="Is this client being asked to re-report its configuration? True until the client's next report arrives.",
        only=["report_requested_at"],
    )
    def please_report(self, info: Info) -> bool:
        return self.report_requested_at is not None

    @strawberry_django.field(
        description="Whether this client can still refresh its tokens. ACTIVE: it has a live session. EXPIRED: its refresh chain ran out, or it never collected a token. REVOKED: it was rejected (by its approver or an admin) or revoked by reuse detection; it has to be approved again.",
        only=["client_id"],
    )
    def access_state(self, info: Info) -> "PriorAccessState":
        from fakts.services import clients as client_services

        return PriorAccessState(client_services.client_access_state(self))

    @strawberry_django.field(
        description="The app manifest this client was registered with, if it parses."
    )
    def manifest(self, info: Info) -> ManagementStagingManifest | None:
        if not self.manifest:
            return None
        try:
            return ManagementStagingManifest.from_pydantic(
                base_models.Manifest(**self.manifest)
            )
        except (PydanticValidationError, TypeError):
            return None

    @strawberry_django.field(
        description="The issue url of the client. This is the url where users can report issues and get more information about the client."
    )
    def issue_url(self, info: Info) -> str | None:
        for source in self.public_sources:
            if source.get("kind", "").lower() == "github":
                return source.get("url") + "/issues/new"

        return None

    @strawberry_django.field(
        description="The public sources of the client. These are the public sources where users can find more information about the client."
    )
    def public_sources(self, info: Info) -> list[ManagementPublicSource]:
        sources = []
        for source in self.public_sources:
            sources.append(
                ManagementPublicSource(
                    kind=source.get("kind"),
                    url=source.get("url"),
                )
            )
        return sources

    @strawberry_django.field(
        description="The device (compute node) this client runs on, if it registered one."
    )
    def device(self, info: Info) -> Optional["ManagementDevice"]:
        return self.node

    @strawberry_django.field(
        description="The client's most recent report; null if it has never reported."
    )
    def latest_report(self, info: Info) -> Optional["ManagementReport"]:
        return self.reports.order_by("-created_at", "-id").first()

    @classmethod
    def get_queryset(
        cls, queryset: QuerySet[fakts_models.Client], info: Info
    ) -> QuerySet[fakts_models.Client]:
        return (
            queryset.filter(full_member_q("organization", info.context.request.user))
            .exclude(hub_id__in=_hidden_hubs(info))
            .distinct()
        )


@strawberry_django.type(
    fakts_models.Client,
    filters=filters.ManagementOAuth2ClientFilter,
    pagination=True,
    description="""The OAuth2 identity view of a (unified) client — what the consent page needs to display.""",
)
class ManagementOAuth2Client:
    id: strawberry.ID
    name: str
    client_id: str
    kind: str


@strawberry.enum(description="Whether an approved client can still refresh its tokens.")
class PriorAccessState(str, Enum):
    ACTIVE = "active"
    EXPIRED = "expired"
    REVOKED = "revoked"


@strawberry.type(
    description=(
        "A client the caller previously approved for the same app on the same device "
        "as a pending device code. Informational only: the device id in a manifest is "
        "self-asserted, so this never shortcuts consent."
    )
)
class ManagementPriorAuthorization:
    hub: ManagementHub = strawberry.field(
        description="The hub the earlier approval bound the app to."
    )
    client: ManagementClient = strawberry.field(
        description="The surviving client row of that approval. Re-approving into the same hub replaces it."
    )
    version: str = strawberry.field(
        description="The app version that was approved back then."
    )
    scopes: list[str] = strawberry.field(
        description="The scope identifiers that approval granted, for diffing against the new request."
    )
    authorized_at: datetime.datetime = strawberry.field(
        description="When the earlier approval happened."
    )
    last_seen_at: datetime.datetime | None = strawberry.field(
        description="When that client last reported in."
    )
    access_state: PriorAccessState = strawberry.field(
        description="ACTIVE: it can still refresh (parallel install). EXPIRED: its refresh chain ran out. REVOKED: an operator or reuse detection revoked it — re-approval undoes that."
    )


@strawberry.enum(description="Whether a sign-in by redirect may return to its address, for the person approving it.")
class ReturnVerdict(str, Enum):
    ALLOWED = "allowed"
    APPROVER_ALLOWS = "approver_allows"
    ADMIN_ALLOWS = "admin_allows"
    NEEDS_ADMIN = "needs_admin"
    BLOCKED = "blocked"


@strawberry.enum(description="What a return address is: an app's scheme, a website's origin or the local machine.")
class ReturnAddressKind(str, Enum):
    SCHEME = "scheme"
    ORIGIN = "origin"
    LOOPBACK = "loopback"


@strawberry.enum(description="Where an organization's return address stands.")
class ReturnAddressState(str, Enum):
    PENDING = "pending"
    ALLOWED = "allowed"
    BLOCKED = "blocked"


@strawberry.type(
    description=(
        "Where a sign-in by redirect returns to, and whether it may into one organization. "
        "ALLOWED: it may. APPROVER_ALLOWS: new to the organization; approving allows it for "
        "the organization. ADMIN_ALLOWS: the organization is locked down and the caller, an "
        "admin, may allow it (explicitly). NEEDS_ADMIN: an admin must allow it first; the "
        "caller may request it. BLOCKED: an admin blocked it."
    )
)
class ManagementReturnCheck:
    kind: ReturnAddressKind
    value: str
    verdict: ReturnVerdict


@strawberry_django.type(
    fakts_models.ReturnAddressEntry,
    pagination=True,
    description="An app scheme or website origin sign-ins into an organization may (or may not) return to.",
)
class ManagementReturnAddress:
    id: strawberry.ID
    value: str
    app_identifier: str
    note: str
    created_at: datetime.datetime
    decided_at: datetime.datetime | None
    organization: "ManagementOrganization"
    requested_by: Optional["ManagementUser"]
    decided_by: Optional["ManagementUser"]

    @classmethod
    def get_queryset(
        cls, queryset: QuerySet[fakts_models.ReturnAddressEntry], info: Info
    ) -> QuerySet[fakts_models.ReturnAddressEntry]:
        return _membership_scoped(queryset, info, "organization")

    @strawberry_django.field(only=["kind"])
    def kind(self) -> ReturnAddressKind:
        return ReturnAddressKind(self.kind)

    @strawberry_django.field(only=["status"])
    def status(self) -> ReturnAddressState:
        return ReturnAddressState(self.status)


@strawberry_django.type(
    fakts_models.DeviceCode,
    filters=filters.ManagementDeviceCodeFilter,
    pagination=True,
    description="""A DeviceCode is used for the device code flow for client authentication.""",
)
class ManagementDeviceCode:
    id: strawberry.ID
    created_at: datetime.datetime
    expires_at: datetime.datetime
    code: str
    denied: bool
    request_auth_key: bool = strawberry_django.field(
        description="Whether the app asked for a pre-authorized key to the organization's mesh. "
        "Accepting with `allowIonscale` (the default) grants it."
    )

    @strawberry_django.field(
        description="How this sign-in ends: DEVICE, the device polls for it; REDIRECT, the browser returns to the app with a code."
    )
    def mode(self) -> str:
        return str(self.mode).upper()

    @strawberry_django.field(
        description="Where the browser returns once a sign-in by redirect is decided (null for a device code)."
    )
    def redirect_uri(self) -> str | None:
        return self.redirect_uri if self.is_redirect else None

    @strawberry_django.field(
        description=(
            "Where to send the browser now: the redirect URI with the code once approved, "
            "or with access_denied once declined. Null until decided, for a device code, "
            "and for anyone but the person who approved it."
        ),
    )
    def return_to(self, info: Info) -> str | None:
        from fakts.services import device_codes

        if not self.is_redirect:
            return None
        if not self.denied:
            caller = _caller(info)
            client = self.client
            if caller is None or not client.membership_id or client.membership.user_id != caller.pk:
                return None
        return device_codes.return_to(self)

    @strawberry_django.field(
        description="Whether this sign-in by redirect may return to its address, if approved into the organization (null for a device code)."
    )
    def return_address(
        self, info: Info, organization: strawberry.ID
    ) -> ManagementReturnCheck | None:
        from graphql import GraphQLError

        from api.management.authz import DENIED
        from fakts import return_addresses
        from fakts.services.mandates import is_org_admin

        if not self.is_redirect:
            return None
        caller = _caller(info)
        membership = (
            models.Membership.objects.filter(user=caller, organization_id=organization)
            .select_related("organization")
            .first()
            if caller is not None
            else None
        )
        if membership is None:
            raise GraphQLError(DENIED)
        address = return_addresses.parse_return(self.redirect_uri)
        app_identifier = (self.staging_manifest or {}).get("identifier")
        verdict = return_addresses.verdict(
            address, membership.organization, is_org_admin(membership), app_identifier
        )
        return ManagementReturnCheck(
            kind=ReturnAddressKind(address.kind.value),
            value=address.value,
            verdict=ReturnVerdict(verdict.value),
        )

    @classmethod
    def get_queryset(
        cls, queryset: QuerySet[fakts_models.DeviceCode], info: Info
    ) -> QuerySet[fakts_models.DeviceCode]:
        """By-id access is scoped to codes accepted into one of the caller's
        organizations. A *pending* code has no organization yet and is therefore
        not reachable by id at all — the `...ByCode` queries are the capability
        path for it (the code is what the device displayed)."""
        return _membership_scoped(queryset, info, "organization")

    @strawberry_django.field(
        description="The (bound) client this code was accepted into. Null while pending — the staged registration exists but is not approved yet.",
        only=["client"],
    )
    def client(self, info: Info) -> ManagementClient | None:
        return self.client if self.client.membership_id else None

    @strawberry_django.field(
        description="The requested client kind (written onto the staged client at registration)",
        only=["client"],
    )
    def staging_kind(self, info: Info) -> str:
        return self.client.kind

    @strawberry_django.field(
        description="Whether this device code is for a public client", only=["client"]
    )
    def staging_public(self, info: Info) -> bool:
        return self.client.public

    @strawberry_django.field(description="The staging manifest for this device code")
    def staging_manifest(self, info: Info) -> ManagementStagingManifest | None:
        if not self.staging_manifest:
            return None
        try:
            return ManagementStagingManifest.from_pydantic(
                base_models.Manifest(**self.staging_manifest)
            )
        except (PydanticValidationError, TypeError):
            return None

    @strawberry_django.field(
        description=(
            "Clients the caller already approved for this app on this device, most recently "
            "seen first. Empty when the manifest carries no device id or nothing matches. "
            "Scoped to the caller's own approvals in organizations they belong to."
        )
    )
    def prior_authorizations(self, info: Info) -> list[ManagementPriorAuthorization]:
        from fakts.services import clients as client_services

        caller = _caller(info)
        if caller is None or not self.staging_manifest:
            return []
        try:
            manifest = base_models.Manifest(**self.staging_manifest)
        except (PydanticValidationError, TypeError):
            return []

        return [
            ManagementPriorAuthorization(
                hub=client.hub,
                client=client,
                version=client.release.version if client.release_id else "",
                scopes=sorted(
                    s.identifier for s in client.scopes.all() if s.identifier
                ),
                authorized_at=client.created_at,
                last_seen_at=client.last_reported_at,
                access_state=PriorAccessState(
                    client_services.client_access_state(client)
                ),
            )
            for client in client_services.find_prior_clients(manifest, caller)
        ]


@strawberry_django.type(
    fakts_models.DeviceCode,
    filters=filters.ManagementHubDeviceCodeFilter,
    pagination=True,
    description="""A HubDeviceCode is a hub-kind staged authorization (unified DeviceCode model).""",
)
class ManagementHubDeviceCode:
    id: strawberry.ID
    created_at: datetime.datetime
    expires_at: datetime.datetime
    code: str
    denied: bool

    @strawberry_django.field(
        description="The hub this code was accepted into. Null while pending, and null unless the caller is a member of the hub's organization.",
        only=["client"],
    )
    def hub(self, info: Info) -> ManagementHub | None:
        try:
            hub = self.client.hub_identity
        except fakts_models.Hub.DoesNotExist:
            return None
        if hub is None:
            return None
        caller = _caller(info)
        if caller is None:
            return None
        if not is_full_member(caller, hub.organization):
            return None
        return _hidden_hub_for(info, hub)  # type: ignore[return-value]

    @strawberry_django.field(description="The hub manifest for this device code")
    def manifest(self, info: Info) -> ManagementHubManifest | None:
        if not self.staging_manifest:
            return None
        try:
            return ManagementHubManifest.from_pydantic(
                base_models.HubManifest(**self.staging_manifest)
            )
        except (PydanticValidationError, TypeError):
            return None

    @classmethod
    def get_queryset(
        cls, queryset: QuerySet[fakts_models.DeviceCode], info: Info
    ) -> QuerySet[fakts_models.DeviceCode]:
        """See ``ManagementDeviceCode.get_queryset``: pending hub codes are reachable
        only through ``hubDeviceCodeByCode``."""
        return _membership_scoped(queryset, info, "organization")


@strawberry_django.type(
    fakts_models.MeshDeviceCode,
    filters=filters.ManagementMeshDeviceCodeFilter,
    pagination=True,
    description="""A MeshDeviceCode is used for the device-code flow that lets a machine join an organization's mesh.""",
)
class ManagementMeshDeviceCode:
    id: strawberry.ID
    user: ManagementUser | None
    created_at: datetime.datetime
    expires_at: datetime.datetime
    code: str
    requested_machine_name: str | None
    machine_name: str | None
    description: str | None
    denied: bool
    relay: bool = strawberry_django.field(
        description="Whether the machine was let in as a peer relay (set on accept)."
    )

    @strawberry_django.field(
        description="Whether the machine asks to join as a peer relay: to forward UDP for the "
        "organization's nodes that find no direct path to each other. It forwards what it cannot "
        "read, but carries the traffic and sees who talks to whom; accept with `relay: true` to let it."
    )
    def requested_relay(self) -> bool:
        return self.staging_relay

    @classmethod
    def get_queryset(
        cls, queryset: QuerySet[fakts_models.MeshDeviceCode], info: Info
    ) -> QuerySet[fakts_models.MeshDeviceCode]:
        """A mesh device code carries no organization of its own; it is tied to a
        tenant only once accepted (through the minted key's layer) or to the user
        who requested it. Pending codes are reachable only via ``meshDeviceCodeByCode``."""
        user = info.context.request.user
        return queryset.filter(
            Q(user=user) | full_member_q("auth_key__layer__organization", user)
        ).distinct()

    # NB: the minted pre-auth key is deliberately NOT exposed here. The by-code lookup is
    # unauthenticated-preview-friendly, so surfacing the secret would leak a live mesh-join
    # credential to anyone who learns the code. The machine receives the key only via the
    # REST /f/meshchallenge/ poll (gated on the secret challenge_code).


@strawberry.type(description="A requirement as a mandate pins it.")
class ManagementRequirementPin:
    key: str
    service: str


@strawberry.type(description="A setting slot as a mandate pins it.")
class ManagementSettingPin:
    key: str
    kind: str | None
    required: bool


@strawberry.type(
    description="The ceiling a mandate puts on the apps that log in under it. A null field is open."
)
class ManagementMandatePin:
    identifier: str | None = strawberry.field(
        description="The app. Null: fixed by the first app that logs in."
    )
    version: str | None = strawberry.field(
        description="The release. Null: every release."
    )
    device_id: str | None = strawberry.field(
        description="The device. Null: any device."
    )
    scopes: list[str] | None = strawberry.field(
        description="The most scopes an app may ask for. Null: the organization's."
    )
    requirements: list[ManagementRequirementPin] | None = strawberry.field(
        description="The most requirements an app may ask for. Null: any."
    )
    settings: list[ManagementSettingPin] | None = strawberry.field(
        default=None,
        description="The most setting slots an app may declare. Null: any.",
    )


@strawberry_django.type(
    fakts_models.Mandate,
    filters=filters.ManagementMandateFilter,
    pagination=True,
    ordering=filters.ManagementMandateOrdering,
    description="A standing authority to act as the grantor, inside one hub, up to a pinned app. Whoever holds its key logs in as the grantor, or the agent app it names may issue keys under it. It dies with whoever issued it.",
)
class ManagementMandate:
    id: strawberry.ID
    hub: ManagementHub = strawberry_django.field(
        description="The hub the clients compose against."
    )

    @strawberry_django.field(description="Who may use the mandate.", only=["claimant"])
    def claimant(self, info: Info) -> fakts_enums.MandateClaimant:
        return fakts_enums.MandateClaimant[str(self.claimant).upper()]

    @strawberry_django.field(description="Who issued the mandate.", only=["origin"])
    def origin(self, info: Info) -> fakts_enums.MandateOrigin:
        return fakts_enums.MandateOrigin[str(self.origin).upper()]

    @strawberry_django.field(
        description="Why the mandate was withdrawn.", only=["revocation_reason"]
    )
    def revocation_reason(self, info: Info) -> fakts_enums.MandateRevocation | None:
        return (
            fakts_enums.MandateRevocation[str(self.revocation_reason).upper()]
            if self.revocation_reason
            else None
        )

    label: str = strawberry_django.field(description="A human name for the mandate.")
    key_prefix: str = strawberry_django.field(
        description="The first characters of the key, to recognise it by. Empty for an agent mandate."
    )
    agent_identifier: str | None = strawberry_django.field(
        description="The app allowed to issue keys under this mandate. Null for a keyed mandate."
    )
    max_clients: int | None = strawberry_django.field(
        description="Keyed: on how many devices the key may log in. Agent: how many live keys may be issued under it. Null means unlimited."
    )
    allow_mesh: bool = strawberry_django.field(
        description="Whether a client logging in with the key may ask for a mesh key."
    )
    created_at: datetime.datetime
    expires_at: datetime.datetime | None = strawberry_django.field(
        description="After this the mandate no longer works. Null: as long as its issuer."
    )
    revoked_at: datetime.datetime | None = strawberry_django.field(
        description="When the mandate was withdrawn; its clients were deleted then."
    )
    last_used_at: datetime.datetime | None = strawberry_django.field(
        description="When the key was last exchanged for a token."
    )
    clients: list[ManagementClient] = strawberry_django.field(
        description="The clients logged in with the key, one per device."
    )
    parent: Optional["ManagementMandate"] = strawberry_django.field(
        description="The agent mandate this one was issued under."
    )
    children: list["ManagementMandate"] = strawberry_django.field(
        description="The keys the agent issued under this mandate."
    )
    issuing_client: ManagementClient | None = strawberry_django.field(
        description="The app that issued this mandate."
    )

    @strawberry_django.field(
        description="The user the clients act as.", select_related=["membership__user"]
    )
    def grantor(self, info: Info) -> ManagementUser:
        return self.membership.user

    @strawberry_django.field(
        description="The app the mandate admits, and the ceilings it puts on it.",
        only=["subject_manifest"],
    )
    def subject(self, info: Info) -> ManagementMandatePin:
        pin = self.pin
        return ManagementMandatePin(
            identifier=pin.identifier,
            version=pin.version,
            device_id=pin.device_id,
            scopes=pin.scopes,
            requirements=[
                ManagementRequirementPin(key=r.key, service=r.service)
                for r in pin.requirements
            ]
            if pin.requirements is not None
            else None,
            settings=[
                ManagementSettingPin(key=p.key, kind=p.kind, required=p.required)
                for p in pin.settings
            ]
            if pin.settings is not None
            else None,
        )

    @strawberry_django.field(
        description="Whether the mandate still works.",
        only=["revoked_at", "expires_at", "membership"],
        select_related=["membership__user"],
    )
    def is_live(self, info: Info) -> bool:
        return self.is_live()

    @classmethod
    def get_queryset(
        cls, queryset: QuerySet[fakts_models.Mandate], info: Info
    ) -> QuerySet[fakts_models.Mandate]:
        """A member sees the mandates they granted; owners and admins see every mandate of their organization."""
        user = info.context.request.user
        return (
            queryset.filter(
                Q(membership__user=user) | owner_or_admin_q(user, "organization")
            )
            .exclude(hub_id__in=_hidden_hubs(info))
            .distinct()
        )


@strawberry.type(
    description="A freshly issued mandate and its key. The key is shown only here, once."
)
class ManagementIssuedMandateKey:
    mandate: ManagementMandate
    key: str = strawberry.field(
        description="The mandate key. Hand it to the app as FAKTS_MANDATE_KEY; lok keeps only its hash."
    )


@strawberry_django.type(
    fakts_models.SettingValue,
    pagination=True,
    description="A stored value setting slots bind to: yours, or your organization's. A secret is never shown.",
)
class ManagementSettingValue:
    id: strawberry.ID
    name: str
    kind: str | None = strawberry_django.field(
        description="Slots of the same kind bind to it automatically."
    )
    secret: bool
    last4: str = strawberry_django.field(
        description="A secret value's last characters, to recognise it by."
    )
    organization: "ManagementOrganization"
    owner: Optional["ManagementUser"] = strawberry_django.field(
        description="Whose value it is. Null: the organization's."
    )
    created_at: datetime.datetime
    rotated_at: datetime.datetime
    allowed_users: list["ManagementUser"]
    allowed_groups: list["ManagementGroup"]
    allowed_roles: list["ManagementRole"]
    denied_users: list["ManagementUser"]
    denied_groups: list["ManagementGroup"]

    @strawberry_django.field(
        description="A plain value itself, if you may use it (or administer it). Null for a secret."
    )
    def value(self, info: Info) -> str | None:
        from fakts.services import settings as setting_services

        # strawberry hands the resolver its model row as ``self``.
        row = cast("fakts_models.SettingValue", self)
        if row.secret:
            return None
        user = get_user(info)
        if row.owner_id is None and is_owner_or_admin(user, row.organization):
            return setting_services.plaintext(row)
        return (
            setting_services.plaintext(row)
            if setting_services.admits(row, as_model(user))
            else None
        )

    @classmethod
    def get_queryset(
        cls, queryset: QuerySet[fakts_models.SettingValue], info: Info
    ) -> QuerySet[fakts_models.SettingValue]:
        """Your own values, and the values of the organizations you are a full member of."""
        user = info.context.request.user
        return queryset.filter(
            Q(owner=user)
            | (Q(owner__isnull=True) & full_member_q("organization", user))
        ).distinct()


@strawberry_django.type(
    fakts_models.SettingBinding,
    pagination=True,
    description="A setting slot bound to a value: an app's, or a service's for one user (or every user).",
)
class ManagementSettingBinding:
    id: strawberry.ID
    key: str
    value: ManagementSettingValue
    client: Optional["ManagementClient"]
    service_instance: Optional["ManagementServiceInstance"] = strawberry_django.field(
        field_name="instance"
    )
    user: Optional["ManagementUser"] = strawberry_django.field(
        description="For a service: whose binding it is. Null: the default for every user."
    )
    created_at: datetime.datetime

    @classmethod
    def get_queryset(
        cls, queryset: QuerySet[fakts_models.SettingBinding], info: Info
    ) -> QuerySet[fakts_models.SettingBinding]:
        """Your apps' and your own bindings; owners and admins see their organization's."""
        user = info.context.request.user
        return queryset.filter(
            Q(client__membership__user=user)
            | Q(user=user)
            | owner_or_admin_q(user, "client__organization")
            | owner_or_admin_q(user, "instance__organization")
        ).distinct()
