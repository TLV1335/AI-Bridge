# KẾ HOẠCH TRIỂN KHAI CHI TIẾT: TỐI ƯU HỆ THỐNG TEAM AGENT BRIDGE

> **Mục tiêu:** Chuyển hệ thống từ bản prototype sang kiến trúc bền vững, an toàn, không ngủ đông, giữ nguyên Markdown, có cơ chế tự phục hồi và giảm tải đọc cho tác giả.  
> **Cấu trúc triển khai:** 3 Đợt độc lập, mỗi đợt đều có thể kiểm thử và chạy thực tế ngay sau khi xong.

---

## CẤU TRÚC THƯ MỤC MỤC TIÊU (SAU KHI TÁI CẤU TRÚC)

Hiện tại `bridge.py` đang gộp toàn bộ 1.683 dòng (HTML/CSS/JS + HTTP server + CLI + Storage) vào 1 file duy nhất, rất khó bảo trì. Kế hoạch sẽ tách module gọn gàng trong `/media/thang/Train_AI2/AI_Agent/team_Agent/`:

```text
team_Agent/
├── bridge.py                 # Entry point: CLI & khởi chạy server (aiohttp)
├── core/
│   ├── db.py                 # Quản lý SQLite (WAL mode): jobs, tab_state, logs
│   ├── security.py           # Sinh/đọc .bridge_token cố định, kiểm tra Host/Origin/Header
│   ├── context_builder.py    # Đọc canon_index.json, ghép Context Packet, lọc Wikilink
│   └── debate_engine.py      # Vòng lặp điều phối tranh luận theo VERDICT + điều tiết jitter/backoff
├── web/
│   └── dashboard.html        # Tách riêng HTML/CSS/JS khỏi Python (thêm Tab Health, Verdict, Diff)
├── extension/
│   ├── manifest.json         # Thêm options_page (nhập token 1 lần), quyền storage
│   ├── background.js         # Duy nhất 1 kênh điều phối: WebSocket + Heartbeat + Per-tab Queue
│   ├── content.js            # Selector tập trung + Self-test + Idle Timeout + DOM->Markdown
│   ├── lib/
│   │   └── turndown.min.js   # Thư viện chuyển DOM -> Markdown (+ GFM table) chạy offline
│   └── options.html / .js    # Trang lưu X-Bridge-Token 1 lần vào chrome.storage.local
├── canon_index.json          # Bảng ánh xạ từ khóa -> file canon (KHÔNG đụng vào file canon gốc)
├── agents.json               # Lưu link 5 Gem/Chat của 5 vai
└── shared_memory/
    ├── team_agent.db         # SQLite chính (thay thế live_feed.json)
    ├── CONSENSUS_PLAN.md     # Bản đồng thuận mới nhất
    └── archives/             # Lưu trữ biên bản phiên (.md / .json)
```

---

## ĐỢT 1: VÁ LỖI GỐC, NỀN MÓNG DỮ LIỆU, BẢO MẬT & GIỮ MARKDOWN

### Lỗi 1.1: Xung đột 2 luồng rút hàng đợi (Dual-Consumer Queue Race)
- **Phân tích lỗi:**
  - `bridge.py` (dòng 1268–1295): Cả `GET /tab/poll` (`content.js`) và `GET /ext/poll` (`background.js`) đều cùng `pop` task từ 1 mảng `pending_tasks`.
  - Lệnh `LIST_TABS` không có `targetUrl` $\rightarrow$ điều kiện `if not target` ở `/tab/poll` khớp luôn $\rightarrow$ `content.js` cướp task và gõ `"undefined"` vào khung chat Gemini.
  - `background.js` không biết cờ `busy` bên trong `content.js`, có thể bắn lệnh `ASK_GEMINI` đè lên tab đang chạy.
