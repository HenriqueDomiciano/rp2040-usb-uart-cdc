#!/usr/bin/env python3
"""
serial_stress.py - Send random bytes to two serial ports simultaneously,
read them back through the loopback, verify they match, and repeat the
open -> write/read -> verify -> close sequence for N cycles.

Requires: pip install pyserial

Loopback wiring modes:
  --mode self   (default) each port's TX is wired to its own RX
  --mode cross  port1 TX -> port2 RX and port2 TX -> port1 RX (null-modem style)

Examples:
    python serial_stress.py COM3 COM4
    python serial_stress.py /dev/ttyUSB0 /dev/ttyUSB1 -c 100 --mode cross
    python serial_stress.py /dev/ttyUSB0 /dev/ttyUSB1 -c 50 --seed 42 -b 921600
"""

import argparse
import random
import sys
import threading
import time

import serial


def describe_mismatch(expected: bytes, got: bytes) -> str:
    """Human-readable summary of how `got` differs from `expected`."""
    n = min(len(expected), len(got))
    first = None
    diffs = 0
    for i in range(n):
        if expected[i] != got[i]:
            diffs += 1
            if first is None:
                first = i
    msg = [f"expected {len(expected)}B, received {len(got)}B"]
    if len(got) < len(expected):
        msg.append(f"{len(expected) - len(got)} bytes missing")
    elif len(got) > len(expected):
        msg.append(f"{len(got) - len(expected)} extra bytes")
    if first is not None:
        lo, hi = max(0, first - 2), min(n, first + 6)
        msg.append(
            f"{diffs} differing bytes, first at offset {first} "
            f"(expected {expected[lo:hi].hex(' ')} / got {got[lo:hi].hex(' ')})"
        )
    return "; ".join(msg)


def worker(
    port, baud, tx_data, expected_rx, chunk, barrier, result, timeout, rx_idle, settle
):
    """Open port, sync with the other worker, write while reading, verify, close."""
    ser = None
    result.update(port=port, ok=False, error=None)

    try:
        t0 = time.perf_counter()
        # Short read timeout so the reader loop can poll its stop conditions
        ser = serial.Serial(port, baud, timeout=0.1, write_timeout=timeout)
        ser.reset_input_buffer()
        ser.reset_output_buffer()
        result["open_s"] = time.perf_counter() - t0
    except Exception as e:  # noqa: BLE001
        result["error"] = f"open failed: {e}"
        try:
            barrier.wait(timeout=10)  # don't leave the other thread hanging
        except threading.BrokenBarrierError:
            pass
        return

    rx = bytearray()
    write_done = threading.Event()
    abort = threading.Event()
    reader_error = []

    def reader():
        last_rx = time.monotonic()
        try:
            while not abort.is_set():
                n = ser.in_waiting
                data = ser.read(n if n else 1)
                now = time.monotonic()
                if data:
                    rx.extend(data)
                    last_rx = now
                    continue
                idle = now - last_rx
                # Got everything and line has been quiet: done (also catches extras)
                if len(rx) >= len(expected_rx) and idle > settle:
                    break
                # Writer finished and nothing more is arriving: give up
                if write_done.is_set() and idle > rx_idle:
                    break
        except Exception as e:  # noqa: BLE001
            reader_error.append(e)

    try:
        barrier.wait(timeout=10)  # both ports start at the same instant
        t0 = time.perf_counter()
        rt = threading.Thread(target=reader, daemon=True)
        rt.start()

        try:
            sent = 0
            while sent < len(tx_data):
                sent += ser.write(tx_data[sent : sent + chunk])
            ser.flush()
            result["sent"] = sent
            result["write_s"] = time.perf_counter() - t0
        finally:
            write_done.set()

        rt.join(timeout=rx_idle + 30)
        if rt.is_alive():
            abort.set()
            rt.join(timeout=2)
        result["total_s"] = time.perf_counter() - t0

        if reader_error:
            raise reader_error[0]

        got = bytes(rx)
        result["received"] = len(got)
        if got == expected_rx:
            result["ok"] = True
        else:
            result["error"] = "DATA MISMATCH: " + describe_mismatch(expected_rx, got)
    except Exception as e:  # noqa: BLE001
        abort.set()
        result["error"] = result["error"] or f"io failed: {e}"
    finally:
        try:
            t0 = time.perf_counter()
            ser.close()
            result["close_s"] = time.perf_counter() - t0
        except Exception as e:  # noqa: BLE001
            result["ok"] = False
            result["error"] = result["error"] or f"close failed: {e}"


