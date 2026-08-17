"""qq_official / qq_official_webhook 消息发送增强。

补全内置官方适配器不支持发送 At（@）与 Reply（引用回复）的缺陷。

实现方式：在事件进入处理阶段前，对属于官方平台的事件实例做 **实例级**
send / send_streaming 包装（不修改框架类、不修改框架文件），随事件结束
自动释放。

发送策略与 astrbot_plugin_qq_restapi 的实测结论对齐
（docs/qq_markdown_quote_at_compatibility.md）：

======  ==============================  =====================================
场景    做法                            说明
======  ==============================  =====================================
只有 @  Markdown + 官方 @ 标签          群/单聊 ``<qqbot-at-user id=""/>``，
                                        频道使用原生 ``<@id>`` 格式
只有引用 普通文本 + message_reference    避免 Markdown+引用导致客户端正文重复
引用+@  保留引用、忽略 @（可配置）       Markdown+引用会正文重复；
                                        普通文本中 @ 无法解析
流式    C2C 走原生流式；                 群/频道降级为一次性普通发送，
        群/频道降级为普通发送            可补回被跳过的 @/引用头部
======  ==============================  =====================================
"""

from __future__ import annotations

import copy
import random
import re
from typing import Any
from urllib.parse import unquote

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, MessageChain
from astrbot.api.message_components import At, Plain, Reply

try:
    import botpy.errors
    import botpy.message

    HAS_BOTPY = True
except ImportError:  # pragma: no cover - 官方适配器存在时 botpy 一定可用
    HAS_BOTPY = False

SUPPORTED_PLATFORMS = {"qq_official", "qq_official_webhook"}

WRAP_FLAG = "_qq_official_enhancement_wrapped"
SCENE_FLAG = "_qq_official_enhancement_scene"

# v2（群聊/单聊）官方推荐 @ 标签
TAG_AT_USER_V2 = '<qqbot-at-user id="{qq}" />'
TAG_AT_ALL_V2 = "<qqbot-at-everyone />"
# v1（频道）原生格式
TAG_AT_USER_V1 = "<@{qq}>"
TAG_AT_ALL_V1 = "@everyone"

# V2 场景：群聊/单聊；V1 场景：频道/频道私信
V2_SCENES = ("group", "c2c")

# 全量群消息 payload 中 message_scene.ext 里的 msg_idx（引用 id 更稳）
_MSG_IDX_PATTERN = re.compile(r"(?:^|[?&])msg_idx=([^&]+)")

if HAS_BOTPY:
    _API_ERRORS: tuple[type[BaseException], ...] = (
        botpy.errors.ForbiddenError,
        botpy.errors.MethodNotAllowedError,
        botpy.errors.NotFoundError,
        botpy.errors.SequenceNumberError,
        botpy.errors.ServerError,
    )
else:  # pragma: no cover
    _API_ERRORS = (RuntimeError,)


def _extract_msg_idx(raw_data: Any) -> str:
    """从全量群消息 raw payload 提取 message_scene.ext 中的 msg_idx。"""
    if not isinstance(raw_data, dict):
        return ""
    scene = raw_data.get("message_scene")
    if not isinstance(scene, dict):
        return ""
    ext = scene.get("ext", [])
    if isinstance(ext, str):
        ext = [ext]
    if not isinstance(ext, list):
        return ""
    for item in ext:
        if not isinstance(item, str):
            continue
        matched = _MSG_IDX_PATTERN.search(item)
        if matched:
            return unquote(matched.group(1))
    return ""


def resolve_reference_id(event: AstrMessageEvent, reply_id: Any) -> str | None:
    """决定 message_reference.message_id 的取值。

    优先级（与 qq_restapi 实测结论一致）：
    1. Reply.id 已经是 REFIDX... 前缀 → 直接使用；
    2. 事件 raw payload 中 message_scene.ext 的 msg_idx（全量群消息更稳）；
    3. 兜底：Reply.id（一般为被动回复 msg_id）。
    """
    reply_text = str(reply_id).strip() if reply_id is not None else ""
    if reply_text.startswith("REFIDX"):
        return reply_text
    raw_message = getattr(event.message_obj, "raw_message", None)
    msg_idx = _extract_msg_idx(getattr(raw_message, "raw_data", None))
    if msg_idx:
        return msg_idx
    return reply_text or None


