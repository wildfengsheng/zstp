# 小类级上下游关系发现 Pipeline 说明

## 目标

基于 GB/T 4754-2017 的 小类（4 位码）行业体系，自动发现行业之间存在直接上下游关系的配对，并进一步定位到具体产品词之间的对应关系。

输出示例：

| source_code | source_name | target_code | target_name | relationship | upstream_product | downstream_product |
|-------------|-------------|-------------|-------------|--------------|------------------|--------------------|
| 0111 | 稻谷种植 | 1311 | 稻谷加工 | downstream | 早籼稻 | 籼米精米 |
| 1712 | 棉织造加工 | 1713 | 棉印染精加工 | downstream | 布 | 印染布 |

## 整体流程

```
输入：国民经济行业分类_含国统.xlsx
        │
        ▼
Stage 0: 数据加载与候选召回
  ├─ 提取每个小类的 门类/大类/中类/小类 层级、描述、产品词
  ├─ 构建 TF-IDF（char_wb 2-4 gram）向量
  └─ 混合召回候选 target 小类
        │
        ▼
Stage 1: 小类级上下游判定（LLM）
  └─ 对每个候选对，调用 LLM 判断：upstream / downstream / none
        │
        ▼
Stage 2: 产品级对应关系判定（LLM）
  └─ 对 Stage 1 判定为 upstream/downstream 且 confidence ≥ 阈值的对，
     调用 LLM 枚举具体的产品词配对
        │
        ▼
输出：supply_chain_pairs.csv + checkpoint.jsonl
```

## 数据输入

- 主文件：`国民经济行业分类_含国统.xlsx`
- 每行对应一个（小类 + 产品词）记录
- 聚合到 小类 后，每个小类包含：
  - 4 位代码、名称
  - 门类/大类/中类 层级
  - 描述（GB/T 4754-2017 标准说明）
  - 产品词列表（来自 HTML 产品表 + 国统映射）

去重后共 **1382 个小类**。

## Stage 0: 候选召回

### 1. TF-IDF 基础相似度

对每个小类，把 `名称 + 描述 + 产品词` 拼接成文本，使用 `char_wb` 2-4 gram 计算 TF-IDF 余弦相似度。

### 2. 名称关键词桥接

去掉常见后缀（种植、加工、制造、生产、开采、批发、零售、仓储等）后，提取核心词。例如：

- 稻谷种植 ↔ 稻谷加工（共享“稻谷”）
- 棉花种植 ↔ 棉花仓储（共享“棉花”）

共享核心词的小类获得 +0.50 相似度 boost。

### 3. 产品词-名称/描述桥接

如果源小类的某个产品词出现在目标小类的名称或描述中，则 +0.30 boost。例如：

- 源：某小类产品含“水泥”
- 目标：3021 水泥制品制造

### 4. 跨大类产业链规则

基于 GB/T 4754 的行业门类顺序和常识，定义常见上下游大类对（如 01 农业 → 13 农副食品加工，17 纺织 → 18 服装等）。相关大类候选获得 +0.15 boost。

### 5. 同大类/同中类 boost

- 同大类：+0.10
- 同中类前缀（前 2 位相同）：+0.05

### 召回效果示例

| source | top candidates（按相似度） |
|--------|---------------------------|
| 0111 稻谷种植 | 1311 稻谷加工, 0323 鹅的饲养, 0122 油料种植, ... |
| 0131 棉花种植 | 5952 棉花仓储, 3577 棉花加工机械制造, 5114 棉麻批发, ... |
| 1712 棉织造加工 | 1722 毛织造加工, 1713 棉印染精加工, 1761 针织物织造, ... |
| 1819 其他机织服装制造 | 1942 羽毛制品加工, 1762 针织印染, 5132 服装批发, 1830 服饰制造, ... |
| 2221 机制纸及纸板制造 | 1620 卷烟制造, 2223 加工纸制造, 2239 其他纸制品制造, ... |
| 3011 水泥制造 | 3023 石棉水泥制品制造, 3021 水泥制品制造, 3034 隔热隔音材料制造, ... |
| 0610 烟煤和无烟煤开采洗选 | 0620 褐煤开采洗选, 0690 其他煤炭采选, 2524 煤制品制造, ... |

## Stage 1: 小类级上下游判定

### Prompt 设计

采用 few-shot，明确从“源小类”视角定义三个关系：

