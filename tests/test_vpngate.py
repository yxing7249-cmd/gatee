import base64
import json
import zipfile

import pytest

import vpngate
from vpngate import ConfigError, Node


def b64(text: str) -> str:
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


def make_config(**overrides):
    values = dict(
        vpngate_api="http://example.invalid/api",
        vpngate_mirror="https://example.invalid/mirror.json",
        worker_base="https://worker.example.com/check?sstp=vpn:vpn@",
        concurrency=4,
        check_timeout=5.0,
        deadline_s=60.0,
        http_timeout=5.0,
        max_check_nodes=0,
        public_dir="/tmp/public",
        template_html="/tmp/index.html",
        edge_hosts=("a.example.com:443", "b.example.com:443"),
        optimal_api="",
        nodes_url="https://owner.github.io/repo/nodes.txt",
        min_success_ratio=0.0,
        max_residential_per_country=20,
        max_datacenter_per_country=10,
    )
    values.update(overrides)
    return vpngate.Config(**values)


# ---------------------------------------------------------------------------
# 配置归一化
# ---------------------------------------------------------------------------
def test_normalize_worker_full_url_kept():
    url = "https://abc.workers.dev/check?sstp=vpn:vpn@"
    assert vpngate.normalize_worker_base(url) == url


def test_normalize_worker_bare_host():
    assert (
        vpngate.normalize_worker_base("abc.workers.dev")
        == "https://abc.workers.dev/check?sstp=vpn:vpn@"
    )


def test_normalize_worker_missing_query():
    assert (
        vpngate.normalize_worker_base("https://abc.workers.dev/check")
        == "https://abc.workers.dev/check?sstp=vpn:vpn@"
    )


def test_normalize_worker_incomplete_sstp_value():
    result = vpngate.normalize_worker_base("https://abc.workers.dev/check?sstp=")
    assert result.endswith("sstp=vpn:vpn@")


def test_normalize_worker_placeholder_raises():
    with pytest.raises(ConfigError):
        vpngate.normalize_worker_base("https://你的域名/check?sstp=vpn:vpn@")
    with pytest.raises(ConfigError):
        vpngate.normalize_worker_base("https://YOUR_GITHUB_USERNAME.github.io")


def test_normalize_worker_query_without_path():
    assert (
        vpngate.normalize_worker_base("https://abc.workers.dev?sstp=vpn:vpn@")
        == "https://abc.workers.dev/check?sstp=vpn:vpn@"
    )


def test_normalize_worker_empty_raises():
    with pytest.raises(ConfigError):
        vpngate.normalize_worker_base("")


# ---------------------------------------------------------------------------
# 端点归一化（含 IPv6）
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "raw,expected",
    [
        ("1.2.3.4:443", "1.2.3.4:443"),
        ("example.com", "example.com:443"),
        ("example.com:8443", "example.com:8443"),
        ("2001:db8::1", "[2001:db8::1]:443"),
        ("[2001:db8::1]:8443", "[2001:db8::1]:8443"),
        ("1.2.3.4:443#备注", "1.2.3.4:443"),
        ("1.2.3.4:99999", None),
        ("", None),
        ("bad host", None),
    ],
)
def test_normalize_endpoint(raw, expected):
    assert vpngate.normalize_endpoint(raw) == expected


def test_parse_edge_hosts_dedupes_and_skips_invalid():
    result = vpngate.parse_edge_hosts("a.com:443, a.com:443, b.com:8443, bad host")
    assert result == ["a.com:443", "b.com:8443"]


# ---------------------------------------------------------------------------
# CSV / 镜像解析
# ---------------------------------------------------------------------------
HEADER = (
    "#HostName,IP,Score,Ping,Speed,CountryLong,CountryShort,NumVpnSessions,Uptime,"
    "TotalUsers,TotalTraffic,LogType,Operator,Message,OpenVPN_ConfigData_Base64"
)


def test_parse_csv_reads_header_and_skips_star_rows():
    tcp_config = b64("proto tcp\nremote 219.100.37.153 443\n")
    udp_config = b64("proto udp\nremote 219.100.37.154 1194\n")
    text = "\n".join(
        [
            "*",
            HEADER,
            f"public-vpn-153,219.100.37.153,123456,45,1000000,Japan,JP,10,100,100,100,2weeks,op,,{tcp_config}",
            "*",
            f"public-vpn-154,219.100.37.154,999,80,1000000,Japan,JP,1,1,1,1,2weeks,op,,{udp_config}",
            "#",
        ]
    )
    rows = vpngate.parse_csv(text)
    assert len(rows) == 2
    assert rows[0]["host"] == "public-vpn-153"
    assert rows[0]["country_short"] == "JP"
    assert rows[0]["ping"] == 45

    nodes = vpngate.to_sstp_nodes(rows)
    assert len(nodes) == 1
    assert nodes[0].host == "public-vpn-153.opengw.net"
    assert nodes[0].port == 443


