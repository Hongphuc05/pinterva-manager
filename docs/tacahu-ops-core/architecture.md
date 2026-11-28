# Kiến trúc hiện hành

## Mục tiêu và boundary

Tacahu Ops là dashboard nội bộ quản lý design job từ Printerval/platform: lấy dữ liệu,
phân loại/phân công, theo dõi tiến độ, nhận bài, đồng bộ trạng thái và xử lý Fix. Đây
không phải bản sao của Printerval: **PostgreSQL là nguồn sự thật cho workflow nội bộ**.

```text
React SPA ── /api ── FastAPI command/query layer ── PostgreSQL
                    │              │
                    │              ├── Redis + Celery (queue, beat, workers)
                    │              ├── private/local asset volumes
                    │              └── Printerval HTTP API, Playwright fallback
                    │
                    └── optional Telegram notifications/control callbacks
                         └── Admin-managed private/group routing + editable text templates
```

## Thành phần runtime

- `frontend/`: React, TypeScript, Vite, Tailwind; FastAPI phục vụ `frontend/dist` khi
  build production tồn tại.
- `app/api/`: HTTP API, xác thực session/bearer, platform scope và response sanitization.
- `app/application/` + `app/domain/`: rule nghiệp vụ, state transition, idempotency,
  optimistic concurrency và audit event.
- `app/adapters/db/`: SQLAlchemy model và Alembic migration.
- `app/workers/`: Celery cho crawl, status sync, external assignment/review writes,
  Google Sheet backup, Telegram notification và tạo/điều phối job duplicate-image.
- `compose.yaml` / `compose.production.yaml`: API, migration, Redis, PostgreSQL,
  general worker, serialized assignment worker, Celery Beat và Cloudflare Tunnel.
  DINO không chạy trong Compose production.

### Telegram management boundary

Telegram là side channel tùy chọn. `User.telegram_chat_id` vẫn là kết nối chat riêng; Admin có
thể gắn thêm một group đã được Bot API xác thực và chọn mode gửi cho từng designer. Resolver trong
`telegram_service` là điểm duy nhất quyết định đích gửi designer; mode `group` thiếu verification
thì bỏ qua có kiểm soát, không âm thầm gửi sang DM. Nội dung message được render từ template lưu
trong PostgreSQL với placeholder allowlist; token bot, callback token và quyền workflow không nằm
trong template.

Các thay đổi mapping/mode/template được ghi vào `telegram_configuration_audits`. Callback Fix của
Admin vẫn dùng chat riêng hiện hành và các state/approval vẫn do API/PostgreSQL quyết định.

Admin và Support làm việc **xuyên acc mẹ** với một lần nối bot: tin cho Admin (`_get_admin_chat_ids`)
và tin lô mới cho Support gửi cho mọi tài khoản role đó, không lọc theo `users.platform_id`; dòng đầu
tin ghi tên acc mẹ (`🏢 <tên>`). Một chat nối với nhiều tài khoản cùng role (vd `admin` và `thuyhuong`) chỉ nhận mỗi tin một lần. Nút Telegram mang acc mẹ của nó trong payload (vd `/check` có một nút
**Có** cho mỗi acc), không suy ra từ acc của người bấm.

### Support duplicate-image comparison

`support_compare_image/dup-compare/agent.py` là process duy nhất sở hữu runtime Hugging Face
DINOv2. Nó chạy trên máy của Support và chỉ nói chuyện với API (`/api/support-worker/*`) bằng HTTPS:
không có quyền vào PostgreSQL. Máy được cấp quyền một lần: khi Support đăng nhập trên máy có agent, web
hỏi "Cho phép dùng GPU/CPU của máy này?"; **Có** thì web gọi `POST /support-worker/devices/grant`, nhận
token của máy và giao cho agent qua `http://127.0.0.1:8765/connect` (agent chỉ nhận từ `Origin` của
web Tacahu và `Host` loopback). Agent lưu token vào volume cache nên khởi động lại vẫn online mà không cần
trang web. Token hết hạn sau 30 ngày, hoặc khi tài khoản chủ máy bị khóa/xóa; máy dừng khi bấm **Dừng
máy này** trên chính máy đó (agent tự gọi `POST /support-worker/self/revoke`). Model được cache
trong process giữa các job; production VPS không cài `torch`, `transformers` hay tải checkpoint.

