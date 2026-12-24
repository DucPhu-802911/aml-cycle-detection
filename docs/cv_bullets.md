# CV Bullet Pack — `aml-cycle-detection`

Every figure below comes from an artifact committed in this repository, named in the source table. Nothing
is extrapolated; ratios are rounded to one decimal (for example 0.116933 → 11.7%). Detection and model figures are on IBM AML HI-Small (synthetic); sanctions
figures are on the 2026-12-21 OFAC SDN + UN snapshot; latency figures are single-machine local runs.

| Source | What it proves |
|---|---|
| `README.md` "Key Results", `docs/EVALUATION.md`, `web/public/snapshot/typologies.json` (`COMBINED`: `alerts` 2,026, `flagged_tx` 5,516, `true_pos` 645, `precision` 0.116933, `recall` 0.14229, `vs_baseline` 23.04) | Detector counts, precision / recall / lift per typology, point-in-time risk score |
| `docs/MODEL_CARD.md`, `data/processed/model_eval.json` | LightGBM transaction model, chronological split, serving artifact |
| `docs/SANCTIONS.md`, `data/sanctions/eval_report.json`, `data/sanctions/bench_screening.json` | Sanctions snapshot size, dev/test matching metrics, latency before and after pruning |
| `docs/MONITORING.md`, `supabase/migrations/` | Monitoring service design, security model, the thirteen migrations |
| `pytest --collect-only -q` and `npx vitest run` after the audit fixes (2026-12-23) | Test counts (see section 4) |

> **Honesty guardrails for interviews**
> - HI-Small is **synthetic** with complete labels. Detection precision there (for example 11.7% for the
>   combined rules) does not transfer to a real bank without recalibration.
> - The rule detectors are a prioritisation layer: combined recall is **14.2%**. Say so.
> - Sanctions metrics come from a **200-query** labelled set built from the lists themselves (100 dev, 100
>   test, entities split before generation). It is not a production false-positive rate.
> - A batch with more than 500 distinct counterparty names is queued and screened by an hourly background
>   job, so its sanctions result arrives later (`sanctions.status = "pending"`); smaller batches are screened
>   inside the request.
> - The monitoring database runs on a free Supabase project; the service has not processed real bank traffic.

---

## 1. Data / Analytics Engineer

### English
- Built a PySpark → Parquet → dbt-duckdb Medallion pipeline over **5,078,345** IBM AML transactions
  (4,034,373 after 6 cleaning layers), with dbt-duckdb schema tests and a singular point-in-time
  integrity test run in CI.
- Designed three label-free AML typology detectors (2–3 hop round-trip cycles, fan-out structuring,
  gather-scatter mules), calibrated on one dev day and evaluated on 18: **2,026** combined alerts; at
  transaction level (deduplicated) precision **11.7%** (645 / 5,516, **23×** an equal-budget amount baseline)
  and recall **14.2%** (645 / 4,533).
- Ported the Spark detectors to in-memory DuckDB SQL with a parity test against the Spark output, so they run
  hourly per tenant in a GitHub Actions job without Spark or Java.

### Tiếng Việt
- Xây dựng pipeline Medallion PySpark → Parquet → dbt-duckdb trên **5.078.345** giao dịch IBM AML
  (còn 4.034.373 sau 6 lớp làm sạch), có kiểm thử schema dbt-duckdb và kiểm thử point-in-time chạy trong CI.
- Thiết kế ba bộ phát hiện điển hình rửa tiền không cần nhãn (vòng 2–3 bước, chia nhỏ fan-out, tài khoản
  trung chuyển), hiệu chỉnh trên một ngày dev, đánh giá trên 18 ngày: **2.026** cảnh báo; ở cấp giao dịch
  (đã khử trùng) precision **11,7%** (645 / 5.516, gấp **23** lần baseline theo số tiền cùng ngân sách),
  recall **14,2%** (645 / 4.533).
- Chuyển các bộ phát hiện từ Spark sang DuckDB SQL (có test đối chiếu với Spark) để chạy hằng giờ cho từng
  tenant trên GitHub Actions, không cần Spark hay Java.

## 2. Backend / Platform Engineer

### English
- Built a multi-tenant transaction-monitoring service (FastAPI + Supabase PostgreSQL): idempotent ingest
  (Idempotency-Key and per-tenant transaction ids), model scoring, sanctions screening and alert
  deduplication; a failed post-storage step returns a replayable 503 that never loses or duplicates data.
