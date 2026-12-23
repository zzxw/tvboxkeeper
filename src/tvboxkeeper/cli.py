"""CLI 入口。在仓库根目录运行（数据/产物路径相对于当前目录）。"""

from __future__ import annotations

import asyncio
import os
import random
import time
from datetime import date
from pathlib import Path

import httpx
import typer

from . import classify
from . import discover as discover_mod
from . import publish as publish_mod
from . import validate as validate_mod
from .config import load_seeds, load_settings
from .fetch import HostLimiter, is_cert_error, make_headers
from .normalize import normalize_url
from .registry import Registry

app = typer.Typer(
    help="TVBox 源维护工具：发现、体检、评分、发布",
    no_args_is_help=True,
    add_completion=False,
)


def _root() -> Path:
    return Path(os.environ.get("TVBOX_ROOT", Path.cwd()))


def _open() -> tuple[Path, dict, Registry]:
    root = _root()
    settings = load_settings(root / "config" / "settings.yaml")
    reg = Registry(root / "data" / "tvbox.sqlite", root / "data" / "snapshots")
    return root, settings, reg


def _fmt(name: str, width: int) -> str:
    """中文名按显示宽度对齐（中文算 2 列）。"""
    visible = sum(2 if ord(ch) > 127 else 1 for ch in name)
    return name + " " * max(1, width - visible) if visible < width else name


@app.command()
def init() -> None:
    """初始化 data/ output/ 目录与数据库。"""
    root, _, reg = _open()
    (root / "output").mkdir(parents=True, exist_ok=True)
    reg.close()
    typer.echo("已初始化：data/tvbox.sqlite、data/snapshots/、output/")


@app.command(name="import")
def import_seeds(
    file: Path = typer.Option(None, "--file", help="种子文件，默认 config/sources.yaml"),
) -> None:
    """把种子清单登记进源库。"""
    root, _, reg = _open()
    seeds = load_seeds(file or root / "config" / "sources.yaml")
    created = 0
    for seed in seeds:
        _, is_new = reg.upsert(
            seed["url"],
            name=seed.get("name", ""),
            origin="manual",
            starred=seed.get("starred"),
            banned=seed.get("banned"),
        )
        created += int(is_new)
    typer.echo(f"种子源 {len(seeds)} 个，其中新建 {created} 个。")
    reg.close()


@app.command()
def add(
    url: str,
    name: str = typer.Option("", "--name"),
    starred: bool = typer.Option(False, "--starred", help="置顶推荐"),
) -> None:
    """手工添加一个源。"""
    _, _, reg = _open()
    sid, created = reg.upsert(url, name=name, origin="manual", starred=starred or None)
    typer.echo(f"{'新增' if created else '已存在'}：{sid} {normalize_url(url)}")
    reg.close()


@app.command()
def star(
    url_or_id: str,
    off: bool = typer.Option(False, "--off"),
) -> None:
    """把源标记/取消为置顶推荐。"""
    _, _, reg = _open()
    row = reg.get(url_or_id) or reg.get_by_url(url_or_id)
    if not row:
        typer.echo("找不到该源。")
        raise typer.Exit(1)
    reg.set_flag(row["id"], "starred", 0 if off else 1)
    typer.echo(f"{'已取消' if off else '已置顶'}：{row['name']}")


@app.command()
def ban(
    url_or_id: str,
    off: bool = typer.Option(False, "--off"),
) -> None:
    """封禁/解封一个源（封禁后不参与体检与发布）。"""
    _, _, reg = _open()
    row = reg.get(url_or_id) or reg.get_by_url(url_or_id)
    if not row:
        typer.echo("找不到该源。")
        raise typer.Exit(1)
    if off:
        reg.set_flag(row["id"], "banned", 0)
        reg.set_flag(row["id"], "notes", row.get("notes") or "")
        reg.conn.execute("UPDATE source SET status='new' WHERE id=?", (row["id"],))
        reg.conn.commit()
        typer.echo(f"已解封：{row['name']}")
    else:
        reg.set_flag(row["id"], "banned", 1)
        typer.echo(f"已封禁：{row['name']}")
    reg.close()


def l3_targets(rows: list[dict], settings: dict) -> set[str]:
    """L3 抽样名单：每日按健康分取前 N 个配置源做 CMS 接口抽测。

    L3 每个源要打 3 个真实接口，全量跑成本高且无必要，故定量抽测。
    """
    l3 = settings["validate"].get("l3") or {}
    if not l3.get("enabled"):
        return set()
    quota = int(l3.get("daily_quota", 5))
    floor = float(l3.get("min_health", 85))
    cand = [
        r for r in rows
        if r.get("status") == "active" and not r.get("banned")
        and not r.get("dup_of") and r.get("schema_type") != "live"
        and float(r.get("health_score") or 0) >= floor
    ]
    cand.sort(key=lambda r: -float(r.get("health_score") or 0))
    return {r["url"] for r in cand[:quota]}


