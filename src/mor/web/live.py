"""One live-update runtime per web worker."""

from dataclasses import dataclass, field

from conventions_core.backoff import Sleep
from conventions_core.dates import Clock
from conventions_core.tasks import Tasks
from sync_kit.hub import Hub


SCRIPT_PATH = "/sync-kit/sync.js"


@dataclass(frozen=True, kw_only=True)
class Live:
    clock: Clock
    sleep: Sleep
    tasks: Tasks
    hub: Hub = field(default_factory=Hub)
