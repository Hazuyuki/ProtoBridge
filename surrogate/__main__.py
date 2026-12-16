# SPDX-License-Identifier: GPL-2.0-only
"""Command-line counterpart of Surrogate. All output times are explicit."""

import argparse
import json
import sys
from contextlib import nullcontext
from dataclasses import asdict, fields
from pathlib import Path

from .config import Scenario, parse_flags
from .model import Surrogate, pcie_hierarchy
from .pcie import pcie_exchange, pcie_transfer
from .striped import StripedWrites


def _parser():
    parser = argparse.ArgumentParser(
        description="Estimate lossless ProtoBridge latency in ns and microseconds.",
        allow_abbrev=False,
        prog="python -m surrogate",
        usage="%(prog)s [--collective=...] [--algorithm=...] [--dataSize=bytes] ...",
        epilog="See doc/SURROGATE.md for units, assumptions and supported configurations.",
    )
    parser.add_argument(
        "--batch", metavar="FILE", help="Read one JSON object per line, or - for standard input"
    )
    parser.add_argument("--protocolConfig", help="ProtoBridge .cfg with stack profile")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--pcieStriped", type=Path, help="Ordered write curve JSON. Supply dataSize per peer"
    )
    mode.add_argument(
        "--pcieTransfer",
        choices=("read", "write"),
        help="Isolated PCIe transaction using dataSize and rdmaLocalAddress",
    )
    mode.add_argument(
        "--pcieExchange",
        choices=("read", "write"),
        help="Synchronized GPU mesh exchange, dataSize per ordered peer pair",
    )
    mode.add_argument(
        "--pcieHierarchy",
        choices=("read", "write"),
        help="Use pcie-collective defaults for GPU groups joined by PCIe, dataSize per tensor",
    )
    parser.add_argument("--pcieTrunkLanes", type=int, help="Link width between PCIe switches")
    parser.add_argument(
        "--pciePattern", choices=("alltoall", "aligned"), help="GPU exchange pattern"
    )
    parser.add_argument("--pcieSwitches", type=int, help="Switch count for an isolated chain")
    parser.add_argument("--pcieLinkLanes", help="Per-hop widths from the NIC, e.g. 16,8,16")
    parser.add_argument("--pcieHost", action="store_true", help="Target the PCIe host")
    group = parser.add_argument_group("gpu-cluster-sim parameters")
    for field in fields(Scenario):
        group.add_argument(
            "--" + field.name,
            metavar=field.type.__name__,
            default=argparse.SUPPRESS,
            help=f"Default {field.default!r}",
        )
    return parser


def _estimate(parser, args):
    profile = args.pop("protocolConfig")
    curve = args.pop("pcieStriped")
    operation = args.pop("pcieTransfer")
    exchange = args.pop("pcieExchange")
    hierarchy = args.pop("pcieHierarchy")
    trunk = args.pop("pcieTrunkLanes")
    pattern = args.pop("pciePattern")
    switches = args.pop("pcieSwitches")
    lanes = args.pop("pcieLinkLanes")
    host = args.pop("pcieHost")
    try:
        if pattern and not exchange:
            parser.error("--pciePattern requires --pcieExchange")
        if trunk is not None and not (exchange or hierarchy):
            parser.error("--pcieTrunkLanes requires --pcieExchange or --pcieHierarchy")
        if curve:
            if (
                set(args) != {"dataSize"}
                or profile
                or host
                or switches is not None
                or lanes is not None
            ):
                parser.error("Use --pcieStriped with --dataSize only. The curve fixes the layout")
            model = StripedWrites.from_dict(json.loads(curve.read_text(encoding="utf-8")))
            size = int(args["dataSize"])
            out = model.estimate(size)
            result = dict(
                asdict(out),
                operation="striped",
                bytes_per_peer=size,
                total_ns=out.duration_ns,
                total_us=out.duration_ns / 1000,
            )
        elif exchange or hierarchy:
            if profile or host or switches is not None or lanes is not None:
                parser.error("PCIe mesh uses numNodes, gpusPerNode, pcieLanes and pcieTrunkLanes")
            if args.pop("pcieModel", "tlp") != "tlp":
                parser.error("An explicit PCIe exchange requires the TLP model")
            trunk = 16 if trunk is None else trunk
            if hierarchy:
                c = Scenario.pcie_collective(**args)
                result = pcie_hierarchy(c, hierarchy, trunk_lanes=trunk).as_dict()
            else:
                c = Scenario(**parse_flags(args))
                out = pcie_exchange(
                    c, exchange, c.dataSize, pattern=pattern or "alltoall", trunk_lanes=trunk
                )
                result = dict(
                    asdict(out),
                    operation=exchange,
                    bytes_per_peer=c.dataSize,
                    total_ns=out.duration_ns,
                    total_us=out.duration_ns / 1000,
                )
        elif operation:
            if profile or (host and switches is not None):
                parser.error(
                    "Use an isolated PCIe path or a profile, and at most one path override"
                )
            if args.pop("pcieModel", "tlp") != "tlp":
                parser.error("An isolated PCIe transfer requires the TLP model")
            widths = [int(value) for value in lanes.split(",")] if lanes is not None else None
            c = Scenario(**parse_flags(args))
            out = pcie_transfer(
                c,
                operation,
                c.dataSize,
                address=c.rdmaLocalAddress,
                host=host,
                switches=switches,
                link_lanes=widths,
            )
            result = dict(
                asdict(out),
                operation=operation,
                data_bytes=c.dataSize,
                total_ns=out.duration_ns,
                total_us=out.duration_ns / 1000,
            )
        else:
            if switches is not None or host or lanes is not None:
                parser.error("PCIe path overrides require --pcieTransfer")
            result = Surrogate(protocolConfig=profile, **args).estimate().as_dict()
    except (TypeError, ValueError, OSError) as exc:
        parser.error(str(exc))
    return result


def _arguments(request):
    """Use the single-request parser for types, options and mutually exclusive modes."""
    if not isinstance(request, dict):
        raise ValueError("Expected one JSON object per line")
    for name, value in request.items():
        if not name.isidentifier() or name in ("batch", "help"):
            raise ValueError(f"Invalid batch option {name!r}")
        if name == "pcieHost":
            if not isinstance(value, bool):
                raise ValueError("pcieHost requires a JSON boolean")
            if value:
                yield "--pcieHost"
        elif type(value) in (str, int, float):
            yield f"--{name}={value}"
        else:
            raise ValueError(f"Expected a number or string for {name}")


def main(argv=None):
    parser = _parser()
    args = vars(parser.parse_args(argv))
    batch = args.pop("batch")
    if batch is None:
        print(json.dumps(_estimate(parser, args), indent=2, allow_nan=False))
        return

    if dict(args, batch=None) != vars(parser.parse_args([])):
        parser.error("Supply all prediction options inside each batch request")
    prog = parser.prog
    try:
        stream = nullcontext(sys.stdin) if batch == "-" else open(batch, encoding="utf-8")
        with stream as source:
            for lineno, line in enumerate(source, 1):
                if not line.strip():
                    continue
                parser.prog = f"{prog} ({batch}, line {lineno})"
                options = vars(parser.parse_args(list(_arguments(json.loads(line)))))
                options.pop("batch")
                response = _estimate(parser, options)
                print(json.dumps(response, allow_nan=False), flush=True)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
