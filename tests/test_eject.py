"""Comprehensive tests for core.eject.

The GUID/struct helpers are tested directly; ``eject_drive`` is driven
end-to-end against a fake ``ctypes.windll`` so the Windows SetupAPI and
CfgMgr32 calls are exercised without touching a real device. The fakes
record the arguments Windows would see and can return any CM error code,
which covers the whole message/error mapping and the guarantee that the
device-info handle is always released.
"""

import ctypes
import struct
import types
from ctypes import wintypes

import pytest

from core import eject
from core.eject import _encode_guid, _guid_bytes

# ---------------------------------------------------------------------------
# fakes for the Windows APIs
# ---------------------------------------------------------------------------


class _FakeFunc:
    """Callable stand-in for a Win32 function that accepts restype/argtypes."""

    def __init__(self, impl=None):
        self.impl = impl
        self.restype = None
        self.argtypes = None

    def __call__(self, *args):
        if self.impl is None:
            return 0
        return self.impl(*args)


class _FakeSetupApi:
    """Minimal SetupDi* surface matching what eject_drive calls.

    ``entries`` is a list of ``(DevInst, physical device object name)`` in
    enumeration order; enumeration stops one index past the end, exactly
    like the real API.
    """

    def __init__(self, entries=(), *, handle=1, property_failures=0):
        self.entries = list(entries)
        self.handle = handle
        self.property_failures = property_failures
        self.destroyed = []
        self.enum_calls = 0
        self.class_devs_args = None
        self.SetupDiGetClassDevsW = _FakeFunc(self._class_devs)
        self.SetupDiEnumDeviceInfo = _FakeFunc(self._enumerate)
        self.SetupDiGetDeviceRegistryPropertyW = _FakeFunc(self._property)
        self.SetupDiDestroyDeviceInfoList = _FakeFunc(self._destroy)

    def _class_devs(self, class_guid, enumerator, parent, flags):
        self.class_devs_args = (class_guid, enumerator, parent, flags)
        return self.handle

    def _enumerate(self, handle, index, info_ptr):
        self.enum_calls += 1
        if index >= len(self.entries):
            return 0
        _info(info_ptr).DevInst = self.entries[index][0]
        return 1

    def _property(self, handle, info_ptr, prop, reg_type, buffer, size, required):
        if self.property_failures:
            self.property_failures -= 1
            return 0
        names = dict(self.entries)
        buffer.value = names.get(_info(info_ptr).DevInst, "")
        # SetupAPI hands us a byref(DWORD); write through the pointer.
        ctypes.cast(required, ctypes.POINTER(wintypes.DWORD)).contents.value = (
            len(buffer.value) + 1
        )
        return 1

    def _destroy(self, handle):
        self.destroyed.append(handle)
        return 1


