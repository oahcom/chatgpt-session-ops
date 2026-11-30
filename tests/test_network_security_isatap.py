from src.session_ops.network_security import is_public_destination


def test_isatap_rejects_non_global_outer_ipv6_even_with_public_embedded_ipv4():
    assert is_public_destination("fc00::5efe:0808:0808") is False
    assert is_public_destination("fe80::5efe:0808:0808") is False
    assert is_public_destination("ff02::5efe:0808:0808") is False


def test_isatap_accepts_global_outer_ipv6_with_public_embedded_ipv4():
    assert is_public_destination("2001:4860:4860:0:0:5efe:0808:0808") is True
