# Written by hand: makemigrations would also pick up four field changes already pending on master, unrelated to this.

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('outcome_surveys', '0006_alter_learnercourseevent_event_type'),
    ]

    operations = [
        migrations.AddIndex(
            model_name='learnercourseevent',
            index=models.Index(fields=['user_id'], name='outcome_surveys_lce_user_id'),
        ),
    ]
