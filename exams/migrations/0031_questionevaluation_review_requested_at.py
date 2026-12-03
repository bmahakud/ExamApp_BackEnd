from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('exams', '0030_questionevaluation_review_comments')]

    operations = [
        migrations.AddField(
            model_name='questionevaluation',
            name='review_requested_at',
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
