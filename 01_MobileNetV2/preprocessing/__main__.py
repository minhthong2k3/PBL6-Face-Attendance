"""Tiền xử lý WebFace từ RecordIO hoặc sinh lại cách chia trên ảnh đã xuất."""

import argparse
import sys
from pathlib import Path


def main():
    # Giữ dấu tiếng Việt khi PowerShell chuyển hướng kết quả sang tệp hoặc đường ống.
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(prog="python -m preprocessing", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    build_cmd = commands.add_parser("build", help="Xuất train, validation và test theo danh tính")
    build_cmd.add_argument("--source", type=Path, default=Path(__file__).resolve().parents[1] / "raw_recordio", help="Thư mục có train.rec, train.idx, property")
    build_cmd.add_argument("--output", type=Path, required=True, help="Thư mục mới chứa ảnh và danh sách")
    protocol_cmd = commands.add_parser("protocol", help="Tạo chỉ số và cặp ảnh cho WebFace PBL6")
    protocol_cmd.add_argument("--dataset", type=Path, default=Path("dataset"))
    protocol_cmd.add_argument("--output", type=Path, required=True, help="Tệp JSON mới ngoài thư mục ảnh")
    args = parser.parse_args()
    if args.command == "build":
        from .webface import build
        build(args.source, args.output)
    else:
        from .protocol import create
        create(args.dataset, args.output)


if __name__ == "__main__":
    main()
