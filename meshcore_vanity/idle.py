"""Small clock-injected idle policy. No platform or worker side effects."""
from dataclasses import dataclass, field

from .gpu_policy import MAX_OBSERVATION_AGE


@dataclass
class IdlePolicy:
    delay: float = 1800
    poll: float = .5
    since: float | None = None
    previous: tuple[float, float] | None = None
    blocked: bool = True
    tokens: dict = field(default_factory=dict)
    last_reset_reason: list = field(default_factory=list)
    last_reset_at: float | None = None
    require_locked_desktop: bool = False

    def update(self, now, wall, enabled, samples):
        reset = self.previous is None
        causes = ["controller startup"] if reset else []
        if self.previous is not None:
            elapsed, wall_elapsed = now-self.previous[0], wall-self.previous[1]
            # Includes Linux suspend (monotonic stops), Darwin continuous time,
            # wall-clock adjustments and an unresponsive/overloaded controller.
            reset |= elapsed < 0 or elapsed > max(3, self.poll*4) or abs(wall_elapsed-elapsed) > 2
        if reset and self.previous is not None:
            causes.append("clock discontinuity or controller stall")
        self.previous = (now, wall)
        errors, busy = [], []
        if self.require_locked_desktop:
            lock = samples.get('resources', {}).get('desktop_lock') or {}
            if not 0 <= now-lock.get('observed_monotonic', -1e30) <= MAX_OBSERVATION_AGE:
                errors.append('resources: graphical lock observation unavailable or stale')
            elif lock.get('confirmed') is not True and 'all local graphical sessions must be confirmed locked' not in samples.get('resources', {}).get('busy', []):
                busy.append('resources: all local graphical sessions must be confirmed locked')
        for name, sample in samples.items():
            if (sample.get('error') or now-sample.get('observed', -1e30) > 3
                    or (self.require_locked_desktop and now < sample.get('observed', 0))):
                errors.append(name + ': ' + (sample.get('error') or 'stale'))
                continue
            token = sample.get('token')
            if name not in self.tokens or token != self.tokens[name]:
                reset = True
                causes.append(name + ": activity counter changed")
            self.tokens[name] = token
            busy.extend(name + ': ' + reason for reason in sample.get('busy', []))
        if self.blocked and not (errors or busy or not enabled):
            causes = ["activity finished; previous cause: " + "; ".join(self.last_reset_reason)] if self.last_reset_reason else causes
        reset |= self.blocked
        self.blocked = bool(not enabled or errors or busy)
        if not enabled or errors or busy or reset:
            self.since = now
            self.last_reset_reason = (["manually disabled"] if not enabled else errors or busy or causes)
            self.last_reset_at = wall
        if self.since is None:
            self.since = now
        idle = max(0, now-self.since)
        state = ('disabled' if not enabled else 'monitor-unavailable' if errors else
                 'waiting' if busy or idle < self.delay else 'searching')
        return dict(state=state, reasons=errors+busy, startup_hold_reasons=[], idle_seconds=idle,
                    remaining_seconds=max(0, self.delay-idle),
                    last_idle_reset_reason=self.last_reset_reason, last_idle_reset_at=self.last_reset_at)
