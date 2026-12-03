from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('exams', '0029_exam_proctoring_snapshot_interval_and_more')]

    operations = [
        migrations.AddField(
            model_name='questionevaluation',
            name='teacher_feedback',
            field=models.TextField(blank=True, default=''),
        ),
        migrations.AddField(
            model_name='questionevaluation',
            name='review_request',
            field=models.TextField(blank=True, default=''),
        ),
        migrations.AddField(
            model_name='questionevaluation',
            name='review_status',
            field=models.CharField(
                blank=True, choices=[('requested', 'Requested'), ('answered', 'Answered')],
                default='', max_length=12,
            ),
        ),
    ]
