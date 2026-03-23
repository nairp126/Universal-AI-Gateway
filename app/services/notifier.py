"""
Webhook and notification service.
Supports Requirement 12 (Alerting and Monitoring).
"""

import json
import asyncio
from typing import Dict, Any, Optional
from datetime import datetime, timezone

import httpx

from app.core.config import get_settings
from app.core.logging import get_logger

logger = get_logger(__name__)


class Notifier:
    """
    Service for sending notifications to external systems (Webhooks, Slack, etc.).
    """

    def __init__(self):
        settings = get_settings()
        # We assume a general WEBHOOK_URL in environment for now, or per-tenant in future
        self.webhook_url = getattr(settings, "webhook_url", None)
        self._client = httpx.AsyncClient(timeout=10.0)

    async def notify(
        self, 
        event_type: str, 
        message: str, 
        metadata: Optional[Dict[str, Any]] = None
    ):
        """
        Send a notification to the configured webhook.
        """
        if not self.webhook_url:
            logger.debug(f"Notification skipped (no webhook configured): [{event_type}] {message}")
            return

        payload = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "event_type": event_type,
            "message": message,
            "metadata": metadata or {},
        }

        try:
            resp = await self._client.post(self.webhook_url, json=payload)
            resp.raise_for_status()
            logger.info(f"Notification sent successfully: {event_type}")
        except Exception as e:
            logger.error(f"Failed to send notification [{event_type}]: {e}")

    async def close(self):
        await self._client.aclose()


# Singleton
_notifier = Notifier()

def get_notifier() -> Notifier:
    return _notifier
