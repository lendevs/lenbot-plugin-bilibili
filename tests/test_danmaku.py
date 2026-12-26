import asyncio
import json
import sys
import unittest
import zlib
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock, Mock, patch
from zoneinfo import ZoneInfo

import tomllib
from bilibili_plugin import danmaku as dm
from bilibili_plugin.danmaku import (
    Batcher,
    Danmaku,
    owner_message,
    packet,
    packets,
    scope_for,
)
from bilibili_plugin.live_protocol import Subscription
from len_bot.plugin import Mention, Text

ROOM = {"uid": 101, "room_id": 202, "name": "测试主播", "scenes": ["onebot:group:10001"]}
TZ = ZoneInfo("Asia/Shanghai")
MIDNIGHT = datetime(2026, 12, 26, tzinfo=TZ).timestamp()


def event(uid, id="event-1", text="大家晚上好", at=MIDNIGHT):
    meta = [None] * 16
    meta[4] = int(at * 1000)
    meta[15] = {"extra": json.dumps({"id_str": id})}
    return {"cmd": "DANMU_MSG:4:0:2:2:2:0", "info": [meta, text, [uid, "测试主播"]]}


class PolicyTests(unittest.TestCase):
    def test_opt_in_by_room(self):
        self.assertFalse(Subscription(**ROOM).danmaku)
        self.assertFalse(Subscription(**ROOM).danmaku_first_at_all)
        self.assertTrue(Subscription(**ROOM, danmaku=True).danmaku)
        self.assertTrue(Subscription(**ROOM, danmaku=True, danmaku_first_at_all=True).danmaku_first_at_all)

    def test_only_uid_not_name(self):
        self.assertIsNone(owner_message(event(1), ROOM["uid"]))
        self.assertIsNone(owner_message(event(0), ROOM["uid"]))
        self.assertIsNone(owner_message(event(str(ROOM["uid"])), ROOM["uid"]))
        self.assertIsNone(owner_message(dict(event(ROOM["uid"]), cmd="RECALL_DANMU_MSG"), ROOM["uid"]))
        self.assertEqual(
            owner_message(event(ROOM["uid"]), ROOM["uid"]), Danmaku("大家晚上好", "event-1", MIDNIGHT)
        )

    def test_calendar_and_live_scope(self):
        offline = NS(room=NS(live_status=0), started_at=None)
        replay = NS(room=NS(live_status=2), started_at=None)
        live = NS(room=NS(live_status=1), started_at=datetime.fromtimestamp(MIDNIGHT - 3600, TZ))
        self.assertEqual(scope_for(offline, MIDNIGHT - 1), "day:2026-12-25")
        self.assertEqual(scope_for(replay, MIDNIGHT), "day:2026-12-26")
        self.assertEqual(scope_for(live, MIDNIGHT - 1), scope_for(live, MIDNIGHT + 1))

    def test_first_and_fixed_two_minute_window(self):
        state = Batcher({})
        self.assertTrue(state.offer("day:a", Danmaku("首条", "1", MIDNIGHT), 0))
        self.assertFalse(state.offer("day:a", Danmaku("第二句", "2", MIDNIGHT + 5), 5))
        self.assertFalse(state.offer("day:a", Danmaku("第三句", "3", MIDNIGHT + 119), 119))
        self.assertEqual(state.ready(119.99), [])
        self.assertEqual(state.ready(120), [("day:a", ["第二句", "第三句"], 0)])
        self.assertEqual(state.ready(121), [])

    def test_restart_reconnect_and_same_day_down(self):
        state = Batcher({})
        self.assertTrue(state.offer("day:a", Danmaku("相同原文", "event-1", MIDNIGHT), 0))
        state = Batcher(state.persisted())
        self.assertFalse(state.offer("day:a", Danmaku("相同原文", "event-1", MIDNIGHT), 1))
        self.assertTrue(state.offer("live:456", Danmaku("相同原文", "event-2", MIDNIGHT + 2), 2))
        self.assertFalse(state.offer("day:a", Danmaku("相同原文", "event-3", MIDNIGHT + 3), 3))
        self.assertTrue(state.offer("day:b", Danmaku("第二天", "event-4", MIDNIGHT + 4), 4))
        self.assertEqual(state.ready(123), [("day:a", ["相同原文"], 0)])

    def test_protocol_and_corruption(self):
        body = json.dumps(event(ROOM["uid"])).encode()
        frame = packet(3, b"1234") + packet(5, zlib.compress(packet(5, body, version=0)), version=2)
        self.assertEqual(list(packets(frame)), [(3, b"1234"), (5, body)])
        for broken in (b"a", packet(5, b"bad", version=2), packet(5, b"x")[:-1]):
            with self.assertRaises(ValueError):
                list(packets(broken))


