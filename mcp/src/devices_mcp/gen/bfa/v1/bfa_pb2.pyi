from google.protobuf.internal import enum_type_wrapper as _enum_type_wrapper
from google.protobuf import descriptor as _descriptor
from google.protobuf import message as _message
from typing import ClassVar as _ClassVar, Optional as _Optional, Union as _Union

DESCRIPTOR: _descriptor.FileDescriptor

class GetDeviceRequest(_message.Message):
    __slots__ = ("device_id",)
    DEVICE_ID_FIELD_NUMBER: _ClassVar[int]
    device_id: str
    def __init__(self, device_id: _Optional[str] = ...) -> None: ...

class Device(_message.Message):
    __slots__ = ("device_id", "name", "site", "status")
    DEVICE_ID_FIELD_NUMBER: _ClassVar[int]
    NAME_FIELD_NUMBER: _ClassVar[int]
    SITE_FIELD_NUMBER: _ClassVar[int]
    STATUS_FIELD_NUMBER: _ClassVar[int]
    device_id: str
    name: str
    site: str
    status: str
    def __init__(self, device_id: _Optional[str] = ..., name: _Optional[str] = ..., site: _Optional[str] = ..., status: _Optional[str] = ...) -> None: ...

class RebootDeviceRequest(_message.Message):
    __slots__ = ("device_id",)
    DEVICE_ID_FIELD_NUMBER: _ClassVar[int]
    device_id: str
    def __init__(self, device_id: _Optional[str] = ...) -> None: ...

class GetOperationStatusRequest(_message.Message):
    __slots__ = ("correlation_id",)
    CORRELATION_ID_FIELD_NUMBER: _ClassVar[int]
    correlation_id: str
    def __init__(self, correlation_id: _Optional[str] = ...) -> None: ...

class OperationResult(_message.Message):
    __slots__ = ("correlation_id", "status", "operation", "resource_id", "detail")
    class Status(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
        __slots__ = ()
        STATUS_UNSPECIFIED: _ClassVar[OperationResult.Status]
        STATUS_SUCCEEDED: _ClassVar[OperationResult.Status]
        STATUS_FAILED: _ClassVar[OperationResult.Status]
        STATUS_PROCESSING: _ClassVar[OperationResult.Status]
        STATUS_UNKNOWN: _ClassVar[OperationResult.Status]
    STATUS_UNSPECIFIED: OperationResult.Status
    STATUS_SUCCEEDED: OperationResult.Status
    STATUS_FAILED: OperationResult.Status
    STATUS_PROCESSING: OperationResult.Status
    STATUS_UNKNOWN: OperationResult.Status
    CORRELATION_ID_FIELD_NUMBER: _ClassVar[int]
    STATUS_FIELD_NUMBER: _ClassVar[int]
    OPERATION_FIELD_NUMBER: _ClassVar[int]
    RESOURCE_ID_FIELD_NUMBER: _ClassVar[int]
    DETAIL_FIELD_NUMBER: _ClassVar[int]
    correlation_id: str
    status: OperationResult.Status
    operation: str
    resource_id: str
    detail: str
    def __init__(self, correlation_id: _Optional[str] = ..., status: _Optional[_Union[OperationResult.Status, str]] = ..., operation: _Optional[str] = ..., resource_id: _Optional[str] = ..., detail: _Optional[str] = ...) -> None: ...
