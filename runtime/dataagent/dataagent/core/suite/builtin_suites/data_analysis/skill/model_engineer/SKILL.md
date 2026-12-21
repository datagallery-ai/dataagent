---
name: model-engineer
description: >-
  对用户级宽表完成分层切分、单变量筛选、LightGBM 训练、模型评估，以及决策树和加权评分卡
  两类白盒模型构建。Use when 需要特征筛选、二分类训练、Top-K 评估、模型解释或评分规则。
disable-model-invocation: true
---

# Model Engineering Pipeline（step3_1–step3_6）

本 skill承接训练集切分至两类白盒模型；**唯一 tabular 输入**为  
`OUTPUT_DIR/step2_4_wide_userfiltered.csv`。部署 SQL 由下游 `step4_1` 生成。

## 调参试验

流水线先根据宽表写出 `step3_tune_profile.json`（人数、正样本数、列数、缺失情况，以及允许的参数档）。

搜索由流水线自己完成，不要手写 `step3_tune_trials.json`，也不要自己循环训练。固定 **6 组提升树配方**，每组再登记浅层树深度 4、6、8（共 18 个 trial id）：

| # | `num_leaves` | `learning_rate` | `lambda_l1` / `lambda_l2` |
|---|--------------|-----------------|---------------------------|
| 1 | 15 | 0.05 | 0 |
| 2 | 15 | 0.1 | 0 |
| 3 | 31 | 0.05 | 0.1 |
| 4 | 31 | 0.03 | 0 |
| 5 | 63 | 0.03 | 0 |
| 6 | 63 | 0.05 | 0.1 |

清单与 `step3_tune_profile.json` 的 `search_recipes` 一致。

五折 CV 使用 **fast-search**（折工作区内的 `step3_fast_search.marker`）：仅 KEEP 特征、最多 400 轮、早停 30、多线程；不在 CV 里跑白盒。同一配方的三个深度共用一次 LGB 训练；五折共 **30 次** boosting。折进度写入 `tune_cv/checkpoint.json`，网格或宽表指纹变化时自动作废旧 checkpoint。

每个人分进 5 份。比各 trial 五次验证集 AUC 的平均；差不到 0.001 则比 train−valid gap；再打平按 trial 顺序。对比写在 `step3_tune_report.json`。

选出参数后，流水线用这一组在 `step3_1` 的 80/20 上再训练一次，把正式的提升树、浅层树和评分卡写到 `OUTPUT_DIR`。五折里的模型不上线。这 20% 的人也参加过五折，所以正式报告里的 AUC 不是一份全新的考试。

## 训练 / 验证 / 测试（holdout）

| 集合 | 来源 | 在 step3 中的用途 |
|------|------|-------------------|
| **训练 80%** | `step3_1` 对训练宽表切分 | 拟合模型、特征筛选、五折 CV 的训练折 |
| **验证 20%** | 同上 | 早停、调参选优、`step3_4` 报告里的 AUC / Top-K |
| **测试（holdout）** | 采样 `step1_test_users` → FE 导出 **`step2_4_wide_test.csv`** | **仅最终模型冻结后** 由 `holdout_eval.py` 评一次；不参与调参、不进五折、不进 step3_2/3 |

测试宽表与训练宽表 **列一致、用户不交叠**（`holdout_eval.py` 会核对与 step3_1 无重叠）。特征工程须按 `step2_4_export_test_holdout.md` 导出测试 CSV；模型阶段只读本地 CSV，不连仓。

直接跑 `STEP_START=1`、`STEP_END=6`。这一步会比只训一组久很多。

## 完成标准

- 模型工程算子固定为 `scripts/run_step3_pipeline.sh`（Bash 编排）调用六个已版本化
  `step3_*.py`；必须按 `step3_1` → `step3_6` 全部执行。
- **运行期间禁止创建、复制、生成、覆盖或编辑任何 `.py` 文件。** 不得临时生成 Python
  算子、`python -c`、here-doc Python、Notebook 转 Python 或下载 Python 脚本。