class _FakeCfgmgr:
    """Records device lookup/eject calls and returns chosen CM codes."""

    def __init__(
        self, ret=0, locate_ret=0, devinst=11, parent_devinst=None,
        parent_service="", eject_returns=None,
    ):
        self.ret = ret
        self.locate_ret = locate_ret
        self.devinst = devinst
        self.parent_devinst = parent_devinst
        self.parent_service = parent_service
        self.eject_returns = list(eject_returns or [])
        self.calls = []
        self.locate_calls = []
        self.parent_calls = []
        self.property_calls = []
        self.CM_Locate_DevNodeW = _FakeFunc(self._locate)
        self.CM_Get_Parent = _FakeFunc(self._get_parent)
        self.CM_Get_DevNode_Registry_PropertyW = _FakeFunc(
            self._get_registry_property
        )
        self.CM_Request_Device_EjectW = _FakeFunc(self._eject)

    def _locate(self, devinst_ptr, instance_id, flags):
        self.locate_calls.append((instance_id, flags))
        if self.locate_ret == 0:
            ctypes.cast(
                devinst_ptr, ctypes.POINTER(wintypes.DWORD)
            ).contents.value = self.devinst
        return self.locate_ret

    def _get_parent(self, parent_ptr, devinst, flags):
        self.parent_calls.append((devinst, flags))
        if self.parent_devinst is None:
            return 0x0D
        ctypes.cast(
            parent_ptr, ctypes.POINTER(wintypes.DWORD)
        ).contents.value = self.parent_devinst
        return 0

    def _get_registry_property(
        self, devinst, prop, reg_type_ptr, buffer_ptr, size_ptr, flags
    ):
        self.property_calls.append((devinst, prop, flags))
        if devinst != self.parent_devinst or not self.parent_service:
            return 0x0D
        ctypes.cast(
            reg_type_ptr, ctypes.POINTER(wintypes.DWORD)
        ).contents.value = 1
        buffer = ctypes.cast(
            buffer_ptr, ctypes.POINTER(ctypes.c_wchar * 256)
        ).contents
        buffer.value = self.parent_service
        ctypes.cast(
            size_ptr, ctypes.POINTER(wintypes.DWORD)
        ).contents.value = len(self.parent_service) + 1
        return 0

    def _eject(self, devinst, veto, name_buf, name_size, flags):
        self.calls.append(
            {
                "devinst": devinst,
                "veto": veto,
                "name_size": name_size,
                "flags": flags,
            }
        )
        if self.eject_returns:
            return self.eject_returns.pop(0)
        return self.ret


def _info(ptr):
    return ctypes.cast(ptr, ctypes.POINTER(eject._SP_DEVINFO_DATA)).contents


def _install(monkeypatch, setupapi, cfgmgr):
    fake_windll = types.SimpleNamespace(setupapi=setupapi, cfgmgr32=cfgmgr)
    monkeypatch.setattr(ctypes, "windll", fake_windll, raising=False)


@pytest.fixture()
def api(monkeypatch):
    """Install a fake SetupAPI/CfgMgr32 pair; returns both for assertions."""
    monkeypatch.setattr(eject, "_device_instance_id", lambda _index: None)

    def install(
        *entries, ret=0, handle=1, property_failures=0,
        locate_ret=0, devinst=11, parent_devinst=None,
        parent_service="", eject_returns=None,
    ):
        setupapi = _FakeSetupApi(
            entries, handle=handle, property_failures=property_failures
        )
        cfgmgr = _FakeCfgmgr(
            ret,
            locate_ret,
            devinst,
            parent_devinst,
            parent_service,
            eject_returns,
        )
        _install(monkeypatch, setupapi, cfgmgr)
        return setupapi, cfgmgr

    return install


# ---------------------------------------------------------------------------
# GUID / constants
# ---------------------------------------------------------------------------


def test_diskdrive_class_guid_bytes_match_the_windows_sdk():
    assert eject._GUID_DEVCLASS_DISKDRIVE == (
        0x4D36E967, 0xE325, 0x11CE, 0xBF, 0xC1, 0x08, 0x00, 0x2B, 0xE1, 0x03,
        0x18,
    )
    assert _encode_guid(eject._GUID_DEVCLASS_DISKDRIVE) == bytes.fromhex(
        "67e9364d25e3ce11bfc108002be10318"
    )


def test_win32_constants_match_the_documented_values():
    assert eject._DIGCF_PRESENT == 0x2
    assert eject._SPDRP_PHYSICAL_DEVICE_OBJECT_NAME == 14
    assert eject._CR_SUCCESS == 0


def test_transient_failures_are_exactly_the_reenumeration_messages():
    """Only these two may be retried; everything else is a real failure."""
    assert eject.TRANSIENT_FAILURES == frozenset(
        {"drive not found in device list", "device not found"}
    )


def test_encode_guid_known_value():
    guid = (0x12345678, 0xABCD, 0xEF01, 0x23, 0x45, 0x67, 0x89, 0xAB, 0xCD,
            0xEF, 0x01)
    result = _encode_guid(guid)
    assert isinstance(result, bytes)
    assert len(result) == 16


