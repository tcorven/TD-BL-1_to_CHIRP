#!/usr/bin/env python3
"""Expose a TD-BL-1 BLE programming dongle as /tmp/ttyBLE for CHIRP.

A thin wrapper around ble-serial: find the dongle, work out which GATT
characteristics carry the serial data, then keep the bridge running.
"""

import argparse
import asyncio
import fcntl
import json
import os
import re
import signal
import sys
from pathlib import Path

PORT = "/tmp/ttyBLE"
CONFIG_DIR = Path.home() / ".chirp-ble"
CONFIG_FILE = CONFIG_DIR / "config.json"
LOCK_FILE = CONFIG_DIR / "run.lock"

DEFAULT_NAME_REGEX = r"TIDRADIO|Odmaster|TD-?BL|BL-?1|^TD"
SCAN_SECONDS = 8.0
CONNECT_TIMEOUT = 10.0
RETRY_DELAY = 2.0
STOP_TIMEOUT = 5.0
READY_MARKER = b"Running main loop"  # logged by ble-serial once it is connected

BASE_UUID_SUFFIX = "-0000-1000-8000-00805f9b34fb"
HM10_SERVICE = "0000ffe0" + BASE_UUID_SUFFIX
HM10_CHAR = "0000ffe1" + BASE_UUID_SUFFIX
NUS_SERVICE = "6e400001-b5a3-f393-e0a9-e50e24dcca9e"
NUS_RX = "6e400002-b5a3-f393-e0a9-e50e24dcca9e"  # we write here
NUS_TX = "6e400003-b5a3-f393-e0a9-e50e24dcca9e"  # dongle notifies here

WRITE_PROPS = {"write", "write-without-response"}
NOTIFY_PROPS = {"notify", "indicate"}


class BridgeError(Exception):
    """A problem to report to the user without a traceback."""


# ---------------------------------------------------------------- GATT logic

def full_uuid(uuid):
    """Expand a short UUID such as 'ffe1' to the 128-bit lower-case form."""
    if not uuid:
        return None
    uuid = uuid.lower().removeprefix("0x")
    if len(uuid) == 4:
        uuid = "0000" + uuid
    if len(uuid) == 8:
        uuid += BASE_UUID_SUFFIX
    return uuid


def is_standard_service(uuid):
    """True for Bluetooth SIG services (0x18xx: GAP, GATT, battery, ...)."""
    return uuid.startswith("000018") and uuid.endswith(BASE_UUID_SUFFIX)


def find_char(services, uuid):
    for service in services:
        for char in service.characteristics:
            if char.uuid.lower() == uuid:
                return char
    return None


def select_characteristics(services):
    """Return (write_uuid, read_uuid) for the UART-like service, or None.

    Preference: HM-10 (FFE0/FFE1), Nordic UART, then any vendor service that
    has both a writable and a notifying characteristic.
    """
    services = list(services)
    by_uuid = {s.uuid.lower(): s for s in services}

    for service_uuid, write_uuid, read_uuid in (
        (HM10_SERVICE, HM10_CHAR, HM10_CHAR),
        (NUS_SERVICE, NUS_RX, NUS_TX),
    ):
        if service_uuid not in by_uuid:
            continue
        chars = {c.uuid.lower(): set(c.properties)
                 for c in by_uuid[service_uuid].characteristics}
        if chars.get(write_uuid, set()) & WRITE_PROPS and chars.get(read_uuid, set()) & NOTIFY_PROPS:
            return write_uuid, read_uuid

    for service in services:
        if is_standard_service(service.uuid.lower()):
            continue
        writers = [c for c in service.characteristics if WRITE_PROPS & set(c.properties)]
        readers = [c for c in service.characteristics if NOTIFY_PROPS & set(c.properties)]
        if writers and readers:
            # False sorts first: prefer write-without-response and notify.
            writer = min(writers, key=lambda c: "write-without-response" not in c.properties)
            reader = min(readers, key=lambda c: "notify" not in c.properties)
            return writer.uuid.lower(), reader.uuid.lower()

    return None


def print_gatt(services):
    for service in services:
        print(f"Service {service.uuid}")
        for char in service.characteristics:
            print(f"    Characteristic {char.uuid}  [{', '.join(char.properties)}]")


# ---------------------------------------------------------------- Bluetooth

