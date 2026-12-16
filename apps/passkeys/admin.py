"""Staff's way back in for a person locked out of their second factor.

"Reset two-step sign-in", an action on the Users list, removes the person's authenticator
app, their sign-in recovery codes and every passkey (`second_factor.reset_second_factors`),
each passkey through the same `services.remove_passkey` as the person's own delete, so its
vault seal goes with it. The admin is shown first what the reset takes — above all when the
passkeys are the only seals of the person's vault key, which nothing opens afterwards — and
confirms. The admin opens only to a complete staff session (`apps/common/admin_access.py`).

`Passkey` is listed read-only, for looking: deleting a row here would skip that cleanup.
"""
from __future__ import annotations

from django.contrib import admin, messages
from django.contrib.admin import helpers
from django.contrib.auth import get_user_model
from django.contrib.auth.admin import UserAdmin
from django.template.response import TemplateResponse

from apps.passkeys.models import Passkey
from apps.passkeys.second_factor import reset_consequences, reset_second_factors

User = get_user_model()


@admin.action(description="Reset two-step sign-in (remove authenticator app, recovery codes and passkeys)")
def reset_two_step_sign_in(modeladmin, request, queryset):
    people = list(queryset.order_by("pk"))
    if request.POST.get("post") != "yes":
        return TemplateResponse(request, "admin/passkeys/reset_two_step_sign_in.html", {
            **modeladmin.admin_site.each_context(request),
            "title": "Reset two-step sign-in?",
            "people": [reset_consequences(u) for u in people],
            "queryset": queryset,
            "action_checkbox_name": helpers.ACTION_CHECKBOX_NAME,
            "opts": modeladmin.model._meta,
        })
    done = []
    for person in people:
        before = reset_second_factors(person, by=request.user, request=request)
        if before.nothing_to_reset:
            continue
        modeladmin.log_change(request, person, [{"changed": {"fields": ["two-step sign-in (reset)"]}}])
        done.append(before.email)
    if done:
        modeladmin.message_user(request, f"Reset two-step sign-in for {', '.join(done)}. Their next password "
                                         "sign-in will ask them to set up a second factor.", messages.SUCCESS)
    else:
        modeladmin.message_user(request, "No one selected had a second factor to reset.", messages.INFO)
    return None


class CanopyUserAdmin(UserAdmin):
    actions = [*UserAdmin.actions, reset_two_step_sign_in]


if admin.site.is_registered(User):
    admin.site.unregister(User)
admin.site.register(User, CanopyUserAdmin)


@admin.register(Passkey)
class PasskeyAdmin(admin.ModelAdmin):
    """Read-only. To remove a person's passkeys, reset their two-step sign-in on Users."""

    list_display = ("user", "label", "prf_enabled", "backed_up", "created_at", "last_used_at")
    search_fields = ("user__email", "user__username", "label")
    list_select_related = ("user",)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return True  # the detail VIEW; every field is read-only below

    def has_delete_permission(self, request, obj=None):
        return False

    def get_readonly_fields(self, request, obj=None):
        return [f.name for f in self.model._meta.fields]
