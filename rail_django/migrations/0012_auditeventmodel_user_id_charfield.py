# Generated manually for WP-3.2: support string/UUID user identifiers in AuditEventModel

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("rail_django", "0011_hash_audit_session_ids"),
    ]

    operations = [
        migrations.AlterField(
            model_name="auditeventmodel",
            name="user_id",
            field=models.CharField(
                blank=True,
                db_index=True,
                max_length=128,
                null=True,
            ),
        ),
    ]
