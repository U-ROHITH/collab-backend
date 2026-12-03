from django.db import migrations
from django.db.models import OuterRef, Subquery


def backfill_creator_phones(apps, schema_editor):
    creator = apps.get_model("creators", "Creator")
    user = apps.get_model("identity", "User")
    database = schema_editor.connection.alias
    account_phone = user.objects.using(database).filter(pk=OuterRef("user_id")).values("phone")
    creator.objects.using(database).filter(phone="", user__phone__isnull=False).exclude(user__phone="").update(
        phone=Subquery(account_phone)
    )


class Migration(migrations.Migration):
    dependencies = [("creators", "0012_creator_phone_creator_portfolio")]

    operations = [migrations.RunPython(backfill_creator_phones, migrations.RunPython.noop)]
