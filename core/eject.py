import ctypes
import logging
import re
from ctypes import wintypes
from typing import Any

_GUID_DEVCLASS_DISKDRIVE = (
    0x4D36E967, 0xE325, 0x11CE,
    0xBF, 0xC1, 0x08, 0x00, 0x2B, 0xE1, 0x03, 0x18,
)
_DIGCF_PRESENT = 0x00000002
_SPDRP_PHYSICAL_DEVICE_OBJECT_NAME = 14
_CM_DRP_SERVICE = 0x00000004
_CR_SUCCESS = 0
logger = logging.getLogger("flint")

# Failures that usually mean Windows has not finished re-enumerating the
# device - which happens right after a write rewrites the partition table -
# rather than that the drive is truly gone. Callers may retry these after
# a short delay before reporting an error to the user.
TRANSIENT_FAILURES = frozenset({
    "drive not found in device list",
    "device not found",  # CM error 0x0D
})


class _SP_DEVINFO_DATA(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("ClassGuid", ctypes.c_ubyte * 16),
        ("DevInst", wintypes.DWORD),
        ("Reserved", ctypes.c_size_t),
    ]


def _guid_bytes(guid: tuple[int, ...]) -> Any:
    data = ctypes.c_ubyte * 16
    guid_bytes = _encode_guid(guid)
    return data.from_buffer_copy(guid_bytes)


def _encode_guid(guid: tuple[int, ...]) -> bytes:
    import struct

    data1, data2, data3, *rest = guid
    return (
        struct.pack("<IHH", data1, data2, data3)
        + bytes(rest)
    )


def _prep_setupapi() -> tuple[Any, Any]:
    setupapi = ctypes.windll.setupapi
    cfgmgr = ctypes.windll.cfgmgr32
    _SP_DEVINFO_PTR = ctypes.POINTER(_SP_DEVINFO_DATA)
    setupapi.SetupDiGetClassDevsW.restype = wintypes.HANDLE
    setupapi.SetupDiGetClassDevsW.argtypes = [
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD,
    ]
    setupapi.SetupDiEnumDeviceInfo.restype = wintypes.BOOL
    setupapi.SetupDiEnumDeviceInfo.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, _SP_DEVINFO_PTR,
    ]
    setupapi.SetupDiGetDeviceRegistryPropertyW.restype = wintypes.BOOL
    setupapi.SetupDiGetDeviceRegistryPropertyW.argtypes = [
        wintypes.HANDLE, _SP_DEVINFO_PTR, wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD), wintypes.LPWSTR, wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    setupapi.SetupDiDestroyDeviceInfoList.restype = wintypes.BOOL
    setupapi.SetupDiDestroyDeviceInfoList.argtypes = [wintypes.HANDLE]
    cfgmgr.CM_Locate_DevNodeW.restype = wintypes.DWORD
    cfgmgr.CM_Locate_DevNodeW.argtypes = [
        ctypes.POINTER(wintypes.DWORD), wintypes.LPCWSTR, wintypes.DWORD,
    ]
    cfgmgr.CM_Get_Parent.restype = wintypes.DWORD
    cfgmgr.CM_Get_Parent.argtypes = [
        ctypes.POINTER(wintypes.DWORD), wintypes.DWORD, wintypes.DWORD,
    ]
    cfgmgr.CM_Get_DevNode_Registry_PropertyW.restype = wintypes.DWORD
    cfgmgr.CM_Get_DevNode_Registry_PropertyW.argtypes = [
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.c_void_p,
        ctypes.POINTER(wintypes.DWORD),
        wintypes.DWORD,
    ]
    cfgmgr.CM_Request_Device_EjectW.restype = wintypes.DWORD
    cfgmgr.CM_Request_Device_EjectW.argtypes = [
        wintypes.DWORD, ctypes.c_void_p, wintypes.LPWSTR, wintypes.DWORD,
        wintypes.DWORD,
    ]
    return setupapi, cfgmgr


def _device_instance_id(target_index: int) -> str | None:
    """Resolve the PnP instance ID for a physical-drive number.

    The device object's name is not consistently ``HarddiskN\\DRN`` on
    Windows; some USB devices expose an opaque ``\\Device\\000000xx`` name.
    WMI's disk index and PnP instance ID provide the stable association.
    """
    from core import drives

    def _query() -> str | None:
        import wmi

        conn = wmi.WMI()
        expected = rf"\\.\PHYSICALDRIVE{target_index}".casefold()
        for disk in conn.Win32_DiskDrive():
            path = str(getattr(disk, "DeviceID", "") or "")
            try:
                index = int(disk.Index)
            except (AttributeError, TypeError, ValueError):
                continue
            if index != target_index or path.casefold() != expected:
                continue
            instance_id = str(getattr(disk, "PNPDeviceID", "") or "").strip()
            return instance_id or None
        return None

    try:
        return drives._run_wmi(_query)
    except Exception:
        logger.exception("could not resolve PnP identity for physical drive %s", target_index)
        return None


