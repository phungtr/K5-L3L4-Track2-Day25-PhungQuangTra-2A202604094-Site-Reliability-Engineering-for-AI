# Báo cáo Day 25: SRE cho dịch vụ LLM

Họ tên: Phùng Quang Trà · MSSV: 2A202604094 · Máy đo: AMD Ryzen 7 8745H w/ Radeon 780M Graphics (8 lõi / 16 luồng), RAM 19.8 GB · Windows 11 Home 10.0.26300 · Python 3.12.10

Mọi số liệu dẫn kèm đường dẫn tệp trong `results/`.

## Phần A: SLI, SLO và baseline

**A1.** SLI đã chọn:

- **Availability:** tỉ lệ request trả 200 trên tổng request. Các mã 429/503 do gateway tự trả cũng tính là lỗi, vì client nhận lỗi như nhau dù lỗi đến từ đâu.
- **TTFT:** đo từ lúc gateway nhận request đến token đầu tiên. Thời gian xếp hàng, retry, backoff và fallback đều tính vào (docstring `vlab/gateway.py`).
- **TPOT:** thời gian trung bình giữa các token sau token đầu.
- **Request "good":** status 200 và TTFT ≤ 800 ms.

SLO 30 ngày: success ≥ 99% và p95 TTFT ≤ 800 ms.

Lý do tách TTFT và TPOT: tổng thời gian = TTFT + (n − 1) × TPOT, nên nó tăng theo độ dài câu trả lời. Một SLO trên tổng thời gian sẽ phạt câu trả lời dài và che mất thời gian xếp hàng. TTFT là khoảng người dùng nhìn màn hình trống, và là nơi mọi cơ chế reliability cộng thêm độ trễ. TPOT phản ánh tốc độ decode của model, gần như không đổi theo tải. Số ở baseline cho thấy rõ điều này (`results/baseline.json`): TPOT p50/p95 = 8.55 / 8.58 ms, gần như hằng số; TTFT p50/p95/p99 = 125 / 172 / 219 ms, toàn bộ biến thiên nằm ở TTFT.

Baseline có `meets_slo = false`. TTFT p95 172 ms đạt, nhưng success chỉ 0.9708 < 0.99. Cả 4 lỗi đều là 429 với `reason = tenant_rate_limit`, tức do chính token bucket của gateway chặn (xem C1).

**A2.** Có n = 133 dòng status 200 trong `results/baseline.requests.jsonl`.

- **Nearest-rank** (cách harness dùng, `gateway.py:41-45`): `sorted(xs)[int(0.95 × 133)] = xs[126]` = **172 ms**. Trùng `baseline.json` vì cùng công thức.
- **Nội suy tuyến tính:** vị trí 0.95 × 132 = 125.4, nên p95 = xs[125] + 0.4 × (xs[126] − xs[125]) = 172 + 0.4 × 0 = **172 ms**.

Về lý thuyết, nearest-rank luôn lấy đúng một mẫu thật, còn nội suy lấy một điểm nằm giữa hai mẫu kề nhau. Với n nhỏ, nearest-rank thường lệch về phía bi quan hơn. **Trên dữ liệu này hai cách cho cùng kết quả**, vì `xs[125] = xs[126] = 172`.

Hai mẫu trùng nhau là do đồng hồ. Gateway đo TTFT bằng `time.monotonic()` (`gateway.py:99, 114`). Trên Windows, `time.get_clock_info('monotonic')` trả về `GetTickCount64()` với resolution 0.015625 s, tức đồng hồ chỉ nhảy theo bước 15.625 ms. Cả baseline chỉ có 14 giá trị TTFT khác nhau, đều là 6–18 bậc 15.625 ms. 6 trong 10 request chậm nhất đúng bằng 172 ms (11 bậc).

Hệ quả cho cả báo cáo:

