"""AstrBot 插件：补全内置 qq_official 适配器 @ 与引用回复的发送能力。

不修改框架文件，仅在事件实例层面包装官方平台事件的 send / send_streaming，
随事件结束自动释放。策略矩阵与实测结论见 enhancer.py 模块注释与 README。
"""

from __future__ import annotations

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star

from .enhancer import SUPPORTED_PLATFORMS, QQOfficialSendEnhancer


class QQEnhancementPlugin(Star):
    """qq_official 发送增强插件。"""

    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.enhancer = QQOfficialSendEnhancer(context, config)

    @filter.platform_adapter_type(
        filter.PlatformAdapterType.QQOFFICIAL | filter.PlatformAdapterType.QQOFFICIAL_WEBHOOK,
        priority=999,
    )
    async def wrap_qqofficial_event(self, event: AstrMessageEvent):
        """在事件进入处理阶段前，为官方平台事件安装增强发送包装。"""
        try:
            if event.get_platform_name() not in SUPPORTED_PLATFORMS:
                return
            self.enhancer.wrap(event)
        except Exception as e:  # noqa: BLE001 - 插件不能阻断官方事件处理
            logger.error(f"[qq_enhance] 包装 qq_official 事件失败: {e}")

    async def terminate(self):
        """无需清理：包装均为事件实例级，随事件结束释放。"""