def format_at_tag(component: At, scene: str) -> str:
    """把 AstrBot At/AtAll 组件渲染为对应场景的官方 @ 文本标签。"""
    qq = str(getattr(component, "qq", "") or "").strip()
    if not qq:
        return ""
    if scene in V2_SCENES:
        return TAG_AT_ALL_V2 if qq == "all" else TAG_AT_USER_V2.format(qq=qq)
    return TAG_AT_ALL_V1 if qq == "all" else TAG_AT_USER_V1.format(qq=qq)


def detect_scene(event: AstrMessageEvent) -> str | None:
    """识别官方消息来源场景，无法识别时返回 None（跳过增强）。"""
    if not HAS_BOTPY:
        return None
    source = getattr(event.message_obj, "raw_message", None)
    if source is None:
        return None
    message_types = botpy.message
    if isinstance(source, message_types.GroupMessage):
        return "group"
    if isinstance(source, message_types.C2CMessage):
        return "c2c"
    if isinstance(source, message_types.DirectMessage):
        return "channel_dm"
    if isinstance(source, message_types.Message):
        return "channel"
    return None


def strip_removed_components(chain: list, removed_types) -> list:
    """移除指定类型组件，并在移除 At 时清理框架插入的前导换行。

    框架 ResultDecorateStage 在插入 At 后会给紧随的 Plain 加上 "\n" 前缀；
    当 At 被移除（如 prefer_quote 策略保留引用丢弃 @）时，需要一并剥掉该换行，
    否则正文前会残留一个空行。
    """
    result: list = []
    strip_newline = False
    for comp in chain:
        if isinstance(comp, removed_types):
            if isinstance(comp, At):
                strip_newline = True
            continue
        if strip_newline and isinstance(comp, Plain):
            comp = Plain(text=comp.text.lstrip("\n"))
            strip_newline = False
        result.append(comp)
    return result


