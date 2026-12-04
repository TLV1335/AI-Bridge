# BÁO CÁO KIỂM CHỨNG & PHẢN BIỆN KỸ THUẬT (BẢN NHÁP 18 MỤC)

> **Tài liệu tham chiếu:** `doc/Phân tích chi tiết 18.txt`  
> **Cơ sở đối chiếu:** Mã nguồn thực tế của hệ thống hiện tại (`bridge.py`, `extension/background.js`, `extension/content.js`, `extension/manifest.json`, `agents.json`)  
> **Phạm vi:** Chỉ phân tích kỹ thuật, kiểm chứng lỗi thật vs giả định, đánh giá độ khả thi của từng giải pháp, và đề xuất lộ trình tinh gọn (chưa sửa code).

---

## I. TỔNG QUAN ĐÁNH GIÁ BẢN NHÁP 18 MỤC

Bản nháp của AI bên ngoài có **tư duy kiến trúc hệ thống (Systems & AI Engineering) rất tốt** — nhìn trúng nhiều điểm yếu mang tính bản chất của mô hình *CLI Orchestrator + Browser Scraping + Multi-Agent Debate*.

Tuy nhiên, vì AI bên ngoài **không đọc mã nguồn thực tế** mà chỉ suy luận từ sơ đồ tổng quan, bản nháp mắc phải 3 nhóm sai lệch:
1. **Giả định sai một số chi tiết hiện trạng** (ví dụ: tưởng hệ thống chưa có `task_id` hay `feed_lock`, tưởng `content.js` không gọi thẳng được `bridge.py`).
2. **Một số giải pháp đề xuất sẽ lỗi hoặc phản tác dụng khi chạy thực tế trên Brave/Gemini Web** (ví dụ: dùng nút Copy trên tab nền không có focus, gửi `unified_diff` cho file canon nhỏ, sinh token ngẫu nhiên mới mỗi lần restart server).
3. **Bỏ sót 2 lỗi nghiêm trọng (Critical Bugs) đang thực sự tồn tại trong mã nguồn hiện tại.**

---

## II. CÁC LỖI THẬT TRONG MÃ NGUỒN HIỆN TẠI MÀ BẢN NHÁP BỎ SÓT

Trước khi xét 18 mục, cần ghi nhận **3 lỗi thực tế** đang nằm sẵn trong `bridge.py` và `extension/`:

### Lỗi A (Nghiêm trọng): Xung đột hai luồng rút hàng đợi (Dual-Consumer Queue Race)
- **Hiện trạng trong code:** `bridge.py` đang có **2 consumer cùng rút việc từ một mảng `pending_tasks` duy nhất**:
  - `background.js` gọi `GET /ext/poll` $\rightarrow$ rút `pending_tasks.pop(0)` (dòng 1293).
  - `content.js` gọi `GET /tab/poll?url=...` $\rightarrow$ duyệt `pending_tasks` và rút bất kỳ task nào khớp `targetUrl` **hoặc không có `targetUrl`** (`if not target ...`, dòng 1281).
- **Hậu quả thực tế:**
  - Khi gọi lệnh `LIST_TABS` (không có `targetUrl`), `content.js` ở bất kỳ tab Gemini nào đang mở có thể **cướp mất task `LIST_TABS` của `background.js`**, rồi gọi `sendPromptAndWait(undefined)` — gõ thẳng chữ `"undefined"` vào khung chat!
  - Nếu `content.js` đang xử lý 1 task từ `/tab/poll` (`busy = true`), `background.js` không hề biết cờ `busy` đó và vẫn có thể bắn thêm lệnh `ASK_GEMINI` qua `chrome.tabs.sendMessage` đè lên cùng 1 tab.
- **Cách xử lý chuẩn:** Chỉ giữ **DUY NHẤT 1 kênh điều phối** qua `background.js` (bỏ hẳn `directPollLoop()` trong `content.js`), đồng thời quản lý hàng đợi theo từng `tabId / role` (mỗi tab chỉ chạy tối đa 1 job tại một thời điểm).

