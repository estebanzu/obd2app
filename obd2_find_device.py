#!/usr/bin/env python3
"""
OBD2 WiFi Device Discovery Script
Auto-detects adapter on current subnet or common subnets.
For Shenzhen Kangsai XL-WiFi (Batch: XPCH0001) and similar clones.
"""

import ipaddress
import platform
import socket
import subprocess
import time
from typing import List, Optional, Tuple

import serial
import serial.tools.list_ports


def list_serial_ports() -> List[dict]:
    """List all available serial ports (USB/Bluetooth ELM327 adapters)."""
    ports = []
    for port in serial.tools.list_ports.comports():
        info = {
            "device": port.device,
            "description": port.description or "",
            "manufacturer": port.manufacturer or "",
            "hwid": port.hwid or "",
        }
        ports.append(info)
    return ports


def ping_ip(ip: str, count: int = 1, timeout: float = 0.5) -> bool:
    """Check if an IP address is reachable via ICMP ping."""
    try:
        if platform.system() == "Darwin":
            # macOS/BSD ping: -W is in milliseconds.
            wait = str(max(100, int(timeout * 1000)))
        else:
            # Linux ping: -W is in seconds (minimum 1).
            wait = str(max(1, int(timeout + 0.5)))
        result = subprocess.run(
            ["ping", "-c", str(count), "-W", wait, ip],
            capture_output=True,
            text=True,
            timeout=timeout + count + 1,
        )
        return result.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def test_http_connection(ip: str, port: int = 35000, timeout: float = 2) -> bool:
    """Test HTTP connection to ELM327 WiFi adapter."""
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(timeout)
        sock.connect((ip, port))
        sock.sendall(b"ATI\r\n")
        time.sleep(0.5)
        response = sock.recv(1024).decode("ascii", errors="replace")
        sock.close()
        return "ELM" in response.upper() or "STN" in response.upper()
    except (ConnectionRefusedError, socket.timeout, OSError):
        return False


def get_local_subnet() -> Optional[str]:
    """Determine the local /24 subnet of the primary outbound interface.

    Uses a UDP socket to 8.8.8.8:80 (no traffic is sent; the kernel just
    picks the egress interface) so this works identically on macOS and
    Linux without parsing ifconfig/ip output.
    """
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("8.8.8.8", 80))
            local_ip = sock.getsockname()[0]
        addr = ipaddress.ip_address(local_ip)
        if not addr.is_private or addr.is_loopback:
            return None
        octets = local_ip.split(".")
        if len(octets) != 4:
            return None
        return ".".join(octets[:3])
    except OSError:
        return None


def discover_obd_wifi() -> Optional[Tuple[str, bool, bool]]:
    """
    Discover OBD2 WiFi adapter.

    Strategy:
    1. Try local subnet first (where the Mac is currently connected)
    2. Fall back to common OBD2 WiFi IPs
    3. Return the best match

    Returns: (ip, serial_ports_found, http_responds)
    """
    print("=" * 60)
    print("OBD2 WiFi Device Discovery")
    print("=" * 60)
    print()

    # Step 1: Try local subnet from Mac's primary interface
    print("1. Scanning your current network subnet:")
    print("-" * 40)

    subnet = get_local_subnet()
    if subnet:
        print(f"   Your subnet: {subnet}.x")
        subnet_ips = [f"{subnet}.{i}" for i in range(1, 255)]
        alive_ips = []

        for ip in subnet_ips:
            if ping_ip(ip, count=1, timeout=0.5):
                alive_ips.append(ip)
                print(f"   ✅ {ip} is alive")

        if alive_ips:
            print()
            print("   Testing HTTP connection to alive IPs:")
            print("-" * 40)
            http_results = []
            for ip in alive_ips:
                responds = test_http_connection(ip, 35000)
                http_results.append((ip, responds))
                status = "RESPONDS" if responds else "NO RESPONSE"
                print(f"   {ip}:35000 - {status}")

            # Find first that responds
            for ip, responds in http_results:
                if responds:
                    print()
                    print("=" * 60)
                    print("✅ Found OBD2 WiFi adapter!")
                    print(f"   IP: {ip}:35000")
                    print("   Enter in port dropdown:")
                    print(f"   {ip}:35000")
                    print("=" * 60)
                    return ip, True, True

            # None responded, but show alive IPs
            print()
            print("   No IP responded to AT command, but these are alive:")
            for ip in alive_ips:
                print(f"   {ip}:35000")
            print()
            print("   Try entering these manually in the app's port dropdown:")
            for ip in alive_ips:
                print(f"   {ip}:35000")
            return alive_ips[0], True, False

    # Step 2: Fall back to common OBD2 WiFi IPs
    print()
    print("2. Scanning common OBD2 WiFi adapter IPs (fallback):")
    print("-" * 40)
    common_ips = ["192.168.4.1", "192.168.1.1", "192.168.10.1", "192.168.0.1"]
    http_results = []

    for ip in common_ips:
        reachable = ping_ip(ip, count=1, timeout=1)
        if reachable:
            responds = test_http_connection(ip, 35000)
            http_results.append((ip, responds))
            status = "RESPONDS" if responds else "NO RESPONSE"
            print(f"   {ip}:35000 - {status}")
        else:
            http_results.append((ip, False))
            print(f"   {ip}:35000 - Not reachable")

    for ip, responds in http_results:
        if responds:
            print()
            print("=" * 60)
            print("✅ Found OBD2 WiFi adapter (common IP)!")
            print(f"   IP: {ip}:35000")
            print("   Enter in port dropdown:")
            print(f"   {ip}:35000")
            print("=" * 60)
            return ip, True, True

    # Step 3: Show all alive IPs from current subnet
    print()
    print("3. No adapter found on common IPs. Alive IPs on your subnet:")
    # Re-scan current subnet
    subnet = get_local_subnet()
    if subnet:
        subnet_ips = [f"{subnet}.{i}" for i in range(1, 255)]
        alive_ips = [ip for ip in subnet_ips if ping_ip(ip, count=1, timeout=0.5)]
        if alive_ips:
            for ip in alive_ips:
                # Skip the Mac's own IP (typically .11 or .1)
                if ip.endswith(".11") or ip.endswith(".1"):
                    continue
                print(f"   {ip}:35000")

            print()
            print("   Try entering these in the app's port dropdown:")
            for ip in alive_ips:
                if not ip.endswith(".11") and not ip.endswith(".1"):
                    print(f"   {ip}:35000")
    else:
        print("   Could not determine local subnet.")

    print()
    print("=" * 60)
    print("❌ No OBD2 WiFi adapter discovered automatically")
    print("   You'll need to know your adapter's IP address")
    print("   (check your router's connected devices page)")
    print("=" * 60)

    return None, False, False


if __name__ == "__main__":
    best_ip, serial_ports, http_responds = discover_obd_wifi()

    if best_ip:
        print(f"\n✅ Best match: {best_ip}:35000")
        print("   Add this to the app's port dropdown and click Connect")
    else:
        print("\n❌ No OBD2 WiFi adapter discovered automatically")
        print("   You'll need to know your adapter's IP address")
        print("   (check your router's connected devices page)")