- Mọi số TTFT chỉ chính xác tới khoảng **±16 ms**; chênh lệch dưới một bậc là nhiễu đo.
- TPOT ít bị ảnh hưởng hơn, vì nó là (last − first) / 31, độ phân giải còn khoảng 0.5 ms.
- Chạy lại trên máy có đồng hồ mịn hơn thì số sẽ lệch nhẹ, nhưng không đổi kết luận.

**A3.** 30 ngày = 30 × 24 × 60 = **43 200 phút**. Error budget 1% = **432 phút** (7.2 giờ). Ở 300 req/phút: 300 × 43 200 = 12 960 000 request, nên 1% = **129 600 request lỗi**.

## Phần B: Resilience dưới chaos

**B1.** Bảng trước/sau theo từng hook (success / p95 TTFT ms / amplification):

| Thay đổi | errors: success / p95 / amp | outage: success / p95 / amp | ratelimit: success / p95 / amp |
|---|---|---|---|
| starter (`results/before/chaos.json`) | 0.7681 / 172 / 1.0 | 0.0 / – / 1.0 | 0.8519 / 187 / 1.0 |
| + retry, backoff (`results/b1-1-retry/chaos.json`) | 1.0 / 296 / 1.29 | 0.0 / – / 3.0 | 0.8519 / 172 / 1.0 |
| + circuit breaker (`results/b1-2-breaker/chaos.json`) | 1.0 / 250 / 1.29 | 0.0 / – / 0.159 | 0.8519 / 172 / 1.0 |
| + fallback, bản cuối (`results/chaos.json`) | 1.0 / 250 / 1.29 | 1.0 / 94 / 1.159 | 0.8519 / 172 / 1.123 |

Ngưỡng chấm đều đạt:

- **errors:** success 1.0 ≥ 0.97, amp 1.29 ≤ 1.6.
- **outage:** success 1.0 ≥ 0.95, amp 1.159 ≤ 1.6.

Phân tích từng bước:

- **Retry, backoff:**
  - errors tăng từ 0.7681 lên 1.0. Amplification 1.29 = 89 call / 69 request. Trong `results/b1-1-retry/chaos-errors.requests.jsonl`: 54 request thành công ở lần 1, 10 ở lần 2, 5 ở lần 3, tức 54 + 20 + 15 = 89 call. p95 tăng vì backoff và call thêm đều tính vào TTFT.
  - outage: số call tăng từ 69 lên 207 (amp 3.0) mà success vẫn bằng 0. Retry chỉ làm gateway gọi liên tục vào model đã chết, nên cần circuit breaker.
- **Circuit breaker:** ở outage, số call giảm từ 207 xuống 11 (amp 0.159). Theo `results/b1-2-breaker/chaos-outage.requests.jsonl`:
  - 7 call xảy ra trước khi breaker mở. Con số này lớn hơn ngưỡng 5 vì có nhiều request bay đồng thời, đã qua `allow()` trước khi breaker kịp mở.
  - 4 probe ở trạng thái half-open, mỗi probe chỉ tốn 1 call, vì `is_retryable` trả False khi breaker không còn closed.
  - 62 request bị từ chối với `breaker_open`, không tốn call nào.
  - Success vẫn bằng 0 vì chưa có fallback.
  - p95 errors đổi từ 296 xuống 250 ms. Với 69 request, p95 là request chậm thứ 4. Năm request chậm nhất, ghi dạng (TTFT ms, attempts):
    - b1-1: (375, 3), (313, 3), (312, 3), **(296, 3)**, (250, 2). Request chậm thứ 4 thử 3 lần, nên p95 = 296.
    - b1-2: (375, 3), (344, 3), (343, 3), **(250, 2)**, (235, 2). Jitter của backoff khiến chỉ 3 request thử 3 lần lọt vào nhóm chậm nhất, nên request chậm thứ 4 chỉ thử 2 lần và p95 = 250.

    Như vậy p95 đổi vì vị trí p95 rơi vào request thử 2 lần thay vì 3 lần, do jitter của backoff (cộng sai số ±16 ms của đồng hồ, A2), không phải do breaker.
