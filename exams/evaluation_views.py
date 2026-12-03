from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework import status
from django.http import Http404
from django.db.models import Exists, Min, OuterRef, Q
from django.db.models.functions import Coalesce
from django.shortcuts import get_object_or_404
from django.db import transaction
from django.utils import timezone

from .models import Exam, ExamAttempt, QuestionEvaluation, EvaluationBatch, EvaluationSettings, EvaluationProgress
from .evaluation_service import EvaluationService, ScoringIntegrityError
from .result_helpers import can_access_attempt_result, is_result_hidden_for_user, is_student_user
from .evaluation_progress import evaluation_counts, refresh_evaluation_progress
from .review_scope import SUBMITTED_STATUSES, is_teacher, scope_teacher_attempts, teacher_can_review
from .serializers import (
    QuestionEvaluationSerializer, 
    EvaluationBatchSerializer, 
    EvaluationSettingsSerializer,
    EvaluationProgressSerializer
)


def _exam_evaluations(exam, user):
    attempts = ExamAttempt.objects.filter(exam=exam)
    if is_teacher(user):
        attempts = scope_teacher_attempts(attempts.filter(status__in=SUBMITTED_STATUSES), user)
    return QuestionEvaluation.objects.filter(attempt__in=attempts)


def _update_attempt_score(attempt, evaluation_service):
    score = evaluation_service._calculate_final_score()
    attempt.score = score
    attempt.percentage = score / attempt.exam.total_marks * 100 if attempt.exam.total_marks else 0
    attempt.save(update_fields=['score', 'percentage', 'updated_at'])


def _run_pending_ai_evaluation(evaluation):
    db_alias = evaluation._state.db
    with transaction.atomic(using=db_alias):
        attempt = ExamAttempt.objects.using(db_alias).select_for_update().get(pk=evaluation.attempt_id)
        evaluation = QuestionEvaluation.objects.using(db_alias).select_for_update().get(pk=evaluation.pk)
        if evaluation.evaluation_status != 'pending':
            return None, evaluation
        service = EvaluationService(attempt)
        result = service.evaluate_with_ai(evaluation)
        if result['success']:
            _update_attempt_score(attempt, service)
        return result, evaluation


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def recent_review_attempts(request):
    user = request.user
    if not user.can_manage_exams():
        return Response({'error': 'Access denied'}, status=status.HTTP_403_FORBIDDEN)
    attempts = ExamAttempt.objects.filter(status__in=SUBMITTED_STATUSES)
    if user.role.lower() != 'super_admin':
        attempts = attempts.filter(exam__institute_id=user.institute_id)
    awaiting_reply = request.query_params.get('awaiting_reply') == 'true'
    attempts = scope_teacher_attempts(attempts, user)
    if awaiting_reply and request.query_params.get('count_only') == 'true':
        count = QuestionEvaluation.objects.filter(
            attempt__in=attempts, review_status='requested',
        ).count()
        return Response({'count': count})
    questions = QuestionEvaluation.objects.filter(attempt_id=OuterRef('pk'))
    attempts = attempts.select_related('exam').annotate(
        has_request=Exists(questions.filter(review_status='requested')),
        has_reply=Exists(questions.filter(review_status='answered')),
        has_pending=Exists(questions.filter(evaluation_status='pending')),
        has_feedback=Exists(questions.exclude(teacher_feedback='')),
    ).order_by('-submitted_at', '-pk')
    if awaiting_reply:
        requested = Q(question_evaluations__review_status='requested')
        attempts = attempts.filter(has_request=True).annotate(
            oldest_request=Min(
                Coalesce('question_evaluations__review_requested_at', 'question_evaluations__updated_at'),
                filter=requested,
            ),
        ).order_by('oldest_request', 'pk')
    else:
        attempts = attempts[:50]
    rows = []
    for attempt in attempts:
        if attempt.has_request:
            review_status = 'requested'
        elif attempt.has_reply or attempt.has_feedback:
            review_status = 'answered'
        elif attempt.has_pending:
            review_status = 'pending'
        else:
            review_status = 'none'
        rows.append({
            'attempt_id': attempt.pk,
            'exam_id': attempt.exam_id,
            'exam_name': attempt.exam.title,
            'student_name': attempt.student.get_full_name() or attempt.student.username,
            'submitted_at': attempt.submitted_at,
            'review_status': review_status,
        })
    return Response({'attempts': rows})


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def request_question_review(request, attempt_id, question_id):
    user = request.user
    if user.role.lower() != 'student':
        return Response({'error': 'Access denied'}, status=status.HTTP_403_FORBIDDEN)
    attempt = get_object_or_404(
        ExamAttempt, pk=attempt_id, student=user, status__in=SUBMITTED_STATUSES,
    )
    if attempt.exam.show_result_after_exam_end and timezone.now() < attempt.exam.end_date:
        return Response({'error': 'Results are not yet available'}, status=status.HTTP_403_FORBIDDEN)
    from .evaluation_service import get_eligible_evaluations_for_attempt

    _, evaluations = get_eligible_evaluations_for_attempt(attempt)
    return _save_review_comment(request, evaluations.filter(question_id=question_id), student_request=True)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def save_teacher_feedback(request, evaluation_id):
    user = request.user
    if not user.can_manage_exams():
        return Response({'error': 'Access denied'}, status=status.HTTP_403_FORBIDDEN)
    evaluations = QuestionEvaluation.objects.filter(pk=evaluation_id, attempt__status__in=SUBMITTED_STATUSES)
    if user.role.lower() != 'super_admin':
        evaluations = evaluations.filter(attempt__exam__institute_id=user.institute_id)
    attempts = scope_teacher_attempts(ExamAttempt.objects.all(), user)
    return _save_review_comment(request, evaluations.filter(attempt__in=attempts), student_request=False)


