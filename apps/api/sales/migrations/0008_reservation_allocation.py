from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("sales", "0007_reservation_expiry")]
    operations = [
        migrations.AddField(
            model_name="salesreservation",
            name="allocation_token",
            field=models.UUIDField(blank=True, null=True),
        ),
        migrations.AddIndex(
            model_name="salesreservation",
            index=models.Index(fields=["company", "allocation_token"], name="sale_resv_alloc"),
        ),
    ]
