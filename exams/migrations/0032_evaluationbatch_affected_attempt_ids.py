from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('exams', '0031_questionevaluation_review_requested_at')]

    operations = [
        migrations.AddField(
            model_name='evaluationbatch',
            name='affected_attempt_ids',
            field=models.JSONField(blank=True, null=True),
        ),
    ]
