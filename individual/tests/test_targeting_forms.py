import importlib
import json
import tempfile
from unittest.mock import patch

from django.core.files.storage import default_storage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, transaction
from django.test import override_settings
from graphql_relay import to_global_id
from rest_framework.test import APIClient

from core.models import Role, RoleRight
from core.models.openimis_graphql_test_case import BaseTestContext, openIMISGraphQLTestCase
from core.test_helpers import create_test_interactive_user
from core.utils import TimeUtils
from individual.apps import IndividualConfig
from individual.models import TargetingForm, TargetingFormOpening
from individual.targeting_forms import TargetingFormError, TargetingFormExists, TargetingFormService
from location.test_helpers import assign_user_districts, create_test_village

URL = '/api/individual/targeting_forms/'
VIEW, UPLOAD, DELETE = 180008, 180009, 180010
PDF = b'%PDF-1.4 test'

menu = importlib.import_module('individual.migrations.0036_targeting_forms_menu')


def pdf(name='form.pdf', content=PDF):
    return SimpleUploadedFile(name, content, content_type='application/pdf')


class TargetingFormTest(openIMISGraphQLTestCase):
    @classmethod
    def setUpTestData(cls):
        cls.village_a = create_test_village({'name': 'TF Village A', 'code': 'TfA'})
        cls.village_b = create_test_village({'name': 'TF Village B', 'code': 'TfB'})
        cls.uploader = cls._user('tfUploader', [VIEW, UPLOAD], cls.village_a)
        cls.colleague = cls._user('tfColleague', [VIEW, UPLOAD], cls.village_a)
        cls.manager = cls._user('tfManager', [VIEW, DELETE], cls.village_a)
        cls.viewer = cls._user('tfViewer', [VIEW], cls.village_a)
        cls.outsider = cls._user('tfOutsider', [VIEW, UPLOAD, DELETE], cls.village_b)
        cls.no_right = cls._user('tfNoRight', [159001], cls.village_a)

    @classmethod
    def _user(cls, name, rights, village):
        role = Role.objects.create(name=name, is_blocked=False, is_system=0, audit_user_id=-1)
        for right in rights:
            RoleRight.objects.create(role=role, right_id=right, audit_user_id=-1, validity_from=TimeUtils.now())
        user = create_test_interactive_user(username=name, roles=[role.id])
        assign_user_districts(user, [village.parent.parent.code])
        return user

    def setUp(self):
        media = tempfile.TemporaryDirectory()
        self.addCleanup(media.cleanup)
        settings = override_settings(MEDIA_ROOT=media.name)
        settings.enable()
        self.addCleanup(settings.disable)

    def _upload(self, user=None, village=None, form_type='TF4', upload=None, **kwargs):
        return TargetingFormService(user or self.uploader).upload(
            str((village or self.village_a).uuid), form_type, upload or pdf(), **kwargs)

    def _client(self, user):
        client = APIClient()
        client.force_authenticate(user=user)
        return client

    def _post(self, user, **extra):
        return self._client(user).post(
            URL, {'village': str(self.village_a.uuid), 'form_type': 'TF4', 'file': pdf(), **extra}, format='multipart')

    def _query(self, user, args=''):
        response = self.query(
            f'{{ targetingForm(first: 10{args}) {{ totalCount edges {{ node '
            '{ uuid formType fileName uploadedBy canDelete location { name parent { parent { name } } } } } } }',
            headers={'HTTP_AUTHORIZATION': f'Bearer {BaseTestContext(user=user).get_jwt()}'})
        return json.loads(response.content)

    def _graphql(self, user, query):
        response = self.query(query, headers={'HTTP_AUTHORIZATION': f'Bearer {BaseTestContext(user=user).get_jwt()}'})
        return json.loads(response.content)['data']

    def _node(self, user, form):
        node_id = to_global_id('TargetingFormGQLType', form.id)
        query = f'{{ node(id: "{node_id}") {{ ... on TargetingFormGQLType {{ fileName }} }} }}'
        return self._graphql(user, query)['node']

    def _from_location(self, user):
        data = self._graphql(user, f'{{ locations(uuid: "{self.village_a.uuid}") {{ edges {{ node {{ '
                                   'targetingForms { edges { node { fileName } } } } } } }')
        return [e['node']['fileName'] for e in data['locations']['edges'][0]['node']['targetingForms']['edges']]

    def _names(self, user, args=''):
        return [e['node']['fileName'] for e in self._query(user, args)['data']['targetingForm']['edges']]

    def test_upload_and_open(self):
        response = self._post(self.uploader, note='page 1 to 4')
        self.assertEqual(response.status_code, 201, response.content)
        form = TargetingForm.objects.get(id=response.json()['id'])
        self.assertEqual((form.location_id, form.note, form.user_created_id),
                         (self.village_a.id, 'page 1 to 4', self.uploader.id))

        shown = self._client(self.viewer).get(f'{URL}{form.id}/')
        self.assertEqual(b''.join(shown.streaming_content), PDF)
        self.assertTrue(shown['Content-Disposition'].startswith('inline'))
        saved = self._client(self.viewer).get(f'{URL}{form.id}/?download=1')
        self.assertTrue(saved['Content-Disposition'].startswith('attachment'))

    def test_second_upload_asks_before_replacing(self):
        old = self._upload()
        response = self._post(self.colleague)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()['existing']['uploaded_by'], 'Test Other Names TestLastName')
        self.assertEqual(TargetingForm.objects.filter(is_deleted=False).get(location=self.village_a).id, old.id)

    def test_replace_keeps_the_old_form_and_file(self):
        old = self._upload()
        self.assertEqual(self._post(self.colleague, replaces=str(old.id)).status_code, 201)
        old = TargetingForm.objects.get(id=old.id)
        self.assertTrue(old.is_deleted)
        self.assertEqual(old.removal_reason, 'Replaced')
        self.assertEqual(old.user_updated_id, self.colleague.id)
        self.assertTrue(default_storage.exists(old.file.name))
        self.assertEqual(TargetingForm.objects.filter(location=self.village_a, is_deleted=False).count(), 1)

    def test_replace_asks_again_when_the_form_changed(self):
        shown = self._upload()
        newer = self._upload(replaces=str(shown.id))
        response = self._post(self.colleague, replaces=str(shown.id))
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()['existing']['id'], str(newer.id))
        self.assertFalse(TargetingForm.objects.get(id=newer.id).is_deleted)

    def test_opening_a_file_is_recorded(self):
        form = self._upload()
        for user, query in ((self.viewer, ''), (self.manager, '?download=1'), (self.outsider, '')):
            self._client(user).get(f'{URL}{form.id}/{query}')
        self.assertEqual(
            list(TargetingFormOpening.objects.filter(form=form).order_by('id').values_list('user_id', 'downloaded')),
            [(self.viewer.id, False), (self.manager.id, True)])

    def test_other_graphql_paths_need_the_right(self):
        form = self._upload()
        old = self._upload(form_type='TF3')
        TargetingFormService(self.uploader).delete(old.id, 'Wrong file')
        self.assertEqual(self._node(self.viewer, form), {'fileName': 'form.pdf'})
        self.assertIsNone(self._node(self.no_right, form))
        self.assertIsNone(self._node(self.viewer, old))
        self.assertEqual(self._from_location(self.viewer), ['form.pdf'])
        self.assertEqual(self._from_location(self.no_right), [])

    def test_tf3_and_tf4_live_side_by_side(self):
        self._upload(form_type='TF3')
        self._upload(form_type='TF4')
        self.assertEqual(TargetingForm.objects.filter(location=self.village_a, is_deleted=False).count(), 2)

    def test_refused_files(self):
        for upload in (pdf('form.docx'), pdf('form.pdf', b'PK not a pdf'), pdf('form.pdf', b'')):
            with self.assertRaises(TargetingFormError):
                self._upload(upload=upload)
        with patch.object(IndividualConfig, 'targeting_form_max_mb', 0), self.assertRaises(TargetingFormError):
            self._upload()
        self.assertEqual(self._client(self.uploader).post(
            URL, {'village': str(self.village_a.uuid), 'form_type': 'TF4'}, format='multipart').status_code, 400)

    def test_refused_places_and_types(self):
        for village in (self.village_b, self.village_a.parent):
            with self.assertRaises(TargetingFormError):
                self._upload(village=village)
        with self.assertRaises(TargetingFormError):
            self._upload(form_type='TF9')
        self.assertEqual(self._post(self.uploader, village='not-a-uuid').status_code, 400)

    def test_failed_save_leaves_no_file(self):
        self._upload()
        with patch('individual.targeting_forms.TargetingForm.save', autospec=True) as save:
            def store_then_fail(form, user=None):
                form.file.save(form.file_name, form.file.file, save=False)
                self.stored = form.file.name
                raise IntegrityError('individual_targeting_form_current')
            save.side_effect = store_then_fail
            with self.assertRaises(TargetingFormError):
                self._upload(form_type='TF3')
        self.assertFalse(default_storage.exists(self.stored))

    def test_database_refuses_two_current_forms(self):
        form = self._upload()
        copy = TargetingForm(location=form.location, form_type='TF4', file=form.file.name, file_name='x.pdf', size=1)
        with self.assertRaises(IntegrityError), transaction.atomic():
            copy.save(user=self.uploader)

    def test_rights_on_every_endpoint(self):
        form = self._upload()
        self.assertEqual(self._post(self.no_right).status_code, 403)
        self.assertEqual(self._post(self.viewer).status_code, 403)
        self.assertEqual(self._client(self.no_right).get(f'{URL}{form.id}/').status_code, 403)
        self.assertIn('errors', self._query(self.no_right))
        self.assertIn(APIClient().get(f'{URL}{form.id}/').status_code, (401, 403))

    def test_other_district_sees_nothing(self):
        form = self._upload()
        self.assertEqual(self._names(self.outsider), [])
        self.assertEqual(self._client(self.outsider).get(f'{URL}{form.id}/').status_code, 404)
        with self.assertRaises(TargetingFormError):
            TargetingFormService(self.outsider).delete(form.id, 'not mine')

    def test_list_filters(self):
        self._upload(form_type='TF3', upload=pdf('three.pdf'))
        self._upload(form_type='TF4', upload=pdf('four.pdf'))
        self.assertEqual(sorted(self._names(self.viewer)), ['four.pdf', 'three.pdf'])
        self.assertEqual(self._names(self.viewer, ', formType: "TF3"'), ['three.pdf'])
        self.assertEqual(self._names(self.viewer, ', dateCreated_Lte: "2020-01-01T00:00:00"'), [])
        for level, place in enumerate((self.village_a.parent.parent.parent, self.village_a.parent.parent,
                                       self.village_a.parent, self.village_a)):
            args = f', parentLocation: "{place.uuid}", parentLocationLevel: {level}'
            self.assertEqual(len(self._names(self.viewer, args)), 2, place.type)
        args = f', parentLocation: "{self.village_b.uuid}", parentLocationLevel: 3'
        self.assertEqual(self._names(self.viewer, args), [])

    def test_can_delete_in_the_list(self):
        self._upload()
        for user, expected in ((self.uploader, True), (self.manager, True),
                               (self.colleague, False), (self.viewer, False)):
            node = self._query(user)['data']['targetingForm']['edges'][0]['node']
            self.assertEqual(node['canDelete'], expected, user.username)

    def test_delete(self):
        form = self._upload()
        for user, reason in ((self.uploader, '  '), (self.colleague, 'wrong'), (self.viewer, 'wrong')):
            with self.assertRaises(TargetingFormError):
                TargetingFormService(user).delete(form.id, reason)
        TargetingFormService(self.manager).delete(form.id, 'Wrong village')
        form = TargetingForm.objects.get(id=form.id)
        self.assertEqual((form.is_deleted, form.removal_reason, form.user_updated_id),
                         (True, 'Wrong village', self.manager.id))
        self.assertTrue(default_storage.exists(form.file.name))
        self.assertEqual(self._names(self.viewer), [])
        self.assertEqual(self._client(self.viewer).get(f'{URL}{form.id}/').status_code, 404)
        self._upload()

    def test_delete_mutation(self):
        form = self._upload()
        token = BaseTestContext(user=self.uploader).get_jwt()
        self.send_mutation('deleteTargetingForm', {'id': str(form.id), 'reason': 'Wrong file'}, token)
        self.assertEqual(TargetingForm.objects.get(id=form.id).removal_reason, 'Wrong file')

    def test_existing_form_is_reported(self):
        form = self._upload()
        with self.assertRaises(TargetingFormExists) as raised:
            self._upload()
        self.assertEqual(raised.exception.form.id, form.id)

    def test_menu_entry_is_added_once(self):
        config = {'menus': [{'id': 'SocialProtectionMainMenu', 'submenus': [{'position': 9, 'id': 'x'}]},
                            {'id': 'Other', 'submenus': []}]}
        updated = menu.with_targeting_forms(config)
        self.assertEqual(updated['menus'][0]['submenus'][-1], {'position': 10, 'id': 'individual.targetingForms'})
        self.assertEqual(updated['menus'][1]['submenus'], [])
        self.assertEqual(menu.with_targeting_forms(updated), updated)