def test_to_sstp_nodes_keeps_full_domain_and_skips_missing_proto():
    rows = [
        {
            "host": "public-vpn-9.vpngate.net",
            "ip": "1.1.1.1",
            "country_long": "Japan",
            "country_short": "JP",
            "config_b64": b64("remote 1.1.1.1 443\n"),
        },
        {
            "host": "public-vpn-10",
            "ip": "1.1.1.2",
            "country_long": "Japan",
            "country_short": "JP",
            "config_b64": b64("proto tcp\nremote 1.1.1.2 443\n"),
        },
    ]
    nodes = vpngate.to_sstp_nodes(rows)
    assert len(nodes) == 1
    assert nodes[0].host == "public-vpn-10.opengw.net"


def test_parse_mirror_json_reads_servers():
    data = [
        {
            "servers": [
                {
                    "hostname": "public-vpn-1",
                    "ip": "1.1.1.1",
                    "countrylong": "Japan",
                    "countryshort": "JP",
                    "ping": "12",
                    "score": "999",
                    "openvpn_configdata_base64": b64("proto tcp\nremote 1.1.1.1 443\n"),
                }
            ]
        },
        1700000000000,
    ]
    rows = vpngate.parse_mirror_json(data)
    assert len(rows) == 1
    assert rows[0]["ping"] == 12
    assert vpngate.to_sstp_nodes(rows)[0].port == 443


# ---------------------------------------------------------------------------
# 去重 / 排序 / 分类
# ---------------------------------------------------------------------------
def test_dedupe_and_prioritize():
    nodes = [
        Node("b.opengw.net", 443, "1.1.1.2", "Japan", "JP", ping=100, score=1),
        Node("a.opengw.net", 443, "1.1.1.1", "Japan", "JP", ping=None, score=5),
        Node("b.opengw.net", 443, "1.1.1.2", "Japan", "JP", ping=100, score=1),
        Node("c.opengw.net", 443, "1.1.1.3", "Japan", "JP", ping=20, score=3),
    ]
    unique = vpngate.dedupe_nodes(nodes)
    assert len(unique) == 3
    ordered = vpngate.prioritize(unique)
    assert [n.host for n in ordered] == ["c.opengw.net", "b.opengw.net", "a.opengw.net"]


def test_classify_prefers_worker_flag():
    assert vpngate.classify_network("GOOGLE LLC", False) == "residential"
    assert vpngate.classify_network("NTT EAST", True) == "datacenter"
    assert vpngate.classify_network("", None) == "unknown"


def test_classify_falls_back_to_org_keywords():
    assert vpngate.classify_network("Google LLC", None) == "datacenter"
    assert vpngate.classify_network("NTT EAST", None) == "residential"
    assert vpngate.classify_network(None, None) == "unknown"


# ---------------------------------------------------------------------------
# 产物
# ---------------------------------------------------------------------------
def sample_data():
    return {
        "countries": {
            "JP": {
                "code": "JP",
                "name": "日本",
                "count": 3,
                "residential": 2,
                "datacenter": 1,
                "unknown": 0,
                "nodes": [
                    {"host": "a.opengw.net", "port": 443, "residential": "residential", "latency_ms": 30},
                    {"host": "b.opengw.net", "port": 443, "residential": "residential", "latency_ms": 50},
                    {"host": "c.opengw.net", "port": 443, "residential": "datacenter", "latency_ms": 10},
                ],
            }
        }
    }


def test_build_nodes_text_caps_and_formats():
    cfg = make_config(max_residential_per_country=1, max_datacenter_per_country=1)
    text = vpngate.build_nodes_text(sample_data(), ["a.example.com:443"], cfg)
    lines = text.strip().splitlines()
    assert len(lines) == 2
    assert lines[0].startswith("a.example.com:443#日本-住宅-01$sstp://vpn:vpn@a.opengw.net:443")
    assert lines[1].startswith("a.example.com:443#日本-机房-01$sstp://vpn:vpn@c.opengw.net:443")


def test_build_nodes_text_sanitizes_remark_and_dedupes_links():
    data = {"countries": {"XX": {"code": "XX", "name": "Bad#Name$X", "nodes": [
        {"host": "a.opengw.net", "port": 443, "residential": "unknown", "latency_ms": 5},
        {"host": "a.opengw.net", "port": 443, "residential": "unknown", "latency_ms": 5},
    ]}}}
    cfg = make_config()
    text = vpngate.build_nodes_text(data, ["edge.example.com:443"], cfg)
    lines = text.strip().splitlines()
    assert len(lines) == 1
    assert "#" in lines[0]
    remark = lines[0].split("#", 1)[1].split("$", 1)[0]
    assert "#" not in remark and "$" not in remark


