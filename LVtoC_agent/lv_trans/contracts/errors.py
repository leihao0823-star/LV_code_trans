"""Configuration boundary errors, shared by public and frozen views."""

from dataclasses import dataclass
from typing import Optional, Tuple

class ConversionConfigError(ValueError):
    """A configuration boundary rejected a field or selected source."""

    def __init__(self, message: str, *, code: str = "invalid_field") -> None:
        super().__init__(message)
        self.code = code


class ConversionBooleanError(ConversionConfigError):
    """A conversion boolean setting has an explicit non-boolean value."""


class InternalContractError(ValueError):
    """Invalid new internal data; never substitutes for legacy parsing."""


def require_text(value, name):
    if type(value) is not str or not value.strip() or '\x00' in value:
        raise InternalContractError('{} must be nonempty text without NUL'.format(name))


def require_choice(value, choices, name):
    if type(value) is not str or value not in choices:
        raise InternalContractError('Invalid {}'.format(name))


def require_count(value, name):
    if type(value) is not int or value < 0:
        raise InternalContractError('{} must be a nonnegative integer'.format(name))


def require_mapping(value, names):
    if type(value) is not dict or set(value) != set(names):
        raise InternalContractError('Internal fields must match the schema exactly')
    return value


def require_tuple(value, item_type, name, *, nonempty=False, unique=False):
    if type(value) is not tuple or (nonempty and not value):
        raise InternalContractError('{} must be an immutable tuple'.format(name))
    if any(type(item) is not item_type for item in value):
        raise InternalContractError('Invalid {}'.format(name))
    if unique and len(set(value)) != len(value):
        raise InternalContractError('{} must not contain duplicates'.format(name))


@dataclass(frozen=True)
class DomainDiagnostic:
    code: str
    stage: str
    scope: str
    retryability: str
    resource_health: str
    message_key: str
    details: Tuple[Tuple[str, int], ...] = ()
    cause_ref: Optional[str] = None

    def __post_init__(self):
        for name in ('code', 'stage', 'scope', 'message_key'):
            require_text(getattr(self, name), name)
        require_choice(self.retryability, ('retryable', 'not_retryable', 'unknown'), 'retryability')
        require_choice(self.resource_health, ('healthy', 'pending', 'unknown'), 'resource_health')
        if type(self.details) is not tuple:
            raise InternalContractError('Diagnostic details must be immutable')
        keys = []
        for item in self.details:
            if type(item) is not tuple or len(item) != 2:
                raise InternalContractError('Invalid diagnostic detail')
            require_choice(item[0], ('count', 'limit', 'actual', 'attempts', 'bytes', 'characters'), 'detail')
            require_count(item[1], item[0])
            keys.append(item[0])
        if len(set(keys)) != len(keys):
            raise InternalContractError('Duplicate diagnostic detail')
        if self.cause_ref is not None:
            require_text(self.cause_ref, 'cause_ref')

    def to_dict(self):
        return {'code': self.code, 'stage': self.stage, 'scope': self.scope,
                'retryability': self.retryability, 'resource_health': self.resource_health,
                'message_key': self.message_key, 'details': dict(self.details),
                'cause_ref': self.cause_ref}

    @classmethod
    def from_dict(cls, value):
        require_mapping(value, ('code', 'stage', 'scope', 'retryability', 'resource_health',
                                'message_key', 'details', 'cause_ref'))
        if type(value['details']) is not dict:
            raise InternalContractError('Diagnostic details must be a mapping')
        return cls(value['code'], value['stage'], value['scope'], value['retryability'],
                   value['resource_health'], value['message_key'],
                   tuple(value['details'].items()), value['cause_ref'])
