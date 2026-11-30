"""
Skills 注册与管理服务

提供技能的注册、发现和调用接口
"""

import hashlib
import logging
from copy import deepcopy
from pathlib import Path
from threading import RLock
from typing import Any, cast

import yaml

from app.utils.operational_errors import RECOVERABLE_ERRORS

logger = logging.getLogger(__name__)


class SkillRegistry:
    """技能注册表"""

    def __init__(self, skills_dir: Path | None = None):
        self._skills: dict[str, dict[str, Any]] = {}
        self._initialized = False
        self._skills_dir = skills_dir
        self._disk_ids: set[str] = set()
        self._lock = RLock()

    def register(self, skill_id: str, skill_info: dict[str, Any]) -> None:
        """
        注册一个技能

        Args:
            skill_id: 技能唯一标识
            skill_info: 技能信息字典，包含:
                - name: 技能名称
                - description: 技能描述
                - module: 技能模块路径
                - class_name: 技能类名
                - keywords: 触发关键词列表
                - parameters: 参数定义
        """
        with self._lock:
            self._skills[skill_id] = deepcopy(skill_info)
            self._disk_ids.discard(skill_id)
        logger.info("技能注册成功: %s - %s", skill_id, skill_info.get("name", ""))

    def get(self, skill_id: str) -> dict[str, Any] | None:
        """获取技能信息"""
        with self._lock:
            if self._initialized:
                self.initialize()
            return deepcopy(self._skills.get(skill_id))

    def list_all(self) -> list[dict[str, Any]]:
        """列出所有已注册的技能"""
        with self._lock:
            if self._initialized:
                self.initialize()
            return [
                {
                    "id": skill_id,
                    "name": info.get("name", ""),
                    "description": info.get("description", ""),
                    "keywords": deepcopy(info.get("keywords", [])),
                    "category": info.get("category", "general"),
                    "version": info.get("version", "unversioned"),
                    "content_digest": info.get("content_digest", ""),
                }
                for skill_id, info in self._skills.items()
            ]

    def find_by_keyword(self, keyword: str) -> list[str]:
        """根据关键词查找技能"""
        return [
            info["id"]
            for info in self.list_all()
            if any(keyword.lower() in kw.lower() for kw in info["keywords"] if isinstance(kw, str))
        ]

    def initialize(self) -> None:
        """Refresh the original registry atomically; removed/invalid files disappear."""
        with self._lock:
            skills_dir = self._skills_dir or Path(__file__).parent
            discovered: dict[str, dict[str, Any]] = {}
            try:
                folders = sorted(skills_dir.iterdir()) if skills_dir.exists() else []
            except OSError:
                folders = []
            for skill_folder in folders:
                skill_md = skill_folder / "SKILL.md"
                if skill_folder.is_symlink() or skill_md.is_symlink() or not skill_md.is_file():
                    continue
                try:
                    with open(skill_md, "rb") as stream:
                        raw = stream.read(64 * 1024 + 1)
                    if len(raw) > 64 * 1024:
                        continue
                    metadata = self._parse_skill_md(raw.decode("utf-8"))
                    if metadata:
                        discovered[skill_folder.name] = {
                            **metadata,
                            "module_path": str(skill_folder),
                            "content_digest": hashlib.sha256(raw).hexdigest(),
                        }
                except (OSError, UnicodeError) as error:
                    logger.warning("加载技能失败 %s: %s", skill_folder.name, error)
            self._skills = {
                **{key: value for key, value in self._skills.items() if key not in self._disk_ids},
                **discovered,
            }
            self._disk_ids = set(discovered)
            self._initialized = True

    def _parse_skill_md(self, content: str) -> dict[str, Any] | None:
        """解析SKILL.md文件，提取元数据"""
        text = content.strip()
        if not text.startswith("---\n"):
            return None
        front, separator, description_section = text[4:].partition("\n---")
        if not separator:
            return None
        try:
            parsed = yaml.safe_load(front)
        except (yaml.YAMLError, RecursionError):
            return None
        if (
            not isinstance(parsed, dict)
            or not isinstance(parsed.get("name"), str)
            or not parsed["name"].strip()
        ):
            return None
        version = parsed.get("version", "unversioned")
        if not isinstance(version, (str, int, float)) or isinstance(version, bool):
            return None
        metadata: dict[str, Any] = {
            "name": parsed["name"].strip(),
            "description": str(parsed.get("description") or ""),
            "version": str(version),
            "category": str(parsed.get("category") or "general"),
            "keywords": [],
        }
        if "When to Use This Skill" in description_section:
            section = description_section.split("When to Use This Skill")[1].split("#")[0]
            triggers = []
            for line in section.split("\n"):
                line = line.strip()
                if line.startswith("- ") or line.startswith("* "):
                    triggers.append(line[2:].strip())
            metadata["keywords"] = triggers

        return metadata if metadata.get("name") else None


_skill_registry: SkillRegistry | None = None


def get_skill_registry() -> SkillRegistry:
    """获取技能注册表单例"""
    global _skill_registry
    if _skill_registry is None:
        _skill_registry = SkillRegistry()
        _skill_registry.initialize()
    return _skill_registry


def execute_skill(skill_id: str, **params) -> dict[str, Any]:
    """
    执行指定技能

    Args:
        skill_id: 技能标识
        **params: 技能参数

    Returns:
        技能执行结果
    """
    registry = get_skill_registry()
    skill_info = registry.get(skill_id)

    if not skill_info:
        return {"success": False, "message": f"未找到技能: {skill_id}"}

    skill_info.get("module_path", "")
    module_name = skill_id.replace("-", "_")

    try:
        if module_name == "excel_analyzer":
            from .excel_analyzer.excel_template_analyzer import get_excel_analyzer_skill

            analyzer_skill = get_excel_analyzer_skill()
            return cast("dict[str, Any]", analyzer_skill.execute(**params))
        elif module_name == "excel_toolkit":
            from .excel_toolkit.excel_toolkit import get_excel_toolkit_skill

            toolkit_skill = get_excel_toolkit_skill()
            return cast("dict[str, Any]", toolkit_skill.execute(**params))
        elif module_name == "label_template_generator":
            from .label_template_generator.label_template_generator import (
                get_label_template_generator_skill,
            )

            label_skill = get_label_template_generator_skill()
            return cast("dict[str, Any]", label_skill.execute(**params))
        else:
            return {"success": False, "message": f"未知技能类型：{skill_id}"}
    except RECOVERABLE_ERRORS as e:
        logger.error("执行技能失败 %s: %s", skill_id, e)
        return {"success": False, "message": str(e)}
