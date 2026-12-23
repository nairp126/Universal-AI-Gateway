import pytest
from unittest.mock import patch

class FakeRedisClient:
    def __init__(self):
        self._data = {}

    async def get(self, key):
        return self._data.get(key)
        
    async def set(self, key, value, *args, **kwargs):
        self._data[key] = str(value)
        
    async def incr(self, key):
        val = int(self._data.get(key, "0")) + 1
        self._data[key] = str(val)
        return val
        
    async def incrbyfloat(self, key, amount):
        val = float(self._data.get(key, "0.0")) + float(amount)
        self._data[key] = str(val)
        return val
        
    async def incrby(self, key, amount):
        val = int(self._data.get(key, "0")) + int(amount)
        self._data[key] = str(val)
        return val

    async def eval(self, script, numkeys, *args):
        """Stands in for the budget reservation script. The real one is tested against Redis."""
        if "INCRBY" not in script:
            raise NotImplementedError("other scripts need a real Redis")
        keys, amount, limits = args[:numkeys], int(args[numkeys]), args[numkeys + 1:]
        for i, key in enumerate(keys):
            limit = int(limits[i * 2])
            if limit >= 0 and int(self._data.get(key, "0")) + amount > limit:
                return [0, i + 1]
        return [1] + [await self.incrby(key, amount) for key in keys]

    async def delete(self, key):
        if key in self._data:
            del self._data[key]
            
    async def ping(self):
        return True

@pytest.fixture(autouse=True)
def mock_redis_globally():
    client = FakeRedisClient()
    with patch("app.cache.redis.redis_manager.get_client", return_value=client):
        yield client