def test_build_nodes_text_requires_edge_pool():
    with pytest.raises(ConfigError):
        vpngate.build_nodes_text(sample_data(), [], make_config())


def test_build_outputs_stats_and_country_grouping():
    results = [
        {"host": "a.opengw.net", "port": 443, "success": True, "country": "Japan", "country_code": "JP",
         "residential": "residential", "latency_ms": 40, "worker_error": False},
        {"host": "b.opengw.net", "port": 443, "success": True, "country": "Japan", "country_code": "JP",
         "residential": "datacenter", "latency_ms": 10, "worker_error": False},
        {"host": "c.opengw.net", "port": 443, "success": False, "country": "Japan", "country_code": "JP",
         "residential": "unknown", "latency_ms": None, "worker_error": True},
    ]
    data = vpngate.build_outputs(
        results=results,
        raw_count=10,
        sstp_count=8,
        source="vpngate.net/api/iphone",
        worker_host="worker.example.com",
        duration_s=12.34,
        timed_out=0,
    )
    assert data["schema_version"] == vpngate.SCHEMA_VERSION
    assert data["stats"]["success"] == 2
    assert data["stats"]["failed"] == 1
    assert data["stats"]["worker_errors"] == 1
    assert data["stats"]["failure_reasons"] == {"worker_request": 1}
    assert data["stats"]["countries"] == 1
    assert data["failed_nodes"] == [{
        "host": "c.opengw.net", "port": 443, "country": "Japan", "country_code": "JP",
        "reason": "worker_request", "error": "未提供错误信息", "worker_error": True,
        "checked_at": "",
    }]
    group = data["countries"]["JP"]
    assert group["count"] == 2
    assert group["residential"] == 1
    assert group["datacenter"] == 1
    assert group["nodes"][0]["host"] == "a.opengw.net"
    assert "available" not in data


def test_atomic_write_text(tmp_path):
    target = tmp_path / "out" / "nodes.txt"
    vpngate.atomic_write_text(str(target), "line1\nline2\n")
    assert target.read_text(encoding="utf-8") == "line1\nline2\n"
    assert list(target.parent.glob("*.tmp-*")) == []



def test_write_vpngate_catalog_includes_all_rows_and_exports_configs(tmp_path):
    rows = [
        {
            "host": "vpn-one",
            "ip": "1.2.3.4",
            "country_long": "Japan",
            "country_short": "JP",
            "ping": 20,
            "score": 100,
            "config_b64": b64("client\nremote 1.2.3.4 443\n"),
        },
        {
            "host": "vpn-two",
            "ip": "2.3.4.5",
            "country_long": "United States",
            "country_short": "US",
            "ping": 50,
            "score": 80,
            "config_b64": "",
        },
    ]
    json_path, zip_path, config_count = vpngate.write_vpngate_catalog(
        rows, str(tmp_path), "official-api"
    )
    payload = json.loads((tmp_path / "vpngate-all.json").read_text(encoding="utf-8"))
    assert payload["count"] == 2
    assert payload["source"] == "official-api"
    assert payload["nodes"][1]["host"] == "vpn-two"
    assert config_count == 1
    with zipfile.ZipFile(zip_path) as archive:
        assert len(archive.namelist()) == 1
        assert archive.read(archive.namelist()[0]).decode("utf-8").startswith("client")
    assert json_path.endswith("vpngate-all.json")


def test_build_nodes_text_zero_limits_means_all_nodes():
    cfg = make_config(max_residential_per_country=0, max_datacenter_per_country=0)
    data = sample_data()
    text = vpngate.build_nodes_text(data, ["edge.example.com:443"], cfg)
    assert len(text.strip().splitlines()) == 3


def test_build_all_sstp_candidates_includes_success_and_failed_nodes():
    data = {
        "countries": {
            "JP": {"nodes": [
                {"host": "good.opengw.net", "port": 443, "country_code": "JP"},
            ]}
        },
        "failed_nodes": [
            {"host": "bad.opengw.net", "port": 995, "country_code": "US"},
            {"host": "good.opengw.net", "port": 443, "country_code": "JP"},
        ],
    }
    result = vpngate.build_all_sstp_candidates_text(data)
    assert result.splitlines() == [
        "sstp://vpn:vpn@good.opengw.net:443#JP",
        "sstp://vpn:vpn@bad.opengw.net:995#US",
    ]

