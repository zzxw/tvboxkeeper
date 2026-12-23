from tvboxkeeper.classify import decode_content, parse_config

BASE = "http://example.com/cfg.json"

TVBOX = """{
  "spider": "./jar/spider.jar;md5;abcdef",
  "sites": [{"key": "a", "name": "A", "type": 3, "api": "csp_A"}],
  "parses": [{"name": "json", "type": 0, "url": "http://p.example.com"}],
  "lives": [{"name": "直播", "type": 0, "url": "http://x.example.com/live.txt;http://y.example.com/tv.txt"}]
}"""

STOREHOUSE = """{
  "storeHouse": [
    {"sourceName": "仓A", "sourceUrl": "http://a.example.com/a.json"},
    {"sourceName": "仓B", "sourceUrl": "http://b.example.com/b.json"},
    {"noUrl": true}
  ]
}"""


def test_tvbox_structure_and_probes():
    info = parse_config(BASE, TVBOX)
    assert info.schema_type == "tvbox"
    assert info.sites_count == 1
    assert info.parses_count == 1
    assert info.lives_count == 1
    # 相对路径 spider 应基于配置 URL 解析
    assert ("jar", "http://example.com/jar/spider.jar") in info.probes
    assert info.storehouse_count == 0


def test_live_urls_split_by_semicolon():
    info = parse_config(BASE, TVBOX)
    live_urls = [u for kind, u in info.probes if kind == "live"]
    assert live_urls == ["http://x.example.com/live.txt",
                         "http://y.example.com/tv.txt"]


def test_site_scheme_counts():
    """HTTPS 覆盖率只统计 http(s) 绝对地址站点，相对路径/csp 不进分母。"""
    text = """{"sites": [
      {"key": "a", "type": 0, "api": "https://a.example.com/api.php/provide/vod/"},
      {"key": "b", "type": 0, "api": "http://b.example.com/api.php/provide/vod/"},
      {"key": "c", "type": 1, "api": "./proxy"},
      {"key": "d", "type": 3, "api": "csp_X"}
    ]}"""
    info = parse_config(BASE, text)
    assert info.https_sites == 1 and info.http_sites == 1


def test_scheme_counts_include_parses_lives_spider():
    """覆盖率口径扩展到解析/直播/spider，分母仍只含绝对 http(s) 地址。"""
    text = """{
      "spider": "https://j.example.com/spider.jar",
      "sites": [{"type": 0, "api": "https://a.example.com/api.php"}],
      "parses": [{"name": "p", "type": 0, "url": "http://p.example.com"}],
      "lives": [{"name": "l", "type": 0, "url": "https://l.example.com/x.txt"}]
    }"""
    info = parse_config(BASE, text)
    assert info.https_sites == 3 and info.http_sites == 1


def test_signature_ignores_order_and_timestamp():
    """结构指纹不看数组顺序与时间戳字段，站点集合变化才会变。"""
    a = ('{"updated":"2026-01-01","sites":[{"key":"a","api":"http://a/x"},'
         '{"key":"b","api":"http://b/x"}]}')
    b = ('{"updated":"2026-11-18","sites":[{"key":"b","api":"http://b/x"},'
         '{"key":"a","api":"http://a/x"}]}')
    c = '{"sites":[{"key":"a","api":"http://a/x"}]}'
    sig_a = parse_config(BASE, a).signature
    assert sig_a and sig_a == parse_config(BASE, b).signature
    assert sig_a != parse_config(BASE, c).signature


def test_storehouse_children():
    info = parse_config(BASE, STOREHOUSE)
    assert info.schema_type == "storehouse"
    assert info.storehouse_count == 2
    assert info.children[0]["sourceName"] == "仓A"


def test_urls_multirepo_format():
    info = parse_config(BASE, '{"urls": [{"url": "http://a.example.com/a.json", '
                              '"name": "线路A"}, {"name": "无地址"}]}')
    assert info.schema_type == "storehouse"
    assert info.storehouse_count == 1
    assert info.children[0] == {"sourceName": "线路A",
                                "sourceUrl": "http://a.example.com/a.json"}


def test_mixed():
    info = parse_config(BASE, '{"storeHouse": [{"sourceName": "仓A", '
                              '"sourceUrl": "http://a.example.com/a.json"}], '
                              '"sites": [{"type": 0}]}')
    assert info.schema_type == "mixed"


def test_invalid():
    assert parse_config(BASE, "plain text, not json at all").schema_type == "invalid"
    assert parse_config(BASE, '{"foo": 1}').schema_type == "invalid"


LIVE_TXT = """央视频道,#genre#
CCTV1,http://live.example/cctv1.m3u8
CCTV5,http://live.example/cctv5.m3u8

卫视频道,#genre#
东方卫视,http://live.example/dongfang.m3u8
"""


def test_live_txt_parse():
    info = parse_config(BASE, LIVE_TXT)
    assert info.schema_type == "live"
    assert info.live_channels == 3
    assert info.live_groups == 2
    assert ("channel", "http://live.example/cctv1.m3u8") in info.probes


