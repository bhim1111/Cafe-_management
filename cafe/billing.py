"""The page staff see when the platform owner has switched their cafe off.

There is no subscription payment: a cafe works until the platform owner
deactivates it in the owner console, and works again once it is activated.
"""

from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.shortcuts import redirect, render

from .models import RestaurantSubscription, StaffProfile


@login_required
def workspace_off(request):
    if request.user.is_superuser:
        return redirect("owner-dashboard")
    profile = StaffProfile.all_objects.filter(user_id=request.user.pk).first()
    if profile is None:
        raise PermissionDenied
    subscription = RestaurantSubscription.all_objects.filter(restaurant_id=profile.restaurant_id).first()
    if subscription is None or subscription.has_access:
        return redirect("dashboard")
    return render(
        request,
        "cafe/subscription.html",
        {"subscription": subscription, "restaurant": profile.restaurant},
    )
