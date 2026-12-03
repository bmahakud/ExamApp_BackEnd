"""Characterize current teacher dashboard API responses and domain writes."""

from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from rest_framework.test import APITestCase

from accounts.models import Batch, Center, User
from exams import tests_teacher_review
from exams.models import (
    Exam, ExamAttempt, ExamResult, EvaluationBatch, EvaluationProgress,
    EvaluationSettings, QuestionEvaluation,
)
from questions.models import Question


class TeacherDashboardErrorsTests(APITestCase):
    tracked_models = (
        User, Center, Batch,
        Exam, Question, ExamAttempt, ExamResult, QuestionEvaluation,
        EvaluationSettings, EvaluationProgress, EvaluationBatch,
    )

    def setUp(self):
        # Reuse the existing two-center fixture without inheriting its tests.
        tests_teacher_review.TeacherReviewTests.setUp(self)
        self.evaluation_exam_url = f'/api/exams/evaluation/exams/{self.exam.pk}/'
        self.batch_url = f'/api/evaluation/exams/{self.exam.pk}/batch-ai/'
        self.recent_url = '/api/evaluation/review-attempts/'
        self.settings_url = self.evaluation_exam_url + 'settings/'
        self.ai_url = self.question_action(self.evaluation.pk, 'ai')
        self.overview_attempts_url = '/api/exams/attempts/?page_size=20'

    def question_action(self, evaluation_id, action):
        prefix = '/api/evaluation' if action == 'feedback' else '/api/exams/evaluation'
        return f'{prefix}/questions/{evaluation_id}/{action}/'

    def review_questions(self, attempt_id):
        return f'/api/evaluation/attempts/{attempt_id}/questions/'

    def snapshot(self):
        return {
            model.__name__: list(model.objects.order_by('pk').values())
            for model in self.tracked_models
        }

    def assert_changes(self, before, expected_tables):
        after = self.snapshot()
        changed = {table for table in before if before[table] != after[table]}
        self.assertEqual(changed, set(expected_tables))
        for model, pk in (
            ('ExamAttempt', self.other_attempt.pk),
            ('QuestionEvaluation', self.other_evaluation.pk),
        ):
            self.assertEqual(
                next(row for row in before[model] if row['id'] == pk),
                next(row for row in after[model] if row['id'] == pk),
            )

    def unchanged_request(self, method, url, status, *, data=None, field=None, message=None):
        before = self.snapshot()
        response = (
            self.client.get(url) if method == 'get'
            else self.client.post(url, data or {}, format='json')
        )
        self.assertEqual(response.status_code, status, response.data)
        if field:
            self.assertEqual(str(response.data[field]), message, response.data)
        self.assert_changes(before, ())
        return response

    def test_overview_and_evaluation_reads_show_only_the_teacher_center(self):
        exams = self.unchanged_request('get', '/api/exams/exams/', 200).data
        self.assertEqual([row['id'] for row in exams['results']], [self.exam.pk])
        attempts = self.unchanged_request('get', self.overview_attempts_url, 200).data
        self.assertEqual([row['id'] for row in attempts['results']], [self.attempt.pk])
        progress = self.unchanged_request('get', self.evaluation_exam_url + 'progress/', 200).data
        self.assertEqual(progress['pending_evaluation'], 1)
        pending = self.unchanged_request('get', self.evaluation_exam_url + 'pending/', 200).data
        self.assertEqual(pending['pending_count'], 1)
        self.assertEqual([row['id'] for row in pending['evaluations']], [self.evaluation.pk])
        settings = self.unchanged_request('get', self.settings_url, 200).data
        self.assertTrue(settings['settings']['enable_ai_evaluation'])
        # The current Settings controls look for this field at the top level.
        self.assertNotIn('enable_ai_evaluation', settings)
        completed = self.unchanged_request(
            'get', f'/api/exams/exams/{self.exam.pk}/results-dashboard/?status=all', 200,
        ).data['results']['results']
        self.assertEqual([row['student_id'] for row in completed], [self.student.pk])

    def test_overview_batches_and_missing_center_validation(self):
        east = Batch.objects.create(center=self.center, code='EAST', name='East Batch')
        Batch.objects.create(center=self.other_student.center, code='WEST', name='West Batch')
        batches = self.unchanged_request('get', '/api/timetable/batches/', 200).data['batches']
        self.assertEqual([row['id'] for row in batches], [str(east.pk)])
        self.teacher.center = None
        self.unchanged_request('get', '/api/timetable/batches/', 400,
                               field='detail', message='Teacher is not linked to any center.')

    def test_recent_tests_lists_and_opens_only_in_scope_attempts(self):
        recent = self.unchanged_request('get', self.recent_url, 200).data['attempts']
        self.assertEqual([row['attempt_id'] for row in recent], [self.attempt.pk])
        self.assertEqual(recent[0]['review_status'], 'pending')
        questions = self.unchanged_request('get', self.review_questions(self.attempt.pk), 200)
        self.assertEqual([row['id'] for row in questions.data], [self.evaluation.pk])
        self.unchanged_request('get', self.review_questions(self.other_attempt.pk), 403,
                               field='error', message='Access denied')
        self.teacher.center = None
        recent = self.unchanged_request('get', self.recent_url, 200).data
        self.assertEqual(recent['attempts'], [])

    def test_unauthenticated_reads_are_denied_without_writes(self):
        self.client.force_authenticate(user=None)
        for url in (
            '/api/exams/exams/', self.overview_attempts_url, '/api/timetable/batches/',
            self.evaluation_exam_url + 'progress/', self.evaluation_exam_url + 'pending/',
            self.settings_url, f'/api/exams/exams/{self.exam.pk}/results-dashboard/?status=all',
            self.recent_url, self.review_questions(self.attempt.pk),
        ):
            with self.subTest(url=url):
                response = self.unchanged_request('get', url, 401)
                self.assertIn('Authentication credentials were not provided', str(response.data))

    def test_review_and_grading_writes_reject_other_center(self):
        for action, status, data in (
            ('manual', 403, {'marks_obtained': 3, 'is_correct': True, 'feedback': 'Good'}),
            ('ai', 403, {}),
            ('feedback', 404, {'teacher_feedback': 'Please elaborate'}),
        ):
            with self.subTest(action=action):
                response = self.unchanged_request(
                    'post', self.question_action(self.other_evaluation.pk, action), status, data=data,
                )
                if status == 403:
                    self.assertEqual(response.data['error'], 'Access denied')
                else:
                    self.assertEqual(response.data['code'], 'not_found')
                    self.assertEqual(response.data['detail'], 'Not found.')

    def test_teacher_cannot_change_shared_evaluation_settings(self):
        self.unchanged_request('post', self.settings_url, 403,
                               data={'enable_ai_evaluation': False}, field='error', message='Access denied')

    def test_manual_marks_and_comment_validation_return_400(self):
        manual = self.question_action(self.evaluation.pk, 'manual')
        feedback = self.question_action(self.evaluation.pk, 'feedback')
        for marks, message in (
            ('invalid', 'Invalid marks_obtained value'),
            (-1, 'Marks must be between 0 and 4.00'),
            (5, 'Marks must be between 0 and 4.00'),
        ):
            with self.subTest(marks=marks):
                self.unchanged_request('post', manual, 400, field='error', message=message,
                                       data={'marks_obtained': marks, 'is_correct': False, 'feedback': ''})
        for value in ('   ', 'x' * 4001):
            self.unchanged_request(
                'post', feedback, 400, data={'teacher_feedback': value},
                field='teacher_feedback', message='Enter a comment of 1 to 4000 characters.',
            )

    def test_feedback_on_graded_question_changes_only_comment(self):
        self.evaluation.evaluation_status = 'ai_evaluated'
        self.evaluation.ai_feedback = 'Existing AI notes'
        self.evaluation.marks_obtained = 3
        self.evaluation.save()
        url = self.question_action(self.evaluation.pk, 'feedback')
        for comment in ('First reply', 'Updated reply'):
            before = self.snapshot()
            response = self.client.post(url, {'teacher_feedback': comment}, format='json')
            self.assertEqual(response.status_code, 200, response.data)
            self.assertEqual(response.data['teacher_feedback'], comment)
            self.assert_changes(before, {'QuestionEvaluation'})
            old = next(row for row in before['QuestionEvaluation'] if row['id'] == self.evaluation.pk)
            self.evaluation.refresh_from_db()
            self.assertEqual(self.evaluation.teacher_feedback, comment)
            current = QuestionEvaluation.objects.values().get(pk=self.evaluation.pk)
            for field in ('teacher_feedback', 'updated_at'):
                old.pop(field)
                current.pop(field)
            self.assertEqual(old, current)

    def test_valid_manual_grade_changes_marks_and_progress(self):
        before = self.snapshot()
        url = self.question_action(self.evaluation.pk, 'manual')
        with TemporaryDirectory() as media, self.settings(MEDIA_ROOT=media):
            response = self.client.post(
                url, {'marks_obtained': 3, 'is_correct': True, 'feedback': 'Good work'}, format='json',
            )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['message'], 'Question evaluated successfully')
        self.assert_changes(before, {'QuestionEvaluation', 'EvaluationProgress', 'ExamAttempt'})
        self.evaluation.refresh_from_db()
        self.attempt.refresh_from_db()
        self.assertEqual(self.evaluation.manual_feedback, 'Good work')
        self.assertEqual(self.evaluation.marks_obtained, 3)
        self.assertEqual(self.attempt.score, 3)
        completed_rows = self.unchanged_request(
            'get', f'/api/exams/exams/{self.exam.pk}/results-dashboard/?status=all', 200,
        ).data['results']['results']
        self.assertEqual(completed_rows[0]['status'], 'submitted')
        self.assertNotIn('evaluation_status', completed_rows[0])
        self.assertNotIn('grading_status', completed_rows[0])

    def test_disabled_ai_is_expected_validation(self):
        EvaluationSettings.objects.filter(exam=self.exam).update(enable_ai_evaluation=False)
        for url in (self.ai_url, self.batch_url):
            with self.subTest(url=url):
                self.unchanged_request('post', url, 400, field='error',
                                       message='AI evaluation is not enabled for this exam')

    def test_known_bug_missing_settings_returns_500_before_first_settings_read(self):
        EvaluationSettings.objects.filter(exam=self.exam).delete()
        for url, prefix in (
            (self.ai_url, 'AI evaluation failed'),
            (self.batch_url, 'Batch AI evaluation failed'),
        ):
            with self.subTest(url=url):
                self.unchanged_request(
                    'post', url, 500, field='error',
                    message=f'{prefix}: EvaluationSettings matching query does not exist.',
                )
        before = self.snapshot()
        response = self.client.get(self.settings_url)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(response.data['success'])
        self.assert_changes(before, {'EvaluationSettings', 'Exam'})
        self.assertFalse(EvaluationSettings.objects.get(exam=self.exam).enable_ai_evaluation)
        self.assertTrue(before['Exam'][0]['ai_evaluation_enabled'])
        self.exam.refresh_from_db()
        self.assertFalse(self.exam.ai_evaluation_enabled)

    @patch('exams.evaluation_service.genai.GenerativeModel')
    def test_single_ai_success_updates_marks_and_progress(self, provider):
        provider.return_value.generate_content.return_value = SimpleNamespace(
            text='{"marks_obtained": 4, "is_correct": true, "feedback": "Correct"}',
        )
        before = self.snapshot()
        with self.settings(GEMINI_API_KEY='disposable'):
            response = self.client.post(self.ai_url, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(response.data['success'])
        self.assertEqual(response.data['message'], 'AI evaluation completed')
        self.assert_changes(before, {'QuestionEvaluation', 'EvaluationProgress', 'ExamAttempt'})
        self.evaluation.refresh_from_db()
        self.attempt.refresh_from_db()
        self.assertEqual(self.evaluation.evaluation_status, 'ai_evaluated')
        self.assertEqual(self.evaluation.ai_feedback, 'Correct')
        self.assertEqual(self.evaluation.marks_obtained, 4)
        self.assertEqual(self.attempt.score, 4)
        self.assertEqual(EvaluationProgress.objects.get(exam=self.exam).pending_evaluation, 1)

    @patch('exams.evaluation_service.genai.GenerativeModel')
    def test_ai_provider_failure_is_http_200_with_pending_question(self, provider):
        provider.return_value.generate_content.side_effect = RuntimeError('Disposable provider failure')
        before = self.snapshot()
        with self.settings(GEMINI_API_KEY='disposable'):
            response = self.client.post(self.ai_url, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertFalse(response.data['success'])
        self.assertEqual(response.data['message'], 'AI evaluation failed')
        self.assert_changes(before, {'QuestionEvaluation', 'EvaluationProgress'})
        self.evaluation.refresh_from_db()
        self.assertEqual(self.evaluation.evaluation_status, 'pending')
        self.assertEqual(self.evaluation.marks_obtained, 0)
        self.assertEqual(EvaluationProgress.objects.get(exam=self.exam).pending_evaluation, 2)

    @patch('exams.evaluation_service.genai.GenerativeModel')
    def test_batch_failure_and_retry_change_only_in_scope_grading(self, provider):
        generate = provider.return_value.generate_content
        generate.side_effect = RuntimeError('Disposable provider failure')
        before = self.snapshot()
        with self.settings(GEMINI_API_KEY='disposable'):
            response = self.client.post(self.batch_url, format='json')
            self.assertEqual(response.status_code, 200, response.data)
            self.assertEqual((response.data['success_count'], response.data['failed_count']), (0, 1))
            self.assertEqual(response.data['message'], 'Batch AI evaluation completed. Success: 0, Failed: 1')
            self.assert_changes(before, {'EvaluationBatch', 'EvaluationProgress', 'QuestionEvaluation'})
            self.evaluation.refresh_from_db()
            self.assertEqual(self.evaluation.evaluation_status, 'pending')
            self.assertEqual(EvaluationProgress.objects.get(exam=self.exam).pending_evaluation, 2)

            generate.side_effect = None
            generate.return_value = SimpleNamespace(
                text='{"marks_obtained": 4, "is_correct": true, "feedback": "Correct"}',
            )
            before = self.snapshot()
            response = self.client.post(self.batch_url, format='json')
            self.assertEqual(response.status_code, 200, response.data)
            self.assertEqual((response.data['success_count'], response.data['failed_count']), (1, 0))
            self.assertEqual(response.data['message'], 'Batch AI evaluation completed. Success: 1, Failed: 0')
            self.assert_changes(before, {'EvaluationBatch', 'EvaluationProgress', 'QuestionEvaluation', 'ExamAttempt'})
        self.assertEqual(generate.call_count, 2)
        self.evaluation.refresh_from_db()
        self.attempt.refresh_from_db()
        self.assertEqual(self.evaluation.marks_obtained, 4)
        self.assertEqual(self.attempt.score, 4)
        self.assertEqual(EvaluationProgress.objects.get(exam=self.exam).pending_evaluation, 1)
        self.unchanged_request('post', self.batch_url, 200, field='message',
                               message='No pending AI evaluations found')
        self.unchanged_request('post', self.ai_url, 400, field='error', message='Question is already graded')