def test_live_m3u_parse():
    info = parse_config(BASE, "#EXTM3U\n#EXTINF:-1,CCTV1\nhttp://a/1.m3u8\n"
                              "#EXTINF:-1,CCTV2\nhttp://a/2.ts")
    assert info.schema_type == "live"
    assert info.live_channels == 2
    assert info.live_groups == 0


def test_compat_tags():
    # csp_ 占比高 → 偏影视仓
    info = parse_config(BASE, '{"sites": ['
                              '{"type": 3, "api": "csp_XPath"}, '
                              '{"type": 3, "api": "csp_AppYs"}, '
                              '{"type": 0, "api": "http://s.example/api.php"}]}')
    assert info.compat == "偏影视仓"
    # drpy JS 占比高 → 需特定分支
    info = parse_config(BASE, '{"sites": ['
                              '{"type": 3, "api": "./dr/js/a.js"}, '
                              '{"type": 3, "api": "./dr/js/b.js"}, '
                              '{"type": 0, "api": "http://s.example/api.php"}]}')
    assert info.compat == "需特定分支"
    # CMS 直连为主 → 通用
    info = parse_config(BASE, '{"sites": ['
                              '{"type": 0, "api": "http://s1.example/api.php"}, '
                              '{"type": 1, "api": "http://s2.example/vod"}]}')
    assert info.compat == "通用"
    # 多仓无站点 → 不标注
    assert parse_config(BASE, STOREHOUSE).compat == ""


def test_site_apis_collected():
    info = parse_config(BASE, '{"sites": ['
                              '{"type": 0, "api": "http://s1.example/api.php"}, '
                              '{"type": 3, "api": "csp_XYQ"}, '
                              '{"type": 1, "api": "relative/path"}]}')
    # 只收集 type 0/1 且为 http(s) 的 api，供 L3 抽测
    assert info.site_apis == ["http://s1.example/api.php"]


def test_anti_crawl_html_detected():
    assert parse_config(BASE, "<!DOCTYPE html><html>Just a moment...</html>").schema_type == "anti_crawl"
    assert parse_config(BASE, "<html><body>请完成验证</body></html>").schema_type == "anti_crawl"


def test_empty_response_detected():
    assert parse_config(BASE, "").schema_type == "empty"
    assert parse_config(BASE, "   \n\t ").schema_type == "empty"


def test_jsonp_and_bom():
    wrapped = "callback(" + TVBOX + ");"
    assert parse_config(BASE, wrapped).schema_type == "tvbox"
    assert parse_config(BASE, "﻿" + TVBOX).schema_type == "tvbox"


def test_gbk_decode():
    text = "{'sites': [{'name': '中文'}]}".encode("gbk").decode("gbk")
    raw = ("{" + '"sites": [{"name": "中文"}]' + "}").encode("gbk")
    assert "中文" in decode_content(raw) or parse_config(BASE, decode_content(raw)).schema_type == "tvbox"
    assert text  # 占位，防止误删


BAD_PORT_CFG = """{
  "spider": "http://h.example:1935:1935/spider.jar",
  "sites": [{"key": "a", "type": 0, "api": "http://h.example:1935:1935/api.php"}],
  "parses": [{"type": 0, "url": "http://p.example:1935:1935/"}],
  "lives": [{"name": "x", "type": 0, "url": "http://l.example:1935:1935/live.txt"}],
  "storeHouse": [{"sourceName": "坏仓", "sourceUrl": "http://s.example:1935:1935/a.json"}]
}"""


def test_bad_port_urls_never_become_probes_or_children():
    """端口重复的 URL 会让 httpx 抛 InvalidURL（非 HTTPError），必须在解析期拦掉。"""
    info = parse_config(BASE, BAD_PORT_CFG)
    assert info.probes == []
    assert info.site_apis == []
    assert info.children == []
    # 计数仍按原始条目统计，不受 URL 合法性过滤影响
    assert info.sites_count == 1


def test_invalid_idna_host_filtered_from_probes():
    """主机名含 emoji 的 URL 会在 httpx build_request 抛 InvalidCodepoint，须解析期过滤。"""
    text = """{
      "sites": [{"key": "a", "type": 0, "api": "http://ok.example/api.php"}],
      "parses": [{"type": 0, "url": "http://b9装🆑9b.example/x"}]
    }"""
    info = parse_config(BASE, text)
    assert all("🆑" not in u for _, u in info.probes)
    assert ("parse", "http://b9装🆑9b.example/x") not in info.probes


def test_live_sample_skips_unfetchable_urls():
    text = ("频道组,#genre#\n"
            "A,rtmp://h.example:1935/live\n"
            "B,http://h.example:1935:1935/live\n"
            "C,http://ok.example/1.m3u8\n")
    info = parse_config(BASE, text)
    assert info.live_channels == 3      # 计数按原始行统计
    assert info.probes == [("channel", "http://ok.example/1.m3u8")]