def _usb_storage_parent(cfgmgr: Any, devinst: int) -> int | None:
    parent = wintypes.DWORD()
    if cfgmgr.CM_Get_Parent(ctypes.byref(parent), devinst, 0) != _CR_SUCCESS:
        return None

    service = ctypes.create_unicode_buffer(256)
    service_type = wintypes.DWORD()
    size = wintypes.DWORD(ctypes.sizeof(service))
    result = cfgmgr.CM_Get_DevNode_Registry_PropertyW(
        parent.value,
        _CM_DRP_SERVICE,
        ctypes.byref(service_type),
        ctypes.byref(service),
        ctypes.byref(size),
        0,
    )
    if result != _CR_SUCCESS or service_type.value != 1:
        return None
    if service.value.casefold() not in {"usbstor", "uaspstor"}:
        return None
    return parent.value


def _request_eject(
    cfgmgr: Any, devinst: int, try_storage_parent: bool = True
) -> tuple[bool, str]:
    name_buf = ctypes.create_unicode_buffer(512)
    config_ret = cfgmgr.CM_Request_Device_EjectW(
        devinst,
        None,
        name_buf,
        len(name_buf),
        0,
    )
    if config_ret == _CR_SUCCESS:
        return True, "ejected"
    if config_ret == 0x17 and try_storage_parent:
        parent = _usb_storage_parent(cfgmgr, devinst)
        if parent is not None:
            return _request_eject(cfgmgr, parent, try_storage_parent=False)
    messages = {
        0x16: "device in use — close programs accessing the drive",
        0x17: "access denied — Windows refused the eject request",
        0x0D: "device not found",
        0x0E: "invalid device",
    }
    return False, messages.get(
        config_ret, f"eject failed (error 0x{config_ret:X})"
    )


def eject_drive(drive_path: str) -> tuple[bool, str]:
    """Safely eject a physical drive (\\\\.\\PHYSICALDRIVEn) using the
    standard Windows device-eject path. Returns (ok, message)."""
    prefix = "\\\\.\\PHYSICALDRIVE"
    upper = drive_path.upper()
    if not upper.startswith(prefix):
        return False, "eject is only supported for physical drives"
    number = upper[len(prefix):]
    if not number.isdigit():
        return False, "eject is only supported for physical drives"
    target_index = int(number)

    setupapi, cfgmgr = _prep_setupapi()
    instance_id = _device_instance_id(target_index)
    if instance_id:
        devinst = wintypes.DWORD()
        locate_ret = cfgmgr.CM_Locate_DevNodeW(
            ctypes.byref(devinst),
            instance_id,
            0,
        )
        if locate_ret == _CR_SUCCESS:
            return _request_eject(cfgmgr, devinst.value)

    class_guid = _guid_bytes(_GUID_DEVCLASS_DISKDRIVE)
    device_set = setupapi.SetupDiGetClassDevsW(
        ctypes.byref(class_guid),
        None,
        None,
        _DIGCF_PRESENT,
    )
    _INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
    if device_set == _INVALID_HANDLE_VALUE:
        return False, "could not enumerate disk devices"
    try:
        index = 0
        while True:
            data = _SP_DEVINFO_DATA()
            data.cbSize = ctypes.sizeof(data)
            if not setupapi.SetupDiEnumDeviceInfo(
                device_set, index, ctypes.byref(data)
            ):
                break
            index += 1
            buffer = ctypes.create_unicode_buffer(512)
            required = wintypes.DWORD()
            if not setupapi.SetupDiGetDeviceRegistryPropertyW(
                device_set,
                ctypes.byref(data),
                _SPDRP_PHYSICAL_DEVICE_OBJECT_NAME,
                None,
                buffer,
                ctypes.sizeof(buffer),
                ctypes.byref(required),
            ):
                continue
            parsed = re.match(
                r"\\Device\\Harddisk(\d+)\\DR", buffer.value
            )
            if not parsed or int(parsed.group(1)) != target_index:
                continue

            return _request_eject(cfgmgr, data.DevInst)
        return False, "drive not found in device list"
    finally:
        setupapi.SetupDiDestroyDeviceInfoList(device_set)
