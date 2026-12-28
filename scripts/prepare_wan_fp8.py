"""Prepare the Windows Wan 5B FP8 working copy without mapping the FP16 archive in PyTorch."""
import json
import math
import struct
import sys
from pathlib import Path
from tempfile import TemporaryDirectory


def prepare(source: Path, target: Path):
    import torch
    from safetensors.torch import save_file
    from safetensors import safe_open

    if target.exists():
        raise FileExistsError(target)
    tensors = {}
    with source.open("rb") as file:
        size, = struct.unpack("<Q", file.read(8))
        if not 0 < size <= 16_000_000:
            raise ValueError("Invalid header size")
        header = json.loads(file.read(size))
        metadata = header.pop("__metadata__", None)
        pos = 0
        for name, spec in sorted(header.items(), key=lambda pair: pair[1]["data_offsets"][0]):
            start, end = spec["data_offsets"]
            shape = spec["shape"]
            if (spec["dtype"] != "F16" or start != pos or not 0 < end-start <= 512*1024**2
                    or not all(type(n) is int and n > 0 for n in shape)
                    or math.prod(shape)*2 != end-start):
                raise ValueError(f"Expected dense FP16 weights: {name}")
            buf = bytearray(end-start)
            if file.readinto(buf) != len(buf):
                raise EOFError(name)
            weight = torch.frombuffer(buf, dtype=torch.float16).reshape(shape)
            converted = weight.to(torch.float8_e4m3fn)
            if (converted.view(torch.uint8).bitwise_and(127) == 127).any():
                raise ValueError(f"FP8 overflow in {name}")
            tensors[name] = converted
            pos = end
        if file.read(1) or not tensors:
            raise ValueError("Unaccounted weights")
    with TemporaryDirectory(dir=target.parent) as tmp:
        output = Path(tmp) / target.name
        save_file(tensors, str(output), metadata=metadata)
        count = len(tensors)
        tensors.clear()
        with safe_open(str(output), framework="np") as f:
            if len(f.keys()) != count or set(f.keys()) != set(header):
                raise ValueError("Incomplete FP8 archive")
        output.rename(target)
        print(f"Prepared {count} tensors, {target.stat().st_size} bytes")


if __name__ == "__main__":
    import torch
    torch.set_num_threads(4)
    prepare(*map(Path, sys.argv[1:]))
