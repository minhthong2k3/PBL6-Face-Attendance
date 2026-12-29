# PBL6 · Hệ thống chấm công bằng khuôn mặt

Hệ thống dùng YuNet để phát hiện khuôn mặt, MobileNetV2 để nhận diện và MiniFASNetV2 để kiểm tra thật, giả. Máy chủ xử lý từng khuôn mặt, xác định lượt vào hoặc ra theo lịch làm việc và lưu kết quả vào SQLite.

**Chạy thử** · Chọn [Windows](04_Windows/) hoặc [Raspberry Pi 4](03_RaspberryPi/). Cả hai bản đã có sẵn ba mô hình ONNX và chạy độc lập. [Xem hướng dẫn cài đặt](#1-chạy-thử).

**Xem kết quả** · Mở [kiểm thử nhận diện](05_KiemThu/MobileNetV2/C930e/scratch_001/results.json), [kiểm thử thật và giả](05_KiemThu/MiniFASNetV2/results/c930e_B/by_kind.csv) hoặc [số đo trên Pi 4](05_KiemThu/RaspberryPi/results/ket_qua_2253.json).

> Kho riêng tư có 590 ảnh và 24 video kiểm thử C930e. Chỉ sử dụng để đánh giá đồ án trong phạm vi được phép. Vui lòng giữ riêng tư dữ liệu khuôn mặt.

| Thư mục | Bắt đầu đọc từ đâu | Vai trò |
| --- | --- | --- |
| [01_MobileNetV2](01_MobileNetV2/) | [run.py](01_MobileNetV2/run.py) | Nhận diện khuôn mặt, cắt tỉa và huấn luyện phục hồi |
| [02_MiniFASNetV2](02_MiniFASNetV2/) | [run.py](02_MiniFASNetV2/run.py) | Phân biệt người thật và ảnh giả mạo |
| [03_RaspberryPi](03_RaspberryPi/) | [deploy/pi_setup.py](03_RaspberryPi/deploy/pi_setup.py) | Máy chủ HTTPS và kiosk trên Pi 4 |
| [04_Windows](04_Windows/) | [01_CAI_DAT.cmd](04_Windows/01_CAI_DAT.cmd) | Web nhân viên, quản trị và kiosk trên Windows |
| [05_KiemThu](05_KiemThu/) | [MobileNetV2](05_KiemThu/MobileNetV2/), [MiniFASNetV2](05_KiemThu/MiniFASNetV2/), [RaspberryPi](05_KiemThu/RaspberryPi/), [Web](05_KiemThu/Web/) | Mã kiểm thử và số liệu gốc |

Giữ tên và vị trí tương đối của năm thư mục khi sao chép cả bộ để các phép thử tìm đúng dữ liệu. Nếu chỉ cài web, chép riêng thư mục ứng dụng tương ứng đến vị trí cố định **trước khi cài**. Thư mục kiểm thử có ảnh và video cá nhân. Khi chia sẻ, kiểm tra quyền sử dụng dữ liệu và giữ riêng `runtime/`, `tls/` cùng thông tin đăng nhập.

## 1. Chạy thử

**Windows** · Cài Python x64 3.12–3.14 có pip và trình khởi chạy `py`. Trong `04_Windows`, mở lần lượt các tệp sau.

1. `01_CAI_DAT.cmd` tạo môi trường, khởi tạo cơ sở dữ liệu và kiểm tra mô hình. Chỉ cần làm khi cài.
2. `02_CHAY_WEB.cmd` chạy máy chủ. Giữ cửa sổ này mở, truy cập [trang đăng nhập](http://127.0.0.1:8010/) trên máy đó.
3. `03_MO_KIOSK.cmd` mở kiosk kèm quyền thiết bị. Bật camera và nhấn **Bắt đầu** khi sẵn sàng.

**Raspberry Pi 4** · Dùng Raspberry Pi OS 64-bit có giao diện đồ họa, CPython 3.11–3.13, `python3-venv`, OpenSSL và Chromium. Mở terminal trong `03_RaspberryPi` bằng tài khoản người dùng thường. Ở lần cài đầu, thay IP ví dụ bằng IPv4 LAN của Pi.

```bash
python3 -B deploy/pi_setup.py preflight
bash deploy/01_CAI_MOI_TRUONG_PI.sh
bash deploy/02_TAO_HTTPS_PI.sh 192.168.1.50
bash deploy/03_TAO_TAI_KHOAN_VA_MODEL_PI.sh
```

Để trình duyệt tin cậy HTTPS, nhập chứng chỉ CA riêng của Pi `tls/ca.crt` vào kho CA tin cậy của trình duyệt trên Pi và máy truy cập đã được phép. Giữ kín các tệp `.key`. Khi chạy lại, dùng hai lệnh dưới đây trong hai terminal riêng tại `03_RaspberryPi`. Mở terminal thứ hai trên màn hình Pi khi máy chủ đã sẵn sàng.

```bash
bash deploy/04_CHAY_WEB_PI.sh
bash deploy/05_MO_KIOSK_PI.sh
```

Web nhân viên và quản trị dùng địa chỉ dạng `https://192.168.1.50:8443`. Thông tin quản trị lần đầu của mỗi bản nằm tại `runtime/TAI_KHOAN_KHOI_TAO.txt` trong chính bản đó. Dùng Ctrl+C tại terminal máy chủ để dừng.

## 2. Đọc mã ứng dụng

Mỗi bản có `attendance_app/` riêng. Có thể bắt đầu với [cli.py](04_Windows/attendance_app/cli.py) rồi theo các luồng sau.

- **Khởi động** · `cli.py` đọc tham số, `deployment.py` nạp cấu hình, `api.py` tạo ứng dụng và khai báo API.
- **Đăng ký** · `static/index.html`, `static/app.js` và `static/enrollment.js` gọi API. `enrollment.py` xử lý ảnh đăng ký và cập nhật mẫu khuôn mặt.
- **Chấm công** · `static/kiosk.js` gửi yêu cầu. `kiosk.py` điều phối camera và phiên. Đọc `models.py` để hiểu ba mô hình, `early_session.py` và `vendor/attendance_tracking/` để theo dõi từng khuôn mặt.
- **Lưu và xem lại** · `attendance.py` xử lý lịch và lượt vào, ra. `store.py` quản lý dữ liệu. Đọc `spoof_observer.py`, `spoof_policy.py`, `spoof_alerts.py` để hiểu cảnh báo và `static/admin_alerts.js` để xem cách hiển thị.

## 3. Huấn luyện và xuất ONNX

**Dữ liệu cần bổ sung khi huấn luyện lại** · Hai bộ dữ liệu WebFace và CelebA-Spoof được lưu riêng. Để chạy các lệnh huấn luyện, đặt lại dữ liệu đã xử lý cùng các tệp mô tả tương ứng ở `01_MobileNetV2/dataset/` và `02_MiniFASNetV2/dataset/`. Nếu xử lý WebFace từ đầu, đặt các tệp RecordIO gốc trong `01_MobileNetV2/raw_recordio/`. Bước bổ sung này chỉ cần khi huấn luyện hoặc chạy lại các phép đánh giá dùng hai bộ dữ liệu trên.

Mỗi mô hình có `preprocessing/` để chuẩn bị ảnh, `dataset/` là nơi đặt dữ liệu đã xử lý, `model/` chứa kiến trúc mạng và `training/` chứa cách nạp ảnh, huấn luyện, tính chỉ số. Đọc `config.json`, `run.py`, `training/data.py`, `model/`, `training/train.py`, `training/metrics.py`, rồi `export_onnx.py`.

Trong VS Code, chọn môi trường Python 3.12 riêng cho từng mô hình với GPU NVIDIA tương thích PyTorch CUDA 13.0. Tại thư mục của **từng mô hình**, chạy `python -m pip install -r requirements.txt` trước các lệnh dưới đây. Dùng mã lần chạy mới để giữ nguyên `scratch_001` và `pad_002` của báo cáo.

**Trong 01_MobileNetV2**

```powershell
python run.py prepare
python run.py train --run scratch_002
python run.py optimize --run scratch_002
python run.py export --run scratch_002
```

**Trong 02_MiniFASNetV2**

```powershell
python run.py prepare
python run.py train --run-id pad_003
python run.py export --run-id pad_003
```

Xem nhật ký tại `results/logs/`, trọng số tại `results/checkpoints/` và tệp triển khai tại `results/onnx/`. Việc xuất mô hình mới không tự thay mô hình đang dùng trong hai ứng dụng.

**Nếu cần làm lại tiền xử lý**, dùng `python -m preprocessing build --output ../WebFace_moi` trong MobileNetV2 để đọc `raw_recordio/`. Với MiniFASNetV2, dùng `python preprocessing/preprocess.py --help`. Bước này cần bộ CelebA-Spoof thô bên ngoài có `Data/` và `metas/intra_test/`. Kiểm tra cấu trúc dữ liệu bằng lệnh `prepare` trước khi bắt đầu huấn luyện.

## 4. Kiểm thử

Dùng môi trường đã cài cho mô hình tương ứng. Chạy mỗi nhóm lệnh từ thư mục ghi ở đầu nhóm. Mã lấy ngưỡng từ tập hiệu chỉnh trước khi đánh giá tập kiểm thử. Các lần chạy mới dùng `lan_moi/` hoặc `lan_chay/`, tách khỏi kết quả báo cáo.

**Thử ngay với dữ liệu C930e có sẵn** · Trong `05_KiemThu/MobileNetV2`, chạy `python C930e/recognition_c930e.py`. Trong `05_KiemThu/MiniFASNetV2`, chạy `python C930e/run_c930e.py --redetect`.

**Đánh giá WebFace trong 05_KiemThu/MobileNetV2** · Cần bổ sung dữ liệu WebFace.

```powershell
python WebFace/evaluate.py calibrate
python WebFace/evaluate.py test --allow-test
```

**Đánh giá CelebA-Spoof trong 05_KiemThu/MiniFASNetV2** · Cần bổ sung dữ liệu CelebA-Spoof.

```powershell
python CelebA_Spoof/evaluate.py calibrate
python CelebA_Spoof/evaluate.py test --allow-test
```

Xem [kết quả gốc](05_KiemThu/MiniFASNetV2/results/ket_qua.csv) trực tiếp. Để tổng hợp lại các phép thử, dùng `python tong_hop.py` cho lượt gốc hoặc `python tong_hop.py --input lan_chay/pad_002` sau khi chạy đủ CelebA-Spoof và C930e. Hai lệnh tổng hợp cần `calibration.csv` và `test.csv` trong `02_MiniFASNetV2/dataset/manifests/`. Trong `05_KiemThu/RaspberryPi`, dùng `python assemble.py` để đọc số đo đã lưu. Muốn đo lại trên Pi thật, xem điều kiện ở đầu [benchmark.py](05_KiemThu/RaspberryPi/benchmark.py).

**Kiểm thử web trên Windows** · Dùng một môi trường Python kiểm thử riêng, chạy trong `04_Windows` rồi lặp lại lệnh unittest trong `03_RaspberryPi` với cùng môi trường. Các bài về khóa tiến trình và quyền tệp Linux cần chạy trên Linux.

```powershell
python -m pip install -r ../05_KiemThu/Web/backend/requirements.txt
python -B -m unittest discover -s ../05_KiemThu/Web/backend -p "test_*.py"
```

Trong `05_KiemThu/Web/frontend` dùng Node.js và npm để kiểm thử giao diện.

```powershell
npm install
npx playwright install chromium
npm test
```

## 5. Kết quả và trọng số

| Nội dung | Tệp đối chiếu |
| --- | --- |
| MobileNetV2 | [Quá trình huấn luyện và phục hồi](01_MobileNetV2/results/logs/scratch_001/) · [Trọng số](01_MobileNetV2/results/checkpoints/scratch_001/) · [ONNX](01_MobileNetV2/results/onnx/scratch_001/) |
| Nhận diện | [Xác minh trên WebFace](05_KiemThu/MobileNetV2/WebFace/scratch_001/test/) · [Nhận diện 1:N trên tập hỗn hợp](05_KiemThu/MobileNetV2/C930e/scratch_001/results.json) |
| MiniFASNetV2 | [Quá trình huấn luyện](02_MiniFASNetV2/results/logs/pad_002/) · [Trọng số](02_MiniFASNetV2/results/checkpoints/pad_002/) · [ONNX](02_MiniFASNetV2/results/onnx/pad_002/) |
| Phân biệt thật và giả | [Điểm và chỉ số CelebA-Spoof](05_KiemThu/MiniFASNetV2/results/test/) · [Kết quả theo từng tình huống C930e](05_KiemThu/MiniFASNetV2/results/c930e_B/by_kind.csv) |
| Thời gian, FPS và tài nguyên | [Nhật ký đo Pi 4 ngày 27/11/2026](05_KiemThu/RaspberryPi/results/ket_qua_2253.json) · [Mã tại thời điểm đo](05_KiemThu/RaspberryPi/nguon_do_20261127/) |

Một số nhật ký gốc giữ đường dẫn của máy khi thực hiện thí nghiệm. Các lệnh kiểm thử dùng đường dẫn tương đối theo bố cục hiện tại.
