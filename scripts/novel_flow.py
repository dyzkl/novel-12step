# -*- coding: utf-8 -*-
"""
novel_flow.py —— 基于 novel-12step 两轮一手实测结论的可执行写作工作流

实测结论落地映射：
  1. qwen3:8b 作写手（唯一遵守段落约束，AI腔0）  -> config.models.writer
  2. qwen3.5:9b 作审计员（细腻但不适合写手）      -> config.models.auditor
  3. 格式约束交给确定性脚本（仅1/4模型遵守）      -> deterministic_scan()
  4. 通篇句号化阈值 5->4（两路径共同盲区修复）    -> config.thresholds.period_only_run
  5. 自检按语义判定，不按【自检】字面标签         -> split_body_selfcheck()
  6. 审计结果必须解析为结构化 JSON，解析失败标人工复核，不臆断 -> model_audit()

零外部依赖，只调用本机 Ollama。用法见 README.md。
"""
from __future__ import annotations
import argparse
import hashlib
import json
import os
import re
import sys
import time
import urllib.request
import urllib.parse
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CONFIG_PATH = ROOT / "config.json"
# v1.0.1：用户数据不再默认写入技能安装目录。
# NOVEL_FLOW_HOME 是数据根（其下为 projects/<工程>）；未设置时用当前工作区。
LEGACY_PROJECTS = ROOT / "projects"
DEFAULT_DATA_REL = Path("小说12步") / "novel_flow"

GATE_KEYS = ["上章状态卡入账", "长期约束已确认", "活跃伏笔≤7"]

# P2：一致性核对（与工作台 evaluateConsistency 同口径；人工勾核，脚本只做判定与落盘）
CONSISTENCY_ITEMS = ["人物行为", "已定事实", "伏笔回收", "时间线", "力量体系", "剧透出闸"]

# P2：创作日志（§5 作者留痕清单第 3 项）。参与环节白名单与留痕清单第 1 项同口径。
JOURNAL_STAGES = ["查资料", "大纲", "细纲", "草稿", "润色", "一致性核查"]
JOURNAL_ITEMS = ["日期", "参与环节", "人工改动要点", "作者拍板项"]

# P1：§2 第 1 步扫榜记录条数校验。共性 3 条 / 过时写法 2 条，各带书名与原句。
SCOUT_REQUIRED = {"common": 3, "outdated": 2}
SCOUT_FIELDS = ["text", "book", "quote"]


def evaluate_consistency(checked, cascade="", cascade_done=False) -> dict:
    missing = [x for x in CONSISTENCY_ITEMS if x not in checked]
    problems = []
    if missing:
        problems.append("未核对：" + "、".join(missing))
    if str(cascade or "").strip() and not cascade_done:
        problems.append("级联清单未标记处理完毕")
    return {
        "pass": not problems,
        "detail": "；".join(problems) if problems else "六项已核，级联清单已清",
        "missing": missing,
    }


def journal_path(name: str) -> Path:
    return project_dir(name) / "审计" / "创作日志.json"


def load_journal(name: str) -> dict:
    p = journal_path(name)
    if not p.exists():
        return {"entries": []}
    with open(p, encoding="utf-8") as f:
        return json.load(f)


def save_journal(name: str, data: dict) -> None:
    p = journal_path(name)
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def evaluate_journal(entry) -> dict:
    """P2：创作日志只判四项齐备性，不判断合规与否、不判断事实真伪。"""
    e = entry or {}
    stages = [x for x in (e.get("stages") or []) if str(x).strip()]
    filled = {
        "日期": bool(str(e.get("date", "")).strip()),
        "参与环节": bool(stages),
        "人工改动要点": bool(str(e.get("changes", "")).strip()),
        "作者拍板项": bool(str(e.get("decisions", "")).strip()),
    }
    missing = [k for k in JOURNAL_ITEMS if not filled[k]]
    return {
        "pass": not missing,
        "missing": missing,
        "detail": "四项齐备" if not missing else "缺留痕项：" + "、".join(missing),
    }


def scout_path(name: str) -> Path:
    return project_dir(name) / "审计" / "扫榜记录.json"


def load_scout(name: str) -> dict:
    p = scout_path(name)
    if not p.exists():
        return {"books": 0, "platform": "", "topic": "", "common": [], "outdated": []}
    with open(p, encoding="utf-8") as f:
        return json.load(f)


def save_scout(name: str, data: dict) -> None:
    p = scout_path(name)
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def evaluate_scout(rec) -> dict:
    """P1：只判条数与字段齐备性，不判断共性/过时写法是否成立、不代拍赛道。"""
    r = rec or {}
    problems = []
    books = int(r.get("books") or 0)
    if books < 20:
        problems.append(f"拆书数 {books}/20")
    for key, need in SCOUT_REQUIRED.items():
        items = r.get(key) or []
        label = "共性" if key == "common" else "过时写法"
        if len(items) < need:
            problems.append(f"{label} {len(items)}/{need} 条")
        bad = [i + 1 for i, it in enumerate(items)
               if not isinstance(it, dict) or
               any(not str(it.get(f, "")).strip() for f in SCOUT_FIELDS)]
        if bad:
            problems.append(f"{label}第 {'、'.join(map(str, bad))} 条缺书名或原句")
    return {
        "pass": not problems,
        "problems": problems,
        "detail": "拆书 20 本，共性 3 条 + 过时写法 2 条齐备且各带书名与原句"
                  if not problems else "；".join(problems),
    }


def evidence_path(name: str) -> Path:
    return project_dir(name) / "审计" / "状态证据.json"


def load_evidence(name: str) -> dict:
    p = evidence_path(name)
    if not p.exists():
        return {"chapters": {}}
    with open(p, encoding="utf-8") as f:
        return json.load(f)


def save_evidence(name: str, data: dict) -> None:
    p = evidence_path(name)
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def chapter_text_and_hash(project: str, chapter: int) -> tuple[str, str, list]:
    """聚合该章全部场景块正文，返回（拼接文本, sha256, 文件列表）。

    任一场景块被修改都会改变哈希，旧证据因此失效。文件按名排序，offset 在各文件内计算。
    """
    proj = project_dir(project)
    files = sorted((proj / "正文").glob(f"第{int(chapter):03d}章_*.md"))
    text = "\n".join(p.read_text(encoding="utf-8") for p in files)
    return text, hashlib.sha256(text.encode("utf-8")).hexdigest(), files


def verify_quote_in_body(body: str, quote: str, file_name: str = "") -> dict:
    """逐字比对引文是否真实存在于正文，返回 0-based 字符 offset。"""
    q = str(quote or "").strip()
    if not q:
        return {"verified": False, "offset": None, "file": "",
                "reason": "未提供引文"}
    idx = body.find(q)
    if idx < 0:
        return {"verified": False, "offset": None, "file": "",
                "reason": "引文未逐字命中正文"}
    return {"verified": True, "offset": idx, "file": file_name, "reason": ""}


def evaluate_evidence(items, chapter_sha: str = "", strict: bool = False) -> dict:
    """状态证据判定。

    默认口径：条目须有 claim + source（向后兼容旧台账）。
    哈希失效：凡登记过 chapter_sha256 的条目，正文变更后一律判失效，不因旧口径放行。
    strict=True：额外要求 quote + offset + file + chapter_sha256 + verified，用于正式交付。
    """
    missing, stale = [], []
    for it in items or []:
        if not isinstance(it, dict):
            missing.append(str(it))
            continue
        claim = str(it.get("claim", "")).strip()
        source = str(it.get("source", "")).strip()
        if not claim or not source:
            missing.append(claim or "（未命名条目）")
            continue
        h = str(it.get("chapter_sha256", "")).strip()
        if h and chapter_sha and h != chapter_sha:
            stale.append(claim)
        if it.get("verified") is False:
            missing.append(claim + "（引文未逐字命中正文）")
        if strict:
            q = str(it.get("quote", "")).strip()
            off = it.get("offset")
            fn = str(it.get("file", "")).strip()
            if not (q and h and fn and it.get("verified") is True
                    and isinstance(off, int)):
                missing.append(claim + "（缺逐字引文/offset/文件/哈希）")
    problems = []
    if missing:
        problems.append("缺证据引用：" + "、".join(missing))
    if stale:
        problems.append("正文已变更、旧证据失效：" + "、".join(stale))
    return {
        "pass": not problems,
        "missing": missing,
        "stale": stale,
        "detail": "全部条目已有证据引用且哈希有效" if not problems else "；".join(problems),
    }


def evaluate_task_completeness(task: dict) -> dict:
    """needs_input 硬停：三件事 / 上一段 / 出场人物缺一即停，不替模型编造。"""
    required = [("三件事", "本章三件事"),
                ("人物三栏", "出场人物三栏"),
                ("上一段200字", "上一段最后 200 字")]
    missing, waived = [], []
    for key, label in required:
        val = task.get(key)
        if isinstance(val, (list, dict)):
            val = json.dumps(val, ensure_ascii=False)
        val = str(val or "").strip()
        empty = (not val) or val.lower() in {"todo", "tbd", "待填", "无", "none"}
        if key == "上一段200字" and bool(task.get("开篇")) and empty:
            waived.append(label)  # 开篇章客观上没有上一段，显式豁免并在输出标注
            continue
        if empty:
            missing.append(label)
    pc = str(task.get("人物三栏", "") or "")
    warn = [k for k in ("想要", "怕", "瞒") if k not in pc]
    return {
        "pass": not missing,
        "needs_input": bool(missing),
        "missing": missing,
        "waived": waived,
        "warn": warn,
        "detail": ("任务卡资料齐备" if not missing
                   else "缺资料，禁止编译/生成：" + "、".join(missing)),
    }


# ---------------- P1–P3 对标采纳：机械判定纯函数（不调用模型、不改写正文） ----------------
def _as_names(val) -> list[str]:
    """把任务卡的角色字段统一成名字列表，兼容数组与逗号分隔字符串。"""
    if isinstance(val, (list, tuple, set)):
        return [str(x).strip() for x in val if str(x).strip()]
    if isinstance(val, str):
        return [x.strip() for x in re.split(r"[,，、;；\n]", val) if x.strip()]
    return []


def _han_seq(s: str) -> str:
    return "".join(re.findall(r"[\u4e00-\u9fff]", s))


def evaluate_continuity(task: dict, body: str, roles: dict | None = None) -> dict:
    """P1 场景连续性机械项：在场人物 / 时间地点 / 视角 / 死亡角色 / 提前知情。

    roles 来自 审计/角色状态.json 的 {"items":[{"name","status"}]}。
    只做可机械判定的一致性，不判断情节合理性，不代替人工核对。
    """
    problems, present = [], _as_names(task.get("出场人物") or task.get("在场人物"))
    pov = str(task.get("视角人物") or "").strip()
    absent = [n for n in present if n not in body]
    if absent:
        problems.append({"type": "在场人物缺席", "detail": absent, "level": "L2"})
    if pov and present and pov not in present:
        problems.append({"type": "视角人物不在场", "detail": pov, "level": "L3"})
    if pov:
        inner = [f"{a}{b}" for a, b in
                 re.findall(r"([^\s，。！？；：]{1,4})(心想|心里想|暗想|心中暗)", body)
                 if a != pov]
        if inner:
            problems.append({"type": "视角越界", "detail": inner[:5], "level": "L2"})
    for field in ("时间", "地点"):
        v = str(task.get(field) or "").strip()
        if v and v not in body:
            problems.append({"type": field + "缺证", "detail": v, "level": "L3"})
    dead = []
    for it in (roles or {}).get("items", []):
        if isinstance(it, dict) and str(it.get("status", "")).strip() == "死亡":
            nm = str(it.get("name", "")).strip()
            if nm and nm in body:
                dead.append(nm)
    if dead:
        problems.append({"type": "死亡角色再现", "detail": dead, "level": "L3"})
    locked = _as_names(task.get("locked_reveals") or task.get("未揭晓词面"))
    neg = re.compile(r"未|没有|不知|并非|不是|无|还没")
    early = [term for term in locked
             if any(term in s and not neg.search(s)
                    for s in re.split(r"[。！？；\n]", body))]
    if early:
        problems.append({"type": "角色提前知情", "detail": early, "level": "L3"})
    return {"pass": not problems, "problems": problems,
            "checked_fields": present + ([pov] if pov else []),
            "detail": "连续性机械项通过" if not problems
                      else "；".join(x["type"] for x in problems)}


def evaluate_originality(body: str, reference: str, names=None,
                         window: int = 12) -> dict:
    """P1 原创性护栏：作者指定参考文本时查连续 N 字原句 + 参考专名硬门；联网默认关闭。"""
    ref, txt = _han_seq(reference), _han_seq(body)
    n = max(4, int(window))
    problems = []
    if len(ref) >= n and len(txt) >= n:
        ref_g = {ref[i:i + n] for i in range(len(ref) - n + 1)}
        hits = sorted({txt[i:i + n] for i in range(len(txt) - n + 1)} & ref_g)
        if hits:
            problems.append({"type": f"连续{n}字原句", "detail": hits[:8],
                             "count": len(hits), "level": "L3"})
    bad = [x for x in _as_names(names) if x and x in body]
    if bad:
        problems.append({"type": "参考专名残留", "detail": bad, "level": "L3"})
    return {"pass": not problems, "window": n, "problems": problems,
            "detail": "原创性机械检查通过" if not problems
                      else "；".join(x["type"] for x in problems)}