**Một máy chạy cho cả nhóm:** chỉ cần một máy bật Docker và một tài khoản Support đăng nhập trên máy đó
bấm **Cho phép**. Agent claim job của **mọi acc mẹ** (pool máy chung từ 28/11/2026), nên các tài khoản Support khác không cần chạy
Docker hay cấp quyền gì thêm: họ tạo job (`/check`), xem hàng đợi và thao tác bình thường. Mỗi request
của agent kèm header `X-Agent-Info` (loại máy cpu/mps/cuda, pha tải pool/so sánh, tiến độ), server lưu
vào `worker_devices.agent_info` sau khi lọc theo danh sách field cho phép, và `GET
/support-worker/queue` trả `hosts` (tên máy, tài khoản chủ máy, trạng thái, tiến độ) cho mọi Support. Máy chạy miễn là agent còn online: không cần chủ máy mở web hay còn đăng nhập. Chỉ chủ
máy (hoặc chính máy đó) dừng được; API `devices/{id}/revoke` từ chối tài khoản khác. Khi dừng, hết hạn
hoặc agent im quá 60 giây thì máy rời trạng thái chạy trong danh sách `hosts`.

Job chỉ được tạo khi Support xác nhận: lệnh `/check` trên Telegram (hoặc nút **Kiểm tra trùng** trên
tab **Chưa kiểm tra**) đếm các order chưa từng được so sánh, hỏi **Có**/**Không**, rồi tạo một job
(`comparison_jobs`) cho **mỗi lần bấm Có**, kèm danh sách order được chốt lúc đó (`order_ids`, loại các
order đã nằm trong job khác); nhiều job có thể cùng chờ. Hàng đợi (job và yêu cầu tìm ảnh
`search_jobs`) nằm trong PostgreSQL; web đọc qua `GET /support-worker/queue`. Agent claim bằng lease (`FOR UPDATE SKIP LOCKED`, heartbeat 30
giây, hết hạn 3 phút): job có lease hết hạn được máy khác nhận tiếp với các order chưa có kết quả.
Agent tải pool (`GET /support-worker/pool`, phân trang keyset; lần sau chỉ phần mới), embedding và so
sánh từng order trên máy, gửi từng lô kết quả. Các order trong cùng lô không so chéo với nhau; khi
job xong VPS thêm cả lô vào pool từ chính embedding đã lưu. Celery Beat trên VPS chỉ chạy notifier mỗi
phút để báo cáo job xong; cặp ảnh Support đã chọn chỉ gửi khi Support bấm gửi trên web (xem dưới).

Kết quả từng order nằm ở `comparison_items.review_status`: `pending_review` (model nghi trùng),
`no_match` (không thấy trùng), rồi `selected_duplicate` hoặc `ai_wrong` sau khi Support duyệt ở
khu vực ẩn **Quản lý trùng lặp** của dashboard (`/duplicate-review`, không có trong menu, API
`/api/support-review/*`, giới hạn theo platform). Khu vực này có mật khẩu riêng (một mật khẩu cho mỗi
platform trong `review_access`, đổi được bên trong; mở khóa cấp token có chữ ký gửi qua header
`X-Review-Token`, hết hạn sau 12 giờ hoặc khi đổi mật khẩu, khóa 10 phút sau 5 lần sai). Nó chỉ ghi vào
schema `support_compare_image`, không đổi order. Mục **Tìm ảnh**
đưa một ảnh upload vào hàng đợi để agent trả top-10 gần nhất.

Mỗi lần bấm check tạo một **lô** (một `comparison_jobs`, tên hiển thị `N đơn · giờ · ngày`). Trong
lô, mỗi order đã so sánh nằm đúng một giai đoạn (`item_stage` trong `support_compare.py`): *cần duyệt*
(`pending_review`), *chưa gửi* / *đang chờ* (`selected_duplicate`, candidate `pending`, chưa/đã có
`telegram_notified_at`), *đã verify trùng* (candidate `duplicate`, order chưa có tag), *đã chuyển Trùng
lặp* (candidate `duplicate`, order đã tag, chờ gắn link) và *không trùng* (`no_match`, `ai_wrong`, hoặc
candidate `non_duplicate`). Order *cần duyệt* nhưng đã bị tag ở chỗ khác thì đi theo tag (`non_duplicate`
→ *không trùng*, `duplicate` → *đã chuyển Trùng lặp*), vì không còn chọn/Model sai được. Trang ẩn có ba tab theo lô: **1. Chờ xử lý**, **2. Không trùng lặp**,
**3. Gắn link**.

Telegram không còn tự gửi và **không gắn tag**. `POST /support-review/jobs/{id}/send` gửi các cặp chưa
gửi của lô cho Support hoặc cho một Admin đã liên kết Telegram (`GET /support-review/telegram-admins`;
`include_waiting` gửi lại cả các cặp đã gửi mà chưa ai trả lời);
**Xác nhận**/**Từ chối** (Support hoặc Admin được chọn đều bấm được) chỉ ghi `decision_status` của
candidate. Order chỉ đổi tag khi Support bấm `POST /support-review/jobs/{id}/tag` (`to=duplicate` cho các
đơn đã verify, `to=non_duplicate` cho nhóm không trùng); đơn đã chia cho designer hoặc đã có tag khác bị
bỏ qua và liệt kê lại (API trả `taggable` cho từng đơn để UI không đếm chúng). `POST /support-review/items/{id}/link` ghi link Support dán thành một
`OrderWorkNote` (`Link đơn trùng: <url>`, Admin và designer thấy), chỉ cho đơn đã tag Trùng lặp. Các
order `no_match`/`ai_wrong` ngoài lô vẫn có thể chuyển bằng `/handle`.

