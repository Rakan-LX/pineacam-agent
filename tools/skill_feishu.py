"""Authenticate the one AGENT app's owner, ignoring any wrapped CLI input or model text."""

import http.client
import json
import time

from core.permissions import OwnerMessage
from tools.delivery_inbox import _event
from tools.feishu import _is_id


def feishu(method, path, *, data=None, token=None):
    client = http.client.HTTPSConnection("open.feishu.cn", timeout=7)
    try:
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = "Bearer " + token
        client.request(method, "/open-apis/" + path, json.dumps(data) if data else None, headers)
        response = client.getresponse()
        body = response.read(131073)
        if len(body) > 131072:
            raise ValueError("oversize Feishu response")
        result = json.loads(body)
        if response.status != 200 or result.get("code") != 0:
            raise ValueError("Feishu verification failed")
        return result
    finally:
        client.close()


class OwnerLookup:
    """The runner supplies authenticated P2P context. Verify the original again by message ID."""

    def __init__(self, app, *, request=feishu, clock=time.time):
        self.app = app
        self.request = request
        self.clock = clock
        self._token = None
        self._until = 0

    def lookup(self, reference):
        if (not isinstance(reference, dict)
                or set(reference) != {"app_id", "sender_id", "chat_id", "message_id"}
                or reference["app_id"] != self.app["app_id"] or reference["sender_id"] != self.app["owner"]
                or not _is_id(reference["chat_id"], "oc_") or not _is_id(reference["message_id"], "om_")):
            raise PermissionError
        mid = reference["message_id"]
        if self.clock() >= self._until:
            response = self.request("POST", "auth/v3/tenant_access_token/internal",
                                    data={k: self.app[k] for k in ("app_id", "app_secret")})
            self._token = response["tenant_access_token"]
            self._until = self.clock() + max(0, min(7200, response["expire"]) - 120)
        try:
            item, = self.request("GET", "im/v1/messages/" + mid, token=self._token)["data"]["items"]
        except Exception:
            self._until = 0
            raise
        at = int(item["create_time"])
        event = _event(item, mid, at)
        if (event is None or item.get("deleted") is not False or item.get("updated") is not False
                or event["sender_type"] != "user" or event["sender_id"] != self.app["owner"]
                or event["chat_id"] != reference["chat_id"] or event["chat_type"] != "p2p"
                or not 0 <= self.clock() - at / 1000 < 300 or type(event["content"]) is not str
                or not event["content"].strip() or "\0" in event["content"]):
            raise PermissionError
        return OwnerMessage(mid, event["sender_id"], event["chat_id"], "p2p", event["content"])
