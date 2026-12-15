"""Retire every password stored before password sign-in existed.

Until now no stored password signed anyone in (allauth's form refused, the admin had no
form), so the ones that exist — a `createsuperuser` bootstrap, a test account — were never
anyone's chosen sign-in. Left usable, the first person to know one could sign in with it
and enrol THEIR second factor. Each becomes unusable; a person who wants a password adds
one from Settings, behind a second factor (apps/common/password_auth.py). Changing the
hash also ends those accounts' open sessions, once: they sign in again with Google.
"""
from django.conf import settings
from django.contrib.auth.hashers import UNUSABLE_PASSWORD_PREFIX, make_password
from django.db import migrations


def retire_stored_passwords(apps, schema_editor):
    User = apps.get_model(*settings.AUTH_USER_MODEL.split("."))
    stored = User.objects.exclude(password__startswith=UNUSABLE_PASSWORD_PREFIX)
    for pk in list(stored.values_list("pk", flat=True)):
        User.objects.filter(pk=pk).update(password=make_password(None))


class Migration(migrations.Migration):

    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.RunPython(retire_stored_passwords, migrations.RunPython.noop),
    ]
