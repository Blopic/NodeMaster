import base64
import json

import pytest

from nodemaster.nodes import parse_one, parse_payload, render_export
from nodemaster.store import Store


def test_turn_identity_and_ipv6():
    one = parse_one("turn:user:p%40ss@[2001:0db8:0::1]:3478?transport=tcp#Fast")
    two = parse_one("turn://user:p%40ss@[2001:db8::1]:3478?transport=tcp#Other")
    assert (one.name, one.host, one.port, one.transport) == ("Fast", "2001:db8::1", 3478, "tcp")
    assert one.config["password"] == "p@ss"
    assert one.identity() == two.identity()
    assert one.identity() != parse_one("turn://user:different@[2001:db8::1]?transport=tcp").identity()
    assert parse_one("turns:turn.example.org").transport == "tls"
    assert parse_one("stun:stun.example.org").port == 3478


@pytest.mark.parametrize("fmt", ["txt", "csv", "json", "yaml", "clash"])
def test_formats_roundtrip_with_credentials(fmt):
    node = parse_one({"name": "测试", "type": "ss", "server": "example.org", "port": 443,
                      "cipher": "aes-256-gcm", "password": "delicate", "udp": True})
    data = render_export([node], fmt, sensitive=True)
    parsed, errors = parse_payload(data, "yaml" if fmt == "clash" else fmt, "nodes")
    assert errors == []
    assert len(parsed) == 1
    assert parsed[0].identity() == node.identity()
    assert "delicate" not in render_export([node], fmt, sensitive=False)


def test_subscription_and_ip_list():
    body = base64.b64encode(b"stun:stun.example.org\nturns:turn.example.org\n").decode()
    records, errors = parse_payload(body, "auto", "nodes")
    assert [n.protocol for n in records] == ["stun", "turns"] and not errors
    records, errors = parse_payload("IP 地址,已发送,下载速度 (MB/s)\n192.0.2.1,6,5\n2001:db8::2,6,3", "csv", "cdn", 8443)
    assert [(n.host, n.port) for n in records] == [("192.0.2.1", 8443), ("2001:db8::2", 8443)]
    assert not errors


def test_invalid_rows_dont_echo_raw_data():
    rows, errors = parse_payload("turn://alice:secret@example.org:99999\nturn:example.org", "txt", "nodes")
    assert len(rows) == 1 and len(errors) == 1
    assert "secret" not in str(errors)


def test_cdn_text_preserves_labeled_ip_and_domain_endpoints():
    rows, errors = parse_payload("162.159.198.1:8443#导航入口\nstore.ubi.com:443#育碧商城\n[2001:db8::1]:8443#IPv6", "auto", "cdn")
    assert errors == []
    assert [(row.host, row.port, row.name) for row in rows] == [
        ("162.159.198.1", 8443, "导航入口"), ("store.ubi.com", 443, "育碧商城"),
        ("2001:db8::1", 8443, "IPv6"),
    ]


@pytest.mark.parametrize(("source", "endpoint", "label"), [
    ("wetest", "162.159.198.1:443", "WeTest优选| 11-30 01:31 | BestCF.pages.dev"),
    ("uouin", "172.64.229.242:443", "麒麟优选 | 电信 | 172.64.229.242 | 51.89ms | 11.55mb/s"),
    ("xinyitang3", "68.64.178.42:443", "Mia优选 | H\u200bK\u200b | 68.64.178.42:443"),
    ("lzj", "[2606:4700:20::681a:46f]:443", "辣子鸡优选 | 芬兰 FI"),
    ("tiancheng", "[2606:4700:10::6816:1f0]:443", "天诚优选1 | 港岛茶记 | HK"),
    ("AutoSubFBot", "108.165.255.164:8443", "HK›HKG天诚🌐官方🌐交流🌐群组™：@zyssadmin"),
    ("tiancheng2", "94.16.109.23:8443", "天诚优选2 | 元首复活 | DE | 94.16.109.23:8443"),
    ("gslege", "172.64.229.83:443", "Gslege优选 | 【测速 Nodes】59.34MB/s | 172.64.229.83"),
    ("github-raw", "172.64.155.90:443", "SG 🇸🇬"),
], ids=lambda value: value if isinstance(value, str) and value.isascii() else None)
def test_observed_direct_link_formats(source, endpoint, label):
    first = "# 400 best cf ips scanned at 2026-11-29 21:40\n" if source == "github-raw" else ""
    records, errors = parse_payload(first + f"{endpoint}#{label}\n", "auto", "cdn")
    assert not errors
    assert [line for line in render_export(records, "txt", suffix="$name").splitlines()] == [f"{endpoint}#{label}"]


def test_mixed_text_accepts_bare_addresses_and_address_delimiters():
    rows, errors = parse_payload(
        "\ufeff# 注释\r\n\r\n"
        "192.0.2.1, [2001:db8::2]:8443\t192.0.2.3:2053\r\n"
        "2001:db8::4 # 港岛,标签 #二\r\n"
        "192.0.2.5\t8443\t备注，带空格\r\n"
        '192.0.2.6,443,"标记, 包含逗号"\r\n'
        "192.0.2.1 # 重复条目\r\n"
        "turn://turn.example.org:3478#UDP 好 #二\r\n"
        "192.0.2.7:65536\r\n",
        "auto", "nodes", cdn_port=9000,
    )
    assert [(node.protocol, node.host, node.port) for node in rows] == [
        ("cdn", "192.0.2.1", 9000), ("cdn", "2001:db8::2", 8443),
        ("cdn", "192.0.2.3", 2053), ("cdn", "2001:db8::4", 9000),
        ("cdn", "192.0.2.5", 8443), ("cdn", "192.0.2.6", 443),
        ("cdn", "192.0.2.1", 9000), ("turn", "turn.example.org", 3478),
    ]
    assert [node.name for node in rows[3:]] == ["港岛,标签 #二", "备注，带空格", "标记, 包含逗号", "重复条目", "UDP 好 #二"]
    assert rows[0].identity() == rows[6].identity()
    assert [error["row"] for error in errors] == [9]