def _save_review_comment(request, evaluations, *, student_request):
    field = 'review_request' if student_request else 'teacher_feedback'
    comment = request.data.get(field)
    if not isinstance(comment, str) or not 1 <= len(comment.strip()) <= 4000:
        return Response({field: 'Enter a comment of 1 to 4000 characters.'}, status=status.HTTP_400_BAD_REQUEST)
    with transaction.atomic(using=evaluations.db):
        evaluation = get_object_or_404(evaluations.select_for_update(of=('self',)))
        if student_request and evaluation.review_status:
            return Response({'error': 'A review was already requested for this question.'},
                            status=status.HTTP_409_CONFLICT)
        setattr(evaluation, field, comment.strip())
        update_fields = [field, 'review_status', 'updated_at']
        if student_request:
            evaluation.review_status = 'requested'
            evaluation.review_requested_at = timezone.now()
            update_fields.append('review_requested_at')
        elif evaluation.review_status == 'requested':
            evaluation.review_status = 'answered'
            evaluation.review_replied_at = timezone.now()
            update_fields.append('review_replied_at')
        evaluation.save(update_fields=update_fields)
    return Response({
        'evaluation_id': evaluation.pk,
        'teacher_feedback': evaluation.teacher_feedback,
        'review_request': evaluation.review_request,
        'review_status': evaluation.review_status,
    })


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def evaluate_exam_attempt(request, attempt_id):
    """Evaluate an exam attempt using the evaluation service"""
    try:
        attempt = get_object_or_404(ExamAttempt, id=attempt_id)
        
        user = request.user
        if is_student_user(user) or not can_access_attempt_result(user, attempt) or not teacher_can_review(user, attempt):
            return Response({'error': 'Access denied'}, status=status.HTTP_403_FORBIDDEN)

        # Get answers from request
        answers = request.data.get('answers', {})
        if not answers:
            return Response({'error': 'No answers provided'}, status=status.HTTP_400_BAD_REQUEST)
        
        # Perform evaluation atomically so scoring integrity errors roll back cleanly
        with transaction.atomic(using=attempt._state.db):
            attempt = ExamAttempt.objects.using(attempt._state.db).select_for_update().get(pk=attempt.pk)
            evaluation_service = EvaluationService(attempt)
            evaluation_result = evaluation_service.evaluate_attempt(answers)
            
            # Update attempt with final score
            final_score = evaluation_result['final_score']
            attempt.score = final_score
            attempt.percentage = (final_score / attempt.exam.total_marks) * 100 if attempt.exam.total_marks > 0 else 0
            attempt.save()

        if is_teacher(user):
            counts = evaluation_counts(_exam_evaluations(attempt.exam, user))
            evaluation_result['evaluation_progress'] = EvaluationProgress(**counts).completion_percentage
        
        return Response({
            'success': True,
            'message': 'Evaluation completed successfully',
            'evaluation_result': evaluation_result,
            'final_score': final_score,
            'percentage': attempt.percentage
        })
        
    except ScoringIntegrityError as e:
        return Response({
            'error': str(e),
            'code': 'scoring_integrity_error'
        }, status=status.HTTP_400_BAD_REQUEST)
    except Http404:
        raise
    except Exception as e:
        return Response({
            'error': f'Evaluation failed: {str(e)}'
        }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def get_evaluation_progress(request, exam_id):
    """Get evaluation progress for an exam"""
    try:
        exam = get_object_or_404(Exam, id=exam_id)
        
        # Check permissions
        user = request.user
        if not user.can_manage_exams() or exam.institute != user.institute:
            return Response({'error': 'Access denied'}, status=status.HTTP_403_FORBIDDEN)
        
        if is_teacher(user):
            counts = evaluation_counts(_exam_evaluations(exam, user))
            progress = EvaluationProgress(exam=exam, **counts)
            progress.is_fully_evaluated = bool(progress.total_questions and not progress.pending_evaluation)
        else:
            progress = refresh_evaluation_progress(exam)
        return Response(EvaluationProgressSerializer(progress).data)
    except Http404:
        raise
    except Exception as e:
        return Response({
            'error': f'Failed to get evaluation progress: {str(e)}'
        }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def get_question_evaluations(request, attempt_id):
    """Get question evaluations for an attempt"""
    try:
        attempt = get_object_or_404(ExamAttempt, id=attempt_id)
        
        user = request.user
        if not can_access_attempt_result(user, attempt) or not teacher_can_review(user, attempt):
            return Response({'error': 'Access denied'}, status=status.HTTP_403_FORBIDDEN)

        if is_result_hidden_for_user(request.user, attempt.exam):
            return Response({'status': 'hidden', 'available_at': attempt.exam.end_date})

        if is_student_user(user) and attempt.status not in (*SUBMITTED_STATUSES, 'disqualified'):
            return Response({'error': 'Exam not completed yet'}, status=status.HTTP_400_BAD_REQUEST)

        from .evaluation_service import get_eligible_evaluations_for_attempt

        _, question_evaluations = get_eligible_evaluations_for_attempt(attempt)
        serializer = QuestionEvaluationSerializer(question_evaluations, many=True)
        
        return Response(serializer.data)
        
    except Http404:
        raise
    except Exception as e:
        return Response({
            'error': f'Failed to get question evaluations: {str(e)}'
        }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def manual_evaluate_question(request, evaluation_id):
    """Manually evaluate a question"""
    try:
        question_eval = get_object_or_404(QuestionEvaluation, id=evaluation_id)
        
        # Check permissions (institute + center scope for center_admin)
        user = request.user
        user_role = (getattr(user, 'role', '') or '').lower()
        if not can_access_attempt_result(user, question_eval.attempt) or not teacher_can_review(user, question_eval.attempt):
            return Response({'error': 'Access denied'}, status=status.HTTP_403_FORBIDDEN)
        if not user.can_manage_exams():
            return Response({'error': 'Access denied'}, status=status.HTTP_403_FORBIDDEN)
        if user_role != 'super_admin' and question_eval.attempt.exam.institute_id != getattr(user, 'institute_id', None):
            return Response({'error': 'Access denied'}, status=status.HTTP_403_FORBIDDEN)
        if user_role == 'center_admin' and getattr(user, 'center_id', None):
            exam_center_id = getattr(question_eval.attempt.exam, 'center_id', None)
            student_center_id = getattr(question_eval.attempt.student, 'center_id', None)
            if (exam_center_id and exam_center_id != user.center_id) or (student_center_id and student_center_id != user.center_id):
                return Response({'error': 'Access denied'}, status=status.HTTP_403_FORBIDDEN)
        
        # Get evaluation data
        try:
            marks_obtained = float(request.data.get('marks_obtained', 0))
        except (TypeError, ValueError):
            return Response({'error': 'Invalid marks_obtained value'}, status=status.HTTP_400_BAD_REQUEST)
        is_correct = bool(request.data.get('is_correct', False))
        feedback = request.data.get('feedback', '')
        
        # Validate marks
        if marks_obtained < 0 or marks_obtained > float(question_eval.max_marks):
            return Response({
                'error': f'Marks must be between 0 and {question_eval.max_marks}'
            }, status=status.HTTP_400_BAD_REQUEST)
        
        from .evaluation_service import (
            get_eligible_evaluations_for_attempt,
            summarize_eligible_evaluations,
        )
        from .pdf_utils import ensure_answer_sheet_pdf

        # Update evaluation atomically
        with transaction.atomic(using=question_eval._state.db):
            attempt = ExamAttempt.objects.using(question_eval._state.db).select_for_update().get(
                pk=question_eval.attempt_id,
            )
            question_eval.marks_obtained = marks_obtained
            question_eval.is_correct = is_correct
            question_eval.evaluation_status = 'manually_evaluated'
            question_eval.evaluated_by = user
            question_eval.evaluated_at = timezone.now()
            question_eval.manual_feedback = feedback
            question_eval.save(update_fields=[
                'marks_obtained', 'is_correct', 'evaluation_status', 'evaluated_by', 'evaluated_at',
                'manual_feedback', 'updated_at',
            ])
            
            refresh_evaluation_progress(question_eval.attempt.exam)

            # Update attempt score
            evaluation_service = EvaluationService(attempt)
            final_score = evaluation_service._calculate_final_score()
            attempt.score = final_score
            attempt.percentage = (final_score / attempt.exam.total_marks) * 100 if attempt.exam.total_marks > 0 else 0
            attempt.save(update_fields=['score', 'percentage', 'updated_at'])

        ensure_answer_sheet_pdf(attempt)
        _, eligible_qs = get_eligible_evaluations_for_attempt(attempt)
        summary = summarize_eligible_evaluations(attempt, list(eligible_qs))
        
        return Response({
            'success': True,
            'message': 'Question evaluated successfully',
            'evaluation': QuestionEvaluationSerializer(question_eval).data,
            'attempt_summary': summary,
        })
        
    except ScoringIntegrityError as e:
        return Response({
            'error': str(e),
            'code': 'scoring_integrity_error'
        }, status=status.HTTP_400_BAD_REQUEST)
    except Http404:
        raise
    except Exception as e:
        return Response({
            'error': f'Manual evaluation failed: {str(e)}'
        }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def ai_evaluate_question(request, evaluation_id):
    """Evaluate a question using AI"""
    try:
        question_eval = get_object_or_404(QuestionEvaluation, id=evaluation_id)
        
        # Check permissions
        user = request.user
        if (not user.can_manage_exams() or question_eval.attempt.exam.institute != user.institute
                or not teacher_can_review(user, question_eval.attempt)):
            return Response({'error': 'Access denied'}, status=status.HTTP_403_FORBIDDEN)
        
        # Check if AI evaluation is enabled
        settings = EvaluationSettings.objects.get(exam=question_eval.attempt.exam)
        if not settings.enable_ai_evaluation:
            return Response({
                'error': 'AI evaluation is not enabled for this exam'
            }, status=status.HTTP_400_BAD_REQUEST)
        
        # Perform AI evaluation
        attempt = question_eval.attempt
        ai_result, question_eval = _run_pending_ai_evaluation(question_eval)
        if ai_result is None:
            return Response({'error': 'Question is already graded'}, status=status.HTTP_400_BAD_REQUEST)
        refresh_evaluation_progress(attempt.exam)
        
        return Response({
            'success': ai_result['success'],
            'message': 'AI evaluation completed' if ai_result['success'] else 'AI evaluation failed',
            'result': ai_result,
            'evaluation': QuestionEvaluationSerializer(question_eval).data
        })
        
    except Http404:
        raise
    except Exception as e:
        return Response({
            'error': f'AI evaluation failed: {str(e)}'
        }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def get_evaluation_batches(request, exam_id):
    """Get evaluation batches for an exam"""
    try:
        exam = get_object_or_404(Exam, id=exam_id)
        
        # Check permissions
        user = request.user
        if not user.can_manage_exams() or exam.institute != user.institute:
            return Response({'error': 'Access denied'}, status=status.HTTP_403_FORBIDDEN)
        
        batches = EvaluationBatch.objects.filter(exam=exam).order_by('-created_at')
        if is_teacher(user):
            batches = batches.none()
        serializer = EvaluationBatchSerializer(batches, many=True)
        
        return Response(serializer.data)
        
    except Http404:
        raise
    except Exception as e:
        return Response({
            'error': f'Failed to get evaluation batches: {str(e)}'
        }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(['GET', 'POST'])
@permission_classes([IsAuthenticated])
def update_evaluation_settings(request, exam_id):
    """Update evaluation settings for an exam"""
    try:
        exam = get_object_or_404(Exam, id=exam_id)
        
        # Check permissions
        user = request.user
        if not user.can_manage_exams() or exam.institute != user.institute:
            return Response({'error': 'Access denied'}, status=status.HTTP_403_FORBIDDEN)
        
        if is_teacher(user) and request.method == 'POST':
            return Response({'error': 'Access denied'}, status=status.HTTP_403_FORBIDDEN)
        settings, created = EvaluationSettings.objects.get_or_create(exam=exam)
        
        if request.method == 'GET':
            # Return current settings
            serializer = EvaluationSettingsSerializer(settings)
            return Response({
                'success': True,
                'settings': serializer.data
            })
        else:
            # Update settings (POST)
            serializer = EvaluationSettingsSerializer(settings, data=request.data, partial=True)
            if serializer.is_valid():
                serializer.save()
                return Response({
                    'success': True,
                    'message': 'Evaluation settings updated successfully',
                    'settings': serializer.data
                })
            else:
                return Response({
                    'error': 'Invalid settings data',
                    'details': serializer.errors
                }, status=status.HTTP_400_BAD_REQUEST)
        
    except Http404:
        raise
    except Exception as e:
        return Response({
            'error': f'Failed to update evaluation settings: {str(e)}'
        }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def get_pending_evaluations(request, exam_id):
    """Get pending evaluations for manual review"""
    try:
        exam = get_object_or_404(Exam, id=exam_id)
        
        # Check permissions
        user = request.user
        if not user.can_manage_exams() or exam.institute != user.institute:
            return Response({'error': 'Access denied'}, status=status.HTTP_403_FORBIDDEN)
        
        # Get pending evaluations
        pending_evaluations = _exam_evaluations(exam, user).filter(
            evaluation_status='pending'
        ).order_by('question_number')
        
        serializer = QuestionEvaluationSerializer(pending_evaluations, many=True)
        
        return Response({
            'pending_count': pending_evaluations.count(),
            'evaluations': serializer.data
        })
        
    except Http404:
        raise
    except Exception as e:
        return Response({
            'error': f'Failed to get pending evaluations: {str(e)}'
        }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def batch_ai_evaluate(request, exam_id):
    """Batch evaluate multiple questions using AI"""
    try:
        exam = get_object_or_404(Exam, id=exam_id)
        
        # Check permissions
        user = request.user
        if not user.can_manage_exams() or exam.institute != user.institute:
            return Response({'error': 'Access denied'}, status=status.HTTP_403_FORBIDDEN)
        
        # Check if AI evaluation is enabled
        settings = EvaluationSettings.objects.get(exam=exam)
        if not settings.enable_ai_evaluation:
            return Response({
                'error': 'AI evaluation is not enabled for this exam'
            }, status=status.HTTP_400_BAD_REQUEST)
        
        # Get pending AI evaluations
        pending_evaluations = list(_exam_evaluations(exam, user).filter(
            evaluation_status='pending',
            evaluation_type='ai'
        ))
        
        if not pending_evaluations:
            return Response({
                'message': 'No pending AI evaluations found'
            })
        
        # Create evaluation batch
        batch = EvaluationBatch.objects.create(
            exam=exam,
            batch_type='ai',
            questions_count=len(pending_evaluations),
            affected_attempt_ids=sorted({evaluation.attempt_id for evaluation in pending_evaluations}),
            status='in_progress',
            started_at=timezone.now(),
            processed_by=user
        )
        
        # Process each evaluation
        success_count = 0
        failed_count = 0
        
        for q_eval in pending_evaluations:
            try:
                result, _ = _run_pending_ai_evaluation(q_eval)
                if result is None:
                    continue
                if result['success']:
                    success_count += 1
                else:
                    failed_count += 1
                    
            except Exception as e:
                failed_count += 1
                QuestionEvaluation.objects.filter(pk=q_eval.pk, evaluation_status='pending').update(
                    evaluation_notes='AI evaluation failed.', updated_at=timezone.now(),
                )
        
        # Update batch status
        batch.evaluated_count = success_count
        batch.failed_count = failed_count
        batch.status = 'completed' if failed_count == 0 else 'failed'
        batch.completed_at = timezone.now()
        batch.save()
        
        refresh_evaluation_progress(exam)

        return Response({
            'success': True,
            'message': f'Batch AI evaluation completed. Success: {success_count}, Failed: {failed_count}',
            'batch_id': batch.id,
            'success_count': success_count,
            'failed_count': failed_count
        })
        
    except Http404:
        raise
    except Exception as e:
        return Response({
            'error': f'Batch AI evaluation failed: {str(e)}'
        }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
