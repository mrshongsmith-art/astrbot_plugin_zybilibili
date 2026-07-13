import asyncio
import os
import re
import shutil
import time
import traceback
import uuid
from collections import OrderedDict
from typing import Any

from astrbot.api import logger
from astrbot.api.all import *
from astrbot.api.event import MessageChain, MessageEventResult
from astrbot.api.message_components import File, Image, Node, Plain

from .bili_client import BiliClient
from .constant import BANNER_PATH
from .data_manager import DataManager
from .renderer import Renderer
from .utils import (
    create_qrcode,
    create_render_data,
    download_image_to_base64,
    image_to_base64,
    is_height_valid,
)

_UNSET = object()


class DynamicListener:
    """
    负责后台轮询检查B站动态和直播，并推送更新。
    """

    def __init__(
        self,
        context: Context,
        data_manager: DataManager,
        bili_client: BiliClient,
        renderer: Renderer,
        cfg: dict,
    ):
        self.context = context
        self.data_manager = data_manager
        self.bili_client = bili_client
        self.renderer = renderer
        self.interval_mins = float(cfg.get("interval_mins", 20))
        self.live_push_interval_mins = max(
            1, float(cfg.get("live_push_interval_mins", 120))
        )
        self.rai = cfg.get("rai", True)
        self.node = cfg.get("node", False)
        self.dynamic_limit = cfg.get("dynamic_limit", 5)
        self.render_cache: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self.render_cache_limit = int(cfg.get("render_cache_limit", 32))
        self.check_concurrency = max(1, int(cfg.get("check_concurrency", 5)))

    async def test_push(self, sub_user: str, uid: int):
        """测试推送直播状态"""
        # 1. 获取直播间信息 (v1)
        live_room = await self.bili_client.get_live_info_by_uids([uid])

        # 构造一个假的 sub_data 用于测试
        sub_data = {
            "uid": uid,
            "is_live": False,  # 假设初始状态为未开播
            "live_start_time": 0,
            "live_open_follower_count": 0,
            "last_live_reminder_ts": 0,
        }

        if not live_room:
            await self.context.send_message(
                sub_user,
                MessageChain().message(
                    f"无法获取 UID {uid} 的直播间信息，可能用户不存在或接口异常。"
                ),
            )
            return

        live_status = live_room.get("live_status", 0)  # 0: 未开播, 1: 直播中, 2: 轮播中

        if live_status == 1:
            # 状态1: 开播提醒 (模拟)
            await self.context.send_message(
                sub_user, MessageChain().message("正在生成【开播】状态卡片...")
            )
            await self._process_live_start(sub_user, sub_data, live_room)

            # 状态2: 直播中 (更新 sub_data 模拟已开播)
            await asyncio.sleep(1)  # 稍作停顿
            sub_data["is_live"] = True
            sub_data["live_start_time"] = int(time.time()) - 3600  # 假设开播1小时
            await self.context.send_message(
                sub_user, MessageChain().message("正在生成【直播中】状态卡片...")
            )
            await self._process_live_ongoing(sub_user, sub_data, live_room)

            # 状态3: 下播 (需要模拟下播状态，但 live_room 还是直播中的数据)
            # 我们可以复用 live_room 数据，但在 process_live_end 里，它会再请求一次 xlive 接口获取点赞等数据
            # 逻辑上是兼容的。
            await asyncio.sleep(1)
            await self.context.send_message(
                sub_user, MessageChain().message("正在生成【下播】状态卡片...")
            )
            await self._process_live_end(sub_user, sub_data, live_room)

        else:
            # 未开播状态
            # 尝试获取用户信息展示简单的卡片
            user_info, _ = await self.bili_client.get_user_info(uid)
            name = user_info.get("name") if user_info else str(uid)

            # 发送单条消息
            await self.context.send_message(
                sub_user,
                MessageChain().message(f"主播: {name} ({uid})\n状态: 【未开播】"),
            )

    async def start(self):
        """启动后台监听循环。"""
        try:
            while True:
                if self.bili_client.credential is None:
                    logger.warning(
                        "Bilibili 凭据未设置，无法获取动态。请使用 /bili_login 登录或在配置中设置 sessdata。"
                    )
                    await asyncio.sleep(60 * self.interval_mins)
                    continue

                all_subs = self.data_manager.get_all_subscriptions()
                grouped_subs = self._group_subscriptions_by_uid(all_subs)
                semaphore = asyncio.Semaphore(self.check_concurrency)
                tasks = []
                for uid, subscriptions in grouped_subs.items():
                    tasks.append(
                        asyncio.create_task(
                            self._safe_check_uid_subscriptions(
                                semaphore, uid, subscriptions
                            )
                        )
                    )

                if tasks:
                    await asyncio.gather(*tasks)

                await asyncio.sleep(60 * self.interval_mins)
        except asyncio.CancelledError:
            logger.info("astrbot_plugin_zybilibili 动态监听任务已停止。")
            raise

    def _group_subscriptions_by_uid(
        self, all_subs: dict[str, list[dict[str, Any]]]
    ) -> dict[int, list[tuple[str, dict[str, Any]]]]:
        grouped: dict[int, list[tuple[str, dict[str, Any]]]] = {}
        for sub_user, sub_list in all_subs.items():
            for sub_data in sub_list:
                if not sub_data.get("enabled", True):
                    continue
                uid = sub_data.get("uid")
                if uid is None:
                    continue
                try:
                    uid_key = int(uid)
                except (TypeError, ValueError):
                    continue
                grouped.setdefault(uid_key, []).append((sub_user, sub_data))
        return grouped

    async def _safe_check_uid_subscriptions(
        self,
        semaphore: asyncio.Semaphore,
        uid: int,
        subscriptions: list[tuple[str, dict[str, Any]]],
    ):
        async with semaphore:
            try:
                await self._check_uid_subscriptions(uid, subscriptions)
            except Exception as e:
                logger.error(
                    f"处理 UID {uid} 的订阅轮询时发生未知错误: {e}\n{traceback.format_exc()}"
                )

    async def _check_uid_subscriptions(
        self,
        uid: int,
        subscriptions: list[tuple[str, dict[str, Any]]],
    ):
        dyn = await self.bili_client.get_latest_dynamics(uid)
        need_live = any(
            "live" not in (sub_data.get("filter_types", []) or [])
            for _, sub_data in subscriptions
        )
        live_room = None
        if need_live:
            live_room = await self.bili_client.get_live_info_by_uids([uid])

        for sub_user, sub_data in subscriptions:
            await self._check_single_up(
                sub_user,
                sub_data,
                dyn=dyn,
                live_room=live_room if need_live else _UNSET,
            )

    async def _check_single_up(
        self,
        sub_user: str,
        sub_data: dict[str, Any],
        dyn: Any = _UNSET,
        live_room: Any = _UNSET,
    ):
        """检查单个订阅的UP主是否有更新。"""
        uid = sub_data.get("uid")
        if not uid:
            return

        # 检查动态更新
        if dyn is _UNSET:
            dyn = await self.bili_client.get_latest_dynamics(uid)
        if dyn:
            result_list = await self._parse_and_filter_dynamics(dyn, sub_data)
            sent = 0
            for render_data, dyn_id in reversed(result_list):
                if render_data:
                    if sent < self.dynamic_limit:
                        sent += 1
                        await self._handle_new_dynamic(sub_user, render_data, dyn_id)
                    await self.data_manager.update_last_dynamic_id(
                        sub_user, uid, dyn_id
                    )

                elif dyn_id:  # 动态被过滤，只更新ID
                    await self.data_manager.update_last_dynamic_id(
                        sub_user, uid, dyn_id
                    )

        # 检查直播状态
        if "live" in sub_data.get("filter_types", []):
            return
        if live_room is _UNSET:
            live_room = await self.bili_client.get_live_info_by_uids([uid])
        if live_room:
            await self._handle_live_status(sub_user, sub_data, live_room)

    def _compose_plain_dynamic(
        self, render_data: dict[str, Any], render_fail: bool = False
    ):
        """转换为纯文本消息链。"""
        name = render_data.get("name")
        summary = render_data.get("summary", "")
        prefix_fail = [Plain("渲染图片失败了 (´;ω;`)\n")] if render_fail else []
        ls = [
            *prefix_fail,
            Plain(f"📣 UP 主 「{name}」 发布了新图文动态:\n"),
            Plain(summary),
        ]
        for pic in render_data.get("image_urls", []):
            ls.append(Image.fromURL(pic))
        return ls

    async def _send_dynamic(
        self, sub_user: str, chain_parts: list, send_node: bool = False
    ):
        # Create independent temporary file copies for each send task to avoid file locking issues
        new_chain_parts = []
        for part in chain_parts:
            if isinstance(part, Image):
                path = part.path
                if not path and part.file and part.file.startswith("file:///"):
                    path = part.file[8:]

                if path and os.path.exists(path):
                    try:
                        dirname = os.path.dirname(path)
                        filename = os.path.basename(path)
                        name, ext = os.path.splitext(filename)
                        new_path = os.path.join(
                            dirname, f"{name}_{uuid.uuid4().hex}{ext}"
                        )
                        shutil.copy2(path, new_path)
                        new_chain_parts.append(Image.fromFileSystem(new_path))
                    except Exception as e:
                        logger.error(f"复制图片失败: {e}")
                        new_chain_parts.append(part)
                else:
                    new_chain_parts.append(part)
            elif isinstance(part, File):
                path = part.file_
                if path and os.path.exists(path):
                    try:
                        dirname = os.path.dirname(path)
                        filename = os.path.basename(path)
                        name, ext = os.path.splitext(filename)
                        new_path = os.path.join(
                            dirname, f"{name}_{uuid.uuid4().hex}{ext}"
                        )
                        shutil.copy2(path, new_path)
                        new_chain_parts.append(File(name=part.name, file=new_path))
                    except Exception as e:
                        logger.error(f"复制文件失败: {e}")
                        new_chain_parts.append(part)
                else:
                    new_chain_parts.append(part)
            else:
                new_chain_parts.append(part)

        chain_parts = new_chain_parts

        if self.node or send_node:
            qqNode = Node(
                uin=0,
                name="AstrBot",
                content=chain_parts,
            )
            await self.context.send_message(
                sub_user, MessageEventResult(chain=[qqNode])
            )
        else:
            await self.context.send_message(
                sub_user, MessageEventResult(chain=chain_parts).use_t2i(False)
            )

    def _cache_render(self, dyn_id: str | None, chain_parts: list, send_node: bool):
        """缓存渲染结果，避免同一动态在不同会话重复渲染。"""
        if not dyn_id:
            return
        self.render_cache[dyn_id] = {"chain": chain_parts, "send_node": send_node}
        while len(self.render_cache) > self.render_cache_limit:
            self.render_cache.popitem(last=False)

    async def _handle_new_dynamic(
        self, sub_user: str, render_data: dict[str, Any], dyn_id: str | None = None
    ):
        """处理并发送新的动态通知。"""
        cached = self.render_cache.get(dyn_id) if dyn_id else None
        if cached:
            await self._send_dynamic(sub_user, cached["chain"], cached["send_node"])
            return

        send_node_flag = self.node
        # 非图文混合模式
        if not self.rai and render_data.get("type") in (
            "DYNAMIC_TYPE_DRAW",
            "DYNAMIC_TYPE_WORD",
        ):
            ls = self._compose_plain_dynamic(render_data)
            await self._send_dynamic(sub_user, ls, send_node_flag)
            self._cache_render(dyn_id, ls, send_node_flag)
            return

        style = None
        if render_data.get("type") in ("DYNAMIC_TYPE_DRAW", "DYNAMIC_TYPE_WORD"):
            style = "draw"

        img_path = await self.renderer.render_dynamic(render_data, style=style)
        if img_path:
            url = render_data.get("url", "")
            name = render_data.get("name", "未知主播")
            ts = render_data.get("pub_ts")
            if ts:
                time_str = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(int(ts)))
            else:
                time_str = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
            dynamic_type_str = render_data.get("dynamic_type_str", "动态")
            text_message = f"{time_str} {name}发布了一条{dynamic_type_str}：{url}"

            if await is_height_valid(img_path):
                ls = [Image.fromFileSystem(img_path)]
            else:
                timestamp = int(time.time())
                filename = f"bilibili_dynamic_{timestamp}.jpg"
                ls = [File(file=img_path, name=filename)]

            ls.append(Plain(f"\n{text_message}"))
            await self._send_dynamic(sub_user, ls, send_node_flag)
            self._cache_render(dyn_id, ls, send_node_flag)
            return

        logger.error("渲染图片失败，尝试发送纯文本消息")
        ls = self._compose_plain_dynamic(render_data, render_fail=True)
        await self._send_dynamic(sub_user, ls, send_node=True)

    async def _handle_live_status(self, sub_user: str, sub_data: dict, live_room: dict):
        """处理并发送直播状态变更通知。"""
        is_live = sub_data.get("is_live", False)
        # live_status: 0：未开播    1：正在直播     2：轮播中
        current_status = live_room.get("live_status", 0)
        uid = sub_data.get("uid")

        if current_status == 1:
            if not is_live:
                await self._process_live_start(sub_user, sub_data, live_room)
            else:
                last_reminder_ts = sub_data.get("last_live_reminder_ts", 0)
                now = int(time.time())
                if now - last_reminder_ts >= self.live_push_interval_mins * 60:
                    logger.info(f"向 {sub_user} 发送 UID {uid} 的直播中提醒。")
                    await self._process_live_ongoing(sub_user, sub_data, live_room)
                    await self.data_manager.update_live_status(
                        sub_user, uid, True, last_live_reminder_ts=now
                    )
        elif current_status != 1 and is_live:
            await self._process_live_end(sub_user, sub_data, live_room)

    async def push_all_live_status(self, sub_user: str):
        subs = [
            sub
            for sub in self.data_manager.get_subscriptions_by_user(sub_user) or []
            if sub.get("enabled", True)
        ]
        count = 0
        for sub in subs:
            uid = sub.get("uid")
            try:
                live_room = await self.bili_client.get_live_info_by_uids([uid])
                if live_room and live_room.get("live_status") == 1:
                    await self._process_live_ongoing(sub_user, sub, live_room)
                    count += 1
            except Exception as e:
                logger.error(f"检查直播状态失败 (UID: {uid}): {e}")

        if count == 0:
            await self.context.send_message(
                sub_user, MessageChain().message("当前没有已订阅的UP主在直播。")
            )

    async def _process_live_start(self, sub_user: str, sub_data: dict, live_room: dict):
        uid = sub_data.get("uid")
        user_info, _ = await self.bili_client.get_user_info(uid)
        relation_info = await self.bili_client.get_relation_info(uid)

        if not user_info:
            user_info = {
                "name": live_room.get("uname", "未知主播"),
                "face": "",
                "sign": "",
            }

        name = user_info.get("name")
        avatar = await download_image_to_base64(user_info.get("face"))
        intro = user_info.get("sign", "")
        follower = relation_info.get("follower", 0) if relation_info else 0

        live_time_val = live_room.get("live_time")
        try:
            live_start_ts = int(live_time_val)
            live_time_str = time.strftime(
                "%Y-%m-%d %H:%M:%S", time.localtime(live_start_ts)
            )
        except (ValueError, TypeError):
            live_time_str = str(live_time_val)
            try:
                live_start_ts = int(
                    time.mktime(time.strptime(live_time_str, "%Y-%m-%d %H:%M:%S"))
                )
            except Exception:
                live_start_ts = int(time.time())

        await self.data_manager.update_live_status(
            sub_user,
            uid,
            True,
            live_start_time=live_start_ts,
            live_open_follower_count=follower,
            last_live_reminder_ts=live_start_ts,
        )

        render_data = await create_render_data()
        cover_base64 = await download_image_to_base64(
            live_room.get("cover_from_user", "")
        )
        if cover_base64:
            render_data["banner"] = cover_base64
        elif BANNER_PATH:
            render_data["banner"] = await image_to_base64(BANNER_PATH)
        else:
            render_data["banner"] = ""

        render_data["name"] = name
        render_data["uid"] = uid
        render_data["avatar"] = avatar
        render_data["title"] = live_room.get("title", "")
        render_data["url"] = f"https://live.bilibili.com/{live_room.get('room_id')}"
        render_data["image_urls"] = []

        area_name = live_room.get("area_v2_name", "未知分区")
        popularity = live_room.get("online", 0)

        # New fields for live card
        render_data["is_live_card"] = True
        render_data["live_status"] = "开播啦"
        render_data["intro"] = intro
        render_data["popularity"] = popularity
        render_data["live_time"] = live_time_str
        render_data["area_name"] = area_name
        render_data["fans"] = follower

        render_data["text"] = (
            f"📣 {name} 开播啦！<br>"
            f"分区: {area_name}<br>"
            f"开播时间: {live_time_str}<br>"
            f"粉丝数: {follower}"
        )
        render_data["qrcode"] = await create_qrcode(render_data["url"])

        trailing_text = f"{name}开播啦，当前粉丝数：{follower}\n{render_data['url']}"
        await self._send_render_result(
            sub_user, render_data, live_room.get("cover_from_user", ""), trailing_text
        )

    async def _process_live_ongoing(
        self, sub_user: str, sub_data: dict, live_room: dict
    ):
        uid = sub_data.get("uid")
        room_id = live_room.get("room_id")
        user_info, _ = await self.bili_client.get_user_info(uid)

        room_info_v1 = await self.bili_client.get_room_info_v1(room_id)
        watched_show = 0
        if room_info_v1:
            watched_show = room_info_v1.get("watched_show", {}).get("num", 0)

        if not user_info:
            user_info = {
                "name": live_room.get("uname", "未知主播"),
                "face": "",
                "sign": "",
            }

        name = user_info.get("name")
        avatar = await download_image_to_base64(user_info.get("face"))
        intro = user_info.get("sign", "")

        live_time_val = live_room.get("live_time")
        try:
            live_start_ts = int(live_time_val)
        except Exception:
            live_start_ts = int(time.time())

        duration = int(time.time()) - live_start_ts
        duration_str = self._format_duration(duration)

        render_data = await create_render_data()
        cover_base64 = await download_image_to_base64(
            live_room.get("cover_from_user", "")
        )
        render_data["banner"] = (
            cover_base64 if cover_base64 else await image_to_base64(BANNER_PATH)
        )

        render_data["name"] = name
        render_data["uid"] = uid
        render_data["avatar"] = avatar
        render_data["title"] = live_room.get("title", "")
        render_data["url"] = f"https://live.bilibili.com/{room_id}"
        render_data["image_urls"] = []

        area_name = live_room.get("area_v2_name", "未知分区")
        popularity = live_room.get("online", 0)

        render_data["is_live_card"] = True
        render_data["live_status"] = "正在直播"
        render_data["intro"] = intro
        render_data["popularity"] = popularity
        render_data["duration"] = duration_str
        render_data["area_name"] = area_name
        render_data["watched_show"] = watched_show

        render_data["text"] = (
            f"📣 {name} 正在直播！<br>"
            f"分区: {area_name}<br>"
            f"直播时长: {duration_str}<br>"
            f"人气: {popularity}<br>"
            f"累计观看: {watched_show}"
        )
        render_data["qrcode"] = await create_qrcode(render_data["url"])

        trailing_text = f"{name}正在直播，目前已播{duration_str}，累计观看人数{watched_show}\n{render_data['url']}"
        await self._send_render_result(
            sub_user, render_data, live_room.get("cover_from_user", ""), trailing_text
        )

    async def _process_live_end(self, sub_user: str, sub_data: dict, live_room: dict):
        uid = sub_data.get("uid")
        room_id = live_room.get("room_id")
        user_info, _ = await self.bili_client.get_user_info(uid)
        relation_info = await self.bili_client.get_relation_info(uid)

        room_info_v1 = await self.bili_client.get_room_info_v1(room_id)
        watched_show = 0
        if room_info_v1:
            watched_show = room_info_v1.get("watched_show", {}).get("num", 0)

        xlive_info = await self.bili_client.get_room_detail_xlive(room_id)
        likes = 0
        if xlive_info:
            likes = xlive_info.get("room_info", {}).get("liked_count", 0)

        if not user_info:
            user_info = {
                "name": live_room.get("uname", "未知主播"),
                "face": "",
                "sign": "",
            }

        name = user_info.get("name")
        avatar = await download_image_to_base64(user_info.get("face"))
        intro = user_info.get("sign", "")
        current_follower = relation_info.get("follower", 0) if relation_info else 0

        start_time = sub_data.get("live_start_time", 0)
        start_follower = sub_data.get("live_open_follower_count", 0)

        try:
            live_start_str = time.strftime(
                "%Y-%m-%d %H:%M:%S", time.localtime(start_time)
            )
        except Exception:
            live_start_str = "未知"

        now = int(time.time())
        duration = now - start_time
        duration_str = self._format_duration(duration)

        follower_change = current_follower - start_follower

        await self.data_manager.update_live_status(sub_user, uid, False)

        render_data = await create_render_data()
        cover_base64 = await download_image_to_base64(
            live_room.get("cover_from_user", "")
        )
        render_data["banner"] = (
            cover_base64 if cover_base64 else await image_to_base64(BANNER_PATH)
        )

        render_data["name"] = name
        render_data["uid"] = uid
        render_data["avatar"] = avatar
        render_data["title"] = live_room.get("title", "")
        render_data["url"] = f"https://live.bilibili.com/{room_id}"
        render_data["image_urls"] = []

        area_name = live_room.get("area_v2_name", "未知分区")

        render_data["is_live_card"] = True
        render_data["live_status"] = "下播啦"
        render_data["intro"] = intro
        render_data["likes"] = likes
        render_data["popularity"] = (
            watched_show  # 使用累计观看人数作为下播时的人气/热度展示
        )
        render_data["live_time"] = live_start_str
        render_data["area_name"] = area_name
        render_data["fans"] = current_follower

        render_data["text"] = (
            f"📣 {name} 下播了！<br>"
            f"分区: {area_name}<br>"
            f"直播时长: {duration_str}<br>"
            f"累计观看: {watched_show}<br>"
            f"粉丝变化: {follower_change}"
        )
        render_data["qrcode"] = await create_qrcode(render_data["url"])

        trailing_text = f"{name}下播了，本次直播时长 {duration_str}，累计观看人数 {watched_show}，粉丝数变化 {follower_change}\n{render_data['url']}"
        await self._send_render_result(
            sub_user, render_data, live_room.get("cover_from_user", ""), trailing_text
        )

    async def _send_render_result(
        self, sub_user, render_data, cover_url, trailing_text=None
    ):
        img_path = await self.renderer.render_dynamic(render_data)
        msg_text = trailing_text if trailing_text else render_data["url"]

        if img_path:
            try:
                await self.context.send_message(
                    sub_user,
                    MessageChain().file_image(img_path).message(msg_text),
                )
                return
            except Exception as e:
                logger.error(f"发送渲染图片失败: {e}")

        fallback_text = render_data.get("text", "").replace("<br>", "\n")
        text = "\n".join(filter(None, fallback_text.split("\n")))
        await self.context.send_message(
            sub_user,
            MessageChain()
            .message(
                "渲染图片失败了 (´;ω;`)"
                if not img_path
                else "发送图片失败，转为纯文本通知"
            )
            .message(text)
            .url_image(cover_url),
        )

    def _format_duration(self, seconds):
        if seconds < 0:
            return "未知"
        m, s = divmod(seconds, 60)
        h, m = divmod(m, 60)
        return f"{h}小时{m}分{s}秒"

    async def _get_dynamic_items(self, dyn: dict, data: dict):
        """获取动态条目列表。"""
        last = data["last"]
        items = dyn["items"]
        recent_ids = data.get("recent_ids", []) or []
        known_ids = {x for x in ([last] + recent_ids) if x}
        new_items = []

        for item in items:
            if "modules" not in item:
                continue
            # 过滤置顶
            if (
                item["modules"].get("module_tag")
                and item["modules"]["module_tag"].get("text") == "置顶"
            ):
                continue

            if item["id_str"] in known_ids:
                break
            new_items.append(item)

        return new_items

    async def _parse_and_filter_dynamics(self, dyn: dict, data: dict):
        """解析动态并根据订阅条件过滤。"""
        filter_types = data.get("filter_types", [])
        filter_regex = data.get("filter_regex", [])
        uid = data.get("uid", "")
        items = await self._get_dynamic_items(dyn, data)
        result_list = []

        if not items:
            result_list.append((None, None))

        for item in items:
            dyn_id = item.get("id_str")
            if not dyn_id:
                continue

            try:
                dynamic_type = item.get("type")

                if dynamic_type == "DYNAMIC_TYPE_FORWARD":
                    if "forward" in filter_types:
                        logger.info(
                            f"动态 {dyn_id} 因订阅过滤类型 {filter_types} 被跳过。"
                        )
                        result_list.append((None, dyn_id))
                        continue

                    try:
                        content_text = item["modules"]["module_dynamic"]["desc"]["text"]
                    except (TypeError, KeyError):
                        content_text = None

                    if content_text and filter_regex:
                        matched = False
                        for regex_pattern in filter_regex:
                            try:
                                if re.search(regex_pattern, content_text):
                                    logger.info(
                                        f"转发动态 {dyn_id} 命中过滤正则 {regex_pattern}。"
                                    )
                                    result_list.append((None, dyn_id))
                                    matched = True
                                    break
                            except re.error:
                                continue
                        if matched:
                            continue

                    render_data = await self.renderer.build_render_data(item)
                    render_data["dynamic_type_str"] = "转发动态"
                    render_data["uid"] = uid
                    render_data["url"] = f"https://t.bilibili.com/{dyn_id}"
                    render_data["qrcode"] = await create_qrcode(render_data["url"])

                    orig_item = item.get("orig")
                    if isinstance(orig_item, dict):
                        render_forward = await self.renderer.build_render_data(
                            orig_item, is_forward=True
                        )
                        if render_forward["image_urls"]:
                            render_forward["image_urls"] = [
                                render_forward["image_urls"][0]
                            ]
                        render_data["forward"] = render_forward

                    result_list.append((render_data, dyn_id))
                    continue

                if dynamic_type in ("DYNAMIC_TYPE_DRAW", "DYNAMIC_TYPE_WORD"):
                    if "draw" in filter_types:
                        logger.info(
                            f"动态 {dyn_id} 因订阅过滤类型 {filter_types} 被跳过。"
                        )
                        result_list.append((None, dyn_id))
                        continue

                    major = (
                        item.get("modules", {})
                        .get("module_dynamic", {})
                        .get("major", {})
                    )
                    if major.get("type") == "MAJOR_TYPE_BLOCKED":
                        logger.info(f"动态 {dyn_id} 已被屏蔽，跳过处理。")
                        result_list.append((None, dyn_id))
                        continue

                    opus = major.get("opus")
                    summary = opus.get("summary") if isinstance(opus, dict) else None
                    if not isinstance(opus, dict) or not isinstance(summary, dict):
                        logger.warning(f"动态 {dyn_id} 的 opus 结构异常，跳过处理。")
                        result_list.append((None, dyn_id))
                        continue

                    summary_text = summary.get("text", "")
                    rich_nodes = summary.get("rich_text_nodes", [])
                    first_text = ""
                    if isinstance(rich_nodes, list) and rich_nodes:
                        first_node = rich_nodes[0]
                        if isinstance(first_node, dict):
                            first_text = str(first_node.get("text", ""))

                    is_lottery = first_text == "互动抽奖"
                    if is_lottery and "lottery" in filter_types:
                        logger.info(f"抽奖动态 {dyn_id} 因过滤配置被跳过。")
                        result_list.append((None, dyn_id))
                        continue

                    if filter_regex:
                        matched = False
                        for regex_pattern in filter_regex:
                            try:
                                if re.search(regex_pattern, summary_text):
                                    logger.info(
                                        f"动态 {dyn_id} 的摘要命中过滤正则 {regex_pattern}。"
                                    )
                                    result_list.append((None, dyn_id))
                                    matched = True
                                    break
                            except re.error:
                                continue
                        if matched:
                            continue

                    render_data = await self.renderer.build_render_data(item)
                    render_data["dynamic_type_str"] = (
                        "互动抽奖动态" if is_lottery else "图文动态"
                    )
                    render_data["uid"] = uid
                    result_list.append((render_data, dyn_id))
                    continue

                if dynamic_type == "DYNAMIC_TYPE_AV":
                    if "video" in filter_types:
                        logger.info(f"视频动态 {dyn_id} 因过滤配置被跳过。")
                        result_list.append((None, dyn_id))
                        continue

                    render_data = await self.renderer.build_render_data(item)
                    render_data["dynamic_type_str"] = "视频动态"
                    render_data["uid"] = uid
                    result_list.append((render_data, dyn_id))
                    continue

                if dynamic_type == "DYNAMIC_TYPE_ARTICLE":
                    if "article" in filter_types:
                        logger.info(f"专栏动态 {dyn_id} 因过滤配置被跳过。")
                        result_list.append((None, dyn_id))
                        continue

                    major = (
                        item.get("modules", {})
                        .get("module_dynamic", {})
                        .get("major", {})
                    )
                    if major.get("type") == "MAJOR_TYPE_BLOCKED":
                        logger.info(f"专栏动态 {dyn_id} 已被屏蔽，跳过处理。")
                        result_list.append((None, dyn_id))
                        continue

                    render_data = await self.renderer.build_render_data(item)
                    render_data["dynamic_type_str"] = "专栏动态"
                    render_data["uid"] = uid
                    result_list.append((render_data, dyn_id))
                    continue

                result_list.append((None, None))
            except Exception as e:
                logger.warning(f"解析动态 {dyn_id} 时发生异常: {e}")
                result_list.append((None, dyn_id))

        return result_list
