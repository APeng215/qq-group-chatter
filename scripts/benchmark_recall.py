"""Run via python -m scripts.benchmark_recall with a cached BGE model. Synthetic data only."""

import asyncio
import collections
import contextlib
import logging
import os
import tempfile
import time

if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp, contextlib.chdir(tmp):
        os.environ.update(
            MEM0_DIR=tmp,
            MEM0_TELEMETRY="false",
            DEEPSEEK_API_KEY="test",
            HF_HUB_OFFLINE="1",
        )
        logging.disable(logging.WARNING)
        from qq_group_chatter.app import create_default_conversation_archive_service
        from qq_group_chatter.models import (
            ChatMessage,
            build_group_conversation_context,
        )

        async def run():
            svc = create_default_conversation_archive_service()
            print("limit", svc._max_messages_per_conversation, flush=True)
            await svc.start()
            try:
                ctx = build_group_conversation_context(
                    group_id=123,
                    user_id=789,
                    message_id="next",
                    nickname="小青",
                    timestamp=time.time(),
                )
                import math
                import statistics as st

                names = "青柠 云雀 海棠 星河 流萤 南风 青梅 暮雪 白露 夏至 月牙 浅蓝".split()
                docs = []
                cases = []
                for i, name in enumerate(names):
                    for j in range(10):
                        code = str(34780 + (i * 10 + j) * 13 % 120)
                        if j == 3:
                            cases.append(
                                ("id", code + "那次分组谁领队", str(len(docs)))
                            )
                        docs.append(f"{name}负责周末活动，分组编号 ZX-{code}，周六集合")
                    cases.append(("name", f"{name}之前选的饮料是啥", str(len(docs))))
                    docs.append(
                        name
                        + "喜欢喝"
                        + "茶 奶昔 可乐 苏打水 牛奶 酸奶 橙汁 豆浆 美式 黑咖啡 拿铁 果汁".split()[
                            i
                        ]
                    )
                for item in [
                    "明天比赛延后两小时/赛事什么时候推迟了",
                    "猫粮买无谷的/小猫吃的选哪种",
                    "机箱风扇有异响/电脑里什么东西在响",
                    "青梅对花生过敏/谁吃坚果会不舒服",
                    "我把自行车停在图书馆东侧/单车放哪了",
                    "周四停水记得提前接满桶/哪天水龙头没水",
                    "团建改去爬山了/大家集体出去玩去哪儿",
                    "新版本修复了闪退/这次升级还会崩溃吗",
                    "发票抬头写公司全称/报销票据怎么填",
                    "今晚的电影票卖光了/晚上还买得到影院座位吗",
                    "橘猫走丢了请留意/什么宠物不见了",
                    "麦克风有杂音得换了/语音通话哪里出了故障",
                ]:
                    d, q = item.split("/")
                    cases.append(("meaning", q, str(len(docs))))
                    docs.append(d)
                for i, d in enumerate(docs):
                    await svc.enqueue_message(
                        ChatMessage(
                            ctx.conversation_id,
                            "user",
                            d,
                            "123",
                            "测试",
                            str(i),
                            time.time() - 20,
                        )
                    )
                await svc.join()
                h = svc._mem0.vector_store
                print(
                    "indexed",
                    h._db.execute("select count(*) from docs").fetchone(),
                    flush=True,
                )
                await svc._ranked("分组", ctx, 20, None)
                assert h._db.execute("select count(*) from docs").fetchone()[0] == len(
                    docs
                )
                for mode in [0, 1, 1, 0]:
                    svc._mem0.vector_store = h if mode else h._store
                    times = []
                    results = collections.defaultdict(list)
                    for kind, q, key in cases:
                        t = time.perf_counter()
                        rows, _ = await svc._ranked(q, ctx, 20, None)
                        times.append((time.perf_counter() - t) * 1000)
                        ids = [r.message_id for r in rows]
                        results[kind].append(ids.index(key) + 1 if key in ids else 99)
                    print(
                        mode,
                        [
                            (k, sum(x == 1 for x in v), sum(x <= 5 for x in v))
                            for k, v in results.items()
                        ],
                        round(st.median(times), 2),
                        round(sorted(times)[math.ceil(len(times) * 0.95) - 1], 2),
                        flush=True,
                    )
                svc._mem0.vector_store = h
                import uuid

                import numpy as np

                h = svc._mem0.vector_store
                rng = np.random.default_rng(1)
                f = {
                    "user_id": "qq_archive:qq_group:123",
                    "conversation_id": "qq_group:123",
                    "archive_type": "conversation_message",
                }
                raws = [
                    {**f, "data": f"今晚一起打游戏吗 编号 ZK-{i} 还有星星"}
                    for i in range(5200)
                ]
                for idx in range(0, 5200, 200):
                    h._store.insert(
                        rng.normal(size=(200, 512)).tolist(),
                        raws[idx : idx + 200],
                        [str(uuid.uuid4()) for _ in range(200)],
                    )
                t = time.perf_counter()
                h = type(h)(h._store)
                print(
                    "build",
                    time.perf_counter() - t,
                    h._db.execute("select count(*) from docs").fetchone(),
                )
                import statistics as st

                for store in [h._store, h, h._store, h]:
                    times = []
                    for i in range(24):
                        vec = rng.normal(size=512).tolist()
                        t = time.perf_counter()
                        rows = store.search(
                            ["今晚打游戏", "ZK-4595", "这次属于谁"][i % 3], vec, 80, f
                        )
                        assert len(rows) == 80
                        times.append((time.perf_counter() - t) * 1000)
                    print(
                        type(store).__name__,
                        round(st.median(times), 2),
                        round(sorted(times)[-2], 2),
                        flush=True,
                    )
            finally:
                await svc.stop()

        asyncio.run(run())
