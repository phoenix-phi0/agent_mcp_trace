"""用代码画程序图标 icon.ico（不依赖 Pillow，不用任何商标图）：蓝色圆角方块上三个白色节点连成一条流程线。

    python make_icon.py [输出路径]      # 默认写到本目录的 icon.ico

ICO 里放 16/24/32/48/64/128/256 七个尺寸，每个都是 PNG（Windows Vista 以后都认）。
"""
import struct
import sys
import zlib
from pathlib import Path

SIZES = (16, 24, 32, 48, 64, 128, 256)
BG = (45, 91, 227)          # #2d5be3，和查看器登录页按钮同色
FG = (255, 255, 255)


def _cover(px, py, size):
    """(px, py) 像素中心在 0..1 坐标里的颜色和不透明度。"""
    x, y = (px + 0.5) / size, (py + 0.5) / size
    # 圆角方块
    r, m = 0.18, 0.04
    lo, hi = m, 1 - m
    cx = min(max(x, lo + r), hi - r)
    cy = min(max(y, lo + r), hi - r)
    if x < lo or x > hi or y < lo or y > hi or (x - cx) ** 2 + (y - cy) ** 2 > r * r:
        return None
    nodes = ((0.27, 0.30), (0.50, 0.70), (0.73, 0.30))
    for nx, ny in nodes:
        if (x - nx) ** 2 + (y - ny) ** 2 <= 0.105 ** 2:
            return FG
    w = max(0.045, 1.5 / size)
    for (ax, ay), (bx, by) in zip(nodes, nodes[1:]):
        dx, dy = bx - ax, by - ay
        k = max(0.0, min(1.0, ((x - ax) * dx + (y - ay) * dy) / (dx * dx + dy * dy)))
        if (x - ax - k * dx) ** 2 + (y - ay - k * dy) ** 2 <= w * w:
            return FG
    return BG


def render(size, ss=4):
    """RGBA 行列表，ss×ss 超采样抗锯齿。"""
    rows = []
    for py in range(size):
        row = bytearray()
        for px in range(size):
            acc = [0, 0, 0, 0]
            for sy in range(ss):
                for sx in range(ss):
                    c = _cover(px * ss + sx, py * ss + sy, size * ss)
                    if c:
                        acc[0] += c[0]; acc[1] += c[1]; acc[2] += c[2]; acc[3] += 1
            n = acc[3]
            row += bytes((acc[0] // n, acc[1] // n, acc[2] // n, 255 * n // (ss * ss))) if n else b"\0\0\0\0"
        rows.append(bytes(row))
    return rows


def png(size):
    rows = render(size)
    raw = b"".join(b"\0" + r for r in rows)

    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))


def ico(sizes=SIZES):
    images = [png(s) for s in sizes]
    head = struct.pack("<HHH", 0, 1, len(images))
    offset = 6 + 16 * len(images)
    entries = b""
    for s, data in zip(sizes, images):
        entries += struct.pack("<BBBBHHII", s % 256, s % 256, 0, 0, 1, 32, len(data), offset)
        offset += len(data)
    return head + entries + b"".join(images)


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    out = Path(argv[0]) if argv else Path(__file__).resolve().parent / "icon.ico"
    out.write_bytes(ico())
    print(f"已生成 {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