### Lỗi B (Trung bình - Cao): Đọc file không khóa lock & Ghi file không nguyên tử
- **Hiện trạng:** `bridge.py` đã có `feed_lock` cho `record_event()` và `/api/archive`, **nhưng `GET /api/dashboard` (dòng 1241) gọi `load_feed()` KHÔNG có `feed_lock`**, và `save_feed()` dùng `open(..., "w")` trực tiếp (truncate file về 0 byte rồi mới ghi).
- **Hậu quả:** Nếu Dashboard poll (mỗi 1.5s) đúng thời điểm một thread khác đang ghi `live_feed.json`, `json.load()` bị lỗi cú pháp, trả về `{}` rỗng làm giao diện nháy trắng. Nghiêm trọng hơn, nếu server bị `pkill` đúng lúc đang ghi, file JSON hỏng vĩnh viễn.

### Lỗi C (Nhẹ): `chrome.alarms` sai ngưỡng tối thiểu & Khởi động lại bằng `pkill` thô bạo
- Trong `background.js` (dòng 132): `periodInMinutes: 0.4` (24 giây) bị Chromium đời mới ép lên tối thiểu `0.5` (30 giây).
- Trong `bridge.py` (dòng 1481): `ensure_server_running()` dùng `pkill -f "bridge.py serve"` — nếu đang có job chạy dở hoặc đang ghi file thì bị giết ngang không kịp đóng kết nối/flush dữ liệu.

---

## III. PHÂN TÍCH CHI TIẾT & KIỂM CHỨNG TỪNG MỤC (1 $\rightarrow$ 18)

### NHÓM P0: Nền móng, dữ liệu và an ninh

#### Mục 1. Lưu trữ bền + `job_id` (SQLite)
- **Kiểm chứng chẩn đoán của bản nháp:**
  - *Đúng:* `live_feed.json` mất trạng thái khi restart, không có `attempt` để chặn phản hồi muộn khi retry, bị cắt cứng ở 60 tin nhắn (`feed["messages"][-60:]`).
  - *Chưa chính xác:* Bản nháp nói *"phản hồi từ tab không gắn với yêu cầu cụ thể nào"* — thực tế `bridge.py` **đã có** `task_id = uuid4()` và `result_events[task_id]`.
- **Đánh giá giải pháp:** **ĐÚNG VÀ NÊN LÀM ĐẦU TIÊN.** Schema SQLite (`PRAGMA journal_mode=WAL`) trong bản nháp thiết kế gọn, sạch, thực dụng.
- **Bổ sung kỹ thuật cần sửa:**
  - Phải thêm cột `topic TEXT` và `tab_url TEXT` để tương thích với Web Dashboard hiện tại (lọc theo Topic).
  - Thêm cơ chế **Per-role Lock / Queue** (mỗi `role` chỉ được phép có 1 job ở trạng thái `sent`/`streaming` cùng lúc) để retry không bao giờ gõ đè lên tab đang trả lời dở.

#### Mục 2. Output có cấu trúc (Structured Output)
- **Kiểm chứng:** **ĐÚNG 100%.** Đây là nút thắt lớn nhất để giảm tải đọc và tự động hóa vòng phản biện. Hiện tại `qc1_logic` đang trả text tự do rất dài (4.000+ ký tự).
- **Đánh giá giải pháp:** Khung Markdown header (`## VERDICT`, `## ISSUES`, `## PROPOSED_CHANGES`, `## OPEN_QUESTIONS`) rất thông minh — dễ parse bằng Regex hơn ép Gemini Web xuất JSON thuần (vốn rất hay vỡ vì dấu ngoặc kép tiếng Việt hoặc markdown fence).
- **Điểm cần chỉnh:**
  - Chỉ áp dụng khung cứng `VERDICT: PASS | REVISE | BLOCK` cho **chế độ Review / Thẩm định** (`qc1_logic`, `qc2_stylist`, `power_arbiter`).
  - Không áp cứng cho phiên **Brainstorm mở** (khi tác giả mới nảy ý tưởng và cần mở rộng góc nhìn) để tránh làm câu trả lời bị máy móc.

