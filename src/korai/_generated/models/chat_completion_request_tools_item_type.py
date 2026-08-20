from enum import Enum


class ChatCompletionRequestToolsItemType(str, Enum):
    FUNCTION = "function"

    def __str__(self) -> str:
        return str(self.value)
