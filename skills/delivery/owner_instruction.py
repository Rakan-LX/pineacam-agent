"""Compatibility entry point for the receipt-polling delivery inbox."""

from skills.delivery.intent import interpret_owner_instruction


def owner_instruction(text, model=None):
    """Expose the legacy inbox's task and control status vocabulary."""
    intent = interpret_owner_instruction(text, model)
    return {"dropoff": "ready", "start": "start", "stop": "stop", "cancel": "cancelled"}.get(intent.kind)