- 运行参数只能通过 Bash 环境变量调整（`OUTPUT_DIR`、`USER_ID_COL`、`LABEL_COL`、`PYTHON_BIN`、`STEP_START`、`STEP_END`）。试验网格由流水线写入 `step3_tune_trials.json`；任务运行时不要改这个文件，也不要改 Python 源码。`STEP_END>=6` 时流水线调用 `write_step3_receipt.py` 写出工作区根目录的 `receipt.json`，禁止手写。
- **唯一 tabular 输入**：`OUTPUT_DIR/step2_4_wide_userfiltered.csv`。不得读取
  `step2_2` / `step2_3` / `step2_4` 宽表，也不得从仓（数据库）拉训练宽表。
- **纯本地数据平面**：模型工程不得以任何方式连接仓（数据库）。禁止仓 MCP、
  Bash/shell 客户端、`curl`、数据库驱动和共享仓 I/O helper；不得创建、执行或提交
  SQL 脚本及 SQL 语句。
- Python 直接以 `pd.read_csv` 读取最终 FE CSV；tabular 中间/最终产物写本地
  `step3_x_*.csv`。json / md / pkl 只写当前 job workspace 根目录。`OUTPUT_DIR`
  必须导出为该根目录的绝对路径，不要创建名为 `OUTPUT_DIR` 或 `work` 的子目录。
- `<user_id>`、`<label>` 经 `USER_ID_COL`、`LABEL_COL` 注入；禁止硬编码列名。
- 固定随机种子；报告记录依赖、摘要、参数、特征清单、种子。
- 不生成部署 SQL。
- 输入缺失或门禁失败即停止；不得伪造完成态 `receipt.json`。

## 输入：FE handoff

workflow 从 feature_engineering receipt 传入：

| artifact | 用途 |
|----------|------|
| `step1_output_meta.json` | 解析 `USER_ID_COL`（`user_id_columns`）、`LABEL_COL`（`label_column`） |
| `step2_4_wide_userfiltered.csv` | 唯一训练数据 |

开工前从只读共享产物区的 `manifest.json` 中定位特征工程阶段已发布的文件，并将所需文件复制到当前 job workspace 的 `OUTPUT_DIR`。

## 数据平面：本地 workspace

```bash
export OUTPUT_DIR="<current job workspace 的绝对路径>"
export RECEIPT_PATH="${OUTPUT_DIR}/receipt.json"
export USER_ID_COL="<step1_output_meta.user_id_columns 中在 CSV 列名中命中的第一列>"
export LABEL_COL="<step1_output_meta.label_column>"
```

`OUTPUT_DIR` 就是工作区根，不是它下面的子目录。

| 类型 | 位置 |
|------|------|
| 唯一训练输入宽表 | `OUTPUT_DIR/step2_4_wide_userfiltered.csv` |
| 切分/筛选/预测/规则/评分 tabular | `OUTPUT_DIR/step3_x_*.csv` |
| 报告 json / 规则 md / 模型 pkl | `OUTPUT_DIR` |

`DATABASE` 不得作为模型工程输入。固定算子只用 `pd.read_csv` / `to_csv` 读写上述本地文件，
不得读取或写入当前 job workspace 之外的位置。

## 运行

```bash
export OUTPUT_DIR="<current job workspace 的绝对路径>"
export RECEIPT_PATH="${OUTPUT_DIR}/receipt.json"
export USER_ID_COL="..."
export LABEL_COL="..."
export PYTHON_BIN="python3"
export STEP_START="1"
export STEP_END="6"
bash scripts/run_step3_pipeline.sh
```

Bash 强制预检 `step2_4_wide_userfiltered.csv` 存在且非空；执行前后校验固定 Python 文件集合与
SHA-256。局部重跑仅改 `STEP_START` / `STEP_END`。