- Locked the database down to `SECURITY DEFINER` entry points with row-level security on every table, tenant
  taken only from the API key or membership, append-only audit tables and optimistic revisions; covered by
  PostgreSQL 16 tests in CI (isolation, idempotent replay, four-eyes, append-only, concurrency races).
- Kept model history and detection windows point-in-time: database-clock timestamps stamped after the ingest
  lock, per-tenant batch sequence for history reads, detection windows cut at `received_at ≤ as_of`. Screening
  uses the snapshot current when the batch is screened and records its list versions.

### Tiếng Việt
- Xây dựng dịch vụ giám sát giao dịch đa tenant (FastAPI + Supabase PostgreSQL): nhận giao dịch idempotent
  (Idempotency-Key và mã giao dịch theo tenant), chấm điểm mô hình, sàng lọc cấm vận, khử trùng cảnh báo;
  bước nào lỗi sau khi lưu trả 503 có thể gửi lại mà không mất hay nhân đôi dữ liệu.
- Khóa cơ sở dữ liệu chỉ qua hàm `SECURITY DEFINER`, bật RLS cho mọi bảng, tenant lấy từ API key hoặc
  membership, bảng audit chỉ ghi thêm và revision lạc quan; kiểm thử trên PostgreSQL 16 trong CI.
- Đảm bảo lịch sử cho mô hình và cửa sổ phát hiện theo thời điểm: giờ lấy từ đồng hồ CSDL sau khóa ingest,
  thứ tự lô theo tenant, cửa sổ phát hiện cắt theo `received_at ≤ as_of`. Sàng lọc dùng snapshot hiện hành
  lúc sàng lọc và ghi lại phiên bản danh sách.

## 3. Compliance / RegTech

### English
- Built OFAC SDN + UN consolidated-list screening over **20,643** entries with a daily refresh that refuses
  >20% list-size drift; on a held-out test split: query precision **1.00**, recall **0.92**, FPR **0.00**
  at a threshold tuned only on dev (ten of the 100 test queries also appear in unit tests;
  recall without them is 0.905). Every screened batch records the list versions used.
- Cut screening latency from p95 **11.01 ms** to **5.16 ms** per name with sound upper-bound pruning that
  only skips candidates unable to reach the threshold (same dev and test metrics). A later optimisation cut a
  batch of 5,000 distinct names from **17.7 s** to **3.5 s** with identical hits (p95 6.35 → 1.21 ms per name;
  a different workload from the first pair of figures).
- Implemented case management with a database-enforced four-eyes rule (the reviewer differs from the
  proposer), an append-only case timeline and an STR draft export for the compliance officer.

### Tiếng Việt
- Xây dựng sàng lọc danh sách cấm vận OFAC SDN + UN với **20.643** thực thể, cập nhật hằng ngày và từ chối
  khi kích thước danh sách lệch quá 20%; trên tập test tách riêng: precision **1,00**, recall **0,92**,
  FPR **0,00** với ngưỡng chỉ chọn trên tập dev (10 trong 100 câu test cũng có trong unit test;
  bỏ chúng ra thì recall là 0,905). Mỗi lô ghi lại phiên bản danh sách đã dùng.
- Giảm độ trễ sàng lọc p95 từ **11,01 ms** xuống **5,16 ms** mỗi tên bằng cắt tỉa cận trên không làm đổi kết quả.
  Lần tối ưu sau giảm một lô 5.000 tên khác nhau từ **17,7 s** xuống **3,5 s**, kết quả khớp y hệt (p95 6,35 → 1,21 ms
  mỗi tên; bộ dữ liệu đo khác với cặp số trước).
- Xây dựng quản lý hồ sơ với nguyên tắc bốn mắt do CSDL bắt buộc, dòng thời gian chỉ ghi thêm và xuất bản
  nháp STR cho cán bộ tuân thủ.

## 4. Test counts

- Python: **645** tests collected (2026-12-23, after the audit fixes; `pytest --collect-only -q tests`), of which
  **341** are in `tests/db` and `tests/test_detection_e2e.py`, which run against PostgreSQL 16 in CI job
  `test-db-postgres` (they skip without `AML_TEST_DATABASE_URL`).
- Web: **83** vitest tests (`cd web; npx vitest run`) for the monitoring API client and pages, the four-eyes
  permission rules, the session/cache rules, the alert queue, the home page, the search panel and the shared page components.