- **Fallback (`fallback-small`):** outage đạt success 1.0, p95 94 ms, fallback_share 1.0. Amplification 1.159 = 80 call / 69 request (69 call vào fallback + 11 call vào main-large). Ở ratelimit, amp tăng từ 1.0 lên 1.123 (91 call / 81 request) vì request bị 429 được chuyển sang fallback (xem B3).

**B2.** Status được retry: **500, 502, 503, 504**. Đây là các lỗi tạm thời ở phía server, nên gửi lại có cơ hội thành công. 502 bao gồm cả trường hợp stream không trả token nào (`gateway.py:104-105`); 504 bao gồm timeout và lỗi kết nối (`gateway.py:107-109`).

Không retry:

- **400, 401, 404, 422 và các 4xx khác:** request sai thì gửi lại vẫn sai, chỉ tốn thêm call.
- **429:** không retry, lý do ở B3.
- **Khi breaker của model không còn closed:** `is_retryable` trả False để gateway thoát vòng thử và chuyển ngay sang fallback.

Cấu hình backoff: full jitter, base 0.1 s, cap 0.4 s, `max_attempts = 3`. Tổng thời gian chờ tối đa là 0.1 + 0.2 = 0.3 s. Cộng thêm 3 call (TTFT khoảng 125 ms mỗi call), tổng vẫn dưới 800 ms.

**B3.** Đánh đổi `retry-after` với TTFT ở `ratelimit`:

| | `results/chaos.json` (không retry 429) | `results/b3-retry429/chaos.json` (retry 429) |
|---|---|---|
| success / good | 0.8519 / 0.8519 | 0.9136 / 0.7901 |
| TTFT p50 / p95 / p99 | 125 / 172 / 297 | 140 / 2250 / 2344 |
| amplification (số call) | 1.123 (91) | 1.296 (105) |
| status codes | 200: 69, 429: 12 | 200: 74, 429: 3, 503: 4 |

**Retry 429 làm success tăng nhưng good giảm.**

- Số request thành công tăng từ 69 lên 74, tức chỉ +5. Provider chỉ trừ hạn mức ITPM khi call được chấp nhận; call bị 429 không tốn quota (`provider.py:56-65`). Tổng số request thành công vì thế bị quota chặn trên. Retry không tạo thêm quota, mà chủ yếu đổi ai được dùng quota: 10 request thành công nhờ retry đã dùng phần quota lẽ ra dành cho request mới, nên số request thành công ngay lần đầu giảm từ 68 xuống 64.
- Cả 10 request thành công nhờ retry đều vượt SLO TTFT (`results/b3-retry429/chaos-ratelimit.requests.jsonl`):
  - 4 request có attempts = 2, TTFT 1157–1203 ms: một lần chờ retry-after 1 s.
  - 6 request có attempts = 3, TTFT 2156–2344 ms: hai lần chờ, mỗi lần 1 s.
- Có thêm 4 lỗi 503 do shed. Shed có thể đến từ p95 > 800 ms, hoặc từ in-flight tăng cao, vì request đang ngủ chờ retry-after vẫn được tính là in-flight.

Provider luôn gửi `retry-after = max(1, round(wait))` ≥ 1 s, lớn hơn 800 ms. Chờ đủ retry-after thì request chắc chắn vỡ SLO TTFT, nên mình chọn **không retry 429** (`RETRY_ON_429 = False`) để tối ưu good_rate.

Hạn chế: ITPM của provider tính theo API key chứ không theo model (`provider.py:89-94`), nên chuyển sang fallback cũng nhận 429.

- Trong 12 lỗi có 9 request `provider_429` với attempts = 2 (cả hai model đều trả 429) và 3 request `breaker_open` (5 lần 429 liên tiếp đã mở breaker của main-large).
- Chỉ 1 request được fallback cứu (fallback_share 0.0145). Call sang fallback gần như lãng phí, đó là lý do amp lên 1.123.
- Cách đúng ở production là trả 429 kèm `retry-after` về cho client.

## Phần C: Công bằng giữa tenant và load shedding

**C1.** Chọn `tenant_rate_per_s = 9`, `tenant_burst = 10`.

