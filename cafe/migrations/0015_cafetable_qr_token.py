import uuid

from django.db import migrations, models


def populate_qr_tokens(apps, schema_editor):
    CafeTable = apps.get_model("cafe", "CafeTable")
    database = schema_editor.connection.alias
    for table in CafeTable._base_manager.using(database).filter(qr_token__isnull=True).iterator():
        table.qr_token = uuid.uuid4()
        table.save(update_fields=["qr_token"])


class Migration(migrations.Migration):

    dependencies = [
        ("cafe", "0014_cafetable_name"),
    ]

    operations = [
        migrations.AddField(
            model_name="cafetable",
            name="qr_token",
            field=models.UUIDField(editable=False, null=True),
        ),
        migrations.RunPython(populate_qr_tokens, migrations.RunPython.noop),
        migrations.AlterField(
            model_name="cafetable",
            name="qr_token",
            field=models.UUIDField(default=uuid.uuid4, editable=False, unique=True),
        ),
    ]