- **Giải pháp chi tiết:**
  - **Xóa bỏ hoàn toàn** `directPollLoop()` trong `content.js` và endpoint `/tab/poll`, `/tab/result` trong `bridge.py`.
  - `background.js` là **đầu mối điều phối duy nhất (Single Dispatcher)** giao tiếp với server.
  - Duy trì `tabBusyMap` (trong `background.js`) và **Per-Role Queue** (trong server): mỗi vai (`role`) chỉ được gửi tối đa 1 job ở trạng thái `sent`/`streaming` tại một thời điểm.

### Lỗi 1.2: Mất dữ liệu khi restart, đọc/ghi `live_feed.json` thiếu an toàn & thiếu `attempt`
- **Phân tích lỗi:**
  - `GET /api/dashboard` (dòng 1241) gọi `load_feed()` không có `feed_lock` $\rightarrow$ đọc trúng lúc thread khác đang ghi file gây JSON rỗng/nháy giao diện.
  - `save_feed()` ghi đè trực tiếp không atomic $\rightarrow$ `pkill` giữa chừng làm hỏng file.
  - Mất toàn bộ tiến trình khi restart; cắt cứng ở 60 tin nhắn; chưa có `attempt` để loại bỏ phản hồi muộn khi retry.
- **Giải pháp chi tiết:**
  - Chuyển sang **SQLite (`shared_memory/team_agent.db`)** bật `PRAGMA journal_mode=WAL; PRAGMA busy_timeout=5000;`.
  - Schema chính:
    ```sql
    CREATE TABLE IF NOT EXISTS jobs (
      id TEXT PRIMARY KEY,
      parent_id TEXT,
      topic TEXT DEFAULT 'Chung',
      role TEXT NOT NULL,
      round INT DEFAULT 1,
      status TEXT NOT NULL,           -- queued|sent|streaming|done|failed|timeout
      attempt INT DEFAULT 1,
      prompt TEXT,
      prompt_hash TEXT,
      response_md TEXT,               -- Markdown gốc đã trích xuất
      verdict TEXT,                   -- PASS|REVISE|BLOCK|NULL
      issues_json TEXT,               -- Danh sách issue parse được
      error TEXT,
      selector_fallback_used TEXT,    -- Ghi nhận nếu phải dùng selector dự phòng
      turn_count_at_send INT DEFAULT 0,
      t_created REAL,
      t_sent REAL,
      t_done REAL
    );

    CREATE TABLE IF NOT EXISTS tab_state (
      role TEXT PRIMARY KEY,
      chat_url TEXT,
      turn_count INT DEFAULT 0,
      chat_started_at REAL,
      loaded_files_json TEXT          -- {file_path: sha1_hash}
    );

    CREATE TABLE IF NOT EXISTS activity_logs (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      t_created REAL,
      agent TEXT,
      note TEXT
    );
    ```
  - Khi server khởi động: quét các job ở trạng thái `sent`/`streaming` đặt lại thành `failed` (lý do `bridge_restarted`) hoặc `queued` tùy cờ, không bao giờ để treo vĩnh viễn.
  - Mọi giao tiếp Server $\leftrightarrow$ Extension đều đính kèm `{job_id, attempt}`. Khi nhận kết quả, kiểm tra `attempt == current_attempt` mới ghi nhận; lệch `attempt` thì bỏ qua.

### Lỗi 1.3: Lỗ hổng bảo mật trên cổng `127.0.0.1:8765`
- **Phân tích lỗi:**
  - `bridge.py` (dòng 1204) đặt `Access-Control-Allow-Origin: *` và không xác thực. Bất kỳ tab web nào bạn mở trên trình duyệt đều có thể gửi request tới `127.0.0.1:8765` để đọc dữ liệu truyện hoặc ra lệnh gõ vào tab Gemini.