**Bước 1, ước lượng capacity.** Mỗi request sinh 32 token (`lab.py:81`). Cả 133 request 200 ở baseline đều có `output_tokens = 32`. Thời gian phục vụ W ≈ TTFT p50 + 31 × TPOT p50 = 125 + 31 × 8.55 ≈ 390 ms. Năng lực của main-large: S / W = 6 / 0.39 ≈ **15.4 req/s**. Nếu tính theo thông số provider thì W = 0.12 + 31 × 0.008 = 0.368 s, ra 16.3 req/s. Cả hai khớp với ghi chú "khoảng 15 req/s" của harness.

**Bước 2, các ràng buộc.**

- **Cận dưới:** rate ≥ 8 để shop không bị chặn ở baseline/chaos (8 req/s). Mức này cũng đủ cho fairness (5 req/s) và ramp (offered/3 mỗi tenant).
- **Cận trên:** ở fairness, shop 5 + noisy R phải ≤ khoảng 15.4, nên R ≤ khoảng 10.
- Kết luận: 8 ≤ rate ≤ 10. Mình chọn 9 (tổng 5 + 9 = 14, chừa khoảng 10% capacity). Burst 10 tương đương khoảng 1.1 s tải.

**Bước 3, kiểm chứng ở fairness.** Sau 10 s, noisy có tối đa 9 × 10 + 10 = 100 token. Số request noisy lọt qua bucket là 95 thành công + 4 bị shed = 99, khớp với 100.

**Cái giá.** Ở baseline có 4/137 request (2.9%) bị `tenant_rate_limit`. Shop gửi 8 req/s nhưng request đến theo Poisson; rate 9 chỉ dư 12.5% và burst 10 không đủ hấp thụ các đợt dồn. Đây là nguyên nhân baseline có `meets_slo = false`. Hướng sửa (chưa đo): tăng burst, ví dụ lên 20, để cho phép đợt dồn ngắn mà không đổi giới hạn dài hạn.

**`max_inflight = 12` = 2 × 6 slot.** Khi bão hòa, 6 request đang được phục vụ và tối đa 6 request xếp hàng, tức chờ thêm khoảng một lượt W. TTFT tệ nhất ≈ 125 + 390 ≈ 515 ms, dưới 800. Con số này khớp với p95 bão hòa 515 ms ở `results/ramp.csv`.

**C2.** 503 sớm so với xếp hàng (noisy 30 req/s, shop 5 req/s, 10 s):

| | shop: succ / good / p95 | noisy: succ / good / p95 | status codes |
|---|---|---|---|
| starter (`results/before/fairness.json`) | 1.0 / 0.1111 / 9782 | 0.9082 / 0.0689 / 9781 | shop 200: 36 · noisy 200: 277, 429: 28 |
| bản cuối (`results/fairness.json`) | 0.9722 / 0.9722 / 328 | 0.3115 / 0.3115 / 359 | shop 200: 35, 503: 1 · noisy 200: 95, 429: 206, 503: 4 |

- **Starter:** mọi request đều được nhận rồi xếp hàng. Shop đạt success 1.0 nhưng chỉ 11% là good, vì p95 lên 9.8 s, vô dụng với chat. 28 lỗi 429 của noisy đến từ giới hạn ITPM của provider, vì starter không có bucket.
- **Bản cuối:** bucket chặn 206 request của noisy bằng 429. Shop đạt good 0.9722 với p95 328 ms.

Lỗi 429/503 trả về ngay, client biết để backoff hoặc chuyển đi nơi khác. Một request bị xếp hàng thì vừa chiếm chỗ vừa làm chậm mọi request phía sau. Hạn chế: shed không phân biệt tenant, nên shop vẫn mất 1 request vì 503.

**C3.** Mỗi replica có bucket riêng, nên giới hạn thực tế là N × rate, và lệch đi nếu load balancer chia không đều.

