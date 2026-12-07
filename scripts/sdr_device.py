#!/usr/bin/env python3
"""
RTL-SDR discovery and selection for NOAA Weather Radio.

Talks to librtlsdr directly (via ctypes), so it sees exactly the same devices,
in the same order, as rtl_fm does.

    sdr_device.py list
        Show every RTL-SDR on the USB bus with its serial number. Safe to run
        while the service is using the dongle.

    sdr_device.py resolve [--serial S] [--index N]
        Find the configured dongle (RTL_SDR_SERIAL if set, otherwise
        RTL_SDR_DEVICE_INDEX), confirm it can really be opened, and print its
        current device index on stdout. Diagnostics go to stderr.

Exit codes for `resolve`:
    0  ready: the device index is printed on stdout
    1  the device is not on the USB bus (yet)
    2  the device is on the bus but could not be opened
    3  configuration or installation problem
"""

import argparse
import contextlib
import ctypes
import ctypes.util
import os
import stat
import sys
import tempfile
from dataclasses import dataclass
from typing import List, Optional, Tuple

READY, ABSENT, UNAVAILABLE, CONFIG_ERROR = 0, 1, 2, 3

USB_DEV_DIR = "/dev/bus/usb"
SYSFS_USB_DEVICES = "/sys/bus/usb/devices"

LIBUSB_ERRORS = {
    -1: "I/O error",
    -3: "access denied",
    -4: "no such device",
    -5: "not found",
    -6: "device busy (already in use by another program)",
    -12: "operation not supported",
}

STALE_DEV_HINT = (
    "If the dongle (or its USB hub) was unplugged or power-cycled after the "
    "container started, the container may be looking at a stale /dev: "
    "bind-mount /dev/bus/usb into the container (see docker-compose.yml)."
)


@dataclass
class Device:
    index: int
    name: str
    manufacturer: str = ""
    product: str = ""
    serial: Optional[str] = None  # None if the USB strings could not be read
    error: int = 0  # libusb error from reading the strings, if any

    def describe(self) -> str:
        label = " ".join(p for p in (self.manufacturer, self.product) if p) or self.name
        serial = self.serial if self.serial is not None else "unknown"
        return f"#{self.index} ({label}, serial {serial})"


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def libusb_error(code: int) -> str:
    return f"{LIBUSB_ERRORS.get(code, 'error')} ({code})"


# ---------------------------------------------------------------------------
# librtlsdr
# ---------------------------------------------------------------------------


def load_librtlsdr() -> ctypes.CDLL:
    candidates = []
    found = ctypes.util.find_library("rtlsdr")
    if found:
        candidates.append(found)
    candidates += ["librtlsdr.so.0", "librtlsdr.so.2", "librtlsdr.so"]

    for name in candidates:
        try:
            lib = ctypes.CDLL(name)
            break
        except OSError:
            continue
    else:
        raise OSError("librtlsdr not found (is the rtl-sdr package installed?)")

    lib.rtlsdr_get_device_count.restype = ctypes.c_uint32
    lib.rtlsdr_get_device_count.argtypes = []
    lib.rtlsdr_get_device_name.restype = ctypes.c_char_p
    lib.rtlsdr_get_device_name.argtypes = [ctypes.c_uint32]
    lib.rtlsdr_get_device_usb_strings.restype = ctypes.c_int
    lib.rtlsdr_get_device_usb_strings.argtypes = [
        ctypes.c_uint32, ctypes.c_char_p, ctypes.c_char_p, ctypes.c_char_p,
    ]
    lib.rtlsdr_open.restype = ctypes.c_int
    lib.rtlsdr_open.argtypes = [ctypes.POINTER(ctypes.c_void_p), ctypes.c_uint32]
    lib.rtlsdr_close.restype = ctypes.c_int
    lib.rtlsdr_close.argtypes = [ctypes.c_void_p]
    return lib


@contextlib.contextmanager
def captured_c_stderr():
    """Collect whatever librtlsdr/libusb print straight to fd 2 in this block.

    Keeps the service log tidy on success and lets us attach the library's
    own error text to our diagnostics on failure.
    """
    lines: List[str] = []
    sys.stderr.flush()
    saved = os.dup(2)
    with tempfile.TemporaryFile() as tmp:
        os.dup2(tmp.fileno(), 2)
        try:
            yield lines
        finally:
            os.dup2(saved, 2)
            os.close(saved)
            tmp.seek(0)
            text = tmp.read().decode(errors="replace")
            lines.extend(line.strip() for line in text.splitlines() if line.strip())