async def _run_checks(reg: Registry, settings: dict, rows: list[dict]) -> list:
    net = settings["network"]
    headers = make_headers(random.choice(net["user_agents"]))
    verify = net.get("verify_ssl", True)
    fallback = net.get("verify_ssl_fallback", True)
    sem = asyncio.Semaphore(net["concurrency"])
    # 同主机限速：同一站点挂了大量源时，避免并发请求把自己打成 dead / 被封
    host_gate = HostLimiter(net.get("per_host_concurrency", 2),
                            net.get("per_host_interval", 0.5))
    batch_size = max(1, int(net.get("batch_size", 100)))
    # 整轮时间预算：超预算不再调度新源，已体检结果照常入库/发布
    deadline_min = float(settings["validate"].get("run_deadline_min", 0) or 0)
    deadline = time.monotonic() + deadline_min * 60 if deadline_min > 0 else 0.0
    # 增量体检所需的上一轮状态：内容 md5 + 上次真实探测时间
    prev_map = {
        r["url"]: {"content_md5": r.get("content_md5") or "",
                   "probe_ts": r.get("probe_ts") or ""}
        for r in rows
    }
    l3_urls = l3_targets(rows, settings)

    def _client(verify_tls: bool) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            timeout=net["timeout"], follow_redirects=True, headers=headers,
            verify=verify_tls,
        )

    async def _batch(client: httpx.AsyncClient, items: list[dict]) -> list:
        async def _one(item: dict):
            try:
                async with host_gate.slot(item["url"]):
                    return await validate_mod.check_source(
                        client, sem, item["url"], settings,
                        level="L3" if item["url"] in l3_urls else "",
                        prev=prev_map.get(item["url"]))
            except Exception as exc:
                # 单源异常（含脏 URL 的意外异常）只记录并跳过，不能拖垮整批
                typer.echo(
                    f"  [体检异常] {item['url']}: {type(exc).__name__}: {exc}")
                return None

        return await asyncio.gather(*(_one(item) for item in items))

    async def _run_all(client: httpx.AsyncClient, urls: list[str]) -> list:
        """分块调度；预算用尽即停止，返回已完成的体检结果。"""
        out: list = []
        for i in range(0, len(urls), batch_size):
            if deadline and time.monotonic() >= deadline:
                typer.echo(f"  时间预算用尽，剩余 {len(urls) - i} 个源本轮跳过。")
                break
            chunk = urls[i:i + batch_size]
            done = await _batch(client, [{"url": u} for u in chunk])
            out.extend(o for o in done if o is not None)
            typer.echo(f"  体检进度 {min(i + batch_size, len(urls))}/{len(urls)}")
        return out

    async with _client(verify) as client:
        outcomes = await _run_all(client, [r["url"] for r in rows])

    # 先按校验证书抓取；只有证书链失败才对该源降级复检一次。
    # 超时/DNS/握手失败不降级——关掉校验也连不上，降级只会掩盖真实原因。
    retry = [o for o in outcomes if is_cert_error(o.error)]
    if verify and fallback and retry:
        async with _client(False) as insecure:
            retried = await _run_all(insecure, [o.url for o in retry])
        fixed = {o.url: o for o in retried}
        merged = []
        for outcome in outcomes:
            new = fixed.get(outcome.url)
            if new is not None:
                new.tls_insecure = True
                outcome = new
            merged.append(outcome)
        outcomes = merged
        typer.echo(
            f"TLS 降级复检：{len(retry)} 个源证书链校验失败，"
            f"已按不校验证书重试（{sum(1 for o in retried if o.ok)} 个恢复可用）。"
        )

    skipped = sum(1 for o in outcomes if o.skipped_probes)
    l3_done = sum(1 for o in outcomes if o.l3_tested)
    if skipped or l3_done:
        typer.echo(
            f"增量体检：跳过 {skipped} 个源的子资源探测（内容未变）；"
            f"L3 抽测 {l3_done} 个源。")

    for outcome in outcomes:
        reg.record(outcome, settings)
    return list(outcomes)