- **Chia rate/N cho mỗi replica:** đơn giản, nhưng sai khi tải lệch hoặc khi số replica thay đổi.
- **Bucket tập trung** (Redis + Lua atomic hoặc GCRA, hay global rate limit ở edge như Envoy RLS): chính xác hơn, nhưng thêm một RTT cho mỗi request và phải chọn fail-open hay fail-closed khi kho lỗi.

Bản production nên giới hạn theo token (ITPM/OTPM), có quota theo hạng tenant, trả 429 kèm `retry-after`, và shed theo độ ưu tiên (interactive trước batch).

## Phần D: Capacity, đầu gối, Little's law

**D1.** Đầu gối trước và sau, goodput theo offered (`results/before/ramp.csv`, `results/ramp.csv`):

| offered | starter: success / good / goodput / p95 | bản cuối: success / good / goodput / p95 |
|---|---|---|
| 4 | 1.0 / 1.0 / 3.5 / 171 | 1.0 / 1.0 / 3.5 / 172 |
| 8 | 1.0 / 1.0 / 6.33 / 187 | 1.0 / 1.0 / 6.33 / 203 |
| 12 | 1.0 / 1.0 / 11.83 / 406 | 1.0 / 1.0 / 11.83 / 390 |
| 16 | 1.0 / 0.9714 / 17.0 / 766 | 0.9619 / 0.9619 / 16.83 / 453 |
| 20 | 1.0 / 0.3707 / 7.17 / 1656 | 0.8534 / 0.8534 / 16.5 / 500 |
| 24 | 1.0 / 0.3517 / 8.5 / 2938 | 0.6966 / 0.6966 / 16.83 / 515 |
| 28 | 1.0 / 0.1017 / 3.0 / 5000 | 0.5876 / 0.5876 / 17.33 / 515 |

Theo `ramp_meta.json`, cả hai bản đều có `first_step_below_slo_rps = 16`, nên đầu gối nằm giữa 12 và 16 req/s. Hai bản khác nhau ở **phía sau đầu gối**:

- **Starter bị congestion collapse:** goodput rơi từ 17.0 xuống 3.0, p95 lên 5000 ms, vì mọi request đều được nhận và đều trễ.
- **Bản cuối giữ goodput 16.5–17.33 req/s** với p95 ≤ 515 ms đến tận 28 req/s. Success giảm, nhưng mọi request thành công đều là good.

Goodput không bằng đúng offered × good vì hai lý do:

1. **Số request đến theo Poisson,** nên tải thực tế khác tải danh định. Ví dụ bậc 4 có 21 request trong 6 s, tức 3.5 req/s; bậc 16 có 105 request, tức 17.5 req/s.
2. **Goodput được chia cho 6 s** (`run_load`), nhưng các request đến cuối khoảng 6 s vẫn được phục vụ sau mốc đó.

**D2.** Kiểm tra Little's law:

- **Đầu gối:** S / W = 6 / 0.39 ≈ **15.4 req/s**. Ở offered 12: L = λW = 11.83 × 0.39 ≈ **4.6 slot bận** (77%), p95 bắt đầu tăng vì đã có hàng đợi. Ở offered 16: L = 16 × 0.39 ≈ **6.2 > 6**, hệ thống bão hòa. Đây đúng là bậc đầu tiên vỡ SLO.
- **Vì sao 17.33 > 15.4:** ở bậc 28 có 17.33 × 6 ≈ 104 request good. Khi kết thúc 6 s, gateway còn tối đa 12 request in-flight, tức khoảng 2 lượt W ≈ 0.78 s phục vụ sau mốc 6 s. Thông lượng theo thời gian phục vụ thực ≈ 104 / 6.78 ≈ **15.3 req/s**, khớp S/W. Đây là ước tính với giả định gateway còn đủ 12 in-flight lúc kết thúc.
- p95 bão hòa 515 ms (khoảng 33 bậc đồng hồ) khớp với 6 request phục vụ + 6 xếp hàng (C1).

**D3.** Mục tiêu 60 req/s, mọi số replica đều tính theo cùng một cách: ⌈tải / năng lực mỗi replica⌉ + 1 (N+1).

