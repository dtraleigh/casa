"""Why a worker task stopped early. Shared by worker.py and publish.py."""


class Stop(Exception):
    """The worker is shutting down."""


class Abandon(Exception):
    """The job was canceled, deleted, or moved on, mid-task."""
