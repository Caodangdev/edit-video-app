# 🎬 Video Editor Tool

Ứng dụng desktop xử lý video hàng loạt với giao diện tối (dark theme), viết bằng Python + PySide6 + FFmpeg.

---

## ✨ Tính năng

| Module | Mô tả |
|---|---|
| 📁 Import Media | Quản lý danh sách file video/ảnh cần xử lý |
| 💧 Watermark Động | Thêm watermark text hoặc ảnh chuyển động sin/cos |
| 🔤 Text Tiêu Đề | Chèn tiêu đề lên toàn bộ video |
| ✂️ Cắt Video | Chia video theo số giây hoặc file TXT mốc thời gian |
| ⚙️ Cài Đặt | Cấu hình đường dẫn FFmpeg, thư mục xuất, preset |

---

## 📁 Cấu trúc thư mục

```
project/
├── main.py                         # Entry point
├── requirements.txt
├── README.md
├── config/
│   └── settings.json               # Tự tạo khi chạy lần đầu
├── core/
│   ├── __init__.py
│   ├── ffmpeg_worker.py            # FFmpeg worker thread (QThread)
│   ├── settings_manager.py         # Singleton settings (dot-notation)
│   └── video_utils.py              # probe, calc_segments, parse_cut_txt…
└── ui/
    ├── __init__.py
    ├── main_window.py              # MainWindow + sidebar nav
    ├── styles/
    │   ├── __init__.py
    │   └── dark_theme.py           # QSS stylesheet
    └── widgets/
        ├── __init__.py
        ├── common.py               # Card, LogBox, ProgressSection, DirPicker…
        ├── import_media_widget.py
        ├── watermark_widget.py
        ├── text_title_widget.py
        ├── cut_video_widget.py
        └── settings_widget.py
```

---

## 🚀 Cài đặt & Chạy

### 1. Yêu cầu hệ thống

- Python 3.10+
- FFmpeg & FFprobe đã cài đặt (hoặc chỉ định đường dẫn trong Cài Đặt)

### 2. Cài đặt thư viện

```bash
pip install -r requirements.txt
```

### 3. Chạy ứng dụng

```bash
python main.py
```

---

## 🔧 Cài FFmpeg

### Windows
1. Tải tại https://ffmpeg.org/download.html (build gợi ý: gyan.dev)
2. Giải nén, ví dụ vào `C:\ffmpeg\`
3. Trong ứng dụng → **Cài Đặt** → nhập đường dẫn:
   - ffmpeg:  `C:\ffmpeg\bin\ffmpeg.exe`
   - ffprobe: `C:\ffmpeg\bin\ffprobe.exe`

### macOS
```bash
brew install ffmpeg
```

### Linux
```bash
sudo apt install ffmpeg      # Ubuntu/Debian
sudo dnf install ffmpeg      # Fedora
```

---

## 📖 Hướng dẫn sử dụng

### Import Media
1. Nhấn **➕ Chọn File** hoặc **📂 Chọn Thư Mục**
2. Danh sách file sẽ tự động đồng bộ sang các tab khác
3. Nhấn **💾 Lưu Đường Dẫn** để ghi nhớ qua các lần mở app

### Watermark Động
- **Tab Text**: cấu hình chữ, font, màu, opacity
- **Tab Image**: chọn ảnh PNG watermark, kích thước, opacity
- **Tab Chuyển Động**: điều chỉnh tốc độ sin/cos theo trục X, Y
- **Tab Xuất**: chọn thư mục, codec, nhấn **▶ Bắt Đầu**

### Text Tiêu Đề
- Nhập nội dung, chọn font/màu/viền/vị trí
- Có thể giới hạn thời gian hiển thị (giây bắt đầu – kết thúc)

### Cắt Video
**Cắt theo số giây:**
- Tab 1: đặt độ dài mỗi đoạn (ví dụ 30s)
- Tab Xuất: chọn chế độ (nhanh/chính xác) → Bắt Đầu

**Cắt theo file TXT:**

Format A:
```
00:00:00 - 00:00:10
00:00:15 - 00:00:45
```

Format B:
```
start=00:00:00,end=00:00:10,name=intro
start=00:00:15,end=00:00:45,name=main
```

---

## ⚙️ Settings JSON

File `config/settings.json` được tạo tự động. Các key quan trọng:

```json
{
  "ffmpeg_path": "ffmpeg",
  "ffprobe_path": "ffprobe",
  "default_import_dir": "",
  "default_output_dir": "",
  "export": {
    "codec": "libx264",
    "crf": 23,
    "preset": "fast",
    "keep_audio": true
  }
}
```

---

## 🐛 Xử lý lỗi thường gặp

| Lỗi | Giải pháp |
|---|---|
| `ffmpeg không tìm thấy` | Vào Cài Đặt → nhập đường dẫn đầy đủ → Kiểm Tra |
| Video không có thời lượng | File bị hỏng, thử mở bằng VLC trước |
| Màn hình trắng khi khởi động | Kiểm tra `pip install PySide6` đã thành công |
| Cắt video bị lệch khung | Dùng chế độ **Chính xác (re-encode)** thay vì copy stream |

---

## 📄 License

MIT License – sử dụng tự do cho mục đích cá nhân và thương mại.