- **Giải pháp chi tiết:**
  - Tạo `core/security.py`: Khi chạy lần đầu, nếu chưa có file `.bridge_token`, sinh 1 chuỗi `secrets.token_urlsafe(32)`, lưu vào `.bridge_token` với quyền `0o600`. **Không đổi token khi restart** (chỉ đổi khi chạy `python3 bridge.py rotate-token`).
  - Xóa `Access-Control-Allow-Origin: *`.
  - Middleware kiểm tra chặt trên mọi endpoint API/WS:
    1. Header `Host` phải là `127.0.0.1:8765` hoặc `localhost:8765` (chặn DNS rebinding).
    2. Header `Origin` (nếu có) chỉ được phép là `chrome-extension://<EXTENSION_ID>` hoặc `http://127.0.0.1:8765`.
    3. Header `X-Bridge-Token` (hoặc query `?token=...` cho WebSocket/lần mở Dashboard đầu tiên rồi lưu `HttpOnly` cookie) phải khớp `.bridge_token`; sai trả `403 Forbidden`.
  - Thêm trang `extension/options.html` để bạn dán token **1 lần duy nhất** (lưu vào `chrome.storage.local`).

### Lỗi 1.4: Trích xuất bằng `.innerText` làm nát toàn bộ Markdown
- **Phân tích lỗi:**
  - `content.js` (dòng 62) dùng `md.innerText` làm mất hoàn toàn bảng biểu, heading, danh sách lồng, in đậm và code block (bằng chứng: nội dung `CONSENSUS_PLAN.md` hiện bị dính thành từng khối chữ dài).
- **Giải pháp chi tiết:**
  - Đóng gói cục bộ **Turndown.js + plugin GFM (`turndown-plugin-gfm`)** vào `extension/lib/` (không tải từ CDN, không cần internet phụ).
  - Trong `content.js`, thay vì `md.innerText`, clone node `.markdown` của `model-response` mới nhất, lọc bỏ các nút UI thừa (nút Copy code, nút loa đọc, thanh nguồn), sau đó chạy `turndownService.turndown(clone)` để thu về **Markdown gốc chuẩn chỉnh** (giữ nguyên bảng, code block kèm ngôn ngữ, danh sách, tiêu đề).
  - Chạy hoàn hảo trên tab nền `active: false`, không cần focus, không đụng vào clipboard hệ thống.

### Tiêu chí nghiệm thu Đợt 1:
- Chạy `python3 bridge.py status` và `tabs` không còn lỗi cướp task.
- Thử gọi `curl http://127.0.0.1:8765/api/dashboard` không kèm token $\rightarrow$ trả `403`.
- Gửi 1 prompt yêu cầu Gemini trả về bảng Markdown + danh sách lồng + code block $\rightarrow$ lưu vào SQLite & hiện lên Dashboard đúng nguyên định dạng Markdown.

---

## ĐỢT 2: KẾT NỐI BỀN KHÔNG NGỦ ĐÔNG, SELF-TEST, IDLE TIMEOUT & AUTO-RETRY

### Lỗi 2.1: Service Worker MV3 ngủ đông sau 30 giây & tab nền bị trình duyệt Discard
- **Phân tích lỗi:**
  - `background.js` dùng HTTP polling dài dễ bị Chromium dừng Service Worker khi idle; `chrome.alarms` đang đặt `0.4` phút (dưới ngưỡng tối thiểu `0.5` của Chrome 120+); các tab Gemini để lâu bị Brave tự giải phóng RAM (tab discard).
- **Giải pháp chi tiết:**
  - Chuyển `bridge.py` sang **`aiohttp`** (cài trong `.venv` có sẵn) để phục vụ cùng lúc: HTTP Dashboard + REST API + **WebSocket `/ws/extension`** trên cổng `8765`.
  - `background.js` mở kết nối WebSocket tới `ws://127.0.0.1:8765/ws/extension?token=...`, gửi gói `PING/PONG` mỗi **20 giây** (giữ Service Worker luôn sống theo chuẩn Chrome 116+).
  - Dự phòng: `chrome.alarms.create("keepalive", { periodInMinutes: 0.5 })` đánh thức & tự reconnect WebSocket với exponential backoff (1s $\rightarrow$ 2s $\rightarrow$ 5s $\rightarrow$ 10s) nếu server khởi động lại.
  - Mỗi khi phát hiện hoặc mở tab Gemini: gọi `chrome.tabs.update(tabId, { autoDiscardable: false })` để Brave không bao giờ đóng băng tab đó.

