"""加载项目中的初筛、选题和复盘技能及其方法页。"""
import hashlib
import json
from pathlib import Path

import yaml

_ROOT = Path(__file__).resolve().parents[2] / "skills"
_SKILLS = {
    "screening": ("benchmark-content-screening", ()),
    "selection": ("benchmark-topic-selection", ()),
    "review": ("topic-review", ("作品表现分析", "选题复盘与经验沉淀")),
}


def load_skill(kind):
    name, methods = _SKILLS[kind]
    root = _ROOT / name
    _, header, body = (root / "SKILL.md").read_text(encoding="utf-8-sig").split("---", 2)
    if yaml.safe_load(header)["name"] != name:
        raise ValueError("技能名称与目录不一致")
    sections = {method: (root / "references" / f"{method}.md").read_text(encoding="utf-8-sig")
                for method in methods}
    digest = hashlib.sha256(json.dumps([body, sections], ensure_ascii=False).encode()).hexdigest()
    return body.strip(), sections, digest


def instructions(skill, phase, schema):
    body, methods, _ = skill
    selected = list(methods.values())
    if phase != "complete":
        selected = selected[:1] if phase == "observe" else selected[1:]
    return "\n\n".join([body, *selected,
        f"当前阶段为 {phase}。严格按 JSON Schema 返回一个对象。",
        json.dumps(schema.model_json_schema(), ensure_ascii=False)])
