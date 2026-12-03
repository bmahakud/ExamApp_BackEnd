from datetime import timedelta

from django.contrib.auth import get_user_model
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APITestCase

from accounts.models import Institute
from exams.models import Exam, ExamAttempt, ExamResult
from patterns.models import ExamPattern, PatternSection
from questions.models import Question


class TimedSubmissionTests(APITestCase):
    def make_fixture(self):
        institute = Institute.objects.create(name="Timed Submission Test Institute")
        users = get_user_model().objects
        student = users.create_user(
            username="timed-student", email="timed-student@example.test",
            institute=institute, role="student",
        )
        author = users.create_user(
            username="timed-teacher", email="timed-teacher@example.test",
            institute=institute, role="teacher",
        )
        pattern = ExamPattern.objects.create(
            name="Timed Numerical Pattern", institute=institute, created_by=author,
            total_questions=2, total_duration=1, total_marks=8,
        )
        # PatternSection.clean() requires end_question > start_question.
        section = PatternSection.objects.create(
            pattern=pattern, name="Physics", subject="Physics",
            question_type="numerical", start_question=1, end_question=2,
            marks_per_question=4, negative_marking=0,
        )
        now = timezone.now()
        exam = Exam.objects.create(
            title="Timed Numerical Exam", institute=institute, pattern=pattern,
            created_by=author, status="active", duration_minutes=1,
            start_date=now - timedelta(minutes=5),
            end_date=now + timedelta(minutes=5),
            show_result_after_exam_end=False,
        )
        question = Question.objects.create(
            exam=exam, institute=institute, created_by=author,
            subject="Physics", question_type="numerical",
            question_text="What is 20 times 4?", correct_answer="80",
            marks=4, negative_marks=0, pattern_section_id=section.pk,
            pattern_section_name=section.name, question_number=1,
            question_number_in_pattern=1,
        )
        attempt = ExamAttempt.objects.create(
            exam=exam, student=student, status="in_progress", started_at=now,
        )
        return student, attempt, question

    def setUp(self):
        self.student, self.attempt, self.question = self.make_fixture()
        self.client.force_authenticate(user=self.student)
        self.attempt_url = reverse("exam-attempt-detail", args=[self.attempt.pk])
        self.submit_url = reverse("submit-exam")
        self.question_key = str(self.question.pk)

    def answers(self, value):
        return {
            self.question_key: {
                "question_id": self.question.pk,
                "answer": value,
                "is_flagged": False,
                "time_spent": 5,
            }
        }

    def autosave_initial_answer(self):
        response = self.client.post(
            reverse("auto-save-answers", args=[self.attempt.pk]),
            {"answers": self.answers("4")},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.attempt.refresh_from_db()
        self.assertEqual(self.attempt.answers[self.question_key]["answer"], "4")

    def submit_latest_answer(self):
        return self.client.post(
            self.submit_url,
            {"attempt_id": self.attempt.pk, "answers": self.answers("80")},
            format="json",
        )

    def assert_saved_and_visible(self, expected):
        self.attempt.refresh_from_db()
        result = ExamResult.objects.get(attempt=self.attempt)
        self.assertEqual(self.attempt.answers[self.question_key]["answer"], expected)
        self.assertEqual(result.answers[self.question_key]["answer"], expected)

        response = self.client.get(reverse("get-exam-result", args=[self.attempt.pk]))
        self.assertEqual(response.status_code, 200, response.data)
        matching = [
            item for item in response.data["detailed_answers"].values()
            if item["question_id"] == self.question.pk
        ]
        self.assertEqual(len(matching), 1, response.data)
        self.assertEqual(matching[0]["user_answer"], expected)
        return matching[0]

    def test_final_submission_persists_latest_answer(self):
        self.autosave_initial_answer()
        response = self.submit_latest_answer()
        self.assertEqual(response.status_code, 200, response.data)
        detail = self.assert_saved_and_visible("80")
        self.assertTrue(detail["is_correct"])
        self.assertEqual(detail["marks_obtained"], 4)
        self.assertEqual(detail["max_marks"], 4)

    def test_server_auto_submit_first_keeps_only_last_autosaved_answer(self):
        self.autosave_initial_answer()
        ExamAttempt.objects.filter(pk=self.attempt.pk).update(
            started_at=timezone.now() - timedelta(minutes=2)
        )

        response = self.client.get(self.attempt_url)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["status"], "auto_submitted")
        self.assertEqual(
            response.data["message"],
            "The allotted time for this test has ended. Please contact the administrator.",
        )

        response = self.submit_latest_answer()
        self.assertEqual(response.status_code, 400, response.data)
        self.assertEqual(response.data["code"], "exam_time_expired")
        detail = self.assert_saved_and_visible("4")
        self.assertFalse(detail["is_correct"])
        self.assertEqual(detail["marks_obtained"], 0)