**Provider (main-large, 6 slot):**

- **Năng lực lập kế hoạch:** 12 req/s mỗi replica. Đây là bậc cao nhất còn đạt SLO ở cả hai bản, khoảng 70% của 17.33 và khoảng 78% của S/W.
- **Tải thường:** ⌈60 / 12⌉ + 1 = **6 replica**. Khi mất 1 replica, 5 × 12 = 60 vẫn đủ.
- **Tải chaos errors (amp 1.29):** 60 × 1.29 ≈ 77 req/s, nên ⌈77 / 12⌉ + 1 = **8 replica**.

**Gateway:**

- Little's law ở 60 req/s: L = 60 × 0.39 ≈ **23.4 request in-flight**.
- Mỗi gateway có `max_inflight = 12`, và bắt đầu shed từ 6 in-flight khi p95 > 800 ms (`should_shed`). Lập kế hoạch tối đa 6 in-flight mỗi gateway, bằng số slot của một replica provider, để không xếp hàng.
- ⌈23.4 / 6⌉ + 1 = **5 gateway**.

Giả định:

- Mix request giống trong lab (32 token output).
- Load balancer chia đều.
- Năng lực scale tuyến tính; ITPM theo key không thành nút cổ chai.
- 60 req/s là tải đỉnh.
- Token bucket được điều chỉnh theo số gateway (C3).

## Phần E: Cảnh báo, runbook, postmortem

**E1.** Ngưỡng và % budget mỗi rule (`results/alerts.json`). % budget = burn × cửa sổ dài / 720 giờ.

| Rule | Severity | Long / short (phút) | Burn | % budget | Bắt sự cố | Delay đo được |
|---|---|---|---|---|---|---|
| page-fast-burn-1h | page | 60 / 5 | 14.4 | **2%** | fast_burn (burn 25) | page sau 34 phút |
| page-slow-burn-6h | page | 360 / 30 | 6 | **5%** | slow_burn (burn 8) | page sau 273 phút |
| ticket-chronic-3d | ticket | 4320 / 360 | 1 | **10%** | chronic (burn 2) | ticket sau 2200 phút |

Kết quả: noise_pages = 0, chronic chỉ ra ticket, blip không page.

- **Chronic:** burn 2, thấp hơn cả hai ngưỡng page.
- **Blip:** ở cửa sổ dài 60 phút, burn = (3 × 0.30 + 57 × 0.001) / 60 / 0.01 = 1.59 < 14.4.
- **Spike 5% trong 1 phút:** burn ≈ 0.18 ở cửa sổ 60 phút.
- **Đối chiếu với dự đoán:**
  - fast_burn: cần 14.3 / 24.9 ≈ 57% của 60 phút, khoảng 34.5 phút; đo được 34.
  - slow_burn: cần 5.9 / 7.9 ≈ 75% của 6 giờ, khoảng 269 phút; đo được 273. Sự cố bắt đầu lúc 02:00 ngày 12, cửa sổ 6 giờ nằm trọn trong ban đêm. Mỗi phút chỉ có khoảng 80 request, nên tỉ lệ lỗi theo phút dao động nhiều, dẫn tới độ lệch này.
  - chronic: cần burn trung bình vượt 1, tức ≥ 0.9 / 1.9 ≈ 47% cửa sổ 3 ngày, khoảng 34 giờ; đo được 36.7 giờ, vẫn trong hạn 4380 phút. Ở đây trọng số ngày/đêm có ảnh hưởng, vì cửa sổ 3 ngày trộn cả giờ ngày và giờ đêm.

Đánh đổi giữa page sớm và page nhầm blip:

| Cửa sổ dài | Burn của blip | Page fast_burn sau | Blip có page nhầm? |
|---|---|---|---|
| 60 phút | 1.59 | ~35 phút | Không |
| 30 phút | 3.09 | ~17 phút | Không |
| 15 phút | 6.08 | ~9 phút | Không |
| 10 phút | 9.07 | ~6 phút | Không, nhưng sát |
| 5 phút (luật mẫu) | 18.04 | ~3 phút | **Có** |