def test_cdn_csv_preserves_inline_and_separate_ports_and_labels():
    records, errors = parse_payload(
        'IP地址,端口,备注\r\n192.0.2.1:8443,,"优选, 东京"\r\n'
        '[2001:db8::2]:443,2053,显式端口优先\r\n192.0.2.3,,默认端口\r\n',
        "auto", "cdn", cdn_port=9000,
    )
    assert not errors
    assert [(row.host, row.port, row.name) for row in records] == [
        ("192.0.2.1", 8443, "优选, 东京"), ("2001:db8::2", 2053, "显式端口优先"),
        ("192.0.2.3", 9000, "默认端口"),
    ]


def test_delimited_plain_text_does_not_import_words_as_hosts():
    rows, errors = parse_payload("invalid url\r\nexample.example alt.example\r\nexample:443", "txt", "cdn")
    assert [row.host for row in rows] == ["example.example", "alt.example", "example"]
    assert [error["row"] for error in errors] == [1]


def test_inline_port_and_delimited_remark_are_one_record():
    rows, errors = parse_payload(
        '192.0.2.1:443\tHong Kong\n[2001:db8::1]:8443,"Los Angeles, US"\n'
        '192.0.2.2:2053\t备用节点\n192.0.2.3 192.0.2.4 typo',
        "txt", "cdn",
    )
    assert [(row.host, row.port, row.name) for row in rows[:3]] == [
        ("192.0.2.1", 443, "Hong Kong"), ("2001:db8::1", 8443, "Los Angeles, US"),
        ("192.0.2.2", 2053, "备用节点"),
    ]
    assert [row.host for row in rows[3:]] == ["192.0.2.3", "192.0.2.4"]
    assert [error["row"] for error in errors] == [4]


def test_mixed_text_accepts_uri_before_and_after_an_endpoint():
    rows, errors = parse_payload(
        'turn:turn.example.org:3478?transport=tcp&option=a,b 192.0.2.1:443\n'
        '192.0.2.2:8443,turn://turn.example.org:3478?option=c,d#香港 中继',
        "txt", "nodes",
    )
    assert not errors
    assert [(row.protocol, row.host, row.port) for row in rows] == [
        ("turn", "turn.example.org", 3478), ("cdn", "192.0.2.1", 443),
        ("cdn", "192.0.2.2", 8443), ("turn", "turn.example.org", 3478),
    ]
    assert rows[0].transport == "tcp" and rows[0].config["option"] == "a,b"
    assert rows[3].name == "香港 中继" and rows[3].config["option"] == "c,d"


def test_auto_import_accepts_json_records_followed_by_mixed_text():
    records, errors = parse_payload(
        '{"protocol":"cdn","host":"192.0.2.1","name":"JSON 记录"}\r\n'
        '192.0.2.2:8443#纯文本地址\r\nturn:turn.example.org#TURN 记录\r\n',
        "auto", "nodes",
    )
    assert not errors
    assert [(row.protocol, row.port, row.name) for row in records] == [
        ("cdn", 443, "JSON 记录"), ("cdn", 8443, "纯文本地址"), ("turn", 3478, "TURN 记录"),
    ]


def test_cdn_list_can_exceed_previous_row_limit():
    rows, errors = parse_payload("\n".join(f"candidate-{index}.example.com" for index in range(5001)), "txt", "cdn")
    assert len(rows) == 5001 and not errors


def test_txt_export_keeps_cdn_ports_and_reimports_as_mixed_list():
    nodes = [parse_one(value, 'cdn') for value in ('192.0.2.1:443', '[2001:db8::2]:8443', 'cdn.example.org:2053')]
    nodes.append(parse_one('turn://alice:secret@turn.example.org:3478'))
    exported = render_export(nodes, 'txt')
    assert exported.splitlines()[:3] == ['192.0.2.1:443', '[2001:db8::2]:8443', 'cdn.example.org:2053']
    assert exported.splitlines()[3] == 'turn://turn.example.org:3478'
    assert 'secret' not in exported
    parsed, errors = parse_payload(exported, 'txt', 'nodes', cdn_port=9000)
    assert not errors
    assert [(node.protocol, node.host, node.port) for node in parsed] == [(node.protocol, node.host, node.port) for node in nodes]


def test_store_adds_multiple_sources_and_encrypts_original(tmp_path):
    store = Store(tmp_path)
    store.initialize()
    a = store.add_source("first", "nodes", "txt", "turn:example.org", 10)
    b = store.add_source("second", "nodes", "txt", "turn:example.org", 10)
    original = parse_one("turn://alice:keep-this-private@example.org")
    assert store.import_nodes([original], a)["added"] == 1
    assert store.import_nodes([original], b)["duplicates"] == 1
    item = store.list_nodes({})["items"][0]
    assert "keep-this-private" not in json.dumps(item)
    assert item["source_names"] == ["first", "second"]
    assert b"keep-this-private" not in (tmp_path / "nodemaster.sqlite3").read_bytes()
    assert store.get_node(item["id"]).config["password"] == "keep-this-private"
    store.node_action([item["id"]], "delete", [])
    assert store.list_nodes({})["total"] == 0
    assert store.import_nodes([original], a)["restored"] == 0
    assert store.list_nodes({})["total"] == 0
    assert store.import_nodes([original])["restored"] == 1
    assert store.list_nodes({})["total"] == 1
