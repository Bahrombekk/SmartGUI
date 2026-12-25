from __future__ import annotations

import time

import numpy as np

from app.domain.entities import ViolationEvent
from app.domain.violation_types import AFTER_HOURS
from app.infrastructure.notifications.backend_client import make_idempotency_key
from app.infrastructure.persistence.file_storage import ViolationFileStorage
from app.infrastructure.persistence.sqlite_db import ViolationsDB
from app.application.services.notification_queue_service import NotificationQueueService


class ViolationService:
    """Registers violations, stores evidence, and fans out notifications."""

    def __init__(
        self,
        db: ViolationsDB,
        file_storage: ViolationFileStorage | None = None,
        notification_queue: NotificationQueueService | None = None,
    ):
        self.db = db
        self.file_storage = file_storage or ViolationFileStorage()
        self.notification_queue = notification_queue or NotificationQueueService(db)

    def register_violation(
        self,
        *,
        frame: np.ndarray,
        person: dict,
        camera_name: str,
        company_id: str,
        violations_dir,
        save_files: bool,
        violation_type: str = "no_helmet",
        camera_id: int | None = None,
        department_id: int | None = None,
        employee_id: str | None = None,
        employee_name: str = "",
        identity_confidence: float = 0.0,
        notifier=None,
        backend=None,
    ) -> ViolationEvent:
        track_id = int(person.get("track_id", -1))
        timestamp = int(time.time())
        box = person.get("box", [])
        confidence = float(person.get("score", 0.0))

        crop_path, full_path, crop_frame = self.file_storage.save_violation_images(
            frame=frame,
            box=box,
            output_dir=violations_dir,
            track_id=track_id,
            timestamp=timestamp,
            enabled=save_files,
            camera_id=camera_id,
        )

        if violation_type == AFTER_HOURS:
            # Backend so'rovida hodisa turi yo'q — u yerda "shlemsiz" bo'lib ko'rinardi.
            # 'internal' — backfill ham yubormaydi.
            backend = None
            sync_status = "internal"
        else:
            sync_status = "queued" if backend else "local"
        violation = dict(
            track_id=track_id,
            crop_path=crop_path,
            full_path=full_path,
            camera_name=camera_name,
            confidence=confidence,
            timestamp=timestamp,
            violation_type=violation_type,
            camera_id=camera_id,
            department_id=department_id,
            employee_id=employee_id,
            employee_name=employee_name,
            identity_confidence=identity_confidence,
            sync_status=sync_status,
        )
        # Har doim navbatga qo'yamiz (rasm bo'lmasa ham — payload rasmsiz):
        # NotificationWorker ishonchli yuboradi (retry + backoff + offline drain).
        # Buzilish va joblar bitta tranzaksiyada — oraliqda yiqilsa job yo'qolmaydi.
        payload = {
            "track_id": track_id,
            "timestamp": timestamp,
            "camera_name": camera_name,
            "company_id": company_id,
            "violation_type": violation_type,
            "employee_id": employee_id,
            "employee_name": employee_name,
            "crop_path": crop_path,
            "full_path": full_path,
            "idempotency_key": make_idempotency_key(
                camera_name, track_id, timestamp, violation_type),
        }
        jobs = []
        if notifier is not None:
            jobs.append(("telegram", dict(payload)))
        if backend is not None:
            jobs.append(("backend", dict(payload)))
        self.db.add_violation_with_jobs(violation, jobs)

        event = ViolationEvent(
            track_id=track_id,
            timestamp=timestamp,
            camera_name=camera_name,
            company_id=company_id,
            confidence=confidence,
            violation_type=violation_type,
            camera_id=camera_id,
            department_id=department_id,
            employee_id=employee_id,
            employee_name=employee_name,
            identity_confidence=identity_confidence,
            sync_status=sync_status,
            crop_path=crop_path,
            full_path=full_path,
            crop_frame=crop_frame,
        )
        return event