def test_encode_guid_uses_little_endian_for_the_first_three_fields():
    encoded = _encode_guid((1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11))
    assert encoded == struct.pack("<IHH8B", 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11)


def test_encode_guid_roundtrip():
    original = (0x01020304, 0x0506, 0x0708, 0x09, 0x0A, 0x0B, 0x0C, 0x0D,
                0x0E, 0x0F, 0x10)
    decoded = struct.unpack_from("<IHH8B", _encode_guid(original))
    assert decoded[:3] == original[:3]
    assert list(decoded[3:]) == list(original[3:])


def test_encode_guid_all_zeros():
    assert _encode_guid((0,) * 11) == b"\x00" * 16


def test_encode_guid_all_ones():
    assert _encode_guid((0xFFFFFFFF, 0xFFFF, 0xFFFF) + (0xFF,) * 8) == (
        b"\xff" * 16
    )


def test_guid_bytes_returns_a_16_byte_array():
    result = _guid_bytes((1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11))
    assert len(result) == 16
    assert bytes(result) == _encode_guid((1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11))


def test_devinfo_struct_layout_matches_the_sdk():
    """cbSize must describe the struct the driver expects."""
    size = ctypes.sizeof(eject._SP_DEVINFO_DATA)
    expected = 24 if ctypes.sizeof(ctypes.c_void_p) == 4 else 32
    assert size == expected
    data = eject._SP_DEVINFO_DATA()
    data.cbSize = size
    assert data.cbSize == expected


# ---------------------------------------------------------------------------
# eject_drive: input validation (no Win32 call at all)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "path",
    [
        r"C:\some\file.bin",
        r"\\.\PHYSICALDRIVE",
        r"\\.\PHYSICALDRIVEX",
        r"\\.\Harddisk3",
        r"\\.\C:",
        "",
    ],
)
def test_eject_rejects_non_physical_paths(monkeypatch, path):
    called = []
    monkeypatch.setattr(
        eject, "_prep_setupapi", lambda: called.append(1)
    )
    assert eject.eject_drive(path) == (
        False,
        "eject is only supported for physical drives",
    )
    assert called == [], "Win32 must not be touched for an invalid path"


def test_eject_rejects_none():
    with pytest.raises(AttributeError):
        # drive_path.upper() on None: documented as a programming error,
        # the UI always passes a physical path string.
        eject.eject_drive(None)


# ---------------------------------------------------------------------------
# eject_drive: success path
# ---------------------------------------------------------------------------


def test_eject_success_targets_the_matching_disk(api):
    setupapi, cfgmgr = api(
        (7, r"\Device\Harddisk9\DR9"),
        (11, r"\Device\Harddisk3\DR3"),
    )
    assert eject.eject_drive(r"\\.\PHYSICALDRIVE3") == (True, "ejected")

    assert cfgmgr.calls == [
        {"devinst": 11, "veto": None, "name_size": 512, "flags": 0}
    ]
    assert setupapi.destroyed == [setupapi.handle]


def test_eject_uses_wmi_pnp_identity_when_device_object_name_is_opaque(
    api, monkeypatch
):
    setupapi, cfgmgr = api()
    instance_id = r"USBSTOR\DISK&VEN_HP&PROD_V220W\AA08000000012551&0"
    monkeypatch.setattr(
        eject, "_device_instance_id", lambda index: instance_id
    )

    assert eject.eject_drive(r"\\.\PHYSICALDRIVE2") == (True, "ejected")
    assert cfgmgr.locate_calls == [(instance_id, 0)]
    assert cfgmgr.calls[0]["devinst"] == cfgmgr.devinst
    assert setupapi.enum_calls == 0