def main():
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument("port1")
    p.add_argument("port2")
    p.add_argument("-b", "--baud", type=int, default=115200)
    p.add_argument(
        "-n",
        "--bytes",
        type=int,
        default=15000,
        help="bytes per port per cycle (default 15000)",
    )
    p.add_argument(
        "-c",
        "--cycles",
        type=int,
        default=10,
        help="number of connect/test/disconnect cycles (default 10)",
    )
    p.add_argument(
        "-d",
        "--delay",
        type=float,
        default=0.2,
        help="seconds between cycles, with ports closed (default 0.2)",
    )
    p.add_argument(
        "--mode",
        choices=["self", "cross"],
        default="self",
        help="loopback wiring: each port to itself, or port1<->port2",
    )
    p.add_argument(
        "--chunk",
        type=int,
        default=8192,
        help="write chunk size in bytes (default 1024)",
    )
    p.add_argument(
        "--timeout",
        type=float,
        default=10.0,
        help="write timeout in seconds (default 10)",
    )
    p.add_argument(
        "--rx-idle",
        type=float,
        default=2.0,
        help="after writing finishes, give up if no RX data for this "
        "many seconds (default 2)",
    )
    p.add_argument(
        "--settle",
        type=float,
        default=0.1,
        help="quiet time after full receive to detect extra bytes (default 0.1)",
    )
    p.add_argument(
        "--seed",
        type=int,
        default=None,
        help="seed for reproducible data (default: fresh random each cycle)",
    )
    p.add_argument(
        "--same-data", action="store_true", help="send identical bytes to both ports"
    )
    p.add_argument("--stop-on-error", action="store_true")
    args = p.parse_args()

    rng = random.Random(args.seed)
    failed_cycles = 0
    port_failures = {args.port1: 0, args.port2: 0}
    start = time.perf_counter()

    print(
        f"Ports: {args.port1}, {args.port2} | {args.baud} baud | "
        f"{args.bytes} B/port | {args.cycles} cycles | loopback: {args.mode}\n"
    )

    for cycle in range(1, args.cycles + 1):
        data1 = rng.randbytes(args.bytes)
        data2 = data1 if args.same_data else rng.randbytes(args.bytes)

        if args.mode == "self":
            exp1, exp2 = data1, data2
        else:  # cross: each port receives what the other transmitted
            exp1, exp2 = data2, data1

        barrier = threading.Barrier(2)
        results = [{}, {}]
        jobs = (
            (args.port1, data1, exp1, results[0]),
            (args.port2, data2, exp2, results[1]),
        )
        threads = [
            threading.Thread(
                target=worker,
                args=(
                    port,
                    args.baud,
                    tx,
                    exp,
                    args.chunk,
                    barrier,
                    res,
                    args.timeout,
                    args.rx_idle,
                    args.settle,
                ),
            )
            for port, tx, exp, res in jobs
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        lines = []
        cycle_ok = True
        for r in results:
            if r.get("ok"):
                lines.append(
                    f"{r['port']}: OK {r['received']}B verified "
                    f"(open {r['open_s'] * 1000:.0f}ms, "
                    f"tx+rx {r['total_s']:.2f}s, "
                    f"close {r['close_s'] * 1000:.0f}ms)"
                )
            else:
                cycle_ok = False
                port_failures[r["port"]] += 1
                lines.append(f"{r.get('port')}: FAIL - {r.get('error')}")
        if not cycle_ok:
            failed_cycles += 1
        print(f"[{cycle:>4}/{args.cycles}] " + "\n           ".join(lines))

        if not cycle_ok and args.stop_on_error:
            break
        if cycle < args.cycles:
            time.sleep(args.delay)

    elapsed = time.perf_counter() - start
    print(f"\nDone in {elapsed:.1f}s. Failed cycles: {failed_cycles}/{args.cycles}")
    for port, n in port_failures.items():
        print(f"  {port}: {n} failure(s)")
    sys.exit(1 if failed_cycles else 0)


if __name__ == "__main__":
    main()
