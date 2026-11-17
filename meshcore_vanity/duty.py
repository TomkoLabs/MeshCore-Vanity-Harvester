"""The single saved GPU duty setting; read afresh at worker launch only."""
import json
from pathlib import Path
import re
import time


def validate_duty(value):
    if type(value) is not int or not 1 <= value <= 100:
        raise ValueError('GPU duty must be a whole-number percentage from 1 to 100')
    return value


def parse_duty(value):
    if not isinstance(value, str) or not re.fullmatch(r'[0-9]+', value):
        raise ValueError('GPU duty must be a whole-number percentage from 1 to 100')
    return validate_duty(int(value))


def read_duty(path):
    path = Path(path).expanduser()
    raw = json.loads(path.read_text()) if path.exists() else {}
    return validate_duty(raw.get('gpu_duty_percent', 100))


def duty_status(config, status, alive):
    worker = status.get('worker') or {}
    active = None
    if (alive and worker.get('pid') in status.get('worker_pids', [])
            and 0 <= time.monotonic()-worker.get('monotonic', 0) < 2
            and worker.get('backend') in ('cuda', 'metal')):
        active = worker.get('gpu_duty_percent')
    saved = validate_duty(config.get('gpu_duty_percent', 100))
    return dict(saved_percent=saved, active_percent=active,
                pending_apply=active != saved, applies='next GPU worker start',
                worker_state='running' if active is not None else 'no active GPU worker')
