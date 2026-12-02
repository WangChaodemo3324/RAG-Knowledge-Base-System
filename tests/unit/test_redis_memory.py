from concurrent.futures import ThreadPoolExecutor

from fakeredis import FakeRedis, FakeServer

from backend.services.redis_memory import RedisShortTermMemory


def test_shared_session_keeps_recent_turns_and_extracts_older_context():
    server = FakeServer()
    first = RedisShortTermMemory(FakeRedis(server=server), ttl_seconds=120, max_turns=2)
    second = RedisShortTermMemory(FakeRedis(server=server), ttl_seconds=120, max_turns=2)
    first.add_turn("shared", "最早问题", "最早回答", "chat")
    first.add_turn("shared", "第二个问题", "回答", "chat")
    second.add_turn("shared", "第三个问题", "部分回答", "chat_interrupted")

    assert first.count("shared") == 2
    assert second.get_turns("shared", 1)[0]["mode"] == "chat_interrupted"
    assert first.get_turns("another", 5) == []
    assert "最早问题" in first.format_history("shared", 2)
    assert first.format_history("shared", 0) == ""
    assert 0 < first.client.ttl(first._redis_key("shared")) <= 120
    assert second.clear("shared") == {"session_id": "shared", "removed_turns": 2}
    assert first.format_history("shared", 3) == ""


def test_parallel_writers_keep_all_turns():
    server = FakeServer()
    clients = [RedisShortTermMemory(FakeRedis(server=server), ttl_seconds=120) for _ in range(2)]

    def write(index):
        clients[index % 2].add_turn("shared", f"问题 {index}", "回答", "chat")

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(write, range(16)))
    assert {turn["question"] for turn in clients[0].get_turns("shared", 25)} == {
        f"问题 {index}" for index in range(16)
    }
