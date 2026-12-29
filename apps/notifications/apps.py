from django.apps import AppConfig


class NotificationsConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'apps.notifications'
    verbose_name = 'Notification System'
    
    def ready(self):
        import apps.notifications.signals
        from . import approval_notices
        approval_notices.connect()