### Lỗi 2.2: Selector rải rác, hỏng âm thầm & Timeout cố định 3 phút
- **Phân tích lỗi:**
  - Khi Google đổi class CSS hoặc tab bị đơ, phải chờ đủ `180000ms` (3 phút) mới biết lỗi. Ngược lại, khi Gemini viết câu trả lời dài > 3 phút thì bị cắt ngang oan.
- **Giải pháp chi tiết:**
  - Gom toàn bộ selector về 1 bảng `SELECTORS` duy nhất ở đầu `content.js` (ưu tiên `aria-label` cả tiếng Anh + tiếng Việt, `role`, custom tag `model-response`). Hàm `findWithMeta(key)` trả về `{ el, index }` để ghi log nếu phải dùng selector dự phòng (`index > 0`).
  - Thêm lệnh `SELF_TEST`: kiểm tra trạng thái `input`, `model-response` trên từng tab, báo đèn Xanh/Vàng/Đỏ lên Dashboard.
  - **Thay Timeout cố định bằng Adaptive Idle Timeout (Mục 18 kéo lên Đợt 2):**
    - `startTimeout = 25s`: Sau khi bấm Gửi, nếu quá 25 giây không thấy bắt đầu xuất hiện phản hồi mới hoặc nút Stop $\rightarrow$ báo lỗi ngay `no_response_started`.
    - `idleTimeout = 25s`: Khi đang sinh chữ, hễ thấy độ dài text tăng thì reset bộ đếm idle. Nếu quá 25 giây text đứng im mà nút Stop vẫn kẹt $\rightarrow$ báo lỗi `stream_stalled`.
    - `hardCap = 300s` (5 phút): Trần tuyệt đối tránh treo vô hạn.
    - Xóa bỏ luôn hack `/sleep?ms=...` không còn cần thiết khi chuyển điều phối nhịp về `background.js` hoặc `MutationObserver`.

### Lỗi 2.3: Thiếu Auto-retry thông minh & bắn dồn dập dễ dính Rate-limit
- **Phân tích lỗi:**
  - Gửi 3–5 request cùng 1 miligiây dễ bị Google nghi bot; khi gặp `"Something went wrong"` không tự xử lý.
- **Giải pháp chi tiết:**
  - **Điều tiết gửi (Throttling):** Hàng đợi giới hạn `max_concurrent = 3`, chèn độ trễ ngẫu nhiên `jitter = random.uniform(1.5, 3.0)` giây giữa hai lần kích hoạt tab liên tiếp.
  - **Phát hiện lỗi tức thì trên DOM:** `content.js` kiểm tra vùng thông báo lỗi của Gemini (`role="alert"`, text *"Something went wrong"*, *"Too many requests"*, *"CAPTCHA"*...).
  - **Phân loại lỗi:**
    - *Lỗi tạm thời (`network`, `gemini_error`, `stream_stalled`):* Tự retry tối đa 2 lần với backoff `10s -> 30s`. Trước khi gõ lại prompt ở `attempt > 1`, kiểm tra tin nhắn user cuối trên DOM: nếu prompt đã lên rồi thì ưu tiên bấm nút Retry/Regenerate của Gemini thay vì gõ trùng 2 lần.
    - *Lỗi nghiêm trọng (`captcha`, `rate_limit`, `auth_expired`):* **Dừng lập tức toàn bộ hàng đợi**, không cố retry, bật cảnh báo đỏ trên Dashboard và báo ra CLI.

