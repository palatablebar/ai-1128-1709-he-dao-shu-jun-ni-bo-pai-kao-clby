# 河道疏浚泥驳排靠

航务工班值班长用这套服务处理待决单据。为预计长占泊位的泥驳配作业班，避免交接积压。模型采用泊松广义线性回归，预估「预计占泊半小时数」，派工阶段执行「浅吃水驳须在适航潮窗内保留一点五小时操作时间」。水位复核待确认留置复核，原单号与版本保留在台账中。

## 从样例单据走一遍

```sh
docker compose up -d --build --wait
docker compose exec -T app python -m bargebill.cli plan --summary
docker compose exec -T app pytest -q
```

打开 [业务工作台](http://127.0.0.1:19748/)。选一张待办单据看读数、模型依据和去向，修改额度后重算，核对签发结果和 CSV。

## 结算

签发后把离泊、卸载和停航实绩录入结算工作台，按签发时冻结的预测与同类回验误差结算超时。停航只扣有凭据且在实占内的时段，与慢卸重叠时按超出量判定计责；缺同类回验先挂账，晚到记录走补结，已签结算单不改写。

```sh
docker compose exec -T app python -m bargebill.cli settle --release 1
docker compose exec -T app python -m bargebill.cli settlements --reconcile 1
```

## 接口

| 路径 | 结果 |
| --- | --- |
| `GET /healthz` | 进程状态、可见单据和登记版本 |
| `GET /api/inbox` | 来源摘要、冲突隔离行和迟到排除统计 |
| `POST /api/inbox/check` | 校验外部 CSV 文本，返回可接受和隔离数量 |
| `GET /api/plan?budget=0` | 零额度演练，留置保留，合规单转候补 |
| `GET /api/tickets/{key}` | 业务读数、点时版本、模型估值和退回原因 |
| `GET /api/model/backcheck` | 留出窗与历史中位数或正例率基线对照 |
| `GET /api/plan.csv` | 导出全量去向 |
| `POST /api/releases` | 提交 `budget`、`document`、`expected_version`、`operator` 签发 |
| `GET /api/releases/{version}` | 固定版本的完整计划 |
| `GET /api/releases/{version}/settlement` | 按实绩的结算预览（实占、扣时、计责） |
| `GET /api/releases/{version}/settlement/reconciliation` | 按签发版本汇总的各结算单对账 |
| `GET /api/releases/{version}/settlement.csv` | 导出逐行对账结算单 |
| `POST /api/settlements` | 提交 `release_version`、`cutoff`、`document`、`expected_version`、`operator` 登记结算 |
| `GET /api/settlements/{version}` | 读取固定版本的结算单 |
| `POST /api/settlement-inputs/check` | 校验实绩或停航 CSV 文本，返回可接受和隔离数量 |
| `POST /api/settlement-inputs` | 录入实绩或停航 CSV（body `kind` 为 `actuals` 或 `stoppages`） |
| `GET /api/settlement-inputs` | 已载入实绩、停航、隔离行与同类回验可用性 |

[数据与模型约定](docs/SPEC.md) · [模块与边界](docs/DEPTH.md) · [运行和签发](docs/OPERATIONS.md) · [样例数据](sample_data/README.md)。
