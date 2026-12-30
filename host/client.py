"""Programmatic customer using only the same byte-frame transport as the CLI."""
from __future__ import annotations

from host.customer_protocol import REQUEST_BYTES, RESPONSE_BYTES, CustomerError, b64, decode, encode, fields


class Client:
    def __init__(self, transport):
        if not callable(transport):
            raise TypeError("byte-frame transport required")
        self._transport = transport

    def request(self, method, **params):
        raw = self._transport(encode({"version": 1, "method": method, "params": params}, REQUEST_BYTES))
        reply = fields(decode(raw, RESPONSE_BYTES), {"version", "ok", "result", "error"})
        if type(reply["version"]) is not int or reply["version"] != 1 or type(reply["ok"]) is not bool:
            raise CustomerError("invalid-response", "Customer transport returned an invalid response")
        if not reply["ok"]:
            fields(reply["error"], {"code", "message"})
            if reply["result"] is not None or any(type(reply["error"][key]) is not str for key in ("code", "message")):
                raise CustomerError("invalid-response", "Customer transport returned an invalid response")
            raise CustomerError(reply["error"]["code"], reply["error"]["message"])
        if reply["error"] is not None or type(reply["result"]) is not dict:
            raise CustomerError("invalid-response", "Customer transport returned an invalid response")
        return reply["result"]

    def status(self):
        return self.request("status")

    def read(self, path):
        return self.request("read", path=path)

    def put(self, path, data: bytes, executable: bool, *, expected_revision: int):
        if type(data) is not bytes:
            raise TypeError("exact file bytes required")
        return self.request("put", path=path, data=b64(data), executable=executable, expected_revision=expected_revision)

    def delete(self, path, *, expected_revision: int):
        return self.request("delete", path=path, expected_revision=expected_revision)

    def shell(self, script, paths, *, expected_revision: int):
        return self.request("shell", script=script, paths=paths, expected_revision=expected_revision)

    def freeze(self):
        return self.request("freeze")

    def evaluate(self, candidate):
        return self.request("evaluate", candidate=candidate)

    def progress(self, previous_receipt, current_receipt):
        return self.request("progress", previous_receipt=previous_receipt, current_receipt=current_receipt)

    def deliver(self, candidate, receipt):
        return self.request("deliver", candidate=candidate, receipt=receipt)

    def read_delivery(self, delivery):
        return self.request("read_delivery", delivery=delivery)

    def reconcile(self):
        return self.request("reconcile")