def _diff_level(old_line: str, new_line: str) -> str:
    a, b = set(_han_seq(old_line)), set(_han_seq(new_line))
    if not a and not b:
        return "minor"
    jac = len(a & b) / len(a | b)
    return "minor" if jac >= 0.85 else "major"


def evaluate_cascade(old: str, new: str, bodies: dict[str, str]) -> dict:
    """P1 级联冲突：大纲改动分级 → 旧锚点在正文中的失配清单。不改正文、不代作者决定重生成。"""
    old_lines = [x.strip() for x in old.splitlines() if x.strip()]
    new_lines = [x.strip() for x in new.splitlines() if x.strip()]
    changes = []
    for i in range(max(len(old_lines), len(new_lines))):
        o = old_lines[i] if i < len(old_lines) else ""
        nn = new_lines[i] if i < len(new_lines) else ""
        if o == nn:
            continue
        level = _diff_level(o, nn)
        anchors = [o[j:j + 8] for j in range(len(o) - 7)] if len(o) >= 8 else ([o] if o else [])
        stale = [f for f, txt in bodies.items() if any(a in txt for a in anchors)]
        changes.append({"seq": len(changes) + 1, "level": level,
                        "old": o[:120], "new": nn[:120], "stale_files": stale})
    majors = [x["seq"] for x in changes if x["level"] == "major"]
    return {"pass": not majors, "changes": changes, "major_seq": majors,
            "detail": "大纲无变化或仅 minor 改动" if not majors
                      else f"major 改动 {len(majors)} 处，需人工处理级联清单"}


def ai_structure_fingerprint(body: str, cfg: dict) -> dict:
    """P2 去 AI 味结构层：句长 burstiness / 节拍器句组 / 段落结构 / 说教 / 三脚架结局。

    只输出提醒，不进入 deterministic_scan 的 findings，因此不会触发 run 的自动改写。
    """
    st = cfg.get("thresholds", {}).get("ai_structure", {})
    min_s = int(st.get("min_sentences", 6))
    cv_min = float(st.get("cv_min", 0.25))
    spread_max = int(st.get("para_spread", 10))
    run_min = int(st.get("metronome_run", 4))
    sents = [x.strip() for x in re.split(r"(?<=[。！？])", body) if x.strip()]
    lens = [cn_chars(x) for x in sents]
    ps = paragraphs(body)
    stats: dict = {"句数": len(sents), "句长": lens, "段落数": len(ps)}
    flags = []
    if len(lens) >= min_s:
        mean = sum(lens) / len(lens)
        cv = ((sum((x - mean) ** 2 for x in lens) / len(lens)) ** 0.5) / mean if mean else 0.0
        stats["句长CV"] = round(cv, 3)
        if cv < cv_min:
            flags.append({"type": "句长过于均匀", "detail": stats["句长CV"], "level": "L2"})
        run = best = 1
        for i in range(1, len(lens)):
            run = run + 1 if abs(lens[i] - lens[i - 1]) <= 2 else 1
            best = max(best, run)
        if best >= run_min:
            flags.append({"type": "节拍器句组", "detail": f"连续{best}句字数差≤2", "level": "L2"})
    if len(ps) >= 3:
        plens = [cn_chars(x) for x in ps]
        stats["段落字数极差"] = max(plens) - min(plens)
        if stats["段落字数极差"] <= spread_max:
            flags.append({"type": "段落结构均匀", "detail": stats["段落字数极差"], "level": "L2"})
    no_dialog = re.sub(r"[「“'\"][^」”'\"]*[」”'\"]", "", body)
    preach = re.findall(r"(其实|说到底|归根结底|要知道|这世道|人生就是|所谓)[^。！？]{0,30}。", no_dialog)
    if preach:
        flags.append({"type": "叙述者说教", "detail": preach[:5], "level": "L2"})
    last = ps[-1] if ps else ""
    if re.search(r"终于|最后|从此", last) and any(k in last for k in ("选择", "接纳", "成长")):
        flags.append({"type": "三脚架结局", "detail": last[:80], "level": "L2"})
    return {"pass": not flags, "stats": stats, "flags": flags,
            "detail": "结构指纹未见明显模板化" if not flags
                      else "；".join(x["type"] for x in flags)}


