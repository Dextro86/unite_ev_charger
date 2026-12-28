"""Modbus response classification across pymodbus versions.

pymodbus 3.17 dropped the importable ``ExceptionResponse`` class from
``pymodbus.pdu`` and returns a ``PDUexception`` instead. Both expose
``isError()``, which is what the client relies on now. These tests use real
pymodbus response objects so they run on the minimum supported version (3.8)
and on the latest release.
"""
from __future__ import annotations

import asyncio

import pytest

from uec import registers as R
from uec.modbus import WebastoModbus, WebastoModbusError


def _ok_response(registers=(16000,)):
    try:
        from pymodbus.pdu.register_message import ReadHoldingRegistersResponse as cls
    except ImportError:  # pymodbus >= 3.17
        from pymodbus.pdu.data_message import PDUreadHoldingRegisters as cls

        return cls(
            is_request=False,
            dev_id=1,
            address=0,
            count=len(registers),
            registers=list(registers),
        )
    return cls(registers=list(registers))


def _error_response():
    try:
        from pymodbus.pdu import ExceptionResponse as cls
    except ImportError:  # pymodbus >= 3.17
        from pymodbus.pdu import PDUexception as cls

        return cls(dev_id=1, function_code=0x83, exception_code=2)
    return cls(function_code=0x83, exception_code=2)


class _FakeClient:
    connected = True

    def __init__(self, response) -> None:
        self._response = response
        self.calls = 0

    async def read_holding_registers(self, **kwargs):
        self.calls += 1
        return self._response

    async def read_input_registers(self, **kwargs):
        self.calls += 1
        return self._response


def _client_with(response) -> WebastoModbus:
    client = WebastoModbus("127.0.0.1", port=502, unit_id=255)
    client._client = _FakeClient(response)
    return client


def test_raise_for_error_accepts_a_normal_response():
    WebastoModbus._raise_for_error(_ok_response(), "read")  # must not raise


def test_raise_for_error_rejects_a_modbus_exception_response():
    with pytest.raises(WebastoModbusError):
        WebastoModbus._raise_for_error(_error_response(), "read")


def test_raise_for_error_rejects_no_response():
    with pytest.raises(WebastoModbusError):
        WebastoModbus._raise_for_error(None, "read")


def test_try_read_optional_decodes_a_normal_response():
    client = _client_with(_ok_response([16000]))
    result = asyncio.run(client.try_read_optional(R.CURRENT_L1_A))
    assert result.value == 16.0
    assert result.transport_error is False
    assert client.stats.read_failures == 0


def test_try_read_optional_treats_an_exception_response_as_clean_refusal():
    client = _client_with(_error_response())
    result = asyncio.run(client.try_read_optional(R.CURRENT_L1_A))
    assert result.value is None
    assert result.transport_error is False
    assert client._client is not None  # the connection is kept
    assert client.stats.read_failures == 1


def test_read_block_raises_on_an_exception_response_and_drops_the_connection():
    client = _client_with(_error_response())
    with pytest.raises(WebastoModbusError):
        asyncio.run(client.read_holding_block(405, 1))
    assert client._client is None  # next poll reconnects
    assert client.stats.read_failures == 1