#### Mục 3. Bảo mật cổng `8765`
- **Kiểm chứng:** **ĐÚNG VỀ RỦI RO.** `bridge.py` hiện đang bật `Access-Control-Allow-Origin: *` (dòng 1204) và không xác thực. Bất kỳ trang web nào mở trên trình duyệt đều có thể gọi `POST http://127.0.0.1:8765/api/task` để điều khiển tab Gemini của bạn hoặc đọc `/api/dashboard`.
- **Lỗi trong cách làm của bản nháp:**
  - Bản nháp đề xuất *"Bridge sinh token ngẫu nhiên lúc khởi động"* $\rightarrow$ **SAI về trải nghiệm vận hành (UX Bug):** Mỗi lần restart máy hoặc restart `bridge.py`, token đổi mới sẽ khiến Extension bị lỗi 403 hàng loạt và bắt bạn copy-paste token lại từ đầu.
- **Cách sửa chuẩn:**
  - Sinh token **1 lần duy nhất**, lưu cố định vào file cục bộ (vd: `team_Agent/.bridge_token`, quyền `chmod 600`), chỉ đổi khi người dùng chạy lệnh rotate thủ công.
  - Bỏ `Access-Control-Allow-Origin: *`, kiểm tra chặt `Host == 127.0.0.1:8765`, kiểm tra `Origin` chỉ cho phép `chrome-extension://<ID>` hoặc cùng origin `http://127.0.0.1:8765`.
  - Đồng bộ với việc bỏ `directPollLoop()` ở Lỗi A: chỉ `background.js` gọi bridge (mang theo `X-Bridge-Token`), `content.js` tuyệt đối không giữ token và không gọi thẳng bridge.

#### Mục 4. Trích xuất giữ nguyên Markdown
- **Kiểm chứng:** **ĐÚNG 100% VÀ CỰC KỲ CẤP THIẾT.** Mở lại file `shared_memory/CONSENSUS_PLAN.md` hiện tại sẽ thấy rõ hậu quả của `.innerText`: toàn bộ câu trả lời của AI bị dính thành 1–2 dòng dài ngoằng, mất sạch xuống dòng, mất bảng và danh sách.
- **Lỗi nghiêm trọng trong giải pháp Ưu tiên 1 của bản nháp:**
  - Bản nháp ưu tiên bấm nút Copy của Gemini và bắt sự kiện `copy` / monkey-patch `navigator.clipboard.writeText()`.
  - **Thực tế trên Brave/Chromium:**
    1. Nút Copy trên Gemini Web dùng Async Clipboard API (`navigator.clipboard.write` / `ClipboardItem`), **không bắn sự kiện `copy` DOM**.
    2. Trên **tab nền (`active: false`)**, Chromium **chặn cứng** mọi lời gọi Clipboard API vì document không có focus (`NotAllowedError: Document is not focused`).
    3. Monkey-patch ở `MAIN` world dễ bị vỡ khi Angular/Google cập nhật bundle và vi phạm tính cô lập của content script.
- **Cách sửa chuẩn (Đảo ngược thứ tự ưu tiên):**
  - **Ưu tiên 1:** Chuyển trực tiếp cây DOM bên trong `.markdown` của `model-response` sang Markdown bằng **Turndown.js + plugin GFM** (nhúng file JS cục bộ vào thư mục `extension/`).
  - *Ưu điểm tuyệt đối:* Chạy hoàn hảo 100% trên tab nền không cần focus, không đụng clipboard hệ thống, 5 tab xong cùng lúc không đè nhau, giữ nguyên Heading, Bold/Italic, Bảng (Table), Code Block (kèm tên ngôn ngữ) và Danh sách lồng.

---

