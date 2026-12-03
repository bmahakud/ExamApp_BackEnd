from typing import Dict, Iterable, List, Optional, Set
from django.db.models import Q
from django.utils import timezone

from accounts.access import can_access_institute, is_platform_user, scope_to_institutes
from accounts.models import User


def user_role(user) -> str:
    return (getattr(user, 'role', '') or '').lower()


def is_student_user(user) -> bool:
    return user_role(user) == 'student'


def can_access_exam_results(user, exam) -> bool:
    """Check whether a non-student user may view results for `exam`."""
    if not user or not getattr(user, 'is_authenticated', False):
        return False
    if is_platform_user(user):
        return True
    role = user_role(user)
    if role == 'student':
        return False
    if not can_access_institute(user, exam.institute_id):
        return False
    if hasattr(user, 'can_manage_exams') and not user.can_manage_exams():
        return False
    return True


def scope_result_attempts(queryset, user):
    from .review_scope import scope_teacher_attempts

    if is_student_user(user):
        return queryset.filter(student_id=user.pk)
    if is_platform_user(user):
        return queryset
    if not user.can_manage_exams():
        return queryset.none()
    queryset = scope_to_institutes(queryset, user, 'exam__institute_id')
    if user_role(user) in ('admin', 'center_admin') and user.center_id:
        student_ids = list(User.objects.using('default').filter(
            Q(center_id=user.center_id) | Q(center_id__isnull=True),
        ).values_list('pk', flat=True))
        queryset = queryset.filter(student_id__in=student_ids).filter(
            Q(exam__center_id=user.center_id) | Q(exam__center_id__isnull=True),
        ).filter(
            ~Q(exam__visibility_scope='centers') | Q(exam__allowed_centers__pk=user.center_id),
        ).distinct()
    return scope_teacher_attempts(queryset, user)


def can_access_attempt_result(user, attempt):
    from .models import ExamAttempt

    if not user or not getattr(user, 'is_authenticated', False):
        return False
    if is_student_user(user):
        return attempt.student_id == user.pk
    return scope_result_attempts(
        ExamAttempt.objects.using(attempt._state.db).filter(pk=attempt.pk), user,
    ).exists()


def is_result_hidden_for_user(user, exam) -> bool:
    """Return True if `user` is a student and `exam` hides results until end_date."""
    if not is_student_user(user):
        return False
    if not getattr(exam, 'show_result_after_exam_end', False):
        return False
    end_date = getattr(exam, 'end_date', None)
    return bool(end_date and timezone.now() < end_date)


def published_graded_attempts(attempts):
    """Restrict student score aggregates to published, fully graded results."""
    return attempts.exclude(
        exam__show_result_after_exam_end=True, exam__end_date__gt=timezone.now()
    ).filter(score__isnull=False, percentage__isnull=False).exclude(
        question_evaluations__evaluation_status__in=('pending', 'pending_manual', 'pending_ai')
    )


def resolve_matching_student_ids(search_query: str) -> List[int]:
    """Resolve matching User IDs from the shared `default` database."""
    query = (search_query or '').strip()
    if not query:
        return []
    tokens = [token.strip() for token in query.split() if token.strip()]
    qs = User.objects.using('default').all()
    if tokens:
        for token in tokens:
            qs = qs.filter(
                Q(first_name__icontains=token)
                | Q(last_name__icontains=token)
                | Q(email__icontains=token)
            )
    else:
        qs = qs.filter(
            Q(first_name__icontains=query)
            | Q(last_name__icontains=query)
            | Q(email__icontains=query)
        )
    return list(qs.values_list('id', flat=True))


def fetch_users_by_ids(user_ids: Iterable[int]) -> Dict[int, User]:
    """Batch-fetch Users from the shared `default` database by ID."""
    clean_ids: Set[int] = {uid for uid in user_ids if uid is not None}
    if not clean_ids:
        return {}
    return {
        u.id: u
        for u in User.objects.using('default').filter(id__in=clean_ids)
    }


def sanitize_csv_cell(value) -> str:
    """Protect against CSV formula injection while preserving normal values."""
    if value is None:
        return ''
    text = str(value)
    if text and text[0] in ('=', '+', '-', '@', '\t', '\r'):
        return f"'{text}"
    return text


def compute_attempt_evaluation_stats(attempt, total_questions: Optional[int] = None) -> Dict[str, int]:
    """Compute accurate evaluation counts from QuestionEvaluation records."""
    from .evaluation_service import get_eligible_evaluations_for_attempt

    _, eligible = get_eligible_evaluations_for_attempt(attempt)
    evaluations = list(eligible)
    correct_count = incorrect_count = pending_count = attempted_count = 0
    for ev in evaluations:
        answered = ev.is_answered or bool(str(ev.student_answer or '').strip())
        if answered:
            attempted_count += 1
        if ev.evaluation_status in ('pending', 'pending_manual', 'pending_ai'):
            pending_count += 1
        elif answered:
            if ev.is_correct:
                correct_count += 1
            else:
                incorrect_count += 1

    if total_questions is None:
        total_questions = len(evaluations)

    unattempted_count = max(0, total_questions - attempted_count)
    return {
        'total_questions': total_questions,
        'attempted_questions': attempted_count,
        'correct_answers': correct_count,
        'wrong_answers': incorrect_count,
        'unattempted_questions': unattempted_count,
        'pending_evaluations': pending_count,
    }