Mình giữ 1h/5m theo GUIDE. Phương án 30m/3m vẫn an toàn với blip và page sớm gấp đôi (action item trong E3).

**E2.** Runbook cho `page-fast-burn-1h` (đang tiêu ≥ 2% budget mỗi giờ):

1. **Xác nhận (≤ 5 phút):** acknowledge page. Kiểm tra burn ở cửa sổ 5 phút còn ≥ 14.4 không.
2. **Khoanh vùng:** nhóm log 15 phút gần nhất theo `status`, `reason`, `model`, `tenant`. Lấy vài `correlation_id` lỗi để tra span: so `gen_ai.response.model` với `gen_ai.request.model` để biết có đi fallback không, và xem `app.attempts`, `app.tenant`.
3. **Xử lý theo `reason`:**
   - `provider_5xx` hoặc `breaker_open` trên main-large: kiểm tra breaker của fallback, báo provider.
   - `provider_429` tập trung ở một tenant: ITPM theo key đang cạn. Liên hệ tenant đó, giảm rate của tenant.
   - `tenant_rate_limit`: kiểm tra tải hợp lệ, điều chỉnh quota.
   - `shed` và `ttft_ms` cao: quá tải, scale thêm replica (D3).
   - 504 nhiều: provider chậm hoặc treo.
   - Bắt đầu ngay sau một lần deploy: rollback `policy.py`/CONFIG.
4. **Xác minh:** burn cửa sổ 5 phút về dưới 14.4, success hồi lại.
5. **Leo thang:** sau 15 phút chưa khoanh vùng được, gọi người trực thứ hai. Nếu tiêu > 2% budget thì viết postmortem.
6. **Đóng sự cố:** khi burn ở cửa sổ 5 phút nằm dưới 14.4 liên tục 15 phút (3 cửa sổ ngắn) và burn ở cửa sổ 1 giờ đang giảm. Ghi timeline (bắt đầu, page, khoanh vùng, xử lý, hồi phục) vào kênh sự cố. Mở postmortem nếu sự cố tiêu ≥ 2% budget hoặc có tenant bị ảnh hưởng rõ rệt.
**E3.** Postmortem sự cố `fast_burn`

**Tóm tắt.** Tỉ lệ lỗi lên 25% trong 60 phút, tiêu **4.66% error budget 30 ngày**, khoảng **4 380 request lỗi**.

- Cách tính budget: lưu lượng một ngày = 15 giờ × 60 × 300 + 9 giờ × 60 × 80 = 313 200 request (điều kiện `8 <= hour <= 22` ở `lab.py:296`). 30 ngày = 9 396 000 request, nên budget 1% = 93 960 request lỗi.
- `page-fast-burn-1h` đã page; không có page nhầm.

**Timeline** (start_min 7800 = ngày 5, 10:00, giờ cao điểm 300 req/phút):

- **10:00:** tỉ lệ lỗi tăng lên 25%.
- **~10:05:** cửa sổ 5 phút đã vượt 14.4, nhưng cửa sổ 1 giờ chưa vượt.
- **10:34:** `page-fast-burn-1h` bắn (page_delay = 34 phút). Lúc này khoảng 34 × 300 × 25% ≈ 2 550 request đã lỗi, khoảng 58% tổng thiệt hại.
- **11:00:** sự cố kết thúc, alert tự tắt sau vài phút.

`page-slow-burn-6h` không bắn: burn ở cửa sổ 6 giờ cao nhất chỉ khoảng 4.25 < 6. Đây là hành vi đúng, vì luật 1 giờ đã bắt sự cố.

**Nguyên nhân gốc (giả định).** Lúc 10:00, tenant `batch` chạy một job với prompt dài, làm cạn hạn mức ITPM theo API key của provider (`provider.py:89-94`). Gateway không retry 429 (B3). Fallback cũng nhận 429 vì ITPM tính theo key chứ không theo model, giống hệt kịch bản `ratelimit` đã đo. Nếu batch chiếm khoảng một phần tư lưu lượng thì tỉ lệ lỗi chung là khoảng 25%. Job kết thúc lúc 11:00 thì sự cố hết.

