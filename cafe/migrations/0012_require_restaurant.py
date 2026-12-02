import django.db.models.deletion
from django.db import migrations, models


TENANT_MODELS = (
    "cafesettings",
    "cafetable",
    "category",
    "credittransaction",
    "customer",
    "dailycashclosing",
    "expense",
    "ingredient",
    "order",
    "orderingredient",
    "orderitem",
    "orderitemaddon",
    "payment",
    "product",
    "productaddon",
    "purchase",
    "recipe",
    "staffprofile",
    "stockmovement",
    "supplier",
)


class Migration(migrations.Migration):
    dependencies = [
        ("cafe", "0011_restaurant_tenancy"),
    ]

    operations = [
        migrations.AlterField(
            model_name=model_name,
            name="restaurant",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.CASCADE,
                to="cafe.restaurant",
            ),
        )
        for model_name in TENANT_MODELS
    ]
