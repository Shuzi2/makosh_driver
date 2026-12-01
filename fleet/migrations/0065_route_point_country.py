from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('fleet', '0064_trip_month_split')]
    operations = [
        migrations.AddField(
            model_name='tripstop', name='country',
            field=models.CharField('Країна', max_length=2, default='UA'),
        ),
        migrations.AddField(
            model_name='savedplace', name='country',
            field=models.CharField('Країна', max_length=2, default='UA'),
        ),
    ]
