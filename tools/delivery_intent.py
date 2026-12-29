"""Bind the delivery intent interpreter to the board's authorized ModelBest client."""

from core.models import MAPClient


def make_intent_model(key_file):
    return MAPClient(key_file, model="MiniCPM5-15B-A2.5B", timeout=6.0).complete_json
