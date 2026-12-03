from collections import defaultdict

from django.contrib.auth import get_user_model
from django.core.paginator import InvalidPage, Paginator
from django.db.models import Q
from django.shortcuts import get_object_or_404
from rest_framework import serializers, status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.utils.urls import replace_query_param

from accounts.models import Enrollment
from omr.models import OMRSubmission

from .evaluation_service import get_display_question_number, get_eligible_evaluations_for_attempt
from .models import EvaluationBatch, Exam, ExamAttempt, QuestionEvaluation
from .review_scope import SUBMITTED_STATUSES, is_teacher, scope_teacher_attempts


TASK_TYPES = {**dict(EvaluationBatch.BATCH_TYPE_CHOICES), 'recheck': 'Student Recheck'}
EVALUATORS = {
    'auto_evaluated': 'auto',
    'ai_evaluated': 'ai',
    'manually_evaluated': 'teacher',
    'reviewed': 'teacher',
}


class ActivityQuerySerializer(serializers.Serializer):
    view = serializers.ChoiceField(choices=('evaluations', 'tasks', 'all'), default='all')
    page = serializers.IntegerField(min_value=1, default=1)
    page_size = serializers.IntegerField(min_value=1, max_value=100, default=15)
    search = serializers.CharField(max_length=200, allow_blank=True, default='')
    batch = serializers.UUIDField(required=False)
    evaluator = serializers.ChoiceField(choices=('ai', 'teacher', 'mixed', 'auto'), required=False)
    task_type = serializers.ChoiceField(choices=tuple(TASK_TYPES), required=False)


def _display_name(user):
    return (user.get_full_name() or user.username) if user else None


def _student_batches(exam, students):
    batches = Enrollment.objects.filter(
        student_id__in=students,
        status__in=(Enrollment.STATUS_ACTIVE, Enrollment.STATUS_COMPLETED),
    ).filter(
        Q(batch__center__institute_id=exam.institute_id)
        | Q(batch__center__isnull=True, batch__program__institute_id=exam.institute_id),
    )
    if exam.visibility_scope == 'batches':
        batches = batches.filter(batch_id__in=exam.allowed_batches.values('pk'))
    selected = {}
    for student_id, center_id, batch_id, name in batches.order_by(
        '-created_at', 'pk',
    ).values_list('student_id', 'batch__center_id', 'batch_id', 'batch__name'):
        if center_id is None or center_id == students[student_id].center_id:
            selected.setdefault(student_id, (str(batch_id), name))
    return selected


def _evaluation_rows(exam, attempts, students, batches):
    if not attempts:
        return []
    # Eligibility is defined by the exam's pattern and questions, shared by its attempts.
    questions, _ = get_eligible_evaluations_for_attempt(next(iter(attempts.values())))
    question_ids = {question.pk for question in questions}
    grades_by_attempt = defaultdict(list)
    grades = QuestionEvaluation.objects.using(exam._state.db).filter(
        attempt_id__in=attempts, question_id__in=question_ids,
    ).order_by()
    for grade in grades:
        grades_by_attempt[grade.attempt_id].append(grade)

    rows = []
    configured_marks = exam.total_marks
    for attempt in attempts.values():
        grades = grades_by_attempt[attempt.pk]
        if attempt.student_id not in students or not grades or len(grades) != len(question_ids):
            continue
        if any(grade.evaluation_status not in EVALUATORS for grade in grades):
            continue
        evaluators = {EVALUATORS[grade.evaluation_status] for grade in grades}
        human_or_ai = evaluators - {'auto'}
        evaluated_by = 'mixed' if len(human_or_ai) > 1 else next(iter(human_or_ai), 'auto')
        statuses = {grade.review_status for grade in grades}
        review_status = next((value for value in ('requested', 'answered') if value in statuses), 'none')
        _, batch_name = batches.get(attempt.student_id, (None, None))
        rows.append({
            'kind': 'evaluation',
            'attempt_id': attempt.pk,
            'exam_name': exam.title,
            'student_name': _display_name(students[attempt.student_id]),
            'batch_name': batch_name,
            'marks_obtained': float(sum(grade.marks_obtained for grade in grades)),
            'total_marks': float(configured_marks or sum(grade.max_marks for grade in grades)),
            'evaluated_by': evaluated_by,
            'completed_at': max(grade.evaluated_at for grade in grades)
            if all(grade.evaluated_at for grade in grades) else None,
            'review_status': review_status,
        })
    return rows


