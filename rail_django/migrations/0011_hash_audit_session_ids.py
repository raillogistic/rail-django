import hashlib

from django.db import migrations


def hash_session_ids(apps, schema_editor):
    """Old events hold real session keys (32 characters); new ones hold their hash."""
    events = (
        apps.get_model("rail_django", "AuditEventModel")
        .objects.using(schema_editor.connection.alias)
        .filter(session_id__regex=r"^.{32}$")
    )
    # A hashed row no longer matches the filter, so each pass reads the next ones.
    while batch := list(events.only("session_id")[:2000]):
        for event in batch:
            event.session_id = hashlib.sha256(event.session_id.encode()).hexdigest()
        events.bulk_update(batch, ["session_id"])


class Migration(migrations.Migration):
    dependencies = [
        ("rail_django", "0010_mfa_secret_max_length_and_totp_step"),
    ]

    operations = [
        migrations.RunPython(hash_session_ids, migrations.RunPython.noop),
    ]
