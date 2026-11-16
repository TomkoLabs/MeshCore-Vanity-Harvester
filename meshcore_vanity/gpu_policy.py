"""Shared strict GPU guard and explicit locked-workstation configuration."""
import platform

THRESHOLD_PERCENT = 15
MAX_OBSERVATION_AGE = 3.0


def policy_mode(resources):
    mode = resources.get('gpu_activity_policy', 'strict')
    if not isinstance(mode, str) or mode not in ('strict', 'workstation'):
        raise ValueError('resources.gpu_activity_policy must be strict or workstation')
    return mode


def validate_policy(resources):
    mode = policy_mode(resources)
    if mode == 'workstation' and (platform.system() != 'Linux'
            or resources.get('gpu') != 'cuda' or resources.get('desktop') != 'logind'):
        raise ValueError('workstation requires Linux, the NVIDIA CUDA monitor and desktop=logind with confirmed graphical session locks; use strict on this configuration')
    return mode


def policy_info(resources):
    mode = policy_mode(resources)
    applicable = resources.get('gpu', 'none') == 'cuda'
    diagnostic = mode == 'workstation'
    return dict(effective_mode=mode, applicable=applicable,
                threshold_percent=THRESHOLD_PERCENT if applicable and not diagnostic else None,
                grace_seconds=0 if applicable and not diagnostic else None,
                utilization_role='diagnostic' if diagnostic else 'blocker-before-start',
                external_cuda_role='diagnostic' if diagnostic else 'blocker',
                requires_graphical_lock=diagnostic)


class GPUActivity:
    """Preserve strict pre-start blocking and its last measured trip."""
    def __init__(self, resources):
        self.info = policy_info(resources)
        self.last_trigger = None
        self.invalidate()

    def invalidate(self):
        self.previous = None
        self.tripped = False

    def update(self, utilization, now, wall, guard_applies):
        if self.previous is not None and not 0 <= now-self.previous <= MAX_OBSERVATION_AGE:
            self.invalidate()
        self.previous = now
        guard_applies = guard_applies and self.info['effective_mode'] == 'strict'
        trip = bool(guard_applies and utilization is not None and utilization > THRESHOLD_PERCENT)
        if trip and not self.tripped:
            self.last_trigger = dict(utilization_percent=utilization, threshold_percent=THRESHOLD_PERCENT,
                                     triggered_at=wall, observed_monotonic=now,
                                     mode=self.info['effective_mode'], grace_seconds=0)
        self.tripped = trip
        # Retain these status fields for existing consumers; workstation has no
        # GPU threshold, grace period or startup hold.
        return dict(self.info, utilization_percent=utilization, observed_monotonic=now,
                    guard_applies=guard_applies, pending=False, pending_since=None,
                    last_trigger=self.last_trigger), trip
