from django.db import migrations
from django.db.models import Sum


def backfill(apps, schema_editor):
    from cafe.models import normalize_mobile

    Restaurant = apps.get_model("cafe", "Restaurant")
    CafeSettings = apps.get_model("cafe", "CafeSettings")
    LoyaltySettings = apps.get_model("cafe", "LoyaltySettings")
    Customer = apps.get_model("cafe", "Customer")
    Order = apps.get_model("cafe", "Order")
    PointsTransaction = apps.get_model("cafe", "PointsTransaction")

    for restaurant in Restaurant.objects.all():
        cafe = CafeSettings.objects.filter(restaurant_id=restaurant.pk).order_by("pk").first()
        if not LoyaltySettings.objects.filter(restaurant_id=restaurant.pk).exists():
            if cafe:
                # Keep the cafe's existing rules: N points per 1 currency unit,
                # and M points = 1 currency unit of discount.
                LoyaltySettings.objects.create(
                    restaurant_id=restaurant.pk,
                    earn_spend_amount=1,
                    earn_points=cafe.loyalty_points_per_currency or 1,
                    redeem_points=cafe.loyalty_points_per_currency_discount or 100,
                    redeem_value=1,
                    min_redeem_points=1,
                    stamps_enabled=False,
                )
            else:
                LoyaltySettings.objects.create(restaurant_id=restaurant.pk)

        seen = set()
        for customer in Customer.objects.filter(restaurant_id=restaurant.pk).order_by("pk"):
            mobile = normalize_mobile(customer.phone) or None
            if mobile in seen:
                mobile = None  # duplicate number: the oldest customer keeps it
            if mobile:
                seen.add(mobile)
            earned = (
                Order.objects.filter(customer_id=customer.pk)
                .exclude(status="cancelled")
                .aggregate(total=Sum("loyalty_points_earned"))["total"]
                or 0
            )
            customer.mobile = mobile
            customer.lifetime_points_earned = max(earned, customer.loyalty_points, 0)
            customer.save(update_fields=["mobile", "lifetime_points_earned"])
            if customer.loyalty_points:
                PointsTransaction.objects.create(
                    restaurant_id=restaurant.pk,
                    customer_id=customer.pk,
                    kind="opening",
                    points=customer.loyalty_points,
                    balance_after=customer.loyalty_points,
                    note="Balance carried over when the loyalty ledger started",
                )


class Migration(migrations.Migration):
    dependencies = [("cafe", "0021_loyalty_portal")]

    operations = [migrations.RunPython(backfill, migrations.RunPython.noop)]
