"""Nominal resource-owner opt-in and neutral conversion producer port."""
from abc import ABC, abstractmethod
from typing import Protocol


class ResourceOwnerProvider(ABC):
    def requires_resource(self, name):
        """Unknown adapters retain the physical-owner gate for COM tools."""
        return True

    @abstractmethod
    def resource_owner(self):
        """Return the existing physical owner, never create a replacement."""
        raise NotImplementedError

    @abstractmethod
    def owner_resources(self):
        """Return the host-lifetime resource ledger."""
        raise NotImplementedError


class ResourceOwner(ABC):
    @abstractmethod
    def resource_observation(self):
        raise NotImplementedError

    @abstractmethod
    def resource_ledger(self):
        raise NotImplementedError

    @abstractmethod
    def request_cancel(self):
        raise NotImplementedError

    def resource_identity(self):
        return self

    def capture_resource_cancel(self):
        """Freeze an operation-specific stop callback, or explicitly return None."""
        return None


class ExecutionContextConsumer(ABC):
    @abstractmethod
    def bind_execution_context(self, context):
        raise NotImplementedError


class ConversionProducer(Protocol):
    def produce(self, request, context):
        ...


class ConversionApplicationConsumer(ABC):
    @abstractmethod
    def bind_conversion_application(self, application):
        raise NotImplementedError
