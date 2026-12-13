"""Short membership application: landing page (/word-lid) and per-door form (/word-lid/<door>)."""

from html import unescape

import frappe
from frappe import _
from frappe.utils import strip_html
from frappe.utils.html_utils import sanitize_html

from verenigingen.services.member.application.door_alerts import alert_if_door_unusable
from verenigingen.services.member.application.door_plans import diagnose_plans
from verenigingen.services.member.application.short_application_validation import get_home_country

DOOR_DOCTYPE = "Membership Application Door"
# The intro sits next to the application form, and each card inside its door's own link: no form
# that posts elsewhere, and no link nested in the card's link.
FORM_CONTROL_TAGS = ["form", "input", "button", "select", "textarea"]
CARD_DISALLOWED_TAGS = FORM_CONTROL_TAGS + ["a"]


def get_context(context):
    context.no_cache = 1
    context.show_sidebar = False
    _apply_branding(context)
    door_slug = frappe.form_dict.get("door")
    if door_slug:
        _load_door(context, door_slug)
    else:
        _load_landing(context)
    return context


def _apply_branding(context):
    brand_settings = frappe.get_single("Brand Settings")
    context.organization_logo = getattr(brand_settings, "logo", None)
    context.primary_color = getattr(brand_settings, "primary_color", None) or "#cf3131"
    context.secondary_color = getattr(brand_settings, "secondary_color", None) or "#01796f"


def _load_landing(context):
    settings = frappe.get_single("Verenigingen Settings")
    # Empty settings keep the translatable defaults; the title is plain text, the template escapes it.
    context.title = (settings.landing_title or "").strip() or _("Become a member")
    context.landing_intro_html = _editor_html(settings.landing_intro, FORM_CONTROL_TAGS)
    context.door = None
    context.doors = frappe.get_all(
        DOOR_DOCTYPE,
        filters={"enabled": 1, "show_on_landing": 1},
        fields=["title", "slug", "card_text"],
        order_by="sort_order asc, title asc",
    )
    for door in context.doors:
        door.card_html = _editor_html(door.card_text, CARD_DISALLOWED_TAGS)


def _load_door(context, door_slug):
    # Missing and disabled doors answer alike, so the page does not reveal which slugs exist.
    if not frappe.db.get_value(DOOR_DOCTYPE, door_slug, "enabled"):
        raise frappe.PageDoesNotExistError
    door = frappe.get_doc(DOOR_DOCTYPE, door_slug)
    context.door = door
    context.title = door.title
    context.intro_html = _editor_html(door.intro_text, FORM_CONTROL_TAGS)
    context.submitted_html = _editor_html(door.submitted_text, FORM_CONTROL_TAGS)
    context.hidden = door.hidden()
    context.access_code_help = _plain_text(door.access_code_help)
    context.plans, problems = diagnose_plans(door)
    alert_if_door_unusable(door, context.plans, problems)
    context.default_plan_id = _default_plan_id(context.plans)
    context.home_country = get_home_country()
    context.countries = _available_countries(context.home_country)
    context.join_reasons = _enabled_names("Membership Join Reason", "reason")
    context.referral_sources = _enabled_names("Membership Referral Source", "source")


def _editor_html(value, disallowed_tags):
    """Text Editor content is HTML: render it, but only after stripping anything unsafe (ruling R16).

    An emptied Text Editor saves an empty paragraph (`<div class="ql-editor read-mode"><p><br></p></div>`),
    not "": content with no text and no image counts as empty, so the page falls back to its default."""
    html = sanitize_html(value or "", always_sanitize=True, disallowed_tags=disallowed_tags)
    if "<img" not in html and not unescape(strip_html(html)).replace("\xa0", " ").strip():
        return ""
    return html


def _plain_text(value):
    """Small Text is sanitised (and `&` escaped) when saved; the page escapes it once more, so show it as
    plain text: no markup, and an ampersand reads as an ampersand."""
    return unescape(strip_html(sanitize_html(value or "", always_sanitize=True))).strip()


def _default_plan_id(plans):
    """The door's default plan is preselected; when it cannot be offered right now, the first one is."""
    default = next((plan for plan in plans if plan["is_default"]), None)
    return (default or plans[0])["id"] if plans else None


def _enabled_names(doctype, label_field):
    return frappe.get_all(doctype, filters={"enabled": 1}, pluck="name", order_by=f"{label_field} asc")


def _available_countries(home_country):
    """Only countries that exist as Country docs (the validator refuses others); the home country when
    nothing usable is configured, and no country at all when there is no home country either (#3438)."""
    settings = frappe.get_single("Verenigingen Settings")
    fallback = [home_country] if home_country else []
    raw = getattr(settings, "available_countries", None) or ", ".join(fallback)
    wanted = [c.strip() for c in raw.split(",") if c.strip()]
    existing = set(frappe.get_all("Country", filters={"name": ["in", wanted]}, pluck="name"))
    return [c for c in wanted if c in existing] or fallback
