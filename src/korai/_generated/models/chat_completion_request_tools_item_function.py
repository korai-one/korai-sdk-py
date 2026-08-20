from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, TypeVar

from attrs import define as _attrs_define
from attrs import field as _attrs_field

from ..types import UNSET, Unset

if TYPE_CHECKING:
    from ..models.chat_completion_request_tools_item_function_parameters import (
        ChatCompletionRequestToolsItemFunctionParameters,
    )


T = TypeVar("T", bound="ChatCompletionRequestToolsItemFunction")


@_attrs_define
class ChatCompletionRequestToolsItemFunction:
    """
    Attributes:
        name (str):
        description (str | Unset):
        parameters (ChatCompletionRequestToolsItemFunctionParameters | Unset): JSON Schema for the tool's arguments.
    """

    name: str
    description: str | Unset = UNSET
    parameters: ChatCompletionRequestToolsItemFunctionParameters | Unset = UNSET
    additional_properties: dict[str, Any] = _attrs_field(init=False, factory=dict)

    def to_dict(self) -> dict[str, Any]:
        name = self.name

        description = self.description

        parameters: dict[str, Any] | Unset = UNSET
        if not isinstance(self.parameters, Unset):
            parameters = self.parameters.to_dict()

        field_dict: dict[str, Any] = {}
        field_dict.update(self.additional_properties)
        field_dict.update(
            {
                "name": name,
            }
        )
        if description is not UNSET:
            field_dict["description"] = description
        if parameters is not UNSET:
            field_dict["parameters"] = parameters

        return field_dict

    @classmethod
    def from_dict(cls: type[T], src_dict: Mapping[str, Any]) -> T:
        from ..models.chat_completion_request_tools_item_function_parameters import (
            ChatCompletionRequestToolsItemFunctionParameters,
        )

        d = dict(src_dict)
        name = d.pop("name")

        description = d.pop("description", UNSET)

        _parameters = d.pop("parameters", UNSET)
        parameters: ChatCompletionRequestToolsItemFunctionParameters | Unset
        if isinstance(_parameters, Unset):
            parameters = UNSET
        else:
            parameters = ChatCompletionRequestToolsItemFunctionParameters.from_dict(_parameters)

        chat_completion_request_tools_item_function = cls(
            name=name,
            description=description,
            parameters=parameters,
        )

        chat_completion_request_tools_item_function.additional_properties = d
        return chat_completion_request_tools_item_function

    @property
    def additional_keys(self) -> list[str]:
        return list(self.additional_properties.keys())

    def __getitem__(self, key: str) -> Any:
        return self.additional_properties[key]

    def __setitem__(self, key: str, value: Any) -> None:
        self.additional_properties[key] = value

    def __delitem__(self, key: str) -> None:
        del self.additional_properties[key]

    def __contains__(self, key: str) -> bool:
        return key in self.additional_properties
