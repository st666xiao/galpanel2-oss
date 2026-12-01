"""MCP Tool, Resource, and Resource Template schema definitions."""
from __future__ import annotations

from galpanel2.core import artstyle, records, routes, shelf, storage

TOOLS: list[dict] = [
    {
        "name": "get_taste_profile",
        "description": (
            "一键输出玩家口味画像：库规模、分类/状态/盘符空间分布、基于游玩状态与时长加权的"
            "正/负偏好 Tag 榜、常玩厂商榜、画风分布及最近游玩轨迹。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "top_tags": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20},
                "top_brands": {"type": "integer", "minimum": 1, "maximum": 100, "default": 15},
                "recent_days": {"type": "integer", "minimum": 1, "maximum": 3650, "default": 90},
                "recent_limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 15},
                "include_hidden": {"type": "boolean", "default": False},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "query_works",
        "description": (
            "精准分页检索书架作品，支持关键词、分类、游玩状态、厂商（包含/排除）、"
            "标签/画风（交集/排除）、冷热盘位置、盘符、体积区间、绑定状态、可用性与排序。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "keyword": {"type": "string"},
                "categories": {
                    "type": "array",
                    "items": {"type": "string", "enum": [*shelf.CATEGORIES, "未分类"]},
                },
                "statuses": {
                    "type": "array",
                    "items": {"type": "string", "enum": [*shelf.STATUSES, "未标记"]},
                },
                "brands_in": {"type": "array", "items": {"type": ["integer", "string"]}},
                "brands_out": {"type": "array", "items": {"type": ["integer", "string"]}},
                "tags_in": {"type": "array", "items": {"type": ["integer", "string"]}},
                "tags_out": {"type": "array", "items": {"type": ["integer", "string"]}},
                "locations": {
                    "type": "array",
                    "items": {"type": "string", "enum": [*storage.LOCATIONS, "无副本"]},
                },
                "drive": {"type": "string", "description": "盘符，如 D: 或 G:"},
                "min_size_gb": {"type": "number", "minimum": 0},
                "max_size_gb": {"type": "number", "minimum": 0},
                "bound": {"type": "boolean"},
                "availability": {
                    "type": "string",
                    "enum": ["ok", "missing", "partial", "unknown"],
                },
                "include_hidden": {"type": "boolean", "default": False},
                "sort_by": {
                    "type": "string",
                    "enum": ["last_played", "playtime", "size", "added_at", "release_date", "title", "id"],
                    "default": "last_played",
                },
                "sort_order": {"type": "string", "enum": ["asc", "desc"], "default": "desc"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20},
                "offset": {"type": "integer", "minimum": 0, "default": 0},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "get_work_detail",
        "description": (
            "获取单部作品完整档案（含乐观锁 revision、分类状态、品牌、分组标签含画风、"
            "简介、标题列表、外站链接、副本路径与体积、游玩记录与备注，不含大体积原始快照）。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "work_id": {"type": "integer", "minimum": 1},
                "include_sessions": {"type": "boolean", "default": True},
                "sessions_limit": {"type": "integer", "minimum": 0, "maximum": 100, "default": 20},
                "include_source_tags": {"type": "boolean", "default": False},
                "summary_max_chars": {"type": "integer", "minimum": 0, "maximum": 10000, "default": 2000},
            },
            "required": ["work_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "get_tidy_and_storage_summary",
        "description": "获取待整理项（缺失组/疑似非游戏/重复/标题建议/未绑定/待映射站点标签）与磁盘空间冷藏优化视图。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "cold_candidate_min_gb": {"type": "number", "minimum": 0, "default": 2.0},
                "cold_candidate_inactive_days": {"type": "integer", "minimum": 0, "default": 60},
                "detail_limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "search_external_sites",
        "description": (
            "联网检索 DLsite / VNDB / Bangumi / Steam / F95zone 外部资料（需开启 --allow-network 或使用测试假数据）；"
            "传入 work_id 时会只读计算绑定预览（plan_bind），不修改数据库。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "minLength": 1},
                "sites": {
                    "type": "array",
                    "items": {"type": "string", "enum": list(records.SITES)},
                },
                "work_id": {"type": "integer", "minimum": 1},
                "limit": {"type": "integer", "minimum": 1, "maximum": 30, "default": 10},
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    },
    {
        "name": "get_art_style_candidates",
        "description": "列出尚未打「画风」标签的作品及标准画风词表，用于后续通过 get_work_cover 看封面并提交画风提案。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20},
                "offset": {"type": "integer", "minimum": 0, "default": 0},
                "include_hidden": {"type": "boolean", "default": False},
                "only_with_cover": {"type": "boolean", "default": True},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "get_work_cover",
        "description": "读取作品本地封面图片，返回原生 MCP image 内容块供多模态模型直接分析画风与美术特征。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "work_id": {"type": "integer", "minimum": 1},
            },
            "required": ["work_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "update_work_shelf",
        "description": (
            "Tier 1 轻量写：修改作品分类（日系/同人/欧美/其他）或游玩状态（想玩/在玩/玩过/不玩了）。"
            "GUI 在线时自动走 Local IPC 投递至后台任务并实时刷新界面；也可设 as_proposal=true 改为提交提案。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "work_id": {"type": "integer", "minimum": 1},
                "category": {"type": ["string", "null"], "enum": [*shelf.CATEGORIES, None]},
                "status": {"type": ["string", "null"], "enum": [*shelf.STATUSES, None]},
                "expected_revision": {"type": "integer", "minimum": 1},
                "as_proposal": {"type": "boolean", "default": False},
                "reason": {"type": "string"},
            },
            "required": ["work_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "update_work_tags",
        "description": (
            "Tier 1 轻量写：为作品增删标签（支持传 integer tag_id 或字符串名称，字符串一律按名字处理）。"
            "画风标签请改用 propose_art_style；必须携带 expected_revision（可先调用 get_work_detail/query_works 获取）。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "work_id": {"type": "integer", "minimum": 1},
                "expected_revision": {"type": "integer", "minimum": 1},
                "add_tags": {"type": "array", "items": {"type": ["integer", "string"]}},
                "remove_tags": {"type": "array", "items": {"type": ["integer", "string"]}},
                "create_missing": {"type": "boolean", "default": False},
                "default_group": {
                    "type": "string",
                    "default": "其他",
                    "description": "新创建标签的默认分组（如 题材/角色/系统/H 内容/其他；画风标签请用 propose_art_style）",
                },
                "as_proposal": {"type": "boolean", "default": False},
                "reason": {"type": "string"},
            },
            "required": ["work_id", "expected_revision"],
            "additionalProperties": False,
        },
    },
    {
        "name": "update_work_notes",
        "description": "Tier 1 轻量写：覆盖或追加作品备注（必须提供 expected_revision 乐观锁）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "work_id": {"type": "integer", "minimum": 1},
                "expected_revision": {"type": "integer", "minimum": 1},
                "notes": {"type": "string"},
                "mode": {"type": "string", "enum": ["replace", "append"], "default": "replace"},
                "as_proposal": {"type": "boolean", "default": False},
                "reason": {"type": "string"},
            },
            "required": ["work_id", "expected_revision", "notes"],
            "additionalProperties": False,
        },
    },
    {
        "name": "propose_art_style",
        "description": (
            "Tier 2 提案：批量提交封面视觉画风分析提案（自动建入「画风」标签组），"
            "进入 AI 建议队列由用户在 GUI 确认后批量写入。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "items": {
                    "type": "array",
                    "minItems": 1,
                    "items": {
                        "type": "object",
                        "properties": {
                            "work_id": {"type": "integer", "minimum": 1},
                            "tags": {"type": "array", "items": {"type": "string"}, "minItems": 1},
                            "replace": {"type": "boolean", "default": False},
                        },
                        "required": ["work_id", "tags"],
                        "additionalProperties": False,
                    },
                },
                "reason": {"type": "string", "minLength": 1},
                "confidence": {"type": "number", "minimum": 0, "maximum": 1},
            },
            "required": ["items", "reason"],
            "additionalProperties": False,
        },
    },
    {
        "name": "propose_bind",
        "description": "Tier 2 提案：建议将作品绑定到外部站点编号/URL（支持联网生成 plan_bind 预览），须用户确认后生效。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "work_id": {"type": "integer", "minimum": 1},
                "ref": {"type": "string", "minLength": 1, "description": "如 RJ123456、v1234、bgm:123 或网址"},
                "title_choice": {"type": ["string", "null"]},
                "download_cover": {"type": "boolean", "default": True},
                "reason": {"type": "string", "minLength": 1},
                "confidence": {"type": "number", "minimum": 0, "maximum": 1},
                "fetch_preview": {"type": "boolean", "default": True},
            },
            "required": ["work_id", "ref", "reason"],
            "additionalProperties": False,
        },
    },
    {
        "name": "propose_tidy_action",
        "description": (
            "Tier 2 提案：提交书架整理提案（retitle 改标题 / merge_works 合并重复作品 / "
            "remove_from_library 仅移出书架记录，绝不删除磁盘文件）。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["retitle", "merge_works", "remove_from_library"],
                },
                "summary": {"type": "string", "minLength": 1},
                "reason": {"type": "string", "minLength": 1},
                "confidence": {"type": "number", "minimum": 0, "maximum": 1},
                "items": {
                    "type": "array",
                    "description": "retitle 使用：[{work_id, new_title}]",
                    "items": {
                        "type": "object",
                        "properties": {
                            "work_id": {"type": "integer", "minimum": 1},
                            "new_title": {"type": "string", "minLength": 1},
                        },
                        "required": ["work_id", "new_title"],
                        "additionalProperties": False,
                    },
                },
                "keep_id": {"type": "integer", "minimum": 1, "description": "merge_works 保留的 work_id"},
                "other_ids": {
                    "type": "array",
                    "items": {"type": "integer", "minimum": 1},
                    "description": "merge_works 并入的 work_id 列表",
                },
                "work_ids": {
                    "type": "array",
                    "items": {"type": "integer", "minimum": 1},
                    "description": "remove_from_library 要移除的 work_id 列表",
                },
                "ignore": {"type": "boolean", "default": True, "description": "remove_from_library 是否加入忽略扫描"},
            },
            "required": ["action", "summary", "reason"],
            "additionalProperties": False,
        },
    },
    {
        "name": "propose_storage_move",
        "description": (
            "Tier 3 提案：规划游戏副本搬盘（cold 冷藏到机械盘 / restore 搬回常用盘 / move 移到其他来源目录），"
            "会先调用 storage.plan_moves 校验路径与剩余空间，必须由用户在 GUI 确认后执行。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["cold", "restore", "move"]},
                "copy_ids": {"type": "array", "items": {"type": "integer", "minimum": 1}, "minItems": 1},
                "cold_root": {"type": "string"},
                "target_source_id": {"type": "integer", "minimum": 1},
                "summary": {"type": "string"},
                "reason": {"type": "string", "minLength": 1},
                "confidence": {"type": "number", "minimum": 0, "maximum": 1},
            },
            "required": ["action", "copy_ids", "reason"],
            "additionalProperties": False,
        },
    },
    {
        "name": "propose_organize",
        "description": "Tier 3 提案：规划按「Games\\分类\\品牌\\标题」整理副本目录，必须由用户在 GUI 确认后执行。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "copy_ids": {"type": "array", "items": {"type": "integer", "minimum": 1}, "minItems": 1},
                "source_ids": {"type": "array", "items": {"type": "integer", "minimum": 1}},
                "summary": {"type": "string"},
                "reason": {"type": "string", "minLength": 1},
                "confidence": {"type": "number", "minimum": 0, "maximum": 1},
            },
            "required": ["copy_ids", "reason"],
            "additionalProperties": False,
        },
    },
    {
        "name": "get_work_route",
        "description": (
            "只读查询作品当前保存的剧情路线图与通关打卡进度；"
            "AI 不能直接写入路线图，修改路线图只能调用 propose_route 提交提案并在用户确认后生效。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "work_id": {"type": "integer", "minimum": 1},
            },
            "required": ["work_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "propose_route",
        "description": (
            "Tier 2 提案：提交或更新作品的剧情路线图（route_save）。"
            "路线图只能走提案，绝不直接写入数据库，必须由用户在 GUI 确认后才生效。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "work_id": {"type": "integer", "minimum": 1},
                "graph": {"type": "object", "description": "符合 RouteGraph schema v1 的无环有向图（DAG）对象"},
                "reason": {"type": "string", "minLength": 1},
                "source_label": {"type": "string", "maxLength": 100},
                "spoiler_mode": {"type": "string", "enum": list(routes.SPOILER_MODES)},
                "confidence": {"type": "number", "minimum": 0, "maximum": 1},
            },
            "required": ["work_id", "graph", "reason"],
            "additionalProperties": False,
        },
    },
    {
        "name": "list_proposals",
        "description": "查看 AI 提案队列状态（注意：MCP 侧仅可查询或撤回，不能自我批准执行）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "status": {
                    "type": "string",
                    "enum": ["pending", "applied", "rejected", "cancelled", "stale", "failed", "all"],
                    "default": "pending",
                },
                "kind": {"type": "string"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 50},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "cancel_proposal",
        "description": "撤回一条尚处于 pending 状态的 AI 提案。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "proposal_id": {"type": "string", "minLength": 1},
                "reason": {"type": "string"},
            },
            "required": ["proposal_id"],
            "additionalProperties": False,
        },
    },
]

RESOURCES: list[dict] = [
    {
        "uri": "galpanel://library/summary",
        "name": "Library Summary",
        "description": "库概况、GUI 在线状态、待审提案数及当前写策略。",
        "mimeType": "application/json",
    },
    {
        "uri": "galpanel://profile/taste",
        "name": "Player Taste Profile",
        "description": "默认参数生成的玩家品味画像快照。",
        "mimeType": "application/json",
    },
    {
        "uri": "galpanel://taxonomy",
        "name": "Library Taxonomy",
        "description": "分类/状态枚举、标签组（含画风预设词表）、全量标签与品牌词表。",
        "mimeType": "application/json",
    },
    {
        "uri": "galpanel://proposals/pending",
        "name": "Pending AI Proposals",
        "description": "当前等待用户在 GUI 中审阅确认的 AI 提案列表。",
        "mimeType": "application/json",
    },
]

RESOURCE_TEMPLATES: list[dict] = [
    {
        "uriTemplate": "galpanel://works/{work_id}",
        "name": "Work Dossier",
        "description": "指定 work_id 的完整作品档案。",
        "mimeType": "application/json",
    }
]