Đơn model báo `no_match` (hoặc `ai_wrong`) vẫn chọn lại được là trùng ngay ở tab **2**: `POST
/support-review/items/{id}/select` nhận cả `no_match`, đơn chuyển sang `selected_duplicate` và quay
về tab **1** (Chưa gửi). Không chọn lại được khi cặp đã gửi Telegram hoặc order đã mang tag trùng lặp
(`duplicate`/`non_duplicate`): API trả 409, phải chuyển order về Chưa kiểm tra trước.

Bốn tab của Support chia danh sách thành các phần không chồng nhau, nên tổng bốn tab bằng số
đơn Support đang thấy: **Trùng lặp** và **Không trùng lặp** theo tag (tag được ưu tiên, kể cả khi đơn
đã được chia); **Chưa kiểm tra** là đơn chưa gắn tag còn `Waiting`; **Đang làm** là đơn chưa gắn tag
nhưng Admin đã chia cho designer (state `IN_PROGRESS`), hoặc Printerval báo Doing **và** có Designer trên
Printerval. Job Doing chưa có Designer (acc trangca nhận job ở Doing ngay khi quét về) vẫn ở Chưa kiểm
tra. Mọi tab, số "Đã nộp", chi tiết đơn, `/check` web và Finance của Support tính theo acc mẹ đang chọn. Support chỉ gắn tag được cho đơn còn `Waiting` (web và Telegram
như nhau); đơn ở tab Đang làm chỉ xem, và không nằm trong `/check`, `/handle` hay job so sánh. Đơn
designer đã nộp bài (Review/Fix/Done) không còn được trả về cho Support; `GET /orders` chỉ trả số
lượng của chúng ở `submitted_count` để đối chiếu tổng.

**Lấy đơn trùng lặp:** ở tab Trùng lặp, Support có nút **Lấy** (`POST /api/orders/support-take`) cho các
thẻ còn ở cột Đơn hàng của board (chưa có Designer nhận). Đơn được chia cho designer nội bộ
(`SUPPORT_TAKE_DESIGNER_USERNAME`, mặc định `des1`) bằng lệnh chia đơn thường (`queue_assignment_command`,
Printerval Doing), `work_domain` chuyển về `standard` nên rời board và đi theo luồng đơn thường, vẫn giữ
tag Trùng lặp. Khi hủy chia (`/assignments/revoke`), đơn có tag Trùng lặp quay lại cột Đơn hàng của board
(`work_domain=duplicate`, `IN_PROGRESS`) thay vì về Waiting.

Agent fail-closed với model: không dùng HOG fallback để so với baseline DINOv2. Hàng đợi là
PostgreSQL source of truth; Redis/Celery chỉ lo gửi Telegram, không chạy ML.

## Dữ liệu và side effect

| Lớp | Trách nhiệm |
| --- | --- |
| PostgreSQL | order state, assignment, result version, workflow event, operation, work note, finance và quyền truy cập |
| Redis/Celery | hàng đợi và schedule; không là source of truth |
| Printerval | hệ thống ngoài để crawl/đọc status và nhận external write có kiểm chứng |
| Support agent | máy Support giữ model DINO; claim job qua API bằng token thiết bị, tải preview và gửi kết quả; không có quyền DB, không phải production runtime |
| Local/private volumes | crawled assets, source/order assets, platform/browser profile và Playwright evidence; xem trạng thái persistence từng loại tại [data-storage.md](data-storage.md) |
| Google Sheet | backup/export tùy cấu hình, không quyết định state |

Mọi external write phải được xếp queue, có evidence/audit và tránh ghi đè state Tacahu
mới hơn. Worker review reload order trước khi ghi để bỏ job stale.

Metadata và nội dung nghiệp vụ được lưu trong PostgreSQL; file nhị phân không mặc định nằm
trong DB. Vì vậy backup/restore phải ghép cặp database dump với các private asset volume.

## Đồng thời và audit

- Các command quan trọng dùng `expected_version` với Admin và `designer-trello`; conflict
  trả HTTP 409 có chi tiết revision thay vì ghi đè âm thầm.
- `Operation`/request id hỗ trợ idempotency cho hành động có side effect.
- `WorkflowEvent`, `ResultVersion`, work note và finance note là append-only về mặt
  nghiệp vụ; không dùng chat/note thay cho quyền hoặc state transition.