async def scan():
    """Return [(name, id, rssi)] for nearby BLE devices, strongest first."""
    from bleak import BleakScanner

    print(f"Scanning for {SCAN_SECONDS:.0f} s ...")
    found = await BleakScanner.discover(timeout=SCAN_SECONDS, return_adv=True)
    devices = [(adv.local_name or dev.name or "", dev.address, adv.rssi)
               for dev, adv in found.values()]
    return sorted(devices, key=lambda d: d[2], reverse=True)


def print_devices(devices, numbered=False):
    for number, (name, address, rssi) in enumerate(devices, 1):
        prefix = f"{number:>3}. " if numbered else "  "
        print(f"{prefix}{name or '(no name)':<28} {address}  {rssi} dBm")


def pick_device(name_regex):
    """Scan and return the id of the dongle, asking if more than one matches."""
    devices = asyncio.run(scan())
    pattern = re.compile(name_regex, re.IGNORECASE)
    matches = [d for d in devices if d[0] and pattern.search(d[0])]

    if not matches:
        if devices:
            print_devices(devices)
        raise BridgeError(
            f"No device name matches '{name_regex}'. Check the dongle is powered and not "
            "connected to a phone, or pass --device ID / --name REGEX.")
    if len(matches) == 1:
        print(f"Found {matches[0][0]} ({matches[0][1]})")
        return matches[0][1]

    print("Several devices match:")
    print_devices(matches, numbered=True)
    while True:
        try:
            answer = input(f"Which one? [1-{len(matches)}] ").strip()
        except EOFError:
            raise BridgeError("No selection made. Pass --device ID instead.") from None
        if answer.isdigit() and 1 <= int(answer) <= len(matches):
            return matches[int(answer) - 1][1]


async def read_gatt(device_id):
    """Connect briefly and return the device's services."""
    from bleak import BleakClient, BleakScanner

    print(f"Connecting to {device_id} to read its services ...")
    device = await BleakScanner.find_device_by_address(device_id, timeout=CONNECT_TIMEOUT)
    if device is None:
        raise BridgeError(
            f"Device {device_id} not found. Check it is powered and not connected "
            "elsewhere, or try --rescan.")
    async with BleakClient(device, timeout=CONNECT_TIMEOUT) as client:
        return list(client.services)


# ---------------------------------------------------------------- config

def load_config():
    try:
        config = json.loads(CONFIG_FILE.read_text())
    except (OSError, ValueError):
        return {}
    return config if isinstance(config, dict) else {}


def save_config(config):
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    CONFIG_FILE.write_text(json.dumps(config, indent=2) + "\n")


def resolve_config(args):
    """Combine flags, cache and discovery into the settings for the bridge."""
    config = {} if args.rescan else load_config()
    if args.device and args.device.lower() != str(config.get("device", "")).lower():
        config = {}  # cached UUIDs belong to another device

    device = args.device or config.get("device") or pick_device(args.name)
    write_override = full_uuid(args.write_uuid)
    write = write_override or config.get("write_uuid")
    read = full_uuid(args.read_uuid) or config.get("read_uuid")
    with_response = config.get("write_with_response")
    if write_override and write_override != config.get("write_uuid"):
        with_response = None  # must look up the new characteristic's properties

    if not (write and read) or with_response is None or args.verbose:
        services = asyncio.run(read_gatt(device))
        if args.verbose:
            print_gatt(services)
        if not (write and read):
            selected = select_characteristics(services)
            if selected is None:
                print_gatt(services)
                raise BridgeError(
                    "No serial-like characteristics found. If one of those above is right, "
                    "pass --write-uuid and --read-uuid.")
            write = write or selected[0]
            read = read or selected[1]
        write_char = find_char(services, write)
        if write_char is None or find_char(services, read) is None:
            raise BridgeError(
                "The write/read UUID is not on this device. Run 'chirp-ble inspect', "
                "then use --rescan or correct the flags.")
        with_response = "write-without-response" not in write_char.properties

    config = {"device": device, "write_uuid": write, "read_uuid": read,
              "write_with_response": with_response}
    save_config(config)
    return config


# ---------------------------------------------------------------- bridge

