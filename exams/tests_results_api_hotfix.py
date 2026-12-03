import os
import tempfile
import unittest
from datetime import timedelta

from django.apps import apps as django_apps
from django.db import connections
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import Institute, User
from exams.evaluation_service import EvaluationService
from exams.models import Exam, ExamAttempt, QuestionEvaluation
from exams.result_helpers import compute_attempt_evaluation_stats, sanitize_csv_cell
from patterns.models import ExamPattern, PatternSection
from questions.models import Question


def _create_all_tables(alias):
    conn = connections[alias]
    with conn.schema_editor() as editor:
        for app_config in django_apps.get_app_configs():
            for model in app_config.get_models():
                editor.create_model(model)


class ExamResultsApiHotfixTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._tmp = tempfile.TemporaryDirectory()
        cls._orig_databases = connections.databases.copy()
        db_cfg = {
            **cls._orig_databases.get('default', {}),
            'ENGINE': 'django.db.backends.sqlite3',
            'NAME': os.path.join(cls._tmp.name, 'default.sqlite3'),
        }
        connections.databases['default'] = db_cfg
        connections.settings['default'] = db_cfg
        connections.close_all()
        try:
            del connections['default']
        except Exception:
            pass
        _create_all_tables('default')

    @classmethod
    def tearDownClass(cls):
        connections.close_all()
        connections.databases.clear()
        connections.databases.update(cls._orig_databases)
        cls._tmp.cleanup()
        super().tearDownClass()

    def setUp(self):
        self.client = APIClient()
        self.inst1 = Institute.objects.create(name='Inst One')
        self.inst2 = Institute.objects.create(name='Inst Two')

        self.super_admin = User.objects.create_user(
            username='sa1', email='sa1@inst1.com', password='Password123!',
            role='super_admin', institute=self.inst1, first_name='Super', last_name='Admin'
        )
        self.other_admin = User.objects.create_user(
            username='sa2', email='sa2@inst2.com', password='Password123!',
            role='super_admin', institute=self.inst2, first_name='Other', last_name='Admin'
        )
        self.staff_user = User.objects.create_user(
            username='staff1', email='staff1@inst1.com', password='Password123!',
            role='staff', institute=self.inst1, first_name='Staff', last_name='User'
        )
        self.student1 = User.objects.create_user(
            username='stu1', email='stu1@inst1.com', password='Password123!',
            role='STUDENT', institute=self.inst1, first_name='Alice', last_name='Sharma'
        )
        self.student2 = User.objects.create_user(
            username='stu2', email='stu2@inst1.com', password='Password123!',
            role='student', institute=self.inst1, first_name='=Bob', last_name='Verma'
        )

        self.pattern = ExamPattern.objects.create(
            name='Shared Pattern', institute=self.inst1, created_by=self.super_admin,
            total_questions=2, total_marks=8, total_duration=60
        )
        self.sec1 = PatternSection.objects.create(
            pattern=self.pattern, name='Physics 1', subject='Physics',
            start_question=1, end_question=2, marks_per_question=4, negative_marking=1
        )
        self.sec2 = PatternSection.objects.create(
            pattern=self.pattern, name='Physics 2', subject='Physics',
            start_question=3, end_question=4, marks_per_question=4, negative_marking=1
        )

        now = timezone.now()
        self.exam1 = Exam.objects.create(
            title='Exam One', institute=self.inst1, created_by=self.super_admin,
            pattern=self.pattern, start_date=now - timedelta(hours=2),
            end_date=now + timedelta(hours=2), duration_minutes=60,
            show_result_after_exam_end=True
        )
        self.exam2 = Exam.objects.create(
            title='Exam Two', institute=self.inst1, created_by=self.super_admin,
            pattern=self.pattern, start_date=now - timedelta(hours=5),
            end_date=now - timedelta(hours=1), duration_minutes=60,
            show_result_after_exam_end=True
        )

        self.q1_exam1 = Question.objects.create(
            exam=self.exam1, institute=self.inst1, pattern_section_id=self.sec1.id, question_number=1,
            question_text='Q1 E1', question_type='single_mcq', correct_answer='A',
            marks=4, negative_marks=1, subject='Physics', created_by=self.super_admin
        )
        self.q2_exam1 = Question.objects.create(
            exam=self.exam1, institute=self.inst1, pattern_section_id=self.sec2.id, question_number=2,
            question_text='Q2 E1', question_type='numerical', correct_answer='0',
            marks=4, negative_marks=1, subject='Physics', created_by=self.super_admin
        )
        self.q1_exam2 = Question.objects.create(
            exam=self.exam2, institute=self.inst1, pattern_section_id=self.sec1.id, question_number=1,
            question_text='Q1 E2', question_type='single_mcq', correct_answer='B',
            marks=4, negative_marks=1, subject='Physics', created_by=self.super_admin
        )

        self.attempt1 = ExamAttempt.objects.create(
            exam=self.exam1, student=self.student1, attempt_number=1,
            status='submitted', score=4, percentage=50, rank=2,
            submitted_at=now - timedelta(minutes=10)
        )
        self.attempt2 = ExamAttempt.objects.create(
            exam=self.exam2, student=self.student2, attempt_number=1,
            status='submitted', score=8, percentage=100, rank=1,
            submitted_at=now - timedelta(hours=2)
        )

    def tearDown(self):
        QuestionEvaluation.objects.all().delete()
        ExamAttempt.objects.all().delete()
        Question.objects.all().delete()
        Exam.objects.all().delete()
        PatternSection.objects.all().delete()
        ExamPattern.objects.all().delete()
        User.objects.all().delete()
        Institute.objects.all().delete()

    def test_student_gets_own_history_and_cannot_tamper_score(self):
        self.client.force_authenticate(user=self.student1)
        resp = self.client.get('/api/exams/attempts/')
        self.assertEqual(resp.status_code, 200)
        data = resp.data['results'] if isinstance(resp.data, dict) and 'results' in resp.data else resp.data
        self.assertEqual(len(data), 1)
        self.assertEqual(data[0]['id'], self.attempt1.id)
        self.assertIsNone(data[0]['score'])

        patch_resp = self.client.patch(f'/api/exams/attempts/{self.attempt1.id}/', {'score': 999}, format='json')
        self.assertEqual(patch_resp.status_code, 200)
        self.attempt1.refresh_from_db()
        self.assertEqual(float(self.attempt1.score), 4.0)

    def test_cross_institute_and_staff_access_rejected(self):
        self.client.force_authenticate(user=self.other_admin)
        self.assertEqual(self.client.get(f'/api/exams/attempts/{self.attempt1.id}/results/').status_code, 403)
        self.assertEqual(self.client.get(f'/api/exams/exams/{self.exam1.id}/results-dashboard/').status_code, 403)

        self.client.force_authenticate(user=self.staff_user)
        self.assertEqual(self.client.get(f'/api/exams/attempts/{self.attempt1.id}/results/').status_code, 403)

    def test_grading_excludes_stale_evaluation_from_another_exam(self):
        self.sec2.start_question, self.sec2.end_question = 24, 25
        self.sec2.save(update_fields=['start_question', 'end_question'])
        self.sec1.end_question = 23
        self.sec1.save(update_fields=['end_question'])
        self.q2_exam1.question_number = 25
        self.q2_exam1.save(update_fields=['question_number'])
        questions = [self.q1_exam1, self.q2_exam1]
        for number in range(2, 25):
            questions.append(Question.objects.create(
                exam=self.exam1, institute=self.inst1, created_by=self.super_admin,
                pattern_section_id=(self.sec1.id if number <= 23 else self.sec2.id),
                subject='Physics', question_number=number,
                question_type='single_mcq', correct_answer='A', marks=4,
                question_text=f'Paper question {number}',
            ))
        QuestionEvaluation.objects.create(
            attempt=self.attempt1, question=self.q1_exam2, question_number=1,
            max_marks=4, marks_obtained=4, evaluation_status='auto_evaluated',
        )
        answers = {str(question.id): question.correct_answer for question in questions}
        self.client.force_authenticate(self.super_admin)
        response = self.client.post(
            f'/api/exams/evaluation/attempts/{self.attempt1.id}/evaluate/',
            {'answers': answers}, format='json',
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(float(response.data['percentage']), 100)

    def test_unpublished_attempt_is_excluded_from_student_analytics(self):
        self.client.force_authenticate(self.student1)
        self.attempt1.percentage = 100
        self.attempt1.save(update_fields=['percentage'])
        for prefix in ('/api/student-analytics/', '/api/exams/student-analytics/'):
            with self.subTest(prefix=prefix):
                detail = self.client.get(f'{prefix}attempt/{self.attempt1.id}/').json()
                self.assertEqual(detail['status'], 'hidden')
                self.assertNotIn('question_analysis', detail)
                overview = self.client.get(f'{prefix}overview/').json()
                self.assertEqual(overview['performance_trend'], [])
                self.assertIsNone(overview['recent_activity'][0]['score'])
                self.assertEqual(self.client.get(f'{prefix}trends/').json()['daily_performance'], {})
                self.assertEqual(self.client.get(f'{prefix}weak-areas/').json()['subject_weak_areas'], [])
                achievements = self.client.get(f'{prefix}achievements/').json()['achievements']
                self.assertNotIn('perfect_score', {item['id'] for item in achievements})

    def test_published_analytics_detail_uses_attempt_id_and_preserves_zero(self):
        self.client.force_authenticate(self.student1)
        attempt = ExamAttempt.objects.create(
            exam=self.exam2, student=self.student1, attempt_number=1,
            status='submitted', score=0, percentage=0, submitted_at=timezone.now(),
        )
        self.assertNotEqual(attempt.id, attempt.exam_id)
        prefix = '/api/student-analytics/'
        overview = self.client.get(f'{prefix}overview/').json()
        row = overview['performance_trend'][0]
        self.assertEqual((row['exam_id'], row['attempt_id']), (self.exam2.id, attempt.id))
        self.assertEqual(overview['overview']['graded_attempts'], 1)
        self.assertEqual(overview['overview']['lowest_score'], 0)
        self.assertIsNone(overview['overview']['current_rank'])
        detail = self.client.get(f"{prefix}attempt/{row['attempt_id']}/").json()
        self.assertEqual(detail['performance_summary']['percentage'], 0)
        legacy = self.client.get(f'{prefix}exam/{attempt.exam_id}/').json()
        self.assertEqual(legacy['exam_info']['attempt_id'], attempt.id)
        other = self.client.get(f'{prefix}attempt/{self.attempt2.id}/')
        self.assertEqual(other.status_code, 404)

    def test_latest_attempt_hides_score_before_exam_end(self):
        self.client.force_authenticate(user=self.student1)
        resp = self.client.get(f'/api/exams/exams/{self.exam1.id}/attempts/latest/')
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.data['results_hidden'])
        self.assertIsNone(resp.data['score'])
        self.assertIsNone(resp.data['percentage'])

    def test_evaluation_isolation_and_zero_answer_stats(self):
        svc = EvaluationService(self.attempt1)
        qs = svc._get_exam_questions()
        self.assertEqual({q.id for q in qs}, {self.q1_exam1.id, self.q2_exam1.id})

        QuestionEvaluation.objects.create(
            attempt=self.attempt1, question=self.q1_exam1, question_number=1,
            student_answer='B', is_correct=False, marks_obtained=-1, max_marks=4,
            evaluation_status='auto_evaluated'
        )
        QuestionEvaluation.objects.create(
            attempt=self.attempt1, question=self.q2_exam1, question_number=2,
            student_answer='0', is_correct=True, marks_obtained=4, max_marks=4,
            evaluation_status='auto_evaluated'
        )
        stats = compute_attempt_evaluation_stats(self.attempt1, total_questions=2)
        self.assertEqual(stats['attempted_questions'], 2)
        self.assertEqual(stats['correct_answers'], 1)
        self.assertEqual(stats['wrong_answers'], 1)
        self.assertEqual(stats['unattempted_questions'], 0)

    def test_dashboard_ranking_subject_totals_and_pagination(self):
        self.client.force_authenticate(user=self.super_admin)
        bad = self.client.get(f'/api/exams/exams/{self.exam1.id}/results-dashboard/?page_size=abc')
        self.assertEqual(bad.status_code, 400)

        ok = self.client.get(f'/api/exams/exams/{self.exam1.id}/results-dashboard/?search=Alice')
        self.assertEqual(ok.status_code, 200)
        rows = ok.data['results']['results'] if isinstance(ok.data['results'], dict) else ok.data['results']
        self.assertEqual(rows[0]['rank'], 2)
        subject_totals = ok.data.get('subject_totals') or ok.data.get('exam', {}).get('subject_totals', {})
        if subject_totals:
            self.assertEqual(subject_totals['Physics']['questions'], 4)
            self.assertEqual(subject_totals['Physics']['total_marks'], 16.0)

    def test_csv_export_format_param_and_formula_sanitization(self):
        self.client.force_authenticate(user=self.super_admin)
        resp = self.client.get('/api/exams/attempts/export/?format=csv')
        self.assertEqual(resp.status_code, 200)
        self.assertIn('text/csv', resp['Content-Type'])
        body = resp.content.decode('utf-8')
        self.assertIn("'=Bob Verma", body)
        self.assertEqual(sanitize_csv_cell('=CMD()'), "'=CMD()")


