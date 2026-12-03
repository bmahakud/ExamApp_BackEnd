from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('exams', '0032_evaluationbatch_affected_attempt_ids')]

    operations = [
        migrations.AddField(
            model_name='questionevaluation',
            name='review_replied_at',
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
