from __future__ import annotations

import json
import re


class SentenceBuffer:
    def __init__(self):
        self.buffer = ""

    def feed(self, delta: str) -> list[str]:
        self.buffer += delta
        result = []
        while match := re.search(r"(?<=[.!?…])\s+|\n+", self.buffer):
            sentence = self.buffer[:match.start()].strip()
            self.buffer = self.buffer[match.end():]
            if sentence:
                result.append(sentence)
        return result

    def flush(self) -> str:
        sentence = self.buffer.strip()
        self.buffer = ""
        return sentence


def sse_json_lines(response):
    for line in response.iter_lines(decode_unicode=True):
        if not line or not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if payload == "[DONE]":
            return
        try:
            yield json.loads(payload)
        except json.JSONDecodeError:
            continue