class Fixture:
    def __init__(self):
        self.item = Subscription(
            **{**ROOM, "scenes": ["onebot:group:10001", "onebot:group:10002", "onebot:private:20001"]},
            danmaku=True,
        )
        self.scenes = ("onebot:group:10001", "onebot:private:20001", "onebot:group:10003")
        self.sent = asyncio.Queue()
        self.parts_sent = asyncio.Queue()
        self.send_statuses = []
        self.stream = asyncio.Queue()
        self.saved = {}
        self.errors = []
        self.when = MIDNIGHT
        self.current = NS(
            url="https://live.bilibili.com/202", room=NS(room_id=202, live_status=0), started_at=None
        )
        self.feature = dm.DanmakuFeature()
        f = self.feature
        f.ctx = self
        f.rooms = [self.item]
        f.targets = lambda item: tuple(x for x in item.scenes if x in self.scenes)
        f.sample = self.sample
        f.report = lambda where, error: self.errors.append((where, str(error)))
        f._init_danmaku(self)
        self.config = {"account_read_enabled": True, "account_uid": 80, "sessdata": "fake", "buvid3": ""}

    async def sample(self, item):
        return self.current

    async def get_kv(self, key, default):
        return self.saved.get(key, default)

    async def set_kv(self, key, value):
        self.saved[key] = value

    def now(self):
        return self.when

    def start_task(self, name, coro):
        return asyncio.create_task(coro)

    async def send(self, scene, text):
        self.sent.put_nowait((scene, text))
        return NS(status="simulated")

    async def send_parts(self, scene, parts):
        self.parts_sent.put_nowait((scene, parts))
        body = "\n".join(part.text for part in parts if isinstance(part, Text))
        self.sent.put_nowait((scene, body))
        status = self.send_statuses.pop(0) if self.send_statuses else "simulated"
        return NS(status=status, report="fake failure")

    async def listen(self, item, real_id, cfg, ready):
        ready()
        while True:
            yield await self.stream.get()

    def offer(self, text, key):
        self.stream.put_nowait(dm.Danmaku(text, key, self.when))

    async def receive(self):
        return await asyncio.wait_for(self.sent.get(), 1)

    def run_room(self):
        return asyncio.create_task(self.feature._danmaku_room(self.item, self.feature._danmaku_credentials()))


