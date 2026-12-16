# Teopard Agent

Hệ thống Bot giao dịch tự động Telegram kết hợp giao diện **Telegram Mini App** cho thị trường **Binance Production** (USD-M Futures & Spot).

| Thành phần | Vị trí | Mô tả & Cổng chạy | Tài liệu chi tiết |
|---|---|---|---|
| **Backend + HTTP API** | Thư mục gốc (`bot.py`) | Python 3.12+: Telegram polling, Auto Scan, quản lý lệnh/TP-SL/PnL và phục vụ REST API tại `127.0.0.1:8787` | [`specifications/AD/bot_entrypoint.md`](specifications/AD/bot_entrypoint.md) |
| **Mini App UI** | `miniapp/` | React 19 + TanStack Start + Vite/Nitro (`node-server`), chạy tại `127.0.0.1:3000` | [`specifications/AD/fe_app_shell.md`](specifications/AD/fe_app_shell.md) |
| **Reverse Proxy** | `ops/teopard-miniapp.nginx` | `nginx` bọc HTTPS (`:443`), định tuyến `/` → `:3000` và `/api/` → `:8787` | [`specifications/AD/deployment.md`](specifications/AD/deployment.md) |
| **Systemd Units** | `systemd/` | `teopard-bot.service` (Bot + API) và `teopard-bot-ui.service` (Mini App UI) | [`specifications/AD/vps_setup.md`](specifications/AD/vps_setup.md) |

---

## 1. Yêu cầu cài đặt trên máy cá nhân (Local PC)

Trước khi bắt đầu, máy tính của bạn cần có sẵn:
- **Git** (kèm OpenSSH `ssh` / `scp` có sẵn trên Windows 10/11)
- **Python 3.12+**
- **Node.js 20+ (LTS)** (có lệnh `npm`)

---

## 2. Clone Repo & Setup môi trường lần đầu

### Bước 2.1 — Tải mã nguồn về máy
```bash
git clone https://github.com/tuannminh1997/earning-agent.git
cd earning-agent
```

### Bước 2.2 — Cài đặt môi trường tự động
- **Trên Windows (nhanh nhất):** Chỉ cần **bấm đúp vào file `setup_env.bat`** ngay ngoài thư mục gốc dự án. Script sẽ tự động:
  1. Tạo môi trường ảo `.venv/` và cài toàn bộ thư viện trong `requirements.txt` + `pytest`.
  2. Chạy `npm install` bên trong thư mục `miniapp/`.
  3. Tạo sẵn file `.env` từ mẫu `.env.example` (nếu chưa có).
- **Trên macOS / Linux (hoặc chạy tay bằng dòng lệnh):**
  ```bash
  python3.12 -m venv .venv
  source .venv/bin/activate          # Windows PowerShell: .\.venv\Scripts\Activate.ps1
  pip install -r requirements.txt pytest

  cp -n .env.example .env
  cd miniapp && npm install && cd ..
  ```

### Bước 2.3 — Điền cấu hình `.env` (khi muốn chạy local)
Mở file `.env` (file này nằm trong `.gitignore`, **tuyệt đối không commit lên Git**) và điền tối thiểu:
- `BOT_TOKEN`: Token lấy từ `@BotFather`.
- `OPENROUTER_API_KEY`: API key của OpenRouter để chạy AI phân tích.
- `ADMIN_USER_IDS`: Telegram User ID của Admin (nhiều ID ngăn cách bằng dấu phẩy).
- `DATA_ENCRYPTION_KEY`: Khóa Fernet dùng mã hóa API key Binance của người dùng. Tạo nhanh bằng lệnh:
  ```bash
  python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
  ```
- `MINI_APP_URL`: Địa chỉ HTTPS công khai của Mini App (ví dụ `https://174-138-24-111.nip.io`).

---

## 3. Chạy thử trên máy Local & Chạy bộ Test

### Chạy ứng dụng ở máy Local
Mở 2 cửa sổ Terminal:
```bash
# Cửa sổ 1 — Chạy Bot + Backend HTTP API (127.0.0.1:8787)
.venv\Scripts\python bot.py        # Linux/macOS: .venv/bin/python bot.py

# Cửa sổ 2 — Chạy giao diện Mini App ở chế độ dev
cd miniapp
npm run dev
```

