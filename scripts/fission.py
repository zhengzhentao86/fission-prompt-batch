#!/usr/bin/env python3
"""批量裂变提示词并幂等回填飞书多维表格。

替代原 Base 自动化：按钮 -> AI 十槽位裂变 -> 循环新增 -> 回写母版状态。
本脚本只负责：读母版、生成 AI 任务书、校验裂变 JSON、幂等写入、回读公式和状态。
不负责调用视频生成；视频生成完成后的附件回填交给 rh-native-video。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

SCHEMA = "fission-prompt-batch/job/v1"
MASTER_TABLE = "批量裂变-母版输入"
CHILD_TABLE = "批量裂变-10条提示词库"
MASTER_STATUS_DONE = "已生成10条"
CHILD_STATUS_PENDING = "待生成"
VERSIONS = [f"V{i}" for i in range(1, 11)]

MASTER_FIELDS = {
    "name": "母版名称",
    "variables": "要裂变的变量（推荐选1个，最多选3个）",
    "requirement": "补充裂变要求（选填）",
    "prompt": "现有母版提示词",
    "images": "产品参考图",
    "status": "裂变状态",
}

CHILD_FIELDS = {
    "label": "差异化标签",
    "source": "来源母版",
    "version": "版本号",
    "modules": "本次替换模块",
    "note": "本轮改动变量",
    "orig1": "原段落1",
    "new1": "新段落1",
    "orig2": "原段落2",
    "new2": "新段落2",
    "orig3": "原段落3",
    "new3": "新段落3",
    "orig4": "原段落4（或防冲突）",
    "new4": "新段落4（或防冲突）",
    "snapshot": "母版原文快照",
    "status": "生成状态",
    "link": "对应母版",
    "check": "替换状态校验",
    "final_prompt": "完整可直接复制提示词",
    "video": "生成视频（回填）",
}


class FissionError(RuntimeError):
    pass


def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def sha256_text(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def print_json(data: Any) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def cli_bin() -> str:
    found = shutil.which("lark-cli")
    if found:
        return found
    for candidate in (
        Path.home() / ".local/bin/lark-cli",
        Path.home() / ".npm-global/bin/lark-cli",
        Path("/opt/homebrew/bin/lark-cli"),
        Path("/usr/local/bin/lark-cli"),
    ):
        if candidate.is_file():
            return str(candidate)
    return "lark-cli"


def run_cli(args: list[str], cwd: Path | None = None, timeout: int = 180) -> dict:
    cmd = [cli_bin(), "base", *args, "--as", "user", "--format", "json"]
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(cwd) if cwd else None,
            capture_output=True,
            encoding="utf-8",
            timeout=timeout,
        )
    except FileNotFoundError:
        raise FissionError("找不到 lark-cli，请先安装并完成飞书登录。") from None
    except subprocess.TimeoutExpired:
        raise FissionError("飞书命令超时，请稍后用查询命令核对，不要盲目重复写入。") from None

    stdout = (proc.stdout or "").strip()
    stderr = (proc.stderr or "").strip()
    payload = None
    if stdout:
        try:
            payload = json.loads(stdout)
        except json.JSONDecodeError:
            pass
    if proc.returncode != 0 or (isinstance(payload, dict) and payload.get("ok") is False):
        detail = stderr or stdout or "未知错误"
        raise FissionError(f"飞书命令失败：{' '.join(args[:3])}\n{detail[:2000]}")
    if payload is None:
        raise FissionError(f"飞书返回无法解析：{stderr or stdout[:1000]}")
    return payload.get("data", payload)


def resolve_url(url: str) -> tuple[str, str | None, str | None]:
    url = (url or "").strip()
    parsed = urlsplit(url)
    if parsed.scheme != "https" or not (parsed.hostname or "").endswith((".feishu.cn", ".larksuite.com", ".larkoffice.com")):
        raise FissionError("请输入完整的飞书多维表格链接。")
    query = parse_qs(parsed.query)
    table = query.get("table", [None])[0]
    view = query.get("view", [None])[0]
    if not table:
        raise FissionError("链接缺少 table 参数，请复制多维表格视图链接。")
    data = run_cli(["+url-resolve", "--url", url])
    base_token = data.get("base_token")
    resolved_table = data.get("table_id")
    if not base_token or resolved_table != table:
        raise FissionError("飞书未能准确定位该 Base 或数据表。")
    if view and data.get("view_id") and data.get("view_id") != view:
        # URL 中的 view 可能是表格默认视图，resolve 不回传时不阻断。
        view = data.get("view_id") or view
    return base_token, table, view


def list_tables(base_token: str) -> dict[str, str]:
    data = run_cli(["+table-list", "--base-token", base_token])
    tables = data.get("tables") or data.get("items") or []
    result = {}
    for table in tables:
        name = table.get("name")
        tid = table.get("id") or table.get("table_id")
        if name and tid:
            result[name] = tid
    missing = [name for name in (MASTER_TABLE, CHILD_TABLE) if name not in result]
    if missing:
        raise FissionError("当前 Base 缺少必需数据表：" + "、".join(missing))
    return result


def list_fields(base_token: str, table_id: str) -> dict[str, dict]:
    data = run_cli(["+field-list", "--base-token", base_token, "--table-id", table_id])
    fields = data.get("fields") or data.get("items") or []
    return {f.get("name"): f for f in fields if f.get("name")}


def require_fields(fields: dict[str, dict], required: dict[str, str], table_label: str) -> None:
    missing = [label for key, label in required.items() if label not in fields]
    if missing:
        raise FissionError(f"「{table_label}」缺少字段：{ '、'.join(missing) }")


def cell_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, (int, float, bool)):
        return str(value)
    if isinstance(value, dict):
        return str(value.get("text") or value.get("name") or value.get("value") or "")
    if isinstance(value, list):
        parts = []
        for item in value:
            if isinstance(item, dict):
                parts.append(str(item.get("text") or item.get("name") or item.get("value") or ""))
            else:
                parts.append(str(item))
        return "".join(parts)
    return str(value)


def link_ids(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    ids = []
    for item in value:
        if isinstance(item, dict) and item.get("id"):
            ids.append(str(item["id"]))
    return ids


def attachment_info(value: Any) -> list[dict]:
    if not isinstance(value, list):
        return []
    result = []
    for item in value:
        if isinstance(item, dict) and item.get("file_token"):
            result.append({
                "name": item.get("name") or "reference",
                "size": item.get("size"),
                "type": item.get("type"),
                "file_token": item.get("file_token"),
            })
    return result


def read_records(
    base_token: str,
    table_id: str,
    field_names: list[str],
    *,
    filter_obj: dict | None = None,
    view_id: str | None = None,
) -> list[dict]:
    rows: list[dict] = []
    offset = 0
    while True:
        args = [
            "+record-list", "--base-token", base_token, "--table-id", table_id,
            "--limit", "200", "--offset", str(offset),
        ]
        for name in field_names:
            args.extend(["--field-id", name])
        if view_id:
            args.extend(["--view-id", view_id])
        if filter_obj:
            args.extend(["--filter-json", json.dumps(filter_obj, ensure_ascii=False)])
        data = run_cli(args)
        names = data.get("fields") or field_names
        raw_rows = data.get("data") or []
        ids = data.get("record_id_list") or []
        for idx, raw in enumerate(raw_rows):
            row = {name: raw[i] if i < len(raw) else None for i, name in enumerate(names)}
            row["record_id"] = ids[idx] if idx < len(ids) else row.get("record_id")
            if row["record_id"]:
                rows.append(row)
        if not data.get("has_more"):
            break
        next_offset = data.get("next_offset")
        if isinstance(next_offset, int) and next_offset > offset:
            offset = next_offset
        elif len(raw_rows):
            offset += len(raw_rows)
        else:
            break
    return rows


def master_filter(record_id: str) -> dict:
    return {"logic": "and", "conditions": [["对应母版", "intersects", [{"id": record_id}]]]}


def select_master(rows: list[dict], args: argparse.Namespace) -> dict:
    candidates = []
    for row in rows:
        prompt = cell_text(row.get(MASTER_FIELDS["prompt"]))
        name = cell_text(row.get(MASTER_FIELDS["name"]))
        if prompt.strip() or name.strip():
            candidates.append(row)

    if args.master_record_id:
        for row in candidates:
            if row["record_id"] == args.master_record_id:
                return row
        raise FissionError(f"找不到指定母版记录：{args.master_record_id}")

    selected = candidates
    if args.master:
        exact = [r for r in candidates if cell_text(r.get(MASTER_FIELDS["name"])).strip() == args.master.strip()]
        if exact:
            selected = exact
        else:
            selected = [r for r in candidates if args.master in cell_text(r.get(MASTER_FIELDS["name"]))]
    if args.match:
        phrase = args.match.strip()
        selected = [
            r for r in selected
            if phrase in cell_text(r.get(MASTER_FIELDS["prompt"]))
            or phrase in cell_text(r.get(MASTER_FIELDS["name"]))
        ]

    if not selected:
        raise FissionError("没有找到符合条件且包含母版提示词的记录，请用 --master / --match / --master-record-id 指定。")
    if len(selected) > 1:
        lines = ["命中多条母版，请用 --master-record-id 精确指定："]
        for row in selected[:20]:
            name = cell_text(row.get(MASTER_FIELDS["name"]))
            status = cell_text(row.get(MASTER_FIELDS["status"]))
            prompt = cell_text(row.get(MASTER_FIELDS["prompt"])).replace("\n", " ")[:80]
            lines.append(f"- {row['record_id']}｜{name}｜{status}｜{prompt}")
        raise FissionError("\n".join(lines))
    return selected[0]


def master_payload(row: dict) -> dict:
    return {
        "record_id": row["record_id"],
        "name": cell_text(row.get(MASTER_FIELDS["name"])),
        "variables": cell_text(row.get(MASTER_FIELDS["variables"])),
        "requirement": cell_text(row.get(MASTER_FIELDS["requirement"])),
        "prompt": cell_text(row.get(MASTER_FIELDS["prompt"])),
        "status": cell_text(row.get(MASTER_FIELDS["status"])),
        "images": attachment_info(row.get(MASTER_FIELDS["images"])),
    }


def child_version(row: dict) -> str:
    return cell_text(row.get(CHILD_FIELDS["version"])).strip()


def check_text_ok(text: Any) -> bool:
    value = cell_text(text)
    return "✅" in value and "❌" not in value


def child_check_ok(row: dict) -> bool:
    return check_text_ok(row.get(CHILD_FIELDS["check"]))


def read_context(args: argparse.Namespace) -> tuple[dict, dict, dict, list[dict]]:
    base_token, table_from_url, view_id = resolve_url(args.url)
    tables = list_tables(base_token)
    master_id = tables[MASTER_TABLE]
    child_id = tables[CHILD_TABLE]
    master_fields = list_fields(base_token, master_id)
    child_fields = list_fields(base_token, child_id)
    require_fields(master_fields, MASTER_FIELDS, MASTER_TABLE)
    require_fields(child_fields, CHILD_FIELDS, CHILD_TABLE)

    master_rows = read_records(base_token, master_id, list(MASTER_FIELDS.values()))
    master_row = select_master(master_rows, args)
    master = master_payload(master_row)

    child_rows = read_records(
        base_token,
        child_id,
        list(CHILD_FIELDS.values()),
        filter_obj=master_filter(master["record_id"]),
    )
    # 兼容历史上“对应母版”关联为空、只写了文本来源和快照的记录。
    linked_ids = {r["record_id"] for r in child_rows}
    if not child_rows:
        all_children = read_records(base_token, child_id, [
            CHILD_FIELDS["version"], CHILD_FIELDS["source"], CHILD_FIELDS["snapshot"],
            CHILD_FIELDS["link"], CHILD_FIELDS["status"], CHILD_FIELDS["check"],
            CHILD_FIELDS["video"], CHILD_FIELDS["note"],
        ])
        for row in all_children:
            ids = link_ids(row.get(CHILD_FIELDS["link"]))
            if master["record_id"] in ids:
                child_rows.append(row)
            elif (cell_text(row.get(CHILD_FIELDS["source"])).strip() == master["name"]
                  and cell_text(row.get(CHILD_FIELDS["snapshot"])) == master["prompt"]):
                child_rows.append(row)
    return (
        {"base_token": base_token, "master_table_id": master_id, "child_table_id": child_id, "view_id": view_id},
        master,
        child_fields,
        child_rows,
    )


def build_job(args: argparse.Namespace, context: dict, master: dict, children: list[dict]) -> dict:
    existing = {}
    for row in children:
        version = child_version(row)
        if version in VERSIONS:
            existing[version] = {
                "record_id": row["record_id"],
                "check": cell_text(row.get(CHILD_FIELDS["check"])),
                "status": cell_text(row.get(CHILD_FIELDS["status"])),
                "has_video": bool(row.get(CHILD_FIELDS["video"])),
            }
    return {
        "schema": SCHEMA,
        "created_at": now_iso(),
        "url": args.url,
        **context,
        "master": master,
        "source_sha256": sha256_text(master["prompt"]),
        "existing_versions": existing,
    }


def request_markdown(job: dict) -> str:
    m = job["master"]
    existing = ", ".join(sorted(job.get("existing_versions", {}).keys())) or "无"
    return f"""# 批量裂变任务书：{m['name']}

