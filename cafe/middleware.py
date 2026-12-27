from django.shortcuts import redirect

from .models import Restaurant, StaffProfile
from .tenant_context import restaurant_context


class RestaurantContextMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        restaurant_id = None
        if request.user.is_authenticated:
            profile = StaffProfile.all_objects.filter(user_id=request.user.pk).first()
            if profile:
                restaurant_id = (
                    profile.restaurant_id
                    if Restaurant.objects.filter(pk=profile.restaurant_id, is_active=True).exists()
                    else None
                )
            elif request.user.is_superuser:
                restaurant_id = request.session.get("restaurant_id")
                if not restaurant_id or not Restaurant.objects.filter(pk=restaurant_id, is_active=True).exists():
                    restaurant_id = Restaurant.objects.filter(is_active=True).values_list("pk", flat=True).first()

        with restaurant_context(restaurant_id):
            return self.get_response(request)


class SubscriptionAccessMiddleware:
    allowed_prefixes = (
        "/admin/",
        "/login/",
        "/logout/",
        "/signup/",
        "/verify-email/",
        "/resend-verification/",
        "/staff/invitations/accept/",
        "/workspace-off/",
        "/manifest.webmanifest",
        "/service-worker.js",
        "/static/",
        "/media/",
        "/c/",
    )

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if (
            not request.user.is_authenticated
            or request.user.is_superuser
            or request.path.startswith(self.allowed_prefixes)
        ):
            return self.get_response(request)

        profile = StaffProfile.all_objects.filter(user_id=request.user.pk).first()
        if profile:
            from .models import RestaurantSubscription

            subscription = RestaurantSubscription.objects.filter(
                restaurant_id=profile.restaurant_id
            ).first()
            if subscription is not None and not subscription.has_access:
                return redirect("subscription")

        return self.get_response(request)
