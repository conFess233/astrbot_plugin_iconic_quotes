"""插件配置校验、默认值、群级覆盖与只读快照缓存。

全局配置保存在宿主 AstrBotConfig；群级覆盖与作者别名保存在 SQLite，
由插件初始化时载入，二者合成经过校验的只读快照并按群号缓存，避免热路径重复深拷贝。
"""

from __future__ import annotations

import copy
import re
from collections.abc import Mapping
from string import Formatter
from types import MappingProxyType
from typing import Any

from ..utils.hashing import normalize_search
from ..utils.validation import (
    detect_legacy_card_css,
    sanitize_custom_css,
    validate_numeric_id,
)
from .config_schema import (
    DEFAULTS,
    FIELD_MAP,
    FIELDS,
    GROUP_DATA_KEYS,
    GROUP_OVERRIDE_KEYS,
    HELP_PLACEHOLDERS,
    HELP_TEMPLATE_KEYS,
    ROLE_VALUES,
    FieldSpec,
)

__all__ = [
    "DEFAULTS",
    "GROUP_DATA_KEYS",
    "GROUP_OVERRIDE_KEYS",
    "HELP_PLACEHOLDERS",
    "HELP_TEMPLATE_KEYS",
    "ROLE_VALUES",
    "SettingsService",
]


def _freeze(value: Any) -> Any:
    """将配置字典浅/嵌套冻结为只读视图，防止业务热路径意外修改缓存。"""
    if isinstance(value, dict):
        return MappingProxyType({k: _freeze(v) for k, v in value.items()})
    if isinstance(value, list):
        return tuple(_freeze(item) for item in value)
    return value