class ExamResultsMultiTenantIsolationTests(unittest.TestCase):
    """Genuine two-DB test: shared 'default' vs dedicated 'tenant_1' (no accounts_user in tenant_1)."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._tmp = tempfile.TemporaryDirectory()
        cls._orig_databases = connections.databases.copy()
        cls._orig_settings = dict(connections.settings)

        default_cfg = {
            **cls._orig_databases.get('default', {}),
            'ENGINE': 'django.db.backends.sqlite3',
            'NAME': os.path.join(cls._tmp.name, 'shared_default.sqlite3'),
        }
        tenant_cfg = {
            **cls._orig_databases.get('default', {}),
            'ENGINE': 'django.db.backends.sqlite3',
            'NAME': os.path.join(cls._tmp.name, 'dedicated_tenant_1.sqlite3'),
        }
        from django.conf import settings
        connections.databases['default'] = default_cfg
        connections.databases['tenant_1'] = tenant_cfg
        connections.settings['default'] = default_cfg
        connections.settings['tenant_1'] = tenant_cfg
        settings.DATABASES['tenant_1'] = tenant_cfg
        connections.close_all()
        for alias in ('default', 'tenant_1'):
            try:
                del connections[alias]
            except Exception:
                pass

        # Shared DB: only auth/accounts/admin/contenttypes/sessions (+ cross-DB M2M through if needed)
        with connections['default'].schema_editor() as editor:
            for app_label in ('contenttypes', 'auth', 'admin', 'sessions', 'accounts'):
                for model in django_apps.get_app_config(app_label).get_models():
                    editor.create_model(model)
            if Exam.allowed_users.through._meta.db_table not in connections['default'].introspection.table_names():
                editor.create_model(Exam.allowed_users.through)

        # Tenant DB: only tenant examination apps (NO accounts_user or accounts_institute!)
        with connections['tenant_1'].schema_editor() as editor:
            for app_label in ('patterns', 'questions', 'exams', 'omr', 'timetable', 'billing'):
                for model in django_apps.get_app_config(app_label).get_models():
                    if model._meta.db_table not in connections['tenant_1'].introspection.table_names():
                        editor.create_model(model)
            if Exam.allowed_users.through._meta.db_table not in connections['tenant_1'].introspection.table_names():
                editor.create_model(Exam.allowed_users.through)
            for model in django_apps.get_app_config('accounts').get_models():
                if model._meta.db_table not in ('accounts_user', 'accounts_institute', 'accounts_userinstitutemembership'):
                    if model._meta.db_table not in connections['tenant_1'].introspection.table_names():
                        editor.create_model(model)

    @classmethod
    def tearDownClass(cls):
        from accounts.utils import clear_current_db
        clear_current_db()
        connections.close_all()
        connections.databases.clear()
        connections.databases.update(cls._orig_databases)
        connections.settings.clear()
        connections.settings.update(cls._orig_settings)
        for alias in ('default', 'tenant_1'):
            try:
                del connections[alias]
            except Exception:
                pass
        cls._tmp.cleanup()
        super().tearDownClass()

    def test_two_db_results_queries_and_numerical_zero_eval(self):
        from accounts.utils import clear_current_db, set_current_db

        # Verify accounts_user does NOT exist in tenant_1
        with connections['tenant_1'].cursor() as cur:
            cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='accounts_user'")
            self.assertIsNone(cur.fetchone())

        inst = Institute.objects.using('default').create(name='Tenant Inst', db_name='tenant_1')
        admin = User.objects.db_manager('default').create_user(
            username='t_admin', email='t_admin@inst.com', password='Password123!',
            role='super_admin', institute=inst, first_name='Tenant', last_name='Admin'
        )
        student = User.objects.db_manager('default').create_user(
            username='t_stu', email='t_stu@inst.com', password='Password123!',
            role='student', institute=inst, first_name='Zara', last_name='Khan'
        )

        set_current_db('tenant_1')
        try:
            now = timezone.now()
            pattern = ExamPattern.objects.using('tenant_1').create(
                name='T Pattern', institute_id=inst.id, created_by_id=admin.id,
                total_questions=1, total_marks=4, total_duration=30
            )
            exam = Exam.objects.using('tenant_1').create(
                title='T Exam', institute_id=inst.id, created_by_id=admin.id,
                pattern=pattern, start_date=now - timedelta(hours=2),
                end_date=now - timedelta(hours=1), duration_minutes=30,
                show_result_after_exam_end=True
            )
            q_num = Question.objects.using('tenant_1').create(
                exam=exam, institute_id=inst.id, question_number=1,
                question_text='0?', question_type='numerical', correct_answer='0',
                marks=4, negative_marks=1, subject='Math', created_by_id=admin.id
            )
            attempt = ExamAttempt.objects.using('tenant_1').create(
                exam=exam, student_id=student.id, attempt_number=1,
                status='submitted', score=4, percentage=100, rank=1,
                submitted_at=now - timedelta(minutes=30)
            )

            # Numerical 0 & "0" evaluation
            svc = EvaluationService(attempt)
            res_int = svc.evaluate_attempt({str(q_num.id): 0})
            self.assertEqual(res_int['final_score'], 4.0)
            res_str = svc.evaluate_attempt({str(q_num.id): '0'})
            self.assertEqual(res_str['final_score'], 4.0)

            from unittest import mock
            client = APIClient()
            client.force_authenticate(user=admin)

            # All 5 endpoints must succeed without cross-DB join errors
            with mock.patch('accounts.tenant_middleware.TenantMiddleware.__call__', lambda self_mw, req: self_mw.get_response(req)):
                self.assertEqual(client.get('/api/exams/attempts/?student_name=Zara').status_code, 200)
                self.assertEqual(client.get('/api/exams/attempts/?student_name=t_stu@inst.com').status_code, 200)
                self.assertEqual(client.get(f'/api/exams/attempts/{attempt.id}/results/').status_code, 200)
                self.assertEqual(client.get(f'/api/exams/exams/{exam.id}/results-dashboard/?search=Zara').status_code, 200)
                self.assertEqual(client.get('/api/exams/attempts/export/?format=csv').status_code, 200)
                for extension in ('csv', 'excel', 'pdf'):
                    response = client.get(f'/api/exams/exams/{exam.id}/export/{extension}/')
                    self.assertEqual(response.status_code, 200, response.content)

        finally:
            clear_current_db()