@app.command()
def check(
    level: str = typer.Option("", "--level", help="覆盖验证档位：L1 / L2"),
    limit: int = typer.Option(0, "--limit", help="最多检查 N 个（0=全部）"),
    only: str = typer.Option("", "--only", help="只检查包含该关键字的 URL"),
) -> None:
    """全量体检源库。"""
    _, settings, reg = _open()
    if level:
        settings["validate"]["level"] = level.upper()
    rows = reg.sources()
    if only:
        rows = [r for r in rows if only in r["url"]]
    if limit:
        rows = rows[:limit]
    if not rows:
        typer.echo("源库为空，先运行 `tvboxkeeper import` 或 `tvboxkeeper add`。")
        reg.close()
        raise typer.Exit()
    typer.echo(f"开始体检 {len(rows)} 个源（档位 {settings['validate']['level']}）...")
    start = time.monotonic()
    outcomes = asyncio.run(_run_checks(reg, settings, rows))
    by = {r["url"]: r for r in rows}
    ok_n = 0
    for o in outcomes:
        row = by.get(o.url, {})
        info = o.schema
        subs = f"{sum(1 for p in o.probes if p.ok)}/{len(o.probes)}" if o.probes else "-"
        mark = "OK  " if o.ok else "FAIL"
        ok_n += int(o.ok)
        typer.echo(
            f"[{mark}] {_fmt(row.get('name', ''), 16)} "
            f"{o.url[:60]:60s} {o.latency_ms:>5}ms "
            f"schema={getattr(info, 'schema_type', '-'):<10} "
            f"适配={getattr(info, 'compat', '') or '-':<5} "
            f"sites={getattr(info, 'sites_count', 0):<4} "
            f"subs={subs} {('err=' + o.error) if o.error else ''}"
        )
    typer.echo(
        f"\n完成：{ok_n}/{len(outcomes)} 个源可用，"
        f"耗时 {time.monotonic() - start:.1f}s。"
        "运行 `tvboxkeeper publish` 生成产物。"
    )
    reg.close()


@app.command()
def discover() -> None:
    """展开库中多仓（storeHouse）的子仓并登记。"""
    _, settings, reg = _open()
    net = settings["network"]
    headers = make_headers(random.choice(net["user_agents"]))

    async def _run() -> int:
        async with httpx.AsyncClient(
            timeout=net["timeout"], follow_redirects=True, headers=headers,
            verify=net.get("verify_ssl", True),
        ) as client:
            sem = asyncio.Semaphore(net["concurrency"])
            return await discover_mod.expand(reg, client, sem, settings)

    created_store, created_live = asyncio.run(_run())
    typer.echo(
        f"discover 完成：新登记 {created_store} 个子仓源、"
        f"{created_live} 个直播源（{discover_mod.HINT}）。"
    )
    reg.close()


@app.command()
def livetest(
    force: bool = typer.Option(False, "--force", help="忽略测活窗口，全部重测"),
    max_n: int = typer.Option(0, "--max", help="覆盖单轮上限（0=用配置值）"),
) -> None:
    """直播线路全量测活：未测优先、最旧次之；结论供 publish 剔除死线。"""
    root, settings, reg = _open()
    lt = settings.get("livetest") or {}
    rows = reg.sources()
    live_pick = publish_mod.pick_live_sources(
        rows, settings["publish"]["min_health"])
    urls: list[str] = []
    for r in live_pick:
        snap = reg.latest_snapshot(r["id"])
        if snap:
            for _g, _c, u in publish_mod._parse_live_channels(
                    classify.decode_content(snap[0])):
                urls.append(u)
    urls = list(dict.fromkeys(urls))
    if not urls:
        typer.echo("没有可测的直播线路（先 discover/check 生成直播源）。")
        reg.close()
        return
    window = int(lt.get("probe_every_days", 7))
    state = reg.fresh_live_probes(window)
    if force:
        todo = list(urls)
    else:
        # 未测的先测（扩大覆盖面），测过但过期的按最旧优先复测
        untested = [u for u in urls if u not in state]
        stale = sorted((ts, u) for u, (_ok, ts) in state.items()
                       if u in set(urls))
        todo = untested + [u for _ts, u in stale]
    cap = max_n or int(lt.get("max_per_run", 1500))
    todo = todo[:cap]
    conc = int(lt.get("concurrency", 6))
    typer.echo(f"直播线路共 {len(urls)} 条，本轮测 {len(todo)} 条（并发 {conc}）...")

    async def _run() -> tuple[int, int]:
        net = settings["network"]
        headers = make_headers(random.choice(net["user_agents"]))
        sem = asyncio.Semaphore(conc)
        # 直播线路常集中在少数 CDN 主机，同主机限速同样适用
        host_gate = HostLimiter(net.get("per_host_concurrency", 2),
                                net.get("per_host_interval", 0.5))
        done = ok_n = 0
        async with httpx.AsyncClient(
                timeout=lt.get("timeout", 6), follow_redirects=True,
                headers=headers, verify=net.get("verify_ssl", True)) as client:
            batch = 100
            for i in range(0, len(todo), batch):
                chunk = todo[i:i + batch]

                async def _one(u: str):
                    async with host_gate.slot(u):
                        return await validate_mod.probe_stream(
                            client, sem, u, settings)

                res = await asyncio.gather(*(_one(u) for u in chunk))
                for u, (ok, lat) in zip(chunk, res):
                    reg.record_live_probe(u, ok, lat)
                done += len(chunk)
                ok_n += sum(1 for ok, _ in res if ok)
                typer.echo(f"  进度 {done}/{len(todo)}：通过 {ok_n}"
                           f"（{ok_n * 100 // max(1, done)}%）")
        return done, ok_n

    done, ok_n = asyncio.run(_run())
    typer.echo(
        f"测活完成：{done} 条，通过 {ok_n}，判死 {done - ok_n}。"
        "运行 `tvboxkeeper publish` 重新生成剔除死线后的超级直播列表。"
    )
    reg.close()


