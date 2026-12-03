from datetime import timedelta
from unittest.mock import patch

from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APITestCase

from accounts.models import Batch, Enrollment, User
from omr.models import OMRSheet, OMRSubmission
from questions.models import Question

from . import tests_teacher_review
from .models import EvaluationBatch, QuestionEvaluation


class CompletedActivityTests(APITestCase):
    def setUp(self):
        tests_teacher_review.TeacherReviewTests.setUp(self)
        self.url = reverse('completed-activity', args=[self.exam.pk])
        self.now = timezone.now()
        for grade in (self.evaluation, self.other_evaluation):
            grade.evaluation_status = 'ai_evaluated'
            grade.evaluated_at = self.now - timedelta(minutes=5)
            grade.marks_obtained = 3
            grade.save()
        self.batch = Batch.objects.create(center=self.center, name='East Batch', code='E1')
        west = Batch.objects.create(center=self.other_student.center, name='West Batch', code='W1')
        Enrollment.objects.create(student=self.student, batch=self.batch)
        Enrollment.objects.create(student=self.other_student, batch=west)

    def activity(self, **params):
        response = self.client.get(self.url, params)
        self.assertEqual(response.status_code, 200, response.data)
        return response.data

    def task(self, ids, minutes_ago=2, **fields):
        values = {
            'exam': self.exam,
            'batch_type': 'ai',
            'status': 'completed',
            'affected_attempt_ids': ids,
            'processed_by': self.teacher,
            'completed_at': self.now - timedelta(minutes=minutes_ago),
            'started_at': self.now - timedelta(minutes=minutes_ago, seconds=12),
        }
        values.update(fields)
        return EvaluationBatch.objects.create(**values)

    def test_scope_before_totals_filters_and_all_activity_pagination(self):
        newest = self.task([self.attempt.pk], status='failed', error_message='PRIVATE TOKEN', failed_count=1)
        oldest = self.task([self.attempt.pk], minutes_ago=10, batch_type='manual')
        self.task([self.other_attempt.pk])
        self.task([self.attempt.pk, self.other_attempt.pk])
        self.task(None)
        self.task([self.attempt.pk, 999999])
        self.task([self.attempt.pk], status='in_progress')

        first = self.activity(view='all', page=1, page_size=1)
        self.assertEqual(first['counts'], {'evaluations': 1, 'tasks': 2, 'all': 3})
        self.assertEqual(first['count'], 3)
        self.assertIn('page=2', first['next'])
        self.assertIsNone(first['previous'])
        task = first['results'][0]
        self.assertEqual(task['id'], f'evaluation-batch-{newest.pk}')
        self.assertEqual(task['status'], 'failed')
        self.assertEqual(task['duration_seconds'], 12)
        self.assertEqual(task['detail'], '0 evaluated, 1 failed.')
        self.assertNotIn('PRIVATE TOKEN', str(first))
        self.assertEqual([row['attempt_id'] for row in task['affected_scripts']], [self.attempt.pk])
        second = self.activity(view='all', page=2, page_size=1)
        self.assertEqual(second['results'][0]['attempt_id'], self.attempt.pk)
        self.assertIn('page=1', second['previous'])
        third = self.activity(view='all', page=3, page_size=1)
        self.assertEqual(third['results'][0]['id'], f'evaluation-batch-{oldest.pk}')
        self.assertIsNone(third['next'])
        self.assertEqual(first['filters']['batches'], [{'id': str(self.batch.pk), 'name': 'East Batch'}])
        self.assertEqual({item['id'] for item in first['filters']['task_types']}, {'ai', 'manual'})
        response = self.client.get(reverse('get-exam-result', args=[self.attempt.pk]))
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.client.get(reverse('get-exam-result', args=[self.other_attempt.pk])).status_code, 403)

    def test_filter_search_and_validation_preserve_unfiltered_totals(self):
        self.student.first_name = 'Anita'
        self.student.save(update_fields=['first_name'])
        sheet = OMRSheet.objects.create(exam=self.exam)
        OMRSubmission.objects.create(
            omr_sheet=sheet, attempt=self.attempt, student=self.student,
            candidate_info={'roll_number': '00991'},
        )
        self.task([self.attempt.pk])
        for search in ('ANITA', '00991'):
            result = self.activity(view='evaluations', search=search, batch=str(self.batch.pk), evaluator='ai')
            self.assertEqual(result['count'], 1)
            self.assertEqual(result['results'][0]['completed_at'], self.evaluation.evaluated_at)
        filtered = self.activity(view='evaluations', evaluator='auto')
        self.assertEqual(filtered['count'], 0)
        self.assertEqual(filtered['counts'], {'evaluations': 1, 'tasks': 1, 'all': 2})
        self.assertEqual(self.activity(view='tasks', task_type='ai', search='batch')['count'], 1)
        self.assertEqual(self.activity(view='tasks', task_type='manual')['count'], 0)
        for params in (
            {'view': 'recent'}, {'page': 0}, {'page_size': 101}, {'batch': 'bad'},
            {'evaluator': 'other'}, {'task_type': 'other'},
        ):
            with self.subTest(params=params):
                self.assertEqual(self.client.get(self.url, params).status_code, 400)

    def test_shared_exam_rules_and_admin_legacy_tasks(self):
        self.task(None)
        self.task([self.other_attempt.pk])
        self.exam.visibility_scope = 'centers'
        self.exam.save(update_fields=['visibility_scope'])
        self.exam.allowed_centers.add(self.other_student.center)
        self.assertEqual(self.activity()['counts']['all'], 0)
        self.exam.allowed_centers.add(self.center)
        self.assertEqual(self.activity()['counts']['evaluations'], 1)
        self.teacher.center = None
        self.assertEqual(self.activity()['counts']['all'], 0)
        admin = User.objects.create_user(
            username='activity-admin', email='activity-admin@example.test',
            role='institute_admin', institute=self.exam.institute,
        )
        self.client.force_authenticate(admin)
        tasks = self.activity(view='tasks')
        self.assertEqual(tasks['counts'], {'evaluations': 2, 'tasks': 2, 'all': 4})
        legacy = next(row for row in tasks['results'] if 'affected_scripts' not in row)
        self.assertIsNone(legacy['scope_label'])

    def test_evaluation_requires_all_eligible_questions_and_reports_mixed_grading(self):
        second_question = Question.objects.create(
            exam=self.exam, institute=self.exam.institute, created_by=self.teacher,
            question_text='Second question', question_type='subjective',
            subject=self.question.subject, marks=4, question_number=2, question_number_in_pattern=2,
            pattern_section_id=self.question.pattern_section_id,
        )
        self.assertEqual(self.activity(view='evaluations')['count'], 0)
        second_grade = QuestionEvaluation.objects.create(
            attempt=self.attempt, question=second_question, question_number=2, max_marks=4,
            evaluation_type='manual', evaluation_status='pending',
        )
        self.assertEqual(self.activity(view='evaluations')['count'], 0)
        second_grade.evaluation_status = 'manually_evaluated'
        second_grade.evaluated_at = self.now
        second_grade.marks_obtained = 4
        second_grade.save()
        row = self.activity(view='evaluations', evaluator='mixed')['results'][0]
        self.assertEqual(row['evaluated_by'], 'mixed')
        self.assertEqual(row['marks_obtained'], 7)
        self.assertEqual(row['total_marks'], 8)
        self.assertEqual(row['completed_at'], self.now)

    def test_graded_recheck_and_reply_keep_score_and_completion_time(self):
        self.attempt.score = 3
        self.attempt.save(update_fields=['score'])
        self.client.force_authenticate(self.student)
        request_url = reverse('request-question-review', args=[self.attempt.pk, self.question.pk])
        response = self.client.post(request_url, {'review_request': 'Please recheck.'}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.client.get(self.url).status_code, 403)

        self.client.force_authenticate(self.teacher)
        row = self.activity(view='evaluations')['results'][0]
        self.assertEqual(row['review_status'], 'requested')
        self.assertEqual(self.activity(view='tasks', task_type='recheck')['count'], 0)
        review_url = reverse('get-question-evaluations', args=[self.attempt.pk])
        feedback_url = reverse('save-teacher-feedback', args=[self.evaluation.pk])
        response = self.client.post(feedback_url, {'teacher_feedback': 'Reviewed.'}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        detail = self.client.get(review_url).data[0]
        self.assertEqual(detail['id'], self.evaluation.pk)
        self.assertEqual(detail['question']['id'], self.question.pk)
        self.assertEqual(detail['review_request'], 'Please recheck.')
        self.assertEqual(detail['teacher_feedback'], 'Reviewed.')
        after = self.activity(view='evaluations')['results'][0]
        self.assertEqual(after, {**row, 'review_status': 'answered'})
        self.attempt.refresh_from_db()
        self.evaluation.refresh_from_db()
        task = self.activity(view='tasks', task_type='recheck')['results'][0]
        self.assertEqual(task['id'], f'student-recheck-{self.evaluation.pk}')
        self.assertEqual(task['status'], 'completed')
        self.assertEqual(task['completed_at'], self.evaluation.review_replied_at)
        self.assertIsNotNone(task['completed_at'])
        self.assertEqual(task['affected_scripts'][0]['attempt_id'], self.attempt.pk)
        self.assertIn(f'Question 1\n{self.question.question_text}', task['detail'])
        self.assertIn('Student answer\n80', task['detail'])
        self.assertIn('Answer key\n80', task['detail'])
        self.assertIn('Student recheck request\nPlease recheck.', task['detail'])
        self.assertIn('Teacher feedback\nReviewed.', task['detail'])
        self.assertEqual(self.attempt.score, 3)
        self.assertEqual(self.evaluation.marks_obtained, 3)

    @patch('exams.evaluation_service.genai.GenerativeModel')
    def test_batch_execution_records_viewable_attempt_scope(self, ai):
        self.evaluation.evaluation_status = 'pending'
        self.evaluation.save(update_fields=['evaluation_status'])
        ai.return_value.generate_content.side_effect = RuntimeError('PRIVATE TOKEN')
        with self.settings(GEMINI_API_KEY='test-only'):
            response = self.client.post(reverse('batch-ai-evaluate', args=[self.exam.pk]))
        self.assertEqual(response.status_code, 200, response.data)
        batch = EvaluationBatch.objects.get(pk=response.data['batch_id'])
        self.assertEqual(batch.affected_attempt_ids, [self.attempt.pk])
        activity = self.activity(view='tasks')
        self.assertEqual(activity['counts']['evaluations'], 0)
        self.assertEqual(activity['results'][0]['status'], 'failed')
        self.assertNotIn('PRIVATE TOKEN', str(activity))
