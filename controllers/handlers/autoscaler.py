# Copyright 2025 Volumania
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

import kopf
import logging
import time
from datetime import datetime, timezone
from utils.k8s import (
    patch_pvc_size, compute_new_size, is_smaller_or_equal,
    fetch_all_pvc_usages_from_cluster, get_pvc_size
)

logger = logging.getLogger(__name__)

# Defaults mirror the CRD schema defaults (pvcautoscaler.yaml)
DEFAULT_TRIGGER_ABOVE_PERCENT = 80
DEFAULT_CHECK_INTERVAL_SECONDS = 60
DEFAULT_COOLDOWN_SECONDS = 600

# The timer ticks often; the per-CR checkIntervalSeconds decides when a check really runs.
TIMER_TICK_SECONDS = 10.0

TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"


def _seconds_since(timestamp: str) -> float | None:
    """
    Returns the seconds elapsed since an ISO-8601 UTC timestamp like '2025-01-01T12:00:00Z',
    or None if the timestamp cannot be parsed.
    """
    try:
        then = datetime.strptime(timestamp, TIME_FORMAT).replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None
    return (datetime.now(timezone.utc) - then).total_seconds()


@kopf.timer('pvcautoscalers', interval=TIMER_TICK_SECONDS, sharp=True)
def autoscale_pvc(spec, status, patch, memo, namespace, name, **_):
    """
    Kopf timer that autoscales a PVC based on usage metrics and the
    configuration provided in the PVCAutoScaler CR.

    Args:
        spec (dict): The spec of the PVCAutoScaler CR (pvcName, stepSize, maxSize,
            triggerAbovePercent, checkIntervalSeconds, cooldownSeconds, enabled).
        status (dict): The current status of the PVCAutoScaler resource.
        patch (kopf.Patch): Patch object used to write the CR status.
        memo (kopf.Memo): Per-object in-memory storage (holds the last check time).
        namespace (str): The namespace of the PVCAutoScaler CR.
        name (str): The name of the PVCAutoScaler CR.
        **_: Additional arguments from kopf (ignored).
    """
    if spec.get("enabled", True) is False:
        return

    # Only run a check every checkIntervalSeconds
    check_interval = spec.get("checkIntervalSeconds", DEFAULT_CHECK_INTERVAL_SECONDS)
    now = time.monotonic()
    last_check = getattr(memo, "last_check", None)
    if last_check is not None and now - last_check < check_interval:
        return
    memo.last_check = now

    # Extract configuration from CR spec
    pvc_name = spec.get("pvcName")
    step_size = spec.get("stepSize")
    max_size = spec.get("maxSize")
    threshold = spec.get("triggerAbovePercent", DEFAULT_TRIGGER_ABOVE_PERCENT)
    cooldown = spec.get("cooldownSeconds", DEFAULT_COOLDOWN_SECONDS)

    # Ensure mandatory fields are set
    if not pvc_name or not step_size or not max_size:
        logger.warning(f"[AutoScaler] {name} missing pvcName, stepSize or maxSize")
        return

    # Check cooldown: prevent scaling too frequently
    elapsed = _seconds_since(status.get("lastScaleTime"))
    if elapsed is not None and elapsed < cooldown:
        logger.info(f"[AutoScaler] Cooldown in effect for {pvc_name}.")
        return

    # Fetch current usage metrics from all nodes in the cluster
    usage = None
    usages = fetch_all_pvc_usages_from_cluster()
    for u in usages:
        if u["namespace"] == namespace and u["pvc"] == pvc_name:
            usage = u["usage_percent"]
            break

    if usage is None:
        logger.warning(f"[AutoScaler] Could not determine usage for {pvc_name}.")
        return

    logger.info(f"[AutoScaler] PVC '{pvc_name}' usage is at {usage:.1f}%.")

    # Only scale if usage exceeds threshold
    if usage < threshold:
        logger.info(f"[AutoScaler] No action needed.")
        return

    # Compute new desired size by adding the step size
    current_size = get_pvc_size(namespace, pvc_name)
    next_size = compute_new_size(current_size, step_size)

    # Check if the new size would exceed the max size limit
    if not is_smaller_or_equal(next_size, max_size):
        logger.info(f"[AutoScaler] Max size reached for {pvc_name}. No resize.")
        return

    # Apply the PVC size change
    patch_pvc_size(namespace, pvc_name, next_size)

    # Write the status fields defined in the CRD (a handler's return value
    # would land under status.<handler-id>, which the CRD schema prunes)
    patch.status["lastScaleTime"] = time.strftime(TIME_FORMAT, time.gmtime())
    patch.status["currentSize"] = next_size
    patch.status["reason"] = f"Resized after reaching {usage:.1f}% usage"