@app.command()
def hunt() -> None:
    """GitHub 挖源：搜索仓库/代码，探测常见配置文件名并登记。"""
    from .github_hunt import Hunter
    _, settings, reg = _open()
    cfg = settings["github"]
    token = os.environ.get(cfg.get("token_env", "GITHUB_TOKEN"), "")
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "tvboxkeeper",
        **({"Authorization": f"Bearer {token}"} if token else {}),
    }
    with httpx.Client(headers=headers, timeout=20, follow_redirects=True) as client:
        hunter = Hunter(client, reg, settings, token=token)
        stats = hunter.hunt()
    typer.echo(
        f"hunt 完成：搜索仓库 {stats['repos']} 个，"
        f"探测配置文件 {stats['probes']} 次，新登记 {stats['registered']} 个源。"
    )
    for note in hunter.notes:
        typer.echo(f"提示：{note}")
    if not token:
        typer.echo("提示：未设置 GITHUB_TOKEN，代码搜索未启用且仓库搜索受限流。")
    reg.close()


@app.command()
def webhunt() -> None:
    """网页挖源：抓取配置里的页面，按正则提取配置地址并登记。"""
    from .web_hunt import WebHunter
    _, settings, reg = _open()
    cfg = settings.get("web") or {}
    if not cfg.get("enabled"):
        typer.echo("网页挖源未启用：在 settings.yaml 打开 web.enabled 并配置 web.pages。")
        reg.close()
        return
    headers = make_headers(random.choice(settings["network"]["user_agents"]))
    with httpx.Client(headers=headers, timeout=cfg.get("timeout", 10),
                      follow_redirects=True) as client:
        stats = WebHunter(client, reg, settings).run()
    typer.echo(
        f"webhunt 完成：抓取页面 {stats['pages']} 个，命中地址 {stats['found']} 个，"
        f"新登记 {stats['registered']} 个，失败页面 {stats['failed']} 个。")
    reg.close()


@app.command()
def history(
    url_or_id: str,
    limit: int = typer.Option(30, "--limit", help="最多显示 N 条记录"),
) -> None:
    """查看单个源的体检历史与近 30 天可用率。"""
    _, _, reg = _open()
    row = reg.get(url_or_id) or reg.get_by_url(url_or_id)
    if not row:
        typer.echo("找不到该源。")
        raise typer.Exit(1)
    avail = reg.availability(row["id"])
    typer.echo(f"{row['name']}  {row['url']}")
    typer.echo(
        f"状态={row['status']} 健康={row['health_score']} "
        f"30天可用={'-' if avail is None else f'{avail:.0f}%'} "
        f"连续 ok={row['streak_ok']} fail={row['streak_fail']}"
    )
    for h in reg.history(row["id"], limit):
        d = h["parsed"]
        mark = "OK  " if h["ok"] else "FAIL"
        err = str(d.get("error") or "")
        typer.echo(
            f"{h['ts']} [{mark}] {h['level']} {h['latency_ms']:>5}ms "
            f"schema={str(d.get('schema') or '-'):<10} {err[:70]}"
        )
    reg.close()


