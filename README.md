# 电台口播补录剪接服务

把同一段口播的**原录**和最多 **3 版补录**按句拼回完整成片：在成片采样点上限内，
自动选出**换版次数最少**的剪法，输出成片 WAV 和逐段清单；无解时说明原因、不生成成片。

## 运行

### Docker Compose（推荐）

```bash
docker compose up --build
# 服务监听 http://localhost:8000 ，交互式文档在 http://localhost:8000/docs
```

任务产物（meta / manifest / 成片 WAV）持久化在命名卷 `splicer-data`（容器内 `/data/jobs`）。

### 本地开发

```bash
pip install -r requirements-dev.txt
uvicorn app.main:app --reload          # 服务
pytest                                 # 自测（23 个用例）
```

## 概念模型

- 全片共 **S 句**，按原句序编号 `0..S-1`，S 由原录句界推出。
- **句界 i**（`1 <= i <= S-1`）指第 i-1 句与第 i 句之间的切点。
- 每句从某一版录音中取材；只有在**可换版句界**处，相邻两句才允许取不同版本。
- **换版次数** = 相邻两句版本不同的句界数量。
- 目标：成片总采样点 ≤ 上限的前提下，换版次数最少；并列时取成片更短者
  （更贴合节目空档）。版本枚举顺序固定（original 在前），结果确定。

## API

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/jobs` | 提交剪接任务（multipart），同步求解，201 返回任务结果 |
| GET | `/jobs` | 任务列表 |
| GET | `/jobs/{job_id}` | 任务状态 + 清单（manifest） |
| GET | `/jobs/{job_id}/audio` | 取回成片 WAV（任务失败时 409） |
| GET | `/healthz` | 健康检查 |

`POST /jobs` 表单字段：

- `spec`：剪接规格 JSON 字符串（见下）
- `original`：原录 WAV（必须，覆盖全部句子）
- `pickup_1` / `pickup_2` / `pickup_3`：补录 WAV（可选，须与 spec 中的版本一一对应）

所有 WAV 必须是**同采样率的 16 位单声道 PCM**；否则 422。

### spec JSON

```json
{
  "max_output_samples": 48000,
  "switchable_boundaries": [2, 4, 5],
  "sentence_constraints": [
    {"sentence": 3, "version": "any_pickup"},
    {"sentence": 0, "version": "original"}
  ],
  "versions": {
    "original": {"first_sentence": 0, "boundaries": [0, 8000, 16000, 24000, 32000, 40000, 48000]},
    "pickup_1": {"first_sentence": 2, "boundaries": [0, 7200, 14400]},
    "pickup_2": {"first_sentence": 4, "boundaries": [0, 7680]}
  }
}
```

- `versions.<id>.boundaries`：该版本内的句界采样点，`句数+1` 个、严格递增；
  第 j 段 `[boundaries[j], boundaries[j+1])` 对应全片第 `first_sentence + j` 句。
  原录必须 `first_sentence = 0`（覆盖全部句子）；补录可只覆盖连续若干句。
- `switchable_boundaries`：允许换版的句界（1..S-1）。
- `sentence_constraints[].version`：`original` / `pickup_k` / `any_pickup`（任意补录）。
- `max_output_samples`：成片采样点总数上限。

### 响应

成功（`status: "done"`）时 `manifest` 逐段对应取材录音、源采样区间、成片采样区间：

```json
{
  "job_id": "eab045934e8e",
  "status": "done",
  "manifest": {
    "sample_rate": 16000,
    "switch_count": 2,
    "total_output_samples": 46400,
    "max_output_samples": 48000,
    "segments": [
      {"sentence_index": 2, "source_version": "pickup_1",
       "source_start_sample": 0, "source_end_sample": 7200,
       "output_start_sample": 16000, "output_end_sample": 23200}
    ]
  },
  "links": {"self": "/jobs/eab045934e8e", "audio": "/jobs/eab045934e8e/audio"}
}
```

无解时 `status: "failed"`，`error` 说明原因，**不生成成片**（取成片返回 409）：

| code | 含义 |
|---|---|
| `uncovered_sentence` | 某句没有任何可用版本（覆盖不足或约束过严） |
| `locked_run_no_common_version` | 不可换版的连续句段没有共同版本 |
| `exceeds_cap` | 结构可行，但最短可行成片仍超上限（附最短可行长度） |

输入本身不合法（WAV 格式、采样率不一致、句界越界、spec 与文件不对应等）直接 422，不建任务。

## 演示（/docs 或 curl）

```bash
# 1. 生成分演示音频：6 句原录 + 两版补录 + spec.json
python3 examples/make_demo_wavs.py -o demo-output

# 2. 提交任务（也可在 http://localhost:8000/docs 的 POST /jobs 里上传同样内容）
cd demo-output
JOB=$(curl -s -F "spec=$(cat spec.json)" \
  -F "original=@original.wav" -F "pickup_1=@pickup_1.wav" -F "pickup_2=@pickup_2.wav" \
  http://localhost:8000/jobs | python3 -c "import sys,json;print(json.load(sys.stdin)['job_id'])")

# 3. 查看清单、取回成片
curl -s http://localhost:8000/jobs/$JOB
curl -s -o cut.wav http://localhost:8000/jobs/$JOB/audio
```

## 实现说明

- `app/audio.py`：标准库 `wave` 解析/校验/切片/封装，仅支持未压缩 16 位单声道 PCM。
- `app/solver.py`：先校验 spec 与音频元数据对齐（句界不越界、约束可解析等）；
  求解用按句动态规划，每个 (句, 版本) 状态维护 `(换版次数, 成片长度)` 的 Pareto 前沿，
  长度只增不减，超上限条目直接剪枝；版本数 ≤ 4，前沿规模很小。
  无解分三类前置判定：逐句覆盖检查 → 不可换版句段共同版本检查 → 上限检查
  （附「最短可行成片长度」，按句段独立取最短共同版本求和）。
- `app/main.py`：FastAPI 路由；任务同步求解，产物落盘（`JOB_DIR`，默认 `./data/jobs`），
  重启后仍可查询/取回。
- `app/storage.py`：任务目录 `meta.json` / `manifest.json` / `output.wav`。

## 实测记录（本环境）

- `pytest`：**23 个用例全部通过**（可行/约束/上限/三类无解/输入校验/任务取回，
  含逐采样点核对成片取材、清单区间一致性）。
- 本地 uvicorn + curl 实测：
  - 演示任务（6 句、句 3 约束 any_pickup、上限 48000）→ 2 次换版、成片 46400 采样点（2.9s），
    清单区间正确，取回 WAV 为 16kHz/16bit/单声道；
  - 上限改为 40000 → `failed / exceeds_cap`，提示最短可行 46080，不生成成片，取成片 409；
  - 服务重启后历史任务仍可查询、取回（落盘持久化）；
  - `GET /docs` 200，Swagger UI 可用。
- 本环境无 Docker 守护进程，镜像未实际构建；Dockerfile/compose 为常规配置，
  本地已用同一依赖集（requirements.txt）跑通全部流程。

## 余项（未做/后续）

- 接缝处未做交叉淡化/防爆音处理，未做各版电平与响度匹配（拼接可能可闻）。
- 同步求解：超长音频或大并发时建议改异步任务队列。
- 无上传大小限制、无鉴权、无任务过期清理（`JOB_DIR` 会持续增长）。
- 仅支持 stdlib `wave` 可解析的 PCM WAV（不支持 IEEE float / 扩展格式块）。
- 换版只能发生在句界；不支持句内切点。
