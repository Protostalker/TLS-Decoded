"""
TLS-350 read-only report sweep.

Sends ONLY inquiry ("I") report commands, never "S" control/setup commands.
Unknown codes return 9999FF1B and are logged as unsupported.

Usage:
    python sweep_reports.py <gauge-adapter-ip> [port]   # sweeps I100..I999 (suffix 00)
    python sweep_reports.py 192.168.0.250 5000
Output: sweep_output.txt (supported codes with full replies)
"""

import socket
import sys
import time

if len(sys.argv) < 2:
    sys.exit("usage: python sweep_reports.py <gauge-adapter-ip> [port]")
HOST = sys.argv[1]
PORT = int(sys.argv[2]) if len(sys.argv) > 2 else 5000
TIMEOUT = 6
OUTPUT_FILE = "sweep_output.txt"


def query(cmd: str) -> str:
    assert cmd.startswith("I"), "read-only sweep: only I commands allowed"
    try:
        with socket.create_connection((HOST, PORT), timeout=TIMEOUT) as s:
            s.sendall(b"\x01" + cmd.encode("ascii"))
            buf = bytearray()
            deadline = time.monotonic() + TIMEOUT
            while time.monotonic() < deadline:
                try:
                    chunk = s.recv(4096)
                except socket.timeout:
                    break
                if not chunk:
                    break
                buf.extend(chunk)
                if 0x03 in buf:
                    break
            if not buf:
                return "(no response)"
            return buf.decode("ascii", errors="replace").strip("\x01\x03").strip()
    except Exception as e:
        return f"ERROR: {e}"


def main():
    supported, unsupported, errors = [], [], []
    with open(OUTPUT_FILE, "w", encoding="utf-8") as f:
        f.write(f"TLS-350 read-only sweep of {HOST}:{PORT}\n\n")
        for n in range(100, 1000):
            cmd = f"I{n}00"
            resp = query(cmd)
            if "9999FF1B" in resp:
                unsupported.append(cmd)
                print(f"{cmd}  unsupported")
            elif resp.startswith("ERROR") or resp == "(no response)":
                errors.append(cmd)
                print(f"{cmd}  {resp}")
            else:
                supported.append(cmd)
                print(f"{cmd}  OK ({len(resp)} chars)")
                f.write("=" * 70 + f"\n{cmd}\n" + "=" * 70 + "\n" + resp + "\n\n")
            f.flush()
            time.sleep(0.4)
        f.write("\nSUPPORTED: " + " ".join(supported) + "\n")
        f.write("ERRORS/NO RESPONSE: " + " ".join(errors) + "\n")
        f.write(f"UNSUPPORTED COUNT: {len(unsupported)}\n")
    print(f"\nDone. {len(supported)} supported. Saved to {OUTPUT_FILE}")


if __name__ == "__main__":
    main()