@app.command()
def stats() -> None:
    """源库整体统计：状态分布、失败原因、低可用源。"""
    _, _, reg = _open()
    rows = reg.sources(include_banned=True)
    by_status: dict[str, int] = {}
    for r in rows:
        by_status[r["status"]] = by_status.get(r["status"], 0) + 1
    typer.echo(f"源总数：{len(rows)}")
    for status, n in sorted(by_status.items(), key=lambda x: -x[1]):
        typer.echo(f"  {status:<10} {n}")

    active = [r for r in rows if r["status"] == "active"]
    if active:
        avg = sum(r["latency_ms"] for r in active) / len(active)
        typer.echo(f"\nactive 源平均延迟：{avg:.0f}ms")

    reasons = reg.failure_reasons(days=30)
    if reasons:
        typer.echo("\n近 30 天失败原因 Top：")
        for f in reasons[:8]:
            typer.echo(f"  {f['reason']:<16} {f['count']:>4} 次 / {f['sources']} 个源")

    weak = []
    for r in active:
        a = reg.availability(r["id"])
        if a is not None and a < 80:
            weak.append((r["name"], a))
    if weak:
        typer.echo("\n近 30 天可用率 < 80% 的 active 源：")
        for name, a in weak:
            typer.echo(f"  {_fmt(name, 16)} {a:.0f}%")
    reg.close()


