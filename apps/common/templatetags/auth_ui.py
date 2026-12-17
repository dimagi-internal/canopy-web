"""Inputs for canopy's sign-in pages (templates/allauth/, templates/account/, templates/mfa/).

`{{ field|auth_input }}` renders a form field's widget with the attributes a sign-in form
needs and allauth's own widgets do not set: the keyboard and autofill hints a phone and a
password manager read (an emailed code is letters, an authenticator's is digits), no
placeholder standing in for the label, and an `aria-describedby` naming only elements the
page really has. Django's own rendering points `aria-describedby` at `<id>_helptext`
whenever the field has help text, rendered or not — the login page's password field
pointed at an element that did not exist. Here it names the help text only when the
template says it renders it (`field|auth_input:"help"`), and the field's errors when it
has some (the `<ul id="<id>_error">` Django renders for them).
"""
from __future__ import annotations

from django import template

register = template.Library()

#: allauth.mfa's code boxes take digits: an authenticator's 6, or an 8-digit recovery code.
_MFA_FORMS = "allauth.mfa."
_TOTP_SETUP_FORMS = "allauth.mfa.totp."


def _code_attrs(field) -> dict:
    attrs = {"autocomplete": "one-time-code", "spellcheck": "false", "autocapitalize": "off",
             "autocorrect": "off"}
    module = type(field.form).__module__
    if module.startswith(_MFA_FORMS):
        attrs.update(inputmode="numeric", pattern="[0-9]*",
                     maxlength="6" if module.startswith(_TOTP_SETUP_FORMS) else "8")
    else:
        # An emailed code is letters (allauth's XXXX-XXXX): no number pad.
        attrs.update(autocapitalize="characters")
    return attrs


@register.filter
def auth_input(field, flags: str = ""):
    """`flags`, comma-separated: `help` (the page renders the help text, `<id>_helptext`),
    `autofocus` (focused on a desktop: the layout's script reads `data-autofocus`)."""
    flags = {f.strip() for f in (flags or "").split(",") if f.strip()}
    widget = field.field.widget
    attrs = dict(widget.attrs)
    attrs.update({"id": field.auto_id, "class": "input", "placeholder": False})
    input_type = getattr(widget, "input_type", None) or attrs.get("type")
    if field.name == "code":
        attrs.update(_code_attrs(field))
    elif input_type == "email" or field.name in ("email", "login"):
        attrs.update(inputmode="email", autocapitalize="off", spellcheck="false", autocorrect="off")
        if field.name == "login":
            # "username", not "email": what password managers pair with the password field.
            attrs["autocomplete"] = "username"
    elif input_type == "password":
        attrs["data-password"] = ""
    if field.field.required and field.form.use_required_attribute:
        attrs["required"] = True
    if field.field.disabled:
        attrs["disabled"] = True
    if field.name == "code":
        attrs["class"] = "input input-code"
    if "autofocus" in flags:
        attrs["data-autofocus"] = ""
    described = []
    if "help" in flags:
        described.append(f"{field.auto_id}_helptext")
    if field.errors:
        attrs["aria-invalid"] = "true"
        described.append(f"{field.auto_id}_error")
    attrs["aria-describedby"] = " ".join(described) or False
    return widget.render(field.html_name, field.value(), attrs=attrs, renderer=field.form.renderer)


@register.simple_tag
def auth_field_input(field, *, help=False, autofocus=False):  # noqa: A002 — the template's word
    """`{% auth_field_input field help=… autofocus=… %}`: `auth_input` for _field.html."""
    flags = ",".join(name for name, on in (("help", help), ("autofocus", autofocus)) if on)
    return auth_input(field, flags)
