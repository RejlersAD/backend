from django.apps import AppConfig


class FileReplicaConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'apps.file_replica'
    verbose_name = 'File Server Replica'

    def ready(self):
        from . import signals
        signals.connect()
