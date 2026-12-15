# fission-prompt-batch｜飞书批量裂变回填 Skill

由抖音电商认证讲师郑镇涛开源的抖音电商提示词批量裂变工具。它和「AI 爆款带货视频系统」多维表格配套，用本地可校验、可幂等、可回读的流程替代原飞书按钮自动化。

> 联系小助理微信：**7838053**  
> AI 电商知识库：<https://bvvp9yto7k.feishu.cn/wiki/ZIbrwShfkirvVok3hIHcUz5nnTc>

飞书小白使用文档：<https://bvvp9yto7k.feishu.cn/docx/EQlcdDAmtodX5ixRz2EcnJ1Inkf>

## 它解决什么问题

原流程是：

```text
母版按钮 → 飞书 AI 生成 10 个版本 → 循环写入提示词库 → 回写母版状态
```

实际使用中可能出现：

- AI 截取的原段落和表格原文不完全一致；
- 把不相邻模块拼进同一个槽位，公式替换失败；
- V1-V10 缺条、重复或空槽位填错；
- 自动化超时后重复写入；
- 公式还没算完，母版已经显示“已生成10条”。

本 Skill 把流程改成：

```text
读取母版 → 生成 AI 任务书 → Agent 产出 JSON → 本地硬校验
→ dry-run → 幂等批量写入 → 回读公式 → 回写母版状态
```

## 功能清单

- 按母版名称、record ID 或原文短语定位唯一母版；
- 读取裂变变量、补充要求、母版原文和商品图元数据；
- 生成 V1-V10 裂变任务书；
- 校验原段落逐字命中、唯一命中、槽位不重叠、版本完整；
- 校验空槽位和新段落差异；
- 批量写入「批量裂变-10条提示词库」；
- 通过「对应母版」关联记录，并写入母版原文快照；
- 防止重复创建，支持只补缺失版本；
- 写入后轮询飞书公式结果，再更新母版状态；
- 审计每个母版的 V1-V10、公式状态和视频附件；
- 与 `rh-native-video` 视频生成/回填流程衔接。

## 安装

### 方式一：放到 Doubao Skill 目录

将整个 `fission-prompt-batch` 文件夹复制到当前账号的技能目录：

```text
~/.doubao/agent_mode/workspace/.user_skills/fission-prompt-batch
```

不同 Doubao 版本的目录可能不同，以客户端实际的 `.user_skills` 或用户技能目录为准。安装后目录应直接包含 `SKILL.md`、`scripts/`、`references/`、`tests/`。

### 方式二：从 GitHub 克隆

```bash
cd <你的技能目录>
git clone https://github.com/zhengzhentao86/fission-prompt-batch.git
```

### 环境要求

- Python 3.9+；
- 已安装并登录 `lark-cli`；
- 当前飞书账号能访问目标多维表格；
- 对母版表和提示词表有读取、新增和更新权限。

检查环境：

```bash
python3 scripts/fission.py doctor
```

## 小白使用方式

安装后直接对豆包说：

> 用这个表格给「清洁剂」母版裂变 10 条，校验通过后回填到提示词库。  
> 表格链接：<粘贴带 table 和 view 的飞书链接>

如果只有一个候选母版，豆包会继续；如果有多个同名或相似母版，会让你选择具体记录。

也可以直接给某一条母版记录链接：

> 给这条母版裂变 10 条并回填：<母版单条记录链接>

## 命令行用法

以下命令均在 Skill 根目录执行。

### 1. 只读检查

```bash
python3 scripts/fission.py inspect \
  --url 'https://xxx.feishu.cn/wiki/xxx?table=tblxxx&view=vewxxx' \
  --master '清洁剂'
```

同名记录较多时使用：

```bash
python3 scripts/fission.py inspect \
  --url '<表格链接>' \
  --master-record-id 'recxxxx'
```

### 2. 生成任务书

```bash
python3 scripts/fission.py prepare \
  --url '<表格链接>' \
  --master-record-id 'recxxxx' \
  --out './fission-output'
```

打开输出目录中的 `fission-request.md`，按要求生成 `variants.json`。在 Doubao 中，这一步由 Agent 自动完成。

### 3. 校验 JSON

```bash
python3 scripts/fission.py validate \
  --job './fission-output/<批次>/job.json' \
  --variants './fission-output/<批次>/variants.json'
```

### 4. 预演写入

```bash
python3 scripts/fission.py commit \
  --job './fission-output/<批次>/job.json' \
  --variants './fission-output/<批次>/variants.json'
```

默认只 dry-run，不会写飞书。

### 5. 正式回填

```bash
python3 scripts/fission.py commit \
  --job './fission-output/<批次>/job.json' \
  --variants './fission-output/<批次>/variants.json' \
  --execute
```

只补缺失版本：

```bash
python3 scripts/fission.py commit \
  --job './fission-output/<批次>/job.json' \
  --variants './fission-output/<批次>/variants.json' \
  --resume-missing \
  --execute
```

### 6. 公式延迟时重新核验

```bash
python3 scripts/fission.py verify \
  --job './fission-output/<批次>/job.json' \
  --update-status
```

### 7. 审计历史版本

```bash
python3 scripts/fission.py audit \
  --url '<表格链接>' \
  --master-record-id 'recxxxx'
```

## 写入字段

脚本只写可编辑字段，不写公式、创建时间和附件字段。完整映射见 [references/table-schema.md](references/table-schema.md)。

核心字段包括：

- `差异化标签`
- `来源母版`
- `版本号`
- `本次替换模块`
- `本轮改动变量`
- `原段落1-4`
- `新段落1-4`
- `母版原文快照`
- `生成状态`
- `对应母版`

`完整可直接复制提示词` 和 `替换状态校验` 由飞书公式自动计算。

## 与视频生成的关系

本 Skill 只负责“提示词裂变 + 表格回填”。

如果还要批量生成视频，需要在提示词回填后明确授权，并使用配套的 `rh-native-video` Skill。视频生成涉及 RunningHub 费用、商品图上传、任务轮询、视频验收和附件回填，不应在裂变请求中默认自动执行。

## 使用计数与开源播报

每次 Skill 触发时运行：

```bash
python3 scripts/usage_counter.py
```

计数文件位于：

```text
~/.fission-prompt-batch/usage.json
```

只记录使用次数和时间，不上传表格内容、密钥或用户数据。第 1 次和每满 10 次使用时，按 Skill 内固定文案展示作者与知识库信息。

## 本地测试

```bash
python3 -m py_compile scripts/fission.py scripts/usage_counter.py
python3 -m unittest discover -s tests -v
```

## 常见问题

### 提示原段落未命中

说明 `orig_k` 没有从母版逐字复制。检查换行、空格、标点、模块标题和 `@图片UUID`，不要手动改写。

### 提示槽位重叠

多个原段落区间有交叉，或把不相邻内容拼到了一起。每个连续独立模块应占用一个槽位，最多 4 个槽位。

### 已存在 V1-V10，拒绝写入

这是幂等保护。确认要补版本时加 `--resume-missing`；如果要重做旧版本，请先在飞书中处理旧记录，避免重复数据。

### 公式一直未成功

运行 `verify` 或 `audit` 查看失败版本。脚本不会删除已有记录，也不会在公式失败时把母版标记为成功。

## 开源协议

MIT License。详见 [LICENSE](LICENSE)。