你是顶级电商带货短视频 AI 提示词专家，专精「多槽位独立手术刀式无损替换」。请只生成 JSON 结果文件，不要直接操作飞书；写入由 fission.py 完成。

## 本次输入

- 母版记录 ID：`{m['record_id']}`
- 母版名称：{m['name']}
- 要裂变的变量：{m['variables'] or '（未选择，请按补充要求或与用户确认）'}
- 补充裂变要求：{m['requirement'] or '无'}
- 产品参考图：{len(m.get('images') or [])} 张；提示词中的 @图片标识必须原样保留，不要改写图片 UUID。
- 已存在版本：{existing}

## 母版原文（逐字截取来源，禁止润色）

<<<<<<< MASTER_PROMPT
{m['prompt']}
>>>>>>> MASTER_PROMPT

## 必须遵守

1. 输出恰好 10 条，`version` 依次为 V1 到 V10。
2. 每个非空 `orig_k` 必须是母版中**唯一出现、连续、逐字一致**的一段原文，并保留模块标题前缀和换行；禁止把不相邻模块拼进同一个槽位。
3. 未要求修改的模块必须锁死。尤其未要求改口播时，不得把台词段落放入任何槽位。
4. 同一版本的多个新槽位在人物、声音、语气、场景上必须协同，并与未改动场景兼容。
5. `new_k` 的细节密度、字数量级、标题前缀和结构必须与对应 `orig_k` 对齐；不用的槽位，顶层 `orig_k` 和每条 `new_k` 都填 `""`。
6. 每个版本必须有差异化标签 `label` 和本轮改动说明 `change_note`。标签建议以 `Vn｜` 开头。
7. 只输出合法 JSON，不要输出 Markdown 代码围栏外的解释。

