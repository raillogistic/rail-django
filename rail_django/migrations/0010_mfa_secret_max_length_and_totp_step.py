from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("rail_django", "0009_task_execution_indexes")]

    operations = [
        migrations.AlterField(
            model_name="mfadevice",
            name="secret_key",
            field=models.CharField(
                blank=True, max_length=255, verbose_name="Clé secrète"
            ),
        ),
        migrations.AddField(
            model_name="mfadevice",
            name="last_totp_step",
            field=models.BigIntegerField(
                blank=True, null=True, verbose_name="Dernier pas TOTP"
            ),
        ),
    ]
