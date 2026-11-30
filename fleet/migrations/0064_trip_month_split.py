from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('fleet', '0063_pushdelivery_service_request')]
    operations = [
        migrations.AddField(
            model_name='trip',
            name='month_split',
            field=models.JSONField(blank=True, default=dict, editable=False),
        ),
    ]