class SettingsService:
    """提供经过边界收敛与群级缓存的配置快照。"""

    def __init__(self, config: dict[str, Any]):
        self.config = config
        self._snapshot: dict[str, Any] = {}
        self._group_cache: dict[str, Mapping[str, Any]] = {}
        self._global_view: Mapping[str, Any] = MappingProxyType({})
        self._set_snapshot(self._validate(self._candidate({}, {}, {})))

    def _set_snapshot(self, validated: dict[str, Any]) -> None:
        self._snapshot = validated
        self._group_cache.clear()
        self._global_view = _freeze(validated)

    def invalidate(self) -> None:
        """宿主配置对象被就地修改后重建校验快照并清空群级缓存。"""
        self._set_snapshot(self._validate(self._candidate({})))

    def _candidate(
        self,
        payload: dict[str, Any],
        overrides: dict[str, Any] | None = None,
        aliases: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        host = {key: self.config[key] for key in DEFAULTS if key in self.config}
        values = {**copy.deepcopy(DEFAULTS), **copy.deepcopy(host)}
        values["group_overrides"] = (
            copy.deepcopy(overrides)
            if overrides is not None
            else copy.deepcopy(self._snapshot.get("group_overrides", {}))
        )
        values["author_aliases"] = (
            copy.deepcopy(aliases)
            if aliases is not None
            else copy.deepcopy(self._snapshot.get("author_aliases", {}))
        )
        for key, value in payload.items():
            if key in values:
                values[key] = copy.deepcopy(value)
        return values

    def attach_group_data(
        self, overrides: dict[str, Any], aliases: dict[str, Any]
    ) -> None:
        """载入 SQLite 中的群级数据；无效时抛出异常，由调用方决定降级。"""
        self._set_snapshot(self._validate(self._candidate({}, overrides, aliases)))

    def global_settings(self) -> dict[str, Any]:
        """返回已校验全局配置（含群级数据）的可变副本，供管理接口与备份使用。"""
        return copy.deepcopy(self._snapshot)

    def global_view(self) -> Mapping[str, Any]:
        """返回只读全局配置视图，零深拷贝开销。"""
        return self._global_view

    def for_group(self, group_id: str) -> dict[str, Any]:
        """返回当前群的生效配置；命中缓存时只做极轻量的顶层浅拷贝。"""
        return dict(self.view_for_group(group_id))

    def view_for_group(self, group_id: str) -> Mapping[str, Any]:
        """返回当前群的只读生效配置缓存，热路径零深拷贝。"""
        key = str(group_id)
        cached = self._group_cache.get(key)
        if cached is not None:
            return cached
        values = {k: v for k, v in self._snapshot.items() if k not in GROUP_DATA_KEYS}
        values.update(self._snapshot["group_overrides"].get(key, {}))
        values["author_aliases"] = {key: self._snapshot["author_aliases"].get(key, {})}
        frozen = _freeze(values)
        self._group_cache[key] = frozen
        return frozen

    def legacy_css_warnings(self) -> list[str]:
        """检测当前自定义 CSS 中的 1.x 失效选择器。"""
        return detect_legacy_card_css(str(self._snapshot.get("card_custom_css") or ""))

    def validate_update(self, payload: dict[str, Any]) -> dict[str, Any]:
        """校验候选配置，尚不更新业务快照或宿主配置。"""
        if not isinstance(payload, dict):
            raise TypeError("配置必须是对象")
        return self._validate(self._candidate(payload))

    def publish(self, values: dict[str, Any]) -> None:
        """保存成功后一次性发布已校验快照并刷新缓存。"""
        self._set_snapshot(copy.deepcopy(values))

    @staticmethod
    def host_values(values: dict[str, Any]) -> dict[str, Any]:
        """快照中应写回宿主配置的部分。"""
        return {key: values[key] for key in DEFAULTS}

    @classmethod
    def validate_aliases(cls, value: Any) -> dict[str, dict[str, list[str]]]:
        return cls._author_aliases(value)

    @staticmethod
    def _id_list(value: Any, label: str) -> list[str]:
        if not isinstance(value, (list, tuple)):
            raise TypeError(f"{label} 必须是列表")
        return sorted({validate_numeric_id(item, label) for item in value})

    @staticmethod
    def _roles(value: Any, label: str) -> list[str]:
        if not isinstance(value, (list, tuple)) or not value:
            raise ValueError(f"{label} 至少选择一个角色")
        roles = [str(item) for item in value]
        if any(role not in ROLE_VALUES for role in roles):
            raise ValueError(f"{label} 包含未知角色")
        return list(dict.fromkeys(roles))

    @staticmethod
    def _author_aliases(value: Any) -> dict[str, dict[str, list[str]]]:
        """校验群级作者别名，并阻止同一规范化别名指向多个 QQ。"""
        if not isinstance(value, dict):
            raise TypeError("author_aliases 必须是对象")
        cleaned: dict[str, dict[str, list[str]]] = {}
        for raw_group_id, raw_targets in value.items():
            group_id = validate_numeric_id(raw_group_id, "作者别名群号")
            if not isinstance(raw_targets, dict):
                raise TypeError(f"群 {group_id} 的作者别名必须是对象")
            owners: dict[str, str] = {}
            targets: dict[str, list[str]] = {}
            for raw_user_id, raw_aliases in raw_targets.items():
                user_id = validate_numeric_id(raw_user_id, "作者别名 QQ")
                if not isinstance(raw_aliases, (list, tuple)):
                    raise TypeError(f"QQ {user_id} 的作者别名必须是列表")
                aliases: list[str] = []
                for raw_alias in raw_aliases:
                    alias = str(raw_alias).strip()
                    if not alias or len(alias) > 100:
                        raise ValueError("作者别名不能为空且不能超过 100 个字符")
                    normalized = normalize_search(alias)
                    owner = owners.get(normalized)
                    if owner and owner != user_id:
                        raise ValueError(
                            f"群 {group_id} 的别名“{alias}”不能同时绑定多个 QQ"
                        )
                    owners[normalized] = user_id
                    if alias not in aliases:
                        aliases.append(alias)
                if aliases:
                    targets[user_id] = aliases
            if targets:
                cleaned[group_id] = targets
        return cleaned

    @staticmethod
    def _help_template(value: Any, label: str) -> str:
        """校验可留空的帮助模板及其格式化占位符。"""
        template = str(value or "").strip()
        if len(template) > 4000:
            raise ValueError(f"{label}不能超过 4000 个字符")
        try:
            parsed = list(Formatter().parse(template))
        except ValueError as exc:
            raise ValueError(f"{label}包含无效的大括号格式") from exc
        if any(
            field_name is not None and (format_spec or conversion)
            for _, field_name, format_spec, conversion in parsed
        ):
            raise ValueError(f"{label}的占位符不支持格式说明或类型转换")
        fields = {
            field_name for _, field_name, _, _ in parsed if field_name is not None
        }
        unknown = fields - HELP_PLACEHOLDERS
        if unknown:
            raise ValueError(f"{label}包含未知占位符: " + ", ".join(sorted(unknown)))
        return template

    @classmethod
    def _validate_field(cls, spec: FieldSpec, raw: Any) -> Any:
        key = spec.key
        if spec.kind == "boolean":
            if not isinstance(raw, bool):
                raise TypeError(f"{key} 必须是布尔值")
            return raw
        if spec.kind == "number":
            if isinstance(raw, bool):
                raise ValueError(f"{key} 必须是整数")
            try:
                number = int(raw)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"{key} 必须是整数") from exc
            if (
                spec.min_value is not None
                and spec.max_value is not None
                and not spec.min_value <= number <= spec.max_value
            ):
                raise ValueError(
                    f"{key} 必须在 {spec.min_value} 到 {spec.max_value} 之间"
                )
            return number
        if spec.kind == "select":
            allowed = {k for k, _ in spec.options}
            if raw not in allowed:
                raise ValueError(
                    f"{key} 只能是 {'、'.join(k for k, _ in spec.options)}"
                )
            return raw
        if spec.kind == "time":
            text = str(raw or "").strip()
            if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", text):
                raise ValueError(f"{key} 必须是 HH:MM 格式的 24 小时制时间")
            return text
        if spec.kind == "url":
            endpoint = str(raw or "").strip()
            if endpoint and (
                len(endpoint) > 500
                or not re.fullmatch(r"https?://[^\s/]+(/[^\s]*)?", endpoint)
            ):
                raise ValueError("文转图服务地址必须是 http:// 或 https:// 开头的 URL")
            return endpoint
        if spec.kind == "list":
            if not isinstance(raw, (list, tuple)):
                raise TypeError(f"{key} 必须是列表")
            cleaned = [str(item).strip() for item in raw if str(item).strip()]
            return list(dict.fromkeys(cleaned))
        if spec.kind == "roles":
            return cls._roles(raw, key)
        if spec.kind == "id_list":
            return cls._id_list(raw if raw is not None else [], key)
        if spec.kind == "aliases":
            return cls._author_aliases(raw if raw is not None else {})
        if spec.css:
            return sanitize_custom_css(str(raw or ""))
        if spec.help_template:
            return cls._help_template(raw, key)
        text = str(raw or "").strip()
        if spec.non_empty and not text:
            raise ValueError(f"{spec.label}不能为空")
        if spec.max_length is not None and len(text) > spec.max_length:
            raise ValueError(f"{spec.label}不能超过 {spec.max_length} 个字符")
        return text

    @classmethod
    def _validate(
        cls,
        value: dict[str, Any],
        *,
        validate_overrides: bool = True,
    ) -> dict[str, Any]:
        result = copy.deepcopy(value)
        for spec in FIELDS:
            result[spec.key] = cls._validate_field(spec, result.get(spec.key))
        if result["card_min_height"] > result["card_max_height"]:
            raise ValueError("卡片最小高度不能大于最大高度")
        if not isinstance(result.get("group_overrides"), dict):
            raise TypeError("group_overrides 必须是对象")
        if validate_overrides:
            cleaned_overrides: dict[str, dict[str, Any]] = {}
            for raw_group_id, raw_override in result["group_overrides"].items():
                group_id = validate_numeric_id(raw_group_id, "群级覆盖群号")
                if not isinstance(raw_override, dict):
                    raise TypeError(f"群 {group_id} 的覆盖配置必须是对象")
                unknown = set(raw_override) - GROUP_OVERRIDE_KEYS
                if unknown:
                    raise ValueError(
                        f"群 {group_id} 包含不允许覆盖的配置项: "
                        + ", ".join(sorted(unknown))
                    )
                validated_override: dict[str, Any] = {}
                for k, v in raw_override.items():
                    validated_override[k] = cls._validate_field(FIELD_MAP[k], v)
                if validated_override:
                    cleaned_overrides[group_id] = validated_override
            result["group_overrides"] = cleaned_overrides
        return result