- `upstream`：目标小类的产品/活动是源小类的直接原料或关键投入
- `downstream`：源小类的产品/活动是目标小类的直接原料或关键投入
- `none`：不存在直接生产相邻关系

输出 JSON：

```json
{
  "source": "0111 稻谷种植",
  "target": "1311 稻谷加工",
  "relationship": "downstream",
  "confidence": "high",
  "reason": "稻谷种植产出的稻谷是稻谷加工的直接原料"
}
```

### 置信度过滤

仅当 `confidence` 为 `high` 或 `medium` 时，才进入 Stage 2。可通过 `--min-confidence` 调节。

## Stage 2: 产品级对应关系判定

### Prompt 设计

给定明确的“上游小类”和“下游小类”，要求 LLM 从上游产品词中选择直接作为下游产品词原料/中间品的配对。

输出 JSON：

```json
{
  "pairs": [
    {"upstream_product": "早籼稻", "downstream_product": "籼米精米", "reason": "早籼稻加工成籼米精米"},
    {"upstream_product": "粳稻", "downstream_product": "粳米糙米", "reason": "粳稻加工成粳米糙米"}
  ]
}
```

### 方向处理

- 若 Stage 1 判定为 `downstream`：上游 = 源，下游 = 目标
- 若 Stage 1 判定为 `upstream`：上游 = 目标，下游 = 源

## 运行方式

```bash
export QWEN_API_KEY='sk-...'
python3 discover_supply_chain.py \
  --excel 国民经济行业分类_含国统.xlsx \
  --output supply_chain_pairs.csv \
  --checkpoint supply_chain_checkpoint.jsonl \
  --limit 100 \
  --top-k 10 \
  --min-confidence medium \
  --sleep 0.3
```

参数说明：

- `--limit`: 只处理前 N 个源小类（0 = 全部）
- `--top-k`: 每个源小类召回的候选对数
- `--min-confidence`: 进入 Stage 2 的最低置信度
- `--sleep`: API 调用间隔（秒）
- `--resume`: 从 checkpoint 继续

## 本地测试

由于 API key 当前失效，使用本地 ollama 模型（gemma4:12b-mlx / qwen3.5:9b-mlx）进行了小批量测试：

```bash
python3 test_supply_chain_local.py
```

测试文件：`test_supply_chain_local.py`
结果文件：`test_supply_chain_local_results.json`

### 本地测试结果摘要

成功发现的典型上下游对：

| source | target | relationship | Stage2 产品对 |
|--------|--------|--------------|---------------|
| 0111 稻谷种植 | 1311 稻谷加工 | downstream | 早籼稻→籼米精米，粳稻→粳米糙米，糯稻→糯米精米 |
| 1311 稻谷加工 | 0111 稻谷种植 | upstream | 同上 |
| 1712 棉织造加工 | 1713 棉印染精加工 | downstream | （本地模型偶发空响应） |
| 1819 其他机织服装制造 | 5132 服装批发 | downstream | （本地模型偶发空响应） |
| 0131 棉花种植 | 5114 棉、麻批发 | downstream | （本地模型偶发空响应） |

本地模型的主要问题：

1. **偶发空响应**：复杂 product list 的 Stage 2 容易返回空
2. **推理速度较慢**：每对 20-60 秒
3. **JSON 稳定性不如 API 模型**

建议生产环境使用 `qwen-plus` 或同等 API 模型运行 `discover_supply_chain.py`。

## 文件清单

| 文件 | 用途 |
|------|------|
| `discover_supply_chain.py` | 主 pipeline，支持 API 模型 + checkpoint + CSV 输出 |
| `test_supply_chain_local.py` | 本地 ollama 小批量测试 |
| `test_supply_chain_api.py` | API 模型小批量测试（需有效 key） |
| `test_supply_chain_local_results.json` | 本地测试结果 |

## 后续优化方向

1. **召回增强**：对“服装制造”类，需要基于描述中的原料词召回上游纺织加工小类。
2. **规则去噪**：批发/零售/仓储属于流通环节，可配置是否纳入“生产上下游”。
3. **向量化语义召回**：用 embedding 模型（如 text-embedding-v3）替代 char_wb TF-IDF，提升跨字符相似但语义相关的召回。
4. **批量 API 调优**：Stage 1 和 Stage 2 可尝试 batch 调用或更便宜的模型做初筛。
