"""JobCache updates must work: the class is frozen."""

import pytest
from django.core.cache import cache

from rail_django.extensions.async_jobs import JobCache


@pytest.mark.django_db
def test_update_job_changes_status():
    cache.clear()
    jobs = JobCache(job_prefix="t:job", payload_prefix="t:payload")
    jobs.set_job("1", {"status": "pending"}, timeout=60)
    jobs.update_job("1", {"status": "completed"}, timeout=60)
    assert jobs.get_job("1")["status"] == "completed"