class IntegrationTests(unittest.IsolatedAsyncioTestCase):
    def test_panel_manifest_supports_existing_settings(self):
        p = Path(dm.__file__).parent
        manifest = tomllib.loads((p / "plugin.toml").read_text("utf-8"))
        fields = manifest["config"]["rooms"]["fields"]
        for key in ("danmaku", "danmaku_first_at_all"):
            self.assertEqual(fields[key]["type"], "boolean")
            self.assertIs(fields[key]["default"], False)

    async def test_stream_requires_ack_and_filters_viewers(self):
        room = NS(get_room_id=AsyncMock(return_value=202), get_danmu_info=AsyncMock(return_value={
            "token": "fixture", "host_list": [{"host": "test.chat.bilibili.com", "wss_port": 443}],
        }))
        sdk = NS(Credential=lambda **kwargs: NS(**kwargs), live=NS(LiveRoom=lambda *a, **kw: room))
        network = NS(get_buvid=AsyncMock(return_value=("fixture", "")))
        ws = NS(send=AsyncMock(), recv=AsyncMock(side_effect=[
            packet(5, json.dumps(event(101, "before")).encode()),
            packet(8, b'{"code":0}'),
            packet(5, json.dumps(event(102, "viewer")).encode()) +
            packet(5, json.dumps(event(101, "owner")).encode()),
        ]))
        connection = MagicMock()
        connection.__aenter__.return_value = ws
        ready = Mock()
        with patch.dict(sys.modules, {"bilibili_api": sdk, "bilibili_api.utils.network": network}), \
                patch("websockets.asyncio.client.connect", return_value=connection):
            stream = dm.room_events(Subscription(**ROOM), 202, Fixture().config, ready)
            try:
                message = await anext(stream)
                self.assertEqual(message.id, "owner")
                ready.assert_called_once()
            finally:
                await stream.aclose()

    async def test_immediate_batch_and_delivery_targets(self):
        fx = Fixture()
        with patch.object(dm, "room_events", fx.listen), patch.object(dm, "BATCH_SECONDS", 0.1):
            task = fx.run_room()
            try:
                fx.offer("第一条", "1")
                scene, text = await fx.receive()
                self.assertEqual(scene, "onebot:group:10001")
                self.assertIn("\n第一条\n", text)
                fx.offer("重复包不能再发", "1")
                fx.offer("原文 A", "2")
                fx.offer("原文 A", "3")
                self.assertTrue(fx.sent.empty())
                scene, text = await fx.receive()
                self.assertEqual(scene, "onebot:group:10001")
                self.assertIn("\n1. 原文 A\n2. 原文 A\n", text)
                self.assertNotIn("重复包", text)
                self.assertFalse(fx.errors)
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    async def test_live_and_day_scopes_independent_across_restart(self):
        fx = Fixture()
        with patch.object(dm, "room_events", fx.listen), patch.object(dm, "BATCH_SECONDS", 0.10):
            task = fx.run_room()
            try:
                fx.offer("当天首条", "1")
                self.assertIn("当天首条", (await fx.receive())[1])
                fx.stream.put_nowait(None)
                fx.current.room.live_status = 1
                fx.current.started_at = datetime.fromtimestamp(MIDNIGHT, TZ)
                fx.offer("本场首条", "2")
                self.assertIn("本场首条", (await fx.receive())[1])
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            task = fx.run_room()
            try:
                fx.current.room.live_status = 0
                fx.current.started_at = None
                fx.offer("不得重播", "2")
                fx.offer("同天再发", "3")
                with self.assertRaises(TimeoutError):
                    await asyncio.wait_for(fx.sent.get(), 0.03)
                self.assertIn("同天再发", (await fx.receive())[1])
                fx.when += 86400
                fx.offer("次日首条", "4")
                self.assertIn("次日首条", (await fx.receive())[1])
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    async def test_opt_in_mentions_only_immediate_first_danmaku(self):
        fx = Fixture()
        fx.item = Subscription(**{**fx.item.model_dump(), "danmaku_first_at_all": True})
        fx.feature.rooms = [fx.item]
        with patch.object(dm, "room_events", fx.listen), patch.object(dm, "BATCH_SECONDS", 0.05):
            task = fx.run_room()
            try:
                fx.offer("当天首条", "first")
                scene, parts = await asyncio.wait_for(fx.parts_sent.get(), 1)
                self.assertEqual(scene, "onebot:group:10001")
                self.assertEqual(parts[0], Mention("all"))
                self.assertTrue(any(isinstance(part, Text) and "当天首条" in part.text for part in parts))

                fx.offer("合并后唯一一条", "batched")
                scene, parts = await asyncio.wait_for(fx.parts_sent.get(), 1)
                self.assertEqual(scene, "onebot:group:10001")
                self.assertNotIn(Mention("all"), parts)
                self.assertTrue(any(isinstance(part, Text) and "合并后唯一一条" in part.text for part in parts))
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    async def test_first_mention_falls_back_only_on_confirmed_failure(self):
        fx = Fixture()
        fx.item = Subscription(**{**fx.item.model_dump(), "danmaku_first_at_all": True})
        fx.feature.rooms = [fx.item]
        fx.send_statuses = ["failed", "simulated"]
        with patch.object(dm, "room_events", fx.listen):
            task = fx.run_room()
            try:
                fx.offer("可降级首条", "first")
                _, attempted = await asyncio.wait_for(fx.parts_sent.get(), 1)
                _, fallback = await asyncio.wait_for(fx.parts_sent.get(), 1)
                self.assertEqual(attempted[0], Mention("all"))
                self.assertNotIn(Mention("all"), fallback)
                await asyncio.sleep(0)
                self.assertTrue(fx.parts_sent.empty())
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    async def test_first_mention_does_not_retry_after_target_or_login_is_revoked(self):
        for revoked in ("target", "login", "switch"):
            with self.subTest(revoked=revoked):
                await self._check_revoked_mention(revoked)

    async def _check_revoked_mention(self, revoked):
        fx = Fixture()
        fx.item = Subscription(**{**fx.item.model_dump(), "danmaku_first_at_all": True})
        fx.feature.rooms = [fx.item]
        reported = asyncio.Event()
        fx.feature.report = lambda *_: reported.set()

        async def revoke(scene, parts):
            if revoked == "target":
                fx.scenes = ()
            elif revoked == "switch":
                fx.config["account_uid"] += 1
            else:
                fx.config["account_read_enabled"] = False
            return NS(status="failed")

        fx.send_parts = AsyncMock(side_effect=revoke)
        with patch.object(dm, "room_events", fx.listen):
            task = fx.run_room()
            try:
                fx.offer("test", "first")
                await asyncio.wait_for(reported.wait(), 1)
                fx.send_parts.assert_awaited_once()
                self.assertEqual(fx.send_parts.await_args.args[1][0], Mention("all"))
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    async def test_existing_live_mention_switch_is_independent(self):
        fx = Fixture()
        fx.item = Subscription(**{**fx.item.model_dump(), "at_all": True})
        fx.feature.rooms = [fx.item]
        with patch.object(dm, "room_events", fx.listen):
            task = fx.run_room()
            try:
                fx.offer("不应被开播提醒选项影响", "first")
                _, parts = await asyncio.wait_for(fx.parts_sent.get(), 1)
                self.assertNotIn(Mention("all"), parts)
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    async def test_unconfirmed_mention_is_not_retried(self):
        fx = Fixture()
        fx.item = Subscription(**{**fx.item.model_dump(), "danmaku_first_at_all": True})
        fx.feature.rooms = [fx.item]
        fx.send_statuses = ["unconfirmed"]
        with patch.object(dm, "room_events", fx.listen):
            task = fx.run_room()
            try:
                fx.offer("未确认不重发", "first")
                _, parts = await asyncio.wait_for(fx.parts_sent.get(), 1)
                self.assertEqual(parts[0], Mention("all"))
                await asyncio.sleep(0)
                self.assertTrue(fx.parts_sent.empty())
                self.assertEqual(len(fx.errors), 1)
                self.assertIn("unconfirmed", fx.errors[0][1])
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    async def test_when_all_targets_closed_then_no_dial(self):
        fx = Fixture()
        fx.scenes = ("onebot:private:20001", "onebot:group:10003")
        await fx.feature._start_danmaku()
        try:
            await asyncio.sleep(0)
            self.assertEqual(fx.feature._danmaku_rooms, {})
        finally:
            await fx.feature._stop_danmaku()

    async def test_stop_cancels_room_and_does_not_flush_to_group(self):
        fx = Fixture()
        with patch.object(dm, "room_events", fx.listen):
            await fx.feature._start_danmaku()
            fx.offer("即时首条", "1")
            self.assertIn("即时首条", (await fx.receive())[1])
            fx.offer("不是实时消息", "2")
            await fx.feature._stop_danmaku()
            self.assertEqual(fx.feature._danmaku_rooms, {})
            self.assertTrue(fx.sent.empty())


if __name__ == "__main__":
    unittest.main()
