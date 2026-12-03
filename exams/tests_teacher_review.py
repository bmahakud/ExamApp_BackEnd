from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APITestCase

from accounts.models import Center, Institute, User
from exams.models import Exam, ExamAttempt, EvaluationProgress, EvaluationSettings, QuestionEvaluation
from patterns.models import ExamPattern, PatternSection
from questions.models import Question


class TeacherReviewTests(APITestCase):
    def setUp(self):
        institute = Institute.objects.create(name='Teacher Review Institute')
        self.center = Center.objects.create(institute=institute, name='East', city='Bhubaneswar')
        west = Center.objects.create(institute=institute, name='West', city='Bhubaneswar')
        self.student = User.objects.create_user(
            username='east-student', email='east-student@example.test',
            role='student', institute=institute, center=self.center,
        )
        self.teacher = User.objects.create_user(
            username='east-teacher', email='east-teacher@example.test',
            role='teacher', institute=institute, center=self.center,
        )
        self.other_student = User.objects.create_user(
            username='west-student', email='west-student@example.test',
            role='student', institute=institute, center=west,
        )
        pattern = ExamPattern.objects.create(
            name='Review Pattern', institute=institute, created_by=self.teacher,
            total_questions=2, total_duration=10, total_marks=8,
        )
        section = PatternSection.objects.create(
            pattern=pattern, name='Physics', subject='Physics', question_type='subjective',
            start_question=1, end_question=2, marks_per_question=4, negative_marking=0,
        )
        now = timezone.now()
        self.exam = Exam.objects.create(
            title='Shared Review Exam', institute=institute, pattern=pattern,
            created_by=self.teacher, status='active', duration_minutes=10,
            start_date=now - timedelta(minutes=10), end_date=now + timedelta(minutes=10),
            show_result_after_exam_end=False,
        )
        self.question = Question.objects.create(
            exam=self.exam, institute=institute, created_by=self.teacher,
            subject='Physics', question_type='subjective', question_text='Explain your answer.',
            correct_answer='80', marks=4, negative_marks=0, pattern_section_id=section.pk,
            pattern_section_name=section.name, question_number=1, question_number_in_pattern=1,
        )
        self.attempt = ExamAttempt.objects.create(
            student=self.student, exam=self.exam, status='submitted', submitted_at=now,
        )
        self.other_attempt = ExamAttempt.objects.create(
            student=self.other_student, exam=self.exam, status='submitted',
            submitted_at=timezone.now(),
        )
        self.evaluation, self.other_evaluation = [
            QuestionEvaluation.objects.create(
                attempt=attempt, question=self.question, question_number=1,
                max_marks=4, evaluation_type='ai', student_answer='80', is_answered=True,
            )
            for attempt in (self.attempt, self.other_attempt)
        ]
        EvaluationSettings.objects.create(exam=self.exam, enable_ai_evaluation=True)
        self.client.force_authenticate(self.teacher)

    def get(self, name, *args):
        return self.client.get(reverse(name, args=args))

    def post(self, name, *args, **data):
        return self.client.post(reverse(name, args=args), data, format='json')

    def test_teacher_attempts_and_evaluations_are_center_scoped(self):
        response = self.get('recent-review-attempts')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual([row['attempt_id'] for row in response.data['attempts']], [self.attempt.pk])
        self.assertEqual(response.data['attempts'][0]['review_status'], 'pending')
        response = self.get('exam-attempt-list', self.exam.pk)
        self.assertEqual([row['id'] for row in response.data], [self.attempt.pk])
        self.assertEqual(self.get('exam-attempt-detail', self.other_attempt.pk).status_code, 404)
        self.assertEqual(self.get('get-exam-result', self.other_attempt.pk).status_code, 403)
        self.assertEqual(self.get('get-question-evaluations', self.other_attempt.pk).status_code, 403)
        self.assertEqual(self.post('ai-evaluate-question', self.other_evaluation.pk).status_code, 403)
        self.assertEqual(self.post('manual-evaluate-question', self.other_evaluation.pk).status_code, 403)
        self.assertEqual(self.get('get-pending-evaluations', self.exam.pk).data['pending_count'], 1)
        self.exam.visibility_scope = 'centers'
        self.exam.save(update_fields=['visibility_scope'])
        self.exam.allowed_centers.add(self.other_student.center)
        self.assertEqual(self.get('recent-review-attempts').data['attempts'], [])
        self.exam.allowed_centers.add(self.center)
        self.assertEqual(len(self.get('recent-review-attempts').data['attempts']), 1)
        self.teacher.center = None
        self.assertEqual(self.get('recent-review-attempts').data['attempts'], [])

    def test_institute_admin_retains_cross_center_review_access(self):
        admin = User.objects.create_user(
            username='institute-admin', email='admin@example.test',
            role='institute_admin', institute=self.student.institute,
        )
        self.client.force_authenticate(admin)
        rows = self.get('recent-review-attempts').data['attempts']
        self.assertEqual({row['attempt_id'] for row in rows}, {self.attempt.pk, self.other_attempt.pk})
        self.assertEqual(self.get('get-pending-evaluations', self.exam.pk).data['pending_count'], 2)

    def test_student_request_and_teacher_reply_preserve_grading(self):
        self.evaluation.evaluation_status = 'ai_evaluated'
        self.evaluation.ai_feedback = 'AI feedback'
        self.evaluation.evaluation_notes = 'Grading notes'
        self.evaluation.marks_obtained = 3
        self.evaluation.save()
        self.client.force_authenticate(self.student)
        response = self.post('request-question-review', self.other_attempt.pk, self.question.pk,
                             review_request='Please recheck.')
        self.assertEqual(response.status_code, 404)
        response = self.post('request-question-review', self.attempt.pk, self.question.pk,
                             review_request='Please recheck.')
        self.assertEqual(response.status_code, 200, response.data)
        self.client.force_authenticate(self.teacher)
        self.assertEqual(self.get('recent-review-attempts').data['attempts'][0]['review_status'], 'requested')
        awaiting_url = reverse('recent-review-attempts') + '?awaiting_reply=true'
        self.other_evaluation.review_status = 'requested'
        self.other_evaluation.save(update_fields=['review_status'])
        awaiting = self.client.get(awaiting_url)
        self.assertEqual(awaiting.status_code, 200, awaiting.data)
        self.assertEqual([row['attempt_id'] for row in awaiting.data['attempts']], [self.attempt.pk])
        count_url = awaiting_url + '&count_only=true'
        self.assertEqual(self.client.get(count_url).data, {'count': 1})
        response = self.post('save-teacher-feedback', self.other_evaluation.pk, teacher_feedback='Private')
        self.assertEqual(response.status_code, 404)
        for comment in ('Initial reply', 'Updated reply'):
            response = self.post('save-teacher-feedback', self.evaluation.pk, teacher_feedback=comment)
            self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.client.get(awaiting_url).data['attempts'], [])
        self.assertEqual(self.client.get(count_url).data, {'count': 0})
        self.assertEqual(self.get('recent-review-attempts').data['attempts'][0]['review_status'], 'answered')
        self.client.force_authenticate(self.student)
        response = self.get('get-exam-result', self.attempt.pk)
        self.assertEqual(response.status_code, 200, response.data)
        detail = response.data['detailed_answers'][str(self.evaluation.pk)]
        self.assertEqual(detail['teacher_feedback'], 'Updated reply')
        self.assertEqual(detail['review_request'], 'Please recheck.')
        self.assertEqual(detail['review_status'], 'answered')
        self.assertEqual(detail['ai_feedback'], 'AI feedback')
        self.assertEqual(detail['grading_notes'], 'Grading notes')
        self.assertEqual(detail['marks_obtained'], 3)

    def test_student_results_keep_working_without_evaluation_settings(self):
        self.evaluation.evaluation_status = 'ai_evaluated'
        self.evaluation.marks_obtained = 3
        self.evaluation.save(update_fields=['evaluation_status', 'marks_obtained'])
        EvaluationSettings.objects.filter(exam=self.exam).delete()
        Exam.objects.filter(pk=self.exam.pk).update(ai_evaluation_enabled=False)
        self.client.force_authenticate(self.student)

        response = self.get('get-exam-result', self.attempt.pk)

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['marks_obtained'], 3)
        self.assertFalse(EvaluationSettings.objects.filter(exam=self.exam).exists())
        self.exam.refresh_from_db()
        self.assertFalse(self.exam.ai_evaluation_enabled)

    @patch('exams.evaluation_service.genai.GenerativeModel')
    def test_batch_failure_stays_pending_and_single_retry_updates_counts(self, ai):
        with self.settings(GEMINI_API_KEY='test-only'):
            ai.return_value.generate_content.side_effect = RuntimeError('Mock AI failure')
            response = self.post('batch-ai-evaluate', self.exam.pk)
            self.assertEqual(response.status_code, 200, response.data)
            self.assertEqual(response.data['failed_count'], 1)
            self.assertEqual(ai.call_count, 1)
            self.evaluation.refresh_from_db()
            self.assertEqual(self.evaluation.evaluation_status, 'pending')
            self.assertEqual(EvaluationProgress.objects.get(exam=self.exam).pending_evaluation, 2)
            self.assertEqual(self.get('get-evaluation-progress', self.exam.pk).data['pending_evaluation'], 1)

            ai.return_value.generate_content.side_effect = None
            ai.return_value.generate_content.return_value = SimpleNamespace(
                text='{"marks_obtained": 4, "is_correct": true, "feedback": "Correct"}',
            )
            response = self.post('ai-evaluate-question', self.evaluation.pk)
            self.assertEqual(response.status_code, 200, response.data)
            self.assertTrue(response.data['success'], response.data)
        self.other_evaluation.refresh_from_db()
        self.assertEqual(self.other_evaluation.evaluation_status, 'pending')
        progress = EvaluationProgress.objects.get(exam=self.exam)
        self.assertEqual((progress.ai_evaluated, progress.pending_evaluation), (1, 1))
        self.assertEqual(self.get('get-pending-evaluations', self.exam.pk).data['pending_count'], 0)
