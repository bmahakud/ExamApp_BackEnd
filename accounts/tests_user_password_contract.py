"""Integration tests for optional/manual password contract across user creation endpoints."""
import os
import tempfile
import unittest
from unittest import mock

from django.apps import apps as django_apps
from django.db import connections
from rest_framework.test import APIClient

from accounts.models import Center, Institute, User, UserInstituteMembership
from accounts.utils import clear_current_db, set_current_db


class UserPasswordCreationContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._tmpdir = tempfile.TemporaryDirectory()
        cls._orig_databases = {k: v.copy() for k, v in connections.databases.items()}
        alias = 'default'
        if hasattr(connections._connections, alias):
            getattr(connections._connections, alias).close()
            delattr(connections._connections, alias)
        connections.databases[alias] = {
            'ENGINE': 'django.db.backends.sqlite3',
            'NAME': os.path.join(cls._tmpdir.name, 'default.sqlite3'),
            'ATOMIC_REQUESTS': False,
            'AUTOCOMMIT': True,
            'CONN_MAX_AGE': 0,
            'CONN_HEALTH_CHECKS': False,
            'OPTIONS': {},
            'TIME_ZONE': None,
            'USER': '',
            'PASSWORD': '',
            'HOST': '',
            'PORT': '',
            'TEST': {'NAME': None},
        }
        with connections[alias].schema_editor() as editor:
            for model in django_apps.get_models():
                editor.create_model(model)

    @classmethod
    def tearDownClass(cls):
        alias = 'default'
        if hasattr(connections._connections, alias):
            getattr(connections._connections, alias).close()
            delattr(connections._connections, alias)
        connections.databases.clear()
        connections.databases.update(cls._orig_databases)
        cls._tmpdir.cleanup()
        super().tearDownClass()

    def setUp(self):
        self.tearDown()
        set_current_db('default')
        self.inst = Institute.objects.create(name='Contract Inst', contact_email='c@example.com')
        self.center = Center.objects.create(name='Main Center', institute=self.inst)
        self.super_admin = User.objects.create_user(
            username='sa1', email='sa1@example.com', password='SuperPassword@123',
            role='super_admin', institute=self.inst,
        )
        self.student_caller = User.objects.create_user(
            username='stu_caller', email='sc@example.com', password='SuperPassword@123',
            role='student', institute=self.inst,
        )
        self.client = APIClient()
        self.client.force_authenticate(user=self.super_admin)

    def tearDown(self):
        clear_current_db()
        UserInstituteMembership.objects.all().delete()
        Center.objects.all().delete()
        User.objects.all().delete()
        Institute.objects.all().delete()

    def test_manual_password_on_auth_users_preserves_exact_password_and_allows_login(self):
        manual_pw = ' ExactManual@2026 '
        with mock.patch('accounts.utils.generate_secure_password') as gen_mock, \
             mock.patch('accounts.serializers.send_credentials_email') as mail_mock:
            r = self.client.post('/api/auth/users/', {
                'email': 'manualstu@example.com',
                'first_name': 'Asha',
                'last_name': 'Rao',
                'role': 'student',
                'phone_number': '9876543210',
                'center_id': str(self.center.id),
                'password': manual_pw,
                'password_confirm': manual_pw,
            }, format='json', HTTP_HOST='localhost')

        self.assertEqual(r.status_code, 201, r.json())
        data = r.json()
        self.assertFalse(data['password_generated'])
        self.assertNotIn('password', data)
        gen_mock.assert_not_called()
        mail_mock.assert_not_called()

        u = User.objects.get(id=data['user_id'])
        self.assertTrue(u.check_password(manual_pw))
        self.assertEqual(str(u.center_id), str(self.center.id))
        self.assertTrue(UserInstituteMembership.objects.filter(user=u, institute=self.inst).exists())

        login_r = APIClient().post('/api/auth/login/', {
            'email': 'manualstu@example.com', 'password': manual_pw,
        }, format='json', HTTP_HOST='localhost')
        self.assertEqual(login_r.status_code, 200)

    def test_omitted_password_on_auth_users_generates_unique_credential_and_allows_login(self):
        with mock.patch('accounts.serializers.send_credentials_email') as mail_mock:
            r = self.client.post('/api/auth/users/', {
                'email': 'autostu@example.com',
                'first_name': 'Auto',
                'last_name': 'User',
                'role': 'student',
            }, format='json', HTTP_HOST='localhost')

        self.assertEqual(r.status_code, 201, r.json())
        data = r.json()
        self.assertTrue(data['password_generated'])
        self.assertIn('password', data)
        mail_mock.assert_called_once()

        u = User.objects.get(id=data['user_id'])
        self.assertTrue(u.check_password(data['password']))
        login_r = APIClient().post('/api/auth/login/', {
            'username': data['username'], 'password': data['password'],
        }, format='json', HTTP_HOST='localhost')
        self.assertEqual(login_r.status_code, 200)

    def test_timetable_teacher_and_staff_manual_and_generated_passwords(self):
        manual_pw = 'TeachPass@991'
        with mock.patch('accounts.utils.generate_secure_password') as gen_mock:
            rt = self.client.post('/api/timetable/superadmin/teachers/create/', {
                'center_id': str(self.center.id),
                'name': 'Vikram Sen',
                'email': 'vikram@example.com',
                'password': manual_pw,
                'password_confirm': manual_pw,
            }, format='json', HTTP_HOST='localhost')
        self.assertEqual(rt.status_code, 201, rt.json())
        self.assertFalse(rt.json()['password_generated'])
        self.assertNotIn('password', rt.json())
        gen_mock.assert_not_called()
        self.assertTrue(User.objects.get(id=rt.json()['user_id']).check_password(manual_pw))

        rs = self.client.post('/api/timetable/superadmin/staff/create/', {
            'center_id': str(self.center.id),
            'name': 'Meera Nair',
            'email': 'meera@example.com',
        }, format='json', HTTP_HOST='localhost')
        self.assertEqual(rs.status_code, 201, rs.json())
        self.assertTrue(rs.json()['password_generated'])
        self.assertIn('password', rs.json())
        self.assertTrue(User.objects.get(id=rs.json()['user_id']).check_password(rs.json()['password']))

    def test_invalid_password_payloads_return_400_without_generation(self):
        bad_payloads = [
            {'password': 'Valid@123', 'password_confirm': 'Other@123'},
            {'password_confirm': 'Valid@123'},
            {'password': '   ', 'password_confirm': '   '},
            {'password': 12345678, 'password_confirm': 12345678},
            {'password': '123', 'password_confirm': '123'},
        ]
        for idx, extra in enumerate(bad_payloads):
            payload = {'email': f'bad{idx}@example.com', 'first_name': 'Bad', 'role': 'student', **extra}
            with mock.patch('accounts.utils.generate_secure_password') as gen_mock:
                r = self.client.post('/api/auth/users/', payload, format='json', HTTP_HOST='localhost')
            self.assertEqual(r.status_code, 400, f'Expected 400 for {extra}, got {r.status_code}: {r.json()}')
            gen_mock.assert_not_called()

    def test_unauthorized_creation_and_public_register_require_password(self):
        self.client.force_authenticate(user=self.student_caller)
        r = self.client.post('/api/auth/users/', {
            'email': 'unauth@example.com', 'role': 'admin',
        }, format='json', HTTP_HOST='localhost')
        self.assertEqual(r.status_code, 403)

        reg = APIClient().post('/api/auth/register/', {
            'email': 'pub@example.com', 'first_name': 'Pub', 'last_name': 'User',
        }, format='json', HTTP_HOST='localhost')
        self.assertEqual(reg.status_code, 400)

    def test_center_admin_creation_parity_and_functional_permissions(self):
        other_inst = Institute.objects.create(name='Other Inst', contact_email='o@example.com')
        other_center = Center.objects.create(name='Other Center', institute=other_inst)

        # Cross-institute center admin creation rejected
        r_cross = self.client.post('/api/timetable/superadmin/admins/create/', {
            'name': 'Cross Admin', 'email': 'cross@example.com', 'center_id': str(other_center.id),
        }, format='json', HTTP_HOST='localhost')
        self.assertEqual(r_cross.status_code, 403)

        # Manual password via specialized Center Admin endpoint
        manual_pw = 'CenterAdm@2026'
        r1 = self.client.post('/api/timetable/superadmin/admins/create/', {
            'name': 'Center One Admin', 'email': 'ca_manual@example.com',
            'center_id': str(self.center.id), 'password': manual_pw, 'password_confirm': manual_pw,
        }, format='json', HTTP_HOST='localhost')
        self.assertEqual(r1.status_code, 201, r1.json())
        self.assertFalse(r1.json()['password_generated'])
        self.assertNotIn('password', r1.json())
        u1 = User.objects.get(id=r1.json()['user_id'])
        self.assertTrue(UserInstituteMembership.objects.filter(user=u1, institute=self.inst).exists())
        self.assertTrue(self.center.admins.filter(id=u1.id).exists())

        # Generated password via specialized Center Admin endpoint + login + operational checks
        r2 = self.client.post('/api/timetable/superadmin/admins/create/', {
            'name': 'Center Auto Admin', 'email': 'ca_auto@example.com',
            'center_id': str(self.center.id),
        }, format='json', HTTP_HOST='localhost')
        self.assertEqual(r2.status_code, 201, r2.json())
        self.assertTrue(r2.json()['password_generated'])
        u2 = User.objects.get(id=r2.json()['user_id'])
        self.assertTrue(UserInstituteMembership.objects.filter(user=u2, institute=self.inst).exists())
        self.assertTrue(self.center.admins.filter(id=u2.id).exists())

        login_r = APIClient().post('/api/auth/login/', {
            'username': r2.json()['username'], 'password': r2.json()['password'],
        }, format='json', HTTP_HOST='localhost')
        self.assertEqual(login_r.status_code, 200)

        # Center Admin can list users in their center & create a teacher in their center, but not in other_inst
        ca_client = APIClient()
        ca_client.force_authenticate(user=u1)
        self.assertEqual(ca_client.get('/api/auth/users/', HTTP_HOST='localhost').status_code, 200)
        rt = ca_client.post('/api/timetable/admin/teachers/create/', {
            'name': 'Center Teacher', 'email': 'ct@example.com',
        }, format='json', HTTP_HOST='localhost')
        self.assertEqual(rt.status_code, 201, rt.json())

        # Generic /api/auth/users/ with role=admin + center_id also sets both membership and center.admins
        r3 = self.client.post('/api/auth/users/', {
            'email': 'ca_generic@example.com', 'first_name': 'Gen', 'last_name': 'Admin',
            'role': 'admin', 'center_id': str(self.center.id),
        }, format='json', HTTP_HOST='localhost')
        self.assertEqual(r3.status_code, 201, r3.json())
        u3 = User.objects.get(id=r3.json()['user_id'])
        self.assertTrue(UserInstituteMembership.objects.filter(user=u3, institute=self.inst).exists())
        self.assertTrue(self.center.admins.filter(id=u3.id).exists())

    def test_cross_db_failure_leaves_no_orphans_or_premature_emails(self):
        # 1. Shared membership failure rolls back User and does not touch center.admins or send email
        with mock.patch('django.db.models.query.QuerySet.get_or_create', side_effect=RuntimeError('membership fail')), \
             mock.patch('accounts.timetable_views.send_credentials_email') as mail_mock:
            r = self.client.post('/api/timetable/superadmin/admins/create/', {
                'name': 'Fail Mem', 'email': 'failmem@example.com', 'center_id': str(self.center.id),
            }, format='json', HTTP_HOST='localhost')
        self.assertEqual(r.status_code, 400)
        self.assertFalse(User.objects.filter(email='failmem@example.com').exists())
        self.assertEqual(self.center.admins.count(), 0)
        mail_mock.assert_not_called()

        # 2. Tenant center.admins failure rolls back User + UserInstituteMembership and does not send email
        with mock.patch('django.db.models.query.QuerySet.bulk_create', side_effect=RuntimeError('tenant fail')), \
             mock.patch('accounts.timetable_views.send_credentials_email') as mail_mock:
            r2 = self.client.post('/api/timetable/superadmin/admins/create/', {
                'name': 'Fail Tenant', 'email': 'failten@example.com', 'center_id': str(self.center.id),
            }, format='json', HTTP_HOST='localhost')
        self.assertEqual(r2.status_code, 400)
        self.assertFalse(User.objects.filter(email='failten@example.com').exists())
        self.assertFalse(UserInstituteMembership.objects.filter(user__email='failten@example.com').exists())
        mail_mock.assert_not_called()

        # 3. Generic /api/auth/users/ rejects center from another institute
        other_inst = Institute.objects.create(name='Other Inst 2', contact_email='o2@example.com')
        other_center = Center.objects.create(name='Other Center 2', institute=other_inst)
        r3 = self.client.post('/api/auth/users/', {
            'email': 'cross_generic@example.com', 'role': 'admin', 'center_id': str(other_center.id),
        }, format='json', HTTP_HOST='localhost')
        self.assertEqual(r3.status_code, 400)
        self.assertFalse(User.objects.filter(email='cross_generic@example.com').exists())