Cách xác nhận giả thuyết:

- Trong log, `reason = provider_429` phải tập trung ở `tenant = batch`, với `attempts = 2` và `fallback = false`.
- Span tương ứng có `app.tenant = batch`, `http.response.status_code = 429`, `gen_ai.response.model` rỗng.
- Các tenant khác vẫn có tỉ lệ thành công bình thường.

**Điều làm tốt:** page đúng luật, đúng severity. Blip và 6 spike 5% không gây page nhầm.

**Điều chưa tốt:** page đến khi sự cố đã qua 57% thời gian; người trực chỉ còn khoảng 26 phút để xử lý. Mỗi request lỗi còn tốn thêm một call fallback vô ích.

**Hành động:**

| # | Việc | Phụ trách | Hạn |
|---|---|---|---|
| 1 | Thêm tầng page 30m/3m, burn 14.4, rồi chạy `py lab.py burn` để xác nhận | On-call SRE | 1 tuần |
| 2 | Giới hạn tenant `batch` theo token (ITPM), dời job sang giờ thấp điểm | Platform team + chủ tenant batch | 2 tuần |
| 3 | Không gọi fallback khi provider trả 429 do ITPM theo key | Platform team | 2 tuần |
| 4 | Gắn runbook E2 vào page, thêm dashboard lỗi theo `reason`/`tenant` | On-call SRE | 3 ngày |

## Ghi chú dùng AI

- **Claude Code:**
  - Chạy harness: `check_setup`, `baseline`, chaos/fairness/ramp của bản starter qua `--policy`, các bước B1 và B3 trên bản sao policy (chỉ đổi CONFIG hoặc `RETRY_ON_429`), `all`, `labkit`.
  - Review `policy.py`: phát hiện bucket chặn tải hợp lệ, retry-after bị cắt ngắn, `TTFT_SLO_MS` lệch SLO, breaker bị request cũ đóng lại.
  - Chuyển đuôi dòng của `policy.py` và `alerts.json` sang LF, checkout lại các file frozen, đặt `git config core.autocrlf input`.
  - Trích số liệu từ `results/` và giải thích cơ chế.
- **Phần tôi tự làm và kiểm tra:** viết các hook trong `policy.py` (retry/backoff, circuit breaker, token bucket, load shedding, CONFIG) và sửa theo review. Thiết kế `alerts.json` cùng các phép tính burn rate. Chạy lại từng con số quan trọng bằng script Python ngắn, đọc trực tiếp từ `results/` (PowerShell, `$env:PYTHONUTF8 = "1"`), rồi sửa báo cáo theo kết quả.

- **A:** chạy lại p95 bằng nearest-rank và nội suy trên `results/baseline.requests.jsonl`, cả hai ra 172 ms (`xs[125] = xs[126]`). Kiểm tra đồng hồ: `GetTickCount64()`, bước 15.625 ms, chỉ có 14 giá trị TTFT khác nhau.
- **B:** đếm `attempts`, `reason` và 5 request chậm nhất trong các file `*.requests.jsonl` của b1-1, b1-2 và b3-retry429: ra 54/10/5; 11 call = 7 + 4 probe; nhóm ~1.2 s có attempts = 2, nhóm ~2.2 s có attempts = 3; thành công ngay lần đầu giảm từ 68 xuống 64.
- **D:** xác nhận mọi request có `output_tokens = 32`, tính W theo `total_ms`, chia cột `requests` của `ramp.csv` cho 6 s để ra tải thực tế.
- **E:** tính lại burn, % budget, phần cửa sổ cần để vượt ngưỡng và số giờ ban ngày (15 giờ), rồi sửa E3.
- **Toàn bài:** `py -m labkit` đạt 8/8 mục ✓ và in `Sẵn sàng nộp.`