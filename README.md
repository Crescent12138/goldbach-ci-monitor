# Goldbach Lean CI 超轻量级监控套件

总内存占用 **< 50 MB**，零重型数据库/运维组件，由三部分组成：

1. **Beszel（`beszel-compose.yml`）**：5 分钟开箱监控主站 + 主 CI + 弹性 Worker 的 CPU、内存、Page Cache、磁盘与所有 Docker/gVisor 容器。
2. **Lean 业务耗时埋点（`verify_metrics.py`）**：15 行零侵入接入 `/opt/goldbach-ci/controller/verify_proof.py`，按每次校验追加 JSONL。
3. **单文件业务看板 + 5 分钟巡检告警（`dashboard.py` + `alert_check.py`）**：纯 Python 3 标准库零依赖，**即使暂未接埋点也能直接读取 `deliveries.db`、`journalctl`、`ready.json` 开箱出图与告警**。

---

## 目录结构

```text
goldbach-ci-monitor/
├── README.md
├── beszel-compose.yml                 # Beszel Hub + Agent 开箱配置
├── verify_metrics.py                  # 放进 /opt/goldbach-ci/controller/ 的 JSONL 埋点模块
├── dashboard.py                       # 单文件 Web 监控看板（默认 127.0.0.1:18080）
├── alert_check.py                     # 每 5 分钟巡检脚本（支持飞书/钉钉/企微/Telegram）
└── systemd/
    ├── goldbach-ci-monitor.service
    ├── goldbach-ci-alert.service
    └── goldbach-ci-alert.timer
```

---

## 快速部署（约 5 分钟）

### 第 1 步：启动 Beszel（基础设施 + Docker 容器监控）

在主 CI（或主站）上：

```bash
mkdir -p /opt/goldbach-ci/monitor
# 上传本目录所有文件到 /opt/goldbach-ci/monitor/
cd /opt/goldbach-ci/monitor

# 1) 先启动 Beszel Hub（仅监听 127.0.0.1:8090）
docker compose -f beszel-compose.yml up -d beszel
```

通过 SSH 隧道（`ssh -L 8090:127.0.0.1:8090 ...`）或 Caddy 反代打开 `http://127.0.0.1:8090`：
1. 创建管理员账号；
2. 点击 **Add System**，复制生成的公钥 `KEY`；
3. 填入 `beszel-compose.yml` 的 `KEY` 后启动 agent：

```bash
docker compose -f beszel-compose.yml up -d beszel-agent
```

> 弹性 Worker（`worker-1` ~ `worker-4`）同样只需跑 `beszel-agent`，即可在一个页面里统一监控全集群节点。

---

### 第 2 步：启动 Lean 业务监控看板与 5 分钟巡检告警

```bash
chmod +x /opt/goldbach-ci/monitor/dashboard.py /opt/goldbach-ci/monitor/alert_check.py
cp /opt/goldbach-ci/monitor/systemd/* /etc/systemd/system/

# 配置告警 Webhook（示例：飞书机器人）
cat <<'EOF' > /etc/goldbach-ci/monitor-alert.env
GOLDBACH_ALERT_WEBHOOK_KIND=feishu
GOLDBACH_ALERT_WEBHOOK_URL=https://open.feishu.cn/open-apis/bot/v2/hook/YOUR_TOKEN
GOLDBACH_ALERT_COOLDOWN_SECONDS=1800
EOF
chmod 600 /etc/goldbach-ci/monitor-alert.env

# 启用看板常驻服务 + 5 分钟定时巡检
systemctl daemon-reload
systemctl enable --now goldbach-ci-monitor.service
systemctl enable --now goldbach-ci-alert.timer

# 本地快速验证看板接口
curl -s http://127.0.0.1:18080/healthz
curl -s "http://127.0.0.1:18080/api/summary?hours=24" | head -c 400

# 手动试跑一次巡检（无异常时静默退出 0）
python3 /opt/goldbach-ci/monitor/alert_check.py
```

#### Caddy 反代暴露示例（加 BasicAuth 保护）

```caddyfile
# 用 `caddy hash-password` 生成密码哈希
monitor.goldbach.tech {
    basic_auth {
        admin $2a$14$REPLACE_WITH_BCRYPT_HASH
    }
    handle_path /infra/* {
        reverse_proxy 127.0.0.1:8090
    }
    handle {
        reverse_proxy 127.0.0.1:18080
    }
}
```

---

### 第 3 步（可选，强烈推荐）：在 `verify_proof.py` 接入 15 行分阶段耗时埋点

将 `verify_metrics.py` 放到 `/opt/goldbach-ci/controller/verify_metrics.py`，在 `/opt/goldbach-ci/controller/verify_proof.py` 的 `verify()` 中记录关键阶段耗时：

```python
from verify_metrics import record_verify_metric

# 1. 函数开头初始化计时器
_t_all = time.monotonic()
_t_compile = _t_replay = _t_export = 0.0
_replay_fallback = False
_replay_reused = 0
_verdict = "ERROR"

# 2. 包裹提交文件编译（约 355 行）
_t0 = time.monotonic()
compile_module(leaf, lim.submission_seconds, submission=True)
_t_compile = time.monotonic() - _t0

# 3. 包裹 check(cached_args) 内核重放（约 395 行）
#   - 记录 _t_replay = time.monotonic() - started
#   - 若触发回退 full replay，设 _replay_fallback = True
#   - 成功复用时记录 _replay_reused = count

# 4. 包裹 export-kproof（约 438 行）
#   - 记录 _t_export = time.monotonic() - _t0

# 5. 在 finally 块里写一行 JSONL（失败静默，绝不影响主流程）
record_verify_metric(
    module=module,
    kind=kind,
    compile_s=_t_compile,
    replay_s=_t_replay,
    export_s=_t_export,
    total_s=time.monotonic() - _t_all,
    dep_count=len(dependencies),
    replay_reused=_replay_reused,
    replay_fallback=_replay_fallback,
    olean_bytes=leaf_artifact.stat().st_size if leaf_artifact.is_file() else 0,
    verdict=_verdict,
)
```

接入后，看板的 `源` 会自动从 `journald` 升级为 `verify_metrics.jsonl`，完整解锁 `compile_s` / `replay_s` / `export_s` / `olean_mb` 分阶段分析。

---

## 告警规则默认阈值（均可通过环境变量覆盖）

| 规则 | 默认阈值 | 环境变量 |
|---|---|---|
| 核心 systemd 服务非 `active` | 立即告警 | — |
| 根分区 `/` 或 `/tmp` 使用率 | `>= 80%` | `GOLDBACH_ALERT_DISK_PCT` |
| `proof-bases` 历史目录堆积 | `>= 80 个` | `GOLDBACH_ALERT_PROOF_BASE_DIRS` |
| `desk_outbox` 未投递积压 | `>= 10 条` | `GOLDBACH_ALERT_OUTBOX_LIMIT` |
| `active_formal_jobs` 卡死时长 | `>= 1500s (25m)` | `GOLDBACH_ALERT_STUCK_SECONDS` |
| 近 100 条裁决 `ERROR` 率 | `>= 15%` | `GOLDBACH_ALERT_ERROR_PCT` |
| 近 1 小时 `Kernel import unavailable` 惊群 | `>= 5 次且回退率 >= 30%` | `GOLDBACH_ALERT_UNAVAIL_1H` |
| Elastic Pool 节点心跳超时 | `>= 180s` | `GOLDBACH_ALERT_ELASTIC_STALE_S` |
| 单规则告警冷却期（防刷屏） | `1800s (30m)` | `GOLDBACH_ALERT_COOLDOWN_SECONDS` |