### NHÓM P1: Độ ổn định hằng ngày

#### Mục 5. Selector dự phòng + Self-test
- **Kiểm chứng:** **ĐÚNG.** `content.js` hiện đã có mảng selector dự phòng nhưng thiếu cơ chế tự kiểm tra (`self-test`) và thiếu báo cáo xem đang phải dùng đến selector dự phòng thứ mấy.
- **Đánh giá giải pháp:** Thiết kế tập trung `SELECTORS` + `find(key)` + log `fallback_index` rất gọn và đúng chuẩn kỹ sư.
- **Lưu ý thực tế:** Khi tab đang nghỉ (chưa tạo câu trả lời), selector `stop` sẽ luôn là `null`. Vì vậy `self-test` chỉ coi `input` (và `send` khi có chữ) là điều kiện bắt buộc để bật đèn xanh; không báo lỗi giả vì thiếu nút `stop`. Nên thêm sẵn nhãn tiếng Việt (`Gửi`, `Dừng`, `Sao chép`) song song tiếng Anh.

#### Mục 6. Kết nối bền: WebSocket + Heartbeat
- **Kiểm chứng:** **CHẨN ĐOÁN RẤT CHÍNH XÁC.** Bản nháp chỉ ra đúng bản chất: lý do làm WebSocket trong MV3 là để **giữ Service Worker không bị Chromium dừng sau 30 giây** (theo cơ chế mới từ Chrome 116+), chứ không phải vì tiết kiệm 1.2s polling.
- **Đánh giá giải pháp:**
  - Dùng WebSocket ping mỗi 20s + `chrome.alarms` dự phòng (0.5 phút) + `chrome.tabs.update(tabId, { autoDiscardable: false })` là combo chuẩn nhất cho MV3 hiện nay.
  - **Điểm cần cân nhắc hạ tầng:** Chuyển `bridge.py` từ `http.server` (stdlib) sang `aiohttp` (đã có `.venv` sẵn) sẽ gộp sạch HTTP Dashboard + REST API + WebSocket trên cùng cổng `8765`, đồng thời xóa bỏ luôn hack `/sleep?ms=...` cũ.

#### Mục 7. Điều tiết gửi (Throttling & Backoff)
- **Kiểm chứng:** **ĐÚNG.** Các script `scratch/debate_*.py` hiện đang bắn 3 request song song tại cùng 1 miligiây qua `ThreadPoolExecutor`, tạo mẫu hành vi giống bot.
- **Đánh giá giải pháp:** `max_concurrent = 2..3`, jitter `1.5–3.0s`, exponential backoff, và **dừng toàn bộ hàng đợi + báo Dashboard ngay khi thấy CAPTCHA / Rate-limit** là thiết kế chuẩn mực và an toàn cho tài khoản Google.

#### Mục 8. Quản lý vòng đời ngữ cảnh (Context Lifecycle)
- **Kiểm chứng:** **ĐÚNG VỀ MẶT AI ENGINEERING.** Trong các phiên trước, chính chúng ta đã thấy tab `plot_director` nhớ nhầm tên nhân vật cũ ("Watter" thay vì "Tiêu Trường Sinh") và tab `world_architect` lẫn tên "Borin" vs "Edor" vì giữ lịch sử chat cũ quá lâu.
- **Đánh giá giải pháp:**
  - Đề xuất dùng **Gemini Gems** cho 5 vai là **rất giá trị**: cố định System Instruction ở tầng nền tảng, khi cần reset ngữ cảnh chỉ cần mở URL `https://gemini.google.com/gem/<gem_id>` là có phiên sạch tinh mà không cần dán lại System Prompt.
  - Quy tắc *"không dùng bản tóm tắt của LLM làm nguồn sự thật, luôn bơm lại từ file Canon gốc"* là nguyên tắc vàng tránh hiện tượng tam sao thất bản (Summary Drift).

