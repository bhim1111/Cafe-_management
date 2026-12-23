from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("cafe", "0022_loyalty_backfill")]

    operations = [
        migrations.RemoveField(model_name="cafesettings", name="loyalty_points_per_currency"),
        migrations.RemoveField(model_name="cafesettings", name="loyalty_points_per_currency_discount"),
    ]