def list_devices(lib: ctypes.CDLL) -> List[Device]:
    devices = []
    for i in range(lib.rtlsdr_get_device_count()):
        name = (lib.rtlsdr_get_device_name(i) or b"").decode(errors="replace")
        manufacturer = ctypes.create_string_buffer(256)
        product = ctypes.create_string_buffer(256)
        serial = ctypes.create_string_buffer(256)
        # Opens the device node but does not claim the interface, so this
        # works even while rtl_fm is using the dongle.
        r = lib.rtlsdr_get_device_usb_strings(i, manufacturer, product, serial)
        if r == 0:
            devices.append(Device(
                index=i,
                name=name,
                manufacturer=manufacturer.value.decode(errors="replace").strip(),
                product=product.value.decode(errors="replace").strip(),
                serial=serial.value.decode(errors="replace").strip(),
            ))
        else:
            devices.append(Device(index=i, name=name, error=r))
    return devices


def try_open(lib: ctypes.CDLL, index: int) -> int:
    """Open and immediately close the device, exactly as rtl_fm would open it."""
    handle = ctypes.c_void_p()
    r = lib.rtlsdr_open(ctypes.byref(handle), index)
    if r == 0:
        lib.rtlsdr_close(handle)
    return r


# ---------------------------------------------------------------------------
# Stale /dev repair
# ---------------------------------------------------------------------------


def usb_dev_dir_is_live() -> bool:
    """True if /dev/bus/usb is the kernel's devtmpfs (e.g. bind-mounted from
    the host), which the kernel keeps current as devices come and go.

    A privileged container's /dev is instead a tmpfs snapshot taken when the
    container started, so a re-plugged dongle (which gets a new device
    number) has no node there.
    """
    best_mount, best_fstype = "", None
    try:
        with open("/proc/self/mountinfo") as f:
            for line in f:
                left, _, right = line.partition(" - ")
                fields, rfields = left.split(), right.split()
                if len(fields) < 5 or not rfields:
                    continue
                mount_point, fstype = fields[4], rfields[0]
                prefix = mount_point.rstrip("/") + "/"
                if USB_DEV_DIR == mount_point or USB_DEV_DIR.startswith(prefix):
                    if len(mount_point) >= len(best_mount):
                        best_mount, best_fstype = mount_point, fstype
    except OSError:
        return True  # can't tell, so don't touch anything
    return best_fstype == "devtmpfs"


def restore_missing_usb_nodes() -> Tuple[List[str], List[str]]:
    """Create /dev/bus/usb/BBB/DDD nodes for USB devices that appeared after
    the container started. This is what a container restart would do; doing
    it here lets us recover without one. Needs a privileged container.

    Returns (created paths, error messages).
    """
    created: List[str] = []
    errors: List[str] = []
    if usb_dev_dir_is_live():
        return created, errors
    try:
        entries = sorted(os.listdir(SYSFS_USB_DEVICES))
    except OSError:
        return created, errors

    for entry in entries:
        base = os.path.join(SYSFS_USB_DEVICES, entry)
        try:
            with open(os.path.join(base, "busnum")) as f:
                busnum = int(f.read())
            with open(os.path.join(base, "devnum")) as f:
                devnum = int(f.read())
            with open(os.path.join(base, "dev")) as f:
                major, minor = (int(x) for x in f.read().strip().split(":"))
        except (OSError, ValueError):
            continue  # not a USB device (e.g. an interface)

        path = f"{USB_DEV_DIR}/{busnum:03d}/{devnum:03d}"
        if os.path.exists(path):
            continue
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            os.mknod(path, 0o660 | stat.S_IFCHR, os.makedev(major, minor))
            created.append(path)
        except OSError as e:
            errors.append(f"could not create missing device node {path}: {e.strerror}")
    return created, errors


# ---------------------------------------------------------------------------
# Selection
# ---------------------------------------------------------------------------