#### Mục 9. Context Packet theo từng tác vụ
- **Kiểm chứng:** **ĐÚNG HƯỚNG, NHƯNG CÓ 2 ĐIỂM OVER-ENGINEERING / XUNG ĐỘT QUY TẮC:**
  1. **Xung đột quy tắc workspace:** Bản nháp đề xuất chèn YAML front-matter (`entity`, `aliases`, `roles`, `version`) vào từng file Canon của bạn. Tuy nhiên, bạn đã dặn rõ **không tự ý thay đổi cấu trúc/file có sẵn bên `/mnt/E/.../canon/`**.
     - *Cách sửa:* Không đụng vào file Canon gốc. Tạo 1 file chỉ mục riêng nằm tại `team_Agent/canon_index.json` ánh xạ từ khóa/alias $\rightarrow$ đường dẫn file Canon & vai trò phù hợp.
  2. **Lỗi kỹ thuật AI với `unified_diff`:** Bản nháp đề xuất *"nếu file đổi hash thì chỉ gửi `difflib.unified_diff`"*. Với file hồ sơ nhân vật chỉ dài 2–5 KB (như `Edor.md`, `Rita.md`), gửi định dạng `unified_diff` (`@@ -12,4 +12,6 @@`) khiến LLM rất dễ hiểu nhầm hoặc giữ lại chi tiết cũ. Gửi lại **toàn văn bản mới kèm đánh dấu `[CẬP NHẬT MỚI NHẤT - THAY THẾ BẢN CŨ]`** chính xác hơn nhiều và tốn không đáng kể dung lượng trên Gemini Web. Chỉ dùng diff nếu file > 15–20 KB.
  - Phần chuyển đổi Obsidian Wikilink `[[path|Tên]]` thành `Tên` trước khi gửi là chi tiết nhỏ nhưng rất tinh tế, nên giữ.

#### Mục 10. Auto-retry có điều kiện
- **Kiểm chứng:** **ĐÚNG.**
- **Bổ sung trường hợp biên (Edge Case) bản nháp chưa lường hết:**
  - Giả sử prompt đã được gửi lên server Google thành công, nhưng mạng chập chờn khiến màn hình hiện lỗi hoặc F5 tab. Khi retry bằng cách F5 tab rồi gửi lại y nguyên prompt, Gemini có thể đã kịp lưu lượt đó rồi $\rightarrow$ gửi lại sẽ tạo 2 lượt giống hệt nhau trong cùng 1 cuộc hội thoại.
  - *Cách vá:* Trước khi gửi lại ở `attempt > 1`, kiểm tra tin nhắn cuối cùng của User trên DOM (so sánh prefix/hash). Nếu đã có prompt đó và chưa có phản hồi (hoặc có nút Retry/Regenerate của Gemini), chỉ bấm Retry thay vì gõ mới.

---

### NHÓM P2: Chất lượng đầu ra

#### Mục 11. Giảm tương quan giữa các vai (Same-Model Blindspot)
- **Kiểm chứng:** **CHẨN ĐOÁN RẤT SÂU SẮC.** 5 tab đều chạy chung 1 model Gemini nên chia sẻ điểm mù tư duy là có thật.
- **Đánh giá từng ý trong giải pháp:**
  - *Checklist bắt buộc trích dẫn nguồn Canon + Vai đối kháng ("Tìm 3 lý do độc giả bỏ truyện"):* **Rất tốt, áp dụng được ngay với chi phí gần bằng 0.**
  - *Viết Python Validator kiểm tra YAML (nhân vật ở 2 nơi, Mana vượt trần...):* **Nên hoãn (Premature Optimization).** Hiện tại truyện đang ở giai đoạn xây dựng thiết lập/ý tưởng bằng văn bản tự do, chưa có cơ sở dữ liệu trạng thái theo từng chương dạng YAML. Làm sớm sẽ mất công duy trì 2 bộ dữ liệu song song.

