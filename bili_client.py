import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

from bilibili_api import Credential, live, user
from bilibili_api.utils.network import Api

from astrbot.api import logger

RETRY_TIMES = 3
RETRY_DELAY_SECONDS = 60


class BiliClient:
    """
    负责所有与 Bilibili API 的交互。
    """

    def __init__(
        self,
        sessdata: str | None = None,
        credential_dict: dict[str, Any] | None = None,
    ) -> None:
        """
        初始化 Bilibili API 客户端。
        """
        self.credential = None
        if credential_dict:
            self.credential = Credential(**credential_dict)
        elif sessdata:
            self.credential = Credential(sessdata=sessdata)
        else:
            logger.warning("未提供 SESSDATA 或 凭据，部分需要登录的API可能无法使用。")

    def set_credential(self, credential_dict: dict[str, Any]) -> None:
        """
        设置凭据。
        """
        self.credential = Credential(**credential_dict)

    def get_credential_dict(self) -> dict[str, Any] | None:
        """
        获取当前凭据的字典形式。
        """
        if not self.credential:
            return None
        return {
            "sessdata": self.credential.sessdata,
            "bili_jct": self.credential.bili_jct,
            "buvid3": self.credential.buvid3,
            "buvid4": self.credential.buvid4,
            "dedeuserid": self.credential.dedeuserid,
            "ac_time_value": self.credential.ac_time_value,
        }

    @staticmethod
    def _retry_message(action: str, identifier: str, attempt: int) -> str:
        next_attempt = attempt + 2
        return f"{action}失败 ({identifier})，将在 {RETRY_DELAY_SECONDS} 秒后进行第 {next_attempt} 次重试。"

    async def check_credential(self) -> bool:
        """
        检查凭据是否有效。
        """
        if not self.credential:
            return False
        return await self.credential.check_valid()

    async def refresh_credential(self) -> bool:
        """
        刷新凭据。
        """
        if not self.credential:
            return False
        try:
            if await self.credential.check_refresh():
                await self.credential.refresh()
                return True
        except Exception as e:
            logger.error(f"刷新凭据失败: {e}")
        return False

    async def start_refresh(
        self,
        on_refreshed: Callable[[dict[str, Any] | None], Awaitable[None]] | None = None,
    ):
        """
        定时刷新凭据的循环。
        :param on_refreshed: 刷新成功后的异步回调函数，接收新的凭据字典。
        """
        if (
            not self.credential
            or not self.credential.sessdata
            or not self.credential.bili_jct
        ):
            return

        while True:
            try:
                if self.credential:
                    if await self.credential.check_refresh():
                        await self.credential.refresh()
                        logger.info("Bilibili 凭据已自动刷新。")
                        if on_refreshed:
                            await on_refreshed(self.get_credential_dict())
            except Exception:
                # logger.error(f"自动刷新 Bilibili 凭据失败: {e}")
                pass

            # 每 1 小时检查一次
            await asyncio.sleep(3600)

    async def get_user(self, uid: int) -> user.User:
        """
        根据UID获取一个 User 对象。
        """
        return user.User(uid=uid, credential=self.credential)

    async def get_latest_dynamics(self, uid: int) -> dict[str, Any] | None:
        """
        获取用户的最新动态。
        """
        for i in range(RETRY_TIMES):
            try:
                u: user.User = await self.get_user(uid)
                return await u.get_dynamics_new()
            except Exception as e:
                if i == RETRY_TIMES - 1:
                    logger.error(f"获取用户动态失败 (UID: {uid}): {e}")
                    return None
                logger.warning(
                    f"获取用户动态失败 (UID: {uid}): {e}。"
                    f"{self._retry_message('获取用户动态', f'UID: {uid}', i)}"
                )
                await asyncio.sleep(RETRY_DELAY_SECONDS)
        return None

    async def get_live_info(self, uid: int) -> dict[str, Any] | None:
        """
        获取用户的直播间信息。
        DEPRECATED: 该方法已弃用，据反馈易引起412错误
        """
        try:
            u: user.User = await self.get_user(uid)
            # 上游接口同u.get_user_info，即"https://api.bilibili.com/x/space/wbi/acc/info"，412的诱因
            return await u.get_live_info()
        except Exception as e:
            logger.error(f"获取直播间信息失败 (UID: {uid}): {e}")
            return None

    async def get_live_info_by_uids(self, uids: list[int]) -> dict[str, Any] | None:
        API_CONFIG = {
            "url": "https://api.live.bilibili.com/room/v1/Room/get_status_info_by_uids",
            "method": "GET",
            "verify": False,
            "params": {"uids[]": "list<int>: 主播uid列表"},
            "comment": "通过主播uid列表获取直播间状态信息（是否在直播、房间号等）",
        }
        params: dict[str, list[int]] = {"uids[]": uids}

        for i in range(RETRY_TIMES):
            try:
                resp = (
                    await Api(**API_CONFIG, no_csrf=True).update_params(**params).result
                )
                if not isinstance(resp, dict) or not resp:
                    return None
                primary_uid = str(uids[0]) if uids else ""
                live_room = resp.get(primary_uid) or next(iter(resp.values()))
                return live_room
            except Exception as e:
                if i == RETRY_TIMES - 1:
                    logger.error(f"获取直播间状态信息失败 (UIDs: {uids}): {e}")
                    return None
                logger.warning(
                    f"获取直播间状态信息失败 (UIDs: {uids}): {e}。"
                    f"{self._retry_message('获取直播间状态信息', f'UIDs: {uids}', i)}"
                )
                await asyncio.sleep(RETRY_DELAY_SECONDS)
        return None

    async def get_room_info_v1(self, room_id: int) -> dict[str, Any] | None:
        """
        获取直播间信息 (v1)，包含 cumulative viewers (watched_show)
        """
        for i in range(RETRY_TIMES):
            try:
                room = live.LiveRoom(
                    room_display_id=room_id, credential=self.credential
                )
                return await room.get_room_info()
            except Exception as e:
                if i == RETRY_TIMES - 1:
                    logger.error(f"获取直播间信息(v1)失败 (RoomID: {room_id}): {e}")
                    return None
                logger.warning(
                    f"获取直播间信息(v1)失败 (RoomID: {room_id}): {e}。"
                    f"{self._retry_message('获取直播间信息(v1)', f'RoomID: {room_id}', i)}"
                )
                await asyncio.sleep(RETRY_DELAY_SECONDS)
        return None

    async def get_room_detail_xlive(self, room_id: int) -> dict[str, Any] | None:
        """
        获取直播间详细信息 (xlive)，包含点赞数 (liked_count)
        """
        API_CONFIG = {
            "url": "https://api.live.bilibili.com/xlive/web-room/v1/index/getInfoByRoom",
            "method": "GET",
            "verify": False,
            "params": {"room_id": "int: 房间号"},
        }
        for i in range(RETRY_TIMES):
            try:
                resp = (
                    await Api(**API_CONFIG, no_csrf=True)
                    .update_params(room_id=room_id)
                    .result
                )
                if isinstance(resp, dict):
                    return resp
                return None
            except Exception as e:
                if i == RETRY_TIMES - 1:
                    logger.error(
                        f"获取直播间详细信息(xlive)失败 (RoomID: {room_id}): {e}"
                    )
                    return None
                logger.warning(
                    f"获取直播间详细信息(xlive)失败 (RoomID: {room_id}): {e}。"
                    f"{self._retry_message('获取直播间详细信息(xlive)', f'RoomID: {room_id}', i)}"
                )
                await asyncio.sleep(RETRY_DELAY_SECONDS)
        return None

    @staticmethod
    def _extract_error_code(exc: Exception) -> int | None:
        payload = exc.args[0] if exc.args else None
        if isinstance(payload, dict):
            code = payload.get("code")
            if isinstance(code, int):
                return code
        return None

    async def get_user_info(self, uid: int) -> tuple[dict[str, Any] | None, str]:
        """
        获取用户的基本信息。
        """
        for i in range(RETRY_TIMES):
            try:
                u: user.User = await self.get_user(uid)
                info = await u.get_user_info()
                return info, ""
            except Exception as e:
                code = self._extract_error_code(e)
                if code == -404:
                    logger.warning(f"无法找到用户 (UID: {uid})")
                    return None, "啥都木有 (´;ω;`)"
                elif i == RETRY_TIMES - 1:
                    logger.error(f"获取用户信息失败 (UID: {uid}): {e}")
                    return None, f"获取 UP 主信息失败: {str(e)}"
                logger.warning(
                    f"获取用户信息失败 (UID: {uid}): {e}。"
                    f"{self._retry_message('获取用户信息', f'UID: {uid}', i)}"
                )
                await asyncio.sleep(RETRY_DELAY_SECONDS)
        return None, "获取 UP 主信息失败"

    async def get_relation_info(self, uid: int) -> dict[str, Any] | None:
        """
        获取用户关系信息（粉丝数等）。
        """
        try:
            u: user.User = await self.get_user(uid)
            return await u.get_relation_info()
        except Exception as e:
            logger.error(f"获取用户关系信息失败 (UID: {uid}): {e}")
            return None