### Tiêu chí nghiệm thu Đợt 2:
- Để trình duyệt nghỉ 15 phút (hoặc khởi động lại `bridge.py`), Extension tự nối lại WebSocket trong < 5 giây, không cần F5 hay Reload Extension.
- Cố tình ngắt mạng giữa lúc Gemini đang trả lời $\rightarrow$ phát hiện lỗi trong ~25 giây (không chờ 3 phút) và tự retry sạch không gửi trùng prompt.

---

## ĐỢT 3: NÂNG CHẤT LƯỢNG AI (GEMS, CONTEXT PACKET, VERDICT, DASHBOARD UX)

### Lỗi 3.1: Trôi ngữ cảnh, nhớ nhầm truyện cũ & Bơm Canon thủ công
- **Phân tích lỗi:**
  - Các tab chat sống mãi dễ lẫn tên cũ ("Watter", "Borin") với thiết lập mới ("Tiêu Trường Sinh", "Edor").
  - Khi chốt file mới bên `canon/References/`, các tab Web không tự biết.
- **Giải pháp chi tiết:**
  - **Dùng Gemini Gems cho 5 vai:** Lưu URL Gem (`https://gemini.google.com/gem/<id>`) vào `agents.json`. Khi `turn_count >= 18` hoặc bạn chạy lệnh `python3 bridge.py reset-chat <role>`, hệ thống mở phiên chat mới từ đúng Gem đó (giữ nguyên 100% System Prompt, lịch sử sạch tinh).
  - **Context Packet qua `team_Agent/canon_index.json` (KHÔNG sửa file canon gốc của bạn):**
    - File `canon_index.json` liệt kê: `{ "Edor": { "path": ".../Edor.md", "aliases": ["Edor", "người lùn"], "roles": ["world_architect", "power_arbiter", "plot_director", "qc1_logic"] } }`.
    - Trước khi gửi prompt, `context_builder.py` quét từ khóa trong prompt, tự nhặt đúng 2–5 file liên quan + các file luật lõi, dọn sạch cú pháp `[[link|Tên]]` $\rightarrow$ `Tên`.
    - Kiểm tra `tab_state.loaded_files_json` (SHA-1 hash): nếu tab đã nạp đúng bản mới nhất thì bỏ qua; nếu file vừa được cập nhật thì gửi lại **toàn văn file mới** kèm nhãn `[CẬP NHẬT CANON MỚI NHẤT]` (chính xác hơn gửi `unified_diff` với file < 15 KB).

### Lỗi 3.2: Tranh luận cứng 2 vòng, QC trả văn dài khó duyệt
- **Phân tích lỗi:**
  - `qc1_logic` chấm 5.5/10 xong hệ thống vẫn dừng; bạn phải đọc hàng ngàn chữ để tự tìm lỗi chính.
- **Giải pháp chi tiết:**
  - **Structured Output cho vai Thẩm định (QC1, QC2, Power Arbiter):**
    ```markdown
    ## VERDICT: PASS | REVISE | BLOCK
    ## ISSUES
    - [high] [ref: Edor.md] Mô tả ngắn gọn lỗi nghiêm trọng
    - [med] [ref: temporal_rules] Mô tả điểm gợn
    ## PROPOSED_CHANGES
    - Đề xuất sửa cụ thể
    ## OPEN_QUESTIONS
    - Câu hỏi cần tác giả chốt
    ```
  - **Chế độ linh hoạt:** `debate_engine.py` hỗ trợ 2 mode:
    - `--mode brainstorm`: Mở rộng ý tưởng tự do (không ép `VERDICT`).
    - `--mode review`: Tự động lặp tối đa 3 vòng, dừng sớm ngay khi `VERDICT == PASS` và không còn `[high]` issue. Nếu hết 3 vòng vẫn còn bất đồng $\rightarrow$ xuất bảng **"Điểm bất đồng hai phía"** để bạn chốt.
  - **Nâng cấp Dashboard (`web/dashboard.html`):**
    - Hiển thị nổi bật huy hiệu màu (`PASS` xanh / `REVISE` vàng / `BLOCK` đỏ) và danh sách `ISSUES [high/med]` ngay trên đỉnh thẻ trước khi hiện toàn văn.
    - Thêm tab **Health / Thống kê** (đọc trực tiếp từ SQLite `jobs`): tỷ lệ thành công theo vai, độ trễ trung bình, cảnh báo nếu selector dự phòng đang bị dùng nhiều, và số lượt `turn_count` của từng tab để biết lúc nào nên mở chat mới.