#### Mục 12. Điều kiện dừng tranh luận
- **Kiểm chứng:** **ĐÚNG.** Vòng lặp cứng Round 1 $\rightarrow$ Round 2 hiện tại không tự sửa khi QC1 chấm 5.5/10 hoặc 6.5/10.
- **Đánh giá giải pháp:** Dừng khi `PASS` & không có `ISSUE [high]`, tối đa 3 vòng, hết vòng còn bất đồng thì xuất bảng **"Điểm bất đồng hai phía"** cho tác giả tự quyết thay vì ép tổng hợp giả tạo — **thiết kế rất tốt**, đặc biệt phù hợp cho sáng tác nơi tác giả mới là người quyết định cuối cùng.

#### Mục 13. Giảm tải đọc cho tác giả
- **Kiểm chứng:** **ĐÚNG VÀ RẤT THỰC TẾ.** Hiện tại `CONSENSUS_PLAN.md` và Dashboard vẫn còn dài, buộc bạn phải tự lọc ý chính.
- **Đánh giá giải pháp:** Sắp xếp hiển thị theo thứ tự: `(a) Huy hiệu VERDICT` $\rightarrow$ `(b) Lỗi High/Med` $\rightarrow$ `(c) Điểm bất đồng` $\rightarrow$ `(d) Diff với bản cũ` $\rightarrow$ `(e) Toàn văn ẩn trong nút Xem thêm`. Rất hợp lý, kết hợp tự nhiên với nút Thu gọn và Focus Mode hiện có.

#### Mục 14. Phương án lai với API (Hybrid API cho QC1/QC2)
- **Kiểm chứng & Đánh giá:** Bản nháp đánh giá rất khách quan và cẩn trọng (đã cảnh báo rõ rủi ro dữ liệu Free Tier API có thể bị dùng để huấn luyện, và khuyên *chỉ làm khi có lý do rõ ràng*).
- **Kết luận:** **Chưa cần làm ngay.** Trước mắt tối ưu Web Extension + Gems + Structured Output đã giải quyết >90% độ ổn định. Chỉ cân nhắc khi bạn thực sự muốn dùng một model khác hẳn (VD: Claude/GPT/DeepSeek API) làm trọng tài QC độc lập.

---

### NHÓM P3: Hạ tầng hỗ trợ

#### Mục 15. Git cho Canon và Prompt
- **Đánh giá:** Rất nên làm cho thư mục `team_Agent/` (code + `prompts/` + `shared_memory/`).
- **Cảnh báo kỹ thuật đặc thù trên máy của bạn:**
  - Thư mục `/mnt/E/Study/Syllabus/Orther/Something Special/Novel/canon` nằm trên phân vùng **NTFS (`/mnt/E`)** (dùng chung Windows/Linux). Khi chạy `git` từ Linux trên ổ NTFS sẽ phát sinh lỗi quyền file (`filemode` thay đổi hàng loạt).
  - *Bắt buộc nếu dùng Git trên `/mnt/E`:* Phải cấu hình `git config core.fileMode false`, thêm `.obsidian/` vào `.gitignore`, và chỉ commit khi bạn bấm xác nhận (không tự ý `git init` trong thư mục cá nhân trên ổ E khi chưa có sự đồng ý).

#### Mục 16. Observability (Đo lường & Tab Health)
- **Đánh giá:** **ĐỒNG TÌNH CAO.** Nếu đã làm bảng `jobs` trong SQLite (Mục 1), việc thêm 2 cột (`selector_fallback_used`, `turn_count`) và 1 tab nhỏ `Health` trên Dashboard chỉ tốn thêm rất ít công nhưng giúp biết chính xác tab nào hay lỗi, selector nào sắp vỡ. Nên đẩy lên làm ngay sau Mục 1 + Mục 5.

#### Mục 17. Embedding / RAG cục bộ
- **Đánh giá:** **HOÀN TOÀN ĐỒNG Ý VỚI QUYẾT ĐỊNH HOÃN.** Kho Canon hiện tại mới ở quy mô vài chục file Markdown (~vài trăm KB). Keyword/Alias matching (hoặc `ripgrep`) nhanh hơn, chính xác tuyệt đối, không tốn thêm RAM/VRAM load model embedding tiếng Việt.

