"""Model-specific formatting for the same structured SIMPLE action contract."""

from dataclasses import dataclass


@dataclass(frozen=True)
class SimpleModelAdapter:
    name: str
    format_note: str = ""

    def prepare(self, payload):
        if not self.format_note:
            return payload
        messages = [
            {**message, "content": message["content"] + self.format_note}
            if message["role"] == "system" else message
            for message in payload["messages"]
        ]
        return {**payload, "messages": messages}

    def prepare_messages(self, messages):
        from dataclasses import replace

        if not self.format_note:
            return messages
        return tuple(replace(message, content=message.content + self.format_note)
                     if message.role == "system" else message for message in messages)


ADAPTERS = {
    "simple-json/1": SimpleModelAdapter("simple-json/1"),
    "sera-simple-json/1": SimpleModelAdapter(
        "sera-simple-json/1",
        "\nUse the Ollama JSON schema for one action. Emit the object directly, with no Hermes tool-call "
        "tags or Markdown. Treat the latest ACI observation as the current file state.",
    ),
}
