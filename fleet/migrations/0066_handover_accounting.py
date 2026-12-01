from django.core.validators import MaxValueValidator
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('fleet', '0065_route_point_country')]
    operations = [
        migrations.AddField(
            model_name='trip', name='planned_substitution',
            field=models.JSONField(default=dict, blank=True, editable=False),
        ),
        migrations.AddField(
            model_name='triptransfer', name='odometer_km',
            field=models.PositiveIntegerField(null=True, blank=True, validators=[MaxValueValidator(9999999)]),
        ),
    ]