def test_parse_vpngate_server_html_uses_explicit_sstp_hostname_only():
    page = """
    <table>
      <tr><td>Japan</td><td>public-vpn-1.opengw.net</td>
      <td>219.100.37.1</td><td>MS-SSTP SSTP Hostname : public-vpn-1.opengw.net</td></tr>
      <tr><td>France</td><td>vpn-example.opengw.net</td>
      <td>203.0.113.2</td><td>OpenVPN TCP: 443</td></tr>
      <tr><td>Korea</td><td>vpn-example2.opengw.net</td>
      <td>198.51.100.2</td><td>SSTP Hostname : vpn-example2.opengw.net:995</td></tr>
    </table>
    """
    nodes = vpngate.parse_vpngate_server_html(page)
    assert [(n.host, n.port) for n in nodes] == [
        ("public-vpn-1.opengw.net", 443),
        ("vpn-example2.opengw.net", 995),
    ]
    assert nodes[0].country == "Japan"
    assert nodes[0].ip == "219.100.37.1"


def test_fetch_vpngate_server_html_merges_configured_sources(monkeypatch):
    page_a = (
        "<table><tr><td>Japan</td><td>219.100.37.1</td>"
        "<td>SSTP Hostname : public-vpn-1.opengw.net</td></tr></table>"
    )
    page_b = (
        "<table><tr><td>Korea</td><td>198.51.100.2</td>"
        "<td>SSTP Hostname : vpn-example2.opengw.net:995</td></tr></table>"
    )

    class Response:
        def __init__(self, text):
            self.text = text

        def raise_for_status(self):
            return None

    class Session:
        def __init__(self):
            self.urls = []

        def get(self, url, timeout):
            self.urls.append(url)
            return Response({
                "https://primary.example/en/": page_a,
                "https://mirror.example/en/": page_b,
            }[url])

    monkeypatch.setenv(
        "VPNGATE_HTML_SOURCES",
        "https://primary.example/en/,https://mirror.example/en/",
    )
    session = Session()
    nodes = vpngate.fetch_vpngate_server_html(session, 60.0)

    assert session.urls == [
        "https://primary.example/en/",
        "https://mirror.example/en/",
    ]
    assert [(node.host, node.port) for node in nodes] == [
        ("public-vpn-1.opengw.net", 443),
        ("vpn-example2.opengw.net", 995),
    ]


def test_classify_failure_reason():
    assert vpngate.classify_failure_reason("ReadTimeout: timed out") == "timeout"
    assert vpngate.classify_failure_reason("Connection refused") == "connection"
    assert vpngate.classify_failure_reason("TLS handshake failed") == "tls_handshake"
    assert vpngate.classify_failure_reason("SSTP protocol negotiation failed") == "sstp_protocol"
    assert vpngate.classify_failure_reason("HTTP 429", True) == "worker_http"
    assert vpngate.classify_failure_reason("429 Too Many Requests") == "worker_rate_limited"
    assert vpngate.classify_failure_reason(
        "Target /api/lookup request failed: HTTP/1.1 429 Too Many Requests"
    ) == "worker_rate_limited"


def test_write_vpngate_catalog_separates_openvpn_tcp_and_udp(tmp_path):
    rows = [
        {
            "host": "tcp-node", "ip": "1.2.3.4", "country_long": "Japan",
            "country_short": "JP", "config_b64": b64("client\nproto tcp\nremote tcp.example 443\n"),
        },
        {
            "host": "udp-node", "ip": "2.3.4.5", "country_long": "United States",
            "country_short": "US", "config_b64": b64("client\nproto udp\nremote udp.example 1194\n"),
        },
    ]
    vpngate.write_vpngate_catalog(rows, str(tmp_path), "official-api")
    payload = json.loads((tmp_path / "vpngate-all.json").read_text(encoding="utf-8"))
    assert [node["openvpn_protocol"] for node in payload["nodes"]] == ["tcp", "udp"]
    assert payload["nodes"][0]["remote_port"] == 443
    assert payload["nodes"][1]["remote_port"] == 1194
    assert (tmp_path / "vpngate-openvpn-tcp.txt").read_text(encoding="utf-8") == "tcp.example:443#JP|tcp-node\n"
    assert (tmp_path / "vpngate-openvpn-udp.txt").read_text(encoding="utf-8") == "udp.example:1194#US|udp-node\n"


def test_default_html_sources_include_independent_vpngate_mirror(monkeypatch):
    class Response:
        text = "<html></html>"

        def raise_for_status(self):
            return None

    class Session:
        def __init__(self):
            self.urls = []

        def get(self, url, timeout):
            self.urls.append(url)
            return Response()

    monkeypatch.delenv("VPNGATE_HTML_SOURCES", raising=False)
    session = Session()
    vpngate.fetch_vpngate_server_html(session, 60.0)

    assert "https://gate.sabaat.ir/en/" in session.urls
    assert "https://gate.sabaat.ir/join.aspx" in session.urls
    assert "https://gate.sabaat.ir/howto_sstp.aspx" in session.urls
    assert "https://www.vpngate.net/en/?no_redirect=true" in session.urls
