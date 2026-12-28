"""One exception type with a machine-readable code, so the CLI always prints a clean JSON error."""


class ToolError(Exception):
    """A failure the caller should see as {"ok": false, "error": code, "message": ...}."""

    def __init__(self, code: str, message: str = "", **details):
        super().__init__(message or code)
        self.code = code
        self.message = message or code
        self.details = details

    def to_dict(self) -> dict:
        out = {"ok": False, "error": self.code, "message": self.message}
        if self.details:
            out["details"] = self.details
        return out


SIGNED_OUT = "signed_out"
SESSION_ENDED = "session_ended"
SESSION_ENDED_MESSAGE = (
    "Another TaxDome sign-in took this tool's session (TaxDome allows two per login). Ask the user "
    "to run taxdome_login. Do not open TaxDome in a browser instead."
)
REJECTED = "rejected"
CONFIRMATION_REQUIRED = "confirmation_required"
REFUSED = "refused"  # a write the tool will not make, e.g. deleting a proposal that isn't a draft
BUSY = "busy"
NOT_FOUND = "not_found"
AMBIGUOUS = "ambiguous"
SELECTOR_BROKEN = "selector_broken"
TIMEOUT = "timeout"
BAD_ARGS = "bad_args"
NOT_CONFIGURED = "not_configured"  # no portal address set yet