def find_device(serial: str = "", index: str = "0") -> Tuple[int, Optional[Device], List[str]]:
    """Locate and test-open the configured RTL-SDR.

    Returns (status, device, messages): status is one of READY, ABSENT,
    UNAVAILABLE or CONFIG_ERROR; messages explain the outcome.
    """
    messages: List[str] = []
    serial = serial.strip()

    if not serial:
        try:
            wanted_index = int(index)
            if wanted_index < 0:
                raise ValueError
        except ValueError:
            return CONFIG_ERROR, None, [
                f"RTL_SDR_DEVICE_INDEX must be a non-negative number, got {index!r}"
            ]

    try:
        lib = load_librtlsdr()
    except OSError as e:
        return CONFIG_ERROR, None, [str(e)]

    created, errors = restore_missing_usb_nodes()
    for path in created:
        messages.append(f"Created missing device node {path} (USB device appeared after the container started)")
    messages.extend(errors)

    with captured_c_stderr() as lib_output:
        devices = list_devices(lib)
    if not devices:
        return ABSENT, None, messages + ["No RTL-SDR devices found on the USB bus"]

    if serial:
        matches = [d for d in devices if d.serial == serial]
        if not matches:
            unreadable = [d for d in devices if d.serial is None]
            readable = [d.serial for d in devices if d.serial is not None]
            if unreadable:
                details = ", ".join(f"#{d.index}: {libusb_error(d.error)}" for d in unreadable)
                return UNAVAILABLE, None, messages + [
                    f"No RTL-SDR with serial {serial!r} among the readable devices "
                    f"{readable or '(none)'}; {len(unreadable)} device(s) could not be "
                    f"read ({details}). {STALE_DEV_HINT}"
                ]
            return ABSENT, None, messages + [
                f"No RTL-SDR with serial {serial!r} found (serials present: {', '.join(readable)})"
            ]
        if len(matches) > 1:
            messages.append(
                f"WARNING: {len(matches)} devices share serial {serial!r}; using the first. "
                "Give each dongle a unique serial with rtl_eeprom -s (see README)."
            )
        device = matches[0]
    else:
        if wanted_index >= len(devices):
            return ABSENT, None, messages + [
                f"RTL-SDR #{wanted_index} not found ({len(devices)} device(s) on the USB bus)"
            ]
        device = devices[wanted_index]

    with captured_c_stderr() as lib_output:
        r = try_open(lib, device.index)
    if r != 0:
        detail = f" [librtlsdr: {' | '.join(lib_output)}]" if lib_output else ""
        hint = f" {STALE_DEV_HINT}" if r in (-3, -4) else ""
        return UNAVAILABLE, device, messages + [
            f"RTL-SDR {device.describe()} is on the USB bus but could not be opened: "
            f"{libusb_error(r)}.{hint}{detail}"
        ]

    return READY, device, messages + [f"Using RTL-SDR {device.describe()}"]


def find_configured_device() -> Tuple[int, Optional[Device], List[str]]:
    """find_device() using RTL_SDR_SERIAL / RTL_SDR_DEVICE_INDEX from the environment."""
    return find_device(
        serial=os.environ.get("RTL_SDR_SERIAL", ""),
        index=os.environ.get("RTL_SDR_DEVICE_INDEX", "0"),
    )


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def cmd_list() -> int:
    try:
        lib = load_librtlsdr()
    except OSError as e:
        log(str(e))
        return CONFIG_ERROR

    created, errors = restore_missing_usb_nodes()
    for path in created:
        log(f"Created missing device node {path}")
    for err in errors:
        log(err)

    with captured_c_stderr():
        devices = list_devices(lib)
    if not devices:
        print("No RTL-SDR devices found.")
        return ABSENT

    print(f"Found {len(devices)} RTL-SDR device(s):\n")
    print(f"  {'index':<6} {'serial':<20} {'manufacturer':<16} product")
    for d in devices:
        if d.serial is None:
            print(f"  {d.index:<6} {'(unreadable)':<20} {'':<16} {d.name}  [{libusb_error(d.error)}]")
        else:
            print(f"  {d.index:<6} {d.serial:<20} {d.manufacturer:<16} {d.product}")

    serials = [d.serial for d in devices if d.serial is not None]
    dupes = sorted({s for s in serials if serials.count(s) > 1})
    print()
    if dupes:
        print(f"Serial(s) shared by more than one dongle: {', '.join(dupes)}")
        print("Give each a unique serial (see README) before selecting by serial.")
    else:
        print("Select one by setting RTL_SDR_SERIAL to its serial.")
    return READY


def cmd_resolve(args: argparse.Namespace) -> int:
    serial = args.serial if args.serial is not None else os.environ.get("RTL_SDR_SERIAL", "")
    index = args.index if args.index is not None else os.environ.get("RTL_SDR_DEVICE_INDEX", "0")
    status, device, messages = find_device(serial=serial, index=index)
    for message in messages:
        log(message)
    if status == READY:
        print(device.index)
    return status


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list", help="list RTL-SDR devices and their serial numbers")
    p_resolve = sub.add_parser("resolve", help="find and test-open the configured device")
    p_resolve.add_argument("--serial", help="select by serial (default: $RTL_SDR_SERIAL)")
    p_resolve.add_argument("--index", help="select by index (default: $RTL_SDR_DEVICE_INDEX)")
    args = parser.parse_args()

    if args.command == "list":
        return cmd_list()
    return cmd_resolve(args)


if __name__ == "__main__":
    sys.exit(main())
