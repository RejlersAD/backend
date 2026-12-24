"""Deleting an unwanted enquiry: who may do it, what goes with it and what is recorded."""
import tempfile
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import include, path
from rest_framework.test import APIClient

from apps.core.models import Enquiry, EnquiryAttachment, EnquiryMessage
from apps.rbac.models import AuditLog, Permission, RolePermission
from apps.rbac.route_guard import secure_module_endpoints
from apps.sales.tests.access_fixtures import grant_sales_actions

urlpatterns = [path('api/v1/enquiry/', include('apps.core.urls_enquiry'))]
secure_module_endpoints(urlpatterns)  # The same action guard as config/urls.py.


@override_settings(ROOT_URLCONF=__name__)
class EnquiryDeletionTests(TestCase):
    def setUp(self):
        media = tempfile.TemporaryDirectory()
        self.addCleanup(media.cleanup)
        storage = override_settings(MEDIA_ROOT=media.name)
        storage.enable()
        self.addCleanup(storage.disable)
        self.manager = get_user_model().objects.create_user('enquiry-manager', email='manager@example.test')
        grant_sales_actions(self.manager, 'enquiry_management')
        self.client = APIClient()
        self.client.force_authenticate(self.manager)
        self.unwanted = self.enquiry(subject='Cheap watches')
        self.other = self.enquiry(subject='Real request')

    def enquiry(self, **fields):
        row = Enquiry.objects.create(**{
            'name': 'Example requester', 'email': 'requester@example.test', 'phone': '12345678',
            'subject': 'Service assistance', 'message': 'Please assist.', **fields})
        EnquiryMessage.objects.create(enquiry=row, sender_type='requester', body='Please assist.')
        EnquiryAttachment.objects.create(
            enquiry=row, file=SimpleUploadedFile('note.txt', b'synthetic'), original_name='note.txt')
        return row

    def delete(self, pk):
        return self.client.delete(f'/api/v1/enquiry/{pk}/')

    def entries(self):
        return AuditLog.objects.filter(action='delete', resource_type='Enquiry')

    def test_manager_deletes_only_the_chosen_enquiry_and_its_files(self):
        removed, kept = self.unwanted.attachments.get().file, self.other.attachments.get().file
        with self.captureOnCommitCallbacks(execute=True):
            response = self.delete(self.unwanted.pk)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(list(Enquiry.objects.all()), [self.other])
        self.assertEqual(EnquiryMessage.objects.get().enquiry, self.other)
        self.assertEqual(EnquiryAttachment.objects.get().enquiry, self.other)
        self.assertFalse(removed.storage.exists(removed.name))
        self.assertTrue(kept.storage.exists(kept.name))
        self.assertEqual(self.client.get('/api/v1/enquiry/').data['count'], 1)
        self.assertEqual(self.client.get('/api/v1/enquiry/stats/').data['total'], 1)

    def test_deletion_is_recorded_without_personal_details(self):
        self.delete(self.unwanted.pk)
        entry = self.entries().get()
        self.assertEqual((entry.user, entry.resource_repr), (self.manager, self.unwanted.reference))
        self.assertEqual((entry.metadata['messages'], entry.metadata['attachments']), (1, 1))
        for private in ('requester@example.test', 'Example requester', 'Cheap watches'):
            self.assertNotIn(private, str(entry.metadata))

    def test_people_without_delete_permission_are_refused(self):
        outsider = get_user_model().objects.create_user('outsider', email='outsider@example.test')
        for user in (outsider, None):
            self.client.force_authenticate(user)
            self.assertIn(self.delete(self.unwanted.pk).status_code, (401, 403))
        # The module alone is not enough: this manager may read but no longer delete.
        permission = Permission.objects.filter(module__code='enquiry_management', action='delete')
        RolePermission.objects.filter(permission__in=permission).delete()
        self.client.force_authenticate(self.manager)
        self.assertEqual(self.client.get(f'/api/v1/enquiry/{self.unwanted.pk}/').status_code, 200)
        self.assertEqual(self.delete(self.unwanted.pk).status_code, 403)
        self.assertEqual(Enquiry.objects.count(), 2)
        self.assertFalse(self.entries().exists())

    def test_missing_and_hr_enquiries_are_not_found(self):
        confidential = [self.enquiry(inquiry_type=kind) for kind in ('hr', 'talent_requisition')]
        for pk in (999999, *(row.pk for row in confidential)):
            self.assertEqual(self.delete(pk).status_code, 404)
        self.assertEqual(Enquiry.objects.count(), 4)
        self.assertFalse(self.entries().exists())

    def test_nothing_is_deleted_when_the_audit_entry_cannot_be_saved(self):
        self.client.raise_request_exception = False
        file = self.unwanted.attachments.get().file
        with patch('apps.rbac.utils.create_audit_log', side_effect=RuntimeError('audit unavailable')):
            self.assertEqual(self.delete(self.unwanted.pk).status_code, 500)
        self.assertTrue(Enquiry.objects.filter(pk=self.unwanted.pk).exists())
        self.assertTrue(file.storage.exists(file.name))
