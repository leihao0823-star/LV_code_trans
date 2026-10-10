"""Offline COM sentinels and owning-STA fixtures for the formal test suite."""
from __future__ import annotations

import sys
import threading
from types import SimpleNamespace

import pytest


@pytest.fixture(autouse=True)
def no_real_labview_com(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("Offline tests must explicitly fake COM; real activation/attachment is forbidden")
    monkeypatch.setitem(sys.modules, "pythoncom", SimpleNamespace(
        COINIT_APARTMENTTHREADED=2, IID_IDispatch="fake-dispatch-iid",
        CoInitialize=forbidden, CoInitializeEx=forbidden, CoUninitialize=forbidden,
        CLSIDFromProgID=forbidden, GetActiveObject=forbidden, CoCreateInstance=forbidden,
        PumpWaitingMessages=lambda: None,
    ))


@pytest.fixture
def fake_sta_binding(monkeypatch):
    """Fake the binding adapter, not the queue/deadlines/STA lifecycle."""
    from lv_trans.bridge import client, com_binding
    events, clients, applications = [], [], []
    pythoncom = sys.modules["pythoncom"]
    monkeypatch.setattr(pythoncom, "CoInitializeEx", lambda flag: events.append(("init", threading.get_ident())))
    monkeypatch.setattr(pythoncom, "CoUninitialize", lambda: events.append(("uninit", threading.get_ident())))
    original_init = client.ViAdvisorClient.__init__

    def initialize(self, *args, **kwargs):
        original_init(self, *args, **kwargs)
        clients.append(self)
    monkeypatch.setattr(client.ViAdvisorClient, "__init__", initialize)
    observation = com_binding.ProcessObservation(41, 123, "fake/LabVIEW.exe")
    monkeypatch.setattr(com_binding, "verify_observation", lambda row, checkpoint: checkpoint())
    monkeypatch.setattr(client, "_win32com_client", lambda: SimpleNamespace(
        dynamic=SimpleNamespace(Dispatch=lambda value: value)))

    def install(application=None, *, binder=None):
        if application is not None:
            applications.append(application)
        def bind(**kwargs):
            kwargs["checkpoint"]()
            events.append(("attach", threading.get_ident()))
            if binder is not None:
                value = binder()
            else:
                value = applications[-1]
            kwargs["checkpoint"]()
            return com_binding.BoundApplication(value, observation, {"binding_mode": com_binding.BINDING_MODE})
        monkeypatch.setattr(com_binding, "attach_existing_application", bind)
        return events

    yield install
    for advisor in clients:
        advisor.close()
        assert advisor._sta_session.close(1), "fake blocked calls must be released by their test"
