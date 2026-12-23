"""Small JSON-ready views of loyalty rules, shared by the POS page and its API."""

from django.conf import settings


def loyalty_rules_payload(rules):
    return {
        "enabled": rules.is_enabled,
        "redeemPoints": rules.redeem_points,
        "redeemValue": str(rules.redeem_value),
        "minRedeemPoints": rules.min_redeem_points,
        "stampsEnabled": rules.stamps_enabled,
        "stampCardSize": rules.stamp_card_size,
        # Staff can set a customer's portal PIN at the POS when the portal uses PIN sign-in.
        "portalPin": rules.portal_enabled and getattr(settings, "PORTAL_LOGIN_METHOD", "pin") == "pin",
    }
