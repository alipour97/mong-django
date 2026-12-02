from django.test import override_settings
from django.test.runner import DiscoverRunner


class SiteTestRunner(DiscoverRunner):
    def setup_databases(self, **kwargs):
        # Deployment credentials and settings belong to the real database.
        with override_settings(IMPORT_SITE_SETTINGS_FROM_ENV=False):
            return super().setup_databases(**kwargs)
