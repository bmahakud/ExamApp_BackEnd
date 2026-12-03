from django.contrib.auth import get_user_model
from django.db.models import Q


SUBMITTED_STATUSES = ('submitted', 'auto_submitted')


def is_teacher(user):
    return (getattr(user, 'role', '') or '').lower() == 'teacher'


def teacher_can_review_student(user, exam, student):
    if not is_teacher(user):
        return True
    return bool(
        user.institute_id and user.center_id
        and exam.institute_id == user.institute_id == student.institute_id
        and student.center_id == user.center_id and student.role == 'student'
        and (exam.visibility_scope != 'centers' or exam.allowed_centers.filter(pk=user.center_id).exists())
    )


def scope_teacher_attempts(queryset, user):
    """Institute-wide exams are reviewed separately for each student's center."""
    if not is_teacher(user):
        return queryset
    if not user.institute_id or not user.center_id:
        return queryset.none()
    student_ids = list(get_user_model().objects.filter(
        institute_id=user.institute_id, center_id=user.center_id, role='student',
    ).values_list('pk', flat=True))
    return queryset.filter(
        exam__institute_id=user.institute_id, student_id__in=student_ids,
    ).filter(
        ~Q(exam__visibility_scope='centers') | Q(exam__allowed_centers=user.center_id),
    ).distinct()


def teacher_can_review(user, attempt):
    from .models import ExamAttempt

    return not is_teacher(user) or scope_teacher_attempts(
        ExamAttempt.objects.using(attempt._state.db).filter(
            pk=attempt.pk, status__in=SUBMITTED_STATUSES,
        ), user,
    ).exists()