def test_eject_retries_usb_storage_parent_after_child_access_denied(
    api, monkeypatch
):
    setupapi, cfgmgr = api(
        devinst=11,
        parent_devinst=22,
        parent_service="USBSTOR",
        eject_returns=[0x17, 0],
    )
    instance_id = r"USBSTOR\DISK&VEN_HP&PROD_V220W\AA08000000012551&0"
    monkeypatch.setattr(
        eject, "_device_instance_id", lambda _index: instance_id
    )

    assert eject.eject_drive(r"\\.\PHYSICALDRIVE2") == (True, "ejected")
    assert [call["devinst"] for call in cfgmgr.calls] == [11, 22]
    assert cfgmgr.parent_calls == [(11, 0)]
    assert cfgmgr.property_calls == [(22, eject._CM_DRP_SERVICE, 0)]
    assert setupapi.enum_calls == 0


def test_eject_does_not_retry_non_storage_parent_after_access_denied(
    api, monkeypatch
):
    setupapi, cfgmgr = api(
        devinst=11,
        parent_devinst=22,
        parent_service="USBHUB3",
        ret=0x17,
    )
    instance_id = r"USBSTOR\DISK&VEN_HP&PROD_V220W\AA08000000012551&0"
    monkeypatch.setattr(
        eject, "_device_instance_id", lambda _index: instance_id
    )

    assert eject.eject_drive(r"\\.\PHYSICALDRIVE2") == (
        False,
        "access denied — Windows refused the eject request",
    )
    assert [call["devinst"] for call in cfgmgr.calls] == [11]
    assert cfgmgr.property_calls == [(22, eject._CM_DRP_SERVICE, 0)]
    assert setupapi.enum_calls == 0


def test_device_instance_id_matches_physical_index_and_path(monkeypatch):
    from core import drives

    conn = types.SimpleNamespace(
        Win32_DiskDrive=lambda: [
            types.SimpleNamespace(
                Index=7,
                DeviceID=r"\\.\PHYSICALDRIVE7",
                PNPDeviceID="wrong-device",
            ),
            types.SimpleNamespace(
                Index=2,
                DeviceID=r"\\.\PHYSICALDRIVE2",
                PNPDeviceID="expected-device",
            ),
        ]
    )
    monkeypatch.setattr(drives.wmi, "WMI", lambda: conn)
    monkeypatch.setattr(drives, "_run_wmi", lambda operation: operation())

    assert eject._device_instance_id(2) == "expected-device"


def test_eject_accepts_lowercase_and_leading_zeros(api):
    _, cfgmgr = api((5, r"\Device\Harddisk7\DR7"))
    assert eject.eject_drive(r"\\.\physicaldrive007") == (True, "ejected")
    assert cfgmgr.calls[0]["devinst"] == 5


def test_eject_uses_the_first_matching_device(api):
    _, cfgmgr = api(
        (1, r"\Device\Harddisk3\DR3"),
        (2, r"\Device\Harddisk3\DR3"),
    )
    assert eject.eject_drive(r"\\.\PHYSICALDRIVE3")[0] is True
    assert [call["devinst"] for call in cfgmgr.calls] == [1]


def test_eject_skips_devices_for_other_disk_numbers(api):
    _, cfgmgr = api(
        (1, r"\Device\Harddisk0\DR0"),
        (2, r"\Device\Harddisk33\DR33"),
        (3, r"\Device\Harddisk3\DR3"),
    )
    assert eject.eject_drive(r"\\.\PHYSICALDRIVE3")[0] is True
    assert [call["devinst"] for call in cfgmgr.calls] == [3]


def test_eject_skips_names_that_are_not_physical_disk_objects(api):
    _, cfgmgr = api(
        (1, r"\Device\CdRom0"),
        (2, r"\Device\Harddisk3"),  # no \DR suffix: not a disk instance
        (3, r"\Device\Harddisk3\DR3"),
    )
    assert eject.eject_drive(r"\\.\PHYSICALDRIVE3")[0] is True
    assert [call["devinst"] for call in cfgmgr.calls] == [3]


