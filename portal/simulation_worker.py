"""Dedicated production-isolated simulation worker for market agent calibration."""
import time
import project_simulator as S

while True:
    try:
        worked = S.worker_once()
        time.sleep(1 if worked else 3)
    except Exception:
        time.sleep(5)
