from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("cafe", "0018_cafesettings_loyalty_points_per_currency_and_more"),
    ]

    operations = [
        migrations.AddField(
            model_name="product",
            name="stock_quantity",
            field=models.PositiveIntegerField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="orderitem",
            name="stock_deducted",
            field=models.BooleanField(default=False),
        ),
    ]
