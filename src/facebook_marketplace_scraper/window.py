"""Daily window for automated Facebook browser work."""
import asyncio
import logging
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

BANGKOK = ZoneInfo("Asia/Bangkok")


def window_seconds(settings, now=None):
    """Seconds left in the window, or negative seconds until opening."""
    now = datetime.now(BANGKOK) if now is None else now.astimezone(BANGKOK)
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    start = midnight + timedelta(hours=settings.facebook_start_hour)
    end = midnight + timedelta(hours=settings.facebook_end_hour)
    if now >= end:
        start += timedelta(days=1)
    return (now - start if now < start else end - now).total_seconds()


@asynccontextmanager
async def browsing_window(settings):
    remaining = window_seconds(settings)
    if remaining <= 0:
        yield False
        return
    deadline = asyncio.timeout(remaining)
    try:
        async with deadline:
            yield True
    except TimeoutError:
        if not deadline.expired():
            raise
        logging.getLogger(__name__).info("Facebook window closed, keeping saved progress")