#### Mục 18. Timeout thích ứng (Idle Timeout)
- **Đánh giá & Phản biện về thứ tự ưu tiên:**
  - Bản nháp xếp mục này ở **tận P3 (cuối cùng)** và khuyên *"chỉ làm sau khi có dữ liệu p95"*.
  - **Phản biện kỹ sư:** Đây là **phân loại ưu tiên chưa hợp lý — NÊN KÉO LÊN P1!**
  - *Lý do:* Hiện tại `content.js` đang đặt `timeoutMs = 180000` (3 phút cố định). Nếu tab bị đơ ngay từ giây thứ 5, người dùng phải chờ đủ 3 phút mới biết lỗi; ngược lại nếu Gemini đang viết 1 chương dài mất 3 phút 10 giây thì bị cắt cụt oan.
  - Sửa thành **2 ngưỡng cực đơn giản** (chỉ ~15 dòng code trong `content.js`):
    1. `start_timeout = 25s` (quá 25s chưa thấy bắt đầu phản hồi $\rightarrow$ lỗi ngay).
    2. `idle_timeout = 25s` (đang stream mà quá 25s không thêm ký tự nào và không thấy nút Stop tắt $\rightarrow$ lỗi), kèm trần tuyệt đối `max_timeout = 300s`.
  - Chi phí cực nhỏ, lợi ích tức thì hàng ngày, không cần chờ tới P3.

---

## IV. BẢNG TỔNG HỢP PHÂN LOẠI LẠI LỘ TRÌNH THỰC TẾ

| Giai đoạn | Hạng mục | Nhận xét chốt |
| :--- | :--- | :--- |
| **Đợt 1 (Sửa lỗi gốc & Nền móng)** | **Lỗi A** (Bỏ Dual-Consumer Race) + **Mục 1** (SQLite + `job_id` + `attempt` + per-role lock) + **Mục 3** (Token cố định, bỏ CORS `*`) + **Mục 4** (Turndown.js DOM $\rightarrow$ Markdown thay vì bấm nút Copy) | Giải quyết 100% lỗi hỏng định dạng Markdown, lỗi cướp task, lỗi mất dữ liệu khi restart và lỗ hổng bảo mật localhost. |
| **Đợt 2 (Độ ổn định chạy ngầm)** | **Mục 6** (WebSocket trên `aiohttp` + Heartbeat + `autoDiscardable: false`) + **Mục 5** (Selector tập trung + Self-test) + **Mục 18** *(kéo từ P3 lên P1: Idle Timeout)* + **Mục 10** (Auto-retry kiểm tra chống gửi trùng) + **Mục 7** (Jitter & dừng khi gặp CAPTCHA) | Hệ thống chạy bền bỉ qua ngày, không ngủ đông, phát hiện lỗi trong vài giây thay vì chờ 3 phút. |
| **Đợt 3 (Nâng chất lượng AI & UX)** | **Mục 2** (Structured Output cho vai QC) + **Mục 8** (Gemini Gems + đếm `turn_count`) + **Mục 9** (Context Packet dùng `canon_index.json` riêng, gửi full file nhỏ thay vì diff) + **Mục 12** (Vòng lặp dừng theo VERDICT) + **Mục 13** (UX Dashboard hiển thị Verdict/Issues trước) + **Mục 16** (Tab Health cơ bản) | Nâng chất lượng phản biện rõ rệt và giảm tải đọc cho tác giả. |
| **Để sau / Có điều kiện** | **Mục 11 phần YAML Validator**, **Mục 14** (Hybrid API), **Mục 15** (Git cho canon trên NTFS), **Mục 17** (Embedding/RAG) | Chỉ triển khai khi kho Canon thực sự phình lớn hoặc phát sinh nhu cầu thực tế. |