def entry_canonical(entry: dict) -> str:
    e = {k: v for k, v in entry.items() if k not in ("hash", "prev_hash")}
    return json.dumps(e, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def entry_hash(prev_hash: str, entry: dict) -> str:
    return hashlib.sha256((prev_hash + entry_canonical(entry)).encode("utf-8")).hexdigest()


def verify_journal_chain(data: dict) -> dict:
    """P2 留痕哈希链：逐条重算 prev_hash + hash；旧条目无 hash 标 legacy，不参与链。"""
    entries = (data or {}).get("entries", [])
    prev, broken, legacy = "GENESIS", [], 0
    for i, e in enumerate(entries):
        h = str(e.get("hash", "")).strip()
        if not h:
            legacy += 1
            continue
        expect = entry_hash(prev, e)
        if e.get("prev_hash") != prev or h != expect:
            broken.append({"index": i, "chapter": e.get("chapter"),
                           "expect": expect[:12], "got": h[:12]})
        prev = h
    return {"pass": not broken, "broken": broken, "legacy": legacy, "tail": prev,
            "detail": "哈希链完整" if not broken else f"{len(broken)} 条留痕哈希不匹配"}


def consistency_path(name: str) -> Path:
    return project_dir(name) / "审计" / "一致性核对.json"


def load_consistency(name: str) -> dict:
    p = consistency_path(name)
    if not p.exists():
        return {"items": CONSISTENCY_ITEMS, "chapters": {}}
    with open(p, encoding="utf-8") as f:
        return json.load(f)


def save_consistency(name: str, data: dict) -> None:
    p = consistency_path(name)
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


# ---------------- 基础工具 ----------------
def load_config() -> dict:
    with open(CONFIG_PATH, encoding="utf-8") as f:
        return json.load(f)


def render_prompt(name: str, cfg: dict, **kw) -> str:
    p = ROOT / cfg["prompt_files"][name]
    s = p.read_text(encoding="utf-8")
    for k, v in kw.items():
        s = s.replace("{" + k + "}", str(v))
    return s


def cn_chars(s: str) -> int:
    return len(re.findall(r"[\u4e00-\u9fff]", s))


def clean_output(s: str) -> str:
    """防御性清理：deepseek-r1 等模型即使 think=false 仍可能泄漏推理块。"""
    s = re.sub(r"<think>.*?</think>", "", s, flags=re.S)
    s = re.sub(r"^\s*思考过程[:：].*?(?=\S)", "", s, flags=re.S)
    return s.strip()


def call_model(model: str, prompt_text: str, cfg: dict,
               system: str | None = None, num_predict: int | None = None) -> str:
    o = cfg["options"]
    payload = {
        "model": model,
        "prompt": prompt_text,
        "stream": False,
        "options": {
            "seed": o["seed"],
            "temperature": o["temperature"],
            "num_predict": num_predict or o["num_predict"],
        },
        "think": False,
    }
    if system:
        payload["system"] = system
    req = urllib.request.Request(
        cfg["ollama_api"],
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    last = None
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=o["request_timeout"]) as r:
                data = json.loads(r.read().decode("utf-8"))
            return clean_output(data.get("response", ""))
        except Exception as e:  # noqa: BLE001
            last = e
            if attempt < 2:
                time.sleep(2)
    raise RuntimeError(f"Ollama 调用失败（{model}）：{last}")


def split_body_selfcheck(raw: str) -> tuple[str, str]:
    """分离正文与自检块；自检按语义识别，不依赖【自检】字面标签。"""
    parts = re.split(r"【自检】|自检[:：]", raw, maxsplit=1)
    body = parts[0].strip()
    tail = parts[1].strip() if len(parts) > 1 else ""
    if not tail:
        paras = [p.strip() for p in body.split("\n") if p.strip()]
        if paras and ("决定" in paras[-1] and
                      ("动作" in paras[-1] or "阻碍" in paras[-1] or "变化" in paras[-1])):
            tail = paras[-1]
            body = "\n\n".join(paras[:-1])
    return body, tail


def paragraphs(body: str) -> list[str]:
    return [p.strip() for p in body.split("\n") if p.strip()]


# ---------------- 确定性校验（不依赖模型，覆盖实测发现的格式失控） ----------------
def deterministic_scan(body: str, tail: str, cfg: dict,
                       locked=None, opening: bool = False, prev: str = "") -> dict:
    """locked: 未揭晓设定的词面清单（locked_reveals），非空时做出闸扫描。
    opening: §2 第 11 步「前 200 字硬门」，只对该章第一个场景块启用；
             第 11 步是审稿口径（章节开篇），不能套到每个场景块，故默认关闭。
    prev: 上一段原文，用于复述检测（正文开头 200 汉字 5-gram 重合率）。
    """
    th = cfg["thresholds"]
    findings: dict = {}

    # 1) AI 腔黑名单：单词面 + 结构模式（结构模式避免误伤对白中的自然否定）
    hits = {w: body.count(w) for w in cfg.get("blacklist", []) if body.count(w) > 0}
    for pat in cfg.get("blacklist_patterns", []):
        found = re.findall(pat, body)
        if found:
            hits[pat] = len(found)
    if hits:
        findings["AI腔"] = hits

    # 2) 大纲词漏进正文
    outline = re.findall(
        r"【(?:本章目标|出场人物|伏笔|状态卡|人物|世界观|资料|约束)|作者真相[:：]|读者已知[:：]", body)
    if outline:
        findings["大纲词"] = outline

    # 3) 半截断章
    s = body.strip()
    if s and (s[-1] not in "。！？”』）】" or s.endswith("——")):
        findings["半截断章"] = s[-40:]

    # 4) 通篇句号化 —— 实测盲区修复：阈值 4 句（原 5 句漏检）
    run, samples = 0, []
    for sent in [x.strip() for x in re.split(r"(?<=[。！？])", body) if x.strip()]:
        if "，" not in sent and sent.endswith("。"):
            run += 1
            samples.append(sent)
            if run >= th["period_only_run"]:
                break
        else:
            run, samples = 0, []
    if run >= th["period_only_run"]:
        findings["通篇句号化"] = samples[-th["period_only_run"]:]

    # 5) 视角锁泄漏
    leak = [w for w in ["读者", "后文", "作者真相", "下一章", "其实是他", "但读者"] if w in body]
    if leak:
        findings["视角锁"] = leak

    # 6) 字数 / 段落（实测：多数模型不遵守"不超过4段"，必须由脚本兜底）
    n = cn_chars(body)
    if n > th["max_chars"]:
        findings["字数超标"] = n
    ps = paragraphs(body)
    if len(ps) > th["max_paragraphs"]:
        findings["段落超标"] = len(ps)

    # 7) 自检按语义判定（修正上一轮按字面标签造成的误判）
    if not tail or not ("决定" in tail and
                        ("动作" in tail or "阻碍" in tail or "变化" in tail)):
        findings["自检缺失"] = True

    # 8) 退化检测（v3 P2）：复读 / 截断 / 占位符残留
    grams: dict = {}
    for sent in re.split(r"[。！？；\n]", body):
        for i in range(max(0, len(sent) - 4)):
            g = sent[i:i + 5]
            if len(g) == 5 and not re.search(r"[，、\s]", g):
                grams[g] = grams.get(g, 0) + 1
    rep_hits = {g: n for g, n in grams.items() if n >= 3}
    if rep_hits:
        findings["复读"] = dict(list(rep_hits.items())[:5])
    ph = re.findall(r"\{[^}]{0,20}\}|【待填】|XX|TBD|TODO", body)
    if ph:
        findings["占位符残留"] = ph[:5]
    if s and (s[-1] not in "。！？”』）】" or s.endswith("——")):
        findings["截断"] = s[-40:]

    # 9) 剧透出闸（v3 P1）：locked_reveals 词面；否定语境不计命中
    if locked:
        neg = re.compile(r"(未|没有|不知|并非|不是|无|还没)")
        spoilers = []
        for term in [x.strip() for x in locked if isinstance(x, str) and x.strip()]:
            for sent in re.split(r"[。！？；\n]", body):
                if term in sent and not neg.search(sent):
                    spoilers.append(term)
                    break
        if spoilers:
            findings["剧透出闸"] = spoilers

    # 10) 前 200 字硬门（§2 第 11 步 P0）：window_chars 汉字窗口内须命中短清单
    #     任一词面且可引用原句；仅环境/时间/外貌铺陈判未过。否定语境排除同 §4 口径。
    if opening:
        op = cfg.get("opening", {})
        kws = [w.strip() for w in op.get("keywords", [])
               if isinstance(w, str) and w.strip()]
        win = int(op.get("window_chars", 200))
        buf, used = [], 0
        for ch in body:
            if "\u4e00" <= ch <= "\u9fff":
                used += 1
                if used > win:
                    break
            buf.append(ch)
        head = "".join(buf)
        sents = [x.strip() for x in re.split(r"[。！？；\n]", head) if x.strip()]
        neg_ctx = re.compile(r"未|没有|不知|并非|不是|无|还没")
        hit_sents = [s for s in sents
                     if any(w in s for w in kws) and not neg_ctx.search(s)]
        if kws and not hit_sents:
            findings["前200字铺陈"] = {
                "窗口汉字": min(used, win),
                "命中词面": [],
                "原句": sents[:3],
                "口径": "前 200 汉字内须有冲突 / 反常 / 具体动作任一可引用原句",
            }

    # 11) 复述上一段（L2）：逐段检测前 2 段的 5-gram 与上一段重合率，任一段超阈值即命中
    #     实测：前 200 汉字整体口径会被后续原创段稀释（首段 0.72 / 整体 0.42 漏检）
    if prev:
        def grams5(s: str) -> set:
            return {s[i:i + 5] for i in range(len(s) - 4)
                    if not re.search(r"[，、\s。！？]", s[i:i + 5])}
        pg = grams5(prev)
        threshold = float(cfg["thresholds"].get("repeat_threshold", 0.6))
        for idx, para in enumerate(paragraphs(body)[:2]):
            hg = grams5(para)
            if not hg:
                continue
            ratio = len(hg & pg) / len(hg)
            if ratio > threshold:
                findings["复述上一段"] = {
                    "段落": idx + 1,
                    "重合率": round(ratio, 2),
                    "阈值": threshold,
                    "样例": list(hg & pg)[:5],
                }
                break
    return findings


# ---------------- 模型审计（结构化输出，解析失败不臆断） ----------------
def parse_json_object(s: str) -> dict | None:
    s = s.replace("```json", "").replace("```", "")
    i, j = s.find("{"), s.rfind("}")
    if i < 0 or j <= i:
        return None
    try:
        d = json.loads(s[i:j + 1])
        return d if isinstance(d, dict) and "issues" in d else None
    except Exception:  # noqa: BLE001
        return None


def model_audit(body: str, cfg: dict) -> dict:
    tpl = render_prompt(
        "audit", cfg,
        body=body,
        blacklist="、".join(cfg["blacklist"]),
        period_only_run=cfg["thresholds"]["period_only_run"],
    )
    raw = call_model(cfg["models"]["auditor"], tpl, cfg,
                     system="你是严格审稿编辑，只输出 JSON，不润色、不臆造。", num_predict=900)
    parsed = parse_json_object(raw)
    if parsed is None:
        return {"issues": [], "verdict": "unknown", "needs_human": True, "raw": raw}
    parsed["needs_human"] = False
    parsed["raw"] = raw
    return parsed


LEVEL_MAP = {
    "AI腔": "L1", "通篇句号化": "L1", "自检缺失": "L1",
    "字数超标": "L1", "段落超标": "L1", "占位符残留": "L1",
    "大纲词": "L2", "半截断章": "L2", "复读": "L2", "截断": "L2",
    "前200字铺陈": "L2", "复述上一段": "L2",
    "视角锁": "L3", "剧透出闸": "L3",
    "人物行为": "L3", "已定事实": "L3", "时间线": "L3", "力量体系": "L3",
    "伏笔回收": "L2",
}


def issue_level(t: str) -> str:
    return LEVEL_MAP.get(t, "L2")


def collect_issues(det: dict, audit: dict | None) -> list[dict]:
    issues = [{"type": k, "detail": v, "level": issue_level(k)} for k, v in det.items()]
    if audit:
        for it in audit.get("issues", []):
            t = it.get("type", "未分类")
            if t not in [x["type"] for x in issues]:
                issues.append({"type": t, "detail": it,
                               "level": it.get("level") or issue_level(t)})
    return issues


def evaluate_run_result(final: dict, needs_human: bool) -> dict:
    """run 的最终入账判定：任一残留问题 / 审计未知 / 需人工复核 → 不得入账。

    注意：这里只判机械与结构化结果，不判断文学质量；它是 run_scene 退出语义与
    ledger 写入的唯一依据。v1.0.0 的实现无论是否有残留问题都 return 0 并写 ledger，
    v1.0.1 改为显式 accepted=false，由 CLI 返回退出码 4。
    """
    issues = final.get("问题") or []
    audit = final.get("模型审计")
    audit_ok = audit is None or (
        not audit.get("needs_human") and audit.get("verdict") == "pass"
    )
    return {
        "accepted": (not issues) and (not needs_human) and audit_ok,
        "issues": issues,
        "needs_human": bool(needs_human or (audit is not None and audit.get("needs_human"))),
        "audit_ok": audit_ok,
    }


# ---------------- 工程与门禁 ----------------
def data_home() -> Path:
    """用户数据根：NOVEL_FLOW_HOME 优先，否则当前工作区下的 小说12步/novel_flow。"""
    raw = os.environ.get("NOVEL_FLOW_HOME", "").strip()
    if raw:
        return Path(raw).expanduser().resolve()
    return Path.cwd() / DEFAULT_DATA_REL


def projects_root() -> Path:
    return data_home() / "projects"


def project_dir(name: str) -> Path:
    p = Path(name).expanduser()
    if p.is_absolute():
        return p
    new = projects_root() / p
    if new.exists():
        return new
    # v1.0.0 的本地工程可能还在 <技能>/scripts/projects 或 Claw/novel_flow/projects。
    # 仅为兼容旧工程按名回落；新工程一律写入 data_home()。显式设置 NOVEL_FLOW_HOME 时不回落。
    if not os.environ.get("NOVEL_FLOW_HOME", "").strip():
        legacy = LEGACY_PROJECTS / p
        if legacy.exists():
            return legacy
    return new


def load_state(name: str) -> dict:
    p = project_dir(name) / "state.json"
    if not p.exists():
        raise SystemExit(
            f"工程不存在：{name}（当前数据根：{data_home()}；工程应位于 {projects_root()}）。"
            "请从工程所在工作区运行、先执行 init，或设置 NOVEL_FLOW_HOME。"
        )
    return json.loads(p.read_text(encoding="utf-8"))


def save_state(name: str, state: dict) -> None:
    (project_dir(name) / "state.json").write_text(
        json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def check_gates(state: dict) -> list[str]:
    gates = state.get("gates", {})
    return [k for k in GATE_KEYS if not gates.get(k, False)]


def ledger_chapters(state: dict) -> list[int]:
    out = []
    for x in state.get("ledger", []):
        try:
            out.append(int(x.get("chapter")))
        except (TypeError, ValueError):
            continue
    return sorted(set(out))


def preflight_run(name: str, state: dict, chapter: int,
                  allow_rerun: bool = False, allow_skip: bool = False) -> dict:
    """P2-a：承接硬门 + 连续章号门。返回 block / warn，不替代写作门禁。"""
    block, warn = [], []
    nums = ledger_chapters(state)
    if nums:
        hi = max(nums)
        if chapter > hi + 1 and not allow_skip:
            block.append(f"跳章：已写至第{hi}章，不能直接写第{chapter}章（确需跳章用 --allow-skip）")
        if chapter < hi and not allow_rerun:
            block.append(f"回写旧章：已写至第{hi}章，第{chapter}章需显式 --allow-rerun")
    cur = state.get("current")
    if cur:
        prev = int(cur.get("chapter") or 0)
        if chapter == prev:
            pass
        elif chapter > prev:
            scan = str(cur.get("写后扫描", ""))
            if "未过" in scan:
                block.append(f"承接硬门：第{prev}章写后扫描未过，先改稿再写第{chapter}章")
            if consistency_path(name).exists():
                rec = load_consistency(name).get("chapters", {}).get(str(prev))
                if rec and not rec.get("pass"):
                    block.append(f"承接硬门：第{prev}章一致性核对未过，先补核再写第{chapter}章")
                elif not rec:
                    warn.append(f"第{prev}章尚未登记一致性核对记录（不阻断，建议先补）")
        elif allow_rerun:
            warn.append(f"回写旧章：当前章为第{prev}章，本次显式放行第{chapter}章")
        elif not any("回写旧章" in x for x in block):
            block.append(f"章号倒退：当前章为第{prev}章，不能回到第{chapter}章")
    return {"block": block, "warn": warn}


def reconcile_report(name: str, chapter: int | None = None) -> dict:
    """P2-a：卷末对账。检查章号连续性、逐章扫描/一致性、伏笔逾期。"""
    state = load_state(name)
    nums = ledger_chapters(state)
    if not nums:
        return {"pass": True, "end": chapter or 0, "problems": [], "detail": "尚无已写章节，跳过对账"}
    end = int(chapter or max(nums))
    problems, warn = [], []

    missing = [n for n in range(min(nums), end + 1) if n not in nums]
    if missing:
        problems.append("章号缺口：" + "、".join(str(x) for x in missing))

    bad_scan = [x for x in state.get("ledger", [])
                if int(x.get("chapter", 0)) <= end and int(x.get("问题数", 0)) > 0]
    if bad_scan:
        problems.append("扫描未过章：" + "、".join(str(x.get("chapter")) for x in bad_scan))

    if consistency_path(name).exists():
        cd = load_consistency(name).get("chapters", {})
        bad_cons = [n for n in nums if n <= end and
                    (not cd.get(str(n)) or not cd[str(n)].get("pass"))]
        if bad_cons:
            problems.append("一致性未过/未核章：" + "、".join(str(x) for x in bad_cons))

    fp = project_dir(name) / "审计" / "伏笔台账.json"
    if fp.exists():
        data = json.loads(fp.read_text(encoding="utf-8"))
        items = data.get("items", data) if isinstance(data, dict) else data
        active = [x for x in items if isinstance(x, dict) and x.get("status") == "活"]
        no_plan = [x.get("id", "?") for x in active if not str(x.get("plan", "")).strip()]
        overdue = [x.get("id", "?") for x in active
                   if str(x.get("plan", "")).strip().isdigit() and int(x["plan"]) <= end]
        if no_plan:
            problems.append("活伏笔缺回收计划：" + "、".join(str(x) for x in no_plan))
        if overdue:
            problems.append("伏笔已到/逾期未收：" + "、".join(str(x) for x in overdue))
    else:
        warn.append("未找到 审计/伏笔台账.json，伏笔对账跳过")

    # P1 文档规则脚本化：副线 >20 章未推进（提醒，不阻断）
    sp = project_dir(name) / "审计" / "副线台账.json"
    if sp.exists():
        d = json.loads(sp.read_text(encoding="utf-8"))
        items = d.get("items", d) if isinstance(d, dict) else d
        stale = [x.get("id", "?") for x in items if isinstance(x, dict)
                 and str(x.get("status", "活跃")).strip() != "已废弃"
                 and str(x.get("last_chapter", "")).strip().isdigit()
                 and end - int(x["last_chapter"]) > 20]
        if stale:
            warn.append("副线>20章未推进：" + "、".join(map(str, stale)))
    else:
        warn.append("未找到 审计/副线台账.json，副线追踪跳过")

    # P2 文档规则脚本化：叙事债务连续 3 章无兑现（提醒，不进硬门）
    dp = project_dir(name) / "审计" / "叙事债务.json"
    if dp.exists():
        d = json.loads(dp.read_text(encoding="utf-8"))
        items = d.get("items", d) if isinstance(d, dict) else d
        owed = [x.get("id", "?") for x in items if isinstance(x, dict)
                and str(x.get("status", "未兑现")).strip() == "未兑现"
                and str(x.get("last_payoff_chapter", "")).strip().isdigit()
                and end - int(x["last_payoff_chapter"]) >= 3]
        if owed:
            warn.append("叙事债务≥3章无兑现：" + "、".join(map(str, owed)))
    else:
        warn.append("未找到 审计/叙事债务.json，叙事债务追踪跳过")

    # P3 状态快照：累计 5 万字或卷末提醒；断裂的留痕哈希链属实质问题，阻断
    sd = project_dir(name) / "审计" / "快照"
    snaps = sorted(sd.glob("*.json")) if sd.exists() else []
    if snaps:
        last_chars = 0
        for f in snaps:
            try:
                last_chars = max(last_chars, int(json.loads(f.read_text(encoding="utf-8"))
                                                 .get("累计字数", 0) or 0))
            except Exception:  # noqa: BLE001
                continue
        total = sum(int(x.get("字数", 0) or 0) for x in state.get("ledger", []))
        if total - last_chars >= 50000:
            warn.append(f"距上次状态快照已 {total - last_chars} 字，建议 snapshot --create")
    else:
        warn.append("尚无状态快照，建议卷末或每 5 万字执行 snapshot --create")
    chain = verify_journal_chain(load_journal(name))
    if not chain["pass"]:
        problems.append("创作日志哈希链断裂：" + chain["detail"])
    if chain["legacy"]:
        warn.append(f"{chain['legacy']} 条旧留痕无哈希（legacy，不阻断）")

    return {"pass": not problems, "end": end,
            "problems": problems, "warn": warn,
            "detail": "对账通过" if not problems else "；".join(problems)}


# ---------------- 主流程 ----------------
def build_write_prompt(task: dict, cfg: dict) -> str:
    """P2-b：入闸硬化——资料包进 strict reference，禁剧透只给话题编号，输出后缀固定。"""
    th = cfg["thresholds"]
    style = str(task.get("风格锚点", "") or "").strip()
    style_seg = (f"4. 风格锚点（仅节奏参考，不照抄；作者显式提供时才注入）：{style[:120]}"
                 if style else "")
    locked = task.get("locked_reveals", []) or []
    topics = "、".join(f"T{i + 1}" for i in range(len(locked))) or "无"
    return render_prompt(
        "write", cfg,
        max_chars=th["max_chars"], max_paragraphs=th["max_paragraphs"],
        三件事=task.get("三件事", ""), 人物三栏=task.get("人物三栏", ""),
        上一段200字=task.get("上一段200字", ""),
        风格锚点段=style_seg, 禁剧透话题=topics,
    )


def run_scene(name: str, task: dict, mode: str, cfg: dict,
              opening: bool = False) -> int:
    state = load_state(name)
    missing = check_gates(state)
    if missing:
        print("[门禁未放行] 未勾选：" + "、".join(missing))
        print("请先让作者逐项明确确认，再由作者逐项执行（AI 不得代勾）：")
        for gate_name in missing:
            print(f'  python novel_flow.py set-gates --project {name} --gate "{gate_name}" '
                  "--value true --author-confirmed")
        return 2

    chapter, scene = int(task["chapter"]), int(task["scene"])
    locked = task.get("locked_reveals", []) or []
    evidence = task.get("证据引用", "")
    if isinstance(evidence, list):
        evidence = "；".join(
            f"{x.get('claim', '')} ← {x.get('source', '')}" if isinstance(x, dict) else str(x)
            for x in evidence)
    evidence = str(evidence or "").strip()
    if not evidence:
        print("[提醒] 任务卡未提供「证据引用」：本章 Canon / Inferred 变更须附章节号 + 原文引用，"
              "否则按 §8 降为 Pending，不得作为下一章写手资料。", flush=True)
    th = cfg["thresholds"]
    use_audit = (cfg["workflow"]["pinnacle_mode_uses_model_audit"] if mode == "pinnacle"
                 else cfg["workflow"]["daily_mode_uses_model_audit"])
    max_rounds = cfg["workflow"]["max_revision_rounds"]
    t0 = time.time()

    write_tpl = build_write_prompt(task, cfg)

    raw = call_model(cfg["models"]["writer"], write_tpl, cfg,
                     system="你是长篇小说写手，只写一个场景，严格遵守字数、段落和自检要求。")
    body, tail = split_body_selfcheck(raw)
    rounds = []

    for r in range(max_rounds + 1):
        det = deterministic_scan(body, tail, cfg, locked=locked, opening=opening,
                                 prev=task.get("上一段200字", ""))
        audit = model_audit(body, cfg) if use_audit else None
        issues = collect_issues(det, audit)
        rounds.append({
            "round": r,
            "字数": cn_chars(body),
            "段落数": len(paragraphs(body)),
            "确定性扫描": det,
            "模型审计": audit,
            "问题": issues,
            "body": body,
        })
        print(f"  第{r}轮：{len(issues)}个问题 | {cn_chars(body)}字 | "
              f"{len(paragraphs(body))}段", flush=True)
        if not issues or r == max_rounds:
            break
        issue_text = "\n".join(
            f"- [{x.get('level', 'L2')}] {x['type']}: {json.dumps(x['detail'], ensure_ascii=False)}"
            for x in issues)
        revise_tpl = render_prompt(
            "revise", cfg, body=body, issues=issue_text,
            max_chars=th["max_chars"], max_paragraphs=th["max_paragraphs"],
            blacklist="、".join(cfg["blacklist"]),
        )
        raw = call_model(cfg["models"]["reviser"], revise_tpl, cfg,
                         system="你是修订员，只做删和改动作，不新增剧情。")
        body, tail = split_body_selfcheck(raw)

    final = rounds[-1]
    elapsed = round(time.time() - t0, 1)
    fname = f"第{chapter:03d}章_场景{scene:02d}"
    proj = project_dir(name)
    record_needs_human = any(x.get("needs_human") for x in rounds if x.get("模型审计"))
    record = {
        "project": name, "mode": mode, "chapter": chapter, "scene": scene,
        "task": task, "models": {"writer": cfg["models"]["writer"],
                                  "auditor": cfg["models"]["auditor"] if use_audit else None,
                                  "reviser": cfg["models"]["reviser"]},
        "rounds": rounds, "elapsed_sec": elapsed,
        "needs_human": record_needs_human,
    }
    gate_result = evaluate_run_result(final, record_needs_human)
    accepted = gate_result["accepted"]
    (proj / "审计").mkdir(parents=True, exist_ok=True)
    draft_rel = None
    if accepted:
        (proj / "正文").mkdir(exist_ok=True)
        (proj / "台账").mkdir(exist_ok=True)
        (proj / "正文" / f"{fname}.md").write_text(body + "\n", encoding="utf-8")
        (proj / "审计" / f"{fname}_自检块.txt").write_text(tail + "\n", encoding="utf-8")
    else:
        # 未过稿保存审计副本，不覆盖正式正文，也不进入已入账 ledger。
        draft_rel = f"审计/未过稿_{fname}.md"
        (proj / draft_rel).write_text(body + "\n", encoding="utf-8")
        (proj / "审计" / f"未过稿_{fname}_自检块.txt").write_text(
            tail + "\n", encoding="utf-8")
    record["accepted"] = accepted
    record["draft"] = draft_rel
    (proj / "审计" / f"{fname}.json").write_text(
        json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")

    final_issues = final["问题"]
    state["current"] = {
        "chapter": chapter, "scene": scene,
        "作者真相": task.get("作者真相", ""), "读者已知": task.get("读者已知", ""),
        "活跃伏笔": task.get("活跃伏笔", []),
        "下一章承诺": task.get("下一章承诺", ""),
        "证据引用": evidence or "未提供（warning：按 Pending 处理）",
        "字数": final["字数"],
        "写后扫描": "通过" if accepted else (
            "未过：" + "、".join(x["type"] for x in final_issues)
            if final_issues else "未过：模型审计未能确认通过"),
        "已入账": accepted,
        "审计结论": (final["模型审计"] or {}).get("verdict", "未启用"),
        "修订轮次": final["round"], "耗时秒": elapsed,
    }
    if accepted:
        state.setdefault("ledger", []).append({
            "time": time.strftime("%Y-%m-%d %H:%M:%S"),
            "chapter": chapter, "scene": scene, "mode": mode,
            "字数": final["字数"], "问题数": len(final_issues),
            "修订轮次": final["round"], "耗时秒": elapsed,
        })
    save_state(name, state)

    (proj / "台账").mkdir(exist_ok=True)
    cur = state["current"]
    card = (f"# 状态卡 · 第{chapter:03d}章 场景{scene:02d}\n\n"
            f"- 作者真相：{cur['作者真相']}\n- 读者已知：{cur['读者已知']}\n"
            f"- 活跃伏笔：{cur['活跃伏笔']}（上限{th['max_active_foreshadow']}）\n"
            f"- 下一章承诺：{cur['下一章承诺']}\n"
            f"- 证据引用：{cur['证据引用']}\n- 写后扫描：{cur['写后扫描']}\n"
            f"- 审计结论：{cur['审计结论']}\n- 已入账：{'是' if accepted else '否（仅未过稿草稿）'}\n"
            f"- 字数：{cur['字数']} / 修订轮次：{cur['修订轮次']}\n")
    (proj / "台账" / "状态卡.md").write_text(card, encoding="utf-8")

    if accepted:
        print(f"\n完成并入账：{fname}.md | {final['字数']}字 | 剩余问题 0 个 | "
              f"{elapsed}s | 模式={mode}")
        return 0
    print(f"\n未通过，未入账（退出码 4）：{fname} | {final['字数']}字 | "
          f"剩余问题 {len(final_issues)} 个 | {elapsed}s | 模式={mode}")
    if final_issues:
        print("未过项：" + "、".join(x["type"] for x in final_issues))
        print("已达最大修订轮次，请人工介入（审计记录含逐轮原文）。")
    if record["needs_human"] or not gate_result["audit_ok"]:
        print("注意：模型审计无法确认通过或输出无法解析，已标记人工复核。")
    print(f"未过稿与自检块已保存到 审计/未过稿_{fname}.md；正式正文与 ledger 未更新。")
    return 4


def degradation_selftest_checks(cfg: dict):
    """v4 自检：退化三类 + 剧透出闸正例/否定语境反例。"""
    rep_text = "他握紧刀柄。他握紧刀柄。他握紧刀柄。他握紧刀柄。"
    d1 = deterministic_scan(rep_text, "", cfg)
    d2 = deterministic_scan("他推开庙门，看见【待填】的铜钱。", "", cfg)
    d3 = deterministic_scan(SELFTEST_SICK, "", cfg)
    d4 = deterministic_scan("门后的真相是掌门早已背叛。", "", cfg,
                            locked=["掌门早已背叛"])
    d5 = deterministic_scan("他并不知道掌门早已背叛这件事。", "", cfg,
                            locked=["掌门早已背叛"])
    prev = "沈砚把住院单拍在护士站台面上，指尖压着纸角没松。走廊尽头的日光灯管闪了两下，值班室的门开着一条缝。"
    d6 = deterministic_scan(
        "沈砚把住院单拍在护士站台面上，指尖压着纸角没松。走廊尽头的日光灯管闪了两下，值班室的门开着一条缝。他往前挪了半步。",
        "", cfg, prev=prev)
    d7 = deterministic_scan(
        "陈姐抬头看了他一眼，转身去翻抽屉。她抽出一张旧纸，压在台面上。", "", cfg, prev=prev)
    d8 = deterministic_scan("陈姐说：「你爸的旧伤，不是你该知道的。」", "", cfg)
    d9 = deterministic_scan("这不是普通的铜钱，而是他母亲留下的护身符。", "", cfg)
    d10 = deterministic_scan(
        "他推开门，走廊里空无一人。\n\n" + prev, "", cfg, prev=prev)
    return [
        ("复读检出", "复读" in d1),
        ("占位符残留检出", "占位符残留" in d2),
        ("截断检出", "截断" in d3),
        ("剧透出闸检出", "剧透出闸" in d4),
        ("剧透否定语境排除", "剧透出闸" not in d5),
        ("复述上一段检出", "复述上一段" in d6),
        ("不复述不误报", "复述上一段" not in d7),
        ("对白自然否定不误报", "AI腔" not in d8),
        ("对仗式AI腔仍检出", "AI腔" in d9),
        ("第二段复述也检出", "复述上一段" in d10),
    ]


# ---------------- 自检用例（验证盲区修复真实生效） ----------------
SELFTEST_SICK = """雨夜的破庙里，阿砚看见一具尸体。他站住了。他不敢动。他屏住呼吸。他看着那枚铜钱。这不是普通的铜钱，而是他母亲留下的护身符。

命运的齿轮开始转动。他仿佛听见了什么。似乎是风声。才刚刚开始，一切才刚刚开始。

【本章目标】阿砚发现尸体。【出场人物】阿砚。【伏笔F01】铜钱。

他伸出手，触摸那枚铜钱，冰凉的触感让他想起母亲临终前的话——她说这枚钱能保平安，却在死后成了凶物。他知道庙外埋着一具更大的尸体，但读者现在还不知道。

他刚要开口说些什么，却——"""


def selftest(cfg: dict) -> int:
    det = deterministic_scan(SELFTEST_SICK, "", cfg)
    expected = ["AI腔", "大纲词", "半截断章", "通篇句号化", "视角锁"]
    print("确定性扫描器自检（植入5类病灶，含实测盲区「通篇句号化」）")
    ok = True
    for k in expected:
        hit = k in det
        print(f"  [{'PASS' if hit else 'FAIL'}] {k}" + (f" -> {json.dumps(det[k], ensure_ascii=False)[:90]}" if hit else ""))
        ok &= hit
    print(f"  [{'PASS' if '自检缺失' in det else 'FAIL'}] 自检缺失（本次故意不提供自检块）")
    ok &= "自检缺失" in det
    print("自检" + ("通过：5类病灶全部检出，盲区已修复。" if ok else "未通过。"))
    # P2：一致性判定自检（与工作台 JS 同口径）
    cases = [
        ("六项全勾 + 无级联", CONSISTENCY_ITEMS, "", False, True),
        ("缺三项", CONSISTENCY_ITEMS[:2], "", False, False),
        ("级联清单未标记处理", CONSISTENCY_ITEMS, "第80章需回补", False, False),
        ("级联清单已处理", CONSISTENCY_ITEMS, "第80章需回补", True, True),
    ]
    cok = True
    print("一致性判定自检（4 组）")
    for name, checked, cascade, done, expect in cases:
        got = evaluate_consistency(checked, cascade, done)["pass"]
        hit = got == expect
        cok &= hit
        print(f"  [{'PASS' if hit else 'FAIL'}] {name}")
    print("一致性判定" + ("通过：4/4。" if cok else "未通过。"))
    # P1-b：证据引用判定 2 组
    ev_cases = [
        ("有章节号 + 原文引用", [{"claim": "铜钱是凶物", "source": "第81章「他把铜钱按进泥里」"}], True),
        ("缺原文引用", [{"claim": "铜钱是凶物", "source": ""}], False),
    ]
    print("证据引用判定自检（8 组）")
    for name, items, expect in ev_cases:
        hit = evaluate_evidence(items)["pass"] == expect
        cok &= hit
        print(f"  [{'PASS' if hit else 'FAIL'}] {name}")
    body_ev = "沈砚推开值班室的门。陈姐抬头看他。"
    q_hit = verify_quote_in_body(body_ev, "陈姐抬头")
    q_miss = verify_quote_in_body(body_ev, "陈姐笑了")
    ev_item = [{"claim": "陈姐在值班室", "source": "第3章「陈姐抬头看他」",
                "quote": "陈姐抬头", "offset": 11, "file": "第003章_场景01.md",
                "chapter_sha256": "OLD", "verified": True}]
    ev_cases2 = [
        ("引文逐字命中并返回 offset", q_hit["verified"] and q_hit["offset"] >= 0),
        ("引文未命中判失败", not q_miss["verified"]),
        ("正文变更旧证据失效",
         not evaluate_evidence(ev_item, chapter_sha="NEW")["pass"]),
        ("旧口径条目向后兼容",
         evaluate_evidence([{"claim": "A", "source": "第1章「甲」", "verified": "legacy"}],
                           chapter_sha="NEW")["pass"]),
        ("严格模式缺逐字段拦截",
         not evaluate_evidence([{"claim": "A", "source": "第1章「甲」"}],
                               chapter_sha="NEW", strict=True)["pass"]),
        ("已核验未命中证据拦截",
         not evaluate_evidence([{"claim": "A", "source": "第1章「甲」", "verified": False}],
                               chapter_sha="NEW")["pass"]),
    ]
    for name, hit in ev_cases2:
        cok &= hit
        print(f"  [{'PASS' if hit else 'FAIL'}] {name}")
    # P2：创作日志齐备性 2 组（只判有无，不判真伪）
    j_cases = [
        ("四项齐备", {"date": "2026-12-06", "stages": ["草稿"],
                  "changes": "改了结尾动作", "decisions": "赛道"}, True),
        ("缺作者拍板项", {"date": "2026-12-06", "stages": ["草稿"],
                    "changes": "改了结尾动作", "decisions": ""}, False),
    ]
    print("创作日志齐备性自检（2 组）")
    for name, entry, expect in j_cases:
        hit = evaluate_journal(entry)["pass"] == expect
        cok &= hit
        print(f"  [{'PASS' if hit else 'FAIL'}] {name}")
    # P0：前 200 字硬门 2 组（词面命中不判未过 / 纯环境铺陈判未过）
    op_cases = [
        ("开篇命中动作词面", "他推开庙门，一把抓住门框。", False),
        ("开篇纯环境铺陈", "山间的雾很薄，天色尚早，石板路上有露水。", True),
    ]
    print("前200字硬门自检（2 组）")
    for name, text, expect in op_cases:
        hit = ("前200字铺陈" in deterministic_scan(text, "", cfg, opening=True)) == expect
        cok &= hit
        print(f"  [{'PASS' if hit else 'FAIL'}] {name}")
    # P1：扫榜条数齐备性 2 组
    scout_good = {"books": 20,
                  "common": [{"text": "共性", "book": "A", "quote": "原句"}] * 3,
                  "outdated": [{"text": "过时", "book": "B", "quote": "原句"}] * 2}
    scout_bad = {"books": 12,
                 "common": [{"text": "共性", "book": "A", "quote": ""}] * 2,
                 "outdated": []}
    s_cases = [("拆书20+共性3+过时2齐备", scout_good, True),
               ("拆书不足且缺原句", scout_bad, False)]
    print("扫榜条数自检（2 组）")
    for name, rec, expect in s_cases:
        hit = evaluate_scout(rec)["pass"] == expect
        cok &= hit
        print(f"  [{'PASS' if hit else 'FAIL'}] {name}")
    # P2-a：承接硬门 / 连续章号门 3 组
    gate_cases = [
        ("正常续写", {"ledger": [{"chapter": 80}]}, 81, True),
        ("跳章拦截", {"ledger": [{"chapter": 80}]}, 82, False),
        ("承接硬门：上章扫描未过",
         {"ledger": [{"chapter": 80}], "current": {"chapter": 80, "写后扫描": "未过：AI腔"}},
         81, False),
    ]
    print("承接/章号门自检（3 组）")
    for name, st, ch, expect in gate_cases:
        got = not preflight_run("__selftest__", st, ch)["block"]
        hit = got == expect
        cok &= hit
        print(f"  [{'PASS' if hit else 'FAIL'}] {name}")
    # P0-B：needs_input 硬停 4 组
    task_ok = {"三件事": "1) 沈砚停下；2) 陈姐拦住；3) 他改问线索",
               "人物三栏": "沈砚——想要：病历；怕：被认出；瞒：旧识。陈姐——想要：守规；怕：追责；瞒：认得他",
               "上一段200字": "沈砚把住院单拍在台面上。"}
    task_no_3 = dict(task_ok, 三件事="")
    task_no_prev = dict(task_ok, 上一段200字="")
    ni_cases = [
        ("资料齐备放行", evaluate_task_completeness(task_ok)["needs_input"], False),
        ("缺三件事硬停", evaluate_task_completeness(task_no_3)["needs_input"], True),
        ("缺上一段硬停", evaluate_task_completeness(task_no_prev)["needs_input"], True),
        ("开篇章豁免上一段",
         evaluate_task_completeness(dict(task_no_prev, 开篇=True))["needs_input"], False),
    ]
    print("needs_input 硬停自检（4 组）")
    for name, got, expect in ni_cases:
        hit = got == expect
        cok &= hit
        print(f"  [{'PASS' if hit else 'FAIL'}] {name}")
    # P1–P3：连续性 5 组 / 原创性 3 组 / 级联 2 组 / 结构指纹 4 组 / 日志哈希链 3 组
    cont_task = {"出场人物": ["沈砚", "陈姐"], "视角人物": "沈砚",
                 "时间": "夜里", "地点": "值班室"}
    cont_body = "夜里值班室里，沈砚看见陈姐翻抽屉。"
    cont_types = lambda t, b, r=None: [x["type"] for x in
                                      evaluate_continuity(t, b, r)["problems"]]
    p1p3_cases = [
        ("连续性齐备放行", evaluate_continuity(cont_task, cont_body)["pass"], True),
        ("在场人物缺席检出",
         "在场人物缺席" in cont_types(cont_task, "夜里值班室里，沈砚看见抽屉。"), True),
        ("死亡角色再现检出",
         "死亡角色再现" in cont_types(cont_task, cont_body,
                                   {"items": [{"name": "陈姐", "status": "死亡"}]}), True),
        ("视角越界检出",
         "视角越界" in cont_types(cont_task, "夜里值班室里，沈砚看见陈姐心想不对。"), True),
        ("角色提前知情检出",
         "角色提前知情" in cont_types({"locked_reveals": ["旧照片是母亲"]},
                                   "他看见旧照片是母亲。"), True),
        ("连续12字原句检出",
         "连续12字原句" in [x["type"] for x in evaluate_originality(
             "看见陈姐正在翻抽屉里的旧纸",
             "他推开值班室的门看见陈姐正在翻抽屉里的旧纸")["problems"]], True),
        ("原创文本不误报", evaluate_originality("沈砚把住院单拍在台面上。",
                                          "他推开值班室的门看见陈姐")["pass"], True),
        ("参考专名硬门检出",
         "参考专名残留" in [x["type"] for x in evaluate_originality(
             cont_body, "", ["陈姐"])["problems"]], True),
        ("大纲 minor 改动不阻断",
         evaluate_cascade("他推开庙门看见一枚铜钱。",
                          "他推开庙门，看见一枚铜钱。", {})["pass"], True),
        ("大纲 major 改动 + 正文失配",
         (lambda r: (not r["pass"]) and bool(r["changes"][0]["stale_files"]))(
             evaluate_cascade("他推开庙门看见一枚铜钱。",
                              "她走进病房，拿起一张旧纸。",
                              {"第001章_场景01.md": "他推开庙门看见一枚铜钱。"})), True),
        ("节拍器句组检出",
         "节拍器句组" in [x["type"] for x in ai_structure_fingerprint(
             "一二三四五六七八九十。" * 6, cfg)["flags"]], True),
        ("叙述者说教检出",
         "叙述者说教" in [x["type"] for x in ai_structure_fingerprint(
             "他推开门。其实人生就是一场修行。", cfg)["flags"]], True),
        ("三脚架结局检出",
         "三脚架结局" in [x["type"] for x in ai_structure_fingerprint(
             "他合上门。\n\n最后他选择了接纳，于是成长了。", cfg)["flags"]], True),
        ("自然文本结构不误报",
         ai_structure_fingerprint("陈姐抬头看了他一眼，转身去翻抽屉。"
                                  "她抽出一张旧纸，压在台面上。", cfg)["pass"], True),
    ]
    e1 = {"chapter": 1, "changes": "A"}
    e2 = {"chapter": 2, "changes": "B"}
    h1 = entry_hash("GENESIS", e1)
    e1.update(prev_hash="GENESIS", hash=h1)
    h2 = entry_hash(h1, e2)
    e2.update(prev_hash=h1, hash=h2)
    p1p3_cases += [
        ("日志哈希链完整", verify_journal_chain({"entries": [e1, e2]})["pass"], True),
        ("日志篡改检出", not verify_journal_chain(
            {"entries": [e1, dict(e2, changes="篡改")]})["pass"], True),
        ("旧条目 legacy 不阻断",
         (lambda r: r["pass"] and r["legacy"] == 1)(
             verify_journal_chain({"entries": [{"chapter": 3, "changes": "旧"}, e1]})), True),
    ]
    print("P1–P3 采纳项自检（17 组）")
    for name, got, expect in p1p3_cases:
        hit = got == expect
        cok &= hit
        print(f"  [{'PASS' if hit else 'FAIL'}] {name}")
    # v4：退化检测 3 类 + 剧透出闸 2 组
    print("退化与剧透自检（10 组）")
    for name, hit in degradation_selftest_checks(cfg):
        print(f"  [{'PASS' if hit else 'FAIL'}] {name}")
        cok &= hit
    return 0 if (ok and cok) else 1


# ---------------- CLI ----------------
def cmd_init(a, cfg):
    proj = project_dir(a.project)
    if proj.exists() and any(proj.iterdir()):
        raise SystemExit(f"工程已存在且非空：{proj}")
    for d in ["正文", "审计", "台账", "tasks"]:
        (proj / d).mkdir(parents=True, exist_ok=True)
    state = {
        "project": a.project, "title": a.title or a.project,
        "created": time.strftime("%Y-%m-%d %H:%M:%S"),
        "gates": {k: False for k in GATE_KEYS},
        "current": None, "ledger": [],
    }
    save_state(a.project, state)
    sample = {
        "chapter": 81, "scene": 1,
        "三件事": "1) ...；2) ...；3) ...",
        "人物三栏": "姓名——想要：...；怕：...；瞒：...",
        "上一段200字": "粘贴上一段原文，不要改写。",
        "作者真相": "只有作者知道的隐藏事实。",
        "读者已知": "到目前为止读者已经知道的信息。",
        "活跃伏笔": [], "下一章承诺": "本章必须兑现或推进的承诺。",
        "证据引用": "状态条目 ← 第N章「原文引用」",
        "风格锚点": "",
        "locked_reveals": [],
    }
    (proj / "tasks" / "task_example.json").write_text(
        json.dumps(sample, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"工程已创建：{proj}")
    print(f"数据根：{data_home()}（可用环境变量 NOVEL_FLOW_HOME 自定义）")
    print("下一步：运行 doctor 预检；编辑 tasks/task_example.json；")
    print("作者逐项明确确认后，逐项执行 set-gates --gate <门禁名> --value true --author-confirmed；再 run。")


def cmd_set_gates(a, cfg):
    st = load_state(a.project)
    value = a.value.lower() in ("true", "1", "yes", "on")
    if a.gate not in GATE_KEYS:
        raise SystemExit("必须用 --gate 逐项指定作者门禁；可选门禁：" + "、".join(GATE_KEYS))
    if value and not a.author_confirmed:
        raise SystemExit(
            "作者独占门禁：未收到作者本人的明确确认，拒绝把「" + a.gate + "」设为 true。\n"
            "请先让作者在对话中明确回答“确认/同意”；确认后由作者逐项执行：\n"
            f'  python novel_flow.py set-gates --project {a.project} --gate "{a.gate}" '
            "--value true --author-confirmed\n"
            "AI 不得替作者确认，也不得用一次调用勾选全部三项。"
        )
    st["gates"][a.gate] = value
    st.setdefault("gate_audit", []).append({
        "time": time.strftime("%Y-%m-%d %H:%M:%S"),
        "gate": a.gate, "value": value,
        "author_confirmed": bool(a.author_confirmed),
    })
    save_state(a.project, st)
    print("门禁状态：" + json.dumps(st["gates"], ensure_ascii=False))


def cmd_status(a, cfg):
    st = load_state(a.project)
    print(f"工程：{st['project']} | {st['title']}")
    print("门禁：" + json.dumps(st.get("gates", {}), ensure_ascii=False))
    cur = st.get("current")
    print("当前：" + (json.dumps(cur, ensure_ascii=False, indent=2) if cur else "尚未生成正文"))
    if cur and not str(cur.get("证据引用", "")).strip():
        print("[提醒] 当前状态卡未登记「证据引用」：本章 Canon / Inferred 变更按 Pending 处理。")
    print(f"累计场景：{len(st.get('ledger', []))}")
    if consistency_path(a.project).exists():
        cd = load_consistency(a.project)
        bad = [k for k, v in cd.get("chapters", {}).items() if not v.get("pass")]
        print("一致性核对未过章：" + ("、".join(bad) if bad else "无"))
    if evidence_path(a.project).exists():
        ed = load_evidence(a.project)
        bad = [k for k, v in ed.get("chapters", {}).items()
               if not evaluate_evidence(v.get("items", []))["pass"]]
        print("证据引用缺失章（按 Pending 处理）：" + ("、".join(bad) if bad else "无"))


def ollama_tags_url(api_url: str) -> str:
    """从生成接口推导只读的 /api/tags 地址，供 doctor 探测，不发写作请求。"""
    parts = urllib.parse.urlsplit(api_url)
    path = parts.path
    marker = "/api/generate"
    base = path[:-len(marker)] if path.endswith(marker) else path.rstrip("/")
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, base + "/api/tags", "", ""))


def _normal_model_name(name: str) -> str:
    return str(name)[:-7] if str(name).endswith(":latest") else str(name)


def probe_ollama(cfg: dict, timeout: float = 2.0) -> dict:
    """只读探测本机 Ollama 与所配模型是否就绪；任何失败都转成报告，不抛异常。"""
    api = str(cfg.get("ollama_api", ""))
    tags_url = ollama_tags_url(api)
    wanted = {k: str(v) for k, v in cfg.get("models", {}).items()
              if k in ("writer", "auditor", "reviser")}
    result = {
        "reachable": False, "tags_url": tags_url, "available": [],
        "required": wanted, "missing": sorted(set(wanted.values())),
        "run_daily_ready": False, "run_pinnacle_ready": False, "audit_ready": False,
    }
    try:
        req = urllib.request.Request(tags_url, headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
        data = json.loads(raw)
        names = sorted({str(m.get("name") or m.get("model") or "")
                        for m in data.get("models", []) if isinstance(m, dict)} - {""})
        available_norm = {_normal_model_name(x) for x in names}
        missing = sorted({v for v in wanted.values()
                          if _normal_model_name(v) not in available_norm})
        daily = all(_normal_model_name(wanted.get(k, "")) in available_norm
                    for k in ("writer", "reviser"))
        auditor_ok = _normal_model_name(wanted.get("auditor", "")) in available_norm
        result.update({
            "reachable": True, "available": names, "missing": missing,
            "run_daily_ready": daily, "run_pinnacle_ready": daily and auditor_ok,
            "audit_ready": auditor_ok,
        })
    except Exception as e:  # noqa: BLE001 —— 预检必须返回可读报告
        result["error"] = f"{type(e).__name__}: {e}"
    return result


def _writable_probe(directory: Path) -> tuple[bool, str]:
    try:
        directory.mkdir(parents=True, exist_ok=True)
        probe = directory / f".write_probe_{os.getpid()}"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        return True, "可写"
    except OSError as e:
        return False, str(e)


def cmd_doctor(a, cfg):
    """环境预检。退出码：0=机械条件通过（加 --require-model 时还要求模型齐）；1=有失败项。"""
    py_ok = sys.version_info >= (3, 9)
    try:
        writable, write_detail = _writable_probe(projects_root())
    except Exception as e:  # noqa: BLE001
        writable, write_detail = False, str(e)
    prompt_files = [ROOT / rel for rel in cfg.get("prompt_files", {}).values()]
    prompts_missing = [str(p) for p in prompt_files if not p.is_file()]
    legacy = LEGACY_PROJECTS if (
        not os.environ.get("NOVEL_FLOW_HOME", "").strip() and LEGACY_PROJECTS.exists()
    ) else None
    legacy_names = sorted(p.name for p in legacy.iterdir() if p.is_dir()) if legacy else []
    core_ok = py_ok and writable and not prompts_missing and CONFIG_PATH.is_file()
    report = {
        "python": {"ok": py_ok, "version": sys.version.split()[0], "required": ">=3.9"},
        "config": str(CONFIG_PATH), "prompts_missing": prompts_missing,
        "data_home": str(data_home()),
        "data_home_source": "NOVEL_FLOW_HOME"
        if os.environ.get("NOVEL_FLOW_HOME", "").strip() else "cwd/小说12步/novel_flow",
        "projects_root": str(projects_root()),
        "writable": writable, "write_detail": write_detail,
        "legacy_projects_dir": str(legacy) if legacy else None,
        "legacy_projects": legacy_names,
        "core_ok": core_ok,
        "model_commands": ["run", "audit"],
    }
    model_ready = False
    if a.no_ollama:
        report["ollama"] = {"skipped": True}
    else:
        report["ollama"] = probe_ollama(cfg)
        model_ready = bool(report["ollama"].get("run_daily_ready")
                           and report["ollama"].get("run_pinnacle_ready")
                           and report["ollama"].get("audit_ready"))
    report["model_ready_all_configured"] = model_ready
    ok = core_ok and (not a.require_model or (not a.no_ollama and model_ready))
    if a.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if ok else 1

    print("novel-12step doctor · 环境预检")
    print(f"[{'OK' if py_ok else 'FAIL'}] Python {sys.version.split()[0]}（要求 >=3.9）")
    print(f"[{'OK' if not prompts_missing else 'FAIL'}] 配置文件与提示词"
          + (f"（缺：{'、'.join(prompts_missing)}）" if prompts_missing else ""))
    print(f"[{'OK' if writable else 'FAIL'}] 数据根：{data_home()}"
          f"（来源：{report['data_home_source']}）")
    print(f"       工程目录：{projects_root()} · {write_detail}")
    if legacy_names:
        print(f"[提示] 发现旧版数据目录 {legacy}（{len(legacy_names)} 个工程："
              f"{'、'.join(legacy_names)}）。按名仍可兼容读取；新工程写入上方数据根。"
              "可用 NOVEL_FLOW_HOME 指定旧数据根，或自行迁移 projects。")
    print("模型依赖：仅 run 与 audit 需要本地 Ollama；其余命令不调用写作模型。")
    if a.no_ollama:
        print("[SKIP] 已跳过 Ollama 探测。")
    else:
        o = report["ollama"]
        if o.get("reachable"):
            print(f"[OK] Ollama 可达：{o['tags_url']}")
            for role in ("writer", "auditor", "reviser"):
                m = o["required"].get(role, "")
                print(f"       {role}: {m} -> {'就绪' if m not in o['missing'] else '缺失'}")
            print(f"       run --mode daily: {'就绪' if o['run_daily_ready'] else '未就绪'}；"
                  f"pinnacle: {'就绪' if o['run_pinnacle_ready'] else '未就绪'}；"
                  f"audit: {'就绪' if o['audit_ready'] else '未就绪'}")
        else:
            print(f"[WARN] Ollama 不可达（{o['tags_url']}）：{o.get('error', '')}")
            print("       run / audit 暂不可用；init、compile 及其余机械门仍可用。")
    print("结论：" + ("机械条件就绪" if core_ok else "机械条件存在失败项，请先修复")
          + ("；模型全部就绪。" if model_ready else "；模型未全部就绪（不阻断机械命令）。"))
    if a.require_model and not model_ready:
        print("[FAIL] 已加 --require-model，但模型未全部就绪。")
    return 0 if ok else 1


def read_task(a) -> dict:
    if a.task_json:
        return json.loads(a.task_json)
    if not a.task:
        raise SystemExit("请提供 --task <文件> 或 --task-json '<JSON>'")
    p = Path(a.task)
    if not p.is_absolute():
        p = project_dir(a.project) / "tasks" / a.task
    return json.loads(p.read_text(encoding="utf-8"))


def cmd_compile(a, cfg):
    """P2-b：输出编译后的入闸提示词；P0-A：缺资料输出 needs_input，不代编。"""
    task = read_task(a)
    chk = evaluate_task_completeness(task)
    if chk["needs_input"]:
        print(json.dumps({"status": "needs_input", "missing": chk["missing"],
                          "detail": chk["detail"],
                          "note": "按铁律 1，资料由作者补齐；脚本不替模型编造上一章事件"},
                         ensure_ascii=False, indent=2))
        return 2
    for w in chk["waived"]:
        print("[提醒] 开篇章豁免：" + w)
    for w in chk["warn"]:
        print("[提醒] 人物三栏缺「" + w + "」栏，建议补齐后再写")
    print(build_write_prompt(task, cfg))
    return 0


def cmd_run(a, cfg):
    task = read_task(a)
    chk = evaluate_task_completeness(task)
    if chk["needs_input"]:
        print(json.dumps({"status": "needs_input", "missing": chk["missing"],
                          "detail": chk["detail"],
                          "note": "未调用模型；请补全任务卡或先执行 compile 检查"},
                         ensure_ascii=False, indent=2))
        return 2
    for k in ["chapter", "scene"]:
        if k not in task:
            raise SystemExit(f"任务卡缺少字段：{k}")
    st = load_state(a.project)
    gate = preflight_run(a.project, st, int(task["chapter"]),
                         allow_rerun=a.allow_rerun, allow_skip=a.allow_skip)
    for w in gate["warn"]:
        print("[提醒] " + w)
    if gate["block"]:
        print("[承接/章号门拦截]")
        for x in gate["block"]:
            print("  - " + x)
        return 3
    return run_scene(a.project, task, a.mode, cfg,
                     opening=bool(a.opening or task.get("开篇")))


def cmd_audit(a, cfg):
    p = Path(a.file)
    if not p.is_absolute():
        p = project_dir(a.project) / "正文" / a.file
    body, tail = split_body_selfcheck(p.read_text(encoding="utf-8"))
    proj = project_dir(a.project)
    sc_file = proj / "审计" / f"{p.stem}_自检块.txt"
    if not tail and sc_file.exists():
        tail = sc_file.read_text(encoding="utf-8").strip()
    prev = ""
    rec_file = proj / "审计" / f"{p.stem}.json"
    if rec_file.exists():
        try:
            prev = json.loads(rec_file.read_text(encoding="utf-8")).get("task", {}).get("上一段200字", "")
        except Exception:  # noqa: BLE001
            prev = ""
    locked = [x.strip() for x in (a.locked or "").split(",") if x.strip()]
    det = deterministic_scan(body, tail, cfg, locked=locked, opening=a.opening, prev=prev)
    audit = model_audit(body, cfg)
    print(json.dumps({"确定性扫描": det, "模型审计": audit}, ensure_ascii=False, indent=2))
    return 0


def cmd_consistency(a, cfg):
    """人工勾核结果落盘 + 门禁检查。脚本不代替人判断事实，只判定齐备性。"""
    data = load_consistency(a.project)
    ch = str(a.chapter)
    chapters = data.setdefault("chapters", {})

    if a.show:
        print(json.dumps(chapters.get(ch, {"status": "尚未核对", "chapter": a.chapter}),
                         ensure_ascii=False, indent=2))
        return 0
    if a.require:
        rec = chapters.get(ch)
        if not rec or not rec.get("pass"):
            detail = (rec or {}).get("detail", "尚未核对")
            print(f"[拦截] 第{ch}章一致性核对未通过：{detail}")
            return 1
        print(f"[放行] 第{ch}章一致性核对通过")
        return 0

    checked = [x.strip() for x in (a.check or "").split(",") if x.strip()]
    unknown = [x for x in checked if x not in CONSISTENCY_ITEMS]
    if unknown:
        raise SystemExit("未知核对项：" + "、".join(unknown) +
                         "（可选：" + "、".join(CONSISTENCY_ITEMS) + "）")
    cascade = ""
    if a.cascade_file:
        cp = Path(a.cascade_file)
        if not cp.is_absolute():
            cp = project_dir(a.project) / "审计" / a.cascade_file
        if not cp.exists():
            raise SystemExit(f"级联清单文件不存在：{cp}")
        cascade = cp.read_text(encoding="utf-8").strip()
    elif a.cascade:
        cascade = a.cascade.strip()
    verdict = evaluate_consistency(checked, cascade, a.cascade_done)
    rec = {
        "chapter": a.chapter,
        "checked": checked,
        "missing": verdict["missing"],
        "cascade": cascade,
        "cascade_done": bool(a.cascade_done),
        "pass": verdict["pass"],
        "detail": verdict["detail"],
        "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    chapters[ch] = rec
    data.setdefault("items", CONSISTENCY_ITEMS)
    save_consistency(a.project, data)
    print(json.dumps(rec, ensure_ascii=False, indent=2))
    return 0 if verdict["pass"] else 1


def cmd_evidence(a, cfg):
    """P0：引文逐字比对 + offset + chapter_sha256；正文变更旧证据失效。"""
    data = load_evidence(a.project)
    ch = str(a.chapter)
    chapters = data.setdefault("chapters", {})
    rec = chapters.setdefault(ch, {"chapter": a.chapter, "items": []})
    text, sha, files = chapter_text_and_hash(a.project, a.chapter)

    if a.show:
        print(json.dumps(rec, ensure_ascii=False, indent=2))
        return 0
    if a.require:
        verdict = evaluate_evidence(rec.get("items", []),
                                    chapter_sha=sha, strict=a.strict)
        tag = "（严格模式）" if a.strict else ""
        if verdict["pass"]:
            print(f"[放行] 第{ch}章状态条目证据有效{tag}")
            return 0
        print(f"[提醒] 第{ch}章{verdict['detail']}{tag}；失条目按 Pending 处理")
        return 1
    if not a.claim:
        raise SystemExit("请提供 --claim，或使用 --show / --require")

    item = {
        "claim": a.claim.strip(),
        "source": (a.source or "").strip(),
        "type": a.type,
        "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    ok = True
    if a.quote:
        v = verify_quote_in_body(text, a.quote, "")
        for p in files:
            hit = verify_quote_in_body(p.read_text(encoding="utf-8"), a.quote, p.name)
            if hit["verified"]:
                v = hit
                break
        item.update({
            "quote": a.quote.strip(), "offset": v["offset"],
            "file": v["file"], "chapter_sha256": sha,
            "verified": v["verified"], "verify_reason": v["reason"],
        })
        ok = v["verified"]
    else:
        item.update({
            "verified": "legacy",
            "verify_reason": "未提供 --quote，仅按 source 字符串登记（旧口径）",
        })
    rec.setdefault("items", []).append(item)
    save_evidence(a.project, data)
    verdict = evaluate_evidence(rec["items"], chapter_sha=sha, strict=a.strict)
    detail = verdict["detail"] if ok else verdict["detail"] + "；引文未逐字命中正文（已标 verified=false）"
    print(json.dumps({"item": item, "chapter_pass": verdict["pass"] and ok,
                      "detail": detail}, ensure_ascii=False, indent=2))
    return 0 if (verdict["pass"] and ok) else 1


def cmd_journal(a, cfg):
    """P2：创作日志命令化（§5 留痕清单第 3 项）。append-only + prev_hash/hash 链。"""
    data = load_journal(a.project)
    entries = data.setdefault("entries", [])

    if a.verify:
        chain = verify_journal_chain(data)
        print(json.dumps(chain, ensure_ascii=False, indent=2))
        return 0 if chain["pass"] else 1

    if a.export:
        lines = ["# 创作日志 · 合规留痕", "",
                 "> 由 novel_flow.py journal 生成；append-only，不覆盖历史记录。",
                 "> 脚本只判齐备性，不判断合规与否；平台口径以作者后台公告为准。", ""]
        for e in entries:
            v = evaluate_journal(e)
            lines += [
                f"## 第 {e.get('chapter')} 章 · {e.get('date', '')}（{e.get('ts', '')}）",
                "",
                f"- 参与环节：{' / '.join(e.get('stages') or []) or '（未记）'}",
                f"- 人工改动要点：{e.get('changes') or '（未记）'}",
                f"- 作者拍板项：{e.get('decisions') or '（未记）'}",
                f"- 齐备性：{'通过' if v['pass'] else '未过（' + v['detail'] + '）'}",
                "",
            ]
        out = project_dir(a.project) / "审计" / "创作日志.md"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text("\n".join(lines), encoding="utf-8")
        print(f"已导出：{out}（{len(entries)} 条）")
        return 0

    if not a.chapter:
        raise SystemExit("请提供 --chapter，或使用 --export 导出全部")
    recs = [e for e in entries if e.get("chapter") == a.chapter]
    if a.show:
        print(json.dumps({"chapter": a.chapter, "entries": recs},
                         ensure_ascii=False, indent=2))
        return 0
    if a.require:
        if not recs:
            print(f"[拦截] 第{a.chapter}章尚无创作日志")
            return 1
        v = evaluate_journal(recs[-1])
        print(("[放行] " if v["pass"] else "[提醒] ") + f"第{a.chapter}章{v['detail']}")
        return 0 if v["pass"] else 1

    stages = [x.strip() for x in (a.stages or "").split(",") if x.strip()]
    unknown = [x for x in stages if x not in JOURNAL_STAGES]
    if unknown:
        raise SystemExit("未知参与环节：" + "、".join(unknown) +
                         "（可选：" + "、".join(JOURNAL_STAGES) + "）")
    entry = {
        "chapter": a.chapter,
        "date": a.date,
        "stages": stages,
        "changes": (a.changes or "").strip(),
        "decisions": (a.decisions or "").strip(),
        "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    prev = verify_journal_chain(data)["tail"]
    entry["prev_hash"] = prev
    entry["hash"] = entry_hash(prev, entry)
    entries.append(entry)  # append-only：只追加，不覆盖历史
    save_journal(a.project, data)
    v = evaluate_journal(entry)
    print(json.dumps({"entry": entry, "pass": v["pass"], "detail": v["detail"]},
                     ensure_ascii=False, indent=2))
    return 0 if v["pass"] else 1


def cmd_scout(a, cfg):
    """P1：§2 第 1 步扫榜记录落盘 + 条数齐备性校验；脚本不判断市场结论。"""
    if a.show or a.require:
        rec = load_scout(a.project)
        v = evaluate_scout(rec)
        if a.show:
            print(json.dumps({"record": rec, "verdict": v},
                             ensure_ascii=False, indent=2))
            return 0 if v["pass"] else 1
        print(("[放行] " if v["pass"] else "[提醒] ") + v["detail"])
        return 0 if v["pass"] else 1
    if not a.file:
        raise SystemExit("请提供 --file <扫榜记录.json>，或使用 --show / --require")
    p = Path(a.file)
    if not p.is_absolute():
        p = project_dir(a.project) / "审计" / a.file
    if not p.exists():
        raise SystemExit(f"扫榜记录不存在：{p}")
    rec = json.loads(p.read_text(encoding="utf-8"))
    if not isinstance(rec, dict):
        raise SystemExit("扫榜记录须为 JSON 对象")
    save_scout(a.project, rec)
    v = evaluate_scout(rec)
    print(json.dumps({"verdict": v, "books": rec.get("books"),
                      "common": len(rec.get("common") or []),
                      "outdated": len(rec.get("outdated") or [])},
                     ensure_ascii=False, indent=2))
    return 0 if v["pass"] else 1


def cmd_continuity(a, cfg):
    """P1：场景连续性机械检查。只读任务卡/角色状态/正文，不调用模型、不改稿。"""
    task = read_task(a)
    p = Path(a.file) if a.file else None
    if p and not p.is_absolute():
        p = project_dir(a.project) / "正文" / a.file
    if not p:
        p = project_dir(a.project) / "正文" / \
            f"第{int(task['chapter']):03d}章_场景{int(task['scene']):02d}.md"
    if not p.exists():
        raise SystemExit(f"正文文件不存在：{p}")
    body, _ = split_body_selfcheck(p.read_text(encoding="utf-8"))
    rp = project_dir(a.project) / "审计" / "角色状态.json"
    roles = json.loads(rp.read_text(encoding="utf-8")) if rp.exists() else {}
    rec = evaluate_continuity(task, body, roles)
    if a.strict_fields:
        for field in ("时间", "地点", "视角人物"):
            if not str(task.get(field, "")).strip():
                rec["problems"].append({"type": field + "字段缺失",
                                        "detail": "任务卡未提供", "level": "L3"})
        rec["pass"] = not rec["problems"]
        rec["detail"] = "连续性机械项通过" if rec["pass"] else "；".join(
            x["type"] for x in rec["problems"])
    out = project_dir(a.project) / "审计" / "连续性核对.json"
    data = json.loads(out.read_text(encoding="utf-8")) if out.exists() else {"chapters": {}}
    if a.show:
        slot = data.get("chapters", {}).get(str(task.get("chapter")), {})
        print(json.dumps(slot.get("scenes", {}).get(str(task.get("scene")),
                                                  {"status": "尚未核对"}),
                         ensure_ascii=False, indent=2))
        return 0
    if a.require:
        slot = data.get("chapters", {}).get(str(task.get("chapter")), {})
        past = slot.get("scenes", {}).get(str(task.get("scene")))
        if not past:
            print(f"[拦截] 第{task.get('chapter')}章场景{task.get('scene')}尚无连续性核对记录")
            return 1
        print(("[放行] " if past.get("pass") else "[拦截] ") +
              f"第{task.get('chapter')}章场景{task.get('scene')}：{past.get('detail')}")
        return 0 if past.get("pass") else 1
    slot = data.setdefault("chapters", {}).setdefault(str(task.get("chapter")), {"scenes": {}})
    rec.update({"chapter": task.get("chapter"), "scene": task.get("scene"),
                "file": p.name, "ts": time.strftime("%Y-%m-%d %H:%M:%S")})
    slot.setdefault("scenes", {})[str(task.get("scene"))] = rec
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(rec, ensure_ascii=False, indent=2))
    return 0 if rec["pass"] else 1


def cmd_originality(a, cfg):
    """P1：原创性护栏。参考文本必须由作者本地指定；不联网、不自动改写。"""
    if not a.reference:
        raise SystemExit("请提供 --reference <本地参考文本路径>；联网检索默认关闭")
    ref = Path(a.reference)
    if not ref.is_absolute():
        ref = project_dir(a.project) / "审计" / a.reference
    if not ref.exists():
        raise SystemExit(f"参考文本不存在：{ref}")
    p = Path(a.file)
    if not p.is_absolute():
        p = project_dir(a.project) / "正文" / a.file
    if not p.exists():
        raise SystemExit(f"正文文件不存在：{p}")
    body, _ = split_body_selfcheck(p.read_text(encoding="utf-8"))
    window = int(a.window or cfg["thresholds"].get("derivative_window", 12))
    rec = evaluate_originality(body, ref.read_text(encoding="utf-8"),
                               _as_names(a.names), window)
    out = project_dir(a.project) / "审计" / "原创性核对.json"
    data = json.loads(out.read_text(encoding="utf-8")) if out.exists() else {"files": {}}
    if a.require:
        past = data.get("files", {}).get(p.name)
        if not past:
            print(f"[拦截] {p.name} 尚无原创性核对记录")
            return 1
        print(("[放行] " if past.get("pass") else "[拦截] ") + f"{p.name}：{past.get('detail')}")
        return 0 if past.get("pass") else 1
    rec.update({"file": p.name, "reference": str(ref), "ts": time.strftime("%Y-%m-%d %H:%M:%S")})
    data.setdefault("files", {})[p.name] = rec
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(rec, ensure_ascii=False, indent=2))
    return 0 if rec["pass"] else 1


def cmd_cascade(a, cfg):
    """P1：大纲级联冲突清单。分级只做机械相似度，是否重生成由作者决定。"""
    if not a.outline:
        raise SystemExit("请提供 --outline <大纲文件路径>")
    op = Path(a.outline)
    if not op.is_absolute():
        cand = project_dir(a.project) / "大纲" / a.outline
        op = cand if cand.exists() else project_dir(a.project) / a.outline
    if not op.exists():
        raise SystemExit(f"大纲文件不存在：{op}")
    proj = project_dir(a.project)
    base_path = proj / "审计" / "大纲基线.json"
    list_path = proj / "审计" / "级联清单.json"
    text = op.read_text(encoding="utf-8")
    if a.baseline:
        base_path.parent.mkdir(parents=True, exist_ok=True)
        base_path.write_text(json.dumps({
            "file": str(op), "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
            "text": text, "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
        }, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"基线已建立：{base_path}")
        return 0
    if a.require:
        if not list_path.exists():
            print("[拦截] 尚无级联清单，请先运行一次 --check（默认模式）")
            return 1
        data = json.loads(list_path.read_text(encoding="utf-8"))
        print(("[放行] " if data.get("pass") else "[拦截] ") + str(data.get("detail", "")))
        return 0 if data.get("pass") else 1
    if a.resolve:
        if not list_path.exists():
            raise SystemExit("尚无级联清单，请先运行一次 --check")
        data = json.loads(list_path.read_text(encoding="utf-8"))
        ids = {int(x) for x in re.split(r"[,，\s]+", a.resolve) if str(x).strip().isdigit()}
        for c in data.get("changes", []):
            if c.get("seq") in ids:
                c["resolved"] = True
        data["major_seq"] = [c["seq"] for c in data.get("changes", [])
                             if c.get("level") == "major" and not c.get("resolved")]
        data["pass"] = not data["major_seq"]
        data["detail"] = "级联冲突已全部处理" if data["pass"] else \
            f"仍有 major 改动未处理：{data['major_seq']}"
        list_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0 if data["pass"] else 1
    if not base_path.exists():
        raise SystemExit("尚无大纲基线，请先运行 --baseline")
    base = json.loads(base_path.read_text(encoding="utf-8"))
    bodies = {}
    for f in sorted((proj / "正文").glob("*.md")):
        bodies[f.name] = split_body_selfcheck(f.read_text(encoding="utf-8"))[0]
    rec = evaluate_cascade(base.get("text", ""), text, bodies)
    rec.update({"outline": str(op), "base_sha256": base.get("sha256", ""),
                "current_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
                "ts": time.strftime("%Y-%m-%d %H:%M:%S")})
    list_path.parent.mkdir(parents=True, exist_ok=True)
    list_path.write_text(json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(rec, ensure_ascii=False, indent=2))
    return 0 if rec["pass"] else 1


def cmd_structure(a, cfg):
    """P2：去 AI 味结构层。默认只提醒（返回 0），--require 才作为门禁返回 1。"""
    p = Path(a.file)
    if not p.is_absolute():
        p = project_dir(a.project) / "正文" / a.file
    if not p.exists():
        raise SystemExit(f"正文文件不存在：{p}")
    body, _ = split_body_selfcheck(p.read_text(encoding="utf-8"))
    rec = ai_structure_fingerprint(body, cfg)
    out = project_dir(a.project) / "审计" / "结构指纹.json"
    data = json.loads(out.read_text(encoding="utf-8")) if out.exists() else {"files": {}}
    data.setdefault("files", {})[p.name] = dict(rec, ts=time.strftime("%Y-%m-%d %H:%M:%S"))
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(rec, ensure_ascii=False, indent=2))
    return 1 if (a.require and not rec["pass"]) else 0


def cmd_snapshot(a, cfg):
    """P3：状态快照。只含状态层，明确不含正文；改旧章 / 卷末前先建。"""
    proj = project_dir(a.project)
    d = proj / "审计" / "快照"
    if a.list:
        files = sorted(d.glob("*.json")) if d.exists() else []
        print(json.dumps({"count": len(files), "files": [
            {"name": f.name, "sha256": (json.loads(f.read_text(encoding="utf-8"))
                                        .get("sha256") or "")[:12]}
            for f in files]}, ensure_ascii=False, indent=2))
        return 0
    if not a.create:
        raise SystemExit("请指定 --create 或 --list")
    st = load_state(a.project)
    payload = {
        "project": a.project, "label": str(a.label or ""),
        "created": time.strftime("%Y-%m-%d %H:%M:%S"),
        "累计字数": sum(int(x.get("字数", 0) or 0) for x in st.get("ledger", [])),
        "state": st, "evidence": load_evidence(a.project),
        "consistency": load_consistency(a.project),
        "journal_chain": verify_journal_chain(load_journal(a.project)),
        "_scope": "仅状态层：state / 证据 / 一致性 / 日志链 / 台账；不含正文",
    }
    for fn, key in [("伏笔台账.json", "伏笔"), ("副线台账.json", "副线"),
                    ("叙事债务.json", "叙事债务"), ("角色状态.json", "角色状态")]:
        f = proj / "审计" / fn
        if f.exists():
            payload[key] = json.loads(f.read_text(encoding="utf-8"))
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    payload["sha256"] = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    d.mkdir(parents=True, exist_ok=True)
    ts = time.strftime("%Y%m%d_%H%M%S")
    label = re.sub(r"[^0-9A-Za-z\u4e00-\u9fff]+", "_", str(a.label or "")).strip("_")
    f = d / f"{ts}{('_' + label) if label else ''}.json"
    f.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"file": str(f), "sha256": payload["sha256"],
                      "累计字数": payload["累计字数"], "scope": payload["_scope"]},
                     ensure_ascii=False, indent=2))
    return 0


def cmd_reconcile(a, cfg):
    rep = reconcile_report(a.project, a.chapter)
    print(json.dumps(rep, ensure_ascii=False, indent=2))
    return 0 if rep["pass"] else 1


def main():
    ap = argparse.ArgumentParser(description="novel-12step 可执行工作流")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("init", help="创建工程")
    p.add_argument("--project", required=True)
    p.add_argument("--title", default="")
    p.set_defaults(func=cmd_init)

    p = sub.add_parser("set-gates", help="勾选写前门禁（前三步作者独占，须作者确认）")
    p.add_argument("--project", required=True)
    p.add_argument("--gate", default="", help="单项门禁名（已取消一键全选）")
    p.add_argument("--value", default="true")
    p.add_argument("--author-confirmed", action="store_true",
                   help="必须由作者本人明确确认后才能加；AI 不得替作者设置 true")
    p.set_defaults(func=cmd_set_gates)

    p = sub.add_parser("status", help="查看工程状态与台账")
    p.add_argument("--project", required=True)
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("doctor", help="环境预检：Python/数据目录/提示词/本机 Ollama（不生成正文）")
    p.add_argument("--json", action="store_true", help="输出机器可读 JSON")
    p.add_argument("--no-ollama", action="store_true", help="跳过 Ollama 探测")
    p.add_argument("--require-model", action="store_true",
                   help="模型未全部就绪时返回退出码 1")
    p.set_defaults(func=cmd_doctor)

    p = sub.add_parser("run", help="跑一个场景：写->扫->审->修->入账（需本地 Ollama）")
    p.add_argument("--project", required=True)
    p.add_argument("--task", help="任务卡文件名（相对于 projects/<工程>/tasks/）或绝对路径")
    p.add_argument("--task-json", help="直接传 JSON 字符串")
    p.add_argument("--mode", choices=["daily", "pinnacle"], default="daily",
                   help="daily=五要素+确定性扫描；pinnacle=再加模型审计+修订")
    p.add_argument("--allow-rerun", action="store_true", help="允许回写旧章（默认拦截）")
    p.add_argument("--allow-skip", action="store_true", help="允许跳章（默认拦截）")
    p.add_argument("--opening", action="store_true", help="本章第一个场景块：启用 §2 第 11 步「前 200 字硬门」（也可在任务卡写「开篇」: true）")
    p.set_defaults(func=cmd_run)

    p = sub.add_parser("compile", help="编译入闸提示词：strict reference + 禁剧透话题编号 + 固定输出后缀")
    p.add_argument("--project", required=True)
    p.add_argument("--task", help="任务卡文件名或路径")
    p.add_argument("--task-json", help="直接传 JSON 字符串")
    p.set_defaults(func=cmd_compile)

    p = sub.add_parser("audit", help="只审计一个已有正文文件，不改稿（需本地 Ollama 审计模型）")
    p.add_argument("--project", required=True)
    p.add_argument("--file", required=True, help="正文文件名（相对于 projects/<工程>/正文/）")
    p.add_argument("--locked", default="", help="未揭晓设定词面清单（逗号分隔），做出闸扫描")
    p.add_argument("--opening", action="store_true", help="按章节开篇启用「前 200 字硬门」")
    p.set_defaults(func=cmd_audit)

    p = sub.add_parser("consistency", help="一致性核对：人工勾核六项（含剧透出闸）+ 级联冲突清单，落盘并参与门禁")
    p.add_argument("--project", required=True)
    p.add_argument("--chapter", type=int, required=True)
    p.add_argument("--check", default="", help="已人工核对项，逗号分隔（人物行为,已定事实,伏笔回收,时间线,力量体系,剧透出闸）")
    p.add_argument("--cascade", default="", help="级联冲突清单文本")
    p.add_argument("--cascade-file", default="", help="级联冲突清单文件（相对于 projects/<工程>/审计/）")
    p.add_argument("--cascade-done", action="store_true", help="标记级联冲突已全部处理")
    p.add_argument("--show", action="store_true", help="查看该章核对记录")
    p.add_argument("--require", action="store_true", help="门禁检查：通过返回0，未过返回1")
    p.set_defaults(func=cmd_consistency)

    p = sub.add_parser("evidence", help="状态证据：引文逐字比对 + offset + 正文哈希；正文变更旧证据失效")
    p.add_argument("--project", required=True)
    p.add_argument("--chapter", type=int, required=True)
    p.add_argument("--claim", default="", help="状态条目，例：铜钱是凶物")
    p.add_argument("--source", default="", help="章节号 + 原文引用（人工可读），例：第81章「他把铜钱按进泥里」")
    p.add_argument("--quote", default="", help="逐字引文（须在正文原样出现）；登记后记 offset 与 chapter_sha256")
    p.add_argument("--type", default="Canon", choices=["Canon", "Inferred", "Pending", "Idea", "Rejected"])
    p.add_argument("--show", action="store_true", help="查看该章证据登记")
    p.add_argument("--require", action="store_true", help="检查引用齐备 + 正文哈希有效；失效返回1")
    p.add_argument("--strict", action="store_true", help="严格模式：还须每条有 quote/offset/file/哈希/verified（正式交付用）")
    p.set_defaults(func=cmd_evidence)

    p = sub.add_parser("journal", help="创作日志：合规留痕 append-only + prev_hash/hash 链；--require 判齐备性，--verify 验链")
    p.add_argument("--project", required=True)
    p.add_argument("--chapter", type=int, default=0, help="章号（--export 时不需要）")
    p.add_argument("--date", default=time.strftime("%Y-%m-%d"), help="日期，默认今天")
    p.add_argument("--stages", default="", help="参与环节，逗号分隔（查资料,大纲,细纲,草稿,润色,一致性核查）")
    p.add_argument("--changes", default="", help="人工改动要点")
    p.add_argument("--decisions", default="", help="作者本人拍板项（赛道/人物动机/关键转折/结局）")
    p.add_argument("--show", action="store_true", help="查看该章留痕")
    p.add_argument("--require", action="store_true", help="齐备性检查：四项齐备返回0，缺项返回1")
    p.add_argument("--export", action="store_true", help="导出可读 Markdown 至 projects/<工程>/审计/创作日志.md")
    p.add_argument("--verify", action="store_true", help="校验 prev_hash/hash 链；断裂返回1（legacy 旧条目不阻断）")
    p.set_defaults(func=cmd_journal)

    p = sub.add_parser("scout", help="扫榜记录（§2 第 1 步 P1）：拆书20本 + 共性3条/过时写法2条，各带书名与原句")
    p.add_argument("--project", required=True)
    p.add_argument("--file", default="", help="扫榜记录 JSON（绝对路径或相对于 projects/<工程>/审计/）")
    p.add_argument("--show", action="store_true", help="查看落盘记录与判定")
    p.add_argument("--require", action="store_true", help="齐备性检查：通过返回0，缺项返回1")
    p.set_defaults(func=cmd_scout)

    p = sub.add_parser("continuity", help="P1场景连续性机械项：在场人物/时间地点/视角/死亡角色/提前知情")
    p.add_argument("--project", required=True)
    p.add_argument("--task", help="任务卡文件名或路径")
    p.add_argument("--task-json", help="直接传 JSON 字符串")
    p.add_argument("--file", default="", help="正文文件名；默认按任务卡章/场推断")
    p.add_argument("--strict-fields", action="store_true", help="任务卡缺时间/地点/视角人物也判未过")
    p.add_argument("--show", action="store_true", help="（兼容）查看记录请用 --require")
    p.add_argument("--require", action="store_true", help="只检查已落盘记录；未过返回1")
    p.set_defaults(func=cmd_continuity)

    p = sub.add_parser("originality", help="P1原创性护栏：作者本地参考文本，连续12字原句+专名硬门；不联网")
    p.add_argument("--project", required=True)
    p.add_argument("--file", required=True, help="正文文件名（相对于 projects/<工程>/正文/）")
    p.add_argument("--reference", default="", help="参考文本路径（作者指定，联网默认关闭）")
    p.add_argument("--names", default="", help="参考作品专名，逗号分隔；命中即拦截")
    p.add_argument("--window", type=int, default=0, help="连续字窗口，默认取 config.derivative_window=12")
    p.add_argument("--require", action="store_true", help="只检查已落盘记录；未过返回1")
    p.set_defaults(func=cmd_originality)

    p = sub.add_parser("cascade", help="P1大纲级联冲突：改动分级+下游正文失配清单；--resolve 才标记处理")
    p.add_argument("--project", required=True)
    p.add_argument("--outline", default="", help="大纲文件路径")
    p.add_argument("--baseline", action="store_true", help="建立大纲基线（首次必做）")
    p.add_argument("--resolve", default="", help="标记已处理的改动序号，逗号分隔；不自动改写正文")
    p.add_argument("--require", action="store_true", help="存在未处理 major 改动返回1")
    p.set_defaults(func=cmd_cascade)

    p = sub.add_parser("structure", help="P2去AI味结构层：句长CV/节拍器/段落均匀/说教/三脚架结局；默认只提醒")
    p.add_argument("--project", required=True)
    p.add_argument("--file", required=True, help="正文文件名")
    p.add_argument("--require", action="store_true", help="结构指纹命中时返回1（默认返回0只提醒）")
    p.set_defaults(func=cmd_structure)

    p = sub.add_parser("snapshot", help="P3状态快照：只含状态层不含正文；卷末/每5万字/改旧章前执行")
    p.add_argument("--project", required=True)
    p.add_argument("--create", action="store_true", help="创建快照")
    p.add_argument("--label", default="", help="快照标签，如「第1卷末」")
    p.add_argument("--list", action="store_true", help="列出已有快照")
    p.set_defaults(func=cmd_snapshot)

    p = sub.add_parser("reconcile", help="卷末对账：章号连续性、扫描/一致性、伏笔逾期、副线/债务/快照/日志哈希链")
    p.add_argument("--project", required=True)
    p.add_argument("--chapter", type=int, default=0, help="对账到第几章，默认取台账最大章")
    p.set_defaults(func=cmd_reconcile)

    p = sub.add_parser("selftest", help="自检扫描器：病灶/一致性/证据/needs_input/门禁/退化剧透/P1-P3采纳项全组")
    p.set_defaults(func=lambda a, c: selftest(c))

    a = ap.parse_args()
    cfg = load_config()
    rc = a.func(a, cfg)
    sys.exit(rc or 0)


if __name__ == "__main__":
    main()