## step3_1：分层切分训练/验证集

执行 `step3_1_y_label_split.py`，读取 `step2_4_wide_userfiltered.csv`。

1. `LABEL_COL` 仅 0/1；1 正、0 负。`USER_ID_COL` 非空。
2. 以用户为切分单位；同一用户不跨集合。
3. 正负各自 80%/20% 固定种子切分后合并打乱。
4. train/valid 用户交集为空。

产出：`step3_1_wide_table_train.csv`、`step3_1_wide_table_valid.csv`、`step3_1_split_report.json`

## step3_2：单变量初筛

执行 `step3_2_univariate_screening.py`。训练集定箱；验证集复用同一规则。

计算 coverage、ratio、sample_pos_rate、n_unique、missing_rate、IV、PSI。  
`missing_rate>0.5` 或 `n_unique==1` → DROP；否则 IV 低于本试验的 `iv_min`（默认 0.05）或 PSI 高于 `psi_max`（默认 0.2）→ CONSIDER_DROP；其余 KEEP。

汇总 7 列：`feature,n_unique,missing_rate,iv,psi,recommendation,reason`。

产出：`step3_2_univariate_analysis.csv`、`step3_2_univariate_analysis_full.json`

## step3_3：训练前过滤

执行 `step3_3_feature_filter.py`。去掉 DROP；保留 KEEP + CONSIDER_DROP。

产出：`step3_3_wide_table_train.csv`、`step3_3_wide_table_valid.csv`、
`step3_3_univariate_analysis.csv`、`step3_3_filter_report.json`

## step3_4：LightGBM 黑盒模型

执行 `step3_4_train_model.py`。输入校验：用户无交集、正负比例差 `<0.01`、特征列对齐。

CONSIDER_DROP 两阶段 + A/B（阈值与现网一致）。主模型 LightGBM；Top-K 评估。

产出：`step3_4_train_predictions.csv`、`step3_4_valid_predictions.csv`、
`step3_4_feature_importance.csv`、`step3_4_lgb_model.pkl`、`step3_4_model_report.json`、
`step3_4_topk_evaluation.csv`

## step3_5：决策树白盒打分模型

执行 `step3_5_white_box_model.py`。拟合黑盒 score；目标 Spearman `>0.9`。

产出：`step3_5_rule_card.csv`、`step3_5_topk_evaluation.csv`、`step3_5_model_report.json`、
`step3_5_white_box_scores.csv`、`step3_5_white_box_rules.md`

## step3_6：加权评分卡白盒模型

执行 `step3_6_white_box_scorecard_model.py`。Top 20% 分档权重；目标 Spearman `>0.8`、
黑盒 AUC gap `<0.05`。

产出：`step3_6_score_rule.csv`、`step3_6_topk_evaluation.csv`、`step3_6_model_report.json`、
`step3_6_white_box_scores.csv`

## receipt 登记

`run_step3_pipeline.sh` 在 `STEP_END=6` 结束后调用 `scripts/write_step3_receipt.py`。
该脚本是模型阶段回执的唯一生成器：产物缺一即失败，禁止手写或改写 `receipt.json`。
回执写在工作区根；若 `OUTPUT_DIR` 仍是子目录，脚本会再写一份到该子目录，产物路径都相对工作区根。
验收拒绝没有 `receipt.generator` 标记的手写回执。

receipt 仅登记 NL2SQL 下游所需文件，缺一不可：

| artifact | 来源 | 用途 |
|----------|------|------|
| `step3_4_feature_importance.csv` | step3_4 | LightGBM 特征权重 |
| `step3_5_rule_card.csv` | step3_5 | 决策树规则 |
| `step3_6_score_rule.csv` | step3_6 | 评分卡规则 |
| `step3_4_lgb_model.pkl` | step3_4 | LightGBM 模型文件 |
| `step3_4_model_report.json` | step3_4 | 模型元信息（阈值、AUC 等） |
