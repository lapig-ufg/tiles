import asyncio

import pytest

from app.cache.cache_hybrid import HybridTileCache


@pytest.mark.asyncio
async def test_leituras_alem_do_limite_esperam_uma_conexao_do_indice():
    opened = 0

    async def server(reader, writer):
        nonlocal opened
        opened += 1
        while line := await reader.readline():
            command = b''
            for position in range(int(line[1:])):
                value = await reader.readexactly(int((await reader.readline())[1:]) + 2)
                command = command or value
            if command == b'HGETALL\r\n':
                await asyncio.sleep(0.02)
                writer.write(b'*2\r\n$6\r\ns3_key\r\n$1\r\nx\r\n')
            else:
                writer.write(b'+OK\r\n')
            await writer.drain()
        writer.close()

    listener = await asyncio.start_server(server, '127.0.0.1', 0)
    cache = HybridTileCache(f'redis://127.0.0.1:{listener.sockets[0].getsockname()[1]}')
    cache._s3_client = object()

    async def read():
        async with cache._get_redis() as client:
            return await client.hgetall('tile:x')

    try:
        results = await asyncio.gather(*(read() for _ in range(320)), return_exceptions=True)
        assert [result for result in results if result != {b's3_key': b'x'}] == []
        assert opened <= 100
    finally:
        await cache._redis_pool.disconnect()
        listener.close()
