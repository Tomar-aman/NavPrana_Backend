"""
Celery configuration for NavPrana Backend

This module configures Celery for handling async tasks like sending emails,
generating reports, and other time-consuming operations.
"""

import os
from celery import Celery
from celery.schedules import crontab

# Set the default Django settings module for the 'celery' program.
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings')

app = Celery('config')

# Load configuration from Django settings with CELERY namespace
app.config_from_object('django.conf:settings', namespace='CELERY')

# Auto-discover tasks from all registered Django apps
app.autodiscover_tasks()

# Broker, serializers and time limits come from the CELERY_* settings in
# config/settings.py (loaded above).

# Beat Schedule (Periodic Tasks)
app.conf.beat_schedule = {
    # Example: Clean up expired tokens every hour
    'clean-expired-tokens': {
        'task': 'users.tasks.clean_expired_tokens',
        'schedule': crontab(minute=0),  # Every hour
    },
    # GST invoices that are due but were not issued when the order changed.
    'issue-missing-invoices': {
        'task': 'invoicing.tasks.issue_missing_invoices',
        'schedule': crontab(minute=15),  # Every hour
    },
}

@app.task(bind=True)
def debug_task(self):
    print(f'Request: {self.request!r}')
