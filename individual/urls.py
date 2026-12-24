from django.urls import path

from .views import (
    import_individuals,
    download_invalid_items,
    download_individual_upload,
    download_template_file,
    upload_targeting_form,
    download_targeting_form,
)

urlpatterns = [
    path('import_individuals/', import_individuals, name='import_individuals'),
    path('download_invalid_items/', download_invalid_items),
    path('download_individual_upload_file/', download_individual_upload),
    path('download_template_file/', download_template_file, name='download_template_file'),
    path('targeting_forms/', upload_targeting_form, name='upload_targeting_form'),
    path('targeting_forms/<uuid:form_id>/', download_targeting_form, name='download_targeting_form'),
]
