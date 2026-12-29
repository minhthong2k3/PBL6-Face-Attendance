"""Tính Bảng 13–15 từ số đo Pi 4. Chạy python -B assemble.py để đọc nhật ký gốc."""
import argparse
import json
import math
import sys
import statistics as st
from pathlib import Path

RESULTS = Path(__file__).resolve().parent / "results"


def distribution(values):
    a = sorted(values)
    if not a:
        raise ValueError("Thiếu mẫu thời gian xử lý.")
    return dict(n=len(a), mean=st.mean(a), median=st.median(a),
                p95_nearest_rank=a[math.ceil(.95 * len(a)) - 1], min=a[0], max=a[-1])


def resources(rows):
    rows = [r for r in rows if r["cpu_system_busy_percent"] is not None
            and r["temperature_c"] is not None]
    if not rows:
        return {"n": 0}
    return dict(n=len(rows),
                cpu_mean=st.mean(r["cpu_system_busy_percent"] for r in rows),
                ram_GiB_mean=st.mean(r["memory_used_total_minus_available_bytes"] / 2**30 for r in rows),
                max_temp=max(r["temperature_c"] for r in rows),
                swap_max_bytes=max(r["swap_used_bytes"] for r in rows),
                throttle_masks=sorted({r["throttled_mask"] for r in rows if r["throttled_mask"] is not None}))


def assemble(data, idle_rows, live_rows):
    """Tổng hợp bốn phiên đơn, chỉ lấy thời gian từ lệnh bắt đầu đến khi nhận kết quả."""
    runs = data["sessions"]
    windows = [(s["start"], s["end"]) for s in runs]
    if len(runs) != 4 or len(data["commits"]) != 4:
        raise ValueError("Cần bốn phiên, mỗi phiên ghi đúng một lượt.")

    def inside(t):
        return any(a <= t <= b for a, b in windows)

    def within(r):
        end = r["monotonic_seconds"]
        return any(a <= end - r["interval_seconds"] and end <= b for a, b in windows)

    def phase(label):
        return resources([r for r in idle_rows if r["phase"] == label and not r["phase_transition_interval"]])

    ai = [f for f in data["frames"] if f[4] and inside(f[1])]
    if len({f[2] for f in ai}) != len(ai):
        raise ValueError("Số thứ tự khung hình AI bị trùng.")
    cases = []
    for s, (a, b), (_, ce, status) in zip(runs, windows, data["commits"]):
        if not a < ce <= b or status != "COMMITTED":
            raise ValueError("Lượt ghi không hợp lệ hoặc ngoài thời gian phiên.")
        cases.append(dict(direction=s["direction"], committed=s["status"],
                          seconds_until_store_commit=ce-a, seconds_until_observed=b-a,
                          ai_completed=sum(a <= f[1] <= b for f in ai),
                          camera_reads=sum(a <= t <= b for _, t in data["captures"])))
    duration = sum(b - a for a, b in windows)
    cam = sum(c["camera_reads"] for c in cases)
    stages = {k: distribution([1000 * (b-a) for a, b in samples if inside(a) and inside(b)])
              for k, samples in data["stages"].items()}
    live = dict(observation_seconds=duration, ai_completed=len(ai),
                one_face_frames=sum(f[3] == 1 for f in ai), camera_frames=cam,
                ai_fps=len(ai)/duration, camera_fps=cam/duration,
                store_commit_seconds=distribution([c["seconds_until_store_commit"] for c in cases]),
                opencv_threads=data["opencv_threads"], per_stage_ms=stages, successful=len(cases))
    measurements = dict(idle_settled=phase("idle_camera_off"), preview_only=phase("preview_only"),
                        live_in_session_only=resources([r for r in live_rows if within(r)]))
    return dict(cases=cases, live=live, resources=measurements)


def print_tables(report):
    cases, live, preview = report["cases"], report["live"], report["preview_http"]
    if ([c["direction"] for c in cases] != ["IN", "OUT", "IN", "OUT"]
            or any(c["committed"] != ["COMMITTED"] for c in cases)):
        raise ValueError("Cần một người thực hiện đủ hai cặp Check-IN/Check-OUT thành công.")
    seconds = sum(c["seconds_until_observed"] for c in cases)
    camera = sum(c["camera_reads"] for c in cases)
    ai = sum(c["ai_completed"] for c in cases)
    if (not math.isclose(seconds, live["observation_seconds"]) or camera != live["camera_frames"]
            or ai != live["ai_completed"] or seconds <= 0 or preview["seconds"] <= 0):
        raise ValueError("Số đo từng lượt không khớp tổng hợp.")
    print(f'{report["date"]}  |  4 phiên, tổng {seconds:.2f} s  |  Preview riêng {preview["seconds"]:.2f} s')
    print("\nBảng 13. Thời gian xử lý AI trung bình")
    total = 0
    for key, name in [("yunet", "YuNet"), ("encoder", "MobileNetV2"), ("pad", "MiniFASNetV2")]:
        stage = live["per_stage_ms"][key]
        print(f'{name}\t{stage["mean"]:.2f} ms\t({stage["n"]} mẫu)')
        total += stage["mean"]
    # Tổng ba trung bình, chưa tính so khớp, camera và ghi SQLite.
    print(f"Tổng ba mô hình\t{total:.2f} ms")
    print("\nBảng 14. Tốc độ trung bình\nPhép đo\tSố khung hình\tFPS")
    for name, count, duration in [("Webcam C930e", camera, seconds),
                                  ("Preview", preview["different_images"], preview["seconds"]),
                                  ("Xử lý AI", ai, seconds)]:
        print(f"{name}\t{count}\t{count/duration:.2f}")
    print("\nBảng 15. Mức sử dụng tài nguyên\nTrạng thái\tCPU\tRAM\tNhiệt độ cao nhất\tSố mẫu")
    for key, name in [("idle_settled", "Chờ, camera tắt"), ("preview_only", "Preview"),
                      ("live_in_session_only", "Chấm công")]:
        r = report["resources"][key]
        if not r["n"]:
            print(f"{name}\tKhông có khoảng đo trọn vẹn.")
            continue
        print(f'{name}\t{r["cpu_mean"]:.1f}%\t{r["ram_GiB_mean"]:.2f} GiB\t{r["max_temp"]:.1f} °C\t{r["n"]}')


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("json", type=Path, nargs="?", default=RESULTS / "ket_qua_2253.json",
                        help="Nhật ký đo, mặc định là results/ket_qua_2253.json")
    print_tables(json.loads(parser.parse_args().json.read_text(encoding="utf-8-sig")))

