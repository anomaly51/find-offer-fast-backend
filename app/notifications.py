import asyncio
import logging
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from .models import Device, Notification, User, now

logger = logging.getLogger(__name__)


def dispatch(engine):
    from firebase_admin import messaging

    with Session(engine) as db:
        events = db.scalars(select(Notification).where(
            Notification.sent.is_(False), Notification.next_attempt <= now()
        ).order_by(Notification.created_at).limit(20).with_for_update(skip_locked=True)).all()
        for event in events:
            user = db.get(User, event.user_id)
            if user is None or user.status != "active":
                event.sent = True
                continue
            devices = db.scalars(select(Device).where(Device.user_id == event.user_id)).all()
            if not devices:
                event.next_attempt = now() + 300
                continue
            success = True
            for device in devices:
                try:
                    messaging.send(messaging.Message(
                        token=device.token,
                        data={"event_id": event.id, "report_id": event.report_id,
                              "kind": event.kind},
                        android=messaging.AndroidConfig(priority="high", ttl=timedelta(days=1)),
                    ))
                except messaging.UnregisteredError:
                    db.delete(device)
                except Exception:
                    success = False
                    logger.warning("Push delivery failed for event %s", event.id)
            event.sent = success
            event.attempts += 1
            event.next_attempt = now() + min(3600, 15 * 2 ** min(event.attempts, 8))
        db.commit()


async def worker(engine):
    while True:
        try:
            await asyncio.to_thread(dispatch, engine)
        except Exception:
            logger.exception("Notification worker iteration failed")
        await asyncio.sleep(15)
