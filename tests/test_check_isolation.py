"""单源体检异常不应拖垮整批。"""

import asyncio

from tvboxkeeper import cli as cli_mod
from tvboxkeeper import validate as validate_mod
from tvboxkeeper.config import load_settings
from tvboxkeeper.models import CheckOutcome
from tvboxkeeper.registry import Registry

SETTINGS = load_settings(None)
BAD = "http://bad.example/c.json"
GOOD = "http://good.example/c.json"


def test_one_source_exception_does_not_abort_batch(tmp_path, monkeypatch):
    reg = Registry(tmp_path / "data" / "tvbox.sqlite",
                   tmp_path / "data" / "snapshots")
    reg.upsert(BAD)
    reg.upsert(GOOD)

    async def fake_check(client, sem, url, settings, level="", prev=None):
        if url == BAD:
            raise RuntimeError("boom")
        return CheckOutcome(url=url, ok=True, status=200, latency_ms=10)

    monkeypatch.setattr(validate_mod, "check_source", fake_check)
    outcomes = asyncio.run(cli_mod._run_checks(reg, SETTINGS, reg.sources()))

    # 异常源被跳过（状态保持 new），其余源照常入库
    assert [o.url for o in outcomes] == [GOOD]
    assert reg.get_by_url(GOOD)["status"] == "active"
    assert reg.get_by_url(BAD)["status"] == "new"
