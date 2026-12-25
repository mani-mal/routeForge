"""B64: rebuild the serving process's token-count calibration from the
shared database (`routing_outcomes`). Every replica reads the same rows, so
replicas converge within one refresh interval. Calibration is per
(application, endpoint), from that application's own served rows
(`app/routing/calibration.py`)."""
from __future__ import annotations

import asyncio
import logging

from app.apps import store
from app.routing.calibration import (
    CALIBRATION_REFRESH_S, CostCalibration, fit_endpoint, served_pairs_by_app,
)


async def refresh_calibration(db, calibration: CostCalibration) -> None:
    """Replace the snapshot. A failure keeps the previous one (empty at boot
    = conservative). Never raises."""
    try:
        async with db.session() as session:
            records = await store.load_token_count_records(session)
        calibration.replace({key: fit_endpoint(pairs)
                             for key, pairs in served_pairs_by_app(records).items()})
    except Exception:
        logging.getLogger("serving.routing").warning(
            "cost calibration refresh failed; keeping the previous snapshot",
            exc_info=True)


async def calibration_loop(db, calibration: CostCalibration,
                           interval_s: float = CALIBRATION_REFRESH_S) -> None:
    while True:
        await refresh_calibration(db, calibration)
        await asyncio.sleep(interval_s)