def _task_rows(exam, attempts, students, user):
    batches = EvaluationBatch.objects.filter(exam=exam, status__in=('completed', 'failed'))
    eligible = []
    for batch in batches:
        stored_ids = batch.affected_attempt_ids
        attempt_ids = stored_ids if isinstance(stored_ids, list) and all(type(pk) is int for pk in stored_ids) else []
        if is_teacher(user) and (not attempt_ids or not attempts.keys() >= set(attempt_ids)):
            continue
        eligible.append((batch, attempt_ids))

    actors = get_user_model().objects.in_bulk({batch.processed_by_id for batch, _ in eligible if batch.processed_by_id})
    rows = []
    for batch, attempt_ids in eligible:
        label = TASK_TYPES.get(batch.batch_type, 'Evaluation')
        duration = None
        if batch.started_at and batch.completed_at and batch.completed_at >= batch.started_at:
            duration = (batch.completed_at - batch.started_at).total_seconds()
        row = {
            'kind': 'task',
            'id': f'evaluation-batch-{batch.pk}',
            'name': f'{label} evaluation batch',
            'task_type_label': label,
            'scope_label': exam.title if attempt_ids else None,
            'triggered_by': _display_name(actors.get(batch.processed_by_id)),
            'status': batch.status,
            'duration_seconds': duration,
            'completed_at': batch.completed_at,
            # Raw error messages may contain private answers or provider credentials.
            'detail': f'{batch.evaluated_count} evaluated, {batch.failed_count} failed.',
        }
        if attempt_ids:
            row['affected_scripts'] = [
                {'attempt_id': pk, 'student_name': _display_name(students[attempts[pk].student_id])}
                for pk in dict.fromkeys(attempt_ids)
                if pk in attempts and attempts[pk].student_id in students
            ]
        rows.append((row, batch.batch_type))
    replies = QuestionEvaluation.objects.using(exam._state.db).filter(
        attempt_id__in=attempts, review_status='answered',
    ).exclude(review_request='').exclude(teacher_feedback='').select_related('question')
    for reply in replies:
        student = students.get(attempts[reply.attempt_id].student_id)
        if student is None:
            continue
        duration = None
        if reply.review_requested_at and reply.review_replied_at:
            duration = (reply.review_replied_at - reply.review_requested_at).total_seconds()
        name = _display_name(student)
        question_number = get_display_question_number(reply)
        detail = '\n\n'.join((
            f'Question {question_number}\n{reply.question.question_text}',
            f'Student answer\n{reply.student_answer or "Unanswered"}',
            f'Answer key\n{reply.question.correct_answer or "Unavailable"}',
            f'Student recheck request\n{reply.review_request}',
            f'Teacher feedback\n{reply.teacher_feedback}',
        ))
        rows.append(({
            'kind': 'task',
            'id': f'student-recheck-{reply.pk}',
            'name': f'Student recheck · Question {question_number}',
            'task_type_label': TASK_TYPES['recheck'],
            'scope_label': exam.title,
            'triggered_by': name,
            'status': 'completed',
            'duration_seconds': duration,
            'completed_at': reply.review_replied_at,
            'detail': detail,
            'affected_scripts': [{'attempt_id': reply.attempt_id, 'student_name': name}],
        }, 'recheck'))
    return rows


def _roll_matches(attempts, search):
    matches = set()
    if search:
        submissions = OMRSubmission.objects.filter(attempt_id__in=attempts).values_list(
            'attempt_id', 'student_id', 'candidate_info',
        )
        for attempt_id, student_id, candidate in submissions:
            if student_id == attempts[attempt_id].student_id and isinstance(candidate, dict):
                if search in str(candidate.get('roll_number') or '').casefold():
                    matches.add(attempt_id)
    return matches


def _sort_key(row):
    completed = row['completed_at']
    identity = row['attempt_id'] if row['kind'] == 'evaluation' else row['id']
    return completed is not None, completed.timestamp() if completed else 0, row['kind'], identity


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def completed_activity(request, exam_id):
    user = request.user
    if not user.can_manage_exams():
        return Response({'error': 'Access denied'}, status=status.HTTP_403_FORBIDDEN)
    exam = get_object_or_404(Exam, pk=exam_id)
    if user.role.lower() != 'super_admin' and exam.institute_id != user.institute_id:
        return Response({'error': 'Access denied'}, status=status.HTTP_403_FORBIDDEN)

    query = ActivityQuerySerializer(data=request.query_params)
    query.is_valid(raise_exception=True)
    params = query.validated_data
    scoped = scope_teacher_attempts(ExamAttempt.objects.filter(exam=exam, status__in=SUBMITTED_STATUSES), user)
    attempts = {attempt.pk: attempt for attempt in scoped.select_related('exam__pattern')}
    students = get_user_model().objects.in_bulk({attempt.student_id for attempt in attempts.values()})
    batches = _student_batches(exam, students)
    evaluations = _evaluation_rows(exam, attempts, students, batches)
    tasks = _task_rows(exam, attempts, students, user)
    counts = {'evaluations': len(evaluations), 'tasks': len(tasks), 'all': len(evaluations) + len(tasks)}
    batch_options = {
        batches[attempts[row['attempt_id']].student_id] for row in evaluations
        if attempts[row['attempt_id']].student_id in batches
    }
    task_options = {task_type for _, task_type in tasks}

    rows = []
    search = params['search'].casefold()
    if params['view'] != 'tasks':
        roll_matches = _roll_matches(attempts, search)
        for row in evaluations:
            attempt_id = row['attempt_id']
            batch_id, _ = batches.get(attempts[attempt_id].student_id, (None, None))
            if 'batch' in params and str(params['batch']) != batch_id:
                continue
            if 'evaluator' in params and params['evaluator'] != row['evaluated_by']:
                continue
            if not search or search in (row['student_name'] or '').casefold() or attempt_id in roll_matches:
                rows.append(row)
    if params['view'] != 'evaluations':
        for row, task_type in tasks:
            if 'task_type' in params and params['task_type'] != task_type:
                continue
            if not search or search in row['name'].casefold():
                rows.append(row)

    paginator = Paginator(sorted(rows, key=_sort_key, reverse=True), params['page_size'])
    try:
        page = paginator.page(params['page'])
    except InvalidPage:
        return Response({'error': 'Invalid page'}, status=status.HTTP_404_NOT_FOUND)
    url = request.build_absolute_uri()
    return Response({
        'results': page.object_list,
        'counts': counts,
        'count': paginator.count,
        'next': replace_query_param(url, 'page', page.next_page_number()) if page.has_next() else None,
        'previous': replace_query_param(url, 'page', page.previous_page_number()) if page.has_previous() else None,
        'filters': {
            'batches': [{'id': pk, 'name': name} for pk, name in sorted(batch_options, key=lambda item: (item[1], item[0]))],
            'task_types': [{'id': key, 'name': TASK_TYPES[key]} for key in sorted(task_options & TASK_TYPES.keys())],
        },
    })
