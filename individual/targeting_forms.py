from django.db import IntegrityError, transaction
from django.utils.translation import gettext as _

from core import filter_validity
from individual.apps import IndividualConfig
from individual.models import TargetingForm
from location.models import Location, LocationManager

FORM_TYPES = ('TF3', 'TF4')
PDF_SIGNATURE = b'%PDF-'
REPLACED = 'Replaced'


class TargetingFormError(Exception):
    pass


class TargetingFormExists(TargetingFormError):
    def __init__(self, form):
        super().__init__(_('This village already has a form of this type'))
        self.form = form


def visible_targeting_forms(user):
    return TargetingForm.get_queryset(None, user).filter(is_deleted=False)


def can_delete(user, form):
    if user.has_perms(IndividualConfig.gql_targeting_form_delete_perms):
        return True
    return user.has_perms(IndividualConfig.gql_targeting_form_upload_perms) and form.user_created_id == user.id


def uploader_name(form):
    i_user = form.user_created.i_user
    name = f'{i_user.other_names or ""} {i_user.last_name or ""}'.strip() if i_user else ''
    return name or form.user_created.username


class TargetingFormService:
    def __init__(self, user):
        self.user = user

    def upload(self, village_uuid, form_type, upload, note='', replaces=None):
        village = self._village(village_uuid)
        if form_type not in FORM_TYPES:
            raise TargetingFormError(_('Unknown form type'))
        self._check_pdf(upload)

        form = TargetingForm(location=village, form_type=form_type, file=upload,
                             file_name=upload.name[:255], size=upload.size, note=note)
        try:
            with transaction.atomic():
                current = TargetingForm.objects.select_for_update().filter(
                    location=village, form_type=form_type, is_deleted=False).first()
                if current:
                    if str(current.id) != replaces:
                        raise TargetingFormExists(current)
                    self._remove(current, REPLACED)
                form.save(user=self.user)
        except Exception as exc:
            if form.file._committed:
                form.file.storage.delete(form.file.name)
            if isinstance(exc, IntegrityError) and 'individual_targeting_form_current' in str(exc):
                raise TargetingFormError(_('Someone else just uploaded this form. Refresh the list and try again')) \
                    from exc
            raise
        return form

    def delete(self, form_id, reason):
        reason = (reason or '').strip()
        if not reason:
            raise TargetingFormError(_('Give a reason'))
        with transaction.atomic():
            form = visible_targeting_forms(self.user).select_for_update(of=('self',)).filter(id=form_id).first()
            if not form:
                raise TargetingFormError(_('Form not found'))
            if not can_delete(self.user, form):
                raise TargetingFormError(_('You can delete only the forms you uploaded'))
            self._remove(form, reason)

    def _remove(self, form, reason):
        form.is_deleted = True
        form.removal_reason = reason
        form.save(user=self.user)

    def _village(self, village_uuid):
        village = Location.objects.filter(uuid=village_uuid, type='V', *filter_validity()).first()
        if not village:
            raise TargetingFormError(_('Choose a village'))
        if not LocationManager().is_allowed(self.user, [village.id]):
            raise TargetingFormError(_('This village is not in your districts'))
        return village

    @staticmethod
    def _check_pdf(upload):
        if not upload or not upload.name.lower().endswith('.pdf'):
            raise TargetingFormError(_('Choose a PDF file'))
        max_mb = IndividualConfig.targeting_form_max_mb
        if upload.size > max_mb * 1024 * 1024:
            raise TargetingFormError(_('The file is larger than %(max)s MB') % {'max': max_mb})
        signature = upload.read(len(PDF_SIGNATURE))
        upload.seek(0)
        if signature != PDF_SIGNATURE:
            raise TargetingFormError(_('This file is not a real PDF'))
