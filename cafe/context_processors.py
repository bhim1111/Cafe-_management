from django.db.models import F

from .models import CafeSettings, Ingredient


def cafe_brand(request):
    role = None
    low_stock_count = 0
    if request.user.is_authenticated:
        if request.user.is_superuser:
            role = "admin"
        else:
            role = getattr(getattr(request.user, "staffprofile", None), "role", None)
        low_stock_count = Ingredient.objects.filter(
            is_active=True,
            stock__lte=F("reorder_level"),
        ).count()
    auto_print_url = None
    session = getattr(request, "session", None)
    if session is not None and request.user.is_authenticated and "auto_print_url" in session:
        auto_print_url = session.pop("auto_print_url")
    return {
        "auto_print_url": auto_print_url,
        "cafe_brand": CafeSettings.current(),
        "staff_role": role,
        "low_stock_count": low_stock_count,
    }