---

## NHỮNG VIỆC BẠN CÓ THỂ LÀM ĐỂ HỖ TRỢ TRIỂN KHAI NHANH & CHUẨN NHẤT

Bạn không cần viết code. Bạn chỉ cần chuẩn bị **4 việc nhỏ** sau (tổng cộng ~5–10 phút) để hệ thống vận hành mượt ngay khi mình code xong:

### 1. Tạo sẵn 5 **Gemini Gems** cho 5 vai *(Quan trọng nhất cho Đợt 3)*
- Trên `gemini.google.com`, vào mục **Gem Manager (Trình quản lý Gem)** $\rightarrow$ tạo 5 Gem với đúng 5 System Prompt đã chốt trong [SYSTEM_PROMPTS.md](file:///media/thang/Train_AI2/AI_Agent/team_Agent/shared_memory/SYSTEM_PROMPTS.md) (có thể gộp thêm khung `## VERDICT / ## ISSUES` cho 2 Gem `qc1_logic` và `qc2_stylist`).
- Gửi lại cho mình **5 đường link Gem** (`https://gemini.google.com/gem/...`) để mình lưu vào `agents.json`. Từ đó về sau, mỗi khi cần làm sạch ngữ cảnh, hệ thống tự mở chat mới từ Gem mà không bao giờ bị lẫn truyện cũ ("Watter"/"Borin").

### 2. Chốt ngôn ngữ giao diện trên Gemini Web
- Cho mình biết bạn đang để giao diện `gemini.google.com` bằng **Tiếng Việt** hay **Tiếng Anh** (mình sẽ hỗ trợ cả 2 trong `SELECTORS`, nhưng biết ngôn ngữ chính sẽ giúp ưu tiên đúng selector số 1 để tránh báo fallback giả).

### 3. Cung cấp danh sách 3–5 file "Luật Lõi (Always-On Canon)"
- Trong thư mục `/mnt/E/Study/Syllabus/Orther/Something Special/Novel/canon/`, có 3–5 file nền tảng nào mà **gần như phiên nào cũng cần AI nhớ** (ví dụ: tổng quan 2 thế giới, hồ sơ Tiêu Trường Sinh, quy tắc thời gian, cấp bậc Trái Đất)?
- Bạn chỉ cần liệt kê tên hoặc đường dẫn, mình sẽ tự xây `canon_index.json` mà không sửa bất kỳ file gốc nào của bạn.

### 4. Thao tác nhanh phía trình duyệt khi nghiệm thu Đợt 1 & Đợt 2
- Khi mình hoàn tất Đợt 1, bạn chỉ cần:
  1. Bấm **Reload (↻)** 1 lần ở `brave://extensions`.
  2. Mở trang **Options** của Extension (chuột phải vào icon Extension $\rightarrow$ Options) và dán mã Token từ file `.bridge_token` **đúng 1 lần duy nhất**.
- *(Gợi ý thêm để chống trình duyệt bóp hiệu năng)*: Gom 5 tab Gemini vào **1 cửa sổ Brave riêng**, đừng thu nhỏ cửa sổ đó xuống thanh tác vụ (có thể để ẩn sau cửa sổ làm việc khác) để Brave không áp cơ chế tiết kiệm CPU mạnh nhất lên các tab đó.