### Chạy kiểm tra tự động (Unit & Integration Tests)
```bash
# Kiểm tra toàn bộ Backend Python + cú pháp
.venv\Scripts\python -m pytest tests -q
.venv\Scripts\python -m compileall -q .

# Kiểm tra toàn bộ Frontend (Vitest) & thử đóng gói bản build
cd miniapp
npm test
npm run build
```

---

## 4. Khởi tạo VPS mới lần đầu tiên (Fresh VPS Provisioning)

Nếu bạn vừa thuê một máy chủ VPS trắng (Ubuntu 22.04 / 24.04 x64, RAM từ 1 GB trở lên, có địa chỉ IPv4 công khai và đã gắn SSH key), chỉ cần mở **Git Bash** (hoặc Linux/macOS terminal) chạy **1 lệnh duy nhất**:

```bash
./scripts/provision.sh manual --ip <IP_VPS> --ssh-key ~/.ssh/teopard_do --env-file .env
```
*(Nếu chưa trỏ tên miền riêng, script tự động cấp chứng chỉ HTTPS Let's Encrypt hợp lệ qua `<ip-thay-dau-gach>.nip.io`, cài đặt Python `.venv`, Bun, `nginx`, tường lửa `ufw`, sinh khóa mã hóa `/etc/teopard_bot/data_encryption_key`, cài `systemd` và deploy toàn bộ code).*

Xem hướng dẫn chi tiết tại [`specifications/AD/vps_setup.md`](specifications/AD/vps_setup.md).

---

## 5. Deploy cập nhật lên VPS hằng ngày (1-Click Deploy)

> **Nguyên tắc quan trọng:** VPS nhỏ (1 vCPU / 1 GB RAM) **không bao giờ tự chạy `vite build`**. Giao diện `miniapp/` luôn được build ngay trên máy tính của bạn thành `miniapp/.output` rồi mới nén `.tgz` đẩy lên VPS.

### Bước 5.1 — Khai báo kết nối VPS (tùy chọn với `.deploy.env`)
Script deploy tự động nhận diện `SSH_KEY` tại `~/.ssh/teopard_do` (hoặc `C:\Users\admin\.ssh\teopard_do`), `VPS_HOST` từ `BOT_STATIC_IP` và `DOMAIN` từ `MINI_APP_URL`. Nếu bạn dùng IP/key/domain khác, tạo một file `.deploy.env` ở thư mục gốc dự án (Git tự bỏ qua file này):

```ini
VPS_HOST=174.138.24.111
VPS_USER=root
SSH_KEY=C:\Users\admin\.ssh\teopard_do
DOMAIN=174-138-24-111.nip.io
```

### Bước 5.2 — Nhấn chạy Deploy

#### Cách 1: Trên Windows — Bấm đúp 1 cú chuột (Khuyên dùng)
Chỉ cần **bấm đúp vào file `deploy_vps.bat`** ở thư mục gốc dự án (hoặc `scripts\deploy_vps.bat`). Chương trình tự động chạy trọn gói từ đầu tới cuối:
1. **Kiểm tra code local:** Chạy `compileall` và `pytest -q` (nếu có lỗi test sẽ dừng ngay để bảo vệ VPS).
2. **Backup an toàn & Deploy Backend:** Tự sao lưu `/data/bot.db` trên VPS vào `/root/teopard_db_backups/`, đóng gói code Python sạch (không bao giờ đính kèm `.env` hay file `.db`), đẩy lên `/opt/teopard_bot`, chạy migration, khởi động lại `teopard-bot` và kiểm tra không mất bất kỳ plan đang mở nào.
3. **Build & Deploy Frontend Mini App:** Chạy `npm install` + `npm run build` trong `miniapp/` tại máy bạn, kiểm tra khớp mã băm `/assets/index-<hash>.js`, giữ lại bản cũ ở `.output.prev` để dự phòng rollback, đẩy bản mới lên `/opt/teopard-bot-ui/.output` và khởi động lại `teopard-bot-ui`.
4. **Bảng Smoke Check 8 bước:** Tự động kiểm tra HTTPS `/`, `/spot`, `/api/market` (`401`), chặn tải `/.env` (`403`), khớp bundle JS (`200`) và xác nhận cả 3 dịch vụ `teopard-bot`, `teopard-bot-ui`, `nginx` đều `active`.

Bạn cũng có thể chạy lẻ từng phần trong Terminal Windows nếu cần:
```bat
deploy_vps.bat               :: Mặc định (all): Backend + Frontend + Smoke Check
deploy_vps.bat be            :: Chỉ cập nhật Backend Python
deploy_vps.bat fe            :: Chỉ build & cập nhật giao diện Mini App
deploy_vps.bat check         :: Chỉ kiểm tra sức khỏe VPS (không thay đổi gì)
deploy_vps.bat --dry-run     :: In toàn bộ các bước sẽ chạy mà không chạm vào VPS
deploy_vps.bat --install-deps :: Chạy thêm pip install -r requirements.txt trên VPS
deploy_vps.bat --sync-env    :: Đồng bộ file .env từ máy local lên VPS
```

#### Cách 2: Trên Linux / macOS / Git Bash
```bash
./scripts/deploy.sh all      # Deploy trọn gói be -> fe -> check
./scripts/deploy.sh be       # Chỉ Backend
./scripts/deploy.sh fe       # Chỉ Frontend
./scripts/deploy.sh check    # Chỉ chạy bảng Smoke Check
```

---

## 6. Đổi nhanh AI Model / Nhà cung cấp trên VPS

Khi muốn đổi `PLANNER_MODEL` hoặc danh sách `PLANNER_SUPPLIER` trên VPS mà không cần deploy lại toàn bộ:
- Cập nhật `PLANNER_MODEL` / `PLANNER_SUPPLIER` trong `.env` local rồi **bấm đúp vào `set_model.bat`**, hoặc chạy trực tiếp:
  ```bat
  set_model.bat "deepseek/deepseek-v4-flash-0731" "deepinfra,together"
  ```
- Script chỉ cập nhật đúng 2 biến model trên `/opt/teopard_bot/.env` của VPS và khởi động lại `teopard-bot`.

---

## 7. Các nút bấm tiện ích ở thư mục gốc (Tóm tắt nhanh)

| File bấm đúp | Chức năng |
|---|---|
| **`setup_env.bat`** | Cài đặt `.venv`, thư viện Python, `npm install` cho `miniapp/` và khởi tạo `.env` mẫu |
| **`deploy_vps.bat`** | Kiểm tra test → Backup DB VPS → Deploy Backend → Build & Deploy Mini App → Smoke Check |
| **`set_model.bat`** | Đổi nhanh model AI (`PLANNER_MODEL` / `PLANNER_SUPPLIER`) đang chạy trên VPS |

---

## 8. Cấu trúc thư mục dự án

```text
bot.py                  Điểm vào tiến trình chính: nạp env -> khởi tạo DB -> mở HTTP API -> chạy Telegram Bot
setup_env.bat           Nút bấm cài đặt môi trường Local tự động trên Windows
deploy_vps.bat          Nút bấm Deploy trọn gói (Backend + Frontend + Backup DB + Smoke Check) lên VPS
set_model.bat           Nút bấm đổi nhanh AI Model / Supplier trên VPS
api/                    Máy chủ HTTP API phục vụ Telegram Mini App (chạy chung tiến trình bot.py)
core/                   Điều phối phân tích AI, Auto Scan, kiểm tra vốn (capital invariant) và cấu hình
trading/                 Vòng đời plan, tính chỉ báo kỹ thuật, đóng gói dữ liệu thị trường, bảo vệ TP/SL, PnL, phục hồi
execution/              Giao tiếp ký lệnh HMAC-SHA256 trực tiếp với Binance Production (Futures & Spot OCO)
streams/                Luồng WebSocket User Data Stream tăng tốc nhận sự kiện khớp lệnh
credentials/            Quản lý danh sách người dùng (whitelist/admin) và kho khóa API mã hóa Fernet
scheduler/ storage/     Lập lịch tác vụ định kỳ, thông báo Telegram và lưu trữ lịch sử đánh giá SQLite
prompts/                System prompts tiếng Việt cho bộ lập kế hoạch AI (Futures & Spot)
miniapp/                Mã nguồn giao diện Telegram Mini App (React + TanStack Start + Vite/Nitro)
ops/ systemd/           Cấu hình nginx, bảo mật SSH, script migrate dữ liệu và systemd service units
scripts/                Bộ công cụ provision VPS, deploy (Python & Bash), đổi model và replay kiểm thử
tests/                  Bộ kiểm thử tự động pytest cho toàn bộ logic Backend, bảo mật và dòng tiền
specifications/         Tài liệu kiến trúc (AD), hành vi nghiệp vụ (UD) và đặc tả kiểm thử (Testing)
```