@app.command()
def publish() -> None:
    """生成多仓订阅 JSON、Markdown 报告、静态看板（可含快照镜像）。"""
    import json
    root, settings, reg = _open()
    pub = settings["publish"]

    # 同内容归并先于取数：dup_of 写库后 rows 才带标记
    merged = reg.dedupe(settings.get("dedupe", {}).get("fingerprint", True))
    rows = reg.sources(include_banned=True)
    for r in rows:
        a = reg.availability(r["id"])
        r["avail"] = f"{a:.0f}%" if a is not None else "-"

    # 镜像发布：把订阅内源（配置 + 直播）的最后快照写进 output/mirrors/<id>.json
    mirror_base = (pub.get("mirror_base") or "").strip()
    mirrored: dict[str, str] = {}
    mirror_dir = root / "output" / "mirrors"
    config_pick = publish_mod.pick_sources(rows, pub["min_health"])
    live_pick = publish_mod.pick_live_sources(rows, pub["min_health"])
    if mirror_base:
        # 既有镜像清单：快照读不到时（换机器、快照目录未随库同步）沿用线上文件，
        # 避免一次读取失败就把可用的镜像全删掉、订阅地址被迫回退到原站
        prev_manifest: dict = {}
        index_path = mirror_dir / "index.json"
        if index_path.exists():
            try:
                prev_manifest = json.loads(index_path.read_text(encoding="utf-8"))
            except ValueError:
                prev_manifest = {}
        kept = 0
        for r in config_pick + live_pick:
            snap = reg.latest_snapshot(r["id"])
            target = mirror_dir / f"{r['id']}.json"
            if snap:
                content, ts = snap
                publish_mod.write_mirror(target, content)
                mirrored[r["id"]] = ts
            elif target.exists() and r["id"] in prev_manifest:
                mirrored[r["id"]] = prev_manifest[r["id"]].get("updated", "")
                kept += 1
        # 只有确认本轮产出了完整清单（至少镜像到 1 个源）才清理陈旧镜像
        if mirrored and mirror_dir.exists():
            for f in mirror_dir.glob("*.json"):
                if f.stem not in mirrored and f.name != "index.json":
                    f.unlink()
        if mirrored:
            by_id = {r["id"]: r for r in rows}
            manifest = {
                sid: {"name": by_id[sid]["name"], "url": by_id[sid]["url"],
                      "updated": ts}
                for sid, ts in mirrored.items()
            }
            (mirror_dir / "index.json").write_text(
                json.dumps(manifest, ensure_ascii=False, indent=2),
                encoding="utf-8")
        # 镜像比例按配置/直播分开统计：两者是不同的发布产物，混算会与多仓条数对不上
        scope = []
        if config_pick:
            hit = sum(1 for r in config_pick if r["id"] in mirrored)
            scope.append(f"配置 {hit}/{len(config_pick)}")
        if live_pick:
            hit = sum(1 for r in live_pick if r["id"] in mirrored)
            scope.append(f"直播 {hit}/{len(live_pick)}")
        mirror_note = (
            f"镜像已启用：{'、'.join(scope) or '0'} 个源使用本仓库快照镜像"
            f"（{mirror_base}），原站失效不影响订阅。"
            if mirrored else "镜像基址已配置，但订阅内源暂无可用快照。"
        )
        if kept:
            mirror_note += f"其中 {kept} 个沿用既有镜像（本次读不到本地快照）。"
    else:
        mirror_note = "镜像未启用（settings.yaml publish.mirror_base 为空）。"

    duo_path = root / pub["duocang"]
    prev = publish_mod.previous_urls(duo_path)
    data = publish_mod.build_duocang(rows, pub["min_health"],
                                     mirror_base=mirror_base,
                                     mirrored_sids=set(mirrored))
    publish_mod.write_duocang(duo_path, data)
    cur = {e["sourceUrl"] for e in data["storeHouse"]}
    added, removed = cur - prev, prev - cur

    # 直播合集配置
    live_data = publish_mod.build_live_config(
        rows, pub["min_health"], mirror_base=mirror_base,
        mirrored_sids=set(mirrored))

    # 超级直播列表：多源频道归一合并、同频道多线路互备；
    # livetest 窗口内判死的线路在构建时剔除
    super_sources = []
    for r in live_pick:
        snap = reg.latest_snapshot(r["id"])
        if snap:
            super_sources.append((r.get("name") or r["url"], snap[0]))
    window = int((settings.get("livetest") or {}).get("probe_every_days", 7))
    dead_urls = {u for u, (ok, _ts)
                 in reg.fresh_live_probes(window).items() if not ok}
    super_text, super_stats = publish_mod.build_super_live(
        super_sources, dead_urls=dead_urls)
    super_url = ""
    if super_text and mirror_base:
        _base = (mirror_base[:-len("/mirrors")]
                 if mirror_base.endswith("/mirrors") else mirror_base)
        super_url = f"{_base}/super_live.txt"
    super_note = ""
    if super_text:
        super_path = root / pub["super_live"]
        super_path.parent.mkdir(parents=True, exist_ok=True)
        super_path.write_text(super_text, encoding="utf-8")
        if super_url:
            live_data["lives"].insert(0, {
                "name": "超级合集·多源互备", "type": 0, "url": super_url})
        dead_note = (f"；已剔除 {super_stats['dead_dropped']} 条死线"
                     f"（{window} 天窗口内测活）"
                     if super_stats["dead_dropped"] else "")
        super_note = (f"超级直播列表：`{pub['super_live']}`"
                      f"（{super_stats['channels']} 个频道 / "
                      f"{super_stats['urls']} 条线路，由 "
                      f"{super_stats['sources']} 个健康直播源归一合并"
                      f"{dead_note}）。")
    live_path = root / pub["live"]
    live_path.parent.mkdir(parents=True, exist_ok=True)
    live_path.write_text(
        json.dumps(live_data, ensure_ascii=False, indent=2), encoding="utf-8")

    # 精简订阅（门槛更高、条数更少）：给低配盒子/长辈用，不影响全量版
    lite = pub.get("lite") or {}
    lite_data = publish_mod.build_duocang(
        rows, lite.get("min_health", pub["min_health"]),
        mirror_base=mirror_base, mirrored_sids=set(mirrored),
        limit=int(lite.get("max_sources", 0)))
    lite_live = publish_mod.build_live_config(
        rows, lite.get("min_health", pub["min_health"]),
        mirror_base=mirror_base, mirrored_sids=set(mirrored),
        limit=int(lite.get("max_live", 0)))
    lite_info = ""
    if lite.get("duocang"):
        publish_mod.write_duocang(root / lite["duocang"], lite_data)
        publish_mod.write_duocang(root / lite["live"], lite_live)
        lite_info = (
            f"精简版：`{lite['duocang']}`（{len(lite_data['storeHouse'])} 个源，"
            f"门槛健康分 ≥ {lite.get('min_health')} 且取最高分前 "
            f"{lite.get('max_sources')}）与 `{lite['live']}`"
            f"（{len(lite_live['lives'])} 个直播源），适合低配盒子。")

    changes = reg.recent_changes(hours=30)
    hosts = reg.host_failures(days=30)
    trend = reg.daily_stats(days=365)  # 全量给前端，趋势面板自己按周/月/全部切换
    # 体检口径：本轮有多少源因内容未变而跳过子资源探测
    skipped = reg.conn.execute(
        "SELECT COUNT(DISTINCT source_id) AS n FROM check_log "
        "WHERE ts >= ? AND detail LIKE '%\"skip\"%'",
        (time.strftime("%Y-%m-%d %H:%M:%S",
                       time.localtime(time.time() - 86400)),),
    ).fetchone()["n"] or 0
    incremental = (f"增量体检，{skipped} 个源内容未变跳过子资源探测"
                   if skipped else "")

    report = publish_mod.build_report(
        rows, added, removed, pub["duocang"], len(data["storeHouse"]),
        pub["min_health"], failure_stats=reg.failure_reasons(days=30),
        mirror_note=mirror_note,
        dedupe_groups=merged,
        live_info=(f"直播合集：`{pub['live']}`（{len(live_data['lives'])} 个源），"
                   "同样可作配置地址导入，只含直播。"
                   + (f" {super_note}" if super_note else "")
                   if live_data["lives"] else ""),
        changes=changes, hosts=hosts, incremental=incremental,
        lite_info=lite_info,
    )
    report_path = root / pub["report"]
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(report, encoding="utf-8")

    # 源榜单 CSV：与报告榜单同口径，供表格软件筛选（带 BOM）
    csv_path = root / pub["csv"]
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    csv_path.write_text(publish_mod.build_rank_csv(rows), encoding="utf-8")

    # 本轮变化落盘，notify 命令读取
    diff_path = root / pub["diff"]
    diff_path.write_text(json.dumps({
        "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
        "count": len(data["storeHouse"]),
        "added": sorted(added), "removed": sorted(removed),
    }, ensure_ascii=False, indent=2), encoding="utf-8")

    # 结构化统计：与日志/报告并存，方便看板或外部监控直接读取
    stats_path = root / pub["stats"]
    stats_path.write_text(json.dumps(
        publish_mod.build_stats(rows, len(data["storeHouse"]),
                                len(live_data["lives"]), added, removed,
                                pub["min_health"]),
        ensure_ascii=False, indent=2), encoding="utf-8")

    # 订阅地址卡片：从镜像基址推导可直接导入的完整链接
    sub_urls: dict[str, str] = {}
    if mirror_base:
        _base = (mirror_base[:-len("/mirrors")]
                 if mirror_base.endswith("/mirrors") else mirror_base)
        sub_urls = {
            "多仓订阅": f"{_base}/多仓.json",
            "直播订阅": f"{_base}/直播.json",
            "超级直播": f"{_base}/super_live.txt",
        }
        if lite.get("duocang"):
            sub_urls["多仓·精简"] = f"{_base}/多仓-lite.json"
            sub_urls["直播·精简"] = f"{_base}/直播-lite.json"

    # 静态看板
    site_path = root / pub["site"]
    site_path.parent.mkdir(parents=True, exist_ok=True)
    # 一次取 50 条：前 20 条给看板迷你趋势，全量给详情页，省掉一半查询
    histories = {r["id"]: reg.history(r["id"], limit=50) for r in rows}
    # 单源详情页：看板行点击进入
    site_dir = site_path.parent
    detail_links = {}
    for r in rows:
        if r.get("banned"):
            continue
        fn = f"source-{r['id']}.html"
        detail_links[r["id"]] = fn
        (site_dir / fn).write_text(
            publish_mod.build_source_detail(r, histories.get(r["id"], [])),
            encoding="utf-8")
    site_html = publish_mod.build_site(
        rows, {k: v[:20] for k, v in histories.items()}, reg.failure_reasons(days=30),
        len(data["storeHouse"]), pub["min_health"],
        trend=trend, hosts=hosts, changes=changes,
        lite_count=len(lite_data["storeHouse"]),
        detail_links=detail_links,
        sub_urls=sub_urls or None)
    site_path.write_text(site_html, encoding="utf-8")

    # 周报：每周日生成，notify 会随当日通知一起推送
    if date.today().weekday() == 6:
        weekly = publish_mod.build_weekly_markdown(
            publish_mod.status_breakdown(rows), trend,
            reg.failure_reasons(days=7), reg.recent_changes(hours=7 * 24),
            reg.host_failures(days=7))
        weekly_path = root / pub.get("weekly", "output/周报.md")
        weekly_path.parent.mkdir(parents=True, exist_ok=True)
        weekly_path.write_text(weekly, encoding="utf-8")
        typer.echo(f"已生成周报：{weekly_path.name}")

    # 过期数据清理（日志/快照/挖源记录 + VACUUM）
    cleaned = reg.cleanup(settings)
    if any(cleaned.values()):
        typer.echo(f"已清理过期记录：{cleaned}")

    typer.echo(
        f"已发布：{pub['duocang']}（{len(data['storeHouse'])} 个源，"
        f"其中 {len(mirrored)} 个走镜像）、{pub['live']}"
        f"（{len(live_data['lives'])} 个直播源）"
        + (f"、{lite['duocang']}（{len(lite_data['storeHouse'])} 个源）"
           if lite_info else "")
        + f"、{pub['report']}、{pub['csv']}、{pub['stats']}、{pub['site']}"
        f"（diff: +{len(added)} / -{len(removed)}，归并 {len(merged)} 组）"
    )
    reg.close()