def test_eject_skips_bad_property_reads_without_aborting(api):
    setupapi, cfgmgr = api(
        (1, r"\Device\Harddisk3\DR3"),
        (2, r"\Device\Harddisk3\DR3"),
        property_failures=1,
    )
    assert eject.eject_drive(r"\\.\PHYSICALDRIVE3")[0] is True
    # The unreadable first entry is skipped, not fatal: enumeration moves on.
    assert [call["devinst"] for call in cfgmgr.calls] == [2]
    assert setupapi.enum_calls == 2


def test_eject_enumerates_present_disk_devices_only(api):
    setupapi, _ = api((1, r"\Device\Harddisk1\DR1"))
    eject.eject_drive(r"\\.\PHYSICALDRIVE1")

    class_guid, enumerator, parent, flags = setupapi.class_devs_args
    assert flags == eject._DIGCF_PRESENT
    assert enumerator is None and parent is None
    assert bytes(
        ctypes.cast(
            class_guid, ctypes.POINTER(ctypes.c_ubyte * 16)
        ).contents
    ) == _encode_guid(eject._GUID_DEVCLASS_DISKDRIVE)


def test_eject_stops_enumerating_at_the_end_of_the_list(api):
    setupapi, _ = api((1, r"\Device\Harddisk1\DR1"), (2, r"\Device\Harddisk2\DR2"))
    eject.eject_drive(r"\\.\PHYSICALDRIVE2")
    assert setupapi.enum_calls == 2


# ---------------------------------------------------------------------------
# eject_drive: failure paths
# ---------------------------------------------------------------------------


def test_eject_reports_an_unavailable_device_set(api):
    setupapi, cfgmgr = api(handle=ctypes.c_void_p(-1).value)
    assert eject.eject_drive(r"\\.\PHYSICALDRIVE3") == (
        False,
        "could not enumerate disk devices",
    )
    assert setupapi.destroyed == []
    assert cfgmgr.calls == []


def test_eject_reports_a_drive_missing_from_the_device_list(api):
    setupapi, cfgmgr = api((1, r"\Device\Harddisk0\DR0"))
    assert eject.eject_drive(r"\\.\PHYSICALDRIVE3") == (
        False,
        "drive not found in device list",
    )
    assert cfgmgr.calls == []
    assert setupapi.destroyed == [setupapi.handle]


@pytest.mark.parametrize(
    "code,message",
    [
        (0x16, "device in use \u2014 close programs accessing the drive"),
        (0x17, "access denied \u2014 Windows refused the eject request"),
        (0x0D, "device not found"),
        (0x0E, "invalid device"),
        (0x99, "eject failed (error 0x99)"),
        (0xAB, "eject failed (error 0xAB)"),
        (1, "eject failed (error 0x1)"),
    ],
)
def test_eject_maps_cm_error_codes_to_messages(api, code, message):
    setupapi, _ = api((4, r"\Device\Harddisk3\DR3"), ret=code)
    assert eject.eject_drive(r"\\.\PHYSICALDRIVE3") == (False, message)
    assert setupapi.destroyed == [setupapi.handle]


def test_eject_only_retryable_codes_are_transient(api):
    """Everything the mapping can produce must classify correctly for UI."""
    _, _ = api((4, r"\Device\Harddisk3\DR3"), ret=0x16)
    ok, message = eject.eject_drive(r"\\.\PHYSICALDRIVE3")
    assert ok is False
    assert message not in eject.TRANSIENT_FAILURES

    _, _ = api((4, r"\Device\Harddisk3\DR3"), ret=0x0D)
    ok, message = eject.eject_drive(r"\\.\PHYSICALDRIVE3")
    assert (ok, message) == (False, "device not found")
    assert message in eject.TRANSIENT_FAILURES


def test_eject_missing_drive_message_is_transient():
    """A miss right after a write is Windows re-enumerating, not an error."""
    assert "drive not found in device list" in eject.TRANSIENT_FAILURES