def build_command(config, verbose=False, force_response=False, mtu=None):
    command = [
        sys.executable, "-u", "-m", "ble_serial",
        "-t", str(CONNECT_TIMEOUT),
        "-d", config["device"],
        "-w", config["write_uuid"],
        "-r", config["read_uuid"],
        "-p", PORT,
    ]
    if force_response or config.get("write_with_response"):
        command.append("--write-with-response")
    if mtu is not None:
        command += ["-m", str(mtu)]
    if verbose:
        command.append("-v")
    return command


# menu key -> (name, description, mtu, force write-with-response)
SPEEDS = {
    "1": ("Standard", "20-byte packets", None, False),
    "2": ("Fast", "132-byte packets", 132, False),
    "3": ("Very slow", "20-byte packets, each confirmed by the dongle", None, True),
}


def choose_speed(args, input_fn=input, stdin_isatty=None):
    """Return (mtu, force_response), asking the user unless flags already decide."""
    if args.mtu is not None or args.write_with_response:
        return args.mtu, args.write_with_response
    if stdin_isatty is None:
        stdin_isatty = sys.stdin is not None and sys.stdin.isatty()

    choice = "1"
    if stdin_isatty:
        print("Choose transfer speed:\n"
              "  1) Standard  - 20-byte packets (default; works with stock firmware)\n"
              "  2) Fast      - 132-byte packets (use if uploads time out, e.g. open firmware)\n"
              "  3) Very slow - 20-byte packets, each confirmed by the dongle")
        while True:
            choice = input_fn("Speed [1]: ").strip() or "1"
            if choice in SPEEDS:
                break
            print("Please enter 1, 2 or 3.")

    name, description, mtu, force_response = SPEEDS[choice]
    print(f"Speed: {name} ({description})")
    return mtu, force_response


def remove_port():
    """Delete a leftover symlink; ble-serial refuses to start if it exists."""
    if os.path.islink(PORT):
        os.unlink(PORT)
    elif os.path.exists(PORT):
        raise BridgeError(f"{PORT} exists and is not a symlink; please remove it.")


def take_lock():
    """Stop a second bridge from deleting the first one's port."""
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    lock = open(LOCK_FILE, "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock.close()
        raise BridgeError("Another chirp-ble bridge is already running.") from None
    return lock


def banner():
    line = "=" * 64
    print(f"\n{line}\n  Port ready: {PORT}\n"
          f"  In CHIRP choose Port > Custom... and enter that path.\n"
          f"  Leave this window open. Ctrl-C stops the bridge.\n{line}\n", flush=True)


async def run_once(command, stop):
    """Run ble-serial until it exits or stop is set. Return True if it connected."""
    # Own session, so Ctrl-C reaches only us and the child gets exactly one SIGINT.
    process = await asyncio.create_subprocess_exec(
        *command, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        start_new_session=True)
    ready = False

    async def relay():
        nonlocal ready
        async for line in process.stdout:
            sys.stdout.write(line.decode(errors="replace"))
            sys.stdout.flush()
            if not ready and READY_MARKER in line:
                ready = True
                banner()

    output = asyncio.create_task(relay())
    stopping = asyncio.create_task(stop.wait())
    try:
        await asyncio.wait({output, stopping}, return_when=asyncio.FIRST_COMPLETED)
        if stop.is_set() and process.returncode is None:
            # SIGINT lets ble-serial disconnect and remove the port itself.
            process.send_signal(signal.SIGINT)
            await asyncio.wait({output}, timeout=STOP_TIMEOUT)
        else:
            await output
        try:
            await asyncio.wait_for(process.wait(), STOP_TIMEOUT)
        except asyncio.TimeoutError:
            pass  # killed below
    finally:
        stopping.cancel()
        if process.returncode is None:
            process.kill()
            await process.wait()
        output.cancel()
    return ready


async def supervise(command):
    """Keep ble-serial running, reconnecting after drops, until Ctrl-C."""
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        loop.add_signal_handler(signum, stop.set)

    failures = 0
    try:
        while not stop.is_set():
            remove_port()
            failures = 0 if await run_once(command, stop) else failures + 1
            if stop.is_set():
                break
            if failures == 3:
                print("Still not connecting. Check the dongle is powered and free; "
                      "if it persists, stop and run: chirp-ble run --rescan")
            print(f"Bridge stopped; reconnecting in {RETRY_DELAY:.0f} s (Ctrl-C to quit) ...",
                  flush=True)
            try:
                await asyncio.wait_for(stop.wait(), RETRY_DELAY)
            except asyncio.TimeoutError:
                pass
    finally:
        remove_port()


# ---------------------------------------------------------------- commands

def cmd_run(args):
    lock = take_lock()  # held until the process exits
    try:
        config = resolve_config(args)
        try:
            mtu, force_response = choose_speed(args)  # once; reconnects reuse the command
        except (EOFError, KeyboardInterrupt):
            print()
            raise SystemExit(130) from None
        command = build_command(config, args.verbose, force_response, mtu)
        print(f"Starting bridge for {config['device']} (port appears once connected) ...")
        asyncio.run(supervise(command))
        print("Bridge closed.")
    finally:
        lock.close()


def cmd_scan(args):
    devices = asyncio.run(scan())
    if not devices:
        print("No BLE devices found.")
        return
    pattern = re.compile(args.name, re.IGNORECASE)
    print_devices(devices)
    matches = [d for d in devices if d[0] and pattern.search(d[0])]
    if matches:
        print("\nLikely dongle(s):")
        print_devices(matches)


def cmd_inspect(args):
    device = args.device or load_config().get("device") or pick_device(args.name)
    services = asyncio.run(read_gatt(device))
    print_gatt(services)
    selected = select_characteristics(services)
    if selected:
        print(f"\nWould use: --write-uuid {selected[0]} --read-uuid {selected[1]}")
    else:
        print("\nNo serial-like characteristics detected automatically.")


def cmd_reset(args):
    CONFIG_FILE.unlink(missing_ok=True)
    print("Cached device settings removed.")


COMMANDS = {"run": cmd_run, "scan": cmd_scan, "inspect": cmd_inspect, "reset": cmd_reset}


def mtu_bytes(text):
    """argparse type for --mtu."""
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"invalid int value: '{text}'") from None
    if not 20 <= value <= 512:
        raise argparse.ArgumentTypeError("must be between 20 and 512")
    return value