class QQOfficialSendEnhancer:
    """qq_official 事件 send/send_streaming 的实例级包装器。"""

    def __init__(self, context: Any, config: dict) -> None:
        self._context = context
        self.enable_at = bool(config.get("enable_at", True))
        self.enable_quote = bool(config.get("enable_quote", True))
        self.force_markdown_when_at = bool(
            config.get("force_markdown_when_at", True),
        )
        # quote_and_at: 引用+@同时存在时的策略
        #   prefer_quote -> 保引用丢 @（默认，实测最稳）
        #   prefer_at    -> 保 @ 丢引用
        self.quote_and_at = str(config.get("quote_and_at", "prefer_quote"))
        self.streaming_fallback = bool(config.get("streaming_fallback", True))
        self.streaming_restore_headers = bool(
            config.get("streaming_restore_headers", True),
        )
        self.debug_log = bool(config.get("debug_log", False))

    # ------------------------------------------------------------------ wrap

    def wrap(self, event: AstrMessageEvent) -> bool:
        """为事件实例安装增强 send / send_streaming，幂等。"""
        if event.get_extra(WRAP_FLAG):
            return False
        scene = detect_scene(event)
        if scene is None:
            return False
        event.set_extra(WRAP_FLAG, True)
        event.set_extra(SCENE_FLAG, scene)

        original_send = event.send
        original_streaming = event.send_streaming
        enhancer = self

        async def enhanced_send(message: MessageChain) -> None:
            await enhancer._send(event, original_send, message, scene)

        async def enhanced_streaming(generator, use_fallback: bool = False) -> None:
            await enhancer._send_streaming(
                event,
                original_send,
                original_streaming,
                generator,
                use_fallback,
                scene,
            )

        event.send = enhanced_send
        event.send_streaming = enhanced_streaming
        return True

    # ------------------------------------------------------------------ send

    async def _send(
        self,
        event: AstrMessageEvent,
        original_send,
        message: MessageChain,
        scene: str,
    ) -> None:
        chain = list(message.chain or [])
        has_reply = any(isinstance(comp, Reply) for comp in chain)
        at_comps = [comp for comp in chain if isinstance(comp, At)]
        has_at = bool(at_comps)

        if not has_reply and not has_at:
            await original_send(message)
            return

        quote_enabled = self.enable_quote and has_reply
        at_enabled = self.enable_at and has_at

        # 引用 + @ 同时存在
        if has_reply and has_at and quote_enabled and at_enabled:
            if self.quote_and_at == "prefer_at":
                logger.info(
                    "[qq_enhance] 回复同时包含引用和 @，按策略保留 @ 并忽略引用: scene=%s",
                    scene,
                )
                quote_enabled = False
            else:
                logger.info(
                    "[qq_enhance] 回复同时包含引用和 @，按策略保留引用并忽略 @ "
                    "(Markdown+引用会导致客户端正文重复): scene=%s",
                    scene,
                )
                at_enabled = False

        if quote_enabled:
            await self._send_with_reference(
                event,
                original_send,
                message,
                chain,
                scene,
            )
            return

        if has_reply and not quote_enabled:
            # 引用被禁用或策略放弃引用 → 剥离 Reply 继续处理 @
            chain = [comp for comp in chain if not isinstance(comp, Reply)]

        if at_enabled:
            await self._send_with_at(
                event,
                original_send,
                message,
                chain,
                scene,
            )
            return

        if has_reply or has_at:
            # 两者均不可用 → 剥离后走原始发送
            await original_send(
                message.derive(
                    strip_removed_components(chain, (Reply, At))
                )
            )
            return

        await original_send(message)

    # ------------------------------------------------------------ at path

    async def _send_with_at(
        self,
        event: AstrMessageEvent,
        original_send,
        message: MessageChain,
        chain: list,
        scene: str,
    ) -> None:
        """@ 路径：把 At 组件内联为官方标签文本，委托原始 send（默认 Markdown 模式）。"""
        new_chain: list = []
        for comp in chain:
            if isinstance(comp, At):
                tag = format_at_tag(comp, scene)
                if tag:
                    new_chain.append(Plain(text=tag))
                continue
            new_chain.append(comp)

        new_message = message.derive(new_chain)
        # 普通文本模式下 @ 标签无法解析；放开为平台默认（Markdown）
        if self.force_markdown_when_at and new_message.use_markdown_ is False:
            logger.info(
                "[qq_enhance] 消息链含 @ 但被强制纯文本，已放开为平台默认(Markdown)发送: scene=%s",
                scene,
            )
            new_message.use_markdown_ = None

        if self.debug_log:
            logger.debug("[qq_enhance] @ 增强发送: scene=%s", scene)
        await original_send(new_message)

    # -------------------------------------------------------- reference path

    async def _send_with_reference(
        self,
        event: AstrMessageEvent,
        original_send,
        message: MessageChain,
        chain: list,
        scene: str,
    ) -> None:
        """引用路径：构造 message_reference 自行调用官方 API 发送。

        引用发送强制普通文本(msg_type=0)，避免 Markdown+引用导致
        QQ 客户端正文重复；同时存在 @ 时按策略忽略（普通文本中
        @ 标签无法解析，只会裸露 ID）。
        """
        reply_comp = next(comp for comp in chain if isinstance(comp, Reply))
        reference_id = resolve_reference_id(event, getattr(reply_comp, "id", None))
        kept = strip_removed_components(chain, (Reply, At))

        if not reference_id:
            logger.warning(
                "[qq_enhance] 无法解析引用消息 ID，降级为普通发送: scene=%s", scene
            )
            await original_send(message.derive(kept))
            return

        parsed = await self._parse_chain(event, message.derive(kept))
        (
            plain_text,
            image_base64,
            image_path,
            record_file_path,
            video_file_source,
            file_source,
            _file_name,
        ) = parsed

        # 视频/文件场景过于边缘，放弃引用改走原始发送，避免复杂度爆炸
        if video_file_source or file_source:
            logger.info(
                "[qq_enhance] 回复包含视频/文件，保留媒体并忽略引用: scene=%s", scene
            )
            await original_send(message.derive(kept))
            return

        if not plain_text and not image_base64 and not image_path and not record_file_path:
            # 内容为空：仅引用本身没有意义，跳过发送
            logger.info("[qq_enhance] 引用回复内容为空，跳过发送: scene=%s", scene)
            return

        reference = {
            "message_id": str(reference_id),
            "ignore_get_message_error": True,
        }

        # v2（群/单聊）与 v1（频道）接口参数不同：v1 不接受 msg_type/msg_seq/media
        payload: dict[str, Any] = {
            "content": plain_text or None,
            "msg_id": event.message_obj.message_id,
            "message_reference": reference,
        }
        if scene in V2_SCENES:
            payload["msg_type"] = 0
            payload["msg_seq"] = random.randint(1, 10000)

        try:
            media = await self._prepare_media(
                event,
                scene,
                image_base64=image_base64,
                record_file_path=record_file_path,
            )
        except Exception as e:  # noqa: BLE001 - 媒体失败必须安全降级
            logger.warning(
                "[qq_enhance] 引用回复的媒体上传失败，降级为纯文本: %s", e
            )
            media = None

        if media is not None:
            payload["media"] = media
            payload["msg_type"] = 7
        elif image_path:
            # 频道/频道私信：本地图片走 file_image 参数
            payload["file_image"] = image_path

        if self.debug_log:
            logger.debug(
                "[qq_enhance] 引用回复发送: scene=%s ref=%s", scene, reference_id
            )

        await self._post_reference_with_fallback(
            event,
            original_send,
            message,
            kept,
            scene,
            payload,
        )

    async def _post_reference_with_fallback(
        self,
        event: AstrMessageEvent,
        original_send,
        message: MessageChain,
        kept_chain: list,
        scene: str,
        payload: dict[str, Any],
    ) -> None:
        """带降级链的引用发送：被动失败→主动；引用失败→去引用。

        所有尝试均失败时向上抛出异常，由框架 RespondStage 记录。
        """

        def _strip(
            base_payload: dict[str, Any],
            keys: tuple[str, ...],
        ) -> dict[str, Any]:
            return {k: v for k, v in base_payload.items() if k not in keys}

        ret = None
        try:
            ret = await self._post_payload(event, scene, payload)
        except _API_ERRORS as first_err:
            logger.info(
                "[qq_enhance] 引用回复发送失败(%s)，尝试降级重发", first_err
            )
            proactive_payload = (
                _strip(payload, ("msg_id",)) if payload.get("msg_id") else payload
            )
            err = first_err
            current = payload
            if proactive_payload is not current:
                try:
                    ret = await self._post_payload(event, scene, proactive_payload)
                    logger.info("[qq_enhance] 已使用主动消息接口完成引用回复")
                except _API_ERRORS as second_err:
                    err = second_err
                    current = proactive_payload
            if current.get("message_reference"):
                try:
                    ret = await self._post_payload(
                        event,
                        scene,
                        _strip(current, ("message_reference",)),
                    )
                    logger.warning(
                        "[qq_enhance] 引用发送失败(%s)，已降级为普通回复(不带引用)", err
                    )
                except _API_ERRORS as third_err:
                    logger.error(
                        "[qq_enhance] 引用回复所有降级尝试均失败: %s", third_err
                    )
                    raise

        if scene == "c2c" and ret is None and payload.get("message_reference"):
            # C2C 场景框架发送方法会吞掉异常并返回 None：补一次去引用重试。
            # 群聊/频道成功但响应体为空时也会返回 None，若同样重试会重复发送，
            # 因此仅对 C2C（None 是明确失败信号）做该降级。
            try:
                ret = await self._post_payload(
                    event,
                    scene,
                    _strip(payload, ("message_reference",)),
                )
                if ret is not None:
                    logger.warning(
                        "[qq_enhance] 引用发送未成功，已降级为普通回复(不带引用)"
                    )
            except _API_ERRORS as e:
                logger.error("[qq_enhance] 引用回复降级重试失败: %s", e)

        # 与框架 _post_send_one 保持一致：发送后触发基类 send 钩子(计数等)
        await AstrMessageEvent.send(event, message.derive(kept_chain))

    async def _post_payload(
        self,
        event: AstrMessageEvent,
        scene: str,
        payload: dict[str, Any],
    ) -> Any:
        source = event.message_obj.raw_message
        if scene == "group":
            return await event.bot.api.post_group_message(
                group_openid=source.group_openid,
                **payload,
            )
        if scene == "c2c":
            # 复用框架自带的 C2C 发送（内含重试与 None 兜底）
            return await event.post_c2c_message(
                openid=source.author.user_openid,
                **payload,
            )
        if scene == "channel":
            return await event.bot.api.post_message(
                channel_id=source.channel_id,
                **payload,
            )
        if scene == "channel_dm":
            return await event.bot.api.post_dms(
                guild_id=source.guild_id,
                **payload,
            )
        raise ValueError(f"unknown scene: {scene}")

    async def _prepare_media(
        self,
        event: AstrMessageEvent,
        scene: str,
        image_base64: str | None,
        record_file_path: str | None,
    ) -> Any | None:
        """按场景准备媒体参数。

        - 群聊/C2C：上传后返回 Media 对象；
        - 频道：本地图片由调用方通过 file_image 传路径（返回 None）。
        """
        if scene not in V2_SCENES:
            return None

        image_type = getattr(type(event), "IMAGE_FILE_TYPE", 1)
        voice_type = getattr(type(event), "VOICE_FILE_TYPE", 3)

        if image_base64:
            upload_image = getattr(
                event, "upload_group_and_c2c_image", None
            )
            if upload_image is None:
                logger.warning("[qq_enhance] 当前事件不支持图片上传，忽略图片")
                return None
            kwargs = (
                {"openid": event.message_obj.raw_message.author.user_openid}
                if scene == "c2c"
                else {"group_openid": event.message_obj.raw_message.group_openid}
            )
            return await upload_image(image_base64, image_type, **kwargs)

        if record_file_path:
            upload_media = getattr(
                event, "upload_group_and_c2c_media", None
            )
            if upload_media is None:
                logger.warning("[qq_enhance] 当前事件不支持媒体上传，忽略语音")
                return None
            kwargs = (
                {"openid": event.message_obj.raw_message.author.user_openid}
                if scene == "c2c"
                else {"group_openid": event.message_obj.raw_message.group_openid}
            )
            return await upload_media(record_file_path, voice_type, **kwargs)

        return None

    @staticmethod
    async def _parse_chain(event: AstrMessageEvent, message: MessageChain):
        """优先复用框架官方解析，失败时退化为纯文本拼接。"""
        parse_fn = getattr(type(event), "_parse_to_qqofficial", None)
        if parse_fn is not None:
            try:
                return await parse_fn(message)
            except Exception as e:  # noqa: BLE001 - 兼容不同框架版本
                logger.warning("[qq_enhance] 框架消息解析失败，退化为纯文本: %s", e)
        text = "".join(
            comp.text for comp in (message.chain or []) if isinstance(comp, Plain)
        )
        return (text, None, None, None, None, None, None)

    # -------------------------------------------------------- streaming path

    async def _send_streaming(
        self,
        event: AstrMessageEvent,
        original_send,
        original_streaming,
        generator,
        use_fallback: bool,
        scene: str,
    ) -> None:
        if scene == "c2c" or not self.streaming_fallback:
            # C2C 原生流式由框架处理（无引用/@能力），其余场景可配置关闭降级
            if scene != "c2c" and not self.streaming_fallback:
                logger.debug(
                    "[qq_enhance] 已关闭流式降级，沿用框架流式行为: scene=%s", scene
                )
            await original_streaming(generator, use_fallback)
            return

        # 群聊/频道：降级为一次性普通发送，走增强 send，可补回 @ / 引用头部。
        # （框架对流式输出跳过结果装饰阶段，@/引用头部本会丢失）
        logger.debug(
            "[qq_enhance] 流式输出降级为普通发送以支持 @/引用: scene=%s", scene
        )
        components: list = []
        use_t2i: bool | None = None
        use_markdown: bool | None = None
        chain_type: str | None = None
        captured = False

        try:
            async for chain in generator:
                if chain is None:
                    continue
                if not captured:
                    use_t2i = chain.use_t2i_
                    use_markdown = chain.use_markdown_
                    chain_type = chain.type
                    captured = True
                if getattr(chain, "type", None) == "break":
                    # 工具调用分段信号，不携带内容
                    continue
                for comp in chain.chain or []:
                    if isinstance(comp, Plain):
                        components.append(Plain(text=comp.text))
                    else:
                        components.append(copy.deepcopy(comp))
        except Exception as e:  # noqa: BLE001 - 与框架一致，异常时丢弃不完整输出
            logger.error("[qq_enhance] 流式降级发送出错，已丢弃本次输出: %s", e)
            return

        if not components:
            return

        if self.streaming_restore_headers:
            components = self._restore_streaming_headers(event, components)

        final = MessageChain(
            chain=components,
            use_t2i_=use_t2i,
            use_markdown_=use_markdown,
            type=chain_type,
        )
        await self._send(event, original_send, final, scene)

    def _restore_streaming_headers(
        self,
        event: AstrMessageEvent,
        components: list,
    ) -> list:
        """补回结果装饰阶段因流式而被跳过的 @ / 引用头部。

        与框架 ResultDecorateStage 保持一致：最终顺序为
        [Reply, At, "\n"+Plain, ...]。
        """
        settings = self._platform_settings()
        message_id = event.message_obj.message_id
        headers: list = []

        if settings.get("reply_with_mention") and not event.is_private_chat():
            headers.append(
                At(qq=event.get_sender_id(), name=event.get_sender_name())
            )
            # 与框架一致：At 后若是文本则补一个换行
            if components and isinstance(components[0], Plain):
                components[0] = Plain(text="\n" + components[0].text)

        if settings.get("reply_with_quote") and message_id:
            headers.insert(0, Reply(id=message_id))

        if not headers:
            return components
        return headers + components

    def _platform_settings(self) -> dict:
        try:
            config = self._context.get_config()
            settings = config.get("platform_settings", {})
            return settings if isinstance(settings, dict) else {}
        except Exception:  # noqa: BLE001 - 配置读取失败时使用空配置
            return {}
