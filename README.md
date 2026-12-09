# vf-trip-logger

Báo cáo mỗi chuyến đi của VinFast VF8 gửi qua Telegram, chạy trên comma (qmpilot / openpilot).

Sau mỗi chuyến, comma đọc log openpilot đã ghi và gửi một tin nhắn như sau:

```
🚗 Chuyến 2026-12-08 07:42 · 23.4 km · 41 phút · TB 34 km/h
🔋 Pin chính: 78% → 71% (52.3 kWh), còn 268 km
   Tiêu thụ 4.1 kWh (17.5 kWh/100 km)
   Sức khỏe pin chính 100.0% (mới = 100%) · cell lệch 12 mV · 27-31 °C
🤖 openpilot lái 19.8/23.4 km (85%) · 3 lần ngắt
🌡 Ngoài trời 24–27 °C · trong xe 23–25 °C · điều hòa bật
🔌 Ắc quy 12V: 13.62 V · sức khỏe ắc quy 92%
🛞 Lốp (bar): trước T 2.45 · P 2.47 | sau T 2.50 · P 2.48
📍 Odo 12.345 km
🅿️ Đỗ xe: https://maps.google.com/?q=...
```

(Số liệu trên chỉ là ví dụ.)

Ngoài ra:

- **Cảnh báo** đứng đầu tin nhắn: lốp non hoặc tụt áp ngay trong chuyến, hai lốp cùng trục lệch nhau, cell pin chính lệch, ắc quy 12V yếu, pin hao nhiều khi đỗ, sức khỏe pin chính giảm một bậc.
- **Sạc**: AC/DC, % trước và sau, kWh vào pin, công suất cao nhất, vị trí trạm sạc.
- **Đỗ xe**: pin hao bao nhiêu từ chuyến trước. Nhắc nếu quên tắt chế độ cắm trại hoặc xe không ngủ sau khi tắt máy.
- **Tổng kết tuần và tháng**: km, kWh/100 km, số lần sạc (và tiền điện nếu nhập giá), % quãng đường openpilot lái.
- **Lệnh Telegram**: `/xe` (pin, lốp, chỗ đỗ của chuyến gần nhất), `/anh` (chụp camera trước và trong xe khi xe đã tắt máy), `/help`.

Script chỉ **đọc** log có sẵn trên comma, không gửi gì lên CAN của xe. Bot chỉ trả lời chat đã đăng ký.

## Yêu cầu

- comma 3X / comma 4 chạy **qmpilot** cho VinFast (script dùng DBC `vinfast_vf8_info_can` có sẵn trong qmpilot).
- **Red panda USB cắm vào cổng MHU** (CAN info, bus 4). Không có nó thì chỉ còn số km và thống kê openpilot. Pin, lốp, sạc, nhiệt độ sẽ trống.
- Đã bật SSH trên comma (Settings → Developer → SSH, thêm GitHub username có SSH key).
- comma có Internet (wifi hoặc SIM) để gửi Telegram. Tin nhắn được xếp hàng và gửi khi có mạng.
- Đã thử trên VF8. Các xe VinFast khác có thể khác tên tín hiệu.

## Cài đặt

1. Trong Telegram, nhắn [@BotFather](https://t.me/BotFather) → `/newbot` → lấy **token** của bot.
2. SSH vào comma và chạy:

```bash
cd /data && git clone https://github.com/tamcv90/vf-trip-logger.git && vf-trip-logger/install.sh
```

3. Dán token khi được hỏi (không hiện lên màn hình), nhắn một tin bất kỳ cho bot, rồi nhấn Enter. Bot sẽ gửi tin nhắn thử "kết nối Telegram OK".

Xong. Từ giờ comma tự chạy script mỗi lần khởi động và tự cập nhật bản mới từ repo này (áp dụng từ lần khởi động sau). Lần chạy đầu không gửi báo cáo các chuyến cũ, chỉ các chuyến từ nay.

Token và dữ liệu nằm trong `/data/vf_trip_logger/` trên comma (`telegram.env`, `trips.csv`, `state.json`), không bao giờ nằm trong git.

## Tùy chỉnh

Các ngưỡng nằm ở đầu `trip_logger.py`, ví dụ:

- `SEND_LOCATION = True`: gửi link Google Maps chỗ đỗ xe và trạm sạc. Đặt `False` nếu không muốn gửi vị trí.
- `TIRE_LOW_WARN_BAR`, `TIRE_LOW_CRIT_BAR`: ngưỡng báo lốp non.
- `MIN_KM`: chuyến ngắn hơn thì chỉ ghi lại, không nhắn.

Giá điện để tính tiền sạc trong báo cáo tháng: thêm dòng `CHARGE_PRICE_VND_KWH=3858` vào `/data/vf_trip_logger/telegram.env`.

Nếu sửa script trên comma, `git pull` lúc khởi động sẽ không ghi đè được (nó chỉ fast-forward). Muốn giữ chỉnh sửa riêng thì fork repo này.

## Kiểm tra và gỡ lỗi

```bash
tail -f /data/vf_trip_logger/log.txt
```

Xem báo cáo của một chuyến mà không gửi Telegram:

```bash
cd /data/openpilot && PYTHONPATH=/data/openpilot /usr/local/venv/bin/python3 /data/vf-trip-logger/trip_logger.py route <tên-route>
```

Tên route lấy trong `/data/media/0/realdata/` (phần trước `--<số segment>`).

Xem tổng kết tuần/tháng: `trip_logger.py report week` hoặc `trip_logger.py report month`.

## Gỡ bỏ

```bash
sed -i '\#/data/vf-trip-logger/start.sh#d' /data/continue.sh && pkill -f trip_logger.py; rm -rf /data/vf-trip-logger /data/vf_trip_logger
```

## Giấy phép

MIT. Dùng tự chịu trách nhiệm: đây là công cụ theo dõi, không thay thế cảnh báo của xe.
