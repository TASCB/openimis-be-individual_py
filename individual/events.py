import logging

from core.signals import register_service_signal

logger = logging.getLogger(__name__)


class IndividualEvents:
    def __init__(self, user=None):
        self.user = user

    @register_service_signal("individual_service.pmt_run_finished")
    def pmt_run_finished(self, *, mutation_id):
        return {"mutation_id": str(mutation_id)}

    @register_service_signal("individual_service.upload_finished")
    def upload_finished(self, *, upload_id):
        return {"upload_id": str(upload_id)}


def emit(event, user=None, **kwargs):
    try:
        getattr(IndividualEvents(user), event)(**kwargs)
    except Exception:
        logger.warning("individual: %s signal failed %s", event, kwargs, exc_info=True)
