# PBL6 · Hệ thống chấm công bằng khuôn mặt

<p align="center">
  <a href="https://minhthong2k3.github.io/PBL6-Face-Attendance/">
    <img src="https://raw.githubusercontent.com/minhthong2k3/PBL6-Face-Attendance/gh-pages/kiosk.jpg" width="480" alt="Xem video demo hệ thống chấm công trên Raspberry Pi 4">
  </a>
  <br>
  <a href="https://minhthong2k3.github.io/PBL6-Face-Attendance/"><strong>▶ Xem video demo trên Raspberry Pi 4</strong></a> · 7 phút 53 giây
</p>

## Giới thiệu

Hệ thống cho phép nhiều nhân viên chấm công cùng lúc trước một camera. Khi người dùng nhấn **Bắt đầu** trên kiosk, hệ thống xử lý từng khuôn mặt bằng ba mô hình AI.

- **YuNet** phát hiện khuôn mặt và xác định năm điểm mốc để căn chỉnh ảnh.
- **MobileNetV2** trích xuất đặc trưng và đối sánh với khuôn mặt nhân viên đã đăng ký.
- **MiniFASNetV2** đánh giá dấu hiệu giả mạo từ ảnh in hoặc hình ảnh, video trên màn hình.

Với mỗi nhân viên đã xác minh, hệ thống dựa vào lịch làm việc và lịch sử chấm công để xác định **Check-IN** hoặc **Check-OUT**. Kết quả được lưu vào SQLite để nhân viên tra cứu và quản trị viên theo dõi trên web.

## Cấu trúc thư mục

| Thư mục | Chức năng |
| --- | --- |
| [01_MobileNetV2](01_MobileNetV2/) | Tiền xử lý ảnh, huấn luyện, tối ưu và xuất mô hình nhận diện khuôn mặt. |
| [02_MiniFASNetV2](02_MiniFASNetV2/) | Tiền xử lý ảnh, huấn luyện và xuất mô hình phân biệt khuôn mặt thật và giả mạo. |
| [03_RaspberryPi](03_RaspberryPi/) | Máy chủ web HTTPS, kiosk và bộ cài đặt cho Raspberry Pi 4. |
| [04_Windows](04_Windows/) | Bộ cài đặt, máy chủ web và kiosk chạy trực tiếp trên Windows. |
| [05_KiemThu](05_KiemThu/) | Mã và dữ liệu kiểm thử hai mô hình, ứng dụng web và hiệu năng trên Raspberry Pi 4. |

## Chạy thử

Chọn **một** trong hai nền tảng dưới đây. Mỗi bản có sẵn ba mô hình ONNX và có thể chạy độc lập. Sau khi cài đặt, thông tin đăng nhập quản trị viên ban đầu nằm trong `runtime/TAI_KHOAN_KHOI_TAO.txt` của bản đã chọn.

### Windows

Cài Python 64-bit phiên bản 3.12–3.14 kèm `pip` và trình khởi chạy `py`. Mở thư mục [04_Windows](04_Windows/) và thực hiện lần lượt.

1. Chạy `01_CAI_DAT.cmd` để cài thư viện, tạo cơ sở dữ liệu và kiểm tra mô hình. Chỉ thực hiện ở lần cài đầu.
2. Chạy `02_CHAY_WEB.cmd` và giữ cửa sổ này mở. Nhân viên và quản trị viên truy cập [http://127.0.0.1:8010/](http://127.0.0.1:8010/) trên cùng máy.
3. Chạy `03_MO_KIOSK.cmd` để mở kiosk. Nhấn **Mở camera** rồi **Bắt đầu**.

### Raspberry Pi 4

Dùng Raspberry Pi OS 64-bit có giao diện đồ họa, Python 3.11–3.13, `python3-venv`, OpenSSL và Chromium. Mở terminal trong [03_RaspberryPi](03_RaspberryPi/) bằng tài khoản người dùng thường.

**Cài lần đầu.** Thay `192.168.1.50` bằng địa chỉ IPv4 của Pi trong mạng nội bộ.

```bash
python3 -B deploy/pi_setup.py preflight
bash deploy/01_CAI_MOI_TRUONG_PI.sh
bash deploy/02_TAO_HTTPS_PI.sh 192.168.1.50
bash deploy/03_TAO_TAI_KHOAN_VA_MODEL_PI.sh
```

Nhập chứng chỉ `tls/ca.crt` vào kho chứng chỉ CA tin cậy của trình duyệt trên Pi và các máy được phép truy cập. Giữ kín các tệp `.key`.

**Khởi động máy chủ.** Chạy lệnh sau và giữ terminal mở.

```bash
bash deploy/04_CHAY_WEB_PI.sh
```

Khi máy chủ đã sẵn sàng, nhân viên và quản trị viên có thể truy cập `https://192.168.1.50:8443` bằng địa chỉ IP đã dùng khi cài đặt.

**Mở kiosk.** Mở terminal thứ hai ngay trên màn hình Pi, vào thư mục `03_RaspberryPi` và chạy lệnh sau.

```bash
bash deploy/05_MO_KIOSK_PI.sh
```

Nhấn **Mở camera** rồi **Bắt đầu**. Từ lần sau, chỉ cần chạy lại hai lệnh khởi động máy chủ và mở kiosk.