## JSON 结构

```json
{{
  "target_modules": "本次替换模块名称",
  "orig_1": "从母版逐字截取的连续段落1",
  "orig_2": "",
  "orig_3": "",
  "orig_4": "",
  "items": [
    {{
      "version": "V1",
      "label": "V1｜差异化标签",
      "change_note": "本版本改了什么、锁死了什么",
      "new_1": "替换段落1",
      "new_2": "",
      "new_3": "",
      "new_4": ""
    }}
  ]
}}
```

生成后保存为 `variants.json`，再运行：

```bash
python3 scripts/fission.py commit --job "<job.json>" --variants "<variants.json>" --execute
```

脚本会先做逐字匹配、唯一性、槽位重叠、版本完整性和模拟替换校验；校验不过不会写表。
"""


def save_job(args: argparse.Namespace, job: dict) -> tuple[Path, Path]:
    out_dir = Path(args.out).expanduser().resolve() if args.out else Path.cwd() / "fission-output"
    safe_name = re.sub(r"[^\w\u4e00-\u9fff-]+", "-", job["master"]["name"])[:40].strip("-") or "master"
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    folder = out_dir / f"{stamp}-{safe_name}"
    folder.mkdir(parents=True, exist_ok=True)
    job_path = folder / "job.json"
    request_path = folder / "fission-request.md"
    job_path.write_text(json.dumps(job, ensure_ascii=False, indent=2), encoding="utf-8")
    request_path.write_text(request_markdown(job), encoding="utf-8")
    return job_path, request_path


def load_json_file(path: str | Path) -> dict:
    p = Path(path).expanduser().resolve()
    if not p.is_file():
        raise FissionError(f"文件不存在：{p}")
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise FissionError(f"JSON 无法解析：{p}\n{exc}") from None
    if isinstance(data, list):
        data = {"items": data}
    if not isinstance(data, dict):
        raise FissionError("JSON 顶层必须是对象，或 items 数组。")
    return data


def validate_variants(master_prompt: str, data: dict) -> tuple[list[dict], list[str]]:
    errors: list[str] = []
    warnings: list[str] = []
    target_modules = str(data.get("target_modules") or "").strip()
    if not target_modules:
        errors.append("缺少 target_modules（本次替换模块）。")

    origs: list[str] = []
    spans: list[tuple[int, int, int]] = []
    for i in range(1, 5):
        orig = str(data.get(f"orig_{i}") or "")
        origs.append(orig)
        if not orig.strip():
            continue
        count = master_prompt.count(orig)
        if count == 0:
            errors.append(f"orig_{i} 未在母版中逐字命中，请检查标点、空格、换行或是否拼接了不相邻段落。")
            continue
        if count > 1:
            errors.append(f"orig_{i} 在母版中出现 {count} 次，必须截取更长的唯一连续段落。")
            continue
        start = master_prompt.index(orig)
        end = start + len(orig)
        for old_start, old_end, old_i in spans:
            if start < old_end and old_start < end:
                errors.append(f"orig_{i} 与 orig_{old_i} 区间重叠；不相邻变量必须拆成独立槽位。")
        spans.append((start, end, i))
        if len(orig.strip()) < 10:
            warnings.append(f"orig_{i} 较短，可能误匹配；建议连同模块标题和完整内容一起截取。")

    items = data.get("items") or data.get("versions") or []
    if not isinstance(items, list):
        errors.append("items 必须是数组。")
        items = []
    if len(items) != 10:
        errors.append(f"items 必须恰好 10 条，当前 {len(items)} 条。")

    seen = []
    normalized = []
    for idx, item in enumerate(items):
        if not isinstance(item, dict):
            errors.append(f"第 {idx + 1} 条不是对象。")
            continue
        version = str(item.get("version") or "").strip()
        expected = VERSIONS[idx] if idx < len(VERSIONS) else f"V{idx + 1}"
        if version != expected:
            errors.append(f"第 {idx + 1} 条 version 应为 {expected}，实际为 {version or '空'}。")
        if version in seen:
            errors.append(f"版本号重复：{version}")
        seen.append(version)
        label = str(item.get("label") or "").strip()
        note = str(item.get("change_note") or "").strip()
        if not label:
            errors.append(f"{version or expected} 缺少 label。")
        if not note:
            errors.append(f"{version or expected} 缺少 change_note。")

        news = []
        for slot_idx, orig in enumerate(origs, 1):
            new = str(item.get(f"new_{slot_idx}") or "")
            news.append(new)
            if orig.strip():
                if not new.strip():
                    errors.append(f"{version} 的 new_{slot_idx} 为空；启用槽位必须给出替换内容。")
                elif new == orig:
                    errors.append(f"{version} 的 new_{slot_idx} 与原段落完全相同，没有发生裂变。")
            elif new.strip():
                errors.append(f"{version} 的 orig_{slot_idx} 为空，但 new_{slot_idx} 有内容；未启用槽位必须填空字符串。")

        if not errors or all(orig in master_prompt for orig in origs if orig.strip()):
            final_prompt = master_prompt
            valid_spans = sorted(
                [(master_prompt.index(orig), master_prompt.index(orig) + len(orig), i)
                 for i, orig in enumerate(origs, 1) if orig.strip() and master_prompt.count(orig) == 1],
                reverse=True,
            )
            for start, end, slot_idx in valid_spans:
                final_prompt = final_prompt[:start] + news[slot_idx - 1] + final_prompt[end:]
            if final_prompt == master_prompt:
                errors.append(f"{version} 模拟替换后与母版完全相同。")
            if any(orig and orig in final_prompt for orig in origs if orig.strip()):
                # 新段落若故意保留原句中的部分文字是允许的；这里只做弱提示，不阻断。
                warnings.append(f"{version} 替换后仍包含某个完整原槽位，请确认是否符合预期。")
        normalized.append({
            "version": version or expected,
            "label": label,
            "change_note": note,
            "news": news,
        })

    if seen and sorted(seen) != sorted(VERSIONS[:len(seen)]):
        if len(items) == 10:
            errors.append("版本集合必须恰好为 V1-V10。")

    return normalized, sorted(set(errors)), sorted(set(warnings)), target_modules, origs


def build_records(job: dict, normalized: list[dict], target_modules: str, origs: list[str]) -> list[dict]:
    master = job["master"]
    records = []
    for item in normalized:
        fields = {
            CHILD_FIELDS["label"]: item["label"],
            CHILD_FIELDS["source"]: master["name"],
            CHILD_FIELDS["version"]: item["version"],
            CHILD_FIELDS["modules"]: target_modules,
            CHILD_FIELDS["note"]: item["change_note"],
            CHILD_FIELDS["snapshot"]: master["prompt"],
            CHILD_FIELDS["status"]: [CHILD_STATUS_PENDING],
            CHILD_FIELDS["link"]: [{"id": master["record_id"]}],
        }
        for i in range(4):
            fields[CHILD_FIELDS[f"orig{i + 1}"]] = origs[i]
            fields[CHILD_FIELDS[f"new{i + 1}"]] = item["news"][i]
        records.append(fields)
    return records


def load_job(path: str) -> dict:
    job = load_json_file(path)
    if job.get("schema") != SCHEMA:
        raise FissionError("job.json schema 不匹配，请重新运行 prepare。")
    return job


def save_receipt(folder: Path, name: str, data: dict) -> Path:
    path = folder / name
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)
    return path


def children_by_version(base: dict, master_id: str) -> dict[str, dict]:
    rows = read_records(
        base["base_token"], base["child_table_id"], list(CHILD_FIELDS.values()),
        filter_obj=master_filter(master_id),
    )
    result = {}
    for row in rows:
        version = child_version(row)
        if version in VERSIONS:
            result[version] = {
                "record_id": row["record_id"],
                "check": cell_text(row.get(CHILD_FIELDS["check"])),
                "status": cell_text(row.get(CHILD_FIELDS["status"])),
                "has_video": bool(row.get(CHILD_FIELDS["video"])),
            }
    return result


def update_master_status(job: dict) -> None:
    base = job
    payload = {"update_records": {job["master"]["record_id"]: {
        MASTER_FIELDS["status"]: [MASTER_STATUS_DONE]
    }}}
    run_cli([
        "+record-batch-update", "--base-token", base["base_token"],
        "--table-id", base["master_table_id"], "--json", json.dumps(payload, ensure_ascii=False),
    ])


def wait_formula(base: dict, master_id: str, expected_ids: set[str], retries: int = 5) -> dict[str, dict]:
    latest = {}
    for attempt in range(retries):
        latest = children_by_version(base, master_id)
        matched = {v: x for v, x in latest.items() if x["record_id"] in expected_ids}
        if len(matched) == len(expected_ids) and all(x["check"] for x in matched.values()):
            return matched
        time.sleep(min(1 + attempt * 2, 8))
    return {v: x for v, x in latest.items() if x["record_id"] in expected_ids}


def cmd_doctor(_args) -> None:
    path = cli_bin()
    try:
        proc = subprocess.run([path, "--version"], capture_output=True, encoding="utf-8", timeout=20)
        version = (proc.stdout or proc.stderr).strip().splitlines()[0] if proc.returncode == 0 else "不可用"
    except Exception:
        version = "不可用"
    print(f"Python: {sys.version.split()[0]}")
    print(f"lark-cli: {version}")
    if version == "不可用":
        raise FissionError("未找到可用 lark-cli，请先安装并登录飞书 CLI。")
    print("环境检查通过。实际表格权限会在 inspect/prepare 时校验。")


def cmd_inspect(args) -> None:
    context, master, _fields, children = read_context(args)
    by_version = {}
    for row in children:
        v = child_version(row)
        if v in VERSIONS:
            by_version[v] = {
                "record_id": row["record_id"],
                "check_ok": child_check_ok(row),
                "check": cell_text(row.get(CHILD_FIELDS["check"]))[:300],
                "status": cell_text(row.get(CHILD_FIELDS["status"])),
                "has_video": bool(row.get(CHILD_FIELDS["video"])),
            }
    ok = sum(1 for x in by_version.values() if x["check_ok"])
    videos = sum(1 for x in by_version.values() if x["has_video"])
    print(f"Base: {context['base_token']}")
    print(f"母版：{master['name']} ({master['record_id']})｜状态：{master['status'] or '空'}｜参考图 {len(master['images'])} 张")
    print(f"提示词库命中版本：{len(by_version)}/10｜公式成功：{ok}｜已有视频附件：{videos}")
    missing = [v for v in VERSIONS if v not in by_version]
    if missing:
        print("缺失版本：" + ", ".join(missing))
    bad = [v for v, x in by_version.items() if not x["check_ok"]]
    if bad:
        print("公式未确认成功：" + ", ".join(bad))
    if args.json:
        print_json({"context": context, "master": master, "versions": by_version})


def cmd_prepare(args) -> None:
    context, master, _fields, children = read_context(args)
    job = build_job(args, context, master, children)
    job_path, request_path = save_job(args, job)
    print(f"JOB_JSON={job_path}")
    print(f"REQUEST_MD={request_path}")
    existing = job["existing_versions"]
    if existing:
        print("已存在版本：" + ", ".join(sorted(existing)))
        print("生成后 commit 默认会阻止重复创建；补缺失版本请加 --resume-missing。")
    print("下一步：按 REQUEST_MD 生成 variants.json，再运行 validate/commit。")


def evaluate_file(job_path: str, variants_path: str):
    job = load_job(job_path)
    data = load_json_file(variants_path)
    normalized, errors, warnings, modules, origs = validate_variants(job["master"]["prompt"], data)
    records = []
    if not errors:
        records = build_records(job, normalized, modules, origs)
    return job, normalized, errors, warnings, modules, origs, records


def cmd_validate(args) -> None:
    job, normalized, errors, warnings, modules, origs, records = evaluate_file(args.job, args.variants)
    for warning in warnings:
        print("WARN: " + warning)
    if errors:
        for error in errors:
            print("ERROR: " + error)
        raise FissionError("校验未通过，未生成写入 payload。")
    payload = {"create_records": records}
    out = Path(args.payload) if args.payload else Path(args.job).parent / "create-payload.json"
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"校验通过：{len(records)} 条，替换模块：{modules}")
    print(f"PAYLOAD={out}")


def cmd_commit(args) -> None:
    job, normalized, errors, warnings, _modules, _origs, records = evaluate_file(args.job, args.variants)
    for warning in warnings:
        print("WARN: " + warning)
    if errors:
        for error in errors:
            print("ERROR: " + error)
        raise FissionError("校验未通过，未写入飞书。")

    folder = Path(args.job).parent
    latest = children_by_version(job, job["master"]["record_id"])
    existing = {v: x for v, x in latest.items() if v in VERSIONS}
    wanted_versions = [r[CHILD_FIELDS["version"]] for r in records]

    if existing and not args.resume_missing:
        raise FissionError(
            "飞书已存在以下版本，默认不重复创建：" + ", ".join(sorted(existing)) +
            "。若只补缺失版本，请加 --resume-missing；如需重做，请先在飞书处理旧记录。"
        )

    to_create = records
    if args.resume_missing:
        to_create = [r for r in records if r[CHILD_FIELDS["version"]] not in existing]
        skipped = [v for v in wanted_versions if v in existing]
        if skipped:
            print("跳过已存在版本：" + ", ".join(skipped))
    if not args.execute:
        payload_path = save_receipt(folder, "create-payload.dry-run.json", {"create_records": to_create})
        action = f"将创建 {len(to_create)} 条记录" if to_create else "没有需要新建的版本"
        print(f"DRY_RUN：{action}，payload={payload_path}，状态回写模式={args.status_mode}")
        print("确认无误后追加 --execute 执行。")
        return

    if not to_create:
        print("没有需要新建的版本，直接执行公式核验。")
        created_ids = {x["record_id"] for x in existing.values()}
    else:
        payload_path = save_receipt(folder, "create-payload.json", {"create_records": to_create})
        data = run_cli([
            "+record-batch-create", "--base-token", job["base_token"],
            "--table-id", job["child_table_id"], "--json", f"@{payload_path.name}",
        ], cwd=folder, timeout=240)
        created_ids_list = data.get("record_id_list") or []
        if len(created_ids_list) != len(to_create):
            raise FissionError(
                "批量创建返回数量不一致，可能已部分写入。请重新运行 inspect/verify 核对，不要直接重试。"
            )
        created_ids = set(created_ids_list)
        save_receipt(folder, "last-create-response.json", data)
        print("已创建记录：" + ", ".join(created_ids_list))

    readback = wait_formula(job, job["master"]["record_id"], created_ids)
    invalid = {v: x for v, x in readback.items() if "❌" in x.get("check", "")}
    pending = {v: x for v, x in readback.items() if not x.get("check")}
    if invalid:
        save_receipt(folder, "last-readback.json", readback)
        raise FissionError("以下版本公式校验失败，请保留记录并修正槽位后处理：" + ", ".join(invalid))
    if pending:
        save_receipt(folder, "last-readback.json", readback)
        print("公式仍在计算，暂不回写母版状态。稍后运行 verify：")
        print(f"python3 scripts/fission.py verify --job '{args.job}'")
        return

    all_children = children_by_version(job, job["master"]["record_id"])
    valid_ten = all(v in all_children and check_text_ok(all_children[v].get("check")) for v in VERSIONS)
    if args.status_mode == "never":
        print("按 --status-mode never 不更新母版状态。")
    elif args.status_mode == "always" or (args.status_mode == "verified" and valid_ten):
        update_master_status(job)
        print(f"母版状态已更新为「{MASTER_STATUS_DONE}」。")
    else:
        print("尚未集齐 V1-V10 且公式全部成功，未更新母版状态。")
    save_receipt(folder, "last-readback.json", all_children)
    print("回填完成。下一步可交给 rh-native-video 生成视频并回填附件。")


def cmd_verify(args) -> None:
    job = load_job(args.job)
    latest = children_by_version(job, job["master"]["record_id"])
    ok = []
    bad = []
    missing = []
    for version in VERSIONS:
        row = latest.get(version)
        if not row:
            missing.append(version)
        elif check_text_ok(row.get("check")):
            ok.append(version)
        else:
            bad.append(version)
    print(f"成功 {len(ok)}/10；失败 {len(bad)}；缺失 {len(missing)}")
    if bad:
        print("失败：" + ", ".join(bad))
    if missing:
        print("缺失：" + ", ".join(missing))
    if not bad and not missing and args.update_status:
        update_master_status(job)
        print(f"母版状态已更新为「{MASTER_STATUS_DONE}」。")
    elif not bad and not missing:
        print("全部通过；如需更新母版状态，追加 --update-status。")
    else:
        raise FissionError("核验未全部通过。")


def cmd_audit(args) -> None:
    context, master, _fields, children = read_context(args)
    stats = {}
    for v in VERSIONS:
        rows = [r for r in children if child_version(r) == v]
        if not rows:
            stats[v] = {"exists": False}
            continue
        row = rows[0]
        stats[v] = {
            "exists": True,
            "record_id": row["record_id"],
            "check_ok": child_check_ok(row),
            "status": cell_text(row.get(CHILD_FIELDS["status"])),
            "has_video": bool(row.get(CHILD_FIELDS["video"])),
        }
    print_json({"master": master["name"], "record_id": master["record_id"], "versions": stats})


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("doctor", help="检查本机环境")
    p.set_defaults(func=cmd_doctor)

    for name, func, help_text in [
        ("inspect", cmd_inspect, "只读检查表格、母版和已有版本"),
        ("prepare", cmd_prepare, "生成 AI 裂变任务书和 job.json"),
        ("audit", cmd_audit, "审计指定母版的 V1-V10 状态"),
    ]:
        p = sub.add_parser(name, help=help_text)
        p.add_argument("--url", required=True)
        p.add_argument("--master", help="母版名称，支持精确或包含匹配")
        p.add_argument("--master-record-id", help="母版记录 ID，同名时最可靠")
        p.add_argument("--match", help="母版提示词中的唯一短语")
        if name == "prepare":
            p.add_argument("--out", help="产物目录，默认当前目录/fission-output")
        if name == "inspect":
            p.add_argument("--json", action="store_true", help="额外输出机器可读 JSON")
        p.set_defaults(func=func)

    p = sub.add_parser("validate", help="校验 AI 生成的 variants.json")
    p.add_argument("--job", required=True)
    p.add_argument("--variants", required=True)
    p.add_argument("--payload", help="校验通过后的写入 JSON 路径")
    p.set_defaults(func=cmd_validate)

    p = sub.add_parser("commit", help="校验并写入飞书")
    p.add_argument("--job", required=True)
    p.add_argument("--variants", required=True)
    p.add_argument("--execute", action="store_true", help="真正写入；默认只 dry-run")
    p.add_argument("--resume-missing", action="store_true", help="已有版本跳过，只补缺失版本")
    p.add_argument("--status-mode", choices=["verified", "always", "never"], default="verified")
    p.set_defaults(func=cmd_commit)

    p = sub.add_parser("verify", help="回读公式并可更新母版状态")
    p.add_argument("--job", required=True)
    p.add_argument("--update-status", action="store_true")
    p.set_defaults(func=cmd_verify)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        args.func(args)
        return 0
    except FissionError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("已中断；写入结果请先回读核对，不要重复提交。", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
