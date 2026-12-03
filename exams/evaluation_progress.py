from django.db import transaction
from django.db.models import Count
from django.utils import timezone

from .models import EvaluationProgress, QuestionEvaluation


def evaluation_counts(evaluations):
    statuses = dict(
        evaluations.order_by().values_list('evaluation_status').annotate(count=Count('pk'))
    )
    return {
        'total_questions': sum(statuses.values()),
        'auto_evaluated': statuses.get('auto_evaluated', 0),
        'manually_evaluated': statuses.get('manually_evaluated', 0) + statuses.get('reviewed', 0),
        'ai_evaluated': statuses.get('ai_evaluated', 0),
        'pending_evaluation': statuses.get('pending', 0),
    }


def refresh_evaluation_progress(exam):
    db_alias = exam._state.db
    with transaction.atomic(using=db_alias):
        progress, _ = EvaluationProgress.objects.using(db_alias).select_for_update().get_or_create(exam=exam)
        counts = evaluation_counts(QuestionEvaluation.objects.using(db_alias).filter(attempt__exam=exam))
        for field, value in counts.items():
            setattr(progress, field, value)
        progress.is_fully_evaluated = bool(progress.total_questions and not progress.pending_evaluation)
        progress.evaluation_completed_at = (
            progress.evaluation_completed_at or timezone.now() if progress.is_fully_evaluated else None
        )
        progress.save()
    return progress
