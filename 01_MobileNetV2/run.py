"""MobileNetV2. Chạy prepare, train, optimize rồi export theo thứ tự."""

import argparse
from pathlib import Path


def request_stop(root, name, stage):
    from training.runtime import checkpoint_path, run_path

    folder = run_path(root, name) / stage
    if not (checkpoint_path(root, name, stage) / "last.pt").is_file() or (folder / "complete.json").exists():
        raise ValueError("No unfinished stage with a checkpoint. Check run name and stage.")
    (folder / "STOP_REQUESTED").touch()
    print("Stop requested. Wait for STOPPED_RESUMABLE in the training terminal.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("prepare", help="Verify the WebFace files and protocol")
    for name in ("train", "optimize", "export", "stop"):
        command = sub.add_parser(name)
        command.add_argument("--run", default="scratch_001", help="Use the same ID for all stages")
        if name in ("train", "optimize"):
            command.add_argument("--resume", action="store_true", help="Continue from last.pt")
        if name == "stop":
            command.add_argument("--stage", choices=("scratch", "recovery"), required=True)
    args = parser.parse_args()
    root = Path(__file__).resolve().parent

    if args.command == "prepare":
        from preprocessing.prepare import prepare

        prepare(root)
    elif args.command in ("train", "optimize"):
        # Hai giai đoạn dùng chung vòng lặp. Chỉ optimize mới tạo teacher và student.
        from training.train import train

        print(f"MobileNetV2 | {args.command} | {args.run} | Loading manifests...", flush=True)
        train(root, args.run, resume=args.resume, recovery=args.command == "optimize")
    elif args.command == "stop":
        request_stop(root, args.run, args.stage)
    elif args.command == "export":
        from export_onnx import export_models

        export_models(root, args.run)


if __name__ == "__main__":
    main()
