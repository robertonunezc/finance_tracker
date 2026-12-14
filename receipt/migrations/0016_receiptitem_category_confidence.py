# Generated manually for ReceiptItem.category_confidence

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("receipt", "0015_alter_receipt_image_url"),
    ]

    operations = [
        migrations.AddField(
            model_name="receiptitem",
            name="category_confidence",
            field=models.FloatField(blank=True, null=True),
        ),
    ]
