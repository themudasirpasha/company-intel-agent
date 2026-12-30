import pytest

from app.domain import assert_public_host, normalize_domain


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("https://www.Example.COM/about?ref=1#top", "example.com"),
        ("http://example.com/", "example.com"),
        ("http://sub.example.co.uk:8080/careers/", "sub.example.co.uk"),
        ("example.com", "example.com"),
        ("www.example.com", "example.com"),
        ("//www.example.com/pricing", "example.com"),
        ("https://example.com.", "example.com"),
        ("https://user:pass@www.example.com/path", "example.com"),
        ("www2.example.com", "www2.example.com"),
        ("www.com", "www.com"),
        ("  https://acme-corp.io/team  ", "acme-corp.io"),
    ],
)
def test_normalize_domain_valid(raw: str, expected: str) -> None:
    assert normalize_domain(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        None,
        "",
        "   ",
        "not a domain",
        "localhost",
        "http://sub.localhost",
        "http://printer.local",
        "http://db.internal",
        "http://127.0.0.1",
        "http://10.0.0.5",
        "http://169.254.169.254/latest/meta-data",
        "http://192.168.1.10",
        "http://[::1]:8000",
        "https://",
        "ftp://example.com",
        "http://-bad.example.com",
        "example..com",
    ],
)
def test_normalize_domain_invalid(raw: str | None) -> None:
    with pytest.raises(ValueError):
        normalize_domain(raw)


def test_assert_public_host_blocks_private_dns_and_allows_public_ip() -> None:
    def private_resolver(_host: str, _port):
        return [(2, 1, 6, "", ("10.20.30.40", 0))]

    def public_resolver(_host: str, _port):
        return [(2, 1, 6, "", ("93.184.216.34", 0))]

    with pytest.raises(ValueError, match="non-public"):
        assert_public_host("https://internal.example.com", resolver=private_resolver)

    assert assert_public_host("https://example.com", resolver=public_resolver) == "example.com"