def parse_args(argv):
    parser = argparse.ArgumentParser(
        prog="chirp-ble",
        description=f"Serve a TD-BL-1 BLE dongle as {PORT} for CHIRP. "
                    "With no command, 'run' is assumed.")
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    name = argparse.ArgumentParser(add_help=False)
    name.add_argument("--name", metavar="REGEX", default=DEFAULT_NAME_REGEX,
                      help="device name pattern, case-insensitive (default: %(default)s)")
    device = argparse.ArgumentParser(add_help=False)
    device.add_argument("--device", metavar="ID", help="CoreBluetooth UUID shown by 'scan'")

    run = sub.add_parser("run", parents=[name, device], help="connect and serve the port (default)")
    run.add_argument("--write-uuid", metavar="UUID", help="characteristic to write to")
    run.add_argument("--read-uuid", metavar="UUID", help="characteristic to subscribe to")
    run.add_argument("--write-with-response", action="store_true",
                     help="acknowledge every write (slower, may be more reliable)")
    run.add_argument("--mtu", metavar="BYTES", type=mtu_bytes,
                     help="max bytes per Bluetooth write (default 20; try 132 or 244 "
                          "if CHIRP uploads time out)")
    run.add_argument("--rescan", action="store_true", help="ignore the cached device settings")
    run.add_argument("-v", "--verbose", action="store_true",
                     help="print the GATT table and ble-serial debug output")
    sub.add_parser("scan", parents=[name], help="list nearby BLE devices")
    sub.add_parser("inspect", parents=[name, device], help="print the device's GATT table")
    sub.add_parser("reset", help="delete the cached device settings")

    if not argv or argv[0] not in (*COMMANDS, "-h", "--help"):
        argv = ["run", *argv]
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(sys.argv[1:] if argv is None else argv)
    try:
        COMMANDS[args.command](args)
    except KeyboardInterrupt:
        print("\nInterrupted.")
        return 130
    except BridgeError as error:
        print(f"chirp-ble: {error}", file=sys.stderr)
        return 1
    except Exception as error:  # bleak errors: Bluetooth off, not permitted, link lost
        print(f"chirp-ble: {type(error).__name__}: {error}\n"
              "Check Bluetooth is on and allowed for this terminal in "
              "System Settings > Privacy & Security > Bluetooth.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
