class BridgeError(Exception):
    """Fixed diagnostic codes are safe to show in the UI and journal."""

    def __init__(self, code, *, retry_after=0, permanent=False, uncertain=False, size=None):
        super().__init__(code)
        self.code = code
        self.retry_after = retry_after
        self.permanent = permanent
        self.uncertain = uncertain
        self.size = size