@app.command()
def notify(
    event: str = typer.Option("updated", "--event",
                              help="updated=推送最近变化；failed=跑批失败告警"),
) -> None:
    """推送发布变化/失败告警：写 GITHUB_STEP_SUMMARY，可选发 Telegram/webhook。"""
    import json
    root, settings, reg = _open()
    if event == "failed":
        text = publish_mod.failure_text()
        diff: dict = {}
        weekly_text = ""
    else:
        try:
            diff = json.loads((root / settings["publish"]["diff"])
                              .read_text(encoding="utf-8"))
        except (OSError, ValueError):
            diff = {}
        text = publish_mod.format_diff_text(diff)

    # 周报（1.5 天内生成）随通知附带
    weekly_path = root / settings["publish"].get("weekly", "output/周报.md")
    weekly_text = ""
    try:
        if (event == "updated" and weekly_path.exists()
                and time.time() - weekly_path.stat().st_mtime < 86400 * 1.5):
            weekly_text = weekly_path.read_text(encoding="utf-8")
            text += "\n---\n" + weekly_text[:1500]
    except OSError:
        pass

    gh = os.environ.get("GITHUB_STEP_SUMMARY")
    if gh:
        with open(gh, "a", encoding="utf-8") as fh:
            fh.write(text + "\n")
        typer.echo("已写入 GitHub Step Summary。")

    # 无变化且无周报：只写 summary，不打扰通知渠道
    if event == "updated" and not publish_mod.should_notify(
            diff, bool(weekly_text), settings):
        typer.echo("本轮无变化（静默，未推送通知渠道）。")
        reg.close()
        return

    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    chat = os.environ.get("TELEGRAM_CHAT_ID", "")
    delivered = False
    if token and chat:
        try:
            resp = httpx.post(
                f"https://api.telegram.org/bot{token}/sendMessage",
                json={"chat_id": chat, "text": text}, timeout=15)
            typer.echo(f"Telegram 推送：HTTP {resp.status_code}")
        except (httpx.HTTPError, httpx.InvalidURL) as exc:
            typer.echo(f"Telegram 推送失败：{exc}")
        delivered = True

    # 国内直连可用的 webhook 渠道（配哪个发哪个）
    for name, env_key, platform in (
            ("飞书", "FEISHU_WEBHOOK_URL", "feishu"),
            ("钉钉", "DINGTALK_WEBHOOK_URL", "dingtalk"),
            ("企业微信", "WECOM_WEBHOOK_URL", "wecom"),
            ("Bark", "BARK_URL", "bark")):
        url = os.environ.get(env_key, "")
        if not url:
            continue
        payload = publish_mod.webhook_payload(platform, text)
        if platform == "bark":
            # Bark：POST {BARK_URL}/push，设备 key 可选用（不填走服务端默认设备组）
            url = f"{url.rstrip('/')}/push"
            key = os.environ.get("BARK_KEY", "")
            if key:
                payload["device_key"] = key
        elif platform == "dingtalk":
            # 加签安全模式（机器人安全设置选了"加签"时必配 DINGTALK_SECRET）
            secret = os.environ.get("DINGTALK_SECRET", "")
            if secret:
                url = publish_mod.dingtalk_sign(url, secret)
        try:
            resp = httpx.post(url, json=payload, timeout=15)
            typer.echo(f"{name} 推送：HTTP {resp.status_code}")
        except (httpx.HTTPError, httpx.InvalidURL) as exc:
            typer.echo(f"{name} 推送失败：{exc}")
        delivered = True

    if not gh and not delivered:
        typer.echo(text)
    if not diff:
        typer.echo("提示：还没有发布记录，先运行 `tvboxkeeper publish`。")
    reg.close()


@app.command(name="list")
def list_cmd(
    status: str = typer.Option("", "--status", help="按状态过滤"),
    all_: bool = typer.Option(False, "--all", help="包含 banned"),
) -> None:
    """查看源库。"""
    _, _, reg = _open()
    rows = reg.sources(status=status, include_banned=all_)
    typer.echo(f"{'id':16s} {'状态':<10} {'健康':>5}  {'名称':<20} URL")
    for r in rows:
        typer.echo(
            f"{r['id']:16s} {r['status']:<10} {r['health_score']:>5.1f}  "
            f"{_fmt(r['name'], 20)} {r['url'][:70]}"
        )
    typer.echo(f"\n共 {len(rows)} 个源。")
    reg.close()


if __name__ == "__main__":
    app()
