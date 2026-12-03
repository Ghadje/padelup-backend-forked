# La météo de jeu n'est plus dans l'app : la table des prévisions gardées (cache MET Norway) est retirée.
from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [
        ("app", "0029_club_booking_info"),
    ]

    operations = [
        migrations.DeleteModel(
            name="WeatherForecast",
        ),
    ]
