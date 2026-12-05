from django.apps import AppConfig


class EnvironmentConfig(AppConfig):
    name = "apps.environment"
    label = "environment"
    verbose_name = "Environment"
    default_auto_field = "django.db.models.BigAutoField"